"""Project scan, Identity-Agent resolution, and working-Project scope tests."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

from core.database import DatabaseUnavailableError
from core.permissions import normalize_permission_rules
from core.projects import WorkingProjectMissingError
from core.projects.resolver import AgentResolver
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    ARCHIVE_KIND_PROJECT,
    ArchiveScope,
    ChatSessionManager,
    SessionAddress,
)
from core.settings.agent_defaults import INVALID_PERMISSION_RULES
from tests.directory_links import link_directory

from .resolver_test_support import (
    AgentResolutionError,
    AgentStore,
    ConfigAgent,
    FindingType,
    Path,
    ProjectStore,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    _openai_configured,
    _project,
    _resolver,
    _stub_project,
    _write_agent,
    pytest,
    resolve_prompt_project,
    resolve_skill_scope,
)
from .resolver_test_support import agents as agents
from .resolver_test_support import data_dir as data_dir
from .resolver_test_support import projects as projects
from .resolver_test_support import repo as repo
from .resolver_test_support import template_dir as template_dir


@pytest.mark.parametrize(
    ("model", "default_agent", "findings"),
    [
        pytest.param("openai/gpt-5.2", "", [], id="clean"),
        pytest.param(
            "openai/ghost-model", "", [(FindingType.BAD_MODEL, "builder", True)], id="bad-model"
        ),
        # No declared Model legitimately inherits a default.
        pytest.param("", "", [], id="no-declared-model"),
        # Pointer findings carry the pointer's id and no source file.
        pytest.param(
            "openai/gpt-5.2", "ghost", [(FindingType.ORPHAN, "ghost", False)], id="orphan-default"
        ),
        pytest.param("openai/gpt-5.2", "builder", [], id="default-on-team"),
    ],
)
def test_scan_reports_model_and_default_agent_findings(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    model: str,
    default_agent: str,
    findings: list[tuple[FindingType, str, bool]],
) -> None:
    _write_agent(repo, "builder.md", model=model)
    _project(projects, repo)
    project = projects.update("vbot", default_agent=default_agent)
    resolver = _resolver(agents, projects, _openai_configured())

    result = resolver.scan_project_report(project)

    assert [
        (finding.type, finding.agent_id, finding.source_path is not None)
        for finding in result.report.findings
    ] == findings
    assert [member.agent_id for member in result.team] == ["builder"]


def test_cached_team_recomputes_findings_after_project_configuration_changes(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/ghost-model")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    initial = resolver.cached_scan(project)
    assert initial.report.findings_of(FindingType.BAD_MODEL)

    # Configuration and diagnostics can change without discovering new members.
    _write_agent(repo, "later.md", model="openai/gpt-5.2")
    projects.set_override("vbot", "builder", "model", "openai/gpt-5.2")
    updated = projects.update("vbot", default_agent="missing")
    current = resolver.cached_scan(updated)
    [builder] = current.team
    assert builder.agent_id == "builder"
    assert any(
        entry.setting == "model" and entry.status == "overridden" for entry in builder.translations
    )
    assert not current.report.findings_of(FindingType.BAD_MODEL)
    assert [finding.agent_id for finding in current.report.findings_of(FindingType.ORPHAN)] == [
        "missing"
    ]

    cleared = projects.clear_override("vbot", "builder", "model")
    assert resolver.cached_scan(cleared).report.findings_of(FindingType.BAD_MODEL)


def test_scan_honors_project_sources(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    # Arrange: agents in both formats; the project declares claude as its format.
    _write_agent(repo, "builder.md")
    claude_dir = repo / ".claude" / "agents"
    claude_dir.mkdir(parents=True)
    (claude_dir / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: Reviews.\n---\nBody.\n", encoding="utf-8"
    )
    project = projects.create(
        "vbot",
        "vBot",
        repo,
        sources=[
            {"id": "claude.agents", "enabled": True},
            {"id": "claude.skills", "enabled": True},
        ],
    )
    resolver = _resolver(agents, projects, _openai_configured())

    # Act
    result = resolver.scan_project_report(project)

    # Assert: only the claude member is on the team — no mixing.
    assert [member.agent_id for member in result.team] == ["reviewer"]
    assert result.team[0].source == "claude"


def test_scan_reports_orphan_session_owner(agents: AgentStore, repo: Path, data_dir: Path) -> None:
    # Arrange: sessions under the anchor for an agent the scan no longer yields
    # (renamed/deleted in the repo) — and for one still on the team (no finding).
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    from core.sessions import ChatSessionManager

    sessions = ChatSessionManager(data_dir)
    projects = ProjectStore(data_dir, sessions=sessions)
    project = _project(projects, repo)
    for owner in ("builder", "ghost"):
        sessions.create(owner, session_id="session-1", project_id="vbot")
    resolver = _resolver(agents, projects, _openai_configured())

    # Act
    result = resolver.scan_project_report(project)

    # Assert: exactly the vanished session owner is flagged.
    orphans = result.report.findings_of(FindingType.ORPHAN)
    assert [finding.agent_id for finding in orphans] == ["ghost"]
    sessions.close()


@pytest.mark.parametrize(
    "tools",
    [
        # No Subagent settings keep the wildcard: global and cross-Project reach.
        pytest.param({}, id="wildcard"),
        # Explicit targets stay verbatim, including ones that do not resolve now.
        pytest.param(
            {"subagent": {"allowed_agents": ["worker", "missing", "builder@vbot", "ghost@vbot"]}},
            id="explicit-targets",
        ),
    ],
)
def test_identity_resolution_returns_the_store_agent_unchanged(
    agents: AgentStore, projects: ProjectStore, repo: Path, tools: dict[str, Any]
) -> None:
    agents.create("worker", "Worker")
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo)
    agents.create("orchestrator", "Orchestrator", model="openai/gpt-5.2", tools=tools)
    created = agents.update("orchestrator", root_project_id=project.project_id)
    resolver = _resolver(agents, projects, _openai_configured())

    resolved = resolver.resolve_agent(None, "orchestrator")

    assert resolved == created
    assert resolved.tools == tools
    assert resolved.root_project_id == "vbot"


@pytest.mark.asyncio
async def test_async_resolution_runs_each_agent_kind_on_its_pool(
    agents: AgentStore, projects: ProjectStore, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    created = agents.create("orchestrator", "Orchestrator", model="openai/gpt-5.2")
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    threads: dict[str, str] = {}
    store_get = agents.get
    read_fresh = resolver._team_resolution._read_agent_fresh
    apply_overrides = resolver._session_resolution._apply_overrides

    def recording_get(agent_id: str) -> Any:
        threads["identity"] = threading.current_thread().name
        return store_get(agent_id)

    def recording_read(*args: Any) -> Any:
        threads["project"] = threading.current_thread().name
        return read_fresh(*args)

    def recording_overrides(*args: Any, **kwargs: Any) -> Any:
        threads["overrides"] = threading.current_thread().name
        return apply_overrides(*args, **kwargs)

    monkeypatch.setattr(agents, "get", recording_get)
    monkeypatch.setattr(resolver._team_resolution, "_read_agent_fresh", recording_read)
    monkeypatch.setattr(resolver._session_resolution, "_apply_overrides", recording_overrides)

    # Act
    resolved = await resolver.resolve_agent_async(None, "orchestrator")
    session = agents._session_manager().create("orchestrator")
    resolver.update_session_overrides(
        SessionAddress(None, "orchestrator", session.id), {"thinking_effort": "high"}
    )
    overridden = await resolver.resolve_agent_async(None, "orchestrator", session_id=session.id)
    member = await resolver.resolve_agent_async(project.project_id, "builder")

    # Assert: the ordinary results. The Identity read, which verifies the
    # current-Session pointer, runs on the Session database's pool; the Model
    # check of Session overrides uses local configuration, and the selected
    # repository has its own worker for the fresh Profile read.
    assert resolved == created
    assert overridden.thinking_effort == "high"
    assert isinstance(member, ConfigAgent)
    assert threads["identity"].startswith("vbot-db-sessions")
    assert threads["overrides"].startswith("vbot-agent-resolution")
    assert threads["project"].startswith("vbot-project-repository")
    with pytest.raises(ResolutionAgentNotFoundError):
        await resolver.resolve_agent_async(None, "missing-agent")


@pytest.mark.asyncio
async def test_async_resolution_on_a_closed_session_database_fails_cleanly(
    data_dir: Path, template_dir: Path, projects: ProjectStore, repo: Path
) -> None:
    # Arrange: a Runtime-shaped store that uses the injected Session service.
    sessions = ChatSessionManager(data_dir)
    agents = AgentStore(data_dir, template_dir=template_dir, sessions=sessions)
    agents.create("orchestrator", "Orchestrator", model="openai/gpt-5.2")
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    resolver.rescan_project(project)
    sessions.close()

    # Act / Assert: the Identity read fails as unavailable; a Project Agent whose
    # Team is cached needs no Session database and still resolves.
    with pytest.raises(DatabaseUnavailableError):
        await resolver.resolve_agent_async(None, "orchestrator")
    member = await resolver.resolve_agent_async(project.project_id, "builder")
    assert isinstance(member, ConfigAgent)


@pytest.mark.parametrize(
    ("source", "suffix", "document"),
    [
        ("opencode", "md", "---\nmodel: {model}\n---\n{body}\n"),
        ("claude", "md", "---\nname: {name}\nmodel: {model}\n---\n{body}\n"),
        (
            "codex",
            "toml",
            'name="{name}"\nmodel="{model}"\ndeveloper_instructions="{body}\\n"\n',
        ),
    ],
)
def test_single_agent_config_is_read_fresh_per_resolve(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    suffix: str,
    document: str,
) -> None:
    from core.projects.sources import _reading as reading

    folder = repo / f".{source}/agents/nested"
    folder.mkdir(parents=True)
    path = folder / f"{'builder' if source == 'opencode' else 'definition'}.{suffix}"
    path.write_text(
        document.format(name="builder", model="openai/gpt-5.2", body="v1"), encoding="utf-8"
    )
    (folder / f"other.{suffix}").write_text(
        document.format(name="other", model="openai/gpt-5.2", body="Other."), encoding="utf-8"
    )
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    resolver.rescan_project(project)

    path.write_text(
        document.format(name="builder", model="openai/gpt-mini", body="v2"), encoding="utf-8"
    )
    reads: list[Path] = []
    original_read = reading.read_text

    def read_text(source_path: Path) -> str:
        reads.append(source_path)
        return original_read(source_path)

    def no_discovery(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("A cached selected definition needs no repository walk.")

    monkeypatch.setattr(reading, "read_text", read_text)
    monkeypatch.setattr(reading, "files", no_discovery)
    runtime_agent = resolver.resolve_agent(project.project_id, "builder")
    effective = resolver.effective_config(project.project_id, "builder")

    assert isinstance(runtime_agent, ConfigAgent)
    assert runtime_agent.model == "openai/gpt-mini"
    assert runtime_agent.body.rstrip() == "v2"
    assert effective["model"]["value"] == "openai/gpt-mini"
    assert reads and set(reads) == {path}


@pytest.mark.parametrize(
    "change", ["delete", "rename", "linked-file", "linked-directory", "linked-parent"]
)
def test_cached_member_whose_source_vanished_is_not_found(
    agents: AgentStore, projects: ProjectStore, repo: Path, change: str
) -> None:
    path = _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    resolver.rescan_project(project)

    if change == "delete":
        path.unlink()
    elif change == "rename":
        path.rename(path.with_name("renamed.md"))
    elif change == "linked-file":
        target = path.rename(repo / "linked-definition")
        try:
            path.symlink_to(target)
        except OSError, NotImplementedError:
            pytest.skip("symlink creation not permitted on this host")
    else:
        original = path.parent if change == "linked-directory" else path.parent.parent
        target = original.rename(repo.parent / "linked-directory")
        link_directory(original, target)

    with pytest.raises(ResolutionAgentNotFoundError):
        resolver.resolve_agent(project.project_id, "builder")
    team = resolver.scan_project_report(project).team
    assert [member.agent_id for member in team] == (["renamed"] if change == "rename" else [])


def test_selected_definition_priority_changes_on_rescan_or_source_mutation(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    _write_agent(repo, "builder.md", model="openai/gpt-5.2", body="OpenCode.")
    project = projects.create(
        "vbot",
        "vBot",
        repo,
        sources=[{"id": "claude.agents"}, {"id": "opencode.agents"}],
    )
    resolver = _resolver(agents, projects, _openai_configured())
    resolver.rescan_project(project)
    folder = repo / ".claude/agents"
    folder.mkdir(parents=True)
    path = folder / "definition.md"
    path.write_text("---\nname: builder\nmodel: openai/gpt-5.2\n---\nClaude.", encoding="utf-8")
    resolved = resolver.resolve_agent("vbot", "builder")
    assert isinstance(resolved, ConfigAgent)
    assert resolved.body == "OpenCode.\n"
    resolver.rescan_project(project)
    resolved = resolver.resolve_agent("vbot", "builder")
    assert isinstance(resolved, ConfigAgent)
    assert resolved.body == "Claude."

    projects.update("vbot", sources=[{"id": "opencode.agents"}, {"id": "claude.agents"}])
    resolved = resolver.resolve_agent("vbot", "builder")
    assert isinstance(resolved, ConfigAgent)
    assert resolved.body == "OpenCode.\n"
    projects.update(
        "vbot",
        sources=[
            {"id": "opencode.agents", "agent_paths": [".opencode/agents/other.md"]},
            {"id": "claude.agents"},
        ],
    )
    resolved = resolver.resolve_agent("vbot", "builder")
    assert isinstance(resolved, ConfigAgent)
    assert resolved.body == "Claude."
    # A rename removes the selected id. The ordered fallback still observes the
    # scope, so it cannot revive the now-excluded OpenCode definition.
    path.write_text("---\nname: renamed\n---\nRenamed.", encoding="utf-8")
    with pytest.raises(ResolutionAgentNotFoundError):
        resolver.resolve_agent("vbot", "builder")


@pytest.mark.parametrize(
    "refresh", ["source-change", "rescan", "unavailable", "invalidate", "invalidate-all"]
)
def test_team_membership_uses_cache_until_a_refresh_that_older_scans_cannot_undo(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh: str,
) -> None:
    # Arrange: Team is scanned/cached with one agent.
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo)
    resolver = _resolver(agents, projects, _openai_configured())
    resolver.rescan_project(project)

    if refresh == "unavailable":
        _write_agent(repo, "older.md", model="openai/gpt-5.2")
    captured, release = threading.Event(), threading.Event()
    scan = resolver._team_resolution._scan_structure

    def paused_scan(project: Any) -> Any:
        result = scan(project)
        if not captured.is_set():
            captured.set()
            assert release.wait(2)
        return result

    monkeypatch.setattr(resolver._team_resolution, "_scan_structure", paused_scan)
    with ThreadPoolExecutor(max_workers=1) as worker:
        old_scan = worker.submit(resolver.scan_project_report, project)
        try:
            assert captured.wait(2)
            # A new Agent appears after an older worker captured its Team.
            _write_agent(repo, "planner.md", model="openai/gpt-5.2")
            with pytest.raises(ResolutionAgentNotFoundError):
                resolver.resolve_agent(project.project_id, "planner")

            if refresh == "source-change":
                projects.update(
                    project.project_id,
                    sources=[
                        *(source.to_dict() for source in project.sources),
                        {"id": "future.agents", "enabled": True},
                    ],
                )
            elif refresh == "rescan":
                resolver.scan_project_report(project)
            elif refresh == "unavailable":
                offline = repo.rename(repo.with_name("offline"))
                try:
                    assert resolver.scan_project_report(project).team == []
                finally:
                    offline.rename(repo)
            else:
                resolver.invalidate_team_cache(
                    project.project_id if refresh == "invalidate" else None
                )
        finally:
            release.set()
        old_scan.result(timeout=2)

    # Late completion cannot replace a newer Team or undo invalidation.
    if refresh == "unavailable":
        assert [member.agent_id for member in resolver.team_for_project(project)] == ["builder"]
        return
    resolved = resolver.resolve_agent(project.project_id, "planner")
    assert resolved.id == "planner"


@pytest.mark.parametrize("unavailable", ["repository", "source", "definition"])
def test_incomplete_team_reports_preserve_membership_until_a_readable_scan(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    deny_access: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    unavailable: str,
) -> None:
    folder = repo / ".claude" / "agents"
    folder.mkdir(parents=True)
    path = folder / "role.md"
    path.write_text("---\nname: builder\nmodel: openai/gpt-5.2\n---\nBuild.", encoding="utf-8")
    project = projects.create("vbot", "vBot", repo, sources=[{"id": "claude.agents"}])
    resolver = _resolver(agents, projects, _openai_configured())
    assert resolver.resolve_agent("vbot", "builder").id == "builder"

    if unavailable == "repository":
        offline = repo.rename(repo.with_name("offline"))
    elif unavailable == "source":
        deny_access(folder)
    else:
        # Enumeration still sees role.md. Only its contents (and real Agent id)
        # are inaccessible, so the adapter reports an unavailable "role".
        open_file = Path.open

        def denied_read(file: Path, *args: Any, **kwargs: Any) -> Any:
            if file == path:
                raise PermissionError("definition temporarily unreadable")
            return open_file(file, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied_read)
    try:
        partial = resolver.scan_project_report(project)
        assert not any(
            member.agent_id == "builder" and not member.unavailable_reason
            for member in partial.team
        )
        # A cold resolver cannot prove absence from the same partial scan.
        cold = _resolver(agents, projects, _openai_configured())
        with pytest.raises(AgentResolutionError) as error:
            cold.resolve_agent("vbot", "builder")
        assert not isinstance(error.value, ResolutionAgentNotFoundError)
    finally:
        if unavailable == "repository":
            offline.rename(repo)
        else:
            monkeypatch.undo()

    assert resolver.resolve_agent("vbot", "builder").id == "builder"
    path.unlink()
    assert resolver.scan_project_report(project).team == []
    path.write_text("---\nname: builder\n---\nBack.", encoding="utf-8")
    with pytest.raises(ResolutionAgentNotFoundError):
        resolver.resolve_agent("vbot", "builder")


def test_case_variant_addresses_resolve_as_unknown(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    # Ids are exact. On a case-insensitive filesystem ``VBot`` and ``MAIN`` open the
    # stored ``vbot``/``main`` trees; resolution must still treat them as unknown
    # and name the missing resource precisely.
    from core.agents import AgentNotFoundError
    from core.projects import ProjectNotFoundError, parse_agent_address

    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    _project(projects, repo)
    agents.create("main", "Main")
    resolver = _resolver(agents, projects, _openai_configured())
    agent_id, project_id = parse_agent_address("Builder@VBot")

    with pytest.raises(ResolutionProjectNotFoundError) as project_error:
        resolver.resolve_agent(project_id, agent_id)
    with pytest.raises(ResolutionAgentNotFoundError) as identity_error:
        resolver.resolve_agent(None, "MAIN")
    with pytest.raises(ResolutionAgentNotFoundError):
        resolver.resolve_agent("vbot", "Builder")

    assert isinstance(project_error.value.__cause__, ProjectNotFoundError)
    assert isinstance(identity_error.value.__cause__, AgentNotFoundError)
    assert resolver.resolve_agent("vbot", "builder").id == "builder"


def test_resolve_prompt_project_uses_only_the_explicit_project(
    projects: ProjectStore, repo: Path
) -> None:
    projects.create("vbot", "vBot", repo)

    resolved = resolve_prompt_project(projects, "vbot")

    assert resolved is not None
    assert resolved.project_id == "vbot"
    # Workspace equality does not select a Project.
    assert resolve_prompt_project(projects, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "requested", "expected"),
    [
        pytest.param(None, AGENT_DEFAULT_PROJECT, "vbot", id="new-session-in-the-default"),
        pytest.param(None, None, None, id="new-session-in-the-workspace"),
        pytest.param(None, "other", "other", id="new-session-in-a-named-project"),
        pytest.param("not-yet", AGENT_DEFAULT_PROJECT, "vbot", id="session-not-created-yet"),
        pytest.param("in-workspace", AGENT_DEFAULT_PROJECT, None, id="session-in-the-workspace"),
        # An existing Session works where it was created; a requested Project is moot.
        pytest.param("in-other", None, "other", id="session-in-its-project"),
    ],
)
async def test_an_identity_run_works_in_the_project_of_its_session(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    session_id: str | None,
    requested: Any,
    expected: str | None,
) -> None:
    _project(projects, repo)
    other_repo = repo.parent / "other"
    other_repo.mkdir()
    projects.create("other", "Other", other_repo)
    agent = SimpleNamespace(id="main", root_project_id="vbot")
    sessions = agents._session_manager()
    sessions.create("main", session_id="in-workspace", working_project_id=None)
    sessions.create("main", session_id="in-other", working_project_id="other")
    resolver = _resolver(agents, projects, _openai_configured())

    resolved = resolver.resolve_working_project(
        None, agent, session_id=session_id, requested=requested
    )
    resolved_async = await resolver.resolve_working_project_async(
        None, agent, session_id=session_id, requested=requested
    )

    assert resolved == resolved_async == expected
    if session_id in ("in-workspace", "in-other"):
        address = SessionAddress(None, "main", session_id)
        assert await resolver.session_working_project_async(address) == expected
    # A Team Agent works in its Team's Project.
    assert resolver.resolve_working_project("vbot", SimpleNamespace(id="builder")) == "vbot"


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_outcome", ["missing", "restore", "purge"])
async def test_a_working_project_that_cannot_be_used_is_refused(
    agents: AgentStore, projects: ProjectStore, repo: Path, archive_outcome: str
) -> None:
    _project(projects, repo)
    sessions = agents._session_manager()
    sessions.create("main", session_id="in-gone", working_project_id="gone")
    ledger = sessions.archive_ledger
    original = None
    payload = repo.parent / "archived-project"
    if archive_outcome != "missing":
        projects.create("gone", "Original", repo.parent / "original")
        original = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="gone", project_id="gone")
        with projects.archive_files("gone", payload):
            ledger.commit_scope(original.entry_key, ArchiveScope(project_id="gone"))
        if archive_outcome == "purge":
            ledger.begin_purge(original.entry_id)
            ledger.finish_purge(original.entry_key)
    resolver = _resolver(agents, projects, _openai_configured())
    main = SimpleNamespace(id="main", root_project_id="gone")

    with pytest.raises(ResolutionProjectNotFoundError):
        resolver.new_session_working_project(None, main, "ghost")
    with pytest.raises(AgentResolutionError) as team:
        resolver.new_session_working_project("vbot", SimpleNamespace(id="builder"), None)
    assert str(team.value) == (
        "A Session of Team Agent builder@vbot works in Project vbot; "
        "it cannot work in another Project."
    )
    with pytest.raises(AgentResolutionError) as default:
        resolver.new_session_working_project(None, main)
    assert str(default.value) == (
        "Agent main starts new Sessions in Project gone, which no longer exists. "
        "Choose another default Project for the Agent."
    )
    if original is not None:
        # A new Project can reuse the public id; it never receives the original's Sessions.
        projects.create("gone", "Replacement", repo.parent / "replacement")
        sessions.create("main", session_id="replacement", working_project_id="gone")
        assert resolver.resolve_working_project(None, main, session_id="replacement") == "gone"
    # A missing, archived or purged original stays unavailable despite public-id reuse.
    with pytest.raises(WorkingProjectMissingError):
        resolver.resolve_working_project(None, main, session_id="in-gone")
    with pytest.raises(WorkingProjectMissingError) as missing:
        await resolver.resolve_working_project_async(None, main, session_id="in-gone")
    assert missing.value.project_id == "gone"
    with pytest.raises(WorkingProjectMissingError):
        await resolver.session_working_project_async(SessionAddress(None, "main", "in-gone"))
    if archive_outcome == "restore":
        assert original is not None
        ledger.begin_restore(original.entry_id, {"target_id": "returned"})
        with projects.restore_files(payload, "returned"):
            ledger.commit_restore(original.entry_key, project_id="returned")
        assert resolver.resolve_working_project(None, main, session_id="in-gone") == "returned"
        assert (
            await resolver.resolve_working_project_async(None, main, session_id="in-gone")
            == "returned"
        )
        assert (
            await resolver.session_working_project_async(SessionAddress(None, "main", "in-gone"))
            == "returned"
        )


@pytest.mark.parametrize(
    ("project_id", "prompt_project", "agent", "scope"),
    [
        # A Project Run never carries an Identity layer: a Team slug colliding with an
        # Identity Agent's id must not pull that Agent's private Skills in.
        pytest.param(
            "vbot", "vbot", SimpleNamespace(id="builder"), ("vbot", None), id="project-run"
        ),
        # An Identity Run working in a Project sees its Skills plus its private layer.
        pytest.param(
            None, "vbot", SimpleNamespace(id="main"), ("vbot", "main"), id="identity-in-a-project"
        ),
        pytest.param(None, None, SimpleNamespace(id="main"), (None, "main"), id="plain-identity"),
        # A Librarian Session works on the Skills of the Agent it is bound to.
        pytest.param(
            None,
            None,
            SimpleNamespace(id="librarian", skill_agent_id="coder"),
            (None, "coder"),
            id="librarian-session",
        ),
    ],
)
def test_resolve_skill_scope(
    project_id: str | None,
    prompt_project: str | None,
    agent: Any,
    scope: tuple[str | None, str | None],
) -> None:
    project = None if prompt_project is None else _stub_project(prompt_project)

    assert resolve_skill_scope(project_id, project, agent) == scope


@pytest.mark.asyncio
async def test_identity_permission_rules_inherit_unset_parts_and_refuse_an_invalid_default(
    data_dir: Path, template_dir: Path, projects: ProjectStore
) -> None:
    defaults: dict[str, Any] = {"permission_rules": {"read": "work_area"}}
    store = AgentStore(data_dir, template_dir=template_dir, defaults_provider=lambda: defaults)
    store.create("coder", "Coder", model="openai/gpt-5.2", permission_rules={"write": "scratch"})
    every_part = {
        "read": "work_area",
        "write": "scratch",
        "commands": "listed",
        "web": "listed",
        "allow": [],
        "deny": [],
    }
    store.create("sealed", "Sealed", model="openai/gpt-5.2", permission_rules=every_part)
    # The Full access preset: every part set, nothing restricted.
    full_access = {
        "read": "anywhere",
        "write": "anywhere",
        "commands": "any",
        "web": "any",
        "allow": [],
        "deny": [],
    }
    store.create("free", "Free", model="openai/gpt-5.2", permission_rules=full_access)
    profiles = {"Team rules": every_part}
    resolver = AgentResolver(
        store,
        projects,
        _openai_configured(),
        lambda: defaults,
        sessions=store._session_manager(),
        permission_profiles=lambda: profiles,
    )

    resolved = resolver.resolve_agent(None, "coder").permission_rules
    effective = resolver.effective_config(None, "coder")["permission_rules"]

    assert resolved == normalize_permission_rules({"read": "work_area", "write": "scratch"})
    assert effective["parts"] == {"read": "global_default", "write": "agent"}
    # Explicit full access overrides every part of the restrictive default.
    assert resolver.resolve_agent(None, "free").permission_rules is None
    assert resolver.effective_config(None, "free")["permission_rules"]["value"] is None

    # An unreadable default never means full access: Agents that need it refuse to run.
    defaults["permission_rules"] = INVALID_PERMISSION_RULES
    with pytest.raises(AgentResolutionError, match="vbot doctor config"):
        resolver.resolve_agent(None, "coder")
    assert "error" in resolver.effective_config(None, "coder")["permission_rules"]
    assert [agent.id for agent in store.list()] == ["coder", "sealed", "free"]
    assert resolver.resolve_agent(None, "sealed").permission_rules == (
        normalize_permission_rules(every_part)
    )
    # Its own rules set every part, so it runs; they restrict nothing.
    unbaked = resolver.resolve_agent(None, "free").permission_rules
    assert unbaked is not None and not unbaked.restricts

    store.update("coder", permission_profile="Team rules")
    assert resolver.resolve_agent(None, "coder").permission_rules == normalize_permission_rules(
        every_part
    )
    profiles["Team rules"] = full_access
    assert (await resolver.resolve_agent_async(None, "coder")).permission_rules == (
        normalize_permission_rules(full_access)
    )
    del profiles["Team rules"]
    with pytest.raises(AgentResolutionError):
        await resolver.resolve_agent_async(None, "coder")
    assert "error" in resolver.effective_config(None, "coder")["permission_rules"]
    assert store.get_raw("coder").permission_profile == "Team rules"
