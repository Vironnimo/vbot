"""Contracts for Simplified Software Factory Job Run execution engine."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.agents.temporary import TemporaryAgentRegistry
from core.agents.temporary_execution import TemporaryRunAdmission, TemporaryRunInput
from core.runs import ActiveRunError, RunExecutionOwner
from core.sessions import SessionAddress
from resources.extensions.factory._job_execution import FactoryJobExecution
from resources.extensions.factory.extension import FactoryExtension
from resources.extensions.factory.store import FactoryError, FactoryStore
from tests.resources.extensions.factory.factory_test_support import FakeHost

type Json = dict[str, Any]
pytestmark = pytest.mark.asyncio


@dataclass
class _FakeBinding:
    participant_id: str
    address: SessionAddress
    generation_id: str = "gen-1"
    config: Json = field(default_factory=dict)


@dataclass
class _FakeMessage:
    role: str
    content: str
    run_id: str = "run-1"
    tool_calls: list[Any] = field(default_factory=list)


class _FakeTemporaryAgents:
    def __init__(self) -> None:
        self.bindings: dict[str, dict[str, _FakeBinding]] = {}
        self.open_epochs: dict[str, str] = {}
        self.started: list[tuple[str, str, TemporaryRunInput]] = []
        self.closed: list[tuple[str, str]] = []
        self.snapshots: dict[str, list[_FakeMessage]] = {}
        self.live_runs: dict[str, dict[str, Any]] = {}
        self.descendants = False
        self._counter = 0

    def has_descendants(self, *args: Any) -> bool:
        return self.descendants

    async def list(self, group_id: str, *, after: str = "", limit: int = 100) -> list[_FakeBinding]:
        _ = after, limit
        return list(self.bindings.get(group_id, {}).values())

    async def create(
        self,
        group_id: str,
        participant_id: str,
        config: Any,
        *,
        project_id: str | None = None,
    ) -> _FakeBinding:
        binding = _FakeBinding(
            participant_id=participant_id,
            address=SessionAddress(
                project_id=project_id,
                agent_id=config.identity_agent or "worker",
                session_id=f"sess-{group_id}",
            ),
            config={
                **TemporaryAgentRegistry._config_values(config),
                "working_project_id": project_id,
            },
        )
        self.bindings.setdefault(group_id, {})[participant_id] = binding
        return binding

    async def open_group(self, group_id: str) -> SimpleNamespace:
        epoch = self.open_epochs.setdefault(group_id, f"grp-{len(self.open_epochs) + 1}")
        return SimpleNamespace(owner_name="factory", group_id=group_id, epoch=epoch)

    async def start(
        self,
        handle: Any,
        participant_id: str,
        run_input: TemporaryRunInput,
    ) -> TemporaryRunAdmission:
        for group, _, submitted in self.started:
            if group == handle.group_id and submitted.request_id == run_input.request_id:
                assert submitted == run_input
                for identifier, item in self.live_runs[group].items():
                    if item.record.input == submitted:
                        return TemporaryRunAdmission(
                            identifier, item.record.terminal_status or "running", True
                        )
        self._counter += 1
        run_id = f"run-{self._counter}"
        self.started.append((handle.group_id, participant_id, run_input))
        self.live_runs.setdefault(handle.group_id, {})[run_id] = SimpleNamespace(
            record=SimpleNamespace(
                terminal_status=None,
                run_id=run_id,
                input=run_input,
                input_id=(
                    "initial:gen-1"
                    if run_input.kind == "initial"
                    else f"continuation:gen-1:{run_input.request_id}"
                ),
                generation_id="gen-1",
                address=self.bindings[handle.group_id][participant_id].address,
                owner=RunExecutionOwner(
                    "factory", handle.group_id, participant_id, "gen-1", handle.epoch
                ),
            ),
            run=SimpleNamespace(status=SimpleNamespace(value="running")),
        )
        return TemporaryRunAdmission(run_id=run_id, status="running", existing=False)

    async def inspect(self, group_id: str, participant_id: str, query: Json) -> SimpleNamespace:
        _ = participant_id
        messages = self.snapshots.get(group_id, [])
        end = int(query.get("before", len(messages)))
        start = max(0, end - query.get("limit", 50))
        return SimpleNamespace(
            page=SimpleNamespace(
                messages=messages[start:end],
                before_cursor=str(start) if start else None,
                record_run_ids=tuple(message.run_id for message in messages[start:end]),
            )
        )

    async def close_group(self, group_id: str, reason: str = "extension") -> Json:
        self.closed.append((group_id, reason))
        self.open_epochs.pop(group_id, None)
        self.live_runs.pop(group_id, None)
        return {"closed": True}

    async def groups(self, *, after: str = "", limit: int = 100) -> tuple[str, ...]:
        _ = after, limit
        return tuple(self.bindings.keys())

    async def owned_runs(self, group_id: str, run_ids: Any) -> dict[str, Any]:
        group_runs = self.live_runs.get(group_id, {})
        return {run_id: group_runs[run_id] for run_id in run_ids if run_id in group_runs}


class _FakeService:
    spawn = staticmethod(asyncio.create_task)

    def __init__(self, store: FactoryStore, host: Any, groups: _FakeTemporaryAgents) -> None:
        self.store = store
        self.host: Any = host
        self.host.temporary_agents = groups
        self.lock = asyncio.Lock()
        self.native_management = SimpleNamespace(
            identities=SimpleNamespace(
                member_profiles=AsyncMock(return_value=[{"profile_available": True}])
            )
        )
        self._closing = False
        self.limit: int | None = None
        self.schedule_requests = 0

    def records(self) -> FactoryStore:
        return self.store

    async def project(self, project_id: str) -> Json:
        return {"id": project_id, "cwd": str(self.host.data_dir / project_id)}

    def wip_limit(self) -> int | None:
        return self.limit

    writers_busy = FactoryExtension.writers_busy

    async def _badge(self) -> None:
        self.host.set_page_badge("board", await self.store.jobs.attention_count())

    def request_schedule(self) -> None:
        self.schedule_requests += 1


def _request_context(group_id: str, run_id: str = "run-1") -> SimpleNamespace:
    return SimpleNamespace(
        binding=SimpleNamespace(group_id=group_id),
        run_id=run_id,
        session_id=f"sess-{group_id}",
        agent_id="worker",
        execution_owner=RunExecutionOwner("factory", group_id, "worker", "gen-1", "grp-1"),
        request_turn_end=lambda: None,
    )


async def _setup(
    tmp_path: Path, factory_store: FactoryStore
) -> tuple[
    FactoryJobExecution,
    FactoryStore,
    FakeHost,
    _FakeTemporaryAgents,
    _FakeService,
    Json,
    Json,
]:
    host = FakeHost(tmp_path)
    groups = _FakeTemporaryAgents()
    service = _FakeService(factory_store, host, groups)
    engine = FactoryJobExecution(service)
    factory = await factory_store.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    worker = await factory_store.native.add_member(
        factory["id"], "worker", agent_proof="inc-2", role="Worker"
    )
    return engine, factory_store, host, groups, service, factory, worker


async def test_schedule_admits_queued_runs_respecting_wip_limit(
    tmp_path: Path, factory_store: FactoryStore
) -> None:
    engine, store, _, groups, _, factory, worker = await _setup(tmp_path, factory_store)
    assert engine.owns("fjob.jrun_123")
    assert not engine.owns("native.fex_123")

    job = await store.jobs.create_job(
        factory["id"], name="Nightly", prompt="Run tests", agent_member_id=worker["id"]
    )
    r1 = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    r3 = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    other = await store.native.create_factory(
        "other", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    r2 = await store.jobs.create_run(
        other["id"], prompt="Check", origin="manual", member_id=other["leader_member_id"]
    )

    topic = await store.native.create_topic(
        factory["id"], "Leader chat", participants=[factory["leader_member_id"]]
    )
    chat = await store.native.create_execution(
        factory["id"],
        "topic",
        topic["id"],
        factory["leader_member_id"],
        1,
        group_id="",
        participant_id=factory["leader_member_id"],
        state="admitting",
    )
    engine.service.limit = 1
    await engine.schedule()
    assert groups.started == []
    await store.native.change_execution(chat["id"], {"state": "idle"})
    engine.service.limit = 2
    await engine.schedule()

    assert await store.jobs.working_count() == 2
    assert (await store.jobs.get_run(r1["id"]))["state"] == "running"
    assert (await store.jobs.get_run(r2["id"]))["state"] == "running"
    assert (await store.jobs.get_run(r3["id"]))["state"] == "queued"
    assert [item[0] for item in groups.started] == [r1["group_id"], r2["group_id"]]
    assert (await store.jobs.get_run(r1["id"]))["session_address"] == {
        "project_id": "project",
        "agent_id": "worker",
        "session_id": f"sess-{r1['group_id']}",
    }


@pytest.mark.parametrize(
    ("answers", "newer_messages", "expected"),
    [
        (["All checks passed."], 0, "All checks passed."),
        (["Staging is ready."], 12, "Staging is ready."),
        ([], 0, ""),
        ([" "], 0, ""),
        (["Initial result", "[SILENT]"], 0, ""),
    ],
    ids=["short-answer", "earlier-page", "missing-run-answer", "blank-answer", "silent-ending"],
)
async def test_normal_completion_without_tool_settles_done_with_summary(
    tmp_path: Path,
    factory_store: FactoryStore,
    answers: list[str],
    newer_messages: int,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(
        factory["id"], name="Build", prompt="Build project", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    engine.service.limit = 1
    await engine.schedule()

    groups.snapshots[run["group_id"]] = [
        *[
            _FakeMessage(role="assistant", content="Earlier result", run_id="previous")
            for _ in range(24)
        ],
        *[_FakeMessage(role="assistant", content=answer, run_id="run-1") for answer in answers],
        *[
            _FakeMessage(role="assistant", content="Later result", run_id="later")
            for _ in range(newer_messages)
        ],
    ]
    inspect = groups.inspect
    locks: list[bool] = []

    async def read(group_id: str, participant: str, query: Json) -> SimpleNamespace:
        locks.append(service.lock.locked())
        return await inspect(group_id, participant, query)

    monkeypatch.setattr(groups, "inspect", read)
    await engine.run_finished(_request_context(run["group_id"], "run-1"), outcome="success")
    assert locks and not any(locks)
    if answers:
        assert len(locks) == 1 + newer_messages // 12
    settled = await store.jobs.get_run(run["id"])
    assert settled["state"] == "done"
    assert settled["summary"] == expected
    assert service.schedule_requests >= 1


async def test_cancellation_wins_during_job_summary_read(
    tmp_path: Path, factory_store: FactoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, store, _, groups, service, factory, _ = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(factory["id"], name="Build", prompt="Build project")
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    await engine.schedule()
    inspect = groups.inspect

    async def read(group_id: str, participant: str, query: Json) -> SimpleNamespace:
        if not service.lock.locked():
            await engine.cancel_run(run["id"])
        return await inspect(group_id, participant, query)

    monkeypatch.setattr(groups, "inspect", read)
    groups.live_runs[run["group_id"]]["run-1"].record.terminal_status = "completed"
    await engine.reconcile()
    assert (await store.jobs.get_run(run["id"]))["state"] == "cancelled"


async def test_completion_after_needs_attention_keeps_state_and_notifies(
    tmp_path: Path, factory_store: FactoryStore
) -> None:
    engine, store, host, _, _, factory, worker = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(
        factory["id"], name="Deploy", prompt="Deploy app", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    engine.service.limit = 1
    await engine.schedule()

    reported = await engine.report(
        _request_context(run["group_id"]),
        {"state": "needs_attention", "question": "Which environment should I deploy to?"},
    )
    assert reported["state"] == "running" and reported["finishing"]
    assert not host.notifications and await engine.attention_count() == 0
    await engine.run_finished(_request_context(run["group_id"], "run-1"), outcome="success")

    settled = await store.jobs.get_run(run["id"])
    assert settled["state"] == "needs_attention"
    assert settled["question"] == "Which environment should I deploy to?"
    assert await engine.attention_count() == 1
    assert host.notifications[-1]["key"] == run["id"]


async def test_reply_run_resumes_needs_attention_and_delivers_to_same_session(
    tmp_path: Path,
    factory_store: FactoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, store, _, groups, _, factory, worker = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(
        factory["id"], name="Deploy", prompt="Deploy app", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    engine.service.limit = 1
    await engine.schedule()
    await engine.report(
        _request_context(run["group_id"]),
        {"state": "needs_attention", "question": "Which environment?", "reason": "waiting_input"},
    )

    await engine.run_finished(_request_context(run["group_id"]), outcome="success")
    receipt = "operator-answer-1"
    resumed = await engine.reply_run(run["id"], "Deploy to staging", attempt=1, request_id=receipt)
    assert resumed["state"] == "queued" and resumed["attempt"] == 2
    assert len(groups.started) == 1
    assert (
        await engine.reply_run(run["id"], "Deploy to staging", attempt=1, request_id=receipt)
        == resumed
    )
    with pytest.raises(FactoryError) as error:
        await engine.reply_run(run["id"], "Change target", attempt=1, request_id=receipt)
    assert error.value.code == "receipt_conflict"
    engine = FactoryJobExecution(engine.service)
    await engine.reconcile()
    released = asyncio.Event()
    groups.live_runs[run["group_id"]]["run-1"].run.wait_settled = released.wait
    start = groups.start
    pending = []

    def capture(coroutine: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        pending.append(task)
        return task

    async def busy_once(*args: Any) -> TemporaryRunAdmission:
        if not released.is_set():
            raise ActiveRunError("waiting for previous Session release")
        return await start(*args)

    with monkeypatch.context() as patch:
        patch.setattr(groups, "start", busy_once)
        patch.setattr(engine.service, "spawn", capture)
        await engine.schedule()
        assert len(groups.started) == 1 and len(pending) == 1
        assert not engine.service.lock.locked()
        released.set()
        await pending[0]
    await engine.run_finished(_request_context(run["group_id"], "run-1"), outcome="error")
    assert (await store.jobs.get_run(run["id"]))["state"] == "running"
    assert resumed["question"] == ""
    assert resumed["reason"] == ""
    assert len(groups.started) == 2
    group_id, participant_id, run_input = groups.started[-1]
    assert group_id == run["group_id"]
    assert participant_id == run["participant_id"]
    assert run_input.kind == "continuation"
    assert "Deploy to staging" in run_input.content
    ctx = _request_context(group_id, "run-2")
    await engine.report(ctx, {"state": "needs_attention", "question": "Which port?"})
    await engine.run_finished(ctx, outcome="success")
    with pytest.raises(FactoryError) as error:
        await engine.reply_run(run["id"], "Staging", attempt=1, request_id="other-window")
    assert error.value.code == "wrong_state"
    assert (await store.jobs.get_run(run["id"]))["question"] == "Which port?"


@pytest.mark.parametrize("state", ["running", "needs_attention", "queued"])
async def test_cancel_run_transitions_cancelled_and_frees_wip(
    tmp_path: Path, factory_store: FactoryStore, state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(
        factory["id"], name="Lint", prompt="Run linter", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    engine.service.limit = 1
    await engine.schedule()

    if state == "running":
        cancelled = await engine.cancel_run(run["id"])
    else:
        context = _request_context(run["group_id"])
        await engine.report(context, {"state": "needs_attention", "question": "Proceed?"})
        await engine.run_finished(context, outcome="success")
        if state == "queued":
            await engine.reply_run(run["id"], "Yes", attempt=1, request_id="answer")
        with monkeypatch.context() as patch:
            patch.setattr(groups, "close_group", AsyncMock(side_effect=OSError))
            with pytest.raises(OSError):
                await engine.cancel_run(run["id"])
        cancelled = await store.jobs.get_run(run["id"])
        attempt = await store.jobs.attempts.get(cancelled)
        assert attempt and attempt["next_check"]
        assert run["id"] in await store.jobs.attempts.due(startup=True)
        monkeypatch.setattr(
            "resources.extensions.factory._job_attempts.utc_now_timestamp",
            lambda: attempt["next_check"],
        )
        tasks = []
        monkeypatch.setattr(service, "spawn", lambda coro: tasks.append(asyncio.create_task(coro)))
        await engine.recheck()
        await asyncio.gather(*tasks)
        assert not await store.jobs.attempts.due(startup=True)
    assert cancelled["state"] == "cancelled"
    assert await store.jobs.working_count() == 0
    assert (run["group_id"], "cancelled") in groups.closed
    assert service.schedule_requests >= 1


async def test_cancel_during_host_admission_preserves_the_cancelled_run(
    tmp_path: Path, factory_store: FactoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from resources.extensions.factory._job_management import FactoryJobManagement

    engine, store, _, groups, service, factory, _ = await _setup(tmp_path, factory_store)
    service.job_execution = engine  # type: ignore[attr-defined]
    management = FactoryJobManagement(service)  # type: ignore[arg-type]
    run = await store.jobs.create_run(factory["id"], origin="manual", prompt="Check build")
    started, release = asyncio.Event(), asyncio.Event()
    original_start = groups.start

    async def blocked_start(*args: Any) -> Any:
        started.set()
        await release.wait()
        return await original_start(*args)

    monkeypatch.setattr(groups, "start", blocked_start)
    # Cancellation during admission spawns a drain that can only close the
    # group after schedule releases the late admission. Wait for both tasks.
    async with asyncio.TaskGroup() as tasks:
        monkeypatch.setattr(service, "spawn", tasks.create_task)
        tasks.create_task(engine.schedule())
        try:
            await started.wait()
            assert not service.lock.locked()
            await management.operation("job_run.cancel", {"run_id": run["id"]})
            assert await store.jobs.working_count() == 1
        finally:
            release.set()
    assert (await store.jobs.get_run(run["id"]))["state"] == "cancelled"
    assert await store.jobs.working_count() == 0
    assert (run["group_id"], "cancelled") in groups.closed
    assert run["group_id"] not in groups.live_runs
    attempt = await store.jobs.attempts.get(run)
    assert attempt and attempt["run_id"] == "run-1" and attempt["phase"] == "settled"


async def test_reconcile_marks_orphaned_running_runs_as_failed(
    tmp_path: Path, factory_store: FactoryStore
) -> None:
    engine, store, host, _, _, factory, worker = await _setup(tmp_path, factory_store)
    job = await store.jobs.create_job(
        factory["id"], name="Index", prompt="Build index", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    await store.jobs.transition_run(run["id"], "running")

    await engine.reconcile()

    reconciled = await store.jobs.get_run(run["id"])
    assert reconciled["state"] == "failed"
    assert reconciled["reason"] == "Interrupted by server restart."
    assert host.notifications
    assert host.notifications[-1]["key"] == run["id"]


async def test_tool_access_overlap_and_reply_run_edge_cases(
    tmp_path: Path, factory_store: FactoryStore
) -> None:
    engine, store, _, groups, _, factory, worker = await _setup(tmp_path, factory_store)
    await store.native.update_factory(
        factory["id"],
        {"config": {"allowed_tools": ["read_file", "bash"]}},
        actor="user",
        expected_revision=factory["revision"],
    )
    await store.native.update_member(
        worker["id"],
        {"config": {"denied_tools": ["bash"]}},
        actor="user",
        expected_revision=worker["revision"],
    )
    job = await store.jobs.create_job(
        factory["id"], name="Overlap", prompt="Check files", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")

    # Resuming a failed run with no session_address sends initial + reply and clears finished_at.
    failed = await store.jobs.transition_run(run["id"], "failed", reason="Earlier crash")
    assert failed["finished_at"] is not None

    resumed = await engine.reply_run(
        run["id"], "Retry with clean state", attempt=1, request_id="retry"
    )
    assert resumed["state"] == "queued"
    await engine.schedule()
    assert resumed["finished_at"] is None
    access = groups.bindings[run["group_id"]]["worker"].config["tool_access"]
    assert "bash" not in access["allowed"]
    assert "factory" in access["denied"]
    _, _, run_input = groups.started[-1]
    assert run_input.kind == "initial"
    assert "Check files" in run_input.content
    assert "Retry with clean state" in run_input.content

    # Stale run_finished is ignored when run_id doesn't match _active_run_ids.
    await engine.run_finished(_request_context(run["group_id"], "stale-run-id"), outcome="error")
    assert (await store.jobs.get_run(run["id"]))["state"] == "running"

    await engine.run_finished(_request_context(run["group_id"], "run-1"), outcome="error")

    # An upgraded worker retains the same effective private grants and can
    # still receive a reply without inheriting either new private Tool.
    config = groups.bindings[run["group_id"]]["worker"].config
    config.pop("private_tools")
    access["denied"] = [
        name for name in access["denied"] if name not in {"factory_assignments", "factory_board"}
    ]
    # The host commits this continuation, but the reply to its caller is lost.
    start = groups.start

    async def lost_response(
        handle: Any, participant_id: str, run_input: TemporaryRunInput
    ) -> TemporaryRunAdmission:
        await start(handle, participant_id, run_input)
        raise RuntimeError("transport lost")

    groups.start = lost_response  # type: ignore[method-assign]
    await engine.reply_run(run["id"], "Go ahead", attempt=2, request_id="retry-2")
    await engine.schedule()
    assert len(groups.started) == 2
    groups.start = start  # type: ignore[method-assign]
    await FactoryJobExecution(engine.service).reconcile()
    current = await store.jobs.get_run(run["id"])
    attempt = await store.jobs.attempts.get(current)
    assert attempt and attempt["current_run_id"] == "run-2"
    assert len(groups.started) == 2


@pytest.mark.parametrize("caller_cancelled", [False, True])
async def test_management_cancel_closes_group_outside_the_state_lock(
    tmp_path: Path,
    factory_store: FactoryStore,
    caller_cancelled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from resources.extensions.factory._job_management import FactoryJobManagement

    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    service.job_execution = engine  # type: ignore[attr-defined]
    service.job_triggers = SimpleNamespace()  # type: ignore[attr-defined]
    management = FactoryJobManagement(service)  # type: ignore[arg-type]

    job = await store.jobs.create_job(
        factory["id"], name="Deadlock Check", prompt="Long task", agent_member_id=worker["id"]
    )
    run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    engine.service.limit = 1
    await engine.schedule()

    # Simulate host close_group synchronously invoking run_finished (which acquires service.lock).
    original_close = groups.close_group
    closed = asyncio.Event()

    async def draining_close(group_id: str, reason: str = "extension") -> Json:
        await engine.run_finished(_request_context(group_id, "run-1"), outcome="cancelled")
        result = await original_close(group_id, reason)
        closed.set()
        return result

    monkeypatch.setattr(groups, "close_group", draining_close)
    committed, release = asyncio.Event(), asyncio.Event()
    original_publish = engine.publish_run

    async def wait_to_publish(updated: Json, *, notify_attention: bool = False) -> None:
        committed.set()
        await release.wait()
        await original_publish(updated, notify_attention=notify_attention)

    if caller_cancelled:
        monkeypatch.setattr(engine, "publish_run", wait_to_publish)
    operation = asyncio.create_task(management.operation("job_run.cancel", {"run_id": run["id"]}))
    try:
        async with asyncio.timeout(2):
            if caller_cancelled:
                await committed.wait()
                operation.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            else:
                result = await operation
                assert result is not None and result["run"]["state"] == "cancelled"
            await closed.wait()
    finally:
        release.set()
        await asyncio.gather(operation, return_exceptions=True)
    assert (await store.jobs.get_run(run["id"]))["state"] == "cancelled"
    assert (run["group_id"], "cancelled") in groups.closed


async def test_schedule_default_unlimited_and_dismiss_clears_badge(
    tmp_path: Path, factory_store: FactoryStore
) -> None:
    engine, store, _, _groups, _, factory, worker = await _setup(tmp_path, factory_store)
    # Unlimited WIP still serializes writers in the same Project.
    job = await store.jobs.create_job(
        factory["id"], name="Parallel", prompt="Do work", agent_member_id=worker["id"]
    )
    r1 = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    r2 = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    r3 = await store.jobs.create_run(factory["id"], job["id"], origin="manual")

    engine.service.limit = None
    await engine.schedule()
    assert (await store.jobs.get_run(r1["id"]))["state"] == "running"
    assert (await store.jobs.get_run(r2["id"]))["state"] == "queued"
    assert (await store.jobs.get_run(r3["id"]))["state"] == "queued"

    # Dismissing a failed run clears it from attention_count.
    await engine.run_finished(_request_context(r1["group_id"]), "error")
    await engine.schedule()
    assert (await store.jobs.get_run(r2["id"]))["state"] == "running"
    assert (await store.jobs.get_run(r3["id"]))["state"] == "queued"
    assert await engine.attention_count() == 1
    await store.jobs.acknowledge_run(r1["id"])
    assert await engine.attention_count() == 0


@pytest.mark.parametrize(
    ("terminal", "restart", "expected"),
    [
        ("completed", True, "done"),
        ("failed", True, "failed"),
        ("cancelled", False, "cancelled"),
        ("completed", False, "done"),
    ],
)
async def test_missing_callback_settles_recorded_outcome_and_releases_capacity(
    tmp_path: Path,
    factory_store: FactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
    restart: bool,
    expected: str,
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    service.limit = 1
    job = await store.jobs.create_job(
        factory["id"],
        name="Review",
        prompt="Audit",
        activate_leader=True,
        agent_member_id=worker["id"],
    )
    first = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    await store.jobs.update_job(job["id"], activate_leader=False)
    second = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    await store.jobs.delete_job(job["id"])
    await engine.schedule()
    ctx = _request_context(first["group_id"])
    await engine.report(ctx, {"state": "done", "summary": "Workspace audited."})
    with pytest.raises(FactoryError):
        await engine.before_request(ctx)
    assert await engine.before_tool_call(ctx, tool_name="read", tool_call_id="after")
    await engine.schedule()
    assert len(groups.started) == 1 and await store.jobs.working_count() == 1
    record = groups.live_runs[first["group_id"]]["run-1"]
    record.record.terminal_status = terminal
    record.run = None
    if restart:
        engine = FactoryJobExecution(service)
        await engine.reconcile()
    else:
        await engine.recheck()
        assert (await store.jobs.get_run(first["id"]))["state"] == "running"
        monkeypatch.setattr(
            "resources.extensions.factory._job_attempts.utc_now_timestamp",
            lambda: "2099-01-01T00:00:00.000000Z",
        )
        await engine.recheck()
    await engine.run_finished(ctx, outcome="success")
    await engine.reconcile()
    settled = await store.jobs.get_run(first["id"])
    assert settled["state"] == expected and not settled["finishing"]
    assert settled["summary"] == ("Workspace audited." if expected == "done" else "")
    reviews = await store.database.read_async(
        lambda conn: [
            row[0] for row in conn.execute("SELECT job_run_id FROM factory_returns WHERE review=1")
        ]
    )
    assert reviews == ([first["id"]] if expected == "done" else [])
    await engine.schedule()
    assert len(groups.started) == 2 and groups.started[-1][0] == second["group_id"]


async def test_restart_after_host_admission_preserves_exact_input_and_epoch(
    tmp_path: Path, factory_store: FactoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    first = await store.jobs.create_run(
        factory["id"],
        origin="manual",
        prompt="Build",
        member_id=worker["id"],
    )
    start = groups.start

    async def lost_response(*arguments: Any) -> None:
        await start(*arguments)
        raise OSError("lost response")

    with monkeypatch.context() as patch:
        patch.setattr(groups, "start", lost_response)
        await engine.schedule()
    recorded = groups.live_runs[first["group_id"]]["run-1"]
    recorded.record.terminal_status = "completed"
    recorded.run = None
    groups.open_epochs[first["group_id"]] = "next-epoch"
    groups.snapshots[first["group_id"]] = [_FakeMessage("assistant", "Built.")]
    await FactoryJobExecution(service).reconcile()
    await FactoryJobExecution(service).reconcile()
    current = await store.jobs.get_run(first["id"])
    assert current["state"] == "done" and current["summary"] == "Built."
    assert len(groups.started) == 1


async def test_descendants_keep_wip_until_root_continuation(
    tmp_path: Path,
    factory_store: FactoryStore,
) -> None:
    engine, store, _, groups, _, factory, worker = await _setup(tmp_path, factory_store)
    first = await store.jobs.create_run(
        factory["id"],
        origin="manual",
        prompt="Build",
        member_id=worker["id"],
    )
    await engine.schedule()
    group_id = first["group_id"]
    groups.descendants = True
    await engine.run_finished(_request_context(group_id), "success")
    child = _request_context(group_id, "child")
    child.session_id = "child-session"
    await engine.before_request(child)
    await engine.run_finished(child, "success")
    assert await store.jobs.working_count() == 1
    handle = await groups.open_group(group_id)
    await groups.start(handle, "worker", TemporaryRunInput("continuation", "Completed", "child"))
    root = _request_context(group_id, "run-2")
    root.binding = SimpleNamespace(
        group_id=group_id, address=groups.bindings[group_id]["worker"].address
    )
    await engine.before_request(root)
    groups.descendants = False
    await engine.run_finished(_request_context(group_id), "success")
    assert await store.jobs.working_count() == 1
    groups.snapshots[group_id] = [_FakeMessage("assistant", "Passed.", run_id="run-2")]
    await engine.run_finished(root, "success")
    current = await store.jobs.get_run(first["id"])
    attempt = await store.jobs.attempts.get(current)
    assert attempt and attempt["run_id"] == "run-1" and attempt["current_run_id"] == "run-2"
    assert current["summary"] == "Passed." and await store.jobs.working_count() == 0


async def test_paused_assignment_keeps_reply_and_recovery_honors_stop_before_cleanup(
    tmp_path: Path,
    factory_store: FactoryStore,
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    assignment = await store.assignments.create(
        factory["id"],
        origin="manual",
        scope="operator",
        request_id="first",
        brief="Audit",
    )
    job = await store.jobs.create_job(
        factory["id"],
        name="Check",
        prompt="Check",
        activate_leader=True,
        agent_member_id=worker["id"],
    )
    run = await store.jobs.create_run(
        factory["id"], job["id"], origin="leader", assignment_id=assignment["id"]
    )
    await engine.schedule()
    callback = _request_context(run["group_id"])
    await engine.report(callback, {"state": "failed", "reason": "Missing input"})
    await engine.run_finished(callback, "success")
    queued = await engine.reply_run(run["id"], "Add context", attempt=1, request_id="once")
    await store.jobs.attempts.reserve(queued)
    async with service.lock:
        paused = await store.assignments.change_state(
            assignment["id"], "pause", assignment["revision"]
        )
        await engine.pause_assignment(assignment["id"])
    await engine.schedule()
    assert await store.jobs.working_count() == 0
    assert (await store.jobs.get_run(run["id"]))["state"] == "queued"
    resumed = await store.assignments.change_state(assignment["id"], "resume", paused["revision"])
    await engine.schedule()
    assert "Add context" in groups.started[-1][-1].content
    assert len(groups.started) == 2
    await engine.run_finished(_request_context(run["group_id"], "run-2"), "success")
    linked = await store.jobs.create_run(
        factory["id"], job["id"], origin="leader", assignment_id=assignment["id"]
    )
    await store.assignments.change_state(assignment["id"], "stop", resumed["revision"])
    await FactoryJobExecution(service).reconcile()
    assert (await store.jobs.get_run(linked["id"]))["state"] == "cancelled"
    assert not await store.database.read_async(
        lambda c: c.execute(
            "SELECT id FROM factory_returns WHERE review=1 OR state='pending'"
        ).fetchall()
    )


@pytest.mark.parametrize("when", ["active", "waiting", "queued"])
async def test_job_session_rejects_changed_access_before_reuse_or_further_work(
    tmp_path: Path, factory_store: FactoryStore, when: str
) -> None:
    engine, store, _, groups, service, factory, worker = await _setup(tmp_path, factory_store)
    run = await store.jobs.create_run(
        factory["id"], origin="manual", prompt="Check", member_id=worker["id"]
    )
    await engine.schedule()
    ctx = _request_context(run["group_id"])
    if when != "active":
        await engine.report(ctx, {"state": "needs_attention", "question": "Target?"})
        await engine.run_finished(ctx, "success")
    if when == "queued":
        await engine.reply_run(run["id"], "Staging", attempt=1, request_id="answer")
    if when == "waiting":
        await store.native.update_member(worker["id"], {"config": {"allowed_skills": []}})
    else:
        await store.native.update_factory(
            factory["id"], {"config": {"permission_ceiling_profile": "restricted"}}
        )
    if when == "active":
        with pytest.raises(FactoryError, match="new Job Run"):
            await engine.before_model_request(ctx)
        refusal = await engine.before_tool_call(ctx, tool_name="read", tool_call_id="after")
        assert refusal and "new Job Run" in refusal
        with pytest.raises(FactoryError, match="new Job Run"):
            await engine.report(ctx, {"state": "done"})
        await engine.run_finished(ctx, "error")
    elif when == "waiting":
        with pytest.raises(FactoryError, match="new Job Run"):
            await engine.reply_run(run["id"], "Staging", attempt=1, request_id="answer")
    else:
        engine = FactoryJobExecution(service)
        await engine.reconcile()
        await engine.schedule()
    final = await store.jobs.get_run(run["id"])
    assert len(groups.started) == 1
    if when == "waiting":
        assert final["state"] == "needs_attention" and final["question"] == "Target?"
    else:
        assert final["state"] == "failed" and "new Job Run" in final["reason"]
