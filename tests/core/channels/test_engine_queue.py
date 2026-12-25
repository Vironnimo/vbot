"""Channel engine: per-conversation FIFO, waiting-work limits and overflow replies."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import AsyncMock

import pytest

import core.channels._conversation_content as content_module
import core.channels.engine as engine_module
from core.attachments import AttachmentStore
from core.automation import TriggerService
from core.chat.block_resolver import ContentBlockResolver
from core.chat.content_blocks import MediaBlock
from core.runs import ChatRunManager, Run, RunCancelledError
from core.sessions import SessionAddress
from core.tools import ToolRegistry, tool_success
from tests.core.chat.chat_loop_support import (
    BlockingStubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
)

from .engine_test_support import (
    SESSION_ID,
    FakeTransport,
    HeldRuns,
    MemoryChannelAccessRegistry,
    channel_state,
    connect,
    drain,
    make_channel_engine,
    make_completed_run,
    make_config,
    make_conversation,
    make_engine,
)

_LIMIT = engine_module.CHANNEL_WAITING_WORK_LIMIT


@pytest.mark.asyncio
async def test_messages_keep_arrival_order_and_an_idle_conversation_retires_its_worker(
    tmp_path: Path,
) -> None:
    earlier_tasks = asyncio.all_tasks()

    def conversation_workers() -> list[asyncio.Task[object]]:
        return [
            task
            for task in asyncio.all_tasks() - earlier_tasks
            if task.get_name().endswith(":chat-queue")
        ]

    runs = HeldRuns()
    engine, _sessions, _trigger, _transport = make_engine(tmp_path, trigger_run=runs.trigger)
    try:
        await engine.handle_inbound_text(make_conversation(), "first")
        await runs.wait_started()
        await engine.handle_inbound_text(make_conversation(), "second")
        await engine.handle_inbound_text(make_conversation(), "third")
        assert len(conversation_workers()) == 1
        await asyncio.gather(*conversation_workers())
        assert runs.contents == ["first", "second", "third"]

        runs.release()
        await drain(engine, 12345)

        assert runs.contents == ["first", "second", "third"]
        assert conversation_workers() == []
        # The next message starts a new worker, which retires again once idle.
        await engine.handle_inbound_text(make_conversation(), "fourth")
        assert len(conversation_workers()) == 1
        await drain(engine, 12345)
        assert runs.contents == ["first", "second", "third", "fourth"]
        assert conversation_workers() == []
    finally:
        runs.release()
        await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["direct", "group"])
async def test_channel_messages_share_the_active_run_and_one_answer(
    tmp_path: Path, kind: str
) -> None:
    class Provider(BlockingStubAdapter):
        @override
        async def send(
            self, messages: list[dict[str, Any]], *, model_id: str, **kwargs: Any
        ) -> dict[str, Any]:
            await super().send(messages, model_id=model_id, **kwargs)
            if len(self.requests) == 2:
                return {
                    "content": "",
                    "tool_calls": [{"id": "probe", "name": "probe", "arguments": {}}],
                }
            return {"content": "Before" if len(self.requests) == 1 else "After", "tool_calls": None}

    provider = Provider()
    tools = ToolRegistry()
    calls: list[str] = []

    def probe(_context: Any, _args: Any) -> Any:
        calls.append("probe")
        return tool_success({"done": True})

    tools.register("probe", "Probe", {"type": "object"}, probe)
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="assistant", model="openai/gpt-5.2", allowed_tools=["probe"]),
        adapter=provider,
        tools=tools,
    )
    store = AttachmentStore(tmp_path)
    recording = store.store("message.ogg", b"OggS\x00\x02voice-payload")
    media = MediaBlock("media", recording.id, recording.filename, recording.media_type)
    transcribed = asyncio.Event()

    async def transcribe(*_args: Any, **_kwargs: Any) -> Any:
        transcribed.set()
        return SimpleNamespace(text="additional detail")

    transcriber = SimpleNamespace(transcribe=AsyncMock(side_effect=transcribe))
    loop = build_chat_loop(
        runtime, attachment_resolver=ContentBlockResolver(store, transcriber=transcriber)
    )
    runs = runtime.chat_runs
    trigger = TriggerService(loop, runs, cast(Any, runtime))
    engine = make_channel_engine(
        tmp_path,
        make_config(response_mode="all"),
        trigger,
        runtime.chat_sessions,
        access_registry=MemoryChannelAccessRegistry(["50"]),
    )
    transport = FakeTransport(media_builder=AsyncMock(return_value=[media]))
    connect(engine, transport)
    first = make_conversation(kind=kind, message_id="1")
    second = replace(first, message_id="2", user_id="51" if kind == "group" else "50")
    queued = asyncio.Queue[SessionAddress]()
    unsubscribe = runs.add_input_queued_callback(queued.put_nowait)
    try:
        assert await engine.handle_inbound_text(first, "original")
        await asyncio.wait_for(provider.request_started.wait(), 5)
        run = runs.active_run(agent_id="assistant", session_id=SESSION_ID, project_id=None)
        assert run is not None
        assert await engine.handle_inbound_media(second, (SimpleNamespace(),))
        assert await engine.handle_inbound_text(replace(first, message_id="3"), "correction")
        async with asyncio.timeout(5):
            await transcribed.wait()
            address = await queued.get()
            assert await queued.get() == address
        assert len(runs.pending_steering(run)) == 2
        assert transport.sent == []
        provider.release.set()
        await drain(engine, first.chat_id)
        history = await runtime.chat_sessions.get(address).load_run_messages_async(run.id)
        messages = [message for message in history if message.role == "user"]
        assert len(messages) == 3
        assert messages[0].content == "original"
        assert messages[1].content == [replace(media, transcription="additional detail")]
        assert messages[2].content == "correction"
        transcriber.transcribe.assert_awaited_once()
        if kind == "group":
            assert [m.sender.id for m in messages if m.sender] == ["50", "51", "50"]
            # The member's input cannot borrow the first or last admin's access.
            assert not calls
        else:
            assert calls == ["probe"]
        assert len(provider.requests) == 3
        assert "additional detail" in str(provider.requests[1]["messages"])
        assert transport.sent_texts == ["After"]
        assert runs.waiting_work_count() == 0
        assert channel_state(tmp_path).take_pending_replies(engine.config.id, "next") == ([], 0)
    finally:
        unsubscribe()
        provider.release.set()
        await engine.stop()
        await runs.aclose()


@pytest.mark.asyncio
async def test_a_full_chat_queue_rejects_overflow_with_one_busy_reply(tmp_path: Path) -> None:
    waiting_work_manager = ChatRunManager(waiting_work_limit=16)
    runs = HeldRuns()
    media_builder = AsyncMock(return_value=[])
    transport = FakeTransport(media_builder=media_builder)
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        trigger_run=runs.trigger,
        transport=transport,
        waiting_work_manager=waiting_work_manager,
    )
    try:
        await engine.handle_inbound_text(make_conversation(), "running")
        await runs.wait_started()
        for index in range(_LIMIT):
            await engine.handle_inbound_text(make_conversation(), f"queued {index}")
        assert waiting_work_manager.waiting_work_count() == _LIMIT

        await engine.handle_inbound_text(make_conversation(), "overflow one")
        await engine.handle_inbound_text(make_conversation(), "overflow two")
        # Media overflow is rejected before anything is downloaded.
        await engine.handle_inbound_media(make_conversation(), (SimpleNamespace(caption="photo"),))

        media_builder.assert_not_awaited()
        # The busy reply is throttled per chat.
        assert transport.sent_texts == [engine_module._BUSY_REPLY]

        runs.release()
        await drain(engine, 12345)
        assert runs.contents == ["running", *(f"queued {index}" for index in range(_LIMIT))]
    finally:
        runs.release()
        await engine.stop()


@pytest.mark.asyncio
async def test_the_global_waiting_limit_rejects_followups_from_another_chat(
    tmp_path: Path,
) -> None:
    waiting_work_manager = ChatRunManager(waiting_work_limit=2)
    runs = HeldRuns()
    engine, _sessions, _trigger, transport = make_engine(
        tmp_path,
        trigger_run=runs.trigger,
        waiting_work_manager=waiting_work_manager,
    )
    try:
        await engine.handle_inbound_text(make_conversation(chat_id=12345), "running one")
        await runs.wait_started(SESSION_ID)
        await engine.handle_inbound_text(make_conversation(chat_id=67890), "running two")
        await runs.wait_started("ch-tg-assistant-67890")
        await engine.handle_inbound_text(make_conversation(chat_id=12345), "queued one")
        await engine.handle_inbound_text(make_conversation(chat_id=67890), "queued two")
        assert waiting_work_manager.waiting_work_count() == 2

        await engine.handle_inbound_text(make_conversation(chat_id=12345), "global overflow")

        assert transport.sent_texts == [engine_module._BUSY_REPLY]
        runs.release()
        await drain(engine, 12345)
        await drain(engine, 67890)
        assert sorted(runs.contents) == ["queued one", "queued two", "running one", "running two"]
    finally:
        runs.release()
        await engine.stop()


@pytest.mark.asyncio
async def test_observed_message_keeps_its_order_without_a_second_run(tmp_path: Path) -> None:
    runs = HeldRuns()
    engine, chat_sessions, _trigger, _transport = make_engine(
        tmp_path, trigger_run=runs.trigger, observe_unaddressed=True
    )
    address = SessionAddress(project_id=None, agent_id="assistant", session_id=SESSION_ID)

    def observed_notes() -> list[object]:
        return [
            message.content
            for message in chat_sessions.get(address).load()
            if message.role == "note"
            and isinstance(message.content, str)
            and message.content.startswith("[channel-message] ")
        ]

    try:
        await engine.handle_inbound_text(
            make_conversation(kind="group", mentioned_bot=True), "hello bot"
        )
        await runs.wait_started()
        await engine.handle_inbound_text(
            make_conversation(kind="group", user_display_name="Alice"), "side conversation"
        )
        await asyncio.gather(*engine._chat_workers.values())
        assert runs.contents == ["hello bot"]
        assert observed_notes() == ["[channel-message] [Alice|50|member]: side conversation"]

        runs.release()
        await drain(engine, 12345)

        assert observed_notes() == ["[channel-message] [Alice|50|member]: side conversation"]
    finally:
        runs.release()
        await engine.stop()


@pytest.mark.asyncio
async def test_removed_run_admission_keeps_channel_followups_and_releases_reservations(
    tmp_path: Path,
) -> None:
    waiting = ChatRunManager(waiting_work_limit=16)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def trigger(*_args: object, **_kwargs: object) -> Run:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            raise RunCancelledError("queued Run removed")
        return make_completed_run(output_text="next")

    engine, _, _, transport = make_engine(
        tmp_path, trigger_run=AsyncMock(side_effect=trigger), waiting_work_manager=waiting
    )
    try:
        await engine.handle_inbound_text(make_conversation(), "removed")
        await asyncio.wait_for(started.wait(), 5)
        await engine.handle_inbound_text(make_conversation(), "next")
        release.set()
        await drain(engine, 12345)
        assert calls == 2
        assert waiting.waiting_work_count() == 0
        # The removed message is answered, so the chat does not wait for it.
        assert transport.sent_texts == [content_module._CANCELLED_REPLY, "next"]
    finally:
        release.set()
        await engine.stop()
