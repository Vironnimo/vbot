"""Cancelling a Run while its Model step is in flight: what stays durable and how the Run
ends."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from threading import get_ident
from typing import Any, override
from unittest.mock import AsyncMock

import pytest

from core.chat.messages import ChatMessage
from core.providers.errors import NetworkError
from core.providers.reasoning import REASONING_REPLAY_FULL_HISTORY
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    MODEL_STEP_USAGE_EVENT,
    RunCancelledError,
    RunStatus,
)
from core.sessions import ChatSession
from tests.core.chat.chat_loop_streaming_test_support import JsonObject, stream_runtime
from tests.core.chat.chat_loop_support import (
    BlockingReasoningStreamingStubAdapter,
    BlockingStreamingStubAdapter,
    MidStreamCancelledStubAdapter,
    PolicyStubAdapter,
    SilentBlockingStreamingStubAdapter,
    StubAdapter,
    build_chat_loop,
    event_types,
    history,
    persisted_roles,
    session_address,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder


class CompletedStreamingStubAdapter(StubAdapter):
    """Finish a visible stream, then let the test choose its cancellation boundary."""

    def __init__(
        self,
        *,
        deltas: list[JsonObject] | None = None,
        finish_reason: str = "stop",
        final_answer: str | None = None,
    ) -> None:
        super().__init__([])
        self.finish_emitted = asyncio.Event()
        self.release_stream = asyncio.Event()
        self.closed = False
        self.deltas = deltas or [{"type": "content_delta", "text": "Complete answer"}]
        self.finish_reason = finish_reason
        self.final_answer = final_answer

    @override
    async def stream(
        self,
        messages: list[JsonObject],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> Any:
        del messages, model_id, kwargs
        for delta in self.deltas:
            yield delta
        yield {"type": "finish", "reason": self.finish_reason, "final_answer": self.final_answer}
        self.finish_emitted.set()
        await self.release_stream.wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finish_case", ["unfinished", "truncated", "tool_calls", "reasoning_phase"]
)
async def test_user_cancel_after_visible_stream_closes_the_adapter_and_keeps_the_partial(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    finish_case: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger="vbot.runs")
    if finish_case == "unfinished":
        adapter: Any = BlockingStreamingStubAdapter()
        cancellation_boundary = adapter.stream_started
    else:
        deltas: list[JsonObject] = [{"type": "content_delta", "text": "before"}]
        if finish_case == "tool_calls":
            deltas.append(
                {
                    "type": "tool_call_delta",
                    "index": 0,
                    "id": "call-unexecuted",
                    "name": "write",
                    "arguments_delta": '{"path":"unused"}',
                }
            )
        elif finish_case == "reasoning_phase":
            deltas.append({"type": "reasoning_delta", "text": "Unfinished thinking"})
        adapter = CompletedStreamingStubAdapter(
            deltas=deltas,
            finish_reason="output_truncated" if finish_case == "truncated" else "stop",
        )
        cancellation_boundary = adapter.finish_emitted
    adapter.aclose = AsyncMock(wraps=adapter.aclose)
    runtime = stream_runtime(tmp_path, adapter)
    runtime.chat_sessions.create("coder", session_id="session-one")

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await cancellation_boundary.wait()
    run.request_cancel(reason="user")
    await asyncio.sleep(0)

    # A user cancel mid visible stream still ends as cancelled, never reclassified
    # as a transient error or a completed Run.
    with pytest.raises(RunCancelledError):
        await run.wait()

    messages = history(runtime)
    adapter.aclose.assert_awaited_once()
    assert adapter.closed is True
    assert run.status == RunStatus.CANCELLED
    [terminal_log] = [
        record
        for record in caplog.records
        if record.name == "vbot.runs" and f"run={run.id}" in record.getMessage()
    ]
    assert terminal_log.levelno == logging.INFO
    assert "reason=user" in terminal_log.getMessage()
    # The already-shown partial answer is preserved as an interrupted turn
    # (GLOSSARY -> Cancel); the never-released late delta stays suppressed.
    assert persisted_roles(messages) == ["user", "assistant"]
    assert (messages[1].content, messages[1].interrupted) == ("before", True)
    assert messages[1].interruption_cause == "user"
    assert messages[1].tool_calls is None
    assert run.tool_call_count == 0
    assert (
        runtime.chat_sessions.get(session_address("coder", run.session_id))
        .tool_invocations_since()
        .invocations
        == ()
    )
    assert messages[-1].role == "run_summary"
    assert (messages[-1].status, messages[-1].completion_reason) == ("cancelled", "user")
    expected_events = [
        "run_started",
        "user_message_persisted",
        ASSISTANT_OUTPUT_DELTA_EVENT,
        *(["reasoning"] if finish_case == "reasoning_phase" else []),
        "assistant_output",
        MODEL_STEP_USAGE_EVENT,
        "run_cancelled",
    ]
    assert [
        event
        for event in await event_types(runtime, run)
        if event not in {"tool_call_delta", "reasoning_delta"}
    ] == expected_events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_boundary", ["stream_close", "final_snapshot", "consumer_close", "persistence", "append"]
)
async def test_user_cancel_after_complete_stream_preserves_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_boundary: str,
) -> None:
    adapter = (
        CompletedStreamingStubAdapter(
            deltas=[{"type": "reasoning_delta", "text": "Thinking"}],
            final_answer="Complete answer",
        )
        if cancel_boundary == "final_snapshot"
        else CompletedStreamingStubAdapter()
    )
    closing = asyncio.Event()
    release_close = asyncio.Event()
    if cancel_boundary == "consumer_close":
        original_stream = adapter.stream

        class ClosingSource:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.source = original_stream(*args, **kwargs)

            def __aiter__(self) -> ClosingSource:
                return self

            async def __anext__(self) -> JsonObject:
                return await anext(self.source)

            async def aclose(self) -> None:
                closing.set()
                await release_close.wait()
                await self.source.aclose()

        monkeypatch.setattr(adapter, "stream", ClosingSource)
    runtime = stream_runtime(tmp_path, adapter)
    runtime.chat_sessions.create("coder", session_id="session-one")

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await adapter.finish_emitted.wait()

    if cancel_boundary == "consumer_close":
        adapter.release_stream.set()
        await closing.wait()

    if cancel_boundary == "persistence":
        target_lock = runtime.chat_sessions.write_lock(session_address("coder", "session-one"))
        holder_acquired = asyncio.Event()
        release_holder = asyncio.Event()
        persist_wait_started = asyncio.Event()

        async def hold_write_lock() -> None:
            async with target_lock:
                holder_acquired.set()
                await release_holder.wait()

        class SignallingWriteLock:
            async def __aenter__(self) -> Any:
                persist_wait_started.set()
                return await target_lock.__aenter__()

            async def __aexit__(self, *exc_info: object) -> None:
                await target_lock.__aexit__(*exc_info)

        holder_task = asyncio.create_task(hold_write_lock())
        await holder_acquired.wait()
        monkeypatch.setattr(
            runtime.chat_sessions,
            "write_lock",
            lambda *_args, **_kwargs: SignallingWriteLock(),
        )
        adapter.release_stream.set()
        await persist_wait_started.wait()

    if cancel_boundary == "append":
        append = ChatSession.append_many_async

        async def cancel_during_append(
            session: ChatSession, messages: list[ChatMessage], **kwargs: Any
        ) -> Any:
            if any(message.role == "assistant" for message in messages):
                run.request_cancel(reason="user")
            return await append(session, messages, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(ChatSession, "append_many_async", cancel_during_append)
            adapter.release_stream.set()
            await run.wait_settled()
    else:
        run.request_cancel(reason="user")
    release_close.set()
    await asyncio.sleep(0)
    if cancel_boundary == "persistence":
        release_holder.set()
        await holder_task
        monkeypatch.undo()

    with pytest.raises(RunCancelledError):
        await run.wait()

    session = runtime.chat_sessions.get(session_address("coder", "session-one"))
    messages = session.load()
    assert run.status == RunStatus.CANCELLED
    assert [message.role for message in messages] == ["user", "assistant", "run_summary"]
    assert messages[1].content == "Complete answer"
    assert messages[1].interrupted is False
    assert adapter.closed is True
    assert run.iteration_count == 1
    events = await event_types(runtime, run)
    assert events.count("assistant_output") == 1
    assert events.count(MODEL_STEP_USAGE_EVENT) == 1
    # A complete answer leaves nothing unfinished even though Stop won.
    followup_adapter = StubAdapter([{"content": "New answer", "tool_calls": None}])
    runtime.adapter = followup_adapter
    await build_chat_loop(runtime).send("coder", "New independent task", session_id="session-one")
    assert not any(
        "previous turn" in str(message.get("content") or "")
        for message in followup_adapter.requests[0]["messages"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped_stop", [False, True])
async def test_user_cancel_keeps_interrupted_reasoning_out_of_later_requests(
    tmp_path: Path, wrapped_stop: bool
) -> None:
    class Adapter(BlockingReasoningStreamingStubAdapter):
        @override
        async def stream(self, messages, **kwargs):
            try:
                async for delta in super().stream(messages, **kwargs):
                    yield delta
            except asyncio.CancelledError:
                if wrapped_stop:
                    raise NetworkError("transport aborted") from None
                raise

    adapter = Adapter()
    runtime = stream_runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    runtime.chat_sessions.create("coder", session_id="session-one")

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await adapter.stream_started.wait()
    run.request_cancel(reason="user")
    await asyncio.sleep(0)

    with pytest.raises(RunCancelledError):
        await run.wait()
    events = await runtime.timelines.events(run)

    messages = history(runtime)
    assert run.status == RunStatus.CANCELLED
    assert [call["status"] for call in recorder.calls] == ["cancelled"]
    assert persisted_roles(messages) == ["user", "assistant"]
    assert messages[1].content is None
    assert messages[1].reasoning == "Thinking hard."
    assert messages[1].reasoning_meta == {"signature": "interrupted-signed-state"}
    assert messages[1].interrupted is True

    reasoning_events = [event for event in events if event.type == "reasoning"]
    assistant_events = [event for event in events if event.type == "assistant_output"]
    assert reasoning_events[-1].payload["message"]["reasoning"] == "Thinking hard."
    assert "reasoning_meta" not in reasoning_events[-1].payload["message"]
    assert assistant_events[-1].payload["message"]["interrupted"] is True

    summaries = [message for message in messages if message.role == "run_summary"]
    assert summaries[-1].status == "cancelled"

    followup_adapter = PolicyStubAdapter(
        [{"content": "Recovered safely.", "tool_calls": None}],
        policy=REASONING_REPLAY_FULL_HISTORY,
    )
    runtime.adapter = followup_adapter
    await build_chat_loop(runtime).send("coder", "Continue safely", session_id="session-one")

    request_messages = followup_adapter.requests[0]["messages"]
    request_text = "\n".join(str(message.get("content") or "") for message in request_messages)
    # The reasoning-only turn is not sent; the next request only says why it stopped.
    assert "Thinking hard." not in request_text
    assert request_text.count("The user stopped your previous turn before it was complete.") == 1
    assert not [message for message in request_messages if message["role"] == "assistant"]
    persisted = history(runtime)
    assert persisted[1].reasoning == "Thinking hard."
    assert persisted[1].reasoning_meta == {"signature": "interrupted-signed-state"}


@pytest.mark.asyncio
async def test_user_cancel_before_visible_output_does_not_persist_assistant(
    tmp_path: Path,
) -> None:
    adapter = SilentBlockingStreamingStubAdapter()
    runtime = stream_runtime(tmp_path, adapter)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(
        ChatMessage.assistant(
            content="Earlier reply",
            model="provider/model",
            usage={
                "speed": {
                    "basis": "streaming",
                    "output_tokens_per_second": 10,
                    "first_token_ms": 200,
                }
            },
        )
    )
    previous = session.read_chat_history_snapshot(limit=1)
    assert previous.output_speed is not None

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await adapter.stream_started.wait()
    run.request_cancel(reason="user")
    # Output the Provider delivers after the cancel is discarded.
    adapter.release.set()
    await asyncio.sleep(0)

    with pytest.raises(RunCancelledError):
        await run.wait()
    events = await runtime.timelines.events(run)

    messages = history(runtime)
    assert run.status == RunStatus.CANCELLED
    assert persisted_roles(messages) == ["assistant", "user"]
    settled = session.read_chat_history_snapshot(limit=1)
    assert settled.output_speed == previous.output_speed
    assert settled.output_latency == previous.output_latency
    assert not any(event.type == "assistant_output" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "worker",
    [
        "resolve_assistant_file_references",
        "_prepare_completed_assistant",
        "record_delivery_and_prepare",
    ],
    ids=["file-verification", "token-counting", "request-preparation"],
)
async def test_cancel_during_completed_answer_preparation_preserves_visible_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: str
) -> None:
    from core.chat._agentic_progression import _CHAT_TRANSFORM_WORKERS
    from core.chat._step_outcomes import _OUTPUT_FILE_WORKERS

    file = tmp_path / "answer.txt"
    file.write_text("answer", encoding="utf-8")
    answer = f"Complete answer: file:{file}"
    adapter = CompletedStreamingStubAdapter(deltas=[{"type": "content_delta", "text": answer}])
    runtime = stream_runtime(tmp_path, adapter)
    runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await adapter.finish_emitted.wait()
    entered, release = asyncio.Event(), asyncio.Event()
    checking_file = worker == "resolve_assistant_file_references"
    workers = _OUTPUT_FILE_WORKERS.for_owner(run.id) if checking_file else _CHAT_TRANSFORM_WORKERS
    original = workers.run
    loop_thread = get_ident()
    worker_threads: list[int] = []

    async def pause_worker(function, *args, **kwargs):
        if function.__name__ == worker:
            entered.set()
            await release.wait()
            if checking_file:

                def verify_file():
                    worker_threads.append(get_ident())
                    return function(*args, **kwargs)

                return await original(verify_file)
        return await original(function, *args, **kwargs)

    monkeypatch.setattr(workers, "run", pause_worker)
    adapter.release_stream.set()
    await asyncio.wait_for(entered.wait(), 5)
    assert any(event.type == "assistant_output" for event in run.events) is not checking_file
    run.request_cancel(reason="user")
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()
    (message,) = [message for message in history(runtime) if message.role == "assistant"]
    assert message.content == answer
    assert message.output_files and message.output_files[0].path == str(file.resolve())
    assert any(event.type == "assistant_output" for event in await runtime.timelines.events(run))
    if checking_file:
        assert len(worker_threads) == 1
        assert worker_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_streamed_file_marker_resolves_when_file_appears_at_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.chat import _step_outcomes

    target = tmp_path / "result.txt"
    adapter = CompletedStreamingStubAdapter(
        deltas=[{"type": "content_delta", "text": f"file:{target}"}]
    )
    runtime = stream_runtime(tmp_path, adapter)
    resolve = _step_outcomes.resolve_assistant_file_references

    def resolve_then_publish(*args: Any, **kwargs: Any) -> Any:
        result = resolve(*args, **kwargs)
        if result is None:
            target.write_text("ready", encoding="utf-8")
        return result

    monkeypatch.setattr(_step_outcomes, "resolve_assistant_file_references", resolve_then_publish)
    adapter.release_stream.set()
    await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")
    (assistant,) = [message for message in history(runtime) if message.role == "assistant"]
    assert assistant.output_files and assistant.output_files[0].path == str(target.resolve())


@pytest.mark.asyncio
async def test_internal_cancellation_after_reasoning_leaves_only_its_summary(
    tmp_path: Path,
) -> None:
    runtime = stream_runtime(tmp_path, MidStreamCancelledStubAdapter([]))

    with pytest.raises(RunCancelledError):
        await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

    messages = history(runtime)
    assert persisted_roles(messages) == ["user"]
    assert (messages[-1].role, messages[-1].status) == ("run_summary", "cancelled")
    with sqlite3.connect(runtime.chat_sessions._store.path) as connection:
        assert connection.execute("SELECT count(*) FROM run_stream_drafts").fetchone() == (0,)
