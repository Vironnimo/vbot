"""Access and navigation for exact-origin replies and bound Run buttons."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Literal
from weakref import WeakValueDictionary

from core.channels.adapter import (
    ConversationFacts,
    ConversationPointerStore,
    ConversationSelection,
    InboundClaim,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBindingRegistry,
    RunButtonClaim,
)
from core.channels.config import telegram_chats_for
from core.runs import RunAdmissionBlockedError
from core.sessions import SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.channels.config import ChannelConfig
    from core.extensions.interactions import InteractionEvent
    from core.sessions import ChatSessionManager

from ._conversation_access import ChannelAccessPolicy
from ._conversation_content import (
    _format_interaction_note,
    _interaction_retry_keyboard,
    _restore_bound_interaction_event,
)
from ._conversation_replies import ChannelReplies
from ._conversation_routing import ChannelSessionRouting
from ._conversation_work import (
    _QueuedInternalPrompt,
    _QueuedWork,
)

_LOGGER = get_logger("channels.engine")

InteractionTriggerStatus = Literal[
    "enqueued",
    "denied",
    "busy",
    "already_handled",
    "unavailable",
]


class ConversationOrigins:
    def __init__(
        self,
        config: ChannelConfig,
        access: ChannelAccessPolicy,
        routing: ChannelSessionRouting,
        replies: ChannelReplies,
        conversation_pointers: ConversationPointerStore,
        chat_sessions: ChatSessionManager,
        current_origin_allowed: Callable[[ConversationFacts, RouteFacts], bool],
    ) -> None:
        self._config = config
        self._access = access
        self._routing = routing
        self._replies = replies
        self._conversation_pointers = conversation_pointers
        self._chat_sessions = chat_sessions
        self._current_origin_allowed = current_origin_allowed
        self._bound_tap_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def admit_bound_tap(
        self,
        conversation: ConversationFacts,
        event: InteractionEvent,
        parsed_binding: tuple[str, int],
        registry: RunButtonBindingRegistry,
        inbox_claim: InboundClaim | None,
        enqueue: Callable[[str, _QueuedWork, InboundClaim | None], Awaitable[bool]],
    ) -> InteractionTriggerStatus:
        # Bindings share an anchor, including DM scopes that span platform chats.
        # Hold ownership through compensation so an older aborted tap cannot undo
        # a later admitted tap to the same Session. Waiters retain the lock; the
        # weak index retires idle anchors without splitting a waiting cohort.
        anchor = self._routing._derive_session_id(conversation)
        lock = self._bound_tap_locks.get(anchor)
        if lock is None:
            lock = asyncio.Lock()
            self._bound_tap_locks[anchor] = lock
        async with lock:
            binding_id, button_index = parsed_binding
            claim: RunButtonClaim | None = None
            pointed = False
            previous: ConversationSelection = (None, None)
            terminal = False
            admitted = False

            def claim_binding() -> None:
                nonlocal claim
                bot_scope = (
                    {"bot_id": conversation.telegram_bot_id}
                    if conversation.telegram_bot_id is not None
                    else {}
                )
                claim = registry.claim_run_button_binding(
                    self._config.id,
                    binding_id,
                    platform_target=conversation.chat_id,
                    thread_id=conversation.thread_id,
                    delivery_key=inbox_claim.key if inbox_claim is not None else None,
                    **bot_scope,
                )

            def point_at_origin(origin: RouteFacts) -> None:
                nonlocal pointed, previous
                if not self._routing.origin_agent_matches_now(origin):
                    return
                previous = self._routing._point_conversation_at_session(
                    conversation, origin.session_id, generation_id=origin.generation_id
                )
                pointed = True

            async def rollback() -> None:
                assert claim is not None and claim.binding is not None
                binding = claim.binding
                try:
                    if pointed:
                        await self._conversation_pointers.run_async(
                            self._routing._restore_conversation_pointer,
                            conversation,
                            previous,
                            expected_session_id=binding.origin_session_id,
                        )
                finally:
                    await registry.run_async(
                        registry.restore_run_button_binding, self._config.id, binding.id
                    )

            try:
                # Each step runs on its own database's pool and keeps its
                # compensation state inside the worker: cancellation waits for a
                # started step to settle, but deliberately does not return its result.
                await registry.run_async(claim_binding)
                assert claim is not None
                if claim.status == "consumed":
                    return "already_handled"
                if claim.status != "claimed" or claim.binding is None:
                    return "unavailable"
                route = RouteFacts(
                    claim.binding.origin_agent_id or self._config.agent_id,
                    claim.binding.origin_session_id,
                    claim.binding.origin_generation_id,
                    agent_identity=claim.binding.origin_agent_identity,
                )
                foreign_agent = route.agent_id != self._config.agent_id
                if foreign_agent and not self._extra_agent_allowed(conversation, route):
                    return "denied"
                restored_event = _restore_bound_interaction_event(
                    claim.binding, event, button_index
                )
                live_route = await self._routing.live_origin(route)
                if restored_event is None or live_route is None:
                    terminal = True
                    return "unavailable"
                if not self._access.origin_sender_authorized(conversation):
                    return "denied"
                if not foreign_agent and not self._defer_group_pointer(conversation):
                    await self._conversation_pointers.run_async(point_at_origin, live_route)
                    if not pointed:
                        terminal = True
                        return "unavailable"
                admitted = await enqueue(
                    conversation.chat_id,
                    _QueuedInternalPrompt(
                        conversation=conversation,
                        prompt=_format_interaction_note(
                            conversation, restored_event, wire_event=event
                        ),
                        route=live_route,
                        binding_id=claim.binding.id,
                        retry_keyboard=_interaction_retry_keyboard(event),
                    ),
                    inbox_claim,
                )
                if admitted:
                    return "enqueued"
            finally:
                try:
                    if (
                        not admitted
                        and not terminal
                        and claim is not None
                        and claim.status == "claimed"
                    ):
                        await settle_before_cancelling(rollback())
                finally:
                    if not admitted and claim is not None and claim.status == "claimed":
                        registry.finish_run_button_claim(self._config.id, binding_id)

        return "busy"

    def _defer_group_pointer(self, conversation: ConversationFacts) -> bool:
        return conversation.platform == "telegram" and conversation.kind == "group"

    async def group_origin_point_after_admission(
        self, conversation: ConversationFacts, route: RouteFacts
    ) -> Callable[[], Awaitable[None]] | None:
        if route.agent_id != self._config.agent_id or not self._defer_group_pointer(conversation):
            return None
        anchor = self._routing._derive_session_id(conversation)
        previous = await self._conversation_pointers.run_async(
            self._conversation_pointers.conversation_selection, self._config.id, anchor
        )
        guard = self.origin_start_guard(conversation, route)

        def point() -> None:
            try:
                guard()
            except RunAdmissionBlockedError:
                return
            if not self._routing.origin_agent_matches_now(route):
                return
            self._routing._point_conversation_at_session(
                conversation,
                route.session_id,
                expected_previous=previous,
                generation_id=route.generation_id,
            )

        async def after_admitted() -> None:
            await self._conversation_pointers.run_async(point)

        return after_admitted

    def _extra_agent_allowed(self, conversation: ConversationFacts, route: RouteFacts) -> bool:
        return conversation.platform == "telegram" and conversation.chat_id in telegram_chats_for(
            self._config, route.agent_id
        )

    async def _reply_origin_authorized(self, conversation: ConversationFacts) -> bool:
        route = conversation.reply_origin
        assert route is not None
        if route.agent_id != self._config.agent_id:
            return self._extra_agent_allowed(
                conversation, route
            ) and self._access.origin_sender_authorized(conversation)
        if self._access.origin_sender_authorized(conversation):
            return True
        active, _anchored, generation = await self._conversation_pointers.run_async(
            self._routing._route_facts, conversation
        )
        return route.session_id == active.session_id and generation in (None, route.generation_id)

    async def admitted_reply_origin(self, conversation: ConversationFacts) -> ConversationFacts:
        """Keep a reply's exact origin while it may route there, else route it normally.

        A reply the origin cannot take (another sender's Session, a revoked grant, a
        replaced Agent) reaches the conversation's active Session, as before origins.
        """
        route = conversation.reply_origin
        if route is None or (
            await self._reply_origin_authorized(conversation)
            and await self._routing.origin_agent_matches(route)
        ):
            return conversation
        return replace(conversation, reply_origin=None)

    async def origin_route(
        self,
        conversation: ConversationFacts,
        origin: RouteFacts,
        *,
        button: bool,
    ) -> RouteFacts | None:
        bot_id = conversation.telegram_bot_id
        if bot_id is not None and (
            self._replies.telegram_bot_id != bot_id
            or conversation.chat_id not in self._config.allowed_chat_ids
        ):
            return None
        if button:
            if not self._access.origin_sender_authorized(conversation):
                return None
            if origin.agent_id != self._config.agent_id and not self._extra_agent_allowed(
                conversation, origin
            ):
                return None
        elif not await self._reply_origin_authorized(conversation):
            return None
        return await self._routing.live_origin(origin)

    async def process_origin(
        self,
        conversation: ConversationFacts,
        origin: RouteFacts,
        reply_plan: ReplyPlanFacts,
        *,
        button: bool = False,
    ) -> RouteFacts | None:
        route = await self.origin_route(conversation, origin, button=button)
        if route is None:
            return None
        try:
            await self._chat_sessions.run_async(
                self._routing._update_session_metadata, route, conversation, reply_plan
            )
        except SessionNotFoundError:
            return None
        return route

    def origin_start_guard(
        self, conversation: ConversationFacts, origin: RouteFacts
    ) -> Callable[[], None]:
        """Recheck live Channel access if a busy Session puts the Run in its Queue."""

        def check() -> None:
            if not self._current_origin_allowed(conversation, origin):
                raise RunAdmissionBlockedError("The Channel's origin route is no longer available")

        return check

    def origin_still_allowed(self, conversation: ConversationFacts, origin: RouteFacts) -> bool:
        bot_id = conversation.telegram_bot_id
        if bot_id is not None and (
            self._replies.telegram_bot_id != bot_id
            or conversation.chat_id not in self._config.allowed_chat_ids
        ):
            return False
        main = origin.agent_id == self._config.agent_id
        if not main and not self._extra_agent_allowed(conversation, origin):
            return False
        require_group_admin = conversation.kind == "group" and (
            not main or conversation.sender_role == "admin"
        )
        return not require_group_admin or self._access.origin_sender_authorized(conversation)
