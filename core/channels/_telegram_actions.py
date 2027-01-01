"""Telegram Bot API actions and their confirmed delivery results."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, replace
from itertools import batched, groupby
from pathlib import PurePath
from typing import Any, Literal, override

from core.channels.adapter import FileData
from core.channels.config import ChannelConfigError, ChannelError
from core.extensions import InteractionButton

from ._telegram_api import (
    TelegramPhotoRejectedError,
    _buttons_to_markup,
    _load_telegram,
    _telegram_write,
)
from ._telegram_messages import (
    TELEGRAM_MESSAGE_LIMIT,
    _parse_thread_id,
    _utf16_length,
    split_telegram_message,
)

TELEGRAM_CAPTION_LIMIT = 1024
_ALBUM_SIZE = 10
_UPLOAD_LIMIT = 50_000_000
_PHOTO_UPLOAD_LIMIT = 10_000_000

SHARED_TELEGRAM_ACTIONS = ("send", "edit", "delete", "forward", "react", "poll")

type TelegramActionName = Literal[
    "send",
    "edit",
    "delete",
    "forward",
    "react",
    "poll",
    "pin",
    "unpin",
    "create_topic",
    "rename_topic",
    "close_topic",
    "reopen_topic",
]
type TelegramMediaType = Literal["photo", "video", "audio", "voice", "sticker", "document"]


@dataclass(frozen=True, slots=True, kw_only=True)
class TelegramAction:
    """One action with an authorized target and any files already loaded."""

    action: TelegramActionName
    chat_id: int
    topic_id: int | None = None
    message_id: int | None = None
    text: str | None = None
    caption: str | None = None
    files: tuple[FileData, ...] = ()
    media_type: TelegramMediaType | None = None
    buttons: Sequence[Sequence[InteractionButton]] | None = None
    parse_mode: Literal["HTML", "MarkdownV2"] | None = None
    silent: bool = False
    reply_to_message_id: int | None = None
    quote: str | None = None
    from_chat_id: int | None = None
    emoji: str | None = None
    question: str | None = None
    options: tuple[str, ...] = ()
    anonymous: bool = True
    multiple_answers: bool = False
    correct_option_ids: tuple[int, ...] = ()
    poll_explanation: str | None = None
    topic_name: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TelegramReceipt:
    """Confirmed Telegram IDs and the error that stopped a partial delivery."""

    chat_id: int
    message_ids: tuple[int, ...] = ()
    topic_id: int | None = None
    error: ChannelError | None = None
    bot_id: int | None = None
    buttons_unsent: bool = False


def _require_message_id(action: TelegramAction) -> int:
    if action.message_id is None or action.message_id <= 0:
        raise ChannelConfigError("A positive Telegram message ID is required")
    return action.message_id


def _fits_text(value: str, limit: int, parse_mode: str | None) -> bool:
    """Measure visible content only. Telegram still validates the original markup."""
    if _utf16_length(value) <= limit:
        return True
    if parse_mode == "HTML":
        from html.parser import HTMLParser

        class VisibleText(HTMLParser):
            length = 0

            @override
            def handle_data(self, data: str) -> None:
                self.length += _utf16_length(data)

        parser = VisibleText()
        try:
            parser.feed(value)
            parser.close()
        except AssertionError, ValueError:
            raise ChannelConfigError("Invalid Telegram HTML") from None
        return parser.length <= limit
    # Telegram validates MarkdownV2. Never split inside an entity or link target.
    return parse_mode == "MarkdownV2" and any(c in value for c in "*_~`|[>\\")


def _check_text_length(value: str, limit: int, subject: str, parse_mode: str | None = None) -> None:
    if not _fits_text(value, limit, parse_mode):
        raise ChannelConfigError(f"{subject} exceeds Telegram's {limit} UTF-16 unit limit")


def _reply_parameters(action: TelegramAction) -> Any:
    if action.reply_to_message_id is None:
        if action.quote is not None:
            raise ChannelConfigError("A Telegram quote requires a reply message ID")
        return None
    if action.reply_to_message_id <= 0:
        raise ChannelConfigError("A positive Telegram reply message ID is required")
    if action.quote is not None:
        _check_text_length(action.quote, TELEGRAM_CAPTION_LIMIT, "Quote")
    return _load_telegram().ReplyParameters(
        message_id=action.reply_to_message_id,
        allow_sending_without_reply=False,
        quote=action.quote,
    )


def _delivery(action: TelegramAction) -> dict[str, Any]:
    payload: dict[str, Any] = {"chat_id": action.chat_id}
    if action.silent:
        payload["disable_notification"] = True
    topic_id = _parse_thread_id(action.chat_id, action.topic_id)
    if topic_id is not None:
        payload["message_thread_id"] = topic_id
    return payload


def _markup(action: TelegramAction) -> Any:
    return _buttons_to_markup([list(row) for row in action.buttons]) if action.buttons else None


def _media_type(file: FileData) -> TelegramMediaType:
    match file.media_type:
        case "image/jpeg" | "image/png" | "image/webp" if len(file.data) <= _PHOTO_UPLOAD_LIMIT:
            return "photo"
        case "video/mp4":
            return "video"
        case "audio/mpeg" | "audio/mp3" | "audio/mp4" | "audio/x-m4a":
            return "audio"
        case _:
            return "document"


def _album_key(media_type: TelegramMediaType) -> str:
    # Telegram permits photo/video albums, homogeneous document/audio albums, and individual
    # voice messages and stickers. Only adjacent compatible files share an album.
    return "visual" if media_type in ("photo", "video") else media_type


def _file_batches(
    action: TelegramAction,
) -> list[tuple[tuple[FileData, TelegramMediaType], ...]]:
    files = [(file, action.media_type or _media_type(file)) for file in action.files]
    for file, media_type in files:
        if media_type == "sticker" and PurePath(file.filename).suffix.lower() not in (
            ".webp",
            ".tgs",
            ".webm",
        ):
            raise ChannelConfigError("Telegram stickers require a .webp, .tgs, or .webm file")
        limit = _PHOTO_UPLOAD_LIMIT if media_type == "photo" else _UPLOAD_LIMIT
        if not file.data or len(file.data) > limit:
            raise ChannelConfigError(f"Telegram {media_type} uploads must be 1 to {limit} bytes")
    return [
        batch
        for kind, group in groupby(files, key=lambda item: _album_key(item[1]))
        for batch in batched(
            group, 1 if kind in ("voice", "sticker") else _ALBUM_SIZE, strict=False
        )
    ]


type _Request = tuple[Callable[..., Awaitable[Any]], dict[str, Any]]


def _send_requests(bot: Any, action: TelegramAction) -> list[_Request]:
    if action.text is not None and not action.text.strip():
        raise ChannelConfigError("Telegram message text must not be blank")
    if not action.files and action.caption is not None:
        raise ChannelConfigError("A Telegram caption requires a file")
    if not action.files and action.text is None:
        raise ChannelConfigError("Telegram send requires text or files")
    if not action.files and action.media_type is not None:
        raise ChannelConfigError("A Telegram media type requires a file")

    batches = _file_batches(action)
    markup = _markup(action)
    has_album = any(len(batch) > 1 for batch in batches)
    text, caption = action.text, action.caption
    if caption is not None and batches[0][0][1] == "sticker":
        raise ChannelConfigError("A Telegram sticker cannot have a caption")
    if (
        text is not None
        and batches
        and caption is None
        and batches[0][0][1] != "sticker"
        and not (markup is not None and has_album)
        and (action.parse_mode != "MarkdownV2" or _utf16_length(text) <= TELEGRAM_CAPTION_LIMIT)
        and _fits_text(text, TELEGRAM_CAPTION_LIMIT, action.parse_mode)
    ):
        caption, text = text, None
    if markup is not None and has_album and text is None:
        raise ChannelConfigError("Telegram albums need separate message text for their buttons")
    if caption is not None:
        _check_text_length(caption, TELEGRAM_CAPTION_LIMIT, "Caption", action.parse_mode)
    if action.parse_mode is not None and text is None and caption is None:
        raise ChannelConfigError("Telegram parse mode requires text or a caption")

    telegram = _load_telegram()
    delivery = _delivery(action)
    text_requests: list[_Request] = []
    reply = _reply_parameters(action)
    if text is not None:
        if action.parse_mode is not None:
            _check_text_length(text, TELEGRAM_MESSAGE_LIMIT, "Formatted message", action.parse_mode)
            chunks = [text]
        else:
            chunks = split_telegram_message(text)
        for index, chunk in enumerate(chunks):
            payload = {**delivery, "text": chunk, "parse_mode": action.parse_mode}
            if index == len(chunks) - 1 and (has_album or not batches):
                payload["reply_markup"] = markup
            text_requests.append((bot.send_message, payload))

    album_media = {
        "photo": telegram.InputMediaPhoto,
        "video": telegram.InputMediaVideo,
        "audio": telegram.InputMediaAudio,
        "document": telegram.InputMediaDocument,
    }
    requests: list[_Request] = []
    for batch_index, batch in enumerate(batches):
        payload = delivery.copy()
        if len(batch) == 1:
            file, kind = batch[0]
            payload[kind] = telegram.InputFile(file.data, filename=file.filename)
            if caption is not None and batch_index == 0:
                payload.update(caption=caption, parse_mode=action.parse_mode)
            if not has_album and batch_index == len(batches) - 1:
                payload["reply_markup"] = markup
            requests.append((getattr(bot, f"send_{kind}"), payload))
        else:
            payload["media"] = [
                album_media[kind](
                    media=file.data,
                    filename=file.filename,
                    caption=caption if batch_index == 0 and index == 0 else None,
                    parse_mode=action.parse_mode
                    if batch_index == 0 and index == 0 and caption is not None
                    else None,
                )
                for index, (file, kind) in enumerate(batch)
            ]
            requests.append((bot.send_media_group, payload))
    # Albums cannot carry a keyboard. Keep its separate text together
    # below all uploads, with the reply reference on the first visible part.
    if markup is not None and has_album:
        requests.extend(text_requests)
    else:
        requests = text_requests + requests
    if reply is not None:
        requests[0][1]["reply_parameters"] = reply
    return requests


def _document_fallback(bot: Any, payload: dict[str, Any]) -> _Request | None:
    """Change only the refused upload, retaining its caption, reply, topic and keyboard."""
    if "photo" in payload:
        document = payload.copy()
        document["document"] = document.pop("photo")
        return bot.send_document, document
    media = payload.get("media", ())
    if not any(item.type == "photo" for item in media):
        return None
    # Telegram requires a homogeneous document album, even for a photo/video batch.
    telegram = _load_telegram()
    documents = [
        telegram.InputMediaDocument(
            media=item.media, caption=item.caption, parse_mode=item.parse_mode
        )
        for item in media
    ]
    return bot.send_media_group, {**payload, "media": documents}


def _edit_request(bot: Any, action: TelegramAction, payload: dict[str, Any]) -> _Request:
    if action.text is not None and action.caption is not None:
        raise ChannelConfigError("Edit either Telegram message text or its caption")
    payload["message_id"] = _require_message_id(action)
    if action.text is not None:
        if not action.text.strip():
            raise ChannelConfigError("Telegram message text must not be blank")
        _check_text_length(action.text, TELEGRAM_MESSAGE_LIMIT, "Message", action.parse_mode)
        payload.update(text=action.text, parse_mode=action.parse_mode)
        method = bot.edit_message_text
    elif action.caption is not None:
        _check_text_length(action.caption, TELEGRAM_CAPTION_LIMIT, "Caption", action.parse_mode)
        payload.update(caption=action.caption, parse_mode=action.parse_mode)
        method = bot.edit_message_caption
    else:
        if action.buttons is None or action.parse_mode is not None:
            raise ChannelConfigError("Telegram edit requires text, a caption, or buttons")
        method = bot.edit_message_reply_markup
    if action.buttons is not None:
        payload["reply_markup"] = _markup(action)
    return method, payload


def _poll_request(bot: Any, action: TelegramAction) -> _Request:
    question, options, correct = action.question, action.options, action.correct_option_ids
    if not question or not question.strip() or not 2 <= len(options) <= 12:
        raise ChannelConfigError("A Telegram poll needs a question and 2 to 12 options")
    _check_text_length(question, 300, "Poll question")
    for option in options:
        if not option.strip():
            raise ChannelConfigError("Telegram poll options must not be blank")
        _check_text_length(option, 100, "Poll option")
    if any(index < 0 or index >= len(options) for index in correct) or len(set(correct)) != len(
        correct
    ):
        raise ChannelConfigError("Quiz answers must use unique zero-based poll option indices")
    if len(correct) > 1 and not action.multiple_answers:
        raise ChannelConfigError("A quiz with multiple correct options must allow multiple answers")
    payload = _delivery(action)
    payload.update(
        question=question,
        options=options,
        is_anonymous=action.anonymous,
        allows_multiple_answers=action.multiple_answers,
        type="quiz" if correct else "regular",
    )
    if correct:
        payload["correct_option_ids"] = sorted(correct)
    if action.parse_mode is not None and action.poll_explanation is None:
        raise ChannelConfigError("Telegram poll parse mode requires a quiz explanation")
    if action.poll_explanation is not None:
        if not correct:
            raise ChannelConfigError(
                "For a regular poll, omit poll_explanation. For a quiz, supply correct_option_ids"
            )
        if action.poll_explanation.count("\n") > 2:
            raise ChannelConfigError("A quiz explanation must have at most two line breaks")
        _check_text_length(action.poll_explanation, 200, "Quiz explanation", action.parse_mode)
        payload.update(
            explanation=action.poll_explanation, explanation_parse_mode=action.parse_mode
        )
    if parameters := _reply_parameters(action):
        payload["reply_parameters"] = parameters
    if action.buttons:
        payload["reply_markup"] = _markup(action)
    return bot.send_poll, payload


def _topic_request(bot: Any, action: TelegramAction, payload: dict[str, Any]) -> _Request:
    if action.action in ("create_topic", "rename_topic"):
        if action.topic_name is None or not action.topic_name.strip():
            raise ChannelConfigError("A Telegram topic name is required")
        _check_text_length(action.topic_name, 128, "Topic name")
        payload["name"] = action.topic_name
    if action.action == "create_topic":
        return bot.create_forum_topic, payload
    if action.topic_id is None:
        raise ChannelConfigError("A Telegram topic ID is required")
    general = _parse_thread_id(action.chat_id, action.topic_id) is None
    if not general:
        payload["message_thread_id"] = action.topic_id
    if action.action == "rename_topic":
        return (bot.edit_general_forum_topic if general else bot.edit_forum_topic), payload
    if action.action == "close_topic":
        return (bot.close_general_forum_topic if general else bot.close_forum_topic), payload
    return (bot.reopen_general_forum_topic if general else bot.reopen_forum_topic), payload


def _single_request(bot: Any, action: TelegramAction) -> _Request:
    payload: dict[str, Any] = {"chat_id": action.chat_id}
    match action.action:
        case "edit":
            return _edit_request(bot, action, payload)
        case "delete":
            return bot.delete_message, {**payload, "message_id": _require_message_id(action)}
        case "forward":
            return bot.forward_message, {
                **_delivery(action),
                "from_chat_id": action.from_chat_id
                if action.from_chat_id is not None
                else action.chat_id,
                "message_id": _require_message_id(action),
            }
        case "react":
            reactions = []
            if action.emoji:
                telegram = _load_telegram()
                emoji = action.emoji
                reactions = [
                    telegram.ReactionTypeCustomEmoji(emoji)
                    if emoji.isascii() and emoji.isdigit()
                    else telegram.ReactionTypeEmoji(emoji)
                ]
            return bot.set_message_reaction, {
                **payload,
                "message_id": _require_message_id(action),
                "reaction": reactions,
            }
        case "poll":
            return _poll_request(bot, action)
        case "pin":
            return bot.pin_chat_message, {
                **payload,
                "message_id": _require_message_id(action),
                "disable_notification": action.silent,
            }
        case "unpin":
            return bot.unpin_chat_message, {**payload, "message_id": _require_message_id(action)}
        case "create_topic" | "rename_topic" | "close_topic" | "reopen_topic":
            return _topic_request(bot, action, payload)
        case _:
            raise ChannelConfigError("Unsupported Telegram action")


def _matches_chat(message: Any, chat_id: int) -> bool:
    """Compare the destination, never the sender or a forwarded message's origin."""
    for reported in (
        getattr(message, "chat_id", None),
        getattr(getattr(message, "chat", None), "id", None),
    ):
        if reported is not None and (type(reported) is not int or reported != chat_id):
            return False
    return True


def _confirmed_message_receipt(
    action: TelegramAction, result: Any, expected: int, confirmed: Collection[int]
) -> TelegramReceipt:
    messages = (result,) if expected == 1 else result
    if not isinstance(messages, (tuple, list)):
        messages = ()
    ids: list[int] = []
    chat_id = action.chat_id
    topic_id = _parse_thread_id(chat_id, action.topic_id)
    topic_known = action.topic_id is not None
    for message in messages:
        message_id = getattr(message, "message_id", None)
        if type(message_id) is not int or message_id <= 0:
            continue
        if message_id in confirmed or message_id in ids or not _matches_chat(message, chat_id):
            continue
        # Ordinary replies can also carry a message_thread_id. Only a forum
        # topic identifies a route, and General has no thread on the wire.
        is_topic = getattr(message, "is_topic_message", None)
        thread_id = getattr(message, "message_thread_id", None)
        if is_topic is True and thread_id is not None:
            if type(thread_id) is not int or thread_id <= 0:
                continue
            reported = _parse_thread_id(chat_id, thread_id)
            if topic_known and reported != topic_id:
                continue
            topic_id = reported
            topic_known = True
        elif is_topic is False:
            if topic_id is not None:
                continue
            topic_known = True
        ids.append(message_id)
    error = None
    if len(ids) != expected or len(messages) != expected:
        error = ChannelError("Telegram did not confirm all message IDs", possibly_delivered=True)
    return TelegramReceipt(chat_id=chat_id, message_ids=tuple(ids), topic_id=topic_id, error=error)


def _confirmed_receipt(
    action: TelegramAction, result: Any, payload: dict[str, Any], confirmed: Collection[int]
) -> TelegramReceipt:
    if action.action in ("send", "forward", "poll"):
        expected = len(payload["media"]) if "media" in payload else 1
        return _confirmed_message_receipt(action, result, expected, confirmed)
    if action.action == "create_topic":
        topic_id = getattr(result, "message_thread_id", None)
        if type(topic_id) is not int or topic_id <= 0:
            raise ChannelError("Telegram did not confirm the topic ID", possibly_delivered=True)
        return TelegramReceipt(chat_id=action.chat_id, topic_id=topic_id)
    if result is not True:
        # An edit can also return the edited Message. A malformed receipt
        # leaves the effect unknown, unlike an explicit negative answer.
        edited_id = getattr(result, "message_id", None)
        if (
            action.action != "edit"
            or type(edited_id) is not int
            or edited_id != action.message_id
            or not _matches_chat(result, action.chat_id)
        ):
            raise ChannelError(
                "Telegram did not confirm the requested change",
                possibly_delivered=result is not False,
            )
    return TelegramReceipt(chat_id=action.chat_id, topic_id=action.topic_id)


async def perform_telegram_action(
    bot: Any,
    channel_id: str,
    action: TelegramAction,
    *,
    on_confirmed: Callable[[TelegramReceipt], Awaitable[None]] | None = None,
) -> TelegramReceipt:
    """Perform validated actions and settle each confirmed response before continuing."""
    if action.chat_id == 0 or (action.topic_id is not None and action.topic_id <= 0):
        raise ChannelConfigError("A valid Telegram chat and positive topic ID are required")
    requests = (
        _send_requests(bot, action) if action.action == "send" else [_single_request(bot, action)]
    )
    confirmed: dict[int, None] = {}
    actual_topic_id = action.topic_id
    failure: ChannelError | None = None
    buttons_unsent = bool(action.buttons)

    async def send_part(method: Callable[..., Awaitable[Any]], payload: dict[str, Any]) -> Any:
        try:
            return await _telegram_write(channel_id, method, **payload)
        except TelegramPhotoRejectedError:
            if action.action != "send" or action.media_type is not None:
                raise
            fallback = _document_fallback(bot, payload)
            if fallback is None:
                raise
        method, payload = fallback
        return await _telegram_write(channel_id, method, **payload)

    try:
        for method, payload in requests:
            try:
                result = await send_part(method, payload)
            except ChannelError as error:
                if payload.get("reply_markup") is not None and error.possibly_delivered:
                    buttons_unsent = False
                raise
            if payload.get("reply_markup") is not None:
                buttons_unsent = False
            part = _confirmed_receipt(action, result, payload, confirmed)
            if part.error is not None and not part.message_ids:
                raise part.error
            confirmed.update(dict.fromkeys(part.message_ids))
            actual_topic_id = part.topic_id
            if on_confirmed is not None:
                try:
                    await on_confirmed(replace(part, error=None) if part.error else part)
                except Exception:
                    failure = ChannelError(
                        "Telegram confirmed delivery but vBot could not save the reply route",
                        possibly_delivered=True,
                    )
                    break
            if part.error is not None:
                raise part.error
    except ChannelError as error:
        if not confirmed and not (error.possibly_delivered and buttons_unsent):
            raise
        error.possibly_delivered = True
        failure = error
    return TelegramReceipt(
        chat_id=action.chat_id,
        message_ids=tuple(confirmed),
        topic_id=actual_topic_id,
        error=failure,
        buttons_unsent=buttons_unsent,
    )
