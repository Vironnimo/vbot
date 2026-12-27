"""Channels: WhatsApp support setup and pairing as owned Channel operations."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.channels import ChannelService
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
)
from core.channels.whatsapp import WhatsAppChannelAdapter
from core.chat import ChatMessage, ReplySurface
from core.runs import Run
from core.sessions import SessionAddress

from .channels_test_support import make_service, wait_until
from .engine_test_support import make_completed_run, make_sessions, make_trigger_service
from .network_test_support import FakeBridge

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]


async def whatsapp_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ChannelService, Mock]:
    """Return a service with one disabled WhatsApp Channel and its adapter-start double."""
    service = make_service(tmp_path)
    await service.create_channel(
        ChannelConfig(id="wa", platform="whatsapp", agent_id="assistant", enabled=False)
    )
    start_adapter = Mock()
    monkeypatch.setattr(service._connections, "start_validated_channel", start_adapter)
    return service, start_adapter


async def test_whatsapp_setup_is_idempotent_and_shutdown_cancels_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def install(_: Path) -> None:
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    install_bridge = AsyncMock(side_effect=install)
    monkeypatch.setattr("core.channels._whatsapp_setup.install_bridge", install_bridge)
    bridge = tmp_path / "channels" / "wa" / "bridge"
    bridge.mkdir()
    (bridge / ".ready").write_bytes(b"\x81\xff")
    assert not (await service.whatsapp_status("wa"))["installed"]
    try:
        await service.setup_whatsapp("wa")
        await started.wait()
        assert (await service.setup_whatsapp("wa"))["setup"] == "installing"
        install_bridge.assert_awaited_once()
        assert service.setup_activities() == [{"channel_id": "wa", "state": "running"}]
    finally:
        await service.aclose()
    assert cancelled.is_set()
    assert service.setup_activities() == []


@pytest.mark.parametrize("shutdown", ["stop", "aclose"])
async def test_cancelled_setup_before_first_step_does_not_block_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: str
) -> None:
    service, start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    install = AsyncMock()
    monkeypatch.setattr("core.channels._whatsapp_setup.install_bridge", install)
    monkeypatch.setattr("core.channels._whatsapp_setup.bridge_ready", lambda _: True)
    start = service._whatsapp.start
    closing: asyncio.Task[None] | None = None

    def schedule_shutdown(channel_id: str) -> None:
        nonlocal closing
        # Queue shutdown immediately ahead of the installer's first step.
        if shutdown == "stop":
            asyncio.get_running_loop().call_soon(service.stop)
        else:
            closing = asyncio.create_task(service.aclose())
        start(channel_id)

    monkeypatch.setattr(service._whatsapp, "start", schedule_shutdown)
    try:
        await service.setup_whatsapp("wa")
        if closing is not None:
            await closing
        with pytest.raises(asyncio.CancelledError):
            await service._whatsapp.tasks["wa"]
        install.assert_not_awaited()
        service.start()
        assert service.setup_activities() == []
        assert (await service.whatsapp_status("wa"))["setup"] == "cancelled"
        await service.pair_whatsapp("wa")
        start_adapter.assert_called_once()
    finally:
        await service.aclose()


async def test_failed_whatsapp_setup_is_background_activity_until_the_channel_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    install_bridge = AsyncMock(side_effect=ChannelError("Node.js is missing"))
    monkeypatch.setattr("core.channels._whatsapp_setup.install_bridge", install_bridge)
    try:
        await service.setup_whatsapp("wa")
        async with asyncio.timeout(2):
            while (await service.whatsapp_status("wa"))["setup"] != "failed":
                await asyncio.sleep(0)
        assert service.setup_activities() == [
            {
                "channel_id": "wa",
                "state": "failed",
                "error": "setup_failed",
                "message": "Node.js is missing",
            }
        ]
        await service.delete_channel("wa")
        assert service.setup_activities() == []
    finally:
        await service.aclose()


@pytest.mark.parametrize("operation", ["setup", "pair", "account"])
async def test_whatsapp_operation_blocks_channel_changes_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    service, start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(_: object) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"installed": True, "state": "disconnected"}

    if operation == "setup":
        # Setup returns at once and leaves the installation running.
        monkeypatch.setattr("core.channels._whatsapp_setup.install_bridge", hold)
        running = asyncio.create_task(service.setup_whatsapp("wa"))
        await running
    elif operation == "pair":
        # Pairing holds the Channel's operation while it prepares the connection.
        monkeypatch.setattr(service, "whatsapp_status", hold)
        running = asyncio.create_task(service.pair_whatsapp("wa"))
    else:
        with pytest.raises(ChannelConfigError):
            await service.select_whatsapp_account("wa", choice="transfer", confirmation="old")
        await service.enable_channel("wa")
        start_adapter.reset_mock()
        adapter = Mock(spec=WhatsAppChannelAdapter)

        async def select(*, choice: str, confirmation: str) -> None:
            assert (choice, confirmation) == ("transfer", "current")
            await hold(None)

        adapter.select_account = select
        adapter.pairing_status.return_value = {"state": "connected", "qr_image": None}
        monkeypatch.setattr(service._connections, "adapter", lambda _: adapter)
        running = asyncio.create_task(
            service.select_whatsapp_account("wa", choice="transfer", confirmation="current")
        )
    changes = {
        "enable": lambda: service.enable_channel("wa"),
        "disable": lambda: service.disable_channel("wa"),
        "restart": lambda: service.restart_channel("wa"),
        "update": lambda: service.update_channel("wa", response_mode="all"),
        "delete": lambda: service.delete_channel("wa"),
    }
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        for change in changes.values():
            with pytest.raises(ChannelError, match="^Wait for"):
                await change()
        assert service.list_channels()[0].enabled == (operation == "account")
        start_adapter.assert_not_called()

        release.set()
        await running
        if operation == "pair":
            # Pairing ends by enabling the Channel and starting its adapter.
            assert service.list_channels()[0].enabled
            start_adapter.assert_called_once()
        elif operation == "setup":
            async with asyncio.timeout(2):
                while (await service.whatsapp_status("wa"))["setup"] != "ready":
                    await asyncio.sleep(0)
            assert service.setup_activities() == [{"channel_id": "wa", "state": "completed"}]
        else:
            assert running.result()["state"] == "connected"
        await service.delete_channel("wa")
        assert service.list_channels() == []
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)
        await service.aclose()


@pytest.mark.parametrize("change", ["replace", "disable", "delete"])
async def test_whatsapp_status_samples_current_channel_after_reading_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    service, _start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    await service.enable_channel("wa")
    adapter = Mock(spec=WhatsAppChannelAdapter)
    adapter.pairing_status.return_value = {"state": "pairing", "qr_image": "retired QR"}
    old = adapter
    loop = asyncio.get_running_loop()
    checking, resume = asyncio.Event(), threading.Event()

    def check_installation(_state_dir: Path) -> bool:
        loop.call_soon_threadsafe(checking.set)
        assert resume.wait(5)
        return True

    monkeypatch.setattr(service._connections, "adapter", lambda _: adapter)
    monkeypatch.setattr("core.channels._whatsapp_setup.bridge_ready", check_installation)
    reading = asyncio.create_task(service.whatsapp_status("wa"))
    try:
        await asyncio.wait_for(checking.wait(), timeout=1)
        if change == "delete":
            await service.delete_channel("wa")
        elif change == "disable":
            await service.disable_channel("wa")
        else:
            adapter = Mock(spec=WhatsAppChannelAdapter)
            adapter.pairing_status.return_value = {"state": "connected", "qr_image": None}

        resume.set()
        if change == "delete":
            with pytest.raises(ChannelNotFoundError):
                await reading
        else:
            status = await reading
            assert status["installed"] is True
            assert status["state"] == ("connected" if change == "replace" else "disconnected")
            assert status["qr_image"] is None
        old.pairing_status.assert_not_called()
    finally:
        resume.set()
        await asyncio.gather(reading, return_exceptions=True)
        await service.aclose()


async def test_whatsapp_status_reads_are_isolated_by_channel_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    await service.create_channel(
        ChannelConfig(id="other", platform="whatsapp", agent_id="assistant", enabled=False)
    )
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    slow_reads = 0

    def check_installation(state_dir: Path) -> bool:
        nonlocal slow_reads
        if state_dir.name == "wa":
            slow_reads += 1
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return True

    monkeypatch.setattr("core.channels._whatsapp_setup.bridge_ready", check_installation)
    # Resolve config up front so all status requests reach their filesystem check
    # before the independent request. No live processes or network are involved.
    configs = {key: await service.get_channel(key) for key in ("wa", "other")}
    monkeypatch.setattr(service, "get_channel", AsyncMock(side_effect=configs.__getitem__))
    pending = [asyncio.create_task(service.whatsapp_status("wa")) for _ in range(4)]
    try:
        async with asyncio.timeout(2):
            await started.wait()
            assert (await service.whatsapp_status("other"))["installed"]
        assert slow_reads == 1
    finally:
        release.set()
        await asyncio.gather(*pending)
        await service.aclose()


async def test_whatsapp_setup_refuses_an_enabled_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An enabled Channel whose adapter is not running (e.g. awaiting recovery)
    # would be restarted over a half-installed bridge.
    service, _start_adapter = await whatsapp_service(tmp_path, monkeypatch)
    await service.enable_channel("wa")
    install = AsyncMock()
    monkeypatch.setattr("core.channels._whatsapp_setup.install_bridge", install)
    try:
        with pytest.raises(ChannelConfigError):
            await service.setup_whatsapp("wa")
        assert "setup" not in await service.whatsapp_status("wa")
        install.assert_not_awaited()
    finally:
        await service.aclose()


@pytest.mark.parametrize("readable", [True, False])
async def test_whatsapp_reset_retires_old_credentials_before_starting_the_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    readable: bool,
) -> None:
    service, start = await whatsapp_service(tmp_path, monkeypatch)
    monkeypatch.setattr("core.channels._whatsapp_setup.bridge_ready", lambda _: True)
    directory = tmp_path / "channels" / "wa" / "whatsapp"
    auth = directory / "auth"
    auth.mkdir(parents=True)
    (auth / "creds.json").write_text("{}")
    try:
        if readable:
            await service.pair_whatsapp("wa", reset=True)
            assert not auth.exists()
            assert len(list(directory.glob("revoked_*/creds.json"))) == 1
            start.assert_called_once()
        else:
            deny_access(directory)
            with pytest.raises(ChannelError):
                await service.pair_whatsapp("wa", reset=True)
            start.assert_not_called()
            assert not (await service.get_channel("wa")).enabled
    finally:
        await service.aclose()


async def test_whatsapp_pairing_keeps_sessions_and_late_answers_with_their_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, separate, returning, transfer = [FakeBridge(account=key * 64) for key in "abac"]
    monkeypatch.setattr("core.channels._whatsapp_setup.bridge_ready", lambda _: True)
    monkeypatch.setattr("core.channels.whatsapp.bridge_ready", lambda _: True)
    monkeypatch.setattr("core.channels.whatsapp.node_executable", lambda: "node")
    monkeypatch.setattr(
        "core.channels.whatsapp.asyncio.create_subprocess_exec",
        AsyncMock(side_effect=[first, separate, returning, transfer]),
    )
    sessions = make_sessions(tmp_path)

    def acknowledge(_agent_id: str, _content: Any, session_id: str, **_kwargs: Any) -> Run:
        return make_completed_run(session_id=session_id, output_text="received")

    def open_service() -> ChannelService:
        service = make_service(tmp_path, chat_sessions=sessions)
        monkeypatch.setattr(
            service, "_trigger_service", make_trigger_service(AsyncMock(side_effect=acknowledge))
        )
        return service

    async def status(wanted: str) -> dict[str, Any]:
        async with asyncio.timeout(8):
            while (result := await service.whatsapp_status("wa"))["state"] != wanted:
                await asyncio.sleep(0)
        return result

    async def ask(bridge: FakeBridge) -> str:
        # Two accounts can use the very same upstream message id.
        bridge.emit(
            {"event": "message", "account": bridge.account, "id": "message-1", "text": "hello"}
        )
        await wait_until(lambda: bool(bridge.requests))
        assert [r["text"] for r in bridge.requests] == ["received"]
        return (await service.ensure_outbound_session("wa", "self")).session_id

    async def finish_background(session_id: str, run_id: str, text: str) -> None:
        run = Run(run_id=run_id, agent_id="assistant", session_id=session_id)
        await sessions.start_run(run)
        address = SessionAddress(None, "assistant", session_id)
        sessions.get(address).for_run(run.id).append(
            ChatMessage.assistant(model="model", content=text)
        )
        run.mark_completed(text)
        timing = {"started_at": run.created_at, "completed_at": run.created_at, "duration_ms": 0}
        await sessions.finish_run(run, "completed", {"timing": timing}, completion_reason=None)
        await service.relay_completion_run(
            run,
            ReplySurface.channel(
                platform="whatsapp", platform_display_name="WhatsApp", channel_id="wa"
            ),
        )

    service = open_service()
    try:
        await service.create_channel(
            ChannelConfig(
                id="wa",
                platform="whatsapp",
                agent_id="assistant",
                enabled=False,
                dm_scope="main",
                allowed_chat_ids=["self"],
            )
        )
        await service.pair_whatsapp("wa")
        await status("connected")
        first_session = await ask(first)
        await service.pair_whatsapp("wa", reset=True)
        choice = await status("account_choice")
        with pytest.raises(ChannelConfigError):
            await service.whatsapp_reply_target("wa")
        assert not separate.activations
        await service.select_whatsapp_account(
            "wa", choice="separate", confirmation=choice["confirmation"]
        )
        await status("connected")
        second_route = await service.whatsapp_reply_target("wa")
        assert second_route
        assert await ask(separate) != first_session

        # A background Run from the first Session finishes with the second account connected.
        await finish_background(first_session, "late", "first account only")
        await service.aclose()
        service.close()
        assert [r["text"] for r in separate.requests] == ["received"]

        service = open_service()
        assert await service.whatsapp_reply_target("wa") == second_route
        await service.pair_whatsapp("wa", reset=True)
        await status("connected")
        await wait_until(lambda: bool(returning.requests))
        assert [r["text"] for r in returning.requests] == ["first account only"]
        assert (await service.ensure_outbound_session("wa", "self")).session_id == first_session

        await service.pair_whatsapp("wa", reset=True)
        current = await status("account_choice")
        await finish_background(first_session, "transfer", "approved transfer")
        with pytest.raises(ChannelConfigError):
            await service.select_whatsapp_account(
                "wa", choice="transfer", confirmation=choice["confirmation"]
            )
        assert not transfer.activations
        await service.select_whatsapp_account(
            "wa", choice="transfer", confirmation=current["confirmation"]
        )
        await status("connected")
        await wait_until(lambda: bool(transfer.requests))
        assert [r["text"] for r in transfer.requests] == ["approved transfer"]
        assert (await service.ensure_outbound_session("wa", "self")).session_id == first_session
    finally:
        await service.aclose()
        service.close()
