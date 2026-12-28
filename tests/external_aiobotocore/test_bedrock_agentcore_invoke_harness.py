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

import botocore.exceptions
import pytest
from conftest import BOTOCORE_VERSION
from external_botocore._test_bedrock_agentcore_invoke_harness import (
    PROMPT,
    invoke_harness_expected_events,
    invoke_harness_invalid_access_key_error_events,
    invoke_harness_kwargs,
    invoke_harness_not_found_error_events,
    invoke_harness_stream_error_events,
    invoke_harness_tool_only_iteration_expected_events,
)
from testing_support.fixtures import override_llm_token_callback_settings, reset_core_stats_engine, validate_attributes
from testing_support.ml_testing_utils import (
    add_token_counts_to_chat_events,
    disabled_ai_monitoring_record_content_settings,
    disabled_ai_monitoring_settings,
    disabled_ai_monitoring_streaming_settings,
    events_sans_content,
    events_sans_llm_metadata,
    events_with_context_attrs,
    llm_token_count_callback,
    set_trace_info,
)
from testing_support.validators.validate_custom_event import validate_custom_event_count
from testing_support.validators.validate_custom_events import validate_custom_events
from testing_support.validators.validate_error_trace_attributes import validate_error_trace_attributes
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

from newrelic.api.background_task import background_task
from newrelic.api.llm_custom_attributes import WithLlmCustomAttributes
from newrelic.api.transaction import add_custom_attribute
from newrelic.common.object_names import callable_name

EXPECTED_METRIC = ("Llm/completion/Bedrock/invoke_harness", 1)


@pytest.fixture(scope="module")
def exercise_harness(loop, bedrock_agentcore_server):
    def _exercise_harness(prompt, **overrides):
        async def coro():
            response = await bedrock_agentcore_server.invoke_harness(**invoke_harness_kwargs(prompt, **overrides))
            return [event async for event in response["stream"]]  # Consume the response stream

        return loop.run_until_complete(coro())

    return _exercise_harness


def _add_llm_custom_attributes():
    add_custom_attribute("llm.conversation_id", "my-awesome-id")
    add_custom_attribute("llm.foo", "bar")
    add_custom_attribute("non_llm_attr", "python-agent")


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_in_txn_with_llm_metadata(set_trace_info, exercise_harness):
    @validate_custom_events(events_with_context_attrs(invoke_harness_expected_events))
    # One summary event, one system message, one user message, and two response messages from the assistant
    @validate_custom_event_count(count=5)
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_in_txn_with_llm_metadata",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @background_task(name="test_bedrock_agentcore_invoke_harness_in_txn_with_llm_metadata")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        with WithLlmCustomAttributes({"context": "attr"}):
            exercise_harness(PROMPT)

    _test()


@disabled_ai_monitoring_record_content_settings
@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_no_content(set_trace_info, exercise_harness):
    @validate_custom_events(events_sans_content(invoke_harness_expected_events))
    @validate_custom_event_count(count=5)
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_no_content",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}/Basic", 1)],
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @background_task(name="test_bedrock_agentcore_invoke_harness_no_content")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        exercise_harness(PROMPT)

    _test()


@reset_core_stats_engine()
@override_llm_token_callback_settings(llm_token_count_callback)
def test_bedrock_agentcore_invoke_harness_with_token_count(set_trace_info, exercise_harness):
    @validate_custom_events(add_token_counts_to_chat_events(invoke_harness_expected_events))
    @validate_custom_event_count(count=5)
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_with_token_count",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @background_task(name="test_bedrock_agentcore_invoke_harness_with_token_count")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        exercise_harness(PROMPT)

    _test()


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_no_llm_metadata(set_trace_info, exercise_harness):
    @validate_custom_events(events_sans_llm_metadata(invoke_harness_expected_events))
    @validate_custom_event_count(count=5)
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_no_llm_metadata",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @background_task(name="test_bedrock_agentcore_invoke_harness_no_llm_metadata")
    def _test():
        set_trace_info()
        exercise_harness(PROMPT)

    _test()


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_tool_only_iteration(set_trace_info, exercise_harness):
    @validate_custom_events(invoke_harness_tool_only_iteration_expected_events)
    # One summary event, one system message, one user message, and one response message from the assistant
    @validate_custom_event_count(count=4)
    @background_task(name="test_bedrock_agentcore_invoke_harness_tool_only_iteration")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        exercise_harness("Tool call without text.")

    _test()


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_default_model(set_trace_info, exercise_harness):
    # When no model is passed, the harness uses its configured default which is not known client side.
    expected_events = events_sans_llm_metadata(invoke_harness_expected_events)
    for _, attrs in expected_events:
        for key in ("request.model", "response.model", "request.temperature", "request.max_tokens"):
            attrs.pop(key, None)

    @validate_custom_events(expected_events)
    @validate_custom_event_count(count=5)
    @background_task(name="test_bedrock_agentcore_invoke_harness_default_model")
    def _test():
        set_trace_info()
        exercise_harness(PROMPT, model=None)

    _test()


@reset_core_stats_engine()
@validate_custom_event_count(count=0)
def test_bedrock_agentcore_invoke_harness_outside_txn(exercise_harness):
    add_custom_attribute("llm.conversation_id", "my-awesome-id")
    exercise_harness(PROMPT)


@disabled_ai_monitoring_settings
@reset_core_stats_engine()
@validate_custom_event_count(count=0)
@background_task(name="test_bedrock_agentcore_invoke_harness_disabled_ai_monitoring_settings")
def test_bedrock_agentcore_invoke_harness_disabled_ai_monitoring_settings(set_trace_info, exercise_harness):
    set_trace_info()
    exercise_harness(PROMPT)


@disabled_ai_monitoring_streaming_settings
@reset_core_stats_engine()
@validate_custom_event_count(count=0)
@validate_transaction_metrics(
    name="test_bedrock_agentcore_invoke_harness_disabled_ai_monitoring_streaming_settings",
    scoped_metrics=[EXPECTED_METRIC],
    rollup_metrics=[EXPECTED_METRIC],
    background_task=True,
)
@background_task(name="test_bedrock_agentcore_invoke_harness_disabled_ai_monitoring_streaming_settings")
def test_bedrock_agentcore_invoke_harness_disabled_ai_monitoring_streaming_settings(set_trace_info, exercise_harness):
    set_trace_info()
    exercise_harness(PROMPT)


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_error_incorrect_access_key(set_trace_info, exercise_harness):
    @validate_custom_events(invoke_harness_invalid_access_key_error_events)
    @validate_error_trace_attributes(
        callable_name(botocore.exceptions.ClientError),
        exact_attrs={
            "agent": {},
            "intrinsic": {},
            "user": {
                "http.statusCode": 403,
                "error.message": "The security token included in the request is invalid.",
                "error.code": "UnrecognizedClientException",
            },
        },
    )
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_error_incorrect_access_key",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @background_task(name="test_bedrock_agentcore_invoke_harness_error_incorrect_access_key")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        with pytest.raises(botocore.exceptions.ClientError):
            exercise_harness("Invalid Token")

    _test()


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_error_not_found(set_trace_info, exercise_harness):
    @validate_custom_events(events_with_context_attrs(invoke_harness_not_found_error_events))
    @validate_error_trace_attributes(
        "botocore.errorfactory:ResourceNotFoundException",
        exact_attrs={
            "agent": {},
            "intrinsic": {},
            "user": {
                "http.statusCode": 404,
                "error.message": "The specified harness does not exist.",
                "error.code": "ResourceNotFoundException",
            },
        },
    )
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_error_not_found",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @background_task(name="test_bedrock_agentcore_invoke_harness_error_not_found")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        with WithLlmCustomAttributes({"context": "attr"}):
            with pytest.raises(botocore.exceptions.ClientError):
                exercise_harness("Harness does not exist.")

    _test()


@reset_core_stats_engine()
def test_bedrock_agentcore_invoke_harness_error_in_stream(set_trace_info, exercise_harness):
    @validate_custom_events(invoke_harness_stream_error_events)
    @validate_error_trace_attributes(
        "botocore.exceptions:EventStreamError",
        exact_attrs={
            "agent": {},
            "intrinsic": {},
            "user": {
                "error.message": "The harness encountered an internal error.",
                "error.code": "internalServerException",
            },
        },
    )
    @validate_transaction_metrics(
        name="test_bedrock_agentcore_invoke_harness_error_in_stream",
        scoped_metrics=[EXPECTED_METRIC],
        rollup_metrics=[EXPECTED_METRIC],
        custom_metrics=[(f"Supportability/Python/ML/Bedrock/{BOTOCORE_VERSION}", 1)],
        background_task=True,
    )
    @background_task(name="test_bedrock_agentcore_invoke_harness_error_in_stream")
    def _test():
        set_trace_info()
        _add_llm_custom_attributes()
        with pytest.raises(botocore.exceptions.EventStreamError):
            exercise_harness("Stream error.")

    _test()
