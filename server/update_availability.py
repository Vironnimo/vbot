"""Prepare and report updates for the installation that owns this server."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli.application import availability, preparation
from cli.application.state import ApplicationError, Installation, discover
from core.utils import changelog
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.automation.cron import CronJob

_LOGGER = get_logger("server.update_availability")
_WORKERS = BoundedWorkerPool(name="update-availability", max_workers=1)
_CHECKPOINT_WORKERS = BoundedWorkerPool(name="update-checkpoint-recovery", max_workers=1)
_RESULT_WORKERS = BoundedWorkerPool(name="update-results", max_workers=1)

#: How often the server looks at the stored answer; the channel itself is asked
#: only when that answer is due (``availability.CHECK_INTERVAL``).
CHECK_TICK_S = 15 * 60.0
PREPARATION_TICK_S = 5.0
_CHECKPOINT_RETRY_S = 5.0
_CHECKPOINT_MAX_RETRY_S = 5 * 60.0

JsonObject = dict[str, Any]


def owning_installation(data_dir: Path) -> Installation | None:
    """The packaged installation that records this data directory's server, if any."""

    try:
        install = discover()
    except ApplicationError, OSError:
        return None
    if (
        install is None
        or not install.owns_server
        or not install.server_data_directory
        or Path(install.server_data_directory).resolve() != data_dir.resolve()
    ):
        return None
    return install


async def bundled_changelog() -> list[changelog.Release]:
    """Stable release notes shipped with this running server, also available offline."""
    return await _WORKERS.run(changelog.bundled)


async def continuation_prompt(install: Installation, job: CronJob) -> str:
    """Resolve the exact saved operation without running recovery or blocking startup."""
    from cli.application.operations import worker_alive
    from cli.application.state import load_operation
    from cli.application.update_report import agent_report

    match = re.fullmatch(r"Update continuation ([a-zA-Z0-9_-]{1,100})", job.name)
    if not match:
        return job.prompt
    operation_id = match[1]
    missing_since: float | None = None
    clock = asyncio.get_running_loop().time
    while True:
        unavailable = False
        try:
            operation = await _RESULT_WORKERS.run(load_operation, install, operation_id)
            if operation.terminal:
                report = await _RESULT_WORKERS.run(agent_report, install, operation)
                return (
                    f"{report}\nReport the outcome, the changes that matter to the user and any "
                    "action needed. Continue any remaining task without repeating the update "
                    "or earlier Tool actions."
                )
            alive = await _RESULT_WORKERS.run(worker_alive, operation)
        except ApplicationError, OSError, ValueError:
            unavailable = True
            alive = False
        # Allow the same grace period as the CLI waiter for a worker handover.
        if alive:
            missing_since = None
        elif missing_since is None:
            missing_since = clock()
        elif clock() - missing_since >= 10:
            if unavailable:
                return (
                    "The saved update result is unavailable. Report the unknown outcome and "
                    f"give the user `vbot update status {operation_id}`. Do not repeat the update."
                )
            return (
                "The updater exited without a confirmed outcome. Give the user "
                f"`vbot update resume {operation_id}` to run in their own terminal. "
                "Do not repeat the update."
            )
        await asyncio.sleep(0.5)


class UpdateAvailabilityWatch:
    """Follow update preparation and resume pending checkpoints after startup."""

    def __init__(
        self,
        install: Installation | None,
        publish: Callable[[], None],
        *,
        tick_s: float = CHECK_TICK_S,
        preparation_tick_s: float = PREPARATION_TICK_S,
    ) -> None:
        self._install = install
        self._publish = publish
        self._tick_s = tick_s
        self._preparation_tick_s = preparation_tick_s
        self._last: JsonObject | None = None
        self._task: asyncio.Task[None] | None = None
        self._checkpoint_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._install is not None and self._task is None:
            self._task = asyncio.create_task(self._follow(), name="update-availability")
            self._checkpoint_task = asyncio.create_task(
                self._resume_checkpoints(self._install), name="update-checkpoint-recovery"
            )

    async def aclose(self) -> None:
        tasks = [task for task in (self._task, self._checkpoint_task) if task is not None]
        self._task = self._checkpoint_task = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def status_without_io(self) -> JsonObject | None:
        """Only an unmanaged server can answer without reading installation records."""
        if self._install is None:
            return {"installed": False, "available": None, "checked_at": None, "channel": None}
        return None

    async def status(self) -> JsonObject:
        """The stored answer, read fresh: the tray may have checked meanwhile.

        ``installed`` is false when no installation records this server; the
        other fields then stay empty.
        """

        known = self.status_without_io()
        if known is not None:
            return known
        install = self._install
        assert install is not None
        current, _ = await _WORKERS.run(_read_status, install)
        return current

    async def _follow(self) -> None:
        install = self._install
        assert install is not None
        clock = asyncio.get_running_loop().time
        next_check = clock()
        while True:
            pending = False
            try:
                if clock() >= next_check:
                    next_check = clock() + self._tick_s
                    await _WORKERS.run(_check_and_schedule, install)
                current, pending = await _WORKERS.run(
                    _read_status, install, follow_preparation=True
                )
                if current != self._last:
                    self._last = current
                    self._publish()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Could not follow the update check")
            delay = max(0.0, next_check - clock())
            await asyncio.sleep(min(delay, self._preparation_tick_s) if pending else delay)

    async def _resume_checkpoints(self, install: Installation) -> None:
        # A normal server only inherits pending work at startup, after Runtime
        # settles credential storage. No channel request is needed to retry it.
        delay = _CHECKPOINT_RETRY_S
        retried_legacy: set[str] = set()
        while True:
            try:
                if not await _CHECKPOINT_WORKERS.run(
                    _resume_pending_checkpoints, install, retried_legacy
                ):
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Could not resume a pending update checkpoint")
            await asyncio.sleep(delay)
            delay = min(delay * 2, _CHECKPOINT_MAX_RETRY_S)


def _resume_pending_checkpoints(install: Installation, retried_legacy: set[str]) -> bool:
    from cli.application.update_checkpoints import resume_pending_checkpoints

    return resume_pending_checkpoints(install, retried_legacy)


def _check_and_schedule(install: Installation) -> None:
    preparation.schedule(install, availability.refresh(install))


def _read_status(
    install: Installation, *, follow_preparation: bool = False
) -> tuple[JsonObject, bool]:
    stored = availability.read(install)
    if stored is None:
        return {"installed": True, "available": None, "checked_at": None, "channel": None}, False
    projection = stored.projection()
    projection.pop("error")
    pending = False
    if stored.available is not None:
        version_id = stored.available.version_id
        pending = follow_preparation and preparation.pending(install, version_id)
        ready = preparation.ready(install, version_id)
        projection["available"]["ready"] = ready
        pending = pending and not ready
    return {"installed": True, **projection}, pending
