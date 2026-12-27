"""Allocate per-generation activity files and retain their live watchers."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from core.runs import Run
from core.sessions import SessionAddress
from core.storage.temp_files import artifact_owner, subagent_artifact_owner
from core.subagents.activity import SubAgentActivity
from core.subagents.links import SubAgentLink
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices


_LOGGER = get_logger("subagents")
_ACTIVITY_CREATE_TIMEOUT_SECONDS = 1.0
_ACTIVITY_LOOKUPS = BoundedWorkerPool(name="subagent-activity-lookup", max_workers=2, daemon=True)


@dataclass
class _ActivityCreation:
    task: asyncio.Task[SubAgentActivity | None]
    address: SessionAddress
    waiters: int = 0


class SubAgentActivities:
    """Own the activity file of each Sub-Agent Session in this process."""

    def __init__(self, runtime: RuntimeServices) -> None:
        self._runtime = runtime
        self._namespace = secrets.token_bytes(16)
        self._files: WeakValueDictionary[Path, SubAgentActivity] = WeakValueDictionary()
        self._watchers: set[asyncio.Task[None]] = set()
        self._allocated = False
        self._pending_gaps: OrderedDict[Path, None] = OrderedDict()
        self._creating: dict[Path, _ActivityCreation] = {}
        self._slow_writer: asyncio.Task[SubAgentActivity | None] | None = None

    def _file_path(
        self,
        address: SessionAddress,
        generation_id: str | None,
        parent: SessionAddress,
        parent_generation_id: str | None,
    ) -> Path:
        # A restarted server and a replacement generation must each get a new transcript.
        child = generation_id or artifact_owner(
            address.project_id, address.agent_id, address.session_id
        )
        name = hashlib.blake2b(child.encode(), key=self._namespace, digest_size=16).hexdigest()
        owner = (
            subagent_artifact_owner(parent_generation_id)
            if parent_generation_id
            else artifact_owner(parent.project_id, parent.agent_id, parent.session_id)
        )
        return self._runtime.storage.temporary_files.root / "subagents" / owner / f"{name}.md"

    async def ensure(
        self,
        address: SessionAddress,
        generation_id: str | None,
        *,
        parent: SessionAddress,
        parent_generation_id: str | None = None,
    ) -> SubAgentActivity | None:
        """Return the Session's activity file, creating it on first use.

        The file lies in the temporary-file folder of *parent*, which reads it.
        """
        key = self._file_path(address, generation_id, parent, parent_generation_id)
        if (activity := self._files.get(key)) is not None:
            return activity
        if self._slow_writer is not None and not self._slow_writer.done():
            return None
        creation = self._creating.get(key)
        if creation is None:
            task = asyncio.create_task(
                SubAgentActivity.create(
                    self._runtime.storage.temporary_files,
                    agent_id=address.agent_id,
                    session_id=address.session_id,
                    path=key,
                    pending_gaps=self._pending_gaps,
                )
            )
            creation = self._creating[key] = _ActivityCreation(task, address)
            task.add_done_callback(lambda _done: self._finish_creation(key, creation))
        creation.waiters += 1
        try:
            async with asyncio.timeout(_ACTIVITY_CREATE_TIMEOUT_SECONDS):
                activity = await asyncio.shield(creation.task)
            if activity is not None and key not in self._files:
                self._files[key] = activity
                self._allocated = True
                # An allocation alone can outlive the Run that requested it. Runs and
                # deliveries acquire their own leases on the same ordered writer.
                activity.release()
            return activity
        except TimeoutError:
            if self._slow_writer is None or self._slow_writer.done():
                _LOGGER.warning("Sub-Agent activity writer delayed; continuing without a file")
            self._slow_writer = creation.task
            return None
        except Exception:
            # Report the shared allocation failure once when its waiters settle.
            return None
        finally:
            creation.waiters -= 1
            self._finish_creation(key, creation)

    def _finish_creation(self, key: Path, creation: _ActivityCreation) -> None:
        task = creation.task
        if self._slow_writer is task and task.done():
            self._slow_writer = None
            _LOGGER.info("Sub-Agent activity writer available again")
        if creation.waiters or not task.done() or self._creating.get(key) is not creation:
            return
        del self._creating[key]
        if task.cancelled():
            return
        if error := task.exception():
            _LOGGER.warning(
                "Sub-Agent activity file unavailable (session=%s)", creation.address, exc_info=error
            )
        elif key not in self._files:
            # Every caller timed out or was cancelled while the writer allocated.
            activity = task.result()
            if activity is not None:
                activity.release()

    async def paths(self, links: list[SubAgentLink]) -> dict[SessionAddress, str]:
        """Return only transcripts still on disk after temporary-file cleanup."""

        def retained() -> dict[SessionAddress, str]:
            found = {}
            for link in links:
                path = self._file_path(
                    link.session, link.generation_id, link.parent, link.parent_generation_id
                )
                if path.is_file(follow_symlinks=False):
                    found[link.session] = model_path(path.parent.resolve() / path.name)
            return found

        if not self._allocated or not links:
            return {}
        try:
            async with asyncio.timeout(_ACTIVITY_CREATE_TIMEOUT_SECONDS):
                lookup = await _ACTIVITY_LOOKUPS.submit_guarded(None, retained)
                return await asyncio.shield(lookup)
        except TimeoutError:
            return {}

    def follow(self, activity: SubAgentActivity, run: Run) -> None:
        task = activity.follow(run)
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)

    async def drain(self) -> None:
        """Wait until every activity file's text so far is on disk."""
        await asyncio.gather(*(activity.drain() for activity in list(self._files.values())))
        await SubAgentActivity.drain_writer()
