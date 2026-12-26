"""Steering preserves Run identity and ordered Model/Tool boundaries."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import Mock

import pytest

from core.attachments import AttachmentStore
from core.chat._plan_followup import STEERING_PLAN_SENTENCE
from core.chat._queued_input import STEERING_SYSTEM_REMINDER
from core.chat.block_resolver import ContentBlockResolver
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.chat.errors import ChatError
from core.chat.messages import ChatMessage, InputOrigin, ReplySurface
from core.chat.wire_shaping import system_reminder_request_message
from core.model_tasks.speech import SpeechError
from core.providers.errors import NetworkError
from core.runs import (
    PROVIDER_REQUEST_STATUS_EVENT,
    ChatRunManager,
    QueuedRunItem,
    Run,
    RunCancelledError,
    RunKind,
    RunStatus,
)
from core.tools import ToolContext, ToolRegistry, tool_success
from core.tools.update_plan import SessionPlans, register_update_plan_tool
from tests.core.chat.chat_loop_compaction_test_support import compaction_runtime
from tests.core.chat.chat_loop_support import (
    PolicyStubAdapter,
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubRuntime,
    build_chat_loop,
    build_request_messages,
    session_address,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder


def _steering_notes(messages: list[ChatMessage]) -> list[ChatMessage]:
    return [
        message
        for message in messages
        if message.role == "note" and message.content == STEERING_SYSTEM_REMINDER
    ]


class SteeringAdapter(StubAdapter):
    """Select one new steering input while each chosen request is in flight."""

    def __init__(self, responses: list[Any], *, steer_requests: range) -> None:
        super().__init__(responses)
        self.steer_requests = steer_requests
        self.loop: Any = None
        self.runtime: Any = None

    @override
    async def send(
        self, messages: list[dict[str, Any]], *, model_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        index = len(self.requests)
        if index in self.steer_requests:
            item = await self.loop.queue_run("coder", f"Steer {index}", session_id="one")
            self.runtime.chat_run_manager.steer_queued(
                "coder", "one", item.item_id, project_id=None
            )
        return await super().send(messages, model_id=model_id, **kwargs)


class PausedAdapter(PolicyStubAdapter):
    """Hold the first request until released; reasoning replays only within the Run."""

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses, policy="current_run")
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def send(
        self, messages: list[dict[str, Any]], *, model_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        if not self.requests:
            self.entered.set()
            await self.release.wait()
        return await super().send(messages, model_id=model_id, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_step", [False, True])
@pytest.mark.parametrize("origin", [None, "speech_transcription", "live_voice"])
async def test_steer_keeps_same_run_and_follows_complete_tool_batch(
    tmp_path: Path, tool_step: bool, origin: InputOrigin | None
) -> None:
    first = {
        "content": "Before",
        "tool_calls": [
            {"id": "a", "name": "probe", "arguments": {}},
            {"id": "b", "name": "probe", "arguments": {}},
        ]
        if tool_step
        else None,
    }
    adapter = PausedAdapter([first, {"content": "After", "tool_calls": None}])
    tools = ToolRegistry()
    tools.register(
        "probe", "Probe", {"type": "object"}, lambda _ctx, _args: tool_success({"done": True})
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["probe"])
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)
    runtime.chat_sessions.create("coder", session_id="one")
    titles = Mock()
    loop = build_chat_loop(runtime, session_title_service=titles)
    run = await loop.start_run(
        "coder", "Original", session_id="one", reply_surface=ReplySurface.webui()
    )
    await asyncio.wait_for(adapter.entered.wait(), 5)
    ordinary = await loop.queue_run("coder", "Later", session_id="one")
    items = [
        await loop.queue_run(
            "coder",
            content,
            session_id="one",
            input_origin=origin,
            reply_surface=ReplySurface.tui(),
        )
        for content in ["Steer one", "Steer two"]
    ]
    for item in reversed(items):
        runtime.chat_run_manager.steer_queued("coder", "one", item.item_id, project_id=None)
    assert all(not item.future.done() for item in items)
    assert runtime.chat_run_manager.remove_queued("coder", "one", ordinary.item_id, project_id=None)
    adapter.release.set()
    result = await asyncio.wait_for(run.wait(), 10)
    assert result.content == "After"
    assert run.iteration_count == 2
    assert all(item.future.result() is run for item in items)
    assert runtime.chat_run_manager.list_queued("coder", "one", project_id=None) == []
    session = runtime.chat_sessions.get(session_address("coder", "one"))
    history = session.load()
    surfaces = [
        m for m in history if m.role == "note" and str(m.content).startswith("[reply-surface]")
    ]
    assert len(surfaces) == 2 and '"tui"' in str(surfaces[-1].content)
    assert history.index(surfaces[-1]) < next(
        i for i, m in enumerate(history) if m.content == "Steer one"
    )
    visible = [m for m in history if m.role in {"user", "assistant", "tool"}]
    assert [m.role for m in visible] == (
        ["user", "assistant", "tool", "tool", "user", "user", "assistant"]
        if tool_step
        else ["user", "assistant", "user", "user", "assistant"]
    )
    assert [m.content for m in visible if m.role == "user"] == [
        "Original",
        "Steer one",
        "Steer two",
    ]
    assert [
        history[call.kwargs["cursor"].next_seq - 1].content
        for call in titles.notify_user_message.call_args_list
    ] == ["Original", "Steer one", "Steer two"]
    steering_notes = _steering_notes(history)
    assert len(steering_notes) == 2
    for note in steering_notes:
        user = history[history.index(note) + 1]
        assert user.role == "user"
        assert user.input_origin == origin
        assert note.run_id == user.run_id == run.id
    sent = adapter.requests[1]["messages"]
    reminder = system_reminder_request_message(STEERING_SYSTEM_REMINDER)["content"]
    for content in ["Steer one", "Steer two"]:
        index = next(i for i, message in enumerate(sent) if message["content"] == content)
        assert sent[index]["role"] == "user"
        assert sent[index - 1] == {"role": "user", "content": reminder}
        count = 1 + bool(origin) + (content == "Steer one")
        assert all(
            message["role"] == "user" and message["content"].count("<system-reminder>") == 1
            for message in sent[index - count : index]
        )
        assert "<system-reminder>" not in str(sent[index - count - 1]["content"])
    assert not any(
        reminder in str(message.get("content")) for message in adapter.requests[0]["messages"]
    )
    replayed = await build_request_messages(loop, agent, session)
    assert replayed[1:-1] == sent[1:]
    assert len([m for m in history if m.role == "run_summary"]) == 1
    assert [
        e.payload.get("queue_item_id")
        for e in await runtime.timelines.events(run)
        if e.type == "user_message_persisted"
    ] == [None, items[0].item_id, items[1].item_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("open_steps", [True, False], ids=["open-plan", "completed-plan"])
async def test_steering_into_an_open_plan_asks_to_update_it(
    tmp_path: Path, open_steps: bool
) -> None:
    plan = [
        {"step": "Fix the bug", "status": "completed"},
        {"step": "Run the tests", "status": "pending" if open_steps else "completed"},
    ]
    plan_call = {"id": "call_plan", "name": "update_plan", "arguments": {"plan": plan}}
    adapter = SteeringAdapter(
        [
            {"content": "", "tool_calls": [plan_call]},
            *({"content": f"Answer {index}", "tool_calls": None} for index in range(3)),
        ],
        steer_requests=range(1, 2),
    )
    tools = ToolRegistry()
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["update_plan"])
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)
    runtime.plans = SessionPlans(runtime.chat_sessions)
    register_update_plan_tool(tools, plans=runtime.plans)
    runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime)
    adapter.loop, adapter.runtime = loop, runtime
    run = await loop.start_run("coder", "Fix it", session_id="one")
    await asyncio.wait_for(run.wait(), 10)

    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    steer = next(message for message in history if message.content == "Steer 1")
    assert history[history.index(steer) - 1].content == (
        f"{STEERING_SYSTEM_REMINDER} {STEERING_PLAN_SENTENCE}"
        if open_steps
        else STEERING_SYSTEM_REMINDER
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steering_transcription",
    ["success", "failure", "empty", "withdrawn", "abandoned", "paused", "prepared_before_pause"],
)
async def test_voice_input_persists_with_its_transcription(
    tmp_path: Path, steering_transcription: str
) -> None:
    # Speech-to-text runs before a voice message persists, whether it starts the
    # Run or steers it, so history, accessors and every request carry what was said.
    prepared = asyncio.Event()

    class Transcriber:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def transcribe(self, audio: bytes, *, filename: str, media_type: str) -> object:
            self.calls.append(filename)
            if filename == "b.ogg":
                prepared.set()
                assert not runtime.chat_sessions.write_lock(
                    session_address("coder", "one")
                ).locked()
                if steering_transcription == "withdrawn":
                    assert (
                        await runtime.chat_run_manager.clear_queued_async(
                            "coder", "one", project_id=None
                        )
                        == 1
                    )
                if steering_transcription == "abandoned":
                    item.future.cancel()
                if steering_transcription == "paused":
                    await pauses.enter_async_context(
                        runtime.chat_run_manager.pause_queue(session_address("coder", "one"))
                    )
                if steering_transcription in {"failure", "prepared_before_pause"}:
                    raise SpeechError("transcription unavailable")
                if steering_transcription == "empty":
                    return SimpleNamespace(text="")
            return SimpleNamespace(text=f"words of {filename}")

    store = AttachmentStore(tmp_path)
    voices = [store.store(name, b"OggS\x00\x02voice-payload") for name in ("a.ogg", "b.ogg")]
    blocks = [MediaBlock("media", r.id, r.filename, r.media_type) for r in voices]
    adapter = PausedAdapter(
        [{"content": "Before", "tool_calls": None}, {"content": "After", "tool_calls": None}]
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2")
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)
    runtime.chat_sessions.create("coder", session_id="one")
    transcriber = Transcriber()
    loop = build_chat_loop(
        runtime, attachment_resolver=ContentBlockResolver(store, transcriber=transcriber)
    )
    run = await loop.start_run("coder", [blocks[0]], session_id="one")
    await asyncio.wait_for(adapter.entered.wait(), 5)
    preselected = steering_transcription == "prepared_before_pause"
    item = await loop.queue_run("coder", [blocks[1]], session_id="one", steering=preselected)
    async with AsyncExitStack() as pauses:
        if preselected:
            # A successor must take even an unsuccessful preparation exactly once.
            # Keep the active Run paused at the adapter until the transcription has
            # run, so its own final write cannot race the lock assertion above.
            await asyncio.wait_for(prepared.wait(), 5)
            await pauses.enter_async_context(
                runtime.chat_run_manager.pause_queue(session_address("coder", "one"))
            )
        else:
            runtime.chat_run_manager.steer_queued("coder", "one", item.item_id, project_id=None)
        adapter.release.set()
        await asyncio.wait_for(run.wait(), 10)
        if steering_transcription == "paused" or preselected:
            assert not item.future.done()
            assert len(adapter.requests) == 1

    if steering_transcription == "paused" or preselected:
        successor = await item.future
        assert successor is not run
        await successor.wait()

    session = runtime.chat_sessions.get(session_address("coder", "one"))
    users = [message for message in session.load() if message.role == "user"]
    assert users[0].content == [replace(blocks[0], transcription="words of a.ogg")]
    if steering_transcription in {"withdrawn", "abandoned"}:
        assert len(users) == len(adapter.requests) == 1
        assert item.future.cancelled()
        assert not runtime.chat_run_manager.list_queued("coder", "one", project_id=None)
        return
    assert len(users) == 2
    assert users[1].content == (
        [replace(blocks[1], transcription="words of b.ogg")]
        if steering_transcription in {"success", "paused"}
        else [blocks[1]]
    )
    assert transcriber.calls == ["a.ogg", "b.ogg"]
    assert ("words of b.ogg" in str(adapter.requests[1]["messages"])) is (
        steering_transcription in {"success", "paused"}
    )


@pytest.mark.asyncio
async def test_failed_run_releases_unused_steering_transcription(tmp_path: Path) -> None:
    entered = asyncio.Event()
    transcription = asyncio.Future[list[ContentBlock]]()

    async def transcribe(_content: list[ContentBlock]) -> list[ContentBlock]:
        entered.set()
        return await transcription

    async def accept(_item: QueuedRunItem) -> bool:
        return True

    async def take_then_fail(run: Run) -> None:
        await entered.wait()
        assert await manager.deliver_steering(run, accept)
        raise ChatError("failed before using prepared media")

    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2"),
        adapter=StubAdapter([]),
    )
    runtime.chat_sessions.create("coder", session_id="one")
    # Without persistence the Run can finish before the Queue's done callback.
    runtime.chat_run_manager = manager = ChatRunManager()
    resolver = Mock(spec=ContentBlockResolver, transcribe_audio=transcribe, max_image_bytes=None)
    loop = build_chat_loop(runtime, attachment_resolver=resolver)
    run = await manager.start(session_address("coder", "one"), take_then_fail)
    try:
        voice = MediaBlock("media", "a", "voice.ogg", "audio/ogg")
        item = await loop.queue_run("coder", [voice], session_id="one", steering=True)
        with pytest.raises(ChatError):
            await run.wait()
        assert item.future.result() is run
        assert transcription.cancelled()
    finally:
        transcription.cancel()
        await manager.aclose()


@pytest.mark.asyncio
async def test_stop_during_speech_to_text_keeps_the_voice_message(tmp_path: Path) -> None:
    # Stop abandons the speech-to-text of the Run's input: the voice message
    # still persists, without a transcription, and the Run ends before a request.
    class StalledTranscriber:
        has_transcription_capacity = True

        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.started: set[str] = set()
            self.cancelled: set[str] = set()

        async def transcribe(self, audio: bytes, *, filename: str, media_type: str) -> object:
            self.started.add(filename)
            if len(self.started) == 2:
                self.entered.set()
            try:
                await asyncio.Future[None]()
            finally:
                self.cancelled.add(filename)
            raise AssertionError("speech-to-text never finishes")

    store = AttachmentStore(tmp_path)
    voices = [
        store.store(name, b"OggS\x00\x02voice-payload") for name in ("a.ogg", "b.ogg", "c.ogg")
    ]
    blocks: list[ContentBlock] = [
        MediaBlock("media", voice.id, voice.filename, voice.media_type) for voice in voices
    ]
    adapter = StubAdapter([])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.chat_sessions.create("coder", session_id="one")
    transcriber = StalledTranscriber()
    loop = build_chat_loop(
        runtime, attachment_resolver=ContentBlockResolver(store, transcriber=transcriber)
    )
    run = await loop.start_run("coder", blocks, session_id="one")
    await asyncio.wait_for(transcriber.entered.wait(), 5)
    run.request_cancel(reason="user")
    with pytest.raises(RunCancelledError):
        await asyncio.wait_for(run.wait(), 10)

    assert run.status == RunStatus.CANCELLED
    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    users = [message for message in history if message.role == "user"]
    assert [message.content for message in users] == [blocks]
    assert transcriber.started == transcriber.cancelled == {"a.ogg", "b.ogg"}
    persisted = [
        event.payload["message"]["id"]
        for event in await runtime.timelines.events(run)
        if event.type == "user_message_persisted"
    ]
    assert persisted == [users[0].id]
    assert adapter.requests == []


@pytest.mark.asyncio
async def test_live_input_steers_with_its_conversation_snapshot(tmp_path: Path) -> None:
    adapter = PausedAdapter(
        [{"content": "Before", "tool_calls": None}, {"content": "Corrected", "tool_calls": None}]
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime)
    run = await loop.start_run("coder", "Original", session_id="one", run_kind=RunKind.LIVE)
    await adapter.entered.wait()
    item = await loop.queue_run(
        "coder",
        "Use Thursday instead",
        session_id="one",
        run_kind=RunKind.LIVE,
        input_origin="live_voice",
        context_note="Live context snapshot",
        steering=True,
    )
    assert item.steering and not item.future.done()
    adapter.release.set()
    result = await asyncio.wait_for(run.wait(), 5)
    assert result.content == "Corrected"
    assert item.future.result() is run
    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    note = next(message for message in history if message.content == "Live context snapshot")
    correction = next(message for message in history if message.content == "Use Thursday instead")
    assert note.role == "note" and note.run_id == correction.run_id == run.id
    assert history.index(note) < history.index(correction)
    assert "Live context snapshot" in str(adapter.requests[1]["messages"])


@pytest.mark.asyncio
async def test_steering_reaches_an_internal_system_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_inputs: list[tuple[RunKind | None, bool]] = []

    def probe(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        tool_inputs.append((context.run_kind, context.direct_user_input))
        return tool_success({})

    tools = ToolRegistry()
    tools.register("probe", "Probe", {"type": "object"}, probe)
    adapter = PausedAdapter(
        [
            {"content": "Reviewed", "tool_calls": None},
            {"tool_calls": [{"id": "probe", "name": "probe", "arguments": {}}]},
            {"content": "Adjusted", "tool_calls": None},
        ]
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["probe"])
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)
    session = runtime.chat_sessions.create("coder", session_id="one", run_kind=RunKind.CRON)
    loop = build_chat_loop(runtime)
    # Shaped like the automatic delivery of a finished Sub-Agent's result.
    run = await loop.start_run(
        "coder",
        "Sub-Agent finished",
        session_id="one",
        internal=True,
        input_persisted_hook=lambda: None,
        run_kind=RunKind.SYSTEM,
    )
    await asyncio.wait_for(adapter.entered.wait(), 5)
    assert runtime.chat_sessions.summary(session.address)["is_personal_chat"] is False
    item = await loop.queue_run("coder", "Also check the tests", session_id="one")
    runtime.chat_run_manager.steer_queued("coder", "one", item.item_id, project_id=None)
    emit_event = run.emit

    def failing_notification(kind, payload=None, **kwargs):
        if payload and payload.get("queue_item_id") == item.item_id:
            raise ValueError("notification unavailable")
        return emit_event(kind, payload, **kwargs)

    monkeypatch.setattr(run, "emit", failing_notification)
    adapter.release.set()
    result = await asyncio.wait_for(run.wait(), 10)
    assert result.content == "Adjusted"
    assert tool_inputs == [(RunKind.SYSTEM, True)]
    assert runtime.chat_sessions.summary(session.address)["is_personal_chat"] is True
    assert item.future.result() is run
    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    assert [m.content for m in history if m.role == "user"] == ["Also check the tests"]
    assert len(_steering_notes(history)) == 1
    sent = adapter.requests[1]["messages"]
    assert [m["content"] for m in sent if m["role"] == "user"][-1] == "Also check the tests"


@pytest.mark.asyncio
async def test_input_selected_for_a_cancelled_run_starts_next(tmp_path: Path) -> None:
    adapter = PausedAdapter([{"content": "Queued answer", "tool_calls": None}])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime)
    run = await loop.start_run("coder", "Original", session_id="one")
    await asyncio.wait_for(adapter.entered.wait(), 5)
    item = await loop.queue_run("coder", "Retained", session_id="one")
    manager = runtime.chat_run_manager
    manager.steer_queued("coder", "one", item.item_id, project_id=None)
    await manager.cancel(run.id)
    adapter.release.set()
    successor = await asyncio.wait_for(item.future, 5)
    assert successor.id != run.id
    await asyncio.wait_for(successor.wait(), 10)
    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    assert [m.content for m in history if m.role == "user"] == ["Original", "Retained"]
    assert not _steering_notes(history)


@pytest.mark.asyncio
async def test_steering_during_preparation_and_retry_reaches_the_next_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Use the last available attempt to catch a rebuild spending the retry.
    failures: list[Any] = [NetworkError("offline") for _ in range(8)]
    adapter = StubAdapter([*failures, {"content": "Done"}])
    runtime = compaction_runtime(tmp_path, adapter=adapter, context_window=1_000_000)
    session = runtime.chat_sessions.create("coder", session_id="one")
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    injected = False
    waits = 0

    async def during_preparation(_run: Any, _session: Any) -> None:
        nonlocal injected
        if not injected:
            injected = True
            await loop.queue_run("coder", "Early", session_id="one", steering=True)

    async def during_backoff(_delay: float) -> None:
        nonlocal waits
        waits += 1
        if waits == 8:
            await loop.queue_run("coder", "Late", session_id="one", steering=True)

    runtime.deliver_background_completions = during_preparation
    monkeypatch.setattr("core.chat.recovery._sleep", during_backoff)
    loop = build_chat_loop(runtime)
    run = await loop.start_run("coder", "Original", session_id="one")
    assert (await run.wait()).content == "Done"
    assert run.iteration_count == 1
    assert waits == 8
    assert len(recorder.calls) == len(adapter.requests) == 9
    for index, request in enumerate(adapter.requests):
        contents = [m["content"] for m in request["messages"] if m["role"] == "user"]
        assert contents.count("Early") == 1
        assert contents.count("Late") == int(index == 8)
    assert [m.content for m in session.load() if m.role == "user"] == ["Original", "Early", "Late"]


@pytest.mark.asyncio
async def test_continuous_steering_cannot_starve_the_model(tmp_path: Path) -> None:
    adapter = StubAdapter([{"content": "First"}, {"content": "Done"}])
    runtime = compaction_runtime(tmp_path, adapter=adapter, context_window=1_000_000)
    runtime.chat_sessions.create("coder", session_id="one")
    arrivals: list[str] = []

    async def during_preparation(_run: Any, _session: Any) -> None:
        if not adapter.requests and len(arrivals) < 10:
            arrivals.append(f"Steer {len(arrivals)}")
            await loop.queue_run("coder", arrivals[-1], session_id="one", steering=True)

    runtime.deliver_background_completions = during_preparation
    loop = build_chat_loop(runtime)
    run = await loop.start_run("coder", "Original", session_id="one")
    assert (await run.wait()).content == "Done"
    first, second = adapter.requests
    assert 1 < len(arrivals) < 10
    for request, expected in ((first, arrivals[:-1]), (second, arrivals)):
        assert [
            m["content"]
            for m in request["messages"]
            if m["role"] == "user" and m["content"] in arrivals
        ] == expected


@pytest.mark.asyncio
async def test_each_steered_step_gets_a_fresh_recovery_budget(
    tmp_path: Path, recovery_waits: list[float]
) -> None:
    failures: list[Any] = [NetworkError("temporarily unavailable") for _ in range(8)]
    answers = [{"content": f"Answer {index}", "tool_calls": None} for index in range(10)]
    # The first answer needs the ninth attempt; nine steered answers follow it.
    adapter = SteeringAdapter([*failures, *answers], steer_requests=range(8, 17))
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime)
    adapter.loop, adapter.runtime = loop, runtime
    run = await loop.start_run("coder", "Original", session_id="one")
    result = await asyncio.wait_for(run.wait(), 20)
    assert run.status == RunStatus.COMPLETED
    assert result.content == "Answer 9"
    assert len(adapter.requests) == 18
    retries = [
        event.payload["attempt"]
        for event in await runtime.timelines.events(run)
        if event.type == PROVIDER_REQUEST_STATUS_EVENT
        and event.payload.get("state") == "retrying"
        and "attempt" in event.payload
    ]
    # Only the initial step failed; no steered request waits for a backoff.
    assert retries == list(range(2, 10))
    assert len(recovery_waits) == 8
    history = runtime.chat_sessions.get(session_address("coder", "one")).load()
    assert len([m for m in history if m.role == "user"]) == 10


@pytest.mark.asyncio
async def test_withdrawn_steering_input_keeps_the_final_answer(tmp_path: Path) -> None:
    address = session_address("coder", "one")

    class WithdrawingAdapter(StubAdapter):
        @override
        async def send(
            self, messages: list[dict[str, Any]], *, model_id: str, **kwargs: Any
        ) -> dict[str, Any]:
            if not self.requests:
                item = await loop.queue_run("coder", "Withdrawn", session_id="one")
                manager.steer_queued("coder", "one", item.item_id, project_id=None)
                withdrawals.append(asyncio.create_task(withdraw(item.item_id)))
            return await super().send(messages, model_id=model_id, **kwargs)

    async def withdraw(item_id: str) -> None:
        # Wait on the Session lock while the final answer is persisted, so the
        # removal lands between the pending-steering check and its delivery.
        lock = runtime.chat_sessions.write_lock(address)
        while not lock.locked():
            await asyncio.sleep(0)
        async with lock:
            assert manager.remove_queued("coder", "one", item_id, project_id=None)

    withdrawals: list[asyncio.Task[None]] = []
    adapter = WithdrawingAdapter([{"content": "Final", "tool_calls": None}])
    runtime = compaction_runtime(tmp_path, adapter=adapter, context_window=1_000_000)
    runtime.chat_sessions.create("coder", session_id="one")
    manager = runtime.chat_run_manager
    service = StubCompactionService(should_auto=False)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    run = await loop.start_run("coder", "Original", session_id="one")
    result = await asyncio.wait_for(run.wait(), 10)
    await asyncio.gather(*withdrawals)
    assert run.status == RunStatus.COMPLETED
    assert result.content == "Final"
    assert len(adapter.requests) == 1
    # Only the first request evaluates Compaction. The withdrawn input needs
    # neither another Agent request nor an automatic Compaction attempt.
    assert len(service.should_auto_calls) == 1
    history = runtime.chat_sessions.get(address).load()
    assert [m.content for m in history if m.role == "user"] == ["Original"]
    assert not _steering_notes(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("steer", [False, True])
async def test_steering_keeps_current_run_reasoning(tmp_path: Path, steer: bool) -> None:
    first = {
        "content": "Before",
        "reasoning": "Plan the probe",
        "reasoning_meta": {"signature": "sig-1"},
        "tool_calls": [
            {"id": "a", "name": "probe", "arguments": {}},
            {"id": "b", "name": "probe", "arguments": {}},
        ],
        "terminal_outcome": "tool_calls",
    }
    adapter = PausedAdapter(
        [
            first,
            {
                "tool_calls": [
                    {"id": "c", "name": "probe", "arguments": {}},
                    {"id": "d", "name": "probe", "arguments": {}},
                ],
            },
            {"content": "After", "tool_calls": None},
        ]
    )
    tools = ToolRegistry()
    tools.register(
        "probe", "Probe", {"type": "object"}, lambda _ctx, _args: tool_success({"done": True})
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["probe"])
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)
    runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime)
    run = await loop.start_run("coder", "Original", session_id="one")
    await asyncio.wait_for(adapter.entered.wait(), 5)
    if steer:
        item = await loop.queue_run("coder", "Steer", session_id="one")
        runtime.chat_run_manager.steer_queued("coder", "one", item.item_id, project_id=None)
    adapter.release.set()
    await asyncio.wait_for(run.wait(), 10)
    sent = adapter.requests[1]["messages"]
    tool_turn = next(m for m in sent if m["role"] == "assistant" and m.get("tool_calls"))
    assert tool_turn["reasoning"] == "Plan the probe"
    assert tool_turn["reasoning_meta"] == {"signature": "sig-1"}
    assert [m["content"] for m in sent if m["role"] == "user"][-1] == (
        "Steer" if steer else "Original"
    )
    # New User input resets repetition advice without discarding Run reasoning.
    notes = runtime.chat_sessions.get(session_address("coder", "one")).load()
    assert len([m for m in notes if m.role == "note" and '"probe"' in str(m.content)]) == (
        0 if steer else 1
    )
