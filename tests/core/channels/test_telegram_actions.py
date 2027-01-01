"""Contracts of explicitly addressed Telegram Bot API operations."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import telegram
from telegram.error import BadRequest, TimedOut

from core.channels._telegram_actions import (
    TelegramAction,
    TelegramActionName,
    TelegramMediaType,
    TelegramReceipt,
)
from core.channels._telegram_transport import TelegramTransport
from core.channels.adapter import FileData
from core.channels.config import ChannelConfigError, ChannelError
from core.extensions import InteractionButton

from .telegram_test_support import TelegramBotStub

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "failure",
    [None, "timeout", "duplicate_album", "duplicate_keyboard", "wrong_chat", "wrong_topic"],
)
async def test_album_commits_uploads_before_sending_its_keyboard(failure: str | None) -> None:
    bot = TelegramBotStub()
    bot.send_message.return_value = SimpleNamespace(
        message_id=211 if failure == "duplicate_keyboard" else 214,
        is_topic_message=True,
        message_thread_id=42,
    )
    bot.send_media_group.return_value = (
        SimpleNamespace(message_id=212, chat_id=-123, is_topic_message=True, message_thread_id=42),
        SimpleNamespace(
            message_id=212 if failure == "duplicate_album" else 211,
            chat=telegram.Chat(id=-777 if failure == "wrong_chat" else -123, type="supergroup"),
            is_topic_message=True,
            message_thread_id=99 if failure == "wrong_topic" else 42,
        ),
    )
    if failure == "timeout":
        bot.send_document.side_effect = TimedOut()
    else:
        bot.send_document.return_value = SimpleNamespace(
            message_id=213, is_topic_message=True, message_thread_id=42
        )
    transport = TelegramTransport("telegram", lambda: bot, None)
    on_confirmed = AsyncMock()

    receipt = await transport.perform(
        TelegramAction(
            action="send",
            chat_id=-123,
            topic_id=42,
            text="<b>Agenda</b>",
            caption="<i>Summary</i>",
            parse_mode="HTML",
            buttons=((InteractionButton("Read it", "review:item"),),),
            files=(
                FileData("image.png", "image/png", b"image"),
                FileData("video.mp4", "video/mp4", b"video"),
                FileData("details.pdf", "application/pdf", b"document"),
            ),
            reply_to_message_id=7,
            quote="Line to quote",
            silent=True,
        ),
        on_confirmed=on_confirmed,
    )

    assert (receipt.chat_id, receipt.topic_id) == (-123, 42)
    album_failed = failure in ("duplicate_album", "wrong_chat", "wrong_topic")
    parts: list[tuple[int, ...]] = [(212,)] if album_failed else [(212, 211)]
    if failure in (None, "duplicate_keyboard"):
        parts.append((213,))
    if failure is None:
        parts.append((214,))
    assert receipt.message_ids == tuple(item for part in parts for item in part)
    assert [call.args[0] for call in on_confirmed.await_args_list] == [
        TelegramReceipt(chat_id=-123, topic_id=42, message_ids=ids) for ids in parts
    ]
    bot.send_media_group.assert_awaited_once()
    assert bot.send_document.await_count == int(not album_failed)
    if failure:
        assert receipt.error is not None and receipt.error.possibly_delivered
        assert receipt.buttons_unsent == (failure != "duplicate_keyboard")
        assert not receipt.error.retryable
        assert bot.send_message.await_count == int(failure == "duplicate_keyboard")
        return
    assert receipt.error is None
    assert not receipt.buttons_unsent
    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.kwargs
    album = bot.send_media_group.await_args.kwargs
    document = bot.send_document.await_args.kwargs
    assert all(part["disable_notification"] for part in (text, album, document))
    assert [part["message_thread_id"] for part in (text, album, document)] == [42, 42, 42]
    assert text["parse_mode"] == "HTML"
    assert text["reply_markup"].inline_keyboard[0][0].callback_data == "review:item"
    assert album["reply_parameters"].message_id == 7
    assert album["reply_parameters"].quote == "Line to quote"
    assert album["reply_parameters"].allow_sending_without_reply is False
    assert "reply_parameters" not in text and "reply_parameters" not in document
    photo, video = album["media"]
    assert isinstance(photo, telegram.InputMediaPhoto) and photo.caption == "<i>Summary</i>"
    assert photo.parse_mode == "HTML"
    assert isinstance(photo.media, telegram.InputFile) and photo.media.attach_uri is not None
    assert isinstance(video, telegram.InputMediaVideo) and video.caption is None


@pytest.mark.parametrize(
    ("operation", "field", "method", "limit"),
    [
        ("send", "text", "send_message", 4096),
        ("send", "caption", "send_document", 1024),
        ("edit", "text", "edit_message_text", 4096),
        ("edit", "caption", "edit_message_caption", 1024),
        ("poll", "explanation", "send_poll", 200),
    ],
)
async def test_html_limits_apply_to_parsed_text(
    operation: TelegramActionName, field: str, method: str, limit: int
) -> None:
    bot = TelegramBotStub()
    call = getattr(bot, method)
    call.return_value = SimpleNamespace(message_id=10)
    transport = TelegramTransport("telegram", lambda: bot, None)
    files = (
        (FileData("x", "application/pdf", b"x"),)
        if operation == "send" and field == "caption"
        else ()
    )

    async def perform(value: str) -> None:
        await transport.perform(
            TelegramAction(
                action=operation,
                chat_id=1,
                message_id=10,
                parse_mode="HTML",
                files=files,
                text=value if field == "text" else None,
                caption=value if field == "caption" else None,
                question="Choose" if operation == "poll" else None,
                options=("Yes", "No") if operation == "poll" else (),
                correct_option_ids=(0,) if operation == "poll" else (),
                poll_explanation=value if field == "explanation" else None,
            )
        )

    value = "<b>" + "a" * (limit - 1) + "&amp;</b>"
    await perform(value)
    with pytest.raises(ChannelConfigError):
        await perform(value + "!")
    call.assert_awaited_once()
    assert call.await_args is not None and call.await_args.kwargs[field] == value
    call.side_effect = BadRequest("can't parse entities")
    with pytest.raises(ChannelError):
        await perform("<unknown>" + value)
    assert call.await_args.kwargs[field] == "<unknown>" + value


async def test_explicit_reply_refusal_does_not_resend_without_the_reply() -> None:
    bot = TelegramBotStub()
    bot.send_message.side_effect = BadRequest("Message to be replied not found")
    transport = TelegramTransport("telegram", lambda: bot, None)

    with pytest.raises(ChannelError) as raised:
        await transport.perform(
            TelegramAction(action="send", chat_id=-123, text="Reply", reply_to_message_id=7)
        )

    bot.send_message.assert_awaited_once()
    assert (
        bot.send_message.await_args.kwargs["reply_parameters"].allow_sending_without_reply is False
    )
    assert not raised.value.possibly_delivered


@pytest.mark.parametrize(
    ("filename", "mime", "media_type", "method_name", "field"),
    [
        ("music.mp3", "audio/mpeg", None, "send_audio", "audio"),
        ("note.ogg", "audio/ogg", "voice", "send_voice", "voice"),
        ("sticker.webp", "image/webp", "sticker", "send_sticker", "sticker"),
        ("film.mkv", "video/x-matroska", None, "send_document", "document"),
    ],
)
async def test_single_upload_uses_the_requested_media_delivery(
    filename: str, mime: str, media_type: TelegramMediaType | None, method_name: str, field: str
) -> None:
    bot = TelegramBotStub()
    method = getattr(bot, method_name)
    method.return_value = SimpleNamespace(message_id=55, is_topic_message=True, message_thread_id=1)
    transport = TelegramTransport("telegram", lambda: bot, None)

    receipt = await transport.perform(
        TelegramAction(
            action="send",
            chat_id=-123,
            topic_id=1,
            files=(FileData(filename, mime, b"file"),),
            media_type=media_type,
        )
    )

    method.assert_awaited_once()
    payload = method.await_args.kwargs
    assert payload[field].filename == filename
    assert "message_thread_id" not in payload
    assert (receipt.message_ids, receipt.topic_id) == ((55,), None)


@pytest.mark.parametrize(
    ("options", "correct"),
    [((), (2, 0)), (("Yes", "No"), ()), (("Yes", "No", "Sometimes"), (2, 0))],
)
async def test_poll_validates_before_dispatch_and_uses_quiz_answer_indices(
    options: tuple[str, ...],
    correct: tuple[int, ...],
) -> None:
    bot = TelegramBotStub()
    bot.send_poll.return_value = SimpleNamespace(message_id=71)
    transport = TelegramTransport("telegram", lambda: bot, None)
    action = TelegramAction(
        action="poll",
        chat_id=-123,
        question="Pick two",
        options=options,
        correct_option_ids=correct,
        multiple_answers=True,
        poll_explanation="Pick the first and last.",
    )
    if not options or not correct:
        with pytest.raises(ChannelConfigError):
            await transport.perform(action)
        bot.send_poll.assert_not_awaited()
        return

    assert (await transport.perform(action)).message_ids == (71,)
    bot.send_poll.assert_awaited_once_with(
        chat_id=-123,
        question="Pick two",
        options=options,
        type="quiz",
        is_anonymous=True,
        allows_multiple_answers=True,
        correct_option_ids=[0, 2],
        explanation="Pick the first and last.",
        explanation_parse_mode=None,
    )


@pytest.mark.parametrize(
    ("action", "method_name", "topic_id", "wire_parameters"),
    [
        ("rename_topic", "edit_forum_topic", 42, {"message_thread_id": 42, "name": "Work"}),
        ("close_topic", "close_general_forum_topic", 1, {}),
        ("reopen_topic", "reopen_forum_topic", 42, {"message_thread_id": 42}),
    ],
)
async def test_topic_mutations_target_only_the_requested_topic(
    action: TelegramActionName, method_name: str, topic_id: int, wire_parameters: dict[str, object]
) -> None:
    bot = TelegramBotStub()
    method = getattr(bot, method_name)
    method.return_value = True
    transport = TelegramTransport("telegram", lambda: bot, None)
    receipt = await transport.perform(
        TelegramAction(
            action=action,
            chat_id=-123,
            topic_id=topic_id,
            topic_name="Work" if action == "rename_topic" else None,
        )
    )
    method.assert_awaited_once_with(chat_id=-123, **wire_parameters)
    assert receipt.topic_id == topic_id


@pytest.mark.parametrize("result", [False, None, 1, "ok"])
async def test_only_true_confirms_a_boolean_change(result: object) -> None:
    bot = TelegramBotStub()
    bot.pin_chat_message.return_value = result
    transport = TelegramTransport("telegram", lambda: bot, None)
    on_confirmed = AsyncMock()
    with pytest.raises(ChannelError) as raised:
        await transport.perform(
            TelegramAction(action="pin", chat_id=-123, message_id=49),
            on_confirmed=on_confirmed,
        )
    assert raised.value.possibly_delivered is (result is not False)
    assert not raised.value.retryable
    bot.pin_chat_message.assert_awaited_once()
    on_confirmed.assert_not_awaited()


async def test_edit_confirmation_names_the_message_in_the_requested_chat() -> None:
    bot = TelegramBotStub()
    bot.edit_message_text.return_value = SimpleNamespace(message_id=49, chat_id=-777)
    transport = TelegramTransport("telegram", lambda: bot, None)
    on_confirmed = AsyncMock()
    with pytest.raises(ChannelError) as raised:
        await transport.perform(
            TelegramAction(action="edit", chat_id=-123, message_id=49, text="Revised"),
            on_confirmed=on_confirmed,
        )
    assert raised.value.possibly_delivered and not raised.value.retryable
    bot.edit_message_text.assert_awaited_once()
    on_confirmed.assert_not_awaited()


async def test_create_topic_reports_telegram_assigned_topic_id() -> None:
    bot = TelegramBotStub()
    bot.create_forum_topic.return_value = telegram.ForumTopic(91, "Work", 0)
    transport = TelegramTransport("telegram", lambda: bot, None)

    receipt = await transport.perform(
        TelegramAction(action="create_topic", chat_id=-123, topic_name="Work")
    )

    bot.create_forum_topic.assert_awaited_once_with(chat_id=-123, name="Work")
    assert receipt.topic_id == 91


async def test_failed_confirmation_callback_stops_delivery_and_keeps_wire_ids() -> None:
    bot = TelegramBotStub()
    transport = TelegramTransport("telegram", lambda: bot, None)
    seen_parts: list[TelegramReceipt] = []

    async def send_message(**_kwargs: Any) -> SimpleNamespace:
        # A response must be handed off before Telegram gets the next request.
        assert bot.send_message.await_count == len(seen_parts) + 1
        return SimpleNamespace(
            message_id=50 + len(seen_parts),
            is_topic_message=False,
            message_thread_id=889,  # An ordinary reply-thread ID is not a forum topic.
        )

    async def on_confirmed(part: TelegramReceipt) -> None:
        seen_parts.append(part)
        if len(seen_parts) == 2:
            raise OSError("state store unavailable")

    bot.send_message.side_effect = send_message
    receipt = await transport.perform(
        TelegramAction(action="send", chat_id=-123, topic_id=1, text="a" * 9000),
        on_confirmed=on_confirmed,
    )

    assert seen_parts == [
        TelegramReceipt(chat_id=-123, message_ids=(50,)),
        TelegramReceipt(chat_id=-123, message_ids=(51,)),
    ]
    assert bot.send_message.await_count == 2
    assert receipt.message_ids == (50, 51)
    assert receipt.topic_id is None
    assert receipt.error is not None and receipt.error.possibly_delivered
    assert (
        receipt.error.user_message
        == "Telegram confirmed delivery but vBot could not save the reply route"
    )
