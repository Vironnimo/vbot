"""Tray-facing application facade for one packaged vBot installation."""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import EllipsisType
from typing import Any
from urllib.parse import urlencode

import psutil  # type: ignore[import-untyped]

from cli.application import availability, operations, preparation, processes
from cli.application.activity import JOURNAL_NAME, ActivityJournal, ActivityRecorder
from cli.application.availability import Availability
from cli.application.monitor import MonitorStatus, ServerMonitor
from cli.application.notifications import Notifier
from cli.application.server_exit import CrashedServer, ServerExitWatch
from cli.application.state import (
    ApplicationError,
    Installation,
    Operation,
    contained,
    discover,
    exclusive,
    load_installation,
    loaded_version_id,
    read_json,
    write_json,
)
from cli.application.state import (
    operations as stored_operations,
)
from cli.application.tray import TraySink, TrayState, run_tray
from cli.server_management import (
    CommandResult,
    HealthProbeResult,
    ServerInstance,
    ServerState,
    classify_server,
)
from core.extensions.notifications import page_link
from core.utils import changelog
from core.utils.logging import LogManager
from core.utils.processes import subprocess_creation_flags
from core.utils.server_control import process_started
from core.utils.timestamps import canonical_timestamp, parse_timestamp

_LOGGER = logging.getLogger("vbot.application.host")
_FAILED_UPDATE_PHASES = frozenset({"failed", "rolled_back", "needs_attention"})
#: How long a successor must survive before the handoff counts as started.
_SUCCESSOR_GRACE_SECONDS = 2.0
#: How long a successor waits for its predecessor to release the host lock.
_SUCCESSOR_LOCK_SECONDS = 30.0
#: The sign-in link ``auth.login_ticket`` answers with; nothing else is opened.
_TICKET_PATH = re.compile(r"/auth/ticket/[A-Za-z0-9_-]{16,256}")
#: At most one notice of a newer version per day: the main channel publishes
#: every green commit.
_AVAILABLE_NOTICE_INTERVAL = timedelta(days=1)


class ApplicationFacade:
    """Translate the tray's small action surface to installed application owners.

    ``state`` stays cheap enough to call every second: update records are
    reread only when their files change, and the server state comes from the
    event-stream monitor that :meth:`watch` starts. What happens to the server
    and to updates is recorded in the persisted activity history.

    ``running_version`` names the installed version whose code this tray runs,
    by default derived from the loaded module; ``None`` (a development checkout)
    disables restarts into a newly activated version.
    """

    def __init__(
        self, install: Installation, *, running_version: str | None | EllipsisType = ...
    ) -> None:
        self._install = install
        self._running_version = (
            loaded_version_id(Path(__file__))
            if isinstance(running_version, EllipsisType)
            else running_version
        )
        self._successor_notice = ""
        self._status_error = ""
        # The report a failed tray start wrote, until a later start succeeds.
        self._recovery_report: Path | None = None
        self._active_version_id = ""
        self._display_version = ""
        self._active_release = False
        self._version_signature: tuple[int, int] | None = None
        self._observer = operations.OperationObserver(install)
        self._observed_target = processes.target(install) if install.owns_server else None
        self._desktop_server: tuple[str, ServerInstance] | None = None
        self._source_label: str | None = None
        self._monitor: ServerMonitor | None = None
        self._notifier: Notifier | None = None
        self._progress_id: str | None = None
        self._progress_key: tuple[str, str | None] | None = None
        self._progress_announced = ""
        self._progress_history = False
        self._observed = False
        self._last_update = ""
        # A server start or restart another process handed over, until the tray queues it.
        self._server_request: operations.ServerRequest | None = None
        # The newest update check; written by the controller's availability
        # thread and the check action, read by the once-per-second state poll.
        self._availability: tuple[Availability | None, bool, bool] = (None, False, False)
        # Serialize observers' announcements. The poll reads the published tuple
        # directly, even while one observer is writing the journal or showing a toast.
        self._availability_notice_lock = threading.Lock()
        # Tells how the owned server process ended when it bypassed its shutdown.
        self._server_exit = (
            ServerExitWatch(
                self._server_target,
                expected_server=lambda process: (
                    self._running_version is not None
                    and processes.is_installed_server(
                        install, process, version_id=self._running_version
                    )
                ),
            )
            if install.owns_server
            else None
        )
        self._activity = ActivityRecorder(
            ActivityJournal(install.root / "logs" / JOURNAL_NAME),
            owns_server=install.owns_server,
            server_exit=self._server_exit,
        )

    def state(self) -> TrayState:
        # Hand the controller any already accepted request before taking another.
        if (
            self._server_request is None
            and (self._install.root / operations.DISPATCH_REQUEST).exists()
        ):
            self._dispatch_requested()
        try:
            operation = self._observer.latest()
            update_idle = operation is None or operation.terminal
        except Exception as error:
            self.report_error(f"Could not read update status: {error}")
            operation, update_idle = None, False
        version = self._version()
        checked, ready, preparing = self._current_availability()
        offer = checked.available if checked is not None else None
        self._observe_update(operation)
        server_state, server_url = self._server()
        state = TrayState(
            server_state=server_state,
            install_shape=self._install.install_shape,
            update_phase=operation.phase if operation else None,
            update_message=operation.message if operation else "",
            version=version,
            exit_requested=_valid_exit_request(self._install.root),
            error=self._status_error,
            server_url=server_url,
            activity=self._activity.journal.lines(),
            running_since=self._activity.running_since(),
            details=self._details(server_url, checked, ready=ready, preparing=preparing),
            restart_pending=update_idle and self._activation_changed(),
            server_request=self._server_request,
            available_update=checked.offered_label if checked is not None else "",
            available_update_id=offer.version_id if offer is not None else None,
            update_ready=ready,
            crashed_server=self._server_exit.take_crash()
            if self._server_exit is not None
            else None,
            recovery_report=str(self._recovery_report) if self._recovery_report else "",
            approvals=self._notifier.open_approvals() if self._notifier is not None else (),
        )
        # A failed status read must leave an accepted request for the next poll.
        self._server_request = None
        return state

    def record_tray_start(self, *, successor: bool) -> None:
        """Note in the activity history that this tray started."""

        try:
            version = self._version()
        except ApplicationError, OSError:
            version = ""
        if successor and self._active_release:
            self._successor_notice = version
        if successor:
            kind, text = "tray_restarted", f"Tray restarted into vBot {version}"
        else:
            kind = "tray_started"
            text = f"vBot tray started (vBot {version})" if version else "vBot tray started"
        self._activity.journal.record(kind, text)

    def watch(self, sink: TraySink) -> None:
        """Follow the server's event stream and report changes and toasts to ``sink``."""

        monitor: ServerMonitor | None = None

        async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
            return None if monitor is None else await monitor.rpc(method, params)

        notifier = Notifier(
            sink,
            rpc,
            owns_server=self._install.owns_server,
            update_active=self._update_running,
            updated_version=self._successor_notice,
        )
        from cli.application.desktop import desktop_sign_in

        monitor = ServerMonitor(
            self._monitor_target,
            _MonitorEvents(notifier, self._activity, sink),
            local=self._install.owns_server,
            user_agent=f"vBot-Tray/{self._version() or 'unknown'} (Windows)",
            classify=self._classify_server if self._install.owns_server else None,
            # A Desktop Client's tray signs in as the Desktop's Device.
            device_sign_in=None if self._install.owns_server else desktop_sign_in,
        )
        self._notifier, self._monitor = notifier, monitor
        self._successor_notice = ""
        monitor.start()

    def unwatch(self) -> None:
        if self._monitor is not None:
            self._monitor.close()
        if self._server_exit is not None:
            self._server_exit.close()

    def start_server(self) -> None:
        self._start_server()

    def _start_server(self) -> CommandResult:
        self._require_server()
        self._activity.expect_start()
        with (
            self._recording("Could not start the server"),
            exclusive(self._install.root, "operation"),
        ):
            result = processes.start(load_installation(self._install.root))
            self._require_success(result)
        self._recovery_report = None
        self._clear_status_error()
        self._reconnect()
        return result

    def recover_server(self, crash: CrashedServer) -> None:
        """Start a proven crashed normal server only while its target is still ours."""
        watch = self._server_exit
        if watch is None:
            return
        with (
            self._recording("Could not recover the server after a crash"),
            exclusive(self._install.root, "operation"),
        ):
            install = load_installation(self._install.root)
            # Admit under the same dispatch lock as an update. Its worker then
            # waits on our operation lock while the admitted server starts.
            with exclusive(install.root, "dispatch"):
                if (
                    not install.owns_server
                    or install.version().name != self._running_version
                    or _valid_exit_request(install.root)
                    or any(not operation.terminal for operation in stored_operations(install))
                    or not crash.still_owns(processes.target(install))
                ):
                    return
            if processes.server_state(install) != "absent":
                return
            watch.restarting()
            self._activity.journal.record(
                "server_recovery",
                f"Starting the server after the crash of process {crash.pid}",
            )
            self._activity.expect_start()
            self._require_success(processes.start(install))
        self._recovery_report = None
        self._clear_status_error()
        self._reconnect()

    def stop_server(self, *, initiator: str = "tray_stop") -> None:
        self._require_server()
        self._expect_stop(initiator)
        with (
            self._recording("Could not stop the server"),
            exclusive(self._install.root, "operation", allow_removal=True),
        ):
            install = load_installation(self._install.root)
            self._require_success(processes.stop(install, initiator=initiator))
        self._clear_status_error()

    def restart_server(self) -> None:
        self._restart_server()

    def _restart_server(self) -> CommandResult:
        self._require_server()
        self._expect_stop("tray_restart")
        with (
            self._recording("Could not restart the server"),
            exclusive(self._install.root, "operation"),
        ):
            install = load_installation(self._install.root)
            self._require_success(processes.stop(install, initiator="tray_restart"))
            result = processes.start(install)
            self._require_success(result)
        self._recovery_report = None
        self._clear_status_error()
        self._reconnect()
        return result

    def answer_server_request(self, request: operations.ServerRequest) -> None:
        """Run a server start or restart another process handed over, and report its result.

        The requester, such as a CLI inside a coding agent's Windows Job, waits
        for the result; the server this tray starts outlives that application.
        """

        try:
            result = (
                self._restart_server() if request.command == "restart" else self._start_server()
            )
        except Exception as error:
            operations.answer_server_request(
                self._install,
                request,
                ok=False,
                message=str(error) or type(error).__name__,
                recovery_report=self._recovery_report,
            )
            raise
        operations.answer_server_request(
            self._install, request, ok=True, message=result.message, process_id=result.process_id
        )

    def open_desktop(self, *, host: str | None = None, port: int | None = None) -> None:
        from cli.application.desktop import open_desktop

        open_desktop(self._install, host=host, port=port)

    def open_browser(self) -> None:
        self._require_server()
        webbrowser.open(self._browser_url(""))

    def open_session(self, agent: str, session: str) -> None:
        """Show one Session in the Desktop, or in the browser without a Desktop."""

        from cli.application.desktop import desktop_server, open_desktop

        if self._install.install_shape == "server":
            query = urlencode({"open_agent": agent, "open_session": session})
            webbrowser.open(self._browser_url(f"/?{query}"))
        elif self._install.owns_server:
            open_desktop(self._install, open_session=(agent, session))
        else:
            server = desktop_server()
            if server is None:
                raise ApplicationError("The Desktop has no server to open this Session on")
            open_desktop(
                self._install, host=server.host, port=server.port, open_session=(agent, session)
            )

    def _browser_url(self, page: str) -> str:
        """Where a browser opens ``page`` of the owned server, signed in when the mode needs it.

        In the access mode ``authenticated`` a browser needs a Device: the tray
        asks the server for a one-time login ticket with the server's local
        access token and opens its sign-in link at the public URL; the ticket
        lands the browser on ``page``. A browser that is signed in already keeps
        its Device. The installation record is read again: ``vbot application
        access`` changes it while the tray runs. Inside an Agent's Run no ticket
        is minted.
        """

        from cli.device_management import run_refusal
        from cli.device_pairing import device_name
        from cli.rpc_client import rpc_call

        try:
            install = load_installation(self._install.root)
        except ApplicationError:
            install = self._install
        target = processes.target(install)
        access = install.access
        if access is None or access.mode != "authenticated" or access.public_url is None:
            return f"{target.url}{page}"
        refusal = run_refusal(
            "Signing a browser in", "open vBot yourself from the tray or the Desktop"
        )
        if refusal is not None:
            raise ApplicationError(refusal)
        params = {"name": device_name("Browser", _host())}
        landing, separator, fragment = page.partition("#")
        if landing:
            params["next"] = landing
        result = rpc_call(target, "auth.login_ticket", params)
        if not result.ok:
            if result.failure is not None and result.failure.code == "auth_disabled":
                return f"{target.url}{page}"
            raise ApplicationError(f"Could not sign the browser in: {result.message}")
        path = result.data.get("path")
        if not isinstance(path, str) or not _TICKET_PATH.fullmatch(path):
            raise ApplicationError("Could not sign the browser in: the server sent no sign-in link")
        # A 303 Location without a fragment inherits the link's fragment. Keep
        # it on the browser URL, outside the ticket's path-only next contract.
        return f"{access.public_url}{path}" + (f"#{fragment}" if separator else "")

    def open_extension_page(self, extension: str, page_id: str, route: str) -> None:
        """Open a validated WebUI page, never an Extension-supplied URL."""
        page = page_link(extension, page_id, route)
        if self._install.owns_server:
            webbrowser.open(self._browser_url(page))
            return
        target = self._monitor_target()
        if target is None:
            raise ApplicationError("The Desktop has no server to open this page on")
        webbrowser.open(f"{target.url}{page}")

    def open_changelog(self, version: str) -> None:
        changelog.version_key(version)
        url = (
            self._browser_url("/?changelog=1")
            if self._install.owns_server
            else f"{changelog.RELEASES_URL}/tag/v{version}"
        )
        webbrowser.open(url)

    def start_update(self, version_id: str | None = None) -> None:
        with self._recording("Could not start an update"):
            notes, reviewed = (
                availability.review(self._install)
                if version_id is None
                else availability.review(self._install, offered=version_id)
            )
            warnings = changelog.pre_update_text(notes)
            if warnings and not _confirm_release(notes[0]["version"], warnings):
                return
            if reviewed is not None:
                operations.request_update(self._install, host=True, reviewed_version_id=reviewed)
            else:
                operations.request_update(self._install, host=True)

    def check_for_updates(self) -> None:
        """Ask the update channel now and answer with a toast either way."""

        result = availability.check(self._install)
        if result.error:
            raise ApplicationError(result.error)
        preparation.schedule(self._install, result)
        self._observe_availability(result, requested=True)

    def open_logs(self) -> None:
        path = self._install.root / "logs"
        path.mkdir(parents=True, exist_ok=True)
        _open_folder(path)

    def open_server_logs(self) -> None:
        self._require_server()
        path = processes.target(self._install).data_dir / "logs"
        path.mkdir(parents=True, exist_ok=True)
        _open_folder(path)

    def open_recovery_report(self) -> None:
        """Show the report of the failed start, selected in its folder on Windows."""
        report = self._recovery_report
        if report is None:
            raise ApplicationError("No recovery report was written since the tray started")
        if not report.exists():
            raise ApplicationError(f"The recovery report no longer exists: {report}")
        _reveal_file(report)

    def restart(self) -> None:
        """Start a successor tray on the active version; the server keeps running.

        The successor is the stable bootstrap, which resolves the active version
        itself and waits for this host to release its lock. Raises
        ``ApplicationError`` when the successor exits at once; this tray then
        keeps running. The caller stops this tray after a successful handoff.
        """

        if self._running_version is None:
            raise ApplicationError("This tray does not run from an installed version")
        self._version()
        process = subprocess.Popen(
            [str(self._install.root / "vBot.exe")],
            cwd=self._install.root,
            env={**operations.child_environment(self._install), operations.HOST_SUCCESSOR_ENV: "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess_creation_flags(new_process_group=True, breakaway=True),
            start_new_session=os.name != "nt",
        )
        try:
            process.wait(timeout=_SUCCESSOR_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        else:
            raise ApplicationError(
                f"The tray for the active version exited at once (exit code {process.returncode})"
            )
        _LOGGER.info(
            "Tray restarting into the active version (from=%s to=%s)",
            self._running_version,
            self._active_version_id,
        )

    def quit(self) -> None:
        if self._install.owns_server:
            self.stop_server(initiator="tray_quit")

    def report_error(self, message: str) -> None:
        """Expose a recoverable host failure through the next tray state."""

        self._status_error = message

    def _require_server(self) -> None:
        if not self._install.owns_server:
            raise ApplicationError("This Desktop Client installation has no local server")

    def _require_success(self, result: object) -> None:
        if getattr(result, "ok", False) is not True:
            report = getattr(result, "recovery_report", None)
            if report is not None:
                self._recovery_report = report
            raise ApplicationError(str(getattr(result, "message", "Application action failed")))

    def _clear_status_error(self) -> None:
        self._status_error = ""

    def _dispatch_requested(self) -> None:
        """Take over what another process handed to this tray (``operations.dispatch_requested``).

        This tray runs outside the Windows Job of a requester such as a coding
        agent's shell, so the update worker and the servers it starts outlive
        that requester. Runs on the refresh thread: the requester waits for it.
        An update worker starts here; a server start or restart is accepted here
        and runs as a tray action (``answer_server_request``).
        """

        try:
            request = operations.dispatch_requested(self._install)
        except Exception as error:
            _LOGGER.warning("A request handed to the tray failed (error=%s)", error)
            self._activity.action_failed(f"Could not run a request handed to the tray: {error}")
            self.report_error(f"Could not run a request handed to the tray: {error}")
            return
        if request is not None:
            self._server_request = request

    def _expect_stop(self, initiator: str) -> None:
        self._activity.expect_stop(initiator)
        if self._notifier is not None:
            self._notifier.expect_server_stop()

    @contextmanager
    def _recording(self, failure: str) -> Iterator[None]:
        """Record a failed tray action in the activity history and re-raise it."""

        try:
            yield
        except Exception as error:
            self._activity.action_failed(f"{failure}: {error}")
            raise

    def _reconnect(self) -> None:
        if self._monitor is not None:
            self._monitor.reconnect()

    def _version(self) -> str:
        # Resolve the verified pointer only when its file changed.
        try:
            stat = (self._install.root / "active-version").stat()
            signature: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        if signature is not None and signature == self._version_signature:
            return self._display_version
        self._version_signature = signature
        active = self._install.version()
        if active.name != self._active_version_id:
            release = read_json(active / "release.json", limit=32 * 1024**2)
            version = release.get("version")
            self._active_release = release.get("channel") == "release"
            self._display_version = version if isinstance(version, str) else ""
            self._active_version_id = active.name
            self._source_label = None
        return self._display_version

    def _activation_changed(self) -> bool:
        """Whether another version became active than the one this tray runs.

        Compares the active id that :meth:`_version` caches, so it reads no file.
        """

        return (
            self._running_version is not None
            and bool(self._active_version_id)
            and os.path.normcase(self._active_version_id) != os.path.normcase(self._running_version)
        )

    def _server(self) -> tuple[str, str]:
        status = self._monitor.status if self._monitor is not None else MonitorStatus()
        if not self._install.owns_server:
            return "not_applicable", status.url or ""
        if status.connection == "rejected":
            server_state = "running" if status.vbot else "conflict"
        elif status.connection == "not_listening":
            server_state = self._activity.phase()
        else:
            server_state = {
                "connected": "running",
                # The server runs; it refused only the tray's stream (activity says why).
                "denied": "running",
                "unresponsive": "unresponsive",
                "refused": "stopped",
                "unreachable": "stopped",
            }.get(status.connection, "unknown")
        return server_state, self._server_url()

    def _server_url(self) -> str:
        return self._server_target().url

    def _server_target(self) -> ServerInstance:
        """The target of the monitor's current observation, initially the startup target."""
        assert self._observed_target is not None
        return self._observed_target

    def _classify_server(self, health: HealthProbeResult) -> ServerState:
        """Classify the owned target from the monitor's unanswered ``/health`` request.

        The monitor calls this on its own thread after a failed connect; the
        control record and process check tell a busy server from a stopped one
        without probing the target again.
        """

        return classify_server(self._server_target(), health=health)

    def _monitor_target(self) -> ServerInstance | None:
        if self._install.owns_server:
            try:
                install = load_installation(self._install.root)
            except ApplicationError:
                # The monitor retries a missing target, including after a record repair.
                return None
            target = processes.target(install)
            self._observed_target = target
            return target
        from cli.application.desktop import desktop_server

        server = desktop_server()
        if server is None:
            return None
        if self._desktop_server is None or self._desktop_server[0] != server.origin:
            from cli._server_target import resolve_instance

            self._desktop_server = (server.origin, resolve_instance(url=server.origin))
        return self._desktop_server[1]

    def _update_running(self) -> bool:
        try:
            operation = self._observer.latest()
        except Exception:
            return True
        return operation is not None and not operation.terminal

    def refresh_availability(self, *, check_channel: bool = True) -> bool:
        """Refresh off the state thread and report whether preparation is still running."""

        result: Availability | None
        if check_channel:
            result = availability.refresh(self._install)
            preparation.schedule(self._install, result)
        else:
            result = availability.read(self._install)
        return self._observe_availability(result, requested=False)

    def _observe_availability(self, result: Availability | None, *, requested: bool) -> bool:
        newer = result.available if result is not None else None
        pending = newer is not None and preparation.pending(self._install, newer.version_id)
        ready = newer is not None and preparation.ready(self._install, newer.version_id)
        preparing = pending and not ready
        with self._availability_notice_lock:
            self._availability = (result, ready, preparing)
            if newer is None or result is None:
                if requested and self._notifier is not None:
                    self._notifier.up_to_date(self._version())
                return False
            if ready:
                self._announce_ready(result, newer.version_id, requested=requested)
            elif requested and self._notifier is not None:
                self._notifier.update_found(result.offered_label, preparing=preparing)
        return preparing

    def _announce_ready(self, result: Availability, version_id: str, *, requested: bool) -> None:
        ref = f"ready:{version_id}"
        journal = self._activity.journal
        if not requested and (journal.has(ref) or self._announced_recently()):
            return
        journal.record(
            "update_available", f"vBot {result.offered_label} is ready to update", ref=ref
        )
        if self._notifier is not None:
            self._notifier.update_ready(result.offered_label, requested=requested)

    def _announced_recently(self) -> bool:
        since = datetime.now(UTC) - _AVAILABLE_NOTICE_INTERVAL
        for entry in self._activity.journal.entries():
            if entry.kind != "update_available" or not entry.ref.startswith("ready:"):
                continue
            try:
                if parse_timestamp(entry.at) > since:
                    return True
            except ValueError:
                continue
        return False

    def _current_availability(self) -> tuple[Availability | None, bool, bool]:
        """The newest check, if it was made for the active version.

        Compares the active id that :meth:`_version` caches, so it reads no file.
        """

        result, ready, preparing = self._availability
        if result is None or result.active_version_id != self._active_version_id:
            return None, False, False
        return result, ready, preparing

    def _availability_row(
        self, result: Availability | None, *, ready: bool, preparing: bool
    ) -> str:
        if result is None:
            return "Not checked yet"
        if result.available is not None:
            if ready:
                text = f"vBot {result.offered_label} is ready to update"
            elif preparing:
                text = f"Preparing vBot {result.offered_label}"
            else:
                text = f"vBot {result.offered_label} is published"
        elif result.checked_at:
            text = "This is the newest version"
        else:
            return f"Check failed ({_local_time(result.attempted_at, full=True)}): {result.error}"
        text += f" (checked {_local_time(result.checked_at, full=True)})"
        if result.error:
            text += "; the last check failed"
        return text

    def _observe_update(self, operation: Operation | None) -> None:
        """Record update milestones and results in the activity history.

        Entries name their operation, so a tray that restarts after the update,
        or starts after one ran without a tray, records each milestone once.
        """

        first, self._observed = not self._observed, True
        if operation is None:
            return
        journal = self._activity.journal
        if operation.id != self._progress_id:
            self._progress_id, self._progress_key = operation.id, None
            self._progress_announced = ""
            # An update already finished when the tray started is only history.
            self._progress_history = first and operation.terminal
            if not operation.terminal:
                journal.record("update_started", "Update started", ref=f"{operation.id}:started")
        key = (operation.phase, operation.target_label)
        if key == self._progress_key:
            return
        self._progress_key = key
        before, target = operation.previous_label, operation.target_label
        if operation.terminal:
            summary = operations.result_summary(self._install, operation)
            self._last_update = f"{summary} ({_local_time(operation.updated_at, full=True)})"
            self._source_label = None
            failed = operation.phase in _FAILED_UPDATE_PHASES
            if failed:
                reason = f"Reason: {operation.error}" if operation.error else ""
                text = " ".join(part for part in (summary, operation.message, reason) if part)
            elif operation.phase == "completed" and target and before and before != target:
                text = f"{summary} ({before} -> {target})"
            else:
                text = summary
            journal.record(
                "update_failed" if failed else "update_finished",
                text,
                level="error" if failed else "info",
                ref=operation.id,
                at=_canonical_or_empty(operation.updated_at),
            )
            successor_will_notify = (
                operation.phase == "completed"
                and self._activation_changed()
                and self._active_release
            )
            if (
                not self._progress_history
                and self._notifier is not None
                and not successor_will_notify
            ):
                self._notifier.update_finished(operation, summary)
            return
        if target and target != self._progress_announced:
            self._progress_announced = target
            journal.record(
                "update_target",
                f"Updating vBot: {before} -> {target}"
                if before and before != target
                else f"Target version: {target}",
                ref=f"{operation.id}:target",
            )

    def _details(
        self,
        server_url: str,
        checked: Availability | None,
        *,
        ready: bool,
        preparing: bool,
    ) -> tuple[tuple[str, str], ...]:
        rows: list[tuple[str, str]] = []
        if self._install.owns_server:
            rows.append(("Server", server_url))
            rows.append(("Data", str(self._install.server_data_directory or "")))
        else:
            rows.append(("Server", server_url or "No Desktop server selected"))
        rows.append(("Updates from", self._update_source()))
        rows.append(
            ("Newest version", self._availability_row(checked, ready=ready, preparing=preparing))
        )
        if self._last_update:
            rows.append(("Last update", self._last_update))
        rows.append(("Installed in", str(self._install.root)))
        return tuple(rows)

    def _update_source(self) -> str:
        if self._source_label is None:
            # `vbot application channel` rewrites the record while the tray runs.
            try:
                channel = load_installation(self._install.root).channel
            except ApplicationError as error:
                self._source_label = f"Unreadable installation record: {error}"
            else:
                self._source_label = {
                    "release": "Published releases",
                    "main": "Newest main builds",
                }[channel]
        return self._source_label


class _MonitorEvents:
    """Deliver monitor observations to the notifier and the activity history.

    Status changes and connection losses also wake the tray.
    """

    def __init__(self, notifier: Notifier, activity: ActivityRecorder, sink: TraySink) -> None:
        self._notifier = notifier
        self._activity = activity
        self._sink = sink

    def status_changed(self, status: MonitorStatus) -> None:
        self._activity.status_changed(status)
        self._notifier.status_changed(status)
        self._sink.changed()

    def connection_lost(self, close_code: int) -> None:
        self._activity.connection_lost(close_code)
        self._notifier.connection_lost(close_code)
        self._sink.changed()

    def event_received(self, event: dict[str, Any]) -> None:
        self._activity.event_received(event)
        self._notifier.event_received(event)


def main() -> int:
    """Run at most one tray host for the explicit packaged installation."""

    install = discover()
    if install is not None:
        run_host(install)
    return 0


def run_host(install: Installation) -> bool:
    """Run the tray until it closes. Return False when another tray holds its lock."""
    # A successor started by a restart waits for its predecessor to exit.
    successor = os.environ.get(operations.HOST_SUCCESSOR_ENV) == "1"
    try:
        with exclusive(install.root, "host", timeout=_SUCCESSOR_LOCK_SECONDS if successor else 0):
            contained(install.root, "host-exit-request.json").unlink(missing_ok=True)
            write_json(
                contained(install.root, "host.json"),
                {
                    "schema_version": 1,
                    "operation_protocol": 2,
                    "pid": os.getpid(),
                    "process_created": process_started(psutil.Process()),
                },
            )
            manager = LogManager(data_dir=install.root, enable_console=False)
            try:
                facade = ApplicationFacade(install)
                facade.record_tray_start(successor=successor)
                start = False
                try:
                    operations.recover_operations(install, host=True)
                    operation = operations.status(install)
                    # A successor keeps the server as its predecessor left it,
                    # including a server the user stopped on purpose.
                    start = (
                        not successor
                        and install.owns_server
                        and (operation is None or operation.terminal)
                    )
                except Exception as error:
                    _LOGGER.exception("Could not recover the packaged application", exc_info=error)
                    facade.report_error(f"Startup failed: {error}")
                # The tray appears at once; the server then starts as a visible tray action.
                run_tray(
                    facade,
                    install.version() / "app" / "desktop" / "icon.ico",
                    start_server=start,
                )
            finally:
                manager.close()
                contained(install.root, "host.json").unlink(missing_ok=True)
                contained(install.root, "host-exit-request.json").unlink(missing_ok=True)
    except ApplicationError as error:
        if str(error) != "Another application operation is running":
            raise
        return False
    return True


def _host() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return ""


def _canonical_or_empty(value: str) -> str:
    """The canonical form of a recorded timestamp; empty records the entry as of now."""

    try:
        return canonical_timestamp(value)
    except ValueError:
        return ""


def _local_time(value: str, *, full: bool = False) -> str:
    try:
        moment = datetime.fromisoformat(value).astimezone()
    except ValueError:
        return value
    return moment.strftime("%Y-%m-%d %H:%M" if full else "%H:%M:%S")


def _confirm_release(version: str, warnings: str) -> bool:
    """Run the native modal on its own UI thread while the tray stays responsive."""
    changelog.version_key(version)
    powershell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-Command",
            Path(__file__).with_name("confirm_update.ps1").read_text(encoding="utf-8"),
        ],
        input=json.dumps(
            {
                "version": version,
                "text": warnings,
                "url": f"{changelog.RELEASES_URL}/tag/v{version}",
            }
        ).encode(),
        capture_output=True,
        creationflags=subprocess_creation_flags(),
    )
    if result.returncode not in (0, 10):
        raise ApplicationError("Could not show the update notices. Run vbot update in a terminal.")
    return result.returncode == 10


def _open_folder(path: Path) -> None:
    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]
        return
    subprocess.Popen(
        ["xdg-open", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _reveal_file(path: Path) -> None:
    if os.name == "nt":
        # Selected in Explorer, the file is ready to drag into an assistant's chat.
        subprocess.Popen(f'explorer /select,"{path}"')
        return
    _open_folder(path)


def _valid_exit_request(root: Path) -> bool:
    """Accept only the bounded request record written by the exact host-exit flow."""

    if not (root / "host-exit-request.json").exists():
        return False
    path = contained(root, "host-exit-request.json")
    if not path.is_file():
        return False
    try:
        request = read_json(path, limit=4096)
    except ApplicationError:
        _LOGGER.warning("Ignoring invalid application host exit request")
        return False
    nonce = request.get("nonce")
    if (
        request.get("schema_version") != 1
        or not isinstance(nonce, str)
        or len(nonce) != 32
        or any(character not in "0123456789abcdef" for character in nonce)
    ):
        _LOGGER.warning("Ignoring invalid application host exit request")
        return False
    return True


if __name__ == "__main__":
    sys.exit(main())
