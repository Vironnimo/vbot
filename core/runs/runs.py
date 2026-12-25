"""Admission, Queue coordination and lifecycle ownership for Session Runs."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol, cast
from weakref import WeakValueDictionary

from core.runs._errors import error_message
from core.runs._timeline import is_silent_answer
from core.runs.run import (
    DEFAULT_COMPLETED_RUN_RETENTION_LIMIT,
    DEFAULT_RUN_ADMISSION,
    DEFAULT_RUN_EVENT_RETENTION_LIMIT,
    DEFAULT_WAITING_WORK_LIMIT,
    RUN_STARTED_EVENT,
    ActiveRunError,
    ApprovalAnswer,
    JsonObject,
    QueuedRunItem,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutor,
    RunInterruptedError,
    RunNotFoundError,
    RunStatus,
    WaitingWorkAdmission,
    WaitingWorkLimitError,
)
from core.utils.ids import new_id
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.runs.run import RunExecutionOwner, RunKind
    from core.sessions import ChatSession, ChatSessionManager, SessionAddress


_LOGGER = logging.getLogger("vbot.runs")


def _session_address(project_id: str | None, agent_id: str, session_id: str) -> SessionAddress:
    """Build the ``SessionAddress`` used as this manager's internal session key.

    Imported lazily because ``core.sessions`` imports this package (``RunKind``);
    a module-level import would close an import cycle.
    """
    from core.sessions import SessionAddress

    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


def _subscribe[T](
    callbacks: list[Callable[[T], None]], callback: Callable[[T], None]
) -> Callable[[], None]:
    callbacks.append(callback)

    def remove_callback() -> None:
        if callback in callbacks:
            callbacks.remove(callback)

    return remove_callback


def _notify[T](callbacks: list[Callable[[T], None]], run: T, failure: str) -> None:
    for callback in list(callbacks):
        try:
            callback(run)
        except Exception, asyncio.CancelledError:
            _LOGGER.warning(failure, exc_info=True)


def _decide_completion_activity(run: Run, status: RunStatus, result: object) -> None:
    """Let the admission's decision set whether the finished Run counts as activity.

    It runs before the completion is recorded and its terminal event is emitted,
    so the Session completion, the event and its observers agree. A failing
    decision keeps the flag the Run was admitted with. A Run that completed
    with the silent answer never counts: no one is shown that answer.
    """
    try:
        if status is RunStatus.COMPLETED and is_silent_answer(_answer_text(result)):
            run.contributes_to_agent_activity = False
        elif run.completion_activity is not None:
            run.contributes_to_agent_activity = bool(run.completion_activity(status, result))
    except Exception, asyncio.CancelledError:
        _LOGGER.warning("Completion activity decision failed for Run %s", run.id, exc_info=True)


def _answer_text(result: object) -> str | None:
    """The text of a Run result's final Assistant message, or None."""
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        return "".join(block.text for block in content if getattr(block, "type", None) == "text")
    return None


class RunPersistence(Protocol):
    async def start_run(self, run: Run) -> None: ...

    async def finish_run(
        self, run: Run, status: str, payload: JsonObject, *, completion_reason: str | None
    ) -> JsonObject:
        """Persist the Run's completion; *completion_reason* says why it stopped early.

        It is the cancel reason of a cancelled Run and the cause of an
        interrupted one, otherwise ``None``.
        """
        ...

    async def record_approval_wait(
        self, run: Run, request_id: str, wait: JsonObject | None
    ) -> None:
        """Note that *run* waits for approval request *request_id* (*wait* summarizes it).

        ``None`` ends that wait. A restart reports the wait as unanswered.
        """
        ...

    async def record_refused_approval(self, run: Run, refused: JsonObject) -> None:
        """Add a request *run* refused without asking to its Run summary's list."""
        ...


@dataclass(eq=False)
class _AdmissionPreparation:
    """A producer's short reservation while resolving and creating its target."""

    manager: ChatRunManager
    agent_id: str
    project_id: str | None
    session_id: str | None
    working_project_id: str | None = None
    changed_projects: set[str] = field(default_factory=set)

    async def bind_working_project(self, project_id: str | None) -> None:
        async with self.manager._lock:
            if self not in self.manager._preparing or self.manager._closed:
                raise RunAdmissionBlockedError("run manager is shutting down")
            if project_id is not None and (
                project_id in self.changed_projects or project_id in self.manager._guarded_projects
            ):
                raise RunAdmissionBlockedError(
                    "run admission is blocked while its Session, Agent, or Project is transitioning"
                )
            self.working_project_id = project_id

    async def bind_session(self, session_id: str) -> None:
        """Narrow a new-Session reservation once its creating write returned its id."""
        async with self.manager._lock:
            if self not in self.manager._preparing:
                raise RunAdmissionBlockedError("run admission preparation already ended")
            if self.session_id not in (None, session_id):
                raise ValueError("admission preparation cannot change its Session")
            self.session_id = session_id

    async def create_session(
        self,
        sessions: ChatSessionManager,
        *,
        metadata: JsonObject,
        working_project_id: str | None,
        actor: str | None = None,
        ssh_directory: SshDirectory | None = None,
        run_kind: RunKind | None = None,
    ) -> ChatSession:
        """Bind the allocated generation or discard it if its caller is cancelled."""
        creation = asyncio.create_task(
            sessions.create_async(
                self.agent_id,
                session_id=self.session_id,
                project_id=self.project_id,
                metadata=metadata,
                working_project_id=working_project_id,
                actor=actor,
                ssh_directory=ssh_directory,
                run_kind=run_kind,
            )
        )
        try:
            session = await settle_before_cancelling(creation)
            await self.bind_session(session.id)
            return session
        except asyncio.CancelledError:
            if not creation.cancelled() and creation.exception() is None:
                await settle_before_cancelling(self.discard_created(sessions, creation.result()))
            raise

    async def discard_created(self, sessions: ChatSessionManager, session: ChatSession) -> None:
        """Release preparation and discard only the unused generation we created."""
        self.release()
        assert session.generation_id is not None
        try:
            async with self.manager.session_admission_guard(session.address, created_session=True):
                await sessions.run_async(
                    sessions.discard_unused, session.address, session.generation_id
                )
        except RunAdmissionBlockedError:
            pass  # Another preparation or Run holds the Session.
        except Exception:
            _LOGGER.warning("Could not discard unused Session %s", session.address, exc_info=True)

    def release(self) -> None:
        """Hand off installed work without a cancellation point on context exit."""
        # All checks of this Event Loop's reservations are synchronous. Removal
        # can only relax a guard and must not suspend before returning a new Run.
        self.manager._preparing.discard(self)

    def includes(self, address: SessionAddress, *, created_session: bool = False) -> bool:
        return (
            self.project_id == address.project_id
            and self.agent_id == address.agent_id
            and (
                self.session_id == address.session_id
                or (self.session_id is None and not created_session)
            )
        )


class ChatRunManager:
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
        self._lock = asyncio.Lock()
        self._queue_locks: WeakValueDictionary[SessionAddress, asyncio.Lock] = WeakValueDictionary()
        self._active_by_session: dict[SessionAddress, Run] = {}
        self._queues: dict[SessionAddress, deque[QueuedRunItem]] = {}
        self._paused_queues: Counter[SessionAddress] = Counter()
        # Rollback guards protect an already-created Session. An unspecified
        # new-Session id can only allocate a different live Session.
        self._guarded_sessions: dict[SessionAddress, bool] = {}
        self._guarded_agents: set[tuple[str | None, str]] = set()
        self._guarded_projects: set[str] = set()
        self._preparing: set[_AdmissionPreparation] = set()
        self._waiting_work_admissions: dict[str, WaitingWorkAdmission] = {}
        # Slots reserved while a queued input is durably accepted.
        self._pending_waiting_scopes: list[str | None] = []
        self._runs: dict[str, Run] = {}
        self._run_started_callbacks: list[Callable[[Run], None]] = []
        self._run_finished_callbacks: list[Callable[[Run], None]] = []
        self._input_queued_callbacks: list[Callable[[SessionAddress], None]] = []
        self._queue_changed_callbacks: list[Callable[[SessionAddress], None]] = []
        self._owner_queue_callbacks: list[Callable[[SessionAddress], None]] = []
        self._completed_run_retention_limit = completed_run_retention_limit
        self._run_event_retention_limit = run_event_retention_limit
        self._waiting_work_limit = waiting_work_limit
        self._closed = False
        self._queues_cleared = asyncio.Event()
        self._persistence = persistence
        self._input_withdrawer = input_withdrawer
        self._unadmitted_input_withdrawer = unadmitted_input_withdrawer or input_withdrawer
        self._admission_validator = admission_validator
        self._work_span_reader: Callable[[SessionAddress], datetime | None] | None = None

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

    def reserve_waiting_work(
        self,
        *,
        scope: str,
        scope_limit: int,
    ) -> WaitingWorkAdmission:
        """Reserve one waiting-work slot before expensive ingress processing.

        Reservations cover work that has been accepted by an ingress path but
        cannot yet become a queued Run, for example a channel attachment that
        must not be downloaded until capacity is known. A reservation later
        moves atomically into :meth:`enqueue` or is released when processing
        starts without creating a Run.
        """
        if not scope:
            raise ValueError("waiting work scope must not be empty")
        if scope_limit < 1:
            raise ValueError("waiting work scope_limit must be positive")
        if self._closed:
            raise RunAdmissionBlockedError("run manager is shutting down")

        waiting_count = self._waiting_work_count()
        if waiting_count >= self._waiting_work_limit:
            _LOGGER.warning(
                "Waiting work rejected by global limit (scope=%s waiting=%d limit=%d)",
                scope,
                waiting_count,
                self._waiting_work_limit,
            )
            raise WaitingWorkLimitError("global waiting work limit reached")

        scoped_waiting_count = self._waiting_work_count_for_scope(scope)
        if scoped_waiting_count >= scope_limit:
            _LOGGER.warning(
                "Waiting work rejected by scope limit (scope=%s waiting=%d limit=%d)",
                scope,
                scoped_waiting_count,
                scope_limit,
            )
            raise WaitingWorkLimitError("waiting work scope limit reached")

        admission = WaitingWorkAdmission(id=str(uuid.uuid4()), scope=scope)
        self._waiting_work_admissions[admission.id] = admission
        return admission

    def release_waiting_work(self, admission: WaitingWorkAdmission) -> bool:
        """Release an unused ingress reservation, returning whether it was held."""
        current = self._waiting_work_admissions.get(admission.id)
        if current != admission:
            return False
        self._waiting_work_admissions.pop(admission.id)
        return True

    def waiting_work_count(self) -> int:
        """Return the system-wide number of tasks waiting for processing."""
        return self._waiting_work_count()

    def add_run_started_callback(self, callback: Callable[[Run], None]) -> Callable[[], None]:
        """Register a callback invoked whenever this manager starts a Run."""
        return _subscribe(self._run_started_callbacks, callback)

    def add_run_finished_callback(self, callback: Callable[[Run], None]) -> Callable[[], None]:
        """Register a callback invoked once a Run of this manager has finished.

        It runs after the Run's terminal event, once the Session is released and
        the next queued item, if any, has started. Returns the unsubscribe function.
        """
        return _subscribe(self._run_finished_callbacks, callback)

    def bind_work_span(self, reader: Callable[[SessionAddress], datetime | None] | None) -> None:
        """Record each finishing Run's work span start in its terminal timing.

        Session activity owns the work span and binds its reader once it exists
        (``None`` unbinds). The reader returns when the Session's current work
        span began, or ``None`` when none is known; the Run then records none.
        Accessors show the Runs of one work span as one piece of work.
        """
        self._work_span_reader = reader

    def add_input_queued_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        """Observe accepted input queued behind a Run, after durable admission.

        Waiting Tools use this to release the Run so it can receive its input.
        The callback is synchronous and does not change queue ownership.
        """
        return _subscribe(self._input_queued_callbacks, callback)

    def add_queue_changed_callback(
        self, callback: Callable[[SessionAddress], None], *, owner_changes_only: bool = False
    ) -> Callable[[], None]:
        """Observe live changes, optionally only those the owner makes outside Chat RPCs."""
        return _subscribe(
            self._owner_queue_callbacks if owner_changes_only else self._queue_changed_callbacks,
            callback,
        )

    def _notify_queue_changed(self, address: SessionAddress, *, by_owner: bool = False) -> None:
        _notify(self._queue_changed_callbacks, address, "Queue change callback failed")
        if by_owner:
            _notify(self._owner_queue_callbacks, address, "Owner Queue change callback failed")

    @asynccontextmanager
    async def prepare_admission(
        self, agent_id: str, *, project_id: str | None, session_id: str | None = None
    ) -> AsyncIterator[_AdmissionPreparation]:
        """Keep target lifecycle stable from preflight through Run/Queue installation.

        This does not reserve a Run slot or block other producers. Until a new
        Session has an id, its Agent scope conservatively excludes Session moves.
        Bind the resolved Working Project before creating or mutating the Session.
        """
        preparation = _AdmissionPreparation(self, agent_id, project_id, session_id)
        async with self._lock:
            if self._closed or (
                (project_id, agent_id) in self._guarded_agents
                or project_id in self._guarded_projects
                or any(
                    preparation.includes(address, created_session=created_session)
                    for address, created_session in self._guarded_sessions.items()
                )
            ):
                raise RunAdmissionBlockedError(
                    "run admission is blocked while its Session, Agent, or Project is transitioning"
                )
            preparation.changed_projects.update(self._guarded_projects)
            self._preparing.add(preparation)
        try:
            yield preparation
        finally:
            preparation.release()

    @asynccontextmanager
    async def session_admission_guard(
        self,
        *session_addresses: SessionAddress,
        created_session: bool = False,
    ) -> AsyncIterator[None]:
        """Hold one atomic no-Run boundary across a Session transition.

        Every supplied Session must be idle when the guard is acquired. While
        held, both immediate starts and queued admission are rejected. Supplying
        source and destination addresses together protects an Agent Takeover
        through the destination divider/note writes as one transition. A caller
        compensating its own creation may set ``created_session``: preparations
        for other newly allocated Sessions cannot be using that generation.
        """
        guarded_sessions = frozenset(session_addresses)
        if not guarded_sessions:
            raise ValueError("session admission guard requires at least one session")

        async with self._lock:
            if any(
                self._has_activity_for_session_locked(address)
                or any(
                    preparation.includes(address, created_session=created_session)
                    for preparation in self._preparing
                )
                or self._run_admission_is_guarded_locked(address, working_project_id=None)
                for address in guarded_sessions
            ):
                raise RunAdmissionBlockedError(
                    "session transition conflicts with active, queued, or guarded work"
                )
            self._guarded_sessions.update(dict.fromkeys(guarded_sessions, created_session))
        try:
            yield
        finally:
            await settle_before_cancelling(self._release_session_admission_guard(guarded_sessions))

    @asynccontextmanager
    async def agent_admission_guard(
        self, agent_id: str, *, project_id: str | None
    ) -> AsyncIterator[None]:
        """Hold one atomic no-Run boundary across an Agent removal."""
        agent_key = (project_id, agent_id)
        async with self._lock:
            conflicts_with_guard = (
                agent_key in self._guarded_agents
                or any(
                    guarded.project_id == project_id and guarded.agent_id == agent_id
                    for guarded in self._guarded_sessions
                )
                or (project_id is not None and project_id in self._guarded_projects)
            )
            if (
                conflicts_with_guard
                or self._has_activity_for_agent_locked(agent_key)
                or any(
                    (preparation.project_id, preparation.agent_id) == agent_key
                    for preparation in self._preparing
                )
            ):
                raise RunAdmissionBlockedError(
                    "agent removal conflicts with active, queued, or guarded work"
                )
            self._guarded_agents.add(agent_key)
        try:
            yield
        finally:
            await settle_before_cancelling(self._release_agent_admission_guard(agent_key))

    @asynccontextmanager
    async def project_admission_guard(self, project_id: str) -> AsyncIterator[None]:
        """Hold one atomic no-Run boundary across a Project removal.

        The boundary covers both Project-owned Sessions and Identity-Agent work
        whose internal working Project is the removed Project.
        """
        async with self._lock:
            conflicts_with_guard = (
                project_id in self._guarded_projects
                or any(guarded.project_id == project_id for guarded in self._guarded_sessions)
                or any(
                    guarded_project_id == project_id
                    for guarded_project_id, _agent_id in self._guarded_agents
                )
            )
            if (
                conflicts_with_guard
                or self._has_activity_for_project_locked(project_id)
                or any(
                    project_id in (preparation.project_id, preparation.working_project_id)
                    for preparation in self._preparing
                )
            ):
                raise RunAdmissionBlockedError(
                    "project removal conflicts with active, queued, or guarded work"
                )
            self._guarded_projects.add(project_id)
            for preparation in self._preparing:
                preparation.changed_projects.add(project_id)
        try:
            yield
        finally:
            await settle_before_cancelling(self._release_project_admission_guard(project_id))

    def _queue_lock(self, address: SessionAddress) -> asyncio.Lock:
        return self._queue_locks.setdefault(address, asyncio.Lock())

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

    async def _persist_admission(
        self,
        address: SessionAddress,
        admission: RunAdmission,
        persist: Callable[[], Awaitable[None]],
    ) -> None:
        # Lifecycle guards see the incoming work until the Session lock installs
        # its Run or Queue item. Unrelated Sessions can admit work in parallel.
        reservation = _AdmissionPreparation(
            self,
            address.agent_id,
            address.project_id,
            address.session_id,
            admission.working_project_id,
        )
        self._preparing.add(reservation)
        try:
            await persist()
        finally:
            reservation.release()

    def _consume_waiting_work_admission(self, admission: WaitingWorkAdmission | None) -> str | None:
        """Remove one held reservation and return its scope for a queued Run."""
        if admission is None:
            return None
        current = self._waiting_work_admissions.get(admission.id)
        if current != admission:
            raise ValueError("waiting work admission is no longer active")
        self._waiting_work_admissions.pop(admission.id)
        return admission.scope

    def _waiting_work_count(self) -> int:
        return (
            len(self._waiting_work_admissions)
            + len(self._pending_waiting_scopes)
            + sum(len(queue) for queue in self._queues.values())
        )

    def _waiting_work_count_for_scope(self, scope: str) -> int:
        return (
            sum(admission.scope == scope for admission in self._waiting_work_admissions.values())
            + sum(item.waiting_scope == scope for queue in self._queues.values() for item in queue)
            + sum(pending_scope == scope for pending_scope in self._pending_waiting_scopes)
        )

    def list_queued(
        self, agent_id: str, session_id: str, *, project_id: str | None
    ) -> list[QueuedRunItem]:
        """Return queued items for one session in FIFO order."""
        address = _session_address(project_id, agent_id, session_id)
        return list(self._queues.get(address, ()))

    def all_queued(self) -> list[tuple[SessionAddress, QueuedRunItem]]:
        """Return a fresh snapshot of queued items across every session."""
        return [(address, item) for address, queue in self._queues.items() for item in queue]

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

    @asynccontextmanager
    async def queued_input_mutation(self, address: SessionAddress) -> AsyncIterator[None]:
        """Serialize durable Queue changes with admission and drain.

        Chat persists its captured payload while holding this short boundary;
        no Model or Tool work may run inside it.
        """
        if self._closed:
            await self._queues_cleared.wait()
        async with self._queue_lock(address):
            yield

    async def clear_queued_async(
        self, agent_id: str, session_id: str, *, project_id: str | None
    ) -> int:
        """Durably withdraw accepted input before clearing its RAM projection."""
        address = _session_address(project_id, agent_id, session_id)
        return await self.clear_queued_many((address,))

    async def clear_queued_many(
        self, addresses: Sequence[SessionAddress], *, parked_group: tuple[str, str] | None = None
    ) -> int:
        """Withdraw several Queues before a tree's cancellation cleanup can run."""
        if self._closed:
            await self._queues_cleared.wait()
            return 0
        async with AsyncExitStack() as locks:
            for address in sorted(
                set(addresses), key=lambda a: (a.project_id or "", a.agent_id, a.session_id)
            ):
                await locks.enter_async_context(self._queue_lock(address))

            async def clear() -> int:
                withdrawn = 0
                for address in addresses:
                    for item in list(self._queues.get(address, ())):
                        if parked_group is not None:
                            owner = item.admission.owner
                            if (
                                item.admission.reserve_start is None
                                or owner is None
                                or owner.epoch
                                or (owner.extension, owner.group_id) != parked_group
                            ):
                                continue
                        async with item.steering_commit:
                            # The append may have finished while clear waited for it.
                            if item.withdrawn or item not in self._queues.get(address, ()):
                                continue
                            if item.admission.accessor_input_id is not None:
                                if self._input_withdrawer is None:
                                    raise RuntimeError("durable input withdrawal is unavailable")
                                await self._input_withdrawer(
                                    address, item.admission.accessor_input_id
                                )
                            if item.steering_in_flight:
                                item.withdrawn = True
                                withdrawn += 1
                            elif self.remove_queued(
                                address.agent_id,
                                address.session_id,
                                item.item_id,
                                project_id=address.project_id,
                            ):
                                withdrawn += 1
                return withdrawn

            return await settle_before_cancelling(clear())

    def remove_queued(
        self, agent_id: str, session_id: str, item_id: str, *, project_id: str | None
    ) -> bool:
        """Remove one queued item if present."""
        address = _session_address(project_id, agent_id, session_id)
        queue = self._queues.get(address)
        if queue is None:
            return False

        for item in queue:
            if item.item_id != item_id:
                continue
            if item.steering_in_flight:
                return False
            queue.remove(item)
            if not item.future.done():
                item.future.cancel()
            if not queue:
                self._queues.pop(address, None)
            self._notify_queue_changed(address, by_owner=item.parked)
            return True
        return False

    def clear_queued(self, agent_id: str, session_id: str, *, project_id: str | None) -> int:
        """Remove every queued item of one Session; return how many were withdrawn.

        Input whose steering append is in flight cannot leave the Queue during that
        I/O; it is withdrawn instead and leaves it when the append ends, so it never
        starts a Run of its own.
        """
        address = _session_address(project_id, agent_id, session_id)
        withdrawn = 0
        for item in list(self._queues.get(address, ())):
            if item.steering_in_flight:
                item.withdrawn = True
                withdrawn += 1
            elif self.remove_queued(agent_id, session_id, item.item_id, project_id=project_id):
                withdrawn += 1
        return withdrawn

    def update_queued(
        self,
        agent_id: str,
        session_id: str,
        item_id: str,
        new_executor: RunExecutor,
        new_display_content: str,
        *,
        project_id: str | None,
        editable: bool | None = None,
    ) -> bool:
        """Replace the queued executor and display text for one item."""
        address = _session_address(project_id, agent_id, session_id)
        queue = self._queues.get(address)
        if queue is None:
            return False

        for item in queue:
            if item.item_id != item_id:
                continue
            if item.steering or not item.editable:
                return False
            item.executor = new_executor
            item.display_content = new_display_content
            if editable is not None:
                item.editable = editable
            return True
        return False

    def steer_queued(
        self,
        agent_id: str,
        session_id: str,
        item_id: str,
        *,
        project_id: str | None,
    ) -> QueuedRunItem:
        """Select queued input for the Session's next Model request.

        Whichever Run is active takes it at its next safe boundary; input no Run
        takes before the active one ends starts the next Run ahead of the Queue.
        """
        for item in self.list_queued(agent_id, session_id, project_id=project_id):
            if item.item_id != item_id:
                continue
            if not self.can_steer(
                item,
                self.active_run(agent_id=agent_id, session_id=session_id, project_id=project_id),
            ):
                raise ActiveRunError("this queued input cannot steer this Run")
            self.commit_steering_selection(_session_address(project_id, agent_id, session_id), item)
            return item
        raise RunNotFoundError(f"queued item not found: {item_id}")

    def commit_steering_selection(self, address: SessionAddress, item: QueuedRunItem) -> None:
        """Publish an eligible selection after any durable write under the Queue lock."""
        if item.steering:
            return
        item.steering = True
        self._release_steering_waits(address)
        _LOGGER.debug(
            "Queue steering requested (agent=%s session=%s item=%s)",
            address.agent_id,
            address.session_id,
            item.item_id,
        )

    def _release_steering_waits(self, address: SessionAddress) -> None:
        run = self._active_by_session.get(address)
        if run is not None:
            run.release_tool_waits_for_steering()

    @staticmethod
    def can_steer(item: QueuedRunItem, run: Run | None) -> bool:
        if not item.steerable or item.internal:
            return False
        owner = item.admission.owner
        if owner is None:
            return True
        return (
            item.admission.reserve_start is not None
            and item.admission.accessor_input_id is not None
            and run is not None
            and owner == run.execution_owner
            and owner.generation_id == run.expected_session_generation_id
            and item.admission.working_project_id == run.working_project_id
        )

    def pending_steering(self, run: Run) -> list[QueuedRunItem]:
        """Snapshot selected input this Run can take, in Queue order.

        An owned Run takes only human input for its exact root and live epoch.
        """
        address = _session_address(run.project_id, run.agent_id, run.session_id)
        if run.cancel_requested or address in self._paused_queues:
            return []
        return [
            item
            for item in self._queues.get(address, ())
            if item.steering
            and self.can_steer(item, run)
            and item.admission.owner == run.execution_owner
            and not item.withdrawn
            and not item.abandoned
            and item.admission.working_project_id == run.working_project_id
        ]

    async def deliver_steering(
        self, run: Run, persist: Callable[[QueuedRunItem], Awaitable[bool | None]]
    ) -> bool:
        """Deliver selected items. Persistence returns False for withdrawn or deferred input."""
        delivered = False
        address = _session_address(run.project_id, run.agent_id, run.session_id)
        for item in self.pending_steering(run):
            # Claim selection together with Queue mutations, so a durable removal
            # already in progress can finish before this item starts preparing.
            async with self._queue_lock(address):
                if self._closed or address in self._paused_queues:
                    break
                if item not in self._queues.get(address, ()):
                    continue
                if item.future.done() and item.admission.accessor_input_id is None:
                    continue
                run.raise_if_cancelled()
                item.steering_in_flight = True
            try:
                try:
                    persisted = await persist(item)
                except RunAdmissionBlockedError as error:
                    # A revoked origin rejects only that input, never the running
                    # turn or a later input in the same selection.
                    item.withdrawn = True
                    if not item.future.done():
                        item.future.set_exception(error)
                    continue
                if persisted is False:
                    if not item.steering and item in self._queues.get(address, ()):
                        self._notify_queue_changed(
                            address, by_owner=item.admission.reserve_start is not None
                        )
                    continue
                # A new Parent input replaces its predecessor's continuation
                # source only once Chat has durably accepted the steering.
                run.parent_source = item.admission.parent_source
                queue = self._queues.get(address)
                if queue is not None and item in queue:
                    queue.remove(item)
                    if not queue:
                        self._queues.pop(address, None)
                    self._notify_queue_changed(address)
                if not item.future.done():
                    item.future.set_result(run)
                delivered = True
            finally:
                item.steering_in_flight = False
                if item.withdrawn or item.abandoned:
                    self._drop_withdrawn(run, item)
        return delivered

    def _drop_withdrawn(self, run: Run, item: QueuedRunItem) -> None:
        """Take a withdrawn item out of the Queue after an append that did not finish."""
        address = _session_address(run.project_id, run.agent_id, run.session_id)
        queue = self._queues.get(address)
        if queue is not None and item in queue:
            queue.remove(item)
            if not queue:
                self._queues.pop(address, None)
            self._notify_queue_changed(address, by_owner=item.parked)
        if not item.future.done():
            item.future.cancel()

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

    def active_run(self, *, agent_id: str, session_id: str, project_id: str | None) -> Run | None:
        """Return the active run for a session, if one exists."""
        address = _session_address(project_id, agent_id, session_id)
        run = self._active_by_session.get(address)
        if run is None or run.status != RunStatus.RUNNING:
            return None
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

    def has_activity_for_agent(self, agent_id: str, *, project_id: str | None) -> bool:
        """Return whether an agent owns any running run or queued run item.

        The check spans every session of the ``(project_id, agent_id)`` pair —
        one agent in one anchor scope. Scoping by project keeps same-named agents
        apart: an active run of identity ``builder`` must not block removing an
        unrelated project whose team also has a ``builder``, and vice versa.
        """
        return self._has_activity_for_agent_locked((project_id, agent_id))

    def has_activity_for_working_project(self, project_id: str) -> bool:
        """Return whether active or queued work depends on one Project."""
        return self._has_activity_for_working_project_locked(project_id)

    def has_activity_for_session(
        self, agent_id: str, session_id: str, *, project_id: str | None
    ) -> bool:
        """Return a snapshot of whether one Session owns active or queued work.

        The session-scoped counterpart to :meth:`has_activity_for_agent`, keyed
        on the exact ``SessionAddress`` both the active-run and the queue maps
        use. Destructive lifecycle workflows use
        :meth:`session_admission_guard` instead because this snapshot alone
        cannot prevent a new Run from entering after the check.
        """
        address = _session_address(project_id, agent_id, session_id)
        return self._has_activity_for_session_locked(address)

    def _ensure_run_admission_allowed_locked(
        self, address: SessionAddress, admission: RunAdmission
    ) -> None:
        if self._run_admission_is_guarded_locked(address, admission.working_project_id):
            raise RunAdmissionBlockedError(
                "run admission is blocked while its Session, Agent, or Project is transitioning"
            )
        if (
            admission.owner is not None
            and admission.accessor_input_id is not None
            and admission.reserve_start is None
        ):
            raise RunAdmissionBlockedError("An owned Chat input needs its owner reservation.")
        if self._admission_validator is not None:
            self._admission_validator(address, admission)

    def _run_admission_is_guarded_locked(
        self, address: SessionAddress, working_project_id: str | None
    ) -> bool:
        return (
            address in self._guarded_sessions
            or (address.project_id, address.agent_id) in self._guarded_agents
            or (address.project_id is not None and address.project_id in self._guarded_projects)
            or (working_project_id is not None and working_project_id in self._guarded_projects)
        )

    def _has_activity_for_session_locked(self, address: SessionAddress) -> bool:
        active_run = self._active_by_session.get(address)
        if active_run is not None and active_run.status == RunStatus.RUNNING:
            return True
        return bool(self._queues.get(address))

    def _has_activity_for_agent_locked(self, agent_key: tuple[str | None, str]) -> bool:
        project_id, agent_id = agent_key
        if any(
            active_address.project_id == project_id
            and active_address.agent_id == agent_id
            and run.status == RunStatus.RUNNING
            for active_address, run in self._active_by_session.items()
        ):
            return True
        return any(
            queued_address.project_id == project_id
            and queued_address.agent_id == agent_id
            and bool(queue)
            for queued_address, queue in self._queues.items()
        )

    def _has_activity_for_working_project_locked(self, project_id: str) -> bool:
        if any(
            run.status == RunStatus.RUNNING and run.working_project_id == project_id
            for run in self._active_by_session.values()
        ):
            return True
        return any(
            item.admission.working_project_id == project_id
            for queue in self._queues.values()
            for item in queue
        )

    def _has_activity_for_project_locked(self, project_id: str) -> bool:
        if self._has_activity_for_working_project_locked(project_id):
            return True
        if any(
            active_address.project_id == project_id and run.status == RunStatus.RUNNING
            for active_address, run in self._active_by_session.items()
        ):
            return True
        return any(
            queued_address.project_id == project_id and bool(queue)
            for queued_address, queue in self._queues.items()
        )

    async def _release_session_admission_guard(
        self, guarded_sessions: frozenset[SessionAddress]
    ) -> None:
        async with self._lock:
            for address in guarded_sessions:
                del self._guarded_sessions[address]

    async def _release_agent_admission_guard(self, agent_key: tuple[str | None, str]) -> None:
        async with self._lock:
            self._guarded_agents.remove(agent_key)

    async def _release_project_admission_guard(self, project_id: str) -> None:
        async with self._lock:
            self._guarded_projects.remove(project_id)

    async def _execute(
        self,
        run: Run,
        address: SessionAddress,
        executor: RunExecutor,
        settlement: Callable[[Run | None], Awaitable[None]] | None,
    ) -> None:
        # This synchronous first step closes the create-task/immediate-cancel
        # race. A cancellation requested before entry deliberately did not cancel
        # the task; the check inside the try below then performs normal terminal
        # bookkeeping without ever entering the caller's executor.
        run._execution_started = True  # noqa: SLF001 - manager owns run lifecycle internals.
        timing_started_at = datetime.now(UTC)
        timing_started_perf = time.perf_counter()

        abort: BaseException | None = None
        notification_errors: list[str] = []

        def defer_abort(exc: BaseException) -> None:
            # A process-level abort from an optional completion step must
            # propagate only after terminal publication and Queue release.
            nonlocal abort
            if abort is None:
                abort = exc
            notification_errors.append(error_message(exc) or type(exc).__name__)

        def terminal_timing() -> JsonObject:
            completed_at = datetime.now(UTC)
            duration_ms = max(0, round((time.perf_counter() - timing_started_perf) * 1000))
            timing: JsonObject = {
                "started_at": format_canonical_timestamp(timing_started_at),
                "completed_at": format_canonical_timestamp(completed_at),
                "duration_ms": duration_ms,
            }
            reader = self._work_span_reader
            if reader is not None:
                try:
                    work_started_at = reader(address)
                    if work_started_at is not None:
                        timing["work_started_at"] = format_canonical_timestamp(work_started_at)
                except Exception, asyncio.CancelledError:
                    _LOGGER.warning("Work span unavailable for Run %s", run.id, exc_info=True)
                except BaseException as exc:
                    defer_abort(exc)
            return timing

        def terminal_extras() -> JsonObject:
            extras: JsonObject = dict(run.terminal_payload_extras)
            extras["iteration_count"] = run.iteration_count
            extras["timing"] = terminal_timing()
            return extras

        result = None
        error: BaseException | None = None
        status = RunStatus.COMPLETED

        async def admit() -> None:
            try:
                if self._persistence is not None:
                    await self._persistence.start_run(run)
                run._mark_admitted()  # noqa: SLF001 - manager owns run lifecycle internals.
            finally:
                run.owner_carrier = None
                if settlement is not None:
                    await settlement(run if run._admitted.is_set() else None)  # noqa: SLF001

        try:
            if self._persistence is not None or settlement is not None:
                # Commit and publish the exact Run before any executor work.
                await settle_before_cancelling(admit())
            else:
                await admit()
            run.raise_if_cancelled()
            started_payload: JsonObject = {"status": RunStatus.RUNNING.value}
            if run._started_from_queue_item_id is not None:  # noqa: SLF001
                started_payload["queue_item_id"] = run._started_from_queue_item_id  # noqa: SLF001
            run.emit(RUN_STARTED_EVENT, started_payload)
            result = await executor(run)
        except RunInterruptedError as exc:
            status, error = RunStatus.INTERRUPTED, exc
        except asyncio.CancelledError as exc:
            status, error = RunStatus.CANCELLED, exc
        except Exception as exc:
            status, error = RunStatus.FAILED, exc
        except BaseException as exc:
            status, abort = RunStatus.CANCELLED, exc
        finally:
            try:
                if (
                    run.cancel_requested
                    or status == RunStatus.CANCELLED
                    or run._cancel_cleanup_futures  # noqa: SLF001
                ):
                    # The executor can request its own cancellation and return
                    # without yielding. Consume that pending cancellation here,
                    # before it can interrupt cleanup or the terminal commit.
                    await finish_despite_cancel(run._wait_for_cancel_cleanup())  # noqa: SLF001
                # Cancelling one Tool leaves the outcome intact. A Run-wide
                # Stop can still arrive while that Tool is cleaning up.
                if run.cancel_requested:
                    status = RunStatus.CANCELLED
            except BaseException as exc:
                status, abort = RunStatus.CANCELLED, exc
            run._completion_started = True  # noqa: SLF001 - freeze outcome before the commit.
            try:
                _decide_completion_activity(run, status, result)
            except BaseException as exc:
                defer_abort(exc)
            try:
                notification_errors.extend(await run.finalize_completion(status))
            except BaseException as exc:
                defer_abort(exc)
            payload = terminal_extras()
            try:
                usage = getattr(result, "usage", None)
                if usage:
                    payload["usage"] = usage
            except Exception, asyncio.CancelledError:
                _LOGGER.warning("Result usage unavailable for Run %s", run.id, exc_info=True)
            except BaseException as exc:
                defer_abort(exc)
            try:
                if self._persistence is not None and run._admitted.is_set():  # noqa: SLF001
                    if status == RunStatus.CANCELLED:
                        reason = run.cancel_reason
                    elif isinstance(error, RunInterruptedError):
                        reason = error.cause
                    else:
                        reason = None
                    payload.update(
                        await self._persistence.finish_run(
                            run, status.value, payload, completion_reason=reason
                        )
                    )
                elif self._persistence is not None:
                    payload["history_persisted"] = False
                    withdraw = self._unadmitted_input_withdrawer
                    if run.accessor_input_id is not None and withdraw is not None:
                        await withdraw(address, run.accessor_input_id)
            except Exception as exc:
                # No terminal acknowledgement may claim a durable completion
                # when its transaction failed. The running row is recoverable.
                # The terminal line logs this failure with its traceback.
                status, error = RunStatus.FAILED, exc
                payload["history_persisted"] = False
            except BaseException as exc:
                status, abort = RunStatus.CANCELLED, exc
                payload["history_persisted"] = False
            try:
                notification_errors.extend(await run.notify_completion(status))
            except BaseException as exc:
                defer_abort(exc)
            if notification_errors:
                payload["completion_notification_errors"] = notification_errors
            if run._cancel_cleanup_futures:  # noqa: SLF001
                # Finalizers, persistence and observers can yield to late
                # registrations. Drain them under the original deadline, with
                # no scheduling gap between the last check and publication.
                try:
                    await run._wait_for_cancel_cleanup()  # noqa: SLF001
                except BaseException as exc:
                    abort = exc
            if status == RunStatus.CANCELLED:
                run.mark_cancelled(payload_extras=payload)
            elif status == RunStatus.INTERRUPTED:
                assert isinstance(error, RunInterruptedError)
                run.mark_interrupted(error, payload_extras=payload)
            elif status == RunStatus.FAILED:
                assert isinstance(error, Exception)
                run.mark_failed(error, payload_extras=payload)
            else:
                run.mark_completed(result, payload_extras=payload)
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
