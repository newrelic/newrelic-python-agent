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

"""
Tests the scenario where a MeterProvider is created outside
the scope of without New Relic's instrumentation.
`get_meter_provider` and `set_meter_provider` are expected
to add the New Relic resource attributes and New Relic reader
and exporter to the existing MeterProvider.
"""

from contextlib import contextmanager

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from testing_support.validators.validate_otel_dimensional_metrics import (
    assert_counters_exported,
    capture_otlp_metric_exports,
)

from newrelic.api.application import application_instance
from newrelic.hooks.hybridagent_opentelemetry import wrap_get_meter_provider, wrap_set_meter_provider


@contextmanager
def _uninstrumented(obj, attr):
    """Temporarily swap a New-Relic-wrapped callable for the original
    (un-instrumented) function it wraps, so code under it runs exactly as
    if New Relic's hook were never installed.
    """
    instrumented = getattr(obj, attr)
    setattr(obj, attr, instrumented.__wrapped__)
    try:
        yield
    finally:
        setattr(obj, attr, instrumented)


def _unmanaged_meter_provider(**kwargs):
    """Construct a MeterProvider the way code that bypassed New Relic's
    instrumentation would: __init__ runs with none of wrap_MeterProvider's
    resource/reader injection.
    """
    with _uninstrumented(MeterProvider, "__init__"):
        return MeterProvider(**kwargs)


def _assert_unmanaged(provider):
    assert list(provider._metric_readers) == []


def _assert_subscribed(provider):
    readers = list(provider._metric_readers)
    assert len(readers) == 1
    return readers[0]


def test_set_meter_provider_retrofits_unmanaged_provider():
    provider = _unmanaged_meter_provider()
    _assert_unmanaged(provider)

    def real_set_meter_provider(meter_provider):
        pass  # stand-in for opentelemetry.metrics.set_meter_provider

    with capture_otlp_metric_exports() as metric_events:
        wrap_set_meter_provider(real_set_meter_provider, None, (provider,), {})

        _assert_subscribed(provider)

        meter = provider.get_meter("unmanaged_provider_meter")
        counter = meter.create_counter("set_meter_provider_counter")
        counter.add(7)

        # The validator reads the global MeterProvider, which is not this one
        assert_counters_exported(provider, metric_events, [("set_meter_provider_counter", 7, {})])


def test_get_meter_provider_retrofits_unmanaged_provider():
    provider = _unmanaged_meter_provider()
    _assert_unmanaged(provider)

    def real_get_meter_provider():
        return provider  # stand-in for opentelemetry.metrics.get_meter_provider

    application = application_instance()
    previous_meter_provider = application._agent._meter_provider
    application._agent._meter_provider = None
    try:
        with capture_otlp_metric_exports() as metric_events:
            result = wrap_get_meter_provider(real_get_meter_provider, None, (), {})

            assert result is provider
            _assert_subscribed(provider)

            meter = provider.get_meter("unmanaged_provider_meter")
            counter = meter.create_counter("get_meter_provider_counter")
            counter.add(9)

            # The validator reads the global MeterProvider, which is not this one
            assert_counters_exported(provider, metric_events, [("get_meter_provider_counter", 9, {})])
    finally:
        application._agent._meter_provider = previous_meter_provider


def test_subscribe_meter_provider_twice_attaches_one_reader():
    from newrelic.hooks.hybridagent_opentelemetry import _subscribe_meter_provider

    provider = _unmanaged_meter_provider()
    settings = application_instance().settings

    _subscribe_meter_provider(settings, provider)
    assert provider._nr_reader_attached is True

    # The tag, not `entity.guid` in the resource, must prevent a duplicate reader.
    _subscribe_meter_provider(settings, provider)

    assert len(list(provider._metric_readers)) == 1


def test_wrapped_meter_provider_is_not_resubscribed():
    from newrelic.hooks.hybridagent_opentelemetry import _subscribe_meter_provider

    provider = MeterProvider()  # goes through wrap_MeterProvider
    assert provider._nr_reader_attached is True
    readers_before = list(provider._metric_readers)

    _subscribe_meter_provider(application_instance().settings, provider)

    assert list(provider._metric_readers) == readers_before


def test_user_resource_is_not_modified_and_nr_resource_is_exported():
    from newrelic.hooks.hybridagent_opentelemetry import _subscribe_meter_provider

    user_resource = Resource.create({"service.name": "user-service", "user.attr": "user-value"})
    provider = _unmanaged_meter_provider(resource=user_resource)
    expected_user_attributes = dict(provider._sdk_config.resource.attributes)

    with capture_otlp_metric_exports() as metric_events:
        _subscribe_meter_provider(application_instance().settings, provider)

        counter = provider.get_meter("resource_isolation_meter").create_counter("resource_isolation_counter")
        counter.add(1)
        assert_counters_exported(provider, metric_events, [("resource_isolation_counter", 1, {})])

    # The user's provider keeps its own resource...
    assert dict(provider._sdk_config.resource.attributes) == expected_user_attributes

    # ...while New Relic's export carries the NR resource,
    # in addition to the user's attributes.
    exported = {
        key_value.key: key_value.value.string_value
        for key_value in metric_events[-1].resource_metrics[-1].resource.attributes
    }
    assert exported["service.name"] == application_instance().settings.app_name
    assert exported["user.attr"] == "user-value"
