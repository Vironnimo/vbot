"""Session Queue mutations, waiting reservations and steering delivery."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from core.runs._admission_guards import AdmissionGuards, _session_address
from core.runs.run import (
    ActiveRunError,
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
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.sessions import SessionAddress

_LOGGER = logging.getLogger("vbot.runs")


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


class RunQueue(AdmissionGuards):
    """Serialize queue changes per Session and account for system-wide capacity."""

    def __init__(
        self,
        *,
        input_withdrawer: Callable[[SessionAddress, str], Awaitable[bool]] | None,
        waiting_work_limit: int,
        admission_validator: Callable[[SessionAddress, RunAdmission], None] | None,
    ) -> None:
        super().__init__(admission_validator)
        self._queue_locks: WeakValueDictionary[SessionAddress, asyncio.Lock] = WeakValueDictionary()
        self._paused_queues: Counter[SessionAddress] = Counter()
        self._waiting_work_admissions: dict[str, WaitingWorkAdmission] = {}
        # Slots reserved while a queued input is durably accepted.
        self._pending_waiting_scopes: list[str | None] = []
        self._input_queued_callbacks: list[Callable[[SessionAddress], None]] = []
        self._queue_changed_callbacks: list[Callable[[SessionAddress], None]] = []
        self._owner_queue_callbacks: list[Callable[[SessionAddress], None]] = []
        self._waiting_work_limit = waiting_work_limit
        self._queues_cleared = asyncio.Event()
        self._input_withdrawer = input_withdrawer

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

    def _queue_lock(self, address: SessionAddress) -> asyncio.Lock:
        return self._queue_locks.setdefault(address, asyncio.Lock())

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
        if (
            run.cancel_requested
            or run.status != RunStatus.RUNNING
            or self._active_by_session.get(address) is not run
            or address in self._paused_queues
        ):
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
            # An earlier append or the Queue lock can yield to removal or an
            # owner change. Claim only input that still belongs to this Run.
            async with self._queue_lock(address):
                if self._closed or address in self._paused_queues:
                    break
                run.raise_if_cancelled()
                if item not in self.pending_steering(run):
                    continue
                if item.future.done() and item.admission.accessor_input_id is None:
                    continue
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

    def active_run(self, *, agent_id: str, session_id: str, project_id: str | None) -> Run | None:
        """Return the active run for a session, if one exists."""
        address = _session_address(project_id, agent_id, session_id)
        run = self._active_by_session.get(address)
        if run is None or run.status != RunStatus.RUNNING:
            return None
        return run
