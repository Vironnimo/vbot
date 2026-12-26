"""Channels: outbound delivery, completion relays and origin-bound Run buttons."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import ChatMigrated

from core.channels import (
    ChannelAdapterContext,
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
    ChannelStorage,
)
from core.channels import _delivery as delivery_module
from core.channels.adapter import RouteFacts, parse_bound_run_callback_data
from core.channels.channels import ChannelService
from core.channels.state import ChannelStateStore
from core.channels.telegram import TelegramChannelAdapter
from core.chat import ReplySurface
from core.database import DatabaseUnavailableError
from core.extensions import InteractionButton
from core.runs import ASSISTANT_OUTPUT_EVENT, Run, RunAdmissionBlockedError, RunKind, RunStatus
from core.sessions import ChatSessionManager, SessionAddress, SessionNotFoundError
from tests.core.channels.channels_test_support import (
    BlockingAdapter,
    make_config,
    make_service,
    start_with_adapter,
)
from tests.core.channels.channels_test_support import (
    saved_run_button_ids as _saved_run_button_ids,
)
from tests.core.channels.engine_test_support import (
    CHANNEL_GROUP_REPLY_SURFACE,
    connect,
    drain,
    make_conversation,
    make_trigger_service,
    settle_replies,
)
from tests.core.channels.telegram_test_support import TelegramBotStub

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_ORIGIN = RouteFacts(agent_id="assistant", session_id="origin-session")


def _origin_sessions(tmp_path: Path) -> ChatSessionManager:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    sessions.create("assistant", session_id="origin-session")
    return sessions


async def _send_run_button(service: ChannelService, origin: RouteFacts = _ORIGIN) -> None:
    await service.send(
        "tg-assistant",
        "Shopping",
        "12345",
        buttons=[[InteractionButton(label="Done", data="run:done")]],
        run_origin=origin,
    )


async def test_send_reaches_the_running_adapter_after_validating_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter)
    rows = [[InteractionButton(label="Milk ⬜", data="chk:milk")]]
    try:
        await service.send("tg-assistant", "    Hello\n", "12345")
        await service.send(
            "tg-assistant",
            "Shopping",
            "12345",
            buttons=rows,
            expected_agent_id="assistant",
            expected_platform="telegram",
        )
        with pytest.raises(ChannelConfigError) as changed:
            await service.send(
                "tg-assistant", "stale destination", "12345", expected_agent_id="another"
            )
        assert not changed.value.possibly_delivered
        with pytest.raises(ChannelConfigError) as changed_platform:
            await service.send(
                "tg-assistant", "stale platform", "12345", expected_platform="discord"
            )
        assert not changed_platform.value.possibly_delivered
        # Empty data, and 65 bytes of data (one over Telegram's 64-byte cap),
        # fail on every platform before the adapter is reached.
        for data in ("", "d" * 65):
            with pytest.raises(ChannelConfigError):
                await service.send(
                    "tg-assistant", "hi", "12345", buttons=[[InteractionButton("x", data)]]
                )

        assert adapter.sent_messages == [("    Hello\n", "12345"), ("Shopping", "12345")]
        assert adapter.sent_buttons == [None, rows]
    finally:
        await service.aclose()
        service.close()

    with pytest.raises(ChannelNotFoundError):
        await service.send("tg-assistant", "hello", "12345")


@pytest.mark.parametrize("failure", ["timeout", "exit", "cancelled"])
async def test_unconfirmed_extension_send_is_not_repeated_or_propagated_to_another_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    adapters = {channel_id: BlockingAdapter() for channel_id in ("one", "two")}
    for channel_id in adapters:
        ChannelStorage(tmp_path).save(make_config(channel_id, platform="matrix"))
    service = make_service(tmp_path)
    service.register_platform(object(), "matrix", "Matrix", lambda config, _: adapters[config.id])
    release = asyncio.Event()
    attempts = []

    async def broken(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        if failure == "exit":
            raise SystemExit
        if failure == "cancelled":
            raise asyncio.CancelledError
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    monkeypatch.setattr(adapters["one"], "send", broken)
    monkeypatch.setattr("core.channels.platforms._EXTENSION_IO_TIMEOUT_SECONDS", 0)
    try:
        service.start()
        await adapters["one"].started.wait()
        with pytest.raises(ChannelError) as error:
            await service.send("one", "Hello", "room")
        assert error.value.possibly_delivered and not error.value.retryable
        if failure == "timeout":
            with pytest.raises(ChannelError) as busy:
                await service.send("one", "Another message", "room")
            assert not busy.value.possibly_delivered and busy.value.retryable
        await service.send("two", "Hello", "room")
        assert adapters["two"].sent_messages == [("Hello", "room")]
        assert len(attempts) == 1
    finally:
        release.set()
        await service.aclose()
        service.close()


async def test_channel_retry_keeps_the_original_topic_and_member_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(allowed_chat_ids=["12345"])
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    service = make_service(tmp_path, chat_sessions=sessions)
    adapter = BlockingAdapter()
    monkeypatch.setattr(adapter, "bot_id", 42, raising=False)
    monkeypatch.setattr(service, "_create_adapter", lambda _config: adapter)
    trigger = AsyncMock()
    monkeypatch.setattr(service, "_trigger_service", make_trigger_service(trigger))
    conversation = replace(
        make_conversation(kind="group", message_id="11", thread_id="7", mentioned_bot=True),
        telegram_bot_id=42,
    )
    try:
        service.start_channel(config.id)
        await adapter.started.wait()
        engine = service._connections.active_engine(config.id)
        connect(engine, adapter)
        route = await engine.ensure_channel_session(conversation)
        address = SessionAddress(None, route.agent_id, route.session_id)
        generation = (await sessions.get_async(address)).generation_id
        assert generation is not None

        def attempt(run_id: str, *, admitted: bool = True) -> Run:
            run = Run(
                run_id=run_id,
                agent_id=address.agent_id,
                session_id=address.session_id,
                expected_session_generation_id=generation,
                run_kind=RunKind.CHANNEL,
            )
            if admitted:
                run._mark_admitted()
            return run

        async def retry(previous: Run, *, generation_id: str = generation) -> Run:
            return await service.retry_run(
                address,
                generation_id=generation_id,
                run_id=previous.id,
                message="Continue",
                reply_surface=CHANNEL_GROUP_REPLY_SURFACE,
            )

        original, failed, final = attempt("first"), attempt("second"), attempt("third")
        conflict = attempt("conflict", admitted=False)
        conflict.mark_failed(RunAdmissionBlockedError("superseded"))
        original.mark_failed(RuntimeError("first"))
        final.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Done."}})
        final.mark_completed("Done.")
        trigger.return_value = original
        assert await engine.handle_inbound_text(conversation, "Question")
        await drain(engine, conversation.chat_id)
        surface = CHANNEL_GROUP_REPLY_SURFACE
        assert service.can_retry_run(address, original.id, surface)
        assert not service.can_retry_run(address, original.id, None)
        assert not service.can_retry_run(
            address, original.id, replace(surface, conversation_kind="direct")
        )
        assert not service.can_retry_run(replace(address, agent_id="other"), original.id, surface)
        with pytest.raises(RunAdmissionBlockedError):
            await retry(original, generation_id="replaced")

        def replace_bot(*args: Any, **kwargs: Any) -> None:
            monkeypatch.setattr(adapter, "bot_id", 43)
            kwargs["start_guard"]()

        trigger.side_effect = replace_bot
        with pytest.raises(RunAdmissionBlockedError):
            await retry(original)
        assert not service.can_retry_run(address, original.id, surface)
        monkeypatch.setattr(adapter, "bot_id", 42)
        trigger.side_effect = [conflict, failed, final]
        with pytest.raises(RunAdmissionBlockedError):
            await retry(original)
        await settle_replies(engine)
        assert len(adapter.replies) == 1

        # A later route update in this shared Session cannot retarget either
        # the automatic answer or the retry's Tools.
        await engine.ensure_channel_session(replace(conversation, thread_id="8"))
        for previous in (original, failed):
            if await retry(previous) is failed:
                await failed.notify_completion(RunStatus.FAILED)
                failed.mark_failed(RuntimeError("second"))
            await settle_replies(engine)
            assert not service.can_retry_run(address, previous.id, surface)
            first = trigger.await_args_list[0].kwargs
            current = trigger.await_args_list[-1].kwargs
            assert current["retry_of"] == previous.id
            assert current["internal"] and current["run_kind"] == RunKind.CHANNEL
            assert current["expected_session_generation_id"] == generation
            assert current["reply_surface"] is first["reply_surface"]
            assert current["reply_surface"].message_id == "11"
            assert current["tool_denial_resolver"] is first["tool_denial_resolver"] is not None
        assert adapter.replies[-1] == ("12345", "7", "Done.")
        assert not service.can_retry_run(address, final.id, surface)
    finally:
        await service.aclose()
        service.close()


async def test_completion_run_relays_to_persisted_channel_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    session_id = "ch-tg-assistant-12345"
    target = {"channel_id": "tg-assistant", "platform_target": "12345", "thread_id": "77"}
    session = sessions.create(
        "assistant", session_id=session_id, metadata={"last_reply_target": target}
    )
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter, chat_sessions=sessions)
    engine = service._connections.active_engine("tg-assistant")
    connect(engine, adapter)
    run = Run(
        run_id="completion-run",
        agent_id="assistant",
        session_id=session_id,
        expected_session_generation_id=session.generation_id,
    )
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Done."}})
    run.mark_completed("Done.")
    surface = ReplySurface.channel(
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="tg-assistant",
    )
    try:
        await service.relay_completion_run(run, surface)
        await settle_replies(engine)
        sessions.set_metadata(
            session.address, {"last_reply_target": {**target, "platform": "discord"}}
        )
        with pytest.raises(ChannelConfigError):
            await service.relay_completion_run(run, surface)
        sessions.set_metadata(session.address, {"last_reply_target": target})
        # A platform change saves the replacement config before draining this engine.
        service._storage.save(replace(make_config(), platform="discord"))
        with pytest.raises(ChannelConfigError):
            await service.relay_completion_run(
                run, replace(surface, platform="discord", platform_display_name="Discord")
            )
        service._storage.save(make_config())
        sessions.delete(session.address)
        sessions.create("assistant", session_id=session_id, metadata={"last_reply_target": target})
        with pytest.raises(SessionNotFoundError):
            await service.relay_completion_run(run, surface)
    finally:
        await service.aclose()
        service.close()

    assert adapter.replies == [("12345", "77", "Done.")]


async def test_a_failed_platform_preflight_and_activity_indicator_leave_live_replies_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ChannelStorage(tmp_path).save(make_config("team", platform="matrix"))
    sessions = _origin_sessions(tmp_path)
    service = make_service(tmp_path, chat_sessions=sessions)
    original = BlockingAdapter()
    created = 0
    indicator_called = asyncio.Event()

    def broken_indicator(*args: Any) -> Any:
        indicator_called.set()
        raise SystemExit

    def factory(config: ChannelConfig, context: ChannelAdapterContext) -> BlockingAdapter:
        nonlocal created
        created += 1
        if created == 1:
            context.engine.attach(cast(Any, original))
            return original
        context.engine.attach(cast(Any, BlockingAdapter()))
        raise ChannelConfigError("Missing replacement credential")

    monkeypatch.setattr(original, "activity_indicator", broken_indicator)
    service.register_platform(object(), "matrix", "Matrix", factory)
    try:
        service.start()
        await original.started.wait()
        with pytest.raises(ChannelConfigError):
            await service.restart_channel("team")
        run = Run(run_id="local-report", agent_id="assistant", session_id="origin-session")
        run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Done."}})
        run.mark_completed("Done.")
        await service.relay_run_to_chat(run, "team", "room")
        await asyncio.wait_for(
            settle_replies(service._connections.active_engine("team")), timeout=1
        )
        assert indicator_called.is_set()
        assert original.replies == [("room", None, "Done.")]
    finally:
        await service.aclose()
        service.close()


@pytest.mark.parametrize(
    ("agent_id", "project_id", "refusal"),
    [
        ("assistant", None, None),
        ("writer", None, "belongs to Agent assistant, not writer"),
        ("assistant", "alpha", "Identity Agent"),
    ],
    ids=["own-chat", "another-agents-channel", "project-session"],
)
async def test_a_run_relays_to_a_chat_of_its_agents_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: str,
    project_id: str | None,
    refusal: str | None,
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter)
    engine = service._connections.active_engine("tg-assistant")
    connect(engine, adapter)
    run = Run(run_id="cron-run", agent_id=agent_id, session_id="cron", project_id=project_id)
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Report."}})
    run.mark_completed("Report.")
    try:
        if refusal is None:
            await service.relay_run_to_chat(run, "tg-assistant", "555", thread_id="9")
        else:
            with pytest.raises(ChannelConfigError, match=refusal):
                await service.relay_run_to_chat(run, "tg-assistant", "555")
        if refusal is not None and agent_id == "writer":
            service._storage.save(replace(make_config(), agent_id=agent_id))
            with pytest.raises(ChannelConfigError):
                await service.relay_run_to_chat(run, "tg-assistant", "555")
        await settle_replies(engine)
    finally:
        await service.aclose()
        service.close()

    assert adapter.replies == ([("555", "9", "Report.")] if refusal is None else [])


@pytest.mark.parametrize(
    "change",
    ["retained", "revoked", "replaced-bot", "revoked-before-connect", "rebound-before-connect"],
)
async def test_shared_telegram_relay_follows_its_origin_and_live_grant_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    config = replace(make_config(), allowed_chat_ids=["555"], telegram_grants={"writer": ["555"]})
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    session = sessions.create("writer", session_id="cron")
    service = make_service(
        tmp_path, known_agent_ids={"writer", "assistant"}, chat_sessions=sessions
    )
    run = Run(run_id="report", agent_id="writer", session_id="cron")
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Report."}})
    run.mark_completed("Report.")
    monkeypatch.setattr(service._trigger_service, "running_run", lambda _id: run, raising=False)
    initial, replacement = BlockingAdapter(), BlockingAdapter()
    if not change.endswith("-before-connect"):
        monkeypatch.setattr(initial, "bot_id", 42, raising=False)
    monkeypatch.setattr(
        replacement, "bot_id", 43 if change == "replaced-bot" else 42, raising=False
    )
    sent, recorded = AsyncMock(), AsyncMock()
    monkeypatch.setattr(replacement, "send_text", sent)
    monkeypatch.setattr(replacement, "record_reply_origin", recorded, raising=False)
    monkeypatch.setattr(service, "_create_adapter", lambda _config, **kwargs: initial)
    try:
        # Only a running service queues a replacement while the old adapter drains.
        service.start()
        await initial.started.wait()
        engine = service._connections.active_engine(config.id)
        engine.attach(cast(Any, initial))
        await settle_replies(engine)
        await service.relay_run_to_chat(run, config.id, "555", thread_id="9")
        monkeypatch.setattr(service, "_create_adapter", lambda _config, **kwargs: replacement)
        await service.update_channel(
            config.id,
            telegram_grants={} if change.startswith("revoked") else config.telegram_grants,
            token_env_var="OTHER_BOT"
            if change == "rebound-before-connect"
            else config.token_env_var,
        )
        await replacement.started.wait()
        current = service._connections.active_engine(config.id)
        connect(current, replacement)
        await settle_replies(current)
        if change == "retained":
            sent.assert_awaited_once()
            assert sent.await_args is not None
            assert sent.await_args.args == ("555", "Report.")
            assert sent.await_args.kwargs["thread_id"] == "9"
            await sent.await_args.kwargs["record_message"](123)
            recorded.assert_awaited_once_with(
                123, origin=RouteFacts("writer", "cron", session.generation_id, "writer"), bot_id=42
            )
        else:
            sent.assert_not_awaited()
        assert service._state.take_pending_replies(config.id, "check")[0] == []
    finally:
        await service.aclose()
        service.close()
        sessions.close()


async def test_a_shared_run_cannot_claim_an_approval_notice_after_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(make_config(), allowed_chat_ids=["555"], telegram_grants={"writer": ["555"]})
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    sessions.create("writer", session_id="cron")
    service = make_service(
        tmp_path, known_agent_ids={"writer", "assistant"}, chat_sessions=sessions
    )
    adapter = BlockingAdapter()
    monkeypatch.setattr(service, "_create_adapter", lambda _config: adapter)
    monkeypatch.setattr(adapter, "bot_id", 42, raising=False)
    run = Run(run_id="approval", agent_id="writer", session_id="cron")
    claim = Mock(return_value=True)

    async def notices() -> AsyncIterator[str]:
        # A committed revocation precedes the old engine's shutdown.
        service._storage.save(replace(config, telegram_grants={}))
        yield "request"
        run.mark_completed("Done.")

    monkeypatch.setattr(run, "watch_approvals", notices)
    monkeypatch.setattr(run, "claim_approval_notice", claim)
    try:
        service.start_channel(config.id)
        await adapter.started.wait()
        engine = service._connections.active_engine(config.id)
        connect(engine, adapter)
        await service.relay_run_to_chat(run, config.id, "555")
        await settle_replies(engine)
        claim.assert_not_called()
        assert not adapter.replies
    finally:
        await service.aclose()
        service.close()
        sessions.close()


async def test_an_outbound_note_lands_in_the_chats_session_unless_it_sent_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    threads: list[str] = []
    get_or_create = sessions.get_or_create

    def recorded_get_or_create(address: SessionAddress) -> object:
        threads.append(threading.current_thread().name)
        return get_or_create(address)

    monkeypatch.setattr(sessions, "get_or_create", recorded_get_or_create)
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter, chat_sessions=sessions)
    chat = SessionAddress(project_id=None, agent_id="assistant", session_id="ch-blocking-555")
    try:
        assert await service.record_outbound_note("tg-assistant", "555", "Sent: report") is True
        with pytest.raises(ChannelConfigError):
            await service.record_outbound_note(
                "tg-assistant", "555", "Wrong platform", expected_platform="discord"
            )
        with pytest.raises(ChannelConfigError):
            await service.record_outbound_note(
                "tg-assistant", "555", "Wrong Agent", expected_agent_id="other"
            )
        assert (
            await service.record_outbound_note(
                "tg-assistant", "555", "Sent again", skip_session_id=chat.session_id
            )
            is False
        )
    finally:
        await service.aclose()
        service.close()

    assert [(entry.role, entry.content) for entry in sessions.get(chat).load()] == [
        ("note", "Sent: report")
    ]
    # The note is written on the Session database's pool, off the Event Loop.
    assert len(threads) == 1 and threads[0].startswith("vbot-db-sessions")
    sessions.close()


async def test_channel_service_persists_and_rewrites_origin_bound_run_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(
        tmp_path, monkeypatch, adapter, chat_sessions=_origin_sessions(tmp_path)
    )
    try:
        await service.send(
            "tg-assistant",
            "Shopping",
            "12345",
            buttons=[
                [
                    InteractionButton(label="Milk", data="chk:milk"),
                    InteractionButton(label="Fertig", data="run:done"),
                ]
            ],
            run_origin=_ORIGIN,
        )
    finally:
        await service.aclose()
        service.close()

    sent_buttons = adapter.sent_buttons[0]
    assert sent_buttons is not None
    assert sent_buttons[0][0].data == "chk:milk"
    parsed = parse_bound_run_callback_data(sent_buttons[0][1].data)
    assert parsed is not None
    binding_id, button_index = parsed
    assert button_index == 0

    # A reopened state store proves the binding is durable, not adapter memory.
    reloaded = ChannelStateStore.open(tmp_path)
    try:
        mismatch = reloaded.claim_run_button_binding(
            "tg-assistant", binding_id, platform_target="99999", thread_id=None
        )
        claimed = reloaded.claim_run_button_binding(
            "tg-assistant", binding_id, platform_target="12345", thread_id=None
        )
        replayed = reloaded.claim_run_button_binding(
            "tg-assistant", binding_id, platform_target="12345", thread_id=None
        )
    finally:
        reloaded.close()

    assert (mismatch.status, claimed.status, replayed.status) == (
        "target_mismatch",
        "claimed",
        "consumed",
    )
    assert claimed.binding is not None
    assert claimed.binding.origin_session_id == "origin-session"
    assert claimed.binding.original_button_data == ("run:done",)


@pytest.mark.parametrize("allowed", ["-500", "-100500"], ids=["first-migration", "after-restart"])
async def test_run_button_delivery_tracks_the_confirmed_group_before_the_keyboard_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: str
) -> None:
    config = make_config(allowed_chat_ids=[allowed])
    monkeypatch.setenv(config.token_env_var, "test-token")
    ChannelStorage(tmp_path).save(config)
    service = make_service(tmp_path, chat_sessions=_origin_sessions(tmp_path))
    bot = TelegramBotStub()
    monkeypatch.setattr(TelegramChannelAdapter, "_require_bot", lambda _self: bot)

    adapter = service._create_adapter(config)
    monkeypatch.setattr(service._connections, "active_adapter", lambda _id: adapter)

    async def send(**payload: Any) -> None:
        if payload["chat_id"] == -500:
            # Creation must store the wire IDs before the first refusal or tap
            # has any opportunity to repair a binding from an older release.
            with service.database.read() as connection:
                assert tuple(
                    connection.execute(
                        "SELECT platform_target, thread_id FROM channel_run_buttons "
                        "WHERE channel_id = ?",
                        (config.id,),
                    ).fetchone()
                ) == ("-500", "7")
            raise ChatMigrated(-100500)
        assert (payload["chat_id"], payload["message_thread_id"]) == (-100500, 7)
        parsed = parse_bound_run_callback_data(
            payload["reply_markup"].inline_keyboard[0][0].callback_data
        )
        assert parsed is not None
        binding_id, _index = parsed
        claim = service._state.claim_run_button_binding
        assert (
            claim(config.id, binding_id, platform_target="-500", thread_id="7").status
            == "target_mismatch"
        )
        assert (
            claim(config.id, binding_id, platform_target="-100500", thread_id="8").status
            == "target_mismatch"
        )
        claimed = claim(config.id, binding_id, platform_target="-100500", thread_id="7")
        assert claimed.status == "claimed" and claimed.binding is not None
        assert claimed.binding.origin_session_id == _ORIGIN.session_id
        service._state.finish_run_button_claim(config.id, binding_id)

    bot.send_message.side_effect = send
    try:
        for message in ("first", "known alias"):
            await service.send(
                config.id,
                message,
                "-0500",
                thread_id="07",
                buttons=[[InteractionButton("Done", "run:done")]],
                run_origin=_ORIGIN,
                expected_agent_id=config.agent_id,
                expected_platform=config.platform,
            )
        assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [
            -500,
            -100500,
            -100500,
        ]
    finally:
        await service.aclose()
        service.close()


async def test_replacing_the_adapter_after_binding_refuses_the_prepared_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, replacement = BlockingAdapter(), BlockingAdapter()
    service = await start_with_adapter(
        tmp_path, monkeypatch, original, chat_sessions=_origin_sessions(tmp_path)
    )
    service.start()
    run_async = service._state.run_async

    async def replace_after_binding(function: Any, *args: Any, **kwargs: Any) -> Any:
        result = await run_async(function, *args, **kwargs)
        if function is delivery_module._bind_run_buttons:
            assert _saved_run_button_ids(service, "tg-assistant")
            monkeypatch.setattr(service, "_create_adapter", lambda _config, **_kwargs: replacement)
            assert await service.restart_channel("tg-assistant")
            await replacement.started.wait()
        return result

    monkeypatch.setattr(service._state, "run_async", replace_after_binding)
    try:
        with pytest.raises(ChannelError) as refused:
            async with asyncio.timeout(2):
                await _send_run_button(service)
        assert not refused.value.possibly_delivered
        assert original.stopped.is_set()
        assert original.sent_messages == replacement.sent_messages == []
        assert _saved_run_button_ids(service, "tg-assistant") == []
    finally:
        await service.aclose()
        service.close()


@pytest.mark.parametrize(
    ("origin", "error"),
    [
        (RouteFacts(agent_id="assistant", session_id="missing-session"), ChannelConfigError),
        (RouteFacts(agent_id="other-agent", session_id="foreign-session"), ChannelConfigError),
        (_ORIGIN, DatabaseUnavailableError),
        (_ORIGIN, ChannelError),
    ],
    ids=["missing-origin", "foreign-agent", "closed-session-database", "adapter-send-failure"],
)
async def test_a_refused_or_failed_run_button_send_keeps_no_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: RouteFacts,
    error: type[Exception],
) -> None:
    sessions = _origin_sessions(tmp_path)
    sessions.create("other-agent", session_id="foreign-session")
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter, chat_sessions=sessions)
    if error is DatabaseUnavailableError:
        sessions.close()
    if error is ChannelError:
        monkeypatch.setattr(adapter, "send", AsyncMock(side_effect=ChannelError("wire failed")))
    try:
        with pytest.raises(error):
            await _send_run_button(service, origin)

        assert adapter.sent_messages == []
        assert _saved_run_button_ids(service, "tg-assistant") == []
    finally:
        await service.aclose()
        service.close()


@pytest.mark.parametrize(
    "error",
    [
        ChannelError("wire unconfirmed", possibly_delivered=True),
        # An unexpected failure while sending leaves delivery unknown as well.
        RuntimeError("adapter bug"),
    ],
    ids=["possibly-delivered", "unexpected-failure"],
)
async def test_a_possibly_delivered_run_button_send_keeps_its_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(
        tmp_path, monkeypatch, adapter, chat_sessions=_origin_sessions(tmp_path)
    )
    monkeypatch.setattr(adapter, "send", AsyncMock(side_effect=error))
    try:
        with pytest.raises(type(error)):
            await _send_run_button(service)

        # A tap on a button the chat may show must still reach its origin Session.
        binding_ids = _saved_run_button_ids(service, "tg-assistant")
        assert len(binding_ids) == 1
        claim = service._state.claim_run_button_binding(
            "tg-assistant", binding_ids[0], platform_target="12345", thread_id=None
        )
        assert claim.status == "claimed"
    finally:
        await service.aclose()
        service.close()


async def test_run_button_preparation_runs_each_database_on_its_own_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = _origin_sessions(tmp_path)
    adapter = BlockingAdapter()
    service = await start_with_adapter(tmp_path, monkeypatch, adapter, chat_sessions=sessions)
    threads: dict[str, str] = {}
    session_exists = sessions.exists
    save_binding = service._state.save_run_button_binding

    def recorded_exists(address: SessionAddress) -> bool:
        threads["origin"] = threading.current_thread().name
        return session_exists(address)

    def recorded_save(channel_id: str, binding: object) -> None:
        threads["binding"] = threading.current_thread().name
        save_binding(channel_id, binding)  # type: ignore[arg-type]

    monkeypatch.setattr(sessions, "exists", recorded_exists)
    monkeypatch.setattr(service._state, "save_run_button_binding", recorded_save)
    try:
        await _send_run_button(service)

        assert adapter.sent_messages == [("Shopping", "12345")]
        assert len(_saved_run_button_ids(service, "tg-assistant")) == 1
        # The origin check on the Session pool, the binding on the Channel state's pool.
        assert threads["origin"].startswith("vbot-db-sessions")
        assert threads["binding"].startswith("vbot-db-channels")
    finally:
        await service.aclose()
        service.close()


async def test_cancel_during_run_button_preparation_discards_unsent_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(
        tmp_path, monkeypatch, adapter, chat_sessions=_origin_sessions(tmp_path)
    )
    saved = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_save = service._state.save_run_button_binding

    def blocked_save(channel_id, binding):
        original_save(channel_id, binding)
        loop.call_soon_threadsafe(saved.set)
        assert release.wait(timeout=5)

    monkeypatch.setattr(service._state, "save_run_button_binding", blocked_save)
    sending = asyncio.create_task(_send_run_button(service))
    try:
        await asyncio.wait_for(saved.wait(), timeout=2)
        sending.cancel()
        await asyncio.sleep(0)
        sending.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await sending
        assert _saved_run_button_ids(service, "tg-assistant") == []
        assert adapter.sent_messages == []
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)
        await service.aclose()
        service.close()


async def test_repeated_cancellation_waits_for_unsent_binding_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = BlockingAdapter()
    service = await start_with_adapter(
        tmp_path, monkeypatch, adapter, chat_sessions=_origin_sessions(tmp_path)
    )
    monkeypatch.setattr(adapter, "send", AsyncMock(side_effect=ChannelError("wire failed")))
    cleaning = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_discard = service._state.discard_run_button_binding

    def blocked_discard(channel_id, binding_id):
        loop.call_soon_threadsafe(cleaning.set)
        assert release.wait(timeout=5)
        original_discard(channel_id, binding_id)

    monkeypatch.setattr(service._state, "discard_run_button_binding", blocked_discard)
    sending = asyncio.create_task(_send_run_button(service))
    try:
        await asyncio.wait_for(cleaning.wait(), timeout=2)
        sending.cancel()
        await asyncio.sleep(0)
        sending.cancel()
        await asyncio.sleep(0)
        assert not sending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await sending
        assert _saved_run_button_ids(service, "tg-assistant") == []
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)
        await service.aclose()
        service.close()
