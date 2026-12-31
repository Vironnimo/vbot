"""Background result submission, request-boundary delivery and fallback persistence."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from core.automation._completion_followup import (
    _COMPLETION_RETRY_INITIAL_SECONDS,
    _schedule_options,
    _wait_for_terminal_run,
    deliver_follow_ups,
)
from core.automation._completion_receipts import (
    AUTOMATIC_COMPLETION_GUIDANCE as AUTOMATIC_COMPLETION_GUIDANCE,
)
from core.automation._completion_receipts import (
    SILENT_COMPLETION_TEXT as SILENT_COMPLETION_TEXT,
)
from core.automation._completion_receipts import (
    UNREAD_COMPLETION_TEXT as UNREAD_COMPLETION_TEXT,
)
from core.automation._completion_receipts import (
    CompletionChangedCallback,
    _claim,
    _completion_message,
    _completion_receipts,
    _CompletionBucket,
    _CompletionNotice,
    _join_run,
    _subagent_messages,
)
from core.chat import ChatLoop, ChatMessage, ReplySurface, reply_surface_from_note
from core.chat.events import record_display_note
from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX, SubAgentMessage
from core.runs import (
    ChatRunManager,
    Run,
    RunAdmissionBlockedError,
    RunContinuationSource,
    RunExecutionOwner,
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

_SUPPRESSED_ORIGIN_LIMIT = 256


_COMPLETION_RETRY_MAX_SECONDS = 30.0


# Tests patch this seam instead of the process-wide asyncio.sleep.
_sleep = asyncio.sleep


# Raise RunAdmissionBlockedError when an execution owner can no longer receive work.
OwnedCompletionValidator = Callable[[SessionAddress, RunExecutionOwner], None]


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
            bucket = self._buckets[address] = _CompletionBucket(address, self._changed)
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

    @staticmethod
    async def _retry_delay(delay: float) -> float:
        """Back off failed persistence, source lookups and blocked follow-up admission."""
        await _sleep(delay)
        return min(delay * 2, _COMPLETION_RETRY_MAX_SECONDS)

    def _start_delivery(self, bucket: _CompletionBucket) -> None:
        if not self._stopping and (bucket.delivery_task is None or bucket.delivery_task.done()):
            bucket.delivery_task = asyncio.create_task(
                deliver_follow_ups(self, bucket),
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
        for notice in bucket.still_pending(notices):
            target = addresses.get(notice.expected_session_generation_id or "")
            if target is None or target == bucket.address:
                continue
            destination = self._buckets.setdefault(target, _CompletionBucket(target, self._changed))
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
            pending = bucket.still_pending(pending)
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
            remaining = bucket.still_pending(pending)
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
        bucket.acknowledge([notice for notice in pending if not notice.wake])
        # Waking notices stay pending until the Model answered this request.
        for notice in pending:
            if notice.wake:
                notice.confirm()
        return message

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
            bucket.fail(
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
            retry_delay = await self._retry_delay(retry_delay)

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
            bucket.fail(
                notices,
                RuntimeError("completion delivery Session service is unavailable"),
            )
            return None
        # This write bypasses Run admission, so an owned notice is checked
        # again: its owner may have gone stale since submission.
        pending = self._reject_inadmissible_owned(address, bucket, bucket.still_pending(notices))
        if error := await self._follow_moved_sessions(bucket, pending):
            return error
        pending = bucket.still_pending(pending)
        if not pending:
            return None

        async with sessions.write_lock(address):
            pending = bucket.still_pending(notices)
            # A request already carried these; the Session holds them.
            bucket.acknowledge([notice for notice in pending if notice.read_after is not None])
            pending = bucket.still_pending(pending)
            if not pending:
                return None
            try:
                session = await sessions.get_async(address)
            except SessionNotFoundError as error:
                if relocation_error := await self._follow_moved_sessions(bucket, pending):
                    return relocation_error
                pending = bucket.still_pending(pending)
                # There is no durable target left. A terminal delivery
                # failure lets producers release their process-local state.
                bucket.fail(pending, error)
                return None
            except Exception as error:
                return error
            # Results withdrawn meanwhile stay out of the note.
            pending = bucket.still_pending(pending)
            if any(
                notice.expected_session_generation_id not in (None, session.generation_id)
                for notice in pending
            ):
                if relocation_error := await self._follow_moved_sessions(bucket, pending):
                    return relocation_error
                pending = bucket.still_pending(pending)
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
                    address, bucket, bucket.still_pending(pending)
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
                    bucket.fail(bucket.still_pending(pending), error)
                    return None
                if isinstance(error, Exception):
                    return error
                raise
            note = replace(
                ChatMessage.note(
                    _completion_message(pending),
                    subagent_messages=_subagent_messages(pending),
                ),
                completion_receipts=_completion_receipts(pending),
            )

            async def append_note() -> None:
                # A successor can already be working when a non-waking
                # Sub-Agent message arrives. Publish only its display record.
                if note.subagent_messages and self._active_run(address) is not None:
                    assert session.generation_id is not None
                    await record_display_note(
                        sessions,
                        self._run_manager,
                        address,
                        lambda _: note,
                        expected_generation_id=session.generation_id,
                    )
                else:
                    await session.append_many_async(
                        [note], expected_generation_id=session.generation_id
                    )

            append = asyncio.create_task(append_note())
            try:
                await asyncio.shield(append)
            except asyncio.CancelledError:
                # Closing cancels delivery workers, but a started append still
                # lands. Settle it before the write lock is released so closing
                # never persists the same results twice.
                await asyncio.wait((append,))
                if not append.cancelled() and append.exception() is None:
                    bucket.acknowledge(pending)
                else:
                    _claim(pending, False)
                raise
            except Exception as error:
                _claim(pending, False)
                if isinstance(error, SessionNotFoundError):
                    if relocation_error := await self._follow_moved_sessions(bucket, pending):
                        return relocation_error
                    bucket.fail(bucket.still_pending(pending), error)
                    return None
                return error
            bucket.acknowledge(pending)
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
        bucket.fail(stale, SessionNotFoundError("The completion's Session was replaced"))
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
                        len(bucket.still_pending(pending)),
                        exc_info=error,
                    )
            for notice in bucket.notices.values():
                if not notice.delivered.done():
                    notice.delivered.cancel()
            self._buckets.pop(address, None)
        self._buckets.clear()
        self._suppressed_origins.clear()
