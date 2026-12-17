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
from core.channels._email_state import MailboxWatermark, MailThread
from core.channels.adapter import RouteFacts, RunButtonBinding
from core.channels.state import ChannelStateStore
from core.utils.timestamps import utc_now_timestamp
from tests.core.channels.channels_test_support import (
    BlockingAdapter,
    DelayedStopAdapter,
    make_config,
    make_service,
    wait_until,
)

pytestmark = pytest.mark.usefixtures("current_format_data_directory")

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
        await self._state.snapshot_participant_role(_CHANNEL, "-100", "60", "Late")
        self._state.point_conversation(_CHANNEL, "ch-tg-assistant--100", "group", "ses_late")


async def _fill(service: ChannelService) -> None:
    state = service._state
    await state.snapshot_participant_role(_CHANNEL, "-100", "50", "Alice")
    await state.set_self_user_id(_CHANNEL, "50")
    await state.grant_group_admin(_CHANNEL, "-100", "51")
    await state.record_received(_CHANNEL, "-100:1")
    state.point_conversation(_CHANNEL, "ch-tg-assistant--100", "group", "ses_group")
    state.point_conversation(_CHANNEL, _MAIN, "direct", "ses_main")
    state.save_update_offset(_CHANNEL, _BOT, 42)
    state.record_telegram_messages(
        _CHANNEL, _BOT, "-100", None, (8,), RouteFacts("assistant", "ses_source", "gen_source")
    )
    state.email.save_watermark(_CHANNEL, "INBOX", MailboxWatermark("imap/bot", 1, 7))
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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

            def cancel_after_reset(channel_id: str, kept: Sequence[str]) -> Callable[[], None]:
                rollback = clear_routes(channel_id, kept)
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
        else:
            service.start()
            await service.retarget_agent_async("assistant", "other")
            assert _state_rows(service) == filled
        assert not service.is_running(_CHANNEL)
    finally:
        await service.aclose()
        service.close()


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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
