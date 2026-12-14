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
import builtins
import http.client
import os
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509

import newrelic.config
from newrelic.api.application import application_instance
from newrelic.hooks import external_ssl

HOST = "127.0.0.1"
PEER = {"language": "python"}


def disable_cryptography(monkeypatch):
    monkeypatch.setattr(external_ssl, "_x509", None)
    monkeypatch.setattr(external_ssl, "_x509_checked", True)


def wait_for(condition, timeout=10):
    deadline = time.time() + timeout
    while not condition() and time.time() < deadline:
        time.sleep(0.01)
    return condition()


def fetch(port, cafile):
    context = ssl.create_default_context(cafile=cafile)
    with urllib.request.urlopen(f"https://{HOST}:{port}/", context=context, timeout=10) as response:
        return response.read()


def fetch_as(port, cafile, server_hostname):
    context = ssl.create_default_context(cafile=cafile)
    context.check_hostname = False
    with socket.create_connection((HOST, port), timeout=10) as sock:
        with context.wrap_socket(sock, server_hostname=server_hostname):
            pass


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


def test_chain_records_each_certificate(instrumented, tls_server, pki):
    fetch(tls_server(pki.chain), pki.chain.ca_cert)

    certificates = sorted(instrumented.events("SSLPeerCertificate"), key=lambda event: event["sequence"])
    assert [event["sequence"] for event in certificates] == [0, 1]
    assert [event["principalName"] for event in certificates] == ["CN=localhost", "CN=Test CA"]
    assert certificates[0]["issuerName"] == "CN=Test CA"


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


def test_repeat_connections_are_deduplicated_for_an_hour(instrumented, tls_server, pki):
    now = [1000.0]
    instrumented.inventory.clock = lambda: now[0]
    instrumented.inventory._hour_start = now[0]
    port = tls_server(pki.ec)
    for _ in range(3):
        fetch(port, pki.ec.cert)

    assert len(instrumented.events("SSLConnectionDetails")) == 1
    assert len(instrumented.events("SSLPeerCertificate")) == 1

    now[0] += 3000
    fetch(port, pki.ec.cert)
    assert len(instrumented.events("SSLConnectionDetails")) == 0

    now[0] += 700
    fetch(port, pki.ec.cert)
    assert len(instrumented.events("SSLConnectionDetails")) == 1
    assert len(instrumented.events("SSLPeerCertificate")) == 1


def test_distinct_peers_are_not_deduplicated(instrumented, tls_server, pki):
    first, second = tls_server(pki.ec), tls_server(pki.rsa)
    fetch(first, pki.ec.cert)
    fetch(second, pki.rsa.cert)

    ports = {event["peerPort"] for event in instrumented.events("SSLConnectionDetails")}
    assert ports == {first, second}


def test_event_cap_per_hour(instrumented, tls_server, pki):
    now = [1000.0]
    instrumented.inventory.clock = lambda: now[0]
    instrumented.inventory._hour_start = now[0]
    instrumented.inventory.cap = 2
    for _ in range(4):
        fetch(tls_server(pki.ec), pki.ec.cert)

    assert len(instrumented.events("SSLConnectionDetails")) == 2
    assert len(instrumented.events("SSLPeerCertificate")) == 2

    now[0] += 3601
    fetch(tls_server(pki.ec), pki.ec.cert)
    assert len(instrumented.events("SSLConnectionDetails")) == 1


def test_default_limits():
    assert external_ssl.MAX_EVENTS_PER_HOUR == 100
    assert external_ssl.DEDUP_SECONDS == 3600.0


def test_long_subject_survives_intact(instrumented, tls_server, pki):
    fetch(tls_server(pki.long), pki.long.cert)

    expected = pki.long.x509.subject.rfc4514_string()
    assert 255 < len(expected) < 4095
    (connection,) = instrumented.events("SSLConnectionDetails")
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert connection["principalName"] == expected
    assert certificate["principalName"] == expected


@pytest.mark.parametrize("excluded", ["setting", "redirect", "trace_observer"])
def test_agent_traffic_is_excluded(instrumented, tls_server, pki, monkeypatch, excluded):
    port = tls_server(pki.ec)
    global_settings = instrumented.settings.global_settings
    if excluded == "setting":
        monkeypatch.setattr(global_settings, "host", "collector.example.test")
    elif excluded == "redirect":
        session = application_instance()._agent.application(application_instance().name)._active_session
        monkeypatch.setattr(session._protocol.client, "_host", "collector.example.test")
    else:
        monkeypatch.setattr(global_settings.infinite_tracing, "_trace_observer_host", "collector.example.test")

    monkeypatch.setattr(external_ssl, "_agent_hosts_cache", (0.0, frozenset()))
    fetch_as(port, pki.ec.cert, "collector.example.test")
    assert instrumented.events("SSLConnectionDetails") == []

    fetch_as(port, pki.ec.cert, "other.example.test")
    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["peerHostName"] == "other.example.test"


def test_real_path_from_environment(tmp_path):
    script = (
        "import ssl\n"
        "import newrelic.agent\n"
        "newrelic.agent.initialize()\n"
        "import ssl\n"
        "print(hasattr(ssl.SSLSocket.__dict__['do_handshake'], '__wrapped__'), "
        "hasattr(ssl.SSLObject.__dict__['do_handshake'], '__wrapped__'))\n"
    )
    root = str(Path(__file__).resolve().parents[2])

    def run(value):
        env = {**os.environ, "PYTHONPATH": root, "NEW_RELIC_LICENSE_KEY": "x" * 40, "NEW_RELIC_DEVELOPER_MODE": "true"}
        env.pop("NEW_RELIC_TLS_INSTRUMENTATION_ENABLED", None)
        if value is not None:
            env["NEW_RELIC_TLS_INSTRUMENTATION_ENABLED"] = value
        return subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        ).stdout.split()

    assert run("true") == ["True", "True"]
    assert run(None) == ["False", "False"]


def test_disabled_installs_nothing(tls_settings, monkeypatch):
    originals = {cls: cls.__dict__["do_handshake"] for cls in (ssl.SSLSocket, ssl.SSLObject)}
    monkeypatch.setattr(external_ssl, "_inventory", None)
    monkeypatch.setattr(tls_settings.global_settings.tls_instrumentation, "enabled", False)

    external_ssl.instrument_ssl(ssl)

    assert external_ssl._inventory is None
    for cls, original in originals.items():
        assert cls.__dict__["do_handshake"] is original


def test_disabled_records_nothing(tls_settings, tls_server, pki, monkeypatch):
    from testing_support.fixtures import core_application_stats_engine

    monkeypatch.setattr(external_ssl, "_inventory", None)
    monkeypatch.setattr(tls_settings.global_settings.tls_instrumentation, "enabled", False)
    stats = core_application_stats_engine(None)
    stats.reset_stats(stats.settings)

    external_ssl.instrument_ssl(ssl)
    fetch(tls_server(pki.ec), pki.ec.cert)

    assert stats.custom_events.num_samples == 0


def test_ssl_hook_is_registered(monkeypatch):
    registered = []
    monkeypatch.setattr(newrelic.config, "_process_module_definition", lambda *args: registered.append(args))
    newrelic.config._process_module_builtin_defaults()

    assert ("ssl", "newrelic.hooks.external_ssl", "instrument_ssl") in registered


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

    monkeypatch.setattr(external_ssl, "record_custom_event", explode)
    assert fetch(tls_server(pki.ec), pki.ec.cert) == b"ok"

    instrumented.inventory.flush()


def test_unparseable_certificate_still_records_connection(instrumented, tls_server, pki, monkeypatch):
    def explode(*args, **kwargs):
        raise ValueError("bad certificate")

    monkeypatch.setattr(external_ssl, "_fields_from_der", explode)
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["principalName"] == "CN=localhost"
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["principalName"] == "CN=localhost"


def test_unparseable_certificate_without_stdlib_data_records_connection_only(
    instrumented, tls_server, pki, monkeypatch
):
    def explode(*args, **kwargs):
        raise ValueError("bad certificate")

    monkeypatch.setattr(external_ssl, "_fields_from_der", explode)
    monkeypatch.setattr(external_ssl, "_fields_from_stdlib_dict", explode)
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert "principalName" not in connection
    assert instrumented.events("SSLPeerCertificate") == []


def test_without_cryptography_records_stdlib_fields(instrumented, tls_server, pki, monkeypatch):
    disable_cryptography(monkeypatch)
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


def test_without_cryptography_and_unverified_peer_records_no_certificates(instrumented, tls_server, pki, monkeypatch):
    disable_cryptography(monkeypatch)
    port = tls_server(pki.ec)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((HOST, port), timeout=10) as sock, context.wrap_socket(sock):
        pass

    assert len(instrumented.events("SSLConnectionDetails")) == 1
    assert instrumented.events("SSLPeerCertificate") == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.filterwarnings("ignore:This process:DeprecationWarning")
def test_forked_child_drops_inherited_state(instrumented, tls_server, pki):
    fetch(tls_server(pki.ec), pki.ec.cert)
    assert instrumented.inventory._pending

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            instrumented.inventory.flush()
            clean = (
                instrumented.inventory._pending == []
                and instrumented.inventory._seen == {}
                and instrumented.inventory._thread is None
                and instrumented.stats.custom_events.num_samples == 0
            )
            os.write(write_fd, b"1" if clean else b"0")
        finally:
            os._exit(0)

    os.close(write_fd)
    ready, _, _ = select.select([read_fd], [], [], 15)
    result = os.read(read_fd, 1) if ready else b"timeout"
    os.close(read_fd)
    if not ready:
        os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    assert result == b"1"


def test_pid_change_resets_state_with_a_fresh_lock(instrumented, tls_server, pki):
    inventory = instrumented.inventory
    port = tls_server(pki.ec)
    fetch(port, pki.ec.cert)
    assert inventory._pending

    inherited_lock = inventory._lock
    inherited_lock.acquire()
    inventory._pid += 1

    # An inherited lock that was held across the fork would deadlock here, so don't wait on it forever.
    fetcher = threading.Thread(target=fetch, args=(port, pki.ec.cert), daemon=True)
    fetcher.start()
    fetcher.join(15)
    assert not fetcher.is_alive(), "the handshake blocked on the inherited lock"

    assert inventory._lock is not inherited_lock
    assert inventory._pid == os.getpid()
    assert len(inventory._pending) == 1
    assert len(instrumented.events("SSLConnectionDetails")) == 1


@pytest.fixture
def inactive_application(instrumented, monkeypatch):
    state = {"active": False}
    monkeypatch.setattr(type(application_instance()), "active", property(lambda self: state["active"]))
    instrumented.state = state
    return instrumented


def test_events_are_kept_until_the_application_is_active(inactive_application, tls_server, pki):
    instrumented = inactive_application
    fetch(tls_server(pki.ec), pki.ec.cert)

    assert instrumented.inventory.flush() is False
    assert len(instrumented.inventory._pending) == 1
    assert instrumented.stats.custom_events.num_samples == 0

    instrumented.state["active"] = True
    assert instrumented.inventory.flush() is True
    assert instrumented.inventory._pending == []
    assert instrumented.stats.custom_events.num_samples == 2


def test_kept_events_are_capped_and_not_duplicated_on_retry(inactive_application, tls_server, pki):
    instrumented = inactive_application
    instrumented.inventory.cap = 2
    for index in range(4):
        fetch_as(tls_server(pki.ec), pki.ec.cert, f"host{index}.example.test")

    assert len(instrumented.inventory._pending) == 2
    instrumented.inventory.flush()
    instrumented.inventory.flush()
    assert len(instrumented.inventory._pending) == 2


def test_retry_backs_off_while_the_application_is_inactive(instrumented, tls_server, pki, monkeypatch):
    inventory = instrumented.inventory
    inventory.delay = 1.0
    fetch(tls_server(pki.ec), pki.ec.cert)

    waits = []
    results = iter([False, False, False, False, False, False, False, True])

    def fake_sleep(seconds):
        waits.append(seconds)

    def fake_flush():
        handed_over = next(results)
        if handed_over:
            inventory._pending = []
        return handed_over

    monkeypatch.setattr(external_ssl.time, "sleep", fake_sleep)
    monkeypatch.setattr(inventory, "flush", fake_flush)
    inventory._run()

    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]


def test_window_thread_flushes_and_exits(instrumented, tls_server, pki):
    instrumented.inventory.delay = 0.05
    fetch(tls_server(pki.ec), pki.ec.cert)
    thread = instrumented.inventory._thread
    assert thread is not None
    assert thread.daemon

    deadline = time.time() + 5
    while instrumented.inventory._thread is not None and time.time() < deadline:
        time.sleep(0.05)

    assert instrumented.inventory._thread is None
    assert instrumented.stats.custom_events.num_samples == 2


def test_fallback_names_match_cryptography_names(instrumented, tls_server, pki, monkeypatch):
    port = tls_server(pki.multi)
    fetch(port, pki.multi.cert)
    (with_cryptography,) = instrumented.events("SSLPeerCertificate")

    disable_cryptography(monkeypatch)
    instrumented.inventory.reset()
    fetch(port, pki.multi.cert)
    (without_cryptography,) = instrumented.events("SSLPeerCertificate")

    assert without_cryptography["principalName"] == with_cryptography["principalName"]
    assert without_cryptography["issuerName"] == with_cryptography["issuerName"]


def test_fallback_writes_dotted_oids_like_cryptography(instrumented, tls_server, pki, monkeypatch):
    port = tls_server(pki.extra_attributes)
    fetch(port, pki.extra_attributes.cert)
    (with_cryptography,) = instrumented.events("SSLPeerCertificate")
    assert with_cryptography["principalName"] == "CN=localhost,2.5.4.12=Engineer,2.5.4.42=Ada"

    disable_cryptography(monkeypatch)
    instrumented.inventory.reset()
    fetch(port, pki.extra_attributes.cert)
    (without_cryptography,) = instrumented.events("SSLPeerCertificate")

    assert without_cryptography["principalName"] == with_cryptography["principalName"]


@pytest.mark.filterwarnings("ignore:DSA is deprecated")
def test_key_size_is_only_set_for_rsa_and_ec():
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed25519, rsa

    assert external_ssl._key_info(rsa.generate_private_key(65537, 2048).public_key()) == ("RSA", 2048)
    assert external_ssl._key_info(ec.generate_private_key(ec.SECP384R1()).public_key()) == ("EC", 384)
    assert external_ssl._key_info(dsa.generate_private_key(2048).public_key()) == ("DSA", None)
    assert external_ssl._key_info(ed25519.Ed25519PrivateKey.generate().public_key()) == ("Ed25519", None)


@pytest.mark.parametrize(
    "rdns,expected",
    [
        ((((("emailAddress", "a@example.test"),), (("commonName", "x"),))), "CN=x,emailAddress=a@example.test"),
        ((((("commonName", "a"), ("organizationalUnitName", "b")),)), "CN=a+OU=b"),
        ((((("commonName", "caf\u00e9"),),)), "CN=caf\u00e9"),
        ((((("commonName", "a,b"),),)), "CN=a\\,b"),
        ((((("givenName", "Ada"),), (("title", "Dr"),))), "2.5.4.12=Dr,2.5.4.42=Ada"),
        ((((("1.2.3.4.5", "v"),),)), "1.2.3.4.5=v"),
    ],
)
def test_fallback_dn_formatting(rdns, expected):
    assert external_ssl._dn_text(rdns) == expected


GOLDEN_CERT = Path(__file__).parent / "golden-dn-cert.pem"
GOLDEN_NAME = "OU=Dept+CN=localhost,O=Caf\u00e9,emailAddress=a@x.test,C=US"


def test_golden_name_with_cryptography():
    der = ssl.PEM_cert_to_DER_cert(GOLDEN_CERT.read_text())
    assert external_ssl._fields_from_der(x509, der)["principalName"] == GOLDEN_NAME


def test_golden_name_with_fallback():
    info = ssl._ssl._test_decode_cert(str(GOLDEN_CERT))
    assert external_ssl._dn_text(info["subject"]) == GOLDEN_NAME


def test_golden_name_through_agent_hooks(instrumented, monkeypatch):
    der = ssl.PEM_cert_to_DER_cert(GOLDEN_CERT.read_text())
    recorded = []
    monkeypatch.setattr(external_ssl, "record_custom_event", lambda *args, **kwargs: recorded.append(args))
    instrumented.inventory._pending.append((HOST, 443, "TLSv1.3", "TLS_AES_256_GCM_SHA384", [der], None, None))
    instrumented.inventory.flush()

    assert {attributes["principalName"] for _, attributes in recorded} == {GOLDEN_NAME}


def test_lowered_max_attribute_value_is_respected(instrumented, monkeypatch):
    from newrelic.core.custom_event import create_custom_event

    settings = instrumented.settings.app_settings
    value = "x" * 1000
    monkeypatch.setattr(settings.custom_insights_events, "max_attribute_value", 100)
    assert (
        len(
            create_custom_event("SSLConnectionDetails", {"principalName": value}, settings=settings)[1]["principalName"]
        )
        == 100
    )
    monkeypatch.setattr(settings.custom_insights_events, "max_attribute_value", 255)
    assert (
        len(
            create_custom_event("SSLConnectionDetails", {"principalName": value}, settings=settings)[1]["principalName"]
        )
        == 1000
    )
    assert (
        len(create_custom_event("OtherEvent", {"principalName": value}, settings=settings)[1]["principalName"]) == 255
    )


def test_user_events_with_tls_names_keep_the_default_limit_when_disabled(instrumented, monkeypatch):
    from newrelic.core.custom_event import create_custom_event

    settings = instrumented.settings.app_settings
    monkeypatch.setattr(settings.tls_instrumentation, "enabled", False)
    event = create_custom_event("SSLPeerCertificate", {"principalName": "x" * 1000}, settings=settings)
    assert len(event[1]["principalName"]) == 255


@pytest.mark.parametrize("limit", [256, 300, 4094])
def test_raised_max_attribute_value_is_not_overridden(instrumented, monkeypatch, limit):
    from newrelic.core.custom_event import create_custom_event

    settings = instrumented.settings.app_settings
    monkeypatch.setattr(settings.custom_insights_events, "max_attribute_value", limit)
    event = create_custom_event("SSLConnectionDetails", {"principalName": "x" * 5000}, settings=settings)
    assert len(event[1]["principalName"]) == limit


def test_pending_events_flush_before_agent_shutdown(instrumented, tls_server, pki):
    from newrelic.core.agent import Agent

    assert hasattr(Agent.__dict__["shutdown_agent"], "__wrapped__")
    fetch(tls_server(pki.ec), pki.ec.cert)
    assert instrumented.stats.custom_events.num_samples == 0

    order = []

    def fake_shutdown():
        order.append(instrumented.stats.custom_events.num_samples)

    external_ssl._flush_before_shutdown(fake_shutdown, None, (), {})
    assert order == [2]


def test_nothing_is_parsed_once_both_caps_are_reached(instrumented, tls_server, pki, monkeypatch):
    instrumented.inventory.cap = 1
    fetch(tls_server(pki.ec), pki.ec.cert)
    instrumented.events("SSLConnectionDetails")

    def explode(*args, **kwargs):
        raise AssertionError("parsed after caps were reached")

    monkeypatch.setattr(external_ssl, "_peer", explode)
    instrumented.inventory.observe(SimpleNamespace())
    assert instrumented.inventory._exhausted()


def test_agent_hosts_are_cached(instrumented, monkeypatch):
    calls = []
    monkeypatch.setattr(external_ssl, "_compute_agent_hosts", lambda: calls.append(1) or {"a.test"})
    monkeypatch.setattr(external_ssl, "_agent_hosts_cache", (0.0, frozenset()))

    assert external_ssl._agent_hosts() == {"a.test"}
    assert external_ssl._agent_hosts() == {"a.test"}
    assert calls == [1]


def test_agent_http_client_is_excluded_by_context_before_a_session_exists(instrumented, tls_server, pki, monkeypatch):
    from newrelic.common.agent_http import HttpClient

    monkeypatch.setattr(external_ssl, "_compute_agent_hosts", set)
    monkeypatch.setattr(external_ssl, "_agent_hosts_cache", (0.0, frozenset()))
    port = tls_server(pki.ec)

    client = HttpClient(HOST, port=port, ca_bundle_path=pki.ec.cert)
    status, _ = client.send_request(method="GET", path="/")
    client.close_connection()

    assert status == 200
    assert instrumented.events("SSLConnectionDetails") == []
    assert instrumented.events("SSLPeerCertificate") == []

    fetch(port, pki.ec.cert)
    assert len(instrumented.events("SSLConnectionDetails")) == 1


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("prime256v1", "secp256r1"),
        ("secp256r1", "secp256r1"),
        ("P-384", "secp384r1"),
        ("secp521r1", "secp521r1"),
        ("X25519", "x25519"),
        ("x448", "x448"),
        ("X25519MLKEM768", "X25519MLKEM768"),
        ("SecP256r1MLKEM768", "SecP256r1MLKEM768"),
        ("SecP384r1MLKEM1024", "SecP384r1MLKEM1024"),
        ("ffdhe2048", None),
        ("", None),
        ("NONE", None),
        (None, None),
        (b"x25519", None),
    ],
)
def test_key_exchange_group_names(reported, expected):
    assert external_ssl._key_exchange_group(SimpleNamespace(group=lambda: reported)) == expected


def test_key_exchange_group_is_omitted_when_unavailable_or_failing():
    def fail():
        raise ssl.SSLError("no group")

    assert external_ssl._key_exchange_group(SimpleNamespace()) is None
    assert external_ssl._key_exchange_group(SimpleNamespace(group=fail)) is None


@pytest.mark.skipif(not hasattr(ssl.SSLSocket, "group"), reason="ssl group() needs Python 3.15")
def test_key_exchange_group_recorded_from_a_real_handshake(instrumented, tls_server, pki):
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["keyExchangeGroup"] in external_ssl._GROUP_NAMES.values()


def test_reported_key_exchange_group_reaches_the_event(instrumented, tls_server, pki, monkeypatch):
    monkeypatch.setattr(external_ssl, "_key_exchange_group", lambda sslobj: "x25519")
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = instrumented.events("SSLConnectionDetails")
    assert connection["keyExchangeGroup"] == "x25519"


@pytest.fixture
def thread_errors(monkeypatch):
    errors = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    return errors


def test_flush_thread_survives_an_exception(instrumented, tls_server, pki, monkeypatch, thread_errors, capfd):
    inventory = instrumented.inventory
    inventory.delay = 0.01
    working = external_ssl.application_instance

    def explode(*args, **kwargs):
        raise RuntimeError("no application")

    monkeypatch.setattr(external_ssl, "application_instance", explode)
    port = tls_server(pki.ec)
    fetch(port, pki.ec.cert)

    assert wait_for(lambda: inventory._thread is None), "the failed flush thread is still registered"
    assert len(inventory._pending) == 1
    assert thread_errors == []
    assert "Traceback" not in capfd.readouterr().err

    monkeypatch.setattr(external_ssl, "application_instance", working)
    fetch_as(port, pki.ec.cert, "second.example.test")

    assert wait_for(lambda: inventory._thread is None and not inventory._pending), "a new flush thread did not finish"
    assert thread_errors == []
    assert len(instrumented.events("SSLConnectionDetails")) == 2


def test_flush_thread_logs_a_failure_once(instrumented, tls_server, pki, monkeypatch, thread_errors, caplog):
    inventory = instrumented.inventory
    inventory.delay = 0.01

    def explode(*args, **kwargs):
        raise RuntimeError("no application")

    monkeypatch.setattr(external_ssl, "application_instance", explode)
    port = tls_server(pki.ec)
    with caplog.at_level("DEBUG", logger=external_ssl._logger.name):
        for index in range(3):
            fetch_as(port, pki.ec.cert, f"host{index}.example.test")
            assert wait_for(lambda: inventory._thread is None)

    assert len([r for r in caplog.records if r.name == external_ssl._logger.name]) == 1
    assert thread_errors == []


def events_under_error_warnings(instrumented, event_type):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return instrumented.events(event_type)


@pytest.mark.parametrize("label", ["ed25519", "ed448", "huge_name"])
def test_library_warnings_do_not_drop_certificate_data(instrumented, tls_server, pki, label):
    entry = getattr(pki, label)
    fetch(tls_server(entry), entry.cert)

    (connection,) = events_under_error_warnings(instrumented, "SSLConnectionDetails")
    assert connection["principalName"].startswith("CN=")
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["principalName"] == connection["principalName"]
    if label != "huge_name":
        assert certificate["keyAlgorithm"] == {"ed25519": "Ed25519", "ed448": "Ed448"}[label]
        assert "keySize" not in certificate


def test_warning_raised_while_parsing_does_not_drop_the_certificate(instrumented, tls_server, pki, monkeypatch):
    real = external_ssl._key_info

    def warns(key):
        warnings.warn("a library warning", UserWarning, stacklevel=2)
        return real(key)

    monkeypatch.setattr(external_ssl, "_key_info", warns)
    fetch(tls_server(pki.ec), pki.ec.cert)

    (connection,) = events_under_error_warnings(instrumented, "SSLConnectionDetails")
    assert connection["principalName"] == "CN=localhost"
    (certificate,) = instrumented.events("SSLPeerCertificate")
    assert certificate["principalName"] == "CN=localhost"
    assert certificate["sequence"] == 0


def test_parsing_leaves_the_application_warning_filters_alone(instrumented, tls_server, pki):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        filters = list(warnings.filters)
        fetch(tls_server(pki.ec), pki.ec.cert)
        instrumented.events("SSLConnectionDetails")
        assert warnings.filters == filters


@pytest.mark.parametrize("failure", [ImportError("broken wheel"), OSError("ABI mismatch"), RuntimeError("init failed")])
def test_unimportable_cryptography_falls_back_to_the_stdlib(
    instrumented, tls_server, pki, monkeypatch, caplog, failure
):
    real_import = builtins.__import__

    def failing_import(name, namespace=None, *args, **kwargs):
        if name.split(".")[0] == "cryptography" and (namespace or {}).get("__name__") == external_ssl.__name__:
            raise failure
        return real_import(name, namespace, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing_import)
    port = tls_server(pki.multi)
    with caplog.at_level("DEBUG", logger=external_ssl._logger.name):
        fetch(port, pki.multi.cert)
        fetch_as(port, pki.multi.cert, "second.example.test")
        connections = instrumented.events("SSLConnectionDetails")
        certificates = instrumented.events("SSLPeerCertificate")

    assert [c["principalName"] for c in connections] == ["CN=localhost,O=Probe Test,C=US"] * 2
    assert [c["serialNumber"] for c in certificates] == ["abc"] * 2
    assert "keyAlgorithm" not in certificates[0]
    assert len([r for r in caplog.records if "cryptography" in r.getMessage()]) == 1


def test_cryptography_is_imported_on_first_use(instrumented, tls_server, pki):
    assert external_ssl._x509_checked is False

    fetch(tls_server(pki.ec), pki.ec.cert)
    assert external_ssl._x509_checked is False
    instrumented.events("SSLConnectionDetails")

    assert external_ssl._x509_checked is True
    assert external_ssl._x509 is x509
