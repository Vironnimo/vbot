"""Platform-neutral notification-area controller for the packaged host.

The controller deliberately knows only the application facade below and a
native view. It has no server-target defaults and no update or installation
policy of its own.
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from cli.application.activity import local_time
from cli.application.notifications import Toast

if TYPE_CHECKING:
    from cli.application.operations import ServerRequest
    from cli.application.server_exit import CrashedServer

_LOGGER = logging.getLogger("vbot.application.tray")
_SERVER_SHAPES = frozenset({"server", "server-desktop"})
_DESKTOP_SHAPES = frozenset({"server-desktop", "desktop-client"})
_FINISHED_UPDATE_PHASES = frozenset(
    {"completed", "failed", "rolled_back", "needs_attention", "prepared"}
)
_FAILED_UPDATE_PHASES = frozenset({"failed", "rolled_back", "needs_attention"})
#: The server state a queued or running tray lifecycle action shows as.
_ACTION_TRANSITIONS = {
    "start_server": "starting",
    "stop_server": "stopping",
    "restart_server": "restarting",
    "recover_server": "starting",
    "quit": "stopping",
}
_TRANSITIONS = frozenset({"starting", "stopping", "restarting"})
#: Actions that open a folder or only ask the update channel: they run at once
#: on their own thread instead of waiting behind a server start or update on the
#: action thread, and never clear the last error.
_OPEN_ACTIONS = frozenset(
    {"open_logs", "open_server_logs", "open_recovery_report", "check_for_updates"}
)
_SERVER_LINES = {
    "running": "Server running",
    "starting": "Server starting…",
    "stopping": "Server stopping…",
    "restarting": "Server restarting…",
    "unresponsive": "Server not responding",
    "stopped": "Server stopped",
    "conflict": "Server port is occupied",
    "unknown": "Checking server…",
}
#: Earliest retry after a failed restart into the active version.
_RESTART_RETRY_SECONDS = 600.0
#: How often the tray looks at the stored update check; the update channel
#: itself is asked only when that answer is due (``availability.CHECK_INTERVAL``).
_AVAILABILITY_SECONDS = 15 * 60.0
_PREPARATION_SECONDS = 5.0


@dataclass(frozen=True)
class TrayState:
    """The complete state the tray needs from the application facade.

    ``server_state`` is ``running``, ``starting``, ``stopping`` (the server
    process lives but does not listen yet or any more), ``unresponsive``,
    ``stopped``, ``conflict``, ``unknown`` before the first observation, or
    ``not_applicable`` for a Desktop Client. ``running_since`` is when the
    connected server started (canonical UTC, empty when unknown). ``activity``
    holds the rendered lines of the activity history, oldest first; ``details``
    holds the labeled rows of the status window. ``restart_pending`` means
    another version became active since this tray started and no update is
    running, so the tray should hand over to a successor running the active
    version. ``server_request`` is a server start or restart another process
    handed to the tray, reported once for the controller to run as an action.
    ``available_update`` names the newer version the update channel publishes,
    empty when none is known. ``available_update_id`` binds the action to the
    displayed version. ``update_ready`` means that version has been prepared.
    ``recovery_report`` is the path of the report a failed start of this tray
    wrote, empty when its last start succeeded.
    ``approvals`` holds the root Session ``(agent, session_id)`` of each approval
    request waiting for the user, oldest first.
    """

    server_state: str
    install_shape: str
    update_phase: str | None = None
    update_message: str = ""
    version: str = ""
    exit_requested: bool = False
    error: str = ""
    server_url: str = ""
    activity: tuple[str, ...] = ()
    running_since: str = ""
    details: tuple[tuple[str, str], ...] = ()
    restart_pending: bool = False
    server_request: ServerRequest | None = None
    available_update: str = ""
    available_update_id: str | None = None
    update_ready: bool = False
    crashed_server: CrashedServer | None = None
    recovery_report: str = ""
    approvals: tuple[tuple[str, str], ...] = ()


class TraySink(Protocol):
    """Receives facade observations from any thread."""

    def changed(self) -> None: ...

    def show(self, toast: Toast) -> None: ...

    def dismiss(self, key: str) -> None: ...


class TrayActions(Protocol):
    """Application operations exposed to the thin tray adapter."""

    def state(self) -> TrayState: ...

    def watch(self, sink: TraySink) -> None: ...

    def unwatch(self) -> None: ...

    def start_server(self) -> None: ...

    def recover_server(self, crash: CrashedServer) -> None: ...

    def stop_server(self) -> None: ...

    def restart_server(self) -> None: ...

    def answer_server_request(self, request: ServerRequest) -> None: ...

    def open_desktop(self) -> None: ...

    def open_browser(self) -> None: ...

    def open_session(self, agent: str, session: str) -> None: ...

    def open_extension_page(self, extension: str, page_id: str, route: str) -> None: ...

    def open_changelog(self, version: str) -> None: ...

    def start_update(self, version_id: str | None = None) -> None: ...

    def check_for_updates(self) -> None: ...

    def refresh_availability(self, *, check_channel: bool = True) -> bool: ...

    def open_logs(self) -> None: ...

    def open_server_logs(self) -> None: ...

    def open_recovery_report(self) -> None: ...

    def restart(self) -> None: ...

    def quit(self) -> None: ...


@dataclass(frozen=True)
class TrayMenuItem:
    """Backend-independent menu item, used to construct the native menu."""

    label: str
    action: str | None = None
    enabled: bool = True
    default: bool = False
    separator: bool = False
    target: str | None = None


@dataclass(frozen=True)
class TrayStatus:
    """Content of the status window."""

    title: str
    headline: str
    failed: bool
    rows: tuple[tuple[str, str], ...]
    activity: tuple[str, ...]
    buttons: tuple[TrayMenuItem, ...]


@dataclass(frozen=True)
class TrayPresentation:
    """Everything a native view shows; views apply only what changed.

    ``icon`` is ``normal``, ``stopped``, ``busy`` (an update or a server
    transition runs) or ``error``.
    """

    icon: str
    tooltip: str
    menu: tuple[TrayMenuItem, ...]
    status: TrayStatus


class TrayView(Protocol):
    """Native tray surface; every method may be called from any thread."""

    def present(self, presentation: TrayPresentation) -> None:
        """Show a presentation; the controller calls it one at a time, newest last.

        It runs under the controller's publish lock, so it must return promptly
        and must not call back into the controller.
        """
        ...

    def show_toast(self, toast: Toast) -> None: ...

    def dismiss_toast(self, key: str) -> None: ...

    def show_status(self) -> None: ...

    def interacting(self) -> bool:
        """Whether the user may be using the tray: open menu, shown toast or status window."""
        ...

    def stop(self) -> None: ...


class TrayController:
    """Run facade actions on one action thread and project facade state onto one native view.

    State refreshes run on their own thread, so the view keeps showing what
    happens while an action such as a server start takes its time. Opening a
    log folder runs on a third thread, so it never waits for such an action. A queued or
    running lifecycle action shows as its transition (starting, stopping,
    restarting) and withholds the lifecycle actions until it finished.
    """

    def __init__(
        self,
        actions: TrayActions,
        *,
        poll_interval: float = 1.0,
        availability_interval: float = _AVAILABILITY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self._actions = actions
        self._poll_interval = poll_interval
        self._availability_interval = availability_interval
        self._clock = clock
        self._state: TrayState | None = None
        self._status_error = ""
        self._update_requested = False
        self._restarted = False
        self._restart_retry_at: float | None = None
        self._pending: list[str] = []
        self._work: queue.Queue[Callable[[], object] | None] = queue.Queue()
        self._open_work: queue.Queue[Callable[[], object] | None] = queue.Queue()
        self._wake = threading.Event()
        self._availability_wake = threading.Event()
        self._closed = threading.Event()
        self._view: TrayView | None = None
        self._state_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._published: TrayPresentation | None = None
        self._worker = threading.Thread(
            target=self._run_queue, args=(self._work,), name="vbot-tray", daemon=True
        )
        self._poller = threading.Thread(target=self._run_poller, name="vbot-tray-poll", daemon=True)
        self._opener = threading.Thread(
            target=self._run_queue, args=(self._open_work,), name="vbot-tray-open", daemon=True
        )
        # Waits for the network now and then; never joined at close.
        self._availability = threading.Thread(
            target=self._follow_availability, name="vbot-tray-availability", daemon=True
        )

    def start(self, *, start_server: bool = False) -> None:
        """Start the action and refresh threads; optionally start the server first."""

        self._worker.start()
        self._poller.start()
        self._opener.start()
        self._availability.start()
        if start_server:
            self._queue("start_server", self._actions.start_server)
        self.changed()

    def close(self) -> None:
        """Stop both threads after the native tray loop exits."""

        self._closed.set()
        self._wake.set()
        self._availability_wake.set()
        self._work.put(None)
        self._open_work.put(None)
        for thread in (self._poller, self._worker, self._opener):
            if thread.is_alive():
                thread.join(timeout=self._poll_interval + 1.0)

    def attach_view(self, view: TrayView) -> None:
        """Attach the native view after lazy backend initialization."""

        self._view = view
        self._publish(force=True)

    def menu_items(self) -> tuple[TrayMenuItem, ...]:
        """Return the currently available menu without importing a GUI library."""

        state = self._current_state()
        if state is None:
            return (TrayMenuItem("vBot\nStarting…"), TrayMenuItem("Quit vBot", "quit"))

        update_active = self._update_active(state)
        server = self._server_state(state)
        title, status, _failed = self._status_line(state)
        separator = TrayMenuItem("", enabled=False, separator=True)
        items: list[TrayMenuItem] = [TrayMenuItem(f"{title}\n{status}", enabled=False), separator]
        if state.approvals:
            # A left click opens the oldest request until every request is answered.
            items.append(
                TrayMenuItem(_approvals_label(len(state.approvals)), "open_approval", default=True)
            )
        if state.install_shape in _DESKTOP_SHAPES:
            items.append(TrayMenuItem("Open Desktop", "open_desktop", default=not state.approvals))
        if state.install_shape in _SERVER_SHAPES:
            lifecycle = not update_active
            if server == "running":
                items.extend(
                    (
                        TrayMenuItem(
                            "Open in browser",
                            "open_browser",
                            default=state.install_shape not in _DESKTOP_SHAPES
                            and not state.approvals,
                        ),
                        separator,
                        TrayMenuItem("Restart server", "restart_server", enabled=lifecycle),
                        TrayMenuItem("Stop server", "stop_server", enabled=lifecycle),
                    )
                )
            elif server == "unresponsive":
                # The server process lives, so a start would be refused; only its
                # own restart or stop can recover it.
                items.extend(
                    (
                        separator,
                        TrayMenuItem("Restart server", "restart_server", enabled=lifecycle),
                        TrayMenuItem("Stop server", "stop_server", enabled=lifecycle),
                    )
                )
            elif server == "starting" and self._own_transition() is None:
                # Started elsewhere (the tray's own start is its running action);
                # a start that never finishes can still be stopped.
                items.extend(
                    (separator, TrayMenuItem("Stop server", "stop_server", enabled=lifecycle))
                )
            elif server in {"stopped", "conflict"}:
                items.extend(
                    (separator, TrayMenuItem("Start server", "start_server", enabled=lifecycle))
                )
        items.extend(
            (
                separator,
                TrayMenuItem(
                    f"Update to vBot {state.available_update}"
                    if state.update_ready
                    else f"Prepare and update to vBot {state.available_update}",
                    "start_update",
                    enabled=not update_active,
                    target=state.available_update_id,
                )
                if state.available_update
                else TrayMenuItem(
                    "Check for updates", "check_for_updates", enabled=not update_active
                ),
                TrayMenuItem("Status…", "show_status"),
                TrayMenuItem("Application logs", "open_logs"),
            )
        )
        if state.install_shape in _SERVER_SHAPES:
            items.append(TrayMenuItem("Server logs", "open_server_logs"))
            if state.recovery_report and server != "running":
                items.append(TrayMenuItem("Open recovery report", "open_recovery_report"))
        items.extend((separator, TrayMenuItem("Quit vBot", "quit", enabled=not update_active)))
        return tuple(items)

    def presentation(self) -> TrayPresentation:
        """Return the complete projection a native view displays."""

        menu = self.menu_items()
        state = self._current_state()
        if state is None:
            status = TrayStatus("vBot", "Starting…", False, (), (), ())
            return TrayPresentation("normal", "vBot", menu, status)
        title, line, failed = self._status_line(state)
        update_active = self._update_active(state)
        server = self._server_state(state)
        if failed or server in {"conflict", "unresponsive"}:
            icon = "error"
        elif update_active or server in _TRANSITIONS:
            icon = "busy"
        elif state.install_shape in _SERVER_SHAPES and server == "stopped":
            icon = "stopped"
        elif state.approvals:
            icon = f"approvals:{len(state.approvals)}"
        else:
            icon = "normal"
        with self._state_lock:
            error = self._status_error or state.error
        buttons = tuple(
            item
            for item in menu
            if item.action
            in {
                "start_server",
                "restart_server",
                "start_update",
                "check_for_updates",
                "open_logs",
                "open_recovery_report",
            }
        )
        rows = state.details
        if error:
            rows = (("Last error", error), *rows)
        headline = line
        if update_active and state.update_message:
            headline = f"{line} {state.update_message}"
        elif server == "running" and state.running_since:
            headline = line.replace(
                "Server running", f"Server running since {local_time(state.running_since)}", 1
            )
        status = TrayStatus(title, headline, failed, rows, state.activity, buttons)
        tooltip = f"{title} — {line}"
        if state.approvals:
            tooltip = f"{title} — {_approvals_label(len(state.approvals))} · {line}"
        return TrayPresentation(icon, tooltip[:127], menu, status)

    def invoke(self, action: str, target: str | None = None) -> None:
        """Queue one enabled facade action; native callbacks return immediately."""

        item = next(
            (candidate for candidate in self.menu_items() if candidate.action == action), None
        )
        if item is None or not item.enabled:
            return
        if action == "show_status":
            if self._view is not None:
                self._view.show_status()
            return
        if action == "open_approval":
            state = self._current_state()
            if state is not None and state.approvals:
                agent, session = state.approvals[0]
                self._queue("open_session", lambda: self._actions.open_session(agent, session))
            return
        if action == "start_update":
            version_id = target if target is not None else item.target
            self._queue(action, lambda: self._actions.start_update(version_id))
            return
        if action in _OPEN_ACTIONS:
            callback = getattr(self._actions, action)

            def run() -> None:
                self._run_action(action, callback, clears_error=False)
                if action == "check_for_updates":
                    self._availability_wake.set()
                self.changed()

            self._open_work.put(run)
            return
        self._queue(action, getattr(self._actions, action))

    def invoke_default(self) -> None:
        """Run the primary action of a left click on the notification-area icon."""

        default = next((item for item in self.menu_items() if item.default and item.enabled), None)
        self.invoke(default.action if default is not None and default.action else "show_status")

    def activate_toast(self, toast: Toast) -> None:
        """Open what a clicked toast refers to."""

        if toast.changelog_version is not None:
            version = toast.changelog_version
            self._queue("open_changelog", lambda: self._actions.open_changelog(version))
            return
        if toast.extension_page is not None:
            target = toast.extension_page
            self._queue("open_extension_page", lambda: self._actions.open_extension_page(*target))
            return
        if toast.session is None:
            self.invoke("show_status")
            return
        agent, session = toast.session
        self._queue("open_session", lambda: self._actions.open_session(agent, session))

    def changed(self) -> None:
        """Refresh facade state soon; repeated signals coalesce."""

        self._wake.set()

    def show(self, toast: Toast) -> None:
        if self._view is not None:
            self._view.show_toast(toast)

    def dismiss(self, key: str) -> None:
        if self._view is not None:
            self._view.dismiss_toast(key)

    def _queue(self, action: str, callback: Callable[[], None]) -> None:
        self._enqueue(action, lambda: self._run_action(action, callback))

    def _enqueue(self, action: str, work: Callable[[], object]) -> None:
        with self._state_lock:
            if action == "start_update":
                if self._update_requested:
                    return
                self._update_requested = True
            self._pending.append(action)

        def run() -> None:
            try:
                work()
            finally:
                with self._state_lock:
                    self._pending.remove(action)
                self.changed()

        self._work.put(run)
        self._publish()

    @staticmethod
    def _run_queue(work_queue: queue.Queue[Callable[[], object] | None]) -> None:
        while (work := work_queue.get()) is not None:
            work()

    def _run_poller(self) -> None:
        while not self._closed.is_set():
            self._wake.wait(timeout=self._poll_interval)
            self._wake.clear()
            if self._closed.is_set():
                return
            self._poll_state()

    def _follow_availability(self) -> None:
        next_check = time.monotonic()
        while not self._closed.is_set():
            pending = False
            try:
                now = time.monotonic()
                check_channel = now >= next_check
                if check_channel:
                    next_check = now + self._availability_interval
                pending = self._actions.refresh_availability(check_channel=check_channel)
            except Exception:  # a failed look never ends the thread
                _LOGGER.exception("Could not follow the update check")
            self.changed()
            delay = max(0.0, next_check - time.monotonic())
            self._availability_wake.wait(min(delay, _PREPARATION_SECONDS) if pending else delay)
            self._availability_wake.clear()

    def _poll_state(self) -> None:
        with self._state_lock:
            # Only a read begun after dispatch returned can see its durable
            # operation. A poll during dispatch may still see an older update.
            update_dispatched = self._update_requested and "start_update" not in self._pending
        try:
            state = self._actions.state()
            if not isinstance(state, TrayState):
                raise TypeError("TrayActions.state() must return TrayState")
        except Exception as error:  # facade failures must never kill the refresh thread
            self._record_error("Could not refresh vBot status", error)
            return
        with self._state_lock:
            self._state = state
            if update_dispatched:
                self._update_requested = False
            quit_pending = "quit" in self._pending
            operator_action = any(
                action in {"start_server", "stop_server", "restart_server", "quit", "restart_tray"}
                for action in self._pending
            )
        if (request := state.server_request) is not None:
            # Shows as the tray's own transition, like a start or restart from its menu.
            self._queue(
                f"{request.command}_server", lambda: self._actions.answer_server_request(request)
            )
        if state.exit_requested:
            if not quit_pending:
                self._queue("quit", self._actions.quit)
        elif state.restart_pending:
            self._restart(state)
        elif (
            (crash := state.crashed_server) is not None
            and state.server_state == "stopped"
            and request is None
            and not operator_action
            and not self._update_active(state)
        ):
            self._queue("recover_server", lambda: self._actions.recover_server(crash))
        self._publish()

    def _restart(self, state: TrayState) -> None:
        """Hand the tray over to the active version once nobody is using it.

        The attempt runs on the action thread, so it never overlaps a tray
        action. A successful handoff stops the view without quitting: the server
        keeps running for the successor.
        """

        view = self._view
        with self._state_lock:
            busy = bool(self._pending)
        if (
            view is None
            or self._restarted
            or self._update_active(state)
            or (self._restart_retry_at is not None and self._clock() < self._restart_retry_at)
            # A queued tray action goes first; the next poll checks again.
            or busy
            or view.interacting()
        ):
            return
        self._enqueue("restart_tray", self._restart_tray)

    def _restart_tray(self) -> None:
        if self._run_action("restart_tray", self._actions.restart):
            self._restarted = True
        else:
            self._restart_retry_at = self._clock() + _RESTART_RETRY_SECONDS

    def _run_action(
        self, action: str, callback: Callable[[], None], *, clears_error: bool = True
    ) -> bool:
        """Run one facade action; a failure becomes the last error, which a later
        successful action clears unless it only opened a folder."""
        try:
            callback()
        except Exception as error:  # no facade exception may leave the worker unusable
            self._record_error(f"Could not {action.replace('_', ' ')}", error)
            return False
        if not clears_error:
            return True
        with self._state_lock:
            self._status_error = ""
        if action in {"quit", "restart_tray"} and self._view is not None:
            self._view.stop()
        return True

    def _record_error(self, message: str, error: Exception) -> None:
        _LOGGER.exception("%s", message, exc_info=error)
        with self._state_lock:
            self._status_error = f"{message}: {error}"
        self._publish()

    def _current_state(self) -> TrayState | None:
        with self._state_lock:
            return self._state

    def _server_state(self, state: TrayState) -> str:
        """The facade's server state, overlaid by the tray's own pending lifecycle action."""

        if state.install_shape not in _SERVER_SHAPES:
            return state.server_state
        return self._own_transition() or state.server_state

    def _own_transition(self) -> str | None:
        """The transition of the tray's own queued or running lifecycle action, if any."""

        with self._state_lock:
            action = next((item for item in self._pending if item in _ACTION_TRANSITIONS), None)
        return _ACTION_TRANSITIONS[action] if action is not None else None

    def _update_active(self, state: TrayState) -> bool:
        with self._state_lock:
            return self._update_requested or (
                state.update_phase is not None and state.update_phase not in _FINISHED_UPDATE_PHASES
            )

    def _status_line(self, state: TrayState) -> tuple[str, str, bool]:
        """Return the title, the one-line status and whether it reports a failure.

        The line always says how the server stands; a failed action or update
        adds a note, and the status window has the details.
        """

        with self._state_lock:
            error = self._status_error
        title = f"vBot {state.version}" if state.version else "vBot"
        if self._update_active(state):
            line = "Updating…"
        elif state.install_shape in _SERVER_SHAPES:
            line = _SERVER_LINES.get(self._server_state(state), "Server status unavailable")
        else:
            line = "Desktop Client"
        update_failed = state.update_phase in _FAILED_UPDATE_PHASES
        if error or state.error:
            line += " · action failed"
        elif update_failed:
            line += " · update failed"
        elif state.update_phase == "prepared":
            line += " · update prepared, not active"
        return title, line, bool(error or state.error or update_failed)

    def _publish(self, *, force: bool = False) -> None:
        view = self._view
        if view is None:
            return
        # Refresh, action and UI threads all publish. Projecting and presenting
        # one at a time keeps a projection of older state from reaching the view
        # after a newer one, which a later unchanged poll would never correct.
        with self._publish_lock:
            presentation = self.presentation()
            if not force and presentation == self._published:
                return
            self._published = presentation
            try:
                view.present(presentation)
            except Exception:
                _LOGGER.exception("Could not refresh the vBot tray")


def run_tray(actions: TrayActions, icon_path: Path, *, start_server: bool = False) -> None:
    """Run the native tray loop, importing its platform backend lazily.

    With ``start_server`` the tray starts the server as its first action, once
    its icon shows.
    """

    if sys.platform != "win32":
        raise RuntimeError("The vBot tray host requires Windows")
    from cli.application import windows_tray

    controller = TrayController(actions)
    view = windows_tray.WindowsTray(controller, icon_path)
    controller.attach_view(view)
    actions.watch(controller)
    controller.start(start_server=start_server)
    try:
        view.run()
    finally:
        actions.unwatch()
        controller.close()


def _approvals_label(count: int) -> str:
    return "1 approval waiting" if count == 1 else f"{count} approvals waiting"
