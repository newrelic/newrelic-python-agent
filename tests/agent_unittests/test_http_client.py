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

import base64
import json
import re
import ssl
import sys
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import testing_support.certs as testing_certs
from testing_support.mock_external_http_server import MockExternalHTTPServer

from newrelic.common import certs
from newrelic.common.agent_http import (
    ApplicationModeClient,
    DeveloperModeClient,
    HttpClient,
    InsecureHttpClient,
    ServerlessModeClient,
)
from newrelic.common.encoding_utils import ensure_str
from newrelic.common.object_names import callable_name
from newrelic.core.internal_metrics import InternalTraceContext
from newrelic.core.stats_engine import CustomMetrics
from newrelic.network.exceptions import NetworkInterfaceException
from newrelic.packages.urllib3.util import Url

CERT_PATH = testing_certs.where()

CERT_BUNDLE_METRIC = "Supportability/Python/Certificate/BundleRequired"


def echo_full_request(self):
    self.server.connections.append(self.connection)
    request_line = str(self.requestline)
    headers = list(self.headers.items())

    content_length = int(self.headers.get("Content-Length", 0))
    if content_length:
        body = self.rfile.read(content_length).hex()
    else:
        body = ""

    payload = [request_line, headers, body]
    payload = json.dumps(payload).encode("utf-8")

    self.send_response(200)
    self.end_headers()
    self.wfile.write(payload)


def decode_payload(data):
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    payload = json.loads(data)
    payload[2] = bytes.fromhex(payload[2])  # Convert body back to bytes
    return payload


@pytest.fixture
def set_system_cert_paths(monkeypatch):
    """Point the system default cafile/capath at the given paths."""
    # On Windows, load_default_certs() always loads the Windows cert stores on top of the
    # OpenSSL defaults. Disable them so only the given paths provide trusted certs.
    monkeypatch.setattr(ssl.SSLContext, "_windows_cert_stores", (), raising=False)

    def _set_system_cert_paths(cafile, capath=None):
        monkeypatch.setenv("SSL_CERT_FILE", str(cafile))
        if capath:
            monkeypatch.setenv("SSL_CERT_DIR", str(capath))
        else:
            monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    return _set_system_cert_paths


@pytest.fixture
def count_trust_loads(monkeypatch):
    """Record every call that parses certs into an SSLContext."""
    calls = []

    for name in ("load_default_certs", "load_verify_locations"):
        original = getattr(ssl.SSLContext, name)

        def _count_trust_loads(self, *args, _original=original, **kwargs):
            calls.append(self)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(ssl.SSLContext, name, _count_trust_loads)

    return calls


class InsecureServer(MockExternalHTTPServer):
    def __init__(self, handler=echo_full_request, port=None, *args, **kwargs):
        super(MockExternalHTTPServer, self).__init__(*args, **kwargs)
        self.port = port or self.get_open_port()

        def do_CONNECT(self):
            host_port = self.requestline.split(" ", 2)[1]
            self.server.connect_host, self.server.connect_port = host_port.split(":", 1)
            self.server.connect_headers = self.headers

            self.send_response(200)
            self.end_headers()
            self.close_connection = True

        handler = type(
            "ResponseHandler",
            (BaseHTTPRequestHandler, object),
            {"do_GET": handler, "do_POST": handler, "do_CONNECT": do_CONNECT},
        )
        self.httpd = HTTPServer(("localhost", self.port), handler)
        self.httpd.connections = []
        self.httpd.connect_host = None
        self.httpd.connect_port = None
        self.httpd.connect_headers = {}
        self.daemon = True

    def reset(self):
        self.httpd.connect_host = None
        self.httpd.connect_port = None
        self.httpd.connect_headers = {}


class SecureServer(InsecureServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(certfile=CERT_PATH, keyfile=CERT_PATH)
            self.httpd.socket = self.context.wrap_socket(
                sock=self.httpd.socket, server_side=True, do_handshake_on_connect=False
            )
        except (AttributeError, TypeError):
            self.httpd.socket = ssl.wrap_socket(
                self.httpd.socket,
                server_side=True,
                keyfile=CERT_PATH,
                certfile=CERT_PATH,
                do_handshake_on_connect=False,
            )


@pytest.fixture(scope="module")
def server():
    with SecureServer() as server:
        yield server


@pytest.fixture(scope="module")
def insecure_server():
    with InsecureServer() as server:
        yield server


@pytest.mark.parametrize(
    "scheme,host,port,username,password,expected",
    (
        (None, "host", 0, None, None, None),
        ("http", None, 8080, None, None, None),
        ("http", "host", 0, None, None, Url(scheme="http", host="host", port=None)),
        ("http", "host", 8080, None, None, Url(scheme="http", host="host", port=8080)),
        ("http", "https://host:8081", 8080, None, None, Url(scheme="https", host="host", port=8081)),
        (
            "http",
            "https://user:pass@host:8081",
            8080,
            None,
            None,
            Url(scheme="https", host="host", port=8081, auth="user:pass"),
        ),
        ("https", "host", 8081, "username", None, Url(scheme="https", auth="username", host="host", port=8081)),
        (
            "https",
            "host",
            8081,
            "username",
            "password",
            Url(scheme="https", auth="username:password", host="host", port=8081),
        ),
    ),
)
def test_proxy_parsing(scheme, host, port, username, password, expected):
    assert HttpClient._parse_proxy(scheme, host, port, username, password) == expected


@pytest.mark.parametrize("method", ("GET", "POST"))
def test_http_no_payload(server, method):
    with HttpClient("localhost", server.port, disable_certificate_validation=True) as client:
        connection = client._connection_attr
        status, data = client.send_request(method=method, headers={"foo": "bar"})

    assert status == 200
    request_line, headers, _payload = decode_payload(data)

    # Verify connection has been closed
    assert client._connection_attr is None
    assert connection.pool is None

    # Verify request line
    assert request_line.startswith(f"{method} /agent_listener/invoke_raw_method ")

    # Verify headers
    user_agent_header = ""
    foo_header = ""

    for key, value in headers:
        if key.lower() == "user-agent":
            user_agent_header = value
        if key.lower() == "foo":
            foo_header = value

    assert user_agent_header.startswith("NewRelic-PythonAgent/")
    assert foo_header == "bar"


@pytest.mark.parametrize("client_cls", (HttpClient, ApplicationModeClient))
def test_non_ok_response(client_cls, server):
    internal_metrics = CustomMetrics()

    with client_cls("localhost", server.port, disable_certificate_validation=True) as client:
        with InternalTraceContext(internal_metrics):
            status, _ = client.send_request(method="PUT")

    assert status != 200
    internal_metrics = dict(internal_metrics.metrics())

    if client_cls is ApplicationModeClient:
        assert internal_metrics == {
            "Supportability/Python/Collector/Failures": [1, 0, 0, 0, 0, 0],
            "Supportability/Python/Collector/Failures/direct": [1, 0, 0, 0, 0, 0],
            f"Supportability/Python/Collector/HTTPError/{status}": [1, 0, 0, 0, 0, 0],
        }
    else:
        assert not internal_metrics


def test_http_close_connection(server):
    client = HttpClient("localhost", server.port, disable_certificate_validation=True)

    status, _ = client.send_request()
    assert status == 200

    connection = client._connection_attr
    client.close_connection()
    assert client._connection_attr is None
    assert connection.pool is None

    # Verify that subsequent calls to close_connection don't crash
    client.close_connection()


def test_http_close_connection_in_context_manager():
    client = HttpClient("localhost", 1000)
    with client:
        client.close_connection()


@pytest.mark.parametrize(
    "client_cls,method,threshold",
    (
        (HttpClient, "gzip", 0),
        (HttpClient, "gzip", 100),
        (ApplicationModeClient, "gzip", 0),
        (ApplicationModeClient, "gzip", 100),
        (ApplicationModeClient, "deflate", 0),
        (ApplicationModeClient, "deflate", 100),
    ),
)
def test_http_payload_compression(server, client_cls, method, threshold):
    payload = b"*" * 20

    internal_metrics = CustomMetrics()

    with client_cls(
        "localhost",
        server.port,
        disable_certificate_validation=True,
        compression_method=method,
        compression_threshold=threshold,
    ) as client:
        with InternalTraceContext(internal_metrics):
            status, data = client.send_request(payload=payload, params={"method": "method1"})

    # Sending one additional request to valid metric aggregation for top level data usage supportability metrics
    with client_cls(
        "localhost",
        server.port,
        disable_certificate_validation=True,
        compression_method=method,
        compression_threshold=threshold,
    ) as client:
        with InternalTraceContext(internal_metrics):
            status, data = client.send_request(payload=payload, params={"method": "method2"})

    assert status == 200
    _request_line, headers, sent_payload = decode_payload(data)
    payload_byte_len = len(sent_payload)
    internal_metrics = dict(internal_metrics.metrics())
    if client_cls is ApplicationModeClient:
        assert internal_metrics["Supportability/Python/Collector/method1/Output/Bytes"][:2] == [1, len(payload)]
        assert internal_metrics["Supportability/Python/Collector/Output/Bytes"][:2] == [2, len(payload) * 2]

        if threshold < 20:
            # Verify compression time is recorded
            assert internal_metrics["Supportability/Python/Collector/method1/ZLIB/Compress"][0] == 1
            assert internal_metrics["Supportability/Python/Collector/method1/ZLIB/Compress"][1] > 0

            # Verify the compressed payload length is recorded
            assert internal_metrics["Supportability/Python/Collector/method1/ZLIB/Bytes"][:2] == [1, payload_byte_len]
            assert internal_metrics["Supportability/Python/Collector/ZLIB/Bytes"][:2] == [2, payload_byte_len * 2]

            assert len(internal_metrics) == 8
        else:
            # Verify no ZLIB compression metrics were sent
            assert len(internal_metrics) == 3
    else:
        assert not internal_metrics

    if threshold < 20:
        expected_content_encoding = method
        assert sent_payload != payload
        if method == "deflate":
            sent_payload = zlib.decompress(sent_payload)
        elif method == "gzip":
            decompressor = zlib.decompressobj(31)
            sent_payload = decompressor.decompress(sent_payload)
            sent_payload += decompressor.flush()
    else:
        expected_content_encoding = "Identity"

    for key, value in headers:
        if key.lower() == "content-encoding":
            content_encoding = value
            break
    else:
        raise AssertionError("Missing content-encoding header")

    assert content_encoding == expected_content_encoding
    assert sent_payload == payload


def test_cert_path(server):
    with HttpClient("localhost", server.port, ca_bundle_path=CERT_PATH) as client:
        client.send_request()


@pytest.mark.parametrize("system_certs_available", (True, False))
def test_default_cert_path(monkeypatch, system_certs_available):
    class DefaultVerifyPaths:
        cafile = None
        capath = None

        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(ssl, "DefaultVerifyPaths", DefaultVerifyPaths)  # No default capath files
    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", lambda self, *a, **k: None)  # Bypass system certs
    monkeypatch.setattr(ssl.SSLContext, "cert_store_stats", lambda self: {"x509": 1 if system_certs_available else 0})

    internal_metrics = CustomMetrics()
    with InternalTraceContext(internal_metrics):
        client = HttpClient("localhost", ca_bundle_path=None)

    context = client._connection_kwargs["ssl_context"]
    assert "ca_certs" not in client._connection_kwargs
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True

    metrics = dict(internal_metrics.metrics())
    if system_certs_available:
        assert CERT_BUNDLE_METRIC not in metrics
    else:
        assert metrics[CERT_BUNDLE_METRIC][-3:-1] == [1, 1]


def test_invalid_system_certificate_location_fallback(set_system_cert_paths, tmp_path):
    set_system_cert_paths(tmp_path / "missing.pem", tmp_path / "missing_dir")

    internal_metrics = CustomMetrics()
    with InternalTraceContext(internal_metrics):
        client = HttpClient("localhost")

    context = client._connection_kwargs["ssl_context"]
    assert "ca_certs" not in client._connection_kwargs
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.cert_store_stats()["x509"] > 0
    assert CERT_BUNDLE_METRIC in dict(internal_metrics.metrics())


@pytest.mark.parametrize("certificate_method", ("system_certs", "ca_bundle_file", "ca_bundle_dir"))
def test_ssl_context_reused_across_reconnect(
    server, set_system_cert_paths, count_trust_loads, tmp_path, certificate_method
):
    """
    Test that trusted certs are loaded once into a single SSL context that is reused across reconnects.
    Behavior described in https://github.com/newrelic/newrelic-python-agent/issues/1834
    """
    kwargs = {"disable_certificate_validation": True}
    if certificate_method == "system_certs":
        set_system_cert_paths(CERT_PATH, CERT_PATH.parent)
    elif certificate_method == "ca_bundle_file":
        kwargs["ca_bundle_path"] = CERT_PATH
    elif certificate_method == "ca_bundle_dir":
        kwargs["ca_bundle_path"] = CERT_PATH.parent
    else:
        raise NotImplementedError

    with HttpClient("localhost", server.port, **kwargs) as client:
        context = client._connection_kwargs["ssl_context"]
        assert "ca_certs" not in client._connection_kwargs
        assert "ca_cert_dir" not in client._connection_kwargs
        loads_at_init = len(count_trust_loads)
        assert loads_at_init >= 1

        assert client.send_request()[0] == 200
        client.close_connection()
        assert client._connection_attr is None

        assert client.send_request()[0] == 200
        assert client._connection_kwargs["ssl_context"] is context
        assert len(count_trust_loads) == loads_at_init


@pytest.mark.parametrize("auth", ((None, None), ("username", None), ("username", "password")))
def test_ssl_via_ssl_proxy(server, auth):
    proxy_user, proxy_pass = auth
    with HttpClient(
        "localhost",
        1,
        proxy_scheme="https",
        proxy_host="localhost",
        proxy_port=server.port,
        proxy_user=proxy_user,
        proxy_pass=proxy_pass,
        disable_certificate_validation=True,
    ) as client:
        status, data = client.send_request()

    assert status == 200
    request_line, headers, _payload = decode_payload(data)
    assert request_line.startswith("POST https://localhost:1/agent_listener/invoke_raw_method ")

    proxy_auth = None
    for key, value in headers:
        if key.lower() == "proxy-authorization":
            proxy_auth = value

    if proxy_user:
        auth_expected = proxy_user
        if proxy_pass:
            auth_expected = f"{auth_expected}:{proxy_pass}"
        auth_expected = f"Basic {base64.b64encode(auth_expected.encode('utf-8')).decode('utf-8')}"
        assert proxy_auth == auth_expected
    else:
        assert not proxy_auth

    assert server.httpd.connect_host is None


def test_non_ssl_via_ssl_proxy(server):
    with InsecureHttpClient(
        "localhost",
        1,
        proxy_scheme="https",
        proxy_host="localhost",
        proxy_port=server.port,
        disable_certificate_validation=True,
    ) as client:
        status, data = client.send_request()

    assert status == 200
    request_line, _headers, _payload = decode_payload(data)
    assert request_line.startswith("POST http://localhost:1/agent_listener/invoke_raw_method ")

    assert server.httpd.connect_host is None


def test_non_ssl_via_non_ssl_proxy(insecure_server):
    with InsecureHttpClient(
        "localhost", 1, proxy_scheme="http", proxy_host="localhost", proxy_port=insecure_server.port
    ) as client:
        status, data = client.send_request()

    assert status == 200
    request_line, _headers, _payload = decode_payload(data)
    assert request_line.startswith("POST http://localhost:1/agent_listener/invoke_raw_method ")

    assert insecure_server.httpd.connect_host is None


@pytest.mark.parametrize("auth", ((None, None), ("username", None), ("username", "password")))
def test_ssl_via_non_ssl_proxy(insecure_server, auth):
    proxy_user, proxy_pass = auth
    with HttpClient(
        "localhost",
        1,
        proxy_scheme="http",
        proxy_host="localhost",
        proxy_port=insecure_server.port,
        proxy_user=proxy_user,
        proxy_pass=proxy_pass,
        disable_certificate_validation=True,
    ) as client:
        try:
            client.send_request()
        except Exception:
            pass

    try:
        if proxy_user:
            auth_expected = proxy_user
            if proxy_pass:
                auth_expected = f"{auth_expected}:{proxy_pass}"
            auth_expected = f"Basic {base64.b64encode(auth_expected.encode('utf-8')).decode('utf-8')}"
            assert insecure_server.httpd.connect_headers["proxy-authorization"] == auth_expected
        else:
            assert "proxy-authorization" not in insecure_server.httpd.connect_headers
        assert insecure_server.httpd.connect_host == "localhost"
        assert insecure_server.httpd.connect_port == "1"
    finally:
        insecure_server.reset()


def test_max_payload_does_not_send(insecure_server):
    with InsecureHttpClient("localhost", insecure_server.port, max_payload_size_in_bytes=0) as client:
        status, data = client.send_request(payload=b"*")

    assert status == 413
    assert not data


@pytest.mark.parametrize(
    "method",
    (
        "preconnect",
        "connect",
        "agent_settings",
        "get_agent_commands",
        "agent_command_results",
        "metric_data",
        "analytic_event_data",
        "span_event_data",
        "error_event_data",
        "custom_event_data",
        "error_data",
        "transaction_sample_data",
        "sql_trace_data",
        "profile_data",
        "shutdown",
        "INVALID",
        None,
    ),
)
def test_developer_mode_client(method):
    params = {}
    with DeveloperModeClient("localhost", 1) as client:
        if method:
            params["method"] = method
        status, data = client.send_request(params=params)

    if not method or method == "INVALID":
        assert status == 400
    else:
        assert status == 200
        assert json.loads(data.decode("utf-8"))


def test_serverless_mode_client():
    methods = (
        "metric_data",
        "analytic_event_data",
        "span_event_data",
        "error_event_data",
        "custom_event_data",
        "error_data",
        "transaction_sample_data",
        "sql_trace_data",
    )
    with ServerlessModeClient("localhost", 1) as client:
        for method in methods:
            params = {"method": method}
            status, data = client.send_request(params=params, payload=json.dumps({"method": method}).encode("utf-8"))

            assert status == 200
            assert json.loads(data.decode("utf-8"))

        # Verify that missing methods aren't captured
        status, _ = client.send_request(payload=b"{}")
        assert status == 400

        # Verify that invalid methods aren't captured
        status, _ = client.send_request(params={"method": "foo"}, payload=b"{}")
        assert status == 400

    payloads = client.finalize()
    assert len(payloads) == len(methods)
    for method in methods:
        assert payloads[method] == {"method": method}


@pytest.mark.parametrize(
    "client_cls,proxy_host,exception",
    (
        (HttpClient, "localhost", False),
        (HttpClient, None, False),
        (HttpClient, None, True),
        (ApplicationModeClient, None, True),
        (ApplicationModeClient, "localhost", True),
        (DeveloperModeClient, None, False),
        (ServerlessModeClient, None, False),
        (InsecureHttpClient, None, False),
    ),
)
def test_audit_logging(server, insecure_server, client_cls, proxy_host, exception, audit_log):
    params = {"method": "metric_data"}
    prefix = getattr(client_cls, "PREFIX_SCHEME", "https://")
    if exception:
        port = MockExternalHTTPServer.get_open_port()
    elif prefix == "https://":
        port = server.port
    else:
        port = insecure_server.port

    internal_metrics = CustomMetrics()

    with client_cls(
        "localhost",
        port,
        proxy_scheme="https",
        proxy_host=proxy_host,
        proxy_port=server.port if not exception else port,
        disable_certificate_validation=True,
    ) as client:
        with InternalTraceContext(internal_metrics):
            try:
                client.send_request(params=params)
                exc = ""
            except Exception as e:
                exc = callable_name(type(e.args[0]))

    internal_metrics = dict(internal_metrics.metrics())
    if exception and client_cls is ApplicationModeClient:
        if proxy_host:
            connection = "https-proxy"
        else:
            connection = "direct"
        assert internal_metrics == {
            "Supportability/Python/Collector/Failures": [1, 0, 0, 0, 0, 0],
            f"Supportability/Python/Collector/Failures/{connection}": [1, 0, 0, 0, 0, 0],
            f"Supportability/Python/Collector/Exception/{exc}": [1, 0, 0, 0, 0, 0],
        }
    else:
        assert not internal_metrics

    # One request entry, one response or exception entry.
    audit_log_contents = audit_log.getvalue()
    assert prefix in audit_log_contents
    assert len(re.findall(r"^ID: ", audit_log_contents, flags=re.MULTILINE)) == 2


def test_closed_connection():
    with HttpClient("localhost", MockExternalHTTPServer.get_open_port()) as client:
        with pytest.raises(NetworkInterfaceException):
            client.send_request()
