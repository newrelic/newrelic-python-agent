# Copyright 2010 New Relic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import datetime
import http.server
import ipaddress
import ssl
import threading
import warnings
from types import SimpleNamespace

import pytest
from testing_support.fixtures import (
    collector_agent_registration_fixture,
    collector_available_fixture,
    core_application_stats_engine,
)

from newrelic.api.application import application_instance
from newrelic.core.config import global_settings
from newrelic.hooks import external_ssl

cryptography = pytest.importorskip("cryptography")

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

_default_settings = {
    "package_reporting.enabled": False,
    "debug.log_data_collector_payloads": True,
    "debug.record_transaction_failure": True,
}

collector_agent_registration = collector_agent_registration_fixture(
    app_name="Python Agent Test (external_ssl)", default_settings=_default_settings
)

NOW = datetime.datetime.now(datetime.timezone.utc)
LOCAL_SANS = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
ENTITY_GUID = "TESTENTITYGUID"


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject, issuer, public_key, signing_key, digest, serial=None, ca=False):
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(serial or x509.random_serial_number())
        .not_valid_before(NOW - datetime.timedelta(days=1))
        .not_valid_after(NOW + datetime.timedelta(days=30))
    )
    if ca:
        builder = (
            builder.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        )
    else:
        builder = builder.add_extension(x509.SubjectAlternativeName(LOCAL_SANS), critical=False)
        if subject != issuer:
            builder = builder.add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), critical=False
            )
    return builder.sign(signing_key, digest)


def _pem(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM)


def _key_pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _pki_entry(directory, label, certificates, key):
    cert_path = directory / f"{label}.pem"
    key_path = directory / f"{label}.key"
    cert_path.write_bytes(b"".join(_pem(c) for c in certificates))
    key_path.write_bytes(_key_pem(key))
    return SimpleNamespace(cert=str(cert_path), key=str(key_path), x509=certificates[0], chain=certificates)


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    directory = tmp_path_factory.mktemp("pki")

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    rsa_cert = _certificate(_name("localhost"), _name("localhost"), rsa_key.public_key(), rsa_key, hashes.SHA256())

    ec_key = ec.generate_private_key(ec.SECP384R1())
    ec_cert = _certificate(_name("localhost"), _name("localhost"), ec_key.public_key(), ec_key, hashes.SHA384())

    multi_key = ec.generate_private_key(ec.SECP256R1())
    multi_name = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Probe Test"),
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        ]
    )
    multi_cert = _certificate(multi_name, multi_name, multi_key.public_key(), multi_key, hashes.SHA256(), serial=0x0ABC)

    extra_key = ec.generate_private_key(ec.SECP256R1())
    extra_name = x509.Name(
        [
            x509.NameAttribute(NameOID.GIVEN_NAME, "Ada"),
            x509.NameAttribute(NameOID.TITLE, "Engineer"),
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        ]
    )
    extra_cert = _certificate(extra_name, extra_name, extra_key.public_key(), extra_key, hashes.SHA256())

    golden_key = ec.generate_private_key(ec.SECP256R1())
    golden_name = x509.Name(
        [
            x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.COUNTRY_NAME, "US")]),
            x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.EMAIL_ADDRESS, "a@x.test")]),
            x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Caf\u00e9")]),
            x509.RelativeDistinguishedName(
                [
                    x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "Dept"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
                ]
            ),
        ]
    )
    golden_cert = _certificate(golden_name, golden_name, golden_key.public_key(), golden_key, hashes.SHA256())

    long_key = ec.generate_private_key(ec.SECP256R1())
    long_name = x509.Name(
        [x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, f"unit-{index:02d}-" + "x" * 50) for index in range(40)]
        + [x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]
    )
    long_cert = _certificate(long_name, long_name, long_key.public_key(), long_key, hashes.SHA256())

    ed25519_key = ed25519.Ed25519PrivateKey.generate()
    ed25519_cert = _certificate(_name("localhost"), _name("localhost"), ed25519_key.public_key(), ed25519_key, None)

    ed448_key = ed448.Ed448PrivateKey.generate()
    ed448_cert = _certificate(_name("localhost"), _name("localhost"), ed448_key.public_key(), ed448_key, None)

    huge_key = ec.generate_private_key(ec.SECP256R1())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        huge_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "C" * 10240, _validate=False)])
        huge_cert = _certificate(huge_name, huge_name, huge_key.public_key(), huge_key, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP384R1())
    ca_name = _name("Test CA")
    ca_cert = _certificate(ca_name, ca_name, ca_key.public_key(), ca_key, hashes.SHA384(), ca=True)
    leaf_key = ec.generate_private_key(ec.SECP384R1())
    leaf_cert = _certificate(_name("localhost"), ca_name, leaf_key.public_key(), ca_key, hashes.SHA384())

    chain = _pki_entry(directory, "chain", [leaf_cert, ca_cert], leaf_key)
    chain.ca_cert = _pki_entry(directory, "ca", [ca_cert], ca_key).cert

    return SimpleNamespace(
        rsa=_pki_entry(directory, "rsa", [rsa_cert], rsa_key),
        ec=_pki_entry(directory, "ec", [ec_cert], ec_key),
        multi=_pki_entry(directory, "multi", [multi_cert], multi_key),
        extra_attributes=_pki_entry(directory, "extra", [extra_cert], extra_key),
        golden_name=_pki_entry(directory, "golden", [golden_cert], golden_key),
        long=_pki_entry(directory, "long", [long_cert], long_key),
        ed25519=_pki_entry(directory, "ed25519", [ed25519_cert], ed25519_key),
        ed448=_pki_entry(directory, "ed448", [ed448_cert], ed448_key),
        huge_name=_pki_entry(directory, "huge", [huge_cert], huge_key),
        chain=chain,
    )


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def tls_server():
    servers = []

    def start(entry):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(entry.cert, entry.key)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return httpd.server_address[1]

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def tls_settings(collector_agent_registration, monkeypatch):
    settings = global_settings()
    monkeypatch.setattr(settings.tls_instrumentation, "enabled", True)
    monkeypatch.setattr(settings, "high_security", False)
    app_settings = application_instance().settings
    monkeypatch.setattr(app_settings.tls_instrumentation, "enabled", True)
    monkeypatch.setattr(app_settings, "entity_guid", ENTITY_GUID)
    return SimpleNamespace(global_settings=settings, app_settings=app_settings)


@pytest.fixture
def instrumented(tls_settings, monkeypatch):
    originals = {cls: cls.do_handshake for cls in (ssl.SSLSocket, ssl.SSLObject)}
    monkeypatch.setattr(external_ssl, "_inventory", None)
    monkeypatch.setattr(external_ssl, "_agent_hosts_cache", (0.0, frozenset()))

    stats = core_application_stats_engine(None)
    stats.reset_stats(stats.settings)

    monkeypatch.setattr(external_ssl, "_x509", None)
    monkeypatch.setattr(external_ssl, "_x509_checked", False)

    external_ssl.instrument_ssl(ssl)
    inventory = external_ssl._inventory
    inventory.delay = 3600.0

    collected = {}

    def events(event_type):
        inventory.flush()
        for intrinsics, attributes in stats.custom_events:
            collected.setdefault(intrinsics["type"], []).append(dict(attributes))
        stats.reset_stats(stats.settings)
        return collected.pop(event_type, [])

    yield SimpleNamespace(inventory=inventory, events=events, stats=stats, settings=tls_settings)

    for cls, method in originals.items():
        cls.do_handshake = method
