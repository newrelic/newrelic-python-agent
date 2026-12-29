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
from testing_support.fixtures import override_generic_settings

from newrelic.api.opentelemetry import meter_provider_resource_and_reader_generator
from newrelic.core.config import global_settings
from newrelic.network.addresses import proxy_details

settings = global_settings()


@pytest.fixture
def meter_provider_new_settings(meter_provider):
    nr_reader = None

    def _new_meter_reader(new_settings):
        nonlocal nr_reader

        @override_generic_settings(settings, new_settings)
        def _meter_reader():
            _, nr_reader = meter_provider_resource_and_reader_generator(settings)
            return nr_reader

        nr_reader = _meter_reader()
        meter_provider.add_metric_reader(nr_reader)
        meter_provider._metric_readers = [*list(meter_provider._metric_readers), nr_reader]
        return nr_reader

    yield _new_meter_reader

    if nr_reader is not None:
        meter_provider.remove_metric_reader(nr_reader)
        meter_provider._metric_readers.remove(nr_reader)


def test_meter_provider_creator_without_proxy(meter_provider):
    metric_reader = list(meter_provider._metric_readers)[0]
    session = metric_reader._exporter._client._transport._session

    assert session.proxies == {}


@override_generic_settings(
    settings,
    {
        "proxy_scheme": "http",
        "proxy_host": "proxy.example.com",
        "proxy_port": 8080,
        "proxy_user": "user",
        "proxy_pass": "pass",
    },
)
def test_meter_provider_creator_with_proxy(meter_provider_new_settings):

    proxy_settings = {
        "proxy_scheme": "http",
        "proxy_host": "proxy.example.com",
        "proxy_port": 8080,
        "proxy_user": "user",
        "proxy_pass": "pass",
    }

    meter_reader_with_proxy = meter_provider_new_settings(proxy_settings)

    assert meter_reader_with_proxy._exporter._client._transport._session.proxies == proxy_details(
        settings.proxy_scheme, settings.proxy_host, settings.proxy_port, settings.proxy_user, settings.proxy_pass
    )


@pytest.mark.parametrize(
    "opentelemetry_metrics_export_interval,opentelemetry_metrics_export_timeout,expected_interval,expected_timeout",
    [
        (40000, 1000, 40000, 1000),  # interval > timeout, keep as is
        (1000, 1000, 60000, 10000),  # interval == timeout, revert to default
        (1000, 2000, 60000, 10000),  # interval < timeout, revert to default
        (0, 0, 60000, 10000),  # interval and timeout are both zero
        (-1000, 5000, 60000, 10000),  # interval is negative, revert to default
        (5000, -1000, 60000, 10000),  # timeout is negative, revert to default
    ],
)
def test_meter_exporter_interval_and_timeout(
    meter_provider_new_settings,
    opentelemetry_metrics_export_interval,
    opentelemetry_metrics_export_timeout,
    expected_interval,
    expected_timeout,
):
    new_settings = {
        "opentelemetry.enabled": True,
        "opentelemetry.metrics.export_interval": opentelemetry_metrics_export_interval,
        "opentelemetry.metrics.export_timeout": opentelemetry_metrics_export_timeout,
    }
    metric_reader = meter_provider_new_settings(new_settings)

    assert metric_reader._export_interval_millis == expected_interval
    assert metric_reader._export_timeout_millis == expected_timeout


def test_exporter_endpoint_and_resource_follow_connected_settings(monkeypatch):
    """
    The exporter may be created before connect.
    Connected otlp_resource_attributes must apply at export time.
    """
    from types import SimpleNamespace

    from opentelemetry.sdk.metrics.export import MetricsData, ResourceMetrics
    from opentelemetry.sdk.resources import Resource

    import newrelic.api.opentelemetry as nr_otel

    _, nr_reader = meter_provider_resource_and_reader_generator(settings)
    exporter = nr_reader._exporter

    exported = []
    monkeypatch.setattr(type(exporter).__mro__[1], "export", lambda self, data, *a, **kw: exported.append(data) or "ok")

    data = MetricsData(
        resource_metrics=[
            ResourceMetrics(resource=Resource({"user.attr": "otel_user"}), scope_metrics=[], schema_url="")
        ]
    )

    unconnected = SimpleNamespace(
        settings=SimpleNamespace(host=settings.host, port=settings.port, otlp_resource_attributes={})
    )
    monkeypatch.setattr(nr_otel, "application_instance", lambda *a, **kw: unconnected)

    exporter.export(data)
    assert "entity.guid" not in exported[-1].resource_metrics[0].resource.attributes

    connected = SimpleNamespace(
        settings=SimpleNamespace(
            host="connect-host.example.com", port=8443, otlp_resource_attributes={"entity.guid": "GUID"}
        )
    )
    monkeypatch.setattr(nr_otel, "application_instance", lambda *a, **kw: connected)

    exporter.export(data)
    attributes = exported[-1].resource_metrics[0].resource.attributes
    assert attributes["entity.guid"] == "GUID"
    assert attributes["user.attr"] == "otel_user"
    assert attributes["service.instance.id"]

    # The endpoint is also taken from the connect cycle's host and port, not the creation-time settings.
    assert exporter._client._endpoint == "https://connect-host.example.com:8443/v1/metrics"
