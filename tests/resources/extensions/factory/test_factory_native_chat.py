"""Factory owner behavior at the host's writable Session boundary."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio

from core.agents.temporary_execution import OwnedRunInspection
from core.extensions import ExtensionAPI, SessionRequestContext
from core.extensions.operations import ExtensionHost
from core.runs import RunExecutionOwner
from core.sessions import OwnedRunRecord, SessionAddress, TemporarySessionBinding
from core.tools import ToolContext
from core.utils.timestamps import utc_now_timestamp
from resources.extensions.factory._native_schema import CHAT_INDEXES
from resources.extensions.factory.extension import FactoryExtension
from resources.extensions.factory.store import (
    DATABASE_NAME,
    MIGRATIONS,
    SCHEMA_SQL,
    FactoryError,
    FactoryStore,
)
from tests.resources.extensions.factory.test_factory_extension_wiring import (
    _build_service,
    _FakeIdentitiesHost,
)

type Json = dict[str, Any]
type Harness = tuple[ExtensionAPI, FactoryExtension, _FakeIdentitiesHost]


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def factory_host(tmp_path: Path) -> AsyncIterator[Harness]:
    api, _, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        yield api, service, host
    finally:
        await service.close()
        host.database.close()


async def _settle(service: FactoryExtension) -> None:
    while tasks := [task for task in service._tasks if not task.done()]:
        await asyncio.gather(*tasks)


def _context(execution: Json, run_id: str = "run-1") -> SessionRequestContext:
    runtime = execution["runtime"]
    address = SessionAddress(**runtime["address"])
    binding = TemporarySessionBinding(
        address,
        runtime["generation_id"],
        "factory",
        execution["group_id"],
        execution["participant_id"],
        {},
    )
    owner = RunExecutionOwner(
        binding.owner_name,
        binding.group_id,
        binding.participant_id,
        binding.generation_id,
        runtime["group_epoch"],
    )
    return SessionRequestContext(binding, run_id, address.agent_id, address.session_id, owner)


async def test_first_send_replay_and_wip_are_bound_to_one_exact_leader(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, service, host = factory_host
    native = service.native
    sessions = native.sessions
    saved: dict[str, Json] = {}

    async def project_list(name: str, args: Json) -> Json:
        assert name == "project.list"
        return {"projects": [{"project_id": "project", "default_model": "test/leader"}]}

    async def create(agent_id: str, **config: Any) -> Json:
        saved[agent_id] = {
            "agent_id": agent_id,
            **config,
            "incarnation": "created",
            "created_by_owner": True,
        }
        return saved[agent_id]

    async def profiles(ids: list[str]) -> Json:
        return {key: saved[key] for key in ids}

    monkeypatch.setattr(host.services, "query", project_list)
    monkeypatch.setattr(host.identity_agents, "create", create)
    monkeypatch.setattr(host.identity_agents, "profiles", profiles)
    monkeypatch.setattr(service, "wip_limit", lambda: 1)
    args = {"project_id": "project"}
    empty = await api.operations.invoke("conversation.get", args)
    assert not saved and not await native.store.list_factories()
    first = await sessions.resolve_draft("board", empty["draft_target"], "draft", "req")
    second = await sessions.resolve_draft(
        "board", json.dumps({**args, "new_topic": True}), "other", "req2"
    )
    assert first == await sessions.resolve_draft("board", empty["draft_target"], "draft", "req")
    assert (
        len(saved) == 1
        and len(host.temporary_agents.created) == 2
        and not host.temporary_agents.started
    )
    assert (await api.operations.invoke("conversation.get", args))["topic"]["id"] == second[
        "topic_id"
    ]
    with pytest.raises(FactoryError):
        await sessions.resolve_draft("board", empty["draft_target"], "different", "req")
    current = _context(await native._find(first["group_id"]))
    other = _context(await native._find(second["group_id"]))
    assert other.execution_owner is not None
    policy = sessions.input_policy
    owner = current.execution_owner
    assert owner is not None
    assert await policy(current.binding, replace(owner, epoch="old"), "check", "", None) == "revoke"
    assert await policy(current.binding, owner, "reserve", "msg-1", None) == "allow"
    assert await policy(other.binding, other.execution_owner, "reserve", "msg-2", None) == "defer"
    assert await policy(current.binding, owner, "admitted", "msg-1", current.run_id) == "allow"
    assert (await api.operations.invoke("conversation.get", args))["topic"]["id"] == first[
        "topic_id"
    ]
    actor = await native.actor(cast(ToolContext, current))
    assert actor["topic"]["id"] == first["topic_id"]
    with pytest.raises(FactoryError):
        await native.actor(cast(ToolContext, replace(current, session_id="child")))
    await service.run_finished(current, outcome="success")
    assert not await native.store.recent_posts(first["topic_id"])
    assert await policy(other.binding, other.execution_owner, "reserve", "msg-2", None) == "allow"
    await policy(other.binding, other.execution_owner, "release", "msg-2", None)
    await api.operations.invoke("conversation.stop", {**args, "topic_id": first["topic_id"]})
    await _settle(service)
    assert await policy(current.binding, owner, "check", "", None) == "revoke"
    assert await policy(other.binding, other.execution_owner, "check", "", None) == "allow"
    assert host.temporary_agents.closed == [first["group_id"]]


@pytest.mark.parametrize("old_binding", [False, True])
async def test_legacy_post_finishes_before_cutover_and_retry_cannot_redispatch(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
    old_binding: bool,
) -> None:
    api, service, host = factory_host
    records = service.records()
    factory = await records.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    member_id = factory["leader_member_id"]
    message = '<>"\\' * 4975 + "complete"
    topic = await records.native.create_topic(
        factory["id"],
        "History",
        participants=[member_id],
        direct_member_id=member_id,
        initial_text=message,
        start_receipt="old",
    )
    args = {"project_id": "project"}
    if old_binding:
        # A previous host may have committed the binding before returning
        # its address. Its frozen input survives, its grants do not grow.
        member = await records.native.get_member(member_id)
        prior = await records.native.create_execution(
            factory["id"],
            "topic",
            topic["id"],
            member_id,
            service.native.topic_epoch(factory, member),
            group_id="",
            participant_id=member_id,
            state="admitting",
            runtime={
                "member_revision": member["revision"],
                "factory_revision": factory["revision"],
                "pending": {
                    "kind": "initial",
                    "id": "frozen",
                    "content": message,
                    "topic_sequence": 1,
                },
            },
        )
        host.temporary_agents._bindings[prior["group_id"]] = TemporarySessionBinding(
            SessionAddress(None, "leader", "old"),
            "gen-1",
            "factory",
            prior["group_id"],
            member_id,
            {"identity_agent": "leader", "identity_incarnation": "inc-1"},
        )
        await service.native.reconcile()
    else:
        await service.schedule()
    await _settle(service)
    (execution,) = await service.native.all_executions()
    dispatched = host.temporary_agents.started[0][2]
    if old_binding:
        assert dispatched.request_id == "frozen" and dispatched.content == message
        assert await service.native.sessions.before_tool_call(
            _context(execution), tool_name="factory_assignments", tool_call_id="old-call"
        )
    else:
        encoded = json.dumps(message).replace("<", "\\u003c").replace(">", "\\u003e")
        assert encoded in dispatched.content
    assert not (await api.operations.invoke("conversation.get", args))["writable"]

    async def inspect(*args: Any) -> Any:
        return SimpleNamespace(generation_id="gen-1", page=SimpleNamespace(messages=[]))

    monkeypatch.setattr(host.temporary_agents, "inspect", inspect, raising=False)
    await service.run_finished(_context(execution), outcome="success")
    await _settle(service)
    view = await api.operations.invoke("conversation.get", args)
    assert view["writable"] is not old_binding and view["historical"]
    if old_binding:
        assert view["previous_session_binding"]["group_id"] == execution["group_id"]
        assert view["draft_target"]
    assert view["session_binding"]["group_id"] == execution["group_id"]
    await api.operations.invoke("conversation.send", {**args, "text": message, "request_id": "old"})
    await _settle(service)
    assert len(host.temporary_agents.started) == 1
    assert len(await records.native.recent_posts(topic["id"])) == 1


async def test_lost_human_admission_and_completion_reconcile_without_replay(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, service, host = factory_host
    records = service.records()
    await records.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    sessions = service.native.sessions
    resolved = await sessions.resolve_draft("board", '{"project_id":"project"}', "draft", "req")
    execution = await service.native._find(resolved["group_id"])
    current = _context(execution)
    owner = current.execution_owner
    assert owner is not None
    receipt = OwnedRunInspection(
        OwnedRunRecord(
            1,
            current.binding.address,
            current.binding.generation_id,
            current.run_id,
            owner,
            1,
            "completed",
            2,
        ),
        None,
    )

    async def admission(group_id: str, input_id: str) -> OwnedRunInspection:
        assert group_id == execution["group_id"] and input_id == "human"
        return receipt

    async def inspect_runs(group_id: str, ids: list[str]) -> Json:
        assert group_id == execution["group_id"] and ids == [current.run_id]
        return {current.run_id: receipt}

    monkeypatch.setattr(
        host.temporary_agents, "owned_run_by_accessor_input", admission, raising=False
    )
    monkeypatch.setattr(host.temporary_agents, "owned_runs", inspect_runs)
    await sessions.input_policy(current.binding, owner, "reserve", "human", None)
    async with service.lock:
        await records.native.change_execution(
            execution["id"], {"runtime": {"next_check": utc_now_timestamp()}}
        )
    await service.schedule()
    await _settle(service)
    settled = await service.native._find(resolved["group_id"])
    assert settled["state"] == "idle" and settled["input_id"] == "human"
    assert settled["runtime"]["outcome"] == "success"
    assert await service.native.next_deadline() is None
    assert not host.temporary_agents.started
    factory = await records.native.get_factory(settled["factory_id"])
    paused = await records.native.update_factory(factory["id"], {"state": "paused"})
    await service.native.changed("factories", paused, factory)
    await _settle(service)
    assert (await service.native._find(resolved["group_id"]))["state"] == "suspended"
    resumed = await records.native.update_factory(factory["id"], {"state": "active"})
    await service.native.changed("factories", resumed, paused)
    await _settle(service)
    assert (await service.native._find(resolved["group_id"]))["state"] == "idle"
    assert len(host.temporary_agents.created) == 1
    assert await sessions.input_policy(current.binding, owner, "check", "", None) == "allow"


async def test_assignment_drafts_and_same_identity_candidates_are_isolated(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, service, host = factory_host
    records = service.records()
    factory = await records.native.create_factory(
        "project",
        leader_agent_id="leader",
        leader_agent_proof="inc-1",
        config={"allowed_tools": ["read"]},
    )
    member = await records.native.add_member(factory["id"], "worker", agent_proof="inc-1")
    native = service.native
    sessions = native.sessions
    result = await sessions.resolve_draft(
        "board", '{"project_id":"project","new_assignment":true}', "draft", "req"
    )
    item = await records.assignments.assignment(result["assignment_id"])
    assert item["state"] == "draft" and not await records.assignments.list_assignments(
        factory["id"]
    )
    leader = _context(await native._find(result["group_id"]))
    assert leader.execution_owner is not None
    assert (
        await sessions.input_policy(leader.binding, leader.execution_owner, "reserve", "m1", None)
        == "allow"
    )
    await sessions.input_policy(
        leader.binding, leader.execution_owner, "admitted", "m1", leader.run_id
    )
    assert (await records.assignments.assignment(item["id"]))["state"] == "active"
    monkeypatch.setattr(service, "wip_limit", lambda: None)
    workers = [
        await records.assignments.commission(
            item["id"],
            member["id"],
            purpose="Propose a change",
            model=model,
            thinking_effort="high",
            independent=independent,
        )
        for model, independent in (("one", True), ("two", True), ("three", False), ("four", False))
    ]
    await service.schedule()
    await _settle(service)
    by_model = {config.model_override: config for _, _, config, _ in host.temporary_agents.created}
    assert set(by_model) == {None, "one", "two"}
    # Even at unlimited WIP the Leader and the two unconstrained
    # Specialists write to the same Project. Only one can run at a time.
    await service.run_finished(leader, outcome="success")
    await _settle(service)
    by_model = {config.model_override: config for _, _, config, _ in host.temporary_agents.created}
    assert set(by_model) == {None, "one", "two", "three"}
    assert {"factory_assignments", "factory_board"} <= set(by_model[None].private_tools)
    for model in ("one", "two"):
        config = by_model[model]
        assert config.identity_agent == "worker" and config.thinking_effort_override == "high"
        assert not config.project_memory_enabled and not config.personal_memory_enabled
        assert config.tool_access.exact and config.tool_access.allowed == ("factory_board",)
    assert "read" in by_model["three"].tool_access.allowed
    assert by_model["three"].private_tools == ["factory_board"]
    candidate = await records.native.latest_execution("participant", workers[0]["id"], member["id"])
    assert candidate
    context = _context(candidate, candidate["runtime"]["run_id"])
    assert context.execution_owner is not None
    assert (
        await sessions.input_policy(context.binding, context.execution_owner, "check", "", None)
        == "revoke"
    )
    await sessions.before_model_request(replace(context, model="one"))
    await sessions.before_model_request(replace(context, model="fallback"))
    events = await records.native.events("execution", candidate["id"])
    assert [event["detail"]["model"] for event in events if event["event"] == "model_request"] == [
        "one",
        "fallback",
    ]
    actor = await native.actor(cast(ToolContext, context))
    assert actor["assignment_id"] == item["id"] and actor["participant"]["id"] == workers[0]["id"]
    assert actor["execution"]["runtime"]["model"] == "fallback"
    assert (
        await sessions.before_tool_call(context, tool_name="factory_board", tool_call_id="1")
        is None
    )
    assert await sessions.before_tool_call(context, tool_name="read", tool_call_id="2")
    assert await sessions.before_tool_call(
        replace(context, session_id="child"), tool_name="factory_board", tool_call_id="3"
    )


@pytest.mark.parametrize("interrupted_post", [False, True])
async def test_old_binding_stays_historical_when_new_private_grants_are_required(
    tmp_path: Path,
    interrupted_post: bool,
) -> None:
    host = _FakeIdentitiesHost(tmp_path)
    api, _, service = _build_service()
    old = await host.open_database(
        DATABASE_NAME,
        SCHEMA_SQL.replace(CHAT_INDEXES, ""),
        tuple(step for step in MIGRATIONS if step.name != "factory_assignments"),
    )
    try:
        records = FactoryStore(old)
        factory = await records.native.create_factory(
            "project", leader_agent_id="leader", leader_agent_proof="inc-1"
        )
        member = await records.native.get_member(factory["leader_member_id"])
        topic = await records.native.create_topic(
            factory["id"],
            "Earlier",
            participants=[member["id"]],
            direct_member_id=member["id"],
            initial_text="Old question",
            start_receipt="old",
        )
        if not interrupted_post:
            await records.native.mark_topic_read(topic["id"], member["id"], 1)
        prior = await records.native.create_execution(
            factory["id"],
            "topic",
            topic["id"],
            member["id"],
            service.native.topic_epoch(factory, member),
            group_id="",
            participant_id=member["id"],
            state="admitting" if interrupted_post else "idle",
            runtime={
                "pending": {"id": "old-pending", "kind": "initial", "content": "Old question"}
                if interrupted_post
                else None,
                "member_revision": member["revision"],
                "factory_revision": factory["revision"],
                "address": {"agent_id": "leader", "session_id": "older", "project_id": None},
                "generation_id": "gen-old",
            },
        )
    finally:
        old.close()
    await service.start(cast(ExtensionHost, host))
    try:
        await _settle(service)
        args = {"project_id": "project"}
        previous = await api.operations.invoke("conversation.get", args)
        assert not previous["writable"] and previous["historical"]
        if interrupted_post:
            assert previous["failure"] == "delivery_uncertain"
            assert previous["posts"][0]["text"] == "Old question"
        assert previous["previous_session_binding"]["group_id"] == prior["group_id"]
        resolved = await service.native.sessions.resolve_draft(
            "board", previous["draft_target"], "draft", "req"
        )
        assert resolved["group_id"] != prior["group_id"]
        assert resolved["topic_id"] == topic["id"]
        assert "factory_assignments" in host.temporary_agents.created[0][2].private_tools
        assert not host.temporary_agents.started
        await service.native.reconcile()
        current = await api.operations.invoke("conversation.get", args)
        assert (
            current["writable"]
            and current["previous_session_binding"]["generation_id"] == "gen-old"
        )
        assert len(host.temporary_agents.created) == 1
    finally:
        await service.close()
        host.database.close()


async def test_cancelled_leader_parks_pending_handoff_until_human_resume(
    factory_host: Harness,
) -> None:
    from resources.extensions.factory._returns import enqueue

    _, service, host = factory_host
    records = service.records()
    project = await records.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    sessions = service.native.sessions
    draft = await sessions.resolve_draft(
        "board", '{"project_id":"project","new_assignment":true}', "draft", "req"
    )
    leader = _context(await service.native._find(draft["group_id"]))
    owner = leader.execution_owner
    assert owner is not None
    await sessions.input_policy(leader.binding, owner, "reserve", "msg-1", None)
    await sessions.input_policy(leader.binding, owner, "admitted", "msg-1", leader.run_id)
    await records.database.write_async(
        lambda db: enqueue(
            db,
            factory_id=project["id"],
            assignment_id=draft["assignment_id"],
            source="handoff",
            payload={"kind": "specialist", "summary": "ready"},
        )
    )
    await service.schedule()
    await _settle(service)
    pending = (await service.native._find(draft["group_id"]))["runtime"]["pending"]
    assert pending["factory_return"]
    await service.run_finished(leader, outcome="cancelled")
    await _settle(service)
    assert (await records.assignments.assignment(draft["assignment_id"]))["state"] == "blocked"
    assert not host.temporary_agents.started
    await service.native.reconcile()
    await service.schedule()
    await _settle(service)
    assert not host.temporary_agents.started
    await sessions.input_policy(leader.binding, owner, "reserve", "msg-2", None)
    await sessions.input_policy(leader.binding, owner, "admitted", "msg-2", "run-2")
    await _settle(service)
    await service.run_finished(leader, outcome="success")
    current = await service.native._find(draft["group_id"])
    assert current["state"] == "running" and current["runtime"]["run_id"] == "run-2"
    assert current["runtime"]["pending"]["id"] == pending["id"]
    assert not host.temporary_agents.started


async def test_waiting_programmatic_input_rebinds_after_access_change(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, service, host = factory_host
    monkeypatch.setattr(service, "wip_limit", lambda: 1)
    factory = await service.records().native.create_factory(
        "project",
        leader_agent_id="leader",
        leader_agent_proof="inc-1",
    )
    native, sessions = service.native, service.native.sessions
    current = await sessions.resolve_draft("board", '{"project_id":"project"}', "draft", "req")
    leader = _context(await native._find(current["group_id"]))
    assert leader.execution_owner is not None
    await sessions.input_policy(leader.binding, leader.execution_owner, "reserve", "msg-1", None)
    args = {"project_id": "project", "new_topic": True, "request_id": "cli", "text": "check"}
    queued = await api.operations.invoke("conversation.send", args)
    await _settle(service)
    prior = await native.store.latest_execution(
        "topic", queued["topic"]["id"], factory["leader_member_id"]
    )
    assert prior["state"] == "idle" and not host.temporary_agents.started
    await api.operations.invoke(
        "factory.update",
        {"id": factory["id"], "expected_revision": factory["revision"], "remit": "updated"},
    )
    await _settle(service)
    group, participant, run_input = host.temporary_agents.started[0]
    assert group != prior["group_id"] and participant == factory["leader_member_id"]
    assert run_input.kind == "initial"
    await api.operations.invoke("conversation.send", args)
    await _settle(service)
    assert len(host.temporary_agents.started) == 1
    assert not await native.store.queued_conversations()


async def test_restore_before_next_scheduler_pass_cannot_revive_archived_work(
    factory_host: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, service, host = factory_host
    records = service.records()
    factory = await records.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    fid = factory["id"]
    member = await records.native.add_member(fid, "worker", agent_proof="inc-1")
    invalidated: list[str] = []
    host.services.publish = invalidated.append
    receipt = {"factory_id": fid, "request_id": "work"}
    with monkeypatch.context() as paused:
        paused.setattr(service, "request_schedule", lambda: None)
        await service.management.submit({**receipt, "brief": "Research"}, "client")
        job = await records.jobs.create_job(
            fid, name="Report", prompt="Compare", activate_leader=True
        )
        run = await records.jobs.create_run(fid, job["id"], origin="manual")
        await records.jobs.attempts.settle(run, "done")
        # Leader Chat queues an explicit input. Specialist discussions use a post cursor.
        for recipient in (factory["leader_member_id"], member["id"]):
            await api.operations.invoke(
                "conversation.send",
                {
                    "project_id": "project",
                    "member_id": recipient,
                    "text": "Check",
                    "request_id": recipient,
                },
            )
        invalidated.clear()
        for action, patch in (("archive", {}), ("restore", {}), ("update", {"state": "active"})):
            factory = (
                await api.operations.invoke(
                    f"factory.{action}",
                    {"id": fid, "expected_revision": factory["revision"], **patch},
                )
            )["factory"]
        await _settle(service)

    await service.schedule()
    await _settle(service)
    assert not host.temporary_agents.started
    assert "assignments" in invalidated
    assert (await service.management.outcome(receipt, "client"))["state"] == "stopped"
    assert (await records.jobs.run_detail(run["id"]))["review"]["state"] == "retired"
    assert not await records.native.queued_conversations()
    assert await records.jobs.get_job(job["id"]) == job
    for recipient in (factory["leader_member_id"], member["id"]):
        history = await api.operations.invoke(
            "conversation.get", {"project_id": "project", "member_id": recipient}
        )
        assert [post["text"] for post in history["posts"]] == ["Check"]


async def test_job_review_follows_root_successor_and_survives_pause(
    factory_host: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from resources.extensions.factory._returns import enqueue

    _, service, host = factory_host
    records = service.records()
    factory = await records.native.create_factory(
        "project", leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    old_card = await records.native.create_topic(
        factory["id"],
        "Old",
        participants=[factory["leader_member_id"]],
        direct_member_id=factory["leader_member_id"],
        card_id="old-card",
    )
    await records.database.write_async(
        lambda db: enqueue(
            db,
            factory_id=factory["id"],
            source="standalone",
            review=True,
            payload={"job_run_id": "job-run", "member_id": "worker", "summary": "ready"},
        )
    )
    await service.schedule()
    await _settle(service)
    (execution,) = await service.native.all_executions()
    assert execution["scope_id"] != old_card["id"]
    current = _context(execution, execution["runtime"]["run_id"])
    successor = replace(current, run_id="continued")
    monkeypatch.setattr(host.temporary_agents, "has_descendants", lambda *_: True)

    async def lookup(group_id: str, run_id: str) -> OwnedRunInspection:
        assert group_id == execution["group_id"] and run_id == successor.run_id
        assert successor.execution_owner
        return OwnedRunInspection(
            OwnedRunRecord(
                2,
                successor.binding.address,
                successor.binding.generation_id,
                run_id,
                successor.execution_owner,
                2,
                None,
                None,
            ),
            None,
        )

    monkeypatch.setattr(host.temporary_agents, "owned_run", lookup, raising=False)
    await service.run_finished(current, outcome="success")
    await service.native.sessions.before_request(successor)

    async def review() -> Json:
        return await records.database.read_async(
            lambda db: dict(
                db.execute(
                    "SELECT state, run_id, retries FROM factory_returns WHERE job_run_id='job-run'"
                ).fetchone()
            )
        )

    assert await review() == {"state": "reviewing", "run_id": successor.run_id, "retries": 0}
    paused = await records.native.update_factory(factory["id"], {"state": "paused"})
    await service.native.changed("factories", paused, factory)
    await _settle(service)
    assert await review() == {"state": "pending", "run_id": "", "retries": 1}
    resumed = await records.native.update_factory(factory["id"], {"state": "active"})
    await service.native.changed("factories", resumed, paused)
    await _settle(service)
    assert len(host.temporary_agents.started) == 2
    group, _, pending = host.temporary_agents.started[-1]
    assert group == execution["group_id"] and pending.kind == "continuation"
    assert await review() == {"state": "reviewing", "run_id": "run-2", "retries": 1}
    # Changing the immutable binding drains the old group without a terminal
    # callback. The obligation stays actionable after its one automatic retry.
    updated = await records.native.update_factory(factory["id"], {"remit": "New remit"})
    await service.native.changed("factories", updated, resumed)
    await _settle(service)
    assert await review() == {"state": "blocked", "run_id": "", "retries": 2}
