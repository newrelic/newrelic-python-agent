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

from opentelemetry import trace
from testing_support.fixtures import dt_enabled
from testing_support.validators.validate_span_events import validate_span_events
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

from newrelic.api.background_task import background_task
from newrelic.api.external_trace import ExternalTrace

GEN_AI_ATTRIBUTES = {"gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-4o"}


def test_gen_ai_client_span_is_function_trace(tracer):
    @dt_enabled
    @validate_span_events(
        count=1,
        exact_intrinsics={"name": "Function/chat gpt-4o", "category": "generic"},
        unexpected_agents=["db.system", "db.operation"],
    )
    @validate_transaction_metrics(
        "test_gen_ai_client_span_is_function_trace",
        background_task=True,
        scoped_metrics=[("Function/chat gpt-4o", 1)],
        rollup_metrics=[("Function/chat gpt-4o", 1), ("Datastore/all", None)],
    )
    @background_task(name="test_gen_ai_client_span_is_function_trace")
    def _test():
        with tracer.start_as_current_span("chat gpt-4o", kind=trace.SpanKind.CLIENT, attributes=GEN_AI_ATTRIBUTES):
            pass

    _test()


def test_gen_ai_client_span_records_nested_traces(tracer):
    @dt_enabled
    # The call to the model provider is still recorded under the GenAI span.
    @validate_span_events(count=1, exact_intrinsics={"name": "External/api.openai.com/httpx/POST"})
    @background_task()
    def _test():
        with tracer.start_as_current_span("chat gpt-4o", kind=trace.SpanKind.CLIENT, attributes=GEN_AI_ATTRIBUTES):
            with ExternalTrace(library="httpx", url="https://api.openai.com/v1/chat/completions", method="POST"):
                pass

    _test()


def test_client_span_without_gen_ai_is_datastore_trace(tracer):
    @dt_enabled
    @validate_span_events(count=1, exact_intrinsics={"category": "datastore"})
    @background_task()
    def _test():
        with tracer.start_as_current_span("query", kind=trace.SpanKind.CLIENT):
            pass

    _test()
