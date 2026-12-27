"""Connected transport, reply claims and retry policy for Channel replies."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakValueDictionary

from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS
from core.channels.adapter import (
    PendingReplyStore,
    ReplyPlanFacts,
    RouteFacts,
    owed_reply_attempt,
)
from core.channels.config import ChannelError, telegram_chats_for
from core.channels.platforms import call_transport
from core.chat.messages import ReplySurface
from core.extensions._callbacks import invoke_isolated_handler
from core.utils.logging import get_logger
from core.utils.retry import MAX_RETRIES, compute_retry_delay, retry_async
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.channels.config import ChannelConfig
    from core.extensions.interactions import InteractionButton
    from core.runs import QueuedRunItem
from ._conversation_work import ConversationTransport

_LOGGER = get_logger("channels.engine")


class _ReplyDelivery:
    """An engine's transport and delivery tasks, including delayed retries."""

    def __init__(
        self,
        config: ChannelConfig,
        pending_replies: PendingReplyStore,
        owed_reply_route_lock: asyncio.Lock,
        telegram_origin_agent_matches: Callable[[RouteFacts], Awaitable[bool]],
        current_config: Callable[[], ChannelConfig],
        *,
        retry_sleep: Callable[[float], Awaitable[None]],
        claim_wait: Callable[[int], Awaitable[None]],
    ) -> None:
        self._retry_sleep = retry_sleep
        self._claim_wait = claim_wait
        self._config = config
        self._pending_replies = pending_replies
        self._owed_reply_route_lock = owed_reply_route_lock
        self._telegram_origin_agent_matches = telegram_origin_agent_matches
        self._current_config = current_config
        self._transport: ConversationTransport | None = None
        self._transport_epoch = object()
        self._connected = False
        self._connection_changed = asyncio.Event()
        self._stopped = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._turns: dict[str, set[asyncio.Task[Any]]] = {}
        self._answer_locks: WeakValueDictionary[tuple[str, str | None], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._waiting: dict[asyncio.Task[Any], QueuedRunItem] = {}

    def attach(self, transport: ConversationTransport) -> None:
        self._transport_epoch = object()
        self._transport = transport
        self.set_connected(False)

    def set_connected(self, connected: bool) -> None:
        self._connected = connected and self._transport is not None and not self._stopped
        self._connection_changed.set()
        self._connection_changed = asyncio.Event()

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

        async def claim_one(reply_id: str, claimed: list[str]) -> None:
            if await self._pending_replies.run_async(
                self._pending_replies.claim_reply, self._config.id, reply_id
            ):
                claimed.append(reply_id)

        for attempt in range(3):
            claimed: list[str] = []
            try:
                for reply_id in recorded:
                    # Count a late commit before unwinding. A late failure must
                    # not turn cancellation into another claim attempt.
                    await settle_before_cancelling(claim_one(reply_id, claimed))
            except (Exception, asyncio.CancelledError) as error:
                # No transport send began. Release the entire group together.
                await settle_before_cancelling(self._release_claims(tuple(claimed)))
                if isinstance(error, asyncio.CancelledError) or attempt == 2:
                    raise
                _LOGGER.debug(
                    "Channel reply claim failed; retrying (channel=%s attempt=%d)",
                    self._config.id,
                    attempt + 1,
                    exc_info=True,
                )
                await self._claim_wait(attempt)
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
        run_answer: Literal["live", "recorded"] | None = None,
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
        # Order ready Run answers before waiting for a connection or claiming
        # a send. Unrelated threads and immediate control replies stay independent.
        key = (reply_plan.platform_target, reply_plan.thread_id)
        async with (
            self._answer_locks.setdefault(key, asyncio.Lock())
            if run_answer is not None
            else contextlib.nullcontext()
        ):
            await self._send_due(
                reply_ids,
                reply_plan,
                text,
                buttons,
                run_answer == "recorded",
                attempt,
                recovery_bot_id,
                reply_origin,
            )

    async def _send_due(
        self,
        reply_ids: tuple[str | None, ...],
        reply_plan: ReplyPlanFacts,
        text: str,
        buttons: list[list[InteractionButton]] | None,
        recorded_run: bool,
        attempt: int,
        recovery_bot_id: int | None,
        reply_origin: RouteFacts | None,
    ) -> None:
        while True:
            await self.ready_transport(reply_plan.platform_target)
            try:
                if reply_origin is not None and reply_origin.agent_identity is not None:
                    # A live-only answer has no recorded Run route. Check
                    # its Agent identity against the original live route.
                    reply_origin = await self._refresh_telegram_reply_origin(
                        reply_origin, reply_ids[0] if recorded_run else None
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
                if claimed and recorded_run:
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
                    and recorded_run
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
                    await self._retry_sleep(delay)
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
        await self._retry_sleep(delay)
        await self._deliver(
            claimed,
            plan,
            text,
            run_answer="recorded",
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
