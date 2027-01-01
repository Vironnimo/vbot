"""Telegram inbound messages: allowlist, routing, group addressing, commands and migrations."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import telegram

import core.channels._telegram_inbound as telegram_inbound
from core.attachments import AttachmentStore
from core.channels import ChannelConfigError
from core.channels._telegram_inbox import TelegramInboxClaim, TelegramInput
from core.chat import MessageSender
from core.chat.content_blocks import MediaBlock
from core.runs import Run
from core.sessions import SessionAddress

from .engine_test_support import (
    CHANNEL_GROUP_REPLY_SURFACE,
    CHANNEL_REPLY_SURFACE,
    QUEUE_DRAIN_TIMEOUT_SECONDS,
    SESSION_ID,
    MemoryChannelAccessRegistry,
    assert_member_trigger,
    channel_state,
    make_completed_run,
    make_conversation,
)
from .telegram_test_support import (
    PNG_BYTES,
    ManualClock,
    drain_chat_queue,
    make_adapter,
    make_media_update,
    make_migration_update,
    make_update,
    make_workflow_dispatcher,
    photo,
    sent_texts,
    telegram_file,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_GROUP_SESSION = "ch-tg-assistant--10001"
_UNSUPPORTED_REPLY = "Sorry, this message type isn't supported yet."


def _address(session_id: str) -> SessionAddress:
    return SessionAddress(project_id=None, agent_id="assistant", session_id=session_id)


def _run_texts(trigger: AsyncMock) -> list[Any]:
    return [awaited.args[1] for awaited in trigger.await_args_list]


# --- Allowlist and routing ------------------------------------------------------------


@pytest.mark.parametrize(
    ("update", "kind", "display_name"),
    [
        (make_update(chat_id=-10099, chat_title=" Team Chat "), "group", "Team Chat"),
        (make_update(chat_id=-10099), "group", None),
        (
            make_update(chat_id=99999, user_full_name="Julian B.", user_username="jb"),
            "direct",
            "Julian B.",
        ),
        (make_update(chat_id=99999, user_full_name="  ", user_username="alice"), "direct", "alice"),
        (make_update(chat_id=99999), "direct", None),
    ],
    ids=["group-title", "group-untitled", "sender-name", "sender-username", "sender-unnamed"],
)
async def test_denied_chats_are_recorded_for_status_without_logging_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    update: SimpleNamespace,
    kind: str,
    display_name: str | None,
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(tmp_path, monkeypatch, allowed_chat_ids=[12345])
    caplog.set_level(logging.DEBUG, logger="vbot.channels.telegram")

    await adapter._handle_inbound_message(update, None)
    await adapter._handle_inbound_message(update, None)

    chat_id = str(update.effective_chat.id)
    [entry] = adapter.denied_chats()
    assert (entry.chat_id, entry.kind, entry.display_name, entry.count) == (
        chat_id,
        kind,
        display_name,
        2,
    )
    trigger.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    # Chat ids and names stay in channel status; the log names only the kind.
    assert chat_id not in caplog.text
    assert display_name is None or display_name not in caplog.text
    await adapter.stop()


@pytest.mark.parametrize(
    "handler",
    [
        "_handle_inbound_media",
        "_handle_inbound_structured_message",
        "_handle_unsupported_message_type",
    ],
)
async def test_every_message_handler_refuses_chats_outside_the_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        attachment_store=AttachmentStore(tmp_path),
    )
    update = make_media_update(
        chat_id=99999, photo=photo("u1"), location=SimpleNamespace(latitude=1.0, longitude=2.0)
    )

    await getattr(adapter, handler)(update, None)
    await drain_chat_queue(adapter, 99999)

    assert [entry.chat_id for entry in adapter.denied_chats()] == ["99999"]
    trigger.assert_not_awaited()
    bot.get_file.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    await adapter.stop()


@pytest.mark.parametrize("sender_chat", [None, SimpleNamespace(id=-123, title="News")])
async def test_a_forum_topic_shares_its_groups_session_and_access_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender_chat: SimpleNamespace | None
) -> None:
    trigger = AsyncMock(
        return_value=make_completed_run(output_text="ok", session_id=_GROUP_SESSION)
    )
    registry = MemoryChannelAccessRegistry()
    adapter, sessions, _trigger, _bot = make_adapter(
        tmp_path,
        monkeypatch,
        dm_scope="main",
        allowed_chat_ids=[-10001],
        response_mode="all",
        trigger_run=trigger,
        access_registry=registry,
    )

    update = make_update(chat_id=-10001, message_thread_id=42, is_topic_message=True)
    update.effective_message.sender_chat = sender_chat
    update.effective_message.from_user = update.effective_user
    await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, -10001)

    # Groups (negative chat ids) ignore dm_scope and share one Session per chat.
    assert sessions.exists(_address(_GROUP_SESSION))
    sender = (
        MessageSender(id="-123", display_name="News")
        if sender_chat
        else MessageSender(id="50", display_name="50")
    )
    assert_member_trigger(
        trigger,
        "assistant",
        "hello",
        _GROUP_SESSION,
        sender=sender,
        reply_surface=CHANNEL_GROUP_REPLY_SURFACE,
    )
    assert registry.participants == {"-10001": {sender.id: sender.display_name}}
    await adapter.stop()


async def test_outbound_sessions_are_routed_by_the_target_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, sessions, _trigger, _bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )

    direct = await adapter.ensure_outbound_session("12345")
    await adapter.ensure_outbound_session("12345")
    group = await adapter.ensure_outbound_session("-10001", thread_id="42")

    assert (direct.agent_id, direct.session_id, group.session_id) == (
        "assistant",
        SESSION_ID,
        _GROUP_SESSION,
    )
    metadata = sessions.get_metadata(_address(SESSION_ID))
    assert (metadata["source_channel_id"], metadata["platform"], metadata["platform_conv_id"]) == (
        "tg-assistant",
        "telegram",
        "12345",
    )
    assert metadata["last_reply_target"] == {
        "channel_id": "tg-assistant",
        "platform_target": "12345",
    }
    # A proactive target has no real sender, so no participant is recorded.
    assert "participants" not in metadata
    assert [
        message for message in sessions.get(_address(SESSION_ID)).load() if message.role == "note"
    ] == []
    assert sessions.get_metadata(_address(_GROUP_SESSION))["last_reply_target"] == {
        "channel_id": "tg-assistant",
        "platform_target": "-10001",
        "thread_id": "42",
    }
    with pytest.raises(ChannelConfigError):
        await adapter.ensure_outbound_session("not-a-chat-id")
    await adapter.stop()


# --- Group addressing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("update", "addressed"),
    [
        (make_update(chat_id=-10001, text="hi @MyBot, are you there?"), True),
        (make_update(chat_id=-10001, text="hey HÉLPFUL   bot!"), True),
        (make_media_update(chat_id=-10001, caption="He\u0301lpful Bot!", photo=photo("u1")), True),
        (make_update(chat_id=-10001, text="Helpful Bot"), False),
        (make_update(chat_id=-10001, text="what did you mean?", reply_to_user_id=999), True),
        (make_media_update(chat_id=-10001, caption="@MyBot look at this", photo=photo("u1")), True),
        (make_update(chat_id=-10001, text="Contact sam@MyBot.example"), False),
        (make_update(chat_id=-10001, text="Contact +4912345@MyBot.example"), False),
        (make_update(chat_id=-10001, text='Contact "Sam West"@MyBot.example'), False),
        (make_update(chat_id=-10001, text="**@MyBot** here?"), True),
        (
            make_media_update(chat_id=-10001, caption="-sam+work@MyBot.example", photo=photo("u1")),
            False,
        ),
        (make_update(chat_id=-10001, text="sam@MyBot.example, (@MyBot) please reply"), True),
        (make_update(chat_id=-10001, text="/unknown@MyBot"), True),
        (make_update(chat_id=-10001, text="hi @MyBotty"), False),
        (make_update(chat_id=-10001, text="Unhélpful Bot"), False),
        (make_update(chat_id=-10001, text="İHélpful Bot"), False),
        (make_update(chat_id=-10001, text="Hélpful Bot\u0308"), False),
        (make_update(chat_id=-10001, text="Hélpful Botany"), False),
        (make_update(chat_id=-10001, text="just chatting"), False),
    ],
    ids=[
        "username",
        "visible-name",
        "decomposed-caption",
        "different-accent",
        "reply-to-bot",
        "caption",
        "email-in-text",
        "phone-email",
        "quoted-email",
        "emphasized-mention",
        "email-in-caption",
        "email-and-address",
        "command-address",
        "longer-username",
        "name-inside-word",
        "combining-mark-prefix",
        "combining-mark-suffix",
        "name-prefix",
        "unaddressed",
    ],
)
async def test_group_messages_are_addressed_by_the_bot_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, update: SimpleNamespace, addressed: bool
) -> None:
    trigger = AsyncMock(
        return_value=make_completed_run(output_text="ok", session_id=_GROUP_SESSION)
    )
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        bot_username="MyBot",
        bot_display_name="Hélpful Bot",
        bot_id=999,
    )
    bot.get_file.return_value = telegram_file(PNG_BYTES)
    is_media = hasattr(update.effective_message, "photo")
    handler = adapter._handle_inbound_media if is_media else adapter._handle_inbound_message

    await handler(update, None)
    await drain_chat_queue(adapter, -10001)

    assert trigger.await_count == int(addressed)
    assert sessions.exists(_address(_GROUP_SESSION)) is addressed
    await adapter.stop()


# --- Commands and /start --------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "run_text", "reply"),
    [
        ("/workflow@mybot coder", None, "Workflow coder complete."),
        ("/workflow@MyBot\ncoder", None, "Workflow coder complete."),
        ("/workflow\ncoder@MyBot", None, "Workflow coder@MyBot complete."),
        ("/workflow@OtherBot coder", "/workflow@OtherBot coder", "ok"),
        ("/agent@MyBot planner", None, "The /agent command is not available through Telegram."),
    ],
    ids=["own-bot", "newline", "suffix-in-argument", "other-bot", "unavailable-on-telegram"],
)
async def test_a_command_suffix_addresses_only_this_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, run_text: str | None, reply: str
) -> None:
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        command_dispatcher=make_workflow_dispatcher(),
        bot_username="MyBot",
        bot_id=999,
    )

    await adapter._handle_inbound_message(make_update(text=text), None)
    await drain_chat_queue(adapter, 12345)

    assert _run_texts(trigger) == ([run_text] if run_text else [])
    bot.send_message.assert_awaited_once_with(chat_id=12345, text=reply)
    await adapter.stop()


@pytest.mark.parametrize(
    ("text", "message_id", "origin_type"),
    [
        ("Pickup time", None, "hidden_user"),
        ("/new", 700, "hidden_user"),
        ("/start", 700, "hidden_user"),
        ("/ping", None, "future"),
        ("/workflow@MyBot coder", 700, "hidden_user"),
    ],
)
async def test_forwarded_text_keeps_only_the_supplied_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    message_id: int | None,
    origin_type: str,
) -> None:
    adapter, _sessions, trigger, _bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=AsyncMock(return_value=make_completed_run(output_text="ok")),
        command_dispatcher=make_workflow_dispatcher(),
        bot_username="MyBot",
        bot_id=999,
    )
    update = make_update(text=text, message_id=message_id)
    update.effective_message.forward_origin = SimpleNamespace(
        type=origin_type, sender_user_name="Pat\n<room>"
    )
    await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, 12345)
    (rendered,) = _run_texts(trigger)
    assert "<room>" not in rendered
    expected = (
        {"type": "hidden_user", "name": "Pat\n<room>"}
        if origin_type == "hidden_user"
        else {"type": "unknown"}
    )
    assert rendered.startswith("[Telegram forward] ")
    assert json.loads(rendered.split("] ", 1)[1]) == {**expected, "text": text}
    await adapter.stop()


@pytest.mark.parametrize("caption", [False, True])
async def test_forwarded_secret_is_removed_without_execution_or_quotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caption: bool
) -> None:
    dispatcher = make_workflow_dispatcher()
    execute = AsyncMock()
    monkeypatch.setattr(dispatcher, "execute", execute)
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        command_dispatcher=dispatcher,
        bot_username="MyBot",
        bot_id=999,
    )
    bot.delete_message = AsyncMock(return_value=True)
    origin = SimpleNamespace(type="hidden_user", sender_user_name="Pat")
    command = "/secret@OtherBot" if caption else "/secret@MyBot"
    text = f" {command}\nTOKEN synthetic-value"
    if caption:
        update = make_media_update(
            message_id=700, caption=text, forward_origin=origin, photo=photo("u1")
        )
        await adapter._handle_inbound_media(update, None)
    else:
        update = make_update(message_id=700, text=text)
        update.effective_message.forward_origin = origin
        await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, 12345)
    execute.assert_not_awaited()
    trigger.assert_not_awaited()
    bot.get_file.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=12345, message_id=700)
    assert sent_texts(bot) == ["vBot ignored a forwarded command containing a secret."]
    await adapter.stop()


async def test_held_text_runs_on_its_own_once_the_settle_window_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Telegram sends a comment typed in the forwarding UI as its own message just
    # before the forwarded media, so text waits briefly for a following forward.
    clock = ManualClock()
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, _bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=trigger, clock=clock
    )

    update = make_update(text="\U0001f4d8 Plan / Plan: Alex / Alex / Alex", message_id=700)
    update.effective_message.entities = [
        SimpleNamespace(type="text_link", offset=3, length=4, url="https://east.test"),
        SimpleNamespace(type="text_link", offset=10, length=4, url="https://west.test"),
        SimpleNamespace(type="text_mention", offset=16, length=4, user=SimpleNamespace(id=701)),
        SimpleNamespace(type="text_mention", offset=23, length=4, user=SimpleNamespace(id=702)),
    ]
    await adapter._handle_inbound_message(update, None)
    await clock.advance(telegram_inbound._FORWARD_COMMENT_SETTLE_SECONDS)
    await drain_chat_queue(adapter, 12345)

    assert _run_texts(trigger) == [
        "\U0001f4d8 [Plan](https://east.test) / [Plan](https://west.test): "
        "[Alex](tg://user?id=701) / [Alex](tg://user?id=702) / Alex"
    ]
    await adapter.stop()


@pytest.mark.parametrize("photo_message", [False, True], ids=["text", "photo"])
async def test_incoming_url_buttons_preserve_label_target_pairs_as_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, photo_message: bool
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=AsyncMock(return_value=make_completed_run(output_text="ok")),
        attachment_store=AttachmentStore(tmp_path),
    )
    bot.get_file.return_value = telegram_file(PNG_BYTES)
    field = "caption" if photo_message else "text"
    message: dict[str, Any] = {
        "message_id": 700,
        "date": 100,
        "chat": {"type": "private", "id": 12345},
        "from": {"is_bot": False, "id": 12345, "first_name": "Pat"},
        "via_bot": {"is_bot": True, "id": 123, "first_name": "Plans"},
        field: "Which plan?",
        "caption_entities" if photo_message else "entities": [
            {"type": "text_link", "offset": 6, "length": 4, "url": "https://plans.invalid"}
        ],
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "Pickup", "url": "https://north.invalid"}],
                [
                    {"text": "Callback", "callback_data": "https://callback.invalid"},
                    {"text": "/new\n<Return>", "url": "https://south.invalid"},
                ],
            ]
        },
    }
    if photo_message:
        message["photo"] = [{"file_id": "photo", "file_unique_id": "u1", "width": 1, "height": 1}]
    update = telegram.Update.de_json({"update_id": 1, "message": message}, None)
    if photo_message:
        await adapter._handle_inbound_media(update, None)
    else:
        await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, 12345)
    (content,) = _run_texts(trigger)
    if photo_message:
        caption, image = content
        assert isinstance(image, MediaBlock)
        content = caption.text
    assert "<Return>" not in content
    question, buttons = content.split("\n")
    assert question == "Which [plan](https://plans.invalid)?"
    assert json.loads(buttons.split("] ", 1)[1]) == [
        {"row": 1, "column": 1, "label": "Pickup", "url": "https://north.invalid"},
        {"row": 2, "column": 2, "label": "/new\n<Return>", "url": "https://south.invalid"},
    ]
    await adapter.stop()


@pytest.mark.parametrize("chat_id", [12345, -10001])
async def test_external_map_is_quoted_separately_from_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_id: int
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[chat_id],
        bot_username="MyBot",
        bot_id=999,
        trigger_run=AsyncMock(return_value=make_completed_run(output_text="ok")),
    )
    location = telegram.Location(longitude=8.123, latitude=51.012)
    external = (
        SimpleNamespace(venue=telegram.Venue(location, "North", "Gate 1"))
        if chat_id < 0
        else SimpleNamespace(location=location)
    )
    question = "@MyBot where?"
    update = make_update(chat_id=chat_id, text=question, message_id=700)
    update.effective_message.external_reply = external
    await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, chat_id)
    (content,) = _run_texts(trigger)
    text, quote = content.split("\n")
    assert text == question
    details = json.loads(quote.split("] ", 1)[1])
    assert "51.012" in details["coordinates"] and "8.123" in details["coordinates"]
    if chat_id < 0:
        assert (details["title"], details["address"]) == ("North", "Gate 1")
    bot.get_file.assert_not_awaited()
    await adapter.stop()


async def test_link_preview_choices_are_data_separate_from_the_visible_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, _sessions, trigger, _bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        bot_username="MyBot",
        bot_id=999,
        trigger_run=AsyncMock(return_value=make_completed_run(output_text="ok")),
    )
    hidden = make_update(chat_id=-10001, message_id=700, text="Which map?")
    hidden.effective_message.link_preview_options = telegram.LinkPreviewOptions(
        url="https://map.invalid/@MyBot"
    )
    await adapter._handle_inbound_message(hidden, None)
    await drain_chat_queue(adapter, -10001)
    trigger.assert_not_awaited()
    question = "@MyBot https://north.invalid https://south.invalid"
    for index, settings in enumerate(
        (
            telegram.LinkPreviewOptions(url="https://south.invalid"),
            telegram.LinkPreviewOptions(is_disabled=True),
        ),
        1,
    ):
        update = make_update(chat_id=-10001, text=question, message_id=700 + index)
        update.effective_message.link_preview_options = settings
        await adapter._handle_inbound_message(update, None)
        await drain_chat_queue(adapter, -10001)
        plain, preview = _run_texts(trigger)[-1].split("\n")
        assert plain == question
        assert json.loads(preview.split("] ", 1)[1]) == settings.to_dict()
    await adapter.stop()


@pytest.mark.parametrize(
    "source", ["button-label", "button-url", "inline-link", "quiz-link", "preview"]
)
async def test_group_checks_link_metadata_before_quoting_or_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    adapter, sessions, trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[-10001], bot_username="MyBot", bot_id=999
    )
    adapter._config.observe_unaddressed = True
    bot.delete_message = AsyncMock(return_value=True)
    key = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
    url = f"https://plan.invalid/<{key}>"
    if source == "button-url":
        update = make_media_update(chat_id=-10001, message_id=700, photo=photo("u1"))
        button = SimpleNamespace(text="Plan", url=url)
    else:
        update = make_update(chat_id=-10001, message_id=700, text="@MyBot check this")
        button = SimpleNamespace(text=f"Plan\n{key}", url="https://plan.invalid/")
    update.effective_message.forward_origin = SimpleNamespace(
        type="hidden_user", sender_user_name="Pat"
    )
    if source == "quiz-link":
        update.effective_message.poll = SimpleNamespace(
            type="quiz",
            question="Check?",
            is_closed=True,
            explanation="Map",
            explanation_entities=[SimpleNamespace(type="text_link", offset=0, length=3, url=url)],
        )
    elif source == "preview":
        update.effective_message.link_preview_options = telegram.LinkPreviewOptions(url=url)
    elif source == "inline-link":
        update.effective_message.entities = [
            SimpleNamespace(type="text_link", offset=7, length=5, url=url)
        ]
    else:
        update.effective_message.reply_markup = SimpleNamespace(inline_keyboard=[[button]])
    handler = {
        "button-url": adapter._handle_inbound_media,
        "quiz-link": adapter._handle_inbound_structured_message,
    }.get(source, adapter._handle_inbound_message)
    await handler(update, None)
    await drain_chat_queue(adapter, -10001)
    trigger.assert_not_awaited()
    bot.get_file.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=-10001, message_id=700)
    assert not sessions.exists(_address(_GROUP_SESSION))
    await adapter.stop()


@pytest.mark.parametrize("failure_at", ["timer", "stop"])
async def test_failed_album_leaves_later_turns_in_the_same_chat_for_inbox_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_at: str
) -> None:
    clock = ManualClock()
    clock.install(monkeypatch)
    inbox = channel_state(tmp_path).telegram_inbox("tg-assistant", 17, "owner")
    inbox.receive([TelegramInput(i, str(i)) for i in (1, 2, 3, 4)])
    inbox.checkpoint((1, 2, 3, 4))
    accepted: list[tuple[int, ...]] = []
    failed = False

    async def admit(*args: Any, inbox_claim: TelegramInboxClaim, **kwargs: Any) -> None:
        nonlocal failed
        if inbox_claim.ids == (1, 3) and not failed:
            failed = True
            raise OSError("admission unavailable")
        assert await inbox_claim.settle()
        accepted.append(inbox_claim.ids)

    async def replay() -> telegram_inbound.TelegramInboundBuffer:
        buffer = telegram_inbound.TelegramInboundBuffer("tg-assistant", admit, admit, Mock())
        for i, _, _ in inbox.pending():
            conversation = make_conversation(chat_id=67890 if i == 4 else 12345)
            message = make_media_update(
                message_id=i, media_group_id="album" if i in (1, 3, 4) else None
            ).effective_message
            await buffer.add_media(conversation, message, TelegramInboxClaim(inbox, (i,)))
        return buffer

    first = await replay()
    if failure_at == "timer":
        await clock.advance(telegram_inbound._ALBUM_FLUSH_SECONDS)
    await first.stop()
    assert failed and accepted == [(4,)]
    assert [i for i, _, _ in inbox.pending()] == [1, 2, 3]
    replacement = await replay()
    await replacement.stop()
    assert accepted == [(4,), (1, 3), (2,)]
    assert inbox.pending() == []


async def test_a_command_skips_the_settle_window_after_releasing_held_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        command_dispatcher=make_workflow_dispatcher(),
        clock=clock,
    )

    await adapter._handle_inbound_message(make_update(text="look at this", message_id=700), None)
    await adapter._handle_inbound_message(make_update(text="/ping", message_id=701), None)
    # The clock never advances: the held text reached the engine only because
    # the command released it, and the command answered without waiting.
    await drain_chat_queue(adapter, 12345)

    assert _run_texts(trigger) == ["look at this"]
    assert sorted(sent_texts(bot)) == ["ok", "pong"]
    await adapter.stop()


@pytest.mark.parametrize(
    ("chat_id", "text", "start_payload"),
    [
        (12345, "/start", ""),
        (12345, "/start  promo-2026  ", "promo-2026"),
        (12345, "/started", None),
        # Groups keep the normal message path for /start.
        (-10001, "/start", None),
    ],
    ids=["bare", "deep-link", "other-text", "group"],
)
async def test_start_in_a_direct_chat_asks_the_agent_to_greet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chat_id: int,
    text: str,
    start_payload: str | None,
) -> None:
    trigger = AsyncMock(return_value=make_completed_run(output_text="Hi, I'm vBot!"))
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[chat_id],
        response_mode="all",
        trigger_run=trigger,
    )

    await adapter._handle_inbound_message(make_update(chat_id=chat_id, text=text), None)
    await drain_chat_queue(adapter, chat_id)

    trigger.assert_awaited_once()
    assert trigger.await_args is not None
    prompt, options = trigger.await_args.args[1], trigger.await_args.kwargs
    if start_payload is None:
        assert prompt == text
        assert "internal" not in options
    else:
        # The literal "/start" never reaches the model as a user message; an
        # internal note asks the agent to greet in its own voice.
        assert "Greet them" in prompt
        # A deep link's parameter is worth surfacing; a bare /start has none.
        assert (f'start parameter "{start_payload}"' in prompt) == bool(start_payload)
        assert options["internal"] is True
        assert options["reply_surface"] == CHANNEL_REPLY_SURFACE
        messages = sessions.get(_address(SESSION_ID)).load()
        assert not any(message.role == "user" for message in messages)
    bot.send_message.assert_awaited_once_with(chat_id=chat_id, text="Hi, I'm vBot!")
    await adapter.stop()


async def test_handlers_return_once_their_work_is_queued_behind_a_busy_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PTB runs one handler at a time, so no handler may wait for a Run, a queued
    # turn or a media download; immediate commands still answer at once.
    run = Run(run_id="active", agent_id="assistant", session_id=SESSION_ID)
    trigger = AsyncMock(return_value=run)
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        command_dispatcher=make_workflow_dispatcher(),
        attachment_store=AttachmentStore(tmp_path),
    )
    downloading = asyncio.Event()

    async def get_file(*_args: Any, **_kwargs: Any) -> Any:
        downloading.set()
        return telegram_file(PNG_BYTES)

    bot.get_file.side_effect = get_file

    def handled(work: Any) -> Any:
        return asyncio.wait_for(work, timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)

    await handled(adapter._handle_inbound_message(make_update(text="hello"), None))
    await handled(adapter._handle_inbound_message(make_update(text="still queued"), None))
    await handled(adapter._handle_inbound_media(make_media_update(photo=photo("u1")), None))
    await handled(downloading.wait())
    await handled(adapter._handle_inbound_message(make_update(text="/ping"), None))
    assert sent_texts(bot) == ["pong"]

    run.mark_completed("done")
    await drain_chat_queue(adapter, 12345)
    first, second, media = [call.args[1] for call in trigger.await_args_list]
    assert (first, second) == ("hello", "still queued")
    assert [type(block) for block in media] == [MediaBlock]
    await adapter.stop()


# --- Location, contact and poll messages; unsupported types --------------------------


def _quiz(*correct: int, closed: bool = True) -> telegram.Poll:
    return telegram.Poll(
        id="p1",
        question="Direction?",
        options=[
            telegram.PollOption("North", 7, persistent_id="n"),
            telegram.PollOption("South", 2, persistent_id="s"),
        ],
        total_voter_count=9,
        is_closed=closed,
        is_anonymous=True,
        type="quiz",
        allows_multiple_answers=True,
        allows_revoting=False,
        members_only=False,
        correct_option_ids=correct,
        explanation="\U0001f4d8 Map / Map",
        explanation_entities=[
            telegram.MessageEntity("text_link", offset=3, length=3, url="https://east.test"),
            telegram.MessageEntity("text_link", offset=9, length=3, url="https://west.test"),
        ],
    )


@pytest.mark.parametrize(
    ("content", "rendered"),
    [
        (
            {"location": SimpleNamespace(latitude=52.5, longitude=13.4)},
            "[location shared] latitude 52.5, longitude 13.4",
        ),
        (
            {
                "location": SimpleNamespace(
                    latitude=52.5,
                    longitude=13.4,
                    horizontal_accuracy=1400,
                    live_period=900,
                    heading=90,
                )
            },
            "[location shared] latitude 52.5, longitude 13.4, accuracy radius 1400 m, "
            "live location snapshot (900 s sharing period), heading 90 degrees",
        ),
        (
            # A venue also carries its location; the venue rendering wins.
            {
                "venue": SimpleNamespace(
                    title="Cafe, West",
                    address="Main St 1, Gate 2",
                    location=SimpleNamespace(latitude=52.5, longitude=13.4),
                ),
                "location": SimpleNamespace(latitude=52.5, longitude=13.4),
            },
            '[location shared] {"title": "Cafe, West", "address": "Main St 1, Gate 2", '
            '"coordinates": "latitude 52.5, longitude 13.4"}',
        ),
        (
            {
                "contact": SimpleNamespace(
                    first_name="Max", last_name="Muster", phone_number="+49123"
                )
            },
            "[contact shared] Max Muster, phone: +49123",
        ),
        (
            {"contact": SimpleNamespace(first_name="Max", last_name=None, phone_number=None)},
            "[contact shared] Max",
        ),
        (
            {
                "poll": SimpleNamespace(
                    question="Lunch?",
                    options=[SimpleNamespace(text="Yes"), SimpleNamespace(text="No")],
                )
            },
            "[poll] Lunch?\n- Yes\n- No",
        ),
        (
            {
                "poll": SimpleNamespace(
                    question="Lunch?",
                    is_closed=True,
                    options=[
                        SimpleNamespace(text="Yes", voter_count=4),
                        SimpleNamespace(text="No", voter_count=1),
                    ],
                )
            },
            "[poll] Lunch? (closed)\n- Yes (4 votes)\n- No (1 vote)",
        ),
        (
            {
                "poll": SimpleNamespace(
                    question="Lunch?",
                    is_closed=False,
                    options=[
                        SimpleNamespace(text="Yes", voter_count=0),
                        SimpleNamespace(text="No"),
                    ],
                )
            },
            "[poll] Lunch? (open)\n- Yes (0 votes)\n- No",
        ),
        (
            {"poll": _quiz(1)},
            "[quiz] Direction? (closed)\n- North (7 votes)\n- South (2 votes) [correct]\n"
            'Explanation: "\U0001f4d8 [Map](https://east.test) / [Map](https://west.test)"',
        ),
        (
            {"poll": _quiz(0, 1)},
            "[quiz] Direction? (closed)\n- North (7 votes) [correct]\n- South (2 votes) [correct]\n"
            'Explanation: "\U0001f4d8 [Map](https://east.test) / [Map](https://west.test)"',
        ),
        (
            {"poll": _quiz()},
            "[quiz] Direction? (closed)\n- North (7 votes)\n- South (2 votes)\n"
            'Explanation: "\U0001f4d8 [Map](https://east.test) / [Map](https://west.test)"',
        ),
        (
            {"poll": _quiz(1, closed=False)},
            "[quiz] Direction? (open)\n- North (7 votes)\n- South (2 votes)",
        ),
        ({}, None),
    ],
    ids=[
        "location",
        "live-location",
        "venue",
        "contact",
        "contact-name-only",
        "poll",
        "closed-poll",
        "open-poll",
        "quiz-minority-correct",
        "quiz-multiple-correct",
        "quiz-key-absent",
        "quiz-open",
        "nothing-renderable",
    ],
)
async def test_structured_messages_reach_the_agent_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: dict[str, Any],
    rendered: str | None,
) -> None:
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, _bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=trigger
    )

    await adapter._handle_inbound_structured_message(make_media_update(**content), None)
    await drain_chat_queue(adapter, 12345)

    assert _run_texts(trigger) == ([rendered] if rendered else [])
    await adapter.stop()


@pytest.mark.parametrize(
    ("update", "reply"),
    [
        (make_update(text=None), (12345, None)),
        # A reply to every unaddressed sticker in a group would be spam.
        (make_update(chat_id=-10001, text=None), None),
        (
            make_update(chat_id=-10001, text=None, message_id=777, reply_to_user_id=999),
            (-10001, 777),
        ),
    ],
    ids=["direct", "unaddressed-group", "addressed-group"],
)
async def test_unsupported_message_types_get_a_polite_reply_when_addressed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    update: SimpleNamespace,
    reply: tuple[int, int | None] | None,
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345, -10001], bot_username="MyBot", bot_id=999
    )

    await adapter._handle_unsupported_message_type(update, None)

    trigger.assert_not_awaited()
    if reply is None:
        bot.send_message.assert_not_awaited()
    else:
        [sent] = bot.send_message.await_args_list
        reply_parameters = sent.kwargs.get("reply_parameters")
        assert (
            sent.kwargs["chat_id"],
            sent.kwargs["text"],
            getattr(reply_parameters, "message_id", None),
        ) == (reply[0], _UNSUPPORTED_REPLY, reply[1])
    await adapter.stop()


# --- Group to supergroup migration ---------------------------------------------------


async def test_a_migration_moves_the_allowance_and_conversation_to_the_new_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_anchor = "ch-tg-assistant--500"
    state = channel_state(tmp_path)
    bridged_before_persisting: list[str | None] = []

    def persist(*_ids: str) -> bool:
        bridged_before_persisting.append(
            state.active_session_id("tg-assistant", "ch-tg-assistant--100500")
        )
        return True

    persister = Mock(side_effect=persist)
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok", session_id=old_anchor))
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-500],
        response_mode="all",
        trigger_run=trigger,
        chat_migration_persister=persister,
    )
    await adapter._handle_inbound_message(make_update(chat_id=-500, text="hello"), None)
    await drain_chat_queue(adapter, -500)

    await adapter._handle_chat_migration(
        make_migration_update(chat_id=-500, migrate_to=-100500), None
    )

    persister.assert_called_once_with("-500", "-100500")
    # The bridge lands first: a crash before the allowlist persists leaves the new
    # chat denied, and allowing it by hand continues the old Session.
    assert bridged_before_persisting == [old_anchor]
    # The new chat id's conversation points at the old conversation's Session,
    # without creating an empty anchor Session for the new chat id.
    assert (
        channel_state(tmp_path).active_session_id("tg-assistant", "ch-tg-assistant--100500")
        == old_anchor
    )
    assert not sessions.exists(_address("ch-tg-assistant--100500"))
    metadata = sessions.get_metadata(_address(old_anchor))
    assert metadata["platform_conv_id"] == "-100500"
    assert metadata["last_reply_target"]["platform_target"] == "-100500"
    notes = [
        message.content
        for message in sessions.get(_address(old_anchor)).load()
        if message.role == "note"
    ]
    assert any("migrated" in (content or "") for content in notes)
    confirmation = bot.send_message.await_args_list[-1].kwargs
    assert confirmation["chat_id"] == -100500
    assert "new chat id" in confirmation["text"]

    trigger.reset_mock()
    await adapter._handle_inbound_message(make_update(chat_id=-100500, text="still here?"), None)
    await adapter._handle_inbound_message(make_update(chat_id=-500, text="old chat"), None)
    await drain_chat_queue(adapter, -100500)
    assert trigger.await_args is not None
    assert trigger.await_args.args[1:3] == ("still here?", old_anchor)
    assert [entry.chat_id for entry in adapter.denied_chats()] == ["-500"]
    await adapter.stop()


@pytest.mark.parametrize(
    "announcements",
    [
        [(-500, {"migrate_to": -100500}), (-100500, {"migrate_from": -500})],
        [(-100500, {"migrate_from": -500}), (-500, {"migrate_to": -100500})],
    ],
    ids=["old-chat-first", "new-chat-first"],
)
async def test_a_migration_announced_in_both_chats_is_applied_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    announcements: list[tuple[int, dict[str, int]]],
) -> None:
    # Without a config persister the swap still applies to the running adapter.
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[-500], response_mode="all", trigger_run=trigger
    )

    for chat_id, migration in announcements:
        await adapter._handle_chat_migration(
            make_migration_update(chat_id=chat_id, **migration), None
        )

    # One confirmation: the second announcement found the old chat id gone.
    assert [sent.kwargs["chat_id"] for sent in bot.send_message.await_args_list] == [-100500]
    # No earlier conversation existed, so no anchor Session is fabricated.
    assert not sessions.exists(_address("ch-tg-assistant--100500"))
    await adapter._handle_inbound_message(make_update(chat_id=-100500, text="new chat"), None)
    await adapter._handle_inbound_message(make_update(chat_id=-500, text="old chat"), None)
    await drain_chat_queue(adapter, -100500)
    assert _run_texts(trigger) == ["new chat"]
    assert [entry.chat_id for entry in adapter.denied_chats()] == ["-500"]
    await adapter.stop()


async def test_a_migration_of_a_chat_outside_the_allowlist_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    persister = Mock()
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        response_mode="all",
        chat_migration_persister=persister,
    )

    await adapter._handle_chat_migration(
        make_migration_update(chat_id=-500, migrate_to=-100500), None
    )
    await adapter._handle_inbound_message(make_update(chat_id=-100500, text="hello"), None)

    persister.assert_not_called()
    bot.send_message.assert_not_awaited()
    trigger.assert_not_awaited()
    assert [entry.chat_id for entry in adapter.denied_chats()] == ["-100500"]
    await adapter.stop()
