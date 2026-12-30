"""Pinned Memory RPCs: entry CRUD for an Identity Agent's Workspace and its Memory history."""

from __future__ import annotations

import asyncio
import errno
import json
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, override
from unittest.mock import AsyncMock

import pytest

import core.memory._file_backend as memory_backend
import core.memory._files as memory_module
from core.agents import AgentStore
from core.computers.ssh import SshDirectory
from core.external_history import ExternalHistory, ExternalMemory
from core.memory import MemoryError, MemoryService
from core.memory._history import MemoryHistory
from core.projects import ProjectStore
from server.extension_services import extension_service_context
from server.rpc import memory_methods
from tests.server.rpc_test_support import (
    StubAdapter,
    call,
    make_state,
    resource_changes,
    rpc_error,
    rpc_result,
)

_CODER_MEMORIES = {"kind": "memories", "scope": {"agent_id": "coder"}}


@pytest.mark.asyncio
async def test_memory_crud_works_independently_of_prompt_mode(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    # Mode controls prompt visibility only; the CRUD surface works when it is off.
    agent = state.runtime.agents.update(
        "coder", memory_prompt_mode="off", workspace=str(tmp_path / "workspace")
    )

    listed = await rpc_result(state, "memory.list", agent_id="coder")
    added_agent = await rpc_result(
        state, "memory.add", agent_id="coder", scope="agent", content="  Keep releases small.  "
    )
    added_user = await rpc_result(
        state, "memory.add", agent_id="coder", scope="user", content="Prefers concise answers."
    )
    replaced = await rpc_result(
        state,
        "memory.replace",
        agent_id="coder",
        scope="agent",
        entry_id=1,
        content="Keep releases focused.",
    )
    removed = await rpc_result(state, "memory.remove", agent_id="coder", scope="user", entry_id=1)

    assert listed["agent_id"] == "coder" and listed["scopes"] == {"agent": [], "user": []}
    assert added_agent["entry"] == {"id": 1, "scope": "agent", "content": "Keep releases small."}
    assert added_user["scopes"]["user"][0]["content"] == "Prefers concise answers."
    assert replaced["scopes"] == {
        "agent": [{"id": 1, "scope": "agent", "content": "Keep releases focused."}],
        "user": [{"id": 1, "scope": "user", "content": "Prefers concise answers."}],
    }
    assert removed["scopes"]["user"] == []
    workspace = Path(agent.workspace)
    assert (workspace / "MEMORY.md").read_text(encoding="utf-8") == "- Keep releases focused.\n"
    assert (workspace / "USER.md").read_text(encoding="utf-8") == ""
    # Each mutation announces a content-free invalidation scoped to its Agent.
    assert resource_changes(state) == [_CODER_MEMORIES] * 4


@pytest.mark.asyncio
async def test_memory_replacement_merges_before_budget_and_keeps_the_survivor(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    workspace = tmp_path / "agents" / "coder" / "workspace"
    workspace.mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(workspace))
    owner = {"agent_id": "coder", "scope": "agent"}
    for text in ("A", "B" * 1600, "C" * 1600):
        await rpc_result(state, "memory.add", **owner, content=text)
    opened = await rpc_result(state, "memory.list", agent_id="coder")
    saved = await rpc_result(
        state,
        "memory.replace",
        **owner,
        entry_id=1,
        content="C" * 1600,
        expected_scope_version=opened["scope_versions"]["agent"],
    )
    assert saved["merged_from"] == 1
    assert saved["entry"]["id"] == 2 and saved["entry"] == saved["scopes"]["agent"][1]
    assert saved["scopes"]["agent"][0]["content"] == "B" * 1600
    restored = await rpc_result(
        state, "memory.revert", agent_id="coder", revisions=[saved["revision"]]
    )
    assert restored["scopes"] == opened["scopes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("versioned", [True, False])
async def test_memory_removal_is_confirmed_when_profile_refresh_fails(
    tmp_path: Path, versioned: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    workspace = tmp_path / "agents" / "coder" / "workspace"
    workspace.mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(workspace))
    owner = {"agent_id": "coder", "scope": "agent"}
    for text in ("A", "B", "C"):
        await rpc_result(state, "memory.add", **owner, content=text)
    opened = await rpc_result(state, "memory.list", agent_id="coder")
    profile = workspace / "USER.md"
    profile.mkdir()
    await rpc_error(state, "memory.remove", agent_id="coder", scope="user", entry_id=1)
    params = {"expected_scope_version": opened["scope_versions"]["agent"]} if versioned else {}
    removed = await rpc_result(state, "memory.remove", **owner, entry_id=1, **params)
    assert removed["entry"]["content"] == "A" and removed["revision"] == 4
    assert removed["refresh_required"] and "scopes" not in removed
    assert resource_changes(state) == [_CODER_MEMORIES] * 4
    await rpc_error(state, "memory.history", agent_id="coder")
    await rpc_error(state, "memory.diff", agent_id="coder", **{"from": 1})
    assert (await rpc_result(state, "memory.history", **owner))["total"] == 4
    show = await rpc_result(state, "memory.show", agent_id="coder", revision=1)
    delta = await rpc_result(state, "memory.diff", agent_id="coder", **{"from": 1, "to": 2})
    assert show["scopes"]["agent"] == ["A"]
    assert delta["changes"]["agent"] == [{"op": "added", "index": 1, "text": "B"}]
    profile.rmdir()
    current = await rpc_result(state, "memory.list", agent_id="coder")
    assert [entry["content"] for entry in current["scopes"]["agent"]] == ["B", "C"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "same_text", [False, True], ids=["shifted-position", "identical-text-new-occurrence"]
)
async def test_memory_editor_refuses_an_entry_number_from_a_changed_list(
    tmp_path: Path, same_text: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    if same_text:
        # Even a filesystem that recycles the opened file's identity and timestamps
        # cannot make a different revision with the same bytes match the editor.
        monkeypatch.setattr(memory_backend, "_identity", lambda _status: (0, 0, 0, 0))
    state.runtime.agents.update("coder", workspace=str(tmp_path / "workspace"))
    owner = {"agent_id": "coder", "scope": "agent"}
    for fact in ("A", "B") if same_text else ("A", "B", "C"):
        await rpc_result(state, "memory.add", **owner, content=fact)
    opened = await rpc_result(state, "memory.list", agent_id="coder")
    expected = opened["scope_versions"]["agent"]
    await rpc_result(state, "memory.remove", **owner, entry_id=2 if same_text else 1)
    if same_text:
        await rpc_result(state, "memory.add", **owner, content="B")
    changes_before = list(resource_changes(state))
    for method, fields in (("memory.replace", {"content": "B edited"}), ("memory.remove", {})):
        error = await rpc_error(
            state, method, **owner, entry_id=2, expected_scope_version=expected, **fields
        )
        assert error["code"] == "domain_error"
    assert resource_changes(state) == changes_before
    # An outside edit is already visible in the editor before history records it.
    path = tmp_path / "workspace" / "MEMORY.md"
    path.write_text(path.read_text(encoding="utf-8") + "- Outside edit.\n", encoding="utf-8")
    current = await rpc_result(state, "memory.list", agent_id="coder")
    await rpc_result(state, "memory.history", agent_id="coder")
    entries = [entry["content"] for entry in current["scopes"]["agent"]]
    assert entries == [*(["A", "B"] if same_text else ["B", "C"]), "Outside edit."]
    await rpc_result(state, "memory.add", agent_id="coder", scope="user", content="Another scope")
    saved = await rpc_result(
        state,
        "memory.replace",
        **owner,
        entry_id=1,
        content="B edited",
        expected_scope_version=current["scope_versions"]["agent"],
    )
    assert [entry["content"] for entry in saved["scopes"]["agent"]] == ["B edited", *entries[1:]]


@pytest.mark.asyncio
async def test_memory_editor_keeps_the_file_witness_during_a_history_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(tmp_path / "workspace"))
    owner = {"agent_id": "coder", "scope": "agent"}
    await rpc_result(state, "memory.add", **owner, content="First")

    def unavailable(*_args: object) -> int:
        raise MemoryError("unreadable history")

    with monkeypatch.context() as outage:
        outage.setattr(MemoryHistory, "latest_scope_mutation", unavailable)
        opened = await rpc_result(state, "memory.list", agent_id="coder")
        version = opened["scope_versions"]["agent"]
        saved = await rpc_result(
            state,
            "memory.replace",
            **owner,
            entry_id=1,
            expected_scope_version=version,
            content="Second",
        )
        stale = await rpc_error(
            state, "memory.remove", **owner, entry_id=1, expected_scope_version=version
        )
        assert stale["code"] == "domain_error"

    await rpc_result(
        state,
        "memory.remove",
        **owner,
        entry_id=1,
        expected_scope_version=saved["scope_versions"]["agent"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["rpc", "extension"])
async def test_memory_history_lists_compares_and_reverts_changes(
    tmp_path: Path, actor: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(tmp_path / "agents" / "coder" / "workspace"))
    with extension_service_context() if actor == "extension" else nullcontext():
        await rpc_result(state, "memory.add", agent_id="coder", scope="agent", content="Old fact.")
        await rpc_result(
            state,
            "memory.replace",
            agent_id="coder",
            scope="agent",
            entry_id=1,
            content="New fact.",
        )
        removed = await rpc_result(
            state, "memory.remove", agent_id="coder", scope="agent", entry_id=1
        )
        assert removed["revision"] == 3

    history = await rpc_result(state, "memory.history", agent_id="coder", limit=2)
    older = await rpc_result(
        state, "memory.history", agent_id="coder", limit=2, before=history["next_before"]
    )
    assert older["total"] == 3 and older["next_before"] is None
    assert [row["id"] for row in older["revisions"]] == [1]
    shown = await rpc_result(state, "memory.show", agent_id="coder", revision=1)
    diff = await rpc_result(state, "memory.diff", agent_id="coder", **{"from": 1})
    with extension_service_context() if actor == "extension" else nullcontext():
        reverted = await rpc_result(state, "memory.revert", agent_id="coder", revisions=[3, 2])
    conflict = await rpc_error(state, "memory.revert", agent_id="coder", revisions=[2])

    # Newest first; each revision names who changed which entries.
    assert history["total"] == 3
    assert [(item["id"], item["kind"], item["actor"]) for item in history["revisions"]] == [
        (3, "edit", actor),
        (2, "edit", actor),
    ]
    assert history["revisions"][1]["changes"] == [
        {"op": "replaced", "text": "New fact.", "index": 0, "previous": "Old fact."}
    ]
    assert shown["scopes"] == {"user": [], "agent": ["Old fact."]}
    assert diff["changes"]["agent"] == [{"op": "removed", "text": "Old fact.", "index": 0}]
    assert reverted["scopes"]["agent"] == [{"id": 1, "scope": "agent", "content": "Old fact."}]
    assert [(item["id"], item["reverts"]) for item in reverted["revisions"]] == [(4, [3, 2])]
    assert reverted["revisions"][0]["actor"] == actor
    assert conflict["code"] == "domain_error"
    assert 'no entry reads "New fact."' in conflict["message"]
    # Four mutations announced; the refused revert changed nothing.
    assert resource_changes(state) == [_CODER_MEMORIES] * 4


@pytest.mark.asyncio
async def test_irregular_memory_history_keeps_chronology_and_global_revision_ambiguity(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    owner = tmp_path / "agents" / "coder"
    owner.mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(owner / "workspace"))
    for i, scope in enumerate(("agent", "agent", "agent", "user", "agent")):
        await rpc_result(state, "memory.add", agent_id="coder", scope=scope, content=str(i))
    path = owner / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for row, number in zip(rows, (7, 2, 5, 2, 4), strict=True):
        row["id"] = number
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    params = {"agent_id": "coder", "scope": "agent", "limit": 2}
    newest = await rpc_result(state, "memory.history", **params)
    assert newest["total"] == 4
    assert [(r["id"], r["position"]) for r in newest["revisions"]] == [(4, 5), (5, 3)]
    # Released clients detect an unsupported continuation through the missing key.
    assert "next_before" not in newest and newest["next_before_position"] == 3
    # A newer append must leave the stored cursor pointing at the same history row.
    await rpc_result(state, "memory.add", agent_id="coder", scope="user", content="later")
    older = await rpc_result(state, "memory.history", **params, before_position=3)
    assert older == await rpc_result(state, "memory.history", **params, before=5)
    assert [(r["id"], r["position"]) for r in older["revisions"]] == [(2, 2), (7, 1)]
    assert older["revisions"][0]["ambiguous_id"] and "ambiguous_id" not in older["revisions"][1]
    assert older["next_before"] is None and older["next_before_position"] is None
    full = await rpc_result(state, "memory.history", agent_id="coder")
    assert [r["id"] for r in full["revisions"]] == [8, 4, 2, 5, 2, 7]
    assert [r["position"] for r in full["revisions"] if r.get("ambiguous_id")] == [4, 2]
    for cursor in ({"before": 2}, {"before": 6}, {"before": 5, "before_position": 3}):
        error = await rpc_error(state, "memory.history", **params, **cursor)
        assert error["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_stalled_project_memory_read_leaves_other_owners_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    projects = ProjectStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.projects = projects
    state.runtime.memory = MemoryService(
        history_root=tmp_path / "agents", project_history_root=tmp_path / "projects"
    )
    state.runtime.cron_service = SimpleNamespace(
        load_projection=AsyncMock(),
        list_jobs=lambda: [],
        catalog_incomplete=False,
        system_timezone_name=lambda: "UTC",
    )
    for name in ("slow", "healthy"):
        repo = tmp_path / "repos" / name
        repo.mkdir(parents=True)
        projects.create(name, name, repo)
    slow_workspace = projects.memory_workspace("slow")
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    list_entries = state.runtime.memory.list_entries_with_version

    def delayed_read(workspace: Path, *args: Any, **kwargs: Any) -> Any:
        if workspace == slow_workspace:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
        return list_entries(workspace, *args, **kwargs)

    monkeypatch.setattr(state.runtime.memory, "list_entries_with_version", delayed_read)
    reading = asyncio.create_task(call(state, "memory.list", project_id="slow"))
    tasks = [reading]
    try:
        async with asyncio.timeout(4):
            await entered.wait()
            snapshot = asyncio.Event()
            identity = memory_methods._directory_identity

            def captured(workspace: Path) -> tuple[int, int]:
                result = identity(workspace)
                if workspace == slow_workspace:
                    loop.call_soon_threadsafe(snapshot.set)
                return result

            monkeypatch.setattr(memory_methods, "_directory_identity", captured)
            tasks.append(asyncio.create_task(call(state, "memory.history", project_id="slow")))
            await snapshot.wait()
            assert (await rpc_result(state, "automation.list"))["jobs"] == []
            assert (await rpc_result(state, "memory.list", project_id="healthy"))["scopes"] == {
                "project": []
            }
            # Reusing a public Project id must not publish the new owner's entries
            # through the in-flight read of the original Project.
            slow_workspace.rename(tmp_path / "archived-project")
            projects.create("slow", "Replacement", tmp_path / "replacement")
            (slow_workspace / "MEMORY.md").write_text("- replacement facts\n", encoding="utf-8")
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
        projects.close()
    assert all(result["error"]["code"] == "project_not_found" for result in results)
    # History synchronizes external edits. The queued read must not append a
    # baseline revision to the replacement, even when its response is refused.
    assert not (slow_workspace / "memory-history.jsonl").exists()


@pytest.mark.asyncio
async def test_stalled_project_writes_leave_another_project_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    projects = ProjectStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.projects = projects
    for name in ("slow-a", "slow-b", "healthy"):
        projects.create(name, name, tmp_path / name)
    loop = asyncio.get_running_loop()
    entered: asyncio.Queue[str] = asyncio.Queue()
    release = threading.Event()
    add_entry = state.runtime.memory.add_entry

    def delayed_write(workspace: Path, *args: Any, **kwargs: Any) -> Any:
        if workspace.name.startswith("slow"):
            loop.call_soon_threadsafe(entered.put_nowait, workspace.name)
            assert release.wait(4)
        return add_entry(workspace, *args, **kwargs)

    monkeypatch.setattr(state.runtime.memory, "add_entry", delayed_write)

    async def add(project: str) -> dict[str, Any]:
        return await rpc_result(
            state, "memory.add", project_id=project, scope="project", content=project
        )

    writers = [asyncio.create_task(add(name)) for name in ("slow-a", "slow-b")]
    try:
        async with asyncio.timeout(3):
            assert {await entered.get(), await entered.get()} == {"slow-a", "slow-b"}
            assert (await add("healthy"))["entry"]["content"] == "healthy"
            assert (projects.memory_workspace("healthy") / "MEMORY.md").read_text(
                encoding="utf-8"
            ) == "- healthy\n"
            assert resource_changes(state) == [
                {"kind": "memories", "scope": {"project_id": "healthy"}}
            ]
    finally:
        release.set()
        await asyncio.gather(*writers)
        projects.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["recreate", "ssh"])
async def test_project_memory_import_rechecks_its_admitted_anchor_after_reading_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    projects = ProjectStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.projects = projects
    projects.create("project", "Original", tmp_path / "repo")
    workspace = projects.memory_workspace("project")
    archive = tmp_path / "archive" / "original"
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def read_external(self: ExternalHistory, source: str, path: str) -> ExternalMemory:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(4)
        return ExternalMemory(source, Path(path), b"A fact for the original Project.")

    monkeypatch.setattr(ExternalHistory, "read_memory_document", read_external)
    importing = asyncio.create_task(
        call(
            state,
            "memory.import",
            project_id="project",
            scope="project",
            source="claude",
            path="MEMORY.md",
        )
    )
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            if change == "recreate":
                with projects.archive_files("project", archive):
                    pass
                projects.create("project", "Replacement", tmp_path / "replacement")
            else:
                projects.update("project", ssh_directory=SshDirectory("changed", "/repo"))
    finally:
        release.set()
        response = await importing
        projects.close()
    assert response["error"]["code"] == (
        "project_not_found" if change == "recreate" else "access_denied"
    )
    assert not (workspace / "MEMORY.md").exists()
    assert not (archive / "MEMORY.md").exists()
    assert resource_changes(state) == []


@pytest.mark.asyncio
async def test_project_memory_crud_and_history_work_with_memory_disabled(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    projects = ProjectStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.projects = projects
    state.runtime.memory = MemoryService(
        history_root=tmp_path / "agents", project_history_root=tmp_path / "projects"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    projects.create("demo", "Demo", repo)
    projects.update("demo", memory_enabled=False)
    try:
        listed = await rpc_result(state, "memory.list", project_id="demo")
        added = await rpc_result(
            state, "memory.add", project_id="demo", scope="project", content="Discuss first."
        )
        await rpc_result(
            state,
            "memory.replace",
            project_id="demo",
            scope="project",
            entry_id=1,
            content="Agree on the design first.",
        )
        history = await rpc_result(state, "memory.history", project_id="demo")
        shown = await rpc_result(state, "memory.show", project_id="demo", revision=1)
        compared = await rpc_result(state, "memory.diff", project_id="demo", **{"from": 1})
        reverted = await rpc_result(state, "memory.revert", project_id="demo", revisions=[2])
        removed = await rpc_result(
            state, "memory.remove", project_id="demo", scope="project", entry_id=1
        )
        wrong_scope = await rpc_error(
            state, "memory.add", project_id="demo", scope="agent", content="Must not be written."
        )
        unknown = await rpc_error(state, "memory.list", project_id="missing")
    finally:
        projects.close()

    assert listed["project_id"] == "demo" and listed["scopes"] == {"project": []}
    assert added["entry"] == {"id": 1, "scope": "project", "content": "Discuss first."}
    assert history["total"] == 2
    assert [revision["scope"] for revision in history["revisions"]] == ["project", "project"]
    assert shown == {"project_id": "demo", "revision": 1, "scopes": {"project": ["Discuss first."]}}
    assert compared["changes"]["project"][0]["op"] == "replaced"
    assert reverted["scopes"]["project"][0]["content"] == "Discuss first."
    assert removed["scopes"] == {"project": []}
    assert wrong_scope["code"] == "invalid_request"
    assert unknown["code"] == "project_not_found"
    assert (tmp_path / "projects" / "demo" / "MEMORY.md").read_text(encoding="utf-8") == ""
    assert not (repo / "MEMORY.md").exists()
    assert resource_changes(state) == [{"kind": "memories", "scope": {"project_id": "demo"}}] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["history-not-recorded", "restore-failed"])
async def test_memory_revert_announces_changed_files_without_a_recorded_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    state.runtime.agents.update("coder", workspace=str(tmp_path / "agents" / "coder" / "workspace"))
    await rpc_result(state, "memory.add", agent_id="coder", scope="user", content="Prefers German.")
    await rpc_result(state, "memory.add", agent_id="coder", scope="agent", content="Uses pytest.")
    if failure == "history-not-recorded":

        def failing_record(*_args: object, **_kwargs: object) -> None:
            raise MemoryError("failed to write Memory history")

        monkeypatch.setattr(MemoryHistory, "record", failing_record)
    else:
        write = memory_module.atomic_write_bytes
        writes: list[Path] = []

        def atomic_write_bytes(path: Path, data: bytes, **kwargs: Any) -> None:
            # Only the first write succeeds: USER.md is reverted, then writing
            # MEMORY.md and restoring USER.md fail.
            writes.append(Path(path))
            if len(writes) > 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            write(path, data, **kwargs)

        monkeypatch.setattr(memory_module, "atomic_write_bytes", atomic_write_bytes)

    response = await call(state, "memory.revert", agent_id="coder", revisions=[1, 2])

    assert response["error"]["code"] == "domain_error"
    # Open views refresh after every revert that changed a file.
    assert resource_changes(state) == [_CODER_MEMORIES] * 3


@pytest.mark.asyncio
async def test_memory_refusals_write_and_publish_nothing(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    cases: list[tuple[str, dict[str, object], str, str]] = [
        ("memory.list", {}, "invalid_request", "exactly one"),
        (
            "memory.add",
            {"agent_id": "coder", "project_id": "demo", "scope": "project", "content": "x"},
            "invalid_request",
            "exactly one",
        ),
        (
            "memory.add",
            {"agent_id": "coder", "scope": "project", "content": "x"},
            "invalid_request",
            "params.scope must be one of",
        ),
        (
            "memory.add",
            {"agent_id": "coder", "scope": "other", "content": "Fact"},
            "invalid_request",
            "params.scope must be one of",
        ),
        (
            "memory.remove",
            {"agent_id": "coder", "scope": "agent", "entry_id": 0},
            "invalid_request",
            "params.entry_id must be a positive integer",
        ),
        (
            "memory.list",
            {"agent_id": "coder", "scope": "agent"},
            "invalid_request",
            "scope",
        ),
        (
            "memory.list",
            {"project_id": "demo", "expected_incarnation": "other"},
            "invalid_request",
            "agent_id",
        ),
        (
            "memory.list",
            {"agent_id": "coder", "expected_incarnation": "other"},
            "agent_not_found",
            "original",
        ),
        (
            "memory.add",
            {
                "agent_id": "coder",
                "scope": "agent",
                "content": "x",
                "expected_incarnation": "other",
            },
            "agent_not_found",
            "original",
        ),
        # The Agent store owns the not-found contract the RPC code is derived from.
        ("memory.list", {"agent_id": "ghost"}, "agent_not_found", ""),
        (
            "memory.add",
            {"agent_id": "ghost", "scope": "agent", "content": "x"},
            "agent_not_found",
            "",
        ),
        (
            "memory.remove",
            {"agent_id": "ghost", "scope": "user", "entry_id": 1},
            "agent_not_found",
            "",
        ),
    ]
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    try:
        workspace = Path(agents.create("coder").workspace)
        for method, params, code, named in cases:
            with subtests.test(method=method, params=params):
                error = await rpc_error(state, method, **params)
                assert error["code"] == code
                if named:
                    assert named in error["message"]
                assert not (workspace / "MEMORY.md").exists()
                assert not (workspace / "USER.md").exists()
                assert resource_changes(state) == []
    finally:
        agents.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "cancel_write"),
    [("rename", True), ("relocate", False)],
)
async def test_memory_write_runs_off_the_loop_and_finishes_before_the_workspace_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, cancel_write: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    monkeypatch.setattr(state.runtime.agent_resolver, "_agents", agents)
    original = agents.create("coder")
    entered = asyncio.Event()
    attempted = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    write_threads: list[int] = []
    memory = state.runtime.memory
    add_entry = memory.add_entry

    class ObservedLock(asyncio.Lock):
        @override
        async def acquire(self) -> Literal[True]:
            attempted.set()
            return await super().acquire()

    state.agent_delete_lock = ObservedLock()

    def blocked_add_entry(*args: Any, **kwargs: Any) -> Any:
        write_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return add_entry(*args, **kwargs)

    monkeypatch.setattr(memory, "add_entry", blocked_add_entry)
    adding = asyncio.create_task(
        call(
            state,
            "memory.add",
            agent_id="coder",
            scope="agent",
            content="Durable fact.",
            expected_incarnation=original.created_at,
        )
    )
    tasks: list[asyncio.Task[Any]] = [adding]
    try:
        # The Event Loop keeps serving requests while the file work is blocked.
        await asyncio.wait_for(entered.wait(), 10)
        assert state.agent_delete_lock.locked()
        if cancel_write:
            adding.cancel()
        attempted.clear()
        if operation == "rename":
            change = call(state, "agent.rename", id="coder", new_id="renamed")
        else:
            change = call(
                state,
                "agent.update",
                id="coder",
                workspace=str(tmp_path / "relocated"),
                copy_workspace_identity_files=True,
            )
        changing = asyncio.create_task(change)
        tasks.append(changing)
        await asyncio.wait_for(attempted.wait(), 10)
        assert state.agent_delete_lock.locked()
        assert not changing.done()
        assert not adding.done()
        assert state.event_bus.events == []
        release.set()
        if cancel_write:
            with pytest.raises(asyncio.CancelledError):
                await adding
        else:
            assert (await adding)["ok"] is True
        assert (await changing)["ok"] is True
        destination = agents.get("renamed" if operation == "rename" else "coder")
        assert [
            entry.content for entry in memory.list_entries(Path(destination.workspace), "agent")
        ] == ["Durable fact."]
        if operation == "rename":
            assert not Path(original.workspace).exists()
        assert write_threads and loop_thread not in write_threads
        assert state.event_bus.events[0]["payload"] == _CODER_MEMORIES
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        agents.close()


@pytest.mark.asyncio
async def test_cancelled_memory_write_waiting_for_agent_reference_lock_never_writes(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    workspace = tmp_path / "workspace"
    state.runtime.agents.update("coder", workspace=str(workspace))
    await state.agent_delete_lock.acquire()
    adding = asyncio.create_task(
        call(state, "memory.add", agent_id="coder", scope="agent", content="Never stored.")
    )
    try:
        await asyncio.sleep(0)
        adding.cancel()
        with pytest.raises(asyncio.CancelledError):
            await adding
    finally:
        state.agent_delete_lock.release()
    assert state.runtime.memory.list_entries(workspace, "agent") == []
    assert state.event_bus.events == []
