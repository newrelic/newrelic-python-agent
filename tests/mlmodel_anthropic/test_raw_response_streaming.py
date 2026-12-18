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

"""Streamed create() calls made through with_raw_response and with_streaming_response.

The event stream of these calls is only reachable through the raw response's parse() method, or not at all when
the caller reads the response body directly.
"""

import inspect
import threading
import time

import anthropic
import pytest
from anthropic import AsyncStream, Stream
from anthropic.types import RawMessageStreamEvent
from conftest import ANTHROPIC_VERSION_METRIC
from testing_support.fixtures import dt_enabled, reset_core_stats_engine
from testing_support.ml_testing_utils import set_trace_info
from testing_support.validators.validate_custom_event import validate_custom_event_count
from testing_support.validators.validate_custom_events import validate_custom_events
from testing_support.validators.validate_error_trace_attributes import validate_error_trace_attributes
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

from newrelic.api.background_task import background_task
from newrelic.api.function_trace import FunctionTrace
from newrelic.api.time_trace import current_trace

PROMPT = "How many letters are in the word Python?"
ERROR_PROMPT = "Overloaded after partial output."

CREATE_METRICS = [("Llm/completion/Anthropic/create", 1)]


def create_kwargs(prompt=PROMPT):
    return {
        "model": "claude-4-5-sonnet",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 100,
        "stream": True,
    }


def stream_type(is_async):
    return (AsyncStream if is_async else Stream)[RawMessageStreamEvent]


def message_event(role, content, sequence, **extra):
    attrs = {
        "id": None,
        "timestamp": None,
        "span_id": None,
        "trace_id": "trace-id",
        "content": content,
        "role": role,
        "completion_id": None,
        "sequence": sequence,
        "response.model": "claude-sonnet-4-5-20250929",
        "token_count": 0,
        "vendor": "anthropic",
        "ingest_source": "Python",
    }
    if role == "assistant":
        # The response message takes its time from the summary event instead of recording its own.
        del attrs["timestamp"]
    attrs.update(extra)
    return ({"type": "LlmChatCompletionMessage"}, {k: v for k, v in attrs.items() if v != "__omit__"})


@pytest.fixture
def completed_stream_events():
    return [
        (
            {"type": "LlmChatCompletionSummary"},
            {
                "id": None,
                "timestamp": None,
                "span_id": None,
                "trace_id": "trace-id",
                "duration": None,
                "time_to_first_token": None,
                "request.model": "claude-4-5-sonnet",
                "response.model": "claude-sonnet-4-5-20250929",
                "request.max_tokens": 100,
                "response.usage.prompt_tokens": 16,
                "response.usage.completion_tokens": 26,
                "response.usage.total_tokens": 42,
                "response.choices.finish_reason": "end_turn",
                "vendor": "anthropic",
                "ingest_source": "Python",
                "response.number_of_messages": 2,
            },
        ),
        message_event("user", PROMPT, 0),
        message_event("assistant", 'The word "Python" has 6 letters: P-y-t-h-o-n.', 1, is_response=True),
    ]


@pytest.fixture
def unfinished_stream_events():
    # The caller never got any events out of the stream, so only what was known from the request is recorded.
    return [
        (
            {"type": "LlmChatCompletionSummary"},
            {
                "id": None,
                "timestamp": None,
                "span_id": None,
                "trace_id": "trace-id",
                "duration": None,
                "request.model": "claude-4-5-sonnet",
                "request.max_tokens": 100,
                "vendor": "anthropic",
                "ingest_source": "Python",
                "response.number_of_messages": 1,
            },
        ),
        message_event("user", PROMPT, 0, **{"response.model": "__omit__", "token_count": "__omit__"}),
    ]


@pytest.fixture
def run(is_async, loop, sync_anthropic_client, async_anthropic_client):
    """Run a test body against the sync or async Messages resource, whichever the test is parametrized for."""

    def _run(sync_body, async_body):
        if is_async:
            return loop.run_until_complete(async_body(async_anthropic_client.messages))
        return sync_body(sync_anthropic_client.messages)

    return _run


async def aparse(raw, **kwargs):
    # Async raw responses have a coroutine parse() in recent SDK versions and a plain parse() in older ones.
    parsed = raw.parse(**kwargs)
    if inspect.isawaitable(parsed):
        parsed = await parsed
    return parsed


@reset_core_stats_engine()
def test_raw_response_stream_repeated_parse(run, completed_stream_events, set_trace_info):
    # The SDK caches parse(), so parsing a raw streaming response repeatedly must not record events more than once.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        stream = raw.parse()
        assert raw.parse() is stream
        return list(stream)

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        stream = await aparse(raw)
        assert await aparse(raw) is stream
        return [event async for event in stream]

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @validate_transaction_metrics(
        name="test_raw_response_stream_repeated_parse",
        scoped_metrics=CREATE_METRICS,
        rollup_metrics=CREATE_METRICS,
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_raw_response_stream_repeated_parse")
    def _test():
        set_trace_info()
        assert run(sync_body, async_body)

    _test()


@reset_core_stats_engine()
def test_raw_response_stream_parse_to_type(run, is_async, completed_stream_events, set_trace_info):
    # Parsing to an explicit type and to the default type gives separate streams. Consuming both must record the
    # call once, and each type keeps returning the same stream.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        typed = raw.parse(to=stream_type(False))
        default = raw.parse()
        assert raw.parse(to=stream_type(False)) is typed
        assert raw.parse() is default
        assert raw.parse(to=stream_type(False)) is typed
        events = list(typed)
        # The response body can only be streamed once, so the second stream fails.
        with pytest.raises(Exception):  # noqa: B017
            list(default)
        return events

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        typed = await aparse(raw, to=stream_type(True))
        default = await aparse(raw)
        assert await aparse(raw, to=stream_type(True)) is typed
        assert await aparse(raw) is default
        assert await aparse(raw, to=stream_type(True)) is typed
        events = [event async for event in typed]
        with pytest.raises(Exception):  # noqa: B017
            [event async for event in default]
        return events

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @validate_transaction_metrics(
        name="test_raw_response_stream_parse_to_type",
        scoped_metrics=CREATE_METRICS,
        rollup_metrics=CREATE_METRICS,
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_raw_response_stream_parse_to_type")
    def _test():
        set_trace_info()
        assert run(sync_body, async_body)

    _test()


@reset_core_stats_engine()
def test_raw_response_stream_parse_to_type_only_consume_second(run, completed_stream_events, set_trace_info):
    # Only the stream that gets consumed matters, no matter which parse() call produced it.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        raw.parse()
        return list(raw.parse(to=stream_type(False)))

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        await aparse(raw)
        return [event async for event in await aparse(raw, to=stream_type(True))]

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @validate_transaction_metrics(
        name="test_raw_response_stream_parse_to_type_only_consume_second",
        scoped_metrics=CREATE_METRICS,
        rollup_metrics=CREATE_METRICS,
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_raw_response_stream_parse_to_type_only_consume_second")
    def _test():
        set_trace_info()
        assert run(sync_body, async_body)

    _test()


@reset_core_stats_engine()
def test_raw_response_parse_matches_sdk_signature(run, is_async, set_trace_info):
    # parse() must stay a coroutine function exactly when the SDK's own parse() is one.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        assert inspect.iscoroutinefunction(raw.parse) == inspect.iscoroutinefunction(raw.__wrapped__.parse)
        assert not inspect.iscoroutinefunction(raw.parse)
        return list(raw.parse())

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        assert inspect.iscoroutinefunction(raw.parse) == inspect.iscoroutinefunction(raw.__wrapped__.parse)
        return [event async for event in await aparse(raw)]

    @validate_custom_event_count(count=3)
    @background_task(name="test_raw_response_parse_matches_sdk_signature")
    def _test():
        set_trace_info()
        assert run(sync_body, async_body)

    _test()


@reset_core_stats_engine()
def test_raw_response_headers_then_parse(run, completed_stream_events, set_trace_info):
    # Looking at the raw response first doesn't get in the way of parsing the stream afterward.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        assert raw.status_code == 200
        assert "text/event-stream" in raw.headers["content-type"]
        return list(raw.parse())

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        assert raw.status_code == 200
        assert "text/event-stream" in raw.headers["content-type"]
        return [event async for event in await aparse(raw)]

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @validate_transaction_metrics(
        name="test_raw_response_headers_then_parse",
        scoped_metrics=CREATE_METRICS,
        rollup_metrics=CREATE_METRICS,
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_raw_response_headers_then_parse")
    def _test():
        set_trace_info()
        assert run(sync_body, async_body)

    _test()


@reset_core_stats_engine()
def test_raw_response_headers_only(run, set_trace_info):
    # The stream is never read, so there are no events to record. The caller must still be able to use the response.
    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        return raw.status_code, raw.headers["content-type"]

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        return raw.status_code, raw.headers["content-type"]

    @validate_custom_event_count(count=0)
    @background_task(name="test_raw_response_headers_only")
    def _test():
        set_trace_info()
        status_code, content_type = run(sync_body, async_body)
        assert status_code == 200
        assert "text/event-stream" in content_type

    _test()


@dt_enabled
@reset_core_stats_engine()
def test_raw_response_stream_error_mid_stream(run, set_trace_info):
    # The stream fails after it produced some output, which is not recorded as the completion.
    expected_events = [
        (
            {"type": "LlmChatCompletionSummary"},
            {
                "id": None,
                "timestamp": None,
                "span_id": None,
                "trace_id": "trace-id",
                "duration": None,
                "request.model": "claude-4-5-sonnet",
                "request.max_tokens": 100,
                "vendor": "anthropic",
                "ingest_source": "Python",
                "response.number_of_messages": 1,
                "error": True,
            },
        ),
        message_event("user", ERROR_PROMPT, 0, **{"response.model": "claude-4-5-sonnet"}),
    ]

    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs(ERROR_PROMPT))
        return list(raw.parse())

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs(ERROR_PROMPT))
        return [event async for event in await aparse(raw)]

    @validate_error_trace_attributes(
        "anthropic:APIStatusError",
        exact_attrs={"agent": {}, "intrinsic": {}, "user": {"error.code": "APIStatusError", "http.statusCode": 200}},
    )
    @validate_transaction_metrics(
        name="test_raw_response_stream_error_mid_stream",
        scoped_metrics=CREATE_METRICS,
        rollup_metrics=CREATE_METRICS,
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @validate_custom_events(expected_events)
    @validate_custom_event_count(count=2)
    @background_task(name="test_raw_response_stream_error_mid_stream")
    def _test():
        set_trace_info()
        trace = current_trace()
        with pytest.raises(anthropic.APIStatusError):
            run(sync_body, async_body)
        assert current_trace() is trace

    _test()


@reset_core_stats_engine()
def test_streaming_response_parse(run, completed_stream_events, set_trace_info):
    # with_streaming_response closes the response when the block exits, which must not end the trace a second time.
    def sync_body(messages):
        with messages.with_streaming_response.create(**create_kwargs()) as response:
            events = list(response.parse())
        with FunctionTrace("after_llm_call"):
            pass
        return events

    async def async_body(messages):
        async with messages.with_streaming_response.create(**create_kwargs()) as response:
            events = [event async for event in await aparse(response)]
        with FunctionTrace("after_llm_call"):
            pass
        return events

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @validate_transaction_metrics(
        name="test_streaming_response_parse",
        scoped_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        rollup_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_streaming_response_parse")
    def _test():
        set_trace_info()
        trace = current_trace()
        assert run(sync_body, async_body)
        assert current_trace() is trace

    _test()


@pytest.mark.parametrize("consume", ["iter_lines", "read"])
@reset_core_stats_engine()
def test_streaming_response_without_parse(run, consume, unfinished_stream_events, set_trace_info):
    # The caller reads the response body without ever calling parse(), so there is no event stream to record.
    # Closing the response still has to end the trace, or the following segments of the transaction get lost.
    def sync_body(messages):
        with messages.with_streaming_response.create(**create_kwargs()) as response:
            if consume == "iter_lines":
                body = "\n".join(response.iter_lines())
            else:
                body = response.read()
        with FunctionTrace("after_llm_call"):
            pass
        return body

    async def async_body(messages):
        async with messages.with_streaming_response.create(**create_kwargs()) as response:
            if consume == "iter_lines":
                body = "\n".join([line async for line in response.iter_lines()])
            else:
                body = await response.read()
        with FunctionTrace("after_llm_call"):
            pass
        return body

    @validate_custom_events(unfinished_stream_events)
    @validate_custom_event_count(count=2)
    @validate_transaction_metrics(
        name="test_streaming_response_without_parse",
        scoped_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        rollup_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_streaming_response_without_parse")
    def _test():
        set_trace_info()
        trace = current_trace()
        assert run(sync_body, async_body)
        assert current_trace() is trace

    _test()


@reset_core_stats_engine()
def test_streaming_response_parse_stopped_early(run, unfinished_stream_events, set_trace_info):
    # The caller stops reading the parsed stream before the end and leaves the block, which closes the response.
    def sync_body(messages):
        with messages.with_streaming_response.create(**create_kwargs()) as response:
            stream = response.parse()
            next(iter(stream))
        with FunctionTrace("after_llm_call"):
            pass

    async def async_body(messages):
        async with messages.with_streaming_response.create(**create_kwargs()) as response:
            stream = await aparse(response)
            await stream.__aiter__().__anext__()
        with FunctionTrace("after_llm_call"):
            pass

    @validate_custom_event_count(count=2)
    @validate_transaction_metrics(
        name="test_streaming_response_parse_stopped_early",
        scoped_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        rollup_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        custom_metrics=[(ANTHROPIC_VERSION_METRIC, 1)],
        background_task=True,
    )
    @background_task(name="test_streaming_response_parse_stopped_early")
    def _test():
        set_trace_info()
        trace = current_trace()
        run(sync_body, async_body)
        assert current_trace() is trace

    _test()


@reset_core_stats_engine()
def test_raw_response_parse_after_transaction_ended(run, set_trace_info):
    # The transaction is gone by the time the stream is read, so nothing can be recorded. This must not raise.
    @validate_custom_event_count(count=0)
    @background_task(name="test_raw_response_parse_after_transaction_ended")
    def _create():
        set_trace_info()
        return run(
            lambda messages: messages.with_raw_response.create(**create_kwargs()),
            lambda messages: messages.with_raw_response.create(**create_kwargs()),
        )

    raw = _create()
    events = run(lambda messages: list(raw.parse()), lambda messages: _consume_async(raw))
    assert events


async def _consume_async(raw):
    return [event async for event in await aparse(raw)]


@reset_core_stats_engine()
def test_raw_response_instrumentation_failure(run, is_async, monkeypatch, set_trace_info):
    # If the stream can't be wrapped, the caller gets the plain stream and no error. The trace still ends once.
    class FailingProxy:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("stream proxy failure")

    monkeypatch.setattr(
        "newrelic.hooks.mlmodel_anthropic.NRAsyncMessageStreamProxy"
        if is_async
        else "newrelic.hooks.mlmodel_anthropic.NRMessageStreamProxy",
        FailingProxy,
    )

    def sync_body(messages):
        raw = messages.with_raw_response.create(**create_kwargs())
        stream = raw.parse()
        assert raw.parse() is stream
        events = list(stream)
        with FunctionTrace("after_llm_call"):
            pass
        return events

    async def async_body(messages):
        raw = await messages.with_raw_response.create(**create_kwargs())
        stream = await aparse(raw)
        assert await aparse(raw) is stream
        events = [event async for event in stream]
        with FunctionTrace("after_llm_call"):
            pass
        return events

    @validate_custom_event_count(count=0)
    @validate_transaction_metrics(
        name="test_raw_response_instrumentation_failure",
        scoped_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        rollup_metrics=[*CREATE_METRICS, ("Function/after_llm_call", 1)],
        background_task=True,
    )
    @background_task(name="test_raw_response_instrumentation_failure")
    def _test():
        set_trace_info()
        trace = current_trace()
        assert run(sync_body, async_body)
        assert current_trace() is trace

    _test()


@reset_core_stats_engine()
def test_raw_response_stream_threaded_parse(
    sync_anthropic_client, completed_stream_events, monkeypatch, set_trace_info
):
    # Threads parsing the same raw response must all get a wrapped stream, and the call must be recorded once.
    from newrelic.hooks import mlmodel_anthropic

    class SlowProxy(mlmodel_anthropic.NRMessageStreamProxy):
        def __init__(self, *args, **kwargs):
            # Leave time for the other threads to reach parse() while the first one wraps the stream.
            time.sleep(0.05)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mlmodel_anthropic, "NRMessageStreamProxy", SlowProxy)
    thread_count = 4

    @validate_custom_events(completed_stream_events)
    @validate_custom_event_count(count=3)
    @background_task(name="test_raw_response_stream_threaded_parse")
    def _test():
        set_trace_info()
        raw = sync_anthropic_client.messages.with_raw_response.create(**create_kwargs())
        # Parse once through the SDK so every thread gets the same stream from the SDK's cache.
        raw.__wrapped__.parse()

        barrier = threading.Barrier(thread_count)
        parsed = [None] * thread_count

        def parse(index):
            barrier.wait()
            parsed[index] = raw.parse()

        threads = [threading.Thread(target=parse, args=(index,)) for index in range(thread_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert all(isinstance(stream, SlowProxy) for stream in parsed)
        assert all(stream is parsed[0] for stream in parsed)
        assert list(parsed[0])

    _test()
