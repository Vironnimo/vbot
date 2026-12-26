"""Platform-neutral conversation engine for channel adapters.

The engine owns everything about a channel conversation that is not specific to one
messaging platform: per-conversation queueing and worker serialization, neutral command
projection, run trigger/relay, and session routing/metadata. The Channel service keeps
one engine per Channel across adapter restarts and hands it to each adapter it starts;
the running adapter attaches its `ConversationTransport`, and raw platform messages flow
through the engine as opaque values that only that transport converts to canonical
content blocks.

Every reply a conversation is owed (a Run's answer, or a notice for admitted work no
Run took over) is recorded durably before its answer exists and sent at most once, by
this engine or, after it ended, by the Channel's next one.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from core.channels.adapter import (
    ChannelAccessRegistry,
    ConversationFacts,
    ConversationPointerStore,
    ConversationSelection,
    InboundClaim,
    MessageFacts,
    PendingReplyStore,
    QuotedMessageFacts,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBindingRegistry,
    RunButtonClaim,
    parse_bound_run_callback_data,
)
from core.channels.config import ChannelError, telegram_chats_for, with_migrated_telegram_chat
from core.channels.platforms import call_transport
from core.chat.commands import (
    CommandDispatcher,
    CommandExecutionContext,
    CommandOutcome,
    CommandUnavailability,
    PreparedCommand,
)
from core.chat.content_blocks import ContentBlock, TextBlock
from core.runs import (
    RunAdmissionBlockedError,
    WaitingWorkLimitError,
)
from core.secrets.detection import detect_api_keys
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.attachments import AttachmentStore
    from core.automation.automation import TriggerService
    from core.channels.config import ChannelConfig
    from core.extensions.interactions import InteractionEvent
    from core.runs import Run
    from core.sessions import ChatSessionManager

from ._conversation_access import ChannelAccessPolicy
from ._conversation_content import (
    _FAILED_REPLY,
    _format_interaction_note,
    _format_observed_message,
    _interaction_retry_keyboard,
    _media_failure_reply,
    _restore_bound_interaction_event,
    _sender_tag,
)
from ._conversation_replies import ChannelReplies, ChannelRetry
from ._conversation_routing import ChannelSessionRouting
from ._conversation_work import (
    ConversationTransport,
    _QueuedInboundMedia,
    _QueuedInboundMessage,
    _QueuedInternalPrompt,
    _QueuedObservedMessage,
    _QueuedPreparedCommand,
    _QueuedWork,
)
from ._group_attachments import GroupAttachmentKeyError, group_content_has_key
from ._observations import ChannelObservationInbox

_LOGGER = get_logger("channels.engine")

# Sent for admitted work that an ended engine left before any Run took it over.


_BUSY_REPLY = "I'm busy with earlier messages. Please try again shortly."
_GROUP_KEY_REPLY = (
    "A secret was shared in this group. Rotate it and send its replacement privately."
)
_QUOTED_MESSAGE_PREFIX = "[quoted-message]"
_QUOTED_MESSAGE_UNAVAILABLE = "[quoted-message unavailable]"

CHANNEL_WAITING_WORK_LIMIT = 8
BUSY_REPLY_COOLDOWN_SECONDS = 30
BUSY_REPLY_TRACKING_LIMIT = 512

_NEW_SESSION_STARTED_REPLY = (
    "Started a new session. Your previous conversation has been saved and is still available."
)
_SECRET_LEFT_IN_CHAT_REPLY = (
    "{platform} keeps your message with the value in this chat, and vBot cannot remove it "
    "there: delete it yourself."
)
_SECRET_LEFT_IN_GROUP_REPLY = (
    "Everyone in this chat can read the value you sent: delete the message and change the value."
)
_SECRET_REMOVED_FROM_GROUP_REPLY = (
    "vBot removed your message; change the value if someone may have read it."
)
InteractionTriggerStatus = Literal[
    "enqueued",
    "denied",
    "busy",
    "already_handled",
    "unavailable",
]


def _carries_secret_argument(command: PreparedCommand | None) -> bool:
    return (
        command is not None and command.secret_argument and bool((command.argument or "").strip())
    )


class ChannelConversationEngine:
    """Platform-neutral conversation behavior shared by channel adapters."""

    def __init__(
        self,
        config: ChannelConfig,
        trigger_service: TriggerService,
        chat_sessions: ChatSessionManager,
        *,
        command_dispatcher: CommandDispatcher,
        conversation_pointers: ConversationPointerStore,
        pending_replies: PendingReplyStore,
        observation_inbox: ChannelObservationInbox,
        owed_reply_route_lock: asyncio.Lock | None = None,
        attachment_store: AttachmentStore | None = None,
        previous_observations: tuple[asyncio.Task[None], ...] = (),
        run_button_binding_registry: RunButtonBindingRegistry | None = None,
        access_registry: ChannelAccessRegistry | None = None,
        tool_catalog: Callable[[], Sequence[Any]] = tuple,
        telegram_agent_identity: Callable[[str], str | None] | None = None,
        current_engine: Callable[[], ChannelConversationEngine | None] | None = None,
        current_config: Callable[[], ChannelConfig] | None = None,
    ) -> None:
        self._config = config
        # The Channel's engine at call time: a Run queued here can start after a
        # configuration change replaced this engine, and must meet the new rules.
        self._current_engine = current_engine
        self._trigger_service = trigger_service
        self._chat_sessions = chat_sessions
        self._attachment_store = attachment_store
        # The running adapter's transport, and whether its platform connection is
        # up; replies wait for a connected transport.
        self._observation_inbox = observation_inbox
        self._previous_observations = previous_observations
        self._observation_recordings: set[asyncio.Task[bool]] = set()
        self._has_observations = False
        # Names this engine on the replies it records; the Channel's next engine
        # sends the ones it left.
        self._owner = uuid4().hex
        self._started = False
        self._stopped = False
        self._outbound_routes: set[asyncio.Task[RouteFacts]] = set()
        # Relays and deliveries that outlive the call that started them.
        # Durable records of admitted work and the Runs that answer it; stop
        # lets them finish instead of cancelling either write.
        self._command_dispatcher = command_dispatcher
        self._run_button_binding_registry = run_button_binding_registry
        self._access = ChannelAccessPolicy(config, access_registry, tool_catalog)
        self._conversation_pointers = conversation_pointers
        self._routing = ChannelSessionRouting(
            config,
            chat_sessions,
            conversation_pointers,
            telegram_agent_identity=telegram_agent_identity,
        )
        self._replies = ChannelReplies(
            config,
            trigger_service,
            chat_sessions,
            pending_replies=pending_replies,
            owed_reply_route_lock=owed_reply_route_lock or asyncio.Lock(),
            run_button_binding_registry=run_button_binding_registry,
            access=self._access,
            owner=self._owner,
            telegram_origin_agent_matches=self._routing.origin_agent_matches,
            current_config=current_config or (lambda: config),
        )

        # One FIFO and worker per conversation while it has work; an idle
        # conversation retires both and the next item creates them again.
        self._ingress_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._chat_queues: dict[str, deque[_QueuedWork]] = {}
        self._chat_workers: dict[str, asyncio.Task[None]] = {}
        self._busy_reply_times: OrderedDict[str, float] = OrderedDict()
        self._bound_tap_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._retained_run_button_claims: set[str] = set()

    @property
    def config(self) -> ChannelConfig:
        """The Channel configuration this engine serves."""
        return self._config

    @property
    def observation_owner(self) -> str:
        """Identify this engine's inbox rows so startup cannot overtake live FIFO work."""
        return self._owner

    def attach(self, transport: ConversationTransport) -> None:
        """Use ``transport`` for this Channel's platform I/O; replies wait until it connects."""
        self._replies.attach(transport)

    def set_connected(self, connected: bool) -> None:
        """Record whether the attached transport's platform connection is up."""
        self._replies.set_connected(connected)
        if self._started and connected:
            self._replies.start()

    def start(self) -> None:
        """Begin sending the replies the Channel's earlier engines left owed."""
        if self._started or self._stopped:
            return
        self._started = True
        self._replies.start()

    async def ensure_channel_session(self, conversation: ConversationFacts) -> RouteFacts:
        """Ensure an outbound Channel target has its routed Session."""
        if self._stopped:
            raise ChannelError("Channel stopped while preparing an outbound Session")
        route = asyncio.create_task(self._routing.ensure_channel_session(conversation))
        self._outbound_routes.add(route)
        try:
            return await route
        finally:
            self._outbound_routes.discard(route)

    async def existing_channel_route(self, conversation: ConversationFacts) -> RouteFacts | None:
        """Find the current Session for a Note without creating or retargeting it."""
        route, anchored, generation = await self._conversation_pointers.run_async(
            self._routing._route_facts, conversation
        )
        session = await self._routing.existing_session(
            route, anchored=anchored, generation=generation
        )
        if session is None:
            return None
        return replace(route, generation_id=session.generation_id)

    async def migrate_group_conversation(self, old_chat_id: str, new_chat_id: str) -> bool:
        """Preserve the active Session across a platform group-id migration."""
        return await self._routing.migrate_group_conversation(old_chat_id, new_chat_id)

    def adopt_migrated_telegram_chat(self, old_chat_id: str, new_chat_id: str) -> None:
        """Publish a committed id migration into this engine and its shared config readers."""
        updated = with_migrated_telegram_chat(self._config, old_chat_id, new_chat_id)
        self._config.allowed_chat_ids = updated.allowed_chat_ids
        self._config.telegram_grants = updated.telegram_grants

    def should_respond(
        self, conversation: ConversationFacts, gating_texts: Sequence[str | None] = ()
    ) -> bool:
        """Apply configured response eligibility to this conversation."""
        return self._access.should_respond(conversation, gating_texts)

    # -- Inbound entry points ---------------------------------------------------------

    def is_command(self, message_text: str) -> bool:
        """Return whether Chat recognizes text as a live Command without executing it."""
        return self.prepare_command(message_text) is not None

    def prepare_command(self, message_text: str) -> PreparedCommand | None:
        """Let a transport check Command eligibility before choosing text or media."""
        return self._command_dispatcher.prepare(message_text)

    def is_sensitive_input_text(self, text: str) -> bool:
        """Whether an adapter must protect this text as a key or secret argument."""
        return bool(detect_api_keys(text)) or self._text_carries_secret_argument(text)

    async def handle_inbound_text(
        self,
        conversation: ConversationFacts,
        message_text: str,
        *,
        rendered_text: str | None = None,
        raw_message: Any | None = None,
        observed_context: Sequence[tuple[ConversationFacts, str]] = (),
        inbox_claim: InboundClaim | None = None,
    ) -> bool:
        """Gate and admit text with optional bounded context; report admission."""
        conversation = await self._access._snapshot_group_sender(conversation)
        prepared_command = self.prepare_command(message_text)
        if await self._reject_group_keys(
            conversation,
            ((conversation, message_text), (conversation, rendered_text)),
            observed_context,
            command=prepared_command,
        ):
            return False
        if prepared_command is not None:
            # Commands are inherently addressed; group commands are gated by sender
            # authorization instead of response mode. Authorization precedes both
            # availability projection and every command side effect.
            if conversation.kind == "group" and not self._access._command_sender_authorized(
                conversation
            ):
                await self._remove_secret_message(
                    prepared_command, conversation, self._routing._reply_plan_for(conversation)
                )
                _LOGGER.debug(
                    "Channel command denied for member (channel=%s)",
                    self._config.id,
                )
                return False
            reply_plan = self._routing._reply_plan_for(conversation)
            unavailable = self._command_dispatcher.unavailability(
                prepared_command, self._replies.reply_surface(conversation.kind)
            )
            if unavailable is not None:
                reply_plan, removal = await self._remove_secret_message(
                    prepared_command, conversation, reply_plan
                )
                if inbox_claim is not None and not await inbox_claim.settle():
                    return True
                await self._send_command_unavailability(reply_plan, unavailable, removal)
                return True
            if prepared_command.execution_mode == "immediate":
                pending = None
                if inbox_claim is not None:
                    pending = self._replies.owe_admitted(
                        _QueuedPreparedCommand(conversation, prepared_command),
                        reply_plan,
                        inbox_claim,
                    )
                    if not await finish_despite_cancel(pending.recorded):
                        return True
                route, reply_plan = await self._routing._prepare_inbound_route_async(conversation)
                await self._execute_prepared_command(
                    prepared_command,
                    conversation,
                    route,
                    reply_plan,
                    from_ingress=True,
                )
                await self._replies.settle_admitted(pending)
                return True
            if not await self._enqueue_chat_work(
                conversation.chat_id,
                _QueuedPreparedCommand(
                    conversation=conversation,
                    command=prepared_command,
                ),
                inbox_claim,
            ):
                await self._reject_overflow(conversation)
                return False
            return True

        # Hidden link targets are content, never Command arguments or wake words.
        content = rendered_text or message_text
        if not self._access.should_respond(conversation, (message_text,)):
            if self._config.observe_unaddressed and conversation.kind == "group":
                return await self._enqueue_observed_message(
                    conversation,
                    _format_observed_message(conversation, content),
                    inbox_claim=inbox_claim,
                )
            return False

        conversation = await self._admitted_reply_origin(conversation)
        if not await self._enqueue_chat_work(
            conversation.chat_id,
            _QueuedInboundMessage(
                conversation=conversation,
                message=MessageFacts(content=content),
                raw_message=raw_message,
                observed_context=await self._snapshot_observed_context(observed_context),
            ),
            inbox_claim,
        ):
            await self._reject_overflow(conversation)
            return False
        return True

    async def handle_inbound_media(
        self,
        conversation: ConversationFacts,
        raw_messages: tuple[Any, ...],
        *,
        quote_source: Any | None = None,
        companion_text: str | None = None,
        rendered_companion: str | None = None,
        companion_message_id: str | None = None,
        message_ids: tuple[str | None, ...] | None = None,
        observation_body: str | None = None,
        observed_context: Sequence[tuple[ConversationFacts, str]] = (),
        inbox_claim: InboundClaim | None = None,
    ) -> bool:
        """Gate and admit media with optional bounded context; report admission."""
        conversation = await self._access._snapshot_group_sender(conversation)
        normalized_companion = companion_text.strip() if companion_text is not None else None
        if normalized_companion == "":
            normalized_companion = None
        transport = self._replies.require_transport()
        caption_texts = tuple(transport.caption_text(message) for message in raw_messages)
        gating_texts = (
            *((normalized_companion,) if normalized_companion is not None else ()),
            *caption_texts,
        )
        sources = (
            message_ids
            if message_ids is not None
            else (conversation.message_id,) * len(raw_messages)
        )
        companion = replace(
            conversation, message_id=companion_message_id or conversation.message_id
        )
        if await self._reject_group_keys(
            conversation,
            (
                (companion, normalized_companion),
                (companion, rendered_companion),
                *(
                    (replace(conversation, message_id=source), caption)
                    for source, caption in zip(sources, caption_texts, strict=True)
                ),
            ),
            observed_context,
        ):
            return False
        if not self._access.should_respond(conversation, gating_texts):
            if self._config.observe_unaddressed and conversation.kind == "group":
                if observation_body is not None:
                    # An adapter can supply the same one-post summary as its history.
                    # Check this additional text without treating it as a wake word.
                    if await self._reject_group_keys(
                        conversation, (), ((conversation, observation_body),)
                    ):
                        return False
                    return await self._enqueue_observed_message(
                        conversation,
                        _format_observed_message(conversation, observation_body),
                        inbox_claim=inbox_claim,
                    )
                notes = []
                for caption in gating_texts:
                    body = (
                        f"[media] {caption}"
                        if caption is not None and caption != ""
                        else "[media message]"
                    )
                    notes.append(_format_observed_message(conversation, body))
                if notes:
                    return await self._enqueue_observed_message(
                        conversation,
                        notes[0],
                        following_notes=tuple(notes[1:]),
                        inbox_claim=inbox_claim,
                    )
            return False

        conversation = await self._admitted_reply_origin(conversation)
        if not await self._enqueue_chat_work(
            conversation.chat_id,
            _QueuedInboundMedia(
                conversation=conversation,
                messages=tuple(raw_messages),
                message_ids=sources,
                raw_message=quote_source,
                companion_text=rendered_companion.strip()
                if rendered_companion
                else normalized_companion,
                observed_context=await self._snapshot_observed_context(observed_context),
            ),
            inbox_claim,
        ):
            await self._reject_overflow(conversation)
            return False
        return True

    async def _reject_group_keys(
        self,
        conversation: ConversationFacts,
        sources: Sequence[tuple[ConversationFacts, str | None]],
        context: Sequence[tuple[ConversationFacts, str]],
        *,
        command: PreparedCommand | None = None,
    ) -> bool:
        # Actual commands go through secret argument handling at dispatch. Check
        # plain media captions before observation or link rendering can disguise them.
        messages = {
            (facts.chat_id, facts.message_id)
            for facts, text in sources
            if facts.kind == "group"
            and text
            and (
                detect_api_keys(text) if command is not None else self.is_sensitive_input_text(text)
            )
        }
        messages.update(
            (facts.chat_id, facts.message_id)
            for facts, text in context
            if facts.kind == "group" and self.is_sensitive_input_text(text)
        )
        if not messages:
            return False
        if conversation.kind == "group" and _carries_secret_argument(command):
            messages.add((conversation.chat_id, conversation.message_id))
        if not self._stopped:
            plan = self._routing._reply_plan_for(conversation)
            for target, message_id in messages:
                plan = await self._remove_group_key(plan, target, message_id)
            await self._replies.send_ingress(plan, _GROUP_KEY_REPLY)
        return True

    def _text_carries_secret_argument(self, text: str) -> bool:
        return text.lstrip().startswith("/") and _carries_secret_argument(
            self._command_dispatcher.prepare(text)
        )

    async def _remove_group_key(
        self, plan: ReplyPlanFacts, target: str, message_id: str | None
    ) -> ReplyPlanFacts:
        removed = await self._replies.remove_inbound(target, message_id)
        if removed and (target, message_id) == (plan.platform_target, plan.reply_to_message_id):
            return replace(plan, reply_to_message_id=None)
        return plan

    async def _snapshot_observed_context(
        self, context: Sequence[tuple[ConversationFacts, str]]
    ) -> tuple[_QueuedObservedMessage, ...]:
        observed = []
        for conversation, text in context:
            conversation = await self._access._snapshot_group_sender(conversation)
            observed.append(
                _QueuedObservedMessage(
                    conversation=conversation,
                    note=_format_observed_message(conversation, text),
                )
            )
        return tuple(observed)

    async def interrupt_inbound(
        self, conversation: ConversationFacts, claim: InboundClaim, message: str, *, bot_id: int
    ) -> None:
        """Consume an input and durably send its interruption notice to its source."""
        plan = self._routing._reply_plan_for(conversation)
        pending = self._replies.owe_admitted(
            None, plan, claim, recovery_notice=message, recovery_bot_id=bot_id
        )
        if await finish_despite_cancel(pending.recorded):
            self._replies.spawn(self._replies.answer_admitted(pending, plan, message))

    @asynccontextmanager
    async def external_action(
        self, conversation: ConversationFacts, claim: InboundClaim | None, *, bot_id: int | None
    ) -> AsyncIterator[bool]:
        """Admit a button action once and report uncertainty if its handler is interrupted."""
        if claim is None:
            yield True
            return
        plan = self._routing._reply_plan_for(conversation)
        notice = (
            "vBot was interrupted while handling this button. "
            "Check whether the action completed before trying it again."
        )
        pending = self._replies.owe_admitted(
            None, plan, claim, recovery_notice=notice, recovery_bot_id=bot_id
        )
        if not await finish_despite_cancel(pending.recorded):
            yield False
            return
        try:
            yield True
        except BaseException:
            self._replies.spawn(self._replies.answer_admitted(pending, plan, notice))
            raise
        else:
            await self._replies.settle_admitted(pending)

    async def trigger_internal_reply(
        self,
        conversation: ConversationFacts,
        prompt: str,
        *,
        inbox_claim: InboundClaim | None = None,
    ) -> bool:
        """Queue an internal note-driven Run whose reply goes back to the conversation.

        Platform rituals such as Telegram's ``/start`` use this: the prompt is
        persisted as a kernel-internal note (never a visible user message), the model
        acts on it, and its reply is relayed like any other channel answer.
        """
        conversation = await self._access._snapshot_group_sender(conversation)
        if await self._enqueue_chat_work(
            conversation.chat_id,
            _QueuedInternalPrompt(conversation=conversation, prompt=prompt),
            inbox_claim,
        ):
            return True
        await self._reject_overflow(conversation)
        return False

    async def trigger_interaction_reply(
        self,
        conversation: ConversationFacts,
        event: InteractionEvent,
        *,
        inbox_claim: InboundClaim | None = None,
    ) -> InteractionTriggerStatus:
        """Wake the agent from a run-triggering button tap (reserved ``run:`` prefix).

        A ``telegram``-bound tap atomically claims its durable origin, points
        the main Agent's Channel conversation at that Session, and enters the same
        per-chat FIFO as following messages. Telegram groups point only after Run
        admission. Unbound ``run:<payload>`` buttons, sent without
        a Run origin (for example by an Extension), route to the Channel's
        current active Session.
        """
        conversation = await self._access._snapshot_group_sender(conversation)
        if not self._access._command_sender_authorized(conversation):
            _LOGGER.debug(
                "Run-triggering tap denied for member (channel=%s)",
                self._config.id,
            )
            return "denied"

        parsed_binding = parse_bound_run_callback_data(event.data)
        if parsed_binding is None:
            if await self._enqueue_chat_work(
                conversation.chat_id,
                _QueuedInternalPrompt(
                    conversation=conversation,
                    prompt=_format_interaction_note(conversation, event),
                    retry_keyboard=_interaction_retry_keyboard(event),
                ),
                inbox_claim,
            ):
                return "enqueued"
            await self._reject_overflow(conversation)
            return "busy"

        registry = self._run_button_binding_registry
        if registry is None:
            return "unavailable"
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
                admitted = await self._enqueue_chat_work(
                    conversation.chat_id,
                    _QueuedInternalPrompt(
                        conversation=conversation,
                        prompt=_format_interaction_note(conversation, restored_event),
                        route=live_route,
                        binding_id=claim.binding.id,
                        retry_keyboard=_interaction_retry_keyboard(event),
                    ),
                    inbox_claim,
                )
                if admitted:
                    if self._stopped:
                        registry.finish_run_button_claim(self._config.id, binding_id)
                    else:
                        self._retained_run_button_claims.add(binding_id)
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

        await self._reject_overflow(conversation)
        return "busy"

    # -- Queue / workers --------------------------------------------------------------

    def _defer_group_pointer(self, conversation: ConversationFacts) -> bool:
        return conversation.platform == "telegram" and conversation.kind == "group"

    async def _group_origin_point_after_admission(
        self, conversation: ConversationFacts, route: RouteFacts
    ) -> Callable[[], Awaitable[None]] | None:
        if route.agent_id != self._config.agent_id or not self._defer_group_pointer(conversation):
            return None
        anchor = self._routing._derive_session_id(conversation)
        previous = await self._conversation_pointers.run_async(
            self._conversation_pointers.conversation_selection, self._config.id, anchor
        )
        guard = self._origin_start_guard(conversation, route)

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

    async def _admitted_reply_origin(self, conversation: ConversationFacts) -> ConversationFacts:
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

    async def _origin_route(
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

    async def _process_origin(
        self,
        conversation: ConversationFacts,
        origin: RouteFacts,
        reply_plan: ReplyPlanFacts,
        *,
        button: bool = False,
    ) -> RouteFacts | None:
        route = await self._origin_route(conversation, origin, button=button)
        if route is None:
            return None
        try:
            await self._chat_sessions.run_async(
                self._routing._update_session_metadata, route, conversation, reply_plan
            )
        except SessionNotFoundError:
            return None
        return route

    def _origin_start_guard(
        self, conversation: ConversationFacts, origin: RouteFacts
    ) -> Callable[[], None]:
        """Recheck live Channel access if a busy Session puts the Run in its Queue."""

        def check() -> None:
            engine = self if self._current_engine is None else self._current_engine()
            if engine is None or not engine._origin_still_allowed(conversation, origin):
                raise RunAdmissionBlockedError("The Channel's origin route is no longer available")

        return check

    def _origin_still_allowed(self, conversation: ConversationFacts, origin: RouteFacts) -> bool:
        bot_id = conversation.telegram_bot_id
        if self._stopped or (
            bot_id is not None
            and (
                self._replies.telegram_bot_id != bot_id
                or conversation.chat_id not in self._config.allowed_chat_ids
            )
        ):
            return False
        main = origin.agent_id == self._config.agent_id
        if not main and not self._extra_agent_allowed(conversation, origin):
            return False
        require_group_admin = conversation.kind == "group" and (
            not main or conversation.sender_role == "admin"
        )
        return not require_group_admin or self._access.origin_sender_authorized(conversation)

    async def _enqueue_observed_message(
        self,
        conversation: ConversationFacts,
        note: str,
        *,
        following_notes: tuple[str, ...] = (),
        inbox_claim: InboundClaim | None = None,
    ) -> bool:
        if await self._enqueue_chat_work(
            conversation.chat_id,
            _QueuedObservedMessage(
                conversation=conversation, note=note, following_notes=following_notes
            ),
            inbox_claim,
        ):
            return True
        _LOGGER.warning(
            "Observed channel context rejected by queue limit (channel=%s)",
            self._config.id,
        )
        return False

    async def _enqueue_chat_work(
        self, platform_target: str, queued: _QueuedWork, inbox_claim: InboundClaim | None = None
    ) -> bool:
        # Durable admission yields; retain arrival order across those worker hops.
        lock = self._ingress_locks.setdefault(platform_target, asyncio.Lock())
        async with lock:
            return await self._admit_chat_work(platform_target, queued, inbox_claim)

    async def _admit_chat_work(
        self, platform_target: str, queued: _QueuedWork, inbox_claim: InboundClaim | None
    ) -> bool:
        """Admit one channel item before it reaches the per-chat FIFO.

        The Run manager owns the bounded waiting-work accounting. This ingress
        FIFO retains only already-admitted items so it can preserve a channel's
        arrival order and defer media downloads until after admission. Every
        admitted item that expects an answer is recorded as owed at once, so an
        engine that ends before a Run took it over leaves its notice behind.
        """
        if self._stopped:
            return False
        try:
            admission = self._trigger_service.reserve_waiting_work(
                scope=self._waiting_scope(platform_target),
                scope_limit=CHANNEL_WAITING_WORK_LIMIT,
            )
        except WaitingWorkLimitError:
            return False

        # Stop may overtake the context write below. Record the addressed turn's
        # owed answer first so the next engine can still account for its admission.
        pending = (
            None
            if isinstance(queued, _QueuedObservedMessage)
            else self._replies.owe_admitted(
                queued, self._routing._reply_plan_for(queued.conversation), inbox_claim
            )
        )
        if pending is not None and inbox_claim is not None:
            try:
                claimed = await finish_despite_cancel(pending.recorded)
            except BaseException:
                self._trigger_service.release_waiting_work(admission)
                raise
            if not claimed or self._stopped:
                self._trigger_service.release_waiting_work(admission)
                return True
        observations = (
            (queued,)
            if isinstance(queued, _QueuedObservedMessage)
            else queued.observed_context
            if isinstance(queued, (_QueuedInboundMessage, _QueuedInboundMedia))
            else ()
        )
        if observations:
            self._has_observations = True
            recording = asyncio.create_task(
                self._observation_inbox.record(
                    self._owner,
                    self._config,
                    self._routing,
                    observations,
                    inbox_claim if pending is None else None,
                )
            )
            self._observation_recordings.add(recording)
            try:
                observed = await asyncio.shield(recording)
            except Exception:
                self._trigger_service.release_waiting_work(admission)
                await self._replies.settle_admitted(pending)
                raise
            except BaseException:
                self._trigger_service.release_waiting_work(admission)
                raise
            finally:
                if recording.done():
                    self._observation_recordings.discard(recording)
            if not observed or self._stopped:
                self._trigger_service.release_waiting_work(admission)
                return True

        queue = self._chat_queues.get(platform_target)
        if queue is None:
            queue = deque()
            self._chat_queues[platform_target] = queue

        queue.append(replace(queued, admission=admission, pending=pending))

        worker = self._chat_workers.get(platform_target)
        if worker is None or worker.done():
            worker = asyncio.create_task(
                self._run_chat_queue(platform_target, queue),
                name=f"channel:{self._config.id}:chat-queue",
            )
            self._chat_workers[platform_target] = worker
        return True

    async def _run_chat_queue(
        self,
        platform_target: str,
        queue: deque[_QueuedWork],
    ) -> None:
        """Process one conversation's FIFO, then retire with it once it is empty.

        Admission may await durable context recording. Queue append and worker
        selection do not await, nor does the empty check before retirement, so
        later admitted work joins this worker or starts the next one: one worker
        per conversation at a time, in arrival order.
        """
        try:
            for recovery in self._previous_observations:
                await asyncio.shield(recovery)
            while queue:
                queued = queue.popleft()
                try:
                    await self._process_queued_work(queued)
                except Exception as error:
                    _LOGGER.error(
                        "Channel inbound processing failed (channel=%s): %s",
                        self._config.id,
                        error,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    if queued.pending is not None and not queued.pending.taken:
                        await self._replies.answer_admitted(
                            queued.pending,
                            self._routing._reply_plan_for(queued.conversation),
                            _FAILED_REPLY,
                        )
                finally:
                    self._trigger_service.release_waiting_work(queued.admission)
                # Handled without a Run taking the item over: its notice is not owed.
                # A cancelled worker leaves it owed for the Channel's next engine.
                await self._replies.settle_admitted(queued.pending)
                if isinstance(queued, _QueuedInternalPrompt) and queued.binding_id is not None:
                    self._finish_run_button_claim(queued.binding_id)
        finally:
            if self._chat_workers.get(platform_target) is asyncio.current_task():
                self._chat_workers.pop(platform_target, None)
                # A worker that ended abnormally leaves its items to the next one.
                if not queue and self._chat_queues.get(platform_target) is queue:
                    self._chat_queues.pop(platform_target, None)

    async def _process_queued_work(self, queued: _QueuedWork) -> None:
        if isinstance(queued, (_QueuedPreparedCommand, _QueuedInternalPrompt)):
            await self._replies.wait_for_turns(queued.conversation.chat_id)
        if isinstance(queued, (_QueuedInboundMessage, _QueuedInboundMedia)):
            # Bounded history belongs to the addressed turn, not independent work
            # that could fill its capacity budget before the turn itself is admitted.
            for observed in queued.observed_context:
                await self._process_queued_observed_message(observed)
        if isinstance(queued, _QueuedObservedMessage):
            await self._process_queued_observed_message(queued)
            return
        if isinstance(queued, _QueuedPreparedCommand):
            # Serialized commands re-resolve at processing time like every other
            # queued item: an earlier navigation may have changed the active Session.
            self._trigger_service.release_waiting_work(queued.admission)
            route, reply_plan = await self._routing._prepare_inbound_route_async(
                queued.conversation
            )
            await self._execute_prepared_command(
                queued.command,
                queued.conversation,
                route,
                reply_plan,
                from_ingress=False,
            )
            return
        if isinstance(queued, _QueuedInboundMedia):
            await self._process_queued_media(queued)
            return
        if isinstance(queued, _QueuedInternalPrompt):
            if queued.route is None:
                route, reply_plan = await self._routing._prepare_inbound_route_async(
                    queued.conversation
                )
                after_admitted = None
            else:
                reply_plan = self._routing._reply_plan_for(queued.conversation)
                origin_route = await self._process_origin(
                    queued.conversation, queued.route, reply_plan, button=True
                )
                if origin_route is None:
                    await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
                    return
                route = origin_route
                after_admitted = await self._group_origin_point_after_admission(
                    queued.conversation, route
                )
            await self._replies.trigger_and_relay(
                route,
                reply_plan,
                queued.prompt,
                conversation=queued.conversation,
                internal=True,
                waiting_work_admission=queued.admission,
                pending=queued.pending,
                origin_bot_id=queued.conversation.telegram_bot_id if queued.route else None,
                start_guard=(
                    self._origin_start_guard(queued.conversation, route)
                    if queued.route is not None and queued.conversation.platform == "telegram"
                    else None
                ),
                after_admitted=after_admitted,
            )
            return
        await self._process_queued_message(queued)

    async def _process_queued_observed_message(self, queued: _QueuedObservedMessage) -> None:
        self._trigger_service.release_waiting_work(queued.admission)
        await self._observation_inbox.prepare(queued.delivery_id, self._routing)
        await self._observation_inbox.deliver(queued.delivery_id)

    async def _process_queued_message(self, queued: _QueuedInboundMessage) -> None:
        # Prepared commands have their own queued-work type; only plain messages
        # reach this path, so processing goes straight to trigger/relay.
        route, reply_plan = await self._message_route(queued.conversation)
        if route is None:
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        await self._relay_inbound(queued, route, reply_plan, queued.message.content)

    async def _relay_inbound(
        self,
        queued: _QueuedInboundMessage | _QueuedInboundMedia,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        content: str | list[ContentBlock],
    ) -> None:
        if queued.conversation.kind == "group" and queued.raw_message is not None:
            try:
                transport = await self._replies.ready_transport(reply_plan.platform_target)
                quoted = await call_transport(
                    self._config, transport.build_quoted_message, queued.raw_message
                )
                if (
                    quoted is not None
                    and quoted.content
                    and await group_content_has_key(
                        quoted.content, self._attachment_store, self._text_carries_secret_argument
                    )
                ):
                    raise GroupAttachmentKeyError(quoted.message_id)
            except GroupAttachmentKeyError as error:
                reply_plan = await self._remove_group_key(
                    reply_plan, queued.conversation.chat_id, error.message_id
                )
                await self._replies.answer_admitted(queued.pending, reply_plan, _GROUP_KEY_REPLY)
                return
            except Exception as error:
                _LOGGER.warning(
                    "Channel quoted attachment processing failed (channel=%s): %s",
                    self._config.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                quoted = QuotedMessageFacts(
                    user_id=None,
                    user_display_name=None,
                    content=None,
                )
            if quoted is not None:
                if isinstance(content, str):
                    content = [TextBlock(type="text", text=content)]
                content.extend(await self._quoted_blocks(queued.conversation, quoted))

        if queued.conversation.reply_origin is not None and not await self._origin_route(
            queued.conversation, route, button=False
        ):
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        await self._replies.trigger_and_relay(
            route,
            reply_plan,
            content,
            conversation=queued.conversation,
            sender=self._access._sender_for(queued.conversation),
            waiting_work_admission=queued.admission,
            pending=queued.pending,
            origin_bot_id=(
                queued.conversation.telegram_bot_id if queued.conversation.reply_origin else None
            ),
            start_guard=(
                self._origin_start_guard(queued.conversation, route)
                if queued.conversation.reply_origin is not None
                else None
            ),
        )

    async def _message_route(
        self, conversation: ConversationFacts
    ) -> tuple[RouteFacts | None, ReplyPlanFacts]:
        origin = conversation.reply_origin
        if origin is None:
            return await self._routing._prepare_inbound_route_async(conversation)
        reply_plan = self._routing._reply_plan_for(conversation)
        return await self._process_origin(conversation, origin, reply_plan), reply_plan

    async def _quoted_blocks(
        self,
        conversation: ConversationFacts,
        quoted: QuotedMessageFacts,
    ) -> list[ContentBlock]:
        if quoted.content is None or quoted.user_id is None:
            return [TextBlock(type="text", text=_QUOTED_MESSAGE_UNAVAILABLE)]

        quoted_conversation = await self._access._snapshot_group_sender(
            replace(
                conversation,
                user_id=quoted.user_id,
                user_display_name=quoted.user_display_name,
                sender_role=None,
                message_id=None,
                mentioned_bot=False,
                is_reply_to_bot=False,
            )
        )
        quoted_sender = self._access._sender_for(quoted_conversation)
        if quoted_sender is None:
            raise AssertionError("quoted group message must have a sender")
        return [
            TextBlock(
                type="text",
                text=f"{_QUOTED_MESSAGE_PREFIX} {_sender_tag(quoted_sender)}:",
            ),
            *quoted.content,
        ]

    async def _process_queued_media(self, queued: _QueuedInboundMedia) -> None:
        route, reply_plan = await self._message_route(queued.conversation)
        if route is None:
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        # Per-message handling: one failing album item must not drop its siblings,
        # and every failure produces user-visible feedback instead of silence.
        content_blocks: list[ContentBlock] = []
        if queued.companion_text is not None:
            content_blocks.append(TextBlock(type="text", text=queued.companion_text))
        failure_replies: list[str] = []
        rejected = False
        for message, source in zip(queued.messages, queued.message_ids, strict=True):
            try:
                transport = await self._replies.ready_transport(reply_plan.platform_target)
                blocks = await call_transport(self._config, transport.build_media_blocks, message)
                if queued.conversation.kind == "group" and await group_content_has_key(
                    blocks, self._attachment_store, self._text_carries_secret_argument
                ):
                    raise GroupAttachmentKeyError(source)
                content_blocks.extend(blocks)
            except GroupAttachmentKeyError:
                rejected = True
                reply_plan = await self._remove_group_key(
                    reply_plan, queued.conversation.chat_id, source
                )
            except Exception as error:
                _LOGGER.warning(
                    "Channel inbound media processing failed (channel=%s): %s",
                    self._config.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                failure_replies.append(_media_failure_reply(error))

        if rejected:
            await self._replies.answer_admitted(queued.pending, reply_plan, _GROUP_KEY_REPLY)
            return

        for reply in dict.fromkeys(failure_replies):
            await self._replies.send(reply_plan, reply)

        if not content_blocks:
            return
        await self._relay_inbound(queued, route, reply_plan, content_blocks)

    # -- Trigger / relay --------------------------------------------------------------

    def retry_target(self, address: SessionAddress, run_id: str) -> ChannelRetry | None:
        """Check the same live sender and Agent grants as an origin-bound turn."""
        retry = self._replies.retry_target(address, run_id)
        if (
            retry is None
            or self._chat_queues.get(retry.plan.platform_target)
            or not self._origin_still_allowed(retry.conversation, retry.route)
        ):
            return None
        return retry

    async def relay_run(
        self, run: Run, reply_plan: ReplyPlanFacts, *, reply_origin: RouteFacts | None = None
    ) -> None:
        """Relay a background Run through the durable Channel reply lifecycle."""
        await self._replies.relay(
            run,
            reply_plan,
            background=True,
            reply_origin=reply_origin,
            origin_bot_id=self._replies.telegram_bot_id if reply_origin else None,
        )

    # -- Owed replies -----------------------------------------------------------------

    # -- Sending ----------------------------------------------------------------------

    def _waiting_scope(self, platform_target: str) -> str:
        return f"{self._config.id}:{platform_target}"

    async def _reject_overflow(self, conversation: ConversationFacts) -> None:
        """Log one rejected inbound item and send a throttled busy reply."""
        _LOGGER.warning(
            "Channel inbound work rejected by queue limit (channel=%s)",
            self._config.id,
        )
        if self._stopped or not self._should_send_busy_reply(conversation.chat_id):
            return
        await self._replies.send_ingress(self._routing._reply_plan_for(conversation), _BUSY_REPLY)

    def _should_send_busy_reply(self, platform_target: str) -> bool:
        now = time.monotonic()
        last_reply_at = self._busy_reply_times.get(platform_target)
        if last_reply_at is not None and now - last_reply_at < BUSY_REPLY_COOLDOWN_SECONDS:
            self._busy_reply_times.move_to_end(platform_target)
            return False

        self._busy_reply_times[platform_target] = now
        self._busy_reply_times.move_to_end(platform_target)
        if len(self._busy_reply_times) > BUSY_REPLY_TRACKING_LIMIT:
            self._busy_reply_times.popitem(last=False)
        return True

    # -- Slash Commands --------------------------------------------------------------

    async def _send_command_unavailability(
        self,
        reply_plan: ReplyPlanFacts,
        unavailable: CommandUnavailability,
        removal: str | None = None,
    ) -> None:
        if unavailable.conversation == "group":
            text = f"The {unavailable.command} command is not available in group chats."
        else:
            text = (
                f"The {unavailable.command} command is not available through "
                f"{self._replies.platform_display_name()}."
            )
        if removal is not None:
            text = f"{text} {removal}"
        await self._replies.send_ingress(reply_plan, text)

    async def _remove_secret_message(
        self,
        prepared: PreparedCommand,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
    ) -> tuple[ReplyPlanFacts, str | None]:
        """Remove a message whose Command argument can hold a Secret value.

        Returns the reply plan to answer with (no longer referencing a removed
        message) and what to tell the user about the message, if anything.
        """
        if not _carries_secret_argument(prepared):
            return reply_plan, None
        removed = await self._replies.remove_inbound(
            reply_plan.platform_target, conversation.message_id
        )
        if removed:
            plan = replace(reply_plan, reply_to_message_id=None)
            if conversation.kind == "group":
                return plan, _SECRET_REMOVED_FROM_GROUP_REPLY
            return plan, None
        platform = self._replies.platform_display_name()
        if conversation.kind == "group":
            return reply_plan, _SECRET_LEFT_IN_GROUP_REPLY
        return reply_plan, _SECRET_LEFT_IN_CHAT_REPLY.format(platform=platform)

    async def _execute_prepared_command(
        self,
        prepared: PreparedCommand,
        conversation: ConversationFacts,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        *,
        from_ingress: bool,
    ) -> None:
        """Run a Command and project its outcome.

        From the adapter's inbound handling (``from_ingress``) replies do not wait
        for a connection and Command Runs relay in the background.
        """
        send = self._replies.send_ingress if from_ingress else self._replies.send
        reply_plan, removal = await self._remove_secret_message(prepared, conversation, reply_plan)
        context = CommandExecutionContext(
            agent_id=route.agent_id,
            session_id=route.session_id,
            project_id=None,
            reply_surface=self._replies.reply_surface(
                conversation.kind, reply_plan, message_id=conversation.message_id
            ),
            sender=self._access._sender_for(conversation),
        )
        try:
            if prepared.execution_mode == "serialized":
                async with self._replies.activity(reply_plan):
                    outcome = await self._command_dispatcher.execute(prepared, context)
            else:
                outcome = await self._command_dispatcher.execute(prepared, context)
            if removal is not None and outcome.feedback is not None:
                feedback = replace(outcome.feedback, text=f"{outcome.feedback.text} {removal}")
                outcome = replace(outcome, feedback=feedback)
            await self._project_command_outcome(
                outcome,
                conversation,
                reply_plan,
                from_ingress=from_ingress,
            )
        except Exception as error:
            self._log_command_failure(prepared.name, route, reply_plan, error)
            await send(
                reply_plan, _FAILED_REPLY if removal is None else f"{_FAILED_REPLY} {removal}"
            )

    async def _project_command_outcome(
        self,
        outcome: CommandOutcome,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
        *,
        from_ingress: bool,
    ) -> None:
        send = self._replies.send_ingress if from_ingress else self._replies.send
        continued = False
        navigation = outcome.navigation
        if navigation is not None and navigation.kind in {"continue_in_session", "new_session"}:
            if navigation.agent_id != self._config.agent_id or navigation.project_id is not None:
                raise ValueError(
                    "Channel continuation navigation must stay on its configured Agent"
                )
            if navigation.kind == "new_session":
                # The conversation's next message creates the Session (``/new``).
                await self._routing._move_to_new_session_async(conversation)
            else:
                route = RouteFacts(agent_id=navigation.agent_id, session_id=navigation.session_id)
                await self._routing._apply_continuation_navigation_async(
                    route,
                    conversation,
                    reply_plan,
                )
            await send(reply_plan, _NEW_SESSION_STARTED_REPLY)
            continued = True

        if not continued and outcome.feedback is not None and outcome.feedback.text.strip():
            await send(reply_plan, outcome.feedback.text)
        for command_run in outcome.runs:
            if from_ingress:
                self._replies.spawn(self._replies.relay(command_run.run, reply_plan))
            else:
                await self._replies.relay(command_run.run, reply_plan, detached=True)

    def _log_command_failure(
        self,
        command_name: str,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        error: Exception,
    ) -> None:
        _LOGGER.error(
            "Channel command failed (command=%s channel=%s agent=%s): %s",
            command_name,
            reply_plan.channel_id,
            route.agent_id,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    # -- Lifecycle --------------------------------------------------------------------

    def _finish_run_button_claim(self, binding_id: str) -> None:
        if binding_id not in self._retained_run_button_claims:
            return
        self._retained_run_button_claims.remove(binding_id)
        registry = self._run_button_binding_registry
        assert registry is not None
        registry.finish_run_button_claim(self._config.id, binding_id)

    async def stop(self) -> None:
        """End this engine: cancel its workers and relays, keeping every owed reply.

        Queued items release their admission. What the engine still owed (the
        answers of Runs it relayed, and notices for admitted work no Run took
        over) stays recorded for the Channel's next engine.
        """
        self._stopped = True
        if self._outbound_routes:
            await asyncio.gather(*self._outbound_routes, return_exceptions=True)
        workers = list(self._chat_workers.values())
        self._chat_workers.clear()
        for queue in self._chat_queues.values():
            while queue:
                self._trigger_service.release_waiting_work(queue.popleft().admission)
        self._chat_queues.clear()
        self._busy_reply_times.clear()
        tasks = [*workers, *self._replies.begin_stop()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self._replies.finish_stop()
        finally:
            for binding_id in tuple(self._retained_run_button_claims):
                self._finish_run_button_claim(binding_id)
        if self._observation_recordings:
            await asyncio.gather(*self._observation_recordings)
            self._observation_recordings.clear()
        # Preserve routes before config changes clear pointers or reassign the Agent.
        # This never takes a Session write lease, which shutdown's active Run holds.
        if self._has_observations:
            await self._observation_inbox.freeze(self._owner, self._routing)

    async def recover_observations(self) -> None:
        """Finish this ended engine's Notes after stop returned."""
        await self._observation_inbox.recover(self._owner)


__all__ = ["ChannelConversationEngine", "ConversationTransport"]
