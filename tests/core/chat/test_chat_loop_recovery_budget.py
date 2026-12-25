"""Recovery regressions through real Run progression and durable Session history."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast, override

import httpx
import pytest
import respx

from core.attachments import AttachmentStore
from core.chat.block_resolver import ContentBlockResolver
from core.chat.streaming import StreamingDeltaError, StreamingProgressTimeoutError
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
)
from core.runs import (
    MODEL_FALLBACK_ACTIVATED_EVENT,
    PROVIDER_REQUEST_STATUS_EVENT,
    RunCancelledError,
    RunInterruptedError,
    RunStatus,
)
from core.tools import ToolRegistry, tool_success
from core.utils.retry import retry_async
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
    history,
    last_run,
    session_address,
)
from tests.core.providers.openai_test_support import (
    PLATFORM_RESPONSES_URL,
    codex_sse_response,
    platform_adapter,
)


def stream(text="Done", outcome="stop", *, reasoning=False):
    return [
        {"type": "reasoning_delta" if reasoning else "content_delta", "text": text},
        {"type": "finish", "reason": outcome},
    ]


@pytest.mark.asyncio
async def test_ninth_attempt_can_complete_without_a_fallback(tmp_path):
    failures = [NetworkError("temporarily unavailable")] * 8
    adapter = StubAdapter([], stream_responses=[*failures, stream("Recovered")])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert result.content == "Recovered"
    assert len(adapter.stream_requests) == 9
    assert last_run(runtime, "test").status == RunStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning", [False, True])
async def test_truncated_response_continues_from_durable_partial(tmp_path, reasoning):
    adapter = StubAdapter(
        [],
        stream_responses=[
            stream("Partial", "output_truncated", reasoning=reasoning),
            stream("Finished"),
        ],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    result = await build_chat_loop(runtime).send("coder", "Finish", session_id="test")
    requests = adapter.stream_requests
    assert result.content == "Finished"
    assert len(requests) == 2
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    partial = next(message for message in history if message.role == "assistant")
    assert partial.interrupted
    assert history[-1].status == "completed"
    if not reasoning:
        assert any(message.get("content") == "Partial" for message in requests[1]["messages"])


@pytest.mark.asyncio
async def test_empty_stop_retries_without_persisting_empty_assistant(tmp_path):
    adapter = StubAdapter([], stream_responses=[[{"type": "finish", "reason": "stop"}], stream()])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert result.content == "Done"
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    assert [m.role for m in history] == ["user", "assistant", "run_summary"]
    assert len(adapter.stream_requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderAuthError("invalid credential"),
        None,
        {"type": "usage", "input_tokens": -1},
        {"type": "reasoning_delta", "text": "invalid", "summary_index": 2, "summary_text": "bad"},
    ],
    ids=["auth", "invalid-delta", "invalid-usage", "invalid-summary"],
)
async def test_fatal_after_text_preserves_partial_without_another_request(tmp_path, error):
    adapter = StubAdapter(
        [], stream_responses=[[{"type": "content_delta", "text": "Partial"}, error]]
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    expected = ProviderAuthError if isinstance(error, ProviderAuthError) else StreamingDeltaError
    with pytest.raises(expected) as raised:
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    if isinstance(error, ProviderAuthError):
        assert isinstance(raised.value, ProviderAuthError)
        assert (raised.value.args, str(raised.value)) == (error.args, str(error))
        assert raised.value.retryable is False
    assert raised.value.__cause__ is None
    assert len(adapter.stream_requests) == 1
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    assert history[1].content == "Partial"
    assert history[1].reasoning is None
    assert history[1].interrupted
    assert history[1].interruption_cause == "provider"
    assert history[-1].status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["network", "progress", "provider", "reasoning", "empty"])
async def test_exhausted_recovery_reaches_configured_backup(tmp_path, failure):
    errors = {
        "network": lambda: NetworkError("unavailable"),
        "progress": lambda: StreamingProgressTimeoutError("unavailable"),
        # Only rate limits skip same-Model recovery; other retryable failures spend it.
        "provider": lambda: ProviderError("provider overloaded", retryable=True),
    }
    failed = (
        [errors[failure]() for _ in range(9)]
        if failure in errors
        else [stream("thinking", reasoning=True)] * 9
        if failure == "reasoning"
        else [[{"type": "finish", "reason": "stop"}]] * 9
    )
    adapter = StubAdapter([], stream_responses=failed)
    backup = StubAdapter([], stream_responses=[stream("Recovered")])
    agent = StubAgent(
        id="coder", model="openai/test", fallback_models=["anthropic/backup::api-key"]
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapter,
        adapters_by_connection={"openai:api-key": adapter, "anthropic:api-key": backup},
        provider_ids={"openai", "anthropic"},
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert (result.content, result.model) == ("Recovered", "anthropic/backup::api-key")
    # A route with a fallback behind it hands over sooner, and after two hangs.
    assert len(adapter.stream_requests) == (2 if failure == "progress" else 7)
    assert len(backup.stream_requests) == 1
    run = last_run(runtime, "test")
    events = await runtime.timelines.events(run)
    assert run.status == RunStatus.COMPLETED
    assert [event.type for event in events if event.type == MODEL_FALLBACK_ACTIVATED_EVENT] == [
        MODEL_FALLBACK_ACTIVATED_EVENT
    ]
    assistants = [m for m in history(runtime, "test") if m.role == "assistant"]
    assert [m.model for m in assistants if not m.interrupted] == ["anthropic/backup::api-key"]


@pytest.mark.asyncio
async def test_exhausted_reasoning_only_restarts_keep_only_the_final_attempt_checkpoint(tmp_path):
    adapter = StubAdapter(
        [],
        stream_responses=[
            [{"type": "reasoning_delta", "text": f"Attempt {attempt}"}, NetworkError("drop")]
            for attempt in range(1, 10)
        ],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    with pytest.raises(RunInterruptedError, match="network"):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert len(adapter.stream_requests) == 9
    assert last_run(runtime, "test").status == RunStatus.INTERRUPTED
    messages = history(runtime, "test")
    assert [m.role for m in messages] == ["user", "assistant", "run_summary"]
    assert (messages[1].reasoning, messages[1].interrupted) == ("Attempt 9", True)
    assert (messages[-1].status, messages[-1].completion_reason) == ("interrupted", "network")


@pytest.mark.asyncio
async def test_establishment_and_stream_retries_do_not_multiply(tmp_path):
    class FailingAdapter(StubAdapter):
        attempts = 0

        async def fail(self):
            self.attempts += 1
            raise ProviderError("503", retryable=True)

        @override
        async def stream(self, *args, **kwargs):
            await retry_async(self.fail)
            yield {}

    adapter = FailingAdapter([])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    with pytest.raises(ProviderError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert adapter.attempts == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["recover", "exhaust", "cancel"])
async def test_openai_http_500_uses_run_recovery_without_replaying_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recovery_waits: list[float],
    outcome: str,
) -> None:
    adapter = platform_adapter(responses_transport="sse")
    tool_calls: list[object] = []
    tools = ToolRegistry()

    def probe(_context: Any, arguments: Any) -> Any:
        tool_calls.append(arguments)
        return tool_success({})

    tools.register(
        "probe",
        "Probe",
        {"type": "object"},
        probe,
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.6-terra", allowed_tools=["probe"]),
        adapter=cast(Any, adapter),
        tools=tools,
    )
    runtime.chat_sessions.create("coder", session_id="test")
    requests: list[httpx.Request] = []
    retrying = asyncio.Event()

    async def wait_for_cancel(_delay: float) -> None:
        retrying.set()
        await asyncio.Event().wait()

    if outcome == "cancel":
        monkeypatch.setattr("core.chat.recovery._sleep", wait_for_cancel)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return codex_sse_response(
                {
                    "id": "response-tool",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "item-probe",
                            "call_id": "call-probe",
                            "name": "probe",
                            "arguments": "{}",
                        }
                    ],
                }
            )
        if outcome == "recover" and len(requests) == 3:
            return codex_sse_response(
                {
                    "id": "response-answer",
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "Done"}]}
                    ],
                }
            )
        return httpx.Response(500, text="test-server-error", headers={"Retry-After": "1"})

    try:
        with respx.mock:
            respx.post(PLATFORM_RESPONSES_URL).mock(side_effect=respond)
            loop = build_chat_loop(runtime)
            if outcome == "cancel":
                run = await loop.start_run("coder", "Work", session_id="test")
                await retrying.wait()
                run.request_cancel(reason="user")
                with pytest.raises(RunCancelledError):
                    await run.wait()
                assert len(requests) == 2
            elif outcome == "exhaust":
                with pytest.raises(ProviderError) as caught:
                    await loop.send("coder", "Work", session_id="test")
                assert caught.value.status_code == 500 and caught.value.retryable
                assert len(requests) == 10  # One completed Tool step, then nine attempts.
                assert len(recovery_waits) == 8
            else:
                result = await loop.send("coder", "Work", session_id="test")
                assert result.content == "Done"
                assert len(requests) == 3
                assert len(recovery_waits) == 1 and recovery_waits[0] >= 1
        assert len(tool_calls) == 1
        assert len([message for message in history(runtime, "test") if message.role == "tool"]) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_restarts_and_partial_continuations_share_the_same_budget(tmp_path):
    adapter = StubAdapter(
        [],
        stream_responses=[
            NetworkError("first"),
            [{"type": "content_delta", "text": "Partial"}, NetworkError("second")],
            *[stream("thinking", reasoning=True)] * 7,
        ],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    with pytest.raises(RunInterruptedError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert len(adapter.stream_requests) == 9
    assert last_run(runtime, "test").status == RunStatus.INTERRUPTED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partial", "fallback"),
    [("none", False), ("answer", False), ("answer", True), ("tool", True)],
)
async def test_in_band_rate_limit_waits_only_on_last_route(
    tmp_path, recovery_waits, partial, fallback
):
    error = ProviderRateLimitError("limited")
    error.retry_after = 60
    output = [{"type": "content_delta", "text": "Partial"}] if partial != "none" else []
    tools = ToolRegistry()
    calls = []
    if partial == "tool":
        tools.register(
            "probe",
            "Probe",
            {"type": "object"},
            lambda context, args: calls.append(args) or tool_success({}),
        )
        output.extend(
            [
                {
                    "type": "tool_call_delta",
                    "id": "call",
                    "name_delta": "probe",
                    "arguments_delta": "{}",
                },
                {"type": "tool_call_done", "id": "call"},
            ]
        )
    adapter = StubAdapter([], stream_responses=[[*output, error], stream()])
    backup = StubAdapter([], stream_responses=[stream("Recovered")])
    agent = StubAgent(
        id="coder",
        model="openai/test",
        fallback_models=["anthropic/backup::api-key"] if fallback else [],
        allowed_tools=["probe"],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapter,
        tools=tools,
        adapters_by_connection={"openai:api-key": adapter, "anthropic:api-key": backup},
        provider_ids={"openai", "anthropic"},
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    if fallback:
        assert not recovery_waits
        assert result.content == "Recovered"
        assert len(adapter.stream_requests) == len(backup.stream_requests) == 1
        messages = backup.stream_requests[0]["messages"]
        assert [m["content"] for m in messages if m["role"] == "assistant"] == ["Partial"]
        if partial == "tool":
            assert calls == [{}]
            assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["call"]
    else:
        assert result.content == "Done"
        assert len(recovery_waits) == 1
        assert recovery_waits[0] >= 60


@pytest.mark.asyncio
async def test_truncated_tools_never_execute_and_cannot_reset_budget(tmp_path):
    calls = []
    tools = ToolRegistry()
    tools.register(
        "probe",
        "Probe",
        {"type": "object"},
        lambda context, args: calls.append(args) or tool_success({}),
    )
    adapter = StubAdapter(
        [
            {
                "terminal_outcome": "output_truncated",
                "tool_calls": [{"id": f"call_{i}", "name": "probe", "arguments": {"different": i}}],
            }
            for i in range(9)
        ]
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/test", allowed_tools=["*"]),
        adapter=adapter,
        tools=tools,
    )
    with pytest.raises(RunInterruptedError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert calls == []
    assert len(adapter.requests) == 9
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    assert len([message for message in history if message.role == "tool"]) == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_each_route_of_the_chain_recovers_with_its_own_patience(tmp_path, fallback):
    adapters = [StubAdapter([], stream_responses=[NetworkError("offline")] * 9) for _ in range(3)]
    agent = StubAgent(
        id="coder",
        model="openai/test",
        fallback_models=["anthropic/backup::api-key", "third/last::api-key"] if fallback else [],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapters[0],
        adapters_by_connection=dict(
            zip(("openai:api-key", "anthropic:api-key", "third:api-key"), adapters, strict=True)
        ),
        provider_ids={"openai", "anthropic", "third"},
    )
    with pytest.raises(RunInterruptedError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert [len(adapter.stream_requests) for adapter in adapters] == (
        [7, 7, 9] if fallback else [9, 0, 0]
    )
    run = last_run(runtime, "test")
    events = await runtime.timelines.events(run)
    retry_status = [
        event.payload
        for event in events
        if event.type == PROVIDER_REQUEST_STATUS_EVENT
        and event.payload.get("state") == "retrying"
        and "attempt" in event.payload
    ]
    routes = (
        [("openai/test::api-key", 7), ("anthropic/backup::api-key", 7), ("third/last::api-key", 9)]
        if fallback
        else [("openai/test::api-key", 9)]
    )
    assert [
        (status["model"], status["attempt"], status["max_attempts"]) for status in retry_status
    ] == [(route, attempt, limit) for route, limit in routes for attempt in range(2, limit + 1)]
    messages = history(runtime, "test")
    assert [m.role for m in messages] == [
        "user",
        *(["note", "note"] if fallback else []),
        "run_summary",
    ]
    assert messages[-1].status == "interrupted"


@pytest.mark.asyncio
async def test_completed_tool_boundaries_allow_long_runs_without_repeating_effects(tmp_path):
    effects = []
    tools = ToolRegistry()

    async def probe(context, arguments):
        effects.append(arguments["step"])
        return tool_success({"completed": arguments["step"]})

    tools.register(
        "probe",
        "Probe",
        {
            "type": "object",
            "properties": {"step": {"type": "integer"}},
            "required": ["step"],
            "additionalProperties": False,
        },
        probe,
    )
    responses = []
    for i in range(4):
        responses.extend(
            [
                NetworkError("temporary"),
                {"tool_calls": [{"id": f"call_{i}", "name": "probe", "arguments": {"step": i}}]},
            ]
        )
    responses.extend([NetworkError("last transient"), {"content": "Done"}])
    adapter = StubAdapter(responses)
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/test", allowed_tools=["*"]),
        adapter=adapter,
        tools=tools,
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert result.content == "Done"
    assert len(adapter.requests) == 10
    assert effects == [0, 1, 2, 3]
    assert [m["tool_call_id"] for m in adapter.requests[-1]["messages"] if m["role"] == "tool"] == [
        f"call_{i}" for i in range(4)
    ]


@pytest.mark.asyncio
async def test_cancel_during_backoff_stops_before_next_provider_request(tmp_path, monkeypatch):
    backoff_waits: list[float] = []
    waiting = asyncio.Event()

    async def wait_out_backoff(delay: float) -> None:
        # The backoff never elapses here; only the Run's cancellation ends it.
        backoff_waits.append(delay)
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("core.chat.recovery._sleep", wait_out_backoff)
    monkeypatch.setattr("core.chat.recovery.compute_retry_delay", lambda *a, **kw: (60, True))
    adapter = StubAdapter([], stream_responses=[NetworkError("offline")])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    runtime.chat_sessions.create("coder", session_id="test")
    run = await build_chat_loop(runtime).start_run("coder", "Work", session_id="test")
    await waiting.wait()
    assert backoff_waits == [60]
    assert any(
        event.type == PROVIDER_REQUEST_STATUS_EVENT and event.payload.get("delay_seconds") == 60
        for event in run.events
    )
    run.request_cancel(reason="user")
    with pytest.raises(RunCancelledError):
        await run.wait()
    assert run.status == RunStatus.CANCELLED
    assert len(adapter.stream_requests) == 1


@pytest.mark.asyncio
async def test_whitespace_only_exhaustion_does_not_create_empty_assistant(tmp_path):
    adapter = StubAdapter([], stream_responses=[stream(" \n")] * 9)
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    with pytest.raises(ProviderError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert len(adapter.stream_requests) == 9
    assert not any(
        m.role == "assistant"
        for m in runtime.chat_sessions.get(session_address("coder", "test")).load()
    )


@pytest.mark.asyncio
async def test_inline_reasoning_only_stream_requests_missing_visible_answer(tmp_path):
    adapter = StubAdapter([], stream_responses=[stream("<think>Working</think>"), stream()])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/test"), adapter=adapter
    )
    result = await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert result.content == "Done"
    assert len(adapter.stream_requests) == 2


@pytest.mark.asyncio
async def test_deadline_preserves_partial_and_hands_over_to_the_next_route(tmp_path, monkeypatch):
    monkeypatch.setattr("core.chat.recovery.RECOVERY_TIMEOUT_SECONDS", 0.3)
    # The retry must fit the short window so the deadline expires mid-stream.
    monkeypatch.setattr("core.chat.recovery.compute_retry_delay", lambda *a, **kw: (0, False))
    closed = asyncio.Event()

    class StallingAdapter(StubAdapter):
        attempts = 0

        @override
        async def stream(self, *args, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise NetworkError("first failure")
            try:
                yield {"type": "content_delta", "text": "Partial"}
                await asyncio.Event().wait()
            finally:
                closed.set()

    adapter = StallingAdapter([])
    backup = StubAdapter([], stream_responses=[stream("Recovered")])
    agent = StubAgent(
        id="coder", model="openai/test", fallback_models=["anthropic/backup::api-key"]
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapter,
        adapters_by_connection={"anthropic:api-key": backup},
        provider_ids={"openai", "anthropic"},
    )
    result = await asyncio.wait_for(
        build_chat_loop(runtime).send("coder", "Work", session_id="test"), 5
    )
    assert (result.content, result.model) == ("Recovered", "anthropic/backup::api-key")
    assert closed.is_set()
    assert adapter.attempts == 2
    assert len(backup.stream_requests) == 1
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    assert (history[1].content, history[1].interrupted) == ("Partial", True)
    assert history[-1].status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("backup", [False, True])
async def test_partial_result_survives_exhaustion_before_further_output(
    tmp_path, monkeypatch, backup
):
    if not backup:
        # The first partial is saved, but the server's delay cannot fit the
        # remaining recovery window, so no second operation may start.
        monkeypatch.setattr("core.chat.recovery.compute_retry_delay", lambda *a, **kw: (1801, True))
    adapter = StubAdapter(
        [],
        stream_responses=[
            [{"type": "content_delta", "text": "Partial"}, NetworkError("dropped")],
            *[NetworkError("offline")] * 8,
        ],
    )
    secondary = StubAdapter([], stream_responses=[NetworkError("offline")] * 9)
    agent = StubAgent(
        id="coder",
        model="openai/test",
        fallback_models=["anthropic/backup::api-key"] if backup else [],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapter,
        adapters_by_connection={"anthropic:api-key": secondary},
        provider_ids={"openai", "anthropic"},
    )
    with pytest.raises(RunInterruptedError) as raised:
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    assert raised.value.result.content == "Partial"
    assert len(adapter.stream_requests) == (7 if backup else 1)
    assert len(secondary.stream_requests) == (9 if backup else 0)


@pytest.mark.asyncio
async def test_interrupted_result_includes_fragments_from_all_fallback_routes(tmp_path):
    def fragments(text):
        return [[{"type": "content_delta", "text": part}, NetworkError("dropped")] for part in text]

    (tmp_path / "report.txt").write_text("first version")
    first = [*"abcdef", "\nReport: "]
    second = ["attach:report.txt", " i", *"jklmnop"]
    primary = StubAdapter([], stream_responses=fragments(first))
    secondary = StubAdapter([], stream_responses=fragments(second))
    agent = StubAgent(
        id="coder",
        model="openai/test",
        fallback_models=["anthropic/backup::api-key"],
        workspace=tmp_path,
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=primary,
        adapters_by_connection={"anthropic:api-key": secondary},
        provider_ids={"openai", "anthropic"},
    )
    resolver = ContentBlockResolver(AttachmentStore(tmp_path / "data"))
    with pytest.raises(RunInterruptedError) as raised:
        await build_chat_loop(runtime, attachment_resolver=resolver).send(
            "coder", "Work", session_id="test"
        )
    assert raised.value.result.content == "".join(first + second)
    history = runtime.chat_sessions.get(session_address("coder", "test")).load()
    assert [m.content for m in history if m.role == "assistant"] == first + second
    [original] = [ref for m in history for ref in m.output_files or []]
    [combined] = raised.value.result.output_files
    assert combined.attachment_id == original.attachment_id and combined.attachment_id
    assert (combined.line_index, combined.start_index) == (1, len("Report: "))


@pytest.mark.asyncio
async def test_interrupted_result_excludes_fragments_of_completed_steps(tmp_path):
    tools = ToolRegistry()
    tools.register("probe", "Probe", {"type": "object"}, lambda context, args: tool_success({}))
    adapter = StubAdapter(
        [],
        stream_responses=[
            [{"type": "content_delta", "text": "PART-A"}, NetworkError("dropped")],
            # The continuation completes that step with a Tool Call.
            [
                {"type": "content_delta", "text": "TOOL-PREAMBLE-B"},
                {
                    "type": "tool_call_delta",
                    "slot": 0,
                    "id": "call_probe",
                    "name_delta": "probe",
                    "arguments_delta": "{}",
                },
                {"type": "finish", "reason": "tool_calls"},
            ],
            *[NetworkError("offline") for _ in range(9)],
        ],
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/test", allowed_tools=["probe"]),
        adapter=adapter,
        tools=tools,
    )
    with pytest.raises(RunInterruptedError) as raised:
        await build_chat_loop(runtime).send("coder", "Work", session_id="test")
    # The unfinished step after the Tool Result produced no output of its own.
    assert raised.value.result is None
    assert last_run(runtime, "test").status == RunStatus.INTERRUPTED
