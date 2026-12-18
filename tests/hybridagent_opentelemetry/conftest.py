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
from opentelemetry import metrics, propagate, trace
from opentelemetry.sdk.metrics import MeterProvider
from testing_support.fixtures import (
    audit_log,
    collector_agent_registration_fixture,
    collector_available_fixture,
    override_generic_settings,
)

from newrelic.api.opentelemetry import meter_provider_resource_and_reader_generator, opentelemetry_context_propagator
from newrelic.core.config import global_settings

settings = global_settings()

_default_settings = {
    "package_reporting.enabled": False,  # Turn off package reporting for testing as it causes slow downs.
    "transaction_tracer.explain_threshold": 0.0,
    "transaction_tracer.transaction_threshold": 0.0,
    "transaction_tracer.stack_trace_threshold": 0.0,
    "debug.log_data_collector_payloads": True,
    "debug.record_transaction_failure": True,
    "opentelemetry.enabled": True,
}

collector_agent_registration = collector_agent_registration_fixture(
    app_name="Python Agent Test (Hybrid Agent)", default_settings=_default_settings
)


@pytest.fixture(scope="session")
def tracer():
    propagate.set_global_textmap(opentelemetry_context_propagator)

    tracer_provider = trace.get_tracer_provider()
    return tracer_provider.get_tracer()


@pytest.fixture(scope="session")
def meter_provider():
    provider = MeterProvider()
    metrics.set_meter_provider(provider)

    return provider


@pytest.fixture
def meter_reader_new_settings(meter_provider):
    """
    Fixture to append a new meter reader with the given settings.
    """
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
