"""Assignment intake, scoped Leader actions and exact operator response receipts."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core.extensions.operations import ExtensionOperationError
from core.runs import RunExecutionOwner
from core.tools import ToolContext
from resources.extensions.factory import _followup, _returns
from resources.extensions.factory._assignment_tools import NAME
from resources.extensions.factory.store import FactoryError, FactoryStore
from tests.resources.extensions.factory.factory_test_support import FactoryHarness, build_factory

type Json = dict[str, Any]


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(factory_store: FactoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    harness = await build_factory(tmp_path, factory_store)
    monkeypatch.setattr(harness.service, "request_schedule", lambda: None)

    async def profiles(_ids: list[str]) -> Json:
        return {
            "creator": {"incarnation": "incarnation"},
            "artist": {"incarnation": "proof"},
        }

    async def get(agent_id: str) -> Json:
        return {
            **(await profiles([agent_id]))[agent_id],
            "agent_id": agent_id,
            "model": "test/worker",
        }

    monkeypatch.setattr(
        harness.host, "identity_agents", SimpleNamespace(profiles=profiles, get=get), raising=False
    )
    factory = await factory_store.native.create_factory(
        "project", leader_agent_id="creator", leader_agent_proof="incarnation"
    )
    yield harness, factory
    await harness.settle()


async def _operator(h: FactoryHarness, name: str, **args: Any) -> Json:
    return await h.api.operations.invoke_from_rpc(name, args, operator=True)


async def _leader(
    h: FactoryHarness, factory: Json, item: Json | None = None
) -> tuple[Json, ToolContext]:
    if item:
        participant = item["leader_participant_id"]
        scope = participant
    else:
        participant = factory["leader_member_id"]
        topic = await h.store.native.create_topic(
            factory["id"], "Leader", participants=[participant]
        )
        scope = topic["id"]
    execution = await h.store.native.create_execution(
        factory["id"],
        "participant" if item else "topic",
        scope,
        factory["leader_member_id"],
        1,
        participant_id=participant,
        group_id="",
        state="running",
        runtime={
            "member_revision": 1,
            "factory_revision": 1,
            "group_epoch": "epoch",
            "generation_id": "generation",
            "run_id": "source-run",
            "address": {"agent_id": "creator", "session_id": "source-session"},
        },
    )
    context = h.context(
        tool_name=NAME,
        session_tool_grants=(NAME,),
        request_turn_end_hook=lambda call_id: None,
        execution_owner=RunExecutionOwner(
            extension="factory",
            group_id=execution["group_id"],
            participant_id=participant,
            generation_id="generation",
            epoch="epoch",
        ),
    )
    return execution, context


async def _receive(h: FactoryHarness, execution: Json) -> None:
    db = h.store.database
    first = next(
        row
        for row in await db.read_async(_returns.ready)
        if row["participant_id"] == execution["participant_id"] or row["review"]
    )
    pending = await db.write_async(lambda c: _returns.bind(c, first, execution))
    assert pending
    await h.service.native_acknowledged(execution, pending)


async def test_assignment_notifications_coalesce_until_failure_or_resolution(
    team: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, factory = team
    item = (
        await _operator(
            h, "assignment.create", factory_id=factory["id"], request_id="new", brief="Research"
        )
    )["assignment"]
    aid = item["id"]
    execution, _ = await _leader(h, factory, item)
    notify = h.host.notify
    started, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def flaky(title: str, body: str, **destination: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            await release.wait()
            raise RuntimeError("Unavailable")
        await notify(title, body, **destination)

    monkeypatch.setattr(h.host, "notify", flaky)
    await h.service.native_settled(execution, "cancelled")
    await started.wait()
    try:
        await h.service.assignment_changed(aid)
    finally:
        release.set()
    await h.settle()
    assert attempts == 1 and not h.host.notifications
    await h.service.assignment_changed(aid)
    await h.settle()
    await h.service.assignment_changed(aid)
    await h.settle()
    assert attempts == 2 and len(h.host.notifications) == 1

    blocked = await h.store.assignments.assignment(aid)
    await _operator(h, "assignment.resume", assignment_id=aid, revision=blocked["revision"])
    execution["runtime"]["run_id"] = "another-run"
    await h.service.native_settled(execution, "cancelled")
    await h.settle()
    assert len(h.host.notifications) == 2
    assert h.host.notifications[1] == h.host.notifications[0]
    h.host.temporary_agents = SimpleNamespace(close_group=AsyncMock(), archive_group=AsyncMock())
    await _operator(h, "factory.archive", id=factory["id"], expected_revision=factory["revision"])
    await h.service.assignment_changed(aid)
    await h.settle()
    assert len(h.host.notifications) == 2


async def test_chat_source_and_draft_have_one_start_and_separate_assignment_scopes(
    team: Any,
) -> None:
    h, factory = team
    store = h.store.assignments
    execution, intake = await _leader(h, factory)
    original = "  Entwirf zwei Ansätze.\n"

    async def inspect(group: str, _participant: str, query: Json) -> Any:
        def user(text: str) -> Any:
            return SimpleNamespace(
                id="duplicate", sender=None, content=text, role="user", run_id=None
            )

        if group == "native.replacement":
            return SimpleNamespace(
                generation_id="later-generation",
                page=SimpleNamespace(
                    messages=(user("Resume"),),
                    record_sequences=(1,),
                    record_run_ids=("later-run",),
                    before_cursor=None,
                ),
            )
        if not query.get("before"):
            return SimpleNamespace(
                generation_id="generation",
                page=SimpleNamespace(
                    messages=(
                        (user("Steer"),)
                        if group != execution["group_id"]
                        else (SimpleNamespace(role="tool"),)
                    )
                    + (SimpleNamespace(role="tool"),) * 49,
                    record_sequences=tuple(range(8, 58)),
                    record_run_ids=("source-run",) * 50,
                    before_cursor="older",
                ),
            )
        assert query["before"] == "older"
        return SimpleNamespace(
            generation_id="generation",
            page=SimpleNamespace(
                messages=(user("old"), user(original)),
                record_sequences=(5, 7),
                record_run_ids=("earlier", "source-run"),
                before_cursor=None,
            ),
        )

    h.host.temporary_agents = SimpleNamespace(inspect=inspect)
    worker = await h.service.assignments.draft("project", "draft", "request")
    assert await h.service.assignments.draft("project", "draft", "request") == worker
    with pytest.raises(FactoryError):
        await h.service.assignments.draft("project", "changed", "request")
    assert await h.service.assignments.draft("project", "draft", "new") != worker
    assert await store.list_assignments(factory["id"]) == []
    assert await h.store.database.read_async(_returns.ready) == []
    draft = await store.assignment(worker["assignment_id"])
    human, _ = await _leader(h, factory, draft)
    await h.service.native_admitted(human, {"kind": "human"})
    await h.service.native_settled(human, "cancelled")
    replacement = {
        **human,
        "group_id": "native.replacement",
        "runtime": {**human["runtime"], "generation_id": "later-generation", "run_id": "later-run"},
    }
    await h.service.native_admitted(replacement, {"kind": "human"})
    await h.service.native_observed(replacement, None)
    resumed = await store.assignment(draft["id"])
    assert resumed["brief"] == original
    assert resumed["source"]["run_id"] == "source-run"
    assert resumed["source"]["generation_id"] == "generation"
    assert not await h.store.database.read_async(_returns.ready)

    create = {"action": "create", "brief": "Compare two designs"}
    created = await h.call(create, context=intake)
    assert created["ok"], created
    assert await h.call(create, context=intake) == created
    assert not (await h.call({**create, "brief": "Different"}, context=intake))["ok"]
    promoted = await store.assignment(created["data"]["assignment_id"])
    assert promoted["brief"] == create["brief"]
    assert promoted["source"]["text"] == original
    assert promoted["source"]["sequence"] == 7
    assert promoted["source"]["group_id"] == execution["group_id"]
    assert len(await h.store.database.read_async(_returns.ready)) == 1
    _, context = await _leader(h, factory, promoted)
    for wrong in (replace(context, run_id="old"), replace(context, session_id="child")):
        assert not (await h.call({"action": "get"}, context=wrong))["ok"]
    assert not (await h.call({"action": "get", "assignment_id": draft["id"]}, context=context))[
        "ok"
    ]
    assert (await h.call({"action": "get"}, context=context))["data"]["brief"] == create["brief"]


async def test_versioned_decision_receipt_and_feedback_against_old_result(team: Any) -> None:
    h, factory = team
    item = (
        await _operator(
            h,
            "assignment.create",
            factory_id=factory["id"],
            request_id="new",
            brief="Build a prototype",
        )
    )["assignment"]
    aid = item["id"]
    execution, context = await _leader(h, factory, item)
    await _receive(h, execution)
    publish = {
        "action": "publish",
        "outcome": "Two previews " * 25 + "done",
        "evidence": "revision a",
        "options": [{"title": "blue"}, {"title": "green"}],
        "question": "Which?",
        "required": "true",
        "affected_work": "Deployment",
    }
    current = await h.call(publish, context=context)
    assert current["ok"], current
    listed = await h.call({"action": "list"}, context=replace(context, programmatic=True))
    assert listed["data"]["assignments"][0]["outcome"] == publish["outcome"]
    assert not (await h.call({"action": "finish"}, context=context))["ok"]
    answer = {
        "assignment_id": aid,
        "decision_id": current["data"]["decision_id"],
        "brief_revision": 1,
        "result_revision": 1,
        "option_id": "2",
        "action": "choose",
        "request_id": "answer",
    }
    with pytest.raises(ExtensionOperationError) as denied:
        await h.api.operations.invoke("decision.respond", answer)
    assert denied.value.code == "access_denied"
    replies = await asyncio.gather(
        _operator(h, "decision.respond", **answer),
        _operator(h, "decision.respond", **{**answer, "request_id": "other", "option_id": "1"}),
        return_exceptions=True,
    )
    winner = next(i for i, r in enumerate(replies) if isinstance(r, dict))
    if winner:
        answer.update(request_id="other", option_id="1")
    assert isinstance(replies[1 - winner], FactoryError)
    with pytest.raises(FactoryError) as conflict:
        await _operator(h, "decision.respond", **{**answer, "feedback": "Changed payload"})
    assert conflict.value.code == "receipt_conflict"
    # Lose the delivery acknowledgement during a Session change. Resume must
    # present the same response for verification rather than strand the choice.
    database = h.store.database
    (response,) = await database.read_async(_returns.ready)
    batch = await database.write_async(lambda db: _returns.bind(db, response, execution))
    assert batch
    failed = {
        **execution,
        "runtime": {**execution["runtime"], "pending": batch, "failure": "Session changed."},
    }
    await database.write_async(lambda db: _followup.settle(db, failed, "error", ""))
    blocked = await h.store.assignments.assignment(aid)
    assert blocked["state"] == "blocked"
    await _operator(h, "assignment.resume", assignment_id=aid, revision=blocked["revision"])
    (retry,) = await database.read_async(_returns.ready)
    assert retry["id"] == response["id"]
    repeated = await database.write_async(lambda db: _returns.bind(db, retry, execution))
    assert repeated and "prior_delivery_uncertain" in repeated["content"]
    await _receive(h, execution)
    assert not await h.store.database.read_async(_returns.ready)
    revised = {
        **publish,
        "outcome": "New preview",
        "changes": "Applied selection",
        "feedback": "Selected palette",
        "evidence": "revision b",
        "required": False,
        "assumption": "Keep fonts",
        "continuing": "Verify layout",
        "finish": True,
    }
    result = await h.call(revised, context=context)
    assert result["ok"] and result["data"]["state"] == "done", result
    assert await _operator(h, "decision.respond", **answer) == replies[winner]
    late = await _operator(
        h,
        "decision.respond",
        assignment_id=aid,
        action="request_changes",
        feedback="Restore the earlier layout",
        brief_revision=1,
        result_revision=1,
        option_id="2",
        request_id="late",
    )
    assert late["assignment"]["result_revision"] == 2
    assert late["assignment"]["state"] == "active"
    detail = await _operator(h, "assignment.get", assignment_id=aid)
    assert [r["evidence"] for r in detail["results"]] == ["revision b", "revision a"]
    assert [r["state"] for r in detail["responses"]] == ["addressed", "queued"]
    assert detail["responses"][1]["choice"] == "green"
    assert detail["decisions"][0]["state"] == "open"
    assert len(await h.store.database.read_async(_returns.ready)) == 1


async def test_superseded_decisions_and_stopped_work_cannot_be_revived(team: Any) -> None:
    h, factory = team
    store = h.store.assignments
    item = (
        await _operator(
            h, "assignment.create", factory_id=factory["id"], request_id="new", brief="Research"
        )
    )["assignment"]
    aid = item["id"]
    execution, context = await _leader(h, factory, item)
    await _receive(h, execution)
    first = await h.call(
        {
            "action": "ask",
            "options": [{"title": "No"}],
            "question": "Ship?",
            "required": True,
            "affected_work": "Release",
        },
        context=context,
    )
    assert first["ok"], first
    repeated = await h.call({"action": "revise", "brief": " Research\n"}, context=context)
    assert repeated["ok"], repeated
    detail = await _operator(h, "assignment.get", assignment_id=aid)
    assert detail["assignment"]["brief_revision"] == 1
    assert detail["decisions"][0]["state"] == "open"
    assert detail["decisions"][0]["options"][0]["revision"] == 0
    revised = await h.call({"action": "revise", "brief": "Preview only"}, context=context)
    assert revised["ok"], revised
    with pytest.raises(FactoryError) as stale:
        await _operator(
            h,
            "decision.respond",
            assignment_id=aid,
            decision_id=first["data"]["decision_id"],
            action="choose",
            option_id="1",
            brief_revision=1,
            result_revision=0,
            request_id="late",
        )
    assert stale.value.code == "stale_decision"
    member = await h.store.native.add_member(
        factory["id"], "artist", role="Design", agent_proof="proof"
    )
    commission = {"action": "commission", "member_id": member["id"], "purpose": "draft"}
    unavailable = await h.call({**commission, "model": "test/unavailable"}, context=context)
    assert unavailable["error"]["code"] == "model_unavailable"
    default = await h.call(commission, context=context)
    assert default["ok"], default
    own_settings = await store.participant(default["data"]["participant_id"])
    assert own_settings["model"] == "" and own_settings["thinking_effort"] == ""
    await _operator(h, "participant.stop", assignment_id=aid, participant_id=own_settings["id"])
    started = await h.call(
        {**commission, "model": "test/reviewer", "thinking_effort": "high"}, context=context
    )
    worker = await store.participant(started["data"]["participant_id"])
    assert worker["model"] == "test/reviewer" and worker["thinking_effort"] == "high"
    assert (await h.store.native.get_member(member["id"])) == member
    paused = (
        await _operator(
            h,
            "assignment.pause",
            assignment_id=aid,
            revision=(await store.assignment(aid))["revision"],
        )
    )["assignment"]
    assert not await h.store.database.read_async(_returns.ready)
    resumed = (
        await _operator(h, "assignment.resume", assignment_id=aid, revision=paused["revision"])
    )["assignment"]
    assert {row["participant_id"] for row in await h.store.database.read_async(_returns.ready)} == {
        worker["id"],
        item["leader_participant_id"],
    }
    await _operator(h, "assignment.stop", assignment_id=aid, revision=resumed["revision"])
    with pytest.raises(FactoryError):
        await _operator(
            h,
            "assignment.resume",
            assignment_id=aid,
            revision=(await store.assignment(aid))["revision"],
        )
    assert not await h.store.database.read_async(_returns.ready)
    assert all(p["state"] == "stopped" for p in (await store.detail(aid))["participants"])


async def test_manual_handoff_is_pinned_but_cannot_be_approved(team: Any) -> None:
    h, factory = team
    item = (
        await _operator(
            h,
            "assignment.create",
            factory_id=factory["id"],
            request_id="new",
            brief="Implement a reviewed fix",
        )
    )["assignment"]
    aid = item["id"]
    execution, context = await _leader(h, factory, item)
    await _receive(h, execution)
    option = {
        "title": "Apply",
        "source_ref": "fix",
        "source_sha": "a" * 40,
        "target_ref": "main",
        "target_sha": "b" * 40,
        "repository": "project",
    }
    publish: Json = {
        "action": "publish",
        "outcome": "Fix tested",
        "evidence": "CI 7",
        "options": [option],
        "question": "Integrate?",
        "required": True,
        "affected_work": "Release",
    }
    assert not (await h.call(publish, context=context))["ok"]
    publish["options"].append({"title": "Defer"})
    assert not (
        await h.call({**publish, "options": [{**option, "target_sha": "abc"}]}, context=context)
    )["ok"]
    proposal = await h.call(publish, context=context)
    assert proposal["ok"], proposal
    args = {
        "assignment_id": aid,
        "decision_id": proposal["data"]["decision_id"],
        "result_revision": 1,
        "brief_revision": 1,
        "request_id": "first",
        "action": "merge",
        "option_id": "1",
    }
    with pytest.raises(ValueError):
        await _operator(h, "decision.respond", **args)
    with pytest.raises(FactoryError) as denied:
        await _operator(h, "decision.respond", **{**args, "action": "choose"})
    assert denied.value.code == "manual_handoff"
    assert not await h.store.database.read_async(_returns.ready)
    detail = await _operator(h, "assignment.get", assignment_id=aid)
    frozen = detail["results"][0]["options"][0]
    assert all(frozen[key] == value for key, value in option.items())
    comment = await _operator(
        h,
        "decision.respond",
        **{**args, "action": "request_changes", "feedback": "Check target again."},
    )
    assert comment["response"]["option_id"] == "1"
    await _receive(h, execution)
    second = await h.call(
        {**publish, "changes": "Rebased", "feedback": "Checked target again."}, context=context
    )
    accepted = await _operator(
        h,
        "decision.respond",
        **{
            **args,
            "decision_id": second["data"]["decision_id"],
            "action": "choose",
            "option_id": "2",
            "request_id": "second",
            "result_revision": 2,
        },
    )
    assert accepted["response"]["choice"] == "Defer"


async def test_job_review_can_only_transfer_once_on_its_own_intake_topic(team: Any) -> None:
    h, factory = team
    store = h.store
    execution, intake = await _leader(h, factory)
    _, other = await _leader(h, factory)
    job = await store.jobs.create_job(
        factory["id"], name="Nightly", prompt="Find bugs", activate_leader=True
    )
    job_run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
    run = await store.jobs.update_run(job_run["id"], state="done", summary="One issue")
    await store.database.write_async(
        lambda db: _returns.enqueue(
            db,
            factory_id=factory["id"],
            source=f"job:{run['id']}",
            review=True,
            payload={"job_run_id": run["id"], "summary": run["summary"]},
        )
    )
    await store.database.write_async(
        lambda db: _returns.pin_reviews(db, factory["id"], execution["scope_id"])
    )
    # A new intake while waiting for capacity cannot steal a pinned review.
    await store.database.write_async(
        lambda db: _returns.pin_reviews(db, factory["id"], "new-topic")
    )
    await _receive(h, execution)
    create = {"action": "create", "job_run_id": run["id"], "brief": "Investigate"}
    assert not (await h.call(create, context=other))["ok"]
    assert not await store.assignments.list_assignments(factory["id"])
    created = await h.call(create, context=intake)
    assert created["ok"], created
    assert await h.call(create, context=intake) == created
    assert not (await h.call(create, context=replace(intake, tool_call_id="different")))["ok"]
    item = await store.assignments.assignment(created["data"]["assignment_id"])
    assert item["source"]["job_run_id"] == run["id"] and item["source"]["text"] == job["prompt"]
    assert await store.database.read_async(lambda db: _returns.reviews(db, factory["id"])) == []
    pending = await store.database.read_async(_returns.ready)
    assert len(pending) == 1 and pending[0]["assignment_id"] == item["id"]
