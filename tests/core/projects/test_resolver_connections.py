"""Connection-bound Model configuration and Run override tests."""

import asyncio
import json
from types import SimpleNamespace

from core.agents import (
    LIBRARIAN_AGENT_ID,
    SKILL_AGENT_CREATED_AT_KEY,
    SKILL_AGENT_ID_KEY,
    skill_subject_id,
)
from core.projects import AgentOverrides, AgentResolutionError, ModelConfigurationError
from core.providers.account_catalogs import ModelAccountRoutes
from core.sessions import SessionAddress, SessionNotFoundError

from .resolver_test_support import (
    AgentStore,
    FindingType,
    Path,
    ProjectStore,
    _checker,
    _FakeConnection,
    _FakeProviderConfig,
    _openai_configured,
    _project,
    _resolver,
    _two_connection_checker,
    _write_agent,
    pytest,
)
from .resolver_test_support import agents as agents
from .resolver_test_support import data_dir as data_dir
from .resolver_test_support import projects as projects
from .resolver_test_support import repo as repo
from .resolver_test_support import template_dir as template_dir


@pytest.mark.parametrize(
    ("usable", "allowlist", "model", "configured"),
    [
        pytest.param(set(), (), "openai/gpt-5.2", False, id="no-usable-connection"),
        # A subscription-only Model with its only credential on the forbidden api-key
        # Connection cannot run, so the gate refuses it too.
        pytest.param(
            {"openai:api-key"},
            ("subscription",),
            "openai/gpt-5.2",
            False,
            id="forbidden-credential",
        ),
        pytest.param(
            {"openai:subscription"},
            ("subscription",),
            "openai/gpt-5.2",
            True,
            id="allowed-credential",
        ),
        # A pin is verbatim: a credential on another Connection does not help.
        pytest.param(
            {"openai:api-key"},
            (),
            "openai/gpt-5.2::subscription",
            False,
            id="pinned-without-credential",
        ),
        pytest.param(
            {"openai:subscription"},
            (),
            "openai/gpt-5.2::subscription",
            True,
            id="pinned-with-credential",
        ),
        pytest.param(
            {"openai:subscription:work"},
            (),
            "openai/gpt-5.2::subscription:work",
            True,
            id="pinned-account",
        ),
        pytest.param(
            {"openai:subscription:work"},
            (),
            "openai/gpt-5.2::subscription:home",
            False,
            id="pinned-other-account",
        ),
        pytest.param({"openai:ghost"}, (), "openai/gpt-5.2::ghost", False, id="pinned-unknown"),
        pytest.param(
            {"openai:api-key", "openai:subscription"},
            ("subscription",),
            "openai/gpt-5.2::api-key",
            False,
            id="pinned-forbidden-by-allowlist",
        ),
        pytest.param({"openai:api-key"}, (), "openai/gpt-5.2::", False, id="empty-pin"),
    ],
)
def test_model_is_configured_only_on_an_allowed_usable_connection(
    usable: set[str], allowlist: tuple[str, ...], model: str, configured: bool
) -> None:
    checker = _two_connection_checker(usable=usable, allowlist=allowlist)

    assert checker.is_configured(model) is configured
    # The raising gate accepts exactly the Models the boolean gate accepts.
    if configured:
        checker.require_configured(model)
    else:
        with pytest.raises(ModelConfigurationError):
            checker.require_configured(model)


@pytest.mark.parametrize(
    "tasks,accepted",
    [(("chat",), True), (("image_generation",), False), (("text_to_speech",), False), ((), True)],
)
def test_chat_model_gate_keeps_non_chat_routes_out_of_identity_execution(
    tasks, accepted, monkeypatch
):
    checker = _two_connection_checker(usable={"openai:api-key"}, allowlist=())
    catalog = SimpleNamespace(
        connections=(),
        allows_connection=lambda _: True,
        capabilities=SimpleNamespace(task_types=tasks),
    )
    monkeypatch.setattr(checker._models, "get", lambda *_: catalog)
    # Generic product availability still accepts the non-Chat native route.
    checker.require_configured("openai/gpt-5.2")
    if accepted:
        checker.require_chat_configured("openai/gpt-5.2")
    else:
        with pytest.raises(ModelConfigurationError):
            checker.require_chat_configured("openai/gpt-5.2")


def test_require_configured_explains_forbidden_pinned_connection() -> None:
    checker = _two_connection_checker(
        usable={"openai:api-key", "openai:subscription"}, allowlist=("subscription",)
    )

    with pytest.raises(ModelConfigurationError, match="api-key.*subscription"):
        checker.require_configured("openai/gpt-5.2::api-key")


def test_resolver_model_gate_uses_the_domain_checker(
    agents: AgentStore, projects: ProjectStore
) -> None:
    # The /model command and the scan's BAD_MODEL check share this seam, so accepted
    # Models and clean-scan Models cannot drift.
    resolver = _resolver(agents, projects, _openai_configured())

    assert resolver.is_model_configured("openai/gpt-5.2") is True
    assert resolver.is_model_configured("openai/ghost-model") is False
    assert resolver.is_model_configured("") is False
    resolver.require_model_configured("openai/gpt-5.2")
    with pytest.raises(ModelConfigurationError):
        resolver.require_model_configured("openai/ghost-model")


def test_saved_workspace_pin_reaches_the_run_fallback_after_access_is_revoked(
    agents: AgentStore, projects: ProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = "opencode-go/kimi::api-key:work"
    fallback = "opencode-go/glm::api-key:work"
    checker = _checker(
        catalog={("opencode-go", "kimi"), ("opencode-go", "glm")},
        providers={"opencode-go": _FakeProviderConfig([_FakeConnection("api-key")])},
        usable={"opencode-go:api-key:work"},
    )
    enabled = {"kimi", "glm"}
    monkeypatch.setattr(
        checker._provider_credentials,
        "account_model_routes",
        lambda _provider, connection: ModelAccountRoutes(
            connection, (("work", frozenset(enabled)),)
        ),
        raising=False,
    )
    agents.create("identity", model=fallback, fallback_models=[fallback])
    resolver = _resolver(agents, projects, checker)
    session = agents._session_manager().create("identity")
    resolver.update_session_overrides(session.address, {"model": pinned})
    enabled.remove("kimi")

    effective = resolver.resolve_agent(None, "identity", session_id=session.id)
    assert effective.model == pinned
    assert effective.fallback_models == [fallback]
    for options in (
        {"new_session_overrides": AgentOverrides(model=pinned)},
        {"session_id": session.id, "run_overrides": AgentOverrides(model=pinned)},
    ):
        with pytest.raises(ModelConfigurationError):
            resolver.resolve_agent(None, "identity", **options)
        with pytest.raises(ModelConfigurationError):
            asyncio.run(resolver.resolve_agent_async(None, "identity", **options))
    with pytest.raises(ModelConfigurationError):
        resolver.update_session_overrides(session.address, {"model": pinned})


def test_session_overrides_persist_in_the_session_and_never_in_the_agent(
    agents: AgentStore, projects: ProjectStore
) -> None:
    agents.create("identity", model="openai/gpt-5.2", thinking_effort="low", temperature=0.2)
    resolver = _resolver(agents, projects, _openai_configured())
    sessions = agents._session_manager()
    session = sessions.create("identity")
    other = sessions.create("identity")
    address = SessionAddress(None, "identity", session.id)
    # Unknown fields survive. The retired Provider default flag of older versions
    # is ignored and dropped by the next write.
    sessions.mutate_metadata(
        address,
        lambda metadata: metadata.update(
            agent_overrides={"future": True, "thinking_effort_default": True}
        ),
    )
    assert resolver.session_overrides(address) == AgentOverrides()

    resolver.update_session_overrides(
        address,
        {"model": "openai/gpt-mini", "thinking_effort": "high", "temperature": 1, "top_p": 0.9},
    )
    # A partial update keeps the other fields; None clears one.
    updated = resolver.update_session_overrides(address, {"temperature": None})

    resolved = resolver.resolve_agent(None, "identity", session_id=session.id)
    assert updated == AgentOverrides(model="openai/gpt-mini", thinking_effort="high", top_p=0.9)
    assert (resolved.model, resolved.thinking_effort, resolved.temperature, resolved.top_p) == (
        "openai/gpt-mini",
        "high",
        0.2,
        0.9,
    )
    assert sessions.metadata_value(address, "agent_overrides") == {
        "future": True,
        "model": "openai/gpt-mini",
        "thinking_effort": "high",
        "top_p": 0.9,
    }
    effective = resolver.effective_config(None, "identity", session_id=session.id)
    assert effective["model"] == {"value": "openai/gpt-mini", "source": "session"}
    assert effective["temperature"] == {"value": 0.2, "source": "agent"}
    # Other Sessions, the stored Agent and a Session that does not exist yet
    # keep the Agent's own values.
    for resolved_elsewhere in (
        resolver.resolve_agent(None, "identity", session_id=other.id),
        resolver.resolve_agent(None, "identity", session_id="ses_missing"),
        agents.get("identity"),
    ):
        assert resolved_elsewhere.model == "openai/gpt-5.2"
        assert resolved_elsewhere.thinking_effort == "low"


@pytest.mark.parametrize("project_scope", [False, True], ids=["identity", "team"])
def test_remembered_start_values_leave_other_sessions_unchanged(
    agents: AgentStore, projects: ProjectStore, repo: Path, project_scope: bool
) -> None:
    if project_scope:
        _write_agent(repo, "worker.md", model="openai/gpt-5.2", reasoning_effort="high")
        _project(projects, repo)
    else:
        agents.create("worker", model="openai/gpt-5.2", thinking_effort="high")
    project_id = "vbot" if project_scope else None
    resolver = _resolver(agents, projects, _openai_configured())
    sessions = agents._session_manager()
    # A Session from before settings were captured must also keep its values.
    older = sessions.create(
        "worker",
        project_id=project_id,
        metadata={"agent_overrides": {"thinking_effort": "", "future": True}},
    ).address
    current = sessions.create("worker", project_id=project_id).address
    resolver.capture_session_settings(current, resolver.resolve_agent(project_id, "worker"))

    resolver.remember_session_settings(
        current, {"model": "openai/gpt-mini", "thinking_effort": None}
    )
    old_agent = resolver.resolve_agent(project_id, "worker", session_id=older.session_id)
    assert (old_agent.model, old_agent.thinking_effort) == ("openai/gpt-5.2", "high")
    assert sessions.metadata_value(older, "agent_overrides")["future"] is True
    # A cleared effort follows the next default: the repository's for a Team
    # member, the shared one for an Identity Agent.
    new_agent = resolver.resolve_agent(project_id, "worker")
    assert (new_agent.model, new_agent.thinking_effort) == (
        "openai/gpt-mini",
        "high" if project_scope else "medium",
    )
    later = sessions.create(
        "worker",
        project_id=project_id,
        metadata=AgentOverrides().capture(new_agent).session_metadata(),
    ).address
    # Reading the old Session did not change start values; a later edit leaves the
    # effort a Session captured.
    resolver.remember_session_settings(current, {"thinking_effort": "low"})
    assert resolver.resolve_agent(project_id, "worker").thinking_effort == "low"
    assert resolver.session_overrides(later).thinking_effort == new_agent.thinking_effort
    with pytest.raises(ModelConfigurationError):
        resolver.remember_session_settings(current, {"model": "openai/ghost"})
    assert resolver.resolve_agent(project_id, "worker").model == "openai/gpt-mini"
    assert resolver.session_overrides(current).model == "openai/gpt-mini"
    reset = resolver.remember_session_settings(current, {}, reset_model=True)
    assert reset.model == ("openai/gpt-5.2" if project_scope else None)
    assert reset.thinking_effort == "low"
    assert resolver.session_overrides(later).model == "openai/gpt-mini"


@pytest.mark.parametrize("project_scope", [False, True], ids=["identity", "team"])
@pytest.mark.parametrize("replace_session", [False, True], ids=["write-error", "replacement"])
def test_remembering_rolls_back_start_values_if_the_session_write_fails(
    agents: AgentStore,
    projects: ProjectStore,
    repo: Path,
    project_scope: bool,
    replace_session: bool,
    monkeypatch,
) -> None:
    if project_scope:
        _write_agent(repo, "worker.md", model="openai/gpt-5.2")
        _project(projects, repo)
    else:
        agents.create("worker", model="openai/gpt-5.2")
    project_id = "vbot" if project_scope else None
    resolver = _resolver(agents, projects, _openai_configured())
    sessions = agents._session_manager()
    current = sessions.create("worker", project_id=project_id).address
    before = resolver.capture_session_settings(
        current, resolver.resolve_agent(project_id, "worker")
    )

    generation = sessions.get(current).generation_id
    mutate = sessions.mutate_metadata

    def refuse_write(address, mutation, **options):
        assert address == current
        if not replace_session:
            raise OSError("Session write failed")
        sessions.delete(address)
        sessions.create(
            "worker",
            project_id=project_id,
            session_id=address.session_id,
            metadata=before.session_metadata(),
        )
        return mutate(address, mutation, **options)

    monkeypatch.setattr(sessions, "mutate_metadata", refuse_write)
    with pytest.raises(SessionNotFoundError if replace_session else OSError):
        resolver.remember_session_settings(
            current,
            {"model": "openai/gpt-mini", "thinking_effort": "high"},
            expected_generation_id=generation,
        )
    assert resolver.session_overrides(current) == before
    if project_scope:
        assert not projects.get("vbot").overrides.get("worker")
    else:
        raw = agents.get_raw("worker")
        assert (raw.model, raw.thinking_effort) == ("openai/gpt-5.2", None)


@pytest.mark.parametrize("legacy_agent", [False, True])
def test_a_librarian_session_runs_on_the_skills_of_its_bound_agent(
    agents: AgentStore,
    projects: ProjectStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_agent: bool,
) -> None:
    agents.create("coder", model="openai/gpt-5.2", allowed_skills=["review"])
    agent_path = agents.data_dir / "agents" / "coder" / "agent.json"
    if legacy_agent:
        stored = json.loads(agent_path.read_text(encoding="utf-8"))
        stored.pop("created_at")
        stored["future_field"] = {"kept": True}
        agent_path.write_text(json.dumps(stored), encoding="utf-8")
    # New pass admission establishes missing identity evidence once, via the owner.
    subject_created_at = agents.capture_creation_identity("coder")
    assert agents.capture_creation_identity("coder") == subject_created_at
    stored = json.loads(agent_path.read_text(encoding="utf-8"))
    assert stored["created_at"] == subject_created_at
    if legacy_agent:
        assert stored["future_field"] == {"kept": True}
    agents.ensure_builtin_agents()
    librarian = agents.librarian()
    assert librarian is not None
    resolver = _resolver(agents, projects, _openai_configured())
    sessions = agents._session_manager()
    bound = SessionAddress(None, LIBRARIAN_AGENT_ID, sessions.create(LIBRARIAN_AGENT_ID).id)
    unbound = sessions.create(LIBRARIAN_AGENT_ID).id
    subject_binding = {
        SKILL_AGENT_ID_KEY: "coder",
        SKILL_AGENT_CREATED_AT_KEY: subject_created_at,
    }
    sessions.mutate_metadata(bound, lambda metadata: metadata.update(subject_binding))

    for view in (
        resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id),
        asyncio.run(
            resolver.resolve_agent_async(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
        ),
    ):
        # The subject's Skills and Skill selection; everything else stays the Librarian's.
        assert (view.id, skill_subject_id(view), view.allowed_skills) == (
            LIBRARIAN_AGENT_ID,
            "coder",
            ["review"],
        )
        assert view.tool_access == librarian.tool_access
    # Outside a bound Session the Librarian works on its own Skills, and only the
    # Librarian's Sessions bind: another Agent's Session ignores the key.
    coder_session = sessions.create("coder").address
    sessions.mutate_metadata(
        coder_session, lambda metadata: metadata.update({SKILL_AGENT_ID_KEY: LIBRARIAN_AGENT_ID})
    )
    for view, owner in (
        (resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=unbound), "librarian"),
        (resolver.resolve_agent(None, LIBRARIAN_AGENT_ID), "librarian"),
        (resolver.resolve_agent(None, "coder", session_id=coder_session.session_id), "coder"),
    ):
        assert skill_subject_id(view) == owner
        assert getattr(view, "skill_agent_id", None) is None
    # Legacy or malformed identity evidence never binds itself to whoever holds
    # the id now. Refusal leaves the stored metadata intact, including unknown fields.
    for identity in (None, "", 12, "another-incarnation"):
        metadata = {**subject_binding, SKILL_AGENT_CREATED_AT_KEY: identity, "future": {"x": 1}}
        if identity is None:
            metadata.pop(SKILL_AGENT_CREATED_AT_KEY)
        sessions.set_metadata(bound, metadata)
        with pytest.raises(AgentResolutionError):
            resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
        with pytest.raises(AgentResolutionError):
            asyncio.run(
                resolver.resolve_agent_async(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
            )
        assert sessions.get_metadata(bound) == metadata

    sessions.set_metadata(bound, subject_binding)
    archived = tmp_path / "original-subject"
    with agents.archive_files("coder", archived):
        pass
    # Recreating under the exact same wall clock still gets another incarnation.
    monkeypatch.setattr(
        "core.agents._delegation.utc_now_timestamp",
        lambda: subject_binding[SKILL_AGENT_CREATED_AT_KEY],
    )
    replacement = agents.create("coder", allowed_skills=["replacement-library"])
    assert replacement.created_at != subject_binding[SKILL_AGENT_CREATED_AT_KEY]
    with pytest.raises(AgentResolutionError):
        resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
    with pytest.raises(AgentResolutionError):
        asyncio.run(
            resolver.resolve_agent_async(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
        )
    # Restoring the original incarnation makes its old Session usable again.
    with agents.archive_files("coder", tmp_path / "replacement-subject"):
        pass
    with agents.restore_files(archived, "coder", workspace=None, root_project_id=None):
        pass
    restored = resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)
    assert restored.allowed_skills == ["review"]

    # A Session whose Agent is gone, or names the Librarian itself, cannot run.
    for subject in ("ghost", LIBRARIAN_AGENT_ID):
        sessions.set_metadata(bound, {SKILL_AGENT_ID_KEY: subject})
        with pytest.raises(AgentResolutionError, match=f"Agent {subject}, which no longer"):
            resolver.resolve_agent(None, LIBRARIAN_AGENT_ID, session_id=bound.session_id)


def test_session_overrides_reject_invalid_values_before_writing(
    agents: AgentStore, projects: ProjectStore, monkeypatch
) -> None:
    agents.create("identity", model="openai/gpt-5.2")
    checker = _openai_configured()
    resolver = _resolver(agents, projects, checker)
    sessions = agents._session_manager()
    session = sessions.create("identity")
    address = SessionAddress(None, "identity", session.id)

    with pytest.raises(ModelConfigurationError):
        resolver.update_session_overrides(
            address, {"model": "openai/ghost-model", "thinking_effort": "high"}
        )
    for invalid in ({"thinking_effort": "extreme"}, {"temperature": 3}, {"unknown": "x"}):
        with pytest.raises(ValueError):
            resolver.update_session_overrides(address, invalid)
    with monkeypatch.context() as native_only:
        catalog = SimpleNamespace(
            connections=(),
            allows_connection=lambda _: True,
            capabilities=SimpleNamespace(task_types=("image_generation",)),
        )
        native_only.setattr(checker._models, "get", lambda *_: catalog)
        for save in (resolver.update_session_overrides, resolver.remember_session_settings):
            with pytest.raises(ModelConfigurationError):
                save(address, {"model": "openai/gpt-mini"})
        with pytest.raises(ModelConfigurationError):
            resolver.resolve_agent(
                None, "identity", new_session_overrides=AgentOverrides(model="openai/gpt-mini")
            )
    assert agents.get("identity").model == "openai/gpt-5.2"
    assert sessions.metadata_value(address, "agent_overrides") is None

    # A stored Model that can no longer run fails the Session's resolution.
    stored = {"model": "openai/ghost-model", "permission_rules": {"write": "scratch"}}
    sessions.mutate_metadata(address, lambda metadata: metadata.update(agent_overrides=stored))
    with pytest.raises(ModelConfigurationError):
        resolver.resolve_agent(None, "identity", session_id=session.id)

    # A Run can replace that unavailable Model and the Session's rules (a Cron
    # job's own rules) without changing its Session.
    resolved = resolver.resolve_agent(
        None,
        "identity",
        session_id=session.id,
        run_overrides=AgentOverrides(
            model="openai/gpt-mini",
            permission_rules={"write": "work_area"},
        ),
    )
    assert resolved.model == "openai/gpt-mini"
    assert resolved.permission_rules is not None
    assert resolved.permission_rules.write == "work_area"
    async_resolved = asyncio.run(
        resolver.resolve_agent_async(
            None,
            "identity",
            session_id=session.id,
            run_overrides=AgentOverrides(model="openai/gpt-mini", thinking_effort="high"),
        )
    )
    assert (async_resolved.model, async_resolved.thinking_effort) == ("openai/gpt-mini", "high")
    assert sessions.metadata_value(address, "agent_overrides") == stored
    with pytest.raises(ModelConfigurationError):
        resolver.resolve_agent(
            None, "identity", run_overrides=AgentOverrides(model="openai/ghost-model")
        )
    for refused in (
        AgentOverrides(temperature=0.8),
        AgentOverrides(permission_grants=("Shell(ls)",)),
    ):
        with pytest.raises(ValueError):
            resolver.resolve_agent(None, "identity", run_overrides=refused)


def test_connection_bound_declared_model_falls_through_and_is_a_scan_finding(
    agents: AgentStore, projects: ProjectStore, repo: Path
) -> None:
    # The declared Model is allowlist-bound to a Connection without credentials:
    # the chain degrades to the configured Project default instead of resolving a
    # Model that would fail Connection resolution at Run time.
    checker = _checker(
        catalog={("openai", "gpt-5.2"), ("openai", "gpt-mini")},
        providers={
            "openai": _FakeProviderConfig(
                [_FakeConnection("api-key"), _FakeConnection("subscription")]
            )
        },
        usable={"openai:api-key"},
        model_connections={("openai", "gpt-5.2"): ("subscription",)},
    )
    _write_agent(repo, "builder.md", model="openai/gpt-5.2")
    project = _project(projects, repo, default_model="openai/gpt-mini")
    resolver = _resolver(agents, projects, checker)

    resolved = resolver.resolve_agent(project.project_id, "builder")
    findings = resolver.scan_project_report(project).report.findings_of(FindingType.BAD_MODEL)

    assert resolved.model == "openai/gpt-mini"
    assert [finding.agent_id for finding in findings] == ["builder"]
