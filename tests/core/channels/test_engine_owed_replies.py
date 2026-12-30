"""Channel engine: replies owed across adapter restarts and from an ended engine."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter

import core.channels._conversation_content as content_module
from core.channels import ChannelError
from core.channels import _conversation_replies as replies_module
from core.channels.adapter import (
    PendingReply,
    ReplyPlanFacts,
    RunButtonBinding,
    bound_run_callback_data,
)
from core.channels.engine import ChannelConversationEngine
from core.chat import ChatMessage
from core.database import DatabaseUnavailableError
from core.extensions import InteractionButton, InteractionEvent
from core.runs import ASSISTANT_OUTPUT_DELTA_EVENT, ASSISTANT_OUTPUT_EVENT, ChatRunManager, Run
from core.runs.run import DEFAULT_RUN_EVENT_RETENTION_LIMIT
from core.sessions import ChatSession, ChatSessionManager, SessionAddress
from core.sessions._types import SessionRunCompletion
from core.utils.timestamps import utc_now_timestamp

from .engine_test_support import (
    SESSION_ID,
    FakeTransport,
    MemoryChannelAccessRegistry,
    channel_state,
    connect,
    drain,
    make_channel_engine,
    make_config,
    make_conversation,
    make_engine,
    make_sessions,
    make_trigger_service,
    settle_replies,
    stored_telegram_update,
)
from .telegram_test_support import make_adapter, make_callback_update

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_ADDRESS = SessionAddress(project_id=None, agent_id="assistant", session_id=SESSION_ID)


class _Runs:
    """Trigger double: every Run stays running until the test ends it."""

    def __init__(self, *, event_retention_limit: int = DEFAULT_RUN_EVENT_RETENTION_LIMIT) -> None:
        self.runs: list[Run] = []
        self.trigger = AsyncMock(side_effect=self._start)
        self.started = asyncio.Event()
        self._event_retention_limit = event_retention_limit

    async def _start(self, agent_id: str, _content: Any, session_id: str, **_kwargs: Any) -> Run:
        run = Run(
            run_id=f"run-{len(self.runs)}",
            agent_id=agent_id,
            session_id=session_id,
            event_retention_limit=self._event_retention_limit,
        )
        self.runs.append(run)
        self.started.set()
        return run


def _answer(run: Run, text: str) -> None:
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": text}})
    run.mark_completed(text)


async def _next_engine(
    tmp_path: Path, **kwargs: Any
) -> tuple[ChannelConversationEngine, ChatSessionManager, FakeTransport]:
    """Start the Channel's next engine, as the service does after the last one ended."""
    engine, sessions, _trigger, transport = make_engine(tmp_path, **kwargs)
    engine.start()
    await settle_replies(engine)
    return engine, sessions, transport


@pytest.mark.parametrize("resolved_offline", [False, True])
async def test_pending_approval_notifies_the_channel_once_without_consuming_the_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_offline: bool,
) -> None:
    runs = _Runs(event_retention_limit=2)
    manager = ChatRunManager()
    engine, _sessions, _trigger, transport = make_engine(tmp_path, trigger_run=runs.trigger)
    sent = asyncio.Event()
    original_send = transport.send_text

    async def send(*args, **kwargs):
        await original_send(*args, **kwargs)
        sent.set()

    monkeypatch.setattr(transport, "send_text", send)
    await engine.handle_inbound_text(
        make_conversation(
            kind="group", mentioned_bot=True, message_id="question", thread_id="topic"
        ),
        "Do the task",
    )
    await asyncio.wait_for(runs.started.wait(), timeout=5)
    run = runs.runs[0]
    engine.set_connected(False)
    waiting = asyncio.create_task(manager.request_approval(run, {}, ["access"], ["access"]))
    await asyncio.sleep(0)
    request_id = manager.approvals_snapshot()["requests"][0]["id"]
    # Neither bounded replay nor unrelated output is the authority for a wait.
    for _ in range(3):
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"text": "part"})
    if resolved_offline:
        manager.resolve_approval(request_id, "allow")
        assert await waiting
    engine.set_connected(True)
    if not resolved_offline:
        await asyncio.wait_for(sent.wait(), timeout=5)
        assert transport.sent_texts == [replies_module._APPROVAL_REPLY]
        assert transport.sent_reply_targets == ["question"]
        assert transport.sent_thread_ids == ["topic"]
        assert not run.claim_approval_notice(request_id)
        manager.resolve_approval(request_id, "allow")
        assert await waiting
    _answer(run, "Task complete")
    await drain(engine, 12345)
    await engine.stop()
    assert transport.sent_texts == (
        ["Task complete"] if resolved_offline else [replies_module._APPROVAL_REPLY, "Task complete"]
    )


@pytest.mark.parametrize("first_recorded", [True, False], ids=["recorded", "live-only"])
async def test_an_answer_finished_while_the_adapter_restarts_reaches_the_next_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_recorded: bool,
) -> None:
    runs = _Runs()
    engine, _sessions, _trigger, first = make_engine(tmp_path, trigger_run=runs.trigger)
    first_ready, second_ready = asyncio.Event(), asyncio.Event()
    claiming, release = asyncio.Event(), asyncio.Event()
    replies = engine._replies
    deliver, claim = replies._deliver, replies._claim
    if not first_recorded:
        state = channel_state(tmp_path)
        owe = state.owe_reply

        def fail_first_promotion(channel_id: str, reply: PendingReply, **kwargs: Any) -> bool:
            if reply.run_id == "run-0":
                raise OSError("Run write failed")
            return owe(channel_id, reply, **kwargs)

        monkeypatch.setattr(state, "owe_reply", fail_first_promotion)

    async def ready(ids: Any, plan: Any, text: Any, **kwargs: Any) -> None:
        (first_ready if text == "first answer" else second_ready).set()
        await deliver(ids, plan, text, **kwargs)

    async def delay_first_claim(ids: Any) -> Any:
        if not claiming.is_set():
            claiming.set()
            await release.wait()
        return await claim(ids)

    monkeypatch.setattr(replies, "_deliver", ready)
    monkeypatch.setattr(replies, "_claim", delay_first_claim)
    await engine.handle_inbound_text(make_conversation(), "first")
    await engine.handle_inbound_text(make_conversation(), "second")
    await asyncio.wait_for(runs.started.wait(), timeout=5)

    # The adapter stops; its Run answers while no adapter is connected.
    engine.set_connected(False)
    _answer(runs.runs[0], "first answer")
    await first_ready.wait()
    assert first.sent == []
    second = FakeTransport()
    connect(engine, second)
    await claiming.wait()
    while len(runs.runs) < 2:
        await asyncio.sleep(0)
    _answer(runs.runs[1], "second answer")
    await second_ready.wait()
    release.set()
    await drain(engine, 12345)
    await engine.stop()

    # The answer waited for the restarted adapter, and the queued message was
    # still processed.
    assert first.sent == []
    assert second.sent == [("12345", "first answer"), ("12345", "second answer")]
    assert channel_state(tmp_path).take_pending_replies("tg-assistant", "next") == ([], 0)


@pytest.mark.parametrize("reconnect", ["replacement", "stop", "other-account"])
async def test_adapter_lost_during_send_claim_preserves_owed_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reconnect: str
) -> None:
    runs = _Runs()
    engine, sessions, _trigger, old_transport = make_engine(tmp_path, trigger_run=runs.trigger)
    state = channel_state(tmp_path)
    run_async = state.run_async
    claim_settled, released = asyncio.Event(), asyncio.Event()
    new_transport = FakeTransport()
    other_transport = FakeTransport()
    if reconnect == "other-account":
        engine.config.platform = "whatsapp"
        monkeypatch.setattr(old_transport, "reply_target", "12345", raising=False)
        monkeypatch.setattr(new_transport, "reply_target", "12345", raising=False)
        monkeypatch.setattr(other_transport, "reply_target", "wa_other", raising=False)
    stale_send = AsyncMock(side_effect=ChannelError("adapter closed", possibly_delivered=True))
    monkeypatch.setattr(old_transport, "send_text", stale_send)

    async def disconnect_after_claim(function: Any, *args: Any, **kwargs: Any) -> Any:
        result = await run_async(function, *args, **kwargs)
        if function == state.claim_reply and not claim_settled.is_set():
            engine.set_connected(False)
            if reconnect != "stop":
                connect(engine, other_transport if reconnect == "other-account" else new_transport)
            claim_settled.set()
        if function in (state.release_reply, state.settle_reply):
            released.set()
        return result

    monkeypatch.setattr(state, "run_async", disconnect_after_claim)
    try:
        await engine.handle_inbound_text(make_conversation(), "hello")
        await runs.started.wait()
        run = runs.runs[0]
        sessions.get(_ADDRESS).start_run(run.id)
        _record_history(sessions, run.id, "answer", "completed")
        _answer(run, "answer")
        await released.wait()
        if reconnect == "other-account":
            assert other_transport.sent == []
            assert state.take_pending_replies(engine.config.id, "inspector")[0]
            connect(engine, new_transport)
        if reconnect != "stop":
            await drain(engine, 12345)
    finally:
        await engine.stop()

    stale_send.assert_not_awaited()
    if reconnect != "stop":
        assert new_transport.sent == [("12345", "answer")]
    else:
        replacement, _, recovered = await _next_engine(tmp_path)
        try:
            assert recovered.sent == [("12345", "answer")]
        finally:
            await replacement.stop()
    assert state.take_pending_replies("tg-assistant", "later") == ([], 0)


def _record_history(
    sessions: ChatSessionManager, run_id: str, output: str | None, ending: str | None
) -> None:
    """Write what the Run left in its Session; ``ending`` is ``status`` or ``status:reason``."""
    session = sessions.get(_ADDRESS)
    if output is not None:
        session.for_run(run_id).append(
            ChatMessage.assistant(model="model", content=output, interrupted=ending != "completed")
        )
    if ending is not None:
        status, _, reason = ending.partition(":")
        now = utc_now_timestamp()
        session._store.execution.finish_run(
            _ADDRESS,
            SessionRunCompletion(
                run_id=run_id,
                status=status,
                timing={"started_at": now, "completed_at": now, "duration_ms": 0},
                iteration_count=1,
                completion_reason=reason or None,
            ),
        )


@pytest.mark.parametrize("hold_run_write", [False, True], ids=["admission-write", "run-write"])
@pytest.mark.parametrize(
    ("output", "ending", "reply"),
    [
        # vBot shut down mid-answer: the chat gets the partial answer the Run kept.
        ("partial answer", "cancelled:shutdown", "partial answer"),
        # The process ended before the Run's end was recorded.
        ("partial answer", None, "partial answer"),
        (None, None, content_module._INTERRUPTED_REPLY),
        ("full answer", "completed", "full answer"),
        (None, "cancelled:user", content_module._CANCELLED_REPLY),
    ],
    ids=["shutdown-partial", "crash-partial", "crash-nothing", "completed", "cancelled"],
)
async def test_a_run_answer_an_ended_engine_owed_is_sent_once_from_session_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str | None,
    ending: str | None,
    reply: str,
    hold_run_write: bool,
) -> None:
    runs = _Runs()
    engine, sessions, _trigger, first = make_engine(tmp_path, trigger_run=runs.trigger)
    state = channel_state(tmp_path)
    run_async = state.run_async
    write_waiting, release_write = asyncio.Event(), asyncio.Event()

    async def hold_write(function: Any, *args: Any, **kwargs: Any) -> Any:
        if function == state.owe_reply and (args[1].run_id is not None) == hold_run_write:
            write_waiting.set()
            await release_write.wait()
        return await run_async(function, *args, **kwargs)

    monkeypatch.setattr(state, "run_async", hold_write)
    await engine.handle_inbound_text(make_conversation(), "hello")
    await asyncio.wait_for(runs.started.wait(), timeout=5)
    await asyncio.wait_for(write_waiting.wait(), timeout=5)
    # Stop while admission or its promotion to a Run answer is still being
    # recorded. Drain the cancelled worker before letting that write finish.
    worker = engine._chat_workers["12345"]
    stopping = asyncio.create_task(engine.stop())
    try:
        await asyncio.gather(worker, return_exceptions=True)
    finally:
        release_write.set()
        await stopping
    run_id = runs.runs[0].id
    sessions.get(_ADDRESS).start_run(run_id)
    _record_history(sessions, run_id, output, ending)

    history = ChatSession.load_run_messages_async
    reads = 0

    async def load_when_available(session: ChatSession, run_id: str) -> list[ChatMessage]:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise DatabaseUnavailableError("temporarily locked")
        return await history(session, run_id)

    take = state.take_pending_replies
    locked = True

    def take_when_available(*args: Any) -> tuple[list[PendingReply], int]:
        nonlocal locked
        if locked:
            locked = False
            raise DatabaseUnavailableError("Channel state temporarily locked")
        return take(*args)

    monkeypatch.setattr(state, "take_pending_replies", take_when_available)
    monkeypatch.setattr(ChatSession, "load_run_messages_async", load_when_available)
    monkeypatch.setattr(replies_module, "_retry_sleep", AsyncMock())
    _next, _sessions, transport = await _next_engine(tmp_path)
    _later, _sessions, later = await _next_engine(tmp_path)

    assert reads == 2
    assert first.sent == []
    assert transport.sent == [("12345", reply)]
    assert later.sent == []


async def test_whatsapp_recovers_only_the_paired_accounts_conversation_and_replies(
    tmp_path: Path,
) -> None:
    config = replace(
        make_config(dm_scope="main"), id="phone", platform="whatsapp", allowed_chat_ids=["self"]
    )
    sessions = make_sessions(tmp_path)
    engine = make_channel_engine(tmp_path, config, make_trigger_service(AsyncMock()), sessions)
    state = channel_state(tmp_path, config.id)
    for route in ("self", "wa_second"):
        state.owe_reply(
            config.id,
            PendingReply(
                id=route,
                owner="previous",
                created_at=utc_now_timestamp(),
                reply_plan=ReplyPlanFacts(config.id, route),
            ),
        )
    try:
        engine.start()
        await settle_replies(engine)
        assert len(state.take_pending_replies(config.id, "inspector")[0]) == 2

        class AccountTransport(FakeTransport):
            def __init__(self, reply_target: str) -> None:
                super().__init__()
                self.reply_target = reply_target

        for route, expected_session in (
            ("wa_second", "ch-phone-wa_5fsecond"),
            ("self", "ch-phone-main"),
        ):
            transport = AccountTransport(route)
            connect(engine, transport)
            await settle_replies(engine)
            assert [target for target, _text in transport.sent] == [route]
            conversation = replace(
                make_conversation(chat_id=route, user_id=route),
                channel_id=config.id,
                platform="whatsapp",
            )
            location = await engine.ensure_channel_session(conversation)
            assert location.session_id == expected_session
            metadata = sessions.get_metadata(
                SessionAddress(None, config.agent_id, location.session_id)
            )
            assert metadata["platform_conv_id"] == "self"
            assert metadata["last_reply_target"]["platform_target"] == route
            if route == "wa_second":
                assert [
                    reply.id for reply in state.take_pending_replies(config.id, "inspector")[0]
                ] == ["self"]
    finally:
        await engine.stop()


@pytest.mark.parametrize("ending", ["running", "ended", "during-scan"])
async def test_a_run_still_running_when_its_engine_ended_is_relayed_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    runs = _Runs(event_retention_limit=4)
    engine, sessions, _trigger, first = make_engine(tmp_path, trigger_run=runs.trigger)
    await engine.handle_inbound_text(make_conversation(), "hello")
    await asyncio.wait_for(runs.started.wait(), timeout=5)
    await engine.stop()
    run = runs.runs[0]
    sessions.get(_ADDRESS).start_run(run.id)
    _record_history(sessions, run.id, "preserved partial", None)
    run.emit(
        ASSISTANT_OUTPUT_EVENT,
        {"message": {"content": "preserved partial", "interrupted": True}},
    )
    # The next engine's replay begins after the preserved answer fragment.
    for _ in range(5):
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "x"})

    def finish() -> None:
        _record_history(sessions, run.id, " continuation", "completed")
        _answer(run, " continuation")

    transport = FakeTransport()
    if ending == "ended":

        @contextlib.asynccontextmanager
        async def activity(_target: str, _thread: str | None = None) -> AsyncIterator[None]:
            # The Run was still running at lookup, but finished while the
            # transport established its activity indicator, before subscribe.
            finish()
            yield

        monkeypatch.setattr(transport, "activity_indicator", activity)

    engine, _sessions, _trigger, transport = make_engine(
        tmp_path, running_run=None if ending == "during-scan" else run, transport=transport
    )
    scanning, resume = asyncio.Event(), asyncio.Event()
    if ending == "during-scan":
        state = channel_state(tmp_path)
        run_async = state.run_async

        async def delay_scan(function: Any, *args: Any, **kwargs: Any) -> Any:
            if function == state.take_pending_replies:
                scanning.set()
                await resume.wait()
            return await run_async(function, *args, **kwargs)

        monkeypatch.setattr(state, "run_async", delay_scan)
    engine.start()
    if ending == "during-scan":
        await scanning.wait()
        finish()
        # A late live relay arrived before the old reply was recovered.
        await engine.relay_run(run, ReplyPlanFacts(engine.config.id, "12345"))
        resume.set()
    elif ending == "running":
        async with asyncio.timeout(5):
            while run.subscriber_count == 0:
                await asyncio.sleep(0)
        finish()
    await settle_replies(engine)

    assert first.sent == []
    assert transport.sent == [("12345", "preserved partial continuation")]
    assert channel_state(tmp_path).take_pending_replies("tg-assistant", "later") == ([], 0)
    await engine.stop()


@pytest.mark.parametrize(
    "restoration", ["restored", "missing", "failed", "older_record", "replaced_bot"]
)
async def test_work_an_ended_engine_never_answered_gets_notices_and_usable_tap_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restoration: str
) -> None:
    storage = channel_state(tmp_path)
    runs = _Runs()
    bot_id = 999
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-100],
        bot_id=bot_id,
        response_mode="all",
        admin_user_ids=["50"],
        trigger_run=runs.trigger,
        run_button_binding_registry=storage,
    )
    engine = adapter._engine
    conversation = make_conversation(chat_id=-100, kind="group", thread_id="7")
    await engine.handle_inbound_text(conversation, "first")
    await asyncio.wait_for(runs.started.wait(), timeout=5)
    # The serialized taps wait behind the running first message. Each tap
    # must keep its own origin, reply reference and topic in the same chat.
    taps = []
    for binding_id, thread_id, message_id in [("binding", "7", "777"), ("other", "8", "888")]:
        sessions.create("assistant", session_id=binding_id)
        storage.save_run_button_binding(
            "tg-assistant",
            RunButtonBinding(
                id=binding_id,
                platform_target="-100",
                thread_id=thread_id,
                origin_session_id=binding_id,
                original_button_data=("run:done",),
                created_at=utc_now_timestamp(),
                bot_id=bot_id if binding_id == "binding" else None,
            ),
        )
        data = bound_run_callback_data(binding_id, 0)
        tap = InteractionEvent(
            platform="telegram",
            channel_id="tg-assistant",
            chat_id="-100",
            user_id="50",
            message_id=message_id,
            thread_id=thread_id,
            data=data,
            buttons=((InteractionButton(label="Done", data=data),),),
        )
        tap_conversation = replace(
            conversation, message_id=message_id, thread_id=thread_id, telegram_bot_id=bot_id
        )
        taps.append((tap_conversation, tap))
        update = make_callback_update(
            chat_id=-100,
            message_id=int(message_id),
            data=data,
            inline_keyboard=[[SimpleNamespace(text="Done", callback_data=data)]],
        )
        update.effective_message.message_thread_id = int(thread_id)
        update.effective_message.is_topic_message = True
        await adapter._handle_callback_query(update, None)
        # A duplicate tap closes the original keyboard too, but may not lose the
        # accepted tap's durable retry context.
        await adapter._handle_callback_query(update, None)
        assert bot.edit_message_reply_markup.await_args.kwargs["reply_markup"] is None
        assert await engine.trigger_interaction_reply(tap_conversation, tap) == "already_handled"
    # This message is still waiting for the preceding taps to select their Session.
    await engine.handle_inbound_text(conversation, "second")
    await adapter.stop()

    if restoration == "missing":
        storage.discard_run_button_binding("tg-assistant", "binding")
    elif restoration == "failed":
        restore = storage.restore_run_button_binding

        def fail_restore(channel_id: str, binding_id: str) -> bool:
            if binding_id == "binding":
                raise RuntimeError("binding restore unavailable")
            return restore(channel_id, binding_id)

        monkeypatch.setattr(storage, "restore_run_button_binding", fail_restore)
    elif restoration in ("older_record", "replaced_bot"):
        # One tap has its bot only in the binding, the other only in the admission.
        for pending in storage.take_pending_replies("tg-assistant", "inspector")[0]:
            if pending.binding_id == "binding":
                if restoration == "older_record":
                    pending = replace(pending, retry_keyboard=None)
                storage.owe_reply("tg-assistant", replace(pending, recovery_bot_id=None))

    resumed_runs = _Runs()
    _next = make_channel_engine(
        tmp_path,
        engine.config,
        make_trigger_service(resumed_runs.trigger),
        sessions,
        run_button_binding_registry=storage,
        access_registry=MemoryChannelAccessRegistry(["50"]),
    )
    transport = FakeTransport()
    monkeypatch.setattr(
        transport, "bot_id", 1000 if restoration == "replaced_bot" else bot_id, raising=False
    )
    connect(_next, transport)
    _next.start()
    await settle_replies(_next)
    ordinary = [
        ("-100", content_module._INTERRUPTED_REPLY),
        ("-100", replies_module._UNANSWERED_MESSAGE_REPLY),
    ]
    if restoration == "replaced_bot":
        assert sorted(transport.sent) == sorted(ordinary)
        assert storage.take_pending_replies("tg-assistant", "later") == ([], 0)
        for tap_conversation, tap in taps:
            assert await _next.trigger_interaction_reply(tap_conversation, tap) == "already_handled"
        await _next.stop()
        return

    retry_available = restoration == "restored"
    tap_notice = (
        replies_module._UNANSWERED_TAP_ONLY_REPLY
        if retry_available
        else replies_module._UNANSWERED_TAP_UNAVAILABLE_REPLY
    )
    assert sorted(transport.sent) == sorted(
        [
            *ordinary,
            ("-100", tap_notice),
            ("-100", replies_module._UNANSWERED_TAP_ONLY_REPLY),
        ]
    )
    retry_targets = {
        thread_id: (reply_to, buttons)
        for thread_id, reply_to, buttons in zip(
            transport.sent_thread_ids,
            transport.sent_reply_targets,
            transport.sent_buttons,
            strict=True,
        )
        if buttons is not None
    }
    available_taps = taps if retry_available else taps[1:]
    assert retry_targets == {
        tap.thread_id: (tap.message_id, [list(tap.buttons[0])]) for _, tap in available_taps
    }
    for tap_conversation, tap in available_taps:
        # The reissued wire keyboard admits exactly one new tap to the origin.
        assert await _next.trigger_interaction_reply(tap_conversation, tap) == "enqueued"
        assert await _next.trigger_interaction_reply(tap_conversation, tap) == "already_handled"
        await asyncio.wait_for(resumed_runs.started.wait(), timeout=5)
        expected_origin = "binding" if tap.thread_id == "7" else "other"
        assert resumed_runs.runs[-1].session_id == expected_origin
        _answer(resumed_runs.runs[-1], "done")
        await drain(_next, -100)
        resumed_runs.started.clear()
    await _next.stop()


async def test_a_refused_run_answer_keeps_its_retry_time_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _Runs()
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=runs.trigger
    )
    engine = adapter._engine
    sleeping = asyncio.Event()

    async def stop_in_wait(delay: float) -> None:
        assert delay >= 90
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(replies_module, "_retry_sleep", stop_in_wait)
    bot.send_message.side_effect = RetryAfter(90)
    await engine.handle_inbound_text(make_conversation(), "question")
    await runs.started.wait()
    run = runs.runs[0]
    sessions.get(_ADDRESS).start_run(run.id)
    _record_history(sessions, run.id, "answer", "completed")
    _answer(run, "answer")
    await sleeping.wait()
    assert bot.send_message.await_count == 1
    await adapter.stop()
    retry_wait = AsyncMock()
    monkeypatch.setattr(replies_module, "_retry_sleep", retry_wait)
    next_engine, _sessions, restored = await _next_engine(tmp_path)
    assert retry_wait.await_args_list[0].args[0] > 80
    assert restored.sent == [("12345", "answer")]
    assert channel_state(tmp_path).take_pending_replies("tg-assistant", "later") == ([], 0)
    await next_engine.stop()


@pytest.mark.parametrize("stop_during", ["failed-claim", "release"])
async def test_shutdown_releases_every_unsent_claim_of_a_failed_grouped_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_during: str
) -> None:
    engine, _sessions, _trigger, transport = make_engine(tmp_path)
    state = channel_state(tmp_path)
    channel_id = "tg-assistant"
    for reply_id in ("first", "second", "third"):
        state.owe_reply(
            channel_id,
            PendingReply(
                id=reply_id,
                reply_plan=ReplyPlanFacts(channel_id=channel_id, platform_target="12345"),
                owner="earlier-engine",
                created_at=utc_now_timestamp(),
            ),
        )
    paused, resume = asyncio.Event(), asyncio.Event()
    claims: list[str] = []
    run_async = state.run_async

    async def interrupt_recovery(operation: Any, *args: Any, **kwargs: Any) -> Any:
        if operation == state.claim_reply:
            claims.append(args[-1])
            if args[-1] == "third":
                if stop_during == "failed-claim":
                    paused.set()
                    await resume.wait()
                raise OSError("claim storage unavailable")
        result = await run_async(operation, *args, **kwargs)
        if operation == state.release_reply and args[-1] == "first" and stop_during == "release":
            paused.set()
            await resume.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(state, "run_async", interrupt_recovery)
        engine.start()
        stopping = None
        try:
            await asyncio.wait_for(paused.wait(), timeout=1)
            stopping = asyncio.create_task(engine.stop())
            await asyncio.sleep(0)  # Deliver stop before resuming the database operation.
        finally:
            resume.set()
            if stopping is not None:
                await stopping
            else:
                await engine.stop()
    assert claims == ["first", "second", "third"]
    assert transport.sent == []
    owed, dropped = state.take_pending_replies(channel_id, "replacement")
    assert dropped == 0
    assert {reply.id for reply in owed} == {"first", "second", "third"}

    next_engine, _sessions, restored = await _next_engine(tmp_path)
    try:
        assert len(restored.sent) == 1
        assert state.take_pending_replies(channel_id, "after") == ([], 0)
    finally:
        await next_engine.stop()


@pytest.mark.parametrize("answer", ["answer", "[SILENT]"])
async def test_live_answer_settles_the_admission_when_recording_the_run_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    runs = _Runs()
    engine, _, _, transport = make_engine(tmp_path, trigger_run=runs.trigger)
    state = channel_state(tmp_path)
    run_async = state.run_async

    async def fail_promotion(function: Any, *args: Any, **kwargs: Any) -> Any:
        if function == state.owe_reply and args[1].run_id is not None:
            raise OSError("Run write failed")
        return await run_async(function, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(state, "run_async", fail_promotion)
        try:
            await engine.handle_inbound_text(make_conversation(), "hello")
            await runs.started.wait()
            _answer(runs.runs[0], answer)
            await drain(engine, 12345)
        finally:
            await engine.stop()
    assert transport.sent_texts == ([] if answer == "[SILENT]" else [answer])
    assert state.take_pending_replies("tg-assistant", "next") == ([], 0)


@pytest.mark.parametrize("failures", [1, 3], ids=["transient", "until-restart"])
async def test_an_answer_waits_for_its_durable_send_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    runs = _Runs()
    engine, sessions, _trigger, transport = make_engine(tmp_path, trigger_run=runs.trigger)
    state = channel_state(tmp_path)
    run_async = state.run_async
    retrying, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def fail_claim(function: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        if function == state.claim_reply:
            attempts += 1
            if attempts <= failures:
                raise OSError("claim storage unavailable")
        return await run_async(function, *args, **kwargs)

    async def retry(_attempt: int) -> None:
        retrying.set()
        await release.wait()

    monkeypatch.setattr(state, "run_async", fail_claim)
    monkeypatch.setattr(replies_module, "sleep_for_retry", retry)
    await engine.handle_inbound_text(make_conversation(), "hello")
    await runs.started.wait()
    run = runs.runs[0]
    sessions.get(_ADDRESS).start_run(run.id)
    _record_history(sessions, run.id, "answer", "completed")
    _answer(run, "answer")
    try:
        await retrying.wait()
        assert transport.sent == []
    finally:
        release.set()
    await drain(engine, 12345)
    await engine.stop()
    assert transport.sent == ([("12345", "answer")] if failures == 1 else [])

    _next, _sessions, recovered = await _next_engine(tmp_path)
    _later, _sessions, later = await _next_engine(tmp_path)
    assert recovered.sent == ([] if failures == 1 else [("12345", "answer")])
    assert later.sent == []
    assert state.take_pending_replies("tg-assistant", "after") == ([], 0)


@pytest.mark.parametrize("connected_bot", [17, 18])
async def test_an_interrupted_extension_action_reports_uncertainty_only_to_its_original_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connected_bot: int
) -> None:
    engine, _, _, _ = make_engine(tmp_path)
    claim = stored_telegram_update(tmp_path)
    destination = make_conversation()
    async with engine.external_action(destination, claim, bot_id=17) as admitted:
        assert admitted
        # Read the committed record from a fresh engine while the first handler
        # has not returned. These are the rows a hard process stop would leave.
        replacement, _, _, transport = make_engine(tmp_path)
        monkeypatch.setattr(transport, "bot_id", connected_bot, raising=False)
        replacement.start()
        await settle_replies(replacement)
        assert bool(transport.sent) is (connected_bot == 17)
        if transport.sent:
            assert "Check whether" in transport.sent_texts[0]
        async with replacement.external_action(destination, claim, bot_id=17) as replayed:
            assert not replayed
        await replacement.stop()
    await engine.stop()
