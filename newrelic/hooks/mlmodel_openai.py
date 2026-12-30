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

import json
import logging
import sys
import time
import traceback
import uuid

import openai

from newrelic.api.function_trace import FunctionTrace
from newrelic.api.time_trace import get_trace_linking_metadata
from newrelic.api.transaction import current_transaction
from newrelic.common.object_wrapper import ObjectProxy, wrap_function_wrapper
from newrelic.common.package_version_utils import get_package_version
from newrelic.common.signature import bind_args

OPENAI_VERSION = get_package_version("openai")
OPENAI_VERSION_TUPLE = tuple(map(int, OPENAI_VERSION.split(".")))
OPENAI_V1 = OPENAI_VERSION_TUPLE >= (1,)
EXCEPTION_HANDLING_FAILURE_LOG_MESSAGE = "Exception occurred in openai instrumentation: While reporting an exception in openai, another exception occurred. Report this issue to New Relic Support.\n%s"
RECORD_EVENTS_FAILURE_LOG_MESSAGE = "Exception occurred in OpenAI instrumentation: Failed to record LLM events. Please report this issue to New Relic Support.\n%s"
STREAM_PARSING_FAILURE_LOG_MESSAGE = "Exception occurred in OpenAI instrumentation: Failed to process event stream information. Please report this issue to New Relic Support.\n%s"

_logger = logging.getLogger(__name__)


def _is_streaming_response_wrapper(kwargs):
    # The SDK's with_streaming_response path re-wraps the same create method we instrument, so
    # this header it injects is the only signal that distinguishes it at the level we wrap.
    return (kwargs.get("extra_headers") or {}).get("X-Stainless-Raw-Response") == "stream"


def wrap_embedding_sync(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction or kwargs.get("stream", False) or _is_streaming_response_wrapper(kwargs):
        return wrapped(*args, **kwargs)
    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    # Obtain attributes to be stored on embedding events regardless of whether we hit an error
    embedding_id = str(uuid.uuid4())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/embedding/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        response = wrapped(*args, **kwargs)
    except Exception as exc:
        _record_embedding_error(
            transaction=transaction,
            embedding_id=embedding_id,
            linking_metadata=linking_metadata,
            kwargs=kwargs,
            ft=ft,
            exc=exc,
        )
        raise
    ft.__exit__(None, None, None)

    if not response:
        return response

    _record_embedding_success(
        transaction=transaction,
        embedding_id=embedding_id,
        linking_metadata=linking_metadata,
        kwargs=kwargs,
        ft=ft,
        response=response,
    )
    return response


def wrap_chat_completion_sync(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    # The .with_streaming_response. wrapper is not yet instrumented. Skip it for now.
    if _is_streaming_response_wrapper(kwargs):
        return wrapped(*args, **kwargs)

    request_timestamp = int(1000.0 * time.time())

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        return_val = wrapped(*args, **kwargs)
    except Exception as exc:
        _record_completion_error(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=kwargs,
            ft=ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )
        raise

    _handle_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=kwargs,
        ft=ft,
        return_val=return_val,
        request_timestamp=request_timestamp,
    )
    return return_val


def check_rate_limit_header(response_headers, header_name, is_int):
    if not response_headers:
        return None

    if header_name in response_headers:
        header_value = response_headers.get(header_name)
        if is_int:
            try:
                header_value = int(header_value)
            except Exception:
                pass
        return header_value
    else:
        return None


def create_chat_completion_message_event(
    *,
    transaction,
    input_message_list,
    completion_id,
    span_id,
    trace_id,
    response_model,
    response_id,
    request_id,
    llm_metadata,
    output_message_list,
    all_token_counts,
    request_timestamp=None,
):
    settings = getattr(transaction, "settings", None)

    # Loop through all input messages received from the create request and emit a custom event for each one
    for index, message in enumerate(input_message_list):
        message_content = message.get("content")

        # Response ID was set, append message index to it.
        if response_id:
            message_id = f"{response_id}-{int(index)}"
        # No response IDs, use random UUID
        else:
            message_id = str(uuid.uuid4())

        chat_completion_input_message_dict = {
            "id": message_id,
            "request_id": request_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "role": message.get("role"),
            "completion_id": completion_id,
            "sequence": index,
            "response.model": response_model,
            "vendor": "openai",
            "ingest_source": "Python",
        }

        if settings.ai_monitoring.record_content.enabled and message_content:
            chat_completion_input_message_dict["content"] = message_content

        if all_token_counts:
            chat_completion_input_message_dict["token_count"] = 0

        if request_timestamp:
            chat_completion_input_message_dict["timestamp"] = request_timestamp

        chat_completion_input_message_dict.update(llm_metadata)

        transaction.record_custom_event("LlmChatCompletionMessage", chat_completion_input_message_dict)

    if output_message_list:
        # Loop through all output messages received from the LLM response and emit a custom event for each one
        for index, message in enumerate(output_message_list):
            message_content = message.get("content")

            # Add offset of input_message_length so we don't receive any duplicate index values that match the input message IDs
            index += len(input_message_list)

            # Response ID was set, append message index to it.
            if response_id:
                message_id = f"{response_id}-{int(index)}"
            # No response IDs, use random UUID
            else:
                message_id = str(uuid.uuid4())

            chat_completion_output_message_dict = {
                "id": message_id,
                "request_id": request_id,
                "span_id": span_id,
                "trace_id": trace_id,
                "role": message.get("role"),
                "completion_id": completion_id,
                "sequence": index,
                "response.model": response_model,
                "vendor": "openai",
                "ingest_source": "Python",
                "is_response": True,
            }

            if settings.ai_monitoring.record_content.enabled and message_content:
                chat_completion_output_message_dict["content"] = message_content

            if all_token_counts:
                chat_completion_output_message_dict["token_count"] = 0

            chat_completion_output_message_dict.update(llm_metadata)

            transaction.record_custom_event("LlmChatCompletionMessage", chat_completion_output_message_dict)


async def wrap_embedding_async(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction or kwargs.get("stream", False) or _is_streaming_response_wrapper(kwargs):
        return await wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    # Obtain attributes to be stored on embedding events regardless of whether we hit an error
    embedding_id = str(uuid.uuid4())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/embedding/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        response = await wrapped(*args, **kwargs)
    except Exception as exc:
        _record_embedding_error(
            transaction=transaction,
            embedding_id=embedding_id,
            linking_metadata=linking_metadata,
            kwargs=kwargs,
            ft=ft,
            exc=exc,
        )
        raise
    ft.__exit__(None, None, None)

    if not response:
        return response

    _record_embedding_success(
        transaction=transaction,
        embedding_id=embedding_id,
        linking_metadata=linking_metadata,
        kwargs=kwargs,
        ft=ft,
        response=response,
    )
    return response


def _record_embedding_success(*, transaction, embedding_id, linking_metadata, kwargs, ft, response):
    settings = getattr(transaction, "settings", None)
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")
    try:
        response_headers = getattr(response, "_nr_response_headers", {})
        input_ = kwargs.get("input")

        attribute_response = response
        # In v1, response objects are pydantic models so this function call converts the
        # object back to a dictionary for backwards compatibility.
        if OPENAI_V1:
            if hasattr(response, "model_dump"):
                attribute_response = response.model_dump()
            elif hasattr(response, "http_response") and hasattr(response.http_response, "text"):
                # This is for the .with_raw_response. wrapper.  This is expected
                # to change, but the return type for now is the following:
                # openai._legacy_response.LegacyAPIResponse
                attribute_response = json.loads(response.http_response.text.strip())

        request_id = response_headers.get("x-request-id")
        response_model = attribute_response.get("model")
        organization = (
            response_headers.get("openai-organization")
            if OPENAI_V1
            else getattr(attribute_response, "organization", None)
        )

        response_total_tokens = attribute_response.get("usage", {}).get("total_tokens") if response else None

        total_tokens = (
            settings.ai_monitoring.llm_token_count_callback(response_model, input_)
            if settings.ai_monitoring.llm_token_count_callback and input_
            else response_total_tokens
        )

        full_embedding_response_dict = {
            "id": embedding_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "request.model": kwargs.get("model") or kwargs.get("engine"),
            "request_id": request_id,
            "duration": ft.duration * 1000,
            "response.model": response_model,
            "response.organization": organization,
            "response.headers.llmVersion": response_headers.get("openai-version") or None,
            "response.headers.ratelimitLimitRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-limit-requests", True
            ),
            "response.headers.ratelimitLimitTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-limit-tokens", True
            ),
            "response.headers.ratelimitResetTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-reset-tokens", False
            ),
            "response.headers.ratelimitResetRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-reset-requests", False
            ),
            "response.headers.ratelimitRemainingTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-remaining-tokens", True
            ),
            "response.headers.ratelimitRemainingRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-remaining-requests", True
            ),
            "response.usage.total_tokens": total_tokens,
            "vendor": "openai",
            "ingest_source": "Python",
        }
        if settings.ai_monitoring.record_content.enabled:
            full_embedding_response_dict["input"] = input_
        full_embedding_response_dict.update(_get_llm_attributes(transaction))
        transaction.record_custom_event("LlmEmbedding", full_embedding_response_dict)
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def _record_embedding_error(*, transaction, embedding_id, linking_metadata, kwargs, ft, exc):
    settings = getattr(transaction, "settings", None)
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")
    model = kwargs.get("model") or kwargs.get("engine")
    input_ = kwargs.get("input")

    exc_organization = None
    notice_error_attributes = {}
    try:
        if OPENAI_V1:
            response = getattr(exc, "response", None)
            response_headers = getattr(response, "headers", None) or {}
            exc_organization = response_headers.get("openai-organization")
            # There appears to be a bug here in openai v1 where despite having code,
            # param, etc in the error response, they are not populated on the exception
            # object so grab them from the response body object instead.
            body = getattr(exc, "body", None) or {}
            notice_error_attributes = {
                "http.statusCode": getattr(exc, "status_code", None),
                "error.message": body.get("message"),
                "error.code": body.get("code"),
                "error.param": body.get("param"),
                "embedding_id": embedding_id,
            }
        else:
            exc_organization = getattr(exc, "organization", None)
            notice_error_attributes = {
                "http.statusCode": getattr(exc, "http_status", None),
                "error.message": getattr(exc, "_message", None),
                "error.code": getattr(getattr(exc, "error", None), "code", None),
                "error.param": getattr(exc, "param", None),
                "embedding_id": embedding_id,
            }
    except Exception:
        _logger.warning(EXCEPTION_HANDLING_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))

    message = notice_error_attributes.pop("error.message", None)
    if message:
        exc._nr_message = message
    ft.notice_error(attributes=notice_error_attributes)
    # Exit the trace now so that the duration is calculated.
    ft.__exit__(*sys.exc_info())

    try:
        error_embedding_dict = {
            "id": embedding_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "token_count": (
                settings.ai_monitoring.llm_token_count_callback(model, input_)
                if settings.ai_monitoring.llm_token_count_callback
                else None
            ),
            "request.model": model,
            "vendor": "openai",
            "ingest_source": "Python",
            "response.organization": exc_organization,
            "duration": ft.duration * 1000,
            "error": True,
        }
        if settings.ai_monitoring.record_content.enabled:
            error_embedding_dict["input"] = input_
        error_embedding_dict.update(_get_llm_attributes(transaction))
        transaction.record_custom_event("LlmEmbedding", error_embedding_dict)
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


async def wrap_chat_completion_async(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return await wrapped(*args, **kwargs)

    # The .with_streaming_response. wrapper is not yet instrumented. Skip it for now.
    if _is_streaming_response_wrapper(kwargs):
        return await wrapped(*args, **kwargs)

    request_timestamp = int(1000.0 * time.time())

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        return_val = await wrapped(*args, **kwargs)
    except Exception as exc:
        _record_completion_error(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=kwargs,
            ft=ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )
        raise

    _handle_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=kwargs,
        ft=ft,
        return_val=return_val,
        request_timestamp=request_timestamp,
    )
    return return_val


def _handle_completion_success(
    *, transaction, linking_metadata, completion_id, kwargs, ft, return_val, request_timestamp=None, responses_api=False
):
    settings = getattr(transaction, "settings", None)
    stream = kwargs.get("stream", False)

    # Only if streaming and streaming monitoring is enabled and the response is not empty
    # do we not exit the function trace.
    if not stream or not settings.ai_monitoring.streaming.enabled or not return_val:
        ft.__exit__(None, None, None)

    # If the return value is empty or stream monitoring is disabled exit early.
    if not return_val or (stream and not settings.ai_monitoring.streaming.enabled):
        return
    if stream:
        try:
            # The function trace will be exited when in the final iteration of the response
            # generator.
            return_val._nr_ft = ft
            return_val._nr_metadata = linking_metadata
            return_val._nr_openai_attrs = getattr(return_val, "_nr_openai_attrs", {})
            # Marker so _record_stream_chunk parses Responses events instead of Chat Completions chunks.
            return_val._nr_openai_attrs["_nr_response_api"] = responses_api
            return_val._nr_openai_attrs["messages"] = kwargs.get("messages", [])
            return_val._nr_openai_attrs["temperature"] = kwargs.get("temperature")
            return_val._nr_openai_attrs["max_tokens"] = kwargs.get("max_tokens") or kwargs.get("max_completion_tokens")
            return_val._nr_openai_attrs["model"] = kwargs.get("model") or kwargs.get("engine")
            return
        except Exception:
            _logger.warning(STREAM_PARSING_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))

    try:
        # If response is not a stream generator, record the event data.
        # Coercion happens inside the try block so a malformed response body can't raise into the
        # user's OpenAI call.
        response = None if stream else _coerce_openai_response_to_dict(return_val)
        response_headers = getattr(return_val, "_nr_response_headers", {})

        if responses_api:
            # Merge the extracted response attributes into kwargs and record via the shared
            # response=None branch, exactly as the streaming path does. Set the
            # response to None here to indicate attr extraction has already happened.
            kwargs.update(_responses_api_response_attrs(response))
            response = None  # Avoids later attr extraction logic.

        _record_completion_success(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=kwargs,
            ft=ft,
            response_headers=response_headers,
            response=response,
            request_timestamp=request_timestamp,
        )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def _record_completion_success(
    *, transaction, linking_metadata, completion_id, kwargs, ft, response_headers, response, request_timestamp=None
):
    settings = getattr(transaction, "settings", None)
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")

    try:
        if response:
            response_model = response.get("model")
            response_id = response.get("id")
            token_usage = response.get("usage") or {}
            output_message_list = []
            finish_reason = None
            choices = response.get("choices") or []
            if choices:
                output_message_list = [
                    choices[0].get("message") or {"content": choices[0].get("text"), "role": "assistant"}
                ]
                finish_reason = choices[0].get("finish_reason")
            if "tool_calls" in output_message_list[0] and not output_message_list[0].get("content"):
                output_message_list = []
        else:
            response_model = kwargs.get("response.model")
            response_id = kwargs.get("id")
            token_usage = kwargs.get("response.usage") or {}
            finish_reason = kwargs.get("finish_reason")
            content = kwargs.get("content")
            # Tool-call responses may carry an empty content string; in that case the
            # relevant content is already captured in input_message_list, so we skip
            # recording an empty output message.
            is_empty_tool_call_response = finish_reason and "tool_call" in finish_reason and not content
            if not is_empty_tool_call_response and content is not None:
                output_message_list = [{"content": content, "role": kwargs.get("role")}]
            else:
                output_message_list = []

        request_model = kwargs.get("model") or kwargs.get("engine")

        messages = kwargs.get("messages") or [{"content": kwargs.get("prompt"), "role": "user"}]
        input_message_list = list(messages)

        # Token counts default to those reported in the response object if available,
        # but the user registered callback below may override them.
        response_prompt_tokens = token_usage.get("prompt_tokens")
        response_completion_tokens = token_usage.get("completion_tokens")
        response_total_tokens = token_usage.get("total_tokens")

        # If the user has registered a callback to compute token counts it should always be preferred.
        token_count_callback = settings.ai_monitoring.llm_token_count_callback
        if token_count_callback:
            input_contents = []
            for message in input_message_list:
                content = message.get("content")
                # Join text parts within a Chat message without adding separators between them.
                if (
                    response is not None
                    and "messages" in kwargs
                    and isinstance(content, list)
                    and all(
                        isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
                        for part in content
                    )
                ):
                    content = "".join(part["text"] for part in content)
                if content:
                    input_contents.append(content)
            input_message_content = " ".join(input_contents)
            if input_message_content:
                response_prompt_tokens = token_count_callback(request_model, input_message_content)
            output_message_content = " ".join(content for msg in output_message_list if (content := msg.get("content")))
            if output_message_content:
                response_completion_tokens = token_count_callback(response_model, output_message_content)

        # Prefer the sum of individual counts as the total whenever both are available.
        # This ensures consistency in the event that the token counting callback has reported
        # different values for prompt or completion tokens.
        if response_prompt_tokens and response_completion_tokens:
            response_total_tokens = response_prompt_tokens + response_completion_tokens

        all_token_counts = bool(response_prompt_tokens and response_completion_tokens and response_total_tokens)

        request_id = response_headers.get("x-request-id")
        organization = response_headers.get("openai-organization") or getattr(response, "organization", None)

        full_chat_completion_summary_dict = {
            "id": completion_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "request.model": request_model,
            "request.temperature": kwargs.get("temperature"),
            # Later gpt models may use "max_completion_tokens" instead of "max_tokens"
            "request.max_tokens": kwargs.get("max_tokens") or kwargs.get("max_completion_tokens"),
            "vendor": "openai",
            "ingest_source": "Python",
            "request_id": request_id,
            "duration": ft.duration * 1000,
            "response.model": response_model,
            "response.organization": organization,
            "response.choices.finish_reason": finish_reason,
            "response.headers.llmVersion": response_headers.get("openai-version"),
            "response.headers.ratelimitLimitRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-limit-requests", True
            ),
            "response.headers.ratelimitLimitTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-limit-tokens", True
            ),
            "response.headers.ratelimitResetTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-reset-tokens", False
            ),
            "response.headers.ratelimitResetRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-reset-requests", False
            ),
            "response.headers.ratelimitRemainingTokens": check_rate_limit_header(
                response_headers, "x-ratelimit-remaining-tokens", True
            ),
            "response.headers.ratelimitRemainingRequests": check_rate_limit_header(
                response_headers, "x-ratelimit-remaining-requests", True
            ),
            "response.headers.ratelimitLimitTokensUsageBased": check_rate_limit_header(
                response_headers, "x-ratelimit-limit-tokens_usage_based", True
            ),
            "response.headers.ratelimitResetTokensUsageBased": check_rate_limit_header(
                response_headers, "x-ratelimit-reset-tokens_usage_based", False
            ),
            "response.headers.ratelimitRemainingTokensUsageBased": check_rate_limit_header(
                response_headers, "x-ratelimit-remaining-tokens_usage_based", True
            ),
            "response.number_of_messages": len(input_message_list) + len(output_message_list),
            "timestamp": request_timestamp,
        }

        if all_token_counts:
            full_chat_completion_summary_dict["response.usage.prompt_tokens"] = response_prompt_tokens
            full_chat_completion_summary_dict["response.usage.completion_tokens"] = response_completion_tokens
            full_chat_completion_summary_dict["response.usage.total_tokens"] = response_total_tokens

        llm_metadata = _get_llm_attributes(transaction)

        if "time_to_first_token" in kwargs:
            full_chat_completion_summary_dict["time_to_first_token"] = kwargs.get("time_to_first_token")

        full_chat_completion_summary_dict.update(llm_metadata)
        transaction.record_custom_event("LlmChatCompletionSummary", full_chat_completion_summary_dict)

        create_chat_completion_message_event(
            transaction=transaction,
            input_message_list=input_message_list,
            completion_id=completion_id,
            span_id=span_id,
            trace_id=trace_id,
            response_model=response_model,
            response_id=response_id,
            request_id=request_id,
            llm_metadata=llm_metadata,
            output_message_list=output_message_list,
            all_token_counts=all_token_counts,
            request_timestamp=request_timestamp,
        )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def _record_completion_error(*, transaction, linking_metadata, completion_id, kwargs, ft, exc, request_timestamp=None):
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")
    request_message_list = kwargs.get("messages", None) or []
    notice_error_attributes = {}

    try:
        if OPENAI_V1:
            response = getattr(exc, "response", None)
            response_headers = getattr(response, "headers", None) or {}
            exc_organization = response_headers.get("openai-organization")
            # There appears to be a bug here in openai v1 where despite having code,
            # param, etc in the error response, they are not populated on the exception
            # object so grab them from the response body object instead.
            body = getattr(exc, "body", None) or {}
            notice_error_attributes = {
                "http.statusCode": getattr(exc, "status_code", None),
                "error.message": body.get("message"),
                "error.code": body.get("code"),
                "error.param": body.get("param"),
                "completion_id": completion_id,
            }
        else:
            exc_organization = getattr(exc, "organization", None)
            notice_error_attributes = {
                "http.statusCode": getattr(exc, "http_status", None),
                "error.message": getattr(exc, "_message", None),
                "error.code": getattr(getattr(exc, "error", None), "code", None),
                "error.param": getattr(exc, "param", None),
                "completion_id": completion_id,
            }
    except Exception:
        _logger.warning(EXCEPTION_HANDLING_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))
    # Override the default message if it is not empty.
    message = notice_error_attributes.pop("error.message", None)
    if message:
        exc._nr_message = message

    ft.notice_error(attributes=notice_error_attributes)
    # Stop the span now so we compute the duration before we create the events.
    ft.__exit__(*sys.exc_info())

    try:
        # In a rare case where we are streaming the response and we do get back a request
        # and response id, even though an error was encountered, record them.
        response_headers = kwargs.get("response_headers") or {}
        request_id = response_headers.get("x-request-id")
        response_id = kwargs.get("id")
        request_model = kwargs.get("model") or kwargs.get("engine")
        error_chat_completion_dict = {
            "id": completion_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "response.number_of_messages": len(request_message_list),
            "request.model": request_model,
            "request.temperature": kwargs.get("temperature"),
            "request.max_tokens": kwargs.get("max_tokens") or kwargs.get("max_completion_tokens"),
            "vendor": "openai",
            "ingest_source": "Python",
            "response.organization": exc_organization,
            "duration": ft.duration * 1000,
            "error": True,
            "timestamp": request_timestamp,
        }
        llm_metadata = _get_llm_attributes(transaction)
        error_chat_completion_dict.update(llm_metadata)
        transaction.record_custom_event("LlmChatCompletionSummary", error_chat_completion_dict)

        output_message_list = []
        if "content" in kwargs:
            output_message_list = [{"content": kwargs.get("content"), "role": kwargs.get("role")}]

        create_chat_completion_message_event(
            transaction=transaction,
            input_message_list=request_message_list,
            completion_id=completion_id,
            span_id=span_id,
            trace_id=trace_id,
            response_model=kwargs.get("response.model"),
            response_id=response_id,
            request_id=request_id,
            llm_metadata=llm_metadata,
            output_message_list=output_message_list,
            # We do not record token counts in error cases, so set all_token_counts to True so the pipeline tokenizer does not run
            all_token_counts=True,
            request_timestamp=request_timestamp,
        )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def _coerce_openai_response_to_dict(return_val):
    """Convert an OpenAI v1 response object into a plain dict for backwards-compatible attr extraction.

    v1 response objects are pydantic models; the .with_raw_response. wrapper instead returns a
    LegacyAPIResponse carrying the raw JSON text. Anything else (e.g. v0 objects) is returned as-is.
    """
    response = return_val
    if OPENAI_V1:
        if hasattr(response, "model_dump"):
            response = response.model_dump()
        elif hasattr(response, "http_response") and hasattr(response.http_response, "text"):
            # This is for the .with_raw_response. wrapper.  This is expected
            # to change, but the return type for now is the following:
            # openai._legacy_response.LegacyAPIResponse
            response = json.loads(response.http_response.text.strip())
    return response


def _responses_api_request_attrs(kwargs):
    """Extract attributes from the Responses API's request kwargs. Shared by streaming and non-streaming paths."""
    input_ = kwargs.get("input")
    messages = []
    if kwargs.get("instructions"):
        messages.append({"content": kwargs["instructions"], "role": "system"})
    if isinstance(input_, str):
        messages.append({"content": input_, "role": "user"})
    elif isinstance(input_, (list, tuple)):
        for item in input_:
            # Only items with a role are messages. function_call / function_call_output items carry no role,
            # so they are skipped here, mirroring chat_completion suppression of content-less tool-call messages.
            if isinstance(item, dict) and item.get("role") is not None:
                content = item.get("content")
                # Content is a string, or a list of typed parts each carrying `text`.
                if isinstance(content, (list, tuple)):
                    content = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
                messages.append({"content": content, "role": item["role"]})

    return {
        "messages": messages,
        "model": kwargs.get("model"),
        "temperature": kwargs.get("temperature"),
        "max_tokens": kwargs.get("max_output_tokens"),
        "stream": kwargs.get("stream", False),
    }


def _responses_api_response_attrs(response):
    """Extract attributes from the Responses API's Response object. Shared by streaming and non-streaming paths."""
    response = response or {}
    output = response.get("output") or []

    # Response content exists in output items of type "message", inside content parts of type "output_text".
    # Tool-call-only responses have no message items; content stays None so no empty output message is recorded.
    message_items = [item for item in output if isinstance(item, dict) and item.get("type") == "message"]
    content = (
        "".join(
            part.get("text")
            for item in message_items
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "output_text" and part.get("text")
        )
        if message_items
        else None
    )

    # A tool-call turn may include an empty-text message item alongside the function_call item, which
    # would yield content="". The Responses API has no "tool_calls" finish_reason for
    # _record_completion_success to key off of (as the Chat Completions path does), so normalize that
    # empty string to None, which it treats as "no output message to record". The tool call itself is
    # echoed back in the input on the following turn, so nothing is lost.
    if content == "" and any(isinstance(item, dict) and item.get("type") == "function_call" for item in output):
        content = None

    # The Responses API has no per choice finish_reason.
    # Use incomplete_details.reason if it exists, or fall back to status.
    incomplete_details = response.get("incomplete_details") or {}

    # Pull usage object once and unpack below
    usage = response.get("usage") or {}

    return {
        "response.model": response.get("model"),
        "id": response.get("id"),
        "response.usage": {
            "prompt_tokens": usage.get("input_tokens"),
            "completion_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"),
        },
        "content": content,
        "role": "assistant",
        "finish_reason": incomplete_details.get("reason") or response.get("status"),
        "error": (response.get("error") or {}) if response.get("status") == "failed" else None,
    }


def _failed_response_kwargs(return_val, kwargs):
    """Return kwargs for error recording if a non-streamed Response has status "failed", otherwise None."""
    if kwargs.get("stream"):
        return None
    try:
        # .with_raw_response returns a LegacyAPIResponse; parse() caches its result for the caller.
        response = return_val.parse() if hasattr(return_val, "http_response") else return_val
        if getattr(response, "status", None) != "failed":
            return None
        attrs = _responses_api_response_attrs(response.model_dump())
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))
        return None
    return {
        **kwargs,
        "id": attrs["id"],
        "response.model": attrs["response.model"],
        "response_headers": getattr(return_val, "_nr_response_headers", {}),
        "error": attrs["error"],
    }


def _record_responses_failure(*, transaction, linking_metadata, completion_id, kwargs, ft, request_timestamp):
    # A failed Response arrives as a normal return value rather than an exception, so raise the
    # OpenAIError the SDK uses for other failures to give notice_error an active exception to capture.
    try:
        error = kwargs.get("error")
        error = error if isinstance(error, dict) else {}
        try:
            raise openai.OpenAIError
        except openai.OpenAIError as exc:
            _record_completion_error(
                transaction=transaction,
                linking_metadata=linking_metadata,
                completion_id=completion_id,
                kwargs=kwargs,
                ft=ft,
                exc=exc,
                request_timestamp=request_timestamp,
            )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def wrap_responses_sync(wrapped, instance, args, kwargs):
    """Instrument openai.resources.responses.Responses.create() and .parse()."""
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    # The .with_streaming_response. wrapper is not yet instrumented. Skip it for now.
    if _is_streaming_response_wrapper(kwargs):
        return wrapped(*args, **kwargs)

    request_timestamp = int(1000.0 * time.time())

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())
    nr_kwargs = _responses_api_request_attrs(kwargs)

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        return_val = wrapped(*args, **kwargs)
    except Exception as exc:
        _record_completion_error(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=nr_kwargs,
            ft=ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )
        raise

    failure_kwargs = _failed_response_kwargs(return_val, nr_kwargs)
    if failure_kwargs is not None:
        _record_responses_failure(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=failure_kwargs,
            ft=ft,
            request_timestamp=request_timestamp,
        )
        return return_val

    _handle_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=nr_kwargs,
        ft=ft,
        return_val=return_val,
        request_timestamp=request_timestamp,
        responses_api=True,
    )
    return return_val


async def wrap_responses_async(wrapped, instance, args, kwargs):
    """Instrument openai.resources.responses.AsyncResponses.create() and .parse()."""
    transaction = current_transaction()
    if not transaction:
        return await wrapped(*args, **kwargs)

    # The .with_streaming_response. wrapper is not yet instrumented. Skip it for now.
    if _is_streaming_response_wrapper(kwargs):
        return await wrapped(*args, **kwargs)

    request_timestamp = int(1000.0 * time.time())

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("OpenAI", OPENAI_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())
    nr_kwargs = _responses_api_request_attrs(kwargs)

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/OpenAI")
    ft.__enter__()
    linking_metadata = get_trace_linking_metadata()
    try:
        return_val = await wrapped(*args, **kwargs)
    except Exception as exc:
        _record_completion_error(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=nr_kwargs,
            ft=ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )
        raise

    failure_kwargs = _failed_response_kwargs(return_val, nr_kwargs)
    if failure_kwargs is not None:
        _record_responses_failure(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=failure_kwargs,
            ft=ft,
            request_timestamp=request_timestamp,
        )
        return return_val

    _handle_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=nr_kwargs,
        ft=ft,
        return_val=return_val,
        request_timestamp=request_timestamp,
        responses_api=True,
    )
    return return_val


def wrap_convert_to_openai_object(wrapped, instance, args, kwargs):
    """Obtain reponse headers for v0."""
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    resp = args[0]
    returned_response = wrapped(*args, **kwargs)

    if isinstance(returned_response, openai.openai_object.OpenAIObject) and isinstance(
        resp, openai.openai_response.OpenAIResponse
    ):
        returned_response._nr_response_headers = getattr(resp, "_headers", {})

    return returned_response


def wrap_base_client_process_response_sync(wrapped, instance, args, kwargs):
    """Obtain response headers for v1."""
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    bound_args = bind_args(wrapped, args, kwargs)
    nr_response_headers = getattr(bound_args["response"], "headers", None) or {}

    return_val = wrapped(*args, **kwargs)
    return_val._nr_response_headers = nr_response_headers
    return return_val


async def wrap_base_client_process_response_async(wrapped, instance, args, kwargs):
    """Obtain response headers for v1."""
    transaction = current_transaction()
    if not transaction:
        return await wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    bound_args = bind_args(wrapped, args, kwargs)
    nr_response_headers = getattr(bound_args["response"], "headers", None) or {}
    return_val = await wrapped(*args, **kwargs)
    return_val._nr_response_headers = nr_response_headers
    return return_val


class LLMStreamProxy(ObjectProxy):
    def __init__(self, wrapped):
        super().__init__(wrapped)
        self._nr_request_timestamp = int(1000.0 * time.time())
        # Set once the function trace is exited and events are recorded, so any later chunk, StopIteration,
        # or error does not record again.
        self._nr_finalized = False

    def __iter__(self):
        return self

    def __next__(self):
        transaction = current_transaction()
        if not transaction:
            return self.__wrapped__.__next__()

        return_val = None
        try:
            return_val = self.__wrapped__.__next__()
            _record_stream_chunk(self, return_val)
        except StopIteration:
            _record_events_on_stop_iteration(self, transaction, self._nr_request_timestamp)
            raise
        except Exception as exc:
            _handle_streaming_completion_error(
                stream_proxy=self, transaction=transaction, exc=exc, request_timestamp=self._nr_request_timestamp
            )
            raise

        return return_val

    def close(self):
        return self.__wrapped__.close()


def _record_stream_chunk(stream_proxy, return_val):
    """
    Record a stream chunk emitted by OpenAI.

    Dispatches the bulk of the work to separate functions for OpenAI ChatCompletions vs Responses APIs.
    """
    transaction = current_transaction()
    if return_val and not stream_proxy._nr_finalized:
        try:
            if OPENAI_V1:
                if getattr(return_val, "data", "").startswith("[DONE]"):
                    _record_events_on_stop_iteration(stream_proxy, transaction, stream_proxy._nr_request_timestamp)
                    return
                return_val = return_val.json()
                stream_proxy._nr_openai_attrs["response_headers"] = getattr(stream_proxy, "_nr_response_headers", {})
            else:
                stream_proxy._nr_openai_attrs["response_headers"] = getattr(return_val, "_nr_response_headers", {})

            # Responses API stream events use a different schema than Chat Completions chunks.
            if stream_proxy._nr_openai_attrs.get("_nr_response_api"):
                _record_responses_stream_event(stream_proxy, return_val)
            else:
                _record_chat_completion_stream_event(stream_proxy, return_val)
        except Exception:
            _logger.warning(STREAM_PARSING_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))


def _record_chat_completion_stream_event(stream_proxy, event):
    """
    Record a stream event emitted by the Chat Completion API.

    We keep a record of stream events as they arrive, and when the stream finishes we emit the events
    from the agent as LLMChatCompletionMessage events using the shared _record_completion_success
    function.

    This function helps to stores these attributes in a common format for the two different
    OpenAI endpoints which produce different event shapes.
    """

    choices = event.get("choices") or []
    stream_proxy._nr_openai_attrs["response.model"] = event.get("model")
    stream_proxy._nr_openai_attrs["id"] = event.get("id")
    stream_proxy._nr_openai_attrs["response.organization"] = event.get("organization")
    stream_proxy._nr_openai_attrs["response.usage"] = event.get("usage")
    if choices:
        delta = choices[0].get("delta") or {}
        if delta:
            if delta.get("content") and "time_to_first_token" not in stream_proxy._nr_openai_attrs:
                stream_proxy._nr_openai_attrs["time_to_first_token"] = (
                    int(1000.0 * time.time()) - stream_proxy._nr_request_timestamp
                )
            stream_proxy._nr_openai_attrs["content"] = stream_proxy._nr_openai_attrs.get("content", "") + (
                delta.get("content") or ""
            )
            stream_proxy._nr_openai_attrs["role"] = stream_proxy._nr_openai_attrs.get("role") or delta.get("role")
        stream_proxy._nr_openai_attrs["finish_reason"] = choices[0].get("finish_reason")


def _record_responses_stream_event(stream_proxy, event):
    """
    Record a stream event emitted by the Responses API.

    We keep a record of stream events as they arrive, and when the stream finishes we emit the events
    from the agent as LLMChatCompletionMessage events using the shared _record_completion_success
    function.

    This function helps to stores these attributes in a common format for the two different
    OpenAI endpoints which produce different event shapes.
    """
    event_type = event.get("type")
    request_timestamp = stream_proxy._nr_request_timestamp
    if event_type == "response.output_text.delta":
        delta = event.get("delta") or ""
        if delta and "time_to_first_token" not in stream_proxy._nr_openai_attrs:
            stream_proxy._nr_openai_attrs["time_to_first_token"] = int(1000.0 * time.time()) - request_timestamp
        stream_proxy._nr_openai_attrs["content"] = stream_proxy._nr_openai_attrs.get("content", "") + delta
        stream_proxy._nr_openai_attrs["role"] = stream_proxy._nr_openai_attrs.get("role") or "assistant"
    elif event_type in ("response.completed", "response.incomplete", "response.failed"):
        response = _responses_api_response_attrs(event.get("response") or {})
        stream_proxy._nr_openai_attrs["response.model"] = response["response.model"]
        stream_proxy._nr_openai_attrs["id"] = response["id"]
        stream_proxy._nr_openai_attrs["response.usage"] = response["response.usage"]
        stream_proxy._nr_openai_attrs["finish_reason"] = response["finish_reason"]
        stream_proxy._nr_openai_attrs["error"] = response["error"]
        # With Responses, there is no [DONE] sentinel. If a StopIteration is never raised, the FunctionTrace
        # is left open which prevents the parent spans from being recorded. We record the relevant events
        # here and finalize the proxy to avoid this.
        _record_events_on_stop_iteration(stream_proxy, current_transaction(), request_timestamp)
    elif event_type in ("error", "response.error"):
        # Error events carry the error details at the top level rather than on a Response object. Consumers
        # stop iterating once these arrive too, so record the failure now for the same reason as above.
        stream_proxy._nr_openai_attrs["error"] = {
            "message": event.get("message"),
            "code": event.get("code"),
            "param": event.get("param"),
        }
        _record_events_on_stop_iteration(stream_proxy, current_transaction(), request_timestamp)


def _record_events_on_stop_iteration(stream_proxy, transaction, request_timestamp=None):
    if hasattr(stream_proxy, "_nr_ft") and not stream_proxy._nr_finalized:
        stream_proxy._nr_finalized = True
        # We first check for our saved linking metadata before making a new call to get_trace_linking_metadata
        # Directly calling get_trace_linking_metadata() causes the incorrect span ID to be captured and associated with the LLM call
        # This leads to incorrect linking of the LLM call in the UI
        linking_metadata = stream_proxy._nr_metadata or get_trace_linking_metadata()
        openai_attrs = getattr(stream_proxy, "_nr_openai_attrs", {})
        if openai_attrs.get("error") is not None:
            _record_responses_failure(
                transaction=transaction,
                linking_metadata=linking_metadata,
                completion_id=str(uuid.uuid4()),
                kwargs=openai_attrs,
                ft=stream_proxy._nr_ft,
                request_timestamp=request_timestamp,
            )
            openai_attrs.clear()
            return
        stream_proxy._nr_ft.__exit__(None, None, None)
        try:
            # If there are no openai attrs exit early as there's no data to record.
            if not openai_attrs:
                return

            completion_id = str(uuid.uuid4())
            response_headers = openai_attrs.get("response_headers") or {}
            _record_completion_success(
                transaction=transaction,
                linking_metadata=linking_metadata,
                completion_id=completion_id,
                kwargs=openai_attrs,
                ft=stream_proxy._nr_ft,
                response_headers=response_headers,
                response=None,
                request_timestamp=request_timestamp,
            )
        except Exception:
            _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, traceback.format_exception(*sys.exc_info()))
        finally:
            # Clear cached data as this can be very large.
            # Note this is also important for not reporting the events twice. In openai v1
            # there are two loops around the iterator, the second is meant to clear the
            # stream since there is a condition where the iterator may exit before all the
            # stream contents is read. This results in StopIteration being raised twice
            # instead of once at the end of the loop.
            if hasattr(stream_proxy, "_nr_openai_attrs"):
                stream_proxy._nr_openai_attrs.clear()


def _handle_streaming_completion_error(*, stream_proxy, transaction, exc, request_timestamp=None):
    if hasattr(stream_proxy, "_nr_ft") and not stream_proxy._nr_finalized:
        stream_proxy._nr_finalized = True
        openai_attrs = getattr(stream_proxy, "_nr_openai_attrs", {})

        # If there are no openai attrs exit early as there's no data to record.
        if not openai_attrs:
            stream_proxy._nr_ft.__exit__(*sys.exc_info())
            return
        linking_metadata = get_trace_linking_metadata()
        completion_id = str(uuid.uuid4())
        _record_completion_error(
            transaction=transaction,
            linking_metadata=linking_metadata,
            completion_id=completion_id,
            kwargs=openai_attrs,
            ft=stream_proxy._nr_ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )


class AsyncLLMStreamProxy(ObjectProxy):
    def __init__(self, wrapped):
        super().__init__(wrapped)
        self._nr_request_timestamp = int(1000.0 * time.time())
        # Set once the function trace is exited and events are recorded, so any later chunk, StopIteration,
        # or error does not record again.
        self._nr_finalized = False

    def __aiter__(self):
        self._nr_wrapped_iter = self.__wrapped__.__aiter__()
        return self

    async def __anext__(self):
        transaction = current_transaction()
        if not transaction:
            return await self._nr_wrapped_iter.__anext__()

        return_val = None
        try:
            return_val = await self._nr_wrapped_iter.__anext__()
            _record_stream_chunk(self, return_val)
        except StopAsyncIteration:
            _record_events_on_stop_iteration(self, transaction, self._nr_request_timestamp)
            raise
        except Exception as exc:
            _handle_streaming_completion_error(
                stream_proxy=self, transaction=transaction, exc=exc, request_timestamp=self._nr_request_timestamp
            )
            raise
        return return_val

    async def aclose(self):
        return await self.__wrapped__.aclose()


def wrap_stream_iter_events_sync(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled or not settings.ai_monitoring.streaming.enabled:
        return wrapped(*args, **kwargs)

    return_val = wrapped(*args, **kwargs)
    proxied_return_val = LLMStreamProxy(return_val)
    set_attrs_on_generator_proxy(proxied_return_val, instance)
    return proxied_return_val


def wrap_stream_iter_events_async(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled or not settings.ai_monitoring.streaming.enabled:
        return wrapped(*args, **kwargs)

    return_val = wrapped(*args, **kwargs)
    proxied_return_val = AsyncLLMStreamProxy(return_val)
    set_attrs_on_generator_proxy(proxied_return_val, instance)
    return proxied_return_val


def set_attrs_on_generator_proxy(proxy, instance):
    """Pass the nr attributes to the generator proxy."""
    if hasattr(instance, "_nr_ft"):
        proxy._nr_ft = instance._nr_ft
    if hasattr(instance, "_nr_response_headers"):
        proxy._nr_response_headers = instance._nr_response_headers
    if hasattr(instance, "_nr_openai_attrs"):
        proxy._nr_openai_attrs = instance._nr_openai_attrs
    if hasattr(instance, "_nr_metadata"):
        proxy._nr_metadata = instance._nr_metadata


def wrap_engine_api_resource_create_sync(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    stream = is_stream(wrapped, args, kwargs)
    return_val = wrapped(*args, **kwargs)
    if stream and settings.ai_monitoring.streaming.enabled:
        return LLMStreamProxy(return_val)
    else:
        return return_val


async def wrap_engine_api_resource_create_async(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return await wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    stream = is_stream(wrapped, args, kwargs)
    return_val = await wrapped(*args, **kwargs)
    if stream and settings.ai_monitoring.streaming.enabled:
        return AsyncLLMStreamProxy(return_val)
    else:
        return return_val


def is_stream(wrapped, args, kwargs):
    bound_args = bind_args(wrapped, args, kwargs)
    return bound_args["params"].get("stream", False)


def _get_llm_attributes(transaction):
    """Returns llm.* custom attributes off of the transaction."""
    custom_attrs_dict = transaction._custom_params
    llm_metadata_dict = {key: value for key, value in custom_attrs_dict.items() if key.startswith("llm.")}

    llm_context_attrs = getattr(transaction, "_llm_context_attrs", None)
    if llm_context_attrs:
        llm_metadata_dict.update(llm_context_attrs)

    return llm_metadata_dict


def instrument_openai_api_resources_embedding(module):
    if hasattr(module, "Embedding"):
        if hasattr(module.Embedding, "create"):
            wrap_function_wrapper(module, "Embedding.create", wrap_embedding_sync)
        if hasattr(module.Embedding, "acreate"):
            wrap_function_wrapper(module, "Embedding.acreate", wrap_embedding_async)
        # This is to mark where we instrument so the SDK knows not to instrument them
        # again.
        module.Embedding._nr_wrapped = True


def instrument_openai_api_resources_chat_completion(module):
    if hasattr(module, "ChatCompletion"):
        if hasattr(module.ChatCompletion, "create"):
            wrap_function_wrapper(module, "ChatCompletion.create", wrap_chat_completion_sync)
        if hasattr(module.ChatCompletion, "acreate"):
            wrap_function_wrapper(module, "ChatCompletion.acreate", wrap_chat_completion_async)
        # This is to mark where we instrument so the SDK knows not to instrument them
        # again.
        module.ChatCompletion._nr_wrapped = True


def instrument_openai_resources_chat_completions(module):
    if hasattr(module.Completions, "create"):
        wrap_function_wrapper(module, "Completions.create", wrap_chat_completion_sync)
    if hasattr(module.AsyncCompletions, "create"):
        wrap_function_wrapper(module, "AsyncCompletions.create", wrap_chat_completion_async)


def instrument_openai_resources_responses(module):
    if hasattr(module, "Responses"):
        if hasattr(module.Responses, "create"):
            wrap_function_wrapper(module, "Responses.create", wrap_responses_sync)
        if hasattr(module.Responses, "parse"):
            wrap_function_wrapper(module, "Responses.parse", wrap_responses_sync)
    if hasattr(module, "AsyncResponses"):
        if hasattr(module.AsyncResponses, "create"):
            wrap_function_wrapper(module, "AsyncResponses.create", wrap_responses_async)
        if hasattr(module.AsyncResponses, "parse"):
            wrap_function_wrapper(module, "AsyncResponses.parse", wrap_responses_async)


def instrument_openai_resources_embeddings(module):
    if hasattr(module, "Embeddings"):
        if hasattr(module.Embeddings, "create"):
            wrap_function_wrapper(module, "Embeddings.create", wrap_embedding_sync)

    if hasattr(module, "AsyncEmbeddings"):
        if hasattr(module.AsyncEmbeddings, "create"):
            wrap_function_wrapper(module, "AsyncEmbeddings.create", wrap_embedding_async)


def instrument_openai_util(module):
    if hasattr(module, "convert_to_openai_object"):
        wrap_function_wrapper(module, "convert_to_openai_object", wrap_convert_to_openai_object)
        # This is to mark where we instrument so the SDK knows not to instrument them
        # again.
        module.convert_to_openai_object._nr_wrapped = True


def instrument_openai_base_client(module):
    if hasattr(module, "BaseClient") and hasattr(module.BaseClient, "_process_response"):
        wrap_function_wrapper(module, "BaseClient._process_response", wrap_base_client_process_response_sync)
    else:
        if hasattr(module, "SyncAPIClient") and hasattr(module.SyncAPIClient, "_process_response"):
            wrap_function_wrapper(module, "SyncAPIClient._process_response", wrap_base_client_process_response_sync)
        if hasattr(module, "AsyncAPIClient") and hasattr(module.AsyncAPIClient, "_process_response"):
            wrap_function_wrapper(module, "AsyncAPIClient._process_response", wrap_base_client_process_response_async)


def instrument_openai_api_resources_abstract_engine_api_resource(module):
    if hasattr(module, "EngineAPIResource"):
        if hasattr(module.EngineAPIResource, "create"):
            wrap_function_wrapper(module, "EngineAPIResource.create", wrap_engine_api_resource_create_sync)
        if hasattr(module.EngineAPIResource, "acreate"):
            wrap_function_wrapper(module, "EngineAPIResource.acreate", wrap_engine_api_resource_create_async)


def instrument_openai__streaming(module):
    if hasattr(module, "Stream"):
        if hasattr(module.Stream, "_iter_events"):
            wrap_function_wrapper(module, "Stream._iter_events", wrap_stream_iter_events_sync)
    if hasattr(module, "AsyncStream"):
        if hasattr(module.AsyncStream, "_iter_events"):
            wrap_function_wrapper(module, "AsyncStream._iter_events", wrap_stream_iter_events_async)
