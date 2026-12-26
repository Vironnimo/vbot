"""Native target construction, availability and cancellable work on its sole thread."""

from __future__ import annotations

import asyncio
import functools
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

from core.extensions import ExtensionAPI
from core.utils.workers import settle_before_cancelling

from .target import DesktopTarget, InputInterrupted, TargetError

UNSUPPORTED = "Computer Use requires a Windows desktop on the selected computer."
_STOPPED_MESSAGE = "Computer Use has stopped. Retry after Extensions have reloaded."
# A cached "not ready" is checked again at most this often.
READINESS_RECHECK_SECONDS = 30.0


class Hotkey(Protocol):
    """The global double-Esc stop, armed while an Agent controls the desktop."""

    @property
    def available(self) -> bool: ...

    def start(self) -> None: ...

    def set_armed(self, owner: object | None) -> None: ...

    def close(self) -> None: ...


class DesktopWorker(ABC):
    """A request keeps the desktop lock until its native work settles."""

    def __init__(
        self, api: ExtensionAPI, target_factory: Callable[[], DesktopTarget] | None
    ) -> None:
        self.api = api
        self._target: DesktopTarget | None = None
        self._unready: str | None = "Computer Use is starting."
        self._checked = 0.0
        self._rechecking = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._executor: ThreadPoolExecutor | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hotkey: Hotkey | None = None
        self._closed = False
        # Serializes whole Tool calls; a batch is atomic.
        self._lock = asyncio.Lock()
        self._stop = threading.Event()
        # The Run whose left_mouse_down still holds the left button.
        self._held_run: str | None = None
        self._target_factory = target_factory

    @abstractmethod
    def interrupt(self, owner: object | None = None, *, source: str) -> None:
        """Signal the running call to stop, including any asynchronous waits."""

    async def _start_worker(self, probe: bool) -> None:
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="computer-use")
        try:
            self._unready = await self._on_worker(self._probe_target) if probe else None
        except TargetError as error:
            self._unready = str(error)
        except Exception:
            self.api.logger.exception("Computer Use could not start its desktop target")
            self._unready = "Computer Use could not start on the selected computer."
        self._checked = time.monotonic()
        if self._unready is not None:
            self.api.logger.info("Computer Use is not ready: %s", self._unready)

    def _probe_target(self) -> str | None:
        """Probe availability on the desktop worker without loading the input stack."""
        if self._target_factory is not None:
            self._open_target()
        if self._target is not None:
            return self._target.readiness()
        if sys.platform != "win32":
            return UNSUPPORTED
        from ._win32 import readiness

        return readiness()

    def _open_target(self) -> None:
        """The single desktop worker owns construction, failed setup and shutdown."""
        if self._target is None:
            if self._target_factory is None:
                from .extension import _new_target

                target = _new_target()
            else:
                target = self._target_factory()
            try:
                target.set_stop_event(self._stop)
            except BaseException:
                target.close()
                raise
            self._target = target

    async def _close_worker(self) -> None:
        async with self._lock:
            executor = self._executor
            if executor is not None:

                def close_native() -> None:
                    try:
                        if self._hotkey is not None:
                            self._hotkey.close()
                    finally:
                        if self._target is not None:
                            try:
                                self._target.release_all()
                            finally:
                                self._target.close()

                try:
                    await asyncio.wrap_future(executor.submit(close_native))
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)

    def _worker_ready(self) -> bool:
        if self._closed or self._executor is None:
            return False
        if self._unready is not None:
            self._recheck_soon()
        return self._unready is None

    def _recheck_soon(self) -> None:
        """Schedule a readiness check of the target; never blocks the caller."""
        loop = self._loop
        if loop is None or self._rechecking:
            return
        if time.monotonic() - self._checked < READINESS_RECHECK_SECONDS:
            return
        self._rechecking = True
        try:
            loop.call_soon_threadsafe(self._spawn_recheck)
        except RuntimeError:
            self._rechecking = False

    def _spawn_recheck(self) -> None:
        if self._closed:
            self._rechecking = False
            return
        task = asyncio.ensure_future(self._recheck())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _recheck(self) -> None:
        try:
            if not self._closed:
                self._readiness(await self._on_worker(self._probe_target))
        except Exception:
            self.api.logger.warning("Computer Use readiness check failed", exc_info=True)
        finally:
            self._checked = time.monotonic()
            self._rechecking = False

    def _readiness(self, reason: str | None) -> None:
        if reason != self._unready:
            self.api.logger.info("Computer Use readiness changed: %s", reason or "ready")
        self._unready = reason
        self._checked = time.monotonic()

    async def _on_worker[T](
        self, function: Callable[..., T], *args: Any, interrupt_on_cancel: bool = False
    ) -> T:
        """Run *function* without releasing its caller while desktop work still runs."""
        executor = self._executor
        if executor is None or self._closed:
            raise TargetError(_STOPPED_MESSAGE, "computer_use_unavailable")
        pending = executor.submit(functools.partial(function, *args))
        future = asyncio.wrap_future(pending)
        try:
            # Keep the executor Future intact so cancellation can distinguish
            # queued work from a desktop operation that is already running.
            await asyncio.wait((future,))
        except asyncio.CancelledError:
            if not pending.cancel():
                if interrupt_on_cancel:
                    self.interrupt(source="run_cancel")
                try:
                    await settle_before_cancelling(future)
                except InputInterrupted:
                    pass
                except Exception:
                    self.api.logger.exception("Computer Use worker failed after cancellation")
                finally:
                    if interrupt_on_cancel and self._target is not None:
                        # Input can complete just before cancellation reaches
                        # this task, before _act records a held mouse button.
                        # The target then has no later stop checkpoint to run.
                        try:
                            await settle_before_cancelling(
                                asyncio.wrap_future(executor.submit(self._target.release_all))
                            )
                            self._held_run = None
                        except Exception:
                            self.api.logger.exception(
                                "Computer Use could not release input after cancellation"
                            )
            raise
        return future.result()
