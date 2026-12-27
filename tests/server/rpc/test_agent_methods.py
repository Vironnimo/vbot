"""Identity Agent RPCs: payload, mutable fields, validation, ordering and custom prompts.

Rename and delete live in ``test_agent_methods_lifecycle.py``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.agents.agents import AgentStore
from core.computers.ssh import SshDirectory
from core.models import Capabilities, Model, ReasoningCapabilities
from core.permissions import BUILTIN_PERMISSION_PROFILES, PermissionRules, permission_rules_to_dict
from core.projects.resolver import AgentResolver, ModelConfigurationChecker
from core.projects.store import ProjectStore
from core.prompts import LayoutEntry, load_bundled_default_layout
from core.providers.providers import GLOBAL_CONTEXT_WINDOW_FLOOR
from core.runtime._new_tools import attach_known_tools
from core.secrets.agent_secrets import SecretMasker
from core.sessions import ChatSessionManager
from core.settings.agent_defaults import SHIPPED_AGENT_TOOLS
from core.storage import StorageManager
from core.tools import ToolRegistry
from core.tools.known_tools import KnownTools
from core.tools.tool_loading import DEFAULT_ALWAYS_LOADED_TOOLS
from server.access import bound_principal
from server.access._principal import HOST
from server.events import RESOURCE_KIND_NEW_TOOLS
from server.rpc.event_bridge import publish_resource_changed
from tests.core.tools.tools_test_support import register_read_file
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    _no_models_dev_fetch,
    make_state,
    resource_changes,
    rpc_error,
    rpc_result,
)
from tests.session_store_support import prepare_session_store

__all__ = ["_no_models_dev_fetch"]


def _add_model(state: Any, model_id: str, **fields: Any) -> None:
    """Register one extra OpenAI catalog model on this test's state only."""
    fields.setdefault("context_window", 256000)
    fields.setdefault("max_output_tokens", 32000)
    state.runtime.models._models["openai"].append(
        Model(
            model_id=model_id,
            name=model_id,
            capabilities=Capabilities(
                vision=False,
                tools=True,
                json_mode=True,
                reasoning=ReasoningCapabilities(supported=False),
            ),
            **fields,
        )
    )


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_default_ssh_project_requires_operator_authority(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents = _real_agent_state(tmp_path / "real", {}).runtime.agents
    state.runtime.agents.create("coder")
    state.runtime.projects = ProjectStore(tmp_path, sessions=state.runtime.chat_sessions)
    directory = SshDirectory("builder", "/work")
    state.runtime.projects.create(
        "remote", "Remote", directory.path, ssh_directory=directory, sources=[]
    )
    state.runtime.projects.create("local", "Local", tmp_path)
    with bound_principal(HOST, agent_cli=True):
        assert (await rpc_result(state, "agent.update", id="coder", root_project_id="local"))[
            "root_project_id"
        ] == "local"
        error = await rpc_error(state, "agent.update", id="coder", root_project_id="remote")
        assert error["code"] == "access_denied"
        assert state.runtime.agents.get_raw("coder").root_project_id == "local"
        error = await rpc_error(state, "agent.create", id="cannot-select", root_project_id="remote")
        assert error["code"] == "invalid_request"
        assert "cannot-select" not in [agent.id for agent in state.runtime.agents.list()]
    with bound_principal(HOST):
        updated = await rpc_result(state, "agent.update", id="coder", root_project_id="remote")
        assert updated["root_project_id"] == "remote"


@pytest.mark.asyncio
async def test_agent_crud_round_trip(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.chat_sessions.create("coder", session_id="current-one")
    state.runtime.agents.update("coder", current_session_id="current-one", temperature=0.0)

    [listed] = (await rpc_result(state, "agent.list"))["agents"]
    compact_list = await rpc_result(state, "agent.list", compact=True)
    [compact_agent] = compact_list["agents"]
    created = await rpc_result(state, "agent.create", id="writer", description="Drafts texts")
    updated = await rpc_result(
        state,
        "agent.update",
        id="writer",
        name="Updated Writer",
        description=None,
        librarian_enabled=False,
    )
    deleted = await rpc_result(state, "agent.delete", id="writer")

    assert listed["current_session_id"] == "current-one"
    assert compact_agent["current_session_id"] == listed["current_session_id"]
    assert compact_agent["config"]["temperature"] == 0.0
    assert "top_p" not in compact_agent["config"]
    assert "custom_system_prompt_enabled" not in compact_agent
    assert "tool_access_default" not in listed
    assert "allowed_skills_default" not in listed
    assert compact_list["defaults"] == {
        key: listed[key]
        for key in (
            "tool_loading_default",
            "permission_rules_default",
        )
    }
    # Connections are chosen per Model binding, never stored on the Agent.
    assert "connection" not in listed
    assert "fallback_connection" not in listed
    assert created["id"] == "writer"
    assert created["name"] == "writer"
    assert created["custom_system_prompt_enabled"] is False
    assert created["librarian_enabled"] is True
    assert (created["description"], updated["description"]) == ("Drafts texts", "")
    assert created["memory_prompt_mode"] == "agent_user"
    assert created["tools"] == {}
    assert created["excluded_skills"] == []
    assert (updated["name"], updated["librarian_enabled"]) == ("Updated Writer", False)
    assert deleted["agent_id"] == "writer"
    # The remaining Agents ride on the response; each change is a bare reload signal.
    assert [agent["id"] for agent in deleted["remaining_agents"]] == ["coder"]
    assert resource_changes(state) == [{"kind": "agents"}] * 3


@pytest.mark.asyncio
async def test_a_suggested_description_comes_from_the_agent_files_and_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter([{"content": '"Reviews pull requests with private-token."\nMore text'}])
    close_adapter = AsyncMock()
    monkeypatch.setattr(adapter, "aclose", close_adapter, raising=False)
    state = make_state(tmp_path, adapter)
    workspace = tmp_path / "coder-workspace"
    state.runtime.agent_secrets = SimpleNamespace(
        masker=SecretMasker({"private-token": "[redacted]"}, filter_references=True)
    )
    workspace.mkdir()
    state.runtime.agents.update("coder", workspace=str(workspace))
    (workspace / "SOUL.md").write_text(
        "You review pull requests. Use private-token.", encoding="utf-8"
    )
    sessions = state.runtime.chat_sessions
    sessions.set_title(sessions.create("coder").address, "Review the RPC changes {{secret:OLD}}")
    sessions.set_title(sessions.create("another-agent").address, "Unrelated private task")

    result = await rpc_result(state, "agent.suggest_description", id="coder")

    assert result == {"description": "Reviews pull requests with [redacted]"}
    [system, user] = adapter.requests[0]["messages"]
    assert system["role"] == "system"
    # The Agent's files reach the Model as delimited data.
    assert user["content"].startswith("<agent>\n")
    assert "You review pull requests." in user["content"]
    assert "debugging: Debug failures." in user["content"]
    assert "Review the RPC changes [redacted]" in user["content"]
    assert "Use [redacted]." in user["content"]
    assert "Unrelated private task" not in user["content"]
    assert adapter.requests[0]["model_id"] == "gpt-5.2"
    close_adapter.assert_awaited_once()
    assert state.runtime.agents.get("coder").description == ""


@pytest.mark.asyncio
async def test_profile_opened_for_one_incarnation_cannot_read_or_change_its_replacement(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents = store = _real_agent_state(tmp_path / "real", {}).runtime.agents
    original = store.create("reviewer")
    binding = {"id": original.id, "expected_incarnation": original.created_at}
    soul = await rpc_result(state, "agent.soul.get", id=original.id)
    assert soul["incarnation"] == original.created_at
    edited = await rpc_result(state, "agent.update", **binding, name="My reviewer")
    assert edited["name"] == "My reviewer"
    assert (await rpc_result(state, "agent.get", **binding))["name"] == "My reviewer"

    with store.archive_files("reviewer", tmp_path / "archived"):
        pass
    replacement = store.create("reviewer", name="New reviewer")
    assert replacement.created_at != original.created_at
    new_soul = await rpc_result(state, "agent.soul.get", id=replacement.id)
    assert new_soul["revision"] == soul["revision"]
    assert new_soul["incarnation"] != soul["incarnation"]
    for method, arguments in (
        ("agent.get", {}),
        ("agent.delete", {}),
        ("agent.delete", {"permanent": True}),
        ("agent.update", {"name": "Stale edit", "custom_system_prompt_enabled": True}),
        ("agent.suggest_description", {}),
        ("agent.soul.get", {}),
        ("agent.soul.set", {"content": "Stale edit", "revision": soul["revision"]}),
    ):
        refused = await rpc_error(state, method, **binding, **arguments)
        assert refused["code"] == "agent_not_found", method

    assert store.get("reviewer").name == "New reviewer"
    assert not store.get("reviewer").custom_system_prompt_enabled
    assert store.read_soul("reviewer").content == soul["content"]


@pytest.mark.asyncio
async def test_soul_writes_name_the_revision_they_replace(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents = _real_agent_state(tmp_path / "real", {}).runtime.agents
    agent = state.runtime.agents.create("coder")
    binding = {"id": agent.id, "expected_incarnation": agent.created_at}
    read = await rpc_result(state, "agent.soul.get", **binding)
    soul_path = Path(read["path"])
    assert (soul_path.name, read["content"]) == ("SOUL.md", "# SOUL.md\n")

    saved = await rpc_result(
        state, "agent.soul.set", **binding, content="You review code.", revision=read["revision"]
    )
    assert saved["content"] == "You review code."
    assert saved["revision"] != read["revision"]
    assert resource_changes(state) == [{"kind": "agents"}]

    # The Agent rewrote it meanwhile: the stale write changes nothing and returns that file.
    soul_path.write_text("Rewritten by the Agent.", encoding="utf-8")
    conflict = await rpc_error(
        state, "agent.soul.set", id="coder", content="Stale edit", revision=saved["revision"]
    )
    assert conflict["code"] == "soul_conflict"
    assert conflict["data"]["content"] == "Rewritten by the Agent."
    assert soul_path.read_text(encoding="utf-8") == "Rewritten by the Agent."

    state.runtime.agents.ensure_builtin_agents()
    librarian = await rpc_result(state, "agent.soul.get", id="librarian")
    refused = await rpc_error(
        state, "agent.soul.set", id="librarian", content="x", revision=librarian["revision"]
    )
    assert refused["code"] == "domain_error"


@pytest.mark.asyncio
async def test_agent_create_returns_resolved_defaults_but_keeps_raw_values(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.storage.update_settings_sections(
        {"defaults": {"agent": {"model": "openai/gpt-5.2", "temperature": 0.6}}}
    )
    state.runtime.storage.update_settings_sections(
        {"defaults": {"agent": {"thinking_effort": "high"}}}
    )

    created = await rpc_result(
        state,
        "agent.create",
        id="writer",
        name="Writer",
        model="",
        temperature=None,
        thinking_effort=None,
    )
    # The generic channel signals a reload; it carries no Agent data.
    signals = resource_changes(state)
    stored = await rpc_result(state, "agent.get", id="writer")

    assert created["model"] == "openai/gpt-5.2"
    assert created["temperature"] == 0.6
    assert created["thinking_effort"] == "high"
    assert created["context_window"] == 256000
    assert signals == [{"kind": "agents"}]
    # Inherited values stay inherited: the Agent's own configuration is empty.
    assert stored["config"]["model"] == ""
    assert stored["config"]["temperature"] is None
    assert stored["config"]["thinking_effort"] is None


class _CatalogModel:
    connections: tuple[str, ...] = ()

    def allows_connection(self, connection_id: str) -> bool:
        return True


class _CheckerModels:
    def get(self, provider_id: str, model_id: str) -> _CatalogModel:
        if (provider_id, model_id) == ("openai", "gpt-5.2"):
            return _CatalogModel()
        raise KeyError(f"{provider_id}/{model_id}")


class _CheckerProviders:
    def get(self, provider_id: str) -> object:
        if provider_id == "openai":
            return SimpleNamespace(connections=[SimpleNamespace(id="api-key")])
        raise KeyError(provider_id)


class _CheckerCredentials:
    def has_credentials(self, provider_id: str, connection_id: str | None = None) -> bool:
        return connection_id == "openai:api-key"

    def is_connection_enabled(self, provider_id: str, connection_id: str | None = None) -> bool:
        return True

    def is_usable(self, provider_id: str, connection_id: str | None = None) -> bool:
        return self.has_credentials(provider_id, connection_id)


class _NoContextWindows:
    def get(self, provider_id: str, model_id: str) -> object:
        raise KeyError(f"{provider_id}/{model_id}")


def _real_agent_state(tmp_path: Path, defaults: JsonObject) -> SimpleNamespace:
    """A real Agent store and resolver sharing one ``defaults.agent`` map."""
    template_dir = tmp_path / "templates"
    template_dir.mkdir(parents=True)
    for filename in ("SOUL.md", "USER.md", "MEMORY.md"):
        (template_dir / filename).write_text(f"# {filename}\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    prepare_session_store(data_dir)
    sessions = ChatSessionManager(data_dir, maintain_search=False)
    agents = AgentStore(
        data_dir, template_dir=template_dir, defaults_provider=lambda: defaults, sessions=sessions
    )
    checker = ModelConfigurationChecker(
        _CheckerModels(), _CheckerProviders(), _CheckerCredentials()
    )
    resolver = AgentResolver(
        agents, ProjectStore(data_dir, sessions=sessions), checker, lambda: defaults
    )
    return SimpleNamespace(
        runtime=SimpleNamespace(
            agents=agents,
            agent_resolver=resolver,
            chat_sessions=sessions,
            models=_NoContextWindows(),
            storage=StorageManager(data_dir),
        )
    )


_SHARED_TOOL_LOADING = {"on_demand": True, "always_loaded": ["read"]}
_SHARED_PERMISSION_RULES = {"read": "work_area", "deny": ["Read(**/.env)"]}
_RESTRICTED_RULES = permission_rules_to_dict(BUILTIN_PERMISSION_PROFILES["restricted"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("defaults", "own_model", "source"),
    [
        pytest.param({}, "openai/gpt-5.2", "agent", id="own-value"),
        pytest.param(
            {
                "model": "openai/gpt-5.2",
                "tool_loading": _SHARED_TOOL_LOADING,
                "permission_rules": _SHARED_PERMISSION_RULES,
            },
            None,
            "global_default",
            id="global-default",
        ),
    ],
)
async def test_agent_get_reports_raw_config_and_the_effective_source(
    tmp_path: Path, defaults: JsonObject, own_model: str | None, source: str
) -> None:
    state = _real_agent_state(tmp_path, defaults)
    if own_model is None:
        state.runtime.agents.create("orchestrator", "Orchestrator")
    else:
        state.runtime.agents.create(
            "orchestrator",
            "Orchestrator",
            model=own_model,
            tool_loading={"on_demand": False},
            permission_rules={"write": "scratch"},
        )

    result = await rpc_result(state, "agent.get", id="orchestrator")

    assert set(result["config"]) == {
        "model",
        "fallback_models",
        "temperature",
        "top_p",
        "thinking_effort",
        "compaction_policy",
        "tool_loading",
        "permission_rules",
        "permission_profile",
        "tool_access",
        "allowed_skills",
    }
    # ``config`` is the Agent's own value; the top-level value is the resolved one.
    assert result["config"]["model"] == (own_model or "")
    assert result["config"]["fallback_models"] == []
    assert result["model"] == "openai/gpt-5.2"
    assert result["effective"]["model"] == {"value": "openai/gpt-5.2", "source": source}
    assert result["effective"]["temperature"] == {"value": None, "source": None}
    assert result["effective"]["top_p"] == {"value": None, "source": None}
    # ``tool_loading_default`` is what the Agent inherits, both parts complete.
    if own_model is None:
        assert result["config"]["tool_loading"] is None
        assert result["tool_loading"] == result["tool_loading_default"] == _SHARED_TOOL_LOADING
    else:
        assert result["config"]["tool_loading"] == result["tool_loading"] == {"on_demand": False}
        assert result["tool_loading_default"] == {
            "on_demand": False,
            "always_loaded": list(DEFAULT_ALWAYS_LOADED_TOOLS),
        }
    # ``permission_rules_default`` is the shared rule set an Agent without its own inherits.
    # Unset, it is the restricted Permission Profile's.
    assert result["permission_rules_default"] == (
        _SHARED_PERMISSION_RULES if defaults else _RESTRICTED_RULES
    )
    if own_model is None:
        assert result["config"]["permission_rules"] is None
        assert result["permission_rules"] == _SHARED_PERMISSION_RULES
    else:
        assert result["config"]["permission_rules"] == {"write": "scratch"}
        assert result["permission_rules"] == {**_RESTRICTED_RULES, "write": "scratch"}
    # Agents always store their own Tool access and Skills (seeded on create).
    assert result["config"]["tool_access"] == {
        "mode": "selected",
        "allowed": list(SHIPPED_AGENT_TOOLS),
    }
    assert result["config"]["allowed_skills"] == ["*"]
    assert result["tool_access"] == {"mode": "selected", "allowed": list(SHIPPED_AGENT_TOOLS)}
    assert result["allowed_skills"] == ["*"]


@pytest.mark.asyncio
async def test_apply_access_defaults_updates_selected_personal_agents_only(tmp_path: Path) -> None:
    state = _real_agent_state(tmp_path, {})
    state.agent_delete_lock = asyncio.Lock()
    events: list[dict[str, Any]] = []
    state.event_bus = SimpleNamespace(
        publish=lambda event, payload: events.append({"event": event, **payload})
    )
    state.runtime.agents.create("alpha", "Alpha", tool_access={"mode": "all"}, allowed_skills=["*"])
    state.runtime.agents.create(
        "beta",
        "Beta",
        tool_access={"mode": "selected", "allowed": ["read"]},
        allowed_skills=["debugging"],
    )
    state.runtime.agents.ensure_builtin_agents()

    # Unauthenticated / internal calls cannot bulk-apply defaults.
    denied = await rpc_error(
        state,
        "agent.apply_access_defaults",
        agent_ids=["alpha"],
        tool_access={"mode": "selected", "allowed": ["read"]},
        allowed_skills=["debugging"],
    )
    assert denied["code"] == "access_denied"

    with bound_principal(HOST):
        applied = await rpc_result(
            state,
            "agent.apply_access_defaults",
            agent_ids=["alpha", "beta"],
            tool_access={"mode": "selected", "allowed": ["read"]},
            allowed_skills=["debugging"],
        )
        assert applied == {"updated": ["alpha"], "unchanged": ["beta"]}
        assert state.runtime.agents.get("alpha").tool_access.to_dict() == {
            "mode": "selected",
            "allowed": ["read"],
        }
        assert state.runtime.agents.get("alpha").allowed_skills == ["debugging"]
        assert len(events) == 1

        # Built-in Agents are refused; null tool_access on update is refused.
        builtin_error = await rpc_error(
            state,
            "agent.apply_access_defaults",
            agent_ids=["librarian"],
            tool_access={"mode": "all"},
        )
        assert builtin_error["code"] == "domain_error"
        null_error = await rpc_error(state, "agent.update", id="alpha", tool_access=None)
        assert null_error["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_the_builtin_librarian_is_hidden_and_only_its_model_settings_change(
    tmp_path: Path,
) -> None:
    state = _real_agent_state(tmp_path, {})
    # Agent mutations take the reference lock and announce the change.
    state.agent_delete_lock = asyncio.Lock()
    state.event_bus = SimpleNamespace(publish=lambda _event, _payload: None)
    state.runtime.agents.create("coder", "Coder")
    state.runtime.agents.ensure_builtin_agents()

    listed = (await rpc_result(state, "agent.list"))["agents"]
    updated = await rpc_result(
        state, "agent.update", id="librarian", thinking_effort="high", temperature=0.3
    )
    refusals = [
        await rpc_error(state, "agent.update", id="librarian", name="Curator"),
        await rpc_error(state, "agent.create", id="librarian"),
    ]

    assert [agent["id"] for agent in listed] == ["coder"]
    assert listed[0]["builtin"] is None
    assert (updated["builtin"], updated["thinking_effort"], updated["temperature"]) == (
        "librarian",
        "high",
        0.3,
    )
    assert updated["tool_access"] == {"mode": "selected", "allowed": ["skill", "skill_manage"]}
    assert [error["code"] for error in refusals] == ["domain_error"] * 2
    assert "built into vBot" in refusals[0]["message"]
    assert "reserved" in refusals[1]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "window"),
    [
        pytest.param("openai/gpt-5.2", 256000, id="catalog-window"),
        pytest.param("openai/gpt-5.2::api-key", 256000, id="connection-suffix"),
        pytest.param("unknown/missing-model", None, id="unknown-model"),
        pytest.param("bare-model-id", None, id="no-provider-prefix"),
        # The window drives the WebUI token badge, so a catalog model without one
        # resolves through the default chain (here the global floor).
        pytest.param("openai/windowless", GLOBAL_CONTEXT_WINDOW_FLOOR, id="catalog-without-window"),
    ],
)
async def test_agent_list_reports_the_effective_context_window(
    tmp_path: Path, model: str, window: int | None
) -> None:
    state = make_state(tmp_path, StubAdapter())
    _add_model(state, "windowless", context_window=None, max_output_tokens=None)
    state.runtime.agents.update("coder", model=model)

    [agent] = (await rpc_result(state, "agent.list"))["agents"]

    assert agent["model"] == model
    assert agent["context_window"] == window


# ---------------------------------------------------------------------------
# Mutable fields and validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "field", "expected"),
    [
        pytest.param({"name": None}, "name", "coder", id="empty-name-restores-id"),
        pytest.param({"temperature": None}, "temperature", None, id="clear-temperature"),
        pytest.param({"memory_prompt_mode": "off"}, "memory_prompt_mode", "off", id="memory-mode"),
        pytest.param(
            {"project_memory_enabled": False},
            "project_memory_enabled",
            False,
            id="project-memory",
        ),
        pytest.param(
            {"tool_access": {"mode": "selected", "allowed": ["read"], "denied": ["memory"]}},
            "tool_access",
            {"mode": "selected", "allowed": ["read"], "denied": ["memory"]},
            id="tool-access",
        ),
        pytest.param(
            {"tools": {"bash": {"allowed_env": ["OPENAI_API_KEY", "OPENAI_API_KEY"]}}},
            "tools",
            {"bash": {"allowed_env": ["OPENAI_API_KEY"]}},
            id="bash-env-grants-normalized",
        ),
        pytest.param(
            {"subagent_allow": ["reviewer"]},
            "tools",
            {
                "bash": {"allowed_env": ["BUILD_TOKEN"]},
                "subagent": {"allowed_agents": ["reviewer"]},
            },
            id="delegation-preserves-bash-grants",
        ),
        pytest.param(
            {"excluded_skills": ["pdf"]}, "excluded_skills", ["pdf"], id="excluded-skills"
        ),
        # "All Skills except ..." is one partial patch of both Skill fields.
        pytest.param(
            {"allowed_skills": ["*"], "excluded_skills": ["pdf", "xlsx"]},
            "excluded_skills",
            ["pdf", "xlsx"],
            id="all-skills-except",
        ),
        pytest.param(
            {"context_commands": [" git status ", "git status"]},
            "context_commands",
            ["git status"],
            id="context-commands",
        ),
        pytest.param(
            {"tool_loading": {"on_demand": False, "always_loaded": ["read"]}},
            "tool_loading",
            {"on_demand": False, "always_loaded": ["read"]},
            id="tool-loading",
        ),
        pytest.param({"tool_loading": None}, "tool_loading", None, id="tool-loading-removed"),
        # An alias is saved under its canonical kind.
        pytest.param(
            {
                "permission_rules": {"read": "work_area", "allow": ["Write(src/**)"]},
                "require_no_permission_profile": True,
            },
            "permission_rules",
            {"read": "work_area", "allow": ["Edit(src/**)"]},
            id="permission-rules",
        ),
        pytest.param(
            {"permission_rules": None}, "permission_rules", None, id="permission-rules-removed"
        ),
    ],
)
async def test_agent_update_applies_a_mutable_field(
    tmp_path: Path, params: JsonObject, field: str, expected: Any
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.update(
        "coder",
        name="Coder",
        temperature=0.9,
        tool_loading={"on_demand": True},
        permission_rules=PermissionRules(write="scratch"),
        tools={"bash": {"allowed_env": ["BUILD_TOKEN"]}},
    )

    updated = await rpc_result(state, "agent.update", id="coder", **params)
    stored = await rpc_result(state, "agent.get", id="coder")

    # The Agent's own value: ``config`` holds it for a field it may inherit.
    def own(payload: JsonObject) -> Any:
        config = payload.get("config") or {}
        return config[field] if field in config else payload[field]

    assert own(updated) == expected
    assert own(stored) == expected


@pytest.mark.asyncio
async def test_only_a_changed_agent_start_value_pins_legacy_session_settings(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    session = state.runtime.chat_sessions.create("coder", session_id="legacy")
    metadata = state.runtime.chat_sessions.get_metadata(session.address)
    raw_agent = state.runtime.agents.get_raw("coder")

    await rpc_result(state, "agent.update", id="coder", model=raw_agent.model)
    assert state.runtime.chat_sessions.get_metadata(session.address) == metadata

    await rpc_result(state, "agent.update", id="coder", thinking_effort="high")
    assert state.runtime.chat_sessions.get_metadata(session.address)["agent_overrides"] == {
        "model": raw_agent.model,
        "thinking_effort": "medium",
    }


@pytest.mark.asyncio
async def test_workspace_is_set_by_update_only(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    workspace = tmp_path / "updated-workspace"

    refused = await rpc_error(state, "agent.create", id="writer", workspace="C:/escape")
    updated = await rpc_result(state, "agent.update", id="coder", workspace=str(workspace))

    assert refused["code"] == "invalid_request"
    assert updated["workspace"] == str(workspace.resolve())
    assert state.runtime.agents.get("coder").workspace == str(workspace.resolve())


@pytest.mark.asyncio
async def test_malformed_agent_payloads_are_rejected(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    state = make_state(tmp_path, StubAdapter())
    before = state.runtime.agents.list()
    cases: list[tuple[str, JsonObject, str]] = [
        ("agent.create", {"id": "writer", "allowed_tools": ["read_file"]}, "allowed_tools"),
        ("agent.create", {"id": "writer", "connection": "openai:api-key"}, "connection"),
        ("agent.update", {"id": "coder", "fallback_connection": ""}, "fallback_connection"),
        ("agent.create", {"id": "writer", "name": 5}, "name"),
        ("agent.update", {"id": "coder", "model": 5}, "model"),
        ("agent.update", {"id": "coder", "temperature": "0.7"}, "temperature"),
        ("agent.create", {"id": "writer", "temperature": 2.1}, "temperature"),
        ("agent.update", {"id": "coder", "thinking_effort": "extreme"}, "thinking_effort"),
        ("agent.update", {"id": "coder", "memory_prompt_mode": "sometimes"}, "memory_prompt_mode"),
        (
            "agent.update",
            {
                "id": "coder",
                "tool_access": {"mode": "selected", "allowed": ["read"], "denied": ["read"]},
            },
            "",
        ),
        ("agent.create", {"id": "writer", "allowed_skills": ["debugging", None]}, "allowed_skills"),
        ("agent.create", {"id": "writer", "excluded_skills": "pdf"}, "excluded_skills"),
        ("agent.update", {"id": "coder", "excluded_skills": ["pdf", ""]}, "excluded_skills"),
        ("agent.update", {"id": "coder", "excluded_skills": ["*"]}, "allowed_skills to []"),
        ("agent.update", {"id": "coder", "context_commands": ["git status", ""]}, "empty command"),
        ("agent.update", {"id": "coder", "tools": "worker"}, "tools"),
        ("agent.update", {"id": "coder", "subagent_allow": "worker"}, "subagent_allow"),
        (
            "agent.update",
            {"id": "coder", "subagent_allow": [], "tools": {}},
            "subagent_allow",
        ),
        (
            "agent.create",
            {"id": "writer", "tools": {"subagent": {"allowed_agents": ["worker", None]}}},
            "allowed_agents",
        ),
        ("agent.create", {"id": "writer", "tools": {"bash": {"allowed_env": ["bad-key"]}}}, ""),
        (
            "agent.update",
            {"id": "coder", "custom_system_prompt_enabled": "yes"},
            "custom_system_prompt_enabled",
        ),
        ("agent.update", {"id": "coder", "librarian_enabled": None}, "librarian_enabled"),
        ("agent.create", {"id": "writer", "description": ["Drafts"]}, "description"),
        ("agent.create", {"id": "writer", "tool_loading": {"on_demand": 1}}, "on_demand"),
        (
            "agent.update",
            {"id": "coder", "tool_loading": {"on_demand": True, "always_loaded": "read"}},
            "tool_loading.always_loaded",
        ),
        (
            "agent.update",
            {"id": "coder", "permission_rules": {"allow": ["Read(src)", "Foo(x)"]}},
            'permission_rules.allow[1] "Foo(x)": unknown kind Foo',
        ),
        ("agent.create", {"id": "writer", "permission_rules": ["Read(x)"]}, "permission_rules"),
        (
            "agent.update",
            {"id": "coder", "permission_rules": {"read": "work_area", "write": "anywhere"}},
            "an Agent can change only files it can read",
        ),
        ("agent.reorder", {"agent_ids": ["coder", "coder"], "expected_revision": 1}, ""),
    ]
    for method, params, named in cases:
        with subtests.test(method=method, params=params):
            error = await rpc_error(state, method, **params)
            assert error["code"] == "invalid_request"
            if named:
                assert named in error["message"]
            assert state.runtime.agents.list() == before
            assert resource_changes(state) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named"),
    [
        ("agent.create", {"id": "writer", "model": "openai/gpt-5.4::api-key"}, "api-key"),
        (
            "agent.update",
            {"id": "coder", "fallback_models": ["openai/gpt-5.4::api-key"]},
            "openai/gpt-5.4",
        ),
        (
            "settings.update",
            {"defaults": {"agent": {"model": "openai/gpt-5.4::api-key"}}},
            "defaults.agent.model",
        ),
        (
            "settings.update",
            {
                "compaction": {
                    "enabled": True,
                    "trigger": {"type": "context_ratio", "threshold": 0.8},
                    "strategy": {
                        "type": "summary_tail",
                        "tail_tokens": 15000,
                        "summary_model": "openai/gpt-5.4::api-key",
                    },
                }
            },
            "compaction.summary_model",
        ),
    ],
)
async def test_a_model_pinned_to_a_connection_it_forbids_is_rejected(
    tmp_path: Path, method: str, params: JsonObject, named: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    _add_model(state, "gpt-5.4", connections=("subscription",))

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert named in error["message"]
    assert state.runtime.storage.load_defaults() == {}
    assert state.runtime.agents.get("coder").fallback_models == []


@pytest.mark.asyncio
async def test_a_model_pinned_to_a_connection_it_permits_is_accepted(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    _add_model(state, "gpt-5.4", connections=("subscription",))

    created = await rpc_result(
        state, "agent.create", id="writer", model="openai/gpt-5.4::subscription"
    )

    assert created["model"] == "openai/gpt-5.4::subscription"


@pytest.mark.asyncio
async def test_agent_list_marks_an_incomplete_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _real_agent_state(tmp_path, {})
    state.runtime.agents.create("coder")
    assert "complete" not in await rpc_result(state, "agent.list", compact=True)

    def unreadable(_path: Path) -> bool:
        raise PermissionError

    monkeypatch.setattr("core.agents._roster.is_file_strict", unreadable)
    partial = await rpc_result(state, "agent.list", compact=True)
    assert partial["agents"] == []
    assert partial["complete"] is False


@pytest.mark.asyncio
async def test_agent_reorder_persists_the_order_and_rejects_a_stale_revision(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    await rpc_result(state, "agent.create", id="writer")
    revision = (await rpc_result(state, "agent.list"))["order_revision"]

    reordered = await rpc_result(
        state, "agent.reorder", agent_ids=["writer", "coder"], expected_revision=revision
    )
    stale = await rpc_error(
        state, "agent.reorder", agent_ids=["coder", "writer"], expected_revision=revision
    )

    assert [agent["id"] for agent in reordered["agents"]] == ["writer", "coder"]
    assert reordered["order_revision"] == revision + 1
    assert stale["code"] == "agent_order_conflict"
    assert [agent.id for agent in state.runtime.agents.list()] == ["writer", "coder"]


# ---------------------------------------------------------------------------
# Custom system prompt
# ---------------------------------------------------------------------------


def _write_prompt_copy(prompts_dir: Path, content: str) -> None:
    """Place a hand-edited ``runtime.md`` copy, as a user does in the data directory."""

    prompts_dir.mkdir(parents=True, exist_ok=True)
    (prompts_dir / "runtime.md").write_text(content, encoding="utf-8")


@pytest.mark.asyncio
async def test_agent_creation_can_retry_after_prompt_seeding_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _real_agent_state(tmp_path, {})
    state.agent_delete_lock = asyncio.Lock()
    state.event_bus = SimpleNamespace(publish=lambda _event, _payload: None)
    storage = state.runtime.storage
    scope = storage.agent_prompts_dir("writer")

    def fail_fragment(*_args: Any, **_kwargs: Any) -> None:
        assert (scope / "layout.json").is_file()
        assert not (scope.parent / "agent.json").exists()
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("core.storage.prompt_fragments.atomic_write_bytes", fail_fragment)
        error = await rpc_error(
            state, "agent.create", id="writer", custom_system_prompt_enabled=True
        )
    assert error["code"] == "domain_error"
    assert not scope.parent.exists()

    saved = [LayoutEntry(id="core:intro", enabled=False)]
    path = storage.write_block_layout(None, saved)
    read_text = Path.read_text

    def unavailable(file: Path, *args: Any, **kwargs: Any) -> str:
        if file == path:
            raise PermissionError("temporary read failure")
        return read_text(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", unavailable)
        error = await rpc_error(
            state, "agent.create", id="writer", custom_system_prompt_enabled=True
        )
    assert error["code"] == "domain_error"
    assert not scope.parent.exists()
    assert storage.read_block_layout(None) == saved

    _write_prompt_copy(storage.prompts_dir, "updated default")
    created = await rpc_result(
        state, "agent.create", id="writer", custom_system_prompt_enabled=True
    )
    assert created["custom_system_prompt_enabled"] is True
    assert storage.read_agent_prompt_fragment("writer", "runtime.md") == "updated default"
    assert storage.read_block_layout("writer") == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("default_layout_saved", [True, False], ids=["saved", "bundled"])
async def test_enabling_a_custom_prompt_seeds_the_agent_from_the_effective_defaults(
    tmp_path: Path, default_layout_saved: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    storage = state.runtime.storage
    _write_prompt_copy(storage.prompts_dir, "stale default")
    # Both a late fragment read and a layout read can fail after reading runtime.md.
    broken = storage.prompts_dir / ("layout.json" if default_layout_saved else "skills.md")
    broken.write_bytes(b"\xff")
    error = await rpc_error(state, "agent.update", id="coder", custom_system_prompt_enabled=True)
    assert error["code"] == "domain_error"
    assert not state.runtime.agents.get("coder").custom_system_prompt_enabled
    assert not list(storage.agent_prompts_dir("coder").glob("*"))
    broken.unlink()

    _write_prompt_copy(storage.prompts_dir, "custom default runtime")
    default_layout = [
        LayoutEntry(id="core:intro", enabled=True, source="core"),
        LayoutEntry(id="tool:bash", enabled=False, source="tool"),
    ]
    if default_layout_saved:
        storage.write_block_layout(None, default_layout)

    updated = await rpc_result(state, "agent.update", id="coder", custom_system_prompt_enabled=True)

    assert updated["custom_system_prompt_enabled"] is True
    assert storage.read_agent_prompt_fragment("coder", "runtime.md") == "custom default runtime"
    assert (storage.agent_prompts_dir("coder") / "layout.json").exists()
    assert storage.read_block_layout("coder") == (
        default_layout if default_layout_saved else load_bundled_default_layout()
    )


@pytest.mark.asyncio
async def test_reenabling_a_custom_prompt_preserves_the_agent_customizations(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    storage = state.runtime.storage
    customized = [LayoutEntry(id="user:house-rules", enabled=True, source="user")]
    state.runtime.agents.update("coder", custom_system_prompt_enabled=True)
    _write_prompt_copy(storage.agent_prompts_dir("coder"), "agent custom")
    storage.write_block_layout("coder", customized)
    state.runtime.agents.update("coder", custom_system_prompt_enabled=False)
    # Sources for already customized files need not be readable.
    (storage.prompts_dir / "runtime.md").write_bytes(b"\xff")
    (storage.prompts_dir / "layout.json").write_bytes(b"invalid layout")

    await rpc_result(state, "agent.update", id="coder", custom_system_prompt_enabled=True)

    assert storage.read_agent_prompt_fragment("coder", "runtime.md") == "agent custom"
    assert storage.read_block_layout("coder") == customized


@pytest.mark.asyncio
async def test_placement_rpc_contract_and_transition_reasons(tmp_path: Path):
    state = _real_agent_state(tmp_path, {})
    state.agent_delete_lock = asyncio.Lock()
    state.event_bus = SimpleNamespace(publish=lambda _event, _payload: None)
    await rpc_result(state, "agent.create", id="owner")
    helper = await rpc_result(state, "agent.create", id="helper", placement={"kind": "helper"})
    assert helper["placement"] == {"kind": "helper"}
    state.runtime.agents.create("factory-leader", name="Leader", extension_owner="factory")
    error = await rpc_error(state, "agent.update", id="owner", placement={"kind": "helper"})
    assert error["code"] == "agent_placement" and error["data"]["reason"] == "last_chat_agent"
    await rpc_result(state, "agent.create", id="other")
    private = await rpc_result(
        state, "agent.update", id="helper", placement={"kind": "private", "owner_id": "owner"}
    )
    assert private["placement"] == {"kind": "private", "owner_id": "owner", "orphaned": False}
    assert "owner_binding" not in str(private)
    await rpc_result(
        state,
        "agent.create",
        id="personal-child",
        placement={"kind": "private", "owner_id": "factory-leader"},
    )
    listing = await rpc_result(state, "agent.list")
    assert [agent["id"] for agent in listing["agents"]] == [
        "owner",
        "helper",
        "other",
        "personal-child",
    ]
    assert listing["agents"][-1]["placement"] == {
        "kind": "private",
        "owner_id": "factory-leader",
        "orphaned": False,
    }
    profile = await rpc_result(state, "agent.get", id="factory-leader")
    assert (profile["name"], profile["extension_owner"]) == ("Leader", "factory")
    assert all(row["extension_owner"] is None for row in listing["agents"])
    assert "owner_binding" not in str(listing)
    error = await rpc_error(state, "agent.update", id="owner", placement={"kind": "helper"})
    assert error["code"] == "agent_placement" and error["data"]["reason"] == "has_private_agents"
    error = await rpc_error(
        state, "agent.create", id="bad", placement={"kind": "private", "owner_id": "helper"}
    )
    assert error["code"] == "agent_placement" and error["data"]["reason"] == "owner_invalid"
    for invalid in (
        {"kind": "private"},
        {"kind": "helper", "owner_id": "owner"},
        {"kind": "chat", "owner_binding": "secret"},
        None,
    ):
        error = await rpc_error(state, "agent.update", id="other", placement=invalid)
        assert error["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_new_tools_are_offered_to_the_users_agents_and_applied_as_chosen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _real_agent_state(tmp_path, {})
    state.agent_delete_lock = asyncio.Lock()
    events: list[dict[str, Any]] = []
    state.event_bus = SimpleNamespace(
        events=events,
        publish=lambda event, payload: events.append({"type": event, "payload": payload}),
    )
    runtime = state.runtime
    runtime.tools = ToolRegistry()
    agents: AgentStore = runtime.agents
    agents.ensure_builtin_agents()
    agents.create("alpha", "Alpha", tool_access={"mode": "all"})
    agents.create("beta", "Beta", tool_access={"mode": "selected", "allowed": ["read"]})
    runtime._storage = runtime.storage
    runtime._agents = agents
    runtime._projects = None
    runtime._tools = runtime.tools
    runtime._new_tools_publisher = lambda: publish_resource_changed(state, RESOURCE_KIND_NEW_TOOLS)
    # An earlier run knew the Tools before; read_file arrives later.
    first = KnownTools(runtime.storage.data_dir, migrate=lambda names: None)
    first.observe([SimpleNamespace(name="read")])
    await first.aflush()
    known = attach_known_tools(runtime, fresh_instance=False)
    runtime._known_tools = known
    original = register_read_file(runtime.tools)
    assert resource_changes(state) == [{"kind": "new_tools"}]
    events.clear()

    offer = await rpc_result(state, "agent.new_tools")
    assert [tool["name"] for tool in offer["tools"]] == ["read_file"]
    assert offer["agents"] == [
        {"id": "alpha", "name": "Alpha", "mode": "all", "enabled": True},
        {"id": "beta", "name": "Beta", "mode": "selected", "enabled": False},
    ]

    # A live replacement can withdraw a pending choice without removing its name.
    internal = replace(original, extension="sample", internal=True)
    list_agents = agents.list

    def withdraw_during_read() -> list[Any]:
        roster = list_agents()
        if runtime.tools.get("read_file") is original:
            runtime.tools.replace_owned_tools([original], [internal])
        return roster

    with monkeypatch.context() as during_read:
        during_read.setattr(agents, "list", withdraw_during_read)
        assert await rpc_result(state, "agent.new_tools") == {"tools": [], "agents": []}
    assert resource_changes(state) == [{"kind": "new_tools"}]
    events.clear()
    assert await rpc_result(state, "agent.new_tools") == {"tools": [], "agents": []}
    hidden = replace(original, extension="sample", catalog_visible=False)
    runtime.tools.replace_owned_tools([internal], [hidden])
    assert await rpc_result(state, "agent.new_tools") == {"tools": [], "agents": []}
    with bound_principal(HOST):
        for choice in ({"agent_ids": ["beta"]}, {"acknowledge_only": True}):
            assert await rpc_result(
                state, "agent.apply_new_tools", tools=["read_file"], **choice
            ) == {"updated": []}
    assert resource_changes(state) == []
    runtime.tools.replace_owned_tools([hidden], [original])
    assert resource_changes(state) == [{"kind": "new_tools"}]
    events.clear()
    assert await rpc_result(state, "agent.new_tools") == offer

    # Losing visibility during roster I/O invalidates this decision even when
    # the very same registration returns before the next Agent is loaded.
    def withdraw_and_restore() -> list[Any]:
        roster = withdraw_during_read()
        runtime.tools.replace_owned_tools([internal], [original])
        return roster

    with bound_principal(HOST), monkeypatch.context() as during_apply:
        for change in (withdraw_during_read, withdraw_and_restore):
            during_apply.setattr(agents, "list", change)
            assert await rpc_result(
                state, "agent.apply_new_tools", tools=["read_file"], agent_ids=["beta"]
            ) == {"updated": []}
            if runtime.tools.get("read_file") is internal:
                runtime.tools.replace_owned_tools([internal], [original])
            during_apply.setattr(agents, "list", list_agents)
            assert await rpc_result(state, "agent.new_tools") == offer
    assert agents.get("alpha").tool_access.to_dict() == {"mode": "all"}
    assert agents.get("beta").tool_access.allowed == ("read",)
    events.clear()

    denied = await rpc_error(state, "agent.apply_new_tools", tools=["read_file"])
    assert denied["code"] == "access_denied"
    with bound_principal(HOST):
        applied = await rpc_result(
            state, "agent.apply_new_tools", tools=["read_file"], agent_ids=["beta"]
        )

    assert applied == {"updated": ["alpha", "beta"]}
    assert agents.get("alpha").tool_access.to_dict() == {"mode": "all", "denied": ["read_file"]}
    assert agents.get("beta").tool_access.to_dict() == {
        "mode": "selected",
        "allowed": ["read", "read_file"],
    }
    assert await rpc_result(state, "agent.new_tools") == {"tools": [], "agents": []}
    assert resource_changes(state) == [{"kind": "agents"}, {"kind": "new_tools"}]

    # Closing an offer preserves a partial selection as well as All-mode denials.
    for name in ("one", "two"):
        runtime.tools.register(
            name,
            name,
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda *_: {},
        )
    agents.update("beta", tool_access={"mode": "selected", "allowed": ["one"]})
    events.clear()
    with bound_principal(HOST):
        result = await rpc_result(
            state, "agent.apply_new_tools", tools=["one", "two"], acknowledge_only=True
        )
    assert result == {"updated": []}
    assert resource_changes(state) == [{"kind": "new_tools"}]
    assert agents.get("beta").tool_access.to_dict() == {"mode": "selected", "allowed": ["one"]}
    assert await rpc_result(state, "agent.new_tools") == {"tools": [], "agents": []}

    runtime.tools.register(
        "later",
        "later",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda *_: {},
    )
    await known.aflush()

    def fail_write(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("test acknowledgement failed")

    events.clear()
    with bound_principal(HOST):
        with monkeypatch.context() as failed:
            failed.setattr("core.tools.known_tools.write_json_document", fail_write)
            await rpc_error(state, "agent.apply_new_tools", tools=["later"], agent_ids=[])
        assert resource_changes(state) == [{"kind": "agents"}]
        assert "later" in agents.get("alpha").tool_access.denied
        assert known.pending(["later"]) == ("later",)
        retried = await rpc_result(state, "agent.apply_new_tools", tools=["later"], agent_ids=[])
    assert retried == {"updated": []}
    assert known.pending(["later"]) == ()
