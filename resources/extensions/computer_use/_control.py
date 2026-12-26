"""Ownership of desktop input, interruption and release across Runs."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import override

from core.extensions import ExtensionAPI
from core.extensions.operations import ExtensionHost
from core.utils.ids import new_id

from ._desktop import CallRefusedError
from ._presentation import _STOPPED_ADVICE
from ._worker import DesktopWorker
from .target import DesktopTarget, InputInterrupted

_STOPPED_BY = {
    "control": "The user stopped Computer Use",
    "double_escape": "The user stopped Computer Use by pressing Esc twice",
    "run_cancel": "The Run was cancelled",
    "shutdown": "vBot is shutting down, which stopped Computer Use",
    "connection_lost": "The computer connection ended, which stopped Computer Use",
}


class DesktopControl(DesktopWorker):
    """Serialize changes to the current control, including stops from native threads."""

    def __init__(
        self,
        api: ExtensionAPI,
        target_factory: Callable[[], DesktopTarget] | None,
        on_interrupt: Callable[[], None] | None,
        stopped_runs: dict[str, str] | None,
    ) -> None:
        super().__init__(api, target_factory)
        self.host: ExtensionHost | None = None
        # The target checks this between input events; ``_stopped`` wakes pauses.
        self._stopped = asyncio.Event()
        self._control_lock = threading.RLock()
        # The running call that takes the desktop, and what stopped it.
        self._active: str | None = None
        self._stop_source: str | None = None
        # Desktop control: shown by the frame, stoppable by the user while it lasts.
        self._control_id: str | None = None
        self._control_runs: set[str] = set()
        self._control_history: dict[str, set[str]] = {}
        self._control_timer: asyncio.TimerHandle | None = None
        # Runs whose control the user stopped, mapped to how; refused until they end.
        self._stopped_runs = stopped_runs if stopped_runs is not None else {}
        self._control_revision = 0
        self._on_interrupt = on_interrupt

    def _end_run(self, run_id: str) -> asyncio.Future[None] | None:
        """Retire the Run before waiting on any Computer's worker."""
        with self._control_lock:
            self._stopped_runs.pop(run_id, None)
            for control_id, runs in tuple(self._control_history.items()):
                runs.discard(run_id)
                if not runs:
                    del self._control_history[control_id]
            self._release_control(run_id)
            if self._closed or self._held_run != run_id:
                return None
            if not self._lock.locked():
                release = self._release_input()
                return asyncio.wrap_future(release) if release is not None else None
            # A different Run's batch can outlast the Hook. Let this desktop
            # finish it and recheck button ownership before releasing any input.
            task = asyncio.create_task(self._release_after_call(run_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return None

    async def _release_after_call(self, run_id: str) -> None:
        async with self._lock:
            with self._control_lock:
                if self._held_run == run_id and not self._closed:
                    self._release_input()

    def stop(self, control_id: object | None = None, *, source: str = "control") -> None:
        """End desktop control as the user (only *control_id*'s, when given).

        Interrupts the running call, hides the frame, and refuses further calls of the
        Runs that held control until they end. Safe from any thread.
        """
        with self._control_lock:
            current = self._control_id
            if current is None or (control_id is not None and control_id != current):
                return
            if self._active is None:
                self._release_input()
            self.interrupt(source=source)
            self._end_control(stopped_by=source)

    def native_stopped(self, control_id: str) -> None:
        """Reconcile a native stop, including one first received after release/idle."""
        with self._control_lock:
            runs = self._control_history.get(control_id, set())
            for run_id in runs:
                self._stopped_runs[run_id] = "double_escape"
            # A reply can arrive after this same Run has already begun another
            # control. The stop belongs to the Run, not just its former id.
            current = self._control_id if runs & self._control_runs else control_id
            self.stop(current, source="double_escape")

    @override
    def interrupt(self, owner: object | None = None, *, source: str) -> None:
        """Interrupt the running call (only *owner*'s, when given); safe from any thread."""
        with self._control_lock:
            active = self._active
            if active is None or self._stop_source is not None:
                return
            if owner is not None and owner != active:
                return
            self._stop_source = source
            self._stop.set()
            if self._on_interrupt is not None:
                self._on_interrupt()
            self._release_input()
            loop, stopped = self._loop, self._stopped
            if loop is not None:
                # A closed loop has nothing waiting any more.
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(stopped.set)
            self.api.logger.debug("Computer Use call interrupted (source=%s)", source)
            self._control_changed()

    def _release_input(self) -> Future[None] | None:
        """Queue release even when no target input remains to observe the stop event.

        The control lock is held: release enters the desktop worker before another
        call can take control and queue input of its own.
        """
        self._held_run = None
        executor, target = self._executor, self._target
        if executor is None or target is None:
            return None

        def release() -> None:
            try:
                target.release_all()
            except Exception:
                self.api.logger.warning("Computer Use could not release input", exc_info=True)

        return executor.submit(release)

    def _control_changed(self) -> None:
        """Tell accessors that the ``control`` status changed; ``_control_lock`` is held."""
        host = self.host
        if self._closed or host is None or host.publish_change is None:
            return
        self._control_revision += 1
        try:
            host.publish_change("control", ["control"], self._control_revision)
        except ValueError:
            # A retired registration invalidates every Extension surface itself.
            self.api.logger.debug("Computer Use change not published: registration retired")

    def _take_control(self, run_id: str) -> None:
        """Start or join desktop control for *run_id*; ``_control_lock`` is held."""
        if self._control_timer is not None:
            self._control_timer.cancel()
            self._control_timer = None
        self._control_runs.add(run_id)
        if self._control_id is not None:
            self._control_history[self._control_id].add(run_id)
            return
        self._control_id = new_id("ctl")
        self._control_history[self._control_id] = {run_id}
        if self._hotkey is not None:
            self._hotkey.set_armed(self._control_id)
        if self._target is not None:
            self._target.set_activity(True)
        self.api.logger.debug("Computer Use desktop control began")

    def _release_control(self, run_id: str) -> bool:
        """End *run_id*'s part in desktop control; return whether it had one."""
        with self._control_lock:
            if run_id not in self._control_runs:
                return False
            self._control_runs.discard(run_id)
            if not self._control_runs:
                self._end_control()
            return True

    def _end_control(self, *, stopped_by: str | None = None) -> None:
        """Hide the frame and disarm the stop; *stopped_by* refuses the Runs' later calls.

        Safe from any thread; only the event loop cancels the idle timer, and a timer
        that fires late finds its control ended.
        """
        with self._control_lock:
            if stopped_by is not None:
                for run_id in self._control_runs:
                    self._stopped_runs[run_id] = stopped_by
            self._control_runs.clear()
            if self._control_id is None:
                return
            self._control_id = None
            if self._hotkey is not None:
                hotkey, self._hotkey = self._hotkey, None
                hotkey.set_armed(None)
                if self._executor is not None:
                    self._executor.submit(hotkey.close)
            if self._target is not None:
                self._target.set_activity(False)
            self.api.logger.debug("Computer Use desktop control ended (stopped_by=%s)", stopped_by)
            self._control_changed()

    def _call_done(self, idle_seconds: float) -> None:
        """Let desktop control lapse when no call follows within the idle time."""
        control_id, loop = self._control_id, self._loop
        if control_id is None or loop is None:
            return
        if self._control_timer is not None:
            self._control_timer.cancel()

        def lapse() -> None:
            with self._control_lock:
                if self._control_id == control_id and self._active is None:
                    self._release_input()
                    self._end_control()

        self._control_timer = loop.call_later(idle_seconds, lapse)

    def _check_run(self, run_id: str) -> None:
        with self._control_lock:
            stopped_by = self._stopped_runs.get(run_id)
        if stopped_by is not None:
            raise CallRefusedError(
                "computer_use_interrupted",
                f"{_STOPPED_BY.get(stopped_by, _STOPPED_BY['control'])}. Nothing was "
                f"done. {_STOPPED_ADVICE}",
            )

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise InputInterrupted()

    def _stopped_text(self) -> str:
        return _STOPPED_BY.get(self._stop_source or "control", _STOPPED_BY["control"])
