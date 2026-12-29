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
from newrelic.common.object_wrapper import transient_function_wrapper

from ._test_agent import (
    AGENT_NAME,
    PROMPT,
    agent_recorded_event,
    agent_recorded_event_error,
    build_agent,
    exercise_agent,
    is_streaming,
)
from .conftest import EXPECTED_BASIC_VERSION_METRICS, EXPECTED_VERSION_METRICS

EXPECTED_METRICS = [(f"Llm/agent/MicrosoftAgentFramework/run/{AGENT_NAME}", 1)]

# 5 events:
#  * 1 LlmAgent (produced by the Agent Framework instrumentation)
#  * 4 LLM events from the OpenAI round-trip (1 LlmChatCompletionSummary +
#    3 LlmChatCompletionMessage: system / user / assistant)
EXPECTED_EVENT_COUNT = 5


@dt_enabled
@reset_core_stats_engine()
@validate_custom_events(events_with_context_attrs(agent_recorded_event))
@validate_custom_event_count(EXPECTED_EVENT_COUNT)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_agent:test_agent",
    scoped_metrics=EXPECTED_METRICS,
    rollup_metrics=EXPECTED_METRICS,
    custom_metrics=EXPECTED_VERSION_METRICS,
    background_task=True,
)
@validate_attributes("agent", ["llm"])
@validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
@background_task()
def test_agent(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent()
    with WithLlmCustomAttributes({"context": "attr"}):
        response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@dt_enabled
@reset_core_stats_engine()
@disabled_ai_monitoring_record_content_settings
@validate_custom_events(agent_recorded_event)
@validate_custom_event_count(EXPECTED_EVENT_COUNT)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_agent:test_agent_no_content",
    scoped_metrics=EXPECTED_METRICS,
    rollup_metrics=EXPECTED_METRICS,
    custom_metrics=EXPECTED_BASIC_VERSION_METRICS,
    background_task=True,
)
@validate_attributes("agent", ["llm"])
@validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
@background_task()
def test_agent_no_content(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent()
    response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@dt_enabled
@reset_core_stats_engine()
@disabled_ai_monitoring_settings
@validate_custom_event_count(0)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_agent:test_agent_disabled_ai_monitoring", background_task=True
)
@background_task()
def test_agent_disabled_ai_monitoring(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent()
    response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@reset_core_stats_engine()
@validate_custom_event_count(0)
def test_agent_outside_transaction(exercise_agent, build_agent, set_trace_info):
    set_trace_info()
    agent = build_agent()
    response = exercise_agent(agent, PROMPT)

    assert "Paris" in response.text


@dt_enabled
@reset_core_stats_engine()
@validate_transaction_error_event_count(1)
@validate_error_trace_attributes(callable_name(ValueError), exact_attrs={"agent": {}, "intrinsic": {}, "user": {}})
@validate_custom_events(agent_recorded_event_error)
@validate_custom_event_count(1)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_agent:test_agent_error",
    scoped_metrics=EXPECTED_METRICS,
    rollup_metrics=EXPECTED_METRICS,
    custom_metrics=EXPECTED_VERSION_METRICS,
    background_task=True,
)
@validate_attributes("agent", ["llm"])
@validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
@background_task()
def test_agent_error(exercise_agent, build_agent, set_trace_info):
    # Inject a ValueError into ChatMiddlewareLayer.get_response so the exception fires
    # at the start of the LLM round-trip, before any LLM events are emitted.
    @transient_function_wrapper("agent_framework._middleware", "ChatMiddlewareLayer.get_response")
    def inject_exception(wrapped, instance, args, kwargs):
        raise ValueError("Oops")

    @inject_exception
    def _test():
        set_trace_info()
        agent = build_agent()
        with pytest.raises(ValueError):
            exercise_agent(agent, "trigger error")

    _test()


@dt_enabled
@reset_core_stats_engine()
@validate_transaction_error_event_count(1)
@validate_error_trace_attributes(callable_name(ValueError), exact_attrs={"agent": {}, "intrinsic": {}, "user": {}})
@validate_custom_events(agent_recorded_event_error)
@validate_custom_event_count(1)
@validate_transaction_metrics(
    "mlmodel_agentframework.test_agent:test_agent_error_sync",
    scoped_metrics=EXPECTED_METRICS,
    rollup_metrics=EXPECTED_METRICS,
    custom_metrics=EXPECTED_VERSION_METRICS,
    background_task=True,
)
@validate_attributes("agent", ["llm"])
@validate_span_events(count=1, exact_agents={"subcomponent": '{"type": "APM-AI_AGENT", "name": "my_agent"}'})
@background_task()
def test_agent_error_sync(exercise_agent, build_agent, set_trace_info):
    # Inject a ValueError into categorize_middleware, which Agent.run() calls synchronously before
    # returning its awaitable or stream, so the exception is raised directly from Agent.run().
    # The agent must be built before injecting, as Agent.__init__ also calls categorize_middleware.
    @transient_function_wrapper("agent_framework._middleware", "categorize_middleware")
    def inject_exception(wrapped, instance, args, kwargs):
        raise ValueError("Oops")

    set_trace_info()
    agent = build_agent()
    with pytest.raises(ValueError):
        inject_exception(exercise_agent)(agent, "trigger error")
