"""Channels: Channel state across platform, token and bot changes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, override

import pytest

from core.channels import (
    ChannelAdapter,
    ChannelConfig,
    ChannelConfigError,
    ChannelService,
    ChannelStorage,
)
from core.channels._conversation_routing import ChannelSessionRouting
from core.channels._conversation_work import _QueuedObservedMessage
from core.channels._email_state import MailboxWatermark, MailThread
from core.channels.adapter import PendingReply, ReplyPlanFacts, RouteFacts, RunButtonBinding
from core.channels.mail import MailboxAccount
from core.channels.state import ChannelStateStore
from core.sessions import ChatSessionManager, SessionAddress
from core.utils.timestamps import utc_now_timestamp
from tests.core.channels.channels_test_support import (
    AgentStoreStub,
    BlockingAdapter,
    DelayedStopAdapter,
    checkpoint_telegram_update,
    make_config,
    make_service,
    wait_until,
)
from tests.core.channels.engine_test_support import make_conversation

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_CHANNEL = "tg-assistant"
_BOT = 7001
_MAIN = "ch-tg-assistant-main"
_STATE_TABLES = (
    "channel_admins",
    "channel_participants",
    "channel_conversations",
    "channel_run_buttons",
    "channel_received",
    "channel_polling",
    "channel_telegram_inbox",
    "channel_telegram_outbound",
    "channel_email_mailboxes",
    "channel_email_messages",
)
_FILLED = {**dict.fromkeys(_STATE_TABLES, 1), "channel_conversations": 2}
# After a platform change only the shared direct conversation keeps its pointer.
_RESET = {**dict.fromkeys(_STATE_TABLES, 0), "channel_conversations": 1}
_TO_DISCORD: dict[str, Any] = {
    "platform": "discord",
    "token_env_var": "DISCORD_BOT_TOKEN_DC_ASSISTANT",
}


class LateWriteAdapter(DelayedStopAdapter):
    """Writes Channel state while stopping, like a drained platform update."""

    def __init__(self, *, state: ChannelStateStore, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._state = state

    @override
    async def stop(self) -> None:
        await super().stop()
        await self._state.snapshot_participant_access(_CHANNEL, "-100", "60", "Late")
        self._state.point_conversation(_CHANNEL, "ch-tg-assistant--100", "group", "ses_late")


async def _fill(service: ChannelService) -> None:
    state = service._state
    await state.snapshot_participant_access(_CHANNEL, "-100", "50", "Alice")
    await state.set_self_user_id(_CHANNEL, "50")
    await state.grant_group_admin(_CHANNEL, "-100", "51")
    await state.record_received(_CHANNEL, "-100:1")
    state.point_conversation(_CHANNEL, "ch-tg-assistant--100", "group", "ses_group")
    state.point_conversation(_CHANNEL, _MAIN, "direct", "ses_main")
    await checkpoint_telegram_update(state.telegram_inbox(_CHANNEL, _BOT, "assistant"), 42)
    state.record_telegram_messages(
        _CHANNEL, _BOT, "-100", None, (8,), RouteFacts("assistant", "ses_source", "gen_source")
    )
    state.email.save_watermark(
        _CHANNEL, "INBOX", MailboxWatermark(MailboxAccount("imap/bot", "a" * 64), 1, 7)
    )
    state.email.record_message(_CHANNEL, "<a@example.com>", MailThread("Hi", ()), outbound=False)
    state.save_run_button_binding(
        _CHANNEL,
        RunButtonBinding(
            id="binding",
            platform_target="-100",
            thread_id=None,
            origin_session_id="origin",
            original_button_data=("run:yes",),
            created_at=utc_now_timestamp(),
        ),
    )


def _state_rows(service: ChannelService) -> dict[str, int]:
    with service.database.read() as connection:
        return {
            table: int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE channel_id = ?", (_CHANNEL,)
                ).fetchone()[0]
            )
            for table in _STATE_TABLES
        }


def _recorded_platform(service: ChannelService) -> str | None:
    with service.database.read() as connection:
        row = connection.execute(
            "SELECT platform FROM channels WHERE channel_id = ?", (_CHANNEL,)
        ).fetchone()
    return None if row[0] is None else str(row[0])


async def _assert_reset(service: ChannelService) -> None:
    assert _state_rows(service) == _RESET
    assert service._state.active_session_id(_CHANNEL, _MAIN) == "ses_main"
    assert await service.channel_access(_CHANNEL) == {
        "channel_id": _CHANNEL,
        "self_user_id": None,
        "member_tools": {"mode": "selected", "allowed": ["web_search", "web_fetch"]},
        "groups": [],
    }
    assert service._state.role_for(_CHANNEL, "-100", "51") == "member"


@pytest.mark.parametrize("change", ["platform", "agent"])
async def test_a_platform_change_resets_channel_state_after_the_old_adapter_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ChannelStorage(tmp_path).save(make_config(enabled=True))
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"})
    await _fill(service)
    stop_gate = asyncio.Event()
    events: list[str] = []
    created: list[LateWriteAdapter] = []

    def create_adapter(config: ChannelConfig) -> ChannelAdapter:
        created.append(
            LateWriteAdapter(
                state=service._state,
                label=config.platform if change == "platform" else config.agent_id,
                stop_gate=stop_gate,
                events=events,
            )
        )
        return created[-1]

    monkeypatch.setattr(service, "_create_adapter", create_adapter)
    monkeypatch.setattr(service, "_preflight_adapter_start", lambda _config: None)
    service.start()
    try:
        await asyncio.wait_for(created[0].started.wait(), timeout=1)

        fields = _TO_DISCORD if change == "platform" else {"agent_id": "other"}
        old_label, new_label = (
            ("telegram", "discord") if change == "platform" else ("assistant", "other")
        )
        updating = asyncio.create_task(service.update_channel(_CHANNEL, **fields))
        await wait_until(lambda: f"stop:{old_label}:begin" in events)
        # The state waits for the old adapter to finish stopping.
        assert not updating.done()
        assert _recorded_platform(service) == "telegram"
        assert _state_rows(service) == _FILLED

        stop_gate.set()
        await asyncio.wait_for(updating, timeout=5)
        await wait_until(lambda: f"start:{new_label}" in events)

        assert events.index(f"stop:{old_label}:end") < events.index(f"start:{new_label}")
        # The old adapter's last write landed before the reset, so it is gone too.
        if change == "platform":
            assert _recorded_platform(service) == "discord"
            await _assert_reset(service)
        else:
            assert _state_rows(service) == {
                **_FILLED,
                "channel_conversations": 0,
                "channel_run_buttons": 0,
                "channel_telegram_outbound": 0,
                "channel_participants": 2,
            }
    finally:
        stop_gate.set()
        await service.aclose()
        service.close()


@pytest.mark.parametrize("change", ["platform", "agent", "cancelled-agent", "rename"])
async def test_a_disabled_channel_changes_its_binding_without_an_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    config = make_config(enabled=False, allowed_chat_ids=["-100"])
    ChannelStorage(tmp_path).save(replace(config, telegram_grants={"third": ["-100"]}))
    service = make_service(tmp_path, known_agent_ids={"assistant", "other", "third"})
    try:
        await _fill(service)
        # An additional Agent's message route and Run button.
        state = service._state
        state.record_telegram_messages(
            _CHANNEL, _BOT, "-100", None, (9,), RouteFacts("third", "ses_third", "gen_third")
        )
        state.save_run_button_binding(
            _CHANNEL,
            RunButtonBinding(
                id="third-binding",
                platform_target="-100",
                thread_id=None,
                origin_session_id="ses_third",
                original_button_data=("run:yes",),
                created_at=utc_now_timestamp(),
                origin_agent_id="third",
            ),
        )
        filled = {**_FILLED, "channel_run_buttons": 2, "channel_telegram_outbound": 2}

        if change == "platform":
            await service.update_channel(_CHANNEL, **_TO_DISCORD)
            assert _recorded_platform(service) == "discord"
            await _assert_reset(service)
        elif change == "cancelled-agent":
            loop = asyncio.get_running_loop()
            clear_routes = state.clear_agent_routes

            def cancel_after_reset(
                channel_id: str, kept: Sequence[str], **kwargs: Any
            ) -> Callable[[], None]:
                rollback = clear_routes(channel_id, kept, **kwargs)
                loop.call_soon_threadsafe(changing.cancel)
                return rollback

            monkeypatch.setattr(state, "clear_agent_routes", cancel_after_reset)
            changing = asyncio.create_task(service.update_channel(_CHANNEL, agent_id="other"))
            with pytest.raises(asyncio.CancelledError):
                await changing
            assert (await service.get_channel(_CHANNEL)).agent_id == config.agent_id
            assert state.active_session_id(_CHANNEL, _MAIN) == "ses_main"
            assert state.active_session_id(_CHANNEL, "ch-tg-assistant--100") == "ses_group"
        elif change == "agent":
            # The old main Agent's routes go; an Agent granted again keeps its own.
            await service.update_channel(
                _CHANNEL, agent_id="other", telegram_grants={"third": ["-100"]}
            )
            assert _state_rows(service) == {
                **_FILLED,
                "channel_conversations": 0,
                "channel_run_buttons": 1,
                "channel_telegram_outbound": 1,
            }
            assert state.telegram_message_origin(_CHANNEL, _BOT, "-100", 9) is not None
            # Last selections are per Agent, including /new before its first message.
            state.point_conversation(_CHANNEL, _MAIN, "direct", "ses_other")
            await service.update_channel(_CHANNEL, agent_id="assistant")
            assert state.active_session_id(_CHANNEL, _MAIN) == "ses_main"
            assert state.active_session_id(_CHANNEL, "ch-tg-assistant--100") == "ses_group"
            assert not (await service.get_channel(_CHANNEL)).telegram_grants
            assert state.telegram_message_origin(_CHANNEL, _BOT, "-100", 9) is None
            assert state.telegram_message_origin(_CHANNEL, _BOT, "-100", 8) is None
            await service.update_channel(_CHANNEL, agent_id="other")
            assert state.active_session_id(_CHANNEL, _MAIN) == "ses_other"
        else:
            service.start()
            await service.retarget_agent_async("assistant", "other")
            assert _state_rows(service) == filled
        assert not service.is_running(_CHANNEL)
    finally:
        await service.aclose()
        service.close()


@pytest.mark.parametrize(
    "change",
    [
        "restart",
        "agent-recreated",
        "unproven",
        "session-deleted",
        "session-replaced",
        "replaced-before-switch",
        "pending-new-replaced",
        "anchor-replaced",
        "after-return",
        "rename",
        "migration",
    ],
)
async def test_returning_agent_resumes_only_its_original_conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    config = make_config(enabled=False, allowed_chat_ids=["-100", "-200"])
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    agents = {"assistant", "other", "renamed"}
    service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
    chat = make_conversation(chat_id=-100, kind="group")
    untouched = make_conversation(chat_id=-200, kind="group")
    target = SessionAddress(None, config.agent_id, "ses_selected")
    try:
        if change == "unproven":
            monkeypatch.setattr(
                service, "_agent_identity", lambda agent: None if agent == "assistant" else agent
            )
        router = ChannelSessionRouting(config, sessions, service._state)
        old_anchor = await router.ensure_channel_session(chat)
        unpointed = await router.ensure_channel_session(untouched)
        if change in {"replaced-before-switch", "pending-new-replaced", "anchor-replaced"}:
            if change != "anchor-replaced":
                await router._move_to_new_session_async(chat)
                if change == "pending-new-replaced":
                    await service.update_channel(_CHANNEL, agent_id="other")
                    await service.update_channel(_CHANNEL, agent_id=config.agent_id)
            target = replace(
                target, session_id=(await router.ensure_channel_session(chat)).session_id
            )
            sessions.delete(target)
            sessions.create(
                target.agent_id,
                session_id=target.session_id,
                metadata={"source_channel_id": "different"},
            )
        else:
            selected = sessions.create(target.agent_id, session_id=target.session_id)
            service._state.point_conversation(
                _CHANNEL,
                old_anchor.session_id,
                "group",
                target.session_id,
                generation_id=selected.generation_id,
            )
        await service.update_channel(_CHANNEL, agent_id="other")
        # A Session under the same id for the other Agent must never be selected.
        if change != "anchor-replaced":
            sessions.create("other", session_id=target.session_id)
        other = ChannelSessionRouting(await service.get_channel(_CHANNEL), sessions, service._state)
        assert (await other.ensure_channel_session(chat)).session_id == old_anchor.session_id
        if change == "restart":
            service.close()
            service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
        elif change in {"agent-recreated", "unproven"}:
            monkeypatch.setattr(
                service, "_agent_identity", lambda agent: "new" if agent == "assistant" else agent
            )
        elif change in {"session-deleted", "session-replaced"}:
            sessions.delete(target)
            if change == "session-replaced":
                sessions.create(target.agent_id, session_id=target.session_id)
        elif change == "rename":
            moved = replace(target, agent_id="renamed")
            await sessions.move(target, moved)
            service._state.retarget_agent_origins(target.agent_id, moved.agent_id, "assistant")
            monkeypatch.setattr(
                service,
                "_agent_identity",
                lambda agent: "assistant" if agent == "renamed" else agent,
            )
            target = moved
        elif change == "migration":
            assert service.record_chat_id_migration(_CHANNEL, "-100", "-100100")
            assert service.record_chat_id_migration(_CHANNEL, "-200", "-100200")
            chat = replace(chat, chat_id="-100100")
            untouched = replace(untouched, chat_id="-100200")

        await service.update_channel(_CHANNEL, agent_id=target.agent_id)
        if change == "after-return":
            sessions.delete(target)
            sessions.create(target.agent_id, session_id=target.session_id)
        returned = ChannelSessionRouting(
            await service.get_channel(_CHANNEL), sessions, service._state
        )
        actual = await returned.ensure_channel_session(chat)
        assert actual.agent_id == target.agent_id
        if change in {"restart", "rename", "migration"}:
            assert actual.session_id == target.session_id
            assert actual.generation_id == sessions.get(target).generation_id
        else:
            assert actual.session_id not in {old_anchor.session_id, target.session_id}
        if change in {"replaced-before-switch", "pending-new-replaced", "anchor-replaced"}:
            assert sessions.get_metadata(target)["source_channel_id"] == "different"
        if change == "migration":
            assert (
                await returned.ensure_channel_session(untouched)
            ).session_id == unpointed.session_id
        elif change in {"agent-recreated", "unproven"}:
            assert (
                await returned.ensure_channel_session(untouched)
            ).session_id != unpointed.session_id
    finally:
        await service.aclose()
        service.close()
        sessions.close()


@pytest.mark.parametrize("scope", ["per_conversation", "per_peer", "per_account_channel_peer"])
async def test_long_implicit_anchors_stay_with_their_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    config = replace(
        make_config(
            enabled=False, platform="telegram" if scope == "per_conversation" else "discord"
        ),
        id="a" * 120,
        dm_scope=scope,
    )
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"}, chat_sessions=sessions)
    chat = replace(
        make_conversation(chat_id=-10000000000, kind="group")
        if config.platform == "telegram"
        else make_conversation(chat_id=123456789012345678, user_id=123456789012345679),
        channel_id=config.id,
        platform=config.platform,
    )
    try:
        original = await ChannelSessionRouting(
            config, sessions, service._state
        ).ensure_channel_session(chat)
        await service.update_channel(config.id, agent_id="other")
        monkeypatch.setattr(
            service, "_agent_identity", lambda agent: "new" if agent == "assistant" else agent
        )
        await service.update_channel(config.id, agent_id="assistant")
        fresh = await ChannelSessionRouting(
            config, sessions, service._state
        ).ensure_channel_session(chat)
        assert fresh.session_id != original.session_id
    finally:
        await service.aclose()
        service.close()
        sessions.close()


@pytest.mark.parametrize(
    "change", ["account", "agent-and-platform", "missing-agent", "offline-agent", "recreate"]
)
async def test_switch_does_not_restore_another_owners_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    config = make_config(enabled=False)
    if change in {"account", "recreate"}:
        config = replace(config, platform="slack", app_token_env_var="SLACK_APP", dm_scope="main")
        monkeypatch.setenv(config.token_env_var, "first")
    storage = ChannelStorage(tmp_path)
    storage.save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    agents = {"assistant", "other"}
    service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
    try:
        if change == "offline-agent":
            service._state.point_conversation(config.id, _MAIN, "direct", "ses_original")
            service.close()
            storage.save(replace(config, agent_id="other"))
            service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
            assert service._state.active_session_id(config.id, _MAIN) is None
            await service.update_channel(config.id, agent_id=config.agent_id)
            assert service._state.active_session_id(config.id, _MAIN) == "ses_original"
            return
        if change == "recreate":
            chat = replace(make_conversation(), platform="slack")
            old = await ChannelSessionRouting(
                config, sessions, service._state
            ).ensure_channel_session(chat)
            await service.delete_channel(config.id)
            monkeypatch.setenv(config.token_env_var, "second")
            await service.create_channel(config)
            await service.update_channel(config.id, agent_id="other")
            await service.update_channel(config.id, agent_id=config.agent_id)
            current = await ChannelSessionRouting(
                config, sessions, service._state
            ).ensure_channel_session(chat)
            assert old.session_id == _MAIN
            assert current.session_id != old.session_id
            return
        service._state.point_conversation(config.id, _MAIN, "direct", "ses_main")
        await service.update_channel(config.id, agent_id="other")
        await service.update_channel(config.id, agent_id="assistant")
        assert service._state.active_session_id(config.id, _MAIN) == "ses_main"
        if change == "agent-and-platform":
            service.close()
            storage.save(replace(config, agent_id="other", **_TO_DISCORD))
            service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
            assert service._state.active_session_id(config.id, _MAIN) is None
            return
        if change == "missing-agent":
            service.close()
            agents.remove("assistant")
            service = make_service(tmp_path, known_agent_ids=agents, chat_sessions=sessions)
            agents.add("assistant")
            monkeypatch.setattr(service, "_agent_store", AgentStoreStub(known_agent_ids=agents))
            monkeypatch.setattr(service, "_agent_identity", lambda _agent: "another-agent")
        else:
            monkeypatch.setenv(config.token_env_var, "second")
            assert not await service.restart_channel(config.id)
            assert service._state.active_session_id(config.id, _MAIN) != "ses_main"
            monkeypatch.setenv(config.token_env_var, "first")
            assert not await service.restart_channel(config.id)
            assert service._state.active_session_id(config.id, _MAIN) == "ses_main"
            monkeypatch.setenv(config.token_env_var, "external-change")

        async def no_adapter(_config: ChannelConfig) -> None:
            pass

        monkeypatch.setattr(service, "_preflight_adapter_start", lambda _config: None)
        monkeypatch.setattr(service, "_start_saved_channel", no_adapter)
        if change == "missing-agent":
            await service.enable_channel(config.id)
        else:
            await service.update_channel(config.id, enabled=True)
        assert service._state.active_session_id(config.id, _MAIN) != "ses_main"
    finally:
        await service.aclose()
        service.close()
        sessions.close()


async def test_upgrade_pins_existing_selections_before_the_first_message(
    tmp_path: Path,
) -> None:
    config = make_config(enabled=False)
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    # Before generation tracking, anchors had only Session metadata and
    # explicit navigation stored just a Session id, including a pending /new.
    anchor = "ch-tg-assistant-12345"
    initial = sessions.create(
        config.agent_id,
        session_id=anchor,
        metadata={
            "source_channel_id": _CHANNEL,
            "platform": "telegram",
            "platform_conv_id": "12345",
        },
    )
    selected = sessions.create(config.agent_id, session_id="ses_chosen")
    state = ChannelStateStore.open(tmp_path)
    try:
        state.adopt({_CHANNEL: config.platform})
        state.point_conversation(_CHANNEL, _MAIN, "direct", selected.id)
        state.point_conversation(_CHANNEL, "another", "direct", "ses_pending")
    finally:
        state.close()
    service = make_service(tmp_path, chat_sessions=sessions)
    try:
        assert service._state.conversation_selection(_CHANNEL, anchor) == (
            None,
            initial.generation_id,
        )
        assert service._state.conversation_selection(_CHANNEL, _MAIN) == (
            selected.id,
            selected.generation_id,
        )
        assert service._state.conversation_selection(_CHANNEL, "another") == ("ses_pending", None)
    finally:
        await service.aclose()
        service.close()
        sessions.close()


async def test_interrupted_work_stays_with_its_channel_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(make_config(enabled=False), platform="slack", app_token_env_var="SLACK_APP")
    monkeypatch.setenv(config.token_env_var, "first")
    ChannelStorage(tmp_path).save(config)
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    service = make_service(tmp_path, chat_sessions=sessions)
    try:
        chat = replace(make_conversation(kind="group"), platform="slack")
        router = ChannelSessionRouting(config, sessions, service._state)
        route = await router.ensure_channel_session(chat)
        pending = PendingReply(
            id="unfinished",
            reply_plan=ReplyPlanFacts(config.id, chat.chat_id),
            owner="old-engine",
            created_at=utc_now_timestamp(),
            route=route,
            run_id="run_1",
        )
        service._state.owe_reply(config.id, pending)
        assert await service._observations.record(
            "old-engine", config, router, [_QueuedObservedMessage(chat, "first account")]
        )
        service.close()
        monkeypatch.setenv(config.token_env_var, "second")
        service = make_service(tmp_path, chat_sessions=sessions)
        await service._observations.recover()
        previous = sessions.get(SessionAddress(None, route.agent_id, route.session_id))
        assert [message.content for message in previous.load()] == ["first account"]
        assert service._state.take_pending_replies(config.id, "new-engine") == ([], 0)
        assert not service._state.claim_reply(config.id, pending.id)
        monkeypatch.setenv(config.token_env_var, "first")
        assert not await service.restart_channel(config.id)
        assert service._state.take_pending_replies(config.id, "returned") == ([pending], 0)
    finally:
        await service.aclose()
        service.close()
        sessions.close()


async def test_agent_rename_preserves_routes_when_adapter_credentials_are_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(make_config(enabled=False))
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"})
    service.start()
    storage.save(make_config(enabled=True))
    await _fill(service)

    def unavailable(_config: ChannelConfig) -> ChannelAdapter:
        raise ChannelConfigError("credential unavailable")

    monkeypatch.setattr(service, "_create_adapter", unavailable)
    try:
        assert await service.retarget_agent_async("assistant", "other") == (_CHANNEL,)
        assert storage.get(_CHANNEL).agent_id == "other"
        assert _state_rows(service) == _FILLED
        assert service.is_failed(_CHANNEL)
        assert service.failure_reason(_CHANNEL) == "credential unavailable"
        assert _CHANNEL in service._connections._adapter_restart_tasks
    finally:
        await service.aclose()
        service.close()


async def test_token_and_bot_changes_keep_channel_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ChannelStorage(tmp_path).save(make_config(enabled=True))
    service = make_service(tmp_path)
    await _fill(service)
    adapters: list[BlockingAdapter] = []

    def create_adapter(_config: ChannelConfig) -> ChannelAdapter:
        adapters.append(BlockingAdapter())
        return adapters[-1]

    monkeypatch.setattr(service, "_create_adapter", create_adapter)
    monkeypatch.setattr(service, "_preflight_adapter_start", lambda _config: None)
    service.start()
    try:
        await asyncio.wait_for(adapters[0].started.wait(), timeout=1)

        await service.update_channel(_CHANNEL, token_env_var="TELEGRAM_BOT_TOKEN_OTHER")
        # Rebuilding is deferred until shutdown finishes. Restarting sooner can
        # legitimately coalesce with that pending start instead of creating a
        # third adapter, so observe the updated connection before restarting it.
        await wait_until(lambda: len(adapters) == 2)
        await asyncio.wait_for(adapters[1].started.wait(), timeout=1)
        assert await service.restart_channel(_CHANNEL) is True
        await wait_until(lambda: len(adapters) == 3)

        # Chat and user ids stay valid for another bot of the same platform; the
        # watermark is kept per bot, so a new bot reads none.
        assert _state_rows(service) == _FILLED
        assert _recorded_platform(service) == "telegram"
        assert service._state.load_update_offset(_CHANNEL, _BOT) == 42
        assert service._state.role_for(_CHANNEL, "-100", "51") == "admin"
    finally:
        await service.aclose()
        service.close()


async def test_a_failed_platform_change_binds_the_state_back_to_the_previous_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = ChannelStorage(tmp_path)
    original = make_config(enabled=True)
    storage.save(original)
    service = make_service(tmp_path)
    await _fill(service)
    adapters: list[BlockingAdapter] = []

    def create_adapter(_config: ChannelConfig) -> ChannelAdapter:
        adapters.append(BlockingAdapter())
        return adapters[-1]

    real_start_channel = service._connections.start_validated_channel

    def start_channel(config: ChannelConfig) -> None:
        if config.platform == "discord":
            raise ChannelConfigError("start failed")
        real_start_channel(config)

    monkeypatch.setattr(service, "_create_adapter", create_adapter)
    monkeypatch.setattr(service, "_preflight_adapter_start", lambda _config: None)
    service.start()
    try:
        await asyncio.wait_for(adapters[0].started.wait(), timeout=1)
        monkeypatch.setattr(service._connections, "start_validated_channel", start_channel)

        with pytest.raises(ChannelConfigError, match="start failed"):
            await service.update_channel(_CHANNEL, **_TO_DISCORD)

        await wait_until(lambda: len(adapters) == 2)
        await asyncio.wait_for(adapters[1].started.wait(), timeout=1)
        assert storage.get(_CHANNEL).to_dict() == original.to_dict()
        # The state follows the restored config; what the change reset stays reset.
        assert _recorded_platform(service) == "telegram"
        await _assert_reset(service)
        assert service._pending_config_changes == set()
    finally:
        await service.aclose()
        service.close()


async def test_startup_resets_state_recorded_for_another_platform(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(make_config(enabled=False))
    service = make_service(tmp_path)
    try:
        await _fill(service)
    finally:
        service.close()
    # A hand-edited config, or a platform change interrupted before channels.db.
    storage.save(make_config(enabled=False, platform="discord"))

    with caplog.at_level(logging.INFO):
        restarted = make_service(tmp_path)
    try:
        assert _recorded_platform(restarted) == "discord"
        await _assert_reset(restarted)
        assert "Channel state reset for a new platform (channel=tg-assistant)" in caplog.text
    finally:
        restarted.close()
