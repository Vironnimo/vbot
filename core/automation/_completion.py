"""completion."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any

from core.automation._cron_jobs import CronJobValidationError, CronServiceError
from core.chat import ChatLoop, ChatMessage, ChatSessionError, ReplySurface, reply_surface_from_note
from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX, SubAgentMessage
from core.runs import (
    SILENT_ANSWER,
    ActiveRunError,
    ChatRunManager,
    Run,
    RunAdmissionBlockedError,
    RunContinuationSource,
    RunExecutionOwner,
    RunKind,
    RunNotFoundError,
    RunStatus,
)
from core.secrets._references import EMPTY_MASKER, SecretMasker
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.secrets.agent_secrets import AgentSecrets
    from core.sessions import ChatSession, ChatSessionManager


_LOGGER = get_logger("automation")

AUTOMATIC_COMPLETION_GUIDANCE = (
    "Background work reported results; this is not a new request from the user. Use them "
    "for the task the work was started for, as the user's later messages define it now; do "
    "not restart or repeat work only because results arrived."
)


UNREAD_COMPLETION_TEXT = "Your previous turn ended before you read the results reported above."

# Only a Run vBot starts to deliver results may end silently; a note joined to
# a running turn or an owned Run's input would end someone else's turn.
SILENT_COMPLETION_TEXT = (
    "If these results give you nothing to do and nothing new to report, answer exactly "
    f"{SILENT_ANSWER} instead of a status: no one sees that answer."
)


_SUPPRESSED_ORIGIN_LIMIT = 256


_COMPLETION_RETRY_INITIAL_SECONDS = 0.25


_COMPLETION_RETRY_MAX_SECONDS = 30.0


_sleep = asyncio.sleep


OwnedCompletionValidator = Callable[[SessionAddress, RunExecutionOwner], None]
# Called with a Session address whose held notices changed: one was added,
# consumed, withdrawn or failed, or stopped waking it.
CompletionChangedCallback = Callable[[SessionAddress], None]


def _schedule_options(
    source: RunContinuationSource | None, *, delegated: bool = False
) -> dict[str, Any]:
    options: dict[str, Any] = {}
    if source is None:
        return options
    if delegated or source.parent_source is not None or source.schedule_id is not None:
        options["continuation_source"] = source
    if source.schedule_id is not None:
        options.update(
            schedule_id=source.schedule_id,
            notification_policy=source.notification_policy,
            completion_activity=source.completion_activity,
            contributes_to_agent_activity=False,
        )
        if source.schedule_scope is not None:
            options["schedule_scope"] = source.schedule_scope
        if source.run_overrides is not None and not source.run_overrides.is_empty:
            options["run_overrides"] = source.run_overrides
    return options


@dataclass
class _CompletionNotice:
    id: str
    origin_run_id: str
    body: str
    delivered: asyncio.Future[None]
    boundary_run: Run | None
    submitted_address: SessionAddress
    suppress_run: bool = False
    execution_owner: RunExecutionOwner | None = None
    # False: reach an active Run at its next boundary, but never start one.
    wake: bool = True
    # Set when a request of ``boundary_run`` carried the notice: that Run's
    # ``iteration_count`` then. The Model has read it once the count grew;
    # until then a waking notice stays pending, so a Run that ends first
    # still wakes the Session.
    read_after: int | None = None
    # Set while a delivery builds and hands over a message carrying the
    # notice: it is being delivered and can no longer be withdrawn.
    claimed: bool = False
    # Display record of a ``message_parent`` message; the delivering note carries it.
    subagent_message: SubAgentMessage | None = None
    schedule_options: dict[str, Any] = field(default_factory=dict)
    expected_session_generation_id: str | None = None
    restore_command_source: bool = False
    # Retain producer input until durable delivery. A relocated retry must
    # protect against its current scope, rather than reuse an earlier mask.
    original_body: str | None = None
    original_subagent_message: SubAgentMessage | None = None
    filter_body: Callable[[SessionAddress, str], Awaitable[str]] | None = None

    @property
    def read(self) -> bool:
        """Whether the Model answered a request that carried this notice."""
        run, count = self.boundary_run, self.read_after
        return run is not None and count is not None and run.iteration_count > count

    @property
    def wakes(self) -> bool:
        """Whether the notice will still wake its Session: waking, not
        suppressed and not yet answered by the Model."""
        return self.wake and not self.suppress_run and not self.read


@dataclass
class _CompletionBucket:
    address: SessionAddress
    notices: dict[str, _CompletionNotice] = field(default_factory=dict)
    delivery_task: asyncio.Task[None] | None = None
    start_task: asyncio.Future[Run] | None = None
    start_stop: tuple[str, str] | None = None


class _CompletionDeliveryCoordinator:
    """Coalesce background results at Session Run boundaries."""

    def __init__(
        self,
        chat_loop: ChatLoop,
        run_manager: ChatRunManager,
        sessions: ChatSessionManager | None,
        cron: Callable[[], CronService | None],
        secret_masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER,
        secrets: AgentSecrets | None = None,
    ) -> None:
        self._chat_loop = chat_loop
        self._run_manager = run_manager
        self._sessions = sessions
        self._cron = cron
        self._secret_masker = secret_masker
        self._secrets = secrets
        self._buckets: dict[SessionAddress, _CompletionBucket] = {}
        self._suppressed_origins: dict[SessionAddress, list[str]] = {}
        self._run_relay: Callable[[Run, ReplySurface], Awaitable[None]] | None = None
        self._stopping = False
        self._closed = False
        self._owned_run_starter: Callable[..., Awaitable[Run]] | None = None
        self._owned_completion_validator: OwnedCompletionValidator | None = None
        self._changed_callbacks: list[CompletionChangedCallback] = []
        self._held_wakes: dict[SessionAddress, asyncio.Event] = {}

    def hold_wakes(self, addresses: Iterable[SessionAddress]) -> None:
        """Defer idle wake Runs for *addresses* until Auto-Resume admits its Runs."""
        for address in addresses:
            self._held_wakes.setdefault(address, asyncio.Event())

    def release_wakes(self, addresses: Iterable[SessionAddress]) -> None:
        """Allow deferred idle wake Runs for *addresses* to proceed."""
        for address in addresses:
            event = self._held_wakes.pop(address, None)
            if event is not None:
                event.set()

    def set_run_relay(
        self,
        relay: Callable[[Run, ReplySurface], Awaitable[None]] | None,
    ) -> None:
        """Set the accessor relay used by idle-session completion Runs."""
        self._run_relay = relay

    def set_owned_starter(self, starter: Callable[..., Awaitable[Run]]) -> None:
        self._owned_run_starter = starter

    def set_owned_validator(self, validator: OwnedCompletionValidator) -> None:
        self._owned_completion_validator = validator

    def has_execution_work(self, owner: RunExecutionOwner) -> bool:
        return any(
            notice.execution_owner == owner and not notice.read
            for bucket in self._buckets.values()
            for notice in bucket.notices.values()
        )

    def pending_wakes(self, address: SessionAddress) -> int:
        """How many held notices will still wake the Session at *address*."""
        bucket = self._buckets.get(address)
        if bucket is None:
            return 0
        return sum(1 for notice in bucket.notices.values() if notice.wakes)

    def suppress_wakes(
        self, addresses: Sequence[SessionAddress], reason: str, initiator: str
    ) -> Awaitable[int]:
        """Stop pending automatic continuations, keeping their results as notes.

        Tree stopping owns active Runs. Delivery owns the earlier preflight
        window, so cancel its admission task before it can become a new Run.
        """
        stopped = 0
        tasks: list[asyncio.Future[Run]] = []
        for address in addresses:
            bucket = self._buckets.get(address)
            if bucket is None:
                continue
            pending = [notice for notice in bucket.notices.values() if notice.wakes]
            if not pending:
                continue
            stopped += len(pending)
            for notice in pending:
                notice.suppress_run = True
                self._suppress_origin(address, notice.origin_run_id)
            if bucket.start_task is not None:
                bucket.start_stop = (reason, initiator)
                bucket.start_task.cancel()
                tasks.append(bucket.start_task)
            self._changed(address)

        async def settle() -> int:
            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Run):
                        # A starter may finish admitted work before honoring
                        # cancellation. Stop it before reporting the tree stopped.
                        result.request_cancel(reason=reason, initiator=initiator)
                        await _wait_for_terminal_run(result)
            return stopped

        return settle()

    def add_changed_callback(self, callback: CompletionChangedCallback) -> Callable[[], None]:
        """Call *callback* with a Session address whenever its held notices change."""
        self._changed_callbacks.append(callback)

        def remove() -> None:
            if callback in self._changed_callbacks:
                self._changed_callbacks.remove(callback)

        return remove

    def _changed(self, address: SessionAddress) -> None:
        for callback in list(self._changed_callbacks):
            try:
                callback(address)
            except Exception:
                _LOGGER.warning(
                    "A completion change callback failed (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )

    def submit(
        self,
        address: SessionAddress,
        *,
        notice_id: str,
        origin_run_id: str,
        body: str,
        execution_owner: RunExecutionOwner | None = None,
        wake: bool = True,
        subagent_message: SubAgentMessage | None = None,
        continuation_source: RunContinuationSource | None = None,
        expected_session_generation_id: str | None = None,
        filter_body: Callable[[SessionAddress, str], Awaitable[str]] | None = None,
    ) -> asyncio.Future[None]:
        """Submit one result and return a Future resolved after durable delivery."""
        if self._closed or (
            execution_owner is not None and not self._owner_admits(address, execution_owner)
        ):
            # Rejected before any state is kept: a closed or stale owner can never
            # reach a Session, including the Session-write fallback.
            delivered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            delivered.cancel()
            return delivered
        for candidate in self._buckets.values():
            existing = candidate.notices.get(notice_id)
            if existing is not None and existing.submitted_address == address:
                return existing.delivered
        bucket = self._buckets.get(address)
        if bucket is None:
            bucket = self._buckets[address] = _CompletionBucket(address)
        existing = bucket.notices.get(notice_id)
        if existing is not None:
            return existing.delivered

        boundary_run = self._active_run(address)
        suppress_run = origin_run_id in self._suppressed_origins.get(
            address, ()
        ) or self._run_was_user_cancelled(origin_run_id)
        if suppress_run:
            self._suppress_origin(address, origin_run_id)
        source = continuation_source
        if source is None:
            with suppress(RunNotFoundError):
                source = self._run_manager.get(origin_run_id).capture_continuation_source()
        delegated = source is not None and source.parent_source is not None
        while source is not None and (
            source.project_id,
            source.agent_id,
            source.session_id,
        ) != (address.project_id, address.agent_id, address.session_id):
            source = source.parent_source
        if expected_session_generation_id is None and source is not None:
            expected_session_generation_id = source.generation_id
        delivered = asyncio.get_running_loop().create_future()
        notice = _CompletionNotice(
            id=notice_id,
            origin_run_id=origin_run_id,
            schedule_options=_schedule_options(source, delegated=delegated),
            expected_session_generation_id=expected_session_generation_id,
            restore_command_source=(
                notice_id.startswith("command:")
                and execution_owner is None
                and expected_session_generation_id is not None
                and (source is None or source.generation_id != expected_session_generation_id)
            ),
            # Results carry command output and terminal screens: every path
            # into the Session (note, Run input, owned Run) takes this body.
            body=body if self._secrets is not None else self._secret_masker().mask(body),
            delivered=delivered,
            boundary_run=boundary_run,
            submitted_address=address,
            suppress_run=suppress_run,
            execution_owner=execution_owner,
            wake=wake,
            subagent_message=subagent_message,
            filter_body=filter_body,
        )
        bucket.notices[notice_id] = notice
        self._start_delivery(bucket)
        self._changed(address)
        return delivered

    def cancel(
        self,
        address: SessionAddress,
        *,
        notice_id: str,
    ) -> bool:
        """Withdraw one result before a delivery claimed it.

        Returns False when the result is gone, or a delivery claimed it: a
        message carrying it is being handed over or is in the Session already.
        """
        bucket = self._buckets.get(address)
        notice = bucket.notices.get(notice_id) if bucket is not None else None
        if notice is None:
            # A producer may still hold its submission address after a move.
            for candidate in self._buckets.values():
                moved = candidate.notices.get(notice_id)
                if moved is not None and moved.submitted_address == address:
                    bucket, notice = candidate, moved
                    break
        if notice is None or notice.claimed or notice.read_after is not None:
            return False
        assert bucket is not None
        bucket.notices.pop(notice_id, None)
        if not notice.delivered.done():
            notice.delivered.cancel()
        self._changed(bucket.address)
        return True

    def _start_delivery(self, bucket: _CompletionBucket) -> None:
        if not self._stopping and (bucket.delivery_task is None or bucket.delivery_task.done()):
            bucket.delivery_task = asyncio.create_task(
                self._deliver(bucket.address, bucket),
                name=f"completion-delivery:{bucket.address.agent_id}",
            )

    async def _follow_moved_sessions(
        self, bucket: _CompletionBucket, notices: list[_CompletionNotice]
    ) -> Exception | None:
        """Keep pending results with their original live generation after a move.

        The source may be renamed while Chat preflight or persistence is awaiting.
        An archived or replaced generation has no live address and is never adopted.
        """
        sessions = self._sessions
        if sessions is None:
            return None
        generations = {
            notice.expected_session_generation_id
            for notice in notices
            if notice.expected_session_generation_id is not None
        }
        if not generations:
            return None
        try:
            addresses = await sessions.run_async(
                lambda: {
                    generation: sessions.generation_address(generation)
                    for generation in generations
                }
            )
        except Exception as error:
            return error
        for notice in self._still_pending(bucket, notices):
            target = addresses.get(notice.expected_session_generation_id or "")
            if target is None or target == bucket.address:
                continue
            destination = self._buckets.setdefault(target, _CompletionBucket(target))
            bucket.notices.pop(notice.id)
            source = notice.schedule_options.get("continuation_source")
            if source is not None:
                notice.schedule_options["continuation_source"] = replace(
                    source,
                    project_id=target.project_id,
                    agent_id=target.agent_id,
                    session_id=target.session_id,
                )
            active_run = self._active_run(target)
            if active_run is None:
                notice.boundary_run = None
            else:
                _join_run([notice], active_run)
            destination.notices[notice.id] = notice
            self._start_delivery(destination)
            self._changed(target)
            self._changed(bucket.address)
        return None

    async def deliver_to_request(self, run: Run, session: ChatSession) -> ChatMessage | None:
        """Persist ready results for the next request of their active boundary Run."""
        if self._stopping:
            return None
        address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        bucket = self._buckets.get(address)
        if bucket is None or self._active_run(address) is not run:
            return None

        self._move_idle_notices_to_run(bucket, run)
        pending = [
            notice
            for notice in bucket.notices.values()
            if notice.boundary_run is run
            and not notice.suppress_run
            and not notice.claimed
            and notice.execution_owner == run.execution_owner
            and notice.read_after is None
        ]
        if any(
            notice.expected_session_generation_id not in (None, session.generation_id)
            for notice in pending
        ):
            if await self._follow_moved_sessions(bucket, pending) is not None:
                return None
            pending = self._still_pending(bucket, pending)
        pending = self._reject_stale_generation(bucket, pending, session.generation_id)
        if not pending:
            return None

        _claim(pending, True)
        try:
            await self._protect_notices(address, pending)
            if self._secrets is not None and (
                error := await self._follow_moved_sessions(bucket, pending)
            ):
                raise error
            remaining = self._still_pending(bucket, pending)
            if self._stopping or any(notice.suppress_run for notice in remaining):
                _claim(pending, False)
                return None
            _claim([notice for notice in pending if notice not in remaining], False)
            pending = remaining
            if not pending:
                return None
            message = replace(
                ChatMessage.note(
                    _completion_message(pending), subagent_messages=_subagent_messages(pending)
                ),
                completion_receipts=_completion_receipts(pending),
            )
            # Request-boundary Notes are otherwise deferred. This append must
            # commit before a producer may retire its completion evidence.
            await finish_despite_cancel(session.append_async(message))
        except Exception:
            _claim(pending, False)
            # The delivery task still owns these notices. Leaving them pending
            # lets another Model-request boundary retry the append, or the
            # post-Run fallback persist them after this Run reaches terminal.
            _LOGGER.warning(
                "Completion persistence failed at a request boundary "
                "(agent=%s session=%s); keeping notices pending",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
            return None
        except BaseException:
            _claim(pending, False)
            raise
        for notice in pending:
            notice.read_after = run.iteration_count
        self._acknowledge(address, bucket, [notice for notice in pending if not notice.wake])
        # Waking notices stay pending until the Model answered this request.
        for notice in pending:
            if notice.wake:
                self._confirm(notice)
        return message

    async def _restore_command_source(
        self, bucket: _CompletionBucket, first: _CompletionNotice, pending: list[_CompletionNotice]
    ) -> None:
        """Recover an evicted command origin before deciding whether or where to wake."""
        from core.automation.auto_resume import restore_continuation_source

        generation_id = first.expected_session_generation_id
        assert generation_id is not None

        def same_origin(notice: _CompletionNotice) -> bool:
            return (
                notice.origin_run_id == first.origin_run_id
                and notice.expected_session_generation_id == generation_id
            )

        # A sibling may already be bound while we looked up another origin.
        # Rebinding would give the same Schedule distinct delivery callbacks.
        options = next(
            (
                n.schedule_options
                for n in pending
                if not n.restore_command_source
                and n.execution_owner is None
                and n.id.startswith("command:")
                and same_origin(n)
            ),
            None,
        )
        if options is None and self._sessions is not None:
            with suppress(ChatSessionError, CronServiceError):
                source = await restore_continuation_source(
                    self._sessions, self._cron(), bucket.address, generation_id, first.origin_run_id
                )
                # Older Schedules can still lack a configuration digest after
                # binding. They cannot prove this command belongs to today's job.
                self._check_command_source(source)
                options = _schedule_options(source)

        # Collect after the await: siblings may have arrived or been withdrawn.
        notices = [
            notice
            for notice in bucket.notices.values()
            if notice.restore_command_source and same_origin(notice)
        ]
        if options is None:
            # A move can invalidate the address during lookup. Retry in the
            # destination bucket before treating the origin as unverifiable.
            if error := await self._follow_moved_sessions(bucket, notices):
                raise error from None
            for notice in self._still_pending(bucket, notices):
                notice.suppress_run = True
            self._changed(bucket.address)
        else:
            for notice in notices:
                notice.schedule_options = options.copy()
                notice.restore_command_source = False

    def _check_command_source(self, source: RunContinuationSource | None) -> None:
        """Check the original configuration again at admission, after Chat preflight."""
        while source is not None:
            if source.schedule_id is not None:
                cron = self._cron()
                if cron is None or not cron.can_retry_run(
                    SessionAddress(source.project_id, source.agent_id, source.session_id),
                    source.schedule_id,
                    source.schedule_scope,
                ):
                    raise CronJobValidationError("The original Automation has changed.")
            source = source.parent_source

    async def _deliver(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
    ) -> None:
        admission_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
        lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
        try:
            while bucket.notices:
                boundary_run = next(iter(bucket.notices.values())).boundary_run
                if boundary_run is not None:
                    await _wait_for_terminal_run(boundary_run)
                    await asyncio.sleep(0)
                    if (
                        boundary_run.status == RunStatus.CANCELLED
                        and boundary_run.cancel_reason == "user"
                    ):
                        self._suppress_origin(address, boundary_run.id)
                        for notice in bucket.notices.values():
                            if notice.boundary_run is not boundary_run:
                                continue
                            notice.suppress_run = True
                        self._changed(address)
                    pending = self._drop_read(
                        bucket,
                        [
                            notice
                            for notice in bucket.notices.values()
                            if notice.boundary_run is boundary_run
                        ],
                    )
                else:
                    # One event-loop turn collects sibling completions that become
                    # ready together while the Session is already idle.
                    await asyncio.sleep(0)
                    active_run = self._active_run(address)
                    if active_run is not None:
                        self._move_idle_notices_to_run(bucket, active_run)
                        continue
                    pending = [
                        notice for notice in bucket.notices.values() if notice.boundary_run is None
                    ]

                if not pending:
                    continue
                suppressed = [
                    notice for notice in pending if notice.suppress_run or not notice.wake
                ]
                if suppressed:
                    await self._persist_without_run(address, bucket, suppressed)
                    continue

                active_run = self._active_run(address)
                if active_run is not None:
                    _join_run(pending, active_run)
                    continue

                hold = self._held_wakes.get(address)
                if hold is not None and not hold.is_set():
                    await hold.wait()
                    continue

                first = pending[0]
                try:
                    # Live commands and checkpoints pin the original Run and
                    # generation. Keep notices withdrawable during lookup, then
                    # reconsider the boundary before grouping by source.
                    unresolved = next((n for n in pending if n.restore_command_source), None)
                    if unresolved is not None:
                        await self._restore_command_source(bucket, unresolved, pending)
                        lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
                        continue
                    # A Schedule owns its destination. A Channel used elsewhere in
                    # this Session cannot take delivery of its background results.
                    reply_surface = (
                        await self._latest_reply_surface(address)
                        if self._run_relay is not None
                        and first.schedule_options.get("schedule_id") is None
                        else None
                    )
                except Exception:
                    if lookup_retry_delay == _COMPLETION_RETRY_INITIAL_SECONDS:
                        _LOGGER.warning(
                            "Cannot read completion source or reply surface; retrying "
                            "(agent=%s session=%s)",
                            address.agent_id,
                            address.session_id,
                            exc_info=True,
                        )
                    await _sleep(lookup_retry_delay)
                    lookup_retry_delay = min(lookup_retry_delay * 2, _COMPLETION_RETRY_MAX_SECONDS)
                    continue
                lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
                # Reconsider the next source if the first notice was withdrawn
                # during lookup, since it may have a different destination.
                pending = self._still_pending(bucket, pending)
                if not pending or pending[0] is not first:
                    continue
                if any(notice.suppress_run for notice in pending):
                    # Stop all can cross the reply-surface lookup above.
                    continue
                owner = pending[0].execution_owner
                pending = [notice for notice in pending if notice.execution_owner == owner]
                settings = pending[0].schedule_options.get("run_overrides")
                schedule_id = pending[0].schedule_options.get("schedule_id")
                continuation_source = pending[0].schedule_options.get("continuation_source")
                expected_generation = pending[0].expected_session_generation_id
                # Neither direct settings nor a Sub-Agent's captured Parent
                # ancestry may be borrowed by a different completion source.
                pending = [
                    notice
                    for notice in pending
                    if notice.schedule_options.get("run_overrides") == settings
                    and notice.schedule_options.get("continuation_source") == continuation_source
                    and notice.expected_session_generation_id == expected_generation
                    and (
                        settings is None
                        or notice.schedule_options.get("schedule_id") == schedule_id
                    )
                ]
                _claim(pending, True)
                try:
                    await self._protect_notices(address, pending)
                    if self._secrets is not None and (
                        error := await self._follow_moved_sessions(bucket, pending)
                    ):
                        raise error
                    _claim(pending, False)
                    if self._stopping:
                        return
                    pending = self._reject_inadmissible_owned(
                        address, bucket, self._still_pending(bucket, pending)
                    )
                    if not pending or any(notice.suppress_run for notice in pending):
                        continue
                    _claim(pending, True)
                    expected_generation = pending[0].expected_session_generation_id
                    message = _completion_message(pending, follow_up=owner is None)
                    if owner is not None:
                        # Each origin keeps its exact lifetime owner even if a target
                        # Session is later reused by unrelated work.
                        if self._owned_run_starter is None:
                            raise RuntimeError("owned completion starter is unavailable")
                        start = self._owned_run_starter(
                            address,
                            owner,
                            message,
                            tuple(notice.id for notice in pending),
                            self._acknowledgement_callback(address, bucket, pending),
                            **(
                                {"expected_session_generation_id": expected_generation}
                                if expected_generation is not None
                                else {}
                            ),
                        )
                    else:
                        subagent_messages = _subagent_messages(pending)
                        receipts = _completion_receipts(pending)
                        schedule_options = pending[0].schedule_options
                        if any(
                            notice.schedule_options.get("schedule_id")
                            != schedule_options.get("schedule_id")
                            for notice in pending
                        ):
                            schedule_options = {}
                        if (
                            expected_generation is not None
                            and continuation_source is not None
                            and any(n.id.startswith("command:") for n in pending)
                        ):
                            schedule_options = dict(
                                schedule_options,
                                start_guard=partial(
                                    self._check_command_source, continuation_source
                                ),
                            )
                        start = self._chat_loop.start_run(
                            address.agent_id,
                            message,
                            session_id=address.session_id,
                            internal=True,
                            reply_surface=reply_surface,
                            project_id=address.project_id,
                            input_persisted_hook=self._acknowledgement_callback(
                                address, bucket, pending
                            ),
                            run_kind=RunKind.SYSTEM,
                            expected_session_generation_id=expected_generation,
                            **schedule_options,
                            # An empty note never reaches the Model; it carries
                            # the display record ahead of the input note.
                            context_note=(
                                replace(
                                    ChatMessage.note("", subagent_messages=subagent_messages),
                                    completion_receipts=receipts,
                                )
                                if subagent_messages or receipts
                                else None
                            ),
                        )
                    run = await self._start_follow_up(bucket, start)
                    if run is None:
                        _claim(pending, False)
                        continue
                except RunAdmissionBlockedError as error:
                    _claim(pending, False)
                    if owner is not None:
                        # A stale owner (closed group, retired Extension) never
                        # becomes admissible again: fail its results terminally,
                        # as submission and the Session-write fallback do.
                        pending = self._reject_inadmissible_owned(
                            address, bucket, self._still_pending(bucket, pending)
                        )
                        if not pending:
                            continue
                    active_run = self._active_run(address)
                    if active_run is not None:
                        # A draining Run can still take the results at its next
                        # request boundary while new admission stays blocked.
                        _join_run(pending, active_run)
                        continue
                    # A lifecycle guard holds admission and does not announce its
                    # end, so retry with a bounded backoff.
                    _LOGGER.debug(
                        "Completion Run admission blocked (agent=%s session=%s reason=%s); "
                        "retrying in %.2f seconds",
                        address.agent_id,
                        address.session_id,
                        error,
                        admission_retry_delay,
                    )
                    await _sleep(admission_retry_delay)
                    admission_retry_delay = min(
                        admission_retry_delay * 2, _COMPLETION_RETRY_MAX_SECONDS
                    )
                    continue
                except ActiveRunError:
                    _claim(pending, False)
                    # Another ingress won the idle-session race. Keep the exact
                    # notices pending and collect everything that finishes while
                    # that Run is active.
                    active_run = self._active_run(address)
                    if active_run is not None:
                        _join_run(pending, active_run)
                    else:
                        await asyncio.sleep(0)
                    continue
                except Exception as error:
                    _claim(pending, False)
                    if await self._follow_moved_sessions(bucket, pending) is not None:
                        await _sleep(admission_retry_delay)
                        admission_retry_delay = min(
                            admission_retry_delay * 2, _COMPLETION_RETRY_MAX_SECONDS
                        )
                        continue
                    pending = self._still_pending(bucket, pending)
                    if not pending:
                        continue
                    if owner is not None:
                        # An owned delivery must never bypass closed admission by
                        # falling back to an arbitrary Session write.
                        self._fail(bucket, self._still_pending(bucket, pending), error)
                        continue
                    # Starting a follow-up Run is only the wake-up mechanism.
                    # The durable delivery boundary is the Session note, so a
                    # start failure degrades to a non-waking System Reminder.
                    _LOGGER.warning(
                        "Completion Run start failed (agent=%s session=%s); "
                        "persisting without a Run",
                        address.agent_id,
                        address.session_id,
                        exc_info=True,
                    )
                    for notice in pending:
                        if bucket.notices.get(notice.id) is notice:
                            notice.boundary_run = None
                    await self._persist_without_run(address, bucket, pending)
                    continue

                admission_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
                if (
                    reply_surface is not None
                    and reply_surface.kind == "channel"
                    and self._run_relay is not None
                ):
                    try:
                        await self._run_relay(run, reply_surface)
                    except Exception:
                        _LOGGER.error(
                            "Completion Run relay failed (agent=%s session=%s surface=%s)",
                            address.agent_id,
                            address.session_id,
                            reply_surface.kind,
                            exc_info=True,
                        )
                        await _wait_for_terminal_run(run)
                else:
                    await _wait_for_terminal_run(run)
                # If execution failed before the initiating note reached disk,
                # retain the evidence without recursively starting another Run.
                # Results already in the Session need nothing more.
                self._acknowledge(
                    address, bucket, [notice for notice in pending if notice.read_after is not None]
                )
                # The producer can cancel its waiter without withdrawing the
                # result. Only acknowledgement removes a persisted notice;
                # a finished Future alone does not prove its input committed.
                undelivered = self._still_pending(bucket, pending)
                # The Run ended before its message reached the Session.
                _claim(undelivered, False)
                if undelivered:
                    for notice in undelivered:
                        notice.suppress_run = True
                    self._changed(address)
                    await self._persist_without_run(address, bucket, undelivered)
        except BaseException as error:
            closing = self._stopping and isinstance(error, asyncio.CancelledError)
            if not closing:
                # Closing settles the remaining notices itself (see ``aclose``).
                self._fail(bucket, list(bucket.notices.values()), error)
            if isinstance(error, asyncio.CancelledError):
                raise
        finally:
            if not bucket.notices and self._buckets.get(address) is bucket:
                self._buckets.pop(address, None)

    async def _start_follow_up(
        self, bucket: _CompletionBucket, start: Awaitable[Run]
    ) -> Run | None:
        bucket.start_stop = None
        task = bucket.start_task = asyncio.ensure_future(start)
        try:
            run = await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if bucket.start_stop is not None and current is not None and not current.cancelling():
                return None
            raise
        finally:
            bucket.start_task = None
        if bucket.start_stop is not None:
            reason, initiator = bucket.start_stop
            run.request_cancel(reason=reason, initiator=initiator)
            await _wait_for_terminal_run(run)
            return None
        return run

    def _active_run(self, address: SessionAddress) -> Run | None:
        return self._run_manager.active_run(
            agent_id=address.agent_id,
            session_id=address.session_id,
            project_id=address.project_id,
        )

    async def _latest_reply_surface(self, address: SessionAddress) -> ReplySurface | None:
        """Recover the most recent interactive surface for one persisted Session."""
        if self._sessions is None:
            return None
        try:
            session = await self._sessions.get_async(address)
            message = await session.latest_note_async(REPLY_SURFACE_NOTE_PREFIX)
        except SessionNotFoundError:
            # A move or deletion is resolved by the ordinary generation and admission checks.
            return None
        return None if message is None else reply_surface_from_note(message)

    @staticmethod
    def _move_idle_notices_to_run(bucket: _CompletionBucket, run: Run) -> None:
        _join_run(
            [notice for notice in bucket.notices.values() if notice.boundary_run is None], run
        )

    def _owner_admits(self, address: SessionAddress, owner: RunExecutionOwner) -> bool:
        """Return whether the owner may still receive work in this Session.

        Without a validator no owned delivery is admitted: an owned result must
        never reach a Session unchecked.
        """
        validator = self._owned_completion_validator
        if validator is None:
            return False
        try:
            validator(address, owner)
        except RunAdmissionBlockedError:
            return False
        except Exception:
            _LOGGER.warning(
                "Owned completion validation failed (agent=%s session=%s); rejecting delivery",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
            return False
        return True

    def _reject_inadmissible_owned(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> list[_CompletionNotice]:
        """Fail owned notices whose owner went stale after submission; keep the rest."""
        rejected = [
            notice
            for notice in notices
            if notice.execution_owner is not None
            and not self._owner_admits(address, notice.execution_owner)
        ]
        if rejected:
            self._fail(
                bucket,
                rejected,
                RunAdmissionBlockedError("completion owner can no longer receive work"),
            )
        return [notice for notice in notices if notice not in rejected]

    def _run_was_user_cancelled(self, run_id: str) -> bool:
        try:
            run = self._run_manager.get(run_id)
        except RunNotFoundError:
            return False
        return run.status == RunStatus.CANCELLED and run.cancel_reason == "user"

    async def _persist_without_run(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> None:
        """Persist results as a System Reminder without waking the Agent."""
        retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
        while True:
            error = await self._persist_once(address, bucket, notices)
            if error is None:
                return
            _LOGGER.warning(
                "Completion persistence failed (agent=%s session=%s); retrying in %.2f seconds",
                address.agent_id,
                address.session_id,
                retry_delay,
                exc_info=error,
            )
            await _sleep(retry_delay)
            retry_delay = min(retry_delay * 2, _COMPLETION_RETRY_MAX_SECONDS)

    async def _persist_once(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> Exception | None:
        """Append one System Reminder; return the error of a retryable failure.

        ``None`` means every notice is settled: persisted, withdrawn, or failed
        terminally because no durable target is left.
        """
        sessions = self._sessions
        if sessions is None:
            self._fail(
                bucket,
                notices,
                RuntimeError("completion delivery Session service is unavailable"),
            )
            return None
        # This write bypasses Run admission, so an owned notice is checked
        # again: its owner may have gone stale since submission.
        pending = self._reject_inadmissible_owned(
            address, bucket, self._still_pending(bucket, notices)
        )
        if error := await self._follow_moved_sessions(bucket, pending):
            return error
        pending = self._still_pending(bucket, pending)
        if not pending:
            return None

        async with sessions.write_lock(address):
            pending = self._still_pending(bucket, notices)
            # A request already carried these; the Session holds them.
            self._acknowledge(
                address, bucket, [notice for notice in pending if notice.read_after is not None]
            )
            pending = self._still_pending(bucket, pending)
            if not pending:
                return None
            try:
                session = await sessions.get_async(address)
            except SessionNotFoundError as error:
                if relocation_error := await self._follow_moved_sessions(bucket, pending):
                    return relocation_error
                pending = self._still_pending(bucket, pending)
                # There is no durable target left. A terminal delivery
                # failure lets producers release their process-local state.
                self._fail(bucket, pending, error)
                return None
            except Exception as error:
                return error
            # Results withdrawn meanwhile stay out of the note.
            pending = self._still_pending(bucket, pending)
            if any(
                notice.expected_session_generation_id not in (None, session.generation_id)
                for notice in pending
            ):
                if relocation_error := await self._follow_moved_sessions(bucket, pending):
                    return relocation_error
                pending = self._still_pending(bucket, pending)
            pending = self._reject_stale_generation(bucket, pending, session.generation_id)
            if not pending:
                return None
            _claim(pending, True)
            try:
                await self._protect_notices(address, pending)
                if self._secrets is not None and (
                    relocation_error := await self._follow_moved_sessions(bucket, pending)
                ):
                    raise relocation_error
                remaining = self._reject_inadmissible_owned(
                    address, bucket, self._still_pending(bucket, pending)
                )
                _claim([notice for notice in pending if notice not in remaining], False)
                pending = remaining
                if not pending:
                    return None
            except BaseException as error:
                _claim(pending, False)
                if isinstance(error, SessionNotFoundError):
                    if relocation_error := await self._follow_moved_sessions(bucket, pending):
                        return relocation_error
                    self._fail(bucket, self._still_pending(bucket, pending), error)
                    return None
                if isinstance(error, Exception):
                    return error
                raise
            append = asyncio.ensure_future(
                session.append_many_async(
                    [
                        replace(
                            ChatMessage.note(
                                _completion_message(pending),
                                subagent_messages=_subagent_messages(pending),
                            ),
                            completion_receipts=_completion_receipts(pending),
                        )
                    ],
                    expected_generation_id=session.generation_id,
                )
            )
            try:
                await asyncio.shield(append)
            except asyncio.CancelledError:
                # Closing cancels delivery workers, but a started append still
                # lands. Settle it before the write lock is released so closing
                # never persists the same results twice.
                await asyncio.wait((append,))
                if not append.cancelled() and append.exception() is None:
                    self._acknowledge(address, bucket, pending)
                else:
                    _claim(pending, False)
                raise
            except Exception as error:
                _claim(pending, False)
                if isinstance(error, SessionNotFoundError):
                    if relocation_error := await self._follow_moved_sessions(bucket, pending):
                        return relocation_error
                    self._fail(bucket, self._still_pending(bucket, pending), error)
                    return None
                return error
            self._acknowledge(address, bucket, pending)
            return None

    async def _protect_notices(
        self, address: SessionAddress, notices: Sequence[_CompletionNotice]
    ) -> None:
        sessions = self._sessions
        if (
            self._secrets is not None
            and sessions is not None
            and any(notice.expected_session_generation_id is None for notice in notices)
        ):
            versions = await sessions.run_async(sessions.list_history_versions, [address])
            version = versions.get(address)
            if version is None:
                raise SessionNotFoundError("The output's Session no longer exists")
            for notice in notices:
                if notice.expected_session_generation_id is None:
                    notice.expected_session_generation_id = version[0]
        for notice in notices:
            if notice.read_after is not None:
                continue
            if self._secrets is None and notice.filter_body is None:
                continue
            if notice.original_body is None:
                notice.original_body = notice.body
                notice.original_subagent_message = notice.subagent_message
            body = notice.original_body
            if notice.filter_body is not None:
                body = await notice.filter_body(address, body)
            if self._secrets is None:
                notice.body = self._secret_masker().mask(body)
            else:
                resolve = (
                    partial(sessions.generation_scope, notice.expected_session_generation_id)
                    if sessions is not None and notice.expected_session_generation_id is not None
                    else None
                )
                protect = partial(
                    self._secrets.protect_output_async, address, resolve_scope=resolve
                )
                notice.body = await finish_despite_cancel(protect(body))
                if display := notice.original_subagent_message:
                    title = await finish_despite_cancel(protect(display.title))
                    content = await finish_despite_cancel(protect(display.content))
                    notice.subagent_message = replace(display, title=title, content=content)

    def _reject_stale_generation(
        self,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
        generation_id: str | None,
    ) -> list[_CompletionNotice]:
        stale = []
        for notice in notices:
            source: RunContinuationSource | None = notice.schedule_options.get(
                "continuation_source"
            )
            if notice.expected_session_generation_id not in (None, generation_id) or (
                source is not None and source.generation_id not in (None, generation_id)
            ):
                stale.append(notice)
        self._fail(bucket, stale, SessionNotFoundError("The completion's Session was replaced"))
        return [notice for notice in notices if notice not in stale]

    async def close_execution_group(self, extension: str, group_id: str, epoch: str) -> None:
        """Withdraw this group's pending notices; its later submissions fail validation."""
        key = (extension, group_id, epoch)
        for bucket in list(self._buckets.values()):
            withdrawn = False
            for notice in list(bucket.notices.values()):
                owner = notice.execution_owner
                if owner is not None and (owner.extension, owner.group_id, owner.epoch) == key:
                    bucket.notices.pop(notice.id, None)
                    withdrawn = True
                    if not notice.delivered.done():
                        notice.delivered.cancel()
            if withdrawn:
                self._changed(bucket.address)

    @staticmethod
    def _still_pending(
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> list[_CompletionNotice]:
        """Return only notices that still belong to this delivery attempt."""
        return [notice for notice in notices if bucket.notices.get(notice.id) is notice]

    def _acknowledge(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> None:
        """Resolve exact notices only after their combined note is persisted."""
        removed = False
        for notice in notices:
            if bucket.notices.get(notice.id) is not notice:
                continue
            bucket.notices.pop(notice.id, None)
            removed = True
            self._confirm(notice)
        if removed:
            self._changed(address)

    @staticmethod
    def _confirm(notice: _CompletionNotice) -> None:
        """Tell the producer, once, that the notice is persisted."""
        if not notice.delivered.done():
            notice.delivered.set_result(None)

    def _drop_read(
        self, bucket: _CompletionBucket, notices: list[_CompletionNotice]
    ) -> list[_CompletionNotice]:
        """Drop the notices the Model read; return the others."""
        unread: list[_CompletionNotice] = []
        removed = False
        for notice in notices:
            if not notice.read:
                unread.append(notice)
            elif bucket.notices.get(notice.id) is notice:
                bucket.notices.pop(notice.id, None)
                removed = True
        if removed:
            self._changed(bucket.address)
        return unread

    def _acknowledgement_callback(
        self,
        address: SessionAddress,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
    ) -> Callable[[], None]:
        def acknowledge() -> None:
            self._acknowledge(address, bucket, notices)

        return acknowledge

    def _fail(
        self,
        bucket: _CompletionBucket,
        notices: list[_CompletionNotice],
        error: BaseException,
    ) -> None:
        removed = False
        for notice in notices:
            if bucket.notices.get(notice.id) is not notice:
                continue
            bucket.notices.pop(notice.id, None)
            removed = True
            if not notice.delivered.done():
                if isinstance(error, asyncio.CancelledError):
                    notice.delivered.cancel()
                else:
                    notice.delivered.set_exception(error)
        if removed:
            self._changed(bucket.address)

    def _suppress_origin(self, address: SessionAddress, run_id: str) -> None:
        origins = self._suppressed_origins.setdefault(address, [])
        if run_id in origins:
            return
        origins.append(run_id)
        if len(origins) > _SUPPRESSED_ORIGIN_LIMIT:
            del origins[: len(origins) - _SUPPRESSED_ORIGIN_LIMIT]

    async def stop_workers(self) -> None:
        """Keep late results pending for aclose while Runtime drains Runs and commands."""
        self._stopping = True
        for event in self._held_wakes.values():
            event.set()
        self._held_wakes.clear()
        tasks = tuple(
            bucket.delivery_task
            for bucket in self._buckets.values()
            if bucket.delivery_task is not None and not bucket.delivery_task.done()
        )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        """Stop delivery workers and settle every producer-facing Future.

        Results still pending are persisted as a System Reminder, the durable
        fallback used when a follow-up Run cannot start, so they survive a
        restart. Owned results are withdrawn instead: their owner closed first.
        Sessions must still be open.
        """
        if self._closed:
            return
        self._closed = True
        await self.stop_workers()
        while self._buckets:
            address, bucket = next(iter(self._buckets.items()))
            pending = [
                notice for notice in bucket.notices.values() if notice.execution_owner is None
            ]
            if pending and self._sessions is not None:
                error = await self._persist_once(address, bucket, pending)
                if error is not None:
                    _LOGGER.error(
                        "Completion persistence failed at shutdown (agent=%s session=%s "
                        "results=%d); results dropped",
                        address.agent_id,
                        address.session_id,
                        len(self._still_pending(bucket, pending)),
                        exc_info=error,
                    )
            for notice in bucket.notices.values():
                if not notice.delivered.done():
                    notice.delivered.cancel()
            self._buckets.pop(address, None)
        self._buckets.clear()
        self._suppressed_origins.clear()


async def _wait_for_terminal_run(run: Run) -> None:
    try:
        await run.wait()
    except Exception:
        # Status and cancel_reason on the Run are the authoritative facts here;
        # completion delivery must continue after failed or cancelled work.
        return


def _claim(notices: list[_CompletionNotice], claimed: bool) -> None:
    """Claim *notices* for the message about to carry them, or release the
    claim when that message did not reach the Session."""
    for notice in notices:
        notice.claimed = claimed


def _join_run(notices: list[_CompletionNotice], run: Run) -> None:
    """Hand *notices* to the active *run*'s next request boundary.

    A notice already in the Session is in every request of a later Run, so
    any answer of *run* counts as reading it.
    """
    for notice in notices:
        notice.boundary_run = run
        if notice.read_after is not None:
            notice.read_after = 0


def _completion_receipts(notices: Sequence[_CompletionNotice]) -> tuple[str, ...]:
    return tuple(
        notice.id
        for notice in notices
        if notice.read_after is None
        and (
            notice.id.startswith("video:")
            or (notice.execution_owner is None and notice.id == f"subagent:{notice.origin_run_id}")
        )
    )


def _subagent_messages(notices: list[_CompletionNotice]) -> tuple[SubAgentMessage, ...]:
    """The display records of the messages *notices* deliver for the first time."""
    return tuple(
        notice.subagent_message
        for notice in notices
        if notice.subagent_message is not None and notice.read_after is None
    )


def _completion_message(notices: list[_CompletionNotice], *, follow_up: bool = False) -> str:
    """The message delivering *notices*; those already in the Session are referred to.

    ``follow_up`` marks the input of a Run started only for this delivery,
    which may end with the silent answer.
    """
    sections = [AUTOMATIC_COMPLETION_GUIDANCE]
    if follow_up:
        sections.append(SILENT_COMPLETION_TEXT)
    if any(notice.read_after is not None for notice in notices):
        sections.extend(("", UNREAD_COMPLETION_TEXT))
    unsent = [notice for notice in notices if notice.read_after is None]
    if unsent:
        sections.extend(("", "Results:"))
        for notice in unsent:
            sections.extend(("", notice.body))
    return "\n".join(sections)
