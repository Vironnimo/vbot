"""Telegram action authorization and confirmed deliveries through ChannelService."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import pytest
import pytest_asyncio
import telegram
from telegram.error import TimedOut

from core.channels import ChannelConfigError, ChannelError, ChannelService
from core.channels._telegram_actions import TelegramAction, TelegramActionName
from core.channels.adapter import FileData, RouteFacts, parse_bound_run_callback_data
from core.channels.telegram import TelegramChannelAdapter
from core.extensions import InteractionButton
from core.sessions import ChatSessionManager, SessionAddress

from .channels_test_support import make_config, make_service, saved_run_button_ids, wait_until
from .telegram_test_support import make_migration_update

pytestmark = pytest.mark.usefixtures("current_format_data_directory")

_CHANNEL = "tg-assistant"
_OWNER = "assistant"
_GUEST = "writer"
_CHAT = -100123
_OTHER_CHAT = -100124
_BOT_ID = 901


@dataclass(frozen=True)
class _Delivery:
    service: ChannelService
    sessions: ChatSessionManager
    bot: Any
    owner: RouteFacts
    guest: RouteFacts


@pytest_asyncio.fixture
async def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Delivery]:
    bot = create_autospec(telegram.Bot, instance=True)
    bot.bot = SimpleNamespace(id=_BOT_ID, username="example_bot", full_name="Example Bot")
    polling = asyncio.Event()

    async def get_updates(*_args: Any, **_kwargs: Any) -> None:
        polling.set()
        await asyncio.Future()

    bot._post.side_effect = get_updates
    application = SimpleNamespace(bot=bot, initialize=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(TelegramChannelAdapter, "_build_application", lambda *_: application)
    sessions = ChatSessionManager(tmp_path)
    service = make_service(tmp_path, chat_sessions=sessions, known_agent_ids={_OWNER, _GUEST})
    config = replace(
        make_config(allowed_chat_ids=[_CHAT, _OTHER_CHAT]),
        telegram_grants={_GUEST: [str(_CHAT)]},
    )
    monkeypatch.setenv(config.token_env_var, "fake-credential-for-tests")
    try:
        # A grant change can request a restart while the old adapter is
        # still stopping. Only the running service supervises that handoff.
        service.start()
        await service.create_channel(config)
        await asyncio.wait_for(polling.wait(), timeout=5)
        owner = await sessions.create_async(_OWNER, "telegram-owner")
        guest = await sessions.create_async(_GUEST, "telegram-guest")
        yield _Delivery(
            service,
            sessions,
            bot,
            RouteFacts(
                _OWNER, owner.address.session_id, owner.generation_id, agent_identity=_OWNER
            ),
            RouteFacts(
                _GUEST, guest.address.session_id, guest.generation_id, agent_identity=_GUEST
            ),
        )
    finally:
        await service.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_shared_bot_requires_a_granted_chat_and_the_agents_session(
    delivery: _Delivery,
) -> None:
    send = TelegramAction(action="send", chat_id=_CHAT, text="Update")
    with pytest.raises(ChannelConfigError, match="not shared"):
        await delivery.service.telegram_action(
            _CHANNEL, replace(send, chat_id=_OTHER_CHAT), agent_id=_GUEST, origin=delivery.guest
        )
    with pytest.raises(ChannelConfigError, match="requires an Identity Agent Session"):
        await delivery.service.telegram_action(_CHANNEL, send, agent_id=_GUEST, origin=None)
    with pytest.raises(ChannelConfigError, match="does not match this Session"):
        await delivery.service.telegram_action(
            _CHANNEL, send, agent_id=_GUEST, origin=delivery.owner
        )
    delivery.bot.send_message.assert_not_awaited()

    delivery.bot.send_message.return_value = SimpleNamespace(message_id=42)
    receipt = await delivery.service.telegram_action(
        _CHANNEL, send, agent_id=_GUEST, origin=delivery.guest
    )
    assert receipt.message_ids == (42,)
    assert delivery.bot.send_message.await_args.kwargs["chat_id"] == _CHAT


@pytest.mark.asyncio
async def test_shared_send_only_annotates_an_existing_main_conversation(
    delivery: _Delivery,
) -> None:
    async def record(topic: str | None) -> bool:
        return await delivery.service.record_outbound_note(
            _CHANNEL,
            str(_CHAT),
            "Guest post",
            thread_id=topic,
            expected_agent_id=_GUEST,
            expected_platform="telegram",
            telegram_bot_id=_BOT_ID,
        )

    assert not await record("42")
    route = await delivery.service.ensure_outbound_session(_CHANNEL, str(_CHAT), thread_id="73")
    address = SessionAddress(project_id=None, agent_id=_OWNER, session_id=route.session_id)
    session = delivery.sessions.get(address)
    before = delivery.sessions.get_metadata(address)
    assert not session.load()
    assert await record("42")
    assert await record(None)
    assert delivery.sessions.get_metadata(address) == before
    assert [entry.role for entry in session.load()] == ["note", "note"]


@pytest.mark.asyncio
async def test_a_live_group_migration_preserves_telegram_action_access(delivery: _Delivery) -> None:
    moved_chat = -100999
    service = delivery.service
    adapter = service._connections.active_adapter(_CHANNEL)
    assert isinstance(adapter, TelegramChannelAdapter)
    engine = service._connections.active_engine(_CHANNEL)
    before = (await service.get_channel(_CHANNEL)).telegram_grants_basis
    delivery.bot.send_message.return_value = SimpleNamespace(message_id=42)

    await adapter._handle_chat_migration(
        make_migration_update(chat_id=_CHAT, migrate_to=moved_chat), None
    )

    saved = await service.get_channel(_CHANNEL)
    assert service._connections.active_adapter(_CHANNEL) is adapter
    assert saved.telegram_grants_basis != before
    assert engine.config.telegram_grants == {_GUEST: [str(moved_chat)]}
    assert str(moved_chat) in engine.config.allowed_chat_ids
    for route, chat_id in ((delivery.owner, _OTHER_CHAT), (delivery.guest, moved_chat)):
        receipt = await service.telegram_action(
            _CHANNEL,
            TelegramAction(action="send", chat_id=chat_id, text="Update"),
            agent_id=route.agent_id,
            origin=route,
            expected_basis=saved.telegram_grants_basis,
        )
        assert receipt.message_ids == (42,)
        assert delivery.bot.send_message.await_args.kwargs["chat_id"] == chat_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_name", "method_name"), [("edit", "edit_message_text"), ("delete", "delete_message")]
)
async def test_message_changes_require_tracking_for_the_sending_agent(
    delivery: _Delivery, action_name: TelegramActionName, method_name: str
) -> None:
    send = TelegramAction(action="send", chat_id=_CHAT, text="Update")
    delivery.bot.send_message.side_effect = [SimpleNamespace(message_id=id_) for id_ in (42, 43)]
    await delivery.service.telegram_action(_CHANNEL, send, agent_id=_OWNER, origin=delivery.owner)
    await delivery.service.telegram_action(_CHANNEL, send, agent_id=_GUEST, origin=delivery.guest)
    change = TelegramAction(
        action=action_name,
        chat_id=_CHAT,
        message_id=42,
        text="Edited" if action_name == "edit" else None,
    )
    method = getattr(delivery.bot, method_name)
    with pytest.raises(ChannelConfigError, match="your own tracked"):
        await delivery.service.telegram_action(
            _CHANNEL, change, agent_id=_GUEST, origin=delivery.guest
        )
    with pytest.raises(ChannelConfigError, match="your own tracked"):
        await delivery.service.telegram_action(
            _CHANNEL, replace(change, message_id=99), agent_id=_GUEST, origin=delivery.guest
        )
    method.assert_not_awaited()

    method.return_value = True
    await delivery.service.telegram_action(
        _CHANNEL, replace(change, message_id=43), agent_id=_GUEST, origin=delivery.guest
    )
    method.assert_awaited_once()
    assert method.await_args.kwargs["message_id"] == 43


@pytest.mark.asyncio
async def test_replacement_run_buttons_follow_the_original_message_topic(
    delivery: _Delivery,
) -> None:
    delivery.bot.send_message.return_value = SimpleNamespace(
        message_id=43, is_topic_message=True, message_thread_id=17
    )
    await delivery.service.telegram_action(
        _CHANNEL,
        TelegramAction(action="send", chat_id=_CHAT, topic_id=17, text="Choose"),
        agent_id=_GUEST,
        origin=delivery.guest,
    )
    edit = TelegramAction(
        action="edit",
        chat_id=_CHAT,
        message_id=43,
        buttons=[[InteractionButton("Next", "run:next")]],
    )
    await delivery.service.telegram_action(_CHANNEL, edit, agent_id=_GUEST, origin=delivery.guest)
    markup = delivery.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    parsed = parse_bound_run_callback_data(markup.inline_keyboard[0][0].callback_data)
    assert parsed is not None
    state = delivery.service._state
    claim = await state.run_async(
        state.claim_run_button_binding,
        _CHANNEL,
        parsed[0],
        platform_target=str(_CHAT),
        thread_id="17",
        bot_id=_BOT_ID,
    )
    try:
        assert claim.status == "claimed" and claim.binding is not None
        assert claim.binding.origin_generation_id == delivery.guest.generation_id
        assert claim.binding.original_button_data[parsed[1]] == "run:next"
    finally:
        state.finish_run_button_claim(_CHANNEL, parsed[0])


@pytest.mark.asyncio
async def test_shared_forward_requires_access_to_the_source_and_destination(
    delivery: _Delivery,
) -> None:
    action = TelegramAction(action="forward", chat_id=_CHAT, from_chat_id=_OTHER_CHAT, message_id=5)
    with pytest.raises(ChannelConfigError, match="not shared"):
        await delivery.service.telegram_action(
            _CHANNEL, action, agent_id=_GUEST, origin=delivery.guest
        )
    delivery.bot.forward_message.assert_not_awaited()

    delivery.bot.forward_message.return_value = SimpleNamespace(message_id=43)
    receipt = await delivery.service.telegram_action(
        _CHANNEL, replace(action, from_chat_id=_CHAT), agent_id=_GUEST, origin=delivery.guest
    )
    delivery.bot.forward_message.assert_awaited_once_with(
        chat_id=_CHAT, from_chat_id=_CHAT, message_id=5
    )
    assert receipt.message_ids == (43,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_name", "method_name"), [("pin", "pin_chat_message"), ("unpin", "unpin_chat_message")]
)
async def test_only_the_main_agent_can_manage_pins(
    delivery: _Delivery, action_name: TelegramActionName, method_name: str
) -> None:
    action = TelegramAction(action=action_name, chat_id=_CHAT, message_id=42)
    method = getattr(delivery.bot, method_name)
    with pytest.raises(ChannelConfigError, match="main Agent"):
        await delivery.service.telegram_action(
            _CHANNEL, action, agent_id=_GUEST, origin=delivery.guest
        )
    method.assert_not_awaited()

    method.return_value = True
    await delivery.service.telegram_action(_CHANNEL, action, agent_id=_OWNER, origin=delivery.owner)
    method.assert_awaited_once()
    assert method.await_args.kwargs["message_id"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("first_upload", [True, False])
async def test_failed_upload_before_keyboard_discards_its_binding(
    delivery: _Delivery, first_upload: bool
) -> None:
    if first_upload:
        delivery.bot.send_media_group.side_effect = TimedOut()
    else:
        delivery.bot.send_media_group.return_value = tuple(
            SimpleNamespace(message_id=i) for i in (42, 43)
        )
        delivery.bot.send_document.side_effect = TimedOut()
    action = TelegramAction(
        action="send",
        chat_id=_CHAT,
        text="Review",
        buttons=((InteractionButton("Continue", "run:continue"),),),
        files=(
            FileData("first.png", "image/png", b"first"),
            FileData("second.png", "image/png", b"second"),
            FileData("appendix.pdf", "application/pdf", b"appendix"),
        ),
    )
    send = delivery.service.telegram_action(
        _CHANNEL, action, agent_id=_GUEST, origin=delivery.guest
    )
    if first_upload:
        with pytest.raises(ChannelError) as failure:
            await send
        assert failure.value.possibly_delivered
    else:
        receipt = await send
        assert receipt.message_ids == (42, 43) and receipt.error
    delivery.bot.send_message.assert_not_awaited()
    assert not saved_run_button_ids(delivery.service, _CHANNEL)


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "topic"), [(17, "17"), (1, None)], ids=["topic", "general"])
async def test_partial_delivery_keeps_message_and_run_button_origins(
    delivery: _Delivery, requested: int, topic: str | None
) -> None:
    delivery.bot.send_message.side_effect = TimedOut()
    delivery.bot.send_document.return_value = SimpleNamespace(
        message_id=44, is_topic_message=topic is not None, message_thread_id=requested
    )
    delivery.bot.send_media_group.return_value = tuple(
        SimpleNamespace(
            message_id=id_, is_topic_message=topic is not None, message_thread_id=requested
        )
        for id_ in (42, 43)
    )
    receipt = await delivery.service.telegram_action(
        _CHANNEL,
        TelegramAction(
            action="send",
            chat_id=_CHAT,
            topic_id=requested,
            text="Review these images",
            buttons=((InteractionButton("Continue", "run:continue"),),),
            files=(
                FileData("first.png", "image/png", b"first"),
                FileData("second.png", "image/png", b"second"),
                FileData("appendix.pdf", "application/pdf", b"appendix"),
            ),
        ),
        agent_id=_GUEST,
        origin=delivery.guest,
    )

    assert receipt.message_ids == (42, 43, 44)
    assert receipt.error and receipt.error.possibly_delivered
    delivery.bot.send_document.assert_awaited_once()

    state = delivery.service._state
    for message_id in receipt.message_ids:
        assert (
            await state.run_async(
                state.telegram_message_origin,
                _CHANNEL,
                _BOT_ID,
                str(_CHAT),
                message_id,
                thread_id=topic,
            )
            == delivery.guest
        )
    assert (
        await state.run_async(
            state.telegram_message_origin, _CHANNEL, _BOT_ID, str(_CHAT), 45, thread_id=topic
        )
        is None
    )

    markup = delivery.bot.send_message.await_args.kwargs["reply_markup"]
    parsed = parse_bound_run_callback_data(markup.inline_keyboard[0][0].callback_data)
    assert parsed is not None
    binding_id, button_index = parsed
    wrong_bot = await state.run_async(
        state.claim_run_button_binding,
        _CHANNEL,
        binding_id,
        platform_target=str(_CHAT),
        thread_id=topic,
        bot_id=_BOT_ID + 1,
    )
    assert wrong_bot.status == "target_mismatch"
    claim = await state.run_async(
        state.claim_run_button_binding,
        _CHANNEL,
        binding_id,
        platform_target=str(_CHAT),
        thread_id=topic,
        bot_id=_BOT_ID,
    )
    try:
        assert claim.status == "claimed" and claim.binding is not None
        assert claim.binding.original_button_data[button_index] == "run:continue"
        assert claim.binding.origin_agent_id == delivery.guest.agent_id
        assert claim.binding.origin_agent_identity == delivery.guest.agent_identity
        assert claim.binding.origin_session_id == delivery.guest.session_id
        assert claim.binding.origin_generation_id == delivery.guest.generation_id
    finally:
        state.finish_run_button_claim(_CHANNEL, binding_id)


@pytest.mark.asyncio
async def test_recreated_session_cannot_use_the_previous_generation(delivery: _Delivery) -> None:
    address = SessionAddress(project_id=None, agent_id=_GUEST, session_id=delivery.guest.session_id)
    delivery.bot.send_message.return_value = SimpleNamespace(message_id=42)
    await delivery.service.telegram_action(
        _CHANNEL,
        TelegramAction(action="send", chat_id=_CHAT, text="Original"),
        agent_id=_GUEST,
        origin=delivery.guest,
    )
    delivery.bot.send_message.reset_mock()
    await delivery.sessions.run_async(delivery.sessions.delete, address)
    current = await delivery.sessions.create_async(_GUEST, delivery.guest.session_id)
    assert current.generation_id != delivery.guest.generation_id
    with pytest.raises(ChannelConfigError, match="your own tracked"):
        await delivery.service.telegram_action(
            _CHANNEL,
            TelegramAction(action="delete", chat_id=_CHAT, message_id=42),
            agent_id=_GUEST,
            origin=replace(delivery.guest, generation_id=current.generation_id),
        )
    delivery.bot.delete_message.assert_not_awaited()

    with pytest.raises(ChannelConfigError, match="Session ended"):
        await delivery.service.telegram_action(
            _CHANNEL,
            TelegramAction(action="send", chat_id=_CHAT, text="Stale update"),
            agent_id=_GUEST,
            origin=delivery.guest,
        )
    delivery.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_while_preparing_a_shared_send_prevents_dispatch(
    delivery: _Delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    checking = asyncio.Event()
    resume = asyncio.Event()
    lookup = delivery.sessions.get_input_target_async

    async def pause_after_lookup(*args: Any, **kwargs: Any) -> Any:
        target = await lookup(*args, **kwargs)
        checking.set()
        await resume.wait()
        return target

    monkeypatch.setattr(delivery.sessions, "get_input_target_async", pause_after_lookup)
    previous_adapter = delivery.service._connections.adapter(_CHANNEL)
    send = asyncio.create_task(
        delivery.service.telegram_action(
            _CHANNEL,
            TelegramAction(action="send", chat_id=_CHAT, text="Should not send"),
            agent_id=_GUEST,
            origin=delivery.guest,
        )
    )

    def replacement_is_active() -> bool:
        adapter = delivery.service._connections.adapter(_CHANNEL)
        return (
            isinstance(adapter, TelegramChannelAdapter)
            and adapter is not previous_adapter
            and adapter.bot_id == _BOT_ID
        )

    try:
        await asyncio.wait_for(checking.wait(), timeout=5)
        await delivery.service.update_channel(_CHANNEL, telegram_grants={})
        await wait_until(replacement_is_active, timeout=5)
        resume.set()
        with pytest.raises(ChannelConfigError, match="not shared|connection changed"):
            await send
        delivery.bot.send_message.assert_not_awaited()
    finally:
        resume.set()
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)
