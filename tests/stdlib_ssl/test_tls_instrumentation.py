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

import asyncio
import http.client
import os
import ssl
import sys
import time
import urllib.request
from types import SimpleNamespace

import pytest

import newrelic.config
from newrelic.hooks import stdlib_ssl

HOST = "127.0.0.1"
PEER = {"language": "python"}


def fetch(port, cafile):
    context = ssl.create_default_context(cafile=cafile)
    with urllib.request.urlopen(f"https://{HOST}:{port}/", context=context, timeout=10) as response:
        return response.read()


def test_rsa_3072_leaf(instrumented, tls_server, pki):
    port = tls_server(pki.rsa)
    assert fetch(port, pki.rsa.cert) == b"ok"

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["peerHostName"] == HOST
    assert connection["peerPort"] == port
    assert connection["protocolVersion"].startswith("TLSv1.")
    assert connection["cipherSuite"].startswith("TLS_")
    assert connection["principalName"] == "CN=localhost"
    assert connection["language"] == "python"
    assert connection["entityGuid"] == "TESTENTITYGUID"
    assert connection["host"]
    assert "keyExchangeGroup" not in connection

    (certificate,) = instrumented.events("SSLPeerCertificate")
    cert = pki.rsa.x509
    assert certificate["sequence"] == 0
    assert certificate["peerHostName"] == HOST
    assert certificate["peerPort"] == port
    assert certificate["principalName"] == "CN=localhost"
    assert certificate["issuerName"] == "CN=localhost"
    assert certificate["serialNumber"] == format(cert.serial_number, "x")
    assert certificate["keyAlgorithm"] == "RSA"
    assert certificate["keySize"] == 3072
    assert certificate["signatureAlgorithm"] == "sha256WithRSAEncryption"
    assert certificate["expiresEpochMillis"] == int(cert.not_valid_after_utc.timestamp() * 1000)
    remaining = certificate["expiresEpochMillis"] - time.time() * 1000
    assert abs(remaining - certificate["expirationInMillis"]) < 60_000
    assert certificate["entityGuid"] == "TESTENTITYGUID"
    assert certificate["language"] == "python"


def test_ec_p384_leaf(instrumented, tls_server, pki):
    fetch(tls_server(pki.ec), pki.ec.cert)

    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["keyAlgorithm"] == "EC"
    assert certificate["keySize"] == 384
    assert certificate["signatureAlgorithm"] == "ecdsa-with-SHA384"


def test_multi_rdn_subject_and_serial(instrumented, tls_server, pki):
    fetch(tls_server(pki.multi), pki.multi.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert connection["principalName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["principalName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["issuerName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["serialNumber"] == "abc"
    assert certificate["signatureAlgorithm"] == "ecdsa-with-SHA256"
    assert certificate["keySize"] == 256


@pytest.mark.skipif(sys.version_info < (3, 13), reason="ssl get_unverified_chain requires Python 3.13")
def test_chain_records_each_certificate(instrumented, tls_server, pki):
    fetch(tls_server(pki.chain), pki.chain.ca_cert)

    certificates = sorted(instrumented.events("SSLPeerCertificate"), key=lambda event: event["sequence"])
    assert [event["sequence"] for event in certificates] == [0, 1]
    assert [event["principalName"] for event in certificates] == ["CN=localhost", "CN=Test CA"]
    assert certificates[0]["issuerName"] == "CN=Test CA"


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="Python 3.13 exposes the full chain")
def test_chain_records_leaf_before_python_313(instrumented, tls_server, pki):
    fetch(tls_server(pki.chain), pki.chain.ca_cert)

    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["sequence"] == 0
    assert certificate["principalName"] == "CN=localhost"


def test_http_client(instrumented, tls_server, pki):
    port = tls_server(pki.ec)
    connection = http.client.HTTPSConnection(
        HOST, port, context=ssl.create_default_context(cafile=pki.ec.cert), timeout=10
    )
    connection.request("GET", "/")
    connection.getresponse().read()
    connection.close()

    (event,) = instrumented.events("SSLConnectionDetails")
    assert event["peerPort"] == port


def test_urllib3(instrumented, tls_server, pki):
    urllib3 = pytest.importorskip("urllib3")
    port = tls_server(pki.ec)
    with urllib3.PoolManager(ca_certs=pki.ec.cert) as pool:
        assert pool.request("GET", f"https://{HOST}:{port}/").data == b"ok"

    (event,) = instrumented.events("SSLConnectionDetails")
    assert event["peerPort"] == port


def test_requests(instrumented, tls_server, pki):
    requests = pytest.importorskip("requests")
    port = tls_server(pki.ec)
    assert requests.get(f"https://{HOST}:{port}/", verify=pki.ec.cert, timeout=10).content == b"ok"

    (event,) = instrumented.events("SSLConnectionDetails")
    assert event["peerPort"] == port


def test_asyncio_has_no_port(instrumented, tls_server, pki):
    port = tls_server(pki.ec)

    async def connect():
        context = ssl.create_default_context(cafile=pki.ec.cert)
        _reader, writer = await asyncio.open_connection(HOST, port, ssl=context, server_hostname=HOST)
        writer.close()
        await writer.wait_closed()

    asyncio.run(connect())

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["peerHostName"] == HOST
    assert "peerPort" not in connection
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["keyAlgorithm"] == "EC"
    assert "peerPort" not in certificate


def test_repeat_connections_are_deduplicated_per_window(instrumented, tls_server, pki):
    port = tls_server(pki.ec)
    for _ in range(3):
        fetch(port, pki.ec.cert)

    assert len(instrumented.events("SSLConnectionDetails")) == 1
    assert len(instrumented.events("SSLPeerCertificate")) == 1

    for _ in range(2):
        fetch(port, pki.ec.cert)

    assert len(instrumented.events("SSLConnectionDetails")) == 2
    assert len(instrumented.events("SSLPeerCertificate")) == 2


def test_distinct_peers_are_not_deduplicated(instrumented, tls_server, pki):
    first, second = tls_server(pki.ec), tls_server(pki.rsa)
    fetch(first, pki.ec.cert)
    fetch(second, pki.rsa.cert)

    ports = {event["peerPort"] for event in instrumented.events("SSLConnectionDetails")}
    assert ports == {first, second}


def test_event_cap_per_window(instrumented, tls_server, pki):
    instrumented.inventory.cap = 2
    for _ in range(4):
        fetch(tls_server(pki.ec), pki.ec.cert)

    assert len(instrumented.events("SSLConnectionDetails")) == 2
    assert len(instrumented.events("SSLPeerCertificate")) == 2


def test_default_cap_is_1000():
    assert stdlib_ssl.MAX_EVENTS_PER_WINDOW == 1000
    assert stdlib_ssl.WINDOW_SECONDS == 5.0


def test_string_values_are_capped(instrumented, monkeypatch):
    recorded = []
    monkeypatch.setattr(stdlib_ssl, "record_custom_event", lambda *args, **kwargs: recorded.append(args))
    long_host = "h" * 6000
    instrumented.inventory.observe(
        SimpleNamespace(
            cipher=lambda: ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256),
            version=lambda: "TLSv1.3",
            server_hostname=long_host,
            getpeername=lambda: (HOST, 443),
            getpeercert=lambda binary_form=False: b"" if binary_form else {},
            get_unverified_chain=lambda: [],
        )
    )
    instrumented.inventory.flush()

    (event_type, attributes) = recorded[0]
    assert event_type == "SSLConnectionDetails"
    assert len(attributes["peerHostName"]) == 4096


def test_disabled_installs_nothing(tls_settings, monkeypatch):
    originals = {cls: cls.__dict__["do_handshake"] for cls in (ssl.SSLSocket, ssl.SSLObject)}
    monkeypatch.setattr(stdlib_ssl, "_inventory", None)
    monkeypatch.setattr(tls_settings.global_settings.tls_instrumentation, "enabled", False)

    stdlib_ssl.instrument_ssl(ssl)

    assert stdlib_ssl._inventory is None
    for cls, original in originals.items():
        assert cls.__dict__["do_handshake"] is original


def test_disabled_records_nothing(tls_settings, tls_server, pki, monkeypatch):
    from testing_support.fixtures import core_application_stats_engine

    monkeypatch.setattr(stdlib_ssl, "_inventory", None)
    monkeypatch.setattr(tls_settings.global_settings.tls_instrumentation, "enabled", False)
    stats = core_application_stats_engine(None)
    stats.reset_stats(stats.settings)

    stdlib_ssl.instrument_ssl(ssl)
    fetch(tls_server(pki.ec), pki.ec.cert)

    assert stats.custom_events.num_samples == 0


def test_ssl_hook_is_registered(monkeypatch):
    registered = []
    monkeypatch.setattr(newrelic.config, "_process_module_definition", lambda *args: registered.append(args))
    newrelic.config._process_module_builtin_defaults()

    assert ("ssl", "newrelic.hooks.stdlib_ssl", "instrument_ssl") in registered


def test_high_security_records_nothing(instrumented, tls_server, pki, monkeypatch):
    monkeypatch.setattr(instrumented.settings.global_settings, "high_security", True)
    fetch(tls_server(pki.ec), pki.ec.cert)

    assert instrumented.inventory._pending == []
    assert instrumented.events("SSLConnectionDetails") == []


def test_high_security_at_flush_records_nothing(instrumented, tls_server, pki, monkeypatch):
    fetch(tls_server(pki.ec), pki.ec.cert)
    monkeypatch.setattr(instrumented.settings.app_settings, "high_security", True)

    assert instrumented.events("SSLConnectionDetails") == []
    assert instrumented.events("SSLPeerCertificate") == []


def test_custom_events_disabled_records_nothing(instrumented, tls_server, pki, monkeypatch):
    monkeypatch.setattr(instrumented.settings.global_settings.custom_insights_events, "enabled", False)
    fetch(tls_server(pki.ec), pki.ec.cert)

    assert instrumented.inventory._pending == []


def test_collect_custom_events_false_at_flush_records_nothing(instrumented, tls_server, pki, monkeypatch):
    fetch(tls_server(pki.ec), pki.ec.cert)
    monkeypatch.setattr(instrumented.settings.app_settings, "collect_custom_events", False)

    assert instrumented.events("SSLConnectionDetails") == []


def test_observe_failure_does_not_break_connection(instrumented, tls_server, pki, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(instrumented.inventory, "observe", explode)

    assert fetch(tls_server(pki.ec), pki.ec.cert) == b"ok"


def test_recording_failure_does_not_raise(instrumented, tls_server, pki, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(stdlib_ssl, "record_custom_event", explode)
    assert fetch(tls_server(pki.ec), pki.ec.cert) == b"ok"

    instrumented.inventory.flush()


def test_unparseable_certificate_still_records_connection(instrumented, tls_server, pki, monkeypatch):
    def explode(*args, **kwargs):
        raise ValueError("bad certificate")

    monkeypatch.setattr(stdlib_ssl, "_fields_from_der", explode)
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert "principalName" not in connection
    assert instrumented.events("SSLPeerCertificate") == []


def test_without_cryptography_records_stdlib_fields(instrumented, tls_server, pki, monkeypatch):
    monkeypatch.setattr(stdlib_ssl, "_cryptography_x509", lambda: None)
    fetch(tls_server(pki.multi), pki.multi.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert connection["principalName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["principalName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["issuerName"] == "CN=localhost,O=Probe Test,C=US"
    assert certificate["serialNumber"] == "abc"
    assert certificate["expiresEpochMillis"] == int(pki.multi.x509.not_valid_after_utc.timestamp() * 1000)
    assert "keyAlgorithm" not in certificate
    assert "keySize" not in certificate
    assert "signatureAlgorithm" not in certificate


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.filterwarnings("ignore:This process:DeprecationWarning")
def test_fork_resets_inventory(instrumented, tls_server, pki):
    fetch(tls_server(pki.ec), pki.ec.cert)
    assert instrumented.inventory._pending

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            clean = (
                instrumented.inventory._pending == []
                and instrumented.inventory._seen == set()
                and instrumented.inventory._thread is None
                and instrumented.inventory._lock.acquire(blocking=False)
            )
            os.write(write_fd, b"1" if clean else b"0")
        finally:
            os._exit(0)

    os.close(write_fd)
    result = os.read(read_fd, 1)
    os.close(read_fd)
    os.waitpid(pid, 0)
    assert result == b"1"


def test_window_thread_flushes_and_exits(instrumented, tls_server, pki):
    instrumented.inventory.window = 0.05
    fetch(tls_server(pki.ec), pki.ec.cert)
    thread = instrumented.inventory._thread
    assert thread is not None
    assert thread.daemon

    deadline = time.time() + 5
    while instrumented.inventory._thread is not None and time.time() < deadline:
        time.sleep(0.05)

    assert instrumented.inventory._thread is None
    assert instrumented.stats.custom_events.num_samples == 2
