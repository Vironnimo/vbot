"""Shared lightweight doubles for server RPC tests."""

from __future__ import annotations

import asyncio
import builtins
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

import pytest

from core.agents import (
    AgentAlreadyExistsError,
    AgentNotFoundError,
    AgentOrderConflictError,
    AgentReferencedError,
    AgentRename,
    AgentRenameResult,
    ArchivedAgent,
    InvalidAgentOrderError,
    default_workspace_dir,
)
from core.computers.ssh import SshDirectory
from core.memory import DEFAULT_MEMORY_PROMPT_MODE
from core.models import Capabilities, Model, ModelQuery, ReasoningCapabilities
from core.models.models import ModelRegistry
from core.projects import ProjectNotFoundError
from core.projects._resolution_values import inherited_permission_rules, permission_rules_source
from core.projects.paths import cwd_identity_key
from core.projects.resolver import (
    AgentOverrides,
    AgentResolutionError,
    AgentResolver,
    ConfigAgent,
    ModelConfigurationError,
    ResolutionAgentNotFoundError,
)
from core.sessions import SessionAddress
from core.settings import AgentDefaults, bake_agent_defaults
from core.tools.availability import ToolAccess
from core.tools.tool_loading import complete_tool_loading
from server.rpc.methods import dispatch_rpc

JsonObject = dict[str, Any]


async def call(state: Any, method: str, **params: Any) -> JsonObject:
    """Dispatch one RPC exactly as the transport does and return its envelope."""
    return await dispatch_rpc(state, {"method": method, "params": params})


async def rpc_result(state: Any, method: str, **params: Any) -> JsonObject:
    """Dispatch one RPC that must succeed and return its result."""
    response = await call(state, method, **params)
    assert response["ok"] is True, response
    result: JsonObject = response["result"]
    return result


async def rpc_error(state: Any, method: str, **params: Any) -> JsonObject:
    """Dispatch one RPC that must fail and return its ``{code, message}`` error."""
    response = await call(state, method, **params)
    assert response["ok"] is False, response
    error: JsonObject = response["error"]
    return error


def resource_changes(state: Any, kind: str | None = None) -> list[JsonObject]:
    """Payloads of the ``resource_changed`` events on the state's bus, optionally of one kind."""
    return [
        event["payload"]
        for event in state.event_bus.events
        if event["type"] == "resource_changed"
        and (kind is None or event["payload"]["kind"] == kind)
    ]


@pytest.fixture(autouse=True)
def _no_models_dev_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop ``model.refresh_db`` from hitting the live models.dev endpoint.

    The refresh path fetches the public catalog once for canonical enrichment.
    These RPC tests exercise routing, not projection, so the fetch is stubbed to
    ``None`` (no network, no enrichment); the canonical-layer write is then
    skipped and the refresh result carries ``canonical: None``.
    """

    async def _none_catalog() -> None:
        return None

    monkeypatch.setattr("core.providers._catalog_refresh.fetch_catalog", _none_catalog)


@dataclass(frozen=True)
class StubAgent:
    id: str
    name: str = "Coder Agent"
    description: str = ""
    model: str = "openai/gpt-5.2"
    fallback_models: list[str] = field(default_factory=list)
    workspace: str = "C:/workspace"
    root_project_id: str | None = None
    temperature: float | None = 0.1
    top_p: float | None = None
    thinking_effort: str | None = None
    memory_prompt_mode: str = DEFAULT_MEMORY_PROMPT_MODE
    project_memory_enabled: bool = True
    allowed_tools: list[str] | None = None
    tool_access: ToolAccess | None = None
    allowed_skills: list[str] | None = None
    excluded_skills: list[str] = field(default_factory=list)
    context_commands: list[str] = field(default_factory=list)
    tools: JsonObject | None = None
    custom_system_prompt_enabled: bool = False
    compaction_policy: JsonObject | None = None
    tool_loading: JsonObject | None = None
    librarian_enabled: bool = True
    permission_rules: Any = None
    permission_profile: str | None = None
    permission_ceiling: Any = None
    rule_files: tuple[Any, ...] = ()
    builtin: str | None = None
    extension_owner: str | None = None
    placement: Any = None
    current_session_id: str = ""
    created_at: str = "2026-05-04T00:00:00Z"
    updated_at: str = "2026-05-04T00:00:00Z"

    def __post_init__(self) -> None:
        if self.allowed_tools is None:
            object.__setattr__(self, "allowed_tools", ["*"])
        if self.tool_access is None:
            allowed_tools = self.allowed_tools or []
            object.__setattr__(
                self,
                "tool_access",
                ToolAccess(mode="all")
                if "*" in allowed_tools
                else ToolAccess(mode="selected", allowed=tuple(allowed_tools)),
            )
        if self.allowed_skills is None:
            object.__setattr__(self, "allowed_skills", ["*"])
        if self.tools is None:
            object.__setattr__(self, "tools", {})


class StubAgents:
    @contextmanager
    def lifecycle_guard(self) -> Iterator[None]:
        yield

    def __init__(
        self,
        agent: StubAgent,
        *,
        defaults_provider: Callable[[], JsonObject] | None = None,
    ) -> None:
        self._agents: dict[str, StubAgent] = {agent.id: agent}
        self._order = [agent.id]
        self._order_revision = 1
        self._defaults_provider = defaults_provider

    def _get_raw(self, agent_id: str) -> StubAgent:
        if agent_id not in self._agents:
            raise KeyError(agent_id)
        return self._agents[agent_id]

    def _apply_defaults(self, agent: StubAgent) -> StubAgent:
        defaults = AgentDefaults.from_dict(
            self._defaults_provider() if self._defaults_provider is not None else {}
        )
        changes = bake_agent_defaults(
            model=agent.model,
            fallback_models=agent.fallback_models,
            temperature=agent.temperature,
            top_p=agent.top_p,
            thinking_effort=agent.thinking_effort,
            tool_loading=getattr(agent, "tool_loading", None),
            defaults=defaults,
            permission_rules=getattr(agent, "permission_rules", None),
        )
        if not changes:
            return agent
        return StubAgent(**{**agent.__dict__, **changes})

    def find(self, agent_id: str) -> StubAgent | None:
        return self._agents.get(agent_id)

    def get(self, agent_id: str) -> StubAgent:
        return self._apply_defaults(self._get_raw(agent_id))

    async def get_async(self, agent_id: str) -> StubAgent:
        # Like the real store: the read runs off the Event Loop.
        return await asyncio.to_thread(self.get, agent_id)

    def get_raw(self, agent_id: str) -> StubAgent:
        try:
            return self._get_raw(agent_id)
        except KeyError as exc:
            raise AgentNotFoundError(f"Agent not found: {agent_id}") from exc

    def resolved_placement(self, agent, roster=None):
        from core.agents import _placement

        return _placement.resolved(agent, self._agents.get)

    def private_agents(self, owner_id, roster=None):
        return [
            agent
            for agent in (self.list() if roster is None else roster)
            if agent.placement is not None
            and agent.placement.kind == "private"
            and agent.placement.owner_id == owner_id
            and not self.resolved_placement(agent)["orphaned"]
        ]

    def default_workspace(self, agent_id: str) -> str:
        return str(default_workspace_dir(Path("C:/data"), agent_id))

    def list(self) -> list[StubAgent]:
        return [self._apply_defaults(self._agents[agent_id]) for agent_id in self._order]

    def list_with_order(self) -> Any:
        return SimpleNamespace(
            agents=tuple(self.list()),
            order_revision=self._order_revision,
            order_changed=False,
            persisted=dict(self._agents),
            placements={
                agent.id: self.resolved_placement(agent) for agent in self._agents.values()
            },
        )

    def personal_roster(self) -> Any:
        roster = self.list_with_order()
        roster.complete = True
        roster.agents = tuple(agent for agent in roster.agents if agent.extension_owner is None)
        return roster

    def reorder(self, agent_ids: builtins.list[str], *, expected_revision: int) -> Any:
        if len(agent_ids) != len(set(agent_ids)):
            raise InvalidAgentOrderError("agent_ids must not contain duplicates")
        if set(agent_ids) != set(self._order):
            raise AgentOrderConflictError(
                "Identity Agent roster changed; reload it before reordering",
                current_revision=self._order_revision,
            )
        if agent_ids == self._order:
            return self.list_with_order()
        if expected_revision != self._order_revision:
            raise AgentOrderConflictError(
                "Identity Agent order changed; reload it before reordering",
                current_revision=self._order_revision,
            )
        self._order = list(agent_ids)
        self._order_revision += 1
        return SimpleNamespace(
            agents=tuple(self.list()),
            order_revision=self._order_revision,
            order_changed=True,
            persisted=dict(self._agents),
            placements={
                agent.id: self.resolved_placement(agent) for agent in self._agents.values()
            },
        )

    def create(
        self,
        agent_id: str,
        name: str | None = None,
        *,
        seed_custom_prompt: Callable[[str], None] | None = None,
        **changes: Any,
    ) -> StubAgent:
        agent = StubAgent(id=agent_id, name=name or agent_id, **changes)
        if agent.custom_system_prompt_enabled and seed_custom_prompt is not None:
            seed_custom_prompt(agent_id)
        self._agents[agent_id] = agent
        self._order.append(agent_id)
        self._order_revision += 1
        return self._get_raw(agent_id)

    def update(self, agent_id: str, **changes: Any) -> StubAgent:
        agent = self._get_raw(agent_id)
        if "subagent_allow" in changes:
            tools = agent.tools or {}
            subagent = dict(tools.get("subagent", {}))
            subagent["allowed_agents"] = changes.pop("subagent_allow")
            changes["tools"] = {**tools, "subagent": subagent}
        if "name" in changes and not changes["name"]:
            changes["name"] = agent_id
        if "description" in changes:
            changes["description"] = changes["description"] or ""
        updated = StubAgent(**{**agent.__dict__, **changes})
        self._agents[agent_id] = updated
        return self.get(agent_id)

    def update_with_metadata(
        self,
        agent_id: str,
        *,
        copy_workspace_identity_files: bool = False,
        **changes: Any,
    ) -> Any:
        del copy_workspace_identity_files
        if changes.pop("require_no_permission_profile", False):
            assert getattr(self.get_raw(agent_id), "permission_profile", None) is None
        return SimpleNamespace(
            agent=self.update(agent_id, **changes),
            copied_files=(),
            backed_up_files=(),
            backup_dir=None,
        )

    def rename(
        self,
        agent_id: str,
        new_agent_id: str,
        *,
        external_references: Iterable[str] = (),
        channel_reply_keys: tuple[tuple[str, str], ...] = (),
    ) -> AgentRenameResult:
        if new_agent_id in self._agents:
            raise AgentAlreadyExistsError(f"Agent already exists: {new_agent_id}")
        self._get_raw(agent_id)
        if references := tuple(external_references):
            raise AgentReferencedError(new_agent_id, references)
        rename = AgentRename(
            source_id=agent_id, target_id=new_agent_id, channel_reply_keys=channel_reply_keys
        )
        self._move(rename)
        return AgentRenameResult(rename=rename, agent=cast(Any, self.get(new_agent_id)))

    def revert_rename(self, rename: AgentRename) -> AgentRename:
        reverse = rename.reversed()
        self._move(reverse)
        return reverse

    def finish_rename(self, _rename: AgentRename) -> None:
        return None

    def _move(self, rename: AgentRename) -> None:
        agent = self._agents.pop(rename.source_id)
        self._agents[rename.target_id] = StubAgent(**{**agent.__dict__, "id": rename.target_id})
        self._order = [
            rename.target_id if item == rename.source_id else item for item in self._order
        ]
        self._order_revision += 1

    @contextmanager
    def archive_files(self, agent_id: str, _tree: Path) -> Iterator[ArchivedAgent]:
        agent = self._get_raw(agent_id)
        index = self._order.index(agent_id)
        del self._agents[agent_id]
        self._order.remove(agent_id)
        try:
            yield ArchivedAgent(
                agent=cast(Any, agent),
                roster_index=index,
                workspace=self.default_workspace(agent_id),
                workspace_external=False,
            )
        except BaseException:
            self._agents[agent_id] = agent
            self._order.insert(index, agent_id)
            raise
        self._order_revision += 1

    def remove_delegation_grants(
        self, _agent_id: str, _record: Callable[[builtins.list[Mapping[str, Any]]], None]
    ) -> tuple[str, ...]:
        # The doubles keep no delegation lists; AgentStore tests own that behavior.
        return ()


@dataclass(frozen=True)
class StubProject:
    """Minimal project entity for the prompt-preview project path."""

    project_id: str
    display_name: str
    cwd: str
    auto_load: tuple[str, ...] = ()
    memory_enabled: bool = True

    ssh_directory: SshDirectory | None = None

    @property
    def local_cwd(self) -> Path:
        return Path(self.cwd)

    def repository_root(self, *, refresh: bool = False) -> Path:
        return Path(self.cwd)

    @property
    def instruction_files(self) -> list[str]:
        return list(self.auto_load)

    def folder_instructions_finder(self) -> None:
        return None


class StubProjects:
    """``runtime.projects`` slice the prompt-preview path reads (cwd + auto-load)."""

    def __init__(self, *projects: StubProject) -> None:
        self._projects = {project.project_id: project for project in projects}

    def add(self, project: StubProject) -> None:
        self._projects[project.project_id] = project

    def get(self, project_id: str) -> StubProject:
        try:
            return self._projects[project_id]
        except KeyError as error:
            raise ProjectNotFoundError(f"project not found: {project_id}") from error

    def exists(self, project_id: str) -> bool:
        return project_id in self._projects

    def memory_workspace(self, project_id: str) -> Path:
        return Path(self.get(project_id).cwd).parent / "projects" / project_id

    def find_by_cwd(self, cwd: object) -> StubProject | None:
        # Mirror the real store: match on the cwd-identity key so the rooted-agent
        # detection in the preview path behaves like production.
        try:
            target = cwd_identity_key(cast(str, cwd))
        except ValueError:
            return None
        for project_id in sorted(self._projects):
            project = self._projects[project_id]
            if cwd_identity_key(project.cwd) == target:
                return project
        return None


class StubModelChecker:
    """Every Model can run except those in ``unusable``."""

    def __init__(self) -> None:
        self.unusable: set[str] = set()

    def require_configured(self, model: str) -> None:
        if model in self.unusable:
            raise ModelConfigurationError(f"model is not usable in this instance: {model}")

    def require_chat_configured(self, model: str) -> None:
        self.require_configured(model)


class StubAgentResolver:
    """Resolver seam the chat loop calls; identity path delegates to ``StubAgents``.

    ``project_id=None`` returns the same agent ``StubAgents.get`` would (byte-for-byte
    today's identity path); an unknown agent surfaces as
    :class:`ResolutionAgentNotFoundError`, matching the real resolver's failure
    surface. A set ``project_id`` returns a :class:`ConfigAgent` registered via
    :meth:`register_project_agent`, mirroring the real resolver's config path; an
    unregistered Team member raises :class:`ResolutionAgentNotFoundError`.

    Session Agent overrides and the working Project of a Run are the real
    resolver's, over ``sessions`` and ``projects``; a resolution or provenance
    read that names its Session applies them.
    """

    def __init__(
        self, agents: StubAgents, sessions: Any | None = None, projects: Any | None = None
    ) -> None:
        self._agents = agents
        self._project_agents: dict[tuple[str, str], ConfigAgent] = {}
        self.models = StubModelChecker()
        self._overrides = AgentResolver(
            cast(Any, agents),
            cast(Any, projects if projects is not None else StubProjects()),
            cast(Any, self.models),
            dict,
            sessions=sessions,
        )

    def register_project_agent(self, project_id: str, agent: ConfigAgent) -> None:
        self._project_agents[(project_id, agent.id)] = agent

    def resolve_agent(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
        session_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        allow_ssh: bool | SshDirectory = True,
        require_model: bool = True,
        include_temporary: bool = False,
        project_snapshot: Any | None = None,
    ) -> StubAgent | ConfigAgent:
        agent: StubAgent | ConfigAgent
        if project_id is None:
            try:
                agent = self._agents.get(agent_id)
            except KeyError as error:
                raise ResolutionAgentNotFoundError(str(error)) from error
        else:
            try:
                agent = self._project_agents[(project_id, agent_id)]
            except KeyError as error:
                raise ResolutionAgentNotFoundError(
                    f"agent '{agent_id}' is not on project '{project_id}' team"
                ) from error
        if session_id is None:
            if session_overrides is not None:
                raise ValueError("session_overrides requires a Session id")
            overrides = new_session_overrides or AgentOverrides()
            if overrides.model is not None:
                self.models.require_configured(overrides.model)
        elif session_overrides is not None:
            overrides = session_overrides
        else:
            overrides = self.session_overrides(SessionAddress(project_id, agent_id, session_id))
        changes = overrides.agent_changes()
        if overrides.changes_permission_rules and getattr(agent, "builtin", None) is None:
            changes["permission_rules"] = self._overrides.session_profile_rules(
                overrides
            ).rules_over(agent.permission_rules)
        agent = replace(agent, **changes)
        if run_overrides is not None and not run_overrides.is_empty:
            agent = replace(agent, **run_overrides.agent_changes())
        return agent

    async def resolve_agent_async(
        self, project_id: str | None, agent_id: str, **options: Any
    ) -> Any:
        return self.resolve_agent(project_id, agent_id, **options)

    def require_model_configured(self, model: str) -> None:
        self.models.require_configured(model)

    def require_chat_model_configured(self, model: str) -> None:
        self.models.require_chat_configured(model)

    async def require_model_configured_async(self, model: str) -> None:
        self.models.require_configured(model)

    def session_overrides(self, address: SessionAddress) -> AgentOverrides:
        return self._overrides.session_overrides(address)

    async def session_overrides_async(
        self, address: SessionAddress, *, metadata: dict[str, Any] | None = None
    ) -> AgentOverrides:
        return await self._overrides.session_overrides_async(address, metadata=metadata)

    def preserve_shared_access(self) -> None:
        self._overrides.preserve_shared_access()

    def preserve_agent_access(
        self, project_id: str | None, agent_id: str, previous_profile: str | None
    ) -> None:
        self._overrides.preserve_agent_access(project_id, agent_id, previous_profile)

    def preserve_agent_sessions(self, project_id: str | None, agent_id: str) -> None:
        self._overrides.preserve_agent_sessions(project_id, agent_id)

    def capture_session_settings(self, address: SessionAddress, agent: Any) -> AgentOverrides:
        return self._overrides.capture_session_settings(address, agent)

    async def capture_session_settings_async(
        self, address: SessionAddress, agent: Any
    ) -> AgentOverrides:
        return await self._overrides.capture_session_settings_async(address, agent)

    def remember_session_settings(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        reset_model: bool = False,
        expected_generation_id: str | None = None,
    ) -> AgentOverrides:
        return self._overrides.remember_session_settings(
            address, changes, reset_model=reset_model, expected_generation_id=expected_generation_id
        )

    def update_session_overrides(
        self, address: SessionAddress, changes: Mapping[str, Any]
    ) -> AgentOverrides:
        return self._overrides.update_session_overrides(address, changes)

    async def update_session_overrides_async(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        expected: Mapping[str, str | None] | None = None,
        expected_generation_id: str | None = None,
    ) -> AgentOverrides:
        return await self._overrides.update_session_overrides_async(
            address,
            changes,
            expected=expected,
            expected_generation_id=expected_generation_id,
        )

    def resolve_working_project(
        self, project_id: str | None, agent: Any, **options: Any
    ) -> str | None:
        return self._overrides.resolve_working_project(project_id, agent, **options)

    async def resolve_working_project_async(
        self, project_id: str | None, agent: Any, **options: Any
    ) -> str | None:
        return await self._overrides.resolve_working_project_async(project_id, agent, **options)

    def run_target_ssh_directory(self, *args: Any, **options: Any) -> SshDirectory | None:
        return self._overrides.run_target_ssh_directory(*args, **options)

    def session_ssh_directory(self, address: SessionAddress) -> SshDirectory | None:
        return self._overrides.session_ssh_directory(address)

    def new_session_working_project(
        self, project_id: str | None, agent: Any, *options: Any
    ) -> str | None:
        return self._overrides.new_session_working_project(project_id, agent, *options)

    async def session_working_project_async(self, address: SessionAddress) -> str | None:
        return await self._overrides.session_working_project_async(address)

    def agent_defaults(self) -> AgentDefaults:
        return AgentDefaults.from_dict(
            self._agents._defaults_provider() if self._agents._defaults_provider else {}
        )

    def inherited_tool_loading(self, *, defaults: AgentDefaults | None = None) -> dict[str, Any]:
        return complete_tool_loading((defaults or self.agent_defaults()).tool_loading)

    def inherited_permission_rules(
        self, member: Any = None, *, defaults: AgentDefaults | None = None
    ) -> dict[str, Any] | None:
        del member
        return inherited_permission_rules(defaults or self.agent_defaults())

    def effective_config(
        self, project_id: str | None, agent_id: str, *, session_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Identity provenance seam the agent payload reads (agent CRUD is identity-only).

        Mirrors the real resolver's identity branch: the agent's raw own value wins
        (source ``agent``) unless it is unset, in which case a global default
        applies (source ``global_default``), else ``None``. A Session's overrides win
        with source ``session``.
        """
        if project_id is not None:
            raise AgentResolutionError("project effective_config not stubbed")
        try:
            raw = self._agents.get_raw(agent_id)
        except KeyError as error:
            raise ResolutionAgentNotFoundError(str(error)) from error
        effective = self.effective_config_for_identity(raw)
        if session_id is not None:
            overrides = self.session_overrides(SessionAddress(project_id, agent_id, session_id))
            for name, value in overrides.agent_changes().items():
                if name in effective:
                    effective[name] = {"value": value, "source": "session"}
        return effective

    def effective_config_for_identity(
        self, raw: Any, *, defaults: AgentDefaults | None = None
    ) -> dict[str, dict[str, Any]]:
        """The identity provenance of persisted values the caller holds, as the real resolver."""
        values = (defaults or self.agent_defaults()).to_dict()
        return {
            "permission_rules": permission_rules_source(
                (("agent", raw.permission_rules),), defaults or self.agent_defaults()
            ),
            "model": _identity_source(raw.model, values, "model", empty=""),
            "fallback_models": _identity_source(
                raw.fallback_models,
                values,
                "fallback_models",
                empty=[],
            ),
            "temperature": _identity_source(raw.temperature, values, "temperature", empty=None),
            "thinking_effort": {
                **_identity_source(raw.thinking_effort, values, "thinking_effort", empty=None),
                "inherited": values["thinking_effort"],
            },
        }


def _identity_source(
    own_value: object, defaults: JsonObject, key: str, *, empty: object
) -> dict[str, object]:
    """Helper for :meth:`StubAgentResolver.effective_config`: own → global → none."""
    if own_value != empty:
        return {"value": own_value, "source": "agent"}
    if key in defaults and defaults.get(key) is not None:
        return {"value": defaults.get(key), "source": "global_default"}
    return {"value": None, "source": None}


class InstrumentedAgentDeleteLock:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.attempts = 0
        self.active = 0
        self.max_active = 0
        self._second_attempt = asyncio.Event()

    async def __aenter__(self) -> None:
        self.attempts += 1
        if self.attempts == 2:
            self._second_attempt.set()
        if self.attempts == 1:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._second_attempt.wait(), timeout=1)
        await self._lock.acquire()
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    async def __aexit__(self, *_exc_info: object) -> None:
        self.active -= 1
        self._lock.release()


class StubProviders:
    def __init__(self) -> None:
        self._providers: dict[str, Any] = {
            "anthropic": SimpleNamespace(
                id="anthropic",
                name="Anthropic",
                base_url="https://api.anthropic.com/v1",
                connections=[
                    SimpleNamespace(
                        id="api-key",
                        type="api_key",
                        label="API Key",
                        auth=SimpleNamespace(credential_key="ANTHROPIC_API_KEY"),
                        auto_refresh=False,
                    )
                ],
            ),
            "openai": SimpleNamespace(
                id="openai",
                name="OpenAI",
                adapter="openai_compatible",
                base_url="https://api.openai.com/v1",
                defaults={"max_tokens": 4096},
                extra_headers={},
                models_endpoint=None,
                context_window=None,
                connections=[
                    SimpleNamespace(
                        id="oauth",
                        type="oauth",
                        label="OAuth",
                        auth=SimpleNamespace(credential_key="OPENAI_OAUTH_TOKEN"),
                        auto_refresh=False,
                    ),
                    SimpleNamespace(
                        id="api-key",
                        type="api_key",
                        label="API Key",
                        auth=SimpleNamespace(credential_key="OPENAI_API_KEY"),
                        auto_refresh=False,
                    ),
                ],
            ),
            "ollama": SimpleNamespace(
                id="ollama",
                name="Ollama",
                adapter="openai_compatible",
                base_url="",
                defaults={"max_tokens": 4096},
                extra_headers={},
                models_endpoint=None,
                connections=[
                    SimpleNamespace(
                        id="api-key",
                        type="api_key",
                        label="API Key",
                        auth=SimpleNamespace(credential_key="OLLAMA_API_KEY"),
                        auto_refresh=False,
                    )
                ],
            ),
        }

    def get(self, provider_id: str) -> object:
        if provider_id not in self._providers:
            raise KeyError(provider_id)
        return self._providers[provider_id]

    def add(self, provider: object) -> None:
        self._providers[cast(Any, provider).id] = provider

    def list_ids(self) -> list[str]:
        return sorted(self._providers)


class StubModels:
    catalog_revision = 0

    def pricing_for(self, model_reference: str) -> None:
        return None

    def __init__(self) -> None:
        self._models = {
            "anthropic": [
                Model(
                    model_id="claude-sonnet-4-20250219",
                    name="Claude Sonnet 4",
                    capabilities=Capabilities(
                        vision=True,
                        tools=True,
                        json_mode=False,
                        reasoning=ReasoningCapabilities(supported=True),
                    ),
                    context_window=200000,
                    max_output_tokens=64000,
                )
            ],
            "openai": [
                Model(
                    model_id="gpt-4.1-mini",
                    name="GPT-4.1 mini",
                    capabilities=Capabilities(
                        vision=False,
                        tools=True,
                        json_mode=True,
                        reasoning=ReasoningCapabilities(supported=False),
                    ),
                    context_window=128000,
                    max_output_tokens=16000,
                ),
                Model(
                    model_id="gpt-5.2",
                    name="GPT-5.2",
                    capabilities=Capabilities(
                        vision=True,
                        tools=True,
                        json_mode=True,
                        reasoning=ReasoningCapabilities(supported=True),
                    ),
                    context_window=256000,
                    max_output_tokens=32000,
                ),
            ],
            "ollama": [
                Model(
                    model_id="llama3.2",
                    name="Llama 3.2",
                    capabilities=Capabilities(
                        vision=False,
                        tools=True,
                        json_mode=False,
                        reasoning=ReasoningCapabilities(supported=False),
                    ),
                    context_window=128000,
                    max_output_tokens=8192,
                )
            ],
        }

    def get(self, provider_id: str, model_id: str) -> Model:
        for model in self._models.get(provider_id, []):
            if model.model_id == model_id:
                return model
        raise KeyError(f"Model not found: {provider_id}/{model_id}")

    def list_for_provider(self, provider_id: str) -> list[object]:
        return list(self._models[provider_id])

    def query(self, model_query: ModelQuery) -> list[tuple[str, Model]]:
        provider_filter = model_query.provider_id
        matches: list[tuple[str, Model]] = []
        for provider_id, models in self._models.items():
            if provider_filter and provider_id != provider_filter:
                continue
            for model in models:
                if model_query.matches(model):
                    matches.append((provider_id, model))
        return sorted(matches, key=lambda item: (item[0], item[1].model_id))

    async def reload_async(
        self,
        resources_dir: Path,
        *,
        runtime_models_dir: Path | None = None,
        custom_providers: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Mirror ``ModelRegistry.reload_async``: swap contents in place from disk.

        Refresh writes new ``<provider>.json`` layer files; an in-place swap keeps
        this instance's identity so holders that captured it (the command
        dispatcher, task targets, recall) see the new catalog. The freshly written
        files are assembled through the real registry and regrouped here.
        """

        ModelRegistry.invalidate(resources_dir, runtime_models_dir=runtime_models_dir)
        loaded = ModelRegistry.load(
            resources_dir,
            runtime_models_dir=runtime_models_dir,
            custom_providers=custom_providers,
        )
        regrouped: dict[str, list[Model]] = {}
        for provider_id, model in loaded.query(ModelQuery.from_filters({})):
            regrouped.setdefault(provider_id, []).append(model)
        self._models = regrouped


class EmptyStubModels(StubModels):
    @override
    def list_for_provider(self, provider_id: str) -> list[object]:
        if provider_id not in self._models:
            return []
        return super().list_for_provider(provider_id)


def openrouter_provider() -> SimpleNamespace:
    return SimpleNamespace(
        id="openrouter",
        name="OpenRouter",
        adapter="openai_compatible",
        base_url="https://openrouter.ai/api/v1",
        defaults={"max_tokens": 8192},
        extra_headers={"X-Title": "vBot"},
        models_endpoint="/models",
        connections=[
            SimpleNamespace(
                id="api-key",
                type="api_key",
                label="API Key",
                auth=SimpleNamespace(credential_key="OPENROUTER_API_KEY"),
                auto_refresh=False,
            )
        ],
    )


def openrouter_provider_with_secondary_connection() -> SimpleNamespace:
    provider = openrouter_provider()
    provider.connections = [
        SimpleNamespace(
            id="oauth",
            type="oauth",
            label="OAuth",
            auth=SimpleNamespace(credential_key="OPENROUTER_OAUTH_TOKEN"),
            auto_refresh=False,
        ),
        SimpleNamespace(
            id="api-key",
            type="api_key",
            label="API Key",
            auth=SimpleNamespace(credential_key="OPENROUTER_API_KEY"),
            auto_refresh=False,
        ),
    ]
    return provider


@dataclass
class _FetchedTestCatalog:
    provider_id: str
    model_name: str = "Fresh Model"

    def write(self, resources_dir: Path) -> JsonObject:
        models_dir = resources_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        fetched_at = "2026-05-08T19:08:00+00:00"
        catalog = {
            "provider_id": self.provider_id,
            "source": "discovery",
            "fetched_at": fetched_at,
            "models": {
                "fresh-model": {
                    "name": self.model_name,
                    "capabilities": {
                        "vision": True,
                        "tools": True,
                        "json_mode": True,
                        "reasoning": {"supported": True},
                    },
                    "context_window": 128000,
                    "max_output_tokens": 8192,
                }
            },
        }
        (models_dir / f"{self.provider_id}.json").write_text(json.dumps(catalog), encoding="utf-8")
        ModelRegistry.invalidate(resources_dir)
        return {"provider_id": self.provider_id, "model_count": 1, "fetched_at": fetched_at}


async def fake_fetch_model_catalog(
    provider_config: Any, credential_value: str, **kwargs: Any
) -> _FetchedTestCatalog:
    FAKE_REFRESH_MODEL_PROVIDER_IDS.append(provider_config.id)
    FAKE_REFRESH_MODEL_CALLS.append(credential_value)
    FAKE_REFRESH_MODEL_KWARGS.append(kwargs)
    return _FetchedTestCatalog(provider_config.id)


FAKE_REFRESH_MODEL_CALLS: list[str] = []
FAKE_REFRESH_MODEL_KWARGS: list[JsonObject] = []
FAKE_REFRESH_MODEL_PROVIDER_IDS: list[str] = []
