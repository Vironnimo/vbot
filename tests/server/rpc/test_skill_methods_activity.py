"""The Skills overview groups complete operations and returns precise undo targets."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.agents import AgentStore
from core.automation import LearningChanges, LibrarianService
from core.memory import MemoryService
from core.skills import HUMAN_WRITER, SkillAuthoringService, SkillWriter
from core.skills import _revert as revert_module
from server.events import ServerEventBus
from tests.server.rpc_test_support import rpc_error, rpc_result

_DOC = "---\nname: demo\ndescription: Test a demo.\n---\n\n# Original\n"
_START = "2026-01-01T00:00:00.000000Z"


@pytest.fixture
def activity(tmp_path: Path, current_format_data_directory: None) -> Iterator[Any]:
    agents = AgentStore(tmp_path)
    agents.create("one")
    agents.create("two")
    skills = SkillAuthoringService()

    def home(owner: str) -> Path:
        return tmp_path / "agents" / owner / "skills"

    active: set[str] = set()
    learning = LearningChanges(
        memory=MemoryService(history_root=tmp_path / "agents"),
        skills=skills,
        skill_home=home,
        skill_homes=lambda: {agent.id: home(agent.id) for agent in agents.list()},
        run_active=active.__contains__,
        agent_guard=agents.lifecycle_guard,
        subject_created_at=lambda owner: agents.get(owner).incarnation,
    )
    runtime: Any = SimpleNamespace(
        agents=agents,
        skill_authoring=skills,
        global_skills_dir=tmp_path / "skills",
        agent_skills_dir=home,
        invalidate_agent_skills=lambda _: None,
        chat_run_manager=SimpleNamespace(is_running=active.__contains__),
        learning_changes=learning,
        storage=SimpleNamespace(data_dir=tmp_path),
    )
    runtime.librarian = LibrarianService(
        runtime,
        authoring=skills,
        learning=learning,
        skills_dir=home,
        skill_usage=AsyncMock(),
        triggered_skill_names=lambda _: frozenset(),
        shared_skill_receivers=lambda _: {},
        skills_changed=lambda _: None,
    )
    try:
        yield SimpleNamespace(
            runtime=runtime,
            active=active,
            agent_delete_lock=asyncio.Lock(),
            event_bus=ServerEventBus(),
        )
    finally:
        agents.close()


@pytest.mark.asyncio
async def test_activity_orders_real_edits_and_never_targets_a_replacement(activity: Any) -> None:
    runtime = activity.runtime
    root = runtime.global_skills_dir
    skills = runtime.skill_authoring
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_text(_DOC, encoding="utf-8")
    skills.records(root)
    assert (await rpc_result(activity, "skill.activity"))["groups"] == []
    skills.edit(root, "demo", _DOC + "Update\n", writer=HUMAN_WRITER)
    removed = skills.delete(root, "demo", writer=HUMAN_WRITER)
    [archive, edit] = (await rpc_result(activity, "skill.activity"))["groups"]
    assert (archive["changes"][0]["action"], edit["changes"][0]["action"]) == ("restore", None)
    skills.purge(root, removed.archive_id)
    skills.create(root, "demo", _DOC, writer=HUMAN_WRITER)
    [new, archive, edit] = (await rpc_result(activity, "skill.activity"))["groups"]
    assert new["changes"][0]["scope"] == "global"
    assert new["changes"][0]["current"]
    for group in (archive, edit):
        assert not group["changes"][0]["current"]
        assert group["changes"][0]["action"] is None

    # A legacy home has no durable identity for a revision selected now
    # and confirmed after a replacement Agent takes the same id.
    own = runtime.agent_skills_dir("one")
    skills.create(own, "demo", _DOC, writer=HUMAN_WRITER)
    profile = own.parent / "agent.json"
    data = json.loads(profile.read_text(encoding="utf-8"))
    del data["created_at"]
    profile.write_text(json.dumps(data), encoding="utf-8")
    rows = (await rpc_result(activity, "skill.activity"))["groups"]
    legacy = next(
        group["changes"][0] for group in rows if group["changes"][0]["scope"] == "agent:one"
    )
    assert legacy["action"] is None
    assert "created_at" not in json.loads(profile.read_text(encoding="utf-8"))


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["agent.json", "skill-history.jsonl"])
@pytest.mark.parametrize("neighbor", [False, True])
async def test_activity_keeps_readable_changes_without_offering_incomplete_undo(
    activity: Any, damage: str, neighbor: bool
) -> None:
    runtime = activity.runtime
    assert not (await rpc_result(activity, "skill.activity"))["history_incomplete"]
    writer = SkillWriter(
        actor="reflection",
        run_id="review",
        subject_created_at=runtime.agents.get("one").incarnation,
    )
    for owner in ("one", "two") if neighbor else ("two",):
        runtime.skill_authoring.create(runtime.agent_skills_dir(owner), "demo", _DOC, writer=writer)
    original = await rpc_result(activity, "skill.activity")
    path = runtime.agent_skills_dir("two").parent / damage
    saved = path.read_bytes()
    path.write_bytes(b"{")
    partial = await rpc_result(activity, "skill.activity")
    assert partial["history_incomplete"]
    if neighbor:
        [group] = partial["groups"]
        assert not group["can_undo"] and not group["undone"]
        [row] = group["changes"]
        assert row["scope"] == "agent:one" and row["action"] == "revert"
        if damage == "skill-history.jsonl":
            error = await rpc_error(
                activity,
                "learning.undo_skills",
                agent_id="one",
                run_id="review",
                expected=group["expected"],
            )
            assert error["code"] == "domain_error"
    else:
        assert partial["groups"] == []
    path.write_bytes(saved)
    assert (await rpc_result(activity, "skill.activity")) == original


@pytest.mark.asyncio
async def test_activity_groups_shared_reflection_and_undo_after_one_change(activity: Any) -> None:
    runtime = activity.runtime
    author = runtime.agents.get("one")
    writer = SkillWriter(actor="reflection", run_id="review", subject_created_at=author.incarnation)
    for owner in ("one", "two"):
        runtime.skill_authoring.create(runtime.agent_skills_dir(owner), "demo", _DOC, writer=writer)
    activity.active.add("review")
    [working] = (await rpc_result(activity, "skill.activity"))["groups"]
    assert working["active"] and not working["can_undo"]
    assert all(row["action"] is None for row in working["changes"])
    activity.active.clear()
    [group] = (await rpc_result(activity, "skill.activity"))["groups"]
    assert group["kind"] == "reflection" and group["agent_id"] == author.id and group["can_undo"]
    assert {row["scope"] for row in group["changes"]} == {"agent:one", "agent:two"}
    row = next(change for change in group["changes"] if change["scope"] == "agent:two")
    assert "subject_created_at" not in row
    params = {"scope": row["scope"], "revisions": [row["id"]]}
    stale = await rpc_error(activity, "skill.revert", **params, expected_incarnation="reused")
    assert stale["code"] == "agent_not_found"
    await rpc_result(
        activity, "skill.revert", **params, expected_incarnation=row["expected_incarnation"]
    )
    groups = (await rpc_result(activity, "skill.activity"))["groups"]
    partial = next(item for item in groups if item["key"] == group["key"])
    assert [row["scope"] for row in partial["changes"] if row["undone"]] == ["agent:two"]
    assert partial["expected"] != group["expected"]
    undone = await rpc_result(
        activity,
        "learning.undo_skills",
        agent_id=partial["agent_id"],
        run_id=partial["run_id"],
        expected=partial["expected"],
    )
    assert undone["summary"]["undone"]
    assert all(not (runtime.agent_skills_dir(owner) / "demo").exists() for owner in ("one", "two"))


@pytest.mark.asyncio
async def test_activity_keeps_the_retry_for_a_partly_restored_group(
    activity: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = activity.runtime
    own = runtime.agent_skills_dir("one")
    skills = runtime.skill_authoring
    skills.create(own, "demo", _DOC, writer=HUMAN_WRITER)
    skills.delete(own, "demo", writer=SkillWriter(actor="reflection", run_id="review"))
    group = (await rpc_result(activity, "skill.activity"))["groups"][0]
    params = {name: group[name] for name in ("agent_id", "run_id", "expected")}
    with monkeypatch.context() as patch:
        patch.setattr(revert_module, "write_cursor", Mock(side_effect=OSError("interrupted")))
        await rpc_error(activity, "learning.undo_skills", **params)
    assert (own / "demo").is_dir() and not skills.archived(own)
    pending = (await rpc_result(activity, "skill.activity"))["groups"][0]
    assert pending["can_undo"] and pending["changes"][0]["action"] == "revert"
    assert {name: pending[name] for name in params} == params
    undone = await rpc_result(activity, "learning.undo_skills", **params)
    assert undone["summary"]["undone"]
    assert not (own.parent / "skill-revert.json").exists()


@pytest.mark.asyncio
async def test_activity_groups_aging_and_shared_writes_and_retains_pass_state(
    activity: Any,
) -> None:
    runtime = activity.runtime
    own = runtime.agent_skills_dir("one")
    shared = runtime.agent_skills_dir("two")
    skills = runtime.skill_authoring
    skills.create(own, "demo", _DOC, writer=HUMAN_WRITER)
    skills.create(shared, "demo", _DOC, writer=HUMAN_WRITER)
    aged = skills.delete(own, "demo", reason="inactive", writer=SkillWriter(actor="librarian"))
    skills.edit(
        shared, "demo", _DOC + "Updated\n", writer=SkillWriter(actor="librarian", run_id="pass")
    )
    record = {
        "started_at": _START,
        "finished_at": _START,
        "trigger": "manual",
        "consolidation": "ran",
        "run_id": "pass",
        "changed": 1,
        "archived": 1,
        "archived_revisions": [aged.revision],
    }
    (own.parent / "librarian.json").write_text(
        json.dumps({"format_version": 1, "last_pass": record}), encoding="utf-8"
    )
    result = await rpc_result(activity, "skill.activity")
    group = result["groups"][0]
    assert (group["kind"], group["agent_id"], group["started_at"]) == ("librarian", "one", _START)
    assert group["can_undo"]
    assert {(row["scope"], row["action"]) for row in group["changes"]} == {
        ("agent:one", "revert"),
        ("agent:two", "revert"),
    }
    # Losing a complete last line does not increment the history reader's
    # skipped-line counter. Neither half alone proves the whole pass.
    for root in (own, shared):
        path = root.parent / "skill-history.jsonl"
        intact = path.read_bytes()
        path.write_bytes(b"".join(intact.splitlines(keepends=True)[:-1]))
        partial = await rpc_result(activity, "skill.activity")
        assert partial["history_incomplete"]
        [state] = partial["passes"]
        assert not state["can_undo"] and not state["undone"]
        remaining = next(item for item in partial["groups"] if item["kind"] == "librarian")
        assert not remaining["can_undo"] and not remaining["undone"]
        path.write_bytes(intact)
    assert (await rpc_result(activity, "skill.activity")) == result
    for index in range(20):
        skills.edit(shared, "demo", _DOC + str(index), writer=HUMAN_WRITER)
    result = await rpc_result(activity, "skill.activity")
    assert len(result["groups"]) == 20
    assert all(group["kind"] == "single" for group in result["groups"])
    assert result["passes"] == [
        {"agent_id": "one", "started_at": _START, "can_undo": True, "undone": False},
    ]
    skills.revert(own, [aged.revision], writer=HUMAN_WRITER)
    (shared.parent / "skill-history.jsonl").unlink()
    partial = await rpc_result(activity, "skill.activity")
    assert partial["history_incomplete"] and not partial["passes"][0]["undone"]
