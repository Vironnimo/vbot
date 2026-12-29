"""Agent store creation, loading, listing and roster order."""

import json
import re
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from core.agents import (
    APP_CHAT_PROFILES,
    LIBRARIAN_AGENT_ID,
    LIVE_BACKEND_AGENT_ID,
    LIVE_VOICE_AGENT_ID,
    AgentAlreadyExistsError,
    AgentError,
    AgentNotFoundError,
    AgentOrderConflictError,
    AgentReferencedError,
    AgentStore,
    BuiltinAgentError,
    InvalidAgentIdError,
    InvalidAgentOrderError,
    is_librarian,
    validate_agent_file,
)
from core.agents._config import AGENT_DESCRIPTION_MAX_LENGTH
from core.database import write_bootstrap_marker
from core.memory import MemoryPromptMode
from core.permissions import normalize_permission_rules
from core.settings.agent_defaults import SHIPPED_AGENT_TOOLS
from core.tools.availability import ToolAccess
from core.tools.live import LIVE_TOOL_NAMES
from core.utils.timestamps import is_canonical_timestamp
from tests.core.agents.agents_test_support import (
    TEMPLATE_FILES,
    agent_path,
    persisted,
    rewrite,
)
from tests.core.agents.agents_test_support import store as store
from tests.core.agents.agents_test_support import template_dir as template_dir


def test_create_writes_agent_json_and_workspace_without_a_session(store: AgentStore) -> None:
    agent = store.create("coder", "Coder Agent")

    data = persisted(store, "coder")

    assert data["id"] == "coder"
    assert data["name"] == "Coder Agent"
    assert data["model"] == ""
    assert data["fallback_models"] == []
    assert data["workspace"] == "agents/coder/workspace"
    assert data["root_project_id"] is None
    assert data["temperature"] is None
    # An unset top_p is not written.
    assert "top_p" not in data
    assert data["thinking_effort"] is None
    assert data["memory_prompt_mode"] == "agent_user"
    assert data["project_memory_enabled"] is True
    # New Agents stamp the effective shared template into agent.json.
    assert data["tool_access"] == {"mode": "selected", "allowed": list(SHIPPED_AGENT_TOOLS)}
    assert data["allowed_skills"] == ["*"]
    assert "tools" not in data
    # No exclusions is the default and is not written.
    assert "excluded_skills" not in data
    assert agent.excluded_skills == []
    assert data["custom_system_prompt_enabled"] is False
    assert data["librarian_enabled"] is True
    # A new Agent has no Session: its first message creates one.
    assert data["current_session_id"] == ""
    assert is_canonical_timestamp(data["created_at"])
    assert data["updated_at"] == data["created_at"]
    assert store._session_manager().list_addresses(None, agent_id="coder") == []
    assert agent.current_session_id == ""
    assert agent == store.get("coder")
    assert persisted(store, "coder") == data

    workspace_path = Path(agent.workspace)
    for filename in TEMPLATE_FILES:
        assert (workspace_path / filename).read_text(encoding="utf-8") == f"# {filename}\n"


def test_create_defaults_name_and_workspace_from_the_id(store: AgentStore) -> None:
    agent = store.create("minimal")

    assert agent.name == "minimal"
    assert store.get("minimal").name == "minimal"
    # A default-created Agent's stored workspace equals the reported default, so the
    # WebUI's "uses a custom workspace" check (workspace != default) is False.
    assert agent.workspace == store.default_workspace("minimal")
    assert agent.workspace == str((store.data_dir / "agents" / "minimal" / "workspace").resolve())


def test_missing_workspace_template_does_not_block_agent_creation(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    missing_templates = tmp_path / "missing-templates"
    store = AgentStore(tmp_path / "data", template_dir=missing_templates)

    with caplog.at_level("WARNING", logger="vbot.agents"):
        agent = store.create("repair-agent")

    assert store.get("repair-agent").id == agent.id
    assert not (Path(agent.workspace) / "SOUL.md").exists()
    assert str(missing_templates / "SOUL.md") in caplog.text


@pytest.mark.parametrize("stage", ["workspace", "delegation", "config"])
def test_create_rolls_back_when_setup_fails(
    store: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    if stage == "workspace":
        monkeypatch.setattr(store, "_seed_workspace", fail)
    elif stage == "config":
        monkeypatch.setattr(store, "_write_agent", fail)
    else:
        monkeypatch.setattr("core.agents._delegation.write_json_document", fail)

    workspace = tmp_path / "external-workspace"
    workspace.mkdir()
    with pytest.raises(OSError, match="disk full"):
        store.create(
            "coder", workspace=workspace, tools={"subagent": {"allowed_agents": ["future"]}}
        )

    assert store._session_manager().list("coder") == []
    assert not (store.data_dir / "agents" / "coder").exists()
    assert list(workspace.iterdir()) == []


def test_agent_roster_scan_failure_returns_empty_roster(
    store: AgentStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agents_dir = store.data_dir / "agents"
    store.create("beta")
    store.create("alpha")
    order_path = agents_dir / "order.json"
    original = order_path.read_bytes()
    original_iterdir = Path.iterdir

    def fail_scan(path: Path) -> Iterator[Path]:
        if path == agents_dir:
            raise OSError("scan failed")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fail_scan)

    with caplog.at_level("WARNING", logger="vbot.agents"):
        result = store.list_with_order()

    assert result.agents == ()
    assert str(agents_dir) in caplog.text
    assert store.ensure_bootstrap() is None
    assert not (agents_dir / "main").exists()
    with pytest.raises(AgentError):
        store.reorder([], expected_revision=result.order_revision)
    assert order_path.read_bytes() == original


def test_minimal_agent_config_loads_all_optional_field_defaults(store: AgentStore) -> None:
    agent_dir = store.data_dir / "agents" / "minimal"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.json").write_text(
        '{"format_version": 1, "id": "minimal"}\n', encoding="utf-8"
    )

    agent = store.get("minimal")

    assert agent.name == "minimal"
    assert agent.model == ""
    assert agent.fallback_models == []
    assert agent.temperature is None
    assert agent.thinking_effort == "medium"
    assert agent.tool_access == ToolAccess(mode="selected", allowed=SHIPPED_AGENT_TOOLS)
    assert agent.allowed_skills == ["*"]
    assert agent.tools == {}
    assert agent.memory_prompt_mode == "agent_user"
    assert agent.project_memory_enabled is True
    assert agent.custom_system_prompt_enabled is False
    assert agent.root_project_id is None
    # A missing current-Session pointer stays empty: no Session is created for it.
    assert agent.current_session_id == ""
    assert agent.created_at
    assert agent.incarnation is None
    assert "created_at" not in json.loads((agent_dir / "agent.json").read_bytes())
    identified = store.identify("minimal")
    assert identified.incarnation == identified.created_at
    assert store.get("minimal").incarnation == identified.incarnation
    assert agent.updated_at
    assert Path(agent.workspace) == agent_dir / "workspace"


@pytest.mark.parametrize(
    ("personal_mode", "selection", "expected"),
    [
        ("off", None, False),
        ("agent_user", None, True),
        ("off", True, True),
        ("agent", False, False),
    ],
)
def test_project_memory_selection_is_independent_of_personal_memory(
    store: AgentStore, personal_mode: MemoryPromptMode, selection: bool | None, expected: bool
) -> None:
    agent = store.create(
        "coder", memory_prompt_mode=personal_mode, project_memory_enabled=selection
    )
    assert agent.project_memory_enabled is expected
    assert store.get("coder").project_memory_enabled is expected
    if selection is None:
        # Documents from before the additional choice keep a Memory-off Agent off.
        data = persisted(store, "coder")
        data.pop("project_memory_enabled")
        agent_path(store, "coder").write_text(json.dumps(data), encoding="utf-8")
        assert store.get("coder").project_memory_enabled is expected
    updated = store.update("coder", project_memory_enabled=not expected)
    assert updated.project_memory_enabled is not expected
    assert updated.memory_prompt_mode == personal_mode


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "Missing id"},
        {"id": []},
        {"id": "invalid", "builtin": {}},
        {"id": "invalid", "workspace": "broken\x00path"},
    ],
    ids=["missing-id", "invalid-id", "invalid-builtin", "unusable-workspace"],
)
def test_list_skips_invalid_agent_without_hiding_valid_agents(
    store: AgentStore,
    caplog: pytest.LogCaptureFixture,
    fields: dict[str, Any],
) -> None:
    store.create("valid", "Valid")
    invalid_dir = store.data_dir / "agents" / "invalid"
    invalid_dir.mkdir(parents=True)
    document = json.dumps({"format_version": 1, **fields})
    config = invalid_dir / "agent.json"
    config.write_text(document, encoding="utf-8")

    agents = store.list()

    assert [agent.id for agent in agents] == ["valid"]
    assert store.exists("invalid") is False
    assert config.read_text(encoding="utf-8") == document
    assert caplog.records


@pytest.mark.parametrize(
    "damage", [b"{", b'{"format_version": 1, "id": 3}', pytest.param(None, id="directory")]
)
def test_roster_preserves_an_invalid_members_slot_until_repair(
    store: AgentStore, damage: bytes | None
) -> None:
    for agent_id in ("gamma", "alpha", "beta"):
        store.create(agent_id)
    roster = store.personal_roster()
    config = agent_path(store, "alpha")
    original = config.read_bytes()
    if damage is None:
        config.unlink()
        config.mkdir()
        with pytest.raises(OSError):
            store.get("alpha")
    else:
        config.write_bytes(damage)

    partial = store.personal_roster()
    assert [agent.id for agent in partial.agents] == ["gamma", "beta"]
    assert not partial.complete
    with pytest.raises(AgentError):
        store.reorder(["beta", "gamma"], expected_revision=partial.order_revision)

    if damage is None:
        config.rmdir()
    config.write_bytes(original)
    repaired = store.personal_roster()
    assert repaired.complete and repaired.order_revision == roster.order_revision
    assert [agent.id for agent in repaired.agents] == ["gamma", "alpha", "beta"]

    config.unlink()
    removed = store.personal_roster()
    assert removed.complete and removed.order_revision == roster.order_revision + 1
    assert [agent.id for agent in removed.agents] == ["gamma", "beta"]


def test_ensure_bootstrap_avoids_invalid_main_directory(store: AgentStore) -> None:
    invalid_dir = store.data_dir / "agents" / "main"
    invalid_dir.mkdir(parents=True)
    (invalid_dir / "agent.json").write_text("not json\n", encoding="utf-8")
    store.create("factory-leader", extension_owner="factory")

    created = store.ensure_bootstrap()

    assert created is not None
    assert created.id == "main-2"
    assert [agent.id for agent in store.personal_roster().agents] == ["main-2"]
    # The first Agent is the user's own: every Tool, every Skill and full access,
    # whatever the shared default gives other Agents.
    data = persisted(store, "main-2")
    assert data["tool_access"] == {"mode": "all"}
    assert data["allowed_skills"] == ["*"]
    assert data["permission_profile"] == "full_access"


def test_bootstrap_defers_creation_while_identity_history_is_unreadable(store: AgentStore) -> None:
    history = store.data_dir / "agents" / "retirements.json"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_bytes(b"incomplete")

    assert store.ensure_bootstrap() is None
    assert not (history.parent / "main").exists()
    assert history.read_bytes() == b"incomplete"

    history.unlink()
    assert store.ensure_bootstrap() is not None
    assert store.exists("main")


def test_a_new_agent_never_takes_an_id_that_secret_grants_still_name(
    tmp_path: Path, template_dir: Path
) -> None:
    """An archived Agent's grants wait for its restore; a namesake would inherit them."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    granted = {"main": ("secret:API",), "coder": ("secret:API", "secret:DB")}
    store = AgentStore(
        data_dir, template_dir=template_dir, id_references=lambda id: granted.get(id, ())
    )

    bootstrap = store.ensure_bootstrap()
    with pytest.raises(AgentReferencedError) as refused:
        store.create("coder")

    assert bootstrap is not None and bootstrap.id == "main-2"
    assert refused.value.references == ("secret:API", "secret:DB")
    assert "Restore that Agent, or remove these grants" in str(refused.value)
    assert not store.exists("coder")


def test_ensure_builtin_agents_creates_them_outside_the_roster(store: AgentStore) -> None:
    store.ensure_bootstrap()

    store.ensure_builtin_agents()

    librarian = store.librarian()
    assert librarian is not None and is_librarian(librarian)
    assert (librarian.id, librarian.name, librarian.model) == ("librarian", "Librarian", "")
    assert persisted(store, "librarian")["builtin"] == "librarian"
    assert persisted(store, LIVE_VOICE_AGENT_ID)["builtin"] == "live_voice"
    assert persisted(store, LIVE_BACKEND_AGENT_ID)["builtin"] == "live_backend"
    assert "builtin" not in persisted(store, "main")
    assert [agent.id for agent in store.list()] == ["main"]
    assert [agent.id for agent in store.list_with_builtins()] == [
        "main",
        "librarian",
        LIVE_VOICE_AGENT_ID,
        LIVE_BACKEND_AGENT_ID,
        APP_CHAT_PROFILES["app"].agent_id,
    ]
    assert json.loads((store.data_dir / "agents" / "order.json").read_text())["agent_ids"] == [
        "main"
    ]
    assert store.get_raw("librarian").current_session_id == librarian.current_session_id
    # The Agents of a Live call start with the Live Tools, always usable.
    voice = store.builtin_agent("live_voice")
    backend = store.builtin_agent("live_backend")
    assert voice is not None and backend is not None
    assert voice.tool_access == ToolAccess(
        mode="selected",
        allowed=LIVE_TOOL_NAMES,
        fixed=True,
        live_call=True,
    )
    assert backend.tool_access == ToolAccess(
        mode="selected",
        allowed=(*LIVE_TOOL_NAMES, "web_search", "web_fetch"),
        fixed=True,
        live_call=True,
    )
    # Later starts find them; offline edits never widen what they can do.
    profile = APP_CHAT_PROFILES["app"]
    for agent_id in ("librarian", LIVE_VOICE_AGENT_ID, profile.agent_id):
        rewrite(
            store,
            agent_id,
            tool_access={"mode": "all"},
            memory_prompt_mode="agent_user",
            project_memory_enabled=True,
            custom_system_prompt_enabled=True,
            librarian_enabled=True,
            tools={"subagent": {"allowed_agents": ["*"]}},
        )
    store.ensure_builtin_agents()
    again = store.librarian()
    assert again is not None and again.created_at == librarian.created_at
    assert again.tool_access == ToolAccess(
        mode="selected", allowed=("skill", "skill_manage"), fixed=True
    )
    voice_again = store.get(LIVE_VOICE_AGENT_ID)
    assert voice_again.tool_access == ToolAccess(mode="all", fixed=True, live_call=True)
    app_agent = store.builtin_agent(profile.builtin)
    assert app_agent is not None and app_agent.id == "app-assistant"
    assert app_agent.tool_access == ToolAccess(
        mode="selected", allowed=("skill", "vbot"), fixed=True, exact=True
    )
    assert app_agent.allowed_skills == ["vbot-docs"]
    assert app_agent.instructions == profile.role
    assert app_agent.bundled_prompt
    with pytest.raises(BuiltinAgentError):
        store.update(app_agent.id, tool_access={"mode": "all"})
    for agent in (again, voice_again, app_agent):
        assert (
            agent.memory_prompt_mode,
            agent.project_memory_enabled,
            agent.custom_system_prompt_enabled,
            agent.librarian_enabled,
            agent.tools,
        ) == ("off", False, False, False, {})
    assert store.librarian_problem() is None


@pytest.mark.parametrize("problem", ["agent_id_taken", "invalid_config"])
def test_an_agent_holding_the_librarian_id_stays_and_the_librarian_is_unavailable(
    store: AgentStore, problem: str
) -> None:
    # A user's Agent with the id from before vBot reserved it, or a broken config.
    store.create("keeper", "Keeper")
    (store.data_dir / "agents" / "keeper").rename(store.data_dir / "agents" / "librarian")
    if problem == "agent_id_taken":
        rewrite(store, "librarian", id="librarian")
    else:
        rewrite(store, "librarian", id="librarian", builtin="unknown")
    before = agent_path(store, "librarian").read_bytes()

    store.ensure_builtin_agents()

    assert store.librarian_problem() == problem
    assert store.librarian() is None
    assert agent_path(store, "librarian").read_bytes() == before
    # vbot doctor config names the cause at the file.
    report = validate_agent_file(agent_path(store, "librarian"))
    assert [(item.severity, item.path) for item in report.diagnostics] == [
        ("warning", "$.id") if problem == "agent_id_taken" else ("error", "$.builtin")
    ]
    assert [agent.id for agent in store.list_with_builtins()] == [
        *(["librarian"] if problem == "agent_id_taken" else []),
        LIVE_VOICE_AGENT_ID,
        LIVE_BACKEND_AGENT_ID,
        APP_CHAT_PROFILES["app"].agent_id,
    ]


def test_the_librarian_keeps_its_id_and_existence_and_changes_only_model_settings(
    store: AgentStore,
) -> None:
    store.ensure_bootstrap()
    store.ensure_builtin_agents()

    updated = store.update(
        LIBRARIAN_AGENT_ID,
        model="openai/gpt-5",
        fallback_models=["anthropic/claude"],
        temperature=0.2,
        top_p=0.9,
        thinking_effort="high",
    )

    assert (updated.model, updated.fallback_models, updated.temperature, updated.top_p) == (
        "openai/gpt-5",
        ["anthropic/claude"],
        0.2,
        0.9,
    )
    for operation in (
        lambda: store.update(LIBRARIAN_AGENT_ID, name="Curator"),
        lambda: store.update(LIBRARIAN_AGENT_ID, tool_access={"mode": "all"}),
        lambda: store.update(LIBRARIAN_AGENT_ID, tool_loading={"on_demand": True}),
        lambda: store.rename(LIBRARIAN_AGENT_ID, "curator"),
        lambda: store.archive_files(LIBRARIAN_AGENT_ID, store.data_dir / "payload").__enter__(),
    ):
        with pytest.raises(BuiltinAgentError):
            operation()
    with pytest.raises(InvalidAgentIdError):
        store.rename("main", "LIBRARIAN")
    assert store.restore_target_problem("librarian") == "agent_id_taken"
    assert store.get(LIBRARIAN_AGENT_ID).name == "Librarian"
    assert not (store.data_dir / "payload").exists()
    # The Agents of a Live call also take their Tools from the user.
    backend = store.update(
        LIVE_BACKEND_AGENT_ID, tool_access={"mode": "selected", "allowed": ["overview"]}
    )
    assert backend.tool_access == ToolAccess(
        mode="selected",
        allowed=("overview",),
        fixed=True,
        live_call=True,
    )
    assert store.get(LIVE_BACKEND_AGENT_ID).tool_access == backend.tool_access
    with pytest.raises(BuiltinAgentError):
        store.update(LIVE_VOICE_AGENT_ID, memory_prompt_mode="agent")
    with pytest.raises(InvalidAgentIdError):
        store.create("Live-Voice", "Mine")
    # An archived Agent never returns under a built-in id, even while that Agent is missing.
    shutil.rmtree(store.data_dir / "agents" / "live-voice")
    assert store.restore_target_problem("Live-Voice") == "agent_id_taken"


def test_create_with_custom_values_persists_schema_and_keeps_workspace_files(
    store: AgentStore, tmp_path: Path
) -> None:
    custom_workspace = tmp_path / "custom-workspace"
    custom_workspace.mkdir()
    (custom_workspace / "SOUL.md").write_text("custom soul", encoding="utf-8")
    tools = {
        "bash": {"allowed_env": ["OPENAI_API_KEY"]},
        "subagent": {"allowed_agents": ["researcher", "builder@vbot"]},
    }

    agent = store.create(
        "researcher_1",
        "Research Agent",
        model="openrouter/deepseek/deepseek-v4-pro",
        fallback_models=["openai/gpt-5.2", "anthropic/claude-haiku-4.5"],
        workspace=custom_workspace,
        temperature=0.7,
        top_p=0.9,
        thinking_effort="high",
        memory_prompt_mode="agent",
        tool_access={"mode": "selected", "allowed": []},
        allowed_skills=["memory"],
        excluded_skills=["pdf", "xlsx", "pdf"],
        tools={**tools, "bash": {"allowed_env": ["OPENAI_API_KEY", "OPENAI_API_KEY"]}},
        custom_system_prompt_enabled=True,
    )

    assert agent.workspace == str(custom_workspace.resolve())
    assert agent.tool_access == ToolAccess(mode="selected")
    assert agent.allowed_skills == ["memory"]
    assert agent.excluded_skills == ["pdf", "xlsx"]  # duplicates collapse in order
    assert agent.tools == tools  # duplicate env grants collapse
    assert agent.memory_prompt_mode == "agent"
    assert agent.custom_system_prompt_enabled is True
    data = persisted(store, "researcher_1")
    assert data["workspace"] == str(custom_workspace.resolve())
    assert data["tools"] == tools
    assert data["excluded_skills"] == ["pdf", "xlsx"]
    assert data["top_p"] == 0.9
    assert store.get("researcher_1") == agent
    # Seeding never overwrites an existing workspace file, and memory files belong to
    # the memory system.
    assert (custom_workspace / "SOUL.md").read_text(encoding="utf-8") == "custom soul"
    assert not (custom_workspace / "USER.md").exists()
    assert not (custom_workspace / "MEMORY.md").exists()


@pytest.mark.parametrize(
    ("policy", "updated"),
    [
        ({"mode": "all", "granted": ["analyze_image"]}, {"mode": "all"}),
        (
            {"mode": "selected", "allowed": ["analyze_image"], "granted": ["analyze_image"]},
            {"mode": "selected", "allowed": ["analyze_image"]},
        ),
        (
            {"mode": "selected", "allowed": ["read_file"], "denied": ["memory"]},
            {"mode": "selected", "allowed": ["read"]},
        ),
    ],
    ids=["vision-grant-all", "vision-grant-selected", "explicit-denial"],
)
def test_tool_access_round_trips_and_updates_keep_tool_settings(
    store: AgentStore, policy: dict[str, Any], updated: dict[str, Any]
) -> None:
    subagent = {"subagent": {"allowed_agents": ["worker"]}}
    store.create("coder", "Coder", tool_access=policy, tools=subagent)

    assert store.get("coder").tool_access.to_dict() == policy
    assert persisted(store, "coder")["tool_access"] == policy

    # Revoking a grant or disabling a Tool keeps that Tool's settings for later.
    changed = store.update("coder", tool_access=updated)

    assert changed.tool_access.to_dict() == updated
    assert changed.tools == subagent
    assert persisted(store, "coder")["tools"] == subagent


def test_tool_loading_persists_as_given_and_clears(store: AgentStore) -> None:
    store.create("coder", "Coder", tool_loading={"on_demand": True})

    # A part the setting leaves out is inherited; nothing else is written.
    assert store.get("coder").tool_loading == {"on_demand": True}
    assert persisted(store, "coder")["tool_loading"] == {"on_demand": True}

    # An explicit list, also an empty one, and unregistered Tool names stay as given,
    # with or without the switch.
    for value in (
        {"on_demand": True, "always_loaded": []},
        {"on_demand": True, "always_loaded": ["read", "mcp_future_tool"]},
        {"always_loaded": ["read"]},
    ):
        assert store.update("coder", tool_loading=value).tool_loading == value
        assert persisted(store, "coder")["tool_loading"] == value

    # A setting with neither part inherits both, the same as none.
    cleared_values: tuple[dict[str, Any] | None, ...] = ({}, None)
    for cleared in cleared_values:
        store.update("coder", tool_loading={"on_demand": False})
        assert store.update("coder", tool_loading=cleared).tool_loading is None
        assert "tool_loading" not in persisted(store, "coder")


def test_context_commands_persist_normalized_and_clear(store: AgentStore) -> None:
    store.create("coder", "Coder")

    updated = store.update("coder", context_commands=[" git status ", "git log -3", "git status"])

    assert updated.context_commands == ["git status", "git log -3"]
    assert persisted(store, "coder")["context_commands"] == ["git status", "git log -3"]
    with pytest.raises(AgentError, match="at most 10 commands"):
        store.update("coder", context_commands=[f"echo {index}" for index in range(11)])
    assert store.update("coder", context_commands=[]).context_commands == []
    assert "context_commands" not in persisted(store, "coder")


def test_permission_rules_persist_normalized_and_clear(store: AgentStore) -> None:
    store.create(
        "coder", "Coder", permission_rules={"read": "work_area", "deny": ["read({workdir}/x)"]}
    )

    # The normalized form is stored and read back; unset parts stay unset.
    stored = {"read": "work_area", "deny": ["Read({workdir}/x)"]}
    assert persisted(store, "coder")["permission_rules"] == stored
    assert store.get_raw("coder").permission_rules == normalize_permission_rules(stored)

    with pytest.raises(AgentError, match="permission_rules.write"):
        store.update("coder", permission_rules={"write": "everywhere"})
    assert persisted(store, "coder")["permission_rules"] == stored

    with pytest.raises(AgentError):
        store.update("coder", permission_rules=stored, permission_profile="Editors")
    store.update("coder", permission_profile="Editors")
    assert persisted(store, "coder")["permission_profile"] == "Editors"
    assert "permission_rules" not in persisted(store, "coder")
    with pytest.raises(AgentError):
        store.update("coder", permission_rules=stored, require_no_permission_profile=True)
    assert store.get_raw("coder").permission_profile == "Editors"
    store.update("coder", permission_rules=stored)
    assert "permission_profile" not in persisted(store, "coder")
    assert persisted(store, "coder")["permission_rules"] == stored

    store.update("coder", permission_rules=None)
    assert store.get_raw("coder").permission_rules is None
    assert "permission_rules" not in persisted(store, "coder")


def test_description_persists_as_one_trimmed_line_and_clears(store: AgentStore) -> None:
    store.create("coder", "Coder", description="  Reviews code changes  ")

    assert store.get("coder").description == "Reviews code changes"
    assert persisted(store, "coder")["description"] == "Reviews code changes"

    # It reaches other Agents' System Prompts as one catalog line.
    for invalid in ("Reviews\ncode", "x" * (AGENT_DESCRIPTION_MAX_LENGTH + 1), 42):
        with pytest.raises(AgentError):
            store.update("coder", description=invalid)

    assert store.update("coder", description="").description == ""
    assert "description" not in persisted(store, "coder")


def test_workspace_inside_data_dir_persists_relative_and_follows_a_moved_data_dir(
    tmp_path: Path, template_dir: Path
) -> None:
    original_data_dir = tmp_path / "original-data"
    original_store = AgentStore(original_data_dir, template_dir=template_dir)
    shared = original_data_dir / "shared-workspaces" / "researcher"
    researcher = original_store.create("researcher", "Researcher", workspace=shared)
    coder = original_store.create("coder", "Coder")
    Path(coder.workspace, "MEMORY.md").write_text("portable memory", encoding="utf-8")

    assert researcher.workspace == str(shared.resolve())
    assert persisted(original_store, "researcher")["workspace"] == "shared-workspaces/researcher"

    moved_data_dir = tmp_path / "moved-data"
    shutil.move(str(original_data_dir), str(moved_data_dir))
    moved_store = AgentStore(moved_data_dir, template_dir=template_dir)
    loaded = moved_store.get("coder")

    expected_workspace = moved_data_dir / "agents" / "coder" / "workspace"
    assert loaded.workspace == str(expected_workspace.resolve())
    assert Path(loaded.workspace, "MEMORY.md").read_text(encoding="utf-8") == "portable memory"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("name", 12, "name must be a string or null"),
        ("model", 12, "model must be a string"),
        ("fallback_models", 12, "fallback_models must be a list of strings"),
        ("fallback_models", ["openai/gpt-5.2", "openai/gpt-5.2"], "must not contain duplicates"),
        ("fallback_models", ["openai/gpt-5.2"] * 6, "accepts at most 5 entries"),
        ("temperature", "0.4", "temperature must be a number"),
        ("temperature", 2.1, "temperature must be between"),
        ("top_p", 1.5, "top_p must be between 0 and 1"),
        ("thinking_effort", "extreme", "thinking_effort must be one of"),
        # The retired Provider default: an effort always names a level.
        ("thinking_effort", "", "thinking_effort must be one of"),
        ("memory_prompt_mode", "sometimes", "memory_prompt_mode must be one of"),
        ("memory_prompt_mode", True, "memory_prompt_mode must be a string"),
        ("tool_access", "read_file", "tool_access must be an object"),
        (
            "tool_access",
            {"mode": "selected", "allowed": ["read_file", 1]},
            "tool_access.allowed must be a list of strings",
        ),
        ("allowed_skills", ["debugging", None], "allowed_skills must be a list of strings"),
        ("excluded_skills", "pdf", "excluded_skills must be a list of non-empty strings"),
        ("excluded_skills", ["pdf", " "], "excluded_skills must be a list of non-empty strings"),
        (
            "excluded_skills",
            ["*"],
            'excluded_skills cannot contain "*"; set allowed_skills to [] to allow no Skills',
        ),
        ("tools", [], "tools must be an object"),
        (
            "tools",
            {"subagent": {"allowed_agents": ["worker", 1]}},
            "tools.subagent.allowed_agents must be a list of strings",
        ),
        (
            "custom_system_prompt_enabled",
            "yes",
            "custom_system_prompt_enabled must be a boolean",
        ),
        ("tool_loading", {"on_demand": "yes"}, "tool_loading.on_demand must be a boolean"),
        (
            "tool_loading",
            {"on_demand": True, "always_loaded": ["read", "read"]},
            "tool_loading.always_loaded must not contain duplicate names",
        ),
        (
            "tool_loading",
            {"on_demand": True, "always_loaded": ["*"]},
            "tool_loading.always_loaded cannot contain '*'",
        ),
        ("tool_loading", {"on_demand": True, "lazy": True}, "unsupported tool_loading fields"),
    ],
)
def test_create_rejects_invalid_mutable_fields(
    store: AgentStore,
    field: str,
    value: object,
    message: str,
) -> None:
    name = value if field == "name" else "Coder Agent"
    fields: dict[str, Any] = {} if field == "name" else {field: value}

    with pytest.raises(AgentError, match=re.escape(message)):
        store.create("coder", name, **fields)  # type: ignore[arg-type]
    assert store.exists("coder") is False


@pytest.mark.parametrize("thinking_effort", [None, "none", "max"])
def test_create_accepts_supported_thinking_efforts_and_null_settings(
    store: AgentStore,
    thinking_effort: str | None,
) -> None:
    agent = store.create("coder", "Coder", temperature=None, thinking_effort=thinking_effort)

    # Without its own effort the Agent runs on the shared default.
    assert agent.thinking_effort == (thinking_effort or "medium")
    assert agent.temperature is None
    raw = store.get_raw("coder")
    assert (raw.temperature, raw.thinking_effort) == (None, thinking_effort)
    assert persisted(store, "coder")["thinking_effort"] == thinking_effort
    assert persisted(store, "coder")["temperature"] is None


def test_create_rejects_duplicate_agent(store: AgentStore) -> None:
    store.create("coder", "Coder Agent")

    with pytest.raises(AgentAlreadyExistsError, match="coder"):
        store.create("coder", "Coder Agent")


@pytest.mark.parametrize(
    "agent_id",
    # Names Windows reserves are refused on every platform, so data stays portable;
    # the built-in Librarian's id is reserved in any case.
    ["", "../escape", "with space", "slash/name", "con", "Aux", "lpt0", "librarian", "Librarian"],
)
def test_create_rejects_unsafe_agent_id(store: AgentStore, agent_id: str) -> None:
    with pytest.raises(InvalidAgentIdError):
        store.create(agent_id, "Unsafe Agent")


@pytest.mark.parametrize("agent_id", ["missing", "MAIN"])
def test_unknown_or_case_variant_agent_id_is_not_found(store: AgentStore, agent_id: str) -> None:
    # Ids are exact. A case-insensitive filesystem (Windows) opens the stored ``main``
    # tree for ``MAIN``; that different id must still name no Agent on every platform,
    # and lifecycle operations must never touch the real Agent through it.
    store.create("main", "Main")

    for operation in (
        lambda: store.get(agent_id),
        lambda: store.get_raw(agent_id),
        lambda: store.capture_creation_identity(agent_id),
        lambda: store.update(agent_id, name="Renamed"),
        lambda: store.rename(agent_id, "other"),
        lambda: store.archive_files(agent_id, store.data_dir / "payload").__enter__(),
        lambda: store.reset_current_after_session_removed(agent_id, "ses_missing"),
    ):
        with pytest.raises(AgentNotFoundError, match=agent_id):
            operation()

    assert store.exists(agent_id) is False
    assert store.get("main").name == "Main"
    assert [agent.id for agent in store.list()] == ["main"]


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "other"},
        {"tool_access": {"mode": "selected"}},
        # Never run unrestricted on rules that cannot be read.
        {"permission_rules": {"read": "everywhere"}},
    ],
    ids=["id-disagrees-with-directory", "invalid-schema", "invalid-permission-rules"],
)
def test_get_rejects_an_invalid_stored_agent(store: AgentStore, changes: dict[str, Any]) -> None:
    store.create("coder", "Coder")
    rewrite(store, "coder", **changes)

    # The stored Agent is broken, not missing.
    for operation in (store.get, store.capture_creation_identity):
        with pytest.raises(AgentError) as exc_info:
            operation("coder")
        assert not isinstance(exc_info.value, AgentNotFoundError)
    assert store.exists("coder") is False


def test_create_appends_agents_to_persisted_order(store: AgentStore) -> None:
    store.create("beta", "Beta Agent")
    store.create("alpha", "Alpha Agent")

    listing = store.list_with_order()
    order = store.data_dir / "agents" / "order.json"

    assert [agent.id for agent in listing.agents] == ["beta", "alpha"]
    assert json.loads(order.read_text(encoding="utf-8")) == {
        "format_version": 1,
        "revision": listing.order_revision,
        "agent_ids": ["beta", "alpha"],
    }

    # Without a persisted order the roster falls back to historical id order.
    order.unlink()
    fallback = store.list_with_order()

    assert [agent.id for agent in fallback.agents] == ["alpha", "beta"]
    assert fallback.order_revision == 1


def test_reorder_persists_complete_roster_with_revision(
    store: AgentStore, deny_access: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create("alpha", "Alpha Agent")
    store.create("beta", "Beta Agent")
    initial = store.personal_roster()
    store.create("factory-leader", extension_owner="factory")

    reordered = store.reorder(
        ["beta", "alpha"],
        expected_revision=initial.order_revision,
    )

    assert [agent.id for agent in reordered.agents] == ["beta", "alpha"]
    assert reordered.order_revision == initial.order_revision + 1
    assert reordered.order_changed is True
    assert [agent.id for agent in store.list()] == ["beta", "alpha", "factory-leader"]
    order_path = store.data_dir / "agents" / "order.json"
    # A pre-upgrade order included Extension-owned Agents among personal ones.
    legacy_order = json.loads(order_path.read_bytes())
    legacy_order["agent_ids"].insert(1, "factory-leader")
    order_path.write_text(json.dumps(legacy_order), encoding="utf-8")
    migrated = store.personal_roster()
    assert [agent.id for agent in migrated.agents] == ["beta", "alpha"]
    assert migrated.order_revision == reordered.order_revision + 1
    original = order_path.read_bytes()
    deny_access(agent_path(store, "beta"))
    partial = store.personal_roster()
    assert [agent.id for agent in partial.agents] == ["alpha"]
    with pytest.raises(AgentError):
        store.reorder(["alpha"], expected_revision=partial.order_revision)
    assert order_path.read_bytes() == original
    monkeypatch.undo()
    # A fallback revision from a failed read cannot authorize a reorder even
    # if the file is readable again by the time the write guard opens it.
    original_open = Path.open

    def fail_order_once(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == order_path:
            monkeypatch.setattr(Path, "open", original_open)
            raise OSError("transient read failure")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_order_once)
    with pytest.raises(AgentError):
        store.reorder(["beta", "alpha"], expected_revision=0)
    assert order_path.read_bytes() == original
    repeated = store.reorder(["beta", "alpha"], expected_revision=0)
    assert (repeated.order_revision, repeated.order_changed) == (
        migrated.order_revision,
        False,
    )
    assert order_path.read_bytes() == original


def test_empty_roster_reorder_materializes_an_order_with_revision_check(store: AgentStore) -> None:
    order_path = store.data_dir / "agents" / "order.json"
    with pytest.raises(AgentOrderConflictError) as refused:
        store.reorder([], expected_revision=1)
    assert refused.value.current_revision == 0
    assert not order_path.exists()

    first = store.reorder([], expected_revision=0)
    assert (first.agents, first.order_revision, first.order_changed) == ((), 1, True)
    original = order_path.read_bytes()
    repeated = store.reorder([], expected_revision=0)
    assert (repeated.order_revision, repeated.order_changed) == (1, False)
    assert order_path.read_bytes() == original


@pytest.mark.parametrize(
    ("ids", "revision"),
    [
        (["alpha"], True),
        (["alpha"], -1),
        (["alpha"], "0"),
        ("alpha", 0),
        ([1], 0),
        (["../alpha"], 0),
        (["alpha", "alpha"], 0),
    ],
    ids=[
        "boolean-revision",
        "negative-revision",
        "text-revision",
        "scalar",
        "nonstring",
        "id",
        "duplicate",
    ],
)
def test_reorder_rejects_malformed_requests_before_changing_order(
    store: AgentStore, ids: Any, revision: Any
) -> None:
    store.create("alpha", "Alpha Agent")
    order_path = store.data_dir / "agents" / "order.json"
    original = order_path.read_bytes()

    with pytest.raises(InvalidAgentOrderError):
        store.reorder(ids, expected_revision=revision)

    assert order_path.read_bytes() == original


@pytest.mark.parametrize("conflict", ["stale-revision", "roster-changed"])
def test_reorder_rejects_a_conflict_without_changing_order(
    store: AgentStore, conflict: str
) -> None:
    store.create("alpha", "Alpha Agent")
    initial = store.list_with_order()
    store.create("beta", "Beta Agent")
    if conflict == "stale-revision":
        current = store.list_with_order()
        store.reorder(["beta", "alpha"], expected_revision=current.order_revision)
        expected = ["beta", "alpha"]
        order, match = ["alpha", "beta"], "order changed"
    else:
        expected = ["alpha", "beta"]
        order, match = ["alpha"], "roster changed"

    with pytest.raises(AgentOrderConflictError, match=match):
        store.reorder(order, expected_revision=initial.order_revision)

    assert [agent.id for agent in store.list()] == expected


@pytest.mark.parametrize("loading", [{"on_demand": True}, {}])
def test_agent_update_keeps_unknown_fields_of_every_modeled_level(
    store: AgentStore, loading: dict[str, bool]
) -> None:
    store.create("coder", "Coder")
    rewrite(
        store,
        "coder",
        future_field={"kept": True},
        allowed_tools=["bash"],
        tool_access={"mode": "all", "future_access": 1},
        tools={
            "bash": {"allowed_env": ["HOME"], "future_bash": 2},
            "subagent": {"allowed_agents": ["*"], "future_subagent": 3},
            "custom": {"anything": 4},
        },
        compaction_policy={
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 1000, "future_trigger": 5},
            "strategy": {"type": "continuation"},
            "future_policy": 6,
        },
        tool_loading={**loading, "future_loading": 7},
    )

    loaded = store.get("coder")
    store.update("coder", name="Renamed")

    assert loaded.tools["bash"] == {"allowed_env": ["HOME"]}
    assert loaded.compaction_policy is not None
    assert "future_policy" not in loaded.compaction_policy
    assert loaded.tool_loading == (loading or None)
    rewritten = persisted(store, "coder")
    assert rewritten["format_version"] == 1
    assert rewritten["name"] == "Renamed"
    assert rewritten["future_field"] == {"kept": True}
    assert rewritten["allowed_tools"] == ["bash"]
    assert rewritten["tool_access"] == {"mode": "all", "future_access": 1}
    assert rewritten["tools"]["bash"]["future_bash"] == 2
    assert rewritten["tools"]["subagent"]["future_subagent"] == 3
    assert rewritten["tools"]["custom"] == {"anything": 4}
    assert rewritten["compaction_policy"]["future_policy"] == 6
    assert rewritten["compaction_policy"]["trigger"]["future_trigger"] == 5
    assert rewritten["tool_loading"] == {**loading, "future_loading": 7}
    store.update("coder", tool_loading={})
    assert "tool_loading" not in persisted(store, "coder")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"format_version": 2}, "written by a newer vBot"),
        # A rule part this vBot does not know may restrict: never apply the rest
        # without it, never drop it.
        (
            {"permission_rules": {"read": "work_area", "mcp": "listed"}},
            'permission_rules has no part "mcp"',
        ),
    ],
    ids=["newer-format", "unknown-permission-rule-part"],
)
def test_agent_written_by_a_newer_vbot_is_refused_and_left_unchanged(
    store: AgentStore, changes: dict[str, Any], message: str
) -> None:
    store.create("coder", "Coder")
    rewrite(store, "coder", **changes)
    original = agent_path(store, "coder").read_text(encoding="utf-8")

    with pytest.raises(AgentError, match=message):
        store.get("coder")
    with pytest.raises(AgentError, match=message):
        store.update("coder", name="Renamed")
    assert agent_path(store, "coder").read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("original", "unreadable"),
    [
        ('{"format_version": 2, "revision": 9, "agent_ids": ["alpha", "beta"]}', False),
        # An order that cannot even be checked is not missing.
        ('{"format_version": 1, "revision": 9, "agent_ids": ["alpha", "beta"]}', True),
        ('{"format_version": 1, "revision": true, "agent_ids": ["alpha", "beta"]}', False),
        ('{"format_version": 1, "agent_ids": ["alpha", "beta"]}', False),
        ('{"format_version": 1, "revision": 9, "agent_ids": ["alpha", "alpha"]}', False),
        ('{"format_version": 1, "revision": 9, "agent_ids": ["../alpha"]}', False),
        ('{"format_version": 1, "revision": 9, "agent_ids": [1]}', False),
        ('{"format_version": 1, "revision": 9, "agent_ids": "alpha"}', False),
    ],
    ids=[
        "newer-format",
        "unreadable",
        "boolean-revision",
        "missing-revision",
        "duplicate",
        "unsafe-id",
        "nonstring",
        "scalar",
    ],
)
def test_invalid_agent_order_is_never_overwritten(
    store: AgentStore,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    original: str,
    unreadable: bool,
) -> None:
    store.create("beta", "Beta Agent")
    store.create("alpha", "Alpha Agent")
    order_path = store.data_dir / "agents" / "order.json"
    order_path.write_text(original, encoding="utf-8")
    if unreadable:
        deny_access(order_path)

    listing = store.list_with_order()
    assert {agent.id for agent in listing.agents} == {"alpha", "beta"}
    with pytest.raises(AgentError, match="Refusing to overwrite Agent order"):
        store.reorder(["alpha", "beta"], expected_revision=listing.order_revision)

    monkeypatch.undo()
    assert order_path.read_text(encoding="utf-8") == original
