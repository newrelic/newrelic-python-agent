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

from testing_support.fixtures import dt_enabled, reset_core_stats_engine, validate_attributes
from testing_support.ml_testing_utils import (
    disabled_ai_monitoring_record_content_settings,
    disabled_ai_monitoring_settings,
    events_with_context_attrs,
)
from testing_support.validators.validate_custom_event import validate_custom_event_count
from testing_support.validators.validate_custom_events import validate_custom_events
from testing_support.validators.validate_error_trace_attributes import validate_error_trace_attributes
from testing_support.validators.validate_span_events import validate_span_events
from testing_support.validators.validate_transaction_error_event_count import validate_transaction_error_event_count
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

from newrelic.api.background_task import background_task
from newrelic.api.llm_custom_attributes import WithLlmCustomAttributes
from newrelic.common.object_names import callable_name

from ._test_agent import AGENT_NAME, PROMPT, agent_recorded_event, build_agent, exercise_agent, is_streaming
from ._test_tools import (
    TOOL_NAME,
    get_capital_error,
    get_capital_with_transaction,
    get_capital_without_transaction,
    tool_recorded_event,
    tool_recorded_event_error,
)
from .conftest import EXPECTED_BASIC_VERSION_METRICS, EXPECTED_VERSION_METRICS

EXPECTED_METRICS = [
    (f"Llm/agent/MicrosoftAgentFramework/run/{AGENT_NAME}", 1),
    (f"Llm/tool/MicrosoftAgentFramework/invoke/{TOOL_NAME}", 1),
]

# 8 events:
#  * 1 LlmAgent
#  * 1 LlmTool
#  * 3 LLM events from the first Bedrock round-trip (Input/Output/Summary)
#  * 3 LLM events from the second Bedrock round-trip (Input/Output/Summary)
# For errors streaming records 1 extra event: botocore's converse_stream instrumentation emits an empty assistant
# LlmChatCompletionMessage for the tool-use turn, which non-streaming converse omits.
EXPECTED_EVENT_COUNT = 8
EXPECTED_STREAMING_EVENT_COUNT = 9


@dt_enabled
@reset_core_stats_engine()
def test_tool(exercise_agent, build_agent, set_trace_info, is_streaming):
    expected_event_count = EXPECTED_STREAMING_EVENT_COUNT if is_streaming else EXPECTED_EVENT_COUNT

    @validate_custom_event_count(expected_event_count)
    @validate_custom_events(events_with_context_attrs(agent_recorded_event + tool_recorded_event(record_content=True)))
    @validate_transaction_metrics(
        "test_tool",
        scoped_metrics=EXPECTED_METRICS,
        rollup_metrics=EXPECTED_METRICS,
        custom_metrics=EXPECTED_VERSION_METRICS,
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
    @validate_span_events(count=1, exact_agents={"subcomponent": f'{{"type": "APM-AI_TOOL", "name": "{TOOL_NAME}"}}'})
    @background_task(name="test_tool")
    def _test():
        set_trace_info()
        agent = build_agent(tools=[get_capital_with_transaction])
        with WithLlmCustomAttributes({"context": "attr"}):
            response = exercise_agent(agent, PROMPT)

        assert "Paris" in response.text

    _test()


@dt_enabled
@reset_core_stats_engine()
@disabled_ai_monitoring_record_content_settings
def test_tool_no_content(exercise_agent, build_agent, set_trace_info, is_streaming):
    expected_event_count = EXPECTED_STREAMING_EVENT_COUNT if is_streaming else EXPECTED_EVENT_COUNT

    @validate_custom_event_count(expected_event_count)
    @validate_custom_events(agent_recorded_event + tool_recorded_event(record_content=False))
    @validate_transaction_metrics(
        "test_tool_no_content",
        scoped_metrics=EXPECTED_METRICS,
        rollup_metrics=EXPECTED_METRICS,
        custom_metrics=EXPECTED_BASIC_VERSION_METRICS,
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
    @validate_span_events(count=1, exact_agents={"subcomponent": f'{{"type": "APM-AI_TOOL", "name": "{TOOL_NAME}"}}'})
    @background_task(name="test_tool_no_content")
    def _test():
        set_trace_info()
        agent = build_agent(tools=[get_capital_with_transaction])
        response = exercise_agent(agent, PROMPT)

        assert "Paris" in response.text

    _test()


@dt_enabled
@reset_core_stats_engine()
@disabled_ai_monitoring_settings
@validate_custom_event_count(0)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_tools:test_tool_disabled_ai_monitoring", background_task=True
)
@background_task()
def test_tool_disabled_ai_monitoring(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent(tools=[get_capital_with_transaction])
    response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@dt_enabled
@reset_core_stats_engine()
@validate_custom_event_count(0)
def test_tool_outside_transaction(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent(tools=[get_capital_without_transaction])
    response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@dt_enabled
@reset_core_stats_engine()
def test_tool_error(exercise_agent, build_agent, set_trace_info, is_streaming):
    expected_event_count = EXPECTED_STREAMING_EVENT_COUNT if is_streaming else EXPECTED_EVENT_COUNT

    @validate_transaction_error_event_count(1)
    @validate_error_trace_attributes(callable_name(ValueError), exact_attrs={"agent": {}, "intrinsic": {}, "user": {}})
    @validate_custom_events(agent_recorded_event + tool_recorded_event_error(record_content=True))
    @validate_custom_event_count(expected_event_count)
    @validate_transaction_metrics(
        "test_tool_error",
        scoped_metrics=EXPECTED_METRICS,
        rollup_metrics=EXPECTED_METRICS,
        custom_metrics=EXPECTED_VERSION_METRICS,
        background_task=True,
    )
    @validate_attributes("agent", ["llm"])
    @validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
    @validate_span_events(count=1, exact_agents={"subcomponent": f'{{"type": "APM-AI_TOOL", "name": "{TOOL_NAME}"}}'})
    @background_task(name="test_tool_error")
    def _test():
        set_trace_info()
        agent = build_agent(tools=[get_capital_error])
        exercise_agent(agent, PROMPT)

    _test()
