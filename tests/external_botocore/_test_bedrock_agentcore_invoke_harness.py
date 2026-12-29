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

HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/test_harness-abcdefghij"
RUNTIME_SESSION_ID = "nr-python-agent-test-session-00000000"  # Must be at least 33 characters
MODEL_ID = "anthropic.claude-3-sonnet-20240229-v1:0"
SYSTEM_PROMPT = "You are a scientist."
PROMPT = "What is 212 degrees Fahrenheit converted to Celsius?"


def invoke_harness_kwargs(prompt, **overrides):
    kwargs = {
        "harnessArn": HARNESS_ARN,
        "runtimeSessionId": RUNTIME_SESSION_ID,
        "messages": [{"role": "user", "content": [{"text": prompt}]}],
        "systemPrompt": [{"text": SYSTEM_PROMPT}],
        "model": {"bedrockModelConfig": {"modelId": MODEL_ID, "temperature": 0.7, "maxTokens": 100}},
    }
    kwargs.update(overrides)
    # Overriding a parameter with None removes it from the request
    return {k: v for k, v in kwargs.items() if v is not None}


def _summary(request_id, number_of_messages, **attrs):
    summary = {
        "id": None,  # UUID that varies with each run
        "timestamp": None,
        "llm.conversation_id": "my-awesome-id",
        "llm.foo": "bar",
        "span_id": None,
        "trace_id": "trace-id",
        "request_id": request_id,
        "duration": None,  # Response time varies each test run
        "request.model": MODEL_ID,
        "response.model": MODEL_ID,
        "request.temperature": 0.7,
        "request.max_tokens": 100,
        "vendor": "bedrock",
        "ingest_source": "Python",
        "response.number_of_messages": number_of_messages,
    }
    summary.update(attrs)
    return ({"type": "LlmChatCompletionSummary"}, summary)


def _message(request_id, sequence, role, content, is_response=False, token_count=True):
    message = {
        "id": None,  # UUID that varies with each run
        "llm.conversation_id": "my-awesome-id",
        "llm.foo": "bar",
        "request_id": request_id,
        "span_id": None,
        "trace_id": "trace-id",
        "content": content,
        "role": role,
        "completion_id": None,
        "sequence": sequence,
        "response.model": MODEL_ID,
        "vendor": "bedrock",
        "ingest_source": "Python",
    }
    if token_count:
        message["token_count"] = 0
    if is_response:
        message["is_response"] = True
    else:
        # Only input messages are timestamped
        message["timestamp"] = None
    return ({"type": "LlmChatCompletionMessage"}, message)


_REQUEST_ID = "a1b2c3d4-0000-4000-8000-000000000001"
invoke_harness_expected_events = [
    _summary(
        _REQUEST_ID,
        4,
        **{
            "response.choices.finish_reason": "end_turn",
            "response.usage.prompt_tokens": 52,
            "response.usage.completion_tokens": 24,
            "response.usage.total_tokens": 76,
            "time_to_first_token": None,  # Varies each test run
        },
    ),
    _message(_REQUEST_ID, 0, "system", SYSTEM_PROMPT),
    _message(_REQUEST_ID, 1, "user", PROMPT),
    # Text from each assistant iteration of the agent loop is a separate output message
    _message(_REQUEST_ID, 2, "assistant", "Let me convert that for you.", is_response=True),
    _message(_REQUEST_ID, 3, "assistant", "212 degrees Fahrenheit is 100 degrees Celsius.", is_response=True),
]

_REQUEST_ID = "a1b2c3d4-0000-4000-8000-000000000002"
invoke_harness_tool_only_iteration_expected_events = [
    _summary(
        _REQUEST_ID,
        3,
        **{
            "response.choices.finish_reason": "end_turn",
            "response.usage.prompt_tokens": 10,
            "response.usage.completion_tokens": 5,
            "response.usage.total_tokens": 15,
            "time_to_first_token": None,  # Varies each test run
        },
    ),
    _message(_REQUEST_ID, 0, "system", SYSTEM_PROMPT),
    _message(_REQUEST_ID, 1, "user", "Tool call without text."),
    # The first assistant iteration only requested a tool and contained no text, so it is not recorded
    _message(_REQUEST_ID, 2, "assistant", "Done.", is_response=True),
]


def _sans_request_id(event):
    event[1].pop("request_id")
    return event


# Errors raised mid-stream carry no response metadata, so the request ID is not recorded, matching the
# behavior of other Bedrock streaming operations.
invoke_harness_stream_error_events = [
    _sans_request_id(_summary(None, 3, error=True)),
    _sans_request_id(_message(None, 0, "system", SYSTEM_PROMPT, token_count=False)),
    _sans_request_id(_message(None, 1, "user", "Stream error.", token_count=False)),
    _sans_request_id(_message(None, 2, "assistant", "Working on it", is_response=True, token_count=False)),
]

_REQUEST_ID = "a1b2c3d4-0000-4000-8000-000000000004"
invoke_harness_invalid_access_key_error_events = [
    _summary(_REQUEST_ID, 2, error=True),
    _message(_REQUEST_ID, 0, "system", SYSTEM_PROMPT, token_count=False),
    _message(_REQUEST_ID, 1, "user", "Invalid Token", token_count=False),
]

_REQUEST_ID = "a1b2c3d4-0000-4000-8000-000000000005"
invoke_harness_not_found_error_events = [
    _summary(_REQUEST_ID, 2, error=True),
    _message(_REQUEST_ID, 0, "system", SYSTEM_PROMPT, token_count=False),
    _message(_REQUEST_ID, 1, "user", "Harness does not exist.", token_count=False),
]
