"""Decide which tray toasts the observed application events deserve.

Every toast kind has a boolean ``notifications.<kind>`` setting on the server.
Run toasts wait briefly before they appear: a Run whose Session a vBot window
already shows is acknowledged as read within that hold, and an acknowledgement
arriving later dismisses the toast.

A completed Run's toast says the Agent finished, so it waits for the end of its
Session's work span: the server reports each Session's activity (working,
waiting for Sub-Agents, commands or results that will wake it again, idle), and
the toast shows once that Session's ``session_activity_changed`` reports idle,
naming how long the span took. A later completion in the same span replaces the
held toast, so a span ends with one. Failure toasts never wait for the span.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from cli.application.monitor import COOPERATIVE_CLOSE_CODES, MonitorStatus
from cli.application.state import Operation
from cli.formatting import duration_text
from core.extensions.notifications import page_link

_LOGGER = logging.getLogger("vbot.application.notifications")

NOTIFICATION_KINDS = (
    "approval_required",
    "run_completed",
    "run_failed",
    "automation_failed",
    "update_result",
    "update_available",
    "server_stopped",
    "extension_notification",
)
SERVER_TOAST_KEY = "server"
#: One toast at a time says what the update channel offers.
AVAILABILITY_TOAST_KEY = "update-available"

_RUN_OUTCOMES = {
    "run_completed": "completed",
    "run_failed": "failed",
    "run_interrupted": "interrupted",
}
_FOREGROUND_RUN_KINDS = frozenset({"user", "system"})
_FAILED_UPDATE_PHASES = frozenset({"failed", "rolled_back", "needs_attention"})
_REMEMBERED_RUNS = 256
# A Cron job's failure that no Run reports, such as a failed check.
_CRON_FAILURE_ALERT_EVENT = "cron_failure_alert"
# The server-owned activity of one Session; its hello lists the Sessions that
# are not idle.
_SESSION_ACTIVITY_EVENT = "session_activity_changed"
_BUSY_STATES = frozenset({"working", "waiting"})
# Windows shows at most this many characters of a toast's body.
_TOAST_BODY_MAX_CHARS = 255

Rpc = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]
# A Session as Run and activity events name it: (project_id, bare agent_id, session_id).
type SessionKey = tuple[str, str, str]


@dataclass(frozen=True)
class Toast:
    """One notification; a click opens ``session`` or else the status window."""

    key: str
    kind: str
    title: str
    body: str
    failure: bool = False
    session: tuple[str, str] | None = None
    extension_page: tuple[str, str, str] | None = None
    changelog_version: str | None = None


class ToastSink(Protocol):
    def changed(self) -> None: ...

    def show(self, toast: Toast) -> None: ...

    def dismiss(self, key: str) -> None: ...


@dataclass(frozen=True)
class _HeldRun:
    """A completed Run's toast waiting for the end of its Session's work span."""

    run_id: str
    kind: str
    event_type: str
    payload: dict[str, Any]


@dataclass
class _SpanNotices:
    """Order independently bridged Runs and remember a span closed by an idle report."""

    terminal_sequence: int = -1
    last_outcome: str | None = None
    last_run_id: str = ""
    finished: bool = False
    duration_ms: float | None = None

    def accept_outcome(
        self,
        run_id: str,
        event_type: str,
        sequence: object,
        pending: dict[str, asyncio.Task[None]],
    ) -> bool:
        if isinstance(sequence, int):
            if sequence < self.terminal_sequence:
                return False
            if self.finished and self.last_outcome == "run_completed":
                # Idle releases the toast into the display delay. A newer
                # terminal event can still replace it until it is shown.
                task = pending.get(self.last_run_id)
                if sequence == self.terminal_sequence or task is None or task.done():
                    return False
                task.cancel()
            self.terminal_sequence = sequence
        elif self.finished and self.last_outcome is not None:
            return False
        self.last_run_id = run_id
        self.last_outcome = event_type
        return True


def run_toast_kind(event_type: object, payload: dict[str, Any]) -> str | None:
    """Return the toast kind a terminal Run event deserves, if any.

    Every Cron failure notifies; a Cron Run that completes notifies only when it
    counts as Agent activity (its job delivers to vBot and it had something to
    report). Other background work (Subagents, Channels, reflections, internal
    continuations) and cancelled Runs do not produce tray toasts.
    """

    if payload.get("notification_allowed") is False:
        return None
    outcome = _RUN_OUTCOMES.get(str(event_type))
    if outcome is None:
        return None
    run_kind = payload.get("run_kind")
    # Protocol field of /ws Run events; present only when false.
    quiet = payload.get("contributes_to_agent_activity") is False
    if run_kind == "cron" or payload.get("schedule_id"):
        if outcome != "completed":
            return "automation_failed"
        return None if quiet else "run_completed"
    if run_kind not in _FOREGROUND_RUN_KINDS or quiet:
        return None
    return "run_completed" if outcome == "completed" else "run_failed"


class Notifier:
    """Turn monitor and update observations into toasts for one tray."""

    def __init__(
        self,
        sink: ToastSink,
        rpc: Rpc,
        *,
        owns_server: bool,
        update_active: Callable[[], bool],
        hold_seconds: float = 1.5,
        updated_version: str = "",
    ) -> None:
        self._updated_version = updated_version
        self._sink = sink
        self._rpc = rpc
        self._owns_server = owns_server
        self._update_active = update_active
        self._hold_seconds = hold_seconds
        self._lock = threading.Lock()
        self._enabled: dict[str, bool] = {}
        self._acknowledged: OrderedDict[str, None] = OrderedDict()
        self._shown: OrderedDict[str, None] = OrderedDict()
        self._pending: dict[str, asyncio.Task[None]] = {}
        self._extension_latest: OrderedDict[str, object] = OrderedDict()
        self._extension_sequence = 0
        # Session activity, touched only on the monitor's thread: the Sessions the
        # server reports as not idle (with their span identity) and the held toasts.
        self._busy: dict[SessionKey, str] = {}
        self._reports_activity = False
        self._span_notices: OrderedDict[tuple[SessionKey, str], _SpanNotices] = OrderedDict()
        self._held: dict[SessionKey, dict[str, _HeldRun]] = {}
        self._approval_revision = -1
        # Pending requests by ``approval:<id>`` and the requests a server restart
        # dropped unanswered by ``unanswered:<id>``, each keyed by its toast.
        self._approval_requests: dict[str, dict[str, Any]] = {}
        # The root Session of each pending request, oldest first, for the tray.
        self._open_approvals: tuple[tuple[str, str], ...] = ()
        self._armed = False
        self._expect_stop = False
        self._server_toast = False

    # Monitor observations, delivered on the monitor's event-loop thread.

    def status_changed(self, status: MonitorStatus) -> None:
        if status.connection == "connected":
            with self._lock:
                self._armed = self._expect_stop = False
                server_toast, self._server_toast = self._server_toast, False
            if server_toast:
                self._sink.dismiss(SERVER_TOAST_KEY)
            self._track(asyncio.get_running_loop().create_task(self._refresh_settings()))
            return
        if status.connection == "unknown":
            return
        with self._lock:
            confirmed = self._armed and status.connection == "refused"
            self._armed = False
            if confirmed and (self._expect_stop or self._update_active()):
                confirmed = False
            if confirmed and self._enabled.get("server_stopped", True):
                self._server_toast = True
            else:
                confirmed = False
        if confirmed:
            self._sink.show(
                Toast(
                    SERVER_TOAST_KEY,
                    "server_stopped",
                    "vBot server stopped",
                    "The server stopped unexpectedly. Start it again from the vBot tray menu.",
                    failure=True,
                )
            )

    def connection_lost(self, close_code: int) -> None:
        with self._lock:
            self._armed = (
                self._owns_server
                and close_code not in COOPERATIVE_CLOSE_CODES
                and not self._expect_stop
            )

    def event_received(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "connection_ready":
            self._connection_ready(event)
            return
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        if event_type == "permissions_approvals":
            self._approvals_changed(payload)
            return
        if event_type == _SESSION_ACTIVITY_EVENT:
            self._activity_changed(payload)
            return
        if event_type == "resource_changed":
            scope = payload.get("scope")
            if payload.get("kind") == "sessions" and isinstance(scope, dict):
                run_id = scope.get("read_run_id")
                if isinstance(run_id, str):
                    self._acknowledge(run_id)
            return
        if event_type == _CRON_FAILURE_ALERT_EVENT:
            if isinstance(payload.get("job_id"), str):
                self._track(
                    asyncio.get_running_loop().create_task(self._deliver_job_alert(payload))
                )
            return
        if event_type == "extension_notification":
            owner, page_id, route = (
                payload.get(name) for name in ("extension", "page_id", "route")
            )
            if not all(isinstance(value, str) for value in (owner, page_id, route)):
                return
            try:
                page_link(str(owner), str(page_id), str(route))
            except TypeError, ValueError:
                return
            if not isinstance(payload.get("title"), str) or not isinstance(
                payload.get("body"), str
            ):
                return
            key = payload.get("key")
            if key is not None and (not isinstance(key, str) or not key):
                return
            self._extension_sequence += 1
            toast_key = (
                f"extension:{owner}:{key}"
                if key is not None
                else f"extension-event:{self._extension_sequence}"
            )
            token = object()
            self._extension_latest[toast_key] = token
            self._extension_latest.move_to_end(toast_key)
            _trim(self._extension_latest)
            self._track(
                asyncio.get_running_loop().create_task(
                    self._deliver_extension_notification(toast_key, token, payload)
                )
            )
            return
        self._run_outcome(str(event_type), payload)

    def _run_outcome(self, event_type: str, payload: dict[str, Any]) -> None:
        kind = run_toast_kind(event_type, payload)
        run_id = payload.get("run_id")
        if kind is None and event_type != "run_cancelled":
            return
        if not isinstance(run_id, str) or run_id in self._pending:
            return
        with self._lock:
            if run_id in self._acknowledged or run_id in self._shown:
                return
        session = _session_key(payload)
        timing = payload.get("timing")
        recorded = _span_key(timing)
        busy = self._busy.get(session)
        span = recorded if self._reports_activity and recorded else busy
        notices = self._notices_for(session, span) if span else None
        if notices is not None and not notices.accept_outcome(
            run_id, event_type, payload.get("terminal_sequence"), self._pending
        ):
            if kind is not None and kind != "run_completed":
                self._deliver(run_id, kind, event_type, payload)
            return
        if span is not None:
            if kind == "run_completed":
                if notices is not None and notices.finished:
                    self._deliver(run_id, kind, event_type, payload, notices.duration_ms)
                    return
                # A fast Run can finish even before the previous idle event.
                # Neither wall time nor opaque ids can order these spans.
                self._held.setdefault(session, {})[span] = _HeldRun(
                    run_id, kind, event_type, payload
                )
                return
            else:
                # Cancellation supersedes an earlier success even though it has no toast.
                self._pop_held(session, span)
        if kind is not None:
            self._deliver(run_id, kind, event_type, payload)

    # Facade observations, delivered from the tray worker thread.

    def expect_server_stop(self) -> None:
        """Announce a stop the tray itself requested; it never raises a toast."""

        with self._lock:
            self._expect_stop = True

    def update_finished(self, operation: Operation, summary: str) -> None:
        with self._lock:
            if not self._enabled.get("update_result", True):
                return
        failed = operation.phase in _FAILED_UPDATE_PHASES
        unchanged = (
            operation.candidate_version is not None
            and operation.candidate_version == operation.previous_version
        )
        title = (
            "vBot update failed"
            if failed
            else "vBot update prepared"
            if operation.phase == "prepared"
            else "vBot is up to date"
            if unchanged
            else "vBot updated"
        )
        body = summary
        if operation.target_label and not failed and not unchanged:
            before = operation.previous_label
            body += (
                f"\nVersion: {before} -> {operation.target_label}"
                if before and operation.phase == "completed"
                else f"\nVersion: {operation.target_label}"
            )
        elif failed and operation.message:
            body += f"\n{operation.message}"
        self._sink.show(Toast(f"update:{operation.id}", "update_result", title, body, failed))

    def _notify_activation(self) -> None:
        with self._lock:
            version, self._updated_version = self._updated_version, ""
            if not version or not self._enabled.get("update_result", True):
                return
        self._sink.show(
            Toast(
                f"updated:{version}",
                "update_result",
                f"Updated to v{version}",
                "What's new?",
                changelog_version=version,
            )
        )

    def update_ready(self, label: str, *, requested: bool) -> None:
        """Announce an update that is ready to install."""

        with self._lock:
            if not requested and not self._enabled.get("update_available", True):
                return
        self._sink.show(
            Toast(
                AVAILABILITY_TOAST_KEY,
                "update_available",
                "vBot is ready to update",
                f"Select Update to vBot {label} in the tray menu to install it.",
            )
        )

    def update_found(self, label: str, *, preparing: bool) -> None:
        """Answer a manual check while the newer version is still unprepared."""

        title = "Preparing vBot update" if preparing else "vBot update found"
        body = (
            f"vBot {label} is being prepared. You can keep using vBot."
            if preparing
            else f"Select Prepare and update to vBot {label} in the tray menu to install it."
        )
        self._sink.show(Toast(AVAILABILITY_TOAST_KEY, "update_available", title, body))

    def up_to_date(self, version: str) -> None:
        """Answer a check the user asked for that found no newer version."""

        body = (
            f"vBot {version} is the newest version on its update channel."
            if version
            else "No newer version is published on this update channel."
        )
        self._sink.show(
            Toast(AVAILABILITY_TOAST_KEY, "update_available", "vBot is up to date", body)
        )

    def open_approvals(self) -> tuple[tuple[str, str], ...]:
        """Return the root Session ``(agent, session_id)`` of each pending request, oldest first."""

        with self._lock:
            return self._open_approvals

    # Internals.

    def _connection_ready(self, hello: dict[str, Any]) -> None:
        """Start over from the hello's activity: a Session it does not list is idle."""

        self._approval_revision = -1
        self._approvals_changed(
            hello.get("permissions_approvals", {"revision": 0, "requests": [], "unanswered": []})
        )

        if hello.get("replay_status") == "resumed":
            # The replay that follows brings every change since the last event
            # this tray saw, idle reports included, so its activity stays valid.
            return
        rows = hello.get("session_activity")
        self._reports_activity = isinstance(rows, list)
        previous = self._busy
        self._busy = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("state") in _BUSY_STATES:
                self._busy[_session_key(row)] = _span_key(row)
        for key, span in previous.items():
            if span and self._busy.get(key) != span:
                self._notices_for(key, span).finished = True
        # The idle report may have been lost with the connection, or the server
        # does not report activity: a span that is over releases its toast.
        for session, spans in list(self._held.items()):
            for span in list(spans):
                if self._busy.get(session) != span:
                    self._release(session, span, None)

    def _approvals_changed(self, snapshot: dict[str, Any]) -> None:
        """Notify once per request and retire it with the authoritative snapshot.

        A pending request's toast asks for an answer; a request the server's
        restart dropped unanswered gets one toast saying so, until its Run is read.
        """
        if not isinstance(snapshot, dict):
            return
        revision, rows = snapshot.get("revision"), snapshot.get("requests")
        dropped = snapshot.get("unanswered", [])
        if (
            not isinstance(revision, int)
            or revision <= self._approval_revision
            or not isinstance(rows, list)
            or not isinstance(dropped, list)
        ):
            return
        self._approval_revision = revision
        requests = {
            f"{prefix}:{row['id']}": row
            for prefix, group in (("approval", rows), ("unanswered", dropped))
            for row in group
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and row.get("agent_id")
            and row.get("session_id")
        }
        for key in self._approval_requests.keys() - requests.keys():
            task = self._pending.pop(key, None)
            if task is not None:
                task.cancel()
            self._sink.dismiss(key)
        previous = self._approval_requests
        # Preserve object identity while a delivery waits for its RPCs.
        self._approval_requests = {key: previous.get(key, row) for key, row in requests.items()}
        for key in requests.keys() - previous.keys():
            task = asyncio.get_running_loop().create_task(
                self._deliver_approval(key, self._approval_requests[key]), name=key
            )
            self._pending[key] = task
            task.add_done_callback(lambda done: self._pending.pop(done.get_name(), None))
            self._track(task)
        open_approvals = tuple(
            _approval_root(row) for key, row in requests.items() if key.startswith("approval:")
        )
        with self._lock:
            changed, self._open_approvals = self._open_approvals != open_approvals, open_approvals
        if changed:
            self._sink.changed()

    async def _deliver_approval(self, key: str, request: dict[str, Any]) -> None:
        ancestors = request.get("ancestors")
        address, session_id = _approval_root(request)
        agent_id = address.partition("@")[0]
        _, session, agent = await asyncio.gather(
            self._refresh_settings(),
            self._rpc("session.get", {"agent_id": address, "session_id": session_id}),
            self._rpc("agent.get", {"id": agent_id}) if "@" not in address else _none(),
        )
        if self._approval_requests.get(key) is not request:
            return
        with self._lock:
            if not self._enabled.get("approval_required", True):
                return
        name = _text(agent.get("name") if agent else None) or address
        row = session.get("session") if session else None
        title = (
            (_text(row.get("title")) or _text(row.get("auto_title")))
            if isinstance(row, dict)
            else ""
        )
        if key.startswith("unanswered:"):
            heading = f"{name}: approval not answered"
            detail = "vBot restarted while a Run waited for your approval; the Run was stopped."
        else:
            heading = f"{name} needs your approval"
            detail = (
                f"Sub-Agent {request['agent_id']} needs your approval to continue."
                if ancestors
                else "A Tool call needs your approval to continue."
            )
        self._sink.show(
            Toast(
                key,
                "approval_required",
                heading,
                f"{title or 'New Session'}\n{detail}"[:_TOAST_BODY_MAX_CHARS],
                session=(address, session_id),
            )
        )

    def _activity_changed(self, payload: dict[str, Any]) -> None:
        session = _session_key(payload)
        if payload.get("state") not in _BUSY_STATES:
            self._busy.pop(session, None)
            finished = payload.get("finished_work")
            duration = (
                _milliseconds(finished.get("duration_ms")) if isinstance(finished, dict) else None
            )
            span = _span_key(finished, start="started_at")
            if span:
                notices = self._notices_for(session, span)
                notices.finished = True
                notices.duration_ms = duration
            for held_span in list(self._held.get(session, {})):
                if not span or held_span == span:
                    self._release(session, held_span, duration)
            return
        # Activity changes for a Session are ordered. A new span supersedes
        # the previous busy one even if its idle report was lost.
        previous = self._busy.get(session)
        self._busy[session] = _span_key(payload)
        if previous is not None and previous != self._busy[session]:
            self._notices_for(session, previous).finished = True
            self._release(session, previous, None)

    def _notices_for(self, session: SessionKey, span: str) -> _SpanNotices:
        key = (session, span)
        notices = self._span_notices.setdefault(key, _SpanNotices())
        self._span_notices.move_to_end(key)
        _trim(self._span_notices)
        return notices

    def _pop_held(self, session: SessionKey, span: str) -> _HeldRun | None:
        spans = self._held.get(session)
        if spans is None:
            return None
        held = spans.pop(span, None)
        if not spans:
            del self._held[session]
        return held

    def _release(self, session: SessionKey, span: str, finished_ms: float | None) -> None:
        held = self._pop_held(session, span)
        if held is not None:
            if span:
                self._notices_for(session, span).finished = True
            self._deliver(held.run_id, held.kind, held.event_type, held.payload, finished_ms)

    def _deliver(
        self,
        run_id: str,
        kind: str,
        event_type: str,
        payload: dict[str, Any],
        finished_ms: float | None = None,
    ) -> None:
        if run_id in self._pending:
            return
        task = asyncio.get_running_loop().create_task(
            self._deliver_run(run_id, kind, event_type, payload, finished_ms),
            name=f"run-notification:{run_id}",
        )
        self._pending[run_id] = task
        task.add_done_callback(lambda _task: self._pending.pop(run_id, None))

    def _acknowledge(self, run_id: str) -> None:
        with self._lock:
            self._acknowledged[run_id] = None
            _trim(self._acknowledged)
            shown = run_id in self._shown
        for session, spans in list(self._held.items()):
            for span, held in list(spans.items()):
                if held.run_id == run_id:
                    self._pop_held(session, span)
        task = self._pending.pop(run_id, None)
        if task is not None:
            task.cancel()
        if shown:
            self._sink.dismiss(f"run:{run_id}")

    async def _deliver_run(
        self,
        run_id: str,
        kind: str,
        event_type: str,
        payload: dict[str, Any],
        finished_ms: float | None,
    ) -> None:
        await asyncio.sleep(self._hold_seconds)
        agent_id = str(payload.get("agent_id") or "")
        project_id = payload.get("project_id")
        session_id = str(payload.get("session_id") or "")
        address = f"{agent_id}@{project_id}" if project_id else agent_id
        settings, session, agent, notification = await asyncio.gather(
            self._refresh_settings(),
            self._rpc("session.get", {"agent_id": address, "session_id": session_id}),
            self._rpc("agent.get", {"id": agent_id}) if not project_id else _none(),
            self._rpc(
                "session.notification_status",
                {"agent_id": address, "session_id": session_id, "run_id": run_id},
            ),
        )
        if notification is not None and notification.get("allowed") is False:
            return
        with self._lock:
            if run_id in self._acknowledged or not self._enabled.get(kind, True):
                return
            self._shown[run_id] = None
            _trim(self._shown)
        agent_name = _text(agent.get("name") if agent else None) or agent_id
        row = session.get("session") if session else None
        title = (
            _text(row.get("title")) or _text(row.get("auto_title")) if isinstance(row, dict) else ""
        ) or "New Session"
        self._sink.show(
            Toast(
                f"run:{run_id}",
                kind,
                _run_title(kind, event_type, payload, agent_name),
                _run_body(event_type, payload, title, finished_ms),
                failure=kind != "run_completed",
                session=(address, session_id) if agent_id and session_id else None,
            )
        )

    async def _deliver_job_alert(self, payload: dict[str, Any]) -> None:
        """Show a Cron job's failure alert; it has no Run, so no Session to open."""
        agent_id = str(payload.get("agent_id") or "")
        project_id = payload.get("project_id")
        _settings, agent = await asyncio.gather(
            self._refresh_settings(),
            self._rpc("agent.get", {"id": agent_id}) if agent_id and not project_id else _none(),
        )
        with self._lock:
            if not self._enabled.get("automation_failed", True):
                return
        agent_name = _text(agent.get("name") if agent else None) or agent_id
        body = _text(payload.get("message")) or _text(payload.get("name"))
        if len(body) > _TOAST_BODY_MAX_CHARS:
            body = body[: _TOAST_BODY_MAX_CHARS - 1] + "…"
        self._sink.show(
            Toast(
                f"cron:{payload['job_id']}",
                "automation_failed",
                f"Cron job failed · {agent_name}",
                body,
                failure=True,
            )
        )

    async def _refresh_settings(self) -> None:
        result = await self._rpc("settings.values", {})
        values = result.get("settings") if result else None
        section = values.get("notifications") if isinstance(values, dict) else None
        if not isinstance(section, dict):
            return
        with self._lock:
            self._enabled = {
                kind: section[kind]
                for kind in NOTIFICATION_KINDS
                if isinstance(section.get(kind), bool)
            }
        self._notify_activation()

    async def _deliver_extension_notification(
        self, key: str, token: object, payload: dict[str, Any]
    ) -> None:
        await self._refresh_settings()
        if self._extension_latest.get(key) is not token:
            return
        with self._lock:
            if not self._enabled.get("extension_notification", True):
                return
        # NIF_INFO has one current balloon. Dismiss a matching key before
        # replacement so it cannot be queued behind its own obsolete content.
        self._sink.dismiss(key)
        self._sink.show(
            Toast(
                key,
                "extension_notification",
                payload["title"],
                payload["body"][:_TOAST_BODY_MAX_CHARS],
                extension_page=(payload["extension"], payload["page_id"], payload["route"]),
            )
        )

    def _track(self, task: asyncio.Task[None]) -> None:
        task.add_done_callback(_log_failure)


def _run_title(kind: str, event_type: str, payload: dict[str, Any], agent: str) -> str:
    if kind == "automation_failed":
        label = "Cron Run" if payload.get("run_kind") == "cron" else "Automation"
        return f"{label} failed · {agent}"
    if event_type == "run_interrupted":
        return f"{agent} was interrupted"
    return f"{agent} finished" if kind == "run_completed" else f"{agent} failed"


def _run_body(
    event_type: str, payload: dict[str, Any], session_title: str, finished_ms: float | None
) -> str:
    if event_type == "run_interrupted":
        return f"{session_title}\nAutomatic recovery could not finish the Run."
    error = _text(payload.get("error"))
    if event_type == "run_failed" and error:
        first_line = error.splitlines()[0]
        return f"{session_title}\n{first_line[:160]}"
    if finished_ms is not None:
        return f"{session_title}\nFinished after {duration_text(finished_ms)}"
    return session_title


def _approval_root(request: dict[str, Any]) -> tuple[str, str]:
    """Return the ``(agent address, session_id)`` of the Session a request belongs to.

    A Sub-Agent's request belongs to the root Session of its spawn chain.
    """

    ancestors = request.get("ancestors")
    root = ancestors[-1] if isinstance(ancestors, list) and ancestors else request
    project_id, agent_id, session_id = _session_key(root)
    return (f"{agent_id}@{project_id}" if project_id else agent_id), session_id


def _session_key(payload: dict[str, Any]) -> SessionKey:
    return (
        _text(payload.get("project_id")),
        _text(payload.get("agent_id")),
        _text(payload.get("session_id")),
    )


def _span_key(row: object, *, start: str = "work_started_at") -> str:
    if not isinstance(row, dict):
        return ""
    return _text(row.get("work_span_id")) or _text(row.get(start))


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _milliseconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _trim[K, T](values: OrderedDict[K, T]) -> None:
    while len(values) > _REMEMBERED_RUNS:
        values.popitem(last=False)


async def _none() -> None:
    return None


def _log_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        _LOGGER.warning("Tray notification work failed", exc_info=task.exception())
