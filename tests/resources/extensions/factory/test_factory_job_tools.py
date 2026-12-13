"""Tests for Simplified Factory Jobs agent texts and private session Tools."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.agents.temporary import TemporaryAgentRegistry
from core.runs import RunExecutionOwner
from resources.extensions.factory._job_agent_text import (
    JOB_PRIVATE_TOOLS,
    JOB_STATUS_TOOL_NAME,
    LEADER_JOBS_TOOL_NAME,
    build_job_run_instructions,
    build_job_run_message,
    format_leader_jobs_context,
)
from resources.extensions.factory._job_tools import FactoryJobTools
from resources.extensions.factory._job_triggers import FactoryJobTriggers
from resources.extensions.factory._native_binding import session_config
from resources.extensions.factory.store import FactoryError, FactoryStore
from tests.resources.extensions.factory.factory_test_support import build_factory

type Json = dict[str, Any]


async def _setup_factory_and_tools(tmp_path: Path, factory_store: FactoryStore):
    harness = await build_factory(tmp_path, factory_store)
    harness.service.job_triggers = FactoryJobTriggers(harness.service)  # type: ignore[attr-defined]
    harness.host.identity_agents = SimpleNamespace(  # type: ignore[attr-defined]
        profiles=AsyncMock(
            return_value={"leader": {"incarnation": "p1"}, "worker": {"incarnation": "p2"}}
        )
    )
    native = factory_store.native
    factory = await native.create_factory(
        "project",
        name="Alpha Factory",
        remit="Ship clean code.",
        leader_agent_id="leader",
        leader_agent_proof="p1",
    )
    worker = await native.add_member(
        factory["id"], "worker", name="Builder", role="builder", agent_proof="p2"
    )
    leader_member = await native.get_member(factory["leader_member_id"])
    topic = await native.create_topic(
        factory["id"],
        "Leader chat",
        participants=[factory["leader_member_id"], worker["id"]],
    )
    leader_exec = await native.create_execution(
        factory["id"],
        "topic",
        topic["id"],
        factory["leader_member_id"],
        1,
        group_id="",
        participant_id=factory["leader_member_id"],
    )
    leader_group = f"native.{leader_exec['id']}"
    await native.change_execution(
        leader_exec["id"],
        {
            "group_id": leader_group,
            "state": "running",
            "runtime": {
                "member_revision": leader_member["revision"],
                "factory_revision": factory["revision"],
                "group_epoch": "1",
                "generation_id": "gen-1",
                "run_id": "run-leader",
                "address": {"agent_id": "leader", "session_id": "sess-leader"},
            },
        },
    )
    worker_exec = await native.create_execution(
        factory["id"],
        "topic",
        topic["id"],
        worker["id"],
        1,
        group_id="",
        participant_id=worker["id"],
    )
    worker_group = f"native.{worker_exec['id']}"
    await native.change_execution(
        worker_exec["id"],
        {
            "group_id": worker_group,
            "state": "running",
            "runtime": {
                "member_revision": worker["revision"],
                "factory_revision": factory["revision"],
                "group_epoch": "1",
                "generation_id": "gen-1",
                "run_id": "run-worker",
                "address": {"agent_id": "worker", "session_id": "sess-worker"},
            },
        },
    )
    tools = FactoryJobTools(harness.service)
    return harness, tools, factory, worker, leader_group, worker_group, []


def _owner(group_id: str, participant_id: str = "worker") -> RunExecutionOwner:
    return RunExecutionOwner(
        extension="factory",
        group_id=group_id,
        participant_id=participant_id,
        generation_id="gen-1",
        epoch="1",
    )


def _job_context(harness: Any, group_id: str, *, turn_ends: list[str] | None = None):
    ctx = harness.context(
        tool_name=JOB_STATUS_TOOL_NAME,
        session_tool_grants=(JOB_STATUS_TOOL_NAME,),
        execution_owner=_owner(group_id),
        agent_id="leader",
    )
    if turn_ends is not None:
        ctx = harness.context(
            tool_name=JOB_STATUS_TOOL_NAME,
            session_tool_grants=(JOB_STATUS_TOOL_NAME,),
            execution_owner=_owner(group_id),
            agent_id="leader",
            request_turn_end_hook=lambda call_id: turn_ends.append(call_id),
        )
    return ctx


@pytest.mark.asyncio
async def test_factory_job_status_transitions_and_refusals(
    factory_store: FactoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (
        harness,
        tools,
        factory,
        _worker,
        leader_group,
        _worker_group,
        reported,
    ) = await _setup_factory_and_tools(tmp_path, factory_store)
    jobs_store = factory_store.jobs
    job = await jobs_store.create_job(factory["id"], name="Nightly check", prompt="Run pytest")

    monkeypatch.setattr(harness.service, "request_schedule", lambda: None)
    bindings: dict[str, Any] = {}
    harness.host.temporary_agents = SimpleNamespace(
        has_descendants=lambda *args: False,
        list=AsyncMock(side_effect=lambda group_id, **kwargs: [bindings[group_id]]),
    )

    async def admit(run: Json) -> None:
        reserved, _ = await jobs_store.attempts.reserve(run)
        config = session_config(
            await harness.service.project(factory["project_id"]),
            factory,
            await factory_store.native.get_member(run["member_id"]),
            participant=None,
            topic=None,
            jobs_context="",
            job_run=reserved,
        )
        bindings[run["group_id"]] = SimpleNamespace(
            participant_id=run["participant_id"],
            address=SimpleNamespace(agent_id="leader"),
            generation_id="gen-1",
            config={
                **TemporaryAgentRegistry._config_values(config),
                "working_project_id": factory["project_id"],
            },
        )
        await jobs_store.attempts.bind(
            reserved, {"agent_id": "leader", "session_id": "source-session"}, "gen-1", "1"
        )
        await jobs_store.attempts.admitted(reserved, "source-run")

    async def finish(run: Json, context: Any) -> Json:
        callback = SimpleNamespace(
            binding=SimpleNamespace(group_id=run["group_id"]),
            execution_owner=context.execution_owner,
            run_id=context.run_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
        )
        await harness.service.job_execution.run_finished(callback, "success")
        return await jobs_store.get_run(run["id"])

    # Non-job binding is refused cleanly.
    non_job = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        harness.context(tool_name=JOB_STATUS_TOOL_NAME),
        {"status": "done"},
    )
    assert non_job["ok"] is False
    assert non_job["error"]["code"] == "job_run_required"

    native_binding = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        _job_context(harness, leader_group),
        {"status": "done"},
    )
    assert native_binding["ok"] is False
    assert native_binding["error"]["code"] == "job_run_required"

    # needs_attention requires question.
    run1 = await jobs_store.create_run(factory["id"], job["id"], origin="manual")
    queued = await harness.call(
        {"status": "done"}, context=_job_context(harness, run1["group_id"], turn_ends=[])
    )
    assert queued["error"]["code"] == "job_run_inactive"
    assert (await jobs_store.get_run(run1["id"]))["state"] == "queued"
    await admit(run1)
    missing_q = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        _job_context(harness, run1["group_id"]),
        {"status": "needs_attention"},
    )
    assert missing_q["ok"] is False
    assert missing_q["error"]["code"] == "invalid_arguments"

    turn_ends: list[str] = []
    ctx1 = _job_context(harness, run1["group_id"], turn_ends=turn_ends)
    attn = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        ctx1,
        {
            "status": "needs_attention",
            "question": "Approve deployment to staging?",
            "summary": "Tests passed; awaiting approval.",
        },
    )
    assert attn["ok"] is True
    assert attn["data"]["run"]["finishing"]
    assert attn["data"]["run"]["state"] == "running"
    assert not harness.host.notifications
    premature = await harness.call({"status": "done"}, context=ctx1)
    assert premature["error"]["code"] == "job_run_inactive"
    waiting = await finish(run1, ctx1)
    assert waiting["state"] == "needs_attention"
    assert waiting["question"] == "Approve deployment to staging?"
    assert waiting["summary"] == "Tests passed; awaiting approval."
    assert ctx1._turn_end_requested is True
    assert any(n["key"] == run1["id"] for n in harness.host.notifications)
    stale = await harness.call({"status": "done"}, context=ctx1)
    assert stale["error"]["code"] == "job_run_inactive"
    assert (await jobs_store.get_run(run1["id"]))["state"] == "needs_attention"

    # failed requires reason.
    run2 = await jobs_store.create_run(factory["id"], job["id"], origin="manual")
    await admit(run2)
    missing_r = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        _job_context(harness, run2["group_id"]),
        {"status": "failed"},
    )
    assert missing_r["ok"] is False
    assert missing_r["error"]["code"] == "invalid_arguments"
    conflicting = await harness.call(
        {"status": "failed", "reason": "offline", "question": "Approve?"},
        context=_job_context(harness, run2["group_id"], turn_ends=[]),
    )
    assert conflicting["error"]["code"] == "invalid_arguments"
    assert (await jobs_store.get_run(run2["id"]))["state"] == "running"

    ctx2 = _job_context(harness, run2["group_id"], turn_ends=turn_ends)
    failed = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        ctx2,
        {"status": "failed", "reason": "Database migration failed."},
    )
    assert failed["ok"] is True
    final = await finish(run2, ctx2)
    assert final["state"] == "failed"
    assert final["reason"] == "Database migration failed."
    assert ctx2._turn_end_requested is True
    assert any(
        n["key"] == run2["id"] and "Database migration failed." in n["body"]
        for n in harness.host.notifications
    )

    # done with summary.
    run3 = await jobs_store.create_run(factory["id"], job["id"], origin="manual")
    await admit(run3)
    ctx3 = _job_context(harness, run3["group_id"], turn_ends=turn_ends)
    done = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        ctx3,
        {"status": "done", "summary": "All 42 tests passed."},
    )
    assert done["ok"] is True
    final = await finish(run3, ctx3)
    assert final["state"] == "done"
    assert final["summary"] == "All 42 tests passed."
    assert ctx3._turn_end_requested is True

    # Already finished run is refused.
    again = await tools.handle(
        JOB_STATUS_TOOL_NAME,
        _job_context(harness, run3["group_id"]),
        {"status": "done"},
    )
    assert again["ok"] is False
    assert again["error"]["code"] == "job_run_finished"


@pytest.mark.asyncio
async def test_factory_jobs_crud_trigger_and_non_leader_refusal(
    factory_store: FactoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (
        harness,
        tools,
        _factory,
        worker,
        leader_group,
        worker_group,
        _reported,
    ) = await _setup_factory_and_tools(tmp_path, factory_store)
    schedule_calls = 0

    def _request_schedule() -> None:
        nonlocal schedule_calls
        schedule_calls += 1

    monkeypatch.setattr(harness.service, "request_schedule", _request_schedule)

    leader_ctx = harness.context(
        tool_name=LEADER_JOBS_TOOL_NAME,
        session_tool_grants=(LEADER_JOBS_TOOL_NAME,),
        execution_owner=_owner(leader_group, _factory["leader_member_id"]),
        agent_id="leader",
        session_id="sess-leader",
        run_id="run-leader",
        request_turn_end_hook=lambda call_id: None,
    )
    worker_ctx = harness.context(
        tool_name=LEADER_JOBS_TOOL_NAME,
        execution_owner=_owner(worker_group, worker["id"]),
        agent_id="worker",
        session_id="sess-worker",
        run_id="run-worker",
    )

    # Non-leader and unbound callers are refused.
    refused_worker = await tools.handle(LEADER_JOBS_TOOL_NAME, worker_ctx, {"action": "list"})
    assert refused_worker["ok"] is False
    assert refused_worker["error"]["code"] == "leader_required"

    refused_unbound = await tools.handle(
        LEADER_JOBS_TOOL_NAME, harness.context(tool_name=LEADER_JOBS_TOOL_NAME), {"action": "list"}
    )
    assert refused_unbound["ok"] is False
    assert refused_unbound["error"]["code"] == "leader_required"

    # Invalid schedule trigger is rejected without persisting.
    bad_create = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {
            "action": "create",
            "name": "Bad cron",
            "prompt": "Check",
            "triggers": [{"type": "schedule", "schedule": "bad-cron", "enabled": True}],
        },
    )
    assert bad_create["ok"] is False
    assert bad_create["error"]["code"] == "invalid_schedule"
    assert await factory_store.jobs.list_jobs(_factory["id"]) == []

    # Create job with valid schedule trigger.
    created = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {
            "action": "create",
            "name": "Nightly Audit",
            "activate_leader": True,
            "prompt": "Audit dependencies.",
            "description": "When asked to audit deps",
            "triggers": [{"type": "schedule", "schedule": "0 9 * * *", "title": "Daily"}],
        },
    )
    assert created["ok"] is True
    job = created["data"]["job"]
    assert job["name"] == "Nightly Audit"
    assert len(harness.host.triggers.list()) == 1

    # List and get by id & name.
    listed = await tools.handle(LEADER_JOBS_TOOL_NAME, leader_ctx, {"action": "list"})
    assert listed["ok"] is True
    assert len(listed["data"]["jobs"]) == 1

    by_id = await tools.handle(
        LEADER_JOBS_TOOL_NAME, leader_ctx, {"action": "get", "job_id": job["id"]}
    )
    assert by_id["ok"] is True
    assert by_id["data"]["job"]["id"] == job["id"]

    by_name = await tools.handle(
        LEADER_JOBS_TOOL_NAME, leader_ctx, {"action": "get", "name": "Nightly Audit"}
    )
    assert by_name["ok"] is True
    assert by_name["data"]["job"]["id"] == job["id"]
    for action in ("delete", "trigger", "runs"):
        refused = await harness.call(
            {"action": action, "job_id": job["id"], "name": "Different job"}, context=leader_ctx
        )
        assert refused["error"]["code"] == "invalid_arguments"
    conflicting_assignee = await harness.call(
        {
            "action": "trigger",
            "job_id": job["id"],
            "member_id": "builder",
            "agent_member_id": _factory["leader_member_id"],
        },
        context=leader_ctx,
    )
    assert conflicting_assignee["error"]["code"] == "invalid_arguments"
    wrong_switch = await harness.call(
        {"action": "trigger", "job_id": job["id"], "activate_leader": False}, context=leader_ctx
    )
    assert wrong_switch["error"]["code"] == "invalid_arguments"
    assert await factory_store.jobs.list_runs(_factory["id"]) == []
    conflicting_trigger = await harness.call(
        {
            "action": "update",
            "job_id": job["id"],
            "triggers": [{"type": "webhook", "schedule": "0 9 * * *"}],
        },
        context=leader_ctx,
    )
    assert conflicting_trigger["error"]["code"] == "invalid_schedule"
    assert (await factory_store.jobs.get_job(job["id"]))["revision"] == job["revision"]

    # Update job.
    updated = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {"action": "update", "job_id": job["id"], "description": "Updated description"},
    )
    assert updated["ok"] is True
    assert updated["data"]["job"]["description"] == "Updated description"

    # Trigger by id with default member, and by name with member role override.
    trig1 = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {"action": "trigger", "job_id": job["id"], "input_note": "Focus on auth."},
    )
    assert trig1["ok"] is True
    assert trig1["data"]["run"]["origin"] == "leader"
    assert trig1["data"]["run"]["activate_leader"] and leader_ctx._turn_end_requested
    assert trig1["data"]["run"]["input_note"] == "Focus on auth."
    assert trig1["data"]["run"]["member_id"] == _factory["leader_member_id"]

    trig2 = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {"action": "trigger", "name": "Nightly Audit", "member_id": "builder"},
    )
    assert trig2["ok"] is True
    assert trig2["data"]["run"]["member_id"] == worker["id"]
    assert schedule_calls == 2

    # List runs bounded by limit.
    runs = await tools.handle(
        LEADER_JOBS_TOOL_NAME,
        leader_ctx,
        {"action": "runs", "job_id": job["id"], "limit": 1},
    )
    assert runs["ok"] is True
    assert len(runs["data"]["runs"]) == 1
    run_id = trig2["data"]["run"]["id"]
    wrong_job = await harness.call(
        {"action": "cancel", "run_id": run_id, "job_id": "another-job"}, context=leader_ctx
    )
    assert wrong_job["error"]["code"] == "invalid_arguments"
    assert (await factory_store.jobs.get_run(run_id))["state"] == "queued"
    await factory_store.jobs.transition_run(run_id, "done")
    final = await harness.call({"action": "cancel", "run_id": run_id}, context=leader_ctx)
    assert final["data"]["run"]["state"] == "done" and "done" in final["data"]["text"]

    # Delete job and sync triggers.
    deleted = await tools.handle(
        LEADER_JOBS_TOOL_NAME, leader_ctx, {"action": "delete", "job_id": job["id"]}
    )
    assert deleted["ok"] is True
    assert deleted["data"]["deleted_job_id"] == job["id"]
    assert harness.host.triggers.list() == []
    previous = await harness.call({"action": "runs", "job_id": job["id"]}, context=leader_ctx)
    assert {entry["id"] for entry in previous["data"]["runs"]} == {
        trig1["data"]["run"]["id"],
        run_id,
    }
    assigned = await harness.call(
        {
            "action": "create",
            "name": "Checks",
            "prompt": "Check the build.",
            "member_id": "builder",
        },
        context=leader_ctx,
    )
    assert assigned["data"]["job"]["agent_member_id"] == worker["id"]
    override = await harness.call(
        {
            "action": "trigger",
            "job_id": assigned["data"]["job"]["id"],
            "agent_member_id": _factory["leader_member_id"],
        },
        context=leader_ctx,
    )
    assert override["data"]["run"]["member_id"] == _factory["leader_member_id"]


@pytest.mark.asyncio
async def test_settings_and_member_edits_preserve_selected_scope_and_configuration(
    tmp_path: Path,
    factory_store: FactoryStore,
) -> None:
    harness, _, factory, worker, group, _, _ = await _setup_factory_and_tools(
        tmp_path, factory_store
    )
    settings = harness.context(
        tool_name="factory_settings",
        session_tool_grants=("factory_settings",),
        execution_owner=_owner(group, factory["leader_member_id"]),
        agent_id="leader",
        session_id="sess-leader",
        run_id="run-leader",
        request_turn_end_hook=lambda call_id: None,
    )
    viewed = await harness.call({"action": "get", "id": factory["id"]}, context=settings)
    assert viewed["data"]["factory"]["id"] == factory["id"]
    for fields, code in (
        ({"id": "other", "name": "New"}, "outside_factory"),
        ({"name": "New", "expected_revision": factory["revision"] + 1}, "revision_conflict"),
        ({"name": "New", "state": "paused"}, "operator_boundary"),
    ):
        refused = await harness.call({"action": "update", **fields}, context=settings)
        assert refused["error"]["code"] == code
    assert (await factory_store.native.get_factory(factory["id"]))["revision"] == factory[
        "revision"
    ]

    members = replace(
        settings, tool_name="factory_members", session_tool_grants=("factory_members",)
    )
    for fields, code in (
        ({"action": "create", "name": "Existing", "agent_id": "worker"}, "invalid_arguments"),
        ({"action": "create", "name": "New", "model": "test/worker"}, "agent_settings"),
        ({"action": "update", "id": worker["id"], "thinking_effort": "low"}, "agent_settings"),
        ({"action": "retire", "id": worker["id"], "allowed_tools": []}, "invalid_arguments"),
        ({"action": "update", "id": worker["id"], "capacity": 3}, "invalid_field"),
        (
            {"action": "retire", "id": worker["id"], "expected_revision": worker["revision"] + 1},
            "revision_conflict",
        ),
        (
            {
                "action": "update",
                "id": worker["id"],
                "allowed_tools": [],
                "clear_fields": ["allowed_tools"],
            },
            "invalid_field",
        ),
    ):
        refused = await harness.call(fields, context=members)
        assert refused["error"]["code"] == code
    assert (await factory_store.native.get_member(worker["id"]))["revision"] == worker["revision"]
    assert len(await factory_store.native.list_members(factory["id"])) == 2


def test_job_agent_text_helpers() -> None:
    assert set(JOB_PRIVATE_TOOLS) == {JOB_STATUS_TOOL_NAME, LEADER_JOBS_TOOL_NAME}
    assert format_leader_jobs_context([]) == ""

    catalog = format_leader_jobs_context(
        [
            {
                "id": "fjob_1",
                "name": "Deploy Check",
                "description": "Verify staging health.",
                "enabled": True,
                "agent_member_id": "",
                "triggers": [{"type": "schedule", "schedule": "0 * * * *", "enabled": True}],
            },
            {
                "id": "fjob_2",
                "name": "PR Triage",
                "description": "",
                "enabled": False,
                "agent_member_id": "mem_2",
                "triggers": [],
            },
        ]
    )
    assert "Deploy Check (id: fjob_1)" in catalog
    assert "Leader (default)" in catalog
    assert "schedule (0 * * * *)" in catalog
    assert "Verify staging health." in catalog
    assert "PR Triage (id: fjob_2 [disabled])" in catalog
    assert "mem_2" in catalog
    assert "manual only" in catalog

    instructions = build_job_run_instructions(
        {"id": "fac_1", "name": "Alpha", "remit": "Build quality software."},
        {"id": "mem_1", "name": "Worker", "role": "engineer", "instructions": "Run tests."},
        {"id": "jrun_1"},
    )
    assert "Alpha" in instructions
    assert "Build quality software." in instructions
    assert "factory_job_status" in instructions

    message = build_job_run_message(
        {
            "job_name": "PR Triage",
            "prompt": "Check open PRs.",
            "input_note": "Prioritize security.",
            "trigger_event": {"event": "pull_request", "action": "opened"},
        }
    )
    assert "Job: PR Triage" in message
    assert "Check open PRs." in message
    assert "Prioritize security." in message
    assert "pull_request" in message


@pytest.mark.asyncio
async def test_assignment_leaders_only_see_and_resume_their_own_jobs(
    factory_store: FactoryStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _, factory, _, _, _, _ = await _setup_factory_and_tools(tmp_path, factory_store)
    monkeypatch.setattr(harness.service, "request_schedule", lambda: None)
    store = factory_store
    leader = await store.native.get_member(factory["leader_member_id"])

    async def open_assignment(request_id: str) -> tuple[Json, Any]:
        assignment = await store.assignments.create(
            factory["id"],
            origin="manual",
            scope="operator",
            request_id=request_id,
            brief="Check",
        )
        participant = assignment["leader_participant_id"]
        execution = await store.native.create_execution(
            factory["id"],
            "participant",
            participant,
            leader["id"],
            1,
            group_id="",
            participant_id=participant,
            state="running",
            runtime={
                "member_revision": leader["revision"],
                "factory_revision": factory["revision"],
                "group_epoch": "1",
                "generation_id": "gen-1",
                "run_id": request_id,
                "address": {"agent_id": "leader", "session_id": request_id},
            },
        )
        return assignment, harness.context(
            tool_name=LEADER_JOBS_TOOL_NAME,
            session_tool_grants=(LEADER_JOBS_TOOL_NAME,),
            execution_owner=_owner(execution["group_id"], participant),
            agent_id="leader",
            session_id=request_id,
            run_id=request_id,
            request_turn_end_hook=lambda call_id: None,
        )

    primary, leader_a = await open_assignment("first")
    _, leader_b = await open_assignment("second")
    job = await store.jobs.create_job(
        factory["id"], name="Check", prompt="Check", activate_leader=True
    )
    trigger = {"action": "trigger", "job_id": job["id"]}
    triggered = await harness.call(trigger, context=leader_a)
    run = triggered["data"]["run"]
    assert run["assignment_id"] == primary["id"] and run["member_id"] == leader["id"]
    waiting = await store.jobs.attempts.settle(run, "needs_attention", question="Target?")
    assert (await harness.call({"action": "runs"}, context=leader_b))["data"]["runs"] == []
    answer = {"action": "reply", "run_id": run["id"], "reply": "Staging", "attempt": 1}
    for arguments in (
        answer,
        {"action": "cancel", "run_id": run["id"]},
        {"action": "result", "run_id": run["id"]},
    ):
        refused = await harness.call(arguments, context=leader_b)
        assert refused["error"]["code"] == "not_found"
    assert (await store.jobs.get_run(run["id"])) == waiting
    assert (await harness.call({"action": "runs"}, context=leader_a))["data"]["runs"][0][
        "attempt"
    ] == 1
    monkeypatch.setattr(
        harness.service.job_execution,
        "answer",
        AsyncMock(return_value="X" * 8100 + "end-of-report"),
    )
    read = {"action": "result", "run_id": run["id"], "offset": 1}
    assert (await harness.call(read, context=leader_a))["data"]["next_offset"] == 8001
    full = await harness.call(read, context=replace(leader_a, programmatic=True))
    assert "end-of-report" in full["data"]["text"] and "next_offset" not in full["data"]
    queued = await harness.call(answer, context=leader_a)
    assert queued["data"]["run"]["reply_origin"] == "leader"
    assert queued["data"]["run"]["state"] == "queued"
    with pytest.raises(FactoryError) as conflict:
        await harness.service.job_execution.reply_run(
            run["id"],
            "Production",
            attempt=1,
            request_id="operator",
        )
    assert conflict.value.code == "wrong_state"
    await store.jobs.attempts.settle(queued["data"]["run"], "done", summary="Verified.")
    deliveries = await store.database.read_async(
        lambda conn: [
            tuple(row)
            for row in conn.execute(
                "SELECT assignment_id,participant_id,review,json_extract(payload_json,'$.state') "
                "FROM factory_returns WHERE job_run_id=? ORDER BY id",
                (run["id"],),
            )
        ]
    )
    assert deliveries == [
        (primary["id"], primary["leader_participant_id"], 0, "needs_attention"),
        (primary["id"], primary["leader_participant_id"], 0, "done"),
    ]
    await store.database.write_async(
        lambda conn: conn.execute(
            "UPDATE factory_returns SET run_id=?,execution_id=?,state='delivered' "
            "WHERE job_run_id=?",
            (leader_a.run_id, leader_a.execution_owner.group_id.removeprefix("native."), run["id"]),
        )
    )
    cycle = await harness.call(trigger, context=leader_a)
    assert cycle["error"]["code"] == "review_cycle"
    assert (await harness.call(trigger, context=leader_b))["ok"]
