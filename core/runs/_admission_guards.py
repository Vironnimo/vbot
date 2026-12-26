"""Guard active and pending work across Session, Agent and Project transitions."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from core.runs.run import (
    JsonObject,
    QueuedRunItem,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunStatus,
)
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.runs.run import RunKind
    from core.sessions import ChatSession, ChatSessionManager, SessionAddress


_LOGGER = logging.getLogger("vbot.runs")


def _session_address(project_id: str | None, agent_id: str, session_id: str) -> SessionAddress:
    """Build the ``SessionAddress`` used as this manager's internal session key.

    Imported lazily because ``core.sessions`` imports this package (``RunKind``);
    a module-level import would close an import cycle.
    """
    from core.sessions import SessionAddress

    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


@dataclass(eq=False)
class _AdmissionPreparation:
    """A producer's short reservation while resolving and creating its target."""

    manager: AdmissionGuards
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


class AdmissionGuards:
    """The manager's atomic admission scopes and the work they protect."""

    def __init__(
        self, admission_validator: Callable[[SessionAddress, RunAdmission], None] | None
    ) -> None:
        self._lock = asyncio.Lock()
        self._active_by_session: dict[SessionAddress, Run] = {}
        self._queues: dict[SessionAddress, deque[QueuedRunItem]] = {}
        # Rollback guards protect an already-created Session. An unspecified
        # new-Session id can only allocate a different live Session.
        self._guarded_sessions: dict[SessionAddress, bool] = {}
        self._guarded_agents: set[tuple[str | None, str]] = set()
        self._guarded_projects: set[str] = set()
        self._preparing: set[_AdmissionPreparation] = set()
        self._closed = False
        self._admission_validator = admission_validator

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
