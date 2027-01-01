"""Run identity, single-row Tool completion, and durable lifecycle boundaries."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sqlite3

import pytest

from core.chat import ChatMessage, MessageSender
from core.chat.errors import ChatSessionError
from core.chat.messages import ToolCall
from core.runs import ChatRunManager, Run, RunAdmission, RunInterruptedError, RunKind
from core.sessions import (
    SESSION_RUN_KINDS_META_KEY,
    SessionAddress,
    SessionListFilters,
    SessionRunRecord,
)
from core.sessions._types import SessionRunCompletion
from core.sessions.errors import SessionNotFoundError
from tests.core.sessions.history_fixtures import complete_run, settle_run


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,expected", [("all", 2), ("errors", 1), ("muted", 0)])
async def test_notification_policy_filters_attention_without_marking_results_read(
    manager, policy, expected
):
    session = manager.create("coder")
    manager.notifications.set_policy(session.address, policy)
    for index, status in enumerate(("failed", "completed")):
        run = Run(
            run_id=f"result_{index}",
            agent_id="coder",
            session_id=session.id,
            run_kind=RunKind.SYSTEM,
        )
        await manager.start_run(run)
        timing = {**_summary(run.id).timing, "completed_at": f"2026-09-19T10:00:0{index + 1}Z"}
        result = await manager.finish_run(run, status, {"timing": timing}, completion_reason=None)
        assert result["notification_allowed"] == (
            policy == "all" or policy == "errors" and status == "failed"
        )
    row = manager.summary(session.address)
    assert row["notification_count"] == expected
    assert row["local_unread_count"] == 2
    assert row["unread_run_status"] == "completed"
    # A later success must not hide an unread error or replace its tooltip.
    marker = {
        "all": {"status": "completed", "completed_at": "2026-09-19T10:00:02.000000Z"},
        "errors": {"status": "failed", "completed_at": "2026-09-19T10:00:01.000000Z"},
        "muted": None,
    }[policy]
    assert row["unread_marker"] == result["notification_activity"]["unread_marker"] == marker
    read = manager.notifications.mark_read(session.address, ["result_0"])
    assert (read["unread_marker"] is not None) == (policy == "all")
    assert read["local_unread_count"] == 1
    # Changing the rule also filters already unread results; it never reads them.
    manager.notifications.set_policy(session.address, "all")
    row = manager.summary(session.address)
    assert row["notification_count"] == 1
    assert row["unread_marker"]["status"] == "completed"
    assert row["unread_run_id"] == "result_1"
    assert row["has_unread_completion"] is True
    read = manager.notifications.mark_read(session.address, ["result_1"])
    assert read["local_unread_count"] == 0
    assert read["unread_marker"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("has_ids", [True, False])
async def test_chat_counts_unread_work_spans_and_acknowledges_individual_runs(manager, has_ids):
    session = manager.create("coder")
    for index in range(5):
        run = Run(
            run_id=f"run_{index}",
            agent_id="coder",
            session_id=session.id,
            run_kind=RunKind.USER if index == 0 else RunKind.SYSTEM,
        )
        await manager.start_run(run)
        start = f"2026-09-19T10:0{index}:00Z"
        timing = {
            "started_at": start,
            "completed_at": f"2026-09-19T10:0{index}:01Z",
            "duration_ms": 1000,
            "work_started_at": "2026-09-19T10:00:00Z" if index < 4 else start,
        }
        if has_ids:
            timing["work_span_id"] = "span_a" if index < 4 else "span_b"
            timing["work_started_at"] = "2026-09-19T10:00:00Z"
        result = await manager.finish_run(
            run, "completed", {"timing": timing}, completion_reason=None
        )
        activity = result["notification_activity"]
        assert activity["local_unread_count"] == index + 1
        assert activity["notification_count"] == (1 if index < 4 else 2)

    row = manager.list_completion_activity([(None, "coder")])[(None, "coder")][0]
    assert row["notification_count"] == 2
    assert row["notification_run_id"] == "run_4"
    partial = manager.notifications.mark_read(session.address, through="run_2")
    assert partial["notification_count"] == 2
    remaining = manager.notifications.mark_read(session.address, through="run_3")
    assert remaining["notification_count"] == remaining["local_unread_count"] == 1


@pytest.mark.asyncio
async def test_ephemeral_results_stay_out_of_chat_attention(manager):
    session = manager.create("scout")
    # Earlier versions persisted eligible, unread results with the default policy.
    settle_run(manager, session.address, "earlier")
    manager.set_metadata(session.address, {"ephemeral": True})
    assert manager.summary(session.address)["notification_count"] == 0
    assert manager.summary(session.address)["unread_marker"] is None
    assert manager.notifications.run_status(session.address, "earlier")["policy"] == "muted"

    run = Run(run_id="setup", agent_id="scout", session_id=session.id)
    await manager.start_run(run)
    result = await manager.finish_run(
        run, "completed", {"timing": _summary(run.id).timing}, completion_reason=None
    )

    assert result["notification_allowed"] is False
    assert result["notification_activity"]["notification_count"] == 0
    assert result["notification_activity"]["notification_run_id"] is None
    assert result["notification_activity"]["unread_marker"] is None
    assert manager.list_completion_activity([(None, "scout")]) == {(None, "scout"): []}
    assert manager.notifications.run_status(session.address, run.id)["policy"] == "muted"
    # The result is still available and unread when explicitly opened by address.
    summary = manager.summary(session.address)
    assert summary["notification_policy"] == "all"
    assert summary["local_unread_count"] == 1
    assert summary["unread_run_id"] == run.id
    assert summary["unread_marker"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason", "initiator", "unread"),
    [
        ("cancelled", None, "rpc", False),
        ("cancelled", "user", "webui_command", False),
        ("cancelled", "user", "user_stop_all", False),
        ("cancelled", "user", "goal_stop", False),
        ("cancelled", "shutdown", "shutdown", True),
        ("cancelled", "update", "rpc", True),
        ("interrupted", "process_restart", None, True),
        ("cancelled", "parent_agent", "parent_run:parent", True),
        ("cancelled", "extension_cancelled", "extension_stop_all", True),
        ("cancelled", "user", "extension:example", True),
        ("cancelled", None, None, True),
        ("failed", "user", "rpc", True),
    ],
)
async def test_settlement_only_notifies_about_unseen_outcomes(
    manager, status, reason, initiator, unread
):
    session = manager.create("coder")
    run = Run(run_id="result", agent_id="coder", session_id=session.id)
    await manager.start_run(run)
    if initiator is not None:
        run.request_cancel(reason=reason, initiator=initiator)
    result = await manager.finish_run(
        run, status, {"timing": _summary(run.id).timing}, completion_reason=reason
    )

    assert result["notification_allowed"] is unread
    assert result.get("completion_read", False) is not unread
    assert result["notification_activity"]["notification_count"] == int(unread)
    assert manager.notifications.run_status(session.address, run.id)["is_read"] == int(not unread)


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", [RunKind.USER, RunKind.CHANNEL])
async def test_input_admission_reads_earlier_results_and_publishes_each_read(manager, input_kind):
    session = manager.create("coder")
    seen = []
    manager.add_completion_read_callback(lambda address, run_id: seen.append((address, run_id)))
    # A Schedule result can share the user's Session. Admission reads it too.
    for run_id, kind, schedule_id in (
        ("scheduled", RunKind.CRON, "schedule_a"),
        ("older", RunKind.SYSTEM, None),
    ):
        run = Run(
            run_id=run_id,
            agent_id="coder",
            session_id=session.id,
            run_kind=kind,
            schedule_id=schedule_id,
        )
        await manager.start_run(run)
        await manager.finish_run(
            run, "completed", {"timing": _summary(run.id).timing}, completion_reason=None
        )
    running = Run(
        run_id="still-running", agent_id="coder", session_id=session.id, run_kind=RunKind.SYSTEM
    )
    await manager.start_run(running)
    assert manager.summary(session.address)["local_unread_count"] == 2

    user = Run(run_id="new-input", agent_id="coder", session_id=session.id, run_kind=input_kind)
    await manager.start_run(user)
    assert manager.summary(session.address)["local_unread_count"] == 0
    assert manager.notifications.schedule_activity()["schedule_a"]["unread_count"] == 0
    assert set(seen) == {(session.address, "scheduled"), (session.address, "older")}

    await manager.finish_run(
        running, "completed", {"timing": _summary(running.id).timing}, completion_reason=None
    )
    await manager.start_run(user)  # An admission retry must leave newer results unread.
    assert manager.summary(session.address)["notification_count"] == 1
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_schedule_history_and_read_state_follow_each_runs_source(manager):
    session = manager.create("coder")
    manager.notifications.set_policy(session.address, "muted")
    for index in range(7):
        run = Run(
            run_id=f"scheduled_{index}",
            agent_id="coder",
            session_id=session.id,
            run_kind=RunKind.SYSTEM if index == 6 else RunKind.CRON,
            schedule_id="schedule_a",
            notification_policy=lambda: "all",
        )
        await manager.start_run(run)
        result = await manager.finish_run(
            run, "completed", {"timing": _summary(run.id).timing}, completion_reason=None
        )
        assert result["schedule_id"] == "schedule_a"
        assert result["notification_allowed"] is True
        assert result["notification_activity"]["unread_marker"] is None
    assert manager.summary(session.address)["notification_count"] == 0
    assert (
        manager.list_summaries_page(
            [(None, "coder")], limit=10, filters=SessionListFilters(include_cron=False)
        ).sessions
        == ()
    )
    page = manager.notifications.schedule_runs("schedule_a")
    assert [run["run_id"] for run in page["runs"]] == [f"scheduled_{i}" for i in range(6, 1, -1)]
    assert all(run["unread"] for run in page["runs"])
    older = manager.notifications.schedule_runs("schedule_a", before=int(page["next_before"]))
    assert [run["run_id"] for run in older["runs"]] == ["scheduled_1", "scheduled_0"]
    assert older["next_before"] is None
    # Reading an older result updates both surfaces, and does not read a newer one.
    await manager.mark_terminal_run_read_async(session.address, "scheduled_1")
    assert manager.notifications.schedule_activity()["schedule_a"]["unread_count"] == 6
    busy = manager.notifications.schedule_activity([session.address])["schedule_a"]
    assert busy["unread_count"] == 6
    assert busy["visible_unread_count"] == 0
    assert busy["unread_sessions"] == [
        {"project_id": None, "agent_id": "coder", "session_id": session.id}
    ]
    through = manager.notifications.schedule_activity()["schedule_a"]["read_through"]
    second_session = manager.create("coder")
    other = Run(
        run_id="other",
        agent_id="coder",
        session_id=second_session.id,
        run_kind=RunKind.CRON,
        schedule_id="schedule_b",
    )
    await manager.start_run(other)
    later = Run(
        run_id="later",
        agent_id="coder",
        session_id=session.id,
        run_kind=RunKind.CRON,
        schedule_id="schedule_a",
    )
    await manager.start_run(later)
    first = manager.notifications.recent_schedule_runs(["schedule_a"], limit=3)
    assert [row["run_id"] for row in first["runs"]] == ["scheduled_6", "scheduled_5", "scheduled_4"]
    rest = manager.notifications.recent_schedule_runs(
        ["schedule_a"], before=first["next_before"], limit=3
    )
    assert [row["run_id"] for row in rest["runs"]] == ["scheduled_3", "scheduled_2", "scheduled_1"]
    assert manager.notifications.recent_schedule_runs(["another_schedule"]) == {
        "runs": [],
        "next_before": None,
    }
    await manager.finish_run(
        later, "completed", {"timing": _summary(later.id).timing}, completion_reason=None
    )
    timing = {**_summary(other.id).timing, "completed_at": "2026-09-19T10:01:00Z"}
    await manager.finish_run(other, "interrupted", {"timing": timing}, completion_reason=None)
    recent = manager.notifications.recent_schedule_runs(["schedule_a", "schedule_b"], limit=3)
    assert [(row["schedule_id"], row["run_id"]) for row in recent["runs"]] == [
        ("schedule_a", "later"),
        ("schedule_b", "other"),
        ("schedule_a", "scheduled_6"),
    ]
    failed = manager.notifications.recent_schedule_runs(
        ["schedule_a", "schedule_b"], failed_only=True
    )["runs"]
    assert [(row["run_id"], row["status"]) for row in failed] == [("other", "interrupted")]
    assert failed[0]["session_id"] == second_session.id
    assert failed[0]["duration_ms"] == 1000
    assert manager.notifications.mark_schedule_read("schedule_a", through) == 6
    assert manager.notifications.schedule_activity()["schedule_a"]["unread_count"] == 1


@pytest.mark.asyncio
async def test_schedule_read_boundary_tracks_completion_order_across_sessions(manager):
    def scheduled(run_id: str) -> Run:
        return Run(
            run_id=run_id,
            agent_id="coder",
            session_id=manager.create("coder").id,
            run_kind=RunKind.CRON,
            schedule_id="schedule_a",
        )

    slow, fast = scheduled("slow"), scheduled("fast")
    await manager.start_run(slow)
    await manager.start_run(fast)
    await manager.finish_run(
        fast, "completed", {"timing": _summary(fast.id).timing}, completion_reason=None
    )
    notifications = manager.notifications
    displayed = notifications.schedule_activity()["schedule_a"]["read_through"]
    await manager.finish_run(
        slow, "failed", {"timing": _summary(slow.id).timing}, completion_reason=None
    )
    assert notifications.mark_schedule_read("schedule_a", displayed) == 1
    assert notifications.mark_schedule_read("schedule_a", displayed) == 0
    refreshed = notifications.schedule_activity()["schedule_a"]
    assert refreshed["unread_count"] == refreshed["unread_error_count"] == 1
    assert notifications.mark_schedule_read("schedule_a", refreshed["read_through"]) == 1

    # Deleting the highest Run key and then emptying the store must not let
    # an acknowledgement from either old view consume a new result.
    for run in (fast, slow):
        manager.delete(SessionAddress(None, "coder", run.session_id))
    replacement = scheduled("replacement")
    await manager.start_run(replacement)
    await manager.finish_run(
        replacement, "failed", {"timing": _summary(replacement.id).timing}, completion_reason=None
    )
    for marker in (displayed, refreshed["read_through"]):
        assert notifications.mark_schedule_read("schedule_a", marker) == 0
    current = notifications.schedule_activity()["schedule_a"]
    assert current["read_through"] > displayed
    assert current["unread_error_count"] == 1


@pytest.mark.asyncio
async def test_schedule_overview_counts_runs_by_start_window(manager):
    from datetime import UTC, datetime, timedelta

    session = manager.create("coder")
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    # (run id, hours before now, final status or None while running, schedule)
    plan = [
        ("week_old", 200, "completed", "schedule_a"),
        ("days_old", 72, "failed", "schedule_a"),
        ("still_running", 30, None, "schedule_a"),
        ("recent_failure", 2, "interrupted", "schedule_b"),
        ("hours_old", 5, "completed", "schedule_a"),
        ("future", -1, "failed", "schedule_b"),
        ("foreign", 1, "completed", "other_schedule"),
    ]
    for run_id, hours, status, schedule in plan:
        run = Run(
            run_id=run_id,
            agent_id="coder",
            session_id=manager.create("coder").id if status is None else session.id,
            run_kind=RunKind.CRON,
            schedule_id=schedule,
        )
        run.created_at = (now - timedelta(hours=hours)).isoformat()
        await manager.start_run(run)
        if status is not None:
            timing = {**_summary(run_id).timing, "duration_ms": 1000 * abs(hours)}
            await manager.finish_run(run, status, {"timing": timing}, completion_reason=None)

    ids = ["schedule_a", "schedule_b"]

    def report(limit, at=now):
        return manager.notifications.schedule_overview(
            ids,
            day_since=at - timedelta(days=1),
            week_since=at - timedelta(days=7),
            now=at,
            timeline_limit=limit,
        )

    overview = report(1)
    assert report(2)["next_before"] is None
    assert report(3, now + timedelta(hours=1))["summary"]["day"]["failed"] == 1
    before = overview["next_before"]
    assert before == overview["runs"][0]["run_key"]
    for failed_only, expected in [(False, "hours_old"), (True, "days_old")]:
        older = manager.notifications.recent_schedule_runs(
            ids, before=before, failed_only=failed_only, limit=1
        )
        assert older["runs"][0]["run_id"] == expected

    assert overview["summary"] == {
        "day": {
            "runs": 2,
            "completed": 1,
            "failed": 0,
            "interrupted": 1,
            "cancelled": 0,
            "avg_duration_ms": 3500,
        },
        "week": {
            "runs": 4,
            "completed": 1,
            "failed": 1,
            "interrupted": 1,
            "cancelled": 0,
            "avg_duration_ms": 26333,
        },
        "running": 1,
    }
    assert [(row["run_id"], row["schedule_id"]) for row in overview["runs"]] == [
        ("recent_failure", "schedule_b"),
        ("still_running", "schedule_a"),
    ]
    assert overview["runs"][-1]["completed_at"] is None


def _summary(run_id: str, change_stats: dict[str, object] | None = None) -> ChatMessage:
    return ChatMessage.run_summary(
        run_id=run_id,
        status="completed",
        iteration_count=1,
        change_stats=change_stats,
        timing={
            "started_at": "2026-09-19T10:00:00Z",
            "completed_at": "2026-09-19T10:00:01Z",
            "duration_ms": 1000,
        },
    )


@pytest.mark.asyncio
async def test_completion_commits_entities_before_publishing_terminal_event(manager):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)

    async def execute(run):
        writer = session.for_run(run.id)
        assistant = ChatMessage.assistant(
            model="test",
            content=None,
            tool_calls=[ToolCall(id="call", name="read", arguments={"path": "x"})],
        )
        writer.append_many([ChatMessage.user("read"), assistant])
        writer.assistant_message_id = assistant.id
        writer.append(
            ChatMessage.tool(
                tool_call_id="call", name="read", content='{"ok":true,"data":{"text":"result"}}'
            )
        )
        answer = ChatMessage.assistant(model="test", content="done")
        writer.append(answer)
        return answer

    run = await runs.start(session.address, execute)
    await run.wait()
    assert run.events[-1].payload["history_persisted"] is True
    with sqlite3.connect(manager._store.path) as connection:
        assert connection.execute(
            "SELECT DISTINCT r.run_id FROM entries AS e JOIN runs AS r ON r.run_key = e.run_key"
        ).fetchall() == [(run.id,)]
        assert connection.execute("SELECT status FROM runs").fetchall() == [("completed",)]
        # One Tool call row carries the result's outcome and points at its result entry.
        assert connection.execute(
            "SELECT c.status, t.content FROM tool_calls AS c "
            "JOIN entry_text AS t ON t.entry_key = c.result_entry_key"
        ).fetchall() == [("completed", '{"ok":true,"data":{"text":"result"}}')]
        assert connection.execute("SELECT role FROM entries ORDER BY seq").fetchall() == [
            ("user",),
            ("assistant",),
            ("tool",),
            ("assistant",),
            ("run_summary",),
        ]
        assert connection.execute(
            "SELECT e.role FROM runs AS r JOIN entries AS e ON e.entry_key = r.end_entry_key"
        ).fetchall() == [("run_summary",)]
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('tool_messages','run_summaries','run_execution_starts')"
            ).fetchall()
            == []
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    snapshot = session.read_chat_history_snapshot(limit=50)
    assert snapshot.runs[0]["complete"] is True
    assert session.load_run_result(run_id=run.id).assistant.content == "done"
    await runs.aclose()


@pytest.mark.asyncio
async def test_run_admission_records_its_run_kind_in_the_same_transaction(manager, monkeypatch):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)
    writes = 0
    execute_write = manager._store._execute_write

    def counting_write(*args, **kwargs):
        nonlocal writes
        writes += 1
        return execute_write(*args, **kwargs)

    monkeypatch.setattr(manager._store, "_execute_write", counting_write)

    async def execute(run):
        assert writes == 1
        assert manager.get_metadata(session.address)[SESSION_RUN_KINDS_META_KEY] == ["cron"]
        return None

    run = await runs.start(session.address, execute, admission=RunAdmission(run_kind=RunKind.CRON))
    await run.wait()

    assert manager.get_metadata(session.address)[SESSION_RUN_KINDS_META_KEY] == ["cron"]


@pytest.mark.asyncio
async def test_retry_admission_claims_only_the_latest_unanswered_turn(manager):
    session = manager.create("coder")

    def attempt(name, previous=None):
        return Run(
            run_id=name,
            agent_id="coder",
            session_id=session.id,
            run_kind=RunKind.SYSTEM if previous else RunKind.USER,
            retry_of=previous,
            expected_session_generation_id=session.generation_id,
        )

    async def fail(run, *messages):
        await manager.start_run(run)
        session.for_run(run.id).append_many(list(messages))
        await manager.finish_run(
            run, "failed", {"timing": _summary(run.id).timing}, completion_reason=None
        )

    await fail(
        attempt("first"),
        ChatMessage.user("Start"),
        ChatMessage.assistant(content="Checking", model="fixture", phase="commentary"),
    )
    assert manager.retry_candidate(session.address, session.generation_id).run_id == "first"
    await fail(attempt("second", "first"), ChatMessage.note("Continue"))
    # A click which already passed preflight cannot start after the winner
    # has finished, even when that new Run also failed.
    with pytest.raises(ChatSessionError, match="can no longer be retried"):
        await manager.start_run(attempt("stale", "first"))
    assert manager.retry_candidate(session.address, session.generation_id).run_id == "second"
    await fail(
        attempt("third", "second"),
        ChatMessage.note("Continue"),
        ChatMessage.assistant(content="Done", model="fixture"),
    )
    assert manager.retry_candidate(session.address, session.generation_id) is None
    await fail(
        attempt("peer-steer"),
        ChatMessage.user("Start"),
        ChatMessage.user("Follow up", sender=MessageSender("peer", "Other", kind="session")),
    )
    assert manager.retry_candidate(session.address, session.generation_id) is None

    session = manager.create("coder", run_kind=RunKind.CRON)
    resumed = Run(run_id="legacy", agent_id="coder", session_id=session.id, run_kind=RunKind.SYSTEM)
    await fail(resumed, ChatMessage.note("Resuming"))
    assert manager.retry_candidate(session.address, session.generation_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("session_state", ["live", "archived", "recreated", "create_missing"])
async def test_run_admission_requires_the_expected_live_generation(manager, session_state):
    session = manager.create("coder")
    generation_id = manager.get(session.address).generation_id
    if session_state != "live":
        await manager.archive(session.address)
    if session_state == "recreated":
        replacement = manager.create("coder", session_id=session.id)
        replacement.append(ChatMessage.user("Replacement history"))
    runs = ChatRunManager(persistence=manager)
    executed = False

    async def execute(run):
        nonlocal executed
        executed = True

    run = await runs.start(
        session.address,
        execute,
        admission=RunAdmission(
            expected_session_generation_id=(
                None if session_state == "create_missing" else generation_id
            )
        ),
    )
    if session_state in {"live", "create_missing"}:
        await run.wait_admitted()
        await run.wait()
        assert executed
        assert manager.get(session.address).find_run_summary(run_id=run.id).status == "completed"
    else:
        with pytest.raises(ChatSessionError):
            await run.wait_admitted()
        with pytest.raises(ChatSessionError):
            await run.wait()
        assert not executed
        assert run.events[-1].payload["history_persisted"] is False
        if session_state == "recreated":
            assert [message.content for message in replacement.load()] == ["Replacement history"]
        else:
            assert not manager.exists(session.address)
    await runs.aclose()


@pytest.mark.asyncio
async def test_restart_reports_and_keeps_the_approval_a_run_waited_for(manager):
    wait = {
        "tool_call_id": "call",
        "tool_name": "bash",
        "requirements": [{"kind": "command", "access": "command", "shown": "git push"}],
        "ancestors": [],
    }
    runs = {}
    for run_id in ("waiting", "answered", "finished"):
        session = manager.create("coder")
        session.start_run(run_id)
        runs[run_id] = (session, Run(run_id=run_id, agent_id="coder", session_id=session.id))
        await manager.record_approval_wait(runs[run_id][1], f"approval_{run_id}", wait)
    # An answered request ends its wait; a late end of an older request does not.
    await manager.record_approval_wait(runs["waiting"][1], "approval_older", None)
    await manager.record_approval_wait(runs["answered"][1], "approval_answered", None)
    session, run = runs["finished"]
    complete_run(session.for_run(run.id), _summary(run.id))

    [unanswered] = manager.recover_interrupted_runs()

    session = runs["waiting"][0]
    assert unanswered == {
        **wait,
        "request_id": "approval_waiting",
        "id": "approval_waiting",
        "run_id": "waiting",
        "project_id": None,
        "agent_id": "coder",
        "session_id": session.id,
    }
    summary = session.find_run_summary(run_id="waiting")
    assert summary.completion_reason == "process_restart"
    assert summary.unanswered_approval == {
        "tool_name": "bash",
        "requirements": wait["requirements"],
    }
    assert runs["answered"][0].find_run_summary(run_id="answered").unanswered_approval is None
    assert runs["finished"][0].find_run_summary(run_id="finished").unanswered_approval is None


@pytest.mark.asyncio
@pytest.mark.parametrize("all_answered", [False, True])
async def test_shutdown_checks_all_live_approvals_before_cancelling_waiters(manager, all_answered):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)
    both_pending = asyncio.Event()

    def observed(snapshot):
        if len(snapshot["requests"]) == 2:
            both_pending.set()

    runs.add_approvals_changed_callback(observed)

    async def execute(run):
        await session.for_run(run.id).append_async(ChatMessage.user("continue"))
        async with asyncio.TaskGroup() as group:
            for key in ("first", "second"):
                request = {"tool_name": "bash", "tool_call_id": key}
                group.create_task(runs.request_approval(run, request, [key], [key]))
            await asyncio.Event().wait()

    try:
        run = await runs.start(session.address, execute)
        await both_pending.wait()
        first, second = runs.approvals_snapshot()["requests"]
        # The most recent request is the only one in the crash recovery record.
        assert runs.resolve_approval(second["id"], "allow")
        if all_answered:
            assert runs.resolve_approval(first["id"], "allow")
    finally:
        await runs.aclose()

    assert run.cancel_reason == "shutdown"
    assert runs.approvals_snapshot()["requests"] == []
    snapshot = manager.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
    assert [c.run_id for c in snapshot.candidates] == ([run.id] if all_answered else [])


@pytest.mark.asyncio
async def test_run_summary_lists_the_accesses_a_run_refused_without_asking(manager, monkeypatch):
    from core.sessions import _store_runs

    monkeypatch.setattr(_store_runs, "REFUSED_APPROVALS_LIMIT", 2)
    session = manager.create("coder")
    session.start_run("silent")
    run = Run(run_id="silent", agent_id="coder", session_id=session.id)
    push = {"tool_name": "bash", "requirements": [{"kind": "command", "shown": "git push"}]}
    fetch = {"tool_name": "web_fetch", "requirements": [{"kind": "url", "shown": "example.org"}]}
    write = {"tool_name": "write", "requirements": [{"kind": "path", "shown": "/etc/hosts"}]}
    for refused in (push, push, fetch, write):
        await manager.record_refused_approval(run, refused)
    complete_run(session.for_run(run.id), _summary(run.id))

    summary = manager.get(session.address).find_run_summary(run_id="silent")
    # Each access once; beyond the limit only the count remains.
    assert summary.refused_approvals == {"accesses": [push, fetch], "omitted": 1}
    assert ChatMessage.from_dict(summary.to_dict()).refused_approvals == summary.refused_approvals


@pytest.mark.asyncio
async def test_restart_settles_run_streamed_output_and_unfinished_calls_once(
    manager, caplog: pytest.LogCaptureFixture
):
    session = manager.create("coder").start_run("abandoned")
    session.append(
        ChatMessage.assistant(
            model="test", content=None, tool_calls=[ToolCall(id="call", name="write", arguments={})]
        )
    )
    # The next Model step streamed output that no Assistant entry holds yet.
    await session.append_stream_draft_async(
        model="first", reasoning_delta="Plan ", content_delta="Half"
    )
    # A Tool Call started while the step still streamed.
    await session.append_stream_draft_async(
        model="second",
        reasoning_delta="more.",
        content_delta=" an answer",
        tool_calls=[{"id": "started", "name": "read", "arguments": {"path": "a.txt"}}],
    )
    with caplog.at_level(logging.WARNING, logger="vbot.sessions"):
        manager.recover_interrupted_runs()
        first = session.load()
        manager.recover_interrupted_runs()
    assert session.load() == first
    # The settled Run gets its one terminal line, as the Run manager writes for others.
    [line] = [record for record in caplog.records if record.name == "vbot.sessions"]
    assert line.levelno == logging.WARNING
    fields = dict(re.findall(r"(\w+)=([^\s)]+)", line.getMessage()))
    assert {
        "run": "abandoned",
        "agent": "coder",
        "session": session.id,
        "kind": "user",
        "cause": "process_restart",
    }.items() <= fields.items()
    partial = first[-2]
    assert (partial.role, partial.model, partial.content, partial.reasoning) == (
        "assistant",
        "second",
        "Half an answer",
        "Plan more.",
    )
    assert partial.tool_calls == [ToolCall(id="started", name="read", arguments={"path": "a.txt"})]
    assert (partial.interrupted, partial.interruption_cause) == (True, "process_restart")
    summary = session.find_run_summary(run_id="abandoned")
    assert (summary.status, summary.completion_reason) == ("interrupted", "process_restart")
    assert manager.summary(session.address)["unread_run_id"] == "abandoned"
    assert first[-1] == summary
    with sqlite3.connect(manager._store.path) as connection:
        assert connection.execute("SELECT status, result_entry_key FROM tool_calls").fetchall() == [
            ("interrupted", None),
            ("interrupted", None),
        ]
        assert connection.execute("SELECT count(*) FROM run_stream_drafts").fetchone() == (0,)


@pytest.mark.asyncio
async def test_a_stream_draft_lasts_until_the_runs_next_assistant_entry(manager):
    session = manager.create("coder")
    writer = session.start_run("run")

    async def draft(content: str) -> None:
        await writer.append_stream_draft_async(
            model="test", reasoning_delta="", content_delta=content
        )

    def stored() -> list[tuple[str, ...]]:
        with sqlite3.connect(manager._store.path) as connection:
            return connection.execute(
                "SELECT content_delta FROM run_stream_drafts ORDER BY chunk_key"
            ).fetchall()

    await draft("restarted")
    await writer.discard_stream_draft_async()
    assert stored() == []
    await draft("streamed")
    writer.append(ChatMessage.user("steering"))
    assert stored() == [("streamed",)]
    writer.append(ChatMessage.assistant(model="test", content="streamed"))
    assert stored() == []
    await draft("next step")
    await manager.finish_run(
        Run(run_id="run", agent_id="coder", session_id=session.id),
        "cancelled",
        {
            "timing": {
                "started_at": "2026-09-19T10:00:00Z",
                "completed_at": "2026-09-19T10:00:01Z",
                "duration_ms": 1000,
            }
        },
        completion_reason="user",
    )
    assert stored() == []
    with pytest.raises(ChatSessionError, match="running Run"):
        await draft("late")


@pytest.mark.asyncio
async def test_late_run_writes_cannot_reach_a_reused_address_and_run_id(manager):
    session = manager.create("coder")
    run = Run(
        run_id="run",
        agent_id="coder",
        session_id=session.id,
        expected_session_generation_id=session.generation_id,
    )
    await manager.start_run(run)
    writer = session.for_run(run.id)
    payload = {"timing": _summary(run.id).timing}
    await manager.finish_run(run, "completed", payload, completion_reason=None)
    await manager.archive(session.address)
    replacement = manager.create("coder", session_id=session.id).start_run(run.id)
    await replacement.append_stream_draft_async(
        model="test", reasoning_delta="", content_delta="current"
    )
    with pytest.raises(SessionNotFoundError):
        await writer.append_stream_draft_async(
            model="test", reasoning_delta="", content_delta="stale"
        )
    with pytest.raises(SessionNotFoundError):
        await writer.discard_stream_draft_async()
    with pytest.raises(SessionNotFoundError):
        await writer.record_change_stats_async(_changes(("/repo/stale.py", 1, 0)))
    await manager.record_approval_wait(run, "stale", {"tool_name": "bash", "requirements": []})
    await manager.record_refused_approval(run, {"tool_name": "bash", "requirements": []})
    with pytest.raises(SessionNotFoundError):
        await manager.finish_run(run, "completed", payload, completion_reason=None)
    assert manager.recover_interrupted_runs() == []
    answer, summary = replacement.load()
    assert answer.content == "current"
    assert summary.status == "interrupted"
    assert summary.change_stats is summary.refused_approvals is summary.unanswered_approval is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "status", "reason"),
    [
        ("answer", "completed", None),
        ("cancel", "cancelled", "user"),
        ("interrupt", "interrupted", "network"),
    ],
)
async def test_the_run_summary_names_why_a_run_stopped_early(manager, outcome, status, reason):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)
    stopped = asyncio.Event()

    async def execute(run):
        session.for_run(run.id).append(ChatMessage.user("question"))
        if outcome == "interrupt":
            raise RunInterruptedError("network")
        if outcome == "cancel":
            stopped.set()
            await asyncio.Event().wait()
        return "answer"

    run = await runs.start(session.address, execute)
    if outcome == "cancel":
        await stopped.wait()
        await runs.cancel(run.id, reason="user")
    with contextlib.suppress(Exception, asyncio.CancelledError):
        await run.wait()
    summary = session.find_run_summary(run_id=run.id)
    assert (summary.status, summary.completion_reason) == (status, reason)
    await runs.aclose()


@pytest.mark.asyncio
async def test_failed_terminal_transaction_never_claims_persistence(manager, monkeypatch):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)

    async def fail_finish(*args, **kwargs):
        raise OSError("storage unavailable")

    monkeypatch.setattr(manager, "finish_run", fail_finish)

    async def execute(run):
        session.for_run(run.id).append(ChatMessage.assistant(model="test", content="done"))

    run = await runs.start(session.address, execute)
    with pytest.raises(OSError):
        await run.wait()
    assert run.events[-1].payload["history_persisted"] is False
    assert session.find_run_summary(run_id=run.id) is None
    await runs.aclose()


@pytest.mark.parametrize("tool_text", [None, " \t\n\u00a0\u2003"])
def test_run_result_keeps_last_text_and_latest_model_when_interrupted_in_a_tool(manager, tool_text):
    session = manager.create("coder").start_run("review")
    session.append(ChatMessage.assistant(model="test/primary", content="  Reviewing\n"))
    session.append(
        ChatMessage.assistant(
            model="test/fallback",
            thinking_effort="high",
            content=tool_text,
            tool_calls=[ToolCall(id="call", name="read", arguments={})],
        )
    )
    manager.recover_interrupted_runs()

    result = session.load_run_result()
    assert result.assistant.content == "  Reviewing\n"
    assert (result.latest_model, result.latest_thinking_effort) == ("test/fallback", "high")


def test_reused_provider_call_id_requires_exact_assistant_identity(manager):
    session = manager.create("coder").start_run("run")
    for text in ("first", "second"):
        assistant = ChatMessage.assistant(
            model="test",
            content=None,
            tool_calls=[ToolCall(id="reused", name="read", arguments={})],
        )
        session.append(assistant)
        session.assistant_message_id = assistant.id
        session.append(ChatMessage.tool(tool_call_id="reused", name="read", content=text))
    with sqlite3.connect(manager._store.path) as connection:
        assert connection.execute(
            "SELECT t.content FROM tool_calls AS c "
            "JOIN entry_text AS t ON t.entry_key = c.result_entry_key ORDER BY c.call_key"
        ).fetchall() == [("first",), ("second",)]


@pytest.mark.asyncio
async def test_fork_ends_before_a_running_run_and_never_executes_it(manager):
    source = manager.create("coder")
    settled = source.start_run("settled")
    settled.append(ChatMessage.user("question"))
    complete_run(settled, _summary("settled"))
    in_flight = source.start_run("in-flight")
    in_flight.append(ChatMessage.assistant(model="test", content="partial"))

    fork = await manager.fork(source.address)
    inherited = [(message.role, message.content) for message in fork.load_active()]
    assert inherited[0] == ("user", "question")
    assert [role for role, _ in inherited] == ["user", "run_summary"]
    assert fork.load() == []

    manager.recover_interrupted_runs()
    assert source.find_run_summary(run_id="in-flight").status == "interrupted"
    assert fork.find_run_summary(run_id="in-flight") is None

    # Deleting the source gives the fork its own copy; a copied Run never runs again.
    manager.delete(source.address)
    assert [(message.role, message.content) for message in fork.load_active()] == inherited
    with sqlite3.connect(manager._store.path) as connection:
        assert connection.execute(
            "SELECT run_id, status, inherited, contributes_to_activity FROM runs"
        ).fetchall() == [("settled", "completed", 1, 0)]
    with pytest.raises(ChatSessionError, match="inherited Run"):
        fork.start_run("settled")


@pytest.mark.asyncio
async def test_settled_run_rejects_late_output_and_duplicate_completion(manager):
    session = manager.create("coder")
    runs = ChatRunManager(persistence=manager)
    observed = []

    async def execute(run):
        async def completed(status):
            observed.append((str(status), session.find_run_summary(run_id=run.id).status))

        run.add_completion_observer(completed)
        session.for_run(run.id).append(ChatMessage.assistant(model="test", content="done"))

    run = await runs.start(session.address, execute)
    await run.wait()
    assert observed == [("completed", "completed")]
    with pytest.raises(ChatSessionError, match="running Run"):
        session.for_run(run.id).append(ChatMessage.assistant(model="test", content="late"))
    with pytest.raises(ChatSessionError, match="running Run"):
        await manager.finish_run(run, "completed", run.events[-1].payload, completion_reason=None)
    await runs.aclose()


def test_snapshot_lists_page_runs_in_start_order(manager):
    session = manager.create("coder")
    for run_id in ("run-b", "run-a"):
        run = session.start_run(run_id)
        run.append(ChatMessage.user(run_id))
        run.append(ChatMessage.assistant(model="test", content="done"))
        complete_run(run, _summary(run_id))
    snapshot = session.read_chat_history_snapshot(limit=50)
    assert [(run["run_id"], run["complete"]) for run in snapshot.runs] == [
        ("run-b", True),
        ("run-a", True),
    ]


@pytest.mark.asyncio
async def test_run_records_read_the_sessions_own_runs_with_completion_facts(manager):
    source = manager.create("coder")
    source.start_run("done").append(ChatMessage.user("question"))
    source._store.execution.finish_run(
        source.address,
        SessionRunCompletion(
            run_id="done",
            status="completed",
            timing={
                "started_at": "2026-09-19T10:00:01Z",
                "completed_at": "2026-09-19T10:00:03Z",
                "duration_ms": 2000,
            },
            iteration_count=3,
            change_stats={"files": 2, "added": 10, "removed": 3, "paths": ["a.py", "b.py"]},
            completion_reason="answered",
        ),
    )
    source.start_run("open")
    done, running = source.run_records()
    assert done == SessionRunRecord(
        "done",
        "user",
        "completed",
        done.started_at,
        "2026-09-19T10:00:03.000000Z",
        2000,
        "2026-09-19T10:00:01.000000Z",
        "answered",
        3,
        2,
        10,
        3,
    )
    assert (running.run_id, running.status, running.completed_at, running.duration_ms) == (
        "open",
        "running",
        None,
        None,
    )

    # A fork's copies of its source's Runs are never its own, even once materialized.
    fork = await manager.fork(source.address)
    fork.start_run("own")
    generation = fork.load_since().cursor.generation_id
    manager.delete(source.address)
    assert [record.run_id for record in fork.run_records(generation)] == ["own"]
    with pytest.raises(SessionNotFoundError):
        fork.run_records("another-generation")


def _changes(*files: tuple[str, int, int]) -> dict[str, object]:
    return {
        "files": len(files),
        "added": sum(added for _path, added, _removed in files),
        "removed": sum(removed for _path, _added, removed in files),
        "paths": [path for path, _added, _removed in files],
        "file_stats": [
            {"path": path, "added": added, "removed": removed} for path, added, removed in files
        ],
    }


@pytest.mark.asyncio
async def test_change_statistics_persist_while_running_and_sum_per_session(manager):
    session = manager.create("coder")
    interrupted = session.start_run("interrupted")
    await interrupted.record_change_stats_async(
        _changes(("/repo/a.py", 2, 1), ("/repo/b.py", 1, 0))
    )
    # A restart keeps what the Run recorded while running.
    manager.recover_interrupted_runs()
    assert session.find_run_summary(run_id="interrupted").change_stats == _changes(
        ("/repo/a.py", 2, 1), ("/repo/b.py", 1, 0)
    )
    with pytest.raises(ChatSessionError):
        await interrupted.record_change_stats_async(_changes(("/repo/a.py", 1, 0)))

    finished = session.start_run("finished")
    await finished.record_change_stats_async(_changes(("/repo/stale.py", 9, 9)))
    # Final statistics replace those recorded while running; these have no per-file counts.
    legacy = {"files": 1, "added": 4, "removed": 0, "paths": ["/repo/legacy.py"]}
    complete_run(session, _summary("finished", legacy))
    assert session.find_run_summary(run_id="finished").change_stats == legacy
    running = session.start_run("running")
    await running.record_change_stats_async(_changes(("/repo/a.py", 3, 3)))

    totals = {"files": 3, "added": 10, "removed": 4}
    assert manager.change_stats(session.address) == {
        **totals,
        "file_stats": [
            {"path": "/repo/a.py", "added": 5, "removed": 4},
            {"path": "/repo/b.py", "added": 1, "removed": 0},
            {"path": "/repo/legacy.py", "added": None, "removed": None},
        ],
    }
    assert manager.summary(session.address)["change_stats"] == totals
    page = manager.list_summaries_page([(None, "coder")], limit=10)
    assert [summary.get("change_stats") for summary in page.sessions] == [totals]

    # A fork's inherited Runs stay its source's; only its own Runs count.
    fork = await manager.fork(session.address)
    assert manager.change_stats(fork.address) is None
    assert "change_stats" not in manager.summary(fork.address)

    # Merged Sessions' own Runs count as the Session's own, each file once;
    # a merged Session no longer live is skipped.
    helper = manager.create("helper")
    await helper.start_run("helper-run").record_change_stats_async(
        _changes(("/repo/a.py", 1, 1), ("/repo/c.py", 2, 0))
    )
    gone = SessionAddress(None, "helper", "gone")
    merged = [helper.address, gone, helper.address, session.address]
    assert manager.change_stats(session.address, merged=merged) == {
        "files": 4,
        "added": 13,
        "removed": 5,
        "file_stats": [
            {"path": "/repo/a.py", "added": 6, "removed": 5},
            {"path": "/repo/b.py", "added": 1, "removed": 0},
            {"path": "/repo/c.py", "added": 2, "removed": 0},
            {"path": "/repo/legacy.py", "added": None, "removed": None},
        ],
    }

    # A Run may have reported more changes than it named. Only named paths
    # are available for expansion, even when the total spans many files.
    await running.record_change_stats_async({"files": 6, "added": 3, "removed": 3, "paths": []})
    assert manager.change_stats(session.address, merged=merged, include_files=False) == {
        "files": 6,
        "added": 13,
        "removed": 5,
        "listed_files": 4,
    }


@pytest.mark.asyncio
async def test_schedule_results_replaced_by_history_edit_leave_attention_and_history(manager):
    session = manager.create("coder")
    run = Run(
        run_id="scheduled",
        agent_id="coder",
        session_id=session.id,
        run_kind=RunKind.CRON,
        schedule_id="schedule_a",
    )
    await manager.start_run(run)
    question = ChatMessage.user("old question")
    session.for_run(run.id).append_many(
        [question, ChatMessage.assistant(model="test", content="old answer")]
    )
    await manager.finish_run(
        run, "completed", {"timing": _summary(run.id).timing}, completion_reason=None
    )
    assert manager.summary(session.address)["local_unread_count"] == 1
    session.apply_edit(question.id, [ChatMessage.user("replacement")])
    assert manager.summary(session.address)["local_unread_count"] == 0
    assert manager.notifications.schedule_runs("schedule_a")["runs"] == []
    assert manager.notifications.schedule_activity() == {}


@pytest.mark.asyncio
async def test_adopting_known_legacy_schedule_run_preserves_read_state_and_other_results(manager):
    session = manager.create("coder")
    for run_id in ("older", "known_schedule", "newer"):
        run = Run(run_id=run_id, agent_id="coder", session_id=session.id, run_kind=RunKind.SYSTEM)
        await manager.start_run(run)
        await manager.finish_run(
            run, "completed", {"timing": _summary(run.id).timing}, completion_reason=None
        )
    source = [("schedule_a", "coder", None, "known_schedule", "all")]
    manager.notifications.adopt_schedule_runs(source)
    manager.notifications.adopt_schedule_runs(source)
    assert manager.summary(session.address)["notification_count"] == 2
    assert manager.notifications.schedule_activity()["schedule_a"]["unread_count"] == 1
    manager.notifications.mark_read(session.address, ["known_schedule"])
    manager.notifications.adopt_schedule_runs(source)
    assert manager.notifications.schedule_activity()["schedule_a"]["unread_count"] == 0
    assert [row["run_id"] for row in manager.notifications.schedule_runs("schedule_a")["runs"]] == [
        "known_schedule"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [False, True])
async def test_schedule_recovery_preserves_source_and_delivery_eligibility(manager, reported):
    session = manager.create("coder")
    run = Run(
        run_id="abandoned_schedule",
        agent_id="coder",
        session_id=session.id,
        run_kind=RunKind.CRON,
        schedule_id="schedule_a",
        contributes_to_agent_activity=False,
        completion_activity=lambda _status, _result: reported,
    )
    await manager.start_run(run)
    manager.recover_interrupted_runs()
    assert manager.summary(session.address)["notification_count"] == 0
    activity = manager.notifications.schedule_activity()["schedule_a"]
    assert activity["unread_count"] == int(reported)
    assert activity["unread_error_count"] == int(reported)
    manager.notifications.set_policy(session.address, "errors")
    marker = manager.summary(session.address)["unread_marker"]
    assert (marker["status"] if marker else None) == ("interrupted" if reported else None)
    assert manager.notifications.schedule_runs("schedule_a")["runs"][0]["status"] == "interrupted"
