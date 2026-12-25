"""Durable Channel answers and their transport lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4
from weakref import WeakKeyDictionary

from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS
from core.channels.adapter import (
    ConversationFacts,
    InboundClaim,
    PendingReply,
    PendingReplyStore,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBindingRegistry,
    owed_reply_attempt,
)
from core.channels.config import ChannelError, telegram_chats_for
from core.channels.platforms import call_transport
from core.chat import combine_tool_denials
from core.chat.content_blocks import ContentBlock
from core.chat.messages import MessageSender, ReplySurface
from core.database import DatabaseUnavailableError
from core.extensions._callbacks import invoke_isolated_handler
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    COMPACTION_COMPLETED_EVENT,
    USER_MESSAGE_EVENT,
    RunAdmissionBlockedError,
    RunCancelledError,
    RunKind,
    RunStatus,
    WaitingWorkAdmission,
)
from core.utils.logging import get_logger
from core.utils.retry import MAX_RETRIES, compute_retry_delay, retry_async, sleep_for_retry
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.automation import TriggerService
    from core.channels.config import ChannelConfig
    from core.extensions.interactions import InteractionButton
    from core.runs import QueuedRunItem, Run
    from core.sessions import ChatSessionManager, SessionAddress
from ._conversation_access import ChannelAccessPolicy
from ._conversation_content import (
    _CANCELLED_REPLY,
    _FAILED_REPLY,
    _INTERRUPTED_REPLY,
    RunReply,
    _retry_buttons,
)
from ._conversation_routing import _session_address
from ._conversation_work import (
    ConversationTransport,
    _PendingItem,
    _QueuedInternalPrompt,
    _QueuedWork,
)

_UNANSWERED_MESSAGE_REPLY = (
    "Sorry, I was interrupted before I could answer your last message. Please send it again."
)
_UNANSWERED_MESSAGES_REPLY = (
    "Sorry, I was interrupted before I could answer your last messages. Please send them again."
)
_UNANSWERED_TAP_ONLY_REPLY = (
    "Sorry, I was interrupted before I could act on your button tap. Please tap it again."
)
_UNANSWERED_TAP_UNAVAILABLE_REPLY = (
    "Sorry, I was interrupted before I could act on your button tap. Please send the request again."
)

_LOGGER = get_logger("channels.engine")
_retry_sleep = asyncio.sleep
_APPROVAL_REPLY = (
    "This task is waiting for approval. Open the pending approval requests in vBot "
    "to allow or reject it."
)

# A Run's persisted surface deliberately omits its delivery address. Keep a
# bounded set of failed turns while the engine that admitted them is alive.
_MAX_RETRY_TARGETS = 256


@dataclass(frozen=True)
class ChannelRetry:
    replies: ChannelReplies
    route: RouteFacts
    generation_id: str
    conversation: ConversationFacts
    plan: ReplyPlanFacts
    surface: ReplySurface
    tool_denial_resolver: Callable[[str], str | None] | None
    transport_epoch: object


class ChannelReplies:
    """Own transport connection, owed answers, relay tasks and at-most-once delivery."""

    def __init__(
        self,
        config: ChannelConfig,
        trigger_service: TriggerService,
        chat_sessions: ChatSessionManager,
        *,
        pending_replies: PendingReplyStore,
        owed_reply_route_lock: asyncio.Lock,
        run_button_binding_registry: RunButtonBindingRegistry | None,
        access: ChannelAccessPolicy,
        owner: str,
        telegram_origin_agent_matches: Callable[[RouteFacts], Awaitable[bool]],
        current_config: Callable[[], ChannelConfig],
    ) -> None:
        self._config = config
        self._trigger_service = trigger_service
        self._chat_sessions = chat_sessions
        self._pending_replies = pending_replies
        self._owed_reply_route_lock = owed_reply_route_lock
        self._run_button_binding_registry = run_button_binding_registry
        self._access = access
        self._owner = owner
        self._telegram_origin_agent_matches = telegram_origin_agent_matches
        self._current_config = current_config
        self._transport: ConversationTransport | None = None
        self._transport_epoch = object()
        self._retry_targets: dict[str, ChannelRetry] = {}
        self._connected = False
        self._connection_changed = asyncio.Event()
        self._recovered_targets: set[str | None] = set()
        self._stopped = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._turns: dict[str, set[asyncio.Task[Any]]] = {}
        self._waiting: dict[asyncio.Task[Any], QueuedRunItem] = {}
        # One Run can accept many messages before answering. Keep one relay per
        # destination for its lifetime, including a late waiter after completion.
        self._destinations: WeakKeyDictionary[Run, set[tuple[str, str | None]]] = (
            WeakKeyDictionary()
        )
        self._live_retries: WeakKeyDictionary[Run, ChannelRetry] = WeakKeyDictionary()
        self._recordings: set[asyncio.Task[bool]] = set()

    def attach(self, transport: ConversationTransport) -> None:
        self._transport_epoch = object()
        self._transport = transport
        self.set_connected(False)

    def set_connected(self, connected: bool) -> None:
        self._connected = connected and self._transport is not None and not self._stopped
        self._connection_changed.set()
        self._connection_changed = asyncio.Event()

    def start(self) -> None:
        target = None
        if self._config.platform == "whatsapp":
            target = getattr(self._transport, "reply_target", None)
            if not self._connected or target is None:
                return
        if target not in self._recovered_targets:
            self._recovered_targets.add(target)
            self.spawn(self._resume_pending_replies(target))

    def begin_stop(self) -> tuple[asyncio.Task[Any], ...]:
        self._stopped = True
        self._retry_targets.clear()
        # Withdraw before preparation or the Session lock can complete. A Steer
        # already committing needs its waiter even if the future just resolved.
        for task, item in tuple(self._waiting.items()):
            if not item.steering_commit.locked():
                item.future.cancel()
            if item.future.done() and (
                item.future.cancelled() or item.future.exception() is not None
            ):
                del self._waiting[task]
        self.set_connected(False)
        return tuple(self._tasks.difference(self._waiting))

    async def finish_stop(self) -> None:
        # Chat acknowledges a successful append before yielding after this lock.
        # A failed or deferred append still leaves the admission unanswered.
        for item in tuple(self._waiting.values()):
            if not item.future.done():
                async with item.steering_commit:
                    item.future.cancel()
        if self._waiting:
            await asyncio.gather(*self._waiting, return_exceptions=True)
        if self._recordings:
            await asyncio.gather(*self._recordings, return_exceptions=True)

    async def trigger_and_relay(
        self,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        content: str | list[ContentBlock],
        *,
        conversation: ConversationFacts,
        sender: MessageSender | None = None,
        internal: bool = False,
        waiting_work_admission: WaitingWorkAdmission | None,
        pending: _PendingItem | None = None,
        origin_bot_id: int | None = None,
        start_guard: Callable[[], None] | None = None,
        after_admitted: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        tool_denial_resolver = self._access._tool_access_for(conversation)
        tool_access_kwargs: dict[str, Any] = {}
        if tool_denial_resolver is not None:
            tool_access_kwargs["tool_denial_resolver"] = tool_denial_resolver
        if route.generation_id is not None:
            tool_access_kwargs["expected_session_generation_id"] = route.generation_id
        if start_guard is not None:
            tool_access_kwargs["start_guard"] = start_guard
        if route.agent_identity is not None:
            tool_access_kwargs["prepare_guard"] = partial(self._verify_telegram_origin_agent, route)
        reply_surface = self.reply_surface(
            conversation.kind, reply_plan, message_id=conversation.message_id
        )
        transport_epoch = self._transport_epoch

        async def follow(run: Run) -> None:
            if run.expected_session_generation_id:
                await self._remember_failure(
                    run,
                    ChannelRetry(
                        self,
                        route,
                        run.expected_session_generation_id,
                        conversation,
                        reply_plan,
                        reply_surface,
                        tool_denial_resolver,
                        transport_epoch,
                    ),
                )
            await self.relay(
                run,
                reply_plan,
                pending,
                reply_origin=route if origin_bot_id is not None else None,
                origin_bot_id=origin_bot_id,
                after_admitted=after_admitted,
                detached=True,
            )

        async def refused(error: Exception) -> None:
            if not isinstance(error, (RunAdmissionBlockedError, RunCancelledError)):
                _LOGGER.error(
                    "Channel trigger run failed (channel=%s agent=%s): %s",
                    reply_plan.channel_id,
                    route.agent_id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
            text = _CANCELLED_REPLY if isinstance(error, RunCancelledError) else _FAILED_REPLY
            await self.answer_admitted(pending, reply_plan, text)

        async def wait_for_delivery(delivery: asyncio.Future[Run]) -> None:
            try:
                run = await delivery
            except asyncio.CancelledError:
                if self._stopped:
                    raise
                # A removed Queue item cancels its future, not the conversation.
                await self.answer_admitted(pending, reply_plan, _CANCELLED_REPLY)
            except Exception as error:
                if not self._stopped:
                    await refused(error)
            else:
                await follow(run)

        try:
            if internal:
                run = await self._trigger_service.trigger_run(
                    route.agent_id,
                    content,
                    route.session_id,
                    internal=True,
                    reply_surface=reply_surface,
                    run_kind=RunKind.CHANNEL,
                    **tool_access_kwargs,
                    waiting_work_admission=waiting_work_admission,
                )
                if after_admitted is not None:
                    await run.wait_admitted()
            else:
                item = await self._trigger_service.submit_channel_message(
                    route.agent_id,
                    content,
                    route.session_id,
                    sender=sender,
                    reply_surface=reply_surface,
                    **tool_access_kwargs,
                    waiting_work_admission=waiting_work_admission,
                )
                delivery = item.future
                if not delivery.done():
                    # The Queue owns capacity now. Keep the admission owed until
                    # the Run that actually took this message is known.
                    if pending is not None:
                        pending.taken = True
                    if not self.spawn(
                        wait_for_delivery(delivery), turn=reply_plan.platform_target, delivery=item
                    ):
                        delivery.cancel()
                    return
                if delivery.cancelled():
                    raise RunCancelledError("queued Run removed")
                run = delivery.result()
        except Exception as error:
            await refused(error)
            return
        await follow(run)

    async def _remember_failure(self, run: Run, retry: ChannelRetry) -> None:
        run_id = run.id
        previous = self._live_retries.get(run)
        if previous is not None:
            retry = replace(
                retry,
                tool_denial_resolver=combine_tool_denials(
                    previous.tool_denial_resolver, retry.tool_denial_resolver
                ),
            )
        self._live_retries[run] = retry

        async def remember(status: RunStatus) -> None:
            if status in (RunStatus.FAILED, RunStatus.INTERRUPTED) and not self._stopped:
                self._retry_targets[run_id] = self._live_retries[run]
                if len(self._retry_targets) > _MAX_RETRY_TARGETS:
                    self._retry_targets.pop(next(iter(self._retry_targets)))

        if run.status == RunStatus.RUNNING:
            if previous is None:
                run.add_completion_observer(remember)
        else:
            await remember(run.status)

    def retry_target(self, address: SessionAddress, run_id: str) -> ChannelRetry | None:
        retry = self._retry_targets.get(run_id)
        if retry is None or self._stopped or self._transport is None:
            return None
        route, target = retry.route, retry.plan.platform_target
        if address != _session_address(route.agent_id, route.session_id):
            return None
        try:
            if not self._config.enabled or self._current_config() != self._config:
                return None
        except ChannelError:
            return None
        if not self._is_connected(self._transport, target):
            return None
        if self._config.platform == "telegram":
            bot_id = retry.conversation.telegram_bot_id
            if bot_id is None or not self._telegram_destination_allowed(target, route, bot_id):
                return None
        elif retry.transport_epoch is not self._transport_epoch:
            # There is no common account identity across replacement adapters.
            return None
        return retry

    async def retry_run(
        self, retry: ChannelRetry, *, run_id: str, message: str, start_guard: Callable[[], None]
    ) -> Run:
        route = retry.route
        run = await self._trigger_service.trigger_run(
            route.agent_id,
            message,
            route.session_id,
            internal=True,
            run_kind=RunKind.CHANNEL,
            retry_of=run_id,
            reply_surface=retry.surface,
            expected_session_generation_id=retry.generation_id,
            tool_denial_resolver=retry.tool_denial_resolver,
            start_guard=start_guard,
            prepare_guard=partial(self._verify_telegram_origin_agent, route)
            if route.agent_identity is not None
            else None,
        )

        async def record_retry() -> bool:
            # A competing turn can still win the admission transaction. A
            # rejected retry owes no answer, even a generic failure notice.
            await run.wait_admitted()
            self._retry_targets.pop(run_id, None)
            await self._remember_failure(run, retry)
            bot_id = retry.conversation.telegram_bot_id
            origin = route if bot_id is not None else None
            await self.relay(
                run, retry.plan, reply_origin=origin, origin_bot_id=bot_id, detached=True
            )
            return not self._stopped

        # A disconnected requester or stopping engine must not lose the
        # admitted answer between committing the Run and recording the debt.
        task = asyncio.create_task(record_retry(), name=f"channel:{self._config.id}:retry")
        self._recordings.add(task)
        task.add_done_callback(self._recordings.discard)
        await settle_before_cancelling(task)
        return run

    async def _verify_telegram_origin_agent(self, route: RouteFacts) -> None:
        if not await self._telegram_origin_agent_matches(route):
            raise RunAdmissionBlockedError("The Channel's origin Agent is no longer available")

    async def answer_admitted(
        self, pending: _PendingItem | None, reply_plan: ReplyPlanFacts, text: str
    ) -> None:
        """Send the reply an admitted item gets without a Run, in place of its owed record."""
        reply_id: str | None = None
        if pending is not None:
            pending.taken = True
            if await asyncio.shield(pending.recorded):
                reply_id = pending.reply_id
        await self._deliver(
            (reply_id,),
            reply_plan,
            text,
            recovery_bot_id=pending.recovery_bot_id if pending else None,
        )

    def _first_relay(self, run: Run, plan: ReplyPlanFacts) -> bool:
        destinations = self._destinations.setdefault(run, set())
        destination = (plan.platform_target, plan.thread_id)
        if destination in destinations:
            return False
        destinations.add(destination)
        return True

    async def relay(
        self,
        run: Run,
        reply_plan: ReplyPlanFacts,
        pending: _PendingItem | None = None,
        *,
        reply_origin: RouteFacts | None = None,
        origin_bot_id: int | None = None,
        after_admitted: Callable[[], Awaitable[None]] | None = None,
        background: bool = False,
        detached: bool = False,
    ) -> None:
        """Record the answer before letting the conversation accept further input."""
        if not self._first_relay(run, reply_plan):
            if pending is not None:
                pending.taken = True
                await settle_before_cancelling(self._settle_notice(pending))
            if background:
                with contextlib.suppress(Exception):
                    await run.wait()
            return
        reply_id = await self._owe_run_reply(
            run, reply_plan, pending, reply_origin=reply_origin, origin_bot_id=origin_bot_id
        )
        # A failed promotion can leave the admitted input durably owed.
        # Claim and settle that record for the live answer so a restart
        # cannot also ask the chat to repeat an already answered request.
        admission_id = None
        if reply_id is None and pending is not None and await pending.recorded:
            admission_id = pending.reply_id
        if after_admitted is not None:
            try:
                await after_admitted()
            except Exception:
                _LOGGER.error(
                    "Channel continuation could not be recorded (channel=%s)",
                    self._config.id,
                    exc_info=True,
                )
        work = self._relay_recorded(
            run,
            reply_plan,
            reply_id,
            reply_origin,
            origin_bot_id,
            admission_id=admission_id,
            background=background,
        )
        if detached:
            self.spawn(work, turn=reply_plan.platform_target)
        else:
            await work

    async def _relay_recorded(
        self,
        run: Run,
        reply_plan: ReplyPlanFacts,
        reply_id: str | None,
        reply_origin: RouteFacts | None,
        origin_bot_id: int | None,
        *,
        admission_id: str | None = None,
        background: bool = False,
    ) -> None:
        reply = await self._await_run_reply(
            run, reply_plan, reply_id=reply_id, origin=reply_origin, bot_id=origin_bot_id
        )
        delivery = self._deliver(
            (reply_id or admission_id,),
            reply_plan,
            reply,
            run_answer=reply_id is not None,
            recovery_bot_id=origin_bot_id,
            reply_origin=reply_origin,
        )

        if not background:
            await delivery
        elif not self.spawn(delivery):
            _LOGGER.debug(
                "Channel engine ended before a background reply; its next engine sends it "
                "(channel=%s run=%s)",
                self._config.id,
                run.id,
            )

    async def _await_run_reply(
        self,
        run: Run,
        reply_plan: ReplyPlanFacts,
        *,
        reply_id: str | None,
        origin: RouteFacts | None,
        bot_id: int | None,
    ) -> str | None:
        """Follow the Run to its end, then project its complete durable history."""
        projection = RunReply()

        async def can_notify() -> bool:
            sender = origin
            if sender is not None and sender.agent_identity is not None:
                sender = await self._refresh_telegram_reply_origin(sender, reply_id)
                if sender is None:
                    return False
            return self._telegram_destination_allowed(reply_plan.platform_target, sender, bot_id)

        activity = (
            self.activity(reply_plan)
            if self._telegram_destination_allowed(reply_plan.platform_target, origin, bot_id)
            else contextlib.nullcontext()
        )
        async with activity, self._approval_notices(run, reply_plan, can_notify):
            async for event in run.subscribe():
                if event.type == ASSISTANT_OUTPUT_EVENT:
                    projection.observe_output(event.payload.get("message"))
                elif event.type == USER_MESSAGE_EVENT:
                    projection.observe_input()
                elif event.type == COMPACTION_COMPLETED_EVENT:
                    projection.observe_compaction()
            # Replay is bounded, and a lagging subscription may end before the
            # Run does. Neither can decide which parts of its answer survived.
            with contextlib.suppress(Exception):
                await run.wait()
        status, reason = run.status.value, run.cancel_reason
        return await self._history_reply(
            RouteFacts(agent_id=run.agent_id, session_id=run.session_id),
            run.id,
            reply_id=reply_id,
            fallback=projection.settle(status, reason),
            status=status,
            reason=reason,
        )

    @contextlib.asynccontextmanager
    async def _approval_notices(
        self, run: Run, reply_plan: ReplyPlanFacts, can_notify: Callable[[], Awaitable[bool]]
    ) -> AsyncIterator[None]:
        async def notify() -> None:
            async with contextlib.aclosing(run.watch_approvals()) as requests:
                async for request_id in requests:
                    await self.ready_transport(reply_plan.platform_target)
                    if await can_notify() and run.claim_approval_notice(request_id):
                        await self.send_ingress(reply_plan, _APPROVAL_REPLY)

        task = asyncio.create_task(notify())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _history_reply(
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
                        self._config.id, reply_id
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
                self._config.id,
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

    def owe_admitted(
        self,
        queued: _QueuedWork | None,
        reply_plan: ReplyPlanFacts,
        inbox_claim: InboundClaim | None = None,
        *,
        recovery_notice: str | None = None,
        recovery_bot_id: int | None = None,
    ) -> _PendingItem:
        """Record durably that an admitted item is owed an answer, without blocking ingress."""
        reply = PendingReply(
            id=uuid4().hex,
            reply_plan=reply_plan,
            owner=self._owner,
            created_at=utc_now_timestamp(),
            binding_id=queued.binding_id if isinstance(queued, _QueuedInternalPrompt) else None,
            recovery_notice=recovery_notice,
            recovery_bot_id=recovery_bot_id,
            retry_keyboard=(
                queued.retry_keyboard if isinstance(queued, _QueuedInternalPrompt) else None
            ),
        )
        recorded = self._record_reply(reply, inbox_claim=inbox_claim)
        return _PendingItem(
            reply_id=reply.id,
            created_at=reply.created_at,
            recorded=recorded,
            recovery_bot_id=recovery_bot_id,
        )

    async def _owe_run_reply(
        self,
        run: Run,
        reply_plan: ReplyPlanFacts,
        pending: _PendingItem | None,
        *,
        reply_origin: RouteFacts | None = None,
        origin_bot_id: int | None = None,
    ) -> str | None:
        """Record the Run's answer as owed; an admitted item's notice becomes that answer."""
        reply_id = uuid4().hex
        created_at = utc_now_timestamp()
        if pending is not None:
            pending.taken = True
            reply_id, created_at = pending.reply_id, pending.created_at
        reply = PendingReply(
            id=reply_id,
            reply_plan=reply_plan,
            owner=self._owner,
            created_at=created_at,
            route=reply_origin or RouteFacts(agent_id=run.agent_id, session_id=run.session_id),
            run_id=run.id,
            recovery_bot_id=origin_bot_id,
            recovery_token_env_var=self._config.token_env_var
            if reply_origin is not None and origin_bot_id is None
            else None,
        )
        recorded = self._record_reply(
            reply,
            after=pending.recorded if pending else None,
            generation_id=run.expected_session_generation_id,
        )
        return reply_id if await asyncio.shield(recorded) else None

    def _record_reply(
        self,
        reply: PendingReply,
        *,
        after: asyncio.Task[bool] | None = None,
        generation_id: str | None = None,
        inbox_claim: InboundClaim | None = None,
    ) -> asyncio.Task[bool]:
        """Keep admission and Run writes ordered and alive until stop drains them."""

        async def record() -> bool:
            if inbox_claim is not None:
                # A write failure leaves the delivery replayable. Do not start its
                # worker or fall back to a live-only reply as ordinary relays can.
                return await self._pending_replies.run_async(
                    self._pending_replies.owe_reply, self._config.id, reply, inbox_claim=inbox_claim
                )
            if after is not None and not await after:
                return False
            scope = (
                self._owed_reply_route_lock
                if reply.run_id is not None
                else contextlib.nullcontext()
            )
            async with scope:
                return await self._owe(reply, generation_id)

        recorded = asyncio.create_task(record(), name=f"channel:{self._config.id}:owe-reply")
        self._recordings.add(recorded)
        recorded.add_done_callback(self._recordings.discard)
        return recorded

    async def _owe(self, reply: PendingReply, generation_id: str | None) -> bool:
        try:
            if generation_id is not None:
                # A late relay of a finished Run can still hold its pre-rename address.
                address = await self._chat_sessions.run_async(
                    self._chat_sessions.generation_address, generation_id
                )
                if address is None or address.project_id is not None:
                    return False
                reply = replace(
                    reply,
                    route=replace(
                        reply.route or RouteFacts(address.agent_id, address.session_id),
                        agent_id=address.agent_id,
                        session_id=address.session_id,
                    ),
                )
            await self._pending_replies.run_async(
                self._pending_replies.owe_reply, self._config.id, reply
            )
        except Exception as error:
            # The reply is still sent while this engine runs, only not after it ends.
            _LOGGER.warning(
                "Channel reply not recorded (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
            return False
        return True

    async def settle_admitted(self, pending: _PendingItem | None) -> None:
        if pending is None or pending.taken:
            return
        await self._settle_notice(pending)

    async def _settle_notice(self, pending: _PendingItem) -> None:
        if await asyncio.shield(pending.recorded):
            await self._update_pending(self._pending_replies.settle_reply, pending.reply_id)

    async def _resume_pending_replies(self, platform_target: str | None) -> None:
        """Send the replies the Channel's earlier engines left owed, each at most once."""
        try:
            replies, dropped = await self._pending_replies.run_async(
                self._pending_replies.take_pending_replies,
                self._config.id,
                self._owner,
                platform_target,
            )
        except Exception as error:
            self._recovered_targets.discard(platform_target)
            _LOGGER.error(
                "Channel owed replies unavailable (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
            return
        if dropped:
            _LOGGER.warning(
                "Channel replies dropped: a send was in flight when vBot stopped, or they "
                "were owed too long (channel=%s count=%d)",
                self._config.id,
                dropped,
            )
        unanswered: dict[tuple[str, str | None], list[PendingReply]] = {}
        for reply in replies:
            if reply.run_id is None:
                plan = reply.reply_plan
                unanswered.setdefault((plan.platform_target, plan.thread_id), []).append(reply)
            else:
                self.spawn(self._resume_run_reply(reply))
        for group in unanswered.values():
            self.spawn(self._resume_unanswered(group))

    async def _resume_run_reply(self, reply: PendingReply) -> None:
        run_id = reply.run_id
        assert run_id is not None
        if reply.retry_at:
            delay = (datetime.fromisoformat(reply.retry_at) - datetime.now(UTC)).total_seconds()
            if delay > 0:
                await _retry_sleep(delay)
        origin = reply.route if self._config.platform == "telegram" else None
        if (
            origin is not None
            and origin.agent_identity is None
            and reply.recovery_bot_id is None
            and origin.agent_id == self._config.agent_id
        ):
            # Ordinary main-Agent answers have no exact Telegram origin.
            origin = None
        if (
            reply.recovery_token_env_var is not None
            and reply.recovery_token_env_var != self._config.token_env_var
        ) or not self._telegram_destination_allowed(
            reply.reply_plan.platform_target,
            origin,
            reply.recovery_bot_id if self._connected else None,
        ):
            await self._update_pending(self._pending_replies.settle_reply, reply.id)
            return
        run = self._trigger_service.running_run(run_id)
        if run is not None:
            if not self._first_relay(run, reply.reply_plan):
                await self._update_pending(self._pending_replies.settle_reply, reply.id)
                return
            text = await self._await_run_reply(
                run,
                reply.reply_plan,
                reply_id=reply.id,
                origin=origin,
                bot_id=reply.recovery_bot_id,
            )
        else:
            attempt = 0
            while True:
                try:
                    text = await self._history_reply(
                        reply.route,
                        run_id,
                        reply_id=reply.id,
                        retry_unavailable=True,
                    )
                    break
                except DatabaseUnavailableError, OSError:
                    if attempt == 0:
                        _LOGGER.warning("Channel answer waits for Run history (run=%s)", run_id)
                    delay, _ = compute_retry_delay(min(attempt, 6))
                    await _retry_sleep(delay)
                    attempt += 1
        await self._deliver(
            (reply.id,),
            reply.reply_plan,
            text,
            run_answer=True,
            attempt=MAX_RETRIES if reply.retry_at else 0,
            recovery_bot_id=reply.recovery_bot_id,
            reply_origin=origin,
        )

    async def _resume_unanswered(self, replies: list[PendingReply]) -> None:
        """Reissue each interrupted tap's keyboard; group ordinary messages into one notice."""
        messages = []
        registry = self._run_button_binding_registry
        for reply in replies:
            if reply.recovery_notice is not None:
                await self._deliver(
                    (reply.id,),
                    reply.reply_plan,
                    reply.recovery_notice,
                    recovery_bot_id=reply.recovery_bot_id,
                )
                continue
            if reply.binding_id is None and reply.retry_keyboard is None:
                messages.append(reply)
                continue
            restored = reply.binding_id is None
            if registry is not None and reply.binding_id is not None:
                try:
                    restored = await registry.run_async(
                        registry.restore_run_button_binding, self._config.id, reply.binding_id
                    )
                except Exception as error:
                    _LOGGER.warning(
                        "Run-button binding not restored (channel=%s): %s",
                        self._config.id,
                        error,
                    )
            buttons = _retry_buttons(reply.retry_keyboard, reply.binding_id) if restored else None
            # Telegram removed the accepted keyboard. Releasing its binding alone
            # cannot make it usable; each retry message carries its own keyboard.
            text = _UNANSWERED_TAP_ONLY_REPLY if buttons else _UNANSWERED_TAP_UNAVAILABLE_REPLY
            await self._deliver((reply.id,), reply.reply_plan, text, buttons=buttons)
        if messages:
            text = _UNANSWERED_MESSAGE_REPLY if len(messages) == 1 else _UNANSWERED_MESSAGES_REPLY
            await self._deliver(
                tuple(reply.id for reply in messages), messages[-1].reply_plan, text
            )

    async def _update_pending(self, update: Any, reply_id: str, *args: Any) -> bool:
        try:
            await self._pending_replies.run_async(update, self._config.id, reply_id, *args)
        except Exception as error:
            _LOGGER.warning(
                "Channel owed reply not updated (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
            return False
        return True

    async def _claim(self, reply_ids: tuple[str | None, ...]) -> tuple[str, ...] | None:
        """Claim the recorded replies for one send; None when none of them is still owed."""
        recorded = tuple(reply_id for reply_id in reply_ids if reply_id is not None)
        if not recorded:
            return ()
        for attempt in range(3):
            claimed: list[str] = []
            try:
                for reply_id in recorded:
                    task = asyncio.create_task(
                        self._pending_replies.run_async(
                            self._pending_replies.claim_reply, self._config.id, reply_id
                        )
                    )
                    try:
                        acquired = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        # Even a cancelled worker call may have committed. No send has started.
                        if await finish_despite_cancel(task):
                            claimed.append(reply_id)
                        for acquired_id in claimed:
                            await finish_despite_cancel(
                                self._update_pending(
                                    self._pending_replies.release_reply, acquired_id
                                )
                            )
                        raise
                    if acquired:
                        claimed.append(reply_id)
            except Exception:
                # No transport send began. Release the known claims of a
                # grouped notice so the retry can claim the whole group again.
                await settle_before_cancelling(self._release_claims(tuple(claimed)))
                if attempt == 2:
                    raise
                _LOGGER.debug(
                    "Channel reply claim failed; retrying (channel=%s attempt=%d)",
                    self._config.id,
                    attempt + 1,
                    exc_info=True,
                )
                await sleep_for_retry(attempt)
            else:
                # Gone: deleted/reset Channel, or replies already claimed or sent.
                return tuple(claimed) if claimed else None
        raise AssertionError("claim retry did not settle")

    async def _refresh_telegram_reply_origin(
        self, origin: RouteFacts, reply_id: str | None
    ) -> RouteFacts | None:
        """Recheck the recorded Agent and follow a verified rename before relaying."""
        async with self._owed_reply_route_lock:
            if reply_id is not None:
                recorded = await self._pending_replies.owed_run_reply_route(
                    self._config.id, reply_id
                )
                if (
                    recorded is None
                    or recorded.agent_identity != origin.agent_identity
                    or recorded.generation_id != origin.generation_id
                ):
                    return None
                origin = recorded
            return origin if await self._telegram_origin_agent_matches(origin) else None

    def _telegram_destination_allowed(
        self, target: str, origin: RouteFacts | None, bot_id: int | None
    ) -> bool:
        if origin is None and bot_id is None:
            return True
        if bot_id is not None and self.telegram_bot_id != bot_id:
            return False
        # A saved change can precede the old engine's shutdown. Recheck both
        # configurations even if no bot was connected when the Run was owed.
        try:
            current = self._current_config()
        except ChannelError:
            return False
        if bot_id is None and current.token_env_var != self._config.token_env_var:
            return False
        for config in (self._config, current):
            if (
                not config.enabled
                or config.platform != "telegram"
                or target not in config.allowed_chat_ids
            ):
                return False
            if (
                origin is not None
                and origin.agent_id != config.agent_id
                and target not in telegram_chats_for(config, origin.agent_id)
            ):
                return False
        return True

    async def _deliver(
        self,
        reply_ids: tuple[str | None, ...],
        reply_plan: ReplyPlanFacts,
        text: str | None,
        *,
        buttons: list[list[InteractionButton]] | None = None,
        run_answer: bool = False,
        attempt: int = 0,
        recovery_bot_id: int | None = None,
        reply_origin: RouteFacts | None = None,
    ) -> None:
        """Send one reply at most once over the connected transport, then forget it.

        The send waits while the Channel is disconnected. A failure that shows the
        reply did not leave because the adapter went away waits for the next
        connection. A durably owed Run answer also waits after a retryable refusal. A send cut off
        mid-flight leaves its claim, so no later engine sends it again.
        """
        if text is None:
            for reply_id in reply_ids:
                if reply_id is not None:
                    await self._update_pending(self._pending_replies.settle_reply, reply_id)
            return
        while True:
            await self.ready_transport(reply_plan.platform_target)
            try:
                if reply_origin is not None and reply_origin.agent_identity is not None:
                    # A live-only answer has no recorded Run route. Check
                    # its Agent identity against the original live route.
                    reply_origin = await self._refresh_telegram_reply_origin(
                        reply_origin, reply_ids[0] if run_answer else None
                    )
                    if reply_origin is None:
                        for reply_id in reply_ids:
                            if reply_id is not None:
                                await self._update_pending(
                                    self._pending_replies.settle_reply, reply_id
                                )
                        return
                claimed = await self._claim(reply_ids)
            except Exception:
                # Sending without a durable claim would leave an owed row that
                # a later engine sends again. Keep it for that engine instead.
                _LOGGER.warning(
                    "Channel reply deferred: its send claim could not be recorded (channel=%s)",
                    self._config.id,
                    exc_info=True,
                )
                return
            if claimed is None:
                return
            # The adapter can disconnect or be replaced during the durable claim.
            transport = self._transport
            if transport is None or not self._is_connected(transport, reply_plan.platform_target):
                await settle_before_cancelling(self._release_claims(claimed))
                if self._stopped:
                    return
                continue
            if not self._telegram_destination_allowed(
                reply_plan.platform_target, reply_origin, recovery_bot_id
            ):
                for reply_id in claimed:
                    await self._update_pending(self._pending_replies.settle_reply, reply_id)
                _LOGGER.info(
                    "Channel reply retired after destination changed (channel=%s)",
                    self._config.id,
                )
                return
            try:
                send_kwargs: dict[str, Any] = {
                    "reply_to_message_id": reply_plan.reply_to_message_id,
                    "thread_id": reply_plan.thread_id,
                }
                if buttons is not None:
                    send_kwargs["buttons"] = buttons
                origin_recorder = getattr(transport, "record_reply_origin", None)
                if (
                    origin_recorder is not None
                    and reply_origin is not None
                    and reply_origin.generation_id is not None
                ):
                    send_kwargs["record_message"] = partial(
                        origin_recorder,
                        origin=reply_origin,
                        bot_id=recovery_bot_id or self.telegram_bot_id,
                    )
                if claimed and run_answer:
                    with owed_reply_attempt():
                        await call_transport(
                            self._config,
                            transport.send_text,
                            reply_plan.platform_target,
                            text,
                            possibly_delivered=True,
                            **send_kwargs,
                        )
                else:
                    await retry_async(
                        call_transport,
                        self._config,
                        transport.send_text,
                        reply_plan.platform_target,
                        text,
                        possibly_delivered=True,
                        **send_kwargs,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                unsent = isinstance(error, ChannelError) and not error.possibly_delivered
                if (
                    claimed
                    and run_answer
                    and isinstance(error, ChannelError)
                    and unsent
                    and error.retryable
                ):
                    delay, _ = compute_retry_delay(
                        min(attempt, MAX_RETRIES), retry_after=error.retry_after
                    )
                    if attempt >= MAX_RETRIES:
                        delay = max(60 * 2 ** min(attempt - MAX_RETRIES, 6), delay)
                    delay = max(delay, min(error.retry_after or 0, 86400))
                    retry_at = format_canonical_timestamp(
                        datetime.now(UTC) + timedelta(seconds=delay)
                    )
                    if not await settle_before_cancelling(
                        self._update_pending(
                            self._pending_replies.release_reply, claimed[0], retry_at
                        )
                    ):
                        return
                    if attempt >= MAX_RETRIES or delay >= 30:
                        if attempt == MAX_RETRIES:
                            _LOGGER.warning(
                                "Channel Run reply deferred after repeated refusals (channel=%s)",
                                self._config.id,
                            )
                        self.spawn(
                            self._retry_answer(
                                claimed,
                                reply_plan,
                                text,
                                delay,
                                attempt + 1,
                                recovery_bot_id=recovery_bot_id,
                                reply_origin=reply_origin,
                            )
                        )
                        return
                    attempt += 1
                    await _retry_sleep(delay)
                    continue
                if unsent and not self._is_connected(transport, reply_plan.platform_target):
                    await settle_before_cancelling(self._release_claims(claimed))
                    if self._stopped:
                        return
                    continue
                _log_failed_reply(reply_plan, error)
            else:
                if attempt > MAX_RETRIES:
                    _LOGGER.info(
                        "Deferred Channel Run reply delivered (channel=%s)", self._config.id
                    )
            for reply_id in claimed:
                await self._update_pending(self._pending_replies.settle_reply, reply_id)
            return

    async def _release_claims(self, claimed: tuple[str, ...]) -> None:
        for reply_id in claimed:
            await self._update_pending(self._pending_replies.release_reply, reply_id)

    async def _retry_answer(
        self,
        claimed: tuple[str, ...],
        plan: ReplyPlanFacts,
        text: str,
        delay: float,
        attempt: int,
        *,
        recovery_bot_id: int | None,
        reply_origin: RouteFacts | None,
    ) -> None:
        await _retry_sleep(delay)
        await self._deliver(
            claimed,
            plan,
            text,
            run_answer=True,
            attempt=attempt,
            recovery_bot_id=recovery_bot_id,
            reply_origin=reply_origin,
        )

    async def send(self, reply_plan: ReplyPlanFacts, text: str) -> None:
        """Send a reply that is not owed durably, waiting while the Channel is disconnected."""
        await self._deliver((None,), reply_plan, text)

    async def send_ingress(self, reply_plan: ReplyPlanFacts, text: str) -> None:
        """Send a reply from the adapter's own inbound handling, without waiting.

        The handling adapter is the attached transport; waiting for a later one
        would hold the adapter's shutdown.
        """
        transport = self._transport
        if (
            transport is None
            or self._stopped
            or not self._serves(transport, reply_plan.platform_target)
        ):
            return
        try:
            await retry_async(
                call_transport,
                self._config,
                transport.send_text,
                reply_plan.platform_target,
                text,
                reply_to_message_id=reply_plan.reply_to_message_id,
                thread_id=reply_plan.thread_id,
                possibly_delivered=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_failed_reply(reply_plan, error)

    async def remove_inbound(self, platform_target: str, message_id: str | None) -> bool:
        """Remove the user's message where the platform allows; never raises."""
        transport = self._transport
        if transport is None or self._stopped or message_id is None:
            return False
        try:
            return await call_transport(
                self._config, transport.delete_message, platform_target, message_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.warning(
                "Channel could not remove an inbound message (channel=%s): %s",
                self._config.id,
                type(error).__name__,
            )
            return False

    def require_transport(self) -> ConversationTransport:
        transport = self._transport
        if transport is None:
            raise ChannelError(f"Channel has no running adapter: {self._config.id}")
        return transport

    @property
    def telegram_bot_id(self) -> int | None:
        bot_id = getattr(self._transport, "bot_id", None)
        return bot_id if isinstance(bot_id, int) else None

    async def ready_transport(self, platform_target: str) -> ConversationTransport:
        """Wait until the conversation's own transport is connected."""
        while True:
            transport = self._transport
            if transport is not None and self._is_connected(transport, platform_target):
                return transport
            await self._connection_changed.wait()

    def _serves(self, transport: ConversationTransport, platform_target: str) -> bool:
        return (
            self._config.platform != "whatsapp"
            or getattr(transport, "reply_target", None) == platform_target
        )

    def _is_connected(self, transport: ConversationTransport, platform_target: str) -> bool:
        return (
            self._transport is transport
            and self._connected
            and self._serves(transport, platform_target)
        )

    @contextlib.asynccontextmanager
    async def activity(self, reply_plan: ReplyPlanFacts) -> AsyncIterator[None]:
        """Show the connected transport's activity indicator; nothing while disconnected."""
        transport = self._transport
        if transport is None or not self._is_connected(transport, reply_plan.platform_target):
            yield
            return
        if self._config.platform in ALLOWED_CHANNEL_PLATFORMS:
            async with transport.activity_indicator(
                reply_plan.platform_target, reply_plan.thread_id
            ):
                yield
            return

        # A typing indicator is optional. Keep its context manager on one task
        # so a slow enter or a broken exit cannot hold the command or Run reply.
        finished = asyncio.Event()

        async def indicate() -> None:
            async with transport.activity_indicator(
                reply_plan.platform_target, reply_plan.thread_id
            ):
                await finished.wait()

        indicator = asyncio.create_task(
            invoke_isolated_handler(
                indicate,
                extension_name=f"Channel activity {self._config.id}",
                description="activity indicator",
            )
        )
        try:
            yield
        finally:
            finished.set()
            try:
                await asyncio.wait((indicator,), timeout=1.0)
            finally:
                if not indicator.done():
                    indicator.cancel()
                await asyncio.gather(indicator, return_exceptions=True)

    async def wait_for_turns(self, target: str) -> None:
        """Serialized Commands and taps must follow the turns preceding them."""
        while pending := [t for t in self._turns.get(target, ()) if not t.done()]:
            await asyncio.wait(pending)

    def spawn(
        self,
        work: Coroutine[Any, Any, Any],
        *,
        turn: str | None = None,
        delivery: QueuedRunItem | None = None,
    ) -> bool:
        """Track engine work until stop, draining committed deliveries before exit."""
        if self._stopped:
            work.close()
            return False
        task = asyncio.create_task(work, name=f"channel:{self._config.id}:reply")
        self._tasks.add(task)
        if delivery is not None:
            self._waiting[task] = delivery
        if turn is not None:
            turns = self._turns.setdefault(turn, set())
            turns.add(task)

            def finished(completed: asyncio.Task[Any]) -> None:
                turns.discard(completed)
                if not turns:
                    self._turns.pop(turn, None)

            task.add_done_callback(finished)
        task.add_done_callback(self._on_task_done)
        return True

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        self._waiting.pop(task, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.error(
                "Channel reply work failed (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    def reply_surface(
        self,
        conversation_kind: Literal["direct", "group"],
        reply_plan: ReplyPlanFacts | None = None,
        *,
        message_id: str | None = None,
    ) -> ReplySurface:
        return ReplySurface.channel(
            platform=self._config.platform,
            platform_display_name=self.platform_display_name(),
            channel_id=self._config.id,
            conversation_kind=conversation_kind,
            platform_target=reply_plan.platform_target if reply_plan is not None else None,
            thread_id=reply_plan.thread_id if reply_plan is not None else None,
            message_id=message_id
            if self._config.platform == "telegram" and reply_plan is not None
            else None,
        )

    def platform_display_name(self) -> str:
        transport = self._transport
        if transport is not None:
            try:
                name = transport.platform_display_name
                if isinstance(name, str) and name.strip():
                    return name
            except Exception, asyncio.CancelledError, SystemExit:
                pass
        return self._config.platform


def _log_failed_reply(reply_plan: ReplyPlanFacts, error: Exception) -> None:
    """Log a reply whose send failed for good, saying whether part of it reached the chat."""
    if isinstance(error, ChannelError) and error.possibly_delivered:
        message = "Channel reply incomplete: part of it may have reached the chat"
    else:
        message = "Channel reply lost after retries"
    _LOGGER.error(
        "%s (channel=%s attempts=%s): %s",
        message,
        reply_plan.channel_id,
        getattr(error, "attempts_made", None),
        error,
    )
