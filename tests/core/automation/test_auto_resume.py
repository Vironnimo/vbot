"""Contract tests for automatic Session continuation after restart."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import DEFAULT, AsyncMock, Mock

import pytest

from core.automation import AutoResumeCoordinator, GoalService, TriggerService, _cron_timing
from core.automation._cron_jobs import CronJobValidationError
from core.automation.auto_resume import (
    AUTO_RESUME_SUBAGENTS_STOPPED_HEADER,
    restore_continuation_source,
)
from core.automation.cron import CronDelivery
from core.chat import ReplySurface
from core.chat.commands import CommandExecutionContext
from core.chat.messages import ChatMessage, ToolCall
from core.database import DatabaseUnavailableError
from core.projects import AgentOverrides
from core.runs import (
    ChatRunManager,
    Run,
    RunAdmission,
    RunContinuationSource,
    RunExecutionOwner,
    RunKind,
    RunNotFoundError,
)
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    ChatSessionManager,
    SessionAddress,
    SessionRunAdmission,
)
from core.sessions._types import SessionRunCompletion
from core.subagents.links import link_session
from core.utils.timestamps import format_canonical_timestamp
from tests.core.automation.cron_test_support import FakeChats, make_service, secret_store
from tests.session_store_support import prepare_session_store


def _ts(offset_seconds: float = 0.0) -> str:
    return format_canonical_timestamp(datetime.now(UTC) + timedelta(seconds=offset_seconds))


def _make_sessions(tmp_path: Path) -> ChatSessionManager:
    prepare_session_store(tmp_path)
    return ChatSessionManager(tmp_path, maintain_search=False)


def _create_session(sessions: ChatSessionManager, address: SessionAddress) -> str:
    if not sessions.exists(address):
        sessions.create(address.agent_id, address.session_id, project_id=address.project_id)
    gen_id = sessions.get(address).generation_id
    assert gen_id is not None
    return gen_id


def _admit_and_finish(
    sessions: ChatSessionManager,
    address: SessionAddress,
    *,
    run_id: str,
    run_kind: str = "user",
    status: str = "cancelled",
    completion_reason: str | None = "shutdown",
    started_at: str | None = None,
    completed_at: str | None = None,
    iteration_count: int = 0,
    work_id: str | None = None,
    schedule_id: str | None = None,
    schedule_scope: str | None = None,
    accessor_input_id: str | None = None,
    run_overrides: AgentOverrides | None = None,
    parent_source: RunContinuationSource | None = None,
    auto_resume_of: str | None = None,
    retry_of: str | None = None,
    approval_wait: dict[str, Any] | None = None,
    assistant_content: str | None = None,
    assistant_tool_calls: list[ToolCall] | None = None,
    assistant_interrupted: bool = False,
    execution_owner: RunExecutionOwner | None = None,
) -> str:
    start = started_at or _ts(-30)
    end = completed_at or _ts(-5)
    gen_id = _create_session(sessions, address)
    sessions._store.execution.admit_run(
        address,
        SessionRunAdmission(
            run_id=run_id,
            run_kind=run_kind,
            started_at=start,
            work_id=work_id,
            schedule_id=schedule_id,
            schedule_scope=schedule_scope,
            accessor_input_id=accessor_input_id,
            run_overrides=run_overrides,
            parent_source=parent_source,
            auto_resume_of=auto_resume_of,
            retry_of=retry_of,
            owner=execution_owner,
        ),
    )
    sessions._store.append_messages(
        address, [replace(ChatMessage.user("continue task"), run_id=run_id)], run_id=run_id
    )
    if assistant_content is not None or assistant_tool_calls is not None:
        sessions._store.append_messages(
            address,
            [
                replace(
                    ChatMessage.assistant(
                        model="fake/model",
                        content=assistant_content,
                        tool_calls=assistant_tool_calls,
                        interrupted=assistant_interrupted,
                    ),
                    run_id=run_id,
                )
            ],
            run_id=run_id,
        )
    if approval_wait is not None:
        sessions._store.execution.record_approval_wait(
            address, run_id, str(approval_wait.get("request_id", "req_1")), approval_wait
        )
    if status != "running":
        sessions._store.execution.finish_run(
            address,
            SessionRunCompletion(
                run_id=run_id,
                work_id=work_id,
                status=status,
                iteration_count=iteration_count,
                completion_reason=completion_reason,
                timing={"started_at": start, "completed_at": end, "duration_ms": 1000},
            ),
        )
    return gen_id


def test_claim_selects_shutdown_and_crash_once_and_respects_disabled(tmp_path: Path) -> None:
    sessions = _make_sessions(tmp_path)
    try:
        clean_addr = SessionAddress(None, "main", "ses_clean")
        crash_addr = SessionAddress(None, "main", "ses_crash")
        _admit_and_finish(
            sessions,
            clean_addr,
            run_id="run_clean",
            status="cancelled",
            completion_reason="shutdown",
        )
        _admit_and_finish(
            sessions, crash_addr, run_id="run_crash", status="running", started_at=_ts(-7200)
        )
        # A manual /compact uses user admission but has no User entry of
        # its own. Even a previous conversation must not supply that input.
        compact = SessionAddress(None, "main", "ses_compact")
        _admit_and_finish(
            sessions,
            compact,
            run_id="previous",
            status="completed",
            completion_reason=None,
            assistant_content="Done.",
        )
        sessions._store.execution.admit_run(
            compact, SessionRunAdmission(run_id="compact", run_kind="user", started_at=_ts(-5))
        )
        sessions.recover_interrupted_runs()

        # A second restart before selection still observes the recent User entry.
        sessions.close()
        sessions = ChatSessionManager(tmp_path, maintain_search=False)
        sessions.recover_interrupted_runs()
        snapshot = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert {c.run_id for c in snapshot.candidates} == {"run_clean", "run_crash"}

        # A later startup does not claim the same interrupted Runs a second time.
        second = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert second.candidates == ()
    finally:
        sessions.close()


def test_claim_disabled_marks_runs_checked_without_returning_candidates(tmp_path: Path) -> None:
    sessions = _make_sessions(tmp_path)
    try:
        addr = SessionAddress(None, "main", "ses_off")
        _admit_and_finish(
            sessions, addr, run_id="run_off", status="cancelled", completion_reason="shutdown"
        )
        first = sessions.claim_auto_resume_candidates(enabled=False, max_age_seconds=1800)
        assert first.candidates == ()
        # Turning Auto-Resume on during a later restart does not revive an older Run.
        second = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert second.candidates == ()
    finally:
        sessions.close()


def test_claim_enforces_age_crash_loop_approval_kind_and_answered_guards(tmp_path: Path) -> None:
    sessions = _make_sessions(tmp_path)
    try:
        # 1. Stale shutdown (> 30 min)
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_old_shutdown"),
            run_id="run_old_shutdown",
            started_at=_ts(-3600),
            completed_at=_ts(-2400),
        )
        # 2. Stale crash (> 30 min before recovery)
        old_crash = SessionAddress(None, "main", "ses_old_crash")
        _admit_and_finish(
            sessions, old_crash, run_id="run_old_crash", status="running", started_at=_ts(-3600)
        )
        sessions._store._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET last_activity_at = ? WHERE session_id = ?",
                (_ts(-2400), "ses_old_crash"),
            )
        )
        # 3. Crash loop: resumed Run with 0 completed steps
        _admit_and_finish(sessions, SessionAddress(None, "main", "ses_loop"), run_id="run_prev")
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_loop"),
            run_id="run_loop",
            auto_resume_of="run_prev",
            iteration_count=0,
        )
        # 4. Resumed Run WITH progress IS eligible again
        _admit_and_finish(
            sessions, SessionAddress(None, "main", "ses_progressed"), run_id="run_prev2"
        )
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_progressed"),
            run_id="run_progressed",
            auto_resume_of="run_prev2",
            iteration_count=2,
            assistant_content="step 1",
            assistant_tool_calls=[ToolCall(id="call_1", name="read", arguments={"path": "a.txt"})],
        )
        # 5. Approval wait on shutdown and crash
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_approval_shutdown"),
            run_id="run_approval_shutdown",
            approval_wait={"request_id": "req_1", "tool_name": "bash"},
        )
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_approval_crash"),
            run_id="run_approval_crash",
            status="running",
            approval_wait={"request_id": "req_2", "tool_name": "bash"},
        )
        # 6. Non-resumable Run kinds
        for kind in ("live", "reflection", "librarian"):
            _admit_and_finish(
                sessions,
                SessionAddress(None, "main", f"ses_{kind}"),
                run_id=f"run_{kind}",
                run_kind=kind,
            )
        # 7. Already finished answering (e.g. cancelled during post-answer compaction)
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_answered"),
            run_id="run_answered",
            assistant_content="All done.",
        )

        # A Session link alone records only the initial delegation. Older Runs
        # without their last caller's snapshot must retain the stopped handoff.
        child = SessionAddress(None, "main", "old_child")
        _create_session(sessions, child)
        link_session(
            sessions,
            child,
            subagent_id="sub_previous",
            parent=SessionAddress(None, "main", "ses_answered"),
            run_id="run_answered",
            tool_call_id="call_sub",
            tool_call_index=0,
        )
        _admit_and_finish(sessions, child, run_id="old_child", run_kind="subagent")
        sessions._store._execute_write(
            lambda conn: conn.execute(
                "DELETE FROM run_continuation_sources WHERE run_key = "
                "(SELECT run_key FROM runs WHERE run_id = 'old_child')"
            )
        )
        sessions.recover_interrupted_runs()
        # A clock rollback must not make a future stop eligible.
        now = datetime.now(UTC)
        _admit_and_finish(
            sessions,
            SessionAddress(None, "main", "ses_future_shutdown"),
            run_id="run_future_shutdown",
            completed_at=format_canonical_timestamp(now + timedelta(seconds=1)),
        )
        snapshot = sessions.claim_auto_resume_candidates(
            enabled=True, max_age_seconds=1800, now_iso=format_canonical_timestamp(now)
        )
        assert [c.run_id for c in snapshot.candidates] == ["run_progressed"]
        assert [c.address for c in snapshot.skipped_subagents] == [child]
        assert [item.run_id for item in sessions.pending_subagent_answers()] == ["old_child"]
    finally:
        sessions.close()


class _FakeChatLoop:
    def __init__(self, run_manager: ChatRunManager, *, result: Any = None) -> None:
        self._run_manager = run_manager
        self._result = result
        self.calls: list[dict[str, Any]] = []
        self.fail_before_input = False

    async def start_run(
        self,
        agent_id: str,
        content: str,
        *,
        session_id: str,
        project_id: str | None = None,
        **kw: Any,
    ) -> Run:
        if guard := kw.get("start_guard"):
            guard()
        self.calls.append(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "project_id": project_id,
                "content": content,
                **kw,
            }
        )
        address = SessionAddress(project_id, agent_id, session_id)

        source = kw.get("continuation_source")

        async def executor(_run: Run) -> Any:
            if self.fail_before_input:
                raise RuntimeError("input preparation failed")
            if hook := kw.get("input_persisted_hook"):
                hook()
            if isinstance(self._result, asyncio.Future):
                return await self._result
            if callable(self._result):
                return await self._result(_run)
            return self._result or ChatMessage.assistant(model="fake/model", content="Resumed done")

        return await self._run_manager.start(
            address,
            executor,
            admission=RunAdmission(
                run_kind=kw.get("run_kind", RunKind.SYSTEM),
                work_id=kw.get("work_id"),
                schedule_id=kw.get("schedule_id"),
                schedule_scope=kw.get("schedule_scope"),
                run_overrides=kw.get("run_overrides"),
                parent_source=source.parent_source if source else None,
                completion_activity=kw.get("completion_activity"),
                notification_policy=kw.get("notification_policy"),
                contributes_to_agent_activity=kw.get("contributes_to_agent_activity", True),
                expected_session_generation_id=kw.get("expected_session_generation_id"),
                auto_resume_of=kw.get("auto_resume_of"),
            ),
        )


@asynccontextmanager
async def _terminal_recovery(
    tmp_path: Path,
    *addresses: SessionAddress,
) -> AsyncIterator[tuple[ChatSessionManager, ChatRunManager, _FakeChatLoop, AutoResumeCoordinator]]:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions)
    chat = _FakeChatLoop(manager)
    triggers = TriggerService(chat, manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat,  # type: ignore[arg-type]
        trigger_service=triggers,
        startup_id="restart",
    )
    try:
        for address in addresses:
            _admit_and_finish(sessions, address, run_id=f"run_{address.session_id}")
            sessions.open_terminal_put(
                address,
                terminal_id=f"term_{address.session_id}",
                call_name="shell",
                program="pwsh",
                computer_id="server",
                started_at=_ts(-5),
            )
        yield sessions, manager, chat, coordinator
    finally:
        await coordinator.aclose()
        await triggers.aclose()
        await manager.aclose()
        sessions.close()


def _terminal_notes(sessions: ChatSessionManager, address: SessionAddress) -> list[str]:
    return [
        str(m.content)
        for m in sessions.get(address).load_active()
        if m.role == "note" and "term_" in str(m.content)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("notifications_closed", [False, True])
async def test_terminal_notice_follows_its_generation_when_resume_input_is_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notifications_closed: bool
) -> None:
    original = SessionAddress(None, "main", "original")
    moved = SessionAddress(None, "other", "moved")
    failing = SessionAddress(None, "main", "failing")
    async with _terminal_recovery(tmp_path, original, failing) as (
        sessions,
        manager,
        chat,
        coordinator,
    ):
        started: list[Run] = []
        manager.add_run_started_callback(started.append)
        chat.fail_before_input = True
        if notifications_closed:
            # Late cancellation cleanup can keep a Run running after notification closed.
            monkeypatch.setattr(Run, "add_completion_observer", lambda _run, _observer: False)
        coordinator.prepare(enabled=True)
        await sessions.move(original, moved)
        _create_session(sessions, original)
        coordinator.activate()
        await coordinator.wait_until_idle()
        assert [run.session_id for run in started] == [failing.session_id]
        await started[0].wait_settled()
        assert not sessions.get(original).load_active()
        for address, terminal in ((moved, "term_original"), (failing, "term_failing")):
            [note] = _terminal_notes(sessions, address)
            assert terminal in note


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", ["prepared", "activating", "admitting", "failed-close"])
async def test_shutdown_preserves_only_unassigned_terminal_notices(
    tmp_path: Path, stop_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = SessionAddress(None, "main", "stopped")
    async with _terminal_recovery(tmp_path, address) as (sessions, manager, chat, coordinator):
        started: asyncio.Future[Run] = asyncio.get_running_loop().create_future()
        manager.add_run_started_callback(started.set_result)
        coordinator.prepare(enabled=True)
        if stop_at == "failed-close":
            monkeypatch.setattr(
                sessions, "append_notes_once", Mock(side_effect=DatabaseUnavailableError("offline"))
            )
            await coordinator.aclose()
            assert not _terminal_notes(sessions, address)
        elif stop_at == "prepared":
            coordinator.stop()
        else:
            coordinator.activate()
            if stop_at == "admitting":
                # Cancel the coordinator's wait, leaving the Run to save its input.
                await started
            await coordinator.aclose()
        if stop_at == "admitting":
            await started.result().wait()
            assert "term_stopped" in chat.calls[0]["content"]
            assert not _terminal_notes(sessions, address)
            # Simulate Chat persisting the internal input with its acknowledgements.
            note = chat.calls[0]["context_note"]
            sessions.get(address).append(replace(note, content=chat.calls[0]["content"]))
        elif stop_at != "failed-close":
            assert not chat.calls
            [note] = _terminal_notes(sessions, address)
            assert "term_stopped" in note

    async with _terminal_recovery(tmp_path) as (sessions, _, _, coordinator):
        plan = coordinator.prepare(enabled=False)
        assert (address in plan.closed_terminals_by_session) is (stop_at == "failed-close")
        coordinator.stop()
        [written] = _terminal_notes(sessions, address)
        assert "term_stopped" in written
        assert not sessions.claim_auto_resume_candidates(
            enabled=False, max_age_seconds=1800
        ).closed_terminals


@pytest.mark.asyncio
async def test_terminal_notice_worker_failure_does_not_block_another_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (SessionAddress(None, "main", name) for name in ("first", "second"))
    async with _terminal_recovery(tmp_path, first, second) as (sessions, _, _, coordinator):
        coordinator.prepare(enabled=False)
        dispatch = sessions.run_async
        unavailable = True

        async def fail_once(*args: Any, **kwargs: Any) -> Any:
            nonlocal unavailable
            if unavailable:
                unavailable = False
                raise RuntimeError("worker unavailable")
            return await dispatch(*args, **kwargs)

        monkeypatch.setattr(sessions, "run_async", fail_once)
        coordinator.activate()
        await coordinator.wait_until_idle()
        assert not _terminal_notes(sessions, first)
        assert _terminal_notes(sessions, second)
        await coordinator.aclose()
        for address in (first, second):
            [note] = _terminal_notes(sessions, address)
            assert f"term_{address.session_id}" in note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("superseded", "reply_target"), [(False, "parent"), (True, "parent"), (False, "user")]
)
async def test_coordinator_resumes_subagent_and_parent_with_context_and_closed_terminals(
    tmp_path: Path,
    superseded: bool,
    reply_target: str,
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    chat_loop = _FakeChatLoop(run_manager)
    trigger_service = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat_loop,  # type: ignore[arg-type]
        trigger_service=trigger_service,
        startup_id="start_1",
    )
    try:
        parent = SessionAddress(None, "main", "ses_parent")
        child = SessionAddress(None, "helper", "ses_child")
        idle_with_term = SessionAddress(None, "main", "ses_idle_term")

        parent_gen = _admit_and_finish(sessions, parent, run_id="run_parent")
        sessions.create(
            child.agent_id,
            child.session_id,
            project_id=child.project_id,
            metadata={
                SUBAGENT_SESSION_META_KEY: True,
                SUBAGENT_REPLY_TARGET_META_KEY: reply_target,
                SUBAGENT_PARENT_META_KEY: {
                    "id": "sub_worker",
                    "agent_id": "main",
                    "session_id": "ses_parent",
                    "project_id": None,
                    "run_id": "run_parent",
                    "tool_call_id": "call_sub",
                    "tool_call_index": 0,
                },
                "title": "Build worker",
            },
        )
        assert parent_gen is not None
        _admit_and_finish(
            sessions, child, run_id="run_child", run_kind="subagent", work_id="sub_worker"
        )
        pending = ["run_child"] if reply_target == "parent" else []

        # A selected child can still lose admission after the checkpoint drain.
        _create_session(sessions, idle_with_term)
        sessions.open_terminal_put(
            child,
            terminal_id="term_child",
            call_name="child",
            program="pwsh",
            computer_id="server",
            started_at=_ts(-20),
        )
        sessions.open_terminal_put(
            parent,
            terminal_id="term_parent",
            call_name="Anna",
            program="pwsh",
            computer_id="server",
            started_at=_ts(-20),
        )
        sessions.open_terminal_put(
            idle_with_term,
            terminal_id="term_idle",
            call_name="Ben",
            program="codex",
            computer_id="desktop_1",
            started_at=_ts(-15),
        )

        coordinator.prepare(enabled=True)
        # A prepared continuation can still lose admission to a newer Run.
        assert [item.run_id for item in sessions.pending_subagent_answers()] == pending
        recovered: list[list[str]] = []
        coordinator.coordinate_answer_recovery(
            lambda: recovered.append([item.run_id for item in sessions.pending_subagent_answers()])
        )
        assert not recovered
        if superseded:
            _admit_and_finish(
                sessions,
                child,
                run_id="run_newer",
                run_kind="subagent",
                status="completed",
                completion_reason=None,
            )
        coordinator.activate()
        await coordinator.wait_until_idle()
        assert recovered == [pending if superseded else []]

        # The Parent learns which Sub-Agents will actually send a later answer.
        assert [c["session_id"] for c in chat_loop.calls] == ["ses_child", "ses_parent"]
        child_call, parent_call = chat_loop.calls
        assert child_call["run_kind"] is RunKind.SUBAGENT
        assert child_call["work_id"] == "sub_worker"
        assert child_call["auto_resume_of"] == "run_child"
        assert ("sub_worker" in parent_call["content"]) == (reply_target == "parent")
        assert ("Build worker" in parent_call["content"]) == (reply_target == "parent")
        assert (AUTO_RESUME_SUBAGENTS_STOPPED_HEADER in parent_call["content"]) is superseded
        assert "term_parent" in parent_call["content"]
        assert "Anna" in parent_call["content"]

        assert "term_child" in child_call["content"]
        await coordinator.aclose()
        parent_notes = [m for m in sessions.get(parent).load_active() if m.role == "note"]
        assert not any("term_parent" in (m.content or "") for m in parent_notes)
        child_notes = [m for m in sessions.get(child).load_active() if m.role == "note"]
        assert sum("term_child" in (m.content or "") for m in child_notes) == int(superseded)

        # Idle Session got a non-waking Note for its closed Terminal.
        idle_notes = [m for m in sessions.get(idle_with_term).load_active() if m.role == "note"]
        assert any(
            "term_idle" in (m.content or "") and "desktop_1" in (m.content or "")
            for m in idle_notes
        )
    finally:
        await coordinator.aclose()
        await trigger_service.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "normal",
        "deferred",
        "retry",
        "replaced",
        "moved",
        "user",
        "parent",
        "legacy-parent",
        "superseded",
    ],
)
async def test_active_goals_stay_active_for_resumed_and_idle_sessions_but_pause_when_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    chat_loop = _FakeChatLoop(run_manager)
    trigger_service = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    goal_service = GoalService(sessions=sessions, run_manager=run_manager, chat_loop=chat_loop)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat_loop,  # type: ignore[arg-type]
        trigger_service=trigger_service,
        startup_id="start_goals",
    )
    coordinator.set_goal_service(goal_service)
    try:
        resuming_goal = SessionAddress(None, "main", "ses_goal_resume")
        idle_goal = SessionAddress(None, "main", "ses_goal_idle")
        skipped_goal = SessionAddress(None, "main", "ses_goal_skipped")

        for addr in (resuming_goal, idle_goal, skipped_goal):
            _create_session(sessions, addr)
            sessions.mutate_metadata(
                addr,
                lambda meta: meta.__setitem__(
                    SESSION_GOAL_META_KEY,
                    {
                        "objective": "Ship feature",
                        "status": "active",
                        "turns": 1,
                        "max_turns": 10,
                        "created_at": _ts(-60),
                        "updated_at": _ts(-10),
                    },
                ),
            )

        _admit_and_finish(sessions, resuming_goal, run_id="run_g_resume")
        _admit_and_finish(
            sessions,
            idle_goal,
            run_id="run_g_idle",
            status="completed",
            completion_reason=None,
            assistant_content="Turn 1 done",
        )
        _admit_and_finish(
            sessions,
            skipped_goal,
            run_id="run_g_skip",
            started_at=_ts(-4000),
            completed_at=_ts(-3600),
        )

        child = SessionAddress(None, "helper", "ses_child")
        if scenario in {"user", "parent", "legacy-parent", "superseded"}:
            _create_session(sessions, child)
            link_session(
                sessions,
                child,
                subagent_id="sub_worker",
                parent=idle_goal,
                run_id="run_g_idle",
                tool_call_id="call_sub",
                tool_call_index=0,
            )
            if scenario == "user":
                sessions.mutate_metadata(
                    child, lambda meta: meta.update(subagent_reply_target="user")
                )
            _admit_and_finish(
                sessions, child, run_id="run_child", run_kind="subagent", work_id="sub_worker"
            )
            if scenario == "legacy-parent":
                sessions._store._execute_write(
                    lambda conn: conn.execute(
                        "UPDATE sessions SET subagent_parent_generation_id = NULL "
                        "WHERE session_id = ?",
                        (child.session_id,),
                    )
                )

        if scenario == "retry":
            scan = Mock(
                wraps=sessions.claim_auto_resume_candidates,
                side_effect=[DatabaseUnavailableError("scan unavailable"), DEFAULT],
            )
            monkeypatch.setattr(sessions, "claim_auto_resume_candidates", scan)
        plan = coordinator.prepare(enabled=True)
        if scenario == "retry":
            assert coordinator.prepare(enabled=True) is plan
            assert scan.call_count == 2
        if scenario == "superseded":
            _admit_and_finish(
                sessions, child, run_id="run_newer", status="completed", completion_reason=None
            )
        deferred = scenario == "deferred"
        with monkeypatch.context() as startup:
            if deferred:

                def unavailable(*args: Any) -> None:
                    raise DatabaseUnavailableError("test scan unavailable")

                startup.setattr(sessions, "live_addresses_with_metadata_field", unavailable)
            paused = goal_service.pause_after_restart(
                skip_addresses=plan.keep_active_goal_addresses
            )
        assert paused == (0 if deferred else 1)
        if deferred:
            # Reading /goal is the first goal operation after the database recovers.
            for address in (resuming_goal, skipped_goal):
                await goal_service.execute_command(
                    CommandExecutionContext(
                        address.agent_id,
                        address.session_id,
                        address.project_id,
                        ReplySurface.webui(),
                    ),
                    None,
                )
        assert (await goal_service.goal(resuming_goal))["status"] == "active"  # type: ignore[index]
        assert (await goal_service.goal(idle_goal))["status"] == "active"  # type: ignore[index]
        assert (await goal_service.goal(skipped_goal))["status"] == "paused"  # type: ignore[index]

        if scenario == "normal":
            # The Channel delivery can wait for an adapter reconnect. Startup
            # must finish admission while the Goal service still owns the relay.
            delivery_started = asyncio.Event()
            delivery_cancelled = asyncio.Event()

            async def deliver(_run: Run, _surface: ReplySurface) -> None:
                delivery_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    delivery_cancelled.set()

            goal_service.set_run_relay(deliver)
            sessions.get(idle_goal).add_note(
                ReplySurface.channel(
                    platform="telegram", platform_display_name="Telegram", channel_id="test"
                ).to_note_content()
            )
        if scenario == "moved":
            # Losing the failed resume target must not abort idle Goal recovery.
            await sessions.move(resuming_goal, SessionAddress(None, "other", "moved"))
        if scenario == "replaced":
            replacement = {"objective": "New goal", "status": "active", "turns": 0, "max_turns": 4}
            for address in (resuming_goal, idle_goal):
                await sessions.move(address, SessionAddress(None, "other", address.session_id))
                sessions.create(
                    address.agent_id,
                    address.session_id,
                    metadata={SESSION_GOAL_META_KEY: replacement},
                )

        coordinator.activate()
        async with asyncio.timeout(2):
            await coordinator.wait_until_idle()
            if scenario == "normal":
                await delivery_started.wait()
                assert not delivery_cancelled.is_set()
                await goal_service.aclose()
                assert delivery_cancelled.is_set()

        started_sessions = {c["session_id"] for c in chat_loop.calls}
        if scenario == "replaced":
            assert not started_sessions
            for address in (resuming_goal, idle_goal):
                assert await goal_service.goal(address) == replacement
                assert not sessions.get(address).load_active()
        else:
            assert ("ses_goal_resume" in started_sessions) == (scenario != "moved")
            assert sum(c["session_id"] == "ses_goal_idle" for c in chat_loop.calls) == int(
                scenario not in {"parent", "legacy-parent"}
            )
            assert "ses_goal_skipped" not in started_sessions
    finally:
        await coordinator.aclose()
        await goal_service.aclose()
        await trigger_service.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["direct", "unreadable", "group", "retry"])
async def test_resumed_channel_requires_recoverable_access_and_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    origin: str,
) -> None:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions)
    chat = _FakeChatLoop(manager)
    triggers = TriggerService(chat, manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat,  # type: ignore[arg-type]
        trigger_service=triggers,
        startup_id="restart",
    )
    addr = SessionAddress(None, "main", "ses_channel")
    relay = AsyncMock()
    coordinator.set_run_relay(relay)
    try:
        _create_session(sessions, addr)
        session = sessions.get(addr)
        surface = ReplySurface.channel(
            platform="telegram",
            platform_display_name="Telegram",
            channel_id="operator",
            platform_target="chat",
            conversation_kind="group" if origin == "group" else "direct",
        )
        session.add_note(surface.to_note_content())
        if origin == "retry":
            _admit_and_finish(
                sessions,
                addr,
                run_id="failed",
                run_kind="channel",
                status="failed",
                completion_reason=None,
            )
        _admit_and_finish(
            sessions,
            addr,
            run_id="old_channel",
            run_kind="channel",
            retry_of="failed" if origin == "retry" else None,
        )
        if origin == "unreadable":
            monkeypatch.setattr(
                type(session),
                "latest_note_async",
                AsyncMock(side_effect=DatabaseUnavailableError("read failed")),
            )
        coordinator.prepare(enabled=True)
        coordinator.activate()
        await coordinator.wait_until_idle()
        await asyncio.gather(*tuple(coordinator._watchers))
        if origin != "direct":
            assert not chat.calls
            relay.assert_not_awaited()
            if origin == "unreadable":
                assert "could not read the reply surface" in caplog.text
        else:
            assert len(chat.calls) == 1
            assert chat.calls[0]["reply_surface"] == surface
            relay.assert_awaited_once()
    finally:
        await coordinator.aclose()
        await triggers.aclose()
        await manager.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_hold_completion_wakes_lets_recovered_command_join_resumed_run(
    tmp_path: Path,
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    chat_loop = _FakeChatLoop(run_manager)
    trigger_service = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    try:
        addr = SessionAddress(None, "main", "ses_cmd")
        _create_session(sessions, addr)
        trigger_service.hold_completion_wakes((addr,))
        future = trigger_service.submit_completion(
            addr,
            notice_id="command:cmd_1",
            origin_run_id="run_old",
            body="The background command was stopped because vBot restarted.",
            wake=True,
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # While held, no premature follow-up Run starts.
        assert chat_loop.calls == []
        assert not future.done()

        # Start the resumed Run, then release the hold; the notice joins the active Run.
        gate = asyncio.Event()

        async def executor(run: Run) -> ChatMessage:
            session = await sessions.get_async(addr)
            await trigger_service.deliver_background_completions(run, session)
            gate.set()
            return ChatMessage.assistant(model="fake/model", content="Done")

        resumed = await run_manager.start(
            addr, executor, admission=RunAdmission(run_kind=RunKind.SYSTEM)
        )
        trigger_service.release_completion_wakes((addr,))
        await asyncio.wait_for(gate.wait(), timeout=2.0)
        await resumed.wait()

        assert chat_loop.calls == []
        notes = [m for m in sessions.get(addr).load_active() if m.role == "note"]
        assert any("command was stopped" in (m.content or "") for m in notes)
    finally:
        await trigger_service.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("evicted", [False, True])
async def test_command_wake_requires_the_original_automation_at_admission(
    tmp_path: Path, evicted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions, completed_run_retention_limit=1)
    loop = _FakeChatLoop(manager)
    cron, _ = make_service(tmp_path)
    runtime = SimpleNamespace(cron_service=cron)
    service = TriggerService(loop, manager, runtime, sessions=sessions)  # type: ignore[arg-type]
    try:
        address = SessionAddress(None, "main", "report")
        generation = _create_session(sessions, address)
        job = await cron.create_job(
            agent_id="main", prompt="Report", schedule_type="interval", interval_seconds=60
        )
        origin = await loop.start_run(
            address.agent_id,
            "Report",
            session_id=address.session_id,
            run_kind=RunKind.CRON,
            schedule_id=job.id,
            schedule_scope=job.approval_scope(),
            expected_session_generation_id=generation,
        )
        await origin.wait()
        if evicted:
            other = await loop.start_run("main", "Other", session_id="other")
            await other.wait()
            with pytest.raises(RunNotFoundError):
                manager.get(origin.id)
        started: list[Run] = []
        manager.add_run_started_callback(started.append)

        def result(name: str) -> asyncio.Future[None]:
            return service.submit_completion(
                address,
                notice_id=f"command:{name}",
                origin_run_id=origin.id,
                expected_session_generation_id=generation,
                body=name,
            )

        if evicted:
            # A second command finishes while the first recovers the shared origin.
            lookup = sessions.continuation_source
            siblings: list[asyncio.Future[None]] = []

            async def recover(*args: Any) -> RunContinuationSource:
                if not siblings:
                    siblings.append(result("sibling result"))
                return await lookup(*args)

            with monkeypatch.context() as patch:
                patch.setattr(sessions, "continuation_source", recover)
                await result("early result")
                await asyncio.gather(*siblings)
            [follow_up] = started
            await follow_up.wait()
            content = loop.calls[-1]["content"]
            assert "early result" in content and "sibling result" in content
            assert follow_up.schedule_id == job.id
            assert follow_up.refuses_approvals and not follow_up.contributes_to_agent_activity
            started.clear()

        start = loop.start_run

        async def change_in_preflight(*args: Any, **kwargs: Any) -> Run:
            await cron.update_job(job.id, prompt="A different task")
            return await start(*args, **kwargs)

        loop.start_run = change_in_preflight  # type: ignore[method-assign]
        await result("late result")
        assert not started
        notes = [m for m in sessions.get(address).load_active() if m.role == "note"]
        assert sum("late result" in (m.content or "") for m in notes) == 1
    finally:
        await service.aclose()
        await manager.aclose()
        await cron.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin", ["ordinary", "stopped", "missing", "legacy", "moved_automation", "no_scope"]
)
async def test_recovered_command_only_wakes_a_verified_origin(
    tmp_path: Path, origin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions)
    loop = _FakeChatLoop(manager)
    cron, _ = make_service(tmp_path)
    runtime = SimpleNamespace(cron_service=cron)
    service = TriggerService(loop, manager, runtime, sessions=sessions)  # type: ignore[arg-type]
    try:
        original = SessionAddress(None, "main", "work")
        moved = SessionAddress(None, "other" if origin == "moved_automation" else "main", "moved")
        job = await cron.create_job(
            agent_id="main", prompt="Report", schedule_type="interval", interval_seconds=60
        )
        if origin == "legacy":
            _admit_and_finish(
                sessions,
                original,
                run_id="older",
                run_kind="cron",
                schedule_id=job.id,
                status="completed",
                completion_reason=None,
            )
        automation = origin in ("moved_automation", "no_scope")
        generation = _admit_and_finish(
            sessions,
            original,
            run_id="work",
            run_kind="cron" if automation else "system" if origin == "legacy" else "user",
            schedule_id=job.id if automation else None,
            schedule_scope=job.approval_scope() if origin == "moved_automation" else None,
            status="cancelled" if origin == "stopped" else "completed",
            completion_reason="user" if origin == "stopped" else None,
        )
        await sessions.move(original, moved)
        _create_session(sessions, original)
        # A transient failure while following a move must not lose sibling notices.
        backoff = AsyncMock()
        if origin == "ordinary":
            monkeypatch.setattr("core.automation._completion._sleep", backoff)
            lookup = sessions.generation_address
            attempts = 0

            def locate(generation_id: str) -> SessionAddress | None:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise DatabaseUnavailableError("read failed")
                return lookup(generation_id)

            monkeypatch.setattr(sessions, "generation_address", locate)
        await asyncio.gather(
            *(
                service.submit_completion(
                    original,
                    notice_id=f"command:{key}",
                    origin_run_id="unknown" if origin == "missing" else "work",
                    expected_session_generation_id=generation,
                    body=f"command result {key}",
                )
                for key in ("one", "two")
            )
        )
        assert not sessions.get(original).load_active()
        if origin == "ordinary":
            backoff.assert_awaited_once()
            [call] = loop.calls
            assert (call["agent_id"], call["session_id"]) == (moved.agent_id, moved.session_id)
            assert call["expected_session_generation_id"] == generation
            assert call.get("schedule_id") is None
            assert (
                "command result one" in call["content"] and "command result two" in call["content"]
            )
        else:
            assert not loop.calls
            notes = [m for m in sessions.get(moved).load_active() if m.role == "note"]
            assert sum("command result" in (m.content or "") for m in notes) == 1
    finally:
        await service.aclose()
        await manager.aclose()
        await cron.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["subagent", "system", "manual_cron", "command"])
async def test_restarted_work_continues_the_automation_without_another_fire(
    tmp_path: Path, origin: str
) -> None:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions)
    resumed: list[Run] = []
    manager.add_run_started_callback(resumed.append)
    loop = _FakeChatLoop(manager)
    cron, _ = make_service(tmp_path)
    chats = FakeChats(owners={"tg-main": "main"})
    cron.set_chat_delivery(chats)
    runtime = SimpleNamespace(cron_service=cron)
    service = TriggerService(loop, manager, runtime, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=loop,  # type: ignore[arg-type]
        trigger_service=service,
        startup_id="restart",
    )
    try:
        job = await cron.create_job(
            agent_id="main",
            prompt="Report",
            schedule_type="interval",
            interval_seconds=60,
            permission_rules={"write": "scratch"},
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="home"),
        )
        settings = AgentOverrides(model="fake/report", thinking_effort="high")
        parent = SessionAddress(None, "main", "report")
        parent_gen = _admit_and_finish(
            sessions,
            parent,
            run_id="fire",
            run_kind="cron",
            schedule_id=job.id,
            schedule_scope=job.approval_scope(),
            run_overrides=settings,
            status="completed",
            completion_reason=None,
        )
        candidate = None
        if origin == "subagent":
            child = SessionAddress(None, "helper", "worker")
            _create_session(sessions, child)
            link_session(
                sessions,
                child,
                subagent_id="sub_worker",
                parent=parent,
                run_id="fire",
                tool_call_id="call_sub",
                tool_call_index=0,
            )
            child_gen = _admit_and_finish(
                sessions,
                child,
                run_id="pending",
                status="running",
                run_kind="subagent",
                work_id="sub_worker",
                parent_source=await sessions.continuation_source(parent, parent_gen, "fire"),
            )
            sessions.recover_interrupted_runs()
            candidate = sessions.retry_candidate(child, child_gen)
            assert candidate is not None and candidate.parent_source is not None
            assert candidate.parent_source.schedule_id == job.id
            assert service.can_retry_run(child, candidate)
        elif origin != "command":
            _admit_and_finish(
                sessions,
                parent,
                run_id="pending",
                run_kind="cron" if origin == "manual_cron" else "system",
                work_id="cron_retry_1" if origin == "manual_cron" else None,
                schedule_id=job.id,
                schedule_scope=job.approval_scope(),
                run_overrides=settings,
            )
        await cron.update_job(job.id, notification_policy="muted")
        coordinator.prepare(enabled=True)
        coordinator.set_cron_service(cron)
        coordinator.activate()
        await coordinator.wait_until_idle()
        if origin == "command":
            await service.submit_completion(
                parent,
                notice_id="command:recovered",
                origin_run_id="fire",
                expected_session_generation_id=parent_gen,
                body="command result",
            )
        [run] = resumed
        await run.wait()
        if origin == "subagent":
            assert run.run_kind is RunKind.SUBAGENT
            await service.submit_completion(
                parent,
                notice_id="report",
                origin_run_id=run.id,
                body="worker finished",
                continuation_source=run.capture_continuation_source(),
            )
            run = resumed[-1]
            await run.wait()

        await asyncio.gather(*tuple(coordinator._watchers))
        await cron._notifications.flush()
        if origin == "manual_cron":
            assert run.run_kind is RunKind.CRON
            assert run.work_id == "cron_retry_1"
            assert chats.sent == [("tg-main", "Resumed done", "home", None)]
        else:
            assert run.run_kind is RunKind.SYSTEM
            assert not chats.sent
        assert run.session_id == parent.session_id
        assert run.schedule_id == job.id and run.schedule_scope == job.approval_scope()
        assert run.notification_policy and run.notification_policy() == "muted"
        assert run.completion_activity
        assert run.run_overrides == replace(settings, permission_rules=job.permission_rules)
        assert not run.contributes_to_agent_activity
        if origin == "command":
            assert run.refuses_approvals
        assert cron.get_job(job.id).last_run_id is None
        # A changed configuration must never silently re-authorize earlier work.
        await cron.update_job(job.id, prompt="A different task")
        if candidate is not None:
            assert not service.can_retry_run(child, candidate)
        with pytest.raises(CronJobValidationError):
            await restore_continuation_source(sessions, cron, parent, parent_gen, run.id)
        if origin == "command":
            await service.submit_completion(
                parent,
                notice_id="command:stale",
                origin_run_id="fire",
                expected_session_generation_id=parent_gen,
                body="stale result",
            )
            assert resumed == [run]
            assert any(
                "stale result" in (m.content or "") for m in sessions.get(parent).load_active()
            )
    finally:
        await coordinator.aclose()
        await cron.aclose()
        await service.aclose()
        await manager.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_cron_resume_preserves_job_settings_and_records_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    result = asyncio.get_running_loop().create_future()
    chat_loop = _FakeChatLoop(run_manager, result=result)
    trigger_service = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat_loop,  # type: ignore[arg-type]
        trigger_service=trigger_service,
        startup_id="start_cron",
    )

    now = datetime.now(UTC)
    monkeypatch.setattr(_cron_timing, "_utc_now", lambda: now)
    cron, scheduler_trigger = make_service(tmp_path)
    waiting = asyncio.Event()

    async def wait_until_next(target: datetime, **kwargs: Any) -> bool:
        assert target > now
        waiting.set()
        await asyncio.Future()
        return True

    monkeypatch.setattr(_cron_timing, "_sleep_until_utc", wait_until_next)
    try:
        addr = SessionAddress(None, "main", "ses_cron")
        job = await cron.create_job(
            agent_id="main",
            prompt="Write report",
            schedule_type="interval",
            interval_seconds=60,
            working_project_id="repo",
        )
        now += timedelta(minutes=2)
        _admit_and_finish(
            sessions,
            addr,
            run_id="run_cron_1",
            run_kind="cron",
            schedule_id=job.id,
        )
        coordinator.prepare(enabled=True)
        coordinator.set_cron_service(cron)
        await cron.start()
        cron._run_slots = asyncio.Semaphore(1)
        async with cron._run_slots:
            coordinator.activate()
            await asyncio.sleep(0)
            assert chat_loop.calls == []
        await coordinator.wait_until_idle()
        assert cron._run_slots.locked()
        scheduler_trigger.trigger_run.assert_not_awaited()
        result.set_result(ChatMessage.assistant(model="fake/model", content="Report ready"))
        # Drain watcher tasks so record_success settles cleanly.
        if coordinator._watchers:
            await asyncio.gather(*tuple(coordinator._watchers))

        assert len(chat_loop.calls) == 1
        assert chat_loop.calls[0]["run_kind"] is RunKind.CRON
        assert chat_loop.calls[0]["schedule_id"] == job.id
        assert "working_project_id" not in chat_loop.calls[0]
        await asyncio.wait_for(waiting.wait(), 2)
        scheduler_trigger.trigger_run.assert_not_awaited()
        completed = cron.get_job(job.id)
        assert completed.last_outcome == "success"
        assert completed.last_result is not None and completed.last_result.text == "Report ready"
    finally:
        await cron.aclose()
        await coordinator.aclose()
        await trigger_service.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed", "change"),
    [(True, None), (False, None), (True, "rename"), (True, "delivery"), (False, "delivery")],
)
async def test_resumed_program_tasks_settle_in_finish_order_without_moving_receipts(
    tmp_path: Path, failed: bool, change: str | None
) -> None:
    sessions = _make_sessions(tmp_path)
    manager = ChatRunManager(persistence=sessions)
    outcomes: dict[str, asyncio.Future[ChatMessage]] = {}

    async def finish(run: Run) -> ChatMessage:
        outcomes[run.id] = asyncio.get_running_loop().create_future()
        return await outcomes[run.id]

    chat = _FakeChatLoop(manager, result=finish)
    triggers = TriggerService(chat, manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat,  # type: ignore[arg-type]
        trigger_service=triggers,
        startup_id="recovery",
    )
    chats = FakeChats()
    cron, _ = make_service(tmp_path, sessions=sessions)
    cron.set_chat_delivery(chats)
    cron.set_webhook_secrets(secret_store(tmp_path))
    try:
        job = await cron.create_job(
            name="Program",
            agent_id="agent-one",
            schedule_type="task",
            remaining_runs=2,
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat"),
        )
        for request in ("first", "second"):
            address = SessionAddress(None, job.agent_id, request)
            generation = _create_session(sessions, address)
            await sessions.accept_accessor_input_async(
                address,
                request,
                request_hash=request,
                queue_id=request,
                payload={"automation_id": job.id},
                expected_generation_id=generation,
            )
            _admit_and_finish(
                sessions,
                address,
                run_id=f"old_{request}",
                run_kind="cron",
                schedule_id=job.id,
                schedule_scope=job.approval_scope(),
                accessor_input_id=request,
                status="running",
            )
        cron._jobs[job.id].remaining_runs = 0
        await cron._save_jobs_async()
        sessions.recover_interrupted_runs()
        coordinator.prepare(enabled=True)
        coordinator.set_cron_service(cron)
        await cron.start()
        coordinator.activate()
        await coordinator.wait_until_idle()
        last_admitted = cron.get_job(job.id).last_run_id
        assert last_admitted is not None and len(outcomes) == 2
        outcomes.pop(last_admitted).set_result(
            ChatMessage.assistant(content="[SILENT]", model="fake/model")
        )
        await asyncio.wait(tuple(coordinator._watchers), return_when=asyncio.FIRST_COMPLETED)
        assert cron.get_job(job.id).status == "active" and not chats.sent
        if change == "rename":
            chats.owners["tg-main"] = "agent-two"
            await cron.retarget_agent_async(job.id, "agent-two")
        elif change == "delivery":
            await cron.update_job(
                job.id,
                delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="other"),
            )
        [(last_finished, result)] = outcomes.items()
        if failed:
            result.set_exception(RuntimeError("resumed failure"))
        else:
            result.set_result(ChatMessage.assistant(content="resumed answer", model="fake/model"))
        await asyncio.gather(*tuple(coordinator._watchers))
        await cron._notifications.flush()
        final = cron.get_job(job.id)
        assert final.last_run_id == last_finished and final.remaining_runs == 0
        assert final.status == ("failed" if failed else "completed")
        if change == "delivery":
            assert not chats.sent and not final.notifications
            assert final.last_result is None and final.consecutive_failures == 0
        else:
            assert final.last_error == ("resumed failure" if failed else None)
            [(_, message, _, _)] = chats.sent
            assert ("resumed failure" if failed else "resumed answer") in message
        for request in ("first", "second"):
            receipt = await sessions.lookup_accessor_input_async(request)
            assert receipt is not None and receipt.run_id == f"old_{request}"
            assert receipt.run_status == "interrupted"
    finally:
        await coordinator.aclose()
        await cron.aclose()
        await triggers.aclose()
        await manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "crashed"),
    [
        ("final_interval", False),
        ("startup_once", False),
        ("startup_once", True),
        ("startup_always", False),
    ],
)
async def test_cron_resume_owns_the_interrupted_fire(
    tmp_path: Path, schedule: str, crashed: bool
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    result = asyncio.get_running_loop().create_future()
    chat_loop = _FakeChatLoop(run_manager, result=result)
    triggers = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat_loop,  # type: ignore[arg-type]
        trigger_service=triggers,
        startup_id="recovery",
    )
    addr = SessionAddress(None, "main", "ses_report")
    work_id = "boot_work_report" if schedule == "startup_once" else None
    creator, _ = make_service(tmp_path)
    if schedule == "startup_always":
        await creator.create_job(
            agent_id="main",
            prompt="Earlier startup",
            schedule_type="startup",
            startup_mode="always",
            session_id=addr.session_id,
        )
    if schedule == "final_interval":
        saved = await creator.create_job(
            agent_id="main",
            prompt="Report",
            schedule_type="interval",
            interval_seconds=60,
            remaining_runs=1,
        )
    else:
        saved = await creator.create_job(
            agent_id="main",
            prompt="Report",
            schedule_type="startup",
            startup_mode="once" if work_id else "always",
            session_id=addr.session_id,
        )
    job = creator._jobs[saved.id]
    job.last_run_id, job.last_session_id, job.last_work_id = "old_run", addr.session_id, work_id
    if schedule != "startup_always":
        job.remaining_runs = 0
    if schedule != "final_interval":
        job.last_started_startup_id = creator.startup.startup_id
    await creator._save_jobs_async()
    _admit_and_finish(
        sessions,
        addr,
        run_id="old_run",
        run_kind="cron",
        work_id=work_id,
        schedule_id=job.id,
        status="running" if crashed else "cancelled",
    )
    if crashed:
        assert work_id is not None
        receipt = sessions.bootstrap_run_receipt(work_id)
        assert receipt is not None and receipt.status == "running"
        sessions.recover_interrupted_runs()
        receipt = sessions.bootstrap_run_receipt(work_id)
        assert receipt is not None and receipt.status == "interrupted"

    cron, scheduled = make_service(tmp_path, sessions=sessions)
    scheduled.trigger_run.return_value = SimpleNamespace(
        id="next_run",
        session_id=addr.session_id,
        wait=AsyncMock(
            return_value=ChatMessage.assistant(content="Next startup", model="fake/model")
        ),
    )
    try:
        coordinator.prepare(enabled=True)
        coordinator.set_cron_service(cron)
        await cron.start()
        cron.startup.activate()
        coordinator.activate()
        await coordinator.wait_until_idle()
        assert len(chat_loop.calls) == 1
        scheduled.trigger_run.assert_not_awaited()
        if schedule == "final_interval":
            result.set_exception(RuntimeError("failed final Run"))
        else:
            result.set_result(ChatMessage.assistant(content="Resumed", model="fake/model"))
        await asyncio.gather(*tuple(coordinator._watchers))
        await cron.startup.wait_until_idle()
        final = cron.get_job(job.id)
        if schedule == "final_interval":
            assert (final.status, final.last_outcome) == ("failed", "failed")
        elif work_id:
            scheduled.trigger_run.assert_not_awaited()
            assert (final.status, final.last_outcome) == ("completed", "success")
            receipt = sessions.bootstrap_run_receipt(work_id)
            assert (
                receipt is not None
                and receipt.run_id != "old_run"
                and receipt.status == "completed"
            )
        else:
            assert [call.args[1] for call in scheduled.trigger_run.await_args_list] == [
                "Earlier startup",
                "Report",
            ]
            assert final.last_run_id == "next_run"
    finally:
        await coordinator.aclose()
        await cron.aclose()
        await creator.aclose()
        await triggers.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded_catalog", [False, True])
async def test_system_update_continuation_takes_precedence_when_catalog_is_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    degraded_catalog: bool,
) -> None:
    sessions = _make_sessions(tmp_path)
    run_manager = ChatRunManager(persistence=sessions)
    chat_loop = _FakeChatLoop(run_manager)
    trigger_service = TriggerService(chat_loop, run_manager, None, sessions=sessions)  # type: ignore[arg-type]
    coordinator = AutoResumeCoordinator(
        sessions=sessions,
        chat_loop=chat_loop,  # type: ignore[arg-type]
        trigger_service=trigger_service,
        startup_id="start_upd",
    )

    update_addr = SessionAddress(None, "main", "ses_update")
    other_addr = SessionAddress(None, "main", "ses_other")

    creator, _ = make_service(tmp_path)
    await creator.create_job(
        agent_id="main",
        prompt="Finish update",
        schedule_type="startup",
        startup_mode="once",
        session_id=update_addr.session_id,
        system_owned=True,
    )
    cron, startup_trigger = make_service(tmp_path)
    startup_trigger.trigger_run.return_value = SimpleNamespace(
        id="update_run",
        session_id=update_addr.session_id,
        wait=AsyncMock(return_value=ChatMessage.assistant(content="done", model="fake/model")),
    )

    try:
        coordinator.set_cron_service(cron)
        _admit_and_finish(sessions, update_addr, run_id="run_upd")
        _admit_and_finish(sessions, other_addr, run_id="run_other")
        coordinator.prepare(enabled=True)
        if degraded_catalog:
            catalog = tmp_path / "cron" / "jobs.json"
            saved = catalog.read_bytes()
            catalog.write_bytes(b"incomplete")
            retry = asyncio.Event()

            async def wait_for_repair(_seconds: float) -> None:
                await retry.wait()

            monkeypatch.setattr(_cron_timing, "_sleep", wait_for_repair)
            await cron.start()
            coordinator.activate()
            cron.startup.activate()
            await asyncio.wait_for(coordinator.wait_until_idle(), timeout=2)
            assert any(
                record.name == "vbot.automation.auto_resume" and record.levelname == "WARNING"
                for record in caplog.records
            )
            assert sorted(call["session_id"] for call in chat_loop.calls) == [
                other_addr.session_id,
                update_addr.session_id,
            ]
            startup_trigger.trigger_run.assert_not_awaited()
            catalog.write_bytes(saved)
            retry.set()
        else:
            cron.startup.activate()
            await cron.startup.wait_until_idle()
            coordinator.activate()
            await coordinator.wait_until_idle()
            assert [call["session_id"] for call in chat_loop.calls] == [other_addr.session_id]
        await cron.startup.wait_until_idle()
        startup_trigger.trigger_run.assert_awaited_once()
    finally:
        await cron.aclose()
        await creator.aclose()
        await coordinator.aclose()
        await trigger_service.aclose()
        await run_manager.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_terminal_manager_keeps_open_terminals_on_shutdown_and_clears_detached(
    tmp_path: Path,
) -> None:
    from core.tools._terminal_render_host import TerminalRenderHost
    from core.tools.terminal_manager import TerminalManager, TerminalOwner
    from tests.core.tools.terminal_manager_helpers import AdapterFactory

    sessions = _make_sessions(tmp_path)
    addr = SessionAddress(None, "main", "ses_term_mgr")
    _create_session(sessions, addr)
    owner = TerminalOwner(project_id=None, agent_id="main", session_id="ses_term_mgr")
    factory = AdapterFactory()

    manager = TerminalManager(
        adapter_factory=factory,
        render_host=TerminalRenderHost.in_process(),
        checkpoint_store=sessions,
    )
    try:
        kept = await manager.spawn(
            owner, ["pwsh"], cwd=tmp_path, env={}, origin_run_id="run_t1", columns=80, rows=24
        )
        detached = await manager.spawn(
            owner, ["python"], cwd=tmp_path, env={}, origin_run_id="run_t1", columns=80, rows=24
        )
        manager.detach(detached.terminal_id, owner)
        # Shutdown drains admitted writes and retains restart checkpoints for open terminals.
        await manager.aclose()

        snapshot = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert [t.terminal_id for t in snapshot.closed_terminals] == [kept.terminal_id]
        assert snapshot.closed_terminals[0].call_name == kept.call_name
    finally:
        await manager.aclose()
        sessions.close()
