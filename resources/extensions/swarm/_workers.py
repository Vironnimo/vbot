"""Registration-scoped Swarm wake scheduling, title jobs and worker shutdown."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable

from core.database import DatabaseUnavailableError
from core.extensions import ExtensionAPI
from core.extensions.operations import ExtensionHost
from core.runs import RunAdmissionBlockedError
from core.utils.logging import get_logger

from ._change_pacing import ChangePacing
from ._wake_pacing import WakePacing
from .store import SwarmStore, SwarmStoreError

_LOGGER = get_logger("extensions.swarm")
_RETIRED = frozenset({"stale_epoch", "swarm_closed", "swarm_not_found"})


class SwarmWorkers(ABC):
    """Keep schedulers, shielded workers and retries within one live registration."""

    def __init__(self, api: ExtensionAPI) -> None:
        self.api = api
        self.host: ExtensionHost | None = None
        self.store: SwarmStore | None = None
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._title_tasks: set[asyncio.Task[None]] = set()
        self._wake_tasks: dict[str, asyncio.Task[None]] = {}
        self._wake_dirty: set[str] = set()
        self._closing = False
        self._wake_retries: dict[str, asyncio.TimerHandle] = {}
        self._pacing = WakePacing(self._enqueue_wakes)
        self._changes = ChangePacing(self._publish_change)

    @abstractmethod
    async def _drain_wakes(self, swarm_id: str) -> None:
        """Admit continuations for this Swarm's pending work."""

    async def _close_workers(self) -> None:
        self._closing = True
        self._wake_dirty.clear()
        for timer in self._wake_retries.values():
            timer.cancel()
        self._wake_retries.clear()
        self._pacing.close()
        self._changes.close()
        # Wake schedulers await shielded workers; cancel both before awaiting
        # either. A pending title request keeps the stored local title.
        tasks = (*self._cleanup_tasks, *self._title_tasks, *self._wake_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _forget_wakes(self, swarm_id: str) -> None:
        self._wake_dirty.discard(swarm_id)
        if timer := self._wake_retries.pop(swarm_id, None):
            timer.cancel()
        self._pacing.forget(swarm_id)

    def _store(self) -> SwarmStore:
        if self.store is None or self.host is None:
            raise SwarmStoreError("swarm_closed")
        return self.store

    # The open page reloads only what shows a change, so each change names what
    # changed. ``profiles`` names a profile id; ``discussion_posts`` names a
    # Swarm/discussion pair; the other resources name a Swarm
    # id: ``swarms`` its entry in the Swarm list (created, deleted, state, title,
    # settings), ``participants`` their Runs, states and pending messages,
    # ``discussions`` discussions and their members,
    # ``wiki`` its Wiki pages. ``ChangePacing`` publishes each resource and id at
    # most once a second, the first change at once.
    def _changed(self, resource: str, record_id: str, revision: int = 0) -> None:
        if self.host is not None and self.host.publish_change is not None:
            self._changes.changed(resource, record_id, revision)

    def _publish_change(self, resource: str, record_id: str, revision: int) -> None:
        host = self.host
        if host is None or host.publish_change is None:
            return
        try:
            host.publish_change(resource, [record_id], revision)
        except ValueError:
            # The registration retired for a reload or disable, which
            # invalidates every Extension surface itself. The change is
            # already stored, so the call that made it still succeeded.
            _LOGGER.debug("Swarm change not published: registration retired")

    async def _schedule_wakes(self, swarm_id: str) -> None:
        """Admit at most one continuation Run for each durable wake intent."""

        if self._closing:
            return
        self._wake_dirty.add(swarm_id)
        current = self._wake_tasks.get(swarm_id)
        if current is None or current.done():
            current = asyncio.create_task(
                self._run_background(swarm_id, self._drain_wakes(swarm_id)),
                name=f"swarm-wakes:{swarm_id}",
            )
            self._wake_tasks[swarm_id] = current
            current.add_done_callback(
                lambda task: (
                    self._wake_tasks.pop(swarm_id, None)
                    if self._wake_tasks.get(swarm_id) is task
                    else None
                )
            )
        await asyncio.shield(current)

    def _enqueue_wakes(self, swarm_id: str) -> None:
        if self._closing:
            return
        task = asyncio.create_task(
            self._schedule_wakes(swarm_id), name=f"swarm-wake-schedule:{swarm_id}"
        )
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._observe_worker)

    def _enqueue_title(self, swarm_id: str, prompt: str, revision: int) -> None:
        """Name a started Run from its goal without delaying the Start reply."""
        task = asyncio.create_task(
            self._title_swarm(swarm_id, prompt, revision), name=f"swarm-title:{swarm_id}"
        )
        self._title_tasks.add(task)
        task.add_done_callback(self._observe_worker)

    async def _title_swarm(self, swarm_id: str, prompt: str, revision: int) -> None:
        host = self.host
        if host is None or host.temporary_agents is None:
            return
        await host.temporary_agents.title_group(swarm_id, prompt)
        self._changed("swarms", swarm_id, revision)

    def _observe_worker(self, task: asyncio.Task[None]) -> None:
        title = task in self._title_tasks
        tasks = self._title_tasks if title else self._cleanup_tasks
        tasks.discard(task)
        if task.cancelled() or (error := task.exception()) is None:
            return
        if title:
            self.api.logger.warning("Swarm Run title failed (error=%s)", type(error).__name__)
        else:
            self.api.logger.error(
                "Swarm background cleanup failed (error=%s)", type(error).__name__
            )

    async def _run_background(self, swarm_id: str, operation: Awaitable[None]) -> None:
        try:
            await operation
        except asyncio.CancelledError:
            raise
        except SwarmStoreError as error:
            if error.code in _RETIRED:
                return
            self.api.logger.warning(
                "Swarm background operation failed (swarm_id=%s, code=%s)", swarm_id, error.code
            )
            await self._wake_failed(swarm_id)
        except Exception as error:
            if swarm_id not in self._wake_retries and isinstance(
                error, (OSError, DatabaseUnavailableError, RunAdmissionBlockedError)
            ):
                self._wake_retries[swarm_id] = asyncio.get_running_loop().call_later(
                    30, self._retry_wakes, swarm_id
                )
            self.api.logger.error(
                "Swarm background operation failed (swarm_id=%s, error=%s)",
                swarm_id,
                type(error).__name__,
            )
            await self._wake_failed(swarm_id)

    def _retry_wakes(self, swarm_id: str) -> None:
        self._wake_retries.pop(swarm_id, None)
        self._enqueue_wakes(swarm_id)

    async def _wake_failed(self, swarm_id: str) -> None:
        try:
            swarm = await self._store().get_swarm(swarm_id)
            if swarm["state"] in {"running", "idle"}:
                await self._store().set_swarm_state(swarm_id, "needs_attention")
                self._changed("swarms", swarm_id, swarm["settings_revision"])
        except SwarmStoreError as error:
            if error.code not in _RETIRED:
                raise
