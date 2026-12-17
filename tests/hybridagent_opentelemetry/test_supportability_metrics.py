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

import pytest
import requests
from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
from opentelemetry.exporter.otlp.common.http import _OTLPHTTPClient
from testing_support.validators.validate_metric_payload import validate_metric_payload

from newrelic.core.agent import agent_instance


@pytest.fixture
def application():
    application = agent_instance()._applications.get("Python Agent Test (Hybrid Agent)")
    # Harvest before the test, so counts from earlier tests in the session aren't included.
    application.harvest()
    return application


# Every call is counted, including a repeat call (which returns the cached meter)
# and a call with an empty name (which returns a NoOpMeter).
@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/getMeter", 3)])
def test_get_meter(meter_provider, application):
    meter_provider.get_meter("test_get_meter")
    meter_provider.get_meter("test_get_meter")
    meter_provider.get_meter("")

    application.harvest()


@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_counter", 1)])
def test_create_counter(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_counter("test_create_counter")

    application.harvest()


@validate_metric_payload(
    metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_up_down_counter", 1)]
)
def test_create_up_down_counter(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_up_down_counter("test_create_up_down_counter")

    application.harvest()


@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_histogram", 1)])
def test_create_histogram(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_histogram("test_create_histogram")

    application.harvest()


@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_gauge", 1)])
def test_create_gauge(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_gauge("test_create_gauge")

    application.harvest()


@validate_metric_payload(
    metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_observable_counter", 1)]
)
def test_create_observable_counter(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_observable_counter("test_create_observable_counter")

    application.harvest()


@validate_metric_payload(
    metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_observable_up_down_counter", 1)]
)
def test_create_observable_up_down_counter(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_observable_up_down_counter("test_create_observable_up_down_counter")

    application.harvest()


@validate_metric_payload(
    metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/meter/create_observable_gauge", 1)]
)
def test_create_observable_gauge(meter_provider, application):
    meter = meter_provider.get_meter("test_meter")
    meter.create_observable_gauge("test_create_observable_gauge")

    application.harvest()


class FakeResponse:
    def __init__(self, status_code, reason=""):
        self.status_code = status_code
        self.reason = reason


class FakeSession:
    """Stand-in for requests.Session that replays queued outcomes, raising any exceptions."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)

    def request(self, **kwargs):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self):
        pass


@pytest.fixture
def otlp_client():
    def _make(*outcomes):
        transport = RequestsHTTPTransport(session=FakeSession(outcomes))
        return _OTLPHTTPClient(transport, "http://localhost:4318/v1/metrics", "metrics")

    return _make


@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/export/success", 1)])
def test_export_success(otlp_client, application):
    result = otlp_client(FakeResponse(200, "OK")).export(b"payload")
    assert result.success

    application.harvest()


@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/export/failure", 1)])
def test_export_failure(otlp_client, application):
    # A 400 is not retryable, so the export fails on the first attempt.
    result = otlp_client(FakeResponse(400, "Bad Request")).export(b"payload")
    assert not result.success

    application.harvest()


# A connection error is retried immediately by the OTLP client (no backoff), so
# the second request on the same transport is recorded as a retry.
@validate_metric_payload(
    metrics=[
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/retry", 1),
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/success", 1),
    ]
)
def test_export_retry(otlp_client, application):
    result = otlp_client(requests.exceptions.ConnectionError(), FakeResponse(200, "OK")).export(b"payload")
    assert result.success

    application.harvest()


# After a successful retry the transport's retry tag is cleared, so a later
# export on the same client does not record another retry.
@validate_metric_payload(
    metrics=[
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/retry", 1),
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/success", 2),
    ]
)
def test_export_retry_tag_cleared(otlp_client, application):
    client = otlp_client(requests.exceptions.ConnectionError(), FakeResponse(200, "OK"), FakeResponse(200, "OK"))
    assert client.export(b"payload").success
    assert client.export(b"payload").success

    application.harvest()


# The bytes sent are the uncompressed serialized payload (7 bytes).
@validate_metric_payload(
    metrics=[("Supportability/Python/OTLP/Output/Bytes", 1), ("Supportability/Python/OTLP/Metrics/Output/Bytes", 1)]
)
def test_export_output_bytes(otlp_client, application):
    assert otlp_client(FakeResponse(200, "OK")).export(b"payload").success

    application.harvest()


# A retry resends the payload, so it is counted again.
@validate_metric_payload(
    metrics=[("Supportability/Python/OTLP/Output/Bytes", 2), ("Supportability/Python/OTLP/Metrics/Output/Bytes", 2)]
)
def test_export_output_bytes_retry(otlp_client, application):
    assert otlp_client(requests.exceptions.ConnectionError(), FakeResponse(200, "OK")).export(b"payload").success

    application.harvest()


# A retryable HTTP status (no transport error) is still a retry.
@validate_metric_payload(
    metrics=[
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/retry", 2),
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/success", 1),
        ("Supportability/Python/OTLP/Output/Bytes", 3),
    ]
)
def test_export_retry_http_status(otlp_client, application):
    client = otlp_client(
        FakeResponse(429, "Too Many Requests"), FakeResponse(503, "Unavailable"), FakeResponse(200, "OK")
    )
    client._compute_backoff = lambda retry: 0
    assert client.export(b"payload").success

    application.harvest()


# A final failed export must not leave state behind that makes the next,
# independent export look like a retry (or count its bytes twice).
@validate_metric_payload(
    metrics=[
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/failure", 1),
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/success", 1),
        ("Supportability/Metrics/Python/OpenTelemetryBridge/export/retry", 0),
        ("Supportability/Python/OTLP/Output/Bytes", 2),
    ]
)
def test_export_retry_state_cleared_after_failure(otlp_client, application):
    client = otlp_client(FakeResponse(400, "Bad Request"), FakeResponse(200, "OK"))
    assert not client.export(b"payload").success
    assert client.export(b"payload").success

    application.harvest()
