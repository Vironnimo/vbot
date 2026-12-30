"""Telegram outbound delivery, media conversion and typing activity."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from itertools import batched
from typing import Any, Protocol

from core.attachments import AttachmentRecord, AttachmentStore
from core.channels._group_attachments import GroupAttachmentKeyError, store_inbound_attachment
from core.channels.adapter import (
    DeliveryProgress,
    FileData,
    QuotedMessageFacts,
    RouteFacts,
    content_blocks_for_attachment,
    parse_bound_run_callback_data,
    retry_send_part,
)
from core.channels.config import ChannelConfigError, ChannelError
from core.chat.content_blocks import ContentBlock, TextBlock
from core.extensions import (
    InteractionButton,
)
from core.utils.logging import get_logger
from core.utils.retry import retry_async

from ._telegram_actions import (
    TELEGRAM_CAPTION_LIMIT,
    TelegramAction,
    TelegramReceipt,
    perform_telegram_action,
)
from ._telegram_api import (
    TelegramPhotoRejectedError,
    _buttons_to_markup,
    _load_telegram,
    _load_telegram_error,
    _markup_to_buttons,
    _telegram_error_boundary,
    _telegram_write,
)
from ._telegram_messages import (
    TELEGRAM_MESSAGE_LIMIT,
    _extract_caption,
    _is_image_media_type,
    _media_details,
    _message_content,
    _metadata_values,
    _normalize_optional_message,
    _parse_platform_target,
    _parse_thread_id,
    _telegram_attachment,
    _telegram_message_author,
    _telegram_message_id,
    _utf16_length,
    split_telegram_message,
)
from ._telegram_setup_api import is_setup_start

_LOGGER = get_logger("channels.telegram")
_TYPING_ACTION = "typing"
_TYPING_REFRESH_SECONDS = 4.0
_INBOUND_MEDIA_RETRY_INITIAL_SECONDS = 1.0
# getFile answers only once Telegram's Bot API server holds the file, fetched from
# the sender's data center first; for a fresh voice or video message that can take
# longer than PTB's 5 s default read timeout, and every retry would hit it again.
_INBOUND_FILE_READ_TIMEOUT_SECONDS = 30.0


class _RecordReplyOrigin(Protocol):
    async def __call__(self, message: Any, *, origin: RouteFacts, bot_id: int) -> None: ...


class TelegramTransport:
    """Own Telegram delivery and attachment conversion using the active bot client."""

    platform_display_name = "Telegram"

    def __init__(
        self,
        channel_id: str,
        bot: Callable[[], Any],
        attachment_store: AttachmentStore | None,
        *,
        is_sensitive_input_text: Callable[[str], bool] | None = None,
        adopt_migration: Callable[[int, int], Awaitable[bool]] | None = None,
        retarget_keyboard: Callable[[str, str, str | None, set[str]], Awaitable[None]]
        | None = None,
    ) -> None:
        self._channel_id = channel_id
        self._require_bot = bot
        self._attachment_store = attachment_store
        self._is_sensitive_input_text = is_sensitive_input_text
        self.bot_id: int | None = None
        self.record_reply_origin: _RecordReplyOrigin | None = None
        self._adopt_migration = adopt_migration
        self._retarget_keyboard = retarget_keyboard
        self._migrated_chats: dict[int, int] = {}

    def current_chat_id(self, chat_id: int) -> int:
        return self._migrated_chats.get(chat_id, chat_id)

    def remember_migration(self, old: int, new: int) -> None:
        self._migrated_chats[old] = new

    async def _send_request[T](self, method: Callable[..., Awaitable[T]], **payload: Any) -> T:
        """Switch only the single request that Telegram explicitly refused."""
        old = payload["chat_id"]
        current = self.current_chat_id(old)

        async def send_to(target: int) -> T:
            payload["chat_id"] = target
            if target != old:
                payload.pop("reply_parameters", None)
                markup = payload.get("reply_markup")
                if markup is not None and self._retarget_keyboard is not None:
                    bindings = {
                        parsed[0]
                        for row in _markup_to_buttons(markup.inline_keyboard)
                        for button in row
                        if (parsed := parse_bound_run_callback_data(button.data)) is not None
                    }
                    if bindings:
                        thread = payload.get("message_thread_id")
                        await self._retarget_keyboard(
                            str(old), str(target), None if thread is None else str(thread), bindings
                        )
            return await method(**payload)

        errors = _load_telegram_error()
        with _telegram_error_boundary(self._channel_id, write=True):
            try:
                return await send_to(current)
            except errors.ChatMigrated as error:
                new = error.new_chat_id
                if (
                    self._adopt_migration is None
                    or current != old
                    or current >= 0
                    or type(new) is not int
                    or new >= 0
                    or new == current
                ):
                    raise
            # The retry and any exception it raises must not chain the original
            # ChatMigrated: its text contains an external chat ID.
            if not await self._adopt_migration(current, new):
                raise ChannelError("Telegram group migration could not be verified")
            return await send_to(new)

    async def perform(
        self,
        action: TelegramAction,
        *,
        on_confirmed: Callable[[TelegramReceipt], Awaitable[None]] | None = None,
    ) -> TelegramReceipt:
        """Execute an explicit action for the exact authorized Telegram target."""
        return await perform_telegram_action(
            self._require_bot(), self._channel_id, action, on_confirmed=on_confirmed
        )

    async def send(
        self,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        """Send one outbound message and/or file payloads to Telegram.

        ``buttons`` attaches an inline keyboard to the message (the final text
        chunk). A keyboard cannot ride on a media group, so combining ``buttons``
        with ``files`` is rejected rather than silently dropping the keyboard.
        """
        bot = self._require_bot()
        chat_id = _parse_platform_target(platform_target)
        message_thread_id = _parse_thread_id(chat_id, thread_id)
        normalized_message = _normalize_optional_message(message)
        normalized_files = list(files or [])
        reply_markup = _buttons_to_markup(buttons) if buttons else None

        if normalized_files:
            if reply_markup is not None:
                raise ChannelConfigError(
                    "interactive buttons cannot be combined with file attachments"
                )
            with _telegram_error_boundary(self._channel_id, write=True):
                await self._send_with_files(
                    bot,
                    chat_id,
                    normalized_message,
                    normalized_files,
                    message_thread_id=message_thread_id,
                )
            return

        if normalized_message is None:
            raise ChannelConfigError("at least one of message or files must be provided")

        with _telegram_error_boundary(self._channel_id):
            await self._send_text_chunks(
                bot,
                chat_id,
                normalized_message,
                message_thread_id=message_thread_id,
                reply_markup=reply_markup,
            )

    async def _send_text_chunks(
        self,
        bot: Any,
        chat_id: int,
        message: str,
        *,
        message_thread_id: int | None = None,
        reply_markup: Any = None,
        reply_parameters: Any = None,
        record_message: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        # A keyboard belongs on the final visible message, so it rides only on the
        # last chunk of a split reply.
        chunks = split_telegram_message(message, TELEGRAM_MESSAGE_LIMIT)
        last_index = len(chunks) - 1
        with DeliveryProgress() as progress:
            for index, chunk in enumerate(chunks):
                message = await self._send_chunk(
                    bot,
                    chat_id,
                    chunk,
                    message_thread_id=message_thread_id,
                    reply_markup=reply_markup if index == last_index else None,
                    reply_parameters=reply_parameters if index == 0 else None,
                )
                progress.delivered()
                if record_message is not None:
                    await record_message(message)

    async def _send_chunk(
        self,
        bot: Any,
        chat_id: int,
        chunk: str,
        *,
        message_thread_id: int | None,
        reply_markup: Any,
        reply_parameters: Any,
    ) -> Any:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_parameters is not None:
            payload["reply_parameters"] = reply_parameters

        return await retry_send_part(self._send_request, bot.send_message, **payload)

    async def _send_with_files(
        self,
        bot: Any,
        chat_id: int,
        message: str | None,
        files: list[FileData],
        *,
        message_thread_id: int | None = None,
    ) -> None:
        # Telegram caps file captions at TELEGRAM_CAPTION_LIMIT UTF-16 units, far below the
        # 4096 text limit. A caption that fits rides along on the first file; a longer message
        # is delivered as standalone text first (so nothing is dropped) and the files go out
        # uncaptioned.
        if message is not None and _utf16_length(message) > TELEGRAM_CAPTION_LIMIT:
            with DeliveryProgress() as progress:
                await self._send_text_chunks(
                    bot, chat_id, message, message_thread_id=message_thread_id
                )
                progress.delivered()
                await self._send_files(
                    bot, chat_id, files, caption=None, message_thread_id=message_thread_id
                )
            return
        await self._send_files(
            bot, chat_id, files, caption=message, message_thread_id=message_thread_id
        )

    async def _send_files(
        self,
        bot: Any,
        chat_id: int,
        files: list[FileData],
        *,
        caption: str | None,
        message_thread_id: int | None = None,
    ) -> None:
        image_files: list[FileData] = []
        doc_files: list[FileData] = []
        for file_data in files:
            if _is_image_media_type(file_data.media_type):
                image_files.append(file_data)
            else:
                doc_files.append(file_data)

        caption_pending = caption
        with DeliveryProgress() as progress:
            for partition, is_image in ((image_files, True), (doc_files, False)):
                for batch in batched(partition, 10, strict=False):
                    await self._send_homogeneous_batch(
                        bot,
                        chat_id,
                        batch,
                        caption=caption_pending,
                        is_image=is_image,
                        message_thread_id=message_thread_id,
                    )
                    progress.delivered()
                    caption_pending = None

    async def _send_homogeneous_batch(
        self,
        bot: Any,
        chat_id: int,
        files: Sequence[FileData],
        *,
        caption: str | None,
        is_image: bool,
        message_thread_id: int | None = None,
    ) -> None:
        telegram = _load_telegram()

        async def send(as_photos: bool) -> None:
            payload: dict[str, Any] = {"chat_id": chat_id}
            if message_thread_id is not None:
                payload["message_thread_id"] = message_thread_id
            if len(files) == 1:
                file = files[0]
                method = bot.send_photo if as_photos else bot.send_document
                payload["photo" if as_photos else "document"] = telegram.InputFile(
                    file.data, filename=file.filename
                )
                if caption is not None:
                    payload["caption"] = caption
            else:
                method = bot.send_media_group
                media_type = telegram.InputMediaPhoto if as_photos else telegram.InputMediaDocument
                payload["media"] = [
                    media_type(
                        media=file.data,
                        filename=file.filename,
                        caption=caption if index == 0 else None,
                    )
                    for index, file in enumerate(files)
                ]
            await retry_send_part(self._send_request, method, **payload)

        try:
            await send(is_image)
        except TelegramPhotoRejectedError:
            if not is_image:
                raise
        else:
            return
        await send(False)

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
        record_message: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        """Deliver one outbound text reply (engine transport callback)."""
        reply_parameters = self._build_reply_parameters(reply_to_message_id)
        if reply_parameters is None and record_message is None:
            await self.send(text, platform_target, thread_id=thread_id, buttons=buttons)
            return

        bot = self._require_bot()
        chat_id = _parse_platform_target(platform_target)
        message_thread_id = _parse_thread_id(chat_id, thread_id)
        normalized_message = _normalize_optional_message(text)
        if normalized_message is None:
            raise ChannelConfigError("at least one of message or files must be provided")

        with _telegram_error_boundary(self._channel_id):
            await self._send_text_chunks(
                bot,
                chat_id,
                normalized_message,
                message_thread_id=message_thread_id,
                reply_parameters=reply_parameters,
                record_message=record_message,
                reply_markup=_buttons_to_markup(buttons) if buttons else None,
            )

    def _build_reply_parameters(self, reply_to_message_id: str | None) -> Any | None:
        if reply_to_message_id is None:
            return None
        try:
            message_id = int(reply_to_message_id)
        except TypeError, ValueError:
            _LOGGER.debug(
                "Ignoring non-integer reply target message id (channel=%s)",
                self._channel_id,
            )
            return None
        telegram = _load_telegram()
        # allow_sending_without_reply keeps the reply deliverable when the original
        # message was deleted in the meantime.
        return telegram.ReplyParameters(message_id=message_id, allow_sending_without_reply=True)

    def caption_text(self, raw_message: Any) -> str | None:
        """Expose the Telegram caption for engine-side gating checks."""
        return _extract_caption(raw_message)

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        """Bots may delete incoming messages in private chats, and in groups as admins."""
        bot = self._require_bot()
        return bool(
            await _telegram_write(
                self._channel_id,
                bot.delete_message,
                chat_id=_parse_platform_target(platform_target),
                message_id=int(message_id),
            )
        )

    def activity_indicator(
        self,
        platform_target: str,
        thread_id: str | None = None,
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Telegram typing indicator as the engine's activity-indicator callback."""
        return self._typing_indicator(platform_target, thread_id)

    async def build_media_blocks(
        self, raw_message: Any, *, quoted: bool = False
    ) -> list[ContentBlock]:
        """Convert one raw Telegram message into canonical content blocks."""
        blocks: list[ContentBlock] = []

        caption = _extract_caption(raw_message, include_links=True)
        rendered = _message_content(raw_message, caption)
        attachment = _telegram_attachment(raw_message)
        details = _media_details(raw_message, attachment[0]) if attachment else None
        if rendered or details:
            # Quoted originals skip ingress checks. A link can hide a command name
            # from the dispatcher or introduce a key only present in its target.
            chat_id = getattr(raw_message, "chat_id", None)
            if self._is_sensitive_input_text and (
                quoted or (isinstance(chat_id, int) and chat_id < 0)
            ):
                plain = _extract_caption(raw_message)
                if any(
                    value and self._is_sensitive_input_text(value)
                    for value in {plain, caption, rendered, details, *_metadata_values(raw_message)}
                ):
                    raise GroupAttachmentKeyError(_telegram_message_id(raw_message))
            if rendered:
                blocks.append(TextBlock(type="text", text=rendered))

        if attachment is None:
            return blocks

        media, filename = attachment
        file_id = getattr(media, "file_id", None)
        if not isinstance(file_id, str) or not file_id.strip():
            return blocks
        record = await self._store_inbound_attachment(
            raw_message, file_id=file_id, filename=filename, media=media
        )
        if details:
            blocks.append(TextBlock(type="text", text=details))
        blocks.extend(content_blocks_for_attachment(record))
        return blocks

    def selected_quote(self, message: Any) -> str | None:
        """Keep the chosen excerpt separate from both the question and any full caption."""
        text = getattr(getattr(message, "quote", None), "text", None)
        if not isinstance(text, str) or not text.strip():
            return None
        original = getattr(message, "reply_to_message", None)
        for source in (text, getattr(original, "text", None), _extract_caption(original)):
            if isinstance(source, str) and (
                is_setup_start(source)
                or self._is_sensitive_input_text
                and self._is_sensitive_input_text(source)
            ):
                return None
        return f"[quoted excerpt] {json.dumps(text, ensure_ascii=False)}"

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        """Read an explicit selection and optional media from the replied-to message."""
        replied_message = getattr(raw_message, "reply_to_message", None)
        # A reply cannot reintroduce a setup caption as quoted Agent input.
        if replied_message is None or is_setup_start(_extract_caption(replied_message)):
            return None

        author = _telegram_message_author(replied_message)
        if author is None:
            return QuotedMessageFacts(
                user_id=None,
                user_display_name=None,
                content=None,
            )
        user_id, display_name = author
        excerpt = self.selected_quote(raw_message)
        media = user_id != str(self.bot_id) and _telegram_attachment(replied_message) is not None
        if not media and not excerpt:
            return None

        blocks: list[ContentBlock] = []
        if media:
            try:
                blocks = await self.build_media_blocks(replied_message, quoted=True)
            except GroupAttachmentKeyError:
                raise
            except Exception as error:
                if not excerpt:
                    raise
                _LOGGER.warning(
                    "Telegram quoted attachment unavailable (channel=%s type=%s)",
                    self._channel_id,
                    type(error).__name__,
                )
        has_attachment = any(not isinstance(block, TextBlock) for block in blocks)
        if excerpt:
            blocks.insert(0, TextBlock(type="text", text=excerpt))
            if media and not has_attachment:
                blocks.append(TextBlock(type="text", text="[quoted attachment unavailable]"))
        elif not has_attachment:
            return QuotedMessageFacts(
                user_id=user_id,
                user_display_name=display_name,
                content=None,
            )
        return QuotedMessageFacts(
            user_id=user_id,
            user_display_name=display_name,
            content=blocks,
            message_id=_telegram_message_id(replied_message),
        )

    async def _store_inbound_attachment(
        self, message: Any, *, file_id: str, filename: str, media: object
    ) -> AttachmentRecord:
        attachment_store = self._attachment_store
        if attachment_store is None:
            raise ChannelError("Attachment store is not configured for Telegram channels")

        unique_id = getattr(media, "file_unique_id", None)
        event_size = getattr(media, "file_size", None)
        expected = event_size if type(event_size) is int and event_size >= 0 else 0
        attachment_store.ensure_within_limit(expected)

        async def download() -> bytes:
            # A retry refreshes the file path, but a missing size cannot undo
            # what the message or an earlier getFile already told us.
            nonlocal expected
            bot = self._require_bot()
            with _telegram_error_boundary(self._channel_id):
                telegram_file = await bot.get_file(
                    file_id, read_timeout=_INBOUND_FILE_READ_TIMEOUT_SECONDS
                )
            if unique_id and getattr(telegram_file, "file_unique_id", unique_id) != unique_id:
                raise ChannelError("Telegram returned a different file", retryable=True)
            size = getattr(telegram_file, "file_size", None)
            if size is not None:
                if type(size) is not int or size < 0:
                    raise ChannelError("Telegram returned an invalid file size", retryable=True)
                expected = max(expected, size)
                attachment_store.ensure_within_limit(expected)
            with _telegram_error_boundary(self._channel_id):
                data = await telegram_file.download_as_bytearray()
            attachment_store.ensure_within_limit(len(data))
            if len(data) < expected:
                raise ChannelError("Telegram attachment download incomplete", retryable=True)
            return bytes(data)

        payload = await retry_async(download, initial_delay=_INBOUND_MEDIA_RETRY_INITIAL_SECONDS)
        chat_id = getattr(message, "chat_id", None)
        return await store_inbound_attachment(
            attachment_store,
            filename,
            payload,
            group=isinstance(chat_id, int) and chat_id < 0,
            message_id=_telegram_message_id(message),
        )

    @contextlib.asynccontextmanager
    async def _typing_indicator(
        self, platform_target: str, thread_id: str | None = None
    ) -> AsyncIterator[None]:
        """Show Telegram's "typing" indicator for the chat until the block exits."""
        task = asyncio.create_task(
            self._keep_typing(platform_target, thread_id),
            name=f"telegram:{self._channel_id}:typing",
        )
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                # The indicator's own cancellation ends here. A cancellation of
                # the caller that arrives meanwhile must reach it: a Channel
                # worker that absorbed it would never end, and stop waits for it.
                caller = asyncio.current_task()
                if caller is not None and caller.cancelling():
                    raise

    async def _keep_typing(self, platform_target: str, thread_id: str | None = None) -> None:
        try:
            bot = self._require_bot()
            chat_id = self.current_chat_id(_parse_platform_target(platform_target))
            message_thread_id = _parse_thread_id(chat_id, thread_id)
        except ChannelError, ChannelConfigError:
            return

        payload: dict[str, Any] = {"chat_id": chat_id, "action": _TYPING_ACTION}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        while True:
            try:
                await bot.send_chat_action(**payload)
            except Exception as error:
                # Best-effort cosmetic indicator: stop quietly if the API call fails.
                _LOGGER.debug(
                    "Telegram typing indicator stopped (channel=%s error_type=%s)",
                    self._channel_id,
                    type(error).__name__,
                )
                return
            await asyncio.sleep(_TYPING_REFRESH_SECONDS)
