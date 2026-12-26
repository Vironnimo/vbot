"""Telegram album and forwarding-comment coalescing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Any
from weakref import WeakValueDictionary

from core.channels.adapter import (
    ConversationFacts,
)
from core.utils.logging import get_logger

from ._telegram_inbox import TelegramInboxClaim
from ._telegram_messages import _linked_text, _parse_message_id, _telegram_message_id

_LOGGER = get_logger("channels.telegram")
_ALBUM_FLUSH_SECONDS = 0.5
_FORWARD_COMMENT_SETTLE_SECONDS = 0.5

# Telegram guarantees album IDs within one chat.
type _AlbumKey = tuple[str, str]


@dataclass(slots=True, frozen=True)
class _PendingForwardComment:
    conversation: ConversationFacts
    text: str
    rendered: str | None
    message_id: int
    raw_message: Any
    claim: TelegramInboxClaim | None


class TelegramInboundBuffer:
    """Coalesce albums and adjacent forwarding comments before dispatching one turn."""

    def __init__(
        self,
        channel_id: str,
        text_handler: Callable[..., Awaitable[object]],
        media_handler: Callable[..., Awaitable[object]],
        on_failure: Callable[[BaseException], None],
    ) -> None:
        self._on_failure = on_failure
        self._album_claims: dict[_AlbumKey, list[TelegramInboxClaim]] = {}
        self._channel_id = channel_id
        self._text_handler = text_handler
        self._media_handler = media_handler
        self._album_buffers: dict[_AlbumKey, list[Any]] = {}
        self._album_conversations: dict[_AlbumKey, ConversationFacts] = {}
        self._album_comments: dict[_AlbumKey, _PendingForwardComment] = {}
        self._album_tasks: dict[_AlbumKey, asyncio.Task[None]] = {}
        self._pending_forward_comments: dict[str, _PendingForwardComment] = {}
        self._forward_comment_tasks: dict[str, asyncio.Task[None]] = {}
        self._dispatch_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Timer slots may be reused once dispatch begins; retain ownership until
        # dispatch completes so shutdown also drains work beyond the settle window.
        self._tasks: set[asyncio.Task[None]] = set()

    def _buffer_album_message(
        self,
        album_id: str,
        conversation: ConversationFacts,
        message: Any,
        *,
        comment: _PendingForwardComment | None = None,
        claim: TelegramInboxClaim | None = None,
    ) -> None:
        album_key = (conversation.chat_id, album_id)
        if claim is not None:
            self._album_claims.setdefault(album_key, []).append(claim)
        existing_messages = self._album_buffers.get(album_key)
        if existing_messages is not None:
            existing_messages.append(message)
            # A username/name address or reply-to-bot on any item addresses the whole album.
            buffered_conversation = self._album_conversations[album_key]
            self._album_conversations[album_key] = replace(
                buffered_conversation,
                mentioned_bot=buffered_conversation.mentioned_bot or conversation.mentioned_bot,
                is_reply_to_bot=(
                    buffered_conversation.is_reply_to_bot or conversation.is_reply_to_bot
                ),
                reply_origin=buffered_conversation.reply_origin or conversation.reply_origin,
            )
        else:
            self._album_buffers[album_key] = [message]
            self._album_conversations[album_key] = conversation
        if comment is not None:
            self._album_comments[album_key] = comment
        self._restart_album_flush(album_key)

    def _restart_album_flush(self, album_key: _AlbumKey) -> None:
        # The flush window counts from the last buffered item, so slow album delivery
        # does not split one album into multiple Runs.
        existing_task = self._album_tasks.get(album_key)
        if existing_task is not None:
            existing_task.cancel()

        task = asyncio.create_task(
            self._flush_album(album_key),
            name=f"telegram:{self._channel_id}:album",
        )
        self._album_tasks[album_key] = task
        self._tasks.add(task)
        task.add_done_callback(partial(self._on_album_task_done, album_key))

    async def _flush_album(self, album_key: _AlbumKey) -> None:
        await asyncio.sleep(_ALBUM_FLUSH_SECONDS)
        if self._album_tasks.get(album_key) is asyncio.current_task():
            self._album_tasks.pop(album_key, None)
            await self.flush_chat(album_key[0], ready_only=True)

    async def flush_chat(self, chat_id: str, *, ready_only: bool = False) -> None:
        """Admit older turns before another message can change the chat's Session.

        Albums keep first-arrival order, even when a later item restarts an
        earlier album's timer. A still separate comment follows the albums.
        Timers stop at a pending window. Direct dispatch ends those windows.
        """
        async with self._dispatch_locks.setdefault(chat_id, asyncio.Lock()):
            # New album items can arrive while a timer awaits admission.
            while key := next((k for k in self._album_buffers if k[0] == chat_id), None):
                if ready_only and key in self._album_tasks:
                    return
                timer = self._album_tasks.pop(key, None)
                if timer is not None:
                    timer.cancel()
                await self.dispatch_media(
                    self._album_conversations.pop(key),
                    tuple(self._album_buffers.pop(key)),
                    self._album_comments.pop(key, None),
                    self._album_claims.pop(key, []),
                )
            if ready_only and chat_id in self._forward_comment_tasks:
                return
            pending = self._pending_forward_comments.pop(chat_id, None)
            self._cancel_forward_comment_task(chat_id)
            if pending is not None:
                await self._dispatch_text(pending)

    async def dispatch_media(
        self,
        conversation: ConversationFacts,
        messages: tuple[Any, ...],
        comment: _PendingForwardComment | None,
        claims: list[TelegramInboxClaim],
    ) -> None:
        if comment and comment.claim:
            claims = [comment.claim, *claims]
        claim = (
            TelegramInboxClaim(claims[0].inbox, tuple(i for item in claims for i in item.ids))
            if claims
            else None
        )
        await self._media_handler(
            conversation,
            messages,
            message_ids=tuple(_telegram_message_id(message) for message in messages),
            companion_text=comment.text if comment else None,
            rendered_companion=comment.rendered if comment else None,
            companion_message_id=comment.conversation.message_id if comment else None,
            inbox_claim=claim,
        )
        if claim is not None:
            await claim.settle()

    def _on_album_task_done(self, album_key: _AlbumKey, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if self._album_tasks.get(album_key) is task:
            self._album_tasks.pop(album_key, None)

        if task.cancelled():
            return

        error = task.exception()
        if error is None:
            return

        # Losing an entire inbound album is not "expected"; carry the traceback so the
        # dropped media is diagnosable beyond str(error).
        self._on_failure(error)
        _LOGGER.warning(
            "Telegram album flush failed (channel=%s): %s",
            self._channel_id,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    async def _buffer_possible_forward_comment(
        self,
        conversation: ConversationFacts,
        message_text: str,
        raw_message: Any,
        claim: TelegramInboxClaim | None = None,
        *,
        excerpt: str | None = None,
    ) -> None:
        message_id = _parse_message_id(conversation.message_id)
        rendered = (
            _linked_text(message_text, getattr(raw_message, "entities", None))
            if message_text == getattr(raw_message, "text", None)
            else None
        )
        if excerpt:
            rendered = f"{rendered or message_text}\n{excerpt}"
        if message_id is None:
            await self.flush_chat(conversation.chat_id)
            await self._text_handler(
                conversation,
                message_text,
                rendered_text=rendered,
                raw_message=raw_message,
                inbox_claim=claim,
            )
            if claim is not None:
                await claim.settle()
            return

        if conversation.chat_id in self._pending_forward_comments:
            await self.flush_chat(conversation.chat_id)
        self._pending_forward_comments[conversation.chat_id] = _PendingForwardComment(
            conversation=conversation,
            text=message_text,
            rendered=rendered,
            message_id=message_id,
            raw_message=raw_message,
            claim=claim,
        )
        task = asyncio.create_task(
            self._flush_forward_comment_after_delay(conversation.chat_id),
            name=f"telegram:{self._channel_id}:forward-comment",
        )
        self._forward_comment_tasks[conversation.chat_id] = task
        self._tasks.add(task)
        task.add_done_callback(partial(self._on_forward_comment_task_done, conversation.chat_id))

    async def _take_forward_comment_for_media(
        self,
        conversation: ConversationFacts,
        message: Any,
    ) -> tuple[_PendingForwardComment | None, ConversationFacts]:
        pending = self._pending_forward_comments.get(conversation.chat_id)
        if pending is None:
            return None, conversation

        album_id = getattr(message, "media_group_id", None)
        if album_id is not None and (conversation.chat_id, str(album_id)) in self._album_buffers:
            # The text came after this album began. It cannot introduce it.
            return None, conversation

        message_id = _parse_message_id(conversation.message_id)
        is_matching_forward = (
            conversation.chat_id in self._forward_comment_tasks
            and getattr(message, "forward_origin", None) is not None
            and message_id == pending.message_id + 1
            and conversation.user_id == pending.conversation.user_id
            and conversation.thread_id == pending.conversation.thread_id
        )
        if not is_matching_forward:
            await self.flush_chat(conversation.chat_id)
            return None, conversation

        self._pending_forward_comments.pop(conversation.chat_id, None)
        self._cancel_forward_comment_task(conversation.chat_id)
        merged_conversation = replace(
            conversation,
            mentioned_bot=(conversation.mentioned_bot or pending.conversation.mentioned_bot),
            is_reply_to_bot=(conversation.is_reply_to_bot or pending.conversation.is_reply_to_bot),
            reply_origin=conversation.reply_origin or pending.conversation.reply_origin,
        )
        return pending, merged_conversation

    async def _flush_forward_comment_after_delay(self, chat_id: str) -> None:
        await asyncio.sleep(_FORWARD_COMMENT_SETTLE_SECONDS)
        if self._forward_comment_tasks.get(chat_id) is asyncio.current_task():
            self._forward_comment_tasks.pop(chat_id, None)
            await self.flush_chat(chat_id, ready_only=True)

    async def _dispatch_text(self, pending: _PendingForwardComment) -> None:
        await self._text_handler(
            pending.conversation,
            pending.text,
            rendered_text=pending.rendered,
            raw_message=pending.raw_message,
            inbox_claim=pending.claim,
        )
        if pending.claim is not None:
            await pending.claim.settle()

    async def wait_idle(self) -> None:
        """Wait for admission, including timers that hand off an entire album."""
        while self._tasks:
            tasks = list(self._tasks)
            # Cancelling the poll must not cancel a timer that has already
            # removed its turn from the buffer. stop() drains those hand-offs.
            for result in await asyncio.gather(
                *(asyncio.shield(task) for task in tasks), return_exceptions=True
            ):
                if isinstance(result, Exception):
                    raise result
            self._tasks.difference_update(tasks)

    def _cancel_forward_comment_task(self, chat_id: str) -> None:
        task = self._forward_comment_tasks.pop(chat_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _on_forward_comment_task_done(self, chat_id: str, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if self._forward_comment_tasks.get(chat_id) is task:
            self._forward_comment_tasks.pop(chat_id, None)

        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        self._on_failure(error)
        _LOGGER.warning(
            "Telegram forward-comment flush failed (channel=%s): %s",
            self._channel_id,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    async def stop(self) -> None:
        """End the delays and hand every still buffered album and comment to the conversation.

        The conversation outlives this adapter, so buffered turns are dispatched
        now instead of dropped. Only the timers still waiting are cancelled: a flush
        that already took its turn out of the buffer completes its hand-off, since
        Telegram confirmed that update and would never deliver it again.
        """
        waiting_timers = [*self._album_tasks.values(), *self._forward_comment_tasks.values()]
        self._album_tasks.clear()
        self._forward_comment_tasks.clear()
        for task in waiting_timers:
            task.cancel()
        background_tasks = list(self._tasks)
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)

        comments = list(self._pending_forward_comments.values())
        self._pending_forward_comments.clear()
        albums = [
            (
                self._album_conversations.pop(album_key, None),
                messages,
                self._album_comments.pop(album_key, None),
                self._album_claims.pop(album_key, []),
            )
            for album_key, messages in self._album_buffers.items()
        ]
        self._album_buffers.clear()
        self._album_conversations.clear()
        self._album_comments.clear()
        for conversation, messages, comment, claims in albums:
            if conversation is not None and messages:
                await self._dispatch(
                    self.dispatch_media(conversation, tuple(messages), comment, claims)
                )
        for pending in comments:
            await self._dispatch(self._dispatch_text(pending))

    async def _dispatch(self, handling: Awaitable[object]) -> None:
        try:
            await handling
        except Exception as error:
            _LOGGER.warning(
                "Telegram buffered message dispatch failed (channel=%s): %s",
                self._channel_id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
