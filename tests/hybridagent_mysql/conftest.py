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

import os

import pytest
from testing_support.fixtures import collector_agent_registration_fixture, collector_available_fixture

_default_settings = {
    "package_reporting.enabled": False,  # Turn off package reporting for testing as it causes slow downs.
    "transaction_tracer.explain_threshold": 0.0,
    "transaction_tracer.transaction_threshold": 0.0,
    "transaction_tracer.stack_trace_threshold": 0.0,
    "debug.log_data_collector_payloads": True,
    "debug.record_transaction_failure": True,
    "debug.log_explain_plan_queries": True,
    "opentelemetry.enabled": True,
    "opentelemetry.metrics.enabled": False,
    "opentelemetry.traces.include": {"mysql"},
    # Because New Relic natively supports this framework, this needs
    # to be added explicitly to the include list for the Hybrid Agent
    # to use the instrumentation hooks provided through OpenTelemetry.
}

collector_agent_registration = collector_agent_registration_fixture(
    app_name="Python Agent Test (Hybrid Agent, mysql)",
    default_settings=_default_settings,
    linked_applications=["Python Agent Test (datastore)"],
)


@pytest.fixture(scope="session")
def table_name():
    return f"datastore_mysql_{os.getpid()}"


@pytest.fixture(autouse=True, params=(False, True), ids=("OldAttributes", "NewAttributes"))
def semantic_convention_version(request, monkeypatch):
    from opentelemetry.instrumentation._semconv import _OpenTelemetrySemanticConventionStability

    if request.param:
        monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "database")
    else:
        monkeypatch.delenv("OTEL_SEMCONV_STABILITY_OPT_IN", raising=False)

    # We need to manually re-initialize the Semantic Conventions of OpenTelemetry
    # to change the attribute names it outputs for testing purposes.
    _OpenTelemetrySemanticConventionStability._initialized = False
    _OpenTelemetrySemanticConventionStability._initialize()
