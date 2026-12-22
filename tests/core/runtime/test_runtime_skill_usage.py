"""Skill overview joins the current inventory, origin history and surviving Sessions."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.chat.messages import ChatMessage
from core.runs import RunKind
from core.runtime.runtime import Runtime
from core.sessions import ChatSession
from core.sessions._types import SKILL_CONTEXT_NOTE_PREFIX
from core.skills import HUMAN_WRITER, SkillWriter
from core.skills import _history as history
from core.skills.policy import SkillPackageRef
from core.utils.timestamps import parse_timestamp
from server.events import ServerEventBus
from server.rpc import skill_methods
from server.rpc.errors import RpcError
from tests.core.runtime.runtime_test_support import call_rpc, write_skill


@pytest.mark.asyncio
async def test_skill_overview_separates_recent_use_from_learning(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
    handlers = skill_methods.method_handlers()
    home = runtime.agent_skills_dir("main")
    authoring = runtime.skill_authoring
    creator = runtime.chat_sessions.create("main", session_id="creator")
    reviewer = runtime.chat_sessions.create(
        "main", session_id="reviewer", run_kind=RunKind.SKILL_REFLECTION
    )
    other = runtime.chat_sessions.create("main")
    previous = runtime.chat_sessions.create("main")
    repo = runtime.storage.data_dir / "repo"
    repo.mkdir()
    runtime.projects.create("studio", "Studio", repo)
    project = runtime.chat_sessions.create("main", project_id="studio", session_id="creator")
    now = "2026-08-01T00:00:00.000000Z"
    monkeypatch.setattr(history, "utc_now_timestamp", lambda: now)
    monkeypatch.setattr(skill_methods, "utc_now_timestamp", lambda: now)

    def create(name: str, writer: SkillWriter) -> None:
        content = f"---\nname: {name}\ndescription: A test skill.\n---\n\nSteps.\n"
        authoring.create(home, name, content, writer=writer)

    def use(session: ChatSession, name: str, date: str, *, legacy: bool = False) -> None:
        note = ChatMessage.note(
            SKILL_CONTEXT_NOTE_PREFIX + json.dumps({"name": name, "content": "Steps."}),
            timestamp=parse_timestamp(f"2026-{date}T00:00:00Z"),
        )
        package = None if legacy else SkillPackageRef("agent", name, "main")
        session.append(replace(note, skill_package=package))

    create("older", SkillWriter(actor="reflection", session_id="reviewer"))
    use(creator, "older", "08-20")
    now = "2026-09-02T00:00:00.000000Z"
    archive = authoring.delete(home, "older", writer=HUMAN_WRITER)
    create("older", HUMAN_WRITER)
    # The later use of the temporary replacement in that same Session must
    # neither count in September nor hide the original's reuse in August.
    use(creator, "older", "09-05")
    now = "2026-09-10T00:00:00.000000Z"
    authoring.delete(home, "older", writer=HUMAN_WRITER)
    authoring.restore(home, str(archive.archive_id), writer=HUMAN_WRITER)
    writer = SkillWriter(
        actor="agent", session_id="creator", session_generation_id=creator.generation_id
    )
    create("recent", writer)
    create("project", writer)
    use(project, "project", "09-12")
    create("uncertain", SkillWriter(actor="agent", session_id="creator"))
    use(creator, "uncertain", "09-12")
    use(previous, "recent", "09-09")  # Earlier package in the same folder.
    use(creator, "recent", "09-11")
    use(creator, "recent", "09-12")
    use(other, "recent", "09-14", legacy=True)  # Name alone cannot prove reuse.
    use(reviewer, "recent", "09-15")  # Background activity.
    write_skill(home, "baseline", "Existing package without history.")
    monkeypatch.setattr(history, "_modified_at", lambda _: now)
    use(previous, "baseline", "08-31")
    use(other, "baseline", "09-01")  # Inclusive lower bound.

    now = "2026-10-01T00:00:00.000000Z"
    inventory = await call_rpc(handlers, "skill.inventory", state, {"include_usage": False})
    assert "_creations" not in inventory
    names = {entry["id"]: entry["name"] for entry in inventory["skills"]}
    overview = await call_rpc(handlers, "skill.usage", state, {"include_overview": True})
    rows = {
        names[row["id"]]: (row["created_30d"], row["uses_30d"], row["reused"])
        for row in overview["usage"]
    }
    assert rows["older"] == (False, 0, True)
    assert rows["recent"] == (True, 2, False)
    assert rows["project"] == (True, 1, True)
    assert rows["uncertain"] == (True, 1, None)
    full = await call_rpc(handlers, "skill.inventory", state, {})
    assert "_creations" not in full
    totals = await call_rpc(handlers, "skill.usage", state, {})
    for records in (overview["usage"], full["skills"], totals["usage"]):
        by_name = {names[row["id"]]: row for row in records}
        assert by_name["older"]["uses"] == 1
        assert by_name["older"]["last_used_at"] == "2026-08-20T00:00:00.000000Z"
        assert by_name["recent"]["uses"] == 2
        assert by_name["baseline"]["uses"] == 2
    assert rows["baseline"] == (False, 1, None)


@pytest.mark.asyncio
async def test_skill_archive_distinguishes_unknown_provenance_and_unreadable_scope(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, deny_access: Callable[[Path], None]
) -> None:
    state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
    handlers = skill_methods.method_handlers()
    private = runtime.agent_skills_dir("main")
    public = runtime.global_skills_dir
    authoring = runtime.skill_authoring
    write_skill(private, "demo", "Description")
    authoring.publish(private, public, "demo", writer=HUMAN_WRITER)
    write_skill(public, "other", "Another description")
    authoring.delete(public, "other", writer=HUMAN_WRITER)
    scope = {"scope": "agent:main"}

    async def inventory() -> dict:
        items = await call_rpc(handlers, "skill.inventory", state, {"include_usage": False})
        assert isinstance(items, dict)
        return items

    async def listing() -> list:
        rows = (await call_rpc(handlers, "skill.archived", state, scope))["archived"]
        assert isinstance(rows, list)
        return rows

    [original] = await listing()
    assert original["reason"] == "published"
    log = history.SkillHistory(private)
    with monkeypatch.context() as patch:

        def unavailable(*_args: object) -> None:
            raise OSError("History unavailable")

        patch.setattr(history.SkillHistory, "archives", unavailable)
        [unknown] = await listing()
        assert unknown["archive_id"] == original["archive_id"]
        assert unknown["reason"] is None and unknown["archived_at"] is None
        assert all(row["reason"] is None for row in (await inventory())["archived"])
    deny_access(log.archive_root)
    with pytest.raises(RpcError):
        await listing()
    partial = await inventory()
    assert partial["unavailable_archives"] == ["agent:main"]
    assert [row["scope"] for row in partial["archived"]] == ["global"]
    monkeypatch.undo()
    assert await listing() == [original]
