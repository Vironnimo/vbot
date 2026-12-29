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
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from weakref import WeakValueDictionary

from core.channels.adapter import (
    ChannelAccessRegistry,
    ConversationFacts,
    ConversationPointerStore,
    InboundClaim,
    MessageFacts,
    PendingReplyStore,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBindingRegistry,
    parse_bound_run_callback_data,
)
from core.channels.config import ChannelError, with_migrated_telegram_chat
from core.chat.commands import (
    CommandDispatcher,
    PreparedCommand,
)
from core.runs import WaitingWorkLimitError
from core.secrets.detection import detect_api_keys
from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel

if TYPE_CHECKING:
    from core.attachments import AttachmentStore
    from core.automation.automation import TriggerService
    from core.channels.config import ChannelConfig
    from core.extensions.interactions import InteractionEvent
    from core.runs import Run
    from core.sessions import ChatSessionManager

from ._conversation_access import ChannelAccessPolicy
from ._conversation_commands import _NEW_SESSION_STARTED_REPLY as _NEW_SESSION_STARTED_REPLY
from ._conversation_commands import ConversationCommands, _carries_secret_argument
from ._conversation_content import (
    _FAILED_REPLY,
    _format_interaction_note,
    _format_observed_message,
    _interaction_retry_keyboard,
)
from ._conversation_inputs import _GROUP_KEY_REPLY, ConversationInputs
from ._conversation_origins import ConversationOrigins
from ._conversation_origins import InteractionTriggerStatus as InteractionTriggerStatus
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
from ._observations import ChannelObservationInbox

_LOGGER = get_logger("channels.engine")

_BUSY_REPLY = "I'm busy with earlier messages. Please try again shortly."
CHANNEL_WAITING_WORK_LIMIT = 8
BUSY_REPLY_COOLDOWN_SECONDS = 30
BUSY_REPLY_TRACKING_LIMIT = 512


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

        self._commands = ConversationCommands(
            config, command_dispatcher, self._access, self._routing, self._replies
        )
        self._origins = ConversationOrigins(
            config,
            self._access,
            self._routing,
            self._replies,
            conversation_pointers,
            chat_sessions,
            self._current_origin_allowed,
        )
        self._inputs = ConversationInputs(
            config,
            self._access,
            self._routing,
            self._replies,
            self._origins,
            self._commands,
            attachment_store,
        )
        # One FIFO and worker per conversation while it has work; an idle
        # conversation retires both and the next item creates them again.
        self._ingress_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._chat_queues: dict[str, deque[_QueuedWork]] = {}
        self._chat_workers: dict[str, asyncio.Task[None]] = {}
        self._busy_reply_times: OrderedDict[str, float] = OrderedDict()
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
        return bool(detect_api_keys(text)) or self._commands.text_carries_secret_argument(text)

    async def reject_forwarded_secret(
        self, conversation: ConversationFacts, text: str, inbox_claim: InboundClaim | None = None
    ) -> bool:
        """Protect a forwarded Secret argument before quoting or joining it to media."""
        command = self.prepare_command(text)
        if command is None or not _carries_secret_argument(command):
            return False
        plan, removal = await self._commands._remove_secret_message(
            command, conversation, self._routing._reply_plan_for(conversation)
        )
        if inbox_claim is None or await inbox_claim.settle():
            notice = "vBot ignored a forwarded command containing a secret."
            await self._replies.send_ingress(plan, f"{notice} {removal}" if removal else notice)
        return True

    async def handle_inbound_text(
        self,
        conversation: ConversationFacts,
        message_text: str,
        *,
        allow_commands: bool = True,
        rendered_text: str | None = None,
        raw_message: Any | None = None,
        observed_context: Sequence[tuple[ConversationFacts, str]] = (),
        inbox_claim: InboundClaim | None = None,
    ) -> bool:
        """Gate and admit text with optional bounded context; report admission."""
        conversation = await self._access._snapshot_group_sender(conversation)
        prepared_command = self.prepare_command(message_text) if allow_commands else None
        if await self._reject_group_keys(
            conversation,
            ((conversation, message_text), (conversation, rendered_text)),
            observed_context,
            command=prepared_command,
        ):
            return False
        if prepared_command is not None:
            work = await self._commands.admit(conversation, prepared_command, inbox_claim)
            if isinstance(work, bool):
                return work
            if not await self._enqueue_chat_work(conversation.chat_id, work, inbox_claim):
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

        conversation = await self._origins.admitted_reply_origin(conversation)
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
        render_observed_caption: Callable[[Any, str | None], str | None] | None = None,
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
                # Preserve attribution without letting a quoted name wake the bot.
                if render_observed_caption is not None:
                    caption_texts = tuple(
                        render_observed_caption(message, caption)
                        for message, caption in zip(raw_messages, caption_texts, strict=True)
                    )
                    if await self._reject_group_keys(
                        conversation,
                        tuple(
                            (replace(conversation, message_id=source), caption)
                            for source, caption in zip(sources, caption_texts, strict=True)
                        ),
                        (),
                    ):
                        return False
                notes = []
                if normalized_companion:
                    notes.append(
                        _format_observed_message(
                            conversation, f"[media] {rendered_companion or normalized_companion}"
                        )
                    )
                for caption in caption_texts:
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

        conversation = await self._origins.admitted_reply_origin(conversation)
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
                plan = await self._inputs.remove_group_key(plan, target, message_id)
            await self._replies.send_ingress(plan, _GROUP_KEY_REPLY)
        return True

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
        self,
        conversation: ConversationFacts,
        claim: InboundClaim,
        message: str,
        *,
        bot_id: int | None,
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
        outcome = await self._origins.admit_bound_tap(
            conversation, event, parsed_binding, registry, inbox_claim, self._enqueue_chat_work
        )
        if outcome == "enqueued":
            binding_id, _ = parsed_binding
            if self._stopped:
                registry.finish_run_button_claim(self._config.id, binding_id)
            else:
                self._retained_run_button_claims.add(binding_id)
        elif outcome == "busy":
            await self._reject_overflow(conversation)
        return outcome

    def _current_origin_allowed(self, conversation: ConversationFacts, origin: RouteFacts) -> bool:
        engine = self if self._current_engine is None else self._current_engine()
        return (
            engine is not None
            and not engine._stopped
            and engine._origins.origin_still_allowed(conversation, origin)
        )

    # -- Queue / workers --------------------------------------------------------------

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
            await self._commands.execute_prepared_command(
                queued.command,
                queued.conversation,
                route,
                reply_plan,
                from_ingress=False,
            )
            return
        if isinstance(queued, _QueuedInboundMedia):
            await self._inputs.process_queued_media(queued)
            return
        if isinstance(queued, _QueuedInternalPrompt):
            if queued.route is None:
                route, reply_plan = await self._routing._prepare_inbound_route_async(
                    queued.conversation
                )
                after_admitted = None
            else:
                reply_plan = self._routing._reply_plan_for(queued.conversation)
                origin_route = await self._origins.process_origin(
                    queued.conversation, queued.route, reply_plan, button=True
                )
                if origin_route is None:
                    await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
                    return
                route = origin_route
                after_admitted = await self._origins.group_origin_point_after_admission(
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
                    self._origins.origin_start_guard(queued.conversation, route)
                    if queued.route is not None and queued.conversation.platform == "telegram"
                    else None
                ),
                after_admitted=after_admitted,
            )
            return
        await self._inputs.process_queued_message(queued)

    async def _process_queued_observed_message(self, queued: _QueuedObservedMessage) -> None:
        self._trigger_service.release_waiting_work(queued.admission)
        await self._observation_inbox.prepare(queued.delivery_id, self._routing)
        await self._observation_inbox.deliver(queued.delivery_id)

    # -- Trigger / relay --------------------------------------------------------------

    def retry_target(self, address: SessionAddress, run_id: str) -> ChannelRetry | None:
        """Check the same live sender and Agent grants as an origin-bound turn."""
        retry = self._replies.retry_target(address, run_id)
        if (
            retry is None
            or self._stopped
            or self._chat_queues.get(retry.plan.platform_target)
            or not self._origins.origin_still_allowed(retry.conversation, retry.route)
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
