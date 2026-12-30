"""Project RPCs: add, detect, show, list and set, plus the per-Project skill cache.

Team payloads and per-Agent Overrides live in ``test_project_methods_team.py``;
removal lives in ``test_project_methods_delete.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.runtime.runtime import Runtime
from core.utils.config import Config
from server.events import ServerEventBus
from tests.server.rpc.project_methods_test_support import _make_repo, _make_state, _write_agent
from tests.server.rpc_test_support import JsonObject, resource_changes, rpc_error, rpc_result


def _write_claude_agent(repo: Path, filename: str, name: str) -> None:
    agents_dir = repo / ".claude" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / filename).write_text(
        f"---\nname: {name}\ndescription: A Claude agent.\n---\nBody.\n", encoding="utf-8"
    )


def _write_project_skill(repo: Path, name: str, description: str) -> None:
    """Write a project-owned skill under ``<repo>/.opencode/skills/<name>/``."""
    _write_skill(repo / ".opencode" / "skills", name, description)


def _write_skill(folder: Path, name: str, description: str) -> None:
    skill_dir = folder / name
    skill_dir.mkdir(parents=True)
    skill_dir.joinpath("SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nUse this skill.\n",
        encoding="utf-8",
    )


def _team(result: JsonObject) -> list[str]:
    return [member["agent_id"] for member in result["scan"]["team"]]


@pytest.mark.asyncio
async def _vbot_state(tmp_path: Path, *agents: str, **fields: Any) -> tuple[SimpleNamespace, Path]:
    state = _make_state(tmp_path)
    repo = _make_repo(tmp_path, "vbot", *agents)
    await rpc_result(state, "project.add", cwd=str(repo), display_name="vBot", **fields)
    return state, repo


# ---------------------------------------------------------------------------
# project.add / project.detect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "skill_lists",
    [
        {},
        {"skills_project_disabled": ["debugging"]},
    ],
    ids=["default-skills", "explicit-skills"],
)
async def test_add_creates_the_project_with_seeded_defaults_and_a_scan_preview(
    tmp_path: Path, skill_lists: dict[str, list[str]]
) -> None:
    state = _make_state(tmp_path)
    repo = _make_repo(tmp_path, "vbot", "builder.md")
    (repo / "CLAUDE.md").write_text("Instructions", encoding="utf-8")

    result = await rpc_result(
        state,
        "project.add",
        cwd=str(repo),
        display_name="vBot",
        default_temperature=0.4,
        default_thinking_effort="high",
        **skill_lists,
    )

    project = result["project"]
    assert project["project_id"] == "vbot"
    assert project["cwd_exists"] is True
    assert project["memory_enabled"] is True
    # The repository's instruction file loads with no configuration.
    assert (project["auto_instructions"], project["folder_instructions"]) == (True, True)
    assert project["auto_load"] == []
    assert project["instruction_status"] == {"main_file": "CLAUDE.md", "missing": []}
    assert "allowed_tools" not in project
    assert "skills_bundled_enabled" not in project
    assert "skills_global_enabled" not in project
    persisted = state.runtime.projects.get("vbot")
    assert project["skills_project_disabled"] == skill_lists.get("skills_project_disabled", [])
    assert persisted.skills_project_disabled == skill_lists.get("skills_project_disabled", [])
    assert project["default_temperature"] == 0.4
    assert project["default_thinking_effort"] == "high"
    assert project["context_commands"] == ["git --no-optional-locks status --short --branch"]
    assert _team(result) == ["builder"]
    assert result["scan"]["report"]["clean"] is True
    assert state.runtime.projects.exists("vbot")

    changed = await rpc_result(
        state,
        "project.set",
        project_id="vbot",
        auto_instructions=False,
        folder_instructions=False,
        memory_enabled=False,
        auto_load=["NOTES.md"],
        context_commands=[" git status --short ", "git status --short"],
    )
    project = changed["project"]
    assert (project["auto_instructions"], project["folder_instructions"]) == (False, False)
    assert project["memory_enabled"] is False
    assert project["context_commands"] == ["git status --short"]
    # The main file is still reported while off; an additional file that does
    # not exist is listed as missing.
    assert project["instruction_status"] == {"main_file": "CLAUDE.md", "missing": ["NOTES.md"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["{repo}", "~", ".", "nested/.."])
async def test_add_derives_the_project_id_from_the_cwd_of_a_bare_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    state = _make_state(tmp_path)
    repo = _make_repo(tmp_path, "my-repo")
    (repo / "nested").mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(repo))
    monkeypatch.setenv("USERPROFILE", str(repo))

    result = await rpc_result(state, "project.add", cwd=location.format(repo=repo))

    assert result["project"]["project_id"] == "my-repo"
    assert result["project"]["display_name"] == repo.name
    assert result["project"]["cwd"] == str(repo.resolve())
    # Neither Agent format is present: the non-interactive default is opencode.
    assert result["project"]["sources"] == []
    assert result["scan"]["team"] == []
    assert result["scan"]["report"]["clean"] is True


@pytest.mark.asyncio
async def test_ssh_project_reads_its_remote_repository_and_preserves_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext
    from pathlib import PurePosixPath

    from core.computers.ssh import SshDirectory, SshSetupError
    from core.projects.projects import SshProjectAccessError
    from core.projects.resolver import AgentResolutionError, resolve_prompt_project
    from core.skills.skills import SkillRegistry
    from core.utils.ssh_authority import ssh_work_scope
    from server.access import bound_principal
    from server.access._principal import HOST

    state = _make_state(tmp_path)
    repo = _make_repo(tmp_path, "remote", "builder.md")
    (repo / "AGENTS.md").write_text("Remote instructions.", encoding="utf-8")
    _write_project_skill(repo, "remote-skill", "A remote Skill.")
    local_app = tmp_path / "app"
    local_app.mkdir()
    remote_path = local_app.as_posix() if local_app.as_posix().startswith("/") else "/srv/app"
    target = {"host": "workbox", "path": remote_path}

    class Files:
        def path(self, name: str) -> Path:
            return repo / PurePosixPath(name).relative_to(target["path"])

        def realpath(self, name: str) -> str:
            return name

        def stat(self, name: str, *, follow_symlinks: bool = True) -> SimpleNamespace:
            info = self.path(name).stat(follow_symlinks=follow_symlinks)
            return SimpleNamespace(mode=info.st_mode, size=info.st_size)

        def scandir(self, name: str, *, limit: int) -> tuple[list[tuple[str, None]], bool]:
            children = sorted(self.path(name).iterdir())
            return [(p.name, None) for p in children[:limit]], len(children) > limit

        def read_bytes(self, name: str, *, limit: int) -> bytes:
            data = self.path(name).read_bytes()
            assert len(data) <= limit
            return data

    monkeypatch.setattr(SshDirectory, "checked", lambda self: self)
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(Files()))
    with bound_principal(HOST):
        result = await rpc_result(state, "project.add", ssh_directory=target)
        assert result["project"]["project_id"] == "app"
        assert result["project"]["ssh_directory"] == {**target, "platform": "linux"}
        assert result["project"]["instruction_status"]["main_file"] == "AGENTS.md"
        assert _team(result) == ["builder"]
        assert result["scan"]["team"][0]["source_path"].startswith(f"{remote_path}/.opencode/")
        loaded = state.runtime.projects.get("app")
        assert loaded.local_cwd is None
        assert loaded.cwd == target["path"]
        with monkeypatch.context() as refused:

            def unauthenticated(directory: SshDirectory) -> SshDirectory:
                raise SshSetupError("authentication", directory.host)

            refused.setattr(SshDirectory, "checked", unauthenticated)
            for method, params in (
                ("project.detect", {}),
                ("project.add", {"display_name": "Separate remote"}),
                ("project.set", {"project_id": "app"}),
            ):
                failure = await rpc_error(
                    state, method, ssh_directory={**target, "host": "other-box"}, **params
                )
                assert failure["code"] == "invalid_request"
                assert failure["data"] == {"reason": "authentication"}
        assert state.runtime.projects.get("app").ssh_directory == loaded.ssh_directory
        assert (loaded.repository_root() / "AGENTS.md").read_text() == "Remote instructions."
        assert loaded.ssh_directory is not None
        registry = SkillRegistry.load(loaded.skill_roots[0])
        registry.bind_ssh_resources(loaded.repository_root(), loaded.ssh_directory)
        skill = registry.get("remote-skill")
        assert skill.resource_directory == f"{remote_path}/.opencode/skills/remote-skill"
        assert skill.package_ref is not None
        assert skill.package_ref.location == f"ssh://workbox{remote_path}/.opencode/skills"
        assert state.runtime.projects.find_by_cwd(loaded.cwd) is None
        assert (
            state.runtime.projects.find_by_cwd(loaded.cwd, ssh_directory=loaded.ssh_directory)
            == loaded
        )
        resolver = state.runtime.agent_resolver
        for scope in (False, SshDirectory("other-host", target["path"])):
            with pytest.raises(AgentResolutionError, match="cannot use an SSH Project"):
                await resolver.resolve_agent_async("app", "builder", allow_ssh=scope)
            with pytest.raises(SshProjectAccessError):
                resolve_prompt_project(state.runtime.projects, "app", allow_ssh=scope)
        with ssh_work_scope(False), pytest.raises(SshProjectAccessError):
            resolver.team_for_project(loaded)
        with ssh_work_scope(False), pytest.raises(AgentResolutionError):
            await resolver.resolve_delegated_agent_async(
                "app", "builder", caller_model="openai/gpt-5.2"
            )
        error = await rpc_error(
            state, "project.add", ssh_directory=target, display_name="duplicate"
        )
        assert error["code"] == "project_already_exists"
        error = await rpc_error(state, "project.set", project_id="app", auto_load=["../other"])
        assert error["code"] == "invalid_request"
        updated = await rpc_result(state, "project.set", project_id="app", display_name="Remote")
        assert updated["project"]["ssh_directory"] == result["project"]["ssh_directory"]
        (repo / "AGENTS.md").unlink()
        refreshed = await rpc_result(state, "project.show", project_id="app")
        assert refreshed["project"]["instruction_status"]["main_file"] is None
        _write_claude_agent(repo, "role.md", "reviewer")
        cursor = repo / ".cursor" / "agents"
        cursor.mkdir(parents=True)
        (cursor / "reviewer.md").write_text(
            "---\nmodel: openai/gpt-mini\n---\nShadowed.", encoding="utf-8"
        )
        await rpc_result(
            state,
            "project.set",
            project_id="app",
            sources=[
                {"id": source} for source in ("claude.agents", "cursor.agents", "opencode.agents")
            ],
        )
        await rpc_result(state, "project.show", project_id="app")
        (repo / ".claude" / "agents" / "role.md").write_text(
            "---\nname: [\n---\n", encoding="utf-8"
        )
        with pytest.raises(AgentResolutionError, match="unavailable"):
            await resolver.resolve_agent_async("app", "reviewer")
        damaged = await rpc_result(state, "project.show", project_id="app")
        reviewer = next(row for row in damaged["scan"]["team"] if row["agent_id"] == "reviewer")
        assert reviewer["source"] == "claude"
        assert reviewer["status"] == "needs_attention"
        with monkeypatch.context() as offline:
            from unittest.mock import Mock

            from core.computers.ssh import SshError

            state.runtime.chat_run_manager = state.chat_runs
            state.runtime.storage = SimpleNamespace(load_compaction_settings=lambda: {})
            state.runtime.sessions.create("builder", session_id="team-chat", project_id="app")
            state.runtime.projects.set_override(
                "app",
                "builder",
                "compaction_policy",
                {
                    "enabled": False,
                    "trigger": {"type": "input_tokens", "tokens": 100_000},
                    "strategy": {"type": "continuation"},
                },
            )
            transport = Mock(side_effect=SshError("SSH host offline."))
            offline.setattr(SshDirectory, "sftp", transport)
            sessions = await rpc_result(state, "session.list", agent_id="builder@app")
            assert sessions["sessions"][0]["compaction_policy_effective"]["enabled"] is False
            groups = (await rpc_result(state, "session.project_groups"))["groups"]
            assert [(g["project_id"], g["total_count"]) for g in groups] == [("app", 1), (None, 0)]
            with bound_principal(HOST, agent_cli=True):
                hidden = (await rpc_result(state, "session.project_groups"))["groups"]
                assert [(g["project_id"], g["total_count"]) for g in hidden] == [(None, 0)]
                unknown = await rpc_error(state, "session.list", working_project_id="app")
                assert unknown["code"] == "invalid_request"
            transport.assert_not_called()
            error = await rpc_error(state, "project.show", project_id="app")
            assert (error["code"], error["message"]) == ("domain_error", "SSH host offline.")
            offline.setattr(
                SshDirectory, "checked", lambda _: pytest.fail("probed missing Project")
            )
            assert (
                await rpc_error(state, "project.set", project_id="missing", ssh_directory=target)
            )["code"] == "project_not_found"
    assert (await rpc_error(state, "project.show", project_id="app"))["code"] == "access_denied"
    assert not (await rpc_result(state, "project.list", include_scan=True))["projects"]
    with bound_principal(HOST):
        state.event_bus = ServerEventBus()
        local = await rpc_result(state, "project.set", project_id="app", cwd=str(local_app))
        assert "ssh_directory" not in local["project"]
        assert state.runtime.projects.get("app").local_cwd == local_app
        assert [change["kind"] for change in resource_changes(state)] == ["projects", "skills"]
    state.runtime.projects.close()


@pytest.mark.asyncio
async def test_add_report_flags_unconfigured_model(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    repo = _make_repo(tmp_path, "vbot")
    _write_agent(repo, "weird.md", model="ghost/model-x")

    result = await rpc_result(state, "project.add", cwd=str(repo), display_name="vBot")

    assert result["scan"]["report"]["clean"] is False
    assert any(finding["type"] == "bad_model" for finding in result["scan"]["report"]["findings"])


@pytest.mark.asyncio
async def test_add_detects_mixed_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_state(tmp_path)
    repo = _make_repo(Path.home(), "repo")
    cwd = "~/repos/repo"
    _write_agent(repo, "builder.md")
    _write_claude_agent(repo, "reviewer.md", "reviewer")
    # An instruction file is no Source: the main instruction file loads on its own.
    (repo / "CLAUDE.md").write_text("Instructions", encoding="utf-8")
    detected = await rpc_result(state, "project.detect", cwd=cwd)
    assert detected == await rpc_result(state, "project.detect", cwd=str(repo))
    assert {item["id"] for item in detected["sources"]} == {"opencode.agents", "claude.agents"}
    result = await rpc_result(state, "project.add", cwd=cwd)
    assert result["project"]["cwd"] == str(repo.resolve())
    assert [member["agent_id"] for member in result["scan"]["team"]] == ["builder", "reviewer"]
    if os.name == "nt":
        # Match the isolated profile so Windows expands named homes.
        monkeypatch.setenv("USERNAME", Path.home().name)
        named = f"~{Path.home().name}/repos/repo"
        assert await rpc_result(state, "project.detect", cwd=named) == detected
        for invalid in ("~..", "~.", "~bad|name"):
            assert not (await rpc_result(state, "project.detect", cwd=invalid))["cwd_exists"]
    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    for missing in (str(tmp_path / "missing"), "~unknown/repo"):
        assert await rpc_result(state, "project.detect", cwd=missing) == {
            "cwd_exists": False,
            "sources": [],
        }


@pytest.mark.asyncio
async def test_a_refused_project_request_leaves_the_projects_unchanged(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    state, repo = await _vbot_state(tmp_path, "builder.md")
    fresh = str(_make_repo(tmp_path, "fresh"))
    missing = str(tmp_path / "nope")
    projects = state.runtime.projects
    before = projects.list()
    anchors = projects.data_dir / "projects"
    anchors_before = sorted(anchors.iterdir())
    changes_before = resource_changes(state)
    cases: list[tuple[str, JsonObject, str, str]] = [
        (
            "project.add",
            {"cwd": str(repo), "display_name": "vBot Two"},
            "project_already_exists",
            "",
        ),
        ("project.add", {"cwd": missing}, "invalid_request", missing),
        ("project.add", {"cwd": fresh, "display_name": "!!!"}, "invalid_request", ""),
        # The derived id would name a Windows device; another display_name helps.
        ("project.add", {"cwd": fresh, "display_name": "Aux"}, "invalid_request", "'Aux'"),
        ("project.add", {"cwd": fresh, "bogus": 1}, "invalid_request", "bogus"),
        (
            "project.add",
            {"cwd": fresh, "sources": "cursor"},
            "invalid_request",
            "sources",
        ),
        ("project.add", {"cwd": fresh, "default_temperature": 3.0}, "invalid_request", ""),
        # Bundled and global vBot Skills are not Project fields.
        (
            "project.add",
            {"cwd": fresh, "skills_bundled_enabled": ["pdf"]},
            "invalid_request",
            "skills_bundled_enabled",
        ),
        (
            "project.add",
            {"cwd": fresh, "skills_global_enabled": ["deploy"]},
            "invalid_request",
            "skills_global_enabled",
        ),
        (
            "project.add",
            {"cwd": fresh, "skills_project_disabled": [" "]},
            "invalid_request",
            "skills_project_disabled",
        ),
        ("project.detect", {"cwd": fresh, "bogus": 1}, "invalid_request", "bogus"),
        ("project.show", {"project_id": "ghost"}, "project_not_found", ""),
        # Ids are exact even where the filesystem would open ``vbot`` for ``VBOT``.
        ("project.show", {"project_id": "VBOT"}, "project_not_found", ""),
        ("project.set", {"project_id": "vbot"}, "invalid_request", ""),
        ("project.set", {"project_id": "vbot", "cwd": missing}, "invalid_request", ""),
        # The Project Tool Whitelist is gone; Team members' Tools are per Agent.
        (
            "project.set",
            {"project_id": "vbot", "allowed_tools": ["read"]},
            "invalid_request",
            "allowed_tools",
        ),
        (
            "project.set",
            {"project_id": "vbot", "default_thinking_effort": ""},
            "invalid_request",
            "",
        ),
        ("project.set", {"project_id": "vbot", "default_temperature": 3.0}, "invalid_request", ""),
        # The retired override method is gone from the method table.
        (
            "project.clear_model_override",
            {"project_id": "vbot", "agent_id": "builder"},
            "method_not_found",
            "",
        ),
    ]
    for method, params, code, named in cases:
        with subtests.test(method=method, params=params):
            error = await rpc_error(state, method, **params)
            assert error["code"] == code
            if named:
                assert named in error["message"]
            assert projects.list() == before
            assert sorted(anchors.iterdir()) == anchors_before
            assert resource_changes(state) == changes_before


# ---------------------------------------------------------------------------
# project.set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param(
            {"default_model": "openai/gpt-mini"}, {"default_model": "openai/gpt-mini"}, id="model"
        ),
        pytest.param({"display_name": None}, {"display_name": "vbot"}, id="clear-display-name"),
        pytest.param(
            {"skills_project_disabled": ["debugging"]},
            {"skills_project_disabled": ["debugging"]},
            id="skill-selection",
        ),
        pytest.param(
            {"default_temperature": 0.2, "default_top_p": 0.9, "default_thinking_effort": "low"},
            {"default_temperature": 0.2, "default_top_p": 0.9, "default_thinking_effort": "low"},
            id="sampling-and-thinking",
        ),
        pytest.param(
            {"default_thinking_effort": None},
            {"default_thinking_effort": None},
            id="clear-thinking",
        ),
    ],
)
async def test_set_changes_project_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: JsonObject, expected: JsonObject
) -> None:
    state, _repo = await _vbot_state(tmp_path, default_thinking_effort="high")

    updated = await rpc_result(state, "project.set", project_id="vbot", **changes)
    shown = await rpc_result(state, "project.show", project_id="vbot")
    # Older Anchors may omit their creation timestamp. The read-time default is
    # not a Project edit and must not evict Skill registries on an unchanged save.
    anchor = tmp_path / "data" / "projects" / "vbot" / "project.json"
    document = json.loads(anchor.read_text(encoding="utf-8"))
    del document["created_at"]
    anchor.write_text(json.dumps(document), encoding="utf-8")
    invalidated: list[str] = []
    state.runtime.invalidate_project_skills = invalidated.append
    monkeypatch.setattr("core.projects.store.utc_now_timestamp", lambda: "2040-01-01T00:00:00Z")
    retried = await rpc_result(state, "project.set", project_id="vbot", **changes)

    for field, value in expected.items():
        assert updated["project"][field] == value
        assert shown["project"][field] == value
    assert retried["project"]["updated_at"] == updated["project"]["updated_at"]
    assert invalidated == []


@pytest.mark.asyncio
async def test_project_set_reports_a_committed_update_when_the_preview_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _repo = await _vbot_state(tmp_path, "builder.md")
    state.event_bus = ServerEventBus()

    def unavailable(_project: Any) -> None:
        raise OSError("repository was unavailable while scanning")

    monkeypatch.setattr(state.runtime.agent_resolver, "scan_project_report", unavailable)

    result = await rpc_result(state, "project.set", project_id="vbot", display_name="Renamed")

    assert result["project"]["display_name"] == state.runtime.projects.get("vbot").display_name
    assert result["project"]["display_name"] == "Renamed"
    assert result["scan"] is None
    assert [change["kind"] for change in resource_changes(state)] == ["projects", "skills"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "invalidated"),
    [
        pytest.param({"default_model": "openai/gpt-mini"}, ["projects"], id="unrelated-field"),
        pytest.param(
            {"skills_project_disabled": ["debugging"]}, ["projects", "skills"], id="skill-selection"
        ),
        # The display name labels the Project's Skills in the inventory.
        pytest.param({"display_name": "Renamed"}, ["projects", "skills"], id="skill-origin"),
        pytest.param({"skills_project_disabled": []}, ["projects"], id="unchanged-skill-field"),
    ],
)
async def test_set_invalidates_the_skill_inventory_only_when_a_skill_field_changes(
    tmp_path: Path, changes: JsonObject, invalidated: list[str]
) -> None:
    state, _repo = await _vbot_state(tmp_path)
    state.event_bus = ServerEventBus()

    await rpc_result(state, "project.set", project_id="vbot", **changes)

    assert [change["kind"] for change in resource_changes(state)] == invalidated


@pytest.mark.asyncio
async def test_set_cwd_rescans_team(tmp_path: Path) -> None:
    state, _repo = await _vbot_state(tmp_path, "builder.md")
    moved = _make_repo(Path.home(), "vbot-moved", "builder.md", "tester.md")

    result = await rpc_result(state, "project.set", project_id="vbot", cwd="~/repos/vbot-moved")

    assert result["project"]["cwd"] == str(moved.resolve())
    assert _team(result) == ["builder", "tester"]


@pytest.mark.asyncio
async def test_set_sources_switches_team_without_restart(tmp_path: Path) -> None:
    # A format switch invalidates like a cwd change, so the returned scan (and any
    # later show) reflects the other format's team immediately.
    state, repo = await _vbot_state(tmp_path, "builder.md")
    _write_claude_agent(repo, "reviewer.md", "reviewer")

    switched = await rpc_result(
        state,
        "project.set",
        project_id="vbot",
        sources=[
            {"id": "claude.agents", "enabled": True},
            {"id": "opencode.agents", "enabled": False},
        ],
    )
    shown = await rpc_result(state, "project.show", project_id="vbot")

    assert switched["project"]["sources"] == [
        {"id": "claude.agents", "enabled": True},
        {"id": "opencode.agents", "enabled": False},
    ]
    assert _team(switched) == ["reviewer"]
    assert _team(shown) == ["reviewer"]


@pytest.mark.asyncio
async def test_set_adopts_skill_folders_inside_and_outside_the_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A folder inside the repository is stored relative to it, one elsewhere
    # absolute; a folder that is gone stays listed with a finding instead of
    # failing the Project.
    state, repo = await _vbot_state(tmp_path, "builder.md")
    _write_skill(repo / ".vbot/skills", "review", "Repository review.")
    outside = tmp_path / "shared-skills"
    _write_skill(outside, "review", "Shared review.")
    _write_skill(outside, "deploy", "Shared deploy.")

    added = await rpc_result(
        state,
        "project.set",
        project_id="vbot",
        sources=[
            {"id": f"folder:{repo / '.vbot' / 'skills'}", "enabled": True},
            {"id": f"folder:{outside}", "enabled": True},
        ],
    )
    stored = [source["id"] for source in added["project"]["sources"]]
    duplicate = await rpc_error(
        state,
        "project.set",
        project_id="vbot",
        sources=[*added["project"]["sources"], {"id": "folder:.vbot/skills/", "enabled": True}],
    )
    missing = await rpc_error(
        state,
        "project.set",
        project_id="vbot",
        sources=[{"id": "folder:nowhere", "enabled": True}],
    )

    def unreadable(_path: Path) -> bool:
        raise PermissionError("test folder unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("core.projects.sources.catalog.is_dir_strict", unreadable)
        unavailable = await rpc_error(
            state, "project.set", project_id="vbot", sources=[{"id": "folder:blocked"}]
        )
    assert unavailable["code"] == "invalid_request"
    shutil.rmtree(repo / ".vbot")
    gone = await rpc_result(state, "project.show", project_id="vbot")

    assert stored == ["folder:.vbot/skills", f"folder:{outside.resolve().as_posix()}"]
    assert [(row["kind"], row["detected"], row["skills"]) for row in added["scan"]["sources"]] == [
        ("skills", True, 1),
        ("skills", True, 2),
    ]
    assert "already a Source" in duplicate["message"]
    assert "not an existing directory: nowhere" in missing["message"]
    # Opening the Project appends its detected Agent Source behind the folders.
    assert [source["id"] for source in gone["project"]["sources"]][:2] == stored
    assert [row["detected"] for row in gone["scan"]["sources"]][:2] == [False, True]
    assert "Skill folder not found: .vbot/skills" in [
        finding["detail"] for finding in gone["scan"]["report"]["findings"]
    ]


# ---------------------------------------------------------------------------
# project.show / project.list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_show_rescans_repo_changes(tmp_path: Path) -> None:
    state, repo = await _vbot_state(tmp_path, "builder.md")
    _write_agent(repo, "tester.md")

    result = await rpc_result(state, "project.show", project_id="vbot")

    assert result["project"]["project_id"] == "vbot"
    assert _team(result) == ["builder", "tester"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "writes"),
    [
        ("project.show", {"project_id": "vbot"}, False),
        ("project.add", {"display_name": "Other"}, True),
        ("project.set", {"project_id": "vbot", "display_name": "Renamed"}, True),
        (
            "project.set_override",
            {"project_id": "vbot", "agent_id": "builder", "field": "temperature", "value": 0.4},
            True,
        ),
    ],
)
async def test_project_requests_scan_and_write_off_the_event_loop(
    tmp_path: Path, method: str, params: JsonObject, writes: bool
) -> None:
    state, _repo = await _vbot_state(tmp_path, "builder.md")
    if method == "project.add":
        params = {**params, "cwd": str(_make_repo(tmp_path, "other", "builder.md"))}
    resolver = state.runtime.agent_resolver
    scan_project_report = resolver.scan_project_report
    projects = state.runtime.projects
    write_project = projects._write_project
    entered = threading.Event()
    release = threading.Event()
    threads: list[int] = []
    write_threads: list[int] = []

    def blocked_scan(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        entered.set()
        release.wait(timeout=5)
        return scan_project_report(*args, **kwargs)

    def recorded_write(project: Any, **kwargs: Any) -> None:
        write_threads.append(threading.get_ident())
        write_project(project, **kwargs)

    resolver.scan_project_report = blocked_scan
    projects._write_project = recorded_write
    requesting = asyncio.create_task(rpc_result(state, method, **params))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        loop = asyncio.get_running_loop()
        ticked_at = loop.time()
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert loop.time() - ticked_at < 1
        assert not requesting.done()
    finally:
        release.set()

    result = await asyncio.wait_for(requesting, timeout=5)
    assert _team(result) == ["builder"]
    assert threads and threading.get_ident() not in threads
    assert bool(write_threads) is writes
    assert threading.get_ident() not in write_threads


@pytest.mark.asyncio
async def test_saved_project_scan_allows_other_edits_and_follows_a_repoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, original = await _vbot_state(tmp_path, "builder.md")
    other = _make_repo(tmp_path, "other", "healthy.md")
    replacement = _make_repo(tmp_path, "replacement", "reviewer.md")
    await rpc_result(state, "project.add", cwd=str(other))
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    resolver = state.runtime.agent_resolver
    scan = resolver.scan_project_report

    def held(project, *args, **kwargs):
        if Path(project.cwd) == original:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
        return scan(project, *args, **kwargs)

    monkeypatch.setattr(resolver, "scan_project_report", held)
    pending = asyncio.create_task(
        rpc_result(state, "project.set", project_id="vbot", display_name="Renamed")
    )
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            healthy = await rpc_result(
                state, "project.set", project_id="other", display_name="Independent"
            )
            assert healthy["project"]["display_name"] == "Independent"
            moved = await rpc_result(state, "project.set", project_id="vbot", cwd=str(replacement))
            assert _team(moved) == ["reviewer"]
    finally:
        release.set()
    first = await pending
    assert first["project"] == moved["project"]
    assert _team(first) == ["reviewer"]


@pytest.mark.asyncio
async def test_show_drops_team_cache_so_a_new_repo_agent_resolves(tmp_path: Path) -> None:
    # Open drops the Team cache together with the skill cache, so an agent added to
    # the repo after an earlier run resolves on the next run instead of being
    # rejected by a stale Team cache.
    state, repo = await _vbot_state(tmp_path, "builder.md")
    resolver = state.runtime.agent_resolver
    resolver.resolve_agent("vbot", "builder")
    _write_agent(repo, "tester.md")

    await rpc_result(state, "project.show", project_id="vbot")

    assert resolver.resolve_agent("vbot", "tester").id == "tester"


@pytest.mark.asyncio
async def test_show_reloads_skills_and_reports_the_editor_skill_pool(tmp_path: Path) -> None:
    state, _repo = await _vbot_state(tmp_path, "builder.md")
    reload_calls: list[bool] = []

    async def reload_skills_async(*, only_if_changed: bool = False) -> None:
        reload_calls.append(only_if_changed)

    state.runtime.reload_skills_async = reload_skills_async
    refreshed: list[Any] = []
    state.runtime.refresh_project_skills = refreshed.append
    # The Skill runtime supplies the Project's own Skills; the editor response
    # projects each entry to name and description.
    state.runtime.project_skill_pool = lambda _project_id: [
        SimpleNamespace(name="glossary", description="Maintain the glossary."),
        SimpleNamespace(name="refactoring", description="Refactor code safely."),
    ]

    result = await rpc_result(state, "project.show", project_id="vbot")

    # A show reloads the global registry, so a hand-dropped global skill surfaces
    # without a restart, and rescans the Project's own Skills from its Sources.
    assert reload_calls == [True]
    assert [project.project_id for project in refreshed] == ["vbot"]
    assert result["scan"]["skills"] == [
        {"name": "glossary", "description": "Maintain the glossary."},
        {"name": "refactoring", "description": "Refactor code safely."},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["show", "legacy_list"])
async def test_repository_scans_leave_independent_project_rpcs_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    from core.projects import source_migration, sources

    state, slow = await _vbot_state(tmp_path, "builder.md")
    healthy = _make_repo(tmp_path, "healthy", "reviewer.md")
    await rpc_result(state, "project.add", cwd=str(healthy))
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    slow_scans = 0

    inspect: Any
    if blocked == "legacy_list":
        anchor = state.runtime.projects.data_dir / "projects" / "vbot" / "project.json"
        data = json.loads(anchor.read_text("utf-8"))
        del data["sources"]
        anchor.write_text(json.dumps(data), encoding="utf-8")
        inspect = source_migration.is_dir_strict
    else:
        inspect = sources.detect_sources

    def held(path, *args, **kwargs):
        nonlocal slow_scans
        if path == slow or path.is_relative_to(slow):
            slow_scans += 1
            if slow_scans == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
        return inspect(path, *args, **kwargs)

    if blocked == "legacy_list":
        monkeypatch.setattr(source_migration, "is_dir_strict", held)
        requests = [rpc_result(state, "project.list", include_scan=scan) for scan in (True, False)]
    else:
        monkeypatch.setattr(sources, "detect_sources", held)
        requests = [rpc_result(state, "project.show", project_id="vbot") for _ in range(2)]

    pending = [asyncio.create_task(request) for request in requests]
    try:
        async with asyncio.timeout(4):
            await entered.wait()
            if blocked == "show":
                cached = asyncio.create_task(rpc_result(state, "project.list", include_scan=True))
                pending.append(cached)
                plain = await rpc_result(state, "project.list")
                assert [row["project_id"] for row in plain["projects"]] == ["healthy", "vbot"]
            shown = await rpc_result(state, "project.show", project_id="healthy")
            assert _team(shown) == ["reviewer"]
            assert (await rpc_result(state, "project.detect", cwd=str(healthy)))["cwd_exists"]
            assert slow_scans == 1
            if blocked == "show":
                replacement = _make_repo(tmp_path, "replacement", "new.md")
                await rpc_result(state, "project.set", project_id="vbot", cwd=str(replacement))
    finally:
        release.set()
        results = await asyncio.gather(*pending)
    if blocked == "show":
        assert [_team(item) for item in results[:2]] == [["new"], ["new"]]
        row = next(item for item in results[2]["projects"] if item["project_id"] == "vbot")
        assert _team(row) == ["new"]


@pytest.mark.asyncio
async def test_list_returns_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_state(tmp_path)
    await rpc_result(
        state, "project.add", cwd=str(_make_repo(tmp_path, "alpha")), display_name="Alpha"
    )
    await rpc_result(
        state, "project.add", cwd=str(_make_repo(tmp_path, "beta")), display_name="Beta"
    )

    result = await rpc_result(state, "project.list")

    assert [project["project_id"] for project in result["projects"]] == ["alpha", "beta"]
    assert all("scan" not in project for project in result["projects"])
    assert result["order_revision"] == 0
    assert not result.get("incomplete")
    unavailable = state.runtime.projects.data_dir / "projects" / "beta" / "project.json"
    read_text = Path.read_text

    def read_project(path, *args, **kwargs):
        if path == unavailable:
            raise OSError("Project file offline")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_project)
    listed = await rpc_result(state, "project.list")
    assert [row["project_id"] for row in listed["projects"]] == ["alpha"]
    assert listed["incomplete"] is True
    await rpc_error(state, "project.reorder", project_ids=["alpha"], expected_revision=0)
    assert not (state.runtime.projects.data_dir / "projects" / "order.json").exists()
    monkeypatch.setattr(Path, "read_text", read_text)
    assert await rpc_result(state, "project.list") == result


@pytest.mark.asyncio
async def test_reorder_stores_the_order_that_project_list_returns(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    for name in ("alpha", "beta"):
        await rpc_result(state, "project.add", cwd=str(_make_repo(tmp_path, name)))
    changes_before = len(resource_changes(state))

    reordered = await rpc_result(
        state, "project.reorder", project_ids=["beta", "alpha"], expected_revision=0
    )
    stale = await rpc_error(
        state, "project.reorder", project_ids=["alpha", "beta"], expected_revision=0
    )
    listed = await rpc_result(state, "project.list")

    assert [project["project_id"] for project in reordered["projects"]] == ["beta", "alpha"]
    assert reordered["order_revision"] == 1
    assert [change["kind"] for change in resource_changes(state)[changes_before:]] == ["projects"]
    assert stale["code"] == "project_order_conflict"
    assert [project["project_id"] for project in listed["projects"]] == ["beta", "alpha"]
    assert listed["order_revision"] == 1


@pytest.mark.asyncio
async def test_list_with_scan_reports_cached_teams_without_rescanning(tmp_path: Path) -> None:
    state, repo = await _vbot_state(tmp_path, "builder.md")
    await rpc_result(
        state, "project.add", cwd=str(_make_repo(tmp_path, "empty")), display_name="Empty"
    )
    resolver = state.runtime.agent_resolver
    await rpc_result(state, "project.list", include_scan=True)
    # Once cached, a repo change shows only after an open re-scans it.
    _write_agent(repo, "tester.md")
    scans: list[str] = []
    scan_project_report = resolver.scan_project_report

    def recorded_scan(project: Any) -> Any:
        scans.append(project.project_id)
        return scan_project_report(project)

    resolver.scan_project_report = recorded_scan

    listed = await rpc_result(state, "project.list", include_scan=True)

    by_id = {project["project_id"]: project for project in listed["projects"]}
    assert scans == []
    assert _team(by_id["vbot"]) == ["builder"]
    # The same Team + report shape as project.show, without its skill pool.
    assert "effective" in by_id["vbot"]["scan"]["team"][0]
    assert isinstance(by_id["vbot"]["scan"]["report"]["clean"], bool)
    assert _team(by_id["empty"]) == []
    assert "skills" not in by_id["vbot"]["scan"]

    await rpc_result(state, "project.show", project_id="vbot")
    relisted = await rpc_result(state, "project.list", include_scan=True)

    assert _team(next(p for p in relisted["projects"] if p["project_id"] == "vbot")) == [
        "builder",
        "tester",
    ]


# ---------------------------------------------------------------------------
# Per-Project skill cache over a real Runtime
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listing_checks_team_preloads_after_a_package_switch_without_dialling_ssh(
    initialized_runtime_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from core.computers.ssh import SshDirectory
    from server.access import bound_principal
    from server.access._principal import HOST
    from tests.core.projects.ssh_repository_support import Files

    files = Files()
    files.files[".claude/agents/reviewer.md"] = (
        b"---\nname: reviewer\ndescription: Review.\nskills: [check]\n---\nReview."
    )
    for source in (".agents", ".claude"):
        files.files[f"{source}/skills/check/SKILL.md"] = (
            b"---\nname: check\ndescription: Check.\n---\nBody."
        )
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    try:
        state = SimpleNamespace(
            runtime=runtime, event_bus=ServerEventBus(), agent_delete_lock=asyncio.Lock()
        )
        with bound_principal(HOST):
            monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
            runtime.projects.create("p", "P", "/repo", ssh_directory=SshDirectory("work", "/repo"))
            shown = await rpc_result(state, "project.show", project_id="p")
            assert _team(shown) == ["reviewer"]
            inventory = await rpc_result(state, "skill.inventory", include_usage=False)
            packages = [entry["id"] for entry in inventory["skills"] if entry["project_id"] == "p"]
            monkeypatch.setattr(SshDirectory, "sftp", lambda *_: pytest.fail("unexpected SSH read"))
            for package, expected in zip(packages, ["ready", "limited"], strict=True):
                await rpc_result(state, "skill.set_disabled", id=package, disabled=True)
                listed = await rpc_result(state, "project.list", include_scan=True)
                scan = listed["projects"][0]["scan"]
                assert scan["team"][0]["status"] == expected
                assert not any(
                    item["type"] == "skill_collision" for item in scan["report"]["findings"]
                )
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_project_skill_cache_follows_settings_and_repo_changes(
    tmp_path: Path, initialized_runtime_config: Config
) -> None:
    # The minimal ``_make_state`` runtime has no skill seam, so this one test starts
    # a real test-mode Runtime to exercise the per-Project skill cache behind
    # ``skills_for`` and ``project_skill_names`` end to end.
    logging.getLogger("vbot").handlers = []
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    try:
        state = SimpleNamespace(
            runtime=runtime,
            event_bus=ServerEventBus(),
            agent_delete_lock=asyncio.Lock(),
            server_bind={"listen_host": "127.0.0.1", "listen_port": 8420, "port_source": "default"},
        )
        repo = _make_repo(tmp_path, "repo")
        _write_project_skill(repo, "project-playbook", "Project instructions")
        global_root = runtime.global_skills_dir / "global-playbook"
        global_root.mkdir(parents=True)
        (global_root / "SKILL.md").write_text(
            "---\nname: global-playbook\ndescription: Global instructions\n---\nBody.\n",
            encoding="utf-8",
        )
        runtime.reload_skills()
        runtime.projects.create("p", "P", repo)

        def allowed() -> set[str]:
            return {skill.name for skill in runtime.skills_for("p", "main").filter_allowed([])}

        initial = allowed()
        await rpc_result(
            state, "project.set", project_id="p", skills_project_disabled=["project-playbook"]
        )
        disabled = allowed()
        await rpc_result(
            state,
            "project.set",
            project_id="p",
            skills_project_disabled=[],
        )
        re_enabled = allowed()
        runtime.projects.create("other", "Other", _make_repo(tmp_path, "other"))
        unrelated = runtime.skills_for("other", "main")
        global_registry = runtime.skills
        # A skill added to the repo after the cache was primed surfaces on the next
        # open, in both the editor pool and the resolver's skill input.
        _write_project_skill(repo, "beta", "Beta playbook.")
        shown = await rpc_result(state, "project.show", project_id="p")

        assert initial == {"project-playbook"}
        assert disabled == set()
        assert re_enabled == {"project-playbook"}
        assert shown["scan"]["skills"] == [
            {"name": "beta", "description": "Beta playbook."},
            {"name": "project-playbook", "description": "Project instructions"},
        ]
        assert runtime.project_skill_names("p") == frozenset({"project-playbook", "beta"})
        # An unchanged global catalog must not invalidate unrelated scopes.
        assert runtime.skills is global_registry
        assert runtime.skills_for("other", "main") is unrelated
        await rpc_result(state, "project.show", project_id="p")
        assert runtime.skills_for("other", "main") is unrelated

        # A real external global edit still reaches the global catalog when the
        # Project opens, without an explicit global reload.
        (global_root / "SKILL.md").write_text(
            "---\nname: global-playbook\ndescription: Changed fixture\n---\nBody.\n",
            encoding="utf-8",
        )
        await rpc_result(state, "project.show", project_id="p")
        assert runtime.skills.get("global-playbook").description == "Changed fixture"
        assert runtime.skills is not global_registry
        assert runtime.skills_for("other", "main") is not unrelated
        assert runtime.skills_for("other", "main").get("global-playbook").description == (
            "Changed fixture"
        )

        # A package switch and an existing name-wide Project exclusion are
        # independent, even for a client that never sends package selections.
        _write_skill(repo / ".agents/skills", "project-playbook", "Alternate")
        await rpc_result(
            state,
            "project.set",
            project_id="p",
            sources=[{"id": "opencode.skills"}, {"id": "shared.skills"}],
            skills_project_disabled=["project-playbook"],
        )
        inventory = await rpc_result(state, "skill.inventory", include_usage=False)
        entries = {
            row["source_label"]: row["id"]
            for row in inventory["skills"]
            if row["project_id"] == "p" and row["name"] == "project-playbook"
        }
        original = entries[".opencode/skills/project-playbook"]
        alternate = entries[".agents/skills/project-playbook"]
        pool = next(project for project in inventory["projects"] if project["project_id"] == "p")
        assert pool["skills"][-1] == {
            "name": "project-playbook",
            "active": False,
            "package_id": original,
            "next_package_id": alternate,
        }
        await rpc_result(state, "skill.set_disabled", id=original, disabled=True)
        assert allowed() == {"beta"}
        listed = await rpc_result(state, "project.list", include_scan=True)
        scan = next(row["scan"] for row in listed["projects"] if row["project_id"] == "p")
        assert not any(
            finding["type"] == "skill_collision" for finding in scan["report"]["findings"]
        )
        assert runtime.projects.get("p").skills_project_disabled == ["project-playbook"]
        shown = await rpc_result(state, "project.set", project_id="p", skills_project_disabled=[])
        assert shown["scan"]["skills"][-1]["description"] == "Alternate"
        assert runtime.skills_for("p", "main").get("project-playbook").description == "Alternate"
        await rpc_result(state, "skill.set_disabled", id=original, disabled=False)
        assert (
            runtime.skills_for("p", "main").get("project-playbook").description
            == "Project instructions"
        )
    finally:
        await runtime.aclose()
