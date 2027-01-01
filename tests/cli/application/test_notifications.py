"""Tray toasts: which events deserve one, what it says, and when it disappears."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from cli.application.monitor import MonitorStatus
from cli.application.notifications import Notifier, Rpc, Toast, run_toast_kind
from cli.application.state import Operation

_CONNECTED = MonitorStatus("http://127.0.0.1:8420", "connected", True)
_REFUSED = MonitorStatus("http://127.0.0.1:8420", "refused")


class _Sink:
    def __init__(self) -> None:
        self.shown: list[Toast] = []
        self.dismissed: list[str] = []
        self.changes = 0

    def changed(self) -> None:
        self.changes += 1

    def show(self, toast: Toast) -> None:
        self.shown.append(toast)

    def dismiss(self, key: str) -> None:
        self.dismissed.append(key)


def _server(settings: dict[str, bool] | None = None, *, allowed: bool = True) -> Rpc:
    """Answer the RPCs a notifier makes, like a server with one Session."""

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if method == "settings.values":
            return {"settings": {"notifications": settings or {}}}
        if method == "session.get":
            titled = params == {"agent_id": "coder", "session_id": "ses_1"}
            return {"session": {"title": "Fix login" if titled else "", "auto_title": None}}
        if method == "session.notification_status":
            return {"allowed": allowed}
        if method == "agent.get":
            return {"name": "Coder"} if params == {"id": "coder"} else None
        return None

    return rpc


def _notifier(
    sink: _Sink,
    *,
    settings: dict[str, bool] | None = None,
    owns_server: bool = True,
    update_active: bool = False,
) -> Notifier:
    return Notifier(
        sink,
        _server(settings),
        owns_server=owns_server,
        update_active=lambda: update_active,
        hold_seconds=0,
    )


async def _settle() -> None:
    current = asyncio.current_task()
    while pending := [task for task in asyncio.all_tasks() if task is not current]:
        await asyncio.gather(*pending, return_exceptions=True)


def _run_event(event_type: str = "run_completed", **payload: object) -> dict[str, Any]:
    fields = {"run_id": "run_1", "run_kind": "user", "agent_id": "coder", "session_id": "ses_1"}
    return {"type": event_type, "payload": {**fields, **payload}}


def _read(run_id: str = "run_1") -> dict[str, Any]:
    scope = {"agent_id": "coder", "session_id": "ses_1", "read_run_id": run_id}
    return {"type": "resource_changed", "payload": {"kind": "sessions", "scope": scope}}


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_approvals_notify_once_open_the_root_and_retire_with_the_snapshot(
    enabled: bool, depth: int
):
    async def scenario() -> None:
        sink = _Sink()
        notifier = _notifier(sink, settings={"approval_required": enabled})
        root = {"agent_id": "coder", "project_id": None, "session_id": "ses_1"}
        request: dict[str, Any] = {
            "id": "approval-one",
            **root,
            "ancestors": [],
        }
        if depth:
            request.update(agent_id="worker", project_id="team", session_id="child")
            request["ancestors"] = (
                [{"agent_id": "middle", "session_id": "middle"}] if depth == 2 else []
            ) + [root]
        pending = {"revision": 5, "requests": [request]}
        notifier.event_received({"type": "connection_ready", "permissions_approvals": pending})
        await _settle()
        # The tray badge counts the request whether or not its toast is enabled.
        assert notifier.open_approvals() == (("coder", "ses_1"),)
        assert len(sink.shown) == int(enabled)
        if enabled:
            [toast] = sink.shown
            assert toast.kind == "approval_required"
            assert toast.session == ("coder", "ses_1")
        # Replayed snapshots and reconnects do not repeat the same request.
        notifier.event_received({"type": "permissions_approvals", "payload": pending})
        notifier.event_received(
            {"type": "permissions_approvals", "payload": {**pending, "revision": 6}}
        )
        notifier.event_received(
            {
                "type": "connection_ready",
                "permissions_approvals": {**pending, "revision": 6},
                "replay_status": "resumed",
            }
        )
        await _settle()
        assert len(sink.shown) == int(enabled)
        notifier.event_received(
            {"type": "permissions_approvals", "payload": {"revision": 7, "requests": []}}
        )
        assert "approval:approval-one" in sink.dismissed
        assert notifier.open_approvals() == ()
        notifier.event_received({"type": "permissions_approvals", "payload": pending})
        await _settle()
        assert len(sink.shown) == int(enabled)

    asyncio.run(scenario())


def test_a_request_a_restart_dropped_notifies_once_until_its_run_is_read():
    async def scenario() -> None:
        sink = _Sink()
        notifier = _notifier(sink)
        request = {"id": "approval-one", "agent_id": "coder", "session_id": "ses_1"}
        notifier.event_received(
            {"type": "permissions_approvals", "payload": {"revision": 1, "requests": [request]}}
        )
        await _settle()
        # The server restarts while the tray runs: the request comes back as dropped.
        dropped = {"revision": 1, "requests": [], "unanswered": [{**request, "run_id": "r1"}]}
        notifier.event_received({"type": "connection_ready", "permissions_approvals": dropped})
        await _settle()
        assert sink.dismissed == ["approval:approval-one"]
        assert notifier.open_approvals() == ()
        toast = sink.shown[-1]
        assert (toast.key, toast.session) == ("unanswered:approval-one", ("coder", "ses_1"))
        assert "not answered" in toast.title
        assert "restarted" in toast.body
        notifier.event_received(
            {"type": "connection_ready", "permissions_approvals": {**dropped, "revision": 2}}
        )
        await _settle()
        assert len(sink.shown) == 2
        # Reading the Run removes it from the snapshot.
        notifier.event_received(
            {
                "type": "permissions_approvals",
                "payload": {"revision": 3, "requests": [], "unanswered": []},
            }
        )
        assert sink.dismissed[-1] == "unanswered:approval-one"

    asyncio.run(scenario())


def test_retired_approval_cannot_notify_after_a_slow_settings_read():
    async def scenario() -> None:
        sink = _Sink()
        started, release = asyncio.Event(), asyncio.Event()
        server = _server()

        async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
            if method == "settings.values":
                started.set()
                await release.wait()
            return await server(method, params)

        notifier = Notifier(sink, rpc, owns_server=True, update_active=lambda: False)
        notifier.event_received(
            {
                "type": "permissions_approvals",
                "payload": {
                    "revision": 1,
                    "requests": [
                        {"id": "approval-one", "agent_id": "coder", "session_id": "ses_1"}
                    ],
                },
            }
        )
        await started.wait()
        notifier.event_received(
            {"type": "permissions_approvals", "payload": {"revision": 2, "requests": []}}
        )
        release.set()
        await _settle()
        assert not sink.shown
        assert sink.dismissed == ["approval:approval-one"]

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [True, False])
def test_extension_notifications_replace_only_the_same_owner_key_and_open_the_page(enabled: bool):
    async def scenario() -> None:
        sink = _Sink()
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_finished = asyncio.Event()
        reads = 0

        async def rpc(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
            nonlocal reads
            reads += 1
            if reads == 1:
                first_started.set()
                await release_first.wait()
            elif reads == 2:
                second_finished.set()
            return {"settings": {"notifications": {"extension_notification": enabled}}}

        notifier = Notifier(sink, rpc, owns_server=True, update_active=lambda: False)
        payload = {
            "extension": "factory",
            "page_id": "board",
            "route": "/card/one",
            "title": "old",
            "body": "b" * 2000,
            "key": "one",
            "at": "fixture",
        }
        notifier.event_received({"type": "extension_notification", "payload": payload})
        await first_started.wait()
        notifier.event_received(
            {"type": "extension_notification", "payload": {**payload, "title": "latest"}}
        )
        await second_finished.wait()
        assert [toast.title for toast in sink.shown] == (["latest"] if enabled else [])
        release_first.set()
        await _settle()
        if not enabled:
            assert sink.shown == []
            return
        assert len(sink.shown) == 1
        assert sink.shown[0] == Toast(
            "extension:factory:one",
            "extension_notification",
            "latest",
            "b" * 255,
            extension_page=("factory", "board", "/card/one"),
        )
        notifier.event_received(
            {"type": "extension_notification", "payload": {**payload, "extension": "another"}}
        )
        await _settle()
        assert [toast.key for toast in sink.shown] == [
            "extension:factory:one",
            "extension:another:one",
        ]
        assert sink.dismissed == ["extension:factory:one", "extension:another:one"]
        notifier.event_received(
            {"type": "extension_notification", "payload": {**payload, "route": "//external"}}
        )
        await _settle()
        assert len(sink.shown) == 2
        for _ in range(2):
            notifier.event_received(
                {"type": "extension_notification", "payload": {**payload, "key": None}}
            )
        await _settle()
        assert len(sink.shown) == len({toast.key for toast in sink.shown}) == 4

    asyncio.run(scenario())


_SPAN = "2026-10-21T10:00:00.000000Z"
_NEXT_SPAN = "2026-10-21T11:00:00.000000Z"


def _activity_row(state: str = "working", **fields: object) -> dict[str, Any]:
    busy = state != "idle"
    return {
        "project_id": None,
        "agent_id": "coder",
        "session_id": "ses_1",
        "state": state,
        "work_started_at": _SPAN if busy else None,
        "waiting_for": {"subagents": int(state == "waiting"), "commands": 0, "results": 0},
        **fields,
    }


def _activity(state: str, **fields: object) -> dict[str, Any]:
    return {"type": "session_activity_changed", "payload": _activity_row(state, **fields)}


def _hello(*rows: dict[str, Any], replay_status: str = "fresh") -> dict[str, Any]:
    return {
        "type": "connection_ready",
        "replay_status": replay_status,
        "session_activity": list(rows),
    }


_WORKING = _hello(_activity_row())
_IDLE = _activity(
    "idle",
    finished_work={
        "started_at": _SPAN,
        "finished_at": "2026-10-21T10:12:05.000000Z",
        "duration_ms": 725_000,
    },
)


@pytest.mark.parametrize(
    ("event_type", "payload", "kind"),
    [
        pytest.param("run_completed", {"run_kind": "user"}, "run_completed", id="user-done"),
        pytest.param("run_failed", {"run_kind": "system"}, "run_failed", id="system-failed"),
        pytest.param("run_interrupted", {"run_kind": "user"}, "run_failed", id="interrupted"),
        pytest.param("run_cancelled", {"run_kind": "user"}, None, id="cancelled"),
        pytest.param(
            "run_completed",
            {"run_kind": "cron", "contributes_to_agent_activity": False},
            None,
            id="cron-done-quietly",
        ),
        pytest.param("run_completed", {"run_kind": "cron"}, "run_completed", id="cron-reported"),
        pytest.param("run_failed", {"run_kind": "cron"}, "automation_failed", id="cron-failed"),
        pytest.param("run_failed", {"run_kind": "subagent"}, None, id="subagent"),
        pytest.param(
            "run_failed",
            {"run_kind": "user", "contributes_to_agent_activity": False},
            None,
            id="internal-continuation",
        ),
    ],
)
def test_only_foreground_results_and_automation_failures_deserve_a_toast(
    event_type: str, payload: dict[str, Any], kind: str | None
):
    assert run_toast_kind(event_type, payload) == kind


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        pytest.param(
            _run_event(),
            Toast(
                "run:run_1",
                "run_completed",
                "Coder finished",
                "Fix login",
                False,
                ("coder", "ses_1"),
            ),
            id="agent-finished",
        ),
        pytest.param(
            _run_event("run_failed", project_id="site", error="Provider refused\ntrace"),
            Toast(
                "run:run_1",
                "run_failed",
                "coder failed",
                "New Session\nProvider refused",
                True,
                ("coder@site", "ses_1"),
            ),
            id="project-agent-failed",
        ),
        pytest.param(
            _run_event("run_failed", run_kind="cron"),
            Toast(
                "run:run_1",
                "automation_failed",
                "Cron Run failed · Coder",
                "Fix login",
                True,
                ("coder", "ses_1"),
            ),
            id="cron-failed",
        ),
        pytest.param(
            _run_event("run_failed", run_kind="system", schedule_id="job"),
            Toast(
                "run:run_1",
                "automation_failed",
                "Automation failed · Coder",
                "Fix login",
                True,
                ("coder", "ses_1"),
            ),
            id="scheduled-follow-up",
        ),
    ],
)
def test_run_toast_names_the_agent_and_session_and_opens_it(event: dict[str, Any], expected: Toast):
    sink = _Sink()

    async def scenario() -> None:
        notifier = _notifier(sink)
        notifier.event_received(event)
        await _settle()
        # A replayed event after a reconnect never repeats the toast.
        notifier.event_received(event)
        await _settle()

    asyncio.run(scenario())

    assert sink.shown == [expected]


@pytest.mark.parametrize(
    ("settings", "read_at", "shown", "dismissed"),
    [
        pytest.param({"run_completed": False}, None, 0, [], id="switched-off"),
        pytest.param({}, "during-hold", 0, [], id="session-already-open"),
        pytest.param({}, "after-toast", 1, ["run:run_1"], id="session-opened-later"),
    ],
)
def test_run_toast_respects_its_setting_and_the_read_acknowledgement(
    settings: dict[str, bool], read_at: str | None, shown: int, dismissed: list[str]
):
    sink = _Sink()

    async def scenario() -> None:
        notifier = _notifier(sink, settings=settings)
        notifier.status_changed(_CONNECTED)
        await _settle()
        notifier.event_received(_run_event())
        if read_at == "during-hold":
            notifier.event_received(_read())
        await _settle()
        if read_at == "after-toast":
            notifier.event_received(_read())

    asyncio.run(scenario())

    assert len(sink.shown) == shown
    assert sink.dismissed == dismissed


@pytest.mark.parametrize(
    ("steps", "shown"),
    [
        pytest.param([_WORKING, _run_event()], [], id="still-working"),
        pytest.param(
            [_hello(), _run_event(timing={"work_started_at": _SPAN}), _activity("waiting")],
            [],
            id="completion-before-first-activity",
        ),
        pytest.param(
            [_hello(), _run_event(timing={"work_started_at": _SPAN}), _activity("working"), _IDLE],
            [("run:run_1", "Fix login\nFinished after 12m 5s")],
            id="fast-run-duration",
        ),
        pytest.param(
            [_WORKING, _IDLE, _run_event(timing={"work_started_at": _SPAN})],
            [("run:run_1", "Fix login\nFinished after 12m 5s")],
            id="late-completion-after-idle",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(timing={"work_started_at": _SPAN}),
                _run_event(run_id="run_2", timing={"work_started_at": _NEXT_SPAN}),
                _IDLE,
                _activity("working", work_started_at=_NEXT_SPAN),
                _activity("idle", finished_work={"started_at": _NEXT_SPAN, "duration_ms": 8000}),
            ],
            [
                ("run:run_1", "Fix login\nFinished after 12m 5s"),
                ("run:run_2", "Fix login\nFinished after 8.0s"),
            ],
            id="next-completion-precedes-previous-spans-idle",
        ),
        pytest.param(
            [
                _hello(_activity_row(work_span_id="span_z")),
                _run_event(timing={"work_started_at": _SPAN, "work_span_id": "span_z"}),
                _run_event(
                    run_id="run_2", timing={"work_started_at": _SPAN, "work_span_id": "span_a"}
                ),
                _activity(
                    "idle",
                    finished_work={
                        "started_at": _SPAN,
                        "work_span_id": "span_z",
                        "duration_ms": 10000,
                    },
                ),
                _activity("working", work_span_id="span_a"),
                _activity(
                    "idle",
                    finished_work={
                        "started_at": _SPAN,
                        "work_span_id": "span_a",
                        "duration_ms": 3000,
                    },
                ),
            ],
            [
                ("run:run_1", "Fix login\nFinished after 10s"),
                ("run:run_2", "Fix login\nFinished after 3.0s"),
            ],
            id="separate-spans-with-identical-starts",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(run_id="run_2", terminal_sequence=8),
                _IDLE,
                _run_event(terminal_sequence=3, timing={"work_started_at": _SPAN}),
            ],
            [("run:run_2", "Fix login\nFinished after 12m 5s")],
            id="older-completion-arrives-after-span-toast",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event("run_failed", run_id="run_2", terminal_sequence=8, error="Failed"),
                _run_event(terminal_sequence=3, timing={"work_started_at": _SPAN}),
                _IDLE,
            ],
            [("run:run_2", "Fix login\nFailed")],
            id="out-of-order-completion-after-failure",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(terminal_sequence=10),
                _run_event("run_cancelled", run_id="run_2", terminal_sequence=20),
                _IDLE,
            ],
            [],
            id="newer-cancellation-supersedes-success",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(
                    "run_cancelled",
                    run_id="run_2",
                    terminal_sequence=20,
                    notification_allowed=False,
                ),
                _run_event(terminal_sequence=10),
                _IDLE,
            ],
            [],
            id="out-of-order-completion-after-quiet-cancellation",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(terminal_sequence=10),
                _run_event("run_cancelled", run_id="run_2", terminal_sequence=5),
                _IDLE,
            ],
            [("run:run_1", "Fix login\nFinished after 12m 5s")],
            id="older-cancellation-keeps-success",
        ),
        pytest.param(
            [_WORKING, _run_event(), _IDLE],
            [("run:run_1", "Fix login\nFinished after 12m 5s")],
            id="shown-once-idle",
        ),
        pytest.param(
            [_WORKING, _run_event(), _activity("idle", session_id="ses_2")],
            [],
            id="another-session-idle",
        ),
        # Wake-ups after Sub-Agent answers end the same span with one toast.
        pytest.param(
            [
                _WORKING,
                _run_event(),
                _activity("waiting"),
                _activity("working"),
                _run_event(run_id="run_2", run_kind="system"),
                _IDLE,
            ],
            [("run:run_2", "Fix login\nFinished after 12m 5s")],
            id="one-toast-per-span",
        ),
        pytest.param(
            [_WORKING, _run_event("run_failed", error="Provider refused")],
            [("run:run_1", "Fix login\nProvider refused")],
            id="failure-at-once",
        ),
        pytest.param(
            [
                _WORKING,
                _run_event(),
                _run_event("run_failed", run_id="run_2", error="Failed"),
                _IDLE,
            ],
            [("run:run_2", "Fix login\nFailed")],
            id="later-failure-supersedes-success",
        ),
        pytest.param([_WORKING, _run_event(), _read(), _IDLE], [], id="read-meanwhile"),
        # The idle report was lost with the connection: the hello settles it.
        pytest.param(
            [_WORKING, _run_event(), _hello()],
            [("run:run_1", "Fix login")],
            id="idle-in-a-gap",
        ),
        pytest.param(
            [_WORKING, _run_event(), _hello(_activity_row(work_started_at=_NEXT_SPAN))],
            [("run:run_1", "Fix login")],
            id="next-span-in-a-gap",
        ),
        # A resumed stream replays every change itself, the idle report included.
        pytest.param(
            [
                _WORKING,
                _run_event(),
                _hello(replay_status="resumed"),
                _run_event(run_id="run_2"),
                _IDLE,
            ],
            [("run:run_2", "Fix login\nFinished after 12m 5s")],
            id="resumed-replay",
        ),
    ],
)
def test_completed_run_toast_waits_for_the_end_of_the_sessions_work_span(
    steps: list[dict[str, Any]], shown: list[tuple[str, str]]
):
    sink = _Sink()

    async def scenario() -> None:
        notifier = _notifier(sink)
        for step in steps:
            notifier.event_received(step)
            await _settle()

    asyncio.run(scenario())

    assert [(toast.key, toast.body) for toast in sink.shown] == shown


@pytest.mark.parametrize(
    ("outcome", "sequence", "shown"),
    [
        ("run_cancelled", 20, []),
        ("run_cancelled", 5, ["run:run_1"]),
        ("run_failed", 20, ["run:run_2"]),
        ("run_completed", 20, ["run:run_2"]),
    ],
)
def test_late_run_outcome_during_the_display_delay_after_idle(
    outcome: str, sequence: int, shown: list[str]
):
    sink = _Sink()

    async def scenario() -> None:
        notifier = _notifier(sink)
        notifier.event_received(_WORKING)
        notifier.event_received(_run_event(terminal_sequence=10))
        notifier.event_received(_IDLE)
        notifier.event_received(
            _run_event(
                outcome,
                run_id="run_2",
                terminal_sequence=sequence,
                timing={"work_started_at": _SPAN},
                notification_allowed=outcome != "run_cancelled",
            )
        )
        await _settle()

    asyncio.run(scenario())
    assert [toast.key for toast in sink.shown] == shown


@pytest.mark.parametrize(
    ("settings", "message", "body"),
    [
        pytest.param({}, "Job failed twice.", "Job failed twice.", id="alerted"),
        pytest.param({}, "x" * 300, "x" * 254 + "…", id="cut-to-fit"),
        pytest.param({"automation_failed": False}, "Job failed twice.", None, id="switched-off"),
    ],
)
def test_a_cron_jobs_failure_alert_toasts_without_a_session(
    settings: dict[str, bool], message: str, body: str | None
):
    sink = _Sink()
    alert = {"job_id": "cron_1", "name": "Watch", "agent_id": "coder", "message": message}

    async def scenario() -> None:
        notifier = _notifier(sink, settings=settings)
        notifier.event_received({"type": "cron_failure_alert", "payload": alert})
        await _settle()

    asyncio.run(scenario())

    expected = Toast(
        "cron:cron_1", "automation_failed", "Cron job failed · Coder", body or "", True
    )
    assert sink.shown == ([expected] if body is not None else [])


@pytest.mark.parametrize(
    ("close_code", "setup", "toasted"),
    [
        pytest.param(1006, {}, True, id="server-vanished"),
        pytest.param(1012, {}, False, id="cooperative-stop"),
        pytest.param(1006, {"expected": True}, False, id="tray-stopped-it"),
        pytest.param(1006, {"update_active": True}, False, id="update-restart"),
        pytest.param(1006, {"owns_server": False}, False, id="remote-server"),
        pytest.param(1006, {"settings": {"server_stopped": False}}, False, id="switched-off"),
    ],
)
def test_server_stop_toast_only_for_an_unexpected_loss_and_leaves_on_reconnect(
    close_code: int, setup: dict[str, Any], toasted: bool
):
    sink = _Sink()

    async def scenario() -> None:
        notifier = _notifier(
            sink,
            settings=setup.get("settings"),
            owns_server=setup.get("owns_server", True),
            update_active=setup.get("update_active", False),
        )
        notifier.status_changed(_CONNECTED)
        await _settle()
        if setup.get("expected"):
            notifier.expect_server_stop()
        notifier.connection_lost(close_code)
        notifier.status_changed(_REFUSED)
        notifier.status_changed(_CONNECTED)
        await _settle()

    asyncio.run(scenario())

    assert [(toast.key, toast.title, toast.failure) for toast in sink.shown] == (
        [("server", "vBot server stopped", True)] if toasted else []
    )
    assert sink.dismissed == (["server"] if toasted else [])


@pytest.mark.parametrize(
    ("operation", "title", "body", "failure"),
    [
        pytest.param(
            Operation(
                "upd_1",
                "completed",
                previous_version="rel_a",
                candidate_version="rel_b",
                previous_label="0.4.2",
                target_label="0.5.0",
            ),
            "vBot updated",
            "Done.\nVersion: 0.4.2 -> 0.5.0",
            False,
            id="updated",
        ),
        pytest.param(
            Operation("upd_1", "completed", previous_version="rel_a", candidate_version="rel_a"),
            "vBot is up to date",
            "Done.",
            False,
            id="already-current",
        ),
        pytest.param(
            Operation("upd_1", "prepared", target_label="0.5.0"),
            "vBot update prepared",
            "Done.\nVersion: 0.5.0",
            False,
            id="prepared",
        ),
        pytest.param(
            Operation("upd_1", "rolled_back", "Health check failed", target_label="0.5.0"),
            "vBot update failed",
            "Done.\nHealth check failed",
            True,
            id="rolled-back",
        ),
    ],
)
def test_update_result_toast_describes_the_outcome(
    operation: Operation, title: str, body: str, failure: bool
):
    sink = _Sink()

    _notifier(sink).update_finished(operation, "Done.")

    assert sink.shown == [Toast("update:upd_1", "update_result", title, body, failure)]


@pytest.mark.parametrize(
    ("settings", "requested", "shown"),
    [
        pytest.param({}, False, True, id="announced"),
        pytest.param({"update_available": False}, False, False, id="switched-off"),
        pytest.param({"update_available": False}, True, True, id="asked-for"),
    ],
)
def test_update_ready_toast_respects_its_setting_unless_the_user_asked(
    settings: dict[str, bool], requested: bool, shown: bool
):
    sink = _Sink()
    notifier = _notifier(sink, settings=settings)

    async def connect() -> None:
        notifier.status_changed(_CONNECTED)
        await _settle()

    asyncio.run(connect())
    notifier.update_ready("0.5.0", requested=requested)

    expected = Toast(
        "update-available",
        "update_available",
        "vBot is ready to update",
        "Select Update to vBot 0.5.0 in the tray menu to install it.",
    )
    assert sink.shown == ([expected] if shown else [])


@pytest.mark.parametrize("allowed_at_emit,allowed_at_display", [(False, True), (True, False)])
def test_notification_policy_is_checked_at_completion_and_again_before_showing_a_toast(
    allowed_at_emit: bool, allowed_at_display: bool
):
    sink = _Sink()
    notifier = Notifier(
        sink,
        _server(allowed=allowed_at_display),
        owns_server=True,
        update_active=lambda: False,
        hold_seconds=0,
    )

    async def exercise():
        notifier.event_received(_run_event(notification_allowed=allowed_at_emit))
        await _settle()

    asyncio.run(exercise())
    assert sink.shown == []


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.asyncio
async def test_activation_notifies_once_after_reading_notification_preferences(enabled):
    sink = _Sink()
    server = _server({"update_result": enabled})
    ready = False

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        return await server(method, params) if ready else None

    notifier = Notifier(
        sink,
        rpc,
        owns_server=True,
        update_active=lambda: False,
        updated_version="1.2.3",
    )
    notifier.status_changed(_REFUSED)
    notifier.status_changed(_CONNECTED)
    await _settle()
    assert sink.shown == []
    ready = True
    for _ in range(2):
        notifier.status_changed(_CONNECTED)
        await _settle()
    assert [toast.changelog_version for toast in sink.shown] == (["1.2.3"] if enabled else [])
