"""Channels: ChannelService configuration changes and adapter lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast, override

import pytest

import core.channels._telegram_inbox as telegram_inbox
import core.channels.channels as channels_module
import core.channels.state as state_module
from core.attachments import AttachmentStore
from core.channels import (
    ChannelAdapterContext,
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
    ChannelStorage,
)
from core.channels.adapter import DeniedChatLog, RouteFacts, RunButtonBinding
from core.channels.config import EmailSettings
from core.channels.discord import DiscordChannelAdapter
from core.channels.email import EmailChannelAdapter
from core.channels.telegram import TelegramChannelAdapter
from core.database import DatabaseUnavailableError
from core.utils.timestamps import format_canonical_timestamp
from tests.core.channels.channels_test_support import (
    BlockingAdapter,
    DelayedStopAdapter,
    checkpoint_telegram_update,
    make_config,
    make_service,
    wait_until,
)

pytestmark = pytest.mark.usefixtures("channel_data_directory")


class DeniedAwareAdapter(BlockingAdapter):
    def __init__(self) -> None:
        super().__init__()
        self._denied_chat_log = DeniedChatLog()

    @override
    def denied_chats(self) -> list[Any]:
        return self._denied_chat_log.entries()


class ShutdownFailureAdapter(BlockingAdapter):
    """An adapter whose task ends with an error instead of its cancellation."""

    @override
    async def start(self) -> None:
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise RuntimeError("adapter shutdown blew up") from None


def _registered_channels(service: Any) -> list[str]:
    with service.database.read() as connection:
        return [row[0] for row in connection.execute("SELECT channel_id FROM channels")]


@pytest.mark.asyncio
async def test_create_and_update_refuse_invalid_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant"})
    try:
        await service.create_channel(make_config(enabled=False))

        refused = [
            service.create_channel(make_config(enabled=False)),
            service.create_channel(
                replace(make_config("tg-other", enabled=False), agent_id="missing-agent")
            ),
            # Windows reserves the name for a device; it is refused on every platform.
            service.create_channel(make_config("aux", enabled=False)),
            service.update_channel("tg-assistant", agent_id="missing-agent"),
            # The built-in Librarian never serves a Channel.
            service.update_channel("tg-assistant", agent_id="librarian"),
            service.update_channel("tg-assistant", unknown_field="value"),
        ]
        for change in refused:
            with pytest.raises(ChannelConfigError):
                await change
        # Another writer can publish the name after the existence check.
        competing = make_config("tg-other", enabled=False, allowed_chat_ids=["123"])
        monkeypatch.setattr(
            service, "_preflight_adapter_start", lambda _: ChannelStorage(tmp_path).save(competing)
        )
        with pytest.raises(ChannelConfigError, match="already exists"):
            await service.create_channel(make_config("tg-other", enabled=False))
        assert ChannelStorage(tmp_path).get("tg-other").allowed_chat_ids == ["123"]
        assert _registered_channels(service) == ["tg-assistant"]
    finally:
        service.close()

    storage = ChannelStorage(tmp_path)
    assert [config.id for config in storage.load_all()] == ["tg-assistant", "tg-other"]
    assert storage.get("tg-assistant").agent_id == "assistant"


@pytest.mark.parametrize(
    ("config", "token_env_var", "adapter_type"),
    [
        (make_config(), "TELEGRAM_BOT_TOKEN_TG_ASSISTANT", TelegramChannelAdapter),
        (
            make_config("dc-assistant", platform="discord"),
            "DISCORD_BOT_TOKEN_DC_ASSISTANT",
            DiscordChannelAdapter,
        ),
        (
            replace(
                make_config("mail-assistant"),
                platform="email",
                token_env_var="EMAIL_PASSWORD_MAIL_ASSISTANT",
                email=EmailSettings(
                    address="bot@example.com",
                    imap_host="imap.example.com",
                    smtp_host="smtp.example.com",
                ),
            ),
            "EMAIL_PASSWORD_MAIL_ASSISTANT",
            EmailChannelAdapter,
        ),
    ],
    ids=["telegram", "discord", "email"],
)
def test_channel_service_builds_the_adapter_of_the_configured_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: ChannelConfig,
    token_env_var: str,
    adapter_type: type,
) -> None:
    monkeypatch.setenv(token_env_var, "token")
    attachment_store = cast(AttachmentStore, object())
    service = make_service(tmp_path, attachment_store=attachment_store)
    try:
        adapter = service._create_adapter(config)
    finally:
        service.close()

    assert isinstance(adapter, adapter_type)
    if isinstance(adapter, TelegramChannelAdapter):
        assert adapter._transport._attachment_store is attachment_store


def test_channel_service_start_degrades_per_channel(tmp_path: Path) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(replace(make_config("tg-valid", enabled=True), agent_id="main"))
    storage.save(make_config("tg-orphan", enabled=True))
    broken_dir = tmp_path / "channels" / "tg-broken"
    broken_dir.mkdir(parents=True)
    broken_dir.joinpath("channel.json").write_text(
        json.dumps(
            {"format_version": 1, **make_config("tg-broken").to_dict(), "enabled": "not-a-bool"}
        ),
        encoding="utf-8",
    )
    service = make_service(tmp_path, known_agent_ids={"main"})

    # A corrupt channel.json is skipped and a Channel of an unknown Agent is
    # marked failed. Without a running loop the valid Channel only logs instead
    # of launching; startup itself completes.
    service.start()

    try:
        assert [config.id for config in service.list_channels()] == ["tg-orphan", "tg-valid"]
        assert service.has_active_channels() is False
        assert service.enabled_channel_platforms() == {"telegram"}
        assert service.is_failed("tg-orphan") is True
        assert "assistant" in (service.failure_reason("tg-orphan") or "")
        assert service.is_failed("tg-valid") is False
    finally:
        service.stop()
        service.close()


@pytest.mark.asyncio
async def test_tool_registration_follows_enabled_configs_not_adapter_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = ChannelStorage(tmp_path)
    service = make_service(tmp_path)
    adapter = BlockingAdapter()
    published: list[frozenset[str]] = []
    loop = asyncio.get_running_loop()

    def hook(platforms: frozenset[str]) -> None:
        assert asyncio.get_running_loop() is loop
        published.append(platforms)

    service._notify_tool_registration_changed_hook = hook
    monkeypatch.setattr(service, "_create_adapter", lambda _config, **_kwargs: adapter)
    try:
        await service.create_channel(make_config(enabled=False))
        assert published == [frozenset()]

        await service.enable_channel("tg-assistant")
        await asyncio.wait_for(adapter.started.wait(), timeout=1)
        assert storage.get("tg-assistant").enabled
        assert published[-1] == {"telegram"}

        await service.disable_channel("tg-assistant")
        await asyncio.wait_for(adapter.stopped.wait(), timeout=1)
        assert not storage.get("tg-assistant").enabled
        assert published[-1] == set()
        await service.delete_channel("tg-assistant")
        assert published[-1] == set()

        # With no adapter running, registration follows the persisted config alone.
        monkeypatch.setattr(
            service._connections, "start_validated_channel", lambda *_args, **_kwargs: None
        )
        await service.create_channel(make_config(enabled=True))
        assert service.enabled_channel_platforms() == {"telegram"}
        assert service.has_active_channels() is False
        assert published[-1] == {"telegram"}

        await service.delete_channel("tg-assistant")
        assert not service.enabled_channel_platforms()
        assert published[-1] == set()
    finally:
        await service.aclose()
        service.close()


@pytest.mark.asyncio
async def test_service_serves_running_channels_until_they_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(make_config("tg-enabled", enabled=True))
    storage.save(make_config("tg-disabled", enabled=False))
    service = make_service(tmp_path)
    adapter = DeniedAwareAdapter()
    adapter._denied_chat_log.record(chat_id="777", kind="direct", display_name="Julian")
    monkeypatch.setattr(service, "_create_adapter", lambda _config: adapter)
    recovery_ended = asyncio.Event()

    async def pending_recovery(**_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            recovery_ended.set()

    monkeypatch.setattr(service._observations, "recover", pending_recovery)
    try:
        service.start()
        await asyncio.wait_for(adapter.started.wait(), timeout=1)

        assert service.has_active_channels() is True
        assert service.is_running("tg-enabled")
        assert not service.is_running("tg-disabled")
        route = await service.ensure_outbound_session("tg-enabled", "12345")
        assert route == RouteFacts(agent_id="assistant", session_id="ch-blocking-12345")
        assert [entry.chat_id for entry in service.denied_chats("tg-enabled")] == ["777"]
        assert service.denied_chats("tg-disabled") == []

        service.stop()
        await asyncio.wait_for(adapter.stopped.wait(), timeout=1)
        # The synchronous stop also ends observation recovery: after a failed
        # Runtime start no aclose follows, and the state database closes next.
        await asyncio.wait_for(recovery_ended.wait(), timeout=1)

        assert service.denied_chats("tg-enabled") == []
        with pytest.raises(ChannelNotFoundError):
            await service.ensure_outbound_session("tg-enabled", "12345")
    finally:
        await service.aclose()
        service.close()


@pytest.mark.asyncio
async def test_service_collects_expired_run_buttons_and_replaced_bot_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 9, 1, tzinfo=UTC)
    monkeypatch.setattr(state_module, "utc_now_timestamp", lambda: format_canonical_timestamp(now))
    monkeypatch.setattr(
        telegram_inbox, "utc_now_timestamp", lambda: format_canonical_timestamp(now)
    )
    paused: asyncio.Queue[float] = asyncio.Queue()
    ticks: asyncio.Queue[None] = asyncio.Queue()

    async def next_sweep(seconds: float) -> None:
        paused.put_nowait(seconds)
        await ticks.get()

    monkeypatch.setattr(channels_module, "_sleep", next_sweep)
    service = make_service(tmp_path)
    try:
        await service.create_channel(make_config(enabled=False))
        state = service._state
        for name in ("old", "later"):
            state.save_run_button_binding(
                "tg-assistant",
                RunButtonBinding(
                    id=name,
                    platform_target="target",
                    thread_id=None,
                    origin_session_id="origin",
                    original_button_data=("run:done",),
                    created_at=format_canonical_timestamp(now),
                    consumed=True,
                ),
            )
            if name == "old":
                now += state_module.RUN_BUTTON_RETENTION
        previous_bot = state.telegram_inbox("tg-assistant", 1, "owner")
        current_bot = state.telegram_inbox("tg-assistant", 2, "owner")
        for inbox in (previous_bot, current_bot):
            inbox.receive([telegram_inbox.TelegramInput(1, "pending")])
        current_bot.activate()
        service.start()
        assert await paused.get() == 3600
        assert previous_bot.pending() and current_bot.pending()
        assert (
            state.claim_run_button_binding(
                "tg-assistant", "old", platform_target="target", thread_id=None
            ).status
            == "missing"
        )
        assert (
            state.claim_run_button_binding(
                "tg-assistant", "later", platform_target="target", thread_id=None
            ).status
            == "consumed"
        )
        now += state_module.RUN_BUTTON_RETENTION
        ticks.put_nowait(None)
        assert await paused.get() == 3600
        assert previous_bot.pending() == []
        assert current_bot.pending() == [(1, "pending", False)]
        assert (
            state.claim_run_button_binding(
                "tg-assistant", "later", platform_target="target", thread_id=None
            ).status
            == "missing"
        )
        maintenance = tuple(service._retention_tasks)
        service.stop()
        await service.aclose()
        assert maintenance and all(task.done() for task in maintenance)
    finally:
        await service.aclose()
        service.close()


@pytest.mark.asyncio
async def test_channel_state_follows_channel_create_and_delete(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    try:
        await service.create_channel(make_config(enabled=False))
        await service._state.snapshot_participant_access("tg-assistant", "-100", "50", "Alice")
        inbox = service._state.telegram_inbox("tg-assistant", 7001, "assistant")
        await checkpoint_telegram_update(inbox, 42)

        await service.delete_channel("tg-assistant")

        # A late write of a stopping adapter cannot resurrect deleted state.
        with pytest.raises(ChannelNotFoundError):
            inbox.receive([telegram_inbox.TelegramInput(43, None)])
        with service.database.read() as connection:
            for table in ("channel_participants", "channel_polling", "channel_telegram_inbox"):
                assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

        await service.create_channel(make_config(enabled=False))
        assert service._state.load_update_offset("tg-assistant", 7001) == 0
        assert (await service.channel_access("tg-assistant"))["groups"] == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_channel_create_and_delete_write_channels_db_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path)
    storage = ChannelStorage(tmp_path)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    # The worker thread waits until the test releases it; ``finally`` always does.
    release = threading.Event()
    entered = {"reset": asyncio.Event(), "unregister": asyncio.Event()}
    calls: list[tuple[str, bool]] = []
    real_reset = service._state.reset
    real_unregister = service._state.unregister

    def held(name: str, write: Any) -> Any:
        def call(channel_id: str, *args: Any) -> None:
            calls.append((name, threading.get_ident() != loop_thread))
            loop.call_soon_threadsafe(entered[name].set)
            release.wait()
            write(channel_id, *args)

        return call

    monkeypatch.setattr(service._state, "reset", held("reset", real_reset))
    monkeypatch.setattr(service._state, "unregister", held("unregister", real_unregister))
    try:
        creating = asyncio.create_task(service.create_channel(make_config(enabled=False)))
        await entered["reset"].wait()
        assert calls == [("reset", True)]
        # channel.json is written before the registration; the Event Loop keeps
        # serving meanwhile and refuses other changes of this Channel.
        assert storage.get("tg-assistant").id == "tg-assistant"
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.update_channel("tg-assistant", enabled=True)
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.delete_channel("tg-assistant")
        release.set()
        await creating
        assert _registered_channels(service) == ["tg-assistant"]

        release.clear()
        deleting = asyncio.create_task(service.delete_channel("tg-assistant"))
        await entered["unregister"].wait()
        assert calls[-1] == ("unregister", True)
        # channel.json goes first; the registration follows.
        with pytest.raises(ChannelNotFoundError):
            storage.get("tg-assistant")
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.create_channel(make_config(enabled=False))
        release.set()
        await deleting
        assert _registered_channels(service) == []
        assert service._pending_config_changes == set()
    finally:
        release.set()
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_a_create_interrupted_during_registration_leaves_no_config_or_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    service = make_service(tmp_path)
    storage = ChannelStorage(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    real_reset = service._state.reset
    prior = tmp_path / "channels" / "tg-assistant" / "other.txt"
    prior.parent.mkdir(parents=True, exist_ok=True)
    prior.write_bytes(b"keep")

    def reset(channel_id: str, platform: str) -> None:
        entered.set()
        if outcome == "failed":
            raise DatabaseUnavailableError("channels is busy")
        assert release.wait(timeout=5)
        real_reset(channel_id, platform)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(service._state, "reset", reset)
            creating = asyncio.create_task(service.create_channel(make_config(enabled=False)))
            await wait_until(entered.is_set)
            if outcome == "cancelled":
                creating.cancel()
            release.set()
            expected = DatabaseUnavailableError if outcome == "failed" else asyncio.CancelledError
            with pytest.raises(expected):
                await asyncio.wait_for(creating, timeout=5)

        with pytest.raises(ChannelNotFoundError):
            storage.get("tg-assistant")
        assert _registered_channels(service) == []
        assert prior.read_bytes() == b"keep"
        assert service._pending_config_changes == set()
        await service.create_channel(make_config(enabled=False))
        assert _registered_channels(service) == ["tg-assistant"]
    finally:
        release.set()
        service.close()


@pytest.mark.asyncio
async def test_config_changes_persist_off_the_event_loop_before_touching_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(make_config(enabled=False))
    service = make_service(tmp_path)
    adapter = BlockingAdapter()
    loop_thread = threading.get_ident()
    release = threading.Event()
    saves: list[tuple[bool, bool]] = []
    real_save = service._storage._save

    def held_save(config: Any) -> None:
        saves.append((config.enabled, threading.get_ident() != loop_thread))
        assert release.wait(timeout=5)
        real_save(config)

    monkeypatch.setattr(service, "_create_adapter", lambda _config, **_kwargs: adapter)
    monkeypatch.setattr(service._storage, "_save", held_save)
    try:
        enabling = asyncio.create_task(service.enable_channel("tg-assistant"))
        await wait_until(lambda: saves == [(True, True)])
        # The Event Loop keeps serving; the adapter waits for the write and
        # every other change of this Channel is refused meanwhile.
        assert not service.is_running("tg-assistant")
        # Readers never acquire the writer's file-I/O lock or expose its pending save.
        assert not service.list_channels()[0].enabled
        assert not service.enabled_channel_platforms()
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.disable_channel("tg-assistant")
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.restart_channel("tg-assistant")
        release.set()
        await asyncio.wait_for(enabling, timeout=5)
        await asyncio.wait_for(adapter.started.wait(), timeout=5)

        release.clear()
        disabling = asyncio.create_task(service.disable_channel("tg-assistant"))
        await wait_until(lambda: saves[-1] == (False, True))
        # Persist before disrupting the healthy adapter.
        assert service.is_running("tg-assistant")
        assert service.list_channels()[0].enabled
        assert service.enabled_channel_platforms() == {"telegram"}
        with pytest.raises(ChannelError, match="current change of this Channel"):
            await service.update_channel("tg-assistant", observe_unaddressed=True)
        release.set()
        await asyncio.wait_for(disabling, timeout=5)
        await asyncio.wait_for(adapter.stopped.wait(), timeout=5)
        assert storage.get("tg-assistant").enabled is False
        assert service._pending_config_changes == set()
    finally:
        release.set()
        await service.aclose()
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["failed-save", "cancelled-save"])
async def test_an_interrupted_update_keeps_config_and_running_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    storage = ChannelStorage(tmp_path)
    original = make_config(enabled=True)
    storage.save(original)
    service = make_service(tmp_path)
    adapters: list[BlockingAdapter] = []
    entered = threading.Event()
    release = threading.Event()
    real_save = service._storage.save

    def create_adapter(_config: Any) -> BlockingAdapter:
        adapters.append(BlockingAdapter())
        return adapters[-1]

    def interrupted_save(config: Any) -> None:
        entered.set()
        if interruption == "failed-save":
            raise OSError("disk full")
        assert release.wait(timeout=5)
        real_save(config)

    monkeypatch.setattr(service, "_create_adapter", create_adapter)
    monkeypatch.setattr(service, "_preflight_adapter_start", lambda _config: None)
    service.start()
    try:
        await asyncio.wait_for(adapters[0].started.wait(), timeout=1)
        monkeypatch.setattr(service._storage, "save", interrupted_save)
        updating = asyncio.create_task(service.update_channel(original.id, enabled=False))
        await wait_until(entered.is_set)
        if interruption == "cancelled-save":
            updating.cancel()
        release.set()
        expected = OSError if interruption == "failed-save" else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(updating, timeout=5)

        # A failed write changes nothing and a completed one is undone; the
        # healthy adapter was never disturbed.
        assert storage.get(original.id).to_dict() == original.to_dict()
        assert len(adapters) == 1
        assert not adapters[0].stopped.is_set()
        assert service.is_running(original.id)
        assert service._pending_config_changes == set()
    finally:
        release.set()
        await service.aclose()
        service.close()


@pytest.mark.asyncio
async def test_channel_service_aclose_awaits_adapter_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ChannelStorage(tmp_path).save(make_config("tg-enabled", enabled=True))
    stop_gate = asyncio.Event()
    lifecycle_events: list[str] = []
    adapter = DelayedStopAdapter(label="first", stop_gate=stop_gate, events=lifecycle_events)
    service = make_service(tmp_path)
    monkeypatch.setattr(service, "_create_adapter", lambda _config: adapter)

    service.start()
    await asyncio.wait_for(adapter.started.wait(), timeout=1)
    close_task = asyncio.create_task(service.aclose())
    await wait_until(lambda: "stop:first:begin" in lifecycle_events)

    assert not close_task.done()

    stop_gate.set()
    await asyncio.wait_for(close_task, timeout=1)

    assert adapter.stopped.is_set()
    assert not service.is_running("tg-enabled")
    assert service.has_active_channels() is False
    service.close()


@pytest.mark.asyncio
async def test_overdue_extension_shutdown_releases_the_service_and_fences_the_old_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config("team", platform="matrix")
    ChannelStorage(tmp_path).save(config)
    original = BlockingAdapter()
    replacement = BlockingAdapter()
    stop_started, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stop() -> None:
        stop_started.set()
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()
        drained.set()

    monkeypatch.setattr(original, "stop", stop)
    service = make_service(tmp_path)
    adapters = iter((original, replacement))
    service.register_platform(object(), "matrix", "Matrix", lambda *_: next(adapters))
    try:
        service.start()
        await original.started.wait()
        service.stop_channel("team")
        await stop_started.wait()
        monkeypatch.setattr("core.channels._connections._EXTENSION_STOP_GRACE_SECONDS", 0)
        await asyncio.wait_for(service.aclose(), timeout=1)
        assert not drained.is_set()
        service.start()
        assert service.is_failed("team")
        assert not replacement.started.is_set()
        release.set()
        await drained.wait()
        service.start_channel("team")
        await replacement.started.wait()
    finally:
        release.set()
        await service.aclose()
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [True, False], ids=["shutdown-error", "cancellation"])
async def test_stopping_logs_a_failed_adapter_shutdown_but_not_a_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: bool,
) -> None:
    ChannelStorage(tmp_path).save(make_config(enabled=True))
    adapter = ShutdownFailureAdapter() if failing else BlockingAdapter()
    service = make_service(tmp_path)
    monkeypatch.setattr(service, "_create_adapter", lambda _config: adapter)
    service.start()
    await asyncio.wait_for(adapter.started.wait(), timeout=1)

    with caplog.at_level(logging.ERROR, logger="vbot.channels"):
        await service.aclose()
    service.close()

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    if not failing:
        assert errors == []
        return
    # The stopped task no longer belongs to the service, so the stop path
    # itself logs the failure, with its traceback, or it surfaces nowhere.
    assert [record.getMessage() for record in errors] == [
        "Channel adapter shutdown raised during stop (channel=tg-assistant)"
    ]
    assert errors[0].exc_info is not None


@pytest.mark.asyncio
async def test_registered_platform_validates_settings_without_claiming_other_owners(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path)
    owner = object()
    schema = {
        "type": "object",
        "properties": {
            "homeserver": {"type": "string"},
            "options": {"type": "object", "required": ["width", "height"]},
        },
        "required": ["homeserver"],
    }
    try:
        service.register_platform(
            owner,
            "matrix",
            "Matrix",
            lambda config, context: BlockingAdapter(),
            settings_schema=schema,
        )
        schema["required"] = []
        config = replace(make_config("team", platform="matrix", enabled=False), token_env_var="")
        with pytest.raises(ChannelConfigError, match="homeserver"):
            await service.create_channel(config)
        with pytest.raises(ChannelConfigError) as missing:
            await service.create_channel(
                replace(config, settings={"homeserver": "private", "options": {}})
            )
        assert "options.width" in str(missing.value)
        assert "options.height" in str(missing.value)
        assert "private" not in str(missing.value)
        config = replace(config, settings={"homeserver": "https://chat.example"})
        await service.create_channel(config)
        with pytest.raises(ChannelConfigError, match="type validation failed"):
            await service.update_channel("team", settings={"homeserver": 1})
        with pytest.raises(ChannelConfigError, match="already registered"):
            service.register_platform(
                object(), "matrix", "Other", lambda config, context: BlockingAdapter()
            )
        with pytest.raises(ChannelConfigError, match="already registered"):
            service.register_platform(
                owner, "telegram", "Other", lambda config, context: BlockingAdapter()
            )
        await service.release_platforms(object())
        assert "matrix" in {entry["id"] for entry in service.platform_catalog()}
        await service.release_platforms(owner)
        assert (await service.get_channel("team")).settings == config.settings
        with pytest.raises(ChannelConfigError, match="unavailable"):
            await service.enable_channel("team")
        assert (await service.get_channel("team")).enabled is False
        await service.update_channel("team", allowed_chat_ids=["room"])
        assert (await service.get_channel("team")).settings == config.settings
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_registered", [False, True], ids=["absent", "starting"])
async def test_platform_lifetime_defers_start_drains_and_resumes_saved_channels(
    tmp_path: Path, initially_registered: bool
) -> None:
    config = replace(make_config("team", platform="matrix"), token_env_var="")
    ChannelStorage(tmp_path).save(config)
    service = make_service(tmp_path)
    owner = object()
    current = False
    created: list[tuple[ChannelConfig, ChannelAdapterContext, BlockingAdapter]] = []

    def factory(saved: ChannelConfig, context: ChannelAdapterContext) -> BlockingAdapter:
        adapter = BlockingAdapter()
        created.append((saved, context, adapter))
        return adapter

    try:
        if initially_registered:
            service.register_platform(
                owner, "matrix", "Matrix", factory, is_current=lambda: current
            )
        service.start()
        assert created == []
        assert service.is_failed("team") is not initially_registered
        assert service._connections.pending_tasks() == []
        assert (await service.get_channel("team")) == config
        if not initially_registered:
            assert "unavailable" in (service.failure_reason("team") or "")
            service.register_platform(
                owner, "matrix", "Matrix", factory, is_current=lambda: current
            )
        current = True
        service.resume_platforms(owner)
        await created[-1][2].started.wait()
        assert created[-1][0] == config
        assert created[-1][1].state_dir == tmp_path / "channels" / "team"
        assert created[-1][1].engine.config == config
        assert service.is_running("team")
        assert not service.is_failed("team")
        current = False
        await service.release_platforms(owner)
        assert created[-1][2].stopped.is_set()
        assert not service.is_running("team")
        assert (await service.get_channel("team")).enabled
        with pytest.raises(ChannelConfigError, match="unavailable"):
            service.start_channel("team")
        replacement = object()
        service.register_platform(replacement, "matrix", "Matrix", factory)
        await service.release_platforms(owner)
        service.resume_platforms(replacement)
        await created[-1][2].started.wait()
        assert service.is_running("team")
        assert len(created) == 2
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_status_of_a_contributed_channel_survives_a_stuck_or_malformed_denial_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ChannelStorage(tmp_path).save(make_config("team", platform="matrix"))
    service = make_service(tmp_path)
    adapter = DeniedAwareAdapter()
    adapter._denied_chat_log.record(chat_id="room", kind="direct", display_name=None)
    release = threading.Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocked() -> list[Any]:
        loop.call_soon_threadsafe(entered.set)
        release.wait()
        return []

    service.register_platform(object(), "matrix", "Matrix", lambda *_: adapter)
    try:
        service.start()
        await adapter.started.wait()
        assert [entry.chat_id for entry in await service.denied_chats_async("team")] == ["room"]
        monkeypatch.setattr(adapter, "denied_chats", lambda: [None])
        assert await service.denied_chats_async("team") == []
        monkeypatch.setattr(adapter, "denied_chats", blocked)

        async def expire(tasks: set[Any], *, timeout: float) -> tuple[set[Any], set[Any]]:
            assert timeout > 0
            await entered.wait()
            return set(), tasks

        monkeypatch.setattr("core.extensions._callbacks._wait", expire)
        assert await asyncio.wait_for(service.denied_chats_async("team"), timeout=1) == []
        assert service.is_running("team")
    finally:
        release.set()
        await service.aclose()
        service.close()
