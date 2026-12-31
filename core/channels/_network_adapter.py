"""Shared engine wiring and bounded I/O for the HTTP/socket Channel adapters.

Platform adapters own authentication, event parsing and wire requests. This private
base keeps their common attachment, routing and resource lifecycle in Channels.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sqlite3
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import Any, override

import httpx

from core.attachments import AttachmentStore
from core.channels._group_attachments import GroupAttachmentKeyError, store_inbound_attachment
from core.channels._message_chunks import split_message
from core.channels.adapter import (
    ChannelAdapter,
    ConversationFacts,
    DeniedChatFacts,
    DeniedChatLog,
    FileData,
    QuotedMessageFacts,
    ReceivedMessageStore,
    RouteFacts,
    content_blocks_for_attachment,
)
from core.channels.config import ChannelConfig, ChannelConfigError, ChannelError
from core.channels.engine import ChannelConversationEngine
from core.chat.content_blocks import ContentBlock, TextBlock
from core.database import DatabaseUnavailableError
from core.utils.http_status import parse_retry_after
from core.utils.logging import get_logger
from core.utils.retry import retry_async
from core.utils.tls import shared_ssl_context
from core.utils.workers import settle_before_cancelling

_LOGGER = get_logger("channels")
# Readable per-message size for Slack, Mattermost and WhatsApp (below each wire limit).
_MESSAGE_CHUNK_LIMIT = 3500
# Keep the normal database read allowance across all checks for one event.
_RECEIPT_READ_PATIENCE_S = 20.0


class NetworkChannelAdapter(ChannelAdapter):
    """Private base for transports receiving JSON messages over persistent connections."""

    platform_display_name = "Channel"

    def __init__(
        self,
        config: ChannelConfig,
        engine: ChannelConversationEngine,
        credential_resolver: Callable[[str], str],
        attachment_store: AttachmentStore | None = None,
        *,
        received_messages: ReceivedMessageStore,
        state_dir: Path,
    ) -> None:
        self._config = config
        self._attachment_store = attachment_store
        self._credential_resolver = credential_resolver
        self._state_dir = state_dir
        self._received = received_messages
        self._engine = engine
        self._http_client: httpx.AsyncClient | None = None
        self._socket: Any = None
        self._connected = False
        self._bot_id = ""
        self._denied = DeniedChatLog()
        self._conversations: OrderedDict[str, ConversationFacts] = OrderedDict()
        self._ingress_lock = asyncio.Lock()

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=30,
                trust_env=False,
                follow_redirects=False,
                verify=shared_ssl_context(),
            )
        return self._http_client

    @override
    async def start(self) -> None:
        self._engine.attach(self)
        try:
            await self._listen()
            raise ChannelError(f"{self.platform_display_name} connection closed", retryable=True)
        except ChannelError as error:
            raise ChannelError(
                str(error), retryable=error.retryable, retry_after=error.retry_after
            ) from None
        except Exception:
            # Socket URLs can contain credentials; never let SDK exception text or
            # chained request objects enter the service's failure/log projection.
            raise ChannelError(
                f"{self.platform_display_name} connection failed", retryable=True
            ) from None
        finally:
            self._connected = False

    async def _listen(self) -> None:
        raise NotImplementedError

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: Any = None,
    ) -> None:
        raise NotImplementedError

    def credential(self, key: str) -> str:
        token = self._credential_resolver(key)
        if not isinstance(token, str) or not token.strip():
            raise ChannelConfigError(f"Missing {self.platform_display_name} credential in {key}")
        return token.strip()

    @override
    async def stop(self) -> None:
        self._connected = False
        if self._socket is not None:
            await self._socket.close()
            self._socket = None
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def connection_status(self) -> dict[str, Any]:
        return {"connected": self._connected}

    @override
    def denied_chats(self) -> list[DeniedChatFacts]:
        return self._denied.entries()

    def remember(self, facts: ConversationFacts) -> None:
        self._conversations[facts.chat_id] = facts
        self._conversations.move_to_end(facts.chat_id)
        while len(self._conversations) > 1024:
            self._conversations.popitem(last=False)

    @override
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        facts = self._conversations.get(platform_target)
        if facts is None:
            raise ChannelError("Send to the target before recording outbound context")
        return await self._engine.ensure_channel_session(replace(facts, thread_id=thread_id))

    async def receive(
        self,
        facts: ConversationFacts,
        raw: dict[str, Any],
        *,
        allowed_chat_id: str | None = None,
        rendered_text: str | None = None,
    ) -> None:
        public_chat = allowed_chat_id or facts.chat_id
        if public_chat not in self._config.allowed_chat_ids:
            self._denied.record(
                chat_id=public_chat, kind=facts.kind, display_name=raw.get("display_name")
            )
            return
        async with self._ingress_lock:
            # Both replay checks share one extra read, independent of the write retry.
            receipt = f"{facts.chat_id}:{facts.message_id}"
            retry_read = True
            read_budget = _RECEIPT_READ_PATIENCE_S

            async def received() -> bool:
                nonlocal retry_read, read_budget
                while True:
                    started = monotonic()
                    try:
                        return await self._received.has_received(
                            self._config.id, receipt, patience_s=read_budget
                        )
                    except DatabaseUnavailableError, OSError, sqlite3.DatabaseError:
                        pass
                    finally:
                        # Time spent admitting work has its own contention budget.
                        read_budget = max(0.0, read_budget - (monotonic() - started))
                    if not retry_read or not read_budget:
                        raise ChannelError(
                            "Local Channel receipts could not be read", retryable=True
                        )
                    retry_read = False
                    _LOGGER.debug("Retrying inbound receipt read (channel=%s)", self._config.id)

            if facts.message_id is None or await received():
                return
            self.remember(facts)
            claim = self._received.receipt_claim(self._config.id, receipt)

            async def admit() -> None:
                if raw.get("files"):
                    # One failing file must not discard the other attachments or caption.
                    messages = tuple(
                        {**raw, "files": [file], "text": "", "group": facts.kind == "group"}
                        for file in raw["files"]
                    )
                    await self._engine.handle_inbound_media(
                        facts,
                        messages,
                        companion_text=raw.get("text") or None,
                        rendered_companion=rendered_text,
                        inbox_claim=claim,
                    )
                elif raw.get("text"):
                    await self._engine.handle_inbound_text(
                        facts,
                        raw["text"],
                        raw_message=raw,
                        rendered_text=rendered_text,
                        inbox_claim=claim,
                    )

            async def receive_once() -> None:
                try:
                    await admit()
                except DatabaseUnavailableError, OSError, sqlite3.DatabaseError:
                    # Socket events may never replay. Only retry before admission,
                    # never after a command or queued work could have taken effect.
                    if await received():
                        raise
                    _LOGGER.debug("Retrying inbound admission (channel=%s)", self._config.id)
                    await admit()

            await settle_before_cancelling(receive_once())

    def caption_text(self, raw_message: Any) -> str | None:
        return raw_message.get("text") or None

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        # Slack and Mattermost bots cannot delete a user's direct messages; the
        # WhatsApp bridge offers no delete action.
        return False

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        if raw_message.get("quoted"):
            return QuotedMessageFacts(user_id=None, user_display_name=None, content=None)
        return None

    def activity_indicator(
        self, platform_target: str, thread_id: str | None = None
    ) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def build_media_blocks(self, raw_message: Any) -> list[ContentBlock]:
        blocks: list[ContentBlock] = []
        if raw_message.get("text"):
            blocks.append(TextBlock(type="text", text=raw_message["text"]))
        for item in raw_message.get("files", []):
            if self._attachment_store is None:
                raise ChannelError("Attachment storage is unavailable")
            self._attachment_store.ensure_within_limit(item.get("size"))
            file = await retry_async(self._resolve_file, item)
            self._attachment_store.ensure_within_limit(file.get("size"))
            title = file.get("title")
            if isinstance(title, str) and title.strip() and title != file.get("name"):
                from core.chat.wire_shaping import quote_external_value

                if raw_message.get("group") and self._engine.is_sensitive_input_text(title):
                    raise GroupAttachmentKeyError(None)
                blocks.append(
                    TextBlock(type="text", text=f"[media title] {quote_external_value(title)}")
                )
            data = await self.download(file)
            record = await store_inbound_attachment(
                self._attachment_store,
                file.get("name") or "attachment",
                data,
                group=bool(raw_message.get("group")),
                message_id=None,
            )
            blocks.extend(content_blocks_for_attachment(record))
        return blocks

    async def _resolve_file(self, file: dict[str, Any]) -> dict[str, Any]:
        """Return the event metadata or a new record completed by the platform."""
        return file

    @staticmethod
    def valid_file_size(size: object) -> bool:
        return size is None or (type(size) is int and size >= 0)

    async def download(self, file: dict[str, Any]) -> bytes:
        raise NotImplementedError

    async def read_download(
        self, url: str, headers: dict[str, str], file_size: int | None
    ) -> bytes:
        return await retry_async(self._stream_download, url, headers, file_size)

    async def _stream_download(
        self, url: str, headers: dict[str, str], file_size: int | None
    ) -> bytes:
        if self._attachment_store is None:
            raise ChannelError("Attachment storage is unavailable")
        try:
            async with self._http.stream("GET", url, headers=headers) as response:
                self.check_response(response)
                expected = self._whole_range_size(response)
                chunks = BytesIO()
                async for chunk in response.aiter_bytes():
                    self._attachment_store.ensure_within_limit(chunks.tell() + len(chunk))
                    chunks.write(chunk)
                # The platform advertises decoded file bytes, even on a 200 response.
                if file_size is not None and chunks.tell() < file_size:
                    raise self.invalid_response(write=False)
                if expected is not None:
                    # A range counts encoded bytes, before httpx decompresses them.
                    received = response.num_bytes_downloaded or chunks.tell()
                    if received != expected:
                        raise self.invalid_response(write=False)
                return chunks.getvalue()
        except httpx.RequestError:
            raise ChannelError("Attachment download failed", retryable=True) from None

    def _whole_range_size(self, response: httpx.Response) -> int | None:
        """We never request ranges. Only an explicit whole-file interval is usable."""
        interval = response.headers.get("Content-Range")
        if interval is None and response.status_code != 206:
            return None
        match = re.fullmatch(r"bytes 0-([0-9]{1,20})/([0-9]{1,20})", interval or "", re.I)
        if not match or int(match[1]) + 1 != int(match[2]):
            raise self.invalid_response(write=False)
        return int(match[2])

    @staticmethod
    def check_response(response: httpx.Response, *, write: bool = False) -> None:
        """Raise for a failed response; a write's server error may still have taken effect."""
        if response.is_success:
            return
        status = response.status_code
        raise ChannelError(
            f"Channel request failed (HTTP {status})",
            retryable=status == 429 or (status >= 500 and not write),
            retry_after=parse_retry_after(response.headers),
            possibly_delivered=write and status >= 500,
        )

    async def request(
        self, method: str, url: str, *, write: bool | None = None, **kwargs: Any
    ) -> Any:
        """Send one platform API request and return its JSON answer.

        ``write`` says whether the request can change what the chat shows; it
        defaults to every method but GET. A write that failed in transit may have
        taken effect, so it is never retried; a read is.
        """
        if write is None:
            write = method != "GET"
        response = await self._request_response(method, url, write=write, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise self.invalid_response(write=write) from None

    async def _request_response(
        self, method: str, url: str, *, write: bool, **kwargs: Any
    ) -> httpx.Response:
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout:
            # Redirects are disabled. No connection means no part of this request was sent.
            raise ChannelError("Channel connection unavailable", retryable=True) from None
        except httpx.RequestError:
            # A failed write response does not establish whether delivery happened.
            raise ChannelError(
                "Channel request could not be confirmed",
                retryable=not write,
                possibly_delivered=write,
            ) from None
        self.check_response(response, write=write)
        return response

    @staticmethod
    def invalid_response(*, write: bool) -> ChannelError:
        # A successful HTTP status without a readable receipt cannot rule out delivery.
        return ChannelError(
            "Channel returned an invalid response", retryable=not write, possibly_delivered=write
        )

    def mismatched_destination(self, index: int, field: str) -> ChannelError:
        cause = f"{self.platform_display_name} reported a different {field} for part {index + 1}."
        if index:
            cause += f" Earlier parts confirmed: {index}."
        return ChannelError(cause, possibly_delivered=True)

    def check_send(self, message: str | None, files: list[FileData] | None, buttons: Any) -> None:
        if buttons is not None:
            raise ChannelError(f"Buttons are not supported on {self.platform_display_name}")
        if not message and not files:
            raise ChannelConfigError("Provide a message or files")
        if not self._connected:
            raise ChannelError(f"{self.platform_display_name} is not connected", retryable=True)

    def message_chunks(self, message: str | None) -> list[str]:
        """Split outbound Markdown text at readable boundaries, keeping code fences intact."""
        mattermost = self.platform == "mattermost"
        return split_message(
            message or "",
            _MESSAGE_CHUNK_LIMIT,
            ordered_lists=mattermost,
            reference_links=mattermost,
            block_quotes=mattermost,
            slack_markup=self.platform == "slack",
        )
