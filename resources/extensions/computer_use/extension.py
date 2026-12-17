"""Computer Use: operate a selected desktop with screenshots, mouse and keyboard.

``ComputerUseService`` owns the lifecycle, the Agent permission check, the
access mode with its per-Session approvals and requests, call serialization on
one desktop worker thread, stop control and result assembly. Platform work happens behind
``DesktopTarget``; ``Desktop`` runs one call's work on the worker thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Protocol

from core.extensions import ExtensionAPI
from core.extensions.operations import PENDING_INPUTS_RESOURCE, ExtensionHost
from core.tools import ToolContext, tool_failure, tool_success
from core.tools.availability import resolve_tool_access
from core.utils.ids import new_id
from core.utils.workers import settle_before_cancelling

from ._access import (
    Access,
    AccessRequests,
    SessionKey,
    Sessions,
    SessionState,
    request_message,
    resolve_app,
    resolve_apps,
)
from ._actions import Action, ActionError, parse_action
from ._desktop import CallRefusedError, Desktop, request_call
from ._presentation import (
    _STOPPED_ADVICE,
    _batch_error,
    _listing,
    _target_text,
    _unexpected_text,
    _with_screen,
)
from ._quick_chat import QuickChatImage
from ._registration import register as register
from .target import AppInfo, CaptureChangedError, DesktopTarget, InputInterrupted, TargetError

if TYPE_CHECKING:
    from ._routing import ComputerRouting

UNSUPPORTED = "Computer Use requires a Windows desktop on the selected computer."
READINESS_HINT = (
    "Computer Use needs a signed-in Windows desktop on the server or a connected Desktop app."
)
_STOPPED_MESSAGE = "Computer Use has stopped. Retry after Extensions have reloaded."
# After input, the screen gets this long to react before the result's screenshot.
SETTLE_SECONDS = 0.5
# Between two input actions of a batch, so menus and focus can follow.
STEP_SETTLE_SECONDS = 0.2
# After bringing an app to the front, which may launch it.
OPEN_SETTLE_SECONDS = 1.5
# Let transient window movement settle before retrying an observation.
CAPTURE_RETRY_SECONDS = 0.2
# A cached "not ready" is checked again at most this often.
READINESS_RECHECK_SECONDS = 30.0
# Desktop control lasts from the first call that takes the desktop until the Agent
# releases it, its Run ends, or no call came for this long.
CONTROL_IDLE_SECONDS = 120.0
ASK_SETTING = "ask_per_app"
_STOPPED_BY = {
    "control": "The user stopped Computer Use",
    "double_escape": "The user stopped Computer Use by pressing Esc twice",
    "run_cancel": "The Run was cancelled",
    "shutdown": "vBot is shutting down, which stopped Computer Use",
    "connection_lost": "The computer connection ended, which stopped Computer Use",
}


class Hotkey(Protocol):
    """The global double-Esc stop, armed while an Agent controls the desktop."""

    @property
    def available(self) -> bool: ...

    def start(self) -> None: ...

    def set_armed(self, owner: object | None) -> None: ...

    def close(self) -> None: ...


async def _sleep(seconds: float, stop: asyncio.Event) -> bool:
    """Wait *seconds* unless *stop* is set first; return whether it was set."""
    try:
        async with asyncio.timeout(seconds):
            await stop.wait()
    except TimeoutError:
        return stop.is_set()
    return True


def _new_target() -> DesktopTarget:
    """Create the platform's desktop target; runs on the desktop worker thread."""
    if sys.platform == "win32":
        from .windows_target import WindowsTarget

        return WindowsTarget()
    raise TargetError(UNSUPPORTED, "computer_use_unavailable")


def _new_hotkey(callback: Callable[[object], None]) -> Hotkey:
    from .hotkey import EmergencyHotkey

    hotkey: Hotkey = EmergencyHotkey(callback)
    return hotkey


def _session_key(context: ToolContext) -> SessionKey:
    return context.project_id, context.agent_id, context.session_id, context.session_generation_id


class ComputerUseService:
    """Desktop access for Agents: permission, approvals, serialization and stop control."""

    def __init__(
        self,
        api: ExtensionAPI,
        *,
        target_factory: Callable[[], DesktopTarget] | None = None,
        hotkey_factory: Callable[[Callable[[object], None]], Hotkey] | None = None,
        computer_name: str | None = None,
        on_call_start: Callable[[], None] | None = None,
        on_interrupt: Callable[[], None] | None = None,
        stopped_runs: dict[str, str] | None = None,
    ) -> None:
        self.api = api
        self.host: ExtensionHost | None = None
        self.sessions = Sessions()
        self.access = AccessRequests(self._inputs_changed)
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
        # The target checks this between input events; ``_stopped`` wakes pauses.
        self._stop = threading.Event()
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
        self._inputs_revision = 0
        # The Run whose left_mouse_down still holds the left button.
        self._held_run: str | None = None
        self._target_factory = target_factory
        self._hotkey_factory = hotkey_factory
        self._computer_name = computer_name
        self._on_call_start = on_call_start
        self._on_interrupt = on_interrupt
        self._routing: ComputerRouting | None = None

    # Lifecycle

    async def start(self, host: ExtensionHost, *, probe: bool = True) -> None:
        self.host = host
        self._loop = asyncio.get_running_loop()
        if self._computer_name is None:
            from ._routing import ComputerRouting

            self._routing = ComputerRouting(self, host)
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
            target = (self._target_factory or _new_target)()
            try:
                target.set_stop_event(self._stop)
            except BaseException:
                target.close()
                raise
            self._target = target

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.interrupt(source="shutdown")
        self.access.cancel_all()
        self._end_control()
        await settle_before_cancelling(self._close_resources())

    async def _close_resources(self) -> None:
        if self._control_timer is not None:
            self._control_timer.cancel()
            self._control_timer = None
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._routing is not None:
            await self._routing.close()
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
        self.sessions.clear()

    async def run_end(self, context: Any, **_: Any) -> None:
        """End the Run's desktop control and release a mouse button it left pressed."""
        run_id = getattr(context, "run_id", None) or ""
        releases = self._routing.run_end(run_id) if self._routing is not None else []
        if (release := self._end_run(run_id)) is not None:
            releases.append(release)
        if releases:
            # Hook cancellation must not cancel an admitted native release.
            await asyncio.wait(releases)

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

    def ready(self) -> bool:
        if not self._closed and self._routing is not None and self._routing.ready():
            return True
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

    # Stop control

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

    async def control(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._routing is not None:
            routed = await self._routing.control(arguments)
            if routed is not None:
                return routed
        return self._local_control(arguments)

    def _local_control(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = arguments.get("action", "status")
        with self._control_lock:
            control_id = arguments.get("control_id")
            if action == "stop" and control_id is not None:
                self.stop(control_id, source="control")
            return {
                "available": self.ready(),
                "active": self._control_id is not None,
                "stopping": self._active is not None and self._stop_source is not None,
                "hotkey_available": self._hotkey is not None and self._hotkey.available,
                **({"control_id": self._control_id} if self._control_id is not None else {}),
            }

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

    def _inputs_changed(self, request_id: str) -> None:
        """Tell accessors that the pending inputs gained or lost *request_id*."""
        host = self.host
        if self._closed or host is None or host.publish_change is None:
            return
        self._inputs_revision += 1
        try:
            host.publish_change(PENDING_INPUTS_RESOURCE, [request_id], self._inputs_revision)
        except ValueError:
            self.api.logger.debug("Pending input change not published: registration retired")

    async def respond(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._routing is not None:
            routed = await self._routing.respond(arguments)
            if routed is not None:
                return routed
        return self.access.respond(arguments.get("request_id"), arguments.get("response"))

    def pending_inputs(self) -> list[dict[str, Any]]:
        return self.access.list() + (self._routing.pending_inputs() if self._routing else [])

    # Desktop control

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

    def _call_done(self) -> None:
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

        self._control_timer = loop.call_later(CONTROL_IDLE_SECONDS, lapse)

    @asynccontextmanager
    async def _active_call(
        self, context: ToolContext, desktop: Desktop, app: AppInfo | None = None
    ) -> AsyncIterator[None]:
        """Hold the desktop for one call under desktop control, interruptible."""
        async with self._lock:
            self._admit(context, desktop, app)
            executor = self._executor
            if executor is None:
                raise TargetError(_STOPPED_MESSAGE, "computer_use_unavailable")
            owner = new_id("call")
            run_id = context.run_id or ""
            self._loop = asyncio.get_running_loop()
            if self._hotkey is None:
                # The global keyboard hook starts with the first call that needs it.
                factory = self._hotkey_factory or _new_hotkey
                hotkey = factory(lambda armed: self.stop(armed, source="double_escape"))
                try:
                    await self._on_worker(hotkey.start)
                    if self._closed:
                        raise TargetError(_STOPPED_MESSAGE, "computer_use_unavailable")
                except BaseException:
                    # The native start must settle before cleanup: cancellation
                    # cannot abandon a global hook before it has an owner.
                    await settle_before_cancelling(
                        asyncio.wrap_future(executor.submit(hotkey.close))
                    )
                    raise
                self._hotkey = hotkey
            # Native hook startup and the desktop lock can both wait while the
            # user revokes access or the selected desktop disconnects.
            try:
                self._admit(context, desktop, app)
            except BaseException:
                if self._control_id is None and self._hotkey is not None:
                    hotkey, self._hotkey = self._hotkey, None
                    await settle_before_cancelling(
                        asyncio.wrap_future(executor.submit(hotkey.close))
                    )
                raise
            with self._control_lock:
                self._check_run(run_id)
                self._active, self._stop_source = owner, None
                self._stop.clear()
                if self._on_call_start is not None:
                    self._on_call_start()
                self._stopped = asyncio.Event()
                cancelled = context.is_cancelled() or context.was_cancelled_by_user()
                if not cancelled:
                    self._take_control(run_id)
                self._control_changed()
            context.on_cancel(lambda: self.interrupt(owner, source="run_cancel"))
            try:
                if cancelled:
                    self.interrupt(owner, source="run_cancel")
                yield
            finally:
                with self._control_lock:
                    if self._active == owner:
                        self._active = None
                        self._control_changed()
                self._call_done()

    def _check_run(self, run_id: str) -> None:
        with self._control_lock:
            stopped_by = self._stopped_runs.get(run_id)
        if stopped_by is not None:
            raise CallRefusedError(
                "computer_use_interrupted",
                f"{_STOPPED_BY.get(stopped_by, _STOPPED_BY['control'])}. Nothing was "
                f"done. {_STOPPED_ADVICE}",
            )

    def _admit(self, context: ToolContext, desktop: Desktop, app: AppInfo | None) -> None:
        """Recheck authority at desktop admission, after every preparation wait."""
        self._check_run(context.run_id or "")
        self._authorize(context, context.tool_name)
        key = _session_key(context)
        if not self.sessions.current(key, desktop.state):
            raise self._state_expired()
        desktop.access = Access(desktop.state, ask=self.asks_per_app())
        if app is not None:
            self._check_app(desktop.access, app)

    @staticmethod
    def _state_expired() -> CallRefusedError:
        return CallRefusedError(
            "computer_use_state_expired",
            "Nothing was done. The Computer Use state expired or its connection changed. "
            "Take a new screenshot before sending input; request app access again if needed.",
        )

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise InputInterrupted()

    async def _pause(self, seconds: float) -> None:
        """Wait *seconds*, ending early with ``InputInterrupted`` on a stop."""
        self._check_stop()
        if seconds > 0:
            await _sleep(seconds, self._stopped)
        self._check_stop()

    def _stopped_text(self) -> str:
        return _STOPPED_BY.get(self._stop_source or "control", _STOPPED_BY["control"])

    # Calls

    async def _handle(
        self,
        context: ToolContext,
        tool: str,
        work: Callable[[Access, Any, Desktop], Awaitable[str]],
        *,
        app_action: str | None = None,
    ) -> dict[str, Any]:
        """Run one Tool call: permission and Session checks, then *work*, as an envelope."""
        desktop: Desktop | None = None
        try:
            state, agent = await self._begin(context, tool, app_action)
            assert self._target is not None
            access = Access(state, ask=self.asks_per_app())
            desktop = Desktop(self._target, access, context)
            content = await work(access, agent, desktop)
        except ActionError as error:
            return self._failed(tool, "invalid_arguments", str(error))
        except CallRefusedError as refusal:
            return self._failed(tool, refusal.code, _with_screen(str(refusal), desktop))
        except InputInterrupted:
            return self._failed(
                tool,
                "computer_use_interrupted",
                f"{self._stopped_text()}; held keys and buttons were released. {_STOPPED_ADVICE}",
            )
        except TargetError as error:
            # A batch error already says which of its actions may have sent input.
            text = str(error).rstrip() if tool == "computer_batch" else _target_text(error, desktop)
            return self._failed(tool, error.code, _with_screen(text, desktop))
        except Exception:
            self.api.logger.exception("Computer Use %s call failed", tool)
            return self._failed(
                tool,
                "computer_use_failed",
                _unexpected_text(desktop),
            )
        self.api.logger.debug("Computer Use %s call succeeded", tool)
        return tool_success({"content": content})

    def asks_per_app(self) -> bool:
        """Whether the user approves each app per Session; read live from the settings."""
        return self.api.get_config().get(ASK_SETTING) is True

    def _failed(self, tool: str, code: str, message: str) -> dict[str, Any]:
        self.api.logger.debug("Computer Use %s call failed (code=%s)", tool, code)
        return tool_failure(code, message, retryable=False)

    async def _begin(
        self, context: ToolContext, tool: str, app_action: str | None
    ) -> tuple[SessionState, Any]:
        """Refuse the call unless Computer Use is ready and this Agent may use *tool*."""
        self._authorize(context, tool)
        key = _session_key(context)
        state = self.sessions.use(key)
        if self._target is None:
            try:
                await self._on_worker(self._open_target)
            except TargetError as error:
                self._readiness(str(error))
                raise CallRefusedError("computer_use_unavailable", str(error)) from error
            except Exception as error:
                self.api.logger.exception("Computer Use could not start its desktop target")
                failure = "Computer Use could not start on the selected computer."
                self._readiness(failure)
                raise CallRefusedError("computer_use_unavailable", failure) from error
        assert self._target is not None
        reason = await self._on_worker(self._target.readiness)
        agent = self._authorize(context, tool)
        # A disconnect after the reply can both stop control and invalidate
        # Session state. Only calls taking control must honor the Run's stop.
        if tool != "computer_apps" or app_action == "open":
            self._check_run(context.run_id or "")
        if not self.sessions.current(key, state):
            raise self._state_expired()
        self._readiness(reason)
        if reason is not None:
            raise CallRefusedError("computer_use_unavailable", reason)
        return state, agent

    def _authorize(self, context: ToolContext, tool: str, *, agent: Any = None) -> Any:
        """Read the calling Agent's current policy without yielding."""
        registry = self.api.operations.tool_registry
        stopped = (
            "Computer Use has stopped. Nothing was done. Retry after Extensions have reloaded."
        )
        if self._closed:
            raise CallRefusedError("computer_use_unavailable", stopped)
        if self._target is None and self._unready is not None:
            raise CallRefusedError("computer_use_unavailable", self._unready)
        if self.host is None or registry is None:
            raise CallRefusedError("computer_use_unavailable", stopped)
        if not context.session_id:
            raise CallRefusedError(
                "computer_use_unavailable",
                "Computer Use works only inside a Session. Nothing was done.",
            )
        try:
            if agent is None:
                agent = self.host.resolve_tool_agent(context)
        except ValueError as error:
            self.api.logger.warning(
                "Computer Use could not identify calling Agent (error=%s)", error
            )
            raise CallRefusedError(
                "computer_use_unavailable",
                "Computer Use cannot identify the calling Agent, so it cannot check "
                "that this Agent may use the computer. Nothing was done. Tell the user that "
                "Computer Use is unavailable for this Agent.",
            ) from error
        allowed = resolve_tool_access(
            agent.tool_access,
            registry.list_tools(),
            agent.memory_prompt_mode,
            workspace=str(agent.workspace or ""),
        ).allowed_tools
        if tool not in allowed:
            raise CallRefusedError(
                "tool_not_allowed",
                f"This Agent may not use the {tool} Tool. Nothing was done. Ask the user to "
                f"allow {tool} for this Agent.",
            )
        if context.is_cancelled() or context.was_cancelled_by_user():
            raise CallRefusedError(
                "computer_use_interrupted", "The Run was cancelled. Nothing was done."
            )
        return agent

    async def _quick_chat_allowed(self, context: ToolContext) -> bool:
        """Resolve the Agent off the Event Loop while Chat is building requests."""
        if self.host is None or self.host.resolve_tool_agent_async is None:
            return False
        try:
            agent = await self.host.resolve_tool_agent_async(context)
        except ValueError:
            return False
        if agent is None:
            return False
        self._authorize(context, context.tool_name, agent=agent)
        return True

    async def quick_chat_screenshot(
        self,
        context: ToolContext,
        *,
        computer_id: str,
        receipt: str,
        digest: str,
        width: int,
        height: int,
        lookup_only: bool = False,
    ) -> dict[str, str] | None:
        """Optional Quick Chat metadata. Never start desktop control or ask for access here."""
        if self._routing is None or context.tool_name not in {
            "computer",
            "computer_batch",
            "computer_apps",
        }:
            return None
        try:
            owner = await self._routing.screenshot_owner(
                context, computer_id, lookup_only=lookup_only
            )
            if owner is None:
                return None
            image = QuickChatImage(
                computer_id,
                receipt,
                digest,
                width,
                height,
                coordinates=context.tool_name != "computer_apps",
            )
            key = _session_key(context)
            current = owner.sessions.peek(key)
            if lookup_only:
                if current is None or not image.references(
                    Access(current, ask=owner.asks_per_app())
                ):
                    return None
                if (
                    not await owner._quick_chat_allowed(context)
                    or owner.sessions.peek(key) is not current
                ):
                    return None
                return image.references(Access(current, ask=owner.asks_per_app()))
            # Optional metadata must not queue behind a long desktop action.
            if owner._lock.locked():
                return None
            async with owner._lock:
                if not await owner._quick_chat_allowed(context):
                    return None
                state = owner.sessions.use(key, refresh=False)
                if owner.asks_per_app() and not state.grants:
                    return None
                if found := image.references(Access(state, ask=owner.asks_per_app())):
                    return found
                if owner._target is None:
                    await owner._on_worker(owner._open_target)
                assert owner._target is not None
                if owner is self and await owner._on_worker(owner._target.readiness) is not None:
                    return None
                frame = await owner._on_worker(image.observe, owner._target)
                if frame is None or not await owner._quick_chat_allowed(context):
                    return None
                if owner.sessions.peek(key) is not state:
                    return None
                return image.references(Access(state, ask=owner.asks_per_app()), frame)
        except CallRefusedError, TargetError:
            return None

    async def computer(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._routing is not None:
            routed = await self._routing.call("computer", context, arguments)
            if routed is not None:
                return routed

        async def work(access: Access, agent: Any, desktop: Desktop) -> str:
            action = parse_action(arguments)
            async with self._active_call(context, desktop):
                try:
                    return await self._computer(context, desktop, action)
                finally:
                    if action.name == "left_mouse_up":
                        await self._release_button(context)

        return await self._handle(context, "computer", work)

    async def _computer(self, context: ToolContext, desktop: Desktop, action: Action) -> str:
        frame = await self._on_worker(desktop.frame, action)
        desktop.check_bounds(action, frame)
        lines: list[str] = []
        try:
            if action.name == "screenshot":
                lines.append(
                    await self._capture_image(
                        desktop.screenshot, action.display, action.view, action.window_id
                    )
                )
            elif action.name == "inspect":
                lines.append(await self._on_worker(desktop.inspect, action))
            elif action.name == "zoom":
                lines.append(await self._capture_image(desktop.zoom, frame, action))
            elif action.name == "cursor_position":
                lines.append(await self._on_worker(desktop.cursor, frame))
            elif action.name == "wait":
                await self._pause(action.seconds)
                lines.append(f"Waited {action.seconds:g} s.")
                lines.append(await self._capture_image(desktop.screenshot))
            else:
                self._check_stop()
                desktop.completed_action = (
                    f"Done: {await self._act(context, desktop, action, frame)}."
                )
                lines.append(desktop.completed_action)
                if action.name != "left_mouse_down":
                    await self._pause(SETTLE_SECONDS)
                    lines.append(await self._capture_image(desktop.screenshot))
        except InputInterrupted:
            if desktop.completed_action is not None:
                raise TargetError(
                    f"{self._stopped_text()} before the following screenshot. "
                    f"Held keys and buttons were released. {_STOPPED_ADVICE}",
                    "computer_use_interrupted",
                ) from None
            sent = desktop.input_started and action.sends_input
            raise TargetError(
                f"{self._stopped_text()} during {action.describe()}"
                + ("; it may have been partly sent" if sent else "")
                + f". Held keys and buttons were released. {_STOPPED_ADVICE}",
                "computer_use_interrupted",
            ) from None
        except CaptureChangedError:
            raise
        except Exception:
            await self._screen_after_failure(desktop)
            raise
        return "\n".join([*lines, *action.notes])

    async def _capture_image(self, capture: Callable[..., str], *args: Any) -> str:
        for attempt in range(3):
            self._check_stop()
            try:
                return await self._on_worker(capture, *args)
            except CaptureChangedError:
                if attempt == 2:
                    raise CaptureChangedError(
                        "No image was returned: the screen kept changing across three capture "
                        "attempts. Let the windows stop moving before continuing.",
                    ) from None
                await self._pause(CAPTURE_RETRY_SECONDS)
        raise AssertionError("unreachable")

    async def _screen_after_failure(self, desktop: Desktop) -> None:
        """Screenshot the result of a failed call that had sent input.

        The Agent sees what the input did without another call; the screenshot's
        text goes to ``desktop.failure_screen``. Without input nothing is taken.
        """
        if not desktop.input_started or desktop.completed_action is not None:
            return
        try:
            await self._pause(SETTLE_SECONDS)
            desktop.failure_screen = await self._capture_image(desktop.screenshot)
        except TargetError:
            pass
        except Exception:
            self.api.logger.exception("Computer Use screenshot after a failed call failed")

    async def _release_button(self, context: ToolContext) -> None:
        if self._held_run == (context.run_id or "") and self._target is not None:
            await self._on_worker(self._target.button, "left", False)
            self._held_run = None

    async def _act(self, context: ToolContext, desktop: Desktop, action: Action, frame: Any) -> str:
        failed = False
        try:
            done = await self._on_worker(desktop.act, action, frame, interrupt_on_cancel=True)
            if action.name == "hold_key":
                await self._pause(action.seconds)
        except BaseException as error:
            failed = True
            if isinstance(error, asyncio.CancelledError):
                self.interrupt(source="run_cancel")
            if action.name == "left_mouse_up":
                await self._release_button(context)
            raise
        finally:
            if action.name == "hold_key" and self._executor is not None:
                try:
                    await settle_before_cancelling(
                        asyncio.wrap_future(self._executor.submit(desktop.target.end_hold))
                    )
                except Exception:
                    if not failed:
                        raise
                    self.api.logger.exception("Computer Use could not release keys after failure")
        with self._control_lock:
            if action.name == "left_mouse_down" and not self._stop.is_set():
                self._held_run = context.run_id or ""
            elif action.name == "left_mouse_up":
                self._held_run = None
        return done

    async def computer_batch(
        self, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if self._routing is not None:
            routed = await self._routing.call("computer_batch", context, arguments)
            if routed is not None:
                return routed

        async def work(access: Access, agent: Any, desktop: Desktop) -> str:
            actions = []
            desktop.keep_batch_focus = arguments.get("window_id") is not None
            for number, item in enumerate(arguments["actions"], start=1):
                try:
                    actions.append(parse_action(item))
                except ActionError as error:
                    raise ActionError(f"Action {number}: {error} Nothing was run.") from None
            async with self._active_call(context, desktop):
                try:
                    return await self._batch(context, desktop, actions)
                finally:
                    if any(action.name == "left_mouse_up" for action in actions):
                        await self._release_button(context)

        return await self._handle(context, "computer_batch", work)

    async def _batch(self, context: ToolContext, desktop: Desktop, actions: list[Action]) -> str:
        frames = []
        for number, action in enumerate(actions, start=1):
            try:
                frame = await self._on_worker(desktop.frame, action)
                desktop.check_bounds(action, frame)
                frames.append(frame)
            except CallRefusedError as refusal:
                raise CallRefusedError(
                    refusal.code, f"Action {number}: {refusal} Nothing was run."
                ) from None
        lines: list[str] = []
        sent = False
        number = 0
        step_started = False
        try:
            for number, (action, frame) in enumerate(zip(actions, frames, strict=True), start=1):
                step_started = False
                if action.sends_input and sent:
                    await self._pause(STEP_SETTLE_SECONDS)
                self._check_stop()
                step_started = True
                lines.append(f"{number}. {await self._step(context, desktop, action, frame)}")
                lines.extend(f"   {note}" for note in action.notes)
                sent = sent or action.sends_input
        except Exception as error:
            if not isinstance(error, CallRefusedError | TargetError):
                self.api.logger.exception("Computer Use computer_batch call failed")
                error = TargetError("Computer Use failed unexpectedly.", "computer_use_failed")
            if not isinstance(error, InputInterrupted | CaptureChangedError):
                await self._screen_after_failure(desktop)
            raise _batch_error(
                error,
                actions,
                number,
                lines,
                self._stopped_text(),
                desktop.failure_screen,
                input_started=desktop.input_started,
                step_started=step_started,
            ) from None
        if sent and actions[-1].name != "screenshot":
            try:
                await self._pause(SETTLE_SECONDS)
                lines.append(await self._capture_image(desktop.screenshot))
            except InputInterrupted:
                raise TargetError(
                    f"{self._stopped_text()} after all {len(actions)} actions ran, before the "
                    f"final screenshot. {_STOPPED_ADVICE}\n" + "\n".join(lines),
                    "computer_use_interrupted",
                ) from None
            except Exception as error:
                code = "computer_use_failed"
                if isinstance(error, CallRefusedError | TargetError):
                    code = error.code
                    if code == "invalid_arguments":
                        code = "screen_changed"
                else:
                    self.api.logger.exception("Computer Use final batch screenshot failed")
                raise TargetError(
                    f"All requested actions ran, but the final screenshot failed: {error}. "
                    "Take a screenshot before repeating any input.\nActions that ran:\n"
                    + "\n".join(lines),
                    code,
                ) from None
        return f"Ran {len(actions)} actions:\n" + "\n".join(lines)

    async def _step(
        self, context: ToolContext, desktop: Desktop, action: Action, frame: Any
    ) -> str:
        if action.name == "screenshot":
            return await self._capture_image(
                desktop.screenshot, action.display, action.view, action.window_id
            )
        if action.name == "inspect":
            return await self._on_worker(desktop.inspect, action)
        if action.name == "zoom":
            return await self._capture_image(desktop.zoom, frame, action)
        if action.name == "cursor_position":
            return await self._on_worker(desktop.cursor, frame)
        if action.name == "wait":
            await self._pause(action.seconds)
            return action.describe()
        return await self._act(context, desktop, action, frame)

    async def computer_apps(
        self, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if self._routing is not None:
            routed = await self._routing.call("computer_apps", context, arguments)
            if routed is not None:
                return routed

        action = arguments.get("action")

        async def work(access: Access, agent: Any, desktop: Desktop) -> str:
            if action == "list":
                return await self._on_worker(
                    _listing, desktop, arguments.get("query"), context.programmatic
                )
            if action == "windows":
                return await self._on_worker(desktop.windows, arguments.get("query"))
            if action == "request":
                return await self._request(context, access, agent, arguments)
            if action == "release":
                return await self._release(context)
            if arguments.get("window_id") is not None:
                try:
                    window = await self._on_worker(desktop.window, arguments["window_id"])
                except CallRefusedError:
                    self._check_run(context.run_id or "")
                    raise
                self._check_run(context.run_id or "")
                if (
                    arguments.get("app") is not None
                    and str(arguments["app"]).casefold() != window.app.name.casefold()
                ):
                    raise ActionError(
                        "app and window_id name different targets. Nothing was done. Send "
                        "window_id alone to select that window."
                    )
                async with self._active_call(context, desktop, window.app):
                    await self._on_worker(desktop.target.activate, window, interrupt_on_cancel=True)
                    desktop.completed_action = "Brought the selected window to the front."
                    await self._pause(SETTLE_SECONDS)
                    shot = await self._capture_image(desktop.screenshot)
                return f"{desktop.completed_action}\n{shot}"
            return await self._open(context, desktop, arguments.get("app"))

        return await self._handle(context, "computer_apps", work, app_action=action)

    async def _request(
        self, context: ToolContext, access: Access, agent: Any, arguments: dict[str, Any]
    ) -> str:
        names = [name for name in arguments.get("apps") or [] if isinstance(name, str)]
        if not names:
            raise ActionError(
                'request needs "apps", for example {"action":"request","apps":["Notepad"],'
                '"reason":"Write the meeting notes"}.'
            )
        if not access.ask:
            call = json.dumps(
                {"action": "open", "app": names[0]}, ensure_ascii=False, separators=(",", ":")
            )
            return (
                "No approval is needed: you may operate every app. Bring one to the front with "
                f"computer_apps {call}."
            )
        assert self._target is not None
        resolution = resolve_apps(names, await self._on_worker(self._target.apps))
        notes = " ".join(resolution.problems)
        if not resolution.apps:
            raise ActionError(f"{notes} Nothing was requested.")
        new = [app for app in resolution.apps if not access.state.granted(app)]
        if not new:
            return f"Already approved in this Session: {access.state.describe()}. {notes}".strip()
        message = request_message(
            str(agent.name), new, arguments.get("reason"), computer=self._computer_name
        )
        answer = await self._ask(context, message)
        self.api.logger.info(
            "Computer Use access %s (apps=%d)",
            "granted" if answer == "accept" else answer,
            len(new),
        )
        listed = ", ".join(app.name for app in new)
        if answer == "timeout":
            raise CallRefusedError(
                "access_declined",
                f"Nobody answered the access request for {listed} within 5 minutes, so it counts "
                "as declined. Ask the user in chat before requesting these apps again.",
            )
        if answer != "accept":
            raise CallRefusedError(
                "access_declined",
                f"The user declined access to {listed}. Continue without these apps or ask the "
                "user how to proceed; do not request them again unless the user asks you to.",
            )
        self._authorize(context, "computer_apps")
        if not self.sessions.current(_session_key(context), access.state):
            raise self._state_expired()
        state = access.state
        for app in new:
            state.add(app)
        return (
            f"The user approved {listed} in this Session.\n"
            + (f"{notes}\n" if notes else "")
            + "Next: bring the app to the front with computer_apps "
            + json.dumps(
                {"action": "open", "app": new[0].name}, ensure_ascii=False, separators=(",", ":")
            )
            + ', or take a screenshot with computer {"action":"screenshot"}.'
        )

    async def _release(self, context: ToolContext) -> str:
        """Hand the desktop back: release a held button and end this Run's control."""
        run_id = context.run_id or ""
        async with self._lock:
            if self._held_run == run_id and self._target is not None:
                self._held_run = None
                await self._on_worker(self._target.release_all)
            released = self._release_control(run_id)
        if released:
            return (
                "Released the computer: the user has it back. A later computer or "
                "computer_batch call, or computer_apps open, takes it again."
            )
        return "You were not controlling the computer, so there was nothing to release."

    async def _ask(self, context: ToolContext, message: str) -> str:
        """Wait for the user's answer; a cancelled Run withdraws the request."""
        waiter = asyncio.ensure_future(self.access.ask(context.session_id, message))
        loop = asyncio.get_running_loop()

        def withdraw() -> None:
            # A closed loop has ended the request already.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(waiter.cancel)

        context.on_cancel(withdraw)
        if context.is_cancelled() or context.was_cancelled_by_user():
            waiter.cancel()
        try:
            return await waiter
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            raise CallRefusedError(
                "computer_use_interrupted",
                "The Run was cancelled, so the access request was withdrawn. Nothing was granted.",
            ) from None

    @staticmethod
    def _check_app(access: Access, app: AppInfo) -> None:
        if not access.allows(app):
            raise CallRefusedError(
                "access_required",
                f"The user has not approved {app.name} in this Session. Ask for it first "
                f"with {request_call(app.name)}.",
            )

    async def _open(self, context: ToolContext, desktop: Desktop, name: Any) -> str:
        if not isinstance(name, str) or not name.strip():
            raise ActionError('open needs "app", for example {"action":"open","app":"Notepad"}.')
        assert self._target is not None
        apps = await self._on_worker(self._target.apps)
        self._check_run(context.run_id or "")
        match = resolve_app(name, apps)
        if isinstance(match, str):
            raise ActionError(match)
        async with self._active_call(context, desktop, match):
            try:
                desktop.input_started = True
                started = await self._on_worker(self._target.open, match, interrupt_on_cancel=True)
                if started:
                    desktop.completed_action = f"Started {match.name}, which had no open window."
                else:
                    desktop.completed_action = (
                        f"Brought the open window of {match.name} to the front; "
                        "no new instance was started."
                    )
                await self._pause(OPEN_SETTLE_SECONDS)
                shot = await self._capture_image(desktop.screenshot)
            except InputInterrupted:
                stage = (
                    "before the following screenshot"
                    if desktop.completed_action is not None
                    else f"while {match.name} was opening"
                )
                raise TargetError(
                    f"{self._stopped_text()} {stage}. {_STOPPED_ADVICE}",
                    "computer_use_interrupted",
                ) from None
            except CaptureChangedError:
                raise
            except Exception:
                await self._screen_after_failure(desktop)
                raise
        completion = desktop.completed_action
        if started:
            completion += (
                " A starting app can take a few seconds to show its window: if the screenshot "
                'does not show it yet, wait with computer {"action":"wait","duration":3} '
                "instead of opening it again."
            )
        return f"{completion}\n{shot}"


__all__ = ["ComputerUseService", "register"]
