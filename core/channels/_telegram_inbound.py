"""Telegram album and forwarding-comment coalescing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any
from weakref import WeakValueDictionary

from core.channels.adapter import (
    ConversationFacts,
)
from core.utils.logging import get_logger

from ._telegram_inbox import TelegramInboxClaim
from ._telegram_messages import (
    _linked_text,
    _message_content,
    _parse_message_id,
    _telegram_message_id,
)

_LOGGER = get_logger("channels.telegram")
_ALBUM_FLUSH_SECONDS = 0.5
_FORWARD_COMMENT_SETTLE_SECONDS = 0.5

# Telegram guarantees album IDs within one chat. A standalone turn gets a
# unique object instead of an album ID, so adjacent turns can never coalesce.
type _TurnKey = tuple[str, object]


@dataclass(slots=True, frozen=True)
class _PendingForwardComment:
    conversation: ConversationFacts
    text: str
    rendered: str | None
    message_id: int
    raw_message: Any
    claim: TelegramInboxClaim | None


@dataclass(slots=True)
class _PendingMedia:
    conversation: ConversationFacts
    comment: _PendingForwardComment | None
    messages: list[Any] = field(default_factory=list)
    claims: list[TelegramInboxClaim] = field(default_factory=list)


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
        self._channel_id = channel_id
        self._text_handler = text_handler
        self._media_handler = media_handler
        self._turns: dict[_TurnKey, _PendingMedia | _PendingForwardComment] = {}
        self._album_tasks: dict[_TurnKey, asyncio.Task[None]] = {}
        self._pending_forward_comments: dict[str, _PendingForwardComment] = {}
        self._forward_comment_tasks: dict[str, asyncio.Task[None]] = {}
        self._dispatch_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._failed_chats: set[str] = set()
        # Timer slots may be reused once dispatch begins; retain ownership until
        # dispatch completes so shutdown also drains work beyond the settle window.
        self._tasks: set[asyncio.Task[None]] = set()

    async def add_media(
        self,
        conversation: ConversationFacts,
        message: Any,
        claim: TelegramInboxClaim | None,
    ) -> None:
        comment, conversation = await self._take_forward_comment_for_media(conversation, message)
        album_id = getattr(message, "media_group_id", None)
        key = (conversation.chat_id, str(album_id) if album_id is not None else object())
        batch = self._turns.get(key)
        if batch is None:
            batch = _PendingMedia(conversation, comment)
            self._turns[key] = batch
        else:
            assert isinstance(batch, _PendingMedia)
            # A username/name address or reply-to-bot on any item addresses the whole album.
            buffered_conversation = batch.conversation
            batch.conversation = replace(
                buffered_conversation,
                mentioned_bot=buffered_conversation.mentioned_bot or conversation.mentioned_bot,
                is_reply_to_bot=(
                    buffered_conversation.is_reply_to_bot or conversation.is_reply_to_bot
                ),
                reply_origin=buffered_conversation.reply_origin or conversation.reply_origin,
            )
        batch.messages.append(message)
        if claim is not None:
            batch.claims.append(claim)
        if album_id is not None:
            self._restart_album_flush(key)
        else:
            # Ready immediately, but never close an earlier album's window.
            await self.flush_chat(conversation.chat_id, ready_only=True)

    def _restart_album_flush(self, album_key: _TurnKey) -> None:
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

    async def _flush_album(self, album_key: _TurnKey) -> None:
        await asyncio.sleep(_ALBUM_FLUSH_SECONDS)
        if self._album_tasks.get(album_key) is asyncio.current_task():
            self._album_tasks.pop(album_key, None)
            await self.flush_chat(album_key[0], ready_only=True)

    async def flush_chat(self, chat_id: str, *, ready_only: bool = False) -> None:
        """Admit older turns before another message can change the chat's Session.

        Turns keep first-arrival order, even when a later item restarts an
        earlier album's timer. A possible forward comment is always last.
        Timers stop at a pending window. Direct dispatch ends those windows.
        """
        async with self._dispatch_locks.setdefault(chat_id, asyncio.Lock()):
            if chat_id in self._failed_chats:
                if ready_only:
                    return
                raise RuntimeError("Telegram chat awaits inbox replay")
            try:
                await self._flush_locked(chat_id, ready_only)
            except Exception, asyncio.CancelledError:
                # A popped turn may still be unclaimed in the durable inbox.
                # Neither another timer nor shutdown may overtake it.
                self._failed_chats.add(chat_id)
                raise

    async def _flush_locked(self, chat_id: str, ready_only: bool) -> None:
        # New album items can arrive while a timer awaits admission.
        while key := next((k for k in self._turns if k[0] == chat_id), None):
            if ready_only and key in self._album_tasks:
                return
            timer = self._album_tasks.pop(key, None)
            if timer is not None:
                timer.cancel()
            await self._dispatch_turn(self._turns.pop(key))
        if ready_only and chat_id in self._forward_comment_tasks:
            return
        pending = self._pending_forward_comments.pop(chat_id, None)
        self._cancel_forward_comment_task(chat_id)
        if pending is not None:
            await self._dispatch_text(pending)

    async def _dispatch_turn(self, turn: _PendingMedia | _PendingForwardComment) -> None:
        if isinstance(turn, _PendingForwardComment):
            await self._dispatch_text(turn)
            return
        comment, claims = turn.comment, turn.claims
        if comment and comment.claim:
            claims = [comment.claim, *claims]
        claim = (
            TelegramInboxClaim(claims[0].inbox, tuple(i for item in claims for i in item.ids))
            if claims
            else None
        )
        await self._media_handler(
            turn.conversation,
            tuple(turn.messages),
            message_ids=tuple(_telegram_message_id(message) for message in turn.messages),
            quote_source=comment.raw_message if comment else None,
            companion_text=comment.text if comment else None,
            rendered_companion=comment.rendered if comment else None,
            render_observed_caption=_message_content,
            companion_message_id=comment.conversation.message_id if comment else None,
            inbox_claim=claim,
        )
        if claim is not None:
            await claim.settle()

    def _on_album_task_done(self, album_key: _TurnKey, task: asyncio.Task[None]) -> None:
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
        forwarded = getattr(raw_message, "forward_origin", None) is not None
        if (
            forwarded
            or getattr(raw_message, "reply_markup", None)
            or getattr(raw_message, "external_reply", None)
        ):
            rendered = _message_content(raw_message, rendered or message_text)
        if excerpt:
            rendered = f"{rendered or message_text}\n{excerpt}"
        if message_id is None:
            await self.flush_chat(conversation.chat_id)
            await self._text_handler(
                conversation,
                message_text,
                allow_commands=not forwarded,
                rendered_text=rendered,
                raw_message=raw_message,
                inbox_claim=claim,
            )
            if claim is not None:
                await claim.settle()
            return

        if conversation.chat_id in self._pending_forward_comments:
            await self._release_forward_comment(conversation.chat_id)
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

    async def _release_forward_comment(self, chat_id: str) -> None:
        """A non-match is a separate text turn, still behind any open album."""
        self._cancel_forward_comment_task(chat_id)
        self._turns[chat_id, object()] = self._pending_forward_comments.pop(chat_id)
        await self.flush_chat(chat_id, ready_only=True)

    async def _take_forward_comment_for_media(
        self,
        conversation: ConversationFacts,
        message: Any,
    ) -> tuple[_PendingForwardComment | None, ConversationFacts]:
        pending = self._pending_forward_comments.get(conversation.chat_id)
        if pending is None:
            return None, conversation

        album_id = getattr(message, "media_group_id", None)
        if album_id is not None and (conversation.chat_id, str(album_id)) in self._turns:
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
            await self._release_forward_comment(conversation.chat_id)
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
            allow_commands=getattr(pending.raw_message, "forward_origin", None) is None,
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
        """End the delays and drain each chat up to its first dispatch failure.

        The conversation outlives this adapter, so buffered turns are dispatched
        now instead of dropped. Only the timers still waiting are cancelled: a flush
        that already took its turn out of the buffer completes its hand-off.
        The durable inbox retains interrupted turns and their followers for replay.
        """
        waiting_timers = [*self._album_tasks.values(), *self._forward_comment_tasks.values()]
        self._album_tasks.clear()
        self._forward_comment_tasks.clear()
        for task in waiting_timers:
            task.cancel()
        background_tasks = list(self._tasks)
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)

        chats = dict.fromkeys(key[0] for key in self._turns)
        chats.update(dict.fromkeys(self._pending_forward_comments))
        for chat_id in chats:
            if chat_id not in self._failed_chats:
                await self._dispatch(self.flush_chat(chat_id))
        self._turns.clear()
        self._pending_forward_comments.clear()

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
