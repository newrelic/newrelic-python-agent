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

import logging

import pytest
from opentelemetry import trace as otel_api_trace
from testing_support.fixtures import dt_enabled
from testing_support.validators.validate_span_events import validate_span_events
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

from newrelic.api.application import application_instance
from newrelic.api.background_task import BackgroundTask, background_task
from newrelic.api.external_trace import ExternalTrace
from newrelic.api.function_trace import FunctionTrace
from newrelic.api.message_trace import MessageTrace
from newrelic.api.time_trace import current_trace
from newrelic.api.transaction import Sentinel, current_transaction


# Remote parent spans inside a stopped or ignored transaction must not try to
# create a second transaction, which would log a trace cache error.
@pytest.mark.parametrize(
    "kind", (otel_api_trace.SpanKind.SERVER, otel_api_trace.SpanKind.PRODUCER, otel_api_trace.SpanKind.CONSUMER)
)
@pytest.mark.parametrize("deactivate", ("stop_recording", "ignore_transaction"))
def test_remote_parent_span_in_inactive_transaction_does_not_log_error(tracer, caplog, kind, deactivate):
    application = application_instance(activate=False)

    remote_span_context = otel_api_trace.SpanContext(
        trace_id=0x1234567890ABCDEF1234567890ABCDEF,
        span_id=0x1234567890ABCDEF,
        is_remote=True,
        trace_flags=0x01,
        trace_state=otel_api_trace.TraceState(),
    )
    remote_context = otel_api_trace.set_span_in_context(otel_api_trace.NonRecordingSpan(remote_span_context))

    with caplog.at_level(logging.ERROR, logger="newrelic.core.trace_cache"):
        with BackgroundTask(application, name="Foo") as transaction:
            if deactivate == "stop_recording":
                transaction.stop_recording()
            else:
                transaction.ignore_transaction = True

            # current_transaction() hides the inactive transaction ...
            assert current_transaction() is None

            with tracer.start_as_current_span(name="Bar", kind=kind, context=remote_context):
                pass

            # ... but it must still be the one in the trace cache.
            assert current_transaction(active_only=False) is transaction

    assert "inactive transaction" not in caplog.text


# A remote-parent span inside an active transaction reuses that transaction and
# still gets the trace type that matches its span kind.
@dt_enabled
@validate_transaction_metrics(name="Foo", background_task=True, scoped_metrics=[("External/url/Default/GET", 1)])
@validate_span_events(count=1, exact_intrinsics={"name": "External/url/Default/GET", "category": "http"})
def test_remote_parent_client_span_in_active_transaction_creates_external_trace(tracer):
    application = application_instance(activate=False)
    remote_span_context = otel_api_trace.SpanContext(
        trace_id=0x1234567890ABCDEF1234567890ABCDEF,
        span_id=0x1234567890ABCDEF,
        is_remote=True,
        trace_flags=0x01,
        trace_state=otel_api_trace.TraceState(),
    )
    remote_context = otel_api_trace.set_span_in_context(otel_api_trace.NonRecordingSpan(remote_span_context))

    with BackgroundTask(application, name="Foo") as transaction:
        with tracer.start_as_current_span(
            name="Bar",
            kind=otel_api_trace.SpanKind.CLIENT,
            context=remote_context,
            attributes={"http.url": "http://url/", "http.method": "GET"},
        ):
            assert current_transaction() is transaction
            assert isinstance(current_trace(), ExternalTrace)


# A remote-parent span inside an active transaction reuses it for every span
# kind: no second transaction is created, no trace cache error is logged, and
# only consumers skip creating a trace of their own.
@pytest.mark.parametrize(
    "kind,trace_type",
    (
        (otel_api_trace.SpanKind.SERVER, FunctionTrace),
        (otel_api_trace.SpanKind.INTERNAL, FunctionTrace),
        (otel_api_trace.SpanKind.PRODUCER, MessageTrace),
        (otel_api_trace.SpanKind.CONSUMER, Sentinel),
    ),
)
def test_remote_parent_span_in_active_transaction_reuses_it(tracer, caplog, kind, trace_type):
    application = application_instance(activate=False)
    remote_span_context = otel_api_trace.SpanContext(
        trace_id=0x1234567890ABCDEF1234567890ABCDEF,
        span_id=0x1234567890ABCDEF,
        is_remote=True,
        trace_flags=0x01,
        trace_state=otel_api_trace.TraceState(),
    )
    remote_context = otel_api_trace.set_span_in_context(otel_api_trace.NonRecordingSpan(remote_span_context))

    with caplog.at_level(logging.ERROR, logger="newrelic.core.trace_cache"):
        with BackgroundTask(application, name="Foo") as transaction:
            with tracer.start_as_current_span(name="Bar", kind=kind, context=remote_context):
                assert current_transaction() is transaction
                assert type(current_trace()) is trace_type

            assert current_transaction() is transaction

    assert "inactive transaction" not in caplog.text
