"""Claude Agent's public adapter and its native process ownership contract."""

from __future__ import annotations

import asyncio
import contextlib
import copy
from datetime import timedelta, timezone
from types import SimpleNamespace
from typing import Any, override

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

from core.providers import _claude_agent_sessions as sessions_module
from core.providers._claude_agent_sdk import PendingTools, login_info
from core.providers._claude_agent_sessions import ClaudeAgentSessions
from core.providers._claude_agent_wire import StreamState, record
from core.providers.claude_agent import ClaudeAgentAdapter
from core.providers.errors import (
    ProviderAuthError,
    ProviderContextOverflowError,
    ProviderError,
    ProviderRequestTooLargeError,
    ProviderUsageLimitError,
)
from core.sessions import SessionAddress
from tests.core.providers.claude_agent_test_support import (
    MESSAGES,
    TOOLS,
    FakeNative,
    adapter,
    collect,
)
from tests.core.providers.claude_agent_test_support import (
    native_registry as native_registry,
)


@pytest.mark.asyncio
async def test_concurrent_step_started_before_auth_rejection_cannot_confirm_login(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered: asyncio.Queue[FakeNative] = asyncio.Queue()
    observations: list[str] = []

    async def hold_response(
        native: FakeNative, _blocks: list[dict[str, Any]], *, priority: bool = False
    ) -> None:
        entered.put_nowait(native)

    monkeypatch.setattr(FakeNative, "send", hold_response)
    monkeypatch.setattr(
        native_registry,
        "_on_auth_error",
        lambda verified: observations.append(f"rejected={verified}"),
    )
    monkeypatch.setattr(
        native_registry, "_on_auth_success", lambda _subscription: observations.append("ready")
    )
    client = adapter(native_registry)

    async def run(session_id: str) -> None:
        context = client.request_context_kwargs(agent_id="agent", session_id=session_id)
        await collect(client, MESSAGES, **context)

    async def reject() -> None:
        with pytest.raises(ProviderAuthError):
            await run("rejected")

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        late = group.create_task(run("late"))
        older_native = await entered.get()
        rejected = group.create_task(reject())
        failed_native = await entered.get()
        failed_native.events.put_nowait(ProviderAuthError("Synthetic rejected sign-in"))
        await rejected
        await older_native.answer()
        await late
        assert observations == ["rejected=True"]
        next_turn = group.create_task(run("after-rejection"))
        newer_native = await entered.get()
        await newer_native.answer()
        await next_turn
        assert observations == ["rejected=True", "ready"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_count", [1, 2])
async def test_tool_calls_wait_for_the_next_masked_request_and_keep_vbot_prompt(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
    tool_count: int,
) -> None:
    monkeypatch.setattr(FakeNative, "tool_count", tool_count)
    client = adapter(native_registry)
    context = client.request_context_kwargs(
        agent_id="agent", session_id="session", session_generation_id="one"
    )
    original = copy.deepcopy(MESSAGES)
    try:
        first = await collect(client, MESSAGES, tools=TOOLS, **context)
        native = FakeNative.instances[0]
        assert first[-1] == {"type": "finish", "reason": "tool_calls"}
        calls = [part for part in first if part["type"] == "tool_call_delta"]
        assert len(calls) == tool_count
        assert all(call["arguments_delta"] == '{"count": "2"}' for call in calls)
        # The block start and each nonempty input fragment renew the stall windows without
        # exposing any of the unfinished Call or duplicating its arguments.
        progress = {"type": "model_progress"}
        assert [
            part for part in first if part["type"] in ("model_progress", "tool_call_delta")
        ] == [part for call in calls for part in (progress, progress, progress, call)]
        assert [part for part in first if part["type"] == "usage"][-1]["output_tokens"] == 3
        assert not native.result_received.is_set()
        assert native.options.system_prompt == MESSAGES[0]["content"]
        assert native.options.tools == [] and native.options.setting_sources == []
        assert native.options.strict_mcp_config and native.options.verbatim_prompts
        assert native.options.max_buffer_size == 64 * 1024 * 1024
        assert native.options.extra_args == {"no-session-persistence": None}
        second_messages = MESSAGES + [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": f"tool-{index + 1}", "name": "echo", "arguments": {"count": "2"}}
                    for index in range(tool_count)
                ],
            },
            *[
                {"role": "tool", "tool_call_id": f"tool-{index + 1}", "content": "masked result"}
                for index in range(tool_count)
            ],
        ]
        second = await collect(client, second_messages, tools=TOOLS, **context)
        assert native.result_received.is_set()
        assert [part["text"] for part in second if part["type"] == "content_delta"] == ["Done"]
        usage = [part for part in second if part["type"] == "usage"][-1]
        assert usage["input_tokens"] == 12
        assert usage["output_tokens"] == 4
        assert usage["cost"]["billing_source"] == "subscription_unknown"
        assert usage["cost"]["amount_usd"] is None
        assert original == MESSAGES
        await client.aclose()
        assert not native.closed
    finally:
        await native_registry.aclose()
    assert all(native.closed for native in FakeNative.instances)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_reason,missing,expected",
    [
        ("max_tokens", None, "output_truncated"),
        ("model_context_window_exceeded", None, "output_truncated"),
        (None, None, "unknown"),
        (None, "message_stop", None),
        ("tool_use", "content_block_stop", None),
        (None, "content_block_stop", None),
        ("max_tokens", "content_block_stop", "output_truncated"),
        ("model_context_window_exceeded", "content_block_stop", "output_truncated"),
    ],
)
async def test_cut_tool_messages_close_native_state_instead_of_parking_a_successful_batch(
    native_registry: ClaudeAgentSessions,
    stop_reason: str | None,
    missing: str | None,
    expected: str | None,
) -> None:
    cut_reason = stop_reason

    class CutNative(FakeNative):
        @override
        async def response(
            self,
            message_id: str,
            blocks: list[Any],
            usage: dict[str, int],
            stop_reason: str | None,
            *,
            message_stop: bool = True,
            block_stop: bool = True,
        ) -> None:
            await super().response(
                message_id,
                blocks,
                usage,
                cut_reason,
                message_stop=missing != "message_stop",
                block_stop=missing != "content_block_stop",
            )
            if missing:
                await self.events.put({"type": "result", "subtype": "success", "is_error": False})

    registry = ClaudeAgentSessions(native_factory=CutNative)  # type: ignore[arg-type]
    client = adapter(registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    try:
        if expected is None:
            parts = []
            with pytest.raises(ProviderError) as failure:
                async for part in client.stream(MESSAGES, model_id="opus", tools=TOOLS, **context):
                    parts.append(part)
            assert not failure.value.retryable
        else:
            parts = await collect(client, MESSAGES, tools=TOOLS, **context)
            assert parts[-1] == {"type": "finish", "reason": expected}
            assert sum(part["type"] == "finish" for part in parts) == 1
        if missing == "content_block_stop":
            assert not any(part["type"] == "tool_call_delta" for part in parts)
        assert FakeNative.instances[-1].closed
        assert not FakeNative.instances[-1].result_received.is_set()
    finally:
        await registry.aclose()


@pytest.mark.parametrize("case", ["mismatch", "new-message", "stop-first"])
def test_streamed_tool_input_requires_the_same_call_and_message(case: str) -> None:
    name = "mcp__vbot__echo"
    state = StreamState({name: "echo"}, subscription=True)

    def event(kind: str, **payload: Any) -> list[dict[str, Any]]:
        return state.consume({"type": "stream_event", "event": {"type": kind, **payload}})

    event("message_start", message={"id": "first"})
    event(
        "content_block_start", index=0, content_block={"type": "tool_use", "id": "a", "name": name}
    )
    if case != "new-message":
        event("content_block_stop", index=0)
    if case == "mismatch":
        with pytest.raises(ProviderError, match="mismatched"):
            state.consume(
                record(AssistantMessage([ToolUseBlock("b", name, {})], "opus", message_id="first"))
            )
        assert not state.calls
        return
    # A similarly named user argument does not make this a native parse failure.
    args = {"count": 2, "__unparsedToolInput": {"len": 1, "raw": "x"}}
    parts = state.consume(
        record(AssistantMessage([ToolUseBlock("a", name, args)], "opus", message_id="first"))
    )
    if case == "new-message":
        assert not state.calls
        with pytest.raises(ProviderError, match="cut off"):
            event("message_start", message={"id": "second"})
    else:
        assert [part["id"] for part in parts if part["type"] == "tool_call_delta"] == ["a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["dropped", "invalid-json"])
async def test_native_recovery_only_forwards_the_replacement_tool_call(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    original = FakeNative.send

    async def interrupted(
        native: FakeNative, blocks: list[dict], *, priority: bool = False
    ) -> None:
        name = "mcp__vbot__echo"
        if failure == "invalid-json":
            # Claude Code reports its own validation failure and corrects the input.
            error = {"__unparsedToolInput": {"len": 9, "raw": '{"count":'}}
            await native.response("cut", [ToolUseBlock("partial", name, error)], {}, "tool_use")
        else:
            # A synthetic message_stop can precede a new request without an api_retry notice.
            await native.response(
                "cut",
                [TextBlock("Writing"), ToolUseBlock("partial", name, {})],
                {},
                None,
                block_stop=False,
            )
        await original(native, blocks, priority=priority)

    monkeypatch.setattr(FakeNative, "send", interrupted)
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="retry")
    try:
        parts = await collect(client, MESSAGES, tools=TOOLS, **context)
        assert [part["id"] for part in parts if part["type"] == "tool_call_delta"] == ["tool-1"]
        assert parts[-1] == {"type": "finish", "reason": "tool_calls"}
        [native] = FakeNative.instances
        assert set(native.pending.waiting) == {"tool-1"}
    finally:
        await native_registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_image", [False, True], ids=["text", "image"])
async def test_history_edits_generations_and_utility_calls_have_isolated_native_state(
    native_registry: ClaudeAgentSessions,
    edit_image: bool,
) -> None:
    client = adapter(native_registry)
    context = client.request_context_kwargs(
        agent_id="a", session_id="s", session_generation_id="one"
    )
    try:
        with pytest.raises(ProviderError):
            await collect(
                client,
                MESSAGES
                + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "media", "media_type": "image/svg+xml", "base64": "PHN2Zy8+"}
                        ],
                    }
                ],
                **context,
            )
        assert FakeNative.instances == []
        initial = copy.deepcopy(MESSAGES)
        if edit_image:
            initial[1]["content"] = [
                {"type": "media", "media_type": "image/png", "base64": "YWFh" * 2048}
            ]
        await collect(client, initial, **context)
        continued = copy.deepcopy(initial) + [
            {"role": "assistant", "content": "Done"},
            {"role": "user", "content": "Next"},
        ]
        await collect(client, continued, **context)
        assert len(FakeNative.instances) == 1
        assert FakeNative.instances[0].sent[-1][0] == [{"type": "text", "text": "Next"}]
        # Mutate the already-sent input in place. The previous prefix must
        # survive independently of the caller's mutable dicts.
        if edit_image:
            data = "YWFh" * 2047 + "YWFi"
            continued[1]["content"][0]["base64"] = data
            expected = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": data},
                }
            ]
        else:
            continued[1]["content"] = "Changed"
            expected = [{"type": "text", "text": "Changed"}]
        following = continued + [
            {"role": "assistant", "content": "Done"},
            {"role": "user", "content": "Again"},
        ]
        await collect(client, following, **context)
        assert FakeNative.instances[0].closed
        assert len(FakeNative.instances) == 2
        # The new process resumes earlier turns natively; only new input is a prompt.
        restored = FakeNative.instances[-1].restore
        assert restored is not None
        assert restored.transcript == [
            {"role": "user", "content": expected},
            {"role": "assistant", "content": [{"type": "text", "text": "Done"}]},
            {"role": "user", "content": [{"type": "text", "text": "Next"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "Done"}]},
        ]
        assert FakeNative.instances[-1].sent == [([{"type": "text", "text": "Again"}], False)]
        generation = client.request_context_kwargs(
            agent_id="a", session_id="s", session_generation_id="two"
        )
        await collect(client, MESSAGES, **generation)
        assert len(FakeNative.instances) == 3
        utility = client.request_context_kwargs(
            agent_id="a", session_id="s", request_kind="utility"
        )
        assert utility == {}
        await collect(client, MESSAGES, **utility)
        assert FakeNative.instances[-1].closed
        await native_registry.close_sessions({SessionAddress("other", "a", "s")})
        assert not FakeNative.instances[2].closed
        await native_registry.close_sessions({SessionAddress(None, "a", "s")})
        assert all(native.closed for native in FakeNative.instances)
    finally:
        await native_registry.aclose()


@pytest.mark.asyncio
async def test_new_process_resumes_canonical_history_as_native_turns(
    native_registry: ClaudeAgentSessions,
) -> None:
    client = adapter(native_registry)
    png = {"type": "media", "media_type": "image/png", "base64": "iVBORw0KGgo="}
    native_png = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
    }
    signed = {"type": "thinking", "thinking": "Plan", "signature": "c2ln"}
    redacted = {"type": "redacted_thinking", "data": "b3BhcXVl"}
    history = [
        MESSAGES[0],
        {"role": "user", "content": "Work"},
        {"role": "user", "content": [{"type": "text", "text": "More"}, png]},
        {
            "role": "assistant",
            "content": "Checking",
            # An interrupted block has no signature and cannot return.
            "reasoning_meta": {
                "content_blocks": [signed, {"type": "thinking", "thinking": "Cut"}, redacted]
            },
            "tool_calls": [
                {"id": "call|bad", "name": "echo", "arguments": {"count": "2"}},
                {"id": "dup", "name": "retired_tool", "arguments": "raw"},
            ],
        },
        {"role": "tool", "tool_call_id": "dup", "content": "second"},
        {
            "role": "tool",
            "tool_call_id": "call|bad",
            "content": "first",
            "tool_result_content": [png],
        },
        {"role": "tool", "tool_call_id": "orphan", "content": "unanswerable"},
        {
            "role": "assistant",
            "content": "Done",
            "tool_calls": [{"id": "dup", "name": "echo", "arguments": {}}],
        },
        {"role": "tool", "tool_call_id": "dup", "content": "again"},
        {"role": "user", "content": "Steer"},
    ]
    try:
        parts = await collect(
            client,
            history,
            tools=TOOLS,
            **client.request_context_kwargs(agent_id="a", session_id="restored"),
        )
        assert parts[-1] == {"type": "finish", "reason": "stop"}
        [native] = FakeNative.instances
        assert native.restore is not None
        assert native.sent == [([{"type": "text", "text": "Steer"}], False)]
        assert native.restore.transcript == [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Work"},
                    {"type": "text", "text": "More"},
                    native_png,
                ],
            },
            {
                "role": "assistant",
                "content": [
                    signed,
                    redacted,
                    {"type": "text", "text": "Checking"},
                    {
                        "type": "tool_use",
                        "id": "toolu_vbot_0",
                        "name": "mcp__vbot__echo",
                        "input": {"count": "2"},
                    },
                    {
                        "type": "tool_use",
                        "id": "dup",
                        "name": "mcp__vbot__retired_tool",
                        "input": {"input": "raw"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "dup",
                        "content": [{"type": "text", "text": "second"}],
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_vbot_0",
                        "content": [{"type": "text", "text": "first"}, native_png],
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Done"},
                    {
                        "type": "tool_use",
                        "id": "toolu_vbot_2",
                        "name": "mcp__vbot__echo",
                        "input": {},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_vbot_2",
                        "content": [{"type": "text", "text": "again"}],
                    },
                ],
            },
        ]
        unanswered = [*history[:4], history[5], {"role": "user", "content": "Next"}]
        with pytest.raises(ProviderError, match="without Tool Results"):
            await collect(
                client,
                unanswered,
                tools=TOOLS,
                **client.request_context_kwargs(agent_id="a", session_id="defective"),
            )
        assert len(FakeNative.instances) == 1

        # The prior Calls occupy every valid underscore suffix of the
        # replacement id. The next id must still fit and match its Result.
        ids = ["toolu_vbot_52" + "_" * i for i in range(52)] + ["call|bad"]
        await collect(
            client,
            [
                *MESSAGES,
                {"role": "assistant", "tool_calls": [{"id": i, "name": "echo"} for i in ids]},
                *[{"role": "tool", "tool_call_id": i, "content": "ok"} for i in ids],
            ],
            tools=TOOLS,
            **client.request_context_kwargs(agent_id="a", session_id="collisions"),
        )
        restored = FakeNative.instances[-1].restore
        assert restored is not None
        calls, results = restored.transcript[-2:]
        wire_ids = [block["id"] for block in calls["content"]]
        assert len(set(wire_ids)) == len(ids) and max(map(len, wire_ids)) <= 64
        assert wire_ids == [block["tool_use_id"] for block in results["content"]]
    finally:
        await native_registry.aclose()


@pytest.mark.asyncio
async def test_interleaved_reasoning_binds_the_live_process_and_recovers_in_order(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="interleaved")
    original = FakeNative.response

    async def interleaved(
        native: FakeNative, message_id: str, blocks: list[Any], usage: dict, reason: str
    ) -> None:
        if reason == "tool_use":
            blocks = [
                TextBlock("Before"),
                ThinkingBlock("", "c2ln"),
                blocks[0],
                TextBlock("After"),
                ThinkingBlock("Next", "bmV4dA=="),
                blocks[1],
            ]
        await original(native, message_id, blocks, usage, reason)

    monkeypatch.setattr(FakeNative, "tool_count", 2)
    monkeypatch.setattr(FakeNative, "response", interleaved)
    try:
        response = await client.send(MESSAGES, model_id="opus", tools=TOOLS, **context)
        [first] = FakeNative.instances
        history = [
            *MESSAGES,
            {"role": "assistant", **response},
            *[
                {"role": "tool", "tool_call_id": call["id"], "content": "masked result"}
                for call in response["tool_calls"]
            ],
        ]
        await collect(client, history, tools=TOOLS, **context)
        assert first.result_received.is_set()
        history.extend(
            [{"role": "assistant", "content": "Done"}, {"role": "user", "content": "Go"}]
        )
        # Same visible history, different signed state. The old process must not be reused.
        response["reasoning_meta"]["content_blocks"][1]["signature"] = "bmV3"
        await collect(client, history, tools=TOOLS, **context)
        assert first.closed
        restored = FakeNative.instances[-1].restore
        assert restored is not None
        assert restored.transcript[1]["content"] == [
            {"type": "text", "text": "Before"},
            {"type": "thinking", "thinking": "", "signature": "c2ln"},
            {
                "type": "tool_use",
                "name": "mcp__vbot__echo",
                "id": "tool-1",
                "input": {"count": "2"},
            },
            {"type": "text", "text": "After"},
            {"type": "thinking", "thinking": "Next", "signature": "bmV3"},
            {
                "type": "tool_use",
                "name": "mcp__vbot__echo",
                "id": "tool-2",
                "input": {"count": "2"},
            },
        ]
    finally:
        await native_registry.aclose()


def test_signed_reasoning_streams_as_replayable_reasoning_meta() -> None:
    state = StreamState({}, subscription=True)
    assert state.consume({"type": "stream_event", "event": {"type": "ping"}}) == [
        {"type": "heartbeat"}
    ]
    for estimate in (None, True, 0, -1, 7):
        frame = SystemMessage("thinking_tokens", {"estimated_tokens_delta": estimate})
        assert state.consume(record(frame)) == (
            [{"type": "model_progress"}] if estimate == 7 else []
        )
    assert state.usage == {} and not state.reasoning

    def event(value: dict[str, Any]) -> dict[str, Any]:
        return {"type": "stream_event", "event": value}

    def metas(parts: list[dict[str, Any]]) -> list[Any]:
        return [
            part["reasoning_meta"]["content_blocks"]
            for part in parts
            if part["type"] == "reasoning_meta"
        ]

    streamed: list[dict[str, Any]] = []
    values: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"id": "m1"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": ""}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "", "estimated_tokens": 0},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Pl"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "an"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "c2ln"},
        },
        {"type": "content_block_stop", "index": 0},
        # The SDK drops redacted blocks from AssistantMessages.
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": "b3A="},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "thinking", "thinking": "Cut"},
        },
        {"type": "content_block_stop", "index": 2},
    ]
    for value in values:
        streamed.extend(state.consume(event(value)))
    signed = {"type": "thinking", "thinking": "Plan", "signature": "c2ln"}
    redacted = {"type": "redacted_thinking", "data": "b3A="}
    assert metas(streamed) == [[signed], [signed, redacted]]
    assert not any(part["type"] == "content_delta" for part in streamed)
    # Only blocks that begin without readable text announce the Model's work.
    assert sum(part["type"] == "model_progress" for part in streamed) == 2
    assert [part["text"] for part in streamed if part["type"] == "reasoning_delta"] == [
        "Pl",
        "an",
        "Cut",
    ]
    # Streamed messages repeat as AssistantMessages without adding Reasoning twice.
    assert (
        metas(
            state.consume(
                record(AssistantMessage([ThinkingBlock("Plan", "c2ln")], "opus", message_id="m1"))
            )
        )
        == []
    )
    # Signed Reasoning belongs to the internal API message that produced it.
    later = state.consume(
        record(AssistantMessage([ThinkingBlock("Next", "bmV4dA==")], "opus", message_id="m2"))
    )
    assert metas(later) == [[], [{"type": "thinking", "thinking": "Next", "signature": "bmV4dA=="}]]


@pytest.mark.asyncio
async def test_probe_discovers_native_context_capacity_without_model_input(
    native_registry: ClaudeAgentSessions,
) -> None:
    result = await native_registry.probe()
    assert result["connected"] and result["subscription"]
    assert result["models"] == [{"value": "opus", "contextWindow": 1_000_000}]
    assert FakeNative.instances[0].sent == [] and FakeNative.instances[0].closed
    await native_registry.aclose()


@pytest.mark.asyncio
async def test_usage_probe_sends_one_minimal_request_without_tools(
    native_registry: ClaudeAgentSessions,
) -> None:
    # Claude Code reports subscription windows only beside a Model response.
    await native_registry.probe_usage()
    [native] = FakeNative.instances
    assert native.options.model == "haiku" and native.options.thinking == {"type": "disabled"}
    assert native.options.tools == [] and native.options.mcp_servers == {}
    assert native.options.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "16"
    assert native.sent == [([{"type": "text", "text": "OK"}], False)] and native.closed
    await native_registry.aclose()


@pytest.mark.parametrize(
    "context_error",
    [
        {"terminal_reason": "prompt_too_long"},
        {"api_error_status": 400, "result": "prompt is too long: 250000 tokens > 200000 maximum"},
    ],
)
def test_sdk_dataclasses_stream_usage_and_terminal_errors_are_normalized(
    context_error: dict[str, Any],
) -> None:
    state = StreamState({"mcp__vbot__echo": "echo"}, subscription=False)
    message = AssistantMessage(
        content=[TextBlock("Answer"), ToolUseBlock("call", "mcp__vbot__echo", {"count": 2})],
        model="opus",
        usage={
            "input_tokens": 10,
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 3,
            "output_tokens": 4,
        },
    )
    parts = state.consume(record(message))
    assert parts[0]["input_tokens"] == 33 and "reported_cost_usd" not in parts[0]
    assert parts[1] == {"type": "content_delta", "text": "Answer", "streamed": False}
    assert parts[2]["name_delta"] == "echo" and parts[2]["streamed"] is False
    with pytest.raises(ProviderAuthError):
        state.consume(
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401}
        )
    with pytest.raises(ProviderUsageLimitError) as limited:
        state.consume(
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429}
        )
    assert not limited.value.retryable
    with pytest.raises(ProviderError) as failure:
        state.consume(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "api_error_status": 529,
                "result": "secret",
            }
        )
    assert not failure.value.retryable and "secret" not in str(failure.value)
    assert "529" in str(failure.value)
    # Claude Code 2.1.336 reports an error AssistantMessage before this Result.
    oversized = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": 413,
        "terminal_reason": "image_error",
        "result": "secret",
    }
    with pytest.raises(ProviderError) as late:
        state.consume(oversized)
    assert not isinstance(late.value, ProviderRequestTooLargeError)
    rejected = StreamState({}, subscription=True)
    error_reply = AssistantMessage(
        content=[TextBlock("secret")],
        model="opus",
        error="invalid_request",
        stop_reason="stop_sequence",
    )
    assert rejected.consume(record(error_reply)) == []
    with pytest.raises(ProviderRequestTooLargeError) as early:
        rejected.consume(oversized)
    assert early.value.status_code == 413 and not early.value.retryable
    assert early.value.size_bytes is None and early.value.max_bytes is None
    assert "secret" not in str(early.value)
    with pytest.raises(ProviderContextOverflowError):
        state.consume(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                **context_error,
            }
        )

    rejected.consume({"type": "assistant", "error": "server_error"})
    rejected.consume({"type": "system", "subtype": "api_retry"})
    rejected.consume(
        {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "new"}}}
    )
    with pytest.raises(ProviderContextOverflowError):
        rejected.consume(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                **context_error,
            }
        )


@pytest.mark.parametrize("source", ["assistant", "stream"])
def test_refusal_survives_an_omitted_result_stop_reason_only_on_completion(source):
    state = StreamState({}, subscription=False, fresh_native_turn=True)
    if source == "assistant":
        state.consume(
            record(
                AssistantMessage(content=[], model="opus", message_id="m", stop_reason="refusal")
            )
        )
    else:
        state.consume(
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m"}}}
        )
        state.consume(
            {
                "type": "stream_event",
                "event": {"type": "message_delta", "delta": {"stop_reason": "refusal"}},
            }
        )
    result = {
        "type": "result",
        "subtype": "success",
        "terminal_reason": "completed",
        "is_error": True,
        "num_turns": 1,
        "session_id": "native",
        "total_cost_usd": 0.01,
    }
    usage = state.result_usage(result)
    assert usage is not None and usage["cost"]["amount_usd"] == 0.01
    assert state.consume(result)[-1] == {"type": "finish", "reason": "content_filtered"}
    for failure in (
        {"api_error_status": 500},
        {"terminal_reason": "api_error"},
        {"stop_reason": "end_turn"},
    ):
        with pytest.raises(ProviderError):
            state.consume({**result, **failure})
    state.consume({"type": "assistant", "error": "server_error"})
    with pytest.raises(ProviderError):
        state.consume(result)


@pytest.mark.parametrize(
    "account,expected",
    [
        ({"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN", "apiProvider": "firstParty"}, False),
        (
            {
                "tokenSource": "CLAUDE_CODE_OAUTH_TOKEN",
                "subscriptionType": "max",
                "apiProvider": "firstParty",
            },
            True,
        ),
        ({"tokenSource": "oauth", "subscriptionType": "", "apiProvider": "firstParty"}, False),
        ({"subscriptionType": "Claude Team", "apiProvider": "firstParty"}, True),
        ({"tokenSource": "none", "apiKeySource": "env", "apiProvider": "firstParty"}, False),
        ({"tokenSource": "cloud", "apiProvider": "bedrock"}, False),
    ],
)
def test_every_native_login_is_ready_and_only_subscriptions_are_marked(
    account: dict, expected: bool
) -> None:
    result = login_info(
        {"claude_code_version": "2.1.257", "account": {**account, "email": "private"}, "models": []}
    )
    assert result["connected"] and result["status"] == "ready"
    assert result["subscription"] is expected
    assert result["models"] == []
    assert "private" not in str(result)


@pytest.mark.parametrize("catalog", [{}, {"models": None}, {"models": "bad"}])
def test_unreadable_native_catalog_does_not_change_sign_in(catalog: dict) -> None:
    info = {"claude_code_version": "2.1.357", **catalog}
    signed_in = login_info({**info, "account": {"subscriptionType": "pro"}})
    assert signed_in["connected"] and signed_in["status"] == "ready"
    assert "models" not in signed_in and signed_in["message"]
    signed_out = login_info({**info, "account": {}})
    assert not signed_out["connected"] and signed_out["status"] == "logged_out"
    assert "claude auth login" in signed_out["message"]


def test_native_model_aliases_become_their_exact_resolved_models() -> None:
    result = login_info(
        {
            "claude_code_version": "2.1.357",
            "account": {"tokenSource": "oauth", "subscriptionType": "max"},
            "models": [
                {"value": "default", "resolvedModel": "claude-opus-5-6"},
                {
                    "value": "opus",
                    "displayName": "Opus 5.6",
                    "resolvedModel": "claude-opus-5-6",
                    "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"],
                    "supportsThinkingOff": False,
                },
                {
                    "value": "claude-opus-5",
                    "displayName": "Opus 5",
                    "supportedEffortLevels": ["low", "high"],
                    "supportsThinkingOff": True,
                },
                {
                    "value": "claude-opus-5-6",
                    "resolvedModel": "claude-opus-5-6",
                    "contextWindow": 1_000_000,
                },
            ],
        }
    )
    latest, older = map(ClaudeAgentAdapter.normalize_catalog_entry, result["models"])
    assert (latest.model_id, latest.name) == ("claude-opus-5-6", "Opus 5.6")
    assert latest.context_window == 1_000_000
    assert latest.capabilities.reasoning.mandatory
    assert older.model_id == "claude-opus-5"
    assert not older.capabilities.reasoning.mandatory

    pinned = {
        "value": latest.model_id,
        "displayName": latest.name,
        "contextWindow": 1_000_000,
        "supportedEffortLevels": ["low", "high"],
        "supportsThinkingOff": False,
    }
    alias: dict[str, Any] = {
        "value": "opus",
        "resolvedModel": latest.model_id,
        "displayName": "",
        "contextWindow": None,
        "supportedEffortLevels": [],
        "supportsThinkingOff": None,
    }
    for other in (alias, {**alias, "supportsThinkingOff": True, "contextWindow": 8192}):
        for entries in ([pinned, other], [other, pinned]):
            [raw] = login_info({"claude_code_version": "2.1.357", "models": entries})["models"]
            merged = ClaudeAgentAdapter.normalize_catalog_entry(raw)
            assert (merged.name, merged.context_window) == (latest.name, latest.context_window)
            assert merged.capabilities.reasoning.levels == ("low", "high")
            assert merged.capabilities.reasoning.mandatory


def test_context_estimator_reserves_media_instead_of_counting_base64(
    native_registry: ClaudeAgentSessions,
) -> None:
    client = adapter(native_registry)
    small = MESSAGES + [
        {
            "role": "user",
            "content": [{"type": "media", "media_type": "image/png", "base64": "x" * 100}],
        }
    ]
    large = copy.deepcopy(small)
    large[-1]["content"][0]["base64"] = "x" * 100_000
    assert client.estimate_request_input_tokens(
        small, model_id="opus"
    ) == client.estimate_request_input_tokens(large, model_id="opus")


@pytest.mark.asyncio
async def test_native_client_owns_connect_disconnect_and_cancellation_in_one_task(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

    from core.providers._claude_agent_sessions import NativeSession

    connected: list[Any] = []
    sent = asyncio.Event()
    closed = asyncio.Event()

    class Client:
        def __init__(self, options: Any) -> None:
            self.options = options

        async def connect(self) -> None:
            connected.append(asyncio.current_task())

        async def disconnect(self) -> None:
            assert asyncio.current_task() is connected[0]
            closed.set()

        async def get_server_info(self) -> dict:
            return {
                "claude_code_version": "2.1.257",
                "account": {
                    "tokenSource": "oauth",
                    "apiProvider": "firstParty",
                    "subscriptionType": "pro",
                },
                "models": [],
            }

        async def receive_messages(self) -> Any:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            while True:
                yield await queue.get()

        async def query(self, messages: Any) -> None:
            async for _ in messages:
                sent.set()

        async def interrupt(self) -> None:
            # This fake acknowledges cancellation without a final native result.
            raise ProviderError("synthetic interrupt failure", retryable=False)

    sdk = SimpleNamespace(
        ClaudeAgentOptions=ClaudeAgentOptions, HookMatcher=HookMatcher, ClaudeSDKClient=Client
    )
    monkeypatch.setattr(sessions_module, "load_sdk", lambda: sdk)
    monkeypatch.setattr(sessions_module, "executable", lambda: "C:/synthetic/claude.exe")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    from core.storage import TemporaryFileManager

    registry = ClaudeAgentSessions(
        native_factory=NativeSession, temporary_files=TemporaryFileManager(tmp_path)
    )
    client = adapter(registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    task = asyncio.create_task(collect(client, MESSAGES, **context))
    try:
        await sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_real_sdk_mcp_bridge_preserves_schema_and_parks_tolerant_calls() -> None:
    from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

    names = [
        "echo",
        "x" * 53,
        "x" * 54,
        "resource_" * 15,
        "mcp.example/search",
        # Deliberately occupies the preferred projection of mcp.example/search.
        "mcp_example_search_adcd5e383bec",
    ]
    tools = [{**TOOLS[0], "name": name} for name in names]
    pending = PendingTools(tools)
    bridge = SdkMcpBridge("vbot", pending.mcp_server()["instance"])
    request: asyncio.Task[Any] | None = None
    try:
        await bridge.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            }
        )
        await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = await bridge.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed is not None
        projected = listed["result"]["tools"]
        assert len({tool["name"] for tool in projected}) == len(tools)
        for index, tool in enumerate(projected):
            assert tool["inputSchema"] == TOOLS[0]["parameters"]
            # Native callbacks share one next-id slot; only vBot dispatches siblings in parallel.
            assert tool["annotations"]["readOnlyHint"] is False
            wire_name = "mcp__vbot__" + tool["name"]
            assert len(wire_name) <= 64
            assert pending.names[wire_name] == names[index]
            state = StreamState(pending.names, subscription=True)
            deltas = state.consume(
                record(
                    AssistantMessage(
                        content=[ToolUseBlock(f"t{index}", wire_name, {"count": "2"})], model="opus"
                    )
                )
            )
            assert deltas[-1]["name_delta"] == names[index]
            future = pending.expect(f"t{index}", names[index])
            with pytest.raises(ProviderError):
                await pending.before(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_use_id": f"t{index}",
                        "tool_name": "mcp__vbot__" + projected[(index + 1) % len(tools)]["name"],
                    },
                    None,
                    {},
                )
            assert not future.done()
            await pending.before(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_use_id": f"t{index}",
                    "tool_name": wire_name,
                },
                None,
                {},
            )
            request = asyncio.create_task(
                bridge.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": index + 3,
                        "method": "tools/call",
                        "params": {"name": tool["name"], "arguments": {"count": "2"}},
                    }
                )
            )
            # Fulfilment comes only from the canonical next request, independent of schema mismatch.
            release = await pending.prepare_results(
                [{"tool_call_id": f"t{index}", "content": "masked result"}]
            )
            release()
            result = await request
            assert not result["result"].get("isError", False)
            assert result["result"]["content"][0]["text"] == "masked result"
            assert pending.waiting == {}
    finally:
        if request and not request.done():
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request
        await bridge.aclose()


@pytest.mark.asyncio
async def test_tool_batches_validate_every_payload_and_owner_before_releasing_any_call() -> None:
    pending = PendingTools(TOOLS)
    futures = [pending.expect(call_id, "echo") for call_id in ("t1", "t2")]
    results = [{"tool_call_id": call_id, "content": "masked result"} for call_id in ("t1", "t2")]
    invalid = {
        **results[1],
        "tool_result_content": [
            {"type": "media", "media_type": "image/svg+xml", "base64": "PHN2Zy8+"}
        ],
    }
    try:
        with pytest.raises(ProviderError):
            await pending.prepare_results([results[0], invalid])
        assert not any(future.done() for future in futures)

        release = await pending.prepare_results(results)
        # A native cancellation between preparation and queued input cannot release a partial batch.
        futures[1].cancel()
        with pytest.raises(ProviderError):
            release()
        assert not futures[0].done()

        pending.clear()
        replacements = [pending.expect(call_id, "echo") for call_id in ("t1", "t2")]
        with pytest.raises(ProviderError):
            release()
        assert not any(future.done() for future in replacements)
    finally:
        pending.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_batch", ["duplicate", "second_media"])
async def test_invalid_continuation_neither_releases_a_partial_batch_nor_enqueues_a_steer(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
    invalid_batch: str,
) -> None:
    monkeypatch.setattr(FakeNative, "tool_count", 2)
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    try:
        await collect(client, MESSAGES, tools=TOOLS, **context)
        native = FakeNative.instances[0]
        futures = list(native.pending.waiting.values())
        results: list[dict[str, Any]] = [
            {"role": "tool", "tool_call_id": call_id, "content": "masked result"}
            for call_id in ("tool-1", "tool-2")
        ]
        invalid: dict[str, Any] = {
            **results[0 if invalid_batch == "duplicate" else 1],
            "tool_result_content": [
                {"type": "media", "media_type": "image/svg+xml", "base64": "PHN2Zy8+"}
            ],
        }
        if invalid_batch == "duplicate":
            results.insert(0, invalid)
        else:
            results[1] = invalid
        continued = MESSAGES + [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": call_id, "name": "echo", "arguments": {"count": "2"}}
                    for call_id in ("tool-1", "tool-2")
                ],
            },
            *results,
            {"role": "user", "content": "New instructions"},
        ]
        with pytest.raises(ProviderError):
            await collect(client, continued, tools=TOOLS, **context)
        assert all(future.cancelled() for future in futures)
        assert len(native.sent) == 1 and native.closed
        assert not native.result_received.is_set()
    finally:
        await native_registry.aclose()


def test_sync_abort_terminates_only_the_sdk_owned_process() -> None:
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from core.providers._claude_agent_sdk import abort_client

    killed = []
    process = SimpleNamespace(returncode=None, kill=lambda: killed.append(True))
    transport = SubprocessCLITransport(
        prompt="", options=ClaudeAgentOptions(cli_path="C:/synthetic/claude.exe")
    )
    assert hasattr(transport, "_process")
    transport._process = process  # type: ignore[assignment]
    abort_client(SimpleNamespace(_transport=transport))
    assert killed == [True]
    process.returncode = 0
    abort_client(SimpleNamespace(_transport=SimpleNamespace(_process=process)))
    abort_client(SimpleNamespace())
    assert killed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_kind", ["chat", "probe"])
@pytest.mark.parametrize("shutdown", ["abort", "aclose"])
async def test_shutdown_during_capacity_eviction_starts_no_native_process(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
    request_kind: str,
    shutdown: str,
) -> None:
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)
    client = adapter(native_registry)
    first = client.request_context_kwargs(agent_id="a", session_id="first")
    second = client.request_context_kwargs(agent_id="a", session_id="second")
    await collect(client, MESSAGES, **first)
    native = FakeNative.instances[0]
    evicting = asyncio.Event()
    release = asyncio.Event()
    stopped = native.stop

    async def blocked_stop() -> None:
        evicting.set()
        await release.wait()
        await stopped()

    monkeypatch.setattr(native, "stop", blocked_stop)
    request: asyncio.Task[Any]
    if request_kind == "probe":
        request = asyncio.create_task(native_registry.probe())
    else:
        request = asyncio.create_task(collect(client, MESSAGES, **second))
    closing: asyncio.Task[None] | None = None
    try:
        await evicting.wait()
        if shutdown == "abort":
            native_registry.abort()
        else:
            closing_started = asyncio.Event()

            async def close() -> None:
                closing_started.set()
                await native_registry.aclose()

            closing = asyncio.create_task(close())
            await closing_started.wait()
        release.set()
        if request_kind == "probe":
            result = await request
            assert not result["connected"]
        else:
            with pytest.raises(ProviderError):
                await request
        if closing:
            await closing
        assert len(FakeNative.instances) == 1 and native.closed
        # A Run can still hold this Adapter after Runtime replaces its owner.
        with pytest.raises(ProviderError):
            await collect(client, MESSAGES, **first)
        assert not (await native_registry.probe())["connected"]
        assert len(FakeNative.instances) == 1
    finally:
        release.set()
        if not request.done():
            request.cancel()
        with contextlib.suppress(asyncio.CancelledError, ProviderError):
            await request
        if closing:
            await closing
        await native_registry.aclose()


@pytest.mark.asyncio
async def test_probe_reports_busy_without_replacing_native_login_or_parked_tools(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    try:
        await collect(client, MESSAGES, tools=TOOLS, **context)
        native = FakeNative.instances[0]
        result = await native_registry.probe()
        assert result["status"] == "busy"
        assert len(FakeNative.instances) == 1 and not native.closed
        assert native.info["connected"] and native.info["subscription"]
        assert not native.pending.waiting["tool-1"].done()
    finally:
        await native_registry.aclose()


@pytest.mark.asyncio
async def test_api_or_cloud_login_runs_but_never_probes_subscription_usage(
    native_registry: ClaudeAgentSessions,
) -> None:
    class BilledNative(FakeNative):
        @override
        async def start(self) -> dict:
            self.info["subscription"] = False
            return self.info

    registry = ClaudeAgentSessions(native_factory=BilledNative)  # type: ignore[arg-type]
    client = adapter(registry)
    try:
        parts = await collect(client, MESSAGES)
        assert parts[-1] == {"type": "finish", "reason": "stop"}
        assert [part for part in parts if part["type"] == "usage"][-1]["cost"] == {
            "amount_usd": None,
            "source": "unknown",
            "reason": "missing_billing",
            "billing_source": "api",
        }
        await registry.probe_usage()
        assert len(FakeNative.instances) == 2
        assert FakeNative.instances[-1].sent == [] and FakeNative.instances[-1].closed
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_tools", [False, True])
async def test_closing_the_stream_at_its_finish_releases_native_ownership(
    native_registry: ClaudeAgentSessions,
    with_tools: bool,
) -> None:
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    stream = client.stream(MESSAGES, model_id="opus", tools=TOOLS if with_tools else [], **context)
    try:
        async for delta in stream:
            if delta["type"] == "finish":
                break
        await stream.aclose()
        await client.aclose()
        assert FakeNative.instances[0].closed is with_tools
        if not with_tools:
            continued = MESSAGES + [
                {"role": "assistant", "content": "Done"},
                {"role": "user", "content": "Next"},
            ]
            next_client = adapter(native_registry)
            await collect(next_client, continued, **context)
            assert len(FakeNative.instances) == 1
            assert FakeNative.instances[0].sent[-1][0] == [{"type": "text", "text": "Next"}]
            await next_client.aclose()
    finally:
        await stream.aclose()
        await native_registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_tools", [False, True])
async def test_session_close_during_final_history_digest_cannot_publish_finish(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch, with_tools: bool
) -> None:
    client = adapter(native_registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    stopped = asyncio.Event()
    closing: asyncio.Task[None] | None = None
    remember = sessions_module.Entry.remember

    def abort(native: FakeNative) -> None:
        native.closed = True
        stopped.set()

    async def close_during_digest(
        entry: sessions_module.Entry,
        current: tuple[bytes, ...],
        state: StreamState,
        assistant_uuid: str | None,
        result_ids: tuple[str, ...],
    ) -> None:
        nonlocal closing
        closing = asyncio.create_task(
            native_registry.close_sessions({SessionAddress(None, "a", "s")})
        )
        await stopped.wait()
        await remember(entry, current, state, assistant_uuid, result_ids)

    monkeypatch.setattr(FakeNative, "abort", abort)
    monkeypatch.setattr(sessions_module.Entry, "remember", close_during_digest)
    parts = []
    try:
        async with asyncio.timeout(1):
            with pytest.raises(ProviderError, match="Session was closed"):
                async for delta in client.stream(
                    MESSAGES, model_id="opus", tools=TOOLS if with_tools else [], **context
                ):
                    parts.append(delta)
        assert not any(part["type"] == "finish" for part in parts)
        assert FakeNative.instances[-1].closed
    finally:
        if closing:
            await closing
        await native_registry.aclose()


@pytest.mark.asyncio
async def test_runtime_close_drains_independent_native_processes_in_parallel(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = adapter(native_registry)
    for session_id in ("first", "second"):
        await collect(
            client, MESSAGES, **client.request_context_kwargs(agent_id="a", session_id=session_id)
        )
    released = asyncio.Event()
    started: list[asyncio.Event] = []
    for native in FakeNative.instances:
        entered = asyncio.Event()
        started.append(entered)

        async def stop(native: FakeNative = native, entered: asyncio.Event = entered) -> None:
            entered.set()
            await released.wait()
            native.closed = True

        monkeypatch.setattr(native, "stop", stop)
    closing = asyncio.create_task(native_registry.aclose())
    try:
        async with asyncio.timeout(1):
            await asyncio.gather(*(entered.wait() for entered in started))
        assert not any(native.closed for native in FakeNative.instances)
    finally:
        released.set()
        await closing
    assert all(native.closed for native in FakeNative.instances)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_failure", [False, True])
async def test_concurrent_native_stop_and_cancelled_waiter_finish_one_disconnect(
    startup_failure: bool,
) -> None:
    from core.providers._claude_agent_sessions import NativeSession

    disconnect_started = asyncio.Event()
    release_disconnect = asyncio.Event()
    disconnected = asyncio.Event()
    interrupted = asyncio.Event()
    owners: list[Any] = []

    class Client:
        def __init__(self, options: Any) -> None:
            pass

        async def connect(self) -> None:
            owners.append(asyncio.current_task())
            if startup_failure:
                raise ProviderError("Synthetic startup failure", retryable=False)

        async def get_server_info(self) -> dict:
            return {
                "claude_code_version": "2.1.257",
                "account": {"subscriptionType": "Claude Max"},
                "models": [],
            }

        async def receive_messages(self) -> Any:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            while True:
                yield await queue.get()

        async def disconnect(self) -> None:
            assert asyncio.current_task() is owners[0]
            disconnect_started.set()
            try:
                await release_disconnect.wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
            disconnected.set()

    native = NativeSession(None, PendingTools([]), SimpleNamespace(ClaudeSDKClient=Client))
    if startup_failure:
        with pytest.raises(ProviderError):
            await native.start()
    else:
        await native.start()
    first = asyncio.create_task(native.stop())
    await disconnect_started.wait()
    second_started = asyncio.Event()

    async def stop_again() -> None:
        second_started.set()
        await native.stop()

    second = asyncio.create_task(stop_again())
    try:
        await second_started.wait()
        first.cancel()
    finally:
        release_disconnect.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        await native.stop()
    assert disconnected.is_set() and not interrupted.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "num_turns,outcome,overage,estimate,expected_tokens,expected_cost",
    [
        (1, "completed", True, 0.12, (12, 40), ("extra_usage", 0.12, True)),
        (1, "api_error", None, 0.12, (12, 40), ("subscription_unknown", None, None)),
        (1, "aborted_streaming", True, 0.12, (12, 40), ("extra_usage", None, None)),
        (1, "aborted_tools", None, 0.12, (12, 40), ("subscription_unknown", None, None)),
        (1, "refusal", False, 0.12, (12, 40), ("subscription", 0.0, None)),
        (2, "completed", True, 0.12, (10, 1), ("extra_usage", None, None)),
        (1, "completed", True, 0.0, (12, 40), ("extra_usage", None, None)),
        (1, "completed", False, 0.12, (12, 40), ("subscription", 0.0, None)),
        # overage "api": an API or cloud login, which reports no subscription windows.
        (1, "completed", "api", 0.12, (12, 40), ("api", 0.12, True)),
    ],
)
async def test_final_usage_completes_one_model_call_without_recounting_prior_tool_steps(
    native_registry: ClaudeAgentSessions,
    num_turns: int,
    outcome: str,
    overage: bool | str | None,
    estimate: float,
    expected_tokens: tuple[int, int],
    expected_cost: tuple[str, float | None, bool | None],
) -> None:
    from claude_agent_sdk import ResultMessage

    class FinalUsageNative(FakeNative):
        @override
        async def start(self) -> dict:
            self.info["subscription"] = overage != "api"
            return self.info

        @override
        async def answer(self) -> None:
            await self.response(
                "last", [TextBlock("Done")], {"input_tokens": 10, "output_tokens": 1}, "end_turn"
            )
            # The SDK keeps explicit active overage in raw, and exposes
            # enabled/available overage in its separate typed status.
            if overage != "api":
                await self.events.put(
                    record(
                        RateLimitEvent(
                            rate_limit_info=RateLimitInfo(
                                status="allowed",
                                overage_status="allowed",
                                raw={} if overage is None else {"isUsingOverage": overage},
                            ),
                            uuid="limit",
                            session_id="native",
                        )
                    )
                )
            await self.events.put(
                record(
                    ResultMessage(
                        subtype="success",
                        duration_ms=1,
                        duration_api_ms=1,
                        is_error=outcome in ("api_error", "refusal"),
                        stop_reason="refusal" if outcome == "refusal" else None,
                        terminal_reason="completed" if outcome == "refusal" else outcome,
                        num_turns=num_turns,
                        session_id="native",
                        total_cost_usd=estimate + 0.15 if len(self.sent) > 1 else estimate,
                        usage={"input_tokens": 12, "output_tokens": 40},
                    )
                )
            )

    registry = ClaudeAgentSessions(native_factory=FinalUsageNative)  # type: ignore[arg-type]
    try:
        client = adapter(registry)
        context = client.request_context_kwargs(
            agent_id="agent", session_id="session", session_generation_id="one"
        )
        if outcome in ("api_error", "aborted_streaming", "aborted_tools"):
            parts = []
            with pytest.raises(ProviderError) as failure:
                async for part in client.stream(MESSAGES, model_id="opus", **context):
                    parts.append(part)
            assert not failure.value.retryable
            assert not any(part["type"] == "finish" for part in parts)
            assert FakeNative.instances[-1].closed
        else:
            parts = await collect(client, MESSAGES, **context)
            reason = "content_filtered" if outcome == "refusal" else "stop"
            assert parts[-1] == {"type": "finish", "reason": reason}
        usage = [part for part in parts if part["type"] == "usage"][-1]
        cost = usage["cost"]
        assert (usage["input_tokens"], usage["output_tokens"]) == expected_tokens
        assert (cost["billing_source"], cost["amount_usd"], cost.get("estimated")) == expected_cost
        assert "reported_cost_usd" not in usage
        if cost.get("estimated"):
            # A second Result can have num_turns=1 even though its total is cumulative.
            second = await collect(
                client,
                MESSAGES
                + [
                    {"role": "assistant", "content": "Done"},
                    {"role": "user", "content": "Continue"},
                ],
                **context,
            )
            assert len(FakeNative.instances) == 1
            latest = [part for part in second if part["type"] == "usage"][-1]
            assert latest["cost"]["billing_source"] == cost["billing_source"]
            assert latest["cost"]["estimated"] is True
            assert latest["cost"]["amount_usd"] == pytest.approx(0.15)
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary,expected",
    [
        ("missing", (None, None, 0.15)),
        ("reset", (None, 0.15, 0.15)),
        ("new_session", (None, 0.15, 0.15)),
        ("decreasing", (None, None, 0.15)),
        ("retry", (None, 0.15, 0.15)),
        ("interrupted", (None, None, 0.15)),
        ("tools", (None, 0.15, 0.15)),
    ],
)
async def test_sdk_estimates_require_adjacent_comparable_result_boundaries(
    native_registry: ClaudeAgentSessions,
    boundary: str,
    expected: tuple[float | None, ...],
) -> None:
    from claude_agent_sdk.types import ConversationResetMessage

    class CostSequence(FakeNative):
        @override
        async def send(self, blocks: list[dict], *, priority: bool = False) -> None:
            self.sent.append((blocks, priority))
            if boundary != "tools" or len(self.sent) != 2:
                await self.answer()
                return
            call_id = "tool-cost"
            future = self.pending.expect(call_id, "echo")
            await self.response(
                "parked",
                [ToolUseBlock(call_id, "mcp__vbot__echo", {"count": 2})],
                {"input_tokens": 10, "output_tokens": 3},
                "tool_use",
            )

            async def answer_after_tool() -> None:
                await future
                await self.answer()

            self.waiter = asyncio.create_task(answer_after_tool())

        @override
        async def answer(self) -> None:
            count = sum(len(native.sent) for native in self.instances)
            if boundary == "reset" and count == 2:
                await self.events.put(record(ConversationResetMessage("new", "reset", "native")))
            await self.response(
                "answer",
                [TextBlock("Done")],
                {"input_tokens": 10, "output_tokens": 3},
                "end_turn",
            )
            await self.events.put(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"status": "allowed", "isUsingOverage": True},
                }
            )
            # Only the second step exercises each gap. In the interruption case
            # the registry starts a new process to restore the previous context.
            session_id = "new-native" if boundary == "new_session" and count >= 2 else "native"
            total: float | None = (0.12, 0.27, 0.42, 0.57)[count - 1]
            if count == 2:
                match boundary:
                    case "missing":
                        total = None
                    case "decreasing":
                        total = 0.03
                    case "retry":
                        await self.events.put(
                            {"type": "system", "subtype": "api_retry", "error_status": 529}
                        )
                    case "interrupted":
                        await self.events.put(ProviderError("Interrupted", retryable=False))
                        return
            await self.events.put(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "num_turns": 1,
                    "session_id": session_id,
                    "total_cost_usd": total,
                }
            )

    registry = ClaudeAgentSessions(native_factory=CostSequence)  # type: ignore[arg-type]
    client = adapter(registry)
    context = client.request_context_kwargs(
        agent_id="agent", session_id="session", session_generation_id="one"
    )
    messages = copy.deepcopy(MESSAGES)
    tools = TOOLS if boundary == "tools" else []
    try:
        for index, amount in enumerate((0.12, *expected), start=1):
            if boundary == "interrupted" and index == 2:
                with pytest.raises(ProviderError, match="Interrupted"):
                    await collect(client, messages, **context)
                continue
            parts = await collect(client, messages, tools=tools, **context)
            if boundary == "tools" and index == 2:
                assert parts[-1] == {"type": "finish", "reason": "tool_calls"}
                messages.extend(
                    [
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "tool-cost", "name": "echo", "arguments": {"count": 2}}
                            ],
                        },
                        {"role": "tool", "tool_call_id": "tool-cost", "content": "masked result"},
                    ]
                )
                parts = await collect(client, messages, tools=tools, **context)
            cost = [part["cost"] for part in parts if part.get("cost")][-1]
            assert cost["billing_source"] == "extra_usage"
            if amount is None:
                assert cost["amount_usd"] is None
            else:
                assert cost["estimated"] is True
                assert cost["amount_usd"] == pytest.approx(amount)
            messages.extend(
                [{"role": "assistant", "content": "Done"}, {"role": "user", "content": "More"}]
            )
        assert len(FakeNative.instances) == (2 if boundary == "interrupted" else 1)
    finally:
        await registry.aclose()


@pytest.mark.parametrize(
    "initial,later,expected",
    [
        ({"thinking_tokens": 8}, {"thinking_tokens": 2}, 8),
        ({"thinking_tokens": 1_000_000_001}, {"thinking_tokens": 2}, 2),
        ({"thinking_tokens": 8}, {"thinking_tokens": 1_000_000_001}, 8),
        (1, {"thinking_tokens": 2}, 2),
        ({"thinking_tokens": 8}, 1, 8),
    ],
)
def test_repeated_reasoning_usage_snapshots_cannot_reduce_measured_consumption(
    initial: object, later: object, expected: int
) -> None:
    state = StreamState({}, subscription=True)
    state.consume(
        record(
            AssistantMessage(
                content=[TextBlock("Done")],
                model="opus",
                message_id="last",
                usage={
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "output_tokens_details": initial,
                },
            )
        )
    )
    state.consume(
        record(
            AssistantMessage(
                content=[],
                model="opus",
                message_id="last",
                usage={"output_tokens_details": later},
            )
        )
    )
    assert state.usage["output_tokens"] == 20
    assert state.usage["reasoning_tokens"] == expected


@pytest.mark.parametrize(
    ("latest_status", "reset_fields", "has_reset"),
    [
        ("allowed", {"resets_at": 1_792_800_000}, False),
        ("allowed_warning", {"resets_at": 1_792_800_000_000}, False),
        ("rejected", {"resets_at": 1_792_800_000}, True),
        ("rejected", {"resetsAt": 1_792_800_000_000}, True),
        ("rejected", {"resetsAt": "invalid"}, False),
        ("rejected", {}, False),
    ],
)
def test_only_the_latest_rejected_usage_window_supplies_a_limit_reset(
    latest_status: str, reset_fields: dict[str, Any], has_reset: bool
) -> None:
    zone = timezone(timedelta(hours=2), "CEST")
    state = StreamState({}, subscription=True, display_timezone=zone)
    for status in ("rejected", latest_status):
        parts = state.consume(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": status,
                    "rate_limit_type": "seven_day",
                    **reset_fields,
                },
            }
        )
    if latest_status == "allowed_warning":
        [warning] = parts
        assert warning["type"] == "usage_limit_warning"
        assert warning["window"] == "seven_day" and warning["resets_at"].endswith("+00:00")
    else:
        assert not parts
    # Warnings alone do not end a request, including rejected base allowance
    # when native extra usage permits it. Only a terminal error classifies it.
    with pytest.raises(ProviderUsageLimitError) as failure:
        state.consume(
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429}
        )
    reset = failure.value.resets_at
    assert (reset is not None) is has_reset
    if reset is not None:
        assert reset.timestamp() == 1_792_800_000
        assert f"{reset.astimezone(zone):%Y-%m-%d %H:%M %Z}" in str(failure.value)
    assert not failure.value.retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("native_name", ["Bash", "mcp__vbot__not_offered"])
async def test_unoffered_calls_are_denied_natively_and_can_recover_without_vbot_dispatch(
    native_registry: ClaudeAgentSessions, native_name: str
) -> None:
    class RecoveringNative(FakeNative):
        @override
        async def send(self, blocks: list[dict], *, priority: bool = False) -> None:
            denial = await self.pending.before(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_use_id": "unknown",
                    "tool_name": native_name,
                },
                None,
                None,
            )
            assert denial["hookSpecificOutput"]["permissionDecision"] == "deny"
            await self.response(
                "guess",
                [ToolUseBlock("unknown", native_name, {})],
                {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 999_999_998},
                "tool_use",
            )
            await self.answer()

    registry = ClaudeAgentSessions(native_factory=RecoveringNative)  # type: ignore[arg-type]
    try:
        parts = await collect(adapter(registry), MESSAGES)
        assert parts[-1] == {"type": "finish", "reason": "stop"}
        assert not any(part["type"] == "tool_call_delta" for part in parts)
        assert any(part["type"] == "model_progress" for part in parts)
        assert [part["text"] for part in parts if part["type"] == "content_delta"] == ["Done"]
        usage = [part for part in parts if part["type"] == "usage"][-1]
        assert usage["input_tokens"] == 27 and usage["output_tokens"] == 1_000_000_002
        assert usage["cache_read_tokens"] == 5
        assert usage["last_request_usage"]["input_tokens"] == 12
        assert "cache_read_tokens" not in usage["last_request_usage"]
        assert usage["last_request_usage"]["output_tokens"] == 4
        # A change of native API message clears the last physical snapshot even
        # when the new response initially supplies no Usage counters.
        assert any(part.get("last_request_usage") == {} for part in parts)
        assert usage["request_token_parts"] == {"output_tokens": [999_999_998, 4]}
        assert not FakeNative.instances[-1].pending.waiting
    finally:
        await registry.aclose()
