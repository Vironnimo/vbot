"""Telegram setup and sharing through ChannelService, with no network or wall-clock waits."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio

from core.channels import ChannelConfigError, ChannelService
from core.channels._telegram_setup_api import TelegramBotInfo, TelegramContact, TelegramSetupApi
from tests.core.channels.channels_test_support import (
    BlockingAdapter,
    make_config,
    make_service,
    wait_until,
)

pytestmark = pytest.mark.usefixtures("current_format_data_directory")
_AGENTS: list[dict[str, Any]] = [
    {"id": "assistant", "name": "Assistant", "kind": "chat", "created_at": "assistant"},
    {"id": "helper", "name": "Helper", "kind": "helper", "created_at": "helper"},
]
_FIRST = TelegramBotInfo("123", "FirstBot", "First", False, False)
_NEW = TelegramBotInfo("456", "SecondBot", "Second", False, False)
_USER = TelegramContact("601", "Anna", "anna", "direct", "601")
_TOKEN = "123:old"


class _LiveBot(BlockingAdapter):
    bot_info = _FIRST

    def set_management_enabled(self, enabled: bool) -> None:
        self.bot_info = replace(self.bot_info, can_manage_bots=enabled)


@pytest_asyncio.fixture
async def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ChannelService]:
    host = make_service(tmp_path, known_agent_ids={"assistant", "helper"})
    monkeypatch.setattr(host, "_create_adapter", lambda *a, **kw: _LiveBot())
    monkeypatch.setattr(TelegramSetupApi, "inspect_bot", AsyncMock(return_value=_NEW))
    monkeypatch.setattr(TelegramSetupApi, "wait_for_start", AsyncMock(return_value=_USER))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_TG_ASSISTANT", _TOKEN)
    config = make_config("first", allowed_chat_ids=["601", "602"])
    config.telegram_grants = {"helper": ["601", "602"]}
    try:
        await host.create_channel(config)
        yield host
    finally:
        await host.aclose()
        host.close()


@pytest.mark.asyncio
async def test_connect_matches_one_private_chat_and_greets_only_after_confirmation(
    service: ChannelService,
) -> None:
    setup = service.telegram_setup
    begun = await setup.begin(session="generation", agents=_AGENTS)
    key = begun["setup_id"]
    assert begun["agent_id"] == "assistant"
    assert (await setup.begin(session="generation", agents=_AGENTS))["setup_id"] == key
    with pytest.raises(ChannelConfigError):
        setup.status(key, session="other")
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "token", session="generation", token="456:secret")
    pair = await setup.step(key, "token", token="456:secret")
    payload = parse_qs(urlsplit(pair["link"]).query)["start"][0]
    assert "secret" not in repr(pair)
    assert "link" not in setup.status(key, session="generation")
    await wait_until(lambda: setup.status(key)["phase"] == "confirm")
    review = setup.status(key)
    assert "confirmation" not in setup.status(key, session="generation")
    assert review["contact"]["name"] == "Anna"
    assert setup.pending("generation") == key
    save = AsyncMock()
    renewed = await setup.step(key, "relink", confirmation=review["confirmation"])
    assert renewed["link"] != pair["link"] and not renewed["contact"]
    await wait_until(lambda: setup.status(key)["phase"] == "confirm")
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "confirm", confirmation=review["confirmation"], commit=save)
    review = setup.status(key)
    payload = parse_qs(urlsplit(renewed["link"]).query)["start"][0]
    save.assert_not_awaited()
    done = await setup.step(key, "confirm", confirmation=review["confirmation"], commit=save)
    channel = done["channel_id"]
    save.assert_awaited_once_with("connect", channel, "assistant", "456:secret", "601")
    assert setup.pending("generation") is None
    assert setup.greeting_pending(channel, "456:secret", "601")
    assert not setup.receive_start(channel, "456:secret", payload, replace(_USER, chat_id="602"))
    assert setup.receive_start(channel, "456:secret", payload, _USER)
    assert not setup.greeting_pending(channel, "456:secret", "601")
    assert not setup.receive_start(channel, "456:secret", payload, _USER)


@pytest.mark.asyncio
async def test_connect_rechecks_the_bot_and_reviewed_agents(
    service: ChannelService, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = service.telegram_setup
    key = (await setup.begin(agents=_AGENTS))["setup_id"]
    await setup.step(key, "token", token="456:secret")
    await wait_until(lambda: setup.status(key)["phase"] == "confirm")
    previous = setup.status(key)["confirmation"]
    setup.status(key, agents=_AGENTS[1:])
    current = setup.status(key, agents=_AGENTS)["confirmation"]
    save = AsyncMock()
    with pytest.raises(ChannelConfigError, match="selection changed"):
        await setup.step(key, "confirm", confirmation=previous, commit=save)
    monkeypatch.setattr(
        TelegramSetupApi, "inspect_bot", AsyncMock(return_value=replace(_NEW, webhook=True))
    )
    with pytest.raises(ChannelConfigError, match="webhook"):
        await setup.step(key, "confirm", confirmation=current, commit=save)
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_polling_frees_the_session_for_another_attempt(
    service: ChannelService, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = service.telegram_setup
    monkeypatch.setattr(
        TelegramSetupApi, "wait_for_start", AsyncMock(side_effect=ChannelConfigError("Busy"))
    )
    key = (await setup.begin(session="generation", agents=_AGENTS))["setup_id"]
    await setup.step(key, "token", token="456:secret")
    await wait_until(lambda: setup.status(key)["phase"] == "failed")
    assert setup.pending("generation") is None
    replacement = await setup.begin(session="generation", agents=_AGENTS)
    assert replacement["setup_id"] != key
    with pytest.raises(ChannelConfigError, match="newer Telegram setup"):
        await setup.step(key, "reset")
    assert setup.pending("generation") == replacement["setup_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [False, True])
async def test_invite_is_single_use_and_updates_only_the_approved_chat(
    service: ChannelService, group: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = service.telegram_setup
    user = (
        TelegramContact("-99", "Family", "", "group", "601")
        if group
        else TelegramContact("999", "Lee", "lee", "direct", "999")
    )
    mode = "group" if group else "invite"
    initial = await setup.begin(mode=mode, channel_id="first", agents=_AGENTS)
    key = initial["setup_id"]
    link = setup.status(key)["link"]
    payload = parse_qs(urlsplit(link).query)["startgroup" if group else "start"][0]
    setup.receive_start("first", "123:wrong", payload, user)
    setup.receive_start(
        "first", _TOKEN, payload, replace(user, kind="direct" if group else "group")
    )
    assert setup.status(key)["phase"] == "pair"
    setup.receive_start("first", _TOKEN, payload, user)
    setup.receive_start("first", _TOKEN, payload, replace(user, chat_id="12"))
    reviewed = setup.status(key)
    assert "link" not in reviewed
    assert reviewed["contact"]["chat_id"] == user.chat_id
    assert (await service.get_channel("first")).allowed_chat_ids == ["601", "602"]
    await setup.step(key, "confirm", confirmation=reviewed["confirmation"])
    saved = await service.get_channel("first")
    assert saved.allowed_chat_ids == ["601", "602", user.chat_id]
    assert saved.telegram_grants == {"helper": ["601", "602"]}
    monkeypatch.setattr(TelegramSetupApi, "get_chat", AsyncMock(return_value=_USER))
    directory = await setup.directory("first")
    assert directory["chats"][-1]["name"] == user.name
    assert (await setup.revoke("first", "601"))["removed"]
    assert not (await setup.revoke("first", "601"))["removed"]
    saved = await service.get_channel("first")
    assert saved.allowed_chat_ids == ["602", user.chat_id]
    assert saved.telegram_grants == {"helper": ["602"]}


@pytest.mark.asyncio
async def test_stale_pairing_cannot_override_concurrent_edits(service: ChannelService) -> None:
    setup = service.telegram_setup
    key = (await setup.begin(mode="invite", channel_id="first", agents=_AGENTS))["setup_id"]
    old = setup.status(key)["link"].split("=")[-1]
    fresh = await setup.step(key, "reset")
    setup.receive_start("first", _TOKEN, old, _USER)
    assert setup.status(key)["phase"] == "pair"
    setup.receive_start("first", _TOKEN, fresh["link"].split("=")[-1], _USER)
    await service.update_channel("first", allowed_chat_ids=["601"])
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "confirm", confirmation=setup.status(key)["confirmation"])
    assert (await service.get_channel("first")).allowed_chat_ids == ["601"]


@pytest.mark.asyncio
async def test_replacing_credentials_requires_the_same_bot_and_an_unchanged_channel(
    service: ChannelService, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = service.telegram_setup
    key = (await setup.begin(mode="rotate", channel_id="first", agents=_AGENTS))["setup_id"]
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "token", token="456:new")
    monkeypatch.setattr(TelegramSetupApi, "inspect_bot", AsyncMock(return_value=_FIRST))
    assert (await setup.step(key, "token", token=_TOKEN))["result"] == "already_connected"
    key = (await setup.begin(agents=_AGENTS))["setup_id"]
    rotate = await setup.step(key, "token", token="123:replacement")
    assert rotate["phase"] == "rotate"
    assert rotate["channel_id"] == "first"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_TG_ASSISTANT", "123:changed")
    save = AsyncMock()
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "confirm", confirmation=rotate["confirmation"], commit=save)
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_managed_creation_binds_verified_manager_creator_and_bot(
    service: ChannelService, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = service.telegram_setup
    key = (await setup.begin(agents=_AGENTS))["setup_id"]
    inspect = AsyncMock(side_effect=[_FIRST, _FIRST, _NEW])
    enable = AsyncMock()
    obtain = AsyncMock(return_value="456:secret")
    monkeypatch.setattr(TelegramSetupApi, "inspect_bot", inspect)
    monkeypatch.setattr(TelegramSetupApi, "enable_management", enable)
    monkeypatch.setattr(TelegramSetupApi, "managed_token", obtain)
    fields: dict[str, Any] = {"manager_id": "first", "name": "A B", "username": "SecondBot"}
    with pytest.raises(ChannelConfigError):
        await setup.step(key, "manage", **fields)
    enable.assert_not_awaited()
    managed = await setup.step(key, "manage", enable_management=True, **fields)
    enable.assert_awaited_once()
    assert managed["managers"][0]["can_manage_bots"]
    assert managed["link"] == "https://t.me/newbot/FirstBot/SecondBot?name=A%20B"
    setup.receive_managed("first", _TOKEN, "888", "456", "SecondBot")
    setup.receive_managed("first", _TOKEN, "601", "456", "WrongBot")
    assert not setup.tasks
    setup.receive_managed("first", _TOKEN, "601", "456", "SecondBot")
    await wait_until(lambda: setup.status(key)["phase"] == "confirm")
    obtain.assert_awaited_once_with("456")
    assert setup.status(key)["bot"]["username"] == "SecondBot"
    assert "secret" not in repr(setup.status(key))


@pytest.mark.asyncio
async def test_expiry_stops_temporary_polling_and_never_opens_a_channel(
    service: ChannelService, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core.channels._telegram_setup as module

    setup = service.telegram_setup
    monkeypatch.setattr(module, "_LIFETIME", 0)
    monkeypatch.setattr(TelegramSetupApi, "wait_for_start", lambda *_: asyncio.Event().wait())
    begun = await setup.begin(agents=_AGENTS, session="chat")
    key = begun["setup_id"]
    await setup.step(key, "token", token="456:secret")
    await wait_until(lambda: not setup.tasks)
    assert setup.status(key)["phase"] == "expired"
    assert setup.pending("chat") is None
    assert len(service.list_channels()) == 1
