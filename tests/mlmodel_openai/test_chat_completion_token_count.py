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

from unittest.mock import Mock, call

from newrelic.hooks.mlmodel_openai import _record_completion_success


def test_chat_completion_token_callback_with_text_parts():
    transaction = Mock(_custom_params={}, _llm_context_attrs=None)
    callback = Mock(side_effect=lambda model, content: len(content))
    transaction.settings.ai_monitoring.llm_token_count_callback = callback
    transaction.settings.ai_monitoring.record_content.enabled = False
    parts = [{"type": "text", "text": "hello "}, {"type": "text", "text": "world"}]
    messages = [{"role": "system", "content": "say"}, {"role": "user", "content": parts}]

    _record_completion_success(
        transaction=transaction,
        linking_metadata={},
        completion_id="completion",
        kwargs={"model": "request", "messages": messages},
        ft=Mock(duration=0.1),
        response_headers={},
        response={"model": "reply", "choices": [{"message": {"role": "assistant", "content": "yes"}}]},
    )

    assert callback.call_args_list == [call("request", "say hello world"), call("reply", "yes")]
    summary, *events = transaction.record_custom_event.call_args_list
    assert summary.args[0] == "LlmChatCompletionSummary"
    assert summary.args[1]["response.usage.total_tokens"] == 18
    assert [event.args[0] for event in events] == ["LlmChatCompletionMessage"] * 3
    assert all("content" not in event.args[1] for event in events)
    assert messages[1]["content"] is parts
