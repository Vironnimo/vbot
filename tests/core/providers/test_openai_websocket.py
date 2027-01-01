"""OpenAI Adapter Responses WebSocket transport: continuation, route isolation, fallback, tracing.

Every socket is an in-memory fake injected through ``responses_websocket_connect``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import zlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import respx
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close, CloseCode
from websockets.http11 import Response
from websockets.protocol import State

import core.providers._responses_websocket as websocket_module
import core.providers.http as http_module
import core.providers.openai as openai_module
from core.chat.streaming import STREAM_CHUNK_TIMEOUT_SECONDS, stream_model_response
from core.debug.recorder import DebugContext, ProviderDebugRecorder
from core.debug.store import DebugTraceStore
from core.providers._responses_websocket import (
    RESPONSES_SOCKET_IDLE_SECONDS,
    RESPONSES_SOCKET_MAX_AGE_SECONDS,
    RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS,
    ResponsesRequestDigest,
    ResponsesStringDigests,
    responses_conversation_id,
)
from core.providers.adapter import request_body_recovery
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUsageLimitError,
)
from core.providers.openai import CODEX_WEBSOCKET_BETA, OpenAIAdapter, ResponsesTransports
from core.sessions import SessionAddress
from core.utils.retry import TransportObserver, caller_owns_retries
from core.utils.tls import shared_ssl_context

from .openai_test_support import (
    ACCOUNT_ID,
    API_KEY,
    CODEX_TOOLS,
    OPENAI_SUBSCRIPTION_URL,
    SAMPLE_MESSAGES,
    FakeCodexWebSocket,
    FakeCodexWebSocketConnector,
    RotatingTokenGetter,
    WebSocketClock,
    bundled_model_lookup,
    codex_adapter,
    codex_sse_response,
    jwt_with_account,
    platform_adapter,
    websocket_ping_timeout,
)

MODEL_ID = "gpt-5.6-terra"
CONVERSATION_ID = "orchestrator:sess-42"


def _start_chat(
    adapter: OpenAIAdapter, *, affinity_id: str = CONVERSATION_ID, project_id: str | None = None
) -> None:
    adapter.start_chat_transport(
        MODEL_ID,
        address=SessionAddress(project_id, "orchestrator", "sess-42"),
        affinity_id=affinity_id,
        fast_mode=False,
    )


def _completed(response_id: str, output: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 2, "output_tokens": 3},
        },
    }


def _output_item_done(output_index: int, item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "response.output_item.done", "output_index": output_index, "item": item}


_REASONING_ITEM = {
    "id": "rs_1",
    "type": "reasoning",
    "summary": [{"type": "summary_text", "text": "Checking"}],
    "encrypted_content": "opaque-reasoning",
}

_TOOL_CALL_ITEM = {
    "id": "fc_1",
    "type": "function_call",
    "status": "completed",
    "call_id": "call_1",
    "name": "lookup",
    "arguments": '{"query":"river"}',
}

_FINAL_MESSAGE_ITEM = {
    "id": "msg_2",
    "type": "message",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "Done"}],
}

_TOOL_OUTPUT = {
    "type": "function_call_output",
    "call_id": "call_1",
    "output": '{"ok":true,"data":{"level":91}}',
}

_FULL_CONTEXT_INPUT_KINDS = ["user", "reasoning", "function_call", "function_call_output"]


def _tool_call_turn(response_id: str) -> list[dict[str, Any]]:
    return [_completed(response_id, [dict(_REASONING_ITEM), dict(_TOOL_CALL_ITEM)])]


def _final_turn(response_id: str) -> list[dict[str, Any]]:
    return [_completed(response_id, [dict(_FINAL_MESSAGE_ITEM)])]


def _input_kinds(payload: dict[str, Any]) -> list[str]:
    return [item.get("type", item.get("role")) for item in payload["input"]]


def _messages_with_tool_result(
    normalized: dict[str, Any], history: list[dict[str, Any]] = SAMPLE_MESSAGES
) -> list[dict[str, Any]]:
    return [
        *history,
        {
            "role": "assistant",
            "content": normalized["content"],
            "reasoning": normalized["reasoning"],
            "reasoning_meta": normalized["reasoning_meta"],
            "tool_calls": normalized["tool_calls"],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup",
            "content": _TOOL_OUTPUT["output"],
        },
    ]


async def _send(
    adapter: OpenAIAdapter,
    messages: list[dict[str, Any]] = SAMPLE_MESSAGES,
    **kwargs: Any,
) -> dict[str, Any]:
    kwargs.setdefault("model_id", MODEL_ID)
    kwargs.setdefault("conversation_id", CONVERSATION_ID)
    return adapter.normalize_response(await adapter.send(messages, **kwargs))


async def _stream(
    adapter: OpenAIAdapter,
    messages: list[dict[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    """Stream one turn as a Run does and assemble the fields a replay needs."""
    kwargs.setdefault("model_id", MODEL_ID)
    kwargs.setdefault("conversation_id", CONVERSATION_ID)
    content: list[str] = []
    reasoning: list[str] = []
    turn: dict[str, Any] = {"reasoning_meta": None, "tool_calls": []}
    async for delta in adapter.stream(messages, **kwargs):
        if delta["type"] == "content_delta":
            content.append(delta["text"])
        elif delta["type"] == "reasoning_delta":
            reasoning.append(delta["text"])
        elif delta["type"] == "reasoning_meta":
            turn["reasoning_meta"] = delta["reasoning_meta"]
        elif delta["type"] == "tool_call_delta":
            turn["tool_calls"].append(
                {
                    "id": delta["id"],
                    "name": delta["name_delta"],
                    "arguments": json.loads(delta["arguments_delta"]),
                }
            )
    return {**turn, "content": "".join(content) or None, "reasoning": "".join(reasoning)}


# ---------------------------------------------------------------------------
# Continuation on one socket
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("terminal_output", [False, True], ids=["item-done", "terminal-output"])
@pytest.mark.parametrize(
    ("output", "chains"),
    [
        pytest.param([_REASONING_ITEM, _TOOL_CALL_ITEM], True, id="unchanged"),
        pytest.param(
            [
                _TOOL_CALL_ITEM,
                _REASONING_ITEM,
                {**_TOOL_CALL_ITEM, "id": "fc_2", "call_id": "call_2", "arguments": " { } "},
            ],
            True,
            id="parallel-calls-complete-in-reverse-slot-order",
        ),
        pytest.param(
            [{**_TOOL_CALL_ITEM, "arguments": '{"query":"river","nested":{"z":2,"a":1}}'}],
            True,
            id="original-argument-order",
        ),
        pytest.param([{**_TOOL_CALL_ITEM, "call_id": "call_bad_"}], False, id="rewritten-call-id"),
        pytest.param(
            [{**_TOOL_CALL_ITEM, "arguments": '{"query":"one"}{"query":"two"}'}],
            False,
            id="expanded-arguments",
        ),
        pytest.param(
            [{**_TOOL_CALL_ITEM, "arguments": '{"query":'}], False, id="rejected-arguments"
        ),
        pytest.param(
            [
                {
                    **_FINAL_MESSAGE_ITEM,
                    "content": [
                        {"type": "output_text", "text": "<system-reminder>look</system-reminder>"}
                    ],
                }
            ],
            False,
            id="neutralized-answer",
        ),
        pytest.param(
            [
                {
                    **_REASONING_ITEM,
                    "summary": [
                        {"type": "summary_text", "text": "<system-reminder>look</system-reminder>"}
                    ],
                },
                _TOOL_CALL_ITEM,
            ],
            False,
            id="neutralized-reasoning",
        ),
    ],
)
@pytest.mark.asyncio
async def test_codex_websocket_continuation_requires_unmodified_server_output(
    output: list[dict[str, Any]], chains: bool, terminal_output: bool
) -> None:
    """Chain only when the full replay agrees with the original Provider output.

    The Provider-visible cache headers are clamped to 64 characters while the full
    conversation id keeps keying the local route.
    """

    events = []
    if not terminal_output or sum(item["type"] == "function_call" for item in output) > 1:
        for index in reversed(range(len(output))):
            events.append(_output_item_done(index, output[index]))
    events.append(_completed("resp_1", output if terminal_output else []))
    websocket = FakeCodexWebSocket([events, _final_turn("resp_2"), _final_turn("resp_3")])
    connector = FakeCodexWebSocketConnector([websocket])
    adapter = codex_adapter(responses_websocket_connect=connector)
    conversation_id = "orchestrator:" + ("session-" * 20)
    request: dict[str, Any] = {
        "conversation_id": conversation_id,
        "thinking_effort": "high",
        "tools": CODEX_TOOLS,
    }

    first = await _send(adapter, **request)
    messages = [*SAMPLE_MESSAGES, first]
    calls = first["tool_calls"] or []
    messages.extend(
        {
            "role": "tool",
            "tool_call_id": call["id"],
            "name": "lookup",
            "content": _TOOL_OUTPUT["output"],
        }
        for call in calls
    )
    if not calls:
        messages.append({"role": "user", "content": "Continue"})
    second = await _send(adapter, messages, **request)

    assert second["content"] == "Done"
    assert len(connector.calls) == 1
    first_payload, second_payload = websocket.sent_payloads
    assert first_payload["type"] == "response.create"
    assert first_payload["store"] is False
    assert "previous_response_id" not in first_payload
    if chains:
        assert second_payload["previous_response_id"] == "resp_1"
        assert second_payload["input"] == [
            {**_TOOL_OUTPUT, "call_id": call["id"]} for call in calls
        ]
    else:
        assert "previous_response_id" not in second_payload
        assert second_payload["input"][: len(first_payload["input"])] == first_payload["input"]
        replay = second_payload["input"][len(first_payload["input"]) :]
        assert replay[: len(output)] != output
        wire_calls = [item for item in replay if item.get("type") == "function_call"]
        wire_results = [item for item in replay if item.get("type") == "function_call_output"]
        assert [item["call_id"] for item in wire_calls] == [
            item["call_id"] for item in wire_results
        ]
        assert len(wire_calls) == len(calls)
        # A full replay starts a fresh, usable chain on the same socket.
        await _send(adapter, [*messages, second, {"role": "user", "content": "Again"}], **request)
        assert websocket.sent_payloads[2]["previous_response_id"] == "resp_2"
        assert _input_kinds(websocket.sent_payloads[2]) == ["user"]
    url, connect_kwargs = connector.calls[0]
    assert url == "wss://chatgpt.com/backend-api/codex/responses"
    headers = connect_kwargs["additional_headers"]
    assert headers["OpenAI-Beta"] == CODEX_WEBSOCKET_BETA
    assert headers["session-id"] == conversation_id[:64]
    assert headers["x-client-request-id"] == conversation_id[:64]
    assert "session_id" not in headers
    # One process-wide TLS context: no CA bundle parse per connection on the loop.
    assert connect_kwargs["ssl"] is shared_ssl_context()
    await adapter.aclose()
    assert websocket.closed is True


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(
            [
                _output_item_done(0, _REASONING_ITEM),
                _output_item_done(1, _FINAL_MESSAGE_ITEM),
                _completed("resp_1", [_REASONING_ITEM]),
            ],
            id="nonempty-terminal-output-omits-final-message",
        ),
        pytest.param(
            [
                _output_item_done(0, _REASONING_ITEM),
                _output_item_done(1, _FINAL_MESSAGE_ITEM),
                _completed("resp_1", [_REASONING_ITEM, {**_FINAL_MESSAGE_ITEM, "content": []}]),
            ],
            id="terminal-output-empties-the-same-completed-message",
        ),
        pytest.param(
            [
                _output_item_done(0, _REASONING_ITEM),
                {
                    "type": "response.output_item.added",
                    "output_index": 1,
                    "item": {**_FINAL_MESSAGE_ITEM, "content": [], "status": "in_progress"},
                },
                {"type": "response.output_text.delta", "output_index": 1, "delta": "Done"},
                _completed(
                    "resp_1",
                    [
                        _REASONING_ITEM,
                        {**_FINAL_MESSAGE_ITEM, "content": [{"type": "output_text", "text": "Do"}]},
                    ],
                ),
            ],
            id="terminal-output-shortens-the-same-streamed-message",
        ),
        pytest.param([{"type": "response.output_text.delta", "delta": "Done"}], id="delta-only"),
        pytest.param(
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": _FINAL_MESSAGE_ITEM,
                }
            ],
            id="added-only",
        ),
        pytest.param(
            [
                _output_item_done(0, _FINAL_MESSAGE_ITEM),
                {"type": "response.output_text.delta", "output_index": 1, "delta": "Extra"},
            ],
            id="unfinished-second-slot",
        ),
        pytest.param([_output_item_done(1, _FINAL_MESSAGE_ITEM)], id="missing-first-slot"),
        pytest.param(
            [
                _output_item_done(0, _FINAL_MESSAGE_ITEM),
                {
                    "type": "response.reasoning_summary_part.done",
                    "part": {"type": "summary_text", "text": "Checking"},
                },
            ],
            id="unindexed-summary",
        ),
    ],
)
@pytest.mark.asyncio
async def test_codex_websocket_requires_final_output_evidence_for_continuation(
    events: list[dict[str, Any]],
) -> None:
    if events[-1]["type"] != "response.completed":
        events = [*events, _completed("resp_1", [])]
    websocket = FakeCodexWebSocket([events, _final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([websocket])
    adapter = codex_adapter(responses_websocket_connect=connector)
    try:
        first = await _send(adapter)
        await _send(adapter, [*SAMPLE_MESSAGES, first, {"role": "user", "content": "Continue"}])
        assert len(connector.calls) == 1
        first_payload, second_payload = websocket.sent_payloads
        assert "previous_response_id" not in second_payload
        assert second_payload["input"][: len(first_payload["input"])] == first_payload["input"]
        if events[-1]["response"]["output"]:
            assert second_payload["input"][-3:-1] == [_REASONING_ITEM, _FINAL_MESSAGE_ITEM]
        assert second_payload["input"][-1] == {
            "role": "user",
            "content": [{"type": "input_text", "text": "Continue"}],
        }
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_outcome", ["closed", "cancelled", "failed"])
async def test_closing_a_partial_codex_stream_releases_the_socket_for_the_next_request(
    close_outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    partial = FakeCodexWebSocket([[{"type": "response.output_text.delta", "delta": "partial"}]])
    closing = asyncio.Event()
    if close_outcome != "closed":

        class Transport:
            def abort(self) -> None:
                partial.closed = True

        async def stalled_close() -> None:
            closing.set()
            if close_outcome == "failed":
                raise OSError("close handshake failed")
            await asyncio.Future[None]()

        monkeypatch.setattr(partial, "transport", Transport(), raising=False)
        monkeypatch.setattr(partial, "close", stalled_close)
    replacement = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([partial, replacement])
    adapter = codex_adapter(responses_websocket_connect=connector)
    stream = cast(
        AsyncGenerator[dict[str, Any]],
        adapter.stream(SAMPLE_MESSAGES, model_id=MODEL_ID, conversation_id=CONVERSATION_ID),
    )
    try:
        assert await anext(stream) == {"type": "content_delta", "text": "partial"}
        if close_outcome == "cancelled":
            close_task = asyncio.ensure_future(stream.aclose())
            await closing.wait()
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
        else:
            await stream.aclose()
        assert partial.closed is True

        # A socket lock left held by the abandoned stream would block this request.
        assert (await asyncio.wait_for(_send(adapter), timeout=1))["content"] == "Done"
        assert len(connector.calls) == 2
        assert "previous_response_id" not in replacement.sent_payloads[0]
    finally:
        await stream.aclose()
        await adapter.aclose()


@pytest.mark.parametrize(
    "code", ["previous_response_not_found", "websocket_connection_limit_reached"]
)
@pytest.mark.asyncio
async def test_codex_websocket_lost_continuation_reconnects_with_full_context(code: str) -> None:
    """A vanished continuation or an ended connection is replayed once on a fresh socket."""

    first_websocket = FakeCodexWebSocket(
        [
            [
                {"type": "codex.response.metadata", "headers": {"X-Codex-Turn-State": ["first"]}},
                {"type": "response.metadata", "headers": {"x-codex-turn-state": "later"}},
                *_tool_call_turn("resp_1"),
            ],
            [{"type": "error", "status": 400, "error": {"code": code, "message": "Test."}}],
        ]
    )
    replacement_websocket = FakeCodexWebSocket([_final_turn("resp_2")])
    compacted_websocket = FakeCodexWebSocket([_final_turn("resp_3")])
    connector = FakeCodexWebSocketConnector(
        [first_websocket, replacement_websocket, compacted_websocket]
    )
    adapter = codex_adapter(responses_websocket_connect=connector)
    options = {"model_id": "gpt-6.2-sol", "tools": CODEX_TOOLS}

    first = await _send(adapter, SAMPLE_MESSAGES, **options)
    second = await _send(adapter, _messages_with_tool_result(first), **options)

    assert second["content"] == "Done"
    assert len(connector.calls) == 2
    assert first_websocket.sent_payloads[1]["previous_response_id"] == "resp_1"
    replay = replacement_websocket.sent_payloads[0]
    header = "x-codex-turn-state"
    assert "client_metadata" not in first_websocket.sent_payloads[0]
    assert first_websocket.sent_payloads[1]["client_metadata"] == {header: "first"}
    assert connector.calls[1][1]["additional_headers"][header] == "first"
    assert replay["client_metadata"] == {header: "first"}
    assert "previous_response_id" not in replay
    assert _input_kinds(replay) == ["developer", *_FULL_CONTEXT_INPUT_KINDS]
    assert replay["input"][0] == first_websocket.sent_payloads[0]["input"][0]
    assert first_websocket.sent_payloads[1]["input"] == [_TOOL_OUTPUT]
    # A new prompt epoch and its compacted history restart from their own developer message.
    compacted = [
        {"role": "system", "content": "new prompt"},
        {"role": "user", "content": "summary"},
    ]
    await _send(adapter, compacted, **options)
    rebuilt = compacted_websocket.sent_payloads[0]
    assert "previous_response_id" not in rebuilt
    assert _input_kinds(rebuilt) == ["developer", "user"]
    assert rebuilt["input"][0]["content"][0]["text"] == "new prompt"
    assert first_websocket.closed is True
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning_received", [False, True], ids=["created", "opaque-reasoning"])
async def test_codex_websocket_does_not_replay_after_the_turn_started(
    reasoning_received: bool,
) -> None:
    reasoning = {"id": "rs_interrupted", "type": "reasoning", "encrypted_content": "opaque"}
    first_websocket = FakeCodexWebSocket(
        [
            _tool_call_turn("resp_1"),
            [
                _output_item_done(0, reasoning)
                if reasoning_received
                else {"type": "response.created"},
                {
                    "type": "error",
                    "status": 400,
                    "error": {"code": "websocket_connection_limit_reached"},
                },
            ],
        ]
    )
    replacement_websocket = FakeCodexWebSocket([_final_turn("replacement")])
    connector = FakeCodexWebSocketConnector([first_websocket, replacement_websocket])
    adapter = codex_adapter(responses_websocket_connect=connector)

    try:
        first = await _send(adapter, tools=CODEX_TOOLS)
        deltas = []
        with pytest.raises(ProviderError):
            async for delta in adapter.stream(
                _messages_with_tool_result(first),
                model_id=MODEL_ID,
                conversation_id=CONVERSATION_ID,
                tools=CODEX_TOOLS,
            ):
                deltas.append(delta)

        if reasoning_received:
            assert deltas == [
                {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [reasoning]}}
            ]
        else:
            assert deltas == []
        assert len(connector.calls) == 1
        assert first_websocket.closed
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# Route isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second_conversation", "second_model", "accounts"),
    [
        pytest.param(
            "orchestrator:fork", MODEL_ID, ("acct_one", "acct_one"), id="conversation-change"
        ),
        pytest.param(CONVERSATION_ID, "gpt-5.6-sol", ("acct_one", "acct_one"), id="model-change"),
        pytest.param(CONVERSATION_ID, MODEL_ID, ("acct_one", "acct_two"), id="account-change"),
    ],
)
@pytest.mark.asyncio
async def test_codex_websocket_never_chains_across_a_route_change(
    second_conversation: str, second_model: str, accounts: tuple[str, str]
) -> None:
    """Conversation, Model and ChatGPT Account isolate continuation; cache affinity does not."""

    first_websocket = FakeCodexWebSocket([_tool_call_turn("resp_1")])
    second_websocket = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([first_websocket, second_websocket])
    adapter = codex_adapter(
        RotatingTokenGetter([jwt_with_account(account) for account in accounts]),
        responses_websocket_connect=connector,
    )
    shared: dict[str, Any] = {
        "prompt_cache_affinity_id": "shared-cache-lineage",
        "tools": CODEX_TOOLS,
    }

    first = await _send(adapter, **shared)
    await _send(
        adapter,
        _messages_with_tool_result(first),
        model_id=second_model,
        conversation_id=second_conversation,
        **shared,
    )

    assert len(connector.calls) == 2
    second_payload = second_websocket.sent_payloads[0]
    assert "previous_response_id" not in second_payload
    assert _input_kinds(second_payload) == _FULL_CONTEXT_INPUT_KINDS
    assert connector.headers("chatgpt-account-id") == list(accounts)
    assert connector.headers("session-id") == ["shared-cache-lineage"] * 2
    assert connector.headers("x-client-request-id") == ["shared-cache-lineage"] * 2
    await adapter.aclose()


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


def _failed(code: str) -> dict[str, Any]:
    return {
        "type": "response.failed",
        "response": {
            "id": "resp_failed",
            "status": "failed",
            "instructions": "test-instructions-sentinel",
            "error": {"code": code, "message": "Test failure. Please retry."},
        },
    }


def _error_frame(status: int, **error: Any) -> dict[str, Any]:
    return {
        "type": "error",
        "status": status,
        "error": {"message": "Test failure.", **error},
        "headers": {"x-test-header": "test-header-sentinel"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "code", "retryable", "wrapped"),
    [
        ("response.failed", "insufficient_quota", False, True),
        ("response.failed", "websocket_connection_limit_reached", True, True),
        ("error", "websocket_connection_limit_reached", True, True),
        ("error", "websocket_connection_limit_reached", True, False),
    ],
)
async def test_failed_websocket_response_reports_usage_before_error(
    event_type: str, code: str, retryable: bool, wrapped: bool
) -> None:
    event = _failed(code)
    event["type"] = event_type
    event["response"]["output"] = [
        {"type": "message", "role": "assistant", "status": "completed", "content": "Partial"}
    ]
    event["response"]["usage"] = {"input_tokens": 1000, "output_tokens": 250}
    if not wrapped:
        event = {"type": event_type, **event["response"]}
    connector = FakeCodexWebSocketConnector([FakeCodexWebSocket([[event]])])
    adapter = codex_adapter(responses_websocket_connect=connector)
    deltas = []
    with pytest.raises(ProviderError) as caught:
        async for delta in adapter.stream(
            SAMPLE_MESSAGES, model_id=MODEL_ID, conversation_id=CONVERSATION_ID
        ):
            deltas.append(delta)
    assert caught.value.retryable is retryable
    assert len(connector.calls) == 1
    assert deltas == [
        {"type": "content_delta", "text": "Partial", "streamed": False},
        {"type": "usage", "input_tokens": 1000, "output_tokens": 250},
    ]
    await adapter.aclose()


@pytest.mark.parametrize(
    ("event", "sentinel", "expected_type", "retryable"),
    [
        pytest.param(
            _failed("test_unknown_code"),
            "test_unknown_code",
            ProviderError,
            True,
            id="unknown-code-retries",
        ),
        pytest.param(
            _failed("insufficient_quota"),
            "insufficient_quota",
            ProviderError,
            False,
            id="known-fatal-code-stops",
        ),
        pytest.param(
            _error_frame(500, type="test_unknown_type"),
            "test_unknown_type",
            ProviderError,
            True,
            id="server-status-retries",
        ),
        pytest.param(
            _error_frame(400, type="invalid_request_error", code="test_rejected_value"),
            "test_rejected_value",
            ProviderError,
            False,
            id="client-status-stops",
        ),
        pytest.param(
            _error_frame(401, type="test_auth_type"),
            "test_auth_type",
            ProviderAuthError,
            False,
            id="auth-status",
        ),
        pytest.param(
            _error_frame(429, type="insufficient_quota"),
            "insufficient_quota",
            ProviderError,
            False,
            id="exhausted-quota-at-a-wait-status-stops",
        ),
    ],
)
@pytest.mark.asyncio
async def test_codex_error_events_follow_codex_retry_classification(
    event: dict[str, Any],
    sentinel: str,
    expected_type: type[ProviderError],
    retryable: bool,
) -> None:
    """Unknown codes retry; known fatal codes and rejected requests stop; facts stay visible."""

    connector = FakeCodexWebSocketConnector([FakeCodexWebSocket([[event]])])
    adapter = codex_adapter(responses_websocket_connect=connector)

    with pytest.raises(ProviderError) as caught:
        await _send(adapter)

    assert type(caught.value) is expected_type
    assert caught.value.retryable is retryable
    message = str(caught.value)
    assert sentinel in message
    assert "test-instructions-sentinel" not in message
    assert "test-header-sentinel" not in message
    await adapter.aclose()


# 2100-01-01T00:00:00Z: far beyond any retry wait.
_DISTANT_RESET = 4_102_444_800


@pytest.mark.parametrize(
    ("event", "expected_type", "retry_after", "wording"),
    [
        pytest.param(
            _error_frame(
                429, type="usage_limit_reached", plan_type="pro", resets_at=_DISTANT_RESET
            ),
            ProviderUsageLimitError,
            None,
            "Subscription usage limit reached; it resets at 2100-01-01 01:00 CET: {",
            id="distant-usage-limit-reset-stops",
        ),
        pytest.param(
            _error_frame(429, type="usage_limit_reached", resets_in_seconds=30),
            ProviderRateLimitError,
            30.0,
            ", in 30 seconds: {",
            id="usage-limit-reset-within-the-retry-cap-waits-exactly",
        ),
        pytest.param(
            {**_error_frame(429, type="test_rate_limit_type"), "headers": {"Retry-After": 7}},
            ProviderRateLimitError,
            7.0,
            "Test failure.: {",
            id="frame-headers-report-the-wait",
        ),
        pytest.param(
            _error_frame(503, type="test_unknown_type", headers={"retry-after-ms": "1500"}),
            ProviderError,
            1.5,
            "Test failure.: {",
            id="error-headers-report-the-wait",
        ),
    ],
)
@pytest.mark.asyncio
async def test_codex_error_frames_wait_as_long_as_the_provider_reports(
    event: dict[str, Any],
    expected_type: type[ProviderError],
    retry_after: float | None,
    wording: str,
) -> None:
    """A usage limit stops unless its reset fits the retry cap; headers report waits like HTTP.

    The reset is named in the Adapter's display timezone; headers stay out of
    the message.
    """

    connector = FakeCodexWebSocketConnector([FakeCodexWebSocket([[event]])])
    adapter = codex_adapter(responses_websocket_connect=connector)
    adapter.display_timezone = ZoneInfo("Europe/Berlin")

    with pytest.raises(ProviderError) as caught:
        await _send(adapter)

    assert type(caught.value) is expected_type
    assert caught.value.retryable is (expected_type is not ProviderUsageLimitError)
    assert caught.value.retry_after == retry_after
    message = str(caught.value)
    assert wording in message
    assert '"headers"' not in message
    await adapter.aclose()


@pytest.mark.parametrize("with_usage", [False, True])
@pytest.mark.asyncio
async def test_a_rejection_event_before_the_first_delta_is_learned_on_a_fresh_socket(
    with_usage: bool,
) -> None:
    """An in-band rejection teaches the wire like an HTTP one (test_wire_learning.py).

    The failed exchange drops its socket and continuation, so the retry in the
    learned shape opens a fresh socket with the full context.
    """

    error = {
        "type": "invalid_request_error",
        "code": "invalid_request_error",
        "param": "reasoning.effort",
        "message": "Invalid value for 'reasoning.effort': 'max'",
    }
    event = (
        {
            "type": "response.failed",
            "response": {
                "status": "failed",
                "error": error,
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        }
        if with_usage
        else _error_frame(400, **error)
    )
    rejected = FakeCodexWebSocket([[event]])
    replacement = FakeCodexWebSocket([_final_turn("resp_1"), _final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([rejected, replacement])
    adapter = codex_adapter(
        responses_websocket_connect=connector, model_lookup=bundled_model_lookup()
    )

    for iteration in range(2):
        reported: dict[str, Any] = {}
        result = await stream_model_response(
            adapter,
            SAMPLE_MESSAGES,
            model_id="gpt-6-sol",
            conversation_id=CONVERSATION_ID,
            thinking_effort="max",
            on_usage=reported.update,
        )
        assert result["terminal_outcome"] == "stop"
        expected: dict[str, Any] = (
            {
                "input_tokens": 12,
                "output_tokens": 3,
                "last_request_usage": {"input_tokens": 2, "output_tokens": 3},
            }
            if with_usage and iteration == 0
            else {"input_tokens": 2, "output_tokens": 3}
        )
        if not with_usage and iteration == 0:
            expected["last_request_usage"] = {"input_tokens": 2, "output_tokens": 3}
        assert result["usage"] == expected
        assert reported == expected

    assert rejected.closed is True
    assert len(connector.calls) == 2
    payloads = [*rejected.sent_payloads, *replacement.sent_payloads]
    assert [payload["reasoning"]["effort"] for payload in payloads] == ["max", "xhigh", "xhigh"]
    assert "previous_response_id" not in replacement.sent_payloads[0]
    assert replacement.sent_payloads[0]["input"] == rejected.sent_payloads[0]["input"]
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("last_reports", [False, True])
async def test_failed_learning_attempts_keep_the_combined_usage_on_error(
    last_reports: bool,
) -> None:
    rejection = {
        "type": "response.failed",
        "response": {
            "status": "failed",
            "error": {
                "code": "invalid_request_error",
                "message": "Invalid value for 'reasoning.effort': 'max'",
            },
            "usage": {"input_tokens": 10, "output_tokens": 0},
        },
    }
    failure = _failed("insufficient_quota")
    if last_reports:
        failure["response"]["usage"] = {"input_tokens": 20, "output_tokens": 2}
    connector = FakeCodexWebSocketConnector(
        [FakeCodexWebSocket([[rejection]]), FakeCodexWebSocket([[failure]])]
    )
    adapter = codex_adapter(
        responses_websocket_connect=connector, model_lookup=bundled_model_lookup()
    )
    reported: dict[str, Any] = {}
    with pytest.raises(ProviderError):
        await stream_model_response(
            adapter,
            SAMPLE_MESSAGES,
            model_id="gpt-6-sol",
            conversation_id=CONVERSATION_ID,
            thinking_effort="max",
            on_usage=reported.update,
        )
    assert reported == (
        {
            "input_tokens": 30,
            "output_tokens": 2,
            "last_request_usage": {"input_tokens": 20, "output_tokens": 2},
        }
        if last_reports
        else {"input_tokens": 10, "output_tokens": 0, "last_request_usage": {}}
    )
    await adapter.aclose()


# ---------------------------------------------------------------------------
# Transport failure, reconnect and SSE fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("frame", ['{"test_frame":', '["test_frame"]'])
@pytest.mark.asyncio
async def test_malformed_websocket_events_do_not_back_off_the_connection(
    frame: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def receive() -> str:
        return frame

    clock = WebSocketClock()
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    broken = FakeCodexWebSocket([[]])
    monkeypatch.setattr(broken, "recv", receive)
    healthy = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([broken, healthy])
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=pool)
    try:
        with respx.mock:
            with pytest.raises(ProviderError) as caught:
                await _send(adapter)
            assert not caught.value.retryable
            assert "test_frame" not in str(caught.value)
            assert broken.closed and len(connector.calls) == 1
            assert (await _send(adapter))["content"] == "Done"
            assert clock.waits == []
    finally:
        await adapter.aclose()
        await pool.aclose()


@pytest.mark.parametrize("failure_point", ["send", "connect"])
@pytest.mark.asyncio
async def test_a_codex_websocket_failure_before_events_reconnects_then_continues(
    failure_point: str,
) -> None:
    """A fresh socket receives the full request and serves the next continuation."""

    clock = WebSocketClock()
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    replacement = FakeCodexWebSocket([_final_turn("resp_2"), _final_turn("resp_3")])
    if failure_point == "send":
        first = FakeCodexWebSocket([_tool_call_turn("resp_1"), [OSError("socket dropped")]])
        connections: list[FakeCodexWebSocket | BaseException] = [first, replacement]
    else:
        first = FakeCodexWebSocket([_tool_call_turn("resp_1")])
        connections = [first, OSError("refused"), OSError("still down"), replacement]
    connector = FakeCodexWebSocketConnector(connections)
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=pool)

    turn = await _send(adapter, tools=CODEX_TOOLS)
    messages = _messages_with_tool_result(turn)
    if failure_point == "connect":
        # The backend closed the idle socket; the first two handshakes fail.
        await first.close()
    second = await _send(adapter, messages, tools=CODEX_TOOLS)
    with respx.mock:  # never SSE
        await _send(
            adapter, [*messages, second, {"role": "user", "content": "Again"}], tools=CODEX_TOOLS
        )

    assert first.closed is True
    assert clock.waits == ([1.0] if failure_point == "send" else [1.0, 3.0])
    retried, continued = replacement.sent_payloads
    assert "previous_response_id" not in retried
    assert _input_kinds(retried) == _FULL_CONTEXT_INPUT_KINDS
    assert continued["previous_response_id"] == "resp_2"
    assert _input_kinds(continued) == ["user"]
    await adapter.aclose()
    await pool.aclose()


@pytest.mark.asyncio
async def test_codex_websocket_failure_after_event_propagates_and_next_attempt_reconnects() -> None:
    """An in-flight exchange is never replayed internally; Chat's next attempt opens a
    fresh socket with the full context."""

    websocket = FakeCodexWebSocket(
        [
            [
                {"type": "response.created", "response": {"id": "resp_started"}},
                websocket_ping_timeout(),
            ]
        ]
    )
    replacement = FakeCodexWebSocket([_final_turn("resp_1")])
    healthy = FakeCodexWebSocket([_tool_call_turn("other_1"), _final_turn("other_2")])
    connector = FakeCodexWebSocketConnector([healthy, websocket, replacement])
    clock = WebSocketClock()
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=pool)

    with respx.mock:  # never SSE
        turn = await _send(adapter, conversation_id="other", tools=CODEX_TOOLS)
        with pytest.raises(NetworkError):
            await _send(adapter)
        assert websocket.closed is True
        # A healthy Session keeps its socket without affecting the reconnect deadline.
        await _send(
            adapter, _messages_with_tool_result(turn), conversation_id="other", tools=CODEX_TOOLS
        )
        assert healthy.sent_payloads[1]["previous_response_id"] == "other_1"
        assert clock.waits == []
        clock.now += 0.75  # Chat already waited before retrying.
        assert (await _send(adapter))["content"] == "Done"

    assert clock.waits == [0.25]
    assert len(connector.calls) == 3
    assert replacement.sent_payloads[0]["input"] == websocket.sent_payloads[0]["input"]
    await adapter.aclose()
    await pool.aclose()


def _handshake_refused(status_code: int) -> InvalidStatus:
    return InvalidStatus(Response(status_code, "Refused", Headers()))


@pytest.mark.parametrize(
    ("failures", "sse_window"),
    [
        pytest.param([OSError("refused") for _ in range(3)], True, id="repeated-failures"),
        pytest.param([_handshake_refused(426)], True, id="upgrade-required"),
        pytest.param([_handshake_refused(401)], False, id="credentials-refused"),
        pytest.param(
            [FakeCodexWebSocket([[websocket_ping_timeout()]])],
            False,
            id="local-ping-timeout",
        ),
    ],
)
@pytest.mark.asyncio
async def test_failed_codex_websockets_fall_back_to_sse_for_a_bounded_time(
    failures: list[BaseException | FakeCodexWebSocket], sse_window: bool
) -> None:
    """Exhausted reconnects or HTTP 426 send the Connection's requests over SSE
    for a while. A refused credential or a local ping timeout sends only
    this request over SSE."""

    clock = WebSocketClock()
    websocket = FakeCodexWebSocket([_final_turn("resp_ws")])
    connector = FakeCodexWebSocketConnector([*failures, websocket])
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=pool)

    _start_chat(adapter)
    with respx.mock:
        response = codex_sse_response(
            {"id": "resp_sse", "status": "completed", "output": [dict(_FINAL_MESSAGE_ITEM)]}
        )
        header = "x-codex-turn-state"
        response.headers[header] = "from-sse"
        sse = respx.post(OPENAI_SUBSCRIPTION_URL).mock(return_value=response)
        assert (await _send(adapter))["content"] == "Done"
        assert header not in sse.calls.last.request.headers
        assert (sse.call_count, len(connector.calls)) == (1, len(failures))
        if sse_window:
            await _send(adapter)
            assert (sse.call_count, len(connector.calls)) == (2, len(failures))
            assert sse.calls.last.request.headers[header] == "from-sse"
            assert "client_metadata" not in json.loads(sse.calls.last.request.content)
            clock.now += RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS
        assert (await _send(adapter))["content"] == "Done"

    assert clock.waits == ([1.0, 3.0] if len(failures) == 3 else [])
    assert len(connector.calls) == len(failures) + 1
    assert connector.calls[-1][1]["additional_headers"][header] == "from-sse"
    assert websocket.sent_payloads[0]["client_metadata"] == {header: "from-sse"}
    assert len(websocket.sent_payloads) == 1
    await adapter.aclose()
    await pool.aclose()


@pytest.mark.asyncio
async def test_a_retired_handshake_rejection_cannot_put_a_connection_back_into_sse() -> None:
    transports = ResponsesTransports()
    connection = ("openai", "subscription")
    dispatched, release = asyncio.Event(), asyncio.Event()
    active = FakeCodexWebSocket([_final_turn("resp_ws")])

    async def connect(_url: str, **_kwargs: Any) -> Any:
        if dispatched.is_set():
            return active
        dispatched.set()
        await release.wait()
        raise _handshake_refused(426)

    adapter = codex_adapter(
        responses_websocket_connect=connect,
        responses_transports=transports,
        responses_connection=connection,
    )
    with respx.mock:
        sse = respx.post(OPENAI_SUBSCRIPTION_URL).mock(
            return_value=codex_sse_response(
                {"id": "resp_sse", "status": "completed", "output": [dict(_FINAL_MESSAGE_ITEM)]}
            )
        )
        retired = asyncio.create_task(_stream(adapter, SAMPLE_MESSAGES))
        try:
            await dispatched.wait()
            await transports.close_connection(*connection)
            release.set()
            await retired
            await _stream(adapter, SAMPLE_MESSAGES)
            assert sse.call_count == 1
            assert len(active.sent_payloads) == 1
        finally:
            release.set()
            await asyncio.gather(retired, return_exceptions=True)
            await adapter.aclose()
            await transports.aclose()


@pytest.mark.asyncio
async def test_a_message_refused_as_too_big_sends_only_requests_that_large_over_sse() -> None:
    """Close code 1009 refuses the message, not the Connection: that request goes over
    SSE without a fresh-socket retry, later requests as large skip the WebSocket, and
    smaller ones keep it."""

    too_big = Close(CloseCode.MESSAGE_TOO_BIG, "message too big")
    refusing = FakeCodexWebSocket(
        [[ConnectionClosedError(too_big, too_big, True)]], deflate_params=[]
    )
    websocket = FakeCodexWebSocket(
        [_final_turn("resp_small"), _final_turn("resp_small_again"), _final_turn("resp_delta")],
        deflate_params=[],
    )
    connector = FakeCodexWebSocketConnector([refusing, websocket])
    adapter = codex_adapter(responses_websocket_connect=connector)
    large = _screenshot_history(screenshot="aW1hZ2U=" * 1000)

    with respx.mock:
        sse = respx.post(OPENAI_SUBSCRIPTION_URL).mock(
            return_value=codex_sse_response(
                {"id": "resp_sse", "status": "completed", "output": [dict(_FINAL_MESSAGE_ITEM)]}
            )
        )
        assert (await _send(adapter, large))["content"] == "Done"
        # A different Session with the same large frame has no checkpoint.
        # Skip the handshake entirely, even exactly at the learned limit.
        uploads: list[tuple[int, ...]] = []
        check = adapter.image_upload_check(MODEL_ID, 1, lambda _, sizes: uploads.append(sizes))
        with request_body_recovery(MODEL_ID, None, upload=check):
            assert (await _send(adapter, large, conversation_id="other"))["content"] == "Done"
        assert uploads == [(8000,)]  # Full HTTP fallback
        assert len(connector.calls) == 1
        prefix = _screenshot_history(screenshot="aW1hZ2U=" * 700)
        assert (await _send(adapter, prefix))["content"] == "Done"
        assert (await _send(adapter, large))["content"] == "Done"
        with request_body_recovery(MODEL_ID, None, upload=check):
            turn = await _send(adapter, prefix)
            assert turn["content"] == "Done"
            assert uploads == [(8000,), (5600,)]  # Full WebSocket frame
            # The full replay exceeds the same limit, but the new suffix fits.
            continued = [*prefix, turn, {"role": "user", "content": "More " * 600}]
            assert (await _send(adapter, continued))["content"] == "Done"
            assert uploads == [(8000,), (5600,)]
        assert sse.call_count == 3

    assert len(refusing.sent_payloads) == 1
    assert len(connector.calls) == 2
    small, small_again, delta = websocket.sent_payloads
    assert small["input"][-1]["content"][-1]["image_url"].endswith("aW1hZ2U=")
    assert small_again == small
    assert delta["previous_response_id"] == "resp_small_again"
    await adapter.aclose()


# ---------------------------------------------------------------------------
# Session-scoped sockets
# ---------------------------------------------------------------------------


async def _settle(websocket: FakeCodexWebSocket) -> None:
    """Let background socket closes run, a bounded number of loop turns."""
    for _ in range(10):
        if websocket.closed:
            return
        await asyncio.sleep(0)


def _screenshot_history(text: str = "Hello", screenshot: str = "aW1hZ2U=") -> list[dict[str, Any]]:
    return [
        SAMPLE_MESSAGES[0],
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "media", "media_type": "image/png", "base64": screenshot},
            ],
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_changed_route", [False, True], ids=["abandoned", "routing-changed"])
async def test_unused_subscription_preconnect_closes_without_sending(
    use_changed_route: bool,
) -> None:
    shared = ResponsesTransports()
    unused = FakeCodexWebSocket([])
    wanted = FakeCodexWebSocket([_final_turn("resp_1")])
    connector = FakeCodexWebSocketConnector([unused, wanted])
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=shared)
    _start_chat(adapter, affinity_id="old-affinity")
    await asyncio.sleep(0)
    if use_changed_route:
        await _stream(adapter, SAMPLE_MESSAGES, prompt_cache_affinity_id="new-affinity")
    await adapter.aclose()
    assert not unused.sent_payloads and unused.closed
    assert len(connector.calls) == (2 if use_changed_route else 1)
    await shared.aclose()


@pytest.mark.asyncio
async def test_preconnect_rechecks_the_session_after_authentication() -> None:
    shared = ResponsesTransports()
    warm = FakeCodexWebSocket([_tool_call_turn("chat"), _final_turn("continued")])
    connector = FakeCodexWebSocketConnector([warm])
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def authenticate() -> str:
        waiting.set()
        await release.wait()
        return jwt_with_account()

    chat = codex_adapter(responses_transports=shared, responses_websocket_connect=connector)
    other = codex_adapter(
        authenticate, responses_transports=shared, responses_websocket_connect=connector
    )
    try:
        _start_chat(other)
        await waiting.wait()
        turn = await _send(chat, tools=CODEX_TOOLS)
        release.set()
        await _send(other, _messages_with_tool_result(turn), tools=CODEX_TOOLS)
        assert len(connector.calls) == 1
        assert warm.sent_payloads[1]["previous_response_id"] == "chat"
    finally:
        release.set()
        await chat.aclose()
        await other.aclose()
        await shared.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["close-run", "close-connection", "close-session", "abort", "change-route"]
)
async def test_pending_subscription_handshake_can_be_invalidated(action: str) -> None:
    connecting = asyncio.Event()
    cancelled = asyncio.Event()
    release_old = asyncio.Event()
    unused = FakeCodexWebSocket([])
    wanted = FakeCodexWebSocket([_final_turn("resp_1")])

    async def connect(_url: str, **_kwargs: Any) -> Any:
        if connecting.is_set():
            return wanted
        connecting.set()
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            cancelled.set()
            await release_old.wait()
            return unused  # The network completed as the old handshake was cancelled.

    shared = ResponsesTransports()
    adapter = codex_adapter(responses_websocket_connect=connect, responses_transports=shared)
    _start_chat(adapter)
    await connecting.wait()
    if action == "change-route":
        # The replacement must finish without waiting for the old network operation.
        await _stream(adapter, SAMPLE_MESSAGES, prompt_cache_affinity_id="changed")
        assert len(wanted.sent_payloads) == 1
    elif action == "abort":
        shared.abort()
    else:
        closing = asyncio.create_task(
            {
                "close-run": adapter.aclose,
                "close-connection": lambda: shared.close_connection("openai"),
                "close-session": lambda: shared.close_conversations([CONVERSATION_ID]),
            }[action]()
        )
    await cancelled.wait()
    release_old.set()
    if action in {"close-run", "close-connection", "close-session"}:
        await closing
    await adapter.aclose()
    await shared.aclose()
    assert unused.closed and not unused.sent_payloads


@pytest.mark.asyncio
@pytest.mark.parametrize("close_session", [False, True], ids=["connection", "session"])
async def test_invalidating_a_dispatched_handshake_retires_its_socket(close_session: bool) -> None:
    connecting = asyncio.Event()
    release = asyncio.Event()
    socket = FakeCodexWebSocket([_final_turn("resp_1")])

    async def connect(_url: str, **_kwargs: Any) -> Any:
        connecting.set()
        await release.wait()
        return socket

    shared = ResponsesTransports()
    adapter = codex_adapter(
        responses_websocket_connect=connect,
        responses_transports=shared,
        responses_connection=("openai", "subscription"),
    )
    streaming = asyncio.create_task(_stream(adapter, SAMPLE_MESSAGES))
    try:
        await connecting.wait()
        if close_session:
            await shared.close_conversations([CONVERSATION_ID])
        else:
            await shared.close_connection("openai", "subscription")
        release.set()
        await streaming
        assert len(socket.sent_payloads) == 1
        assert socket.closed
    finally:
        release.set()
        await asyncio.gather(streaming, return_exceptions=True)
        await adapter.aclose()
        await shared.aclose()


@pytest.mark.asyncio
async def test_abandoning_a_refused_preconnect_preserves_run_cleanup() -> None:
    connector = FakeCodexWebSocketConnector([OSError("refused")])
    adapter = codex_adapter(responses_websocket_connect=connector)
    _start_chat(adapter)
    await asyncio.sleep(0)
    assert len(connector.calls) == 1
    await adapter.aclose()
    assert adapter._client.is_closed


@pytest.mark.parametrize("connection", ["codex", "platform"])
@pytest.mark.asyncio
async def test_a_later_run_continues_the_session_socket_with_only_new_input(
    connection: str,
) -> None:
    """The Runtime's transports keep a Session's socket and continuation across Runs;
    the next Run's own rendering of the same history, screenshots included, matches.
    The Platform's API key opens its documented WebSocket mode with the same
    continuation, authenticated like its HTTP requests."""

    transports = ResponsesTransports()
    websocket = FakeCodexWebSocket([_tool_call_turn("resp_1"), _final_turn("resp_2")])
    other = FakeCodexWebSocket([_final_turn("resp_other")])
    connector = FakeCodexWebSocketConnector([websocket, other])
    header = "x-codex-turn-state"
    websocket.response.headers = Headers([(header, "from-upgrade"), (header, "later")])
    make_adapter = codex_adapter if connection == "codex" else platform_adapter
    first_run = make_adapter(responses_websocket_connect=connector, responses_transports=transports)
    context = first_run.request_context_kwargs(
        project_id="repo", agent_id="orchestrator", session_id="sess-42"
    )
    _start_chat(first_run, project_id="repo")
    await asyncio.sleep(0)
    assert len(connector.calls) == (1 if connection == "codex" else 0)
    assert not websocket.sent_payloads
    turn = await _stream(
        first_run, _screenshot_history(), tools=CODEX_TOOLS, max_tokens=1200, **context
    )
    await first_run.aclose()
    assert websocket.closed is False

    next_run = make_adapter(responses_websocket_connect=connector, responses_transports=transports)
    # Same Agent and Session names, different addressing Project. Even when
    # their routing and settings agree, each needs its own continuation.
    await _stream(
        next_run,
        _screenshot_history(),
        tools=CODEX_TOOLS,
        max_tokens=1200,
        **next_run.request_context_kwargs(
            project_id="other", agent_id="orchestrator", session_id="sess-42"
        ),
    )
    _start_chat(next_run, project_id="repo")
    await _stream(
        next_run,
        _messages_with_tool_result(turn, _screenshot_history()),
        tools=CODEX_TOOLS,
        max_tokens=900,
        **context,
    )
    await next_run.aclose()

    assert len(connector.calls) == 2
    assert websocket.sent_payloads[1]["previous_response_id"] == "resp_1"
    assert websocket.sent_payloads[1]["input"] == [_TOOL_OUTPUT]
    url, connect_kwargs = connector.calls[0]
    assert connect_kwargs["ping_timeout"] == STREAM_CHUNK_TIMEOUT_SECONDS
    headers = connect_kwargs["additional_headers"]
    assert header not in headers
    assert "client_metadata" not in websocket.sent_payloads[1]
    if connection == "platform":
        assert "client_metadata" not in websocket.sent_payloads[0]
        assert [request["max_output_tokens"] for request in websocket.sent_payloads] == [1200, 900]
        assert url == "wss://api.openai.com/v1/responses"
        assert headers == {"Authorization": f"Bearer {API_KEY}"}
    else:
        assert connector.headers("session-id") == [CONVERSATION_ID, CONVERSATION_ID]
        assert websocket.sent_payloads[0]["client_metadata"] == {header: "from-upgrade"}
        assert url == "wss://chatgpt.com/backend-api/codex/responses"
        assert headers["chatgpt-account-id"] == ACCOUNT_ID
    await transports.aclose()
    assert websocket.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["screenshot", "output"])
async def test_overlapping_requests_continue_the_socket_with_the_matching_screenshot_history(
    changed: str,
) -> None:
    """The socket returned last has the same settings but a different input or output."""
    other = FakeCodexWebSocket(
        [_tool_call_turn("resp_other") if changed == "screenshot" else _final_turn("resp_other")]
    )
    matching = FakeCodexWebSocket([_tool_call_turn("resp_chat"), _final_turn("resp_next")])
    connector = FakeCodexWebSocketConnector([other, matching])
    adapter = codex_adapter(responses_websocket_connect=connector)
    history = _screenshot_history()
    stream = adapter.stream(
        _screenshot_history(screenshot="b3RoZXI=") if changed == "screenshot" else history,
        model_id=MODEL_ID,
        conversation_id=CONVERSATION_ID,
        tools=CODEX_TOOLS,
    )
    try:
        await anext(stream)
        turn = await _send(adapter, history, tools=CODEX_TOOLS)
        async for _ in stream:
            pass
        await _send(adapter, _messages_with_tool_result(turn, history), tools=CODEX_TOOLS)
        assert len(other.sent_payloads) == 1
        assert matching.sent_payloads[1]["previous_response_id"] == "resp_chat"
        assert matching.sent_payloads[1]["input"] == [_TOOL_OUTPUT]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connection", "chat_affinity"),
    [
        ("codex", None),
        ("codex", "shared-lineage"),
        ("platform", None),
    ],
)
async def test_utility_requests_preserve_the_chat_socket(
    connection: str,
    chat_affinity: str | None,
) -> None:
    """Even a matching prompt and two longer histories leave the Tool Result on Chat."""
    chat = FakeCodexWebSocket([_tool_call_turn("resp_chat"), _final_turn("resp_next")])
    auxiliary = FakeCodexWebSocket([_final_turn("resp_aux")])
    title = FakeCodexWebSocket([_final_turn("resp_title")])
    connector = FakeCodexWebSocketConnector([chat, auxiliary, title])
    transports = ResponsesTransports()
    make_adapter = codex_adapter if connection == "codex" else platform_adapter
    adapter = make_adapter(responses_websocket_connect=connector, responses_transports=transports)
    options = {"model_id": "gpt-6.2-sol", "tools": CODEX_TOOLS}
    extra = [{"role": "assistant", "content": "Okay."}, {"role": "user", "content": "Continue."}]
    try:
        chat_context = adapter.request_context_kwargs(
            agent_id="orchestrator", session_id="sess-42", prompt_cache_affinity_id=chat_affinity
        )
        auxiliary_context = adapter.request_context_kwargs(
            agent_id="orchestrator", session_id="sess-42", request_kind="utility"
        )
        turn = await _stream(adapter, SAMPLE_MESSAGES, **options, **chat_context)
        await _stream(adapter, [*SAMPLE_MESSAGES, *extra], **options, **auxiliary_context)
        request = _send if connection == "codex" else _stream
        await request(
            adapter,
            [
                {"role": "system", "content": "Return a title."},
                *SAMPLE_MESSAGES[1:],
                *extra,
                *extra,
            ],
            **options,
            **auxiliary_context,
        )
        await _stream(adapter, _messages_with_tool_result(turn), **options, **chat_context)
        if connection == "codex":
            assert connector.headers("session-id") == [
                chat_affinity or CONVERSATION_ID,
                CONVERSATION_ID,
                CONVERSATION_ID,
            ]
        assert auxiliary.sent_payloads[0].keys() == chat.sent_payloads[0].keys()
        assert "previous_response_id" not in auxiliary.sent_payloads[0]
        assert "previous_response_id" not in title.sent_payloads[0]
        assert chat.sent_payloads[1]["previous_response_id"] == "resp_chat"
        assert chat.sent_payloads[1]["input"] == [_TOOL_OUTPUT]
        await _settle(auxiliary)
        assert auxiliary.closed
        assert not chat.closed and not title.closed
        await transports.close_conversations([CONVERSATION_ID])
        assert chat.closed and title.closed
    finally:
        await adapter.aclose()
        await transports.aclose()


_CHANGED_TOOLS = [{**CODEX_TOOLS[0], "description": "Look up other data"}]


@pytest.mark.asyncio
async def test_two_longer_histories_do_not_displace_every_new_short_continuation() -> None:
    longest = FakeCodexWebSocket([_tool_call_turn("long"), _final_turn("long_next")])
    middle = FakeCodexWebSocket([_tool_call_turn("medium")])
    fresh = FakeCodexWebSocket([_tool_call_turn("fresh"), _final_turn("fresh_next")])
    utility = FakeCodexWebSocket([_final_turn("aux")])
    connector = FakeCodexWebSocketConnector([longest, middle, fresh, utility])
    transports = ResponsesTransports()
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=transports)
    extra = [{"role": "assistant", "content": "Okay."}, {"role": "user", "content": "Continue."}]
    history = [*SAMPLE_MESSAGES, *extra, *extra]
    try:
        old = await _send(adapter, history, tools=CODEX_TOOLS)
        await _send(adapter, [*SAMPLE_MESSAGES, *extra], tools=_CHANGED_TOOLS)
        turn = await _send(adapter)
        context = adapter.request_context_kwargs(
            agent_id="orchestrator", session_id="sess-42", request_kind="utility"
        )
        await _send(adapter, [*history, *extra], **context)
        await _send(adapter, _messages_with_tool_result(turn))
        await _send(adapter, _messages_with_tool_result(old, history), tools=CODEX_TOOLS)
        await _settle(utility)
        assert utility.closed
        assert fresh.sent_payloads[1]["previous_response_id"] == "fresh"
        assert longest.sent_payloads[1]["previous_response_id"] == "long"
        await _settle(middle)
        assert middle.closed
    finally:
        await adapter.aclose()
        await transports.aclose()


@pytest.mark.parametrize(
    ("next_run", "request_change", "history", "old_socket_closes"),
    [
        pytest.param({}, {"tools": _CHANGED_TOOLS}, {}, False, id="tools-changed"),
        pytest.param({}, {"service_tier": "priority"}, {}, True, id="fast-mode-changed"),
        pytest.param({}, {"model_id": "gpt-5.6-sol"}, {}, False, id="model-changed"),
        pytest.param(
            {"token_getter": jwt_with_account() + "x"}, {}, {}, True, id="credentials-changed"
        ),
        pytest.param(
            {"token_getter": jwt_with_account() + "x", "responses_account": "other"},
            {},
            {},
            False,
            id="account-changed",
        ),
        pytest.param(
            {"responses_connection": ("openai", "other")}, {}, {}, False, id="connection-changed"
        ),
        pytest.param({}, {}, {"text": "Hello there"}, False, id="earlier-item-changed"),
        pytest.param({}, {}, {"screenshot": "b3RoZXI="}, False, id="nested-part-changed"),
    ],
)
@pytest.mark.asyncio
async def test_a_changed_request_never_continues_an_earlier_runs_response(
    next_run: dict[str, Any],
    request_change: dict[str, Any],
    history: dict[str, str],
    old_socket_closes: bool,
) -> None:
    """Another Model, Connection, credential or request field starts on a new socket
    with the full context, and so does a changed earlier item, down to a part inside
    it, on the Session's socket. A socket opened with replaced credentials closes;
    others stay for the requests they still match."""

    transports = ResponsesTransports()
    first = FakeCodexWebSocket([_tool_call_turn("resp_1"), _final_turn("resp_2")])
    second = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([first, second])
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=transports)
    turn = await _send(adapter, _screenshot_history(), tools=CODEX_TOOLS)
    await adapter.aclose()

    adapter = codex_adapter(
        responses_websocket_connect=connector, responses_transports=transports, **next_run
    )
    await _send(
        adapter,
        _messages_with_tool_result(turn, _screenshot_history(**history)),
        **{"tools": CODEX_TOOLS, **request_change},
    )
    await adapter.aclose()
    await _settle(first)

    [payload] = [*first.sent_payloads[1:], *second.sent_payloads]
    assert len(connector.calls) == (1 if history else 2)
    assert "previous_response_id" not in payload
    assert _input_kinds(payload) == _FULL_CONTEXT_INPUT_KINDS
    assert first.closed is old_socket_closes
    if request_change.get("service_tier") == "priority":
        assert payload["service_tier"] == "priority"
        assert [
            kwargs["additional_headers"].get("x-codex-routing-hint")
            for _url, kwargs in connector.calls
        ] == [None, f"model={MODEL_ID};tier=priority"]
    await transports.aclose()


@pytest.mark.parametrize("staleness", ["idle-expired", "too-old", "closed-by-server"])
@pytest.mark.asyncio
async def test_a_stale_session_socket_is_replaced_by_a_fresh_one(staleness: str) -> None:
    """A socket idle too long, near the backend's connection age limit or closed by
    the backend is never reused; the next request goes in full on a new socket."""

    clock = WebSocketClock()
    transports = ResponsesTransports(
        idle_seconds=2 * RESPONSES_SOCKET_MAX_AGE_SECONDS
        if staleness == "too-old"
        else RESPONSES_SOCKET_IDLE_SECONDS,
        clock=clock,
    )
    first = FakeCodexWebSocket([_tool_call_turn("resp_1")])
    second = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([first, second])
    adapter = codex_adapter(responses_websocket_connect=connector, responses_transports=transports)
    turn = await _send(adapter, tools=CODEX_TOOLS)
    if staleness == "idle-expired":
        clock.now += RESPONSES_SOCKET_IDLE_SECONDS
    elif staleness == "too-old":
        clock.now += RESPONSES_SOCKET_MAX_AGE_SECONDS
    else:
        first.state = State.CLOSED

    _start_chat(adapter)
    await asyncio.sleep(0)
    assert len(connector.calls) == 2 and not second.sent_payloads
    await _send(adapter, _messages_with_tool_result(turn), tools=CODEX_TOOLS)
    await _settle(first)

    assert first.closed is True
    [payload] = second.sent_payloads
    assert "previous_response_id" not in payload
    assert _input_kinds(payload) == _FULL_CONTEXT_INPUT_KINDS
    await adapter.aclose()


@pytest.mark.asyncio
async def test_an_idle_session_socket_closes_when_its_idle_time_runs_out() -> None:
    transports = ResponsesTransports(idle_seconds=0)
    websocket = FakeCodexWebSocket([_final_turn("resp_1")])
    adapter = codex_adapter(
        responses_websocket_connect=FakeCodexWebSocketConnector([websocket]),
        responses_transports=transports,
    )

    await _send(adapter)
    await _settle(websocket)

    assert websocket.closed is True
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.stress
async def test_parallel_sessions_keep_their_own_websocket_between_tool_calls() -> None:
    """A Parent and 50 Sub-Agents all pause for Tools before any sends a Result."""
    transports = ResponsesTransports()
    sockets = [
        FakeCodexWebSocket([_tool_call_turn(f"chat_{i}"), _final_turn(f"done_{i}")])
        for i in range(51)
    ]
    connectors = [FakeCodexWebSocketConnector([socket]) for socket in sockets]
    adapters = [
        codex_adapter(responses_transports=transports, responses_websocket_connect=connector)
        for connector in connectors
    ]
    history = _screenshot_history()
    try:
        contexts = []
        for i, adapter in enumerate(adapters):
            session = f"sess-{i}"
            conversation = responses_conversation_id("orchestrator", session)
            adapter.start_chat_transport(
                MODEL_ID,
                address=SessionAddress(None, "orchestrator", session),
                affinity_id=conversation,
                fast_mode=False,
            )
            contexts.append({"conversation_id": conversation, "tools": CODEX_TOOLS})
        await asyncio.sleep(0)
        assert all(len(connector.calls) == 1 for connector in connectors)
        assert all(not socket.sent_payloads for socket in sockets)
        turns = await asyncio.gather(
            *(
                _stream(adapter, history, **ctx)
                for adapter, ctx in zip(adapters, contexts, strict=True)
            )
        )
        await asyncio.gather(
            *(
                _stream(adapter, _messages_with_tool_result(turn, history), **ctx)
                for adapter, turn, ctx in zip(adapters, turns, contexts, strict=True)
            )
        )
        for i, socket in enumerate(sockets):
            first, continued = socket.sent_payloads
            assert "previous_response_id" not in first
            assert continued["previous_response_id"] == f"chat_{i}"
            assert continued["input"] == [_TOOL_OUTPUT]
    finally:
        await asyncio.gather(*(adapter.aclose() for adapter in adapters))
        await transports.aclose()
    assert all(socket.closed for socket in sockets)


@pytest.mark.parametrize("closing", ["session", "connection", "provider"])
@pytest.mark.asyncio
async def test_closing_a_session_or_connection_closes_its_kept_sockets(closing: str) -> None:
    """An archived Session or changed credentials end the sockets kept for them;
    a Connection close also gives it a fresh WebSocket attempt."""

    transports = ResponsesTransports()
    subscription, other = ("openai", "subscription"), ("openai", "other")
    kept = FakeCodexWebSocket([_final_turn("resp_1")])
    unrelated = FakeCodexWebSocket([_final_turn("resp_2")])
    connector = FakeCodexWebSocketConnector([kept, unrelated])
    for (
        connection,
        conversation_id,
    ) in (
        (subscription, responses_conversation_id("orchestrator", "sess-42")),
        (subscription if closing == "session" else other, "orchestrator:sess-7"),
    ):
        adapter = codex_adapter(
            responses_websocket_connect=connector,
            responses_transports=transports,
            responses_connection=connection,
        )
        await _send(adapter, conversation_id=conversation_id)
        await adapter.aclose()
    transports.mark_websocket_unavailable(subscription)

    if closing == "session":
        await transports.close_conversations([CONVERSATION_ID])
    else:
        await transports.close_connection(
            "openai", "subscription" if closing == "connection" else None
        )

    assert kept.closed is True
    assert unrelated.closed is (closing == "provider")
    assert transports.websocket_available(subscription) is (closing != "session")
    await transports.aclose()


@pytest.mark.asyncio
async def test_connection_close_does_not_wait_for_an_unrelated_session_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transports = ResponsesTransports()
    socket = FakeCodexWebSocket([_final_turn("resp_1")])
    closing, release = asyncio.Event(), asyncio.Event()
    close = socket.close

    async def delayed_close() -> None:
        closing.set()
        await release.wait()
        await close()

    monkeypatch.setattr(socket, "close", delayed_close)
    adapter = codex_adapter(
        responses_websocket_connect=FakeCodexWebSocketConnector([socket]),
        responses_transports=transports,
        responses_connection=("openai", "subscription"),
    )
    await _send(adapter)
    retiring = asyncio.create_task(transports.close_conversations([CONVERSATION_ID]))
    unrelated: asyncio.Task[None] | None = None
    try:
        await closing.wait()
        unrelated = asyncio.create_task(transports.close_connection("openai", "api-key"))
        await asyncio.sleep(0)
        assert unrelated.done()
        assert not retiring.done()
    finally:
        release.set()
        if unrelated is not None:
            await unrelated
        await retiring
        await adapter.aclose()
        await transports.aclose()
    assert socket.closed


# ---------------------------------------------------------------------------
# Message building and compression
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover", [True, False], ids=["takeover", "no-takeover"])
async def test_codex_websocket_messages_arrive_deflated_from_the_request_worker(
    takeover: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compressed Requests use the worker and the server's negotiated window and history."""
    thread_names: list[str] = []
    compress = websocket_module._PrecompressedDeflate.compress_message

    def record_thread(
        extension: websocket_module._PrecompressedDeflate, data: bytes
    ) -> websocket_module._DeflatedText:
        thread_names.append(threading.current_thread().name)
        return compress(extension, data)

    monkeypatch.setattr(websocket_module._PrecompressedDeflate, "compress_message", record_thread)
    params: list[tuple[str, str | None]] = [("client_max_window_bits", "12")]
    if not takeover:
        params.append(("client_no_context_takeover", None))

    timing = {
        "type": "responsesapi.websocket_timing",
        "timing_metrics": {
            "server_timing_total_ms": 950.04,
            "critical_path": {"sampling_and_stream_total_ms": 700.0},
        },
    }
    unknown = {"type": "responsesapi.websocket_timing", "timing_metrics": {"critical_path": None}}
    first, second = _tool_call_turn("resp_1"), _final_turn("resp_2")
    websocket = FakeCodexWebSocket(
        [[*first[:-1], timing, first[-1]], [*second[:-1], unknown, second[-1]]],
        deflate_params=params,
    )
    connector = FakeCodexWebSocketConnector([websocket])
    adapter = codex_adapter(responses_websocket_connect=connector)

    payloads: list[dict[str, int | str]] = []
    phases: list[str] = []

    def dispatched(payload: dict[str, int | str]) -> TransportObserver:
        payloads.append(payload)
        return lambda phase, start, end: phases.append(phase)

    times: list[dict[str, float]] = []
    with caller_owns_retries(on_payload=dispatched, on_provider_times=times.append):
        turn = await _send(adapter, tools=CODEX_TOOLS)
        await _send(adapter, _messages_with_tool_result(turn), tools=CODEX_TOOLS)

    assert phases == ["websocket_send", "websocket_wait"] * 2
    assert times == [{"total_ms": 950.0, "generating_ms": 700.0}, {}]
    [(_url, connect_kwargs)] = connector.calls
    assert connect_kwargs["compression"] is None
    [offer] = connect_kwargs["extensions"]
    assert offer.name == "permessage-deflate"
    assert websocket.sent_payloads[1]["previous_response_id"] == "resp_1"
    assert payloads == [
        {
            "transport": "websocket",
            "encoding": "deflate",
            "continuation": continuation,
            "json_bytes": len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()),
            "payload_bytes": len(frame.data),
        }
        for continuation, data, frame in zip(
            ("full", "previous_response_id"),
            websocket.sent_payloads,
            websocket.sent_frames,
            strict=True,
        )
    ]
    assert len(thread_names) == 2
    assert all(name.startswith("vbot-provider-request-body") for name in thread_names)
    for sent, frame in zip(websocket.sent_data, websocket.sent_frames, strict=True):
        assert frame.rsv1 is True
        assert isinstance(sent, bytes) and not sent.startswith(b"{")
        assert frame.data == sent
    second_frame = bytes(websocket.sent_frames[1].data) + b"\x00\x00\xff\xff"
    fresh_decoder = zlib.decompressobj(wbits=-12)
    if takeover:
        with pytest.raises(zlib.error):
            fresh_decoder.decompress(second_frame)
    else:
        assert json.loads(fresh_decoder.decompress(second_frame)) == websocket.sent_payloads[1]
    await adapter.aclose()


@pytest.mark.asyncio
async def test_cancelling_a_precompressed_continuation_retires_its_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    compress = websocket_module._PrecompressedDeflate.compress_message

    def hold_continuation(
        extension: websocket_module._PrecompressedDeflate, data: bytes
    ) -> websocket_module._DeflatedText:
        compressed = compress(extension, data)
        if json.loads(data).get("previous_response_id") == "resp_warm":
            loop.call_soon_threadsafe(started.set)
            release.wait()
        return compressed

    monkeypatch.setattr(
        websocket_module._PrecompressedDeflate, "compress_message", hold_continuation
    )
    warm = FakeCodexWebSocket([_tool_call_turn("resp_warm")], deflate_params=[])
    replacement = FakeCodexWebSocket([_final_turn("resp_other")], deflate_params=[])
    connector = FakeCodexWebSocketConnector([warm, replacement])
    adapter = codex_adapter(responses_websocket_connect=connector)
    first = await _send(adapter, tools=CODEX_TOOLS)
    continued = _messages_with_tool_result(first)
    waiting = asyncio.create_task(_send(adapter, continued, tools=CODEX_TOOLS))
    try:
        await started.wait()
        waiting.cancel()
        await _send(adapter, continued, tools=CODEX_TOOLS)
        assert not waiting.done()
        assert "previous_response_id" not in replacement.sent_payloads[0]
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert warm.closed
        assert len(warm.sent_payloads) == 1
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await adapter.aclose()


@pytest.mark.asyncio
async def test_codex_websocket_requests_never_build_the_http_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A WebSocket request is digested once in its preparation hop, off the Event
    Loop, however often it is sent, and rendered as its message; neither a full
    request nor a continuation also serializes the HTTP body."""

    encoded: list[None] = []
    digest_threads: list[str] = []
    string_hashes: list[None] = []
    encode = http_module._encode_json_body
    digest = openai_module.responses_request_digest
    string_digest = websocket_module._string_digest

    def counting_encode(payload: dict[str, Any]) -> bytes:
        encoded.append(None)
        return encode(payload)

    def recording_digest(
        payload: dict[str, Any],
        string_digests: ResponsesStringDigests | None = None,
        *,
        message_limit: int | None = None,
        utility: bool = False,
    ) -> ResponsesRequestDigest:
        digest_threads.append(threading.current_thread().name)
        return digest(payload, string_digests, message_limit=message_limit, utility=utility)

    def counting_string_digest(value: str) -> bytes:
        string_hashes.append(None)
        return string_digest(value)

    monkeypatch.setattr(http_module, "_encode_json_body", counting_encode)
    monkeypatch.setattr(openai_module, "responses_request_digest", recording_digest)
    monkeypatch.setattr(websocket_module, "_string_digest", counting_string_digest)
    lost = {"type": "error", "error": {"code": "previous_response_not_found", "message": "Gone."}}
    websocket = FakeCodexWebSocket([_tool_call_turn("resp_1"), [lost]])
    replacement = FakeCodexWebSocket([_final_turn("resp_2")])
    adapter = codex_adapter(
        responses_websocket_connect=FakeCodexWebSocketConnector([websocket, replacement])
    )

    history = _screenshot_history(screenshot="aGVsbG8K" * 800)
    turn = await _send(adapter, history, tools=CODEX_TOOLS)
    await _send(adapter, _messages_with_tool_result(turn, history), tools=CODEX_TOOLS)

    assert websocket.sent_payloads[1]["previous_response_id"] == "resp_1"
    assert _input_kinds(replacement.sent_payloads[0]) == _FULL_CONTEXT_INPUT_KINDS
    assert len(digest_threads) == 2
    assert len(string_hashes) == 1
    assert all(name.startswith("vbot-provider-request-body") for name in digest_threads)
    assert encoded == []
    await adapter.aclose()


# ---------------------------------------------------------------------------
# Debug tracing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_websocket_exchange_keeps_canonical_debug_trace(tmp_path: Path) -> None:
    websocket = FakeCodexWebSocket([_final_turn("resp_1")])
    # chatgpt.com answers the upgrade with several Set-Cookie headers.
    websocket.response.headers = Headers(
        [("x-test-transport", "ws"), ("set-cookie", "a=1"), ("set-cookie", "b=2")]
    )
    connector = FakeCodexWebSocketConnector([websocket])
    debug_store = DebugTraceStore(tmp_path, trace_limit=10)
    adapter = codex_adapter(
        responses_websocket_connect=connector,
        debug_recorder=ProviderDebugRecorder(debug_store),
    )
    adapter.set_debug_context(
        DebugContext(
            run_id="run-ws",
            agent_id="orchestrator",
            session_id="sess-42",
            provider_id="openai",
            connection_id="openai:subscription",
            model_id=MODEL_ID,
            streaming=True,
            iteration_number=1,
        )
    )

    await _send(adapter)

    traces = debug_store.get_traces()
    assert len(traces) == 1
    trace = debug_store.get_trace(traces[0]["trace_id"])
    assert trace["request"]["method"] == "WEBSOCKET"
    assert trace["request"]["url"] == "wss://chatgpt.com/backend-api/codex/responses"
    assert json.loads(trace["request"]["body"])["type"] == "response.create"
    assert trace["request"]["headers"]["Authorization"] == "[REDACTED]"
    assert trace["request"]["headers"]["chatgpt-account-id"] == "[REDACTED]"
    assert ACCOUNT_ID not in json.dumps(trace["request"]["headers"])
    assert trace["response"]["status_code"] == 101
    assert trace["response"]["headers"]["x-test-transport"] == "ws"
    assert trace["response"]["headers"]["set-cookie"] == "[REDACTED]"
    assert json.loads(trace["response"]["body"])["type"] == "response.completed"
    assert len(connector.calls) == 1
    await adapter.aclose()
