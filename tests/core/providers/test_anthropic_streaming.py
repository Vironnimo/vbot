"""Anthropic Adapter streaming: SSE decoding, usage deltas, stream failures and retry."""

from __future__ import annotations

import gzip
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, override

import httpx
import pytest
import respx

from core.chat.streaming import StreamingAccumulator
from core.providers.anthropic import AnthropicAdapter
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from core.providers.http import ProviderHTTPTransports

from .anthropic_test_support import (
    ANTHROPIC_URL,
    COMPRESSIBLE_IMAGE_MESSAGES,
    CUSTOM_CONFIG,
    CUSTOM_URL,
    MODEL_ID,
    SAMPLE_MESSAGES,
    SAMPLE_TOOLS,
    make_adapter,
    sse,
    sse_response,
)

TEXT_EVENTS: tuple[dict[str, Any], ...] = (
    {"type": "message_start", "message": {"id": "msg_01", "usage": {"input_tokens": 25}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "Hello"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " world"}},
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 10, "output_tokens_details": {"thinking_tokens": 6}},
    },
)


async def _collect(adapter: AnthropicAdapter, **kwargs: Any) -> list[dict[str, Any]]:
    return [chunk async for chunk in adapter.stream(SAMPLE_MESSAGES, model_id=MODEL_ID, **kwargs)]


async def stream_chunks(body: str) -> list[dict[str, Any]]:
    """Stream one mocked SSE body through the native Adapter."""

    with respx.mock:
        respx.post(ANTHROPIC_URL).mock(return_value=sse_response(body))
        return await _collect(make_adapter())


# ---------------------------------------------------------------------------
# Request and SSE framing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("eager_tools", [False, True])
@pytest.mark.asyncio
async def test_stream_request_carries_stream_flag_defaults_and_native_headers(
    eager_tools: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = make_adapter(CUSTOM_CONFIG)
    if eager_tools:
        profile = adapter.wire_profile(MODEL_ID)
        curated = replace(
            profile, request=replace(profile.request, options={"eager_input_streaming": True})
        )
        monkeypatch.setattr(adapter, "wire_profile", lambda _model_id: curated)
    with respx.mock:
        route = respx.post(CUSTOM_URL).mock(return_value=sse_response(sse()))
        await _collect(adapter, temperature=None, tools=SAMPLE_TOOLS)

    request = route.calls.last.request
    payload = json.loads(request.content)
    assert payload["stream"] is True
    for tool in payload["tools"]:
        assert tool.get("eager_input_streaming") is (True if eager_tools else None)
    assert payload["temperature"] == 0.7
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["x-custom-header"] == "custom-value"


@pytest.mark.asyncio
async def test_stream_yields_ping_as_a_heartbeat_then_text_finish_and_usage() -> None:
    body = sse({"type": "ping"}, ": keep-alive comment\n\n", *TEXT_EVENTS)

    assert await stream_chunks(body) == [
        {"type": "heartbeat"},
        {"type": "usage", "input_tokens": 25},
        {"type": "content_delta", "text": "Hello"},
        {"type": "content_delta", "text": " world"},
        {"type": "finish", "reason": "stop"},
        {"type": "usage", "input_tokens": 25, "output_tokens": 10, "reasoning_tokens": 6},
    ]


@pytest.mark.asyncio
async def test_stream_joins_multiline_sse_data_frames() -> None:
    body = sse(
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,\n'
        'data: "delta":{"type":"text_delta","text":"Hello"}}\n\n'
    )

    assert await stream_chunks(body) == [{"type": "content_delta", "text": "Hello"}]


@pytest.mark.asyncio
async def test_malformed_sse_json_is_a_fatal_provider_error() -> None:
    with pytest.raises(ProviderError) as exc_info:
        await stream_chunks(sse('event: content_block_delta\ndata: {"type":\n\n', stop=False))

    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_stream_ending_without_message_stop_is_a_network_error() -> None:
    with pytest.raises(NetworkError):
        await stream_chunks(sse(*TEXT_EVENTS, stop=False))


# ---------------------------------------------------------------------------
# Reasoning, Tool calls and terminal outcome
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thinking_streams_visibly_and_accumulates_opaque_reasoning_blocks() -> None:
    thinking = {"type": "thinking", "thinking": "Need weather.", "signature": "opaque-signature"}
    redacted = {"type": "redacted_thinking", "data": "opaque-redacted"}
    body = sse(
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Need"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": " weather."},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "opaque-signature"},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": redacted},
        {"type": "content_block_stop", "index": 1},
    )

    assert await stream_chunks(body) == [
        {"type": "model_progress"},
        {"type": "reasoning_delta", "text": "Need"},
        {"type": "reasoning_delta", "text": " weather."},
        {"type": "reasoning_meta", "reasoning_meta": {"content_blocks": [thinking]}},
        {"type": "model_progress"},
        {"type": "reasoning_meta", "reasoning_meta": {"content_blocks": [thinking, redacted]}},
    ]


@pytest.mark.parametrize("initial", [{}, {"city": "Berlin"}])
@pytest.mark.asyncio
async def test_tool_use_streams_name_then_argument_fragments_and_finishes_as_tool_calls(
    initial: dict,
) -> None:
    body = sse(
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_abc",
                "name": "get_weather",
                "input": initial,
            },
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"city"'},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": ':"Berlin"}'},
        },
        # The block boundary also occurs before truncation/refusal. Only the
        # following message delta confirms that the last call can be run.
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
    )

    assert await stream_chunks(body) == [
        {
            "type": "tool_call_delta",
            "id": "toolu_abc",
            "name_delta": "get_weather",
            "arguments_delta": "",
        },
        {
            "type": "tool_call_delta",
            "id": "toolu_abc",
            "name_delta": "",
            "arguments_delta": '{"city"',
        },
        {
            "type": "tool_call_delta",
            "id": "toolu_abc",
            "name_delta": "",
            "arguments_delta": ':"Berlin"}',
        },
        {"type": "finish", "reason": "tool_calls"},
    ]


@pytest.mark.parametrize(
    ("block_stop", "stop_reason", "outcome"),
    [
        (True, "tool_use", "tool_calls"),
        (False, "tool_use", "tool_calls"),
        (False, "max_tokens", "output_truncated"),
        (False, "refusal", "content_filtered"),
    ],
)
@pytest.mark.asyncio
async def test_tool_use_without_fragments_keeps_complete_input_once(
    block_stop: bool, stop_reason: str, outcome: str
) -> None:
    arguments = {"city": "Bonn", "options": {"rain": True}}
    block = {"type": "tool_use", "name": "weather", "input": arguments}
    boundary = [{"type": "content_block_stop", "index": 0}] if block_stop else []
    body = sse(
        {"type": "content_block_start", "index": 0, "content_block": {**block, "id": "a"}},
        *boundary,
        {"type": "content_block_start", "index": 1, "content_block": {**block, "id": "b"}},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason}},
    )
    accumulator = StreamingAccumulator()
    started = []
    for delta in await stream_chunks(body):
        accumulator.add_delta(delta)
        if accumulator.finish_reason is None:
            started.extend(accumulator.take_completed_tool_calls())
    expected = [
        {"id": call_id, "name": "weather", "arguments": arguments} for call_id in ("a", "b")
    ]
    assert accumulator.finish_reason == outcome
    assert started == (expected[:1] if block_stop else [])
    assert started + accumulator.take_completed_tool_calls() == (
        expected if outcome == "tool_calls" else []
    )
    assert accumulator.finalize_assistant_fields().tool_calls == expected


@pytest.mark.parametrize("explicit_first", [True, False])
@pytest.mark.asyncio
async def test_mixed_messages_ids_never_merge_distinct_calls(explicit_first: bool) -> None:
    blocks: list[dict[str, Any]] = [
        {"type": "tool_use", "name": "read", "input": {"path": "a"}},
        {"type": "tool_use", "name": "search", "input": {"query": "b"}},
    ]
    blocks[0 if explicit_first else 1]["id"] = "tool_call_1" if explicit_first else "tool_call_0"
    events: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        events.extend(
            [
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {**block, "input": {}},
                },
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    },
                },
                {"type": "content_block_stop", "index": index},
            ]
        )
    events.append({"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
    accumulator = StreamingAccumulator()
    for delta in await stream_chunks(sse(*events)):
        accumulator.add_delta(delta)
    calls = accumulator.finalize_assistant_fields().tool_calls
    assert calls and len({call["id"] for call in calls}) == 2
    assert [(call["name"], call["arguments"]) for call in calls] == [
        ("read", {"path": "a"}),
        ("search", {"query": "b"}),
    ]
    assert (
        calls
        == make_adapter().normalize_response({"content": blocks, "stop_reason": "tool_use"})[
            "tool_calls"
        ]
    )


@pytest.mark.parametrize("name", [None, ""])
@pytest.mark.asyncio
async def test_tool_call_with_invalid_name_survives_for_canonical_rejection(name) -> None:
    def tool_use(index: int, call_id: str, tool_name: object) -> tuple[dict, dict]:
        block = {"type": "tool_use", "id": call_id, "name": tool_name, "input": {}}
        return (
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_stop", "index": index},
        )

    body = sse(
        *tool_use(0, "invalid_call", name),
        *tool_use(1, "valid_call", "status"),
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    )
    accumulator = StreamingAccumulator()
    for delta in await stream_chunks(body):
        accumulator.add_delta(delta)

    result = accumulator.finalize_assistant_fields()
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls is not None
    assert [call["id"] for call in result.tool_calls] == ["invalid_call", "valid_call"]
    assert result.tool_calls[0]["rejection"]["code"] == "malformed_tool_call"
    assert "rejection" not in result.tool_calls[1]


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("max_tokens", "output_truncated"), ({}, "unknown")],
)
@pytest.mark.asyncio
async def test_stream_stop_reason_maps_to_terminal_outcome(stop_reason, expected) -> None:
    body = sse({"type": "message_delta", "delta": {"stop_reason": stop_reason}})

    assert await stream_chunks(body) == [{"type": "finish", "reason": expected}]


# ---------------------------------------------------------------------------
# Usage deltas
# ---------------------------------------------------------------------------

_NO_USAGE = object()


_START_WITH_CACHE = {
    "input_tokens": 25,
    "cache_read_input_tokens": 1000,
    "cache_creation_input_tokens": 200,
}
_INPUT_WITH_CACHE = {"input_tokens": 1225, "cache_read_tokens": 1000, "cache_write_tokens": 200}


@pytest.mark.parametrize(
    ("start_usage", "terminal_usage", "expected"),
    [
        pytest.param(
            _START_WITH_CACHE,
            {"output_tokens": 10},
            [_INPUT_WITH_CACHE, {**_INPUT_WITH_CACHE, "output_tokens": 10}],
            id="cache-folded-into-input",
        ),
        pytest.param(
            # Counters a later event omits or nulls keep their earlier value.
            _START_WITH_CACHE,
            {"input_tokens": 25, "cache_read_input_tokens": None, "output_tokens": 10},
            [_INPUT_WITH_CACHE, {**_INPUT_WITH_CACHE, "output_tokens": 10}],
            id="terminal-keeps-start-cache",
        ),
        pytest.param(
            {**_START_WITH_CACHE, "output_tokens_details": {"thinking_tokens": 3}},
            {
                "input_tokens": False,
                "cache_read_input_tokens": -1,
                "cache_creation_input_tokens": 2**62,
                "output_tokens": 10,
                "output_tokens_details": {"thinking_tokens": None},
            },
            [_INPUT_WITH_CACHE, {**_INPUT_WITH_CACHE, "output_tokens": 10, "reasoning_tokens": 3}],
            id="invalid-terminal-counters-keep-earlier-measurements",
        ),
        pytest.param(
            {"input_tokens": 0, "output_tokens": 0},
            {
                "input_tokens": 648,
                "output_tokens": 1180,
                "cache_read_input_tokens": 125568,
                "output_tokens_details": {"thinking_tokens": 44},
            },
            [
                {
                    "input_tokens": 126216,
                    "output_tokens": 1180,
                    "cache_read_tokens": 125568,
                    "reasoning_tokens": 44,
                }
            ],
            id="terminal-snapshot-replaces-start",
        ),
        pytest.param(
            _NO_USAGE, {"output_tokens": 10}, [{"output_tokens": 10}], id="output-without-input"
        ),
        pytest.param(
            # A stream cut before its terminal usage keeps the input.
            {"input_tokens": 25},
            _NO_USAGE,
            [{"input_tokens": 25}],
            id="no-terminal-usage",
        ),
        pytest.param(
            {"input_tokens": 2589},
            {"output_tokens": 0},
            [{"input_tokens": 2589}, {"input_tokens": 2589, "output_tokens": 0}],
            id="zero-output",
        ),
        pytest.param(
            {"input_tokens": 17},
            {"input_tokens": 23},
            [{"input_tokens": 17}, {"input_tokens": 23}],
            id="terminal-input-only",
        ),
        pytest.param(
            {
                "input_tokens": 17,
                "cache_read_input_tokens": True,
                "cache_creation_input_tokens": -20,
            },
            {"output_tokens": 8},
            [{"input_tokens": 17}, {"input_tokens": 17, "output_tokens": 8}],
            id="unusable-cache-counters",
        ),
        pytest.param(
            _NO_USAGE,
            {
                "input_tokens": 999_999_999,
                "cache_read_input_tokens": 2,
                "cache_creation_input_tokens": 7,
                "output_tokens": 10,
            },
            [{"cache_read_tokens": 2, "cache_write_tokens": 7, "output_tokens": 10}],
            id="oversized-input-total-keeps-cache-and-output",
        ),
        pytest.param(
            {"cache_read_input_tokens": 27, "output_tokens": 2**62},
            {"output_tokens_details": {"thinking_tokens": 0}},
            [{"cache_read_tokens": 27}, {"cache_read_tokens": 27, "reasoning_tokens": 0}],
            id="independent-cache-and-thinking-without-primary",
        ),
    ],
)
@pytest.mark.asyncio
async def test_stream_usage_reports_cumulative_measured_counters(
    start_usage, terminal_usage, expected
) -> None:
    message: dict[str, Any] = {"id": "msg_01"}
    if start_usage is not _NO_USAGE:
        message["usage"] = start_usage
    terminal: dict[str, Any] = {"type": "message_delta"}
    if terminal_usage is not _NO_USAGE:
        terminal["usage"] = terminal_usage

    chunks = await stream_chunks(sse({"type": "message_start", "message": message}, terminal))

    assert chunks == [{"type": "usage", **usage} for usage in expected]


# ---------------------------------------------------------------------------
# Failures and retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error_type", "expected_type", "retryable"),
    [
        ("overloaded_error", ProviderError, True),
        ("rate_limit_error", ProviderRateLimitError, True),
        ("timeout_error", ProviderTimeoutError, True),
        ("invalid_request_error", ProviderError, False),
        ("authentication_error", ProviderAuthError, False),
        ("future_unknown_error", ProviderError, False),
    ],
)
@pytest.mark.asyncio
async def test_in_band_error_event_is_classified_by_its_documented_type(
    error_type, expected_type, retryable
) -> None:
    body = sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
        {"type": "error", "error": {"type": error_type, "message": "stream failed"}},
        stop=False,
    )

    with pytest.raises(ProviderError, match="stream failed") as exc_info:
        await stream_chunks(body)

    assert type(exc_info.value) is expected_type
    assert exc_info.value.retryable is retryable


@pytest.mark.parametrize(
    ("error", "has_output", "revises", "expected_encodings"),
    [
        pytest.param(None, False, False, ["gzip", None, None], id="plain-stream-accepted"),
        pytest.param(
            "Unsupported input image",
            False,
            False,
            ["gzip", None, "gzip"],
            id="plain-stream-rejected",
        ),
        pytest.param(
            "Unsupported input image",
            True,
            False,
            ["gzip", None, "gzip"],
            id="plain-stream-rejected-after-partial-output",
        ),
        pytest.param(
            "temperature is not supported for this model",
            False,
            True,
            ["gzip", None, "gzip", "gzip"],
            id="plain-shape-rejected-and-revised",
        ),
    ],
)
@pytest.mark.asyncio
async def test_encoding_fallback_requires_the_same_plain_stream_to_be_accepted(
    error: str | None, has_output: bool, revises: bool, expected_encodings: list[str | None]
) -> None:
    messages = COMPRESSIBLE_IMAGE_MESSAGES
    fallback = (
        sse_response(
            sse(
                {"type": "ping"},
                *(TEXT_EVENTS[:3] if has_output else TEXT_EVENTS[:1]),
                {"type": "error", "error": {"type": "invalid_request_error", "message": error}},
                stop=False,
            )
        )
        if error is not None
        else sse_response(sse(*TEXT_EVENTS))
    )
    scheduled = [httpx.Response(415, text=error or "Unsupported Media Type"), fallback]
    if revises:
        scheduled.append(sse_response(sse(*TEXT_EVENTS)))
    scheduled.append(sse_response(sse(*TEXT_EVENTS)))
    owner = ProviderHTTPTransports()
    try:
        with respx.mock as router:
            route = router.post(ANTHROPIC_URL).mock(side_effect=scheduled)
            async with make_adapter(
                http_transport=owner.scope("anthropic", "api-key", "a")
            ) as first:
                options = {"temperature": 0.5, "thinking_effort": "none"} if revises else {}
                if error is not None and not revises:
                    with pytest.raises(ProviderError, match=error):
                        _ = [delta async for delta in first.stream(messages, model_id=MODEL_ID)]
                else:
                    deltas = [
                        delta
                        async for delta in first.stream(messages, model_id=MODEL_ID, **options)
                    ]
                    if revises:
                        # The ping before rejection keeps the transport alive
                        # without ruling out a corrected request.
                        assert deltas[0] == {"type": "heartbeat"}
                    assert {"type": "content_delta", "text": "Hello"} in deltas
            async with make_adapter(
                http_transport=owner.scope("anthropic", "api-key", "b")
            ) as later:
                _ = [delta async for delta in later.stream(messages, model_id=MODEL_ID)]
    finally:
        await owner.aclose()

    sent = [call.request for call in route.calls]
    assert [request.headers.get("content-encoding") for request in sent] == expected_encodings
    assert gzip.decompress(sent[0].content) == sent[1].content
    if revises:
        assert json.loads(sent[1].content)["temperature"] == 0.5
        assert "temperature" not in json.loads(gzip.decompress(sent[2].content))


@pytest.mark.parametrize(
    ("attempt", "expected_type", "calls"),
    [
        pytest.param(httpx.Response(401, text="Unauthorized"), ProviderAuthError, 1, id="401"),
        pytest.param(
            httpx.Response(529, headers={"X-Should-Retry": "false"}),
            ProviderError,
            1,
            id="529-no-retry",
        ),
        pytest.param(httpx.TimeoutException("timed out"), ProviderTimeoutError, 4, id="timeout"),
        pytest.param(httpx.ConnectError("connection failed"), NetworkError, 4, id="connect-error"),
    ],
)
@pytest.mark.asyncio
async def test_stream_connect_failures_are_classified_after_retries(
    attempt, expected_type, calls
) -> None:
    with respx.mock:
        route = respx.post(ANTHROPIC_URL).mock(side_effect=[attempt] * 4)
        with pytest.raises(expected_type) as caught:
            await _collect(make_adapter())

    assert route.call_count == calls
    if isinstance(attempt, httpx.Response) and attempt.status_code == 529:
        assert caught.value.public_error_kind == "provider_overloaded"


class _BrokenStream(httpx.AsyncByteStream):
    """A response body that fails after the connection is established."""

    def __init__(self, failure: Exception) -> None:
        self._failure = failure
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'event: ping\ndata: {"type":"ping"}\n\n'
        raise self._failure

    @override
    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("failure", "expected_type"),
    [
        (httpx.ReadError("socket closed"), NetworkError),
        (httpx.TimeoutException("timed out"), ProviderTimeoutError),
    ],
)
@pytest.mark.asyncio
async def test_mid_stream_failure_is_wrapped_and_closes_the_response(
    failure, expected_type
) -> None:
    body = _BrokenStream(failure)

    with respx.mock:
        respx.post(ANTHROPIC_URL).mock(return_value=httpx.Response(200, stream=body))
        with pytest.raises(expected_type):
            await _collect(make_adapter())

    assert body.closed is True


class _RotatingTokenGetter:
    """Token getter that yields a fresh token on each call."""

    def __init__(self, tokens: list[str]) -> None:
        self._tokens = tokens
        self.calls = 0

    async def __call__(self) -> str:
        token = self._tokens[min(self.calls, len(self._tokens) - 1)]
        self.calls += 1
        return token


@pytest.mark.asyncio
async def test_stream_connect_retry_rebuilds_auth_headers() -> None:
    adapter = make_adapter(token_getter=_RotatingTokenGetter(["stale-token", "fresh-token"]))

    with respx.mock:
        route = respx.post(ANTHROPIC_URL).mock(
            side_effect=[
                httpx.Response(500, headers={"x-should-retry": "true"}),
                sse_response(sse()),
            ]
        )
        assert await _collect(adapter) == []

    assert [call.request.headers["x-api-key"] for call in route.calls] == [
        "stale-token",
        "fresh-token",
    ]
    assert route.calls[1].request.headers["anthropic-version"] == "2023-06-01"
