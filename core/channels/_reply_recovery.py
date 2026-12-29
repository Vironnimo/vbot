"""Recover Channel replies from their durable routes, Run history and tap bindings."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from core.channels.adapter import (
    PendingReply,
    PendingReplyStore,
    RouteFacts,
    RunButtonBindingRegistry,
)
from core.database import DatabaseUnavailableError
from core.utils.logging import get_logger
from core.utils.retry import sleep_for_retry

if TYPE_CHECKING:
    from core.extensions.interactions import InteractionButton
    from core.sessions import ChatSessionManager
from ._conversation_content import (
    _INTERRUPTED_REPLY,
    RunReply,
    _retry_buttons,
)
from ._conversation_routing import _session_address

_LOGGER = get_logger("channels.engine")


class ReplyRecovery:
    def __init__(
        self,
        channel_id: str,
        chat_sessions: ChatSessionManager,
        pending_replies: PendingReplyStore,
        owed_reply_route_lock: asyncio.Lock,
        run_button_binding_registry: RunButtonBindingRegistry | None,
    ) -> None:
        self._channel_id = channel_id
        self._chat_sessions = chat_sessions
        self._pending_replies = pending_replies
        self._owed_reply_route_lock = owed_reply_route_lock
        self._run_button_binding_registry = run_button_binding_registry

    async def take(self, owner: str, platform_target: str | None) -> list[PendingReply] | None:
        attempt = 0
        while True:
            try:
                replies, dropped = await self._pending_replies.run_async(
                    self._pending_replies.take_pending_replies,
                    self._channel_id,
                    owner,
                    platform_target,
                )
                break
            except DatabaseUnavailableError, OSError:
                # A healthy transport may never reconnect to start another scan.
                if attempt == 0:
                    _LOGGER.warning("Channel reply recovery delayed (channel=%s)", self._channel_id)
                await sleep_for_retry(min(attempt, 6))
                attempt += 1
            except Exception as error:
                _LOGGER.error(
                    "Channel owed replies unavailable (channel=%s): %s",
                    self._channel_id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                return None
        if attempt:
            _LOGGER.info("Channel reply recovery resumed (channel=%s)", self._channel_id)
        if dropped:
            _LOGGER.warning(
                "Channel replies dropped: a send was in flight when vBot stopped, or they "
                "were owed too long (channel=%s count=%d)",
                self._channel_id,
                dropped,
            )
        return replies

    async def history_reply(
        self,
        route: RouteFacts | None,
        run_id: str | None,
        *,
        reply_id: str | None,
        fallback: str | None = _INTERRUPTED_REPLY,
        retry_unavailable: bool = False,
        status: str = "interrupted",
        reason: str | None = None,
    ) -> str | None:
        """Project exact Run history; observed live output is the unavailable-history fallback.

        None when the Run ended with the silent answer.
        """
        if run_id is None:
            return fallback
        try:
            async with self._owed_reply_route_lock:
                # A reply may have waited through an Agent rename in another
                # Channel's unchanged engine. Read its journaled address now.
                if reply_id is not None:
                    route = await self._pending_replies.owed_run_reply_route(
                        self._channel_id, reply_id
                    )
                if route is None:
                    return fallback
                session = await self._chat_sessions.get_async(
                    _session_address(route.agent_id, route.session_id)
                )
                if route.generation_id not in (None, session.generation_id):
                    return fallback
                messages = await session.load_run_messages_async(run_id)
        except Exception as error:
            if retry_unavailable and isinstance(error, (DatabaseUnavailableError, OSError)):
                raise
            _LOGGER.warning(
                "Channel reply history unavailable (channel=%s run=%s): %s",
                self._channel_id,
                run_id,
                error,
            )
            return fallback
        if not messages:
            # A standalone in-memory Run has no Session history. A storage
            # failure may also have prevented any of its output from persisting.
            return fallback
        projection = RunReply()
        for message in messages:
            if message.role == "assistant":
                projection.observe_output(message.to_dict())
            elif message.role == "user":
                projection.observe_input()
            elif message.role == "compaction_checkpoint":
                projection.observe_compaction()
            elif message.role == "run_summary" and message.run_id == run_id:
                status, reason = message.status or status, message.completion_reason
        # Without a summary use the known live outcome, or interruption when
        # the process that ran it is gone.
        return projection.settle(status, reason)

    async def restore_keyboard(self, reply: PendingReply) -> list[list[InteractionButton]] | None:
        registry = self._run_button_binding_registry
        restored = reply.binding_id is None
        if registry is not None and reply.binding_id is not None:
            try:
                restored = await registry.run_async(
                    registry.restore_run_button_binding, self._channel_id, reply.binding_id
                )
            except Exception as error:
                _LOGGER.warning(
                    "Run-button binding not restored (channel=%s): %s",
                    self._channel_id,
                    error,
                )
        return _retry_buttons(reply.retry_keyboard, reply.binding_id) if restored else None
