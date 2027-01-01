"""Admission, Queue coordination and lifecycle ownership for Session Runs."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal, cast

from core.runs._admission_guards import _session_address
from core.runs._queue import RunQueue as _RunQueue
from core.runs._queue import _notify, _subscribe
from core.runs._settlement import RunPersistence as RunPersistence
from core.runs._settlement import execute_run
from core.runs.run import (
    DEFAULT_COMPLETED_RUN_RETENTION_LIMIT,
    DEFAULT_RUN_ADMISSION,
    DEFAULT_RUN_EVENT_RETENTION_LIMIT,
    DEFAULT_WAITING_WORK_LIMIT,
    ActiveRunError,
    ApprovalAnswer,
    JsonObject,
    QueuedRunItem,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutor,
    RunNotFoundError,
    RunStatus,
    WaitingWorkAdmission,
    WaitingWorkLimitError,
)
from core.utils.ids import new_id
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.runs.run import RunExecutionOwner
    from core.sessions import SessionAddress

_LOGGER = logging.getLogger("vbot.runs")


class ChatRunManager(_RunQueue):
    """Coordinate Runs with optional persistence supplied at construction.

    Runtime supplies its Session manager. Omitting persistence creates an
    in-memory manager; constructing Chat consumers never changes that choice.
    """

    def __init__(
        self,
        *,
        persistence: RunPersistence | None = None,
        input_withdrawer: Callable[[SessionAddress, str], Awaitable[bool]] | None = None,
        unadmitted_input_withdrawer: Callable[[SessionAddress, str], Awaitable[bool]] | None = None,
        completed_run_retention_limit: int = DEFAULT_COMPLETED_RUN_RETENTION_LIMIT,
        run_event_retention_limit: int = DEFAULT_RUN_EVENT_RETENTION_LIMIT,
        waiting_work_limit: int = DEFAULT_WAITING_WORK_LIMIT,
        admission_validator: Callable[[SessionAddress, RunAdmission], None] | None = None,
    ) -> None:
        if completed_run_retention_limit < 1:
            raise ValueError("completed_run_retention_limit must be positive")
        if run_event_retention_limit < 1:
            raise ValueError("run_event_retention_limit must be positive")
        if waiting_work_limit < 1:
            raise ValueError("waiting_work_limit must be positive")
        from core.runs._approvals import RunApprovals

        self._approvals = RunApprovals(
            persistence.record_approval_wait if persistence is not None else None,
            persistence.record_refused_approval if persistence is not None else None,
        )
        super().__init__(
            input_withdrawer=input_withdrawer,
            waiting_work_limit=waiting_work_limit,
            admission_validator=admission_validator,
        )
        self._runs: dict[str, Run] = {}
        self._run_started_callbacks: list[Callable[[Run], None]] = []
        self._run_finished_callbacks: list[Callable[[Run], None]] = []
        self._completed_run_retention_limit = completed_run_retention_limit
        self._run_event_retention_limit = run_event_retention_limit
        self._persistence = persistence
        self._unadmitted_input_withdrawer = unadmitted_input_withdrawer or input_withdrawer
        self._work_span_reader: Callable[[SessionAddress], tuple[datetime, str] | None] | None = (
            None
        )

    def approvals_snapshot(self) -> JsonObject:
        """Return the process-live operator requests and their revision."""
        return self._approvals.snapshot()

    def add_approvals_changed_callback(
        self, callback: Callable[[JsonObject], None]
    ) -> Callable[[], None]:
        return self._approvals.subscribe(callback)

    def add_unanswered_approvals(self, requests: Sequence[JsonObject]) -> None:
        """Report the requests a restart dropped unanswered (``recover_interrupted_runs``)."""
        self._approvals.add_unanswered(requests)

    def forget_unanswered_approval(self, run_id: str) -> None:
        """Stop reporting the dropped request of *run_id* once the user read that Run."""
        self._approvals.forget_unanswered(run_id)

    def resolve_approval(self, request_id: str, decision: str) -> bool:
        if decision not in ("allow", "reject"):
            raise ValueError("decision must be allow or reject")
        return self._approvals.resolve(request_id, cast(Literal["allow", "reject"], decision))

    async def remember_approval(
        self, request_id: str, save: Callable[[JsonObject], Awaitable[None]], *, folder_read: bool
    ) -> bool:
        return await settle_before_cancelling(
            self._approvals.remember(request_id, save, folder_read=folder_read)
        )

    async def request_approval(
        self,
        run: Run,
        payload: JsonObject,
        keys: Sequence[str],
        rejected_keys: Sequence[str],
        *,
        recheck: Callable[[], Awaitable[bool]] | None = None,
    ) -> ApprovalAnswer:
        return await self._approvals.request(run, payload, keys, rejected_keys, recheck)

    async def refuse_approval(self, run: Run, payload: JsonObject) -> None:
        """Note a request the Run refused without asking: nobody approves during it."""
        await self._approvals.refuse(run, payload)

    def add_run_started_callback(self, callback: Callable[[Run], None]) -> Callable[[], None]:
        """Register a callback invoked whenever this manager starts a Run."""
        return _subscribe(self._run_started_callbacks, callback)

    def add_run_finished_callback(self, callback: Callable[[Run], None]) -> Callable[[], None]:
        """Register a callback invoked once a Run of this manager has finished.

        It runs after the Run's terminal event, once the Session is released and
        the next queued item, if any, has started. Returns the unsubscribe function.
        """
        return _subscribe(self._run_finished_callbacks, callback)

    def bind_work_span(
        self, reader: Callable[[SessionAddress], tuple[datetime, str] | None] | None
    ) -> None:
        """Record each finishing Run's work span start and id in its terminal timing.

        Session activity owns the work span and binds its reader once it exists
        (``None`` unbinds). The reader returns (start, id) for the Session's
        current work span or ``None`` when none is known.
        Accessors show the Runs of one work span as one piece of work.
        """
        self._work_span_reader = reader

    async def start(
        self,
        address: SessionAddress,
        executor: RunExecutor,
        *,
        admission: RunAdmission = DEFAULT_RUN_ADMISSION,
    ) -> Run:
        """Start one run if the session has no active run.

        ``address`` is the required session identity (see ``SessionAddress``);
        the created ``Run`` reads its project anchor, agent, and session from
        it. ``admission`` carries the immutable origin/activity decisions.
        """
        async with self._queue_lock(address):
            if self._closed:
                raise RunAdmissionBlockedError("run manager is shutting down")
            self._ensure_run_admission_allowed_locked(address, admission)
            if address in self._paused_queues:
                raise RunAdmissionBlockedError("session is stopping work")
            active_run = self._active_by_session.get(address)
            waiting = self._queues.get(address)
            # Only a previously committed root carrier can precede waiting
            # human inputs. It cannot displace an active Run or another owner.
            resumes_first = (
                admission.resume_carrier
                and admission.owner is not None
                and admission.owner_carrier is not None
                and waiting
                and all(
                    item.admission.reserve_start is not None
                    and item.admission.owner is not None
                    and replace(item.admission.owner, epoch=admission.owner.epoch)
                    == admission.owner
                    for item in waiting
                )
            )
            if (active_run is not None and active_run.status == RunStatus.RUNNING) or (
                waiting and not resumes_first
            ):
                raise ActiveRunError(f"session already has an active run: {address.session_id}")
            return self._start_run_locked(
                address=address,
                executor=executor,
                admission=admission,
            )

    async def enqueue(
        self,
        address: SessionAddress,
        executor: RunExecutor,
        *,
        display_content: str = "",
        editable: bool = False,
        steerable: bool = False,
        internal: bool = False,
        waiting_work_admission: WaitingWorkAdmission | None = None,
        admission: RunAdmission = DEFAULT_RUN_ADMISSION,
        item_id: str | None = None,
        created_at: str | None = None,
        steering: bool = False,
        persist_input: Callable[[], Awaitable[None]] | None = None,
    ) -> QueuedRunItem:
        """Start immediately when idle or append one item to the session queue."""
        future: asyncio.Future[Run] = asyncio.get_running_loop().create_future()
        item = QueuedRunItem(
            item_id=item_id or new_id("que"),
            display_content=display_content,
            executor=executor,
            internal=internal,
            future=future,
            editable=editable,
            steerable=steerable,
            admission=admission,
            steering=steering,
        )
        if created_at is not None:
            item.created_at = created_at

        def remove_abandoned_item(_completed_future: asyncio.Future[Run]) -> None:
            # Awaiting a bare Future propagates task cancellation into that Future.
            # The Future has one owner, so cancellation means the accepted work was
            # abandoned and must not remain queued to execute without a consumer.
            if item.abandoned:
                self.remove_queued(
                    address.agent_id,
                    address.session_id,
                    item.item_id,
                    project_id=address.project_id,
                )

        item.future.add_done_callback(remove_abandoned_item)

        async with self._queue_lock(address):
            if self._closed:
                item.future.cancel()
                raise RunAdmissionBlockedError("run manager is shutting down")
            try:
                self._ensure_run_admission_allowed_locked(address, admission)
            except RunAdmissionBlockedError:
                item.future.cancel()
                raise
            active_run = self._active_by_session.get(address)
            if (
                admission.reserve_start is None
                and (active_run is None or active_run.status != RunStatus.RUNNING)
                and not self._queues.get(address)
                and address not in self._paused_queues
            ):
                self._consume_waiting_work_admission(waiting_work_admission)
                executor = item.executor
                if persist_input is not None:
                    # A refusing preparer must leave no receipt for work we cannot start.
                    if admission.prepare_executor is not None:
                        executor = admission.prepare_executor(executor)
                        admission = replace(admission, prepare_executor=None)
                    await self._persist_admission(address, admission, persist_input)
                run = self._start_run_locked(
                    address=address,
                    executor=executor,
                    queue_item_id=item.item_id,
                    admission=admission,
                )
                item.future.set_result(run)
                return item

            waiting_scope = self._consume_waiting_work_admission(waiting_work_admission)
            if waiting_scope is None and self._waiting_work_count() >= self._waiting_work_limit:
                _LOGGER.warning(
                    "Run rejected by global waiting-work limit (agent=%s session=%s limit=%d)",
                    address.agent_id,
                    address.session_id,
                    self._waiting_work_limit,
                )
                item.future.cancel()
                raise WaitingWorkLimitError("global waiting work limit reached")

            item.waiting_scope = waiting_scope
            # Reservations and queued items share the limit even while a durable
            # acceptance yields to Channel ingress, which reserves synchronously.
            self._pending_waiting_scopes.append(waiting_scope)
            try:
                if persist_input is not None:
                    await self._persist_admission(address, admission, persist_input)
                queue = self._queues.setdefault(address, deque())
                queue.append(item)
            finally:
                self._pending_waiting_scopes.remove(waiting_scope)
            if admission.reserve_start is not None and len(queue) == 1:
                # The durable item must be visible before asking for capacity.
                # A concurrent wake now either sees it or precedes the reservation.
                await self._drain_next_locked(address)
                if item.future.done():
                    return item
            if item.steering:
                self._release_steering_waits(address)
            _notify(self._input_queued_callbacks, address, "Queued input callback failed")
            self._notify_queue_changed(address)
            _LOGGER.debug(
                "Run queued for busy session (agent=%s session=%s queue_depth=%d)",
                address.agent_id,
                address.session_id,
                len(queue),
            )
            return item

    def restore_queued_inputs(self, inputs: Sequence[tuple[SessionAddress, QueuedRunItem]]) -> None:
        """Install durable input projections atomically on the owning Event Loop.

        Bootstrap calls this without yielding before automatic producers can run.
        Accepted work retains its place even if the current waiting limit shrank.
        """
        if self._closed:
            raise RunAdmissionBlockedError("run manager is shutting down")
        for address, item in inputs:
            active = self._active_by_session.get(address)
            if (
                item.admission.reserve_start is None
                and (active is None or active.status != RunStatus.RUNNING)
                and not self._queues.get(address)
                and address not in self._paused_queues
            ):
                run = self._start_run_locked(
                    address=address,
                    executor=item.executor,
                    queue_item_id=item.item_id,
                    admission=item.admission,
                )
                item.future.set_result(run)
            else:
                self._queues.setdefault(address, deque()).append(item)
                if item.steering:
                    self._release_steering_waits(address)
                self._notify_queue_changed(address)

    async def bind_owned_inputs(self, address: SessionAddress, owner: RunExecutionOwner) -> None:
        """Attach staged receipts only to their exact root, or park them on group close."""
        async with self._queue_lock(address):
            if self._closed:
                return
            changed = False
            for item in tuple(self._queues.get(address, ())):
                previous = item.admission.owner
                if (
                    item.admission.reserve_start is not None
                    and previous is not None
                    and previous != owner
                    and replace(previous, epoch=owner.epoch) == owner
                ):
                    async with item.steering_commit:
                        item.admission = replace(item.admission, owner=owner)
                        changed = True
            if changed:
                self._release_steering_waits(address)
                self._notify_queue_changed(address, by_owner=True)
            if owner.epoch:
                await self._drain_next_locked(address)

    @asynccontextmanager
    async def pause_queue(self, address: SessionAddress) -> AsyncIterator[None]:
        """Accept queued work while preventing Run starts and steering delivery."""
        async with self._queue_lock(address):
            self._paused_queues[address] += 1
        try:
            yield
        finally:
            await settle_before_cancelling(self._resume_queue(address))

    async def _resume_queue(self, address: SessionAddress) -> None:
        async with self._queue_lock(address):
            self._paused_queues[address] -= 1
            if not self._paused_queues[address]:
                del self._paused_queues[address]
                self._release_steering_waits(address)
                await self._drain_next_locked(address)

    def get(self, run_id: str) -> Run:
        """Return a run by id."""
        try:
            return self._runs[run_id]
        except KeyError as exc:
            raise RunNotFoundError(f"run not found: {run_id}") from exc

    async def cancel(
        self, run_id: str, reason: str | None = None, *, initiator: str | None = None
    ) -> Run:
        """Request cancellation and wait until the run reaches a terminal state."""
        run = self.get(run_id)
        run.request_cancel(reason=reason, initiator=initiator)
        await run._done.wait()  # noqa: SLF001 - manager owns run lifecycle internals.
        return run

    def cancel_by_session(
        self,
        agent_id: str,
        session_id: str,
        *,
        project_id: str | None,
        reason: str | None = None,
        initiator: str | None = None,
    ) -> Run:
        """Request cancellation for the active run in one session."""
        address = _session_address(project_id, agent_id, session_id)
        run = self._active_by_session.get(address)
        if run is None or run.status != RunStatus.RUNNING:
            raise RunNotFoundError(f"no active run for agent '{agent_id}' session '{session_id}'")
        run.request_cancel(reason=reason, initiator=initiator)
        return run

    def is_running(self, run_id: str) -> bool:
        """Whether the Run *run_id* is still running; an unknown Run is not."""
        run = self._runs.get(run_id)
        return run is not None and run.status == RunStatus.RUNNING

    def active_runs(self) -> list[Run]:
        """Return a snapshot of every currently running run across all sessions.

        Mirrors :meth:`active_run` for callers that need the full set (for
        example, the WebSocket handshake snapshot sent to a freshly connected
        client). Entries whose status has moved off ``RUNNING`` since being
        recorded are filtered out; the returned list is a fresh list, so
        callers may mutate it without affecting the manager.
        """
        return [run for run in self._active_by_session.values() if run.status == RunStatus.RUNNING]

    async def aclose(self) -> None:
        """Reject new work, cancel queued items, and drain every active Run."""
        await settle_before_cancelling(self._close_and_drain())

    async def _close_and_drain(self) -> None:
        self._closed = True
        # New edits and withdrawals wait outside their Session locks until the
        # projections are gone. Only mutations already in flight can still write.
        for lock in list(self._queue_locks.values()):
            async with lock:
                pass
        for queue in self._queues.values():
            for item in queue:
                if not item.future.done():
                    item.future.cancel()
        queued_addresses = tuple(self._queues)
        self._queues.clear()
        for address in queued_addresses:
            self._notify_queue_changed(address)
        self._queues_cleared.set()
        self._waiting_work_admissions.clear()
        active_runs = list(self._active_by_session.values())
        for run in active_runs:
            run.request_cancel(reason="shutdown", initiator="shutdown")
        active_tasks = [
            run._task  # noqa: SLF001 - manager owns Run execution tasks.
            for run in active_runs
            if run._task is not None  # noqa: SLF001
        ]
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)

    async def _execute(
        self,
        run: Run,
        address: SessionAddress,
        executor: RunExecutor,
        settlement: Callable[[Run | None], Awaitable[None]] | None,
    ) -> None:
        abort = await execute_run(self, run, address, executor, settlement)
        try:
            async with self._queue_lock(address):
                if self._active_by_session.get(address) is run:
                    self._active_by_session.pop(address, None)
                self._prune_terminal_runs_locked()
                await self._drain_next_locked(address)
        finally:
            self._notify_run_finished(run)
        if abort is not None:
            raise abort

    async def _drain_next_locked(self, address: SessionAddress) -> None:
        if self._closed:
            closed_queue = self._queues.pop(address, ())
            for item in closed_queue:
                if not item.future.done():
                    item.future.cancel()
            if closed_queue:
                self._notify_queue_changed(address)
            return
        if address in self._paused_queues:
            return
        active_run = self._active_by_session.get(address)
        if active_run is not None and active_run.status == RunStatus.RUNNING:
            return

        queue = self._queues.get(address)
        if not queue:
            self._queues.pop(address, None)
            return

        if any(pending.steering for pending in queue):
            # Selected input no Run took starts first; the stable sort keeps
            # Queue order within both groups, and the rest of the selection
            # reaches the new Run at its first Model request.
            queue = deque(sorted(queue, key=lambda pending: not pending.steering))
            self._queues[address] = queue
        while queue:
            item = queue[0]
            settlement = None
            reservation_error: BaseException | None = None
            if item.admission.reserve_start is not None:
                owner = item.admission.owner
                if owner is None or not owner.epoch:
                    return
                try:
                    settlement = await item.admission.reserve_start(owner)
                except (Exception, asyncio.CancelledError) as error:
                    if self._closed:
                        # The owner's shutdown can interrupt this reservation.
                        # Leave its unstarted receipt for revalidation at restart.
                        if not isinstance(
                            error, (asyncio.CancelledError, RunAdmissionBlockedError)
                        ):
                            _LOGGER.exception(
                                "Queue reservation failed during shutdown (item=%s)", item.item_id
                            )
                        return
                    reservation_error = error
                else:
                    if settlement is None:
                        return
                    if self._closed:
                        # Shutdown took ownership of the Queue during reservation.
                        await self._release_start_reservation(address, item, settlement)
                        return
            queue.popleft()
            self._notify_queue_changed(address, by_owner=reservation_error is not None)
            # The cancellation callback normally removes an abandoned item
            # immediately. This guard closes the same-tick race where the
            # active Run drains before that callback gets its event-loop turn.
            if item.future.done() and item.admission.accessor_input_id is None:
                continue
            if not queue:
                self._queues.pop(address, None)

            try:
                if reservation_error is not None:
                    raise reservation_error
                self._ensure_run_admission_allowed_locked(address, item.admission)
                run = self._start_run_locked(
                    address=address,
                    executor=item.executor,
                    queue_item_id=item.item_id,
                    admission=item.admission,
                    settlement=settlement,
                )
            except (Exception, asyncio.CancelledError) as error:
                if settlement is not None:
                    await self._release_start_reservation(address, item, settlement)
                if not isinstance(error, RunAdmissionBlockedError):
                    _LOGGER.exception(
                        "Queued Run could not start (agent=%s session=%s item=%s)",
                        address.agent_id,
                        address.session_id,
                        item.item_id,
                    )
                withdraw = self._unadmitted_input_withdrawer
                if item.admission.accessor_input_id is not None and withdraw is not None:
                    try:
                        await withdraw(address, item.admission.accessor_input_id)
                    except Exception, asyncio.CancelledError:
                        _LOGGER.exception(
                            "Queue receipt withdrawal failed (agent=%s session=%s item=%s)",
                            address.agent_id,
                            address.session_id,
                            item.item_id,
                        )
                if not item.future.done():
                    item.future.set_exception(error)
                # Shutdown may have begun while the failed receipt was being
                # withdrawn. Leave the remaining inputs to _close_and_drain.
                if self._closed:
                    return
                continue
            if not item.future.done():
                item.future.set_result(run)
            return

        self._queues.pop(address, None)

    @staticmethod
    async def _release_start_reservation(
        address: SessionAddress,
        item: QueuedRunItem,
        settlement: Callable[[Run | None], Awaitable[None]],
    ) -> None:
        # A failed owner cleanup cannot take over the item's outcome, skip
        # receipt withdrawal or leave the rest of the Queue without a drainer.
        try:
            await settlement(None)
        except Exception, asyncio.CancelledError:
            _LOGGER.exception(
                "Queue reservation release failed (agent=%s session=%s item=%s)",
                address.agent_id,
                address.session_id,
                item.item_id,
            )

    def _start_run_locked(
        self,
        *,
        address: SessionAddress,
        executor: RunExecutor,
        queue_item_id: str | None = None,
        admission: RunAdmission = DEFAULT_RUN_ADMISSION,
        settlement: Callable[[Run | None], Awaitable[None]] | None = None,
    ) -> Run:
        # The address is the single source of the run's identity: the project
        # anchor, agent, and session all come from it, so a drained queue item
        # can never start under a different anchor than it was enqueued for.
        if admission.reserve_start is not None and settlement is None:
            raise RunAdmissionBlockedError("An owned Chat input needs its owner reservation.")
        if admission.prepare_executor is not None:
            executor = admission.prepare_executor(executor)
        run = Run(
            run_id=new_id("run"),
            agent_id=address.agent_id,
            session_id=address.session_id,
            project_id=address.project_id,
            working_project_id=admission.working_project_id,
            run_kind=admission.run_kind,
            contributes_to_agent_activity=admission.contributes_to_agent_activity,
            work_id=admission.work_id,
            execution_owner=admission.owner,
            execution_input_id=admission.input_id,
            owner_carrier=admission.owner_carrier,
            accessor_input_id=admission.accessor_input_id,
            source_session_id=admission.source_session_id,
            parent_source=admission.parent_source,
            expected_session_generation_id=admission.expected_session_generation_id,
            completion_activity=admission.completion_activity,
            schedule_id=admission.schedule_id,
            schedule_scope=admission.schedule_scope,
            run_overrides=admission.run_overrides,
            notification_policy=admission.notification_policy,
            steering_pending=lambda run: not self._closed and bool(self.pending_steering(run)),
            event_retention_limit=self._run_event_retention_limit,
            history_edit=admission.history_edit,
            auto_resume_of=admission.auto_resume_of,
            retry_of=admission.retry_of,
        )
        run._started_from_queue_item_id = queue_item_id  # noqa: SLF001 - run carries its own start origin.
        # Create the task before registering the Run: a failure here leaves no
        # active Session entry behind. The task cannot run before this returns.
        task = asyncio.create_task(
            self._execute(run, address, executor, settlement), name=f"run:{run.id}"
        )
        task.add_done_callback(lambda finished: self._execution_done(run, finished))
        self._active_by_session[address] = run
        self._runs[run.id] = run
        run.set_task(task)
        self._notify_run_started(run)
        return run

    @staticmethod
    def _execution_done(run: Run, task: asyncio.Task[None]) -> None:
        # A failed Task retains the execution traceback after its error is retrieved.
        run._task = None  # noqa: SLF001 - manager owns Run execution tasks.
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.error("Run task aborted (task=%s)", task.get_name(), exc_info=error)

    def _notify_run_started(self, run: Run) -> None:
        _notify(self._run_started_callbacks, run, "Run start callback failed")

    def _notify_run_finished(self, run: Run) -> None:
        self._approvals.finish(run)
        _notify(self._run_finished_callbacks, run, "Run finish callback failed")

    def _prune_terminal_runs_locked(self) -> None:
        terminal_run_ids = [
            run_id for run_id, run in self._runs.items() if run.status != RunStatus.RUNNING
        ]
        overflow = len(terminal_run_ids) - self._completed_run_retention_limit
        for run_id in terminal_run_ids[: max(0, overflow)]:
            self._runs.pop(run_id, None)
