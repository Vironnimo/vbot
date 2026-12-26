"""Discord payload batching, retries and error classification."""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence
from itertools import batched
from typing import Any

from core.channels._discord_uploads import DiscordUploads
from core.channels._message_chunks import split_message
from core.channels.adapter import (
    DeliveryProgress,
    FileData,
    retry_send_part,
)
from core.channels.config import ChannelConfigError, ChannelError
from core.utils.http_status import parse_retry_after

DISCORD_MESSAGE_LIMIT = 2000
_DISCORD_FILE_BATCH_LIMIT = 10


def split_discord_message(message: str, max_chars: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split one Markdown message into Discord-size chunks (code points)."""
    return split_message(message, max_chars)


def _normalize_optional_message(message: str | None) -> str | None:
    if message is None:
        return None
    if not isinstance(message, str) or not message.strip():
        raise ChannelConfigError("message must be a non-empty string when provided")
    return message


class DiscordDelivery:
    """One adapter's uploads and learned limits across messages."""

    def __init__(self, load_discord: Callable[[], Any]) -> None:
        self._load_discord = load_discord
        self._uploads = DiscordUploads()

    async def send_payloads(
        self,
        target: Any,
        message: str | None,
        files: list[FileData],
        *,
        reference: Any | None = None,
    ) -> None:
        normalized_message = _normalize_optional_message(message)
        if normalized_message is None and not files:
            raise ChannelConfigError("at least one of message or files must be provided")

        chunks = (
            split_discord_message(normalized_message, DISCORD_MESSAGE_LIMIT)
            if normalized_message is not None
            else []
        )
        file_batches = list(batched(files, _DISCORD_FILE_BATCH_LIMIT, strict=False))
        send_count = max(len(chunks), len(file_batches))
        with DeliveryProgress() as progress:
            for index in range(send_count):
                await self._deliver_payload(
                    target,
                    chunks[index] if index < len(chunks) else None,
                    file_batches[index] if index < len(file_batches) else (),
                    reference=reference if index == 0 else None,
                )
                progress.delivered()

    async def _deliver_payload(
        self, target: Any, content: str | None, files: Sequence[FileData], *, reference: Any | None
    ) -> None:
        prepared = [
            await self._uploads.fit(file, self._uploads.learned_budget(target, len(file.data)))
            for file in files
        ]
        try:
            await retry_send_part(
                self._send_payload, target, content, prepared, reference=reference
            )
            return
        except _DiscordPayloadTooLargeError:
            if not files:
                raise
            if len(files) == 1:
                file = files[0]
                size = len(prepared[0].data)
                budget = self._uploads.fallback_budget(target, size)
                copy = await self._uploads.fit(file, budget)
                if len(copy.data) >= size:
                    raise
                await retry_send_part(
                    self._send_payload, target, content, [copy], reference=reference
                )
                self._uploads.remember(target, size, budget)
                return

        # A rejected multipart request does not identify an offending file.
        # Separate the batch without altering originals that fit individually.
        with DeliveryProgress() as progress:
            for index, file in enumerate(files):
                await self._deliver_payload(
                    target,
                    content if index == 0 else None,
                    [file],
                    reference=reference if index == 0 else None,
                )
                progress.delivered()

    async def _send_payload(
        self,
        target: Any,
        content: str | None,
        files: Sequence[FileData],
        *,
        reference: Any | None,
    ) -> None:
        payload: dict[str, Any] = {}
        if content is not None:
            payload["content"] = content
        if reference is not None:
            payload["reference"] = reference
            payload["mention_author"] = False

        # discord.py consumes upload streams even on failure; each attempt owns
        # fresh handles so a retry uploads the original bytes from the beginning.
        discord_files: list[Any] = []
        try:
            if files:
                discord = self._load_discord()
                for file_data in files:
                    discord_files.append(
                        discord.File(io.BytesIO(file_data.data), filename=file_data.filename)
                    )
                payload["files"] = discord_files
            await target.send(**payload)
        except Exception as error:
            raise self.classify_error(error, write=True) from None
        finally:
            for discord_file in discord_files:
                discord_file.close()
                discord_file.fp.close()

    def classify_error(self, error: Exception, *, write: bool = False) -> ChannelError:
        """Translate one raw discord.py failure into a retry-classified error.

        Discord calls previously surfaced as raw library exceptions; the engine only
        handles the ChannelError family. A read retries transient faults (connection
        errors, server faults, rate limits). A write retries only a rate-limit
        refusal: after a connection error or server fault the message may already be
        posted, and discord.py has already repeated those itself. Only a write that
        Discord answered with a 4xx status certainly posted nothing.
        """
        if isinstance(error, ChannelError):
            return error
        channel_error = ChannelError(
            f"Discord send failed ({_error_label(error)})",
            user_message=f"Discord send failed: {error}",
        )
        # discord.py also propagates its HTTP transport's failures that are not
        # OSErrors, including a server disconnect before the response arrives.
        if isinstance(error, OSError) or any(
            base.__module__.startswith("aiohttp.")
            and base.__name__ in {"ClientConnectionError", "ClientPayloadError"}
            for base in type(error).__mro__
        ):
            channel_error.retryable = not write
            channel_error.possibly_delivered = write
            return channel_error

        discord = self._load_discord()
        rate_limited = getattr(discord, "RateLimited", None)
        if rate_limited is not None and isinstance(error, rate_limited):
            # The SDK refused before sending or Discord explicitly refused the write.
            channel_error.retryable = True
            channel_error.retry_after = error.retry_after
            return channel_error
        server_error = getattr(discord, "DiscordServerError", None)
        if server_error is not None and isinstance(error, server_error):
            channel_error.retryable = not write
            channel_error.possibly_delivered = write
            return channel_error

        http_error = getattr(discord, "HTTPException", None)
        status = (
            getattr(error, "status", None)
            if http_error is not None and isinstance(error, http_error)
            else None
        )
        if not isinstance(status, int) or isinstance(status, bool):
            channel_error.possibly_delivered = write
            return channel_error
        if status == 413 and write:
            return _DiscordPayloadTooLargeError(
                str(channel_error), user_message=channel_error.user_message
            )
        channel_error.possibly_delivered = write and status >= 500
        if status == 429 or (status >= 500 and not write):
            channel_error.retryable = True
            retry_after = getattr(error, "retry_after", None)
            if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
                channel_error.retry_after = float(retry_after)
            else:
                headers = getattr(getattr(error, "response", None), "headers", {})
                channel_error.retry_after = parse_retry_after(headers)
        return channel_error


class _DiscordPayloadTooLargeError(ChannelError):
    """Discord refused the whole request with HTTP 413."""


def _error_label(error: Exception) -> str:
    """Keep SDK diagnostics free of platform response text and external ids."""
    label = f"error_type={type(error).__name__}"
    status = getattr(error, "status", None)
    if type(status) is int and 100 <= status <= 599:
        label += f" status={status}"
    return label
