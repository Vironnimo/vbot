"""Config-Agent Tool and Skill resolution tests."""

import asyncio
import threading
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from core.agents.temporary import TemporaryAgent, TemporaryAgentConfig, TemporaryAgentRegistry
from core.computers.ssh import SshDirectory
from core.database import DatabaseUnavailableError
from core.permissions import (
    BoundaryContext,
    PermissionBoundary,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects import AgentOverrides, AgentResolutionError, ModelConfigurationError
from core.projects.projects import ProjectError
from core.projects.resolver import AgentResolver
from core.sessions import ChatSessionManager, SessionAddress
from core.settings.agent_defaults import SHIPPED_AGENT_TOOLS
from core.tools.availability import ToolAccess, resolve_tool_access
from tests.core.projects.ssh_repository_support import Files

from .resolver_test_support import (
    AgentStore,
    ConfigAgent,
    Path,
    ProjectStore,
    _openai_configured,
    _project,
    _resolver,
    _write_agent,
)
from .resolver_test_support import agents as agents
from .resolver_test_support import data_dir as data_dir
from .resolver_test_support import projects as projects
from .resolver_test_support import repo as repo
from .resolver_test_support import template_dir as template_dir


@pytest.mark.asyncio
async def test_stalled_repositories_leave_unrelated_agent_resolution_available(
    agents: AgentStore, projects: ProjectStore, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    local = _project(projects, repo)
    selection = [source.to_dict() for source in local.sources]
    healthy_repo = repo.parent / "healthy"
    _write_agent(healthy_repo, "builder.md", model="openai/gpt-5.2")
    projects.create("healthy", "Healthy", healthy_repo)
    agents.create("operator", model="openai/gpt-5.2")
    resolver = _resolver(agents, projects, _openai_configured())
    assert (await resolver.resolve_agent_async("vbot", "builder")).id == "builder"
    files = Files()
    files.files[".opencode/agents/builder.md"] = profile.read_bytes()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    slow_hosts = ("offline-a", "offline-b", "offline-c", "offline-d")
    entered = {name: asyncio.Event() for name in (*slow_hosts, "vbot")}
    for name in (*slow_hosts, "online"):
        projects.create(
            name, name, "/repo", ssh_directory=SshDirectory(name, "/repo"), sources=selection
        )

    def connect(directory: SshDirectory) -> Any:
        if directory.host in entered:
            loop.call_soon_threadsafe(entered[directory.host].set)
            assert release.wait(10)
        return nullcontext(files)

    open_file = Path.open

    def open_profile(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == profile:
            loop.call_soon_threadsafe(entered["vbot"].set)
            assert release.wait(10)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(SshDirectory, "sftp", connect)
    monkeypatch.setattr(Path, "open", open_profile)
    blocked = [
        asyncio.create_task(resolver.resolve_agent_async(name, "builder"))
        for name in (*slow_hosts, "vbot")
    ]
    try:
        async with asyncio.timeout(4):
            await asyncio.gather(*(event.wait() for event in entered.values()))
            healthy = await asyncio.gather(
                resolver.resolve_agent_async("healthy", "builder"),
                resolver.resolve_delegated_agent_async(
                    "online", "builder", caller_model="openai/gpt-5.2"
                ),
                resolver.resolve_agent_async(None, "operator"),
            )
        assert [agent.id for agent in healthy] == ["builder", "builder", "operator"]
    finally:
        release.set()
        await asyncio.gather(*blocked)


def test_config_agent_resolves_to_runnable_runtime_agent(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    # Arrange
    _write_agent(repo, "builder.md", model="openai/gpt-5.2", body="You build.")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())

    # Act
    runtime_agent = resolver.resolve_agent(project.project_id, "builder")

    # Assert
    assert isinstance(runtime_agent, ConfigAgent)
    assert runtime_agent.id == "builder"
    assert runtime_agent.model == "openai/gpt-5.2"
    assert runtime_agent.body == "You build.\n"
    # Project Agents have no personal Workspace or Memory. A repository Agent
    # without a Tool list inherits the shared default Tools.
    assert runtime_agent.workspace == ""
    assert runtime_agent.memory_prompt_mode == "off"
    assert runtime_agent.project_memory_enabled is True
    assert runtime_agent.tool_access == ToolAccess(
        mode="selected",
        allowed=SHIPPED_AGENT_TOOLS,
    )
    # No project skills and nothing opted in → the agent has zero skills.
    assert runtime_agent.allowed_skills == []
    assert runtime_agent.tools == {"subagent": {"allowed_agents": []}}
    assert runtime_agent.fallback_models == []
    assert runtime_agent.thinking_effort is None
    projects.set_override(project.project_id, "builder", "project_memory_enabled", False)
    assert resolver.resolve_agent(project.project_id, "builder").project_memory_enabled is False
    assert resolver.effective_config(project.project_id, "builder")["project_memory_enabled"] == {
        "value": False,
        "source": "override",
    }
    projects.clear_override(project.project_id, "builder", "project_memory_enabled")
    assert resolver.resolve_agent(project.project_id, "builder").project_memory_enabled is True


@pytest.mark.parametrize("model", ["openai/gpt-5.2", "openai/unavailable"])
def test_config_agent_session_overrides_change_only_the_runtime_view(
    agents: AgentStore, projects: ProjectStore, repo: Path, model: str
) -> None:
    _write_agent(
        repo,
        "builder.md",
        model=model,
        reasoning_effort="low",
    )
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    session = agents._session_manager().create("builder", project_id=project.project_id)
    resolver.update_session_overrides(
        SessionAddress(project.project_id, "builder", session.id),
        {"model": "openai/gpt-mini", "thinking_effort": "high"},
    )

    for kwargs in (
        {"session_id": session.id},
        {"new_session_overrides": AgentOverrides(model="openai/gpt-mini", thinking_effort="high")},
    ):
        for overridden in (
            resolver.resolve_agent(project.project_id, "builder", **kwargs),
            asyncio.run(resolver.resolve_agent_async(project.project_id, "builder", **kwargs)),
        ):
            assert isinstance(overridden, ConfigAgent)
            assert overridden.model == "openai/gpt-mini"
            assert overridden.thinking_effort == "high"
    assert resolver.effective_config(project.project_id, "builder", session_id=session.id)[
        "model"
    ] == {
        "value": "openai/gpt-mini",
        "source": "session",
    }
    if model == "openai/unavailable":
        with pytest.raises(AgentResolutionError):
            resolver.resolve_agent(project.project_id, "builder")
    else:
        configured = resolver.resolve_agent(project.project_id, "builder")
        assert isinstance(configured, ConfigAgent)
        assert isinstance(overridden, ConfigAgent)
        assert configured.model == model
        assert configured.thinking_effort == "low"
        assert overridden.tool_access == configured.tool_access
        assert overridden.body == configured.body
    for resolve in (resolver.resolve_agent, resolver.resolve_agent_async):
        with pytest.raises(ModelConfigurationError):
            result = resolve(
                project.project_id,
                "builder",
                new_session_overrides=AgentOverrides(model="openai/missing"),
            )
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        result = resolve(
            project.project_id,
            "builder",
            new_session_overrides=AgentOverrides(model="openai/missing"),
            require_model=False,
        )
        inspected = asyncio.run(result) if asyncio.iscoroutine(result) else result
        assert inspected.model == "openai/missing"


def test_temporary_profile_keeps_its_selection_inside_a_narrower_project(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    project = _project(projects, repo)
    project = projects.update(
        project.project_id,
        skills_global_enabled=["global-skill"],
        skills_project_disabled=["disabled-skill"],
    )
    temporary = TemporaryAgent(
        id="temporary",
        name="temporary",
        model="openai/gpt-5.2",
        cwd=repo,
        tool_access=ToolAccess(
            mode="all",
            denied=("grep",),
            granted=("write", "read"),
        ),
        allowed_skills=["*"],
        tools={"read": {"safe": True}, "write": {"unsafe": True}},
        fallback_models=[],
    )
    resolver = AgentResolver(
        agents,
        projects,
        _openai_configured(),
        lambda: {},
        project_skill_names=lambda _project_id: frozenset({"project-skill", "disabled-skill"}),
        temporary_agents=SimpleNamespace(resolve=lambda *_args, **_kwargs: temporary),
        sessions=agents._session_manager(),
    )
    address = SessionAddress(project.project_id, "temporary", "session")
    agents._session_manager().create(
        "temporary", session_id="session", project_id=project.project_id
    )
    resolver.update_session_overrides(
        address, {"model": "openai/gpt-mini", "thinking_effort": "high"}
    )

    resolved = resolver.resolve_temporary_agent(
        address, generation_id="generation", session=address
    )

    assert resolved.model == "openai/gpt-mini"
    assert resolved.thinking_effort == "high"
    # The Project's Tool and Skill whitelists bound its Team, not a temporary
    # Agent's own selection.
    assert resolved.tool_access == temporary.tool_access
    assert resolved.tools == temporary.tools
    assert resolved.allowed_skills == ["*"]
    assert resolved.workspace == ""
    assert resolved.root_project_id is None
    assert resolved.custom_system_prompt_enabled is False
    from core.agents.temporary import TemporaryAgentConfig

    preview = resolver.preview_temporary_agent(
        TemporaryAgentConfig(
            model=temporary.model,
            cwd=repo,
            tool_access=temporary.tool_access,
            allowed_skills=temporary.allowed_skills,
            tools=temporary.tools,
            name=temporary.name,
            prompt_blocks=["core:working_project"],
        ),
        project.project_id,
    )
    assert preview.tool_access == resolved.tool_access
    assert preview.allowed_skills == resolved.allowed_skills
    assert preview.tools == resolved.tools
    assert preview.prompt_blocks == ["core:working_project"]


def test_identity_profile_snapshots_an_agent_bounded_by_the_owner_selection(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    project = _project(projects, repo)
    agents.create(
        "reviewer",
        "Reviewer",
        model="openai/gpt-5.2",
        fallback_models=["openai/gpt-mini"],
        temperature=0.2,
        thinking_effort="high",
        tool_access=ToolAccess(mode="selected", allowed=("read", "grep", "bash")),
        allowed_skills=["*"],
        excluded_skills=["private"],
        tools={"bash": {"allowed_env": ["CI"]}},
    )
    soul = agents.read_soul("reviewer")
    agents.write_soul("reviewer", "You review carefully.", expected_revision=soul.revision)
    resolver = _resolver(
        agents,
        projects,
        _openai_configured(),
        skill_pool_names=lambda project_id: (
            frozenset({"global", "private"})
            | ({"review"} if project_id == project.project_id else set())
        ),
    )
    config = TemporaryAgentConfig(
        model="",
        cwd=repo,
        tool_access=ToolAccess(mode="all", denied=("bash",)),
        allowed_skills=["*"],
        tools={},
        name="Reviewer",
        instructions="Review the Factory candidate.",
        identity_profile="reviewer",
    )

    prepared = resolver.prepare_temporary_config(config, project.project_id)

    assert (prepared.model, prepared.fallback_models) == ("openai/gpt-5.2", ["openai/gpt-mini"])
    assert (prepared.temperature, prepared.thinking_effort) == (0.2, "high")
    # The Agent's selection, narrowed by the owner's denial.
    assert prepared.tool_access.mode == "selected"
    assert prepared.tool_access.allowed == ("grep", "read")
    assert "bash" in prepared.tool_access.denied
    assert prepared.allowed_skills == ["global", "review"]
    assert resolver.prepare_temporary_config(config, None).allowed_skills == ["global"]
    assert prepared.tools == {"bash": {"allowed_env": ["CI"]}}
    assert prepared.instructions == "You review carefully.\n\nReview the Factory candidate."
    assert prepared.identity_profile == "reviewer"

    chosen = resolver.prepare_temporary_config(
        replace(
            config,
            model="openai/gpt-mini",
            model_override="openai/gpt-mini",
            thinking_effort_override="low",
        ),
        project.project_id,
    )
    assert (chosen.model, chosen.thinking_effort) == ("openai/gpt-mini", "low")
    assert chosen.model_override is chosen.thinking_effort_override is None

    agents.ensure_builtin_agents()
    with pytest.raises(AgentResolutionError, match="Built-in"):
        resolver.prepare_temporary_config(
            replace(config, identity_profile="librarian"), project.project_id
        )
    with pytest.raises(ValueError, match="either"):
        replace(config, repository_profile="reviewer")


@pytest.mark.asyncio
async def test_async_temporary_resolution_reads_the_binding_on_the_session_pool(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(projects, repo)
    sessions = ChatSessionManager(data_dir)
    registry = TemporaryAgentRegistry(sessions)
    binding = registry.create(
        owner_name="extension",
        group_id="group",
        participant_id="participant",
        config=TemporaryAgentConfig(
            model="openai/gpt-5.2",
            cwd=repo,
            tool_access=ToolAccess(mode="selected", allowed=("read",)),
            allowed_skills=[],
            tools={},
            name="Participant",
        ),
        project_id=project.project_id,
    )
    resolver = AgentResolver(
        agents, projects, _openai_configured(), lambda: {}, temporary_agents=registry
    )
    threads: dict[str, str] = {}
    resolve_binding = registry.resolve
    require_project = resolver._temporary_resolution._require_project

    def recording_resolve(*args: Any, **kwargs: Any) -> Any:
        threads["binding"] = threading.current_thread().name
        return resolve_binding(*args, **kwargs)

    def recording_project(*args: Any) -> Any:
        threads["project"] = threading.current_thread().name
        return require_project(*args)

    monkeypatch.setattr(registry, "resolve", recording_resolve)
    monkeypatch.setattr(resolver._temporary_resolution, "_require_project", recording_project)
    try:
        resolved = await resolver.resolve_temporary_agent_async(
            binding.address,
            generation_id=binding.generation_id,
            session=binding.address,
            session_overrides=AgentOverrides(permission_rules={"write": "scratch"}),
        )

        assert resolved.id == binding.address.agent_id
        assert resolved.tool_access == ToolAccess(mode="selected", allowed=("read",))
        assert (
            resolved.permission_rules is not None and resolved.permission_rules.write == "scratch"
        )
        assert threads["binding"].startswith("vbot-db-sessions")
        assert threads["project"].startswith("vbot-agent-resolution")

        sessions.close()
        with pytest.raises(DatabaseUnavailableError):
            await resolver.resolve_temporary_agent_async(
                binding.address, generation_id=binding.generation_id
            )
    finally:
        sessions.close()


_BASE_TOOLS = SHIPPED_AGENT_TOOLS


@pytest.mark.parametrize(
    ("permission", "tool_access"),
    [
        # permission.edit covers file mutation, so it removes apply_patch.
        pytest.param(
            {"edit": "deny", "webfetch": "deny", "websearch": "deny", "task": "deny"},
            ToolAccess(
                mode="selected",
                allowed=tuple(
                    tool
                    for tool in _BASE_TOOLS
                    if tool not in {"apply_patch", "web_fetch", "web_search", "subagent"}
                ),
                denied=("apply_patch", "subagent", "web_fetch", "web_search"),
            ),
            id="explorer-denials",
        ),
        pytest.param(
            {"task": "deny"},
            ToolAccess(
                mode="selected",
                allowed=tuple(tool for tool in _BASE_TOOLS if tool != "subagent"),
                denied=("subagent",),
            ),
            id="builder-denial",
        ),
    ],
)
def test_repository_denials_narrow_the_shared_default_tools(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    permission: dict[str, str] | None,
    tool_access: ToolAccess,
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2", permission=permission)
    _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())

    actual = resolver.resolve_agent("vbot", "builder").tool_access
    expected = set(tool_access.allowed) | (
        {"edit", "write"} if actual.fixed and "apply_patch" in tool_access.allowed else set()
    )
    assert set(actual.allowed) == expected
    assert not set(actual.allowed) & set(tool_access.denied)


@pytest.mark.parametrize(
    ("default", "expected"),
    [
        pytest.param(
            {"mode": "selected", "allowed": ["read", "bash", "analyze_image"]},
            ToolAccess(mode="selected", allowed=("read", "bash", "analyze_image")),
            id="selected",
        ),
        # all is every registered Tool; its denials stay denied (followers too).
        pytest.param(
            {"mode": "all", "denied": ["bash"]},
            ToolAccess(mode="selected", allowed=("read", "analyze_image"), denied=("bash",)),
            id="all",
        ),
        pytest.param({"mode": "none"}, ToolAccess(mode="selected"), id="none"),
    ],
)
def test_shared_default_tools_reach_a_member_without_a_tool_list_live(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    default: dict[str, Any],
    expected: ToolAccess,
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    shared: dict[str, Any] = {}
    resolver = _resolver(
        agents,
        projects,
        _openai_configured(),
        live_defaults=shared,
        tool_names=("read", "bash", "analyze_image"),
    )

    shipped = resolver.resolve_agent("vbot", "builder").tool_access
    # The member inherits defaults.agent.tool_access at resolution time, so a
    # changed default applies on the next resolution.
    shared["tool_access"] = default
    changed = resolver.resolve_agent("vbot", "builder").tool_access
    effective = resolver.effective_config("vbot", "builder")["tool_access"]

    assert shipped == ToolAccess(mode="selected", allowed=SHIPPED_AGENT_TOOLS)
    assert changed == expected
    assert effective == {"value": expected.to_dict(), "source": "agent"}


def test_vbot_tool_override_replaces_repository_denials_until_cleared(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2", permission={"task": "deny"})
    codex_file = repo / ".codex/agents/reviewer.toml"
    codex_file.parent.mkdir(parents=True)
    codex_file.write_text(
        'sandbox_mode="read-only"\nhooks="custom"\nweb_search="disabled"\n', encoding="utf-8"
    )
    _project(projects, repo)
    policy = {"mode": "selected", "allowed": ["subagent"]}
    projects.set_override("vbot", "builder", "tool_access", policy)
    project = projects.set_override("vbot", "reviewer", "tool_access", policy)
    resolver = _resolver(agents, projects, _openai_configured())
    reviewer = next(
        agent for agent in resolver.rescan_project(project).team if agent.agent_id == "reviewer"
    )
    report = {item.setting: item.status for item in reviewer.translations}
    assert reviewer.status == "limited"
    assert report["sandbox_mode"] == "translated"
    assert report["hooks"] == "not_supported"
    assert report["web_search"] == "overridden"

    overridden = resolver.resolve_agent("vbot", "builder")
    overridden_effective = resolver.effective_config("vbot", "builder")["tool_access"]
    projects.clear_override("vbot", "builder", "tool_access")
    restored = resolver.resolve_agent("vbot", "builder")
    restored_effective = resolver.effective_config("vbot", "builder")["tool_access"]

    # The override may re-enable a repository-denied Tool and select only it.
    assert overridden.tool_access == ToolAccess(mode="selected", allowed=("subagent",))
    assert overridden.tools == {"subagent": {"allowed_agents": []}}
    assert overridden_effective == {"value": policy, "source": "override"}
    assert "subagent" not in restored.tool_access.allowed
    assert restored_effective["source"] == "agent"


def test_tool_loading_override_reaches_the_config_agent_until_cleared(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    value = {"on_demand": True, "always_loaded": ["read"]}

    unset = resolver.resolve_agent("vbot", "builder").tool_loading
    projects.set_override("vbot", "builder", "tool_loading", value)
    overridden = resolver.resolve_agent("vbot", "builder").tool_loading
    projects.clear_override("vbot", "builder", "tool_loading")

    assert (unset, overridden) == (None, value)
    assert resolver.resolve_agent("vbot", "builder").tool_loading is None


def test_tool_loading_override_inherits_each_part_it_does_not_set(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    default = {"on_demand": True, "always_loaded": ["read"]}
    resolver = _resolver(agents, projects, _openai_configured(), global_tool_loading=default)

    inherited = resolver.resolve_agent("vbot", "builder").tool_loading
    projects.set_override("vbot", "builder", "tool_loading", {"on_demand": False})
    switched_off = resolver.resolve_agent("vbot", "builder").tool_loading

    assert inherited == default
    assert switched_off == {"on_demand": False, "always_loaded": ["read"]}
    assert resolver.inherited_tool_loading() == default


def test_permission_rules_resolve_each_part_from_override_then_repository_then_default(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    # The repository's own restriction (OpenCode external_directory: deny, a denied
    # command) applies without a vBot setting, but only restricts the shared default:
    # the default's stricter write base, its allow rule and its deny rule stay.
    _write_agent(
        repo,
        "builder.md",
        model="openai/gpt-5.2",
        permission={"external_directory": "deny", "bash": '{"rm *": deny}'},
    )
    _project(projects, repo)
    default = {
        "write": "scratch",
        "commands": "listed",
        "allow": ["Shell(git status)"],
        "deny": ["Read({home}/.ssh/**)"],
    }
    resolver = _resolver(agents, projects, _openai_configured(), global_permission_rules=default)
    restricted = {**default, "read": "work_area", "deny": ["Shell(rm *)", *default["deny"]]}

    assert resolver.resolve_agent("vbot", "builder").permission_rules == (
        normalize_permission_rules(restricted)
    )
    assert resolver.effective_config("vbot", "builder")["permission_rules"]["source"] == (
        "repository"
    )
    # An override editor shows the same as what an override inherits.
    (member,) = resolver.team_for_project("vbot")
    assert resolver.inherited_permission_rules(member) == permission_rules_to_dict(
        normalize_permission_rules(restricted)
    )
    with pytest.raises(ProjectError, match="permission_rules.write"):
        projects.set_override("vbot", "builder", "permission_rules", {"write": "nowhere"})

    # The user's override replaces whole parts.
    projects.set_override("vbot", "builder", "permission_rules", {"write": "work_area"})

    assert resolver.resolve_agent("vbot", "builder").permission_rules == (
        normalize_permission_rules({**restricted, "write": "work_area"})
    )
    effective = resolver.effective_config("vbot", "builder")["permission_rules"]
    assert effective["source"] == "override"
    assert effective["parts"] == {
        "read": "repository",
        "write": "override",
        "commands": "global_default",
        "allow": "global_default",
        "deny": "repository",
    }

    # The Full access preset as an override lifts the repository's and the default's limits.
    projects.set_override(
        "vbot",
        "builder",
        "permission_rules",
        {"read": "anywhere", "write": "anywhere", "commands": "any", "web": "any",
         "allow": [], "deny": []},
    )  # fmt: skip

    assert resolver.resolve_agent("vbot", "builder").permission_rules is None
    assert resolver.effective_config("vbot", "builder")["permission_rules"]["value"] is None

    selected = projects.set_override("vbot", "builder", "permission_profile", "restricted")
    assert selected.overrides["builder"] == {"permission_profile": "restricted"}
    with pytest.raises(ProjectError):
        projects.set_override(
            "vbot", "builder", "permission_rules", {}, require_no_permission_profile=True
        )
    rules = resolver.resolve_agent("vbot", "builder").permission_rules
    assert rules and (rules.read, rules.write, rules.web) == ("anywhere", "work_area", "listed")
    updated = projects.set_override("vbot", "builder", "permission_rules", {"write": "scratch"})
    assert updated.overrides["builder"] == {"permission_rules": {"write": "scratch"}}
    projects.set_override("vbot", "builder", "permission_profile", "Missing")
    assert "error" in resolver.effective_config("vbot", "builder")["permission_rules"]
    with pytest.raises(AgentResolutionError):
        resolver.resolve_agent("vbot", "builder")


def test_a_restricted_member_cannot_write_a_definition_that_would_replace_its_own(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(
        repo, "builder.md", model="openai/gpt-5.2", permission={"external_directory": "deny"}
    )
    _project(projects, repo)
    # Claude outranks the member's OpenCode Source, also before its folder exists;
    # Cursor comes later and can never win.
    projects.update(
        "vbot",
        sources=[{"id": "claude.agents"}, {"id": "opencode.agents"}, {"id": "cursor.agents"}],
    )
    agent = _resolver(agents, projects, _openai_configured()).resolve_agent("vbot", "builder")
    boundary = PermissionBoundary.build(
        agent.permission_rules,
        BoundaryContext(
            workdir=repo, home=repo / "home", data_dir=repo / "data", rule_files=agent.rule_files
        ),
    )

    for protected in (".claude/agents/builder.md", ".opencode/agents/a.md", "opencode.json"):
        refusal = boundary.check_path(str(repo / protected), "write")
        assert refusal is not None and refusal.location == "agent_config", protected
    assert boundary.check_path(str(repo / ".cursor/agents/builder.md"), "write") is None
    assert boundary.check_path(str(repo / ".claude/agents/builder.md"), "read") is None


@pytest.mark.parametrize(
    ("mode", "granted_access", "usable"),
    [
        pytest.param(
            "all",
            # A Team member's override has no ceiling: all means every Tool.
            ToolAccess(mode="all", granted=("analyze_image",)),
            ("analyze_image",),
            id="all",
        ),
        pytest.param(
            "selected",
            ToolAccess(mode="selected", allowed=("analyze_image",), granted=("analyze_image",)),
            ("analyze_image",),
            id="selected",
        ),
        pytest.param("none", ToolAccess(mode="none", granted=("analyze_image",)), (), id="none"),
    ],
)
def test_opt_in_grant_survives_project_resolution_and_reset(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    mode: str,
    granted_access: ToolAccess,
    usable: tuple[str, ...],
) -> None:
    # An opt-in Tool such as the image-analysis vision exception needs an explicit
    # grant, which vBot's shipped default Tools never carry.
    tools = [SimpleNamespace(name="analyze_image", requires_opt_in=True)]
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    policy: dict[str, Any] = {"mode": mode, "granted": ["analyze_image"]}
    if mode == "selected":
        policy["allowed"] = ["analyze_image"]

    ungranted = resolver.resolve_agent("vbot", "builder").tool_access
    projects.set_override("vbot", "builder", "tool_access", policy)
    granted = resolver.resolve_agent("vbot", "builder").tool_access
    effective = resolver.effective_config("vbot", "builder")["tool_access"]
    projects.clear_override("vbot", "builder", "tool_access")
    reset = resolver.resolve_agent("vbot", "builder").tool_access

    assert resolve_tool_access(ungranted, tools, "off").allowed_tools == ()
    assert granted == granted_access
    assert resolve_tool_access(granted, tools, "off").allowed_tools == usable
    assert effective == {"value": policy, "source": "override"}
    assert reset == ToolAccess(mode="selected", allowed=SHIPPED_AGENT_TOOLS)


def test_effective_agent_targets_are_materialized_from_current_project_team(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _write_agent(repo, "review-one.md", model="openai/gpt-5.2")
    _write_agent(repo, "review-legacy.md", model="openai/gpt-5.2")
    orchestrator = repo / ".opencode" / "agents" / "orchestrator.md"
    orchestrator.write_text(
        (
            "---\nmodel: openai/gpt-5.2\npermission:\n  task:\n"
            '    "*": deny\n    "review-*": allow\n'
            '    "review-legacy": deny\n---\nBody.\n'
        ),
        encoding="utf-8",
    )
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())

    runtime_agent = resolver.resolve_agent(project.project_id, "orchestrator")

    assert runtime_agent.tools == {"subagent": {"allowed_agents": ["review-one"]}}


@pytest.mark.parametrize(
    ("project_skills", "whitelist", "allowed_skills"),
    [
        # With empty rule lists, the Agent gets exactly the Project's own Skills.
        pytest.param({"debugging", "refactoring"}, {}, ["debugging", "refactoring"], id="default"),
        # (project skills - disabled) + enabled bundled + enabled global, sorted.
        pytest.param(
            {"debugging", "refactoring"},
            {
                "skills_project_disabled": ["refactoring"],
                "skills_bundled_enabled": ["pdf"],
                "skills_global_enabled": ["deploy"],
            },
            ["debugging", "deploy", "pdf"],
            id="disabled-bundled-global",
        ),
        # The Project copy wins a name collision, so an opt-in of the same name cannot
        # resurrect a disabled Project Skill.
        pytest.param(
            {"debugging", "deploy"},
            {"skills_project_disabled": ["deploy"], "skills_global_enabled": ["deploy"]},
            ["debugging"],
            id="disabled-project-skill-beats-opt-in",
        ),
        # Disabling applies to Project Skills only; the same-named opt-in stays.
        pytest.param(
            {"debugging"},
            {"skills_project_disabled": ["pdf"], "skills_bundled_enabled": ["pdf"]},
            ["debugging", "pdf"],
            id="disabled-non-project-name-is-inert",
        ),
        # A Skill literally named "*" must not smuggle the wildcard past the whitelist.
        pytest.param(
            {"*", "debugging"},
            {"skills_global_enabled": ["*"]},
            ["debugging"],
            id="literal-wildcard",
        ),
    ],
)
def test_effective_skills_follow_the_project_skill_whitelist(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    project_skills: set[str],
    whitelist: dict[str, list[str]],
    allowed_skills: list[str],
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    if whitelist:
        projects.update("vbot", **whitelist)
    resolver = _resolver(
        agents,
        projects,
        _openai_configured(),
        project_skill_names={"vbot": frozenset(project_skills)},
    )

    assert resolver.resolve_agent("vbot", "builder").allowed_skills == allowed_skills
