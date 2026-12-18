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

import inspect
import json
import logging
import sys
import threading
import time
import uuid

from newrelic.api.function_trace import FunctionTrace
from newrelic.api.time_trace import get_trace_linking_metadata
from newrelic.api.transaction import current_transaction
from newrelic.common.llm_utils import AsyncLLMStreamProxy, LLMStreamProxy
from newrelic.common.object_wrapper import ObjectProxy, wrap_function_wrapper
from newrelic.common.package_version_utils import get_package_version

ANTHROPIC_VERSION = get_package_version("anthropic")
EXCEPTION_HANDLING_FAILURE_LOG_MESSAGE = (
    "Exception occurred in Anthropic instrumentation: While reporting an exception "
    "in Anthropic, another exception occurred. Report this issue to New Relic "
    "Support."
)
RECORD_EVENTS_FAILURE_LOG_MESSAGE = (
    "Exception occurred in Anthropic instrumentation: Failed to record LLM events. "
    "Please report this issue to New Relic Support."
)
STREAM_PARSING_FAILURE_LOG_MESSAGE = "Exception occurred in Anthropic instrumentation: Failed to process event stream information. Please report this issue to New Relic Support."
TOKEN_COUNTING_CALLBACK_FAILURE_LOG_MESSAGE = "Exception occurred in llm_token_count_callback for Anthropic %s tokens. Please check your callback implementation and ensure it can handle the provided input. Falling back to token counts from response usage if available."  # noqa: S105

_logger = logging.getLogger(__name__)


def _get_llm_attributes(transaction):
    """Returns llm.* custom attributes off of the transaction."""
    custom_attrs_dict = transaction._custom_params
    llm_metadata_dict = {key: value for key, value in custom_attrs_dict.items() if key.startswith("llm.")}

    llm_context_attrs = getattr(transaction, "_llm_context_attrs", None)
    if llm_context_attrs:
        llm_metadata_dict.update(llm_context_attrs)

    return llm_metadata_dict


def _extract_message_content(content):
    """Extract text content from an Anthropic message content field.

    Content can be a string or a list of content block dicts/objects.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
            else:
                if getattr(block, "type", None) == "text":
                    parts.append(getattr(block, "text", ""))
        return " ".join(parts) if parts else None
    return None


def _extract_exception_message(exc):
    """Attempt to extract just the error message from the exception body, and fallback to dumping it all to a string."""
    try:
        error_body = exc.body
        if isinstance(error_body, list) and len(error_body) == 1:
            # Unpack single exceptions in lists if possible
            error_body = error_body[0]

        # Process the unpacked exception as a dict, or load from json
        if isinstance(error_body, dict):
            # Grab just the error message to report
            return error_body["error"]["message"]
        elif isinstance(error_body, str):
            error_body_dict = json.loads(error_body)
            return error_body_dict["error"]["message"]
        else:
            return str(error_body)
    except Exception:
        return str(exc)


def _parsed_response(return_val):
    # Convert any unparsed APIResponse objects to Message objects for instrumentation capture.
    if hasattr(return_val, "parse") and not hasattr(return_val, "usage"):
        try:
            parsed = return_val.parse()
        except Exception:
            return return_val
        if not inspect.isawaitable(parsed):
            return parsed
        # Async raw response reached the sync path unexpectedly; don't leave a coroutine dangling.
        parsed.close()
    return return_val


async def _parsed_response_async(return_val):
    # Async variant of _parsed_response that awaits the parse() coroutine.
    if hasattr(return_val, "parse") and not hasattr(return_val, "usage"):
        try:
            parsed = return_val.parse()
            if inspect.isawaitable(parsed):
                parsed = await parsed
            return parsed
        except Exception:
            return return_val
    return return_val


def wrap_messages_create_sync(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("Anthropic", ANTHROPIC_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())
    request_timestamp = int(1000.0 * time.time())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/Anthropic")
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

    # Streaming path: return_val is Stream[RawMessageStreamEvent], or a raw response when called
    # through with_raw_response, in which case the stream is only available from its parse() method.
    if kwargs.get("stream"):
        try:
            proxy_stream = _stream_proxier(
                NRMessageStreamProxy,
                linking_metadata=linking_metadata,
                completion_id=completion_id,
                kwargs=kwargs,
                ft=ft,
                request_timestamp=request_timestamp,
                transaction=transaction,
            )
            if hasattr(return_val, "parse"):
                return _proxy_raw_response(return_val, proxy_stream)
            return proxy_stream(return_val)
        except Exception:
            ft.__exit__(*sys.exc_info())
            return return_val

    # Non-streaming path
    ft.__exit__(None, None, None)

    response = _parsed_response(return_val)
    usage = getattr(response, "usage", None)
    _record_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=kwargs,
        ft=ft,
        response_id=getattr(response, "id", None),
        response_model=getattr(response, "model", None),
        stop_reason=getattr(response, "stop_reason", None),
        input_tokens=getattr(usage, "input_tokens", None) if usage else None,
        output_tokens=getattr(usage, "output_tokens", None) if usage else None,
        response_content=getattr(response, "content", None),
        request_timestamp=request_timestamp,
    )
    return return_val


async def wrap_messages_create_async(wrapped, instance, args, kwargs):
    transaction = current_transaction()
    if not transaction:
        return await wrapped(*args, **kwargs)

    settings = getattr(transaction, "settings", None)
    if not settings or not settings.ai_monitoring.enabled:
        return await wrapped(*args, **kwargs)

    # Framework metric also used for entity tagging in the UI
    transaction.add_ml_model_info("Anthropic", ANTHROPIC_VERSION)
    transaction._add_agent_attribute("llm", True)

    completion_id = str(uuid.uuid4())
    request_timestamp = int(1000.0 * time.time())

    ft = FunctionTrace(name=wrapped.__name__, group="Llm/completion/Anthropic")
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

    # Streaming path: return_val is AsyncStream[RawMessageStreamEvent], or a raw response when called
    # through with_raw_response, in which case the stream is only available from its parse() method.
    if kwargs.get("stream"):
        try:
            proxy_stream = _stream_proxier(
                NRAsyncMessageStreamProxy,
                linking_metadata=linking_metadata,
                completion_id=completion_id,
                kwargs=kwargs,
                ft=ft,
                request_timestamp=request_timestamp,
                transaction=transaction,
            )
            if hasattr(return_val, "parse"):
                return _proxy_raw_response(return_val, proxy_stream)
            return proxy_stream(return_val)
        except Exception:
            ft.__exit__(*sys.exc_info())
            return return_val

    # Non-streaming path
    ft.__exit__(None, None, None)

    response = await _parsed_response_async(return_val)
    usage = getattr(response, "usage", None)
    _record_completion_success(
        transaction=transaction,
        linking_metadata=linking_metadata,
        completion_id=completion_id,
        kwargs=kwargs,
        ft=ft,
        response_id=getattr(response, "id", None),
        response_model=getattr(response, "model", None),
        stop_reason=getattr(response, "stop_reason", None),
        input_tokens=getattr(usage, "input_tokens", None) if usage else None,
        output_tokens=getattr(usage, "output_tokens", None) if usage else None,
        response_content=getattr(response, "content", None),
        request_timestamp=request_timestamp,
    )
    return return_val


def _handle_stream_chunk(*, streaming_events, request_timestamp):
    def _on_stream_chunk(self, chunk):
        streaming_events.append(chunk)
        # Track time to first text token
        if not hasattr(self, "_nr_time_to_first_token") and request_timestamp:
            chunk_type = getattr(chunk, "type", None)
            if chunk_type == "content_block_delta":
                delta = getattr(chunk, "delta", None)
                if getattr(delta, "type", None) == "text_delta":
                    self._nr_time_to_first_token = int(1000.0 * time.time()) - request_timestamp

    return _on_stream_chunk


def _handle_streaming_create_success(
    *, linking_metadata, completion_id, kwargs, ft, streaming_events, request_timestamp, transaction
):
    def _on_stop_iteration(self, transaction):
        if hasattr(self, "_nr_ft"):
            linking_metadata_used = self._nr_metadata or get_trace_linking_metadata()
            self._nr_ft.__exit__(None, None, None)
            active_ft = self._nr_ft
        else:
            linking_metadata_used = linking_metadata
            ft.__exit__(None, None, None)
            active_ft = ft

        try:
            # Reconstruct response data from accumulated raw SSE events
            response_id = None
            response_model = None
            input_tokens = None
            output_tokens = None
            stop_reason = None
            text_parts = []

            for chunk in streaming_events:
                chunk_type = getattr(chunk, "type", None)
                if chunk_type == "message_start":
                    msg = getattr(chunk, "message", None)
                    response_id = getattr(msg, "id", None)
                    response_model = getattr(msg, "model", None)
                    usage = getattr(msg, "usage", None)
                    input_tokens = getattr(usage, "input_tokens", None)
                elif chunk_type == "content_block_delta":
                    delta = getattr(chunk, "delta", None)
                    if getattr(delta, "type", None) == "text_delta":
                        text_parts.append(getattr(delta, "text", ""))
                elif chunk_type == "message_delta":
                    delta = getattr(chunk, "delta", None)
                    stop_reason = getattr(delta, "stop_reason", None)
                    usage = getattr(chunk, "usage", None)
                    output_tokens = getattr(usage, "output_tokens", None)

            # Pass the accumulated text directly; create_chat_completion_message_event handles strings.
            response_content = "".join(text_parts) if text_parts else None

            _record_completion_success(
                transaction=transaction,
                linking_metadata=linking_metadata_used,
                completion_id=completion_id,
                kwargs=kwargs,
                ft=active_ft,
                response_id=response_id,
                response_model=response_model,
                stop_reason=stop_reason,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                response_content=response_content,
                request_timestamp=request_timestamp,
                time_to_first_token=getattr(self, "_nr_time_to_first_token", None),
            )
        except Exception:
            _logger.warning(STREAM_PARSING_FAILURE_LOG_MESSAGE, exc_info=True)
        finally:
            streaming_events.clear()

    return _on_stop_iteration


def _handle_streaming_create_error(*, linking_metadata, completion_id, kwargs, ft, request_timestamp):
    def _on_error(self, transaction):
        exc = sys.exc_info()[1]
        _record_completion_error(
            transaction=transaction,
            linking_metadata=self._nr_metadata if hasattr(self, "_nr_metadata") else linking_metadata,
            completion_id=completion_id,
            kwargs=kwargs,
            ft=self._nr_ft if hasattr(self, "_nr_ft") else ft,
            exc=exc,
            request_timestamp=request_timestamp,
        )

    return _on_error


def _stream_proxier(proxy_cls, *, linking_metadata, completion_id, kwargs, ft, request_timestamp, transaction):
    """Return a function that wraps a stream so consuming it records the LLM events of this create() call.

    The events are recorded and the trace ended once per create() call, however many streams get wrapped. A raw
    response can be parsed to several types, and each parsed stream is wrapped separately.
    """
    finished = False

    def once(handler):
        def _handler(self, transaction):
            nonlocal finished
            if not finished:
                finished = True
                handler(self, transaction)

        return _handler

    def proxy_stream(stream):
        nonlocal finished
        if finished:
            return stream
        try:
            streaming_events = []
            proxied = proxy_cls(
                stream,
                on_stream_chunk=_handle_stream_chunk(
                    streaming_events=streaming_events, request_timestamp=request_timestamp
                ),
                on_stop_iteration=once(
                    _handle_streaming_create_success(
                        linking_metadata=linking_metadata,
                        completion_id=completion_id,
                        kwargs=kwargs,
                        ft=ft,
                        streaming_events=streaming_events,
                        request_timestamp=request_timestamp,
                        transaction=transaction,
                    )
                ),
                on_error=once(
                    _handle_streaming_create_error(
                        linking_metadata=linking_metadata,
                        completion_id=completion_id,
                        kwargs=kwargs,
                        ft=ft,
                        request_timestamp=request_timestamp,
                    )
                ),
            )
            proxied._nr_ft = ft
            proxied._nr_metadata = linking_metadata
            return proxied
        except Exception:
            # Don't let an instrumentation failure reach the caller, who gets the unwrapped stream instead.
            _logger.warning(STREAM_PARSING_FAILURE_LOG_MESSAGE, exc_info=True)
            finished = True
            ft.__exit__(*sys.exc_info())
            return stream

    return proxy_stream


def _record_completion_error(*, transaction, linking_metadata, completion_id, kwargs, ft, exc, request_timestamp=None):
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")
    request_max_tokens = kwargs.get("max_tokens")
    request_temperature = kwargs.get("temperature")
    if not request_temperature:
        request_temperature = kwargs.get("extra_body", {}).get("temperature")

    messages = kwargs.get("messages", [])

    error_message = _extract_exception_message(exc)

    notice_error_attributes = {
        "http.statusCode": getattr(exc, "status_code", None),
        "error.message": error_message,
        "error.code": type(exc).__name__,
        "completion_id": completion_id,
    }

    message = notice_error_attributes.pop("error.message", None)
    if message:
        exc._nr_message = message

    ft.notice_error(attributes=notice_error_attributes)
    # Stop the span now so we compute the duration before we create the events.
    ft.__exit__(*sys.exc_info())

    try:
        request_model = kwargs.get("model")

        error_chat_completion_dict = {
            "id": completion_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "request.model": request_model,
            "request.temperature": request_temperature,
            "request.max_tokens": request_max_tokens,
            "vendor": "anthropic",
            "ingest_source": "Python",
            "duration": ft.duration * 1000,
            "error": True,
            "timestamp": request_timestamp,
            "response.number_of_messages": len(messages),
        }

        llm_metadata = _get_llm_attributes(transaction)
        error_chat_completion_dict.update(llm_metadata)
        transaction.record_custom_event("LlmChatCompletionSummary", error_chat_completion_dict)

        # Record input messages even on error
        create_chat_completion_message_event(
            transaction=transaction,
            messages=messages,
            completion_id=completion_id,
            span_id=span_id,
            trace_id=trace_id,
            response_id=None,
            response_model=request_model,
            request_model=request_model,
            llm_metadata=llm_metadata,
            response_content=None,
            # We do not record token counts in error cases, so set all_token_counts to True so the pipeline tokenizer does not run
            all_token_counts=True,
            request_timestamp=request_timestamp,
        )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, exc_info=True)


def _record_completion_success(
    *,
    transaction,
    linking_metadata,
    completion_id,
    kwargs,
    ft,
    response_id,
    response_model,
    stop_reason,
    input_tokens,
    output_tokens,
    response_content,
    request_timestamp=None,
    time_to_first_token=None,
):
    settings = getattr(transaction, "settings", None)
    span_id = linking_metadata.get("span.id")
    trace_id = linking_metadata.get("trace.id")
    try:
        messages = kwargs.get("messages", [])
        request_model = kwargs.get("model")
        request_max_tokens = kwargs.get("max_tokens")
        request_temperature = kwargs.get("temperature")
        if not request_temperature:
            request_temperature = kwargs.get("extra_body", {}).get("temperature")

        # Token counts default to those reported in the response object if available,
        # but the user registered callback below may override them.
        # Anthropic does not include a total in usage, so it is always recomputed from the parts below.
        response_prompt_tokens = input_tokens
        response_completion_tokens = output_tokens
        response_total_tokens = None

        # If the user has registered a callback to compute token counts it should always be preferred.
        token_count_callback = settings.ai_monitoring.llm_token_count_callback
        if token_count_callback:
            input_message_content = " ".join(
                content
                for msg in messages
                if (
                    content := _extract_message_content(
                        msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
                    )
                )
            )
            if input_message_content:
                try:
                    response_prompt_tokens = token_count_callback(request_model, input_message_content)
                except Exception:
                    _logger.exception(TOKEN_COUNTING_CALLBACK_FAILURE_LOG_MESSAGE, "prompt")
            response_text = _extract_message_content(response_content)
            if response_text:
                try:
                    response_completion_tokens = token_count_callback(response_model, response_text)
                except Exception:
                    _logger.exception(TOKEN_COUNTING_CALLBACK_FAILURE_LOG_MESSAGE, "completion")

        # Prefer the sum of individual counts as the total whenever both are available.
        # This ensures consistency in the event that the token counting callback has reported
        # different values for prompt or completion tokens.
        if response_prompt_tokens and response_completion_tokens:
            response_total_tokens = response_prompt_tokens + response_completion_tokens

        all_token_counts = bool(response_prompt_tokens and response_completion_tokens and response_total_tokens)

        number_of_messages = len(messages) + (1 if response_content else 0)

        full_chat_completion_summary_dict = {
            "id": completion_id,
            "span_id": span_id,
            "trace_id": trace_id,
            "request.model": request_model,
            "request.temperature": request_temperature,
            "request.max_tokens": request_max_tokens,
            "vendor": "anthropic",
            "ingest_source": "Python",
            "duration": ft.duration * 1000,
            "response.model": response_model,
            "response.choices.finish_reason": stop_reason,
            "response.number_of_messages": number_of_messages,
            "timestamp": request_timestamp,
            "time_to_first_token": time_to_first_token,
        }

        if all_token_counts:
            full_chat_completion_summary_dict["response.usage.prompt_tokens"] = response_prompt_tokens
            full_chat_completion_summary_dict["response.usage.completion_tokens"] = response_completion_tokens
            full_chat_completion_summary_dict["response.usage.total_tokens"] = response_total_tokens

        llm_metadata = _get_llm_attributes(transaction)
        full_chat_completion_summary_dict.update(llm_metadata)
        transaction.record_custom_event("LlmChatCompletionSummary", full_chat_completion_summary_dict)

        create_chat_completion_message_event(
            transaction=transaction,
            messages=messages,
            completion_id=completion_id,
            span_id=span_id,
            trace_id=trace_id,
            response_id=response_id,
            response_model=response_model,
            request_model=request_model,
            llm_metadata=llm_metadata,
            response_content=response_content,
            all_token_counts=all_token_counts,
            request_timestamp=request_timestamp,
        )
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, exc_info=True)


def create_chat_completion_message_event(
    *,
    transaction,
    messages,
    completion_id,
    span_id,
    trace_id,
    response_id,
    response_model,
    request_model,
    llm_metadata,
    response_content,
    all_token_counts,
    request_timestamp=None,
):
    try:
        settings = getattr(transaction, "settings", None)

        # Record one event per input message
        for sequence, message in enumerate(messages):
            role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
            content_field = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
            message_content = _extract_message_content(content_field)

            message_id = str(uuid.uuid4())
            input_message_dict = {
                "id": message_id,
                "span_id": span_id,
                "trace_id": trace_id,
                "role": role,
                "completion_id": completion_id,
                "sequence": sequence,
                "response.model": response_model,
                "vendor": "anthropic",
                "ingest_source": "Python",
            }
            if all_token_counts:
                input_message_dict["token_count"] = 0
            if settings.ai_monitoring.record_content.enabled and message_content is not None:
                input_message_dict["content"] = message_content
            if request_timestamp:
                input_message_dict["timestamp"] = request_timestamp

            input_message_dict.update(llm_metadata)
            transaction.record_custom_event("LlmChatCompletionMessage", input_message_dict)

        # Record one event for the response
        response_text = _extract_message_content(response_content)
        if response_text:
            response_sequence = len(messages)
            response_message_id = f"{response_id}-{response_sequence}" if response_id else str(uuid.uuid4())
            output_message_dict = {
                "id": response_message_id,
                "span_id": span_id,
                "trace_id": trace_id,
                "role": "assistant",
                "completion_id": completion_id,
                "sequence": response_sequence,
                "response.model": response_model,
                "vendor": "anthropic",
                "ingest_source": "Python",
                "is_response": True,
            }
            if all_token_counts:
                output_message_dict["token_count"] = 0
            if settings.ai_monitoring.record_content.enabled and response_text:
                output_message_dict["content"] = response_text

            output_message_dict.update(llm_metadata)
            transaction.record_custom_event("LlmChatCompletionMessage", output_message_dict)
    except Exception:
        _logger.warning(RECORD_EVENTS_FAILURE_LOG_MESSAGE, exc_info=True)


def wrap_messages_stream(manager_cls):
    def _wrap_messages_stream(wrapped, instance, args, kwargs):
        transaction = current_transaction()
        if not transaction:
            return wrapped(*args, **kwargs)

        settings = getattr(transaction, "settings", None)
        if not settings or not settings.ai_monitoring.enabled:
            return wrapped(*args, **kwargs)

        # Framework metric also used for entity tagging in the UI
        transaction.add_ml_model_info("Anthropic", ANTHROPIC_VERSION)
        transaction._add_agent_attribute("llm", True)

        try:
            return_val = wrapped(*args, **kwargs)
        except Exception as exc:
            try:
                completion_id = str(uuid.uuid4())
                request_timestamp = int(1000.0 * time.time())

                # When an exception is thrown while creating the MessageStreamManager, we won't have another chance to
                # capture any of the relevant data. To ensure we at least report something useful, capture the attempt
                # to call stream here as a FunctionTrace and report the exception on it.
                ft = FunctionTrace(name="stream", group="Llm/completion/Anthropic")
                ft.__enter__()
                linking_metadata = get_trace_linking_metadata()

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
                _logger.warning(EXCEPTION_HANDLING_FAILURE_LOG_MESSAGE, exc_info=True)

            # Always reraise the exception
            raise

        return manager_cls(return_val, transaction, kwargs)

    return _wrap_messages_stream


class NRMessageStreamProxy(LLMStreamProxy):
    def __enter__(self):
        return self

    def __stream__(self):
        generator = self.__wrapped__.__stream__()
        proxied_generator = NRMessageStreamProxy(
            generator,
            on_stream_chunk=self._nr_on_stream_chunk,
            on_stop_iteration=self._nr_on_stop_iteration,
            on_error=self._nr_on_error,
        )
        for item in proxied_generator:  # noqa: UP028
            yield item

    @property
    def text_stream(self):
        return self.__stream_text__()

    def __stream_text__(self):
        for text in self.__wrapped__.__stream_text__():
            if not hasattr(self, "_nr_time_to_first_token") and hasattr(self, "_nr_request_timestamp"):
                self._nr_time_to_first_token = int(1000.0 * time.time()) - self._nr_request_timestamp
            yield text


class NRAsyncMessageStreamProxy(AsyncLLMStreamProxy):
    async def __aenter__(self):
        return self

    async def __stream__(self):
        generator = self.__wrapped__.__stream__()
        proxied_generator = NRAsyncMessageStreamProxy(
            generator,
            on_stream_chunk=self._nr_on_stream_chunk,
            on_stop_iteration=self._nr_on_stop_iteration,
            on_error=self._nr_on_error,
        )
        async for item in proxied_generator:
            yield item

    @property
    def text_stream(self):
        return self.__stream_text__()

    async def __stream_text__(self):
        async for text in self.__wrapped__.__stream_text__():
            if not hasattr(self, "_nr_time_to_first_token") and hasattr(self, "_nr_request_timestamp"):
                self._nr_time_to_first_token = int(1000.0 * time.time()) - self._nr_request_timestamp
            yield text


def _proxy_raw_response(response, proxy_stream):
    # Older SDK versions return a synchronous parse() from with_raw_response even on the async client.
    proxy_cls = NRAsyncRawResponseProxy if inspect.iscoroutinefunction(response.parse) else NRRawResponseProxy
    return proxy_cls(response, proxy_stream)


class NRRawResponseProxy(ObjectProxy):
    """Proxy for the raw response of a streaming create() call, such as with_raw_response.create(stream=True).

    The event stream only exists once the caller calls parse(), so parse() has to return it wrapped by proxy_stream.
    If the caller never parses a stream, as with with_streaming_response when reading the response body directly,
    close() ends the trace.
    """

    def __init__(self, wrapped, proxy_stream):
        super().__init__(wrapped)
        self._nr_proxy_stream = proxy_stream
        self._nr_lock = threading.Lock()
        # (parsed stream, proxy) pairs. The SDK caches parse() results by type, so the same stream gets the same proxy.
        self._nr_proxied = []

    def parse(self, *args, **kwargs):
        return self._nr_wrap_parsed(self.__wrapped__.parse(*args, **kwargs))

    def close(self):
        self._nr_end_trace()
        return self.__wrapped__.close()

    def _nr_wrap_parsed(self, stream):
        if not hasattr(stream, "__stream__"):
            return stream

        with self._nr_lock:
            for parsed, proxied in self._nr_proxied:
                if parsed is stream:
                    return proxied
            proxied = self._nr_proxy_stream(stream)
            self._nr_proxied.append((stream, proxied))
            return proxied

    def _nr_end_trace(self):
        # Without a parsed stream, wrap the response itself so it can record the events and end the trace.
        with self._nr_lock:
            if not self._nr_proxied:
                self._nr_proxied.append((self.__wrapped__, self._nr_proxy_stream(self.__wrapped__)))
            proxied = self._nr_proxied[0][1]

        # Same as LLMStreamProxy.close(), which doesn't record anything again if the stream has already ended.
        if not getattr(proxied, "_nr_closed", True):
            transaction = current_transaction()
            if transaction:
                proxied._nr_closed = True
                proxied._nr_on_stop_iteration(proxied, transaction)


class NRAsyncRawResponseProxy(NRRawResponseProxy):
    # For raw responses with coroutine parse() and close() methods, so the proxy's methods are coroutine functions too.
    async def parse(self, *args, **kwargs):
        return self._nr_wrap_parsed(await self.__wrapped__.parse(*args, **kwargs))

    async def close(self):
        self._nr_end_trace()
        return await self.__wrapped__.close()


class NRMessageStreamManager(ObjectProxy):
    def __init__(self, wrappped, transaction, kwargs):
        super().__init__(wrappped)
        self._nr_transaction = transaction
        self._nr_kwargs = kwargs
        self._nr_ft = None
        self._nr_proxy = None
        self._nr_message_stream = None
        self._nr_events_recorded = False
        self._nr_completion_id = str(uuid.uuid4())
        self._nr_request_timestamp = int(1000.0 * time.time())
        self._nr_streaming_events = []
        self._nr_linking_metadata = None

    def __enter__(self):
        ft = self._nr_ft = FunctionTrace(name="stream", group="Llm/completion/Anthropic")
        ft.__enter__()
        self._nr_linking_metadata = get_trace_linking_metadata()

        try:
            message_stream = self._nr_message_stream = self.__wrapped__.__enter__()
        except Exception as exc:
            _record_completion_error(
                transaction=self._nr_transaction,
                linking_metadata=self._nr_linking_metadata,
                completion_id=self._nr_completion_id,
                kwargs=self._nr_kwargs,
                ft=ft,
                exc=exc,
                request_timestamp=self._nr_request_timestamp,
            )
            self._nr_events_recorded = True
            raise

        # Wrap the MessageStream with NRMessageStreamProxy for time_to_first_token tracking.
        # on_stream_chunk receives ParsedMessageStreamEvent objects (same raw events as create(stream=True)).
        # on_stop_iteration fires when the user exhausts the proxy via __next__().
        # If the user uses stream.text_stream instead, on_stop_iteration is bypassed and
        # __exit__ handles event recording as a fallback.
        proxied_stream = self._nr_proxy = NRMessageStreamProxy(
            message_stream,
            on_stream_chunk=_handle_stream_chunk(
                streaming_events=self._nr_streaming_events, request_timestamp=self._nr_request_timestamp
            ),
            on_stop_iteration=_handle_stream_manager_success(self),
            on_error=_handle_stream_manager_error(self),
        )
        proxied_stream._nr_ft = self._nr_ft
        proxied_stream._nr_metadata = self._nr_linking_metadata
        proxied_stream._nr_request_timestamp = self._nr_request_timestamp
        return proxied_stream

    def __exit__(self, exc_type, exc, exc_tb):
        # Fallback: record events if not already recorded (e.g., user used text_stream).
        if not self._nr_events_recorded:
            if exc_type is None:
                snapshot = getattr(self._nr_message_stream, "_MessageStream__final_message_snapshot", None)
                if snapshot:
                    usage = getattr(snapshot, "usage", None)
                    content = getattr(snapshot, "content", None)
                    response_content = (
                        " ".join(block.text for block in content if getattr(block, "type", None) == "text")
                        if content
                        else None
                    )
                    _record_completion_success(
                        transaction=self._nr_transaction,
                        linking_metadata=self._nr_linking_metadata,
                        completion_id=self._nr_completion_id,
                        kwargs=self._nr_kwargs,
                        ft=self._nr_ft,
                        response_id=getattr(snapshot, "id", None),
                        response_model=getattr(snapshot, "model", None),
                        stop_reason=getattr(snapshot, "stop_reason", None),
                        input_tokens=getattr(usage, "input_tokens", None) if usage else None,
                        output_tokens=getattr(usage, "output_tokens", None) if usage else None,
                        response_content=response_content,
                        request_timestamp=self._nr_request_timestamp,
                        time_to_first_token=getattr(self._nr_proxy, "_nr_time_to_first_token", None),
                    )
                self._nr_ft.__exit__(None, None, None)
            else:
                _record_completion_error(
                    transaction=self._nr_transaction,
                    linking_metadata=self._nr_linking_metadata,
                    completion_id=self._nr_completion_id,
                    kwargs=self._nr_kwargs,
                    ft=self._nr_ft,
                    exc=exc,
                    request_timestamp=self._nr_request_timestamp,
                )
            self._nr_events_recorded = True
        self.__wrapped__.__exit__(exc_type, exc, exc_tb)


class NRAsyncMessageStreamManager(ObjectProxy):
    def __init__(self, wrappped, transaction, kwargs):
        super().__init__(wrappped)
        self._nr_transaction = transaction
        self._nr_kwargs = kwargs
        self._nr_ft = None
        self._nr_proxy = None
        self._nr_message_stream = None
        self._nr_events_recorded = False
        self._nr_completion_id = str(uuid.uuid4())
        self._nr_request_timestamp = int(1000.0 * time.time())
        self._nr_streaming_events = []
        self._nr_linking_metadata = None

    async def __aenter__(self):
        ft = self._nr_ft = FunctionTrace(name="stream", group="Llm/completion/Anthropic")
        ft.__enter__()
        self._nr_linking_metadata = get_trace_linking_metadata()

        try:
            message_stream = self._nr_message_stream = await self.__wrapped__.__aenter__()
        except Exception as exc:
            _record_completion_error(
                transaction=self._nr_transaction,
                linking_metadata=self._nr_linking_metadata,
                completion_id=self._nr_completion_id,
                kwargs=self._nr_kwargs,
                ft=ft,
                exc=exc,
                request_timestamp=self._nr_request_timestamp,
            )
            self._nr_events_recorded = True
            raise

        # Wrap the MessageStream with NRAsyncMessageStreamProxy for time_to_first_token tracking.
        # on_stream_chunk receives ParsedMessageStreamEvent objects (same raw events as create(stream=True)).
        # on_stop_iteration fires when the user exhausts the proxy via __next__().
        # If the user uses stream.text_stream instead, on_stop_iteration is bypassed and
        # __exit__ handles event recording as a fallback.
        proxied_stream = self._nr_proxy = NRAsyncMessageStreamProxy(
            message_stream,
            on_stream_chunk=_handle_stream_chunk(
                streaming_events=self._nr_streaming_events, request_timestamp=self._nr_request_timestamp
            ),
            on_stop_iteration=_handle_stream_manager_success(self),
            on_error=_handle_stream_manager_error(self),
        )
        proxied_stream._nr_ft = self._nr_ft
        proxied_stream._nr_metadata = self._nr_linking_metadata
        proxied_stream._nr_request_timestamp = self._nr_request_timestamp
        return proxied_stream

    async def __aexit__(self, exc_type, exc, exc_tb):
        # Fallback: record events if not already recorded (e.g., user used text_stream).
        if not self._nr_events_recorded:
            if exc_type is None:
                snapshot = getattr(self._nr_message_stream, "_AsyncMessageStream__final_message_snapshot", None)
                if snapshot:
                    usage = getattr(snapshot, "usage", None)
                    content = getattr(snapshot, "content", None)
                    response_content = (
                        " ".join(block.text for block in content if getattr(block, "type", None) == "text")
                        if content
                        else None
                    )
                    _record_completion_success(
                        transaction=self._nr_transaction,
                        linking_metadata=self._nr_linking_metadata,
                        completion_id=self._nr_completion_id,
                        kwargs=self._nr_kwargs,
                        ft=self._nr_ft,
                        response_id=getattr(snapshot, "id", None),
                        response_model=getattr(snapshot, "model", None),
                        stop_reason=getattr(snapshot, "stop_reason", None),
                        input_tokens=getattr(usage, "input_tokens", None) if usage else None,
                        output_tokens=getattr(usage, "output_tokens", None) if usage else None,
                        response_content=response_content,
                        request_timestamp=self._nr_request_timestamp,
                        time_to_first_token=getattr(self._nr_proxy, "_nr_time_to_first_token", None),
                    )
                self._nr_ft.__exit__(None, None, None)
            else:
                _record_completion_error(
                    transaction=self._nr_transaction,
                    linking_metadata=self._nr_linking_metadata,
                    completion_id=self._nr_completion_id,
                    kwargs=self._nr_kwargs,
                    ft=self._nr_ft,
                    exc=exc,
                    request_timestamp=self._nr_request_timestamp,
                )
            self._nr_events_recorded = True
        await self.__wrapped__.__aexit__(exc_type, exc, exc_tb)


def _handle_stream_manager_success(manager):
    """Returns on_stop_iteration callback for the stream() path.

    Fires when the user exhausts the proxy via iteration (__next__/__anext__).
    Uses MessageStream's accumulated snapshot for response data.
    """

    def _on_stop_iteration(self, transaction):
        if manager._nr_events_recorded:
            return
        manager._nr_events_recorded = True

        if hasattr(self, "_nr_ft"):
            linking_metadata_used = self._nr_metadata or get_trace_linking_metadata()
            self._nr_ft.__exit__(None, None, None)
        else:
            linking_metadata_used = manager._nr_linking_metadata or get_trace_linking_metadata()
            if manager._nr_ft:
                manager._nr_ft.__exit__(None, None, None)

        try:
            # Use MessageStream's accumulated snapshot for response data.
            # The private attribute is accessed directly to avoid the assert in current_message_snapshot.
            snapshot = getattr(manager._nr_message_stream, "_MessageStream__final_message_snapshot", None)
            if not snapshot:
                # Try AsyncMessageStream mangling if sync wasn't found
                snapshot = getattr(manager._nr_message_stream, "_AsyncMessageStream__final_message_snapshot", None)

            if snapshot:
                usage = getattr(snapshot, "usage", None)
                content = getattr(snapshot, "content", None)
                response_content = (
                    " ".join(block.text for block in content if getattr(block, "type", None) == "text")
                    if content
                    else None
                )
                _record_completion_success(
                    transaction=transaction,
                    linking_metadata=linking_metadata_used,
                    completion_id=manager._nr_completion_id,
                    kwargs=manager._nr_kwargs,
                    ft=manager._nr_ft,
                    response_id=getattr(snapshot, "id", None),
                    response_model=getattr(snapshot, "model", None),
                    stop_reason=getattr(snapshot, "stop_reason", None),
                    input_tokens=getattr(usage, "input_tokens", None) if usage else None,
                    output_tokens=getattr(usage, "output_tokens", None) if usage else None,
                    response_content=response_content,
                    request_timestamp=manager._nr_request_timestamp,
                    time_to_first_token=getattr(self, "_nr_time_to_first_token", None),
                )
        except Exception:
            _logger.warning(STREAM_PARSING_FAILURE_LOG_MESSAGE, exc_info=True)
        finally:
            manager._nr_streaming_events.clear()

    return _on_stop_iteration


def _handle_stream_manager_error(manager):
    """Returns on_error callback for the stream() path."""

    def _on_error(self, transaction):
        if manager._nr_events_recorded:
            return
        manager._nr_events_recorded = True

        exc = sys.exc_info()[1]
        _record_completion_error(
            transaction=transaction,
            linking_metadata=self._nr_metadata if hasattr(self, "_nr_metadata") else manager._nr_linking_metadata,
            completion_id=manager._nr_completion_id,
            kwargs=manager._nr_kwargs,
            ft=self._nr_ft if hasattr(self, "_nr_ft") else manager._nr_ft,
            exc=exc,
            request_timestamp=manager._nr_request_timestamp,
        )

    return _on_error


def instrument_anthropic_messages(module):
    if hasattr(module, "Messages"):
        wrap_function_wrapper(module, "Messages.create", wrap_messages_create_sync)
        wrap_function_wrapper(module, "Messages.stream", wrap_messages_stream(NRMessageStreamManager))

    if hasattr(module, "AsyncMessages"):
        wrap_function_wrapper(module, "AsyncMessages.create", wrap_messages_create_async)
        wrap_function_wrapper(module, "AsyncMessages.stream", wrap_messages_stream(NRAsyncMessageStreamManager))
