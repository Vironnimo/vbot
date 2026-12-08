"""Runtime, Agent, and persistence doubles shared by Chat-loop tests."""

from __future__ import annotations

import atexit
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from core.chat import (
    ChatLoop,
    ChatLoopDependencies,
    ChatMessage,
    ChatSessionManager,
)
from core.chat._run_state import RequestBuildInputs
from core.computers.ssh import SshDirectory
from core.database import write_bootstrap_marker
from core.model_tasks import TASK_IMAGE_UNDERSTANDING
from core.permissions import PermissionCeiling, PermissionRules, resolve_permission_profile
from core.projects import (
    AgentOverrides,
    AgentResolutionError,
    AgentResolver,
    ConfigAgent,
    FolderInstructions,
)
from core.providers.accounts import ConnectionRef
from core.runs import PROVIDER_REQUEST_STATUS_EVENT, ChatRunManager, Run
from core.sessions import ChatSession, SessionAddress, SessionNotFoundError
from core.skills.requirements import SkillRequirements
from core.tools import (
    ToolRegistry,
)
from core.tools.availability import ToolAccess
from core.tools.change_tracker import ChangeTracker
from core.tools.file_state import FileRead, FileReadState
from core.tools.on_demand import LOAD_TOOLS_TOOL_NAME, on_demand_tools
from tests.core.chat.chat_loop_adapter_support import (
    BlockingReasoningStreamingStubAdapter,
    BlockingStreamingStubAdapter,
    BlockingStubAdapter,
    ClosingStubAdapter,
    MidStreamCancelledStubAdapter,
    PolicyStubAdapter,
    SilentBlockingStreamingStubAdapter,
    SlowStreamingStubAdapter,
    StubAdapter,
    TenToolsThenBlockingReasoningAdapter,
)
from tests.core.runs.runs_test_support import RunTimelines

__all__ = [
    "BlockingReasoningStreamingStubAdapter",
    "BlockingStreamingStubAdapter",
    "BlockingStubAdapter",
    "ClosingStubAdapter",
    "MidStreamCancelledStubAdapter",
    "PolicyStubAdapter",
    "SilentBlockingStreamingStubAdapter",
    "SlowStreamingStubAdapter",
    "StubAdapter",
    "TenToolsThenBlockingReasoningAdapter",
]

JsonObject = dict[str, Any]


def build_chat_loop(runtime: Any, **kwargs: Any) -> ChatLoop:
    """Construct ChatLoop from a runtime-shaped test double."""

    async def image_understanding_available() -> bool:
        availability = getattr(runtime, "task_model_available", None)
        return bool(availability(TASK_IMAGE_UNDERSTANDING)) if callable(availability) else False

    async def deliver_background_completions(run: Run, session: ChatSession) -> ChatMessage | None:
        deliver = getattr(runtime, "deliver_background_completions", None)
        return None if deliver is None else await deliver(run, session)

    missing = SimpleNamespace()
    dependencies = ChatLoopDependencies(
        agent_resolver=cast(Any, getattr(runtime, "agent_resolver", missing)),
        projects=cast(Any, getattr(runtime, "projects", missing)),
        providers=cast(Any, getattr(runtime, "providers", missing)),
        models=cast(Any, getattr(runtime, "models", missing)),
        provider_credentials=cast(Any, getattr(runtime, "provider_credentials", missing)),
        sessions=cast(Any, getattr(runtime, "chat_sessions", missing)),
        run_manager=cast(Any, getattr(runtime, "chat_run_manager", missing)),
        tools=cast(Any, getattr(runtime, "tools", missing)),
        file_read_state=cast(Any, getattr(runtime, "file_read_state", missing)),
        change_tracker=cast(
            Any,
            getattr(runtime, "change_tracker", None) or ChangeTracker(),
        ),
        storage=cast(Any, getattr(runtime, "storage", missing)),
        get_extension_registry=lambda: getattr(runtime, "extensions", None),
        get_system_prompts=lambda: runtime.system_prompts,
        local_date_reminder=getattr(runtime, "local_date_reminder", lambda _messages: None),
        get_adapter=lambda connection: runtime.get_adapter(connection),
        resolve_skills=lambda project_id, agent_id: runtime.skills_for(project_id, agent_id),
        refresh_skills=lambda project_id, agent_id: runtime.refresh_skills_for(
            project_id, agent_id
        ),
        get_local_context_windows=lambda: runtime.local_context_windows(),
        image_understanding_available=image_understanding_available,
        get_command_manager=lambda: getattr(runtime, "command_manager", None),
        deliver_background_completions=deliver_background_completions,
        usage_recorder=getattr(runtime, "usage_recorder", None),
        scratch_areas=getattr(runtime, "scratch_areas", None),
        secrets=getattr(runtime, "agent_secrets", None),
        get_context_command_runner=lambda: getattr(runtime, "context_command_runner", None),
        subagent_reply_to_user=getattr(runtime, "subagent_reply_to_user", None),
        subagent_tool_usable=getattr(runtime, "subagent_tool_usable", None),
        work_pending=getattr(runtime, "work_pending", None),
        plans=getattr(runtime, "plans", None),
        peer_message_committed=getattr(runtime, "peer_message_committed", None),
    )
    return ChatLoop(dependencies, **kwargs)


async def build_request_messages(
    loop: ChatLoop, agent: Any, session: ChatSession
) -> list[JsonObject]:
    """Project only messages for tests through the production request builder."""
    state = await loop._requests.build_request_state(agent, session, inputs=RequestBuildInputs())
    return state.messages


def session_address(
    agent_id: str, session_id: str, project_id: str | None = None
) -> SessionAddress:
    """Build the SessionAddress for direct ChatSessionManager calls in tests."""
    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


def persisted_roles(messages: list[ChatMessage]) -> list[str]:
    return [message.role for message in messages if message.role != "run_summary"]


def persisted_dict_roles(messages: list[JsonObject]) -> list[str]:
    return [str(message["role"]) for message in messages if message.get("role") != "run_summary"]


def history(
    runtime: Any, session_id: str = "session-one", agent_id: str = "coder"
) -> list[ChatMessage]:
    """The Session's persisted history, including notes and Run summaries."""
    return cast(
        list[ChatMessage], runtime.chat_sessions.get(session_address(agent_id, session_id)).load()
    )


def last_run(runtime: Any, session_id: str = "session-one", agent_id: str = "coder") -> Run:
    """The Run that wrote the Session's latest Run summary."""
    messages = history(runtime, session_id, agent_id)
    summary = next(m for m in reversed(messages) if m.role == "run_summary")
    return cast(Run, runtime.chat_runs.get(summary.run_id))


async def event_types(runtime: Any, run: Run) -> list[str]:
    """Every emitted Run event type without the Provider request status updates."""
    return [
        event_type
        for event_type in await runtime.timelines.types(run)
        if event_type != PROVIDER_REQUEST_STATUS_EVENT
    ]


@dataclass(frozen=True)
class StubAgent:
    id: str
    model: str
    fallback_models: list[str] = field(default_factory=list)
    temperature: float | None = 0.1
    top_p: float | None = None
    thinking_effort: str = "high"
    allowed_tools: list[str] | None = None
    allowed_skills: list[str] | None = None
    workspace: Path | None = None
    root_project_id: str | None = None
    project_memory_enabled: bool = False
    memory_prompt_mode: str = "agent_user"
    tool_loading: dict[str, Any] | None = None
    permission_rules: PermissionRules | None = None
    permission_ceiling: PermissionCeiling | None = None
    rule_files: tuple[Path, ...] = ()
    context_commands: tuple[str, ...] = ()

    @property
    def tool_access(self) -> ToolAccess:
        if self.allowed_tools is None or "*" in self.allowed_tools:
            return ToolAccess(mode="all")
        return ToolAccess(mode="selected", allowed=tuple(self.allowed_tools))


class StubAgents:
    def placement_requires_guard(self, caller_id: str, target_id: str) -> bool:
        return False

    def __init__(self, agent: StubAgent) -> None:
        self._agent = agent

    def get(self, agent_id: str) -> StubAgent:
        assert agent_id == self._agent.id
        return self._agent


@dataclass(frozen=True)
class StubProject:
    """Minimal project shape the chat loop reads for prompt/cwd context."""

    project_id: str
    cwd: str
    auto_load: list[str]
    display_name: str = ""
    folder_instructions: bool = False
    memory_enabled: bool = True

    ssh_directory = None

    @property
    def local_cwd(self) -> Path:
        return Path(self.cwd)

    def repository_root(self, *, refresh: bool = False) -> Path:
        return Path(self.cwd)

    @property
    def instruction_files(self) -> list[str]:
        return self.auto_load

    def folder_instructions_finder(self) -> FolderInstructions | None:
        if not self.folder_instructions:
            return None
        return FolderInstructions.for_project(Path(self.cwd), self.auto_load)


class StubProjects:
    """Project-store stub returning ``StubProject`` by id for prompt context."""

    def __init__(self, projects: dict[str, StubProject]) -> None:
        self._projects = dict(projects)

    def get(self, project_id: str) -> StubProject:
        return self._projects[project_id]

    def exists(self, project_id: str) -> bool:
        return project_id in self._projects

    def list(self, *, allow_partial: bool = False) -> list[StubProject]:
        return [self._projects[project_id] for project_id in sorted(self._projects)]

    def memory_workspace(self, project_id: str) -> Path:
        return Path(self.get(project_id).cwd).parent / "projects" / project_id


class StubAgentResolver:
    """Resolver stub mirroring the runtime seam the chat loop now calls.

    ``project_id=None`` delegates to the identity ``StubAgents`` (byte-for-byte
    today's path). A set ``project_id`` returns the config agent registered for
    ``(project_id, agent_id)`` when one is given, otherwise falls back to the
    identity agent so a project run still resolves something runnable; an
    ``(project_id, agent_id)`` in ``unresolvable`` raises
    :class:`AgentResolutionError`, modelling an off-Team target or a model chain
    that fell through. Session Agent overrides a test sets live in memory, keyed
    by Session address; without them, the overrides stored on the Session (as a
    new Session stores them) apply. Either applies whenever a resolution names
    its Session. The working Project of a Run is the real resolver's, over the
    Projects *projects* returns.
    """

    def __init__(
        self,
        agents: StubAgents,
        project_agents: dict[tuple[str, str], StubAgent | ConfigAgent] | None = None,
        unresolvable: set[tuple[str, str]] | None = None,
        sessions: ChatSessionManager | None = None,
        projects: Callable[[], Any] | None = None,
    ) -> None:
        self._agents = agents
        self._sessions = sessions
        self._projects = projects or (lambda: StubProjects({}))
        self._project_agents = dict(project_agents or {})
        self._unresolvable = set(unresolvable or set())
        self._session_overrides: dict[SessionAddress, dict[str, Any]] = {}
        self.calls: list[tuple[str | None, str]] = []
        self.temporary_agents: Any | None = None

    def resolve_agent(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
        session_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        require_model: bool = True,
        allow_ssh: bool | SshDirectory = True,
    ) -> StubAgent | ConfigAgent:
        del require_model  # This double permits every configured test Model.
        self.calls.append((project_id, agent_id))
        if project_id is None:
            agent: StubAgent | ConfigAgent = self._agents.get(agent_id)
        else:
            if (project_id, agent_id) in self._unresolvable:
                raise AgentResolutionError(
                    f"agent '{agent_id}' is not on project '{project_id}' team"
                )
            agent = self._project_agents.get((project_id, agent_id)) or self._agents.get(agent_id)
        if session_id is not None:
            agent = self._with_overrides(
                agent, SessionAddress(project_id, agent_id, session_id), session_overrides
            )
        elif new_session_overrides is not None and not new_session_overrides.is_empty:
            agent = replace(agent, **new_session_overrides.agent_changes())
        if run_overrides is not None and not run_overrides.is_empty:
            agent = replace(agent, **run_overrides.agent_changes())
        return agent

    def resolve_temporary_agent(
        self,
        address: SessionAddress,
        *,
        generation_id: str,
        session: SessionAddress | None = None,
        session_overrides: AgentOverrides | None = None,
    ) -> Any:
        if self.temporary_agents is None:
            raise AgentResolutionError("temporary Session is unavailable")
        agent = self.temporary_agents.resolve(address, generation_id=generation_id)
        if agent is None:
            raise AgentResolutionError("temporary Session binding is unavailable")
        return agent if session is None else self._with_overrides(agent, session, session_overrides)

    async def resolve_delegated_agent_async(self, project_id, agent_id, *, caller_model):
        agent = await self.resolve_agent_async(project_id, agent_id)
        return (
            replace(agent, model=caller_model) if getattr(agent, "model_inherit", False) else agent
        )

    async def resolve_agent_async(
        self, project_id: str | None, agent_id: str, **options: Any
    ) -> Any:
        return self.resolve_agent(project_id, agent_id, **options)

    async def resolve_temporary_agent_async(self, address: Any, **options: Any) -> Any:
        return self.resolve_temporary_agent(address, **options)

    async def require_model_configured_async(self, model: str) -> None:
        del model  # Every Model can run.

    def session_overrides(self, address: SessionAddress) -> AgentOverrides:
        if address in self._session_overrides or self._sessions is None:
            return AgentOverrides.from_stored(self._session_overrides.get(address))
        try:
            # The Session metadata key the real resolver stores overrides under.
            stored = self._sessions.metadata_value(address, "agent_overrides")
        except SessionNotFoundError:
            stored = None
        return AgentOverrides.from_stored(stored)

    async def session_overrides_async(
        self, address: SessionAddress, *, metadata: dict[str, Any] | None = None
    ) -> AgentOverrides:
        return self.session_overrides(address)

    def capture_session_settings(self, address: SessionAddress, agent: Any) -> AgentOverrides:
        captured = self.session_overrides(address).capture(agent)
        # Like the real resolver, capturing keeps a stored permission ceiling.
        self._session_overrides[address] = captured.session_metadata().get("agent_overrides", {})
        return captured

    def join_session_ceiling(
        self, address: SessionAddress, ceiling: PermissionCeiling | None
    ) -> None:
        joined = self.session_overrides(address).with_ceiling(ceiling)
        self._session_overrides[address] = joined.session_metadata().get("agent_overrides", {})

    def update_session_overrides(
        self, address: SessionAddress, changes: dict[str, Any]
    ) -> AgentOverrides:
        """Set (a value) or clear (``None``) the named fields; others keep their value."""
        requested = AgentOverrides(**{k: v for k, v in changes.items() if v is not None})
        merged = dict(self._session_overrides.get(address, {}))
        for name in changes:
            merged.pop(name, None)
        merged.update(requested.as_dict())
        if merged:
            self._session_overrides[address] = merged
        else:
            self._session_overrides.pop(address, None)
        return self.session_overrides(address)

    async def update_session_overrides_async(
        self, address: SessionAddress, changes: dict[str, Any]
    ) -> AgentOverrides:
        return self.update_session_overrides(address, changes)

    def _with_overrides(
        self, agent: Any, address: SessionAddress, overrides: AgentOverrides | None = None
    ) -> Any:
        if overrides is None:
            overrides = self.session_overrides(address)
        changes = overrides.agent_changes()
        if overrides.changes_permission_rules and getattr(agent, "builtin", None) is None:
            changes["permission_rules"] = overrides.with_profile_rules(
                lambda name: resolve_permission_profile(name, {})
            ).rules_over(agent.permission_rules)
        return replace(agent, **changes) if changes else agent

    def _working_projects(self) -> AgentResolver:
        """The real resolver's working-Project policy over this stub's Projects and Sessions."""
        return AgentResolver(
            cast(Any, self._agents),
            cast(Any, self._projects()),
            cast(Any, None),
            dict,
            sessions=cast(Any, self._sessions),
        )

    def resolve_working_project(
        self, project_id: str | None, agent: Any, **options: Any
    ) -> str | None:
        return self._working_projects().resolve_working_project(project_id, agent, **options)

    async def resolve_working_project_async(
        self, project_id: str | None, agent: Any, **options: Any
    ) -> str | None:
        return await self._working_projects().resolve_working_project_async(
            project_id, agent, **options
        )

    def run_target_ssh_directory(self, *args: Any, **options: Any):
        return self._working_projects().run_target_ssh_directory(*args, **options)

    def session_ssh_directory(self, address: SessionAddress):
        return self._working_projects().session_ssh_directory(address)

    def new_session_working_project(
        self, project_id: str | None, agent: Any, *options: Any
    ) -> str | None:
        return self._working_projects().new_session_working_project(project_id, agent, *options)

    async def session_working_project_async(self, address: SessionAddress) -> str | None:
        return await self._working_projects().session_working_project_async(address)


class StubProviders:
    def __init__(self, provider_ids: set[str]) -> None:
        self._provider_ids = provider_ids

    def get(self, provider_id: str) -> object:
        if provider_id not in self._provider_ids:
            raise KeyError(provider_id)
        return StubProviderConfig([StubConnection("subscription"), StubConnection("api-key")])


@dataclass(frozen=True)
class StubConnection:
    id: str


@dataclass(frozen=True)
class StubProviderConfig:
    connections: list[StubConnection]
    context_window: int | None = None


class StubPrompts:
    def __init__(self, tool_registry: ToolRegistry | None = None) -> None:
        self.agent_for_tools: StubAgent | None = None
        self.tool_registry = tool_registry
        self.vbot_root = Path("app")
        self.build_calls: list[tuple[str, str, Any]] = []
        self.build_pin_calls: list[dict[str, str | None]] = []
        self.effective_tool_name_calls: list[tuple[str, ...]] = []
        self.on_demand_tool_calls: list[tuple[tuple[str, str], ...]] = []
        self.render_project_files_calls: list[Any] = []
        self.render_working_project_context_calls: list[Any] = []
        self.render_soul_calls = 0
        self.render_memory_files_calls = 0
        self.render_skill_catalog_calls = 0

    def build_system_prompt(
        self,
        agent: StubAgent,
        scope: Any = None,
        *,
        agent_body: str = "",
        project_context: Any = None,
        working_project_context: str | None = None,
        ssh_directory: Any = None,
        soul_context: str | None = None,
        memory_files_context: str | None = None,
        agent_project_id: str | None = None,
        subagent_session: bool = False,
        skill_registry: Any = None,
        skill_catalog: Any = None,
        read_paths: list[FileRead] | None = None,
        effective_tool_definitions: Any = None,
        on_demand_tools: Any = None,
        session_tool_grants: Any = (),
        pinned_blocks: Any = None,
        workspace_includes: Any = None,
        pinned_block_order: Any = (),
        request_block_definitions: Any = (),
        thinking_effort: str | None = None,
        model_direct_inputs: str = "",
    ) -> str:
        del agent_project_id, pinned_blocks, pinned_block_order
        self.effective_tool_name_calls.append(
            tuple(str(definition["name"]) for definition in (effective_tool_definitions or ()))
        )
        self.on_demand_tool_calls.append(tuple(on_demand_tools or ()))
        self.build_calls.append((agent.id, agent_body, project_context))
        self.build_pin_calls.append(
            {
                "working_project_context": working_project_context,
                "soul_context": soul_context,
                "thinking_effort": thinking_effort,
                "model_direct_inputs": model_direct_inputs,
                "memory_files_context": memory_files_context,
            }
        )
        # Echo the body and rendered Working Project files so chat tests can assert what
        # actually reaches the system message, mirroring the real builder's slots
        # (body in the identity slot, Working Project files after it). Thread read_paths
        # through render_project_files so auto-load files are reported as read, like
        # the real builder (SOUL/memory are not modeled by this stub).
        on_read = read_paths.append if read_paths is not None else None
        rendered_project = (
            working_project_context
            if working_project_context is not None
            else self.render_project_files(
                project_context, tool_available=lambda _name: False, on_read=on_read
            )
        )
        # The On-demand Tools as the ``tool:load_tools`` block lists them.
        on_demand_list = "\n".join(
            f"- {name}: {summary}" for name, summary in on_demand_tools or ()
        )
        parts = [
            agent_body,
            f"System for {agent.id}",
            rendered_project,
            on_demand_list,
            *[
                definition.default_text
                for definition in request_block_definitions
                if isinstance(getattr(definition, "default_text", None), str)
            ],
        ]
        return "\n".join(part for part in parts if part)

    def render_dynamic_blocks(self, agent: StubAgent, **_options: Any) -> dict[str, Any]:
        # The stub contributes no Tool or Extension blocks.
        return {}

    def render_soul(self, agent: StubAgent, *, on_read: Any = None) -> str:
        self.render_soul_calls += 1
        return f"Soul of {agent.id}"

    def render_memory_files(
        self, agent: StubAgent, *, project_context: Any = None, on_read: Any = None
    ) -> str:
        self.render_memory_files_calls += 1
        return f"Memory of {agent.id}"

    def render_working_project_context(
        self,
        agent: StubAgent,
        project_context: Any,
        *,
        on_read: Any = None,
    ) -> str:
        del agent
        self.render_working_project_context_calls.append(project_context)
        files = self.render_project_files(
            project_context, tool_available=lambda _name: False, on_read=on_read
        )
        indented_files = files.replace("<file ", " <file ").replace("</file>", " </file>")
        cwd = str(project_context.cwd)
        framed_files = f"\n{indented_files}\n" if indented_files else "\n"
        return (
            "## Working Project\n\n"
            f"- Project: `{project_context.project_name}`\n"
            f"- Project ID: `{project_context.project_id}`\n"
            f"- Your Project Workspace (your working directory): `{cwd}`\n\n"
            "### Project Context\n\n"
            "Follow the instructions in any files included below and use their contents as "
            "context for all work in this Project Workspace.\n\n"
            "<project_context>"
            f"{framed_files}"
            "</project_context>"
        )

    def render_skill_catalog(self, agent: StubAgent, skill_registry: Any = None) -> Any:
        from core.prompts import PinnedSkillCatalog

        # Reflect the live registry's skill count so tests can detect a re-render
        # (a fresh snapshot) versus a reused session-pinned one.
        self.render_skill_catalog_calls += 1
        skills = (
            skill_registry.list_all()
            if skill_registry is not None and hasattr(skill_registry, "list_all")
            else []
        )
        return PinnedSkillCatalog(catalog_text=f"catalog:{len(skills)}")

    def render_project_skills(self, project_name: str, skills: Any, *, tool_available: Any) -> str:
        if not skills:
            return ""
        guidance = " - load one by name with the `skill` Tool" if tool_available("skill") else ""
        lines = [f"Skills from Project '{project_name}'{guidance}:"]
        lines.extend(f"- {skill.name}: {skill.description} ({skill.path})" for skill in skills)
        return "\n".join(lines)

    def render_project_files(
        self,
        project_context: Any,
        *,
        tool_available: Any,
        on_read: Any = None,
        on_issue: Any = None,
    ) -> str:
        del tool_available
        self.render_project_files_calls.append(project_context)
        if project_context is None:
            return ""
        # Wrap each existing project file exactly like the real renderer so chat
        # tests see the same <file>-framed content — the auto_load list in order
        # (AGENTS.md is just its seeded first entry, no longer special-cased).
        blocks: list[str] = []
        for name in project_context.auto_load:
            file_path = Path(project_context.cwd) / name
            if file_path.exists():
                status = file_path.stat()
                blocks.append(f'<file name="{name}">\n{file_path.read_text()}\n</file>')
                if on_read is not None:
                    on_read((file_path.resolve(), (status.st_mtime, status.st_size)))
        return "\n".join(blocks)

    def provider_tool_definitions(
        self,
        agent: StubAgent,
        *,
        skill_registry: Any = None,
        skill_catalog: Any = None,
        session_tool_grants: Any = (),
        ready_only: bool = True,
    ) -> list[JsonObject]:
        self.agent_for_tools = agent
        policy = agent.tool_access
        allowed = ["*"] if policy.mode == "all" else list(policy.allowed)
        allowed = [name for name in allowed if name not in policy.denied]
        definitions = (
            self.tool_registry.provider_definitions(
                allowed,
                session_grants=session_tool_grants,
                ready_only=ready_only,
            )
            if self.tool_registry is not None
            else []
        )
        definitions = [d for d in definitions if d["name"] not in policy.denied]
        if "get_weather" not in policy.denied and (
            allowed is None or "*" in allowed or "get_weather" in allowed
        ):
            weather = {
                "name": "get_weather",
                "description": "Get weather.",
                "parameters": {"type": "object"},
            }
            definitions = [weather, *definitions]
        names = [str(definition["name"]) for definition in definitions]
        if self.tool_registry is not None and on_demand_tools(
            agent, names, session_tool_grants=session_tool_grants
        ):
            definitions = [
                *definitions,
                *self.tool_registry.provider_definitions(
                    [LOAD_TOOLS_TOOL_NAME], include_internal=True, ready_only=ready_only
                ),
            ]
        return list({str(definition["name"]): definition for definition in definitions}.values())

    async def build_system_prompt_async(self, agent: StubAgent, **options: Any) -> str:
        return self.build_system_prompt(agent, **options)

    async def provider_tool_definitions_async(
        self, agent: StubAgent, **options: Any
    ) -> list[JsonObject]:
        return self.provider_tool_definitions(agent, **options)


@dataclass(frozen=True)
class StubSkill:
    name: str
    description: str
    path: Path
    requirements: SkillRequirements = field(default_factory=SkillRequirements)
    package_ref: Any = None


class StubSkills:
    def __init__(self, skills: list[StubSkill]) -> None:
        self._skills = {skill.name: skill for skill in skills}

    def restricted_to(self, names) -> StubSkills:
        if "*" in names:
            return self
        return StubSkills([skill for skill in self._skills.values() if skill.name in names])

    def get(self, name: str) -> StubSkill:
        try:
            return self._skills[name]
        except KeyError:
            raise KeyError(f"Skill not found: {name}") from None

    def list_all(self) -> list[StubSkill]:
        return sorted(self._skills.values(), key=lambda skill: skill.name)

    def is_allowed(self, name: str, allowed_skills: list[str] | None) -> bool:
        if name not in self._skills:
            return False
        if allowed_skills is None or "*" in allowed_skills:
            return True
        return name in allowed_skills

    def availability_for(
        self,
        name: str,
        allowed_skills: list[str] | None = None,
    ) -> Any:
        del allowed_skills
        if name in self._skills:
            return SimpleNamespace(state="available", missing=())
        return SimpleNamespace(state="invalid", missing=(f"skill '{name}' is not loadable",))

    def filter_allowed(self, allowed_skills: list[str]) -> list[StubSkill]:
        if "*" in allowed_skills:
            return self.list_all()
        return [self._skills[name] for name in allowed_skills if name in self._skills]


class StubCommandManager:
    """Record the Run-level shell command cleanup in call order."""

    def __init__(self) -> None:
        self.run_events: list[tuple[str, str]] = []

    async def cancel_run(self, run_id: str) -> None:
        self.run_events.append(("cancel", run_id))

    def release_run(self, run_id: str) -> None:
        self.run_events.append(("release", run_id))


_empty_session_store: Path | None = None


def _prepare_session_store(data_dir: Path) -> None:
    """Give a new data directory an empty current-format Session store.

    Creating the schema costs tens of milliseconds of durable SQLite writes, so
    the first call builds one empty store per process and later calls copy it,
    like the ``current_format_data_directory`` fixture. A directory that already
    holds a marker or a Session database opens as it is.
    """
    global _empty_session_store
    marker = data_dir / "data-store.json"
    database = data_dir / "sessions.db"
    if marker.exists():
        return
    if database.exists():
        write_bootstrap_marker(data_dir)
        return
    if _empty_session_store is None:
        template = Path(tempfile.mkdtemp(prefix="vbot-empty-session-store-"))
        atexit.register(shutil.rmtree, template, ignore_errors=True)
        write_bootstrap_marker(template)
        ChatSessionManager(template).close()
        _empty_session_store = template
    data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_empty_session_store / "data-store.json", marker)
    shutil.copy2(_empty_session_store / "sessions.db", database)


class StubRuntime:
    def __init__(
        self,
        *,
        data_dir: Path,
        agent: StubAgent,
        adapter: StubAdapter,
        adapters_by_connection: dict[str, StubAdapter] | None = None,
        raise_on_connection: dict[str, Exception] | None = None,
        provider_ids: set[str] | None = None,
        tools: ToolRegistry | None = None,
        storage: Any | None = None,
        models: Any | None = None,
        project_agents: dict[tuple[str, str], StubAgent | ConfigAgent] | None = None,
        unresolvable_agents: set[tuple[str, str]] | None = None,
        projects: Any | None = None,
        available_task_models: set[str] | None = None,
    ) -> None:
        _prepare_session_store(data_dir)
        self.agents = StubAgents(agent)
        self.chat_sessions = ChatSessionManager(data_dir)
        self.agent_resolver = StubAgentResolver(
            self.agents,
            project_agents,
            unresolvable_agents,
            sessions=self.chat_sessions,
            projects=lambda: self.projects,
        )
        self.projects = projects if projects is not None else StubProjects({})
        # Real guard instance so tests can assert auto-injected prompt files are
        # stamped as read-before-write for the session.
        self.file_read_state = FileReadState()
        self.tools = tools or ToolRegistry()
        self.system_prompts = StubPrompts(self.tools)
        self.chat_runs = ChatRunManager(persistence=self.chat_sessions)
        self.chat_run_manager = self.chat_runs
        # Complete Run timelines; a finished Run itself replays only its ending.
        self.timelines = RunTimelines(self.chat_runs)
        self.command_manager = StubCommandManager()
        self.extensions: Any = None
        self.providers = StubProviders(provider_ids or {agent.model.split("/", 1)[0]})
        # Usable connections mirror reality: the primary provider's key plus
        # every connection a test wired an adapter for — fallback candidates on
        # unwired providers resolve as unresolvable, like production.
        usable_connections = {f"{agent.model.split('/', 1)[0]}:api-key"}
        usable_connections.update(adapters_by_connection or {})
        self.provider_credentials = StubProviderCredentials(usable_connections)
        self.skills: Any = StubSkills([])
        self.storage = (
            storage
            if storage is not None
            else StubStorage(
                {"auto": False, "threshold": 0.8, "tail_tokens": 15_000, "summary_model": None},
                data_dir=data_dir,
            )
        )
        self.models = models if models is not None else StubModels({})
        self.adapter = adapter
        self.adapters_by_connection = dict(adapters_by_connection or {})
        self.raise_on_connection = dict(raise_on_connection or {})
        self.adapter_provider_id: str | None = None
        self.adapter_connection_id: str | None = None
        # Records every ``skills_for`` resolution so tests can assert the effective
        # (project_id, agent_id) a run resolves skills against — e.g. that a rooted
        # identity run resolves against its home project, not ``None``.
        self.skills_for_calls: list[tuple[str | None, str | None]] = []
        self.refresh_skills_for_calls: list[tuple[str | None, str | None]] = []
        # Project-owned Skills exposed by explicit Project Context loading.
        self.project_own_skills_result: list[Any] = []
        self.available_task_models = set(available_task_models or set())

    def get_adapter(self, connection: ConnectionRef) -> StubAdapter:
        self.adapter_provider_id = connection.provider_id
        self.adapter_connection_id = connection.connection_id
        if connection.connection_id in self.raise_on_connection:
            raise self.raise_on_connection[connection.connection_id]
        if connection.connection_id in self.adapters_by_connection:
            return self.adapters_by_connection[connection.connection_id]
        return self.adapter

    def skills_for(self, project_id: str | None = None, agent_id: str | None = None) -> Any:
        # The stub holds one skill registry; project/agent scoping is exercised by
        # the runtime tests. Read ``self.skills`` dynamically so tests that reassign
        # it after construction still take effect. The call is recorded so tests can
        # assert the effective project/agent a run resolves skills against.
        self.skills_for_calls.append((project_id, agent_id))
        return self.skills

    def refresh_skills_for(self, project_id: str | None = None, agent_id: str | None = None) -> Any:
        self.refresh_skills_for_calls.append((project_id, agent_id))
        return self.skills_for(project_id, agent_id)

    def project_skill_names(self, _project_id: str | None = None) -> frozenset[str]:
        return frozenset()

    def project_own_skills(self, _project_id: str) -> list[Any]:
        # Explicit Project Context source: path-bearing Skill metadata.
        return self.project_own_skills_result

    def local_context_windows(self) -> JsonObject:
        # Mirrors Runtime.local_context_windows: the live user-configured
        # local-model window map, read from storage at call time.
        return cast(JsonObject, self.storage.load_local_models_settings()["context_windows"])

    def task_model_available(self, task_type: str) -> bool:
        return task_type in self.available_task_models


class StubProviderCredentials:
    def __init__(self, usable_connection_ids: set[str]) -> None:
        self._usable_connection_ids = usable_connection_ids

    def has_credentials(self, _provider_id: str, connection_id: str | None = None) -> bool:
        if connection_id in self._usable_connection_ids:
            return True
        return (
            isinstance(connection_id, str)
            and connection_id.count(":") == 1
            and any(
                candidate.startswith(f"{connection_id}:")
                for candidate in self._usable_connection_ids
            )
        )

    def is_usable(self, provider_id: str, connection_id: str | None = None) -> bool:
        return self.has_credentials(provider_id, connection_id)

    def resolve_account_id(
        self,
        provider_id: str,
        local_connection_id: str,
        account_id: str | None = None,
    ) -> str:
        if account_id is not None:
            return account_id
        prefix = f"{provider_id}:{local_connection_id}:"
        named_accounts = sorted(
            connection_id.removeprefix(prefix)
            for connection_id in self._usable_connection_ids
            if connection_id.startswith(prefix)
        )
        if f"{provider_id}:{local_connection_id}" in self._usable_connection_ids:
            return "default"
        return named_accounts[0] if named_accounts else "default"


@dataclass(frozen=True)
class StubModelEntry:
    context_window: int | None
    connections: tuple[str, ...] = ()
    connection_context_windows: dict[str, int] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    capabilities: Any = field(default_factory=lambda: SimpleNamespace(input_modalities=()))
    recommended_temperature: float | None = None
    recommended_top_p: float | None = None
    family: str = ""

    def context_window_for(self, connection_id: str) -> int | None:
        return self.connection_context_windows.get(connection_id, self.context_window)


class StubModels:
    def pricing_for(self, model_reference: str) -> None:
        return None

    def __init__(
        self,
        entries: dict[tuple[str, str], int | None],
        *,
        input_modalities: dict[tuple[str, str], tuple[str, ...]] | None = None,
        recommended_temperatures: dict[tuple[str, str], float] | None = None,
        recommended_top_ps: dict[tuple[str, str], float] | None = None,
        connection_context_windows: dict[tuple[str, str], dict[str, int]] | None = None,
        families: dict[tuple[str, str], str] | None = None,
    ) -> None:
        modality_map = input_modalities or {}
        family_map = families or {}
        temp_map = recommended_temperatures or {}
        top_p_map = recommended_top_ps or {}
        connection_window_map = connection_context_windows or {}
        self._entries = {
            (provider_id, model_id): StubModelEntry(
                context_window=context_window,
                connection_context_windows=connection_window_map.get((provider_id, model_id), {}),
                capabilities=SimpleNamespace(
                    input_modalities=modality_map.get((provider_id, model_id), ()),
                ),
                recommended_temperature=temp_map.get((provider_id, model_id)),
                recommended_top_p=top_p_map.get((provider_id, model_id)),
                family=family_map.get((provider_id, model_id), ""),
            )
            for (provider_id, model_id), context_window in entries.items()
        }

    def get(self, provider_id: str, model_id: str) -> StubModelEntry:
        key = (provider_id, model_id)
        if key not in self._entries:
            raise KeyError(key)
        return self._entries[key]


class StubStorage:
    def __init__(self, compaction_settings: JsonObject, *, data_dir: Path | None = None) -> None:
        if "trigger" not in compaction_settings:
            self._compaction_settings = {
                "enabled": compaction_settings.get("auto", True),
                "trigger": {
                    "type": "context_ratio",
                    "threshold": compaction_settings.get("threshold", 0.8),
                },
                "strategy": {
                    "type": "summary_tail",
                    "tail_tokens": compaction_settings.get("tail_tokens", 15_000),
                    "summary_model": compaction_settings.get("summary_model"),
                },
            }
        else:
            self._compaction_settings = dict(compaction_settings)
        self.data_dir = data_dir or Path("data")
        # Sub-Agent limits as stored; missing ones take their defaults.
        self.subagent_settings: JsonObject = {}
        # The raw Settings document the Run's permission defaults read.
        self.settings: JsonObject = {}
        self.settings_revision = 0
        self.compaction_settings_loads = 0

    def load_compaction_settings(self) -> JsonObject:
        self.compaction_settings_loads += 1
        return dict(self._compaction_settings)

    def save_compaction_settings(self, settings: JsonObject) -> None:
        self._compaction_settings = dict(settings)
        self.settings_revision += 1

    def load_settings(self) -> JsonObject:
        return dict(self.settings)

    def load_subagent_settings(self) -> JsonObject:
        return dict(self.subagent_settings)

    def load_local_models_settings(self) -> JsonObject:
        return {"context_windows": {}}


class StubCompactionService:
    def __init__(
        self,
        *,
        should_auto: bool,
        has_compactable_context: bool = True,
        checkpoint: ChatMessage | None = None,
        compact_error: Exception | None = None,
    ) -> None:
        self._should_auto = should_auto
        self._has_compactable_context = has_compactable_context
        self._checkpoint = checkpoint
        self._compact_error = compact_error
        self.compactable_context_calls: list[tuple[list[str], Any]] = []
        self.should_auto_calls: list[tuple[int, int, float]] = []
        self.compact_calls: list[JsonObject] = []

    def has_new_compactable_context(
        self,
        messages: list[ChatMessage],
        settings: Any,
        **_kwargs: Any,
    ) -> bool:
        self.compactable_context_calls.append((persisted_roles(messages), settings))
        return self._has_compactable_context

    def should_auto_compact(
        self,
        input_tokens: int,
        context_window: int,
        threshold: float,
        **kwargs: Any,
    ) -> bool:
        self.should_auto_calls.append((input_tokens, context_window, threshold))
        return self._should_auto

    async def compact(
        self,
        messages: list[ChatMessage],
        *,
        session_address: SessionAddress,
        prompt_cache_affinity_id: str,
        summary_adapter: Any,
        summary_model_id: str,
        storage: Any,
        settings: Any,
        instruction: str | None = None,
        minimum_reclaim_tokens: int = 0,
        **kwargs: Any,
    ) -> ChatMessage:
        self.compact_calls.append(
            {
                "message_roles": persisted_roles(messages),
                "agent_id": session_address.agent_id,
                "session_address": session_address,
                "prompt_cache_affinity_id": prompt_cache_affinity_id,
                "summary_adapter": summary_adapter,
                "summary_model_id": summary_model_id,
                "storage": storage,
                "summary_model": getattr(settings, "summary_model", None),
                "instruction": instruction,
                "minimum_reclaim_tokens": minimum_reclaim_tokens,
                "request_messages": [
                    dict(message) for message in kwargs.get("request_messages") or []
                ],
                "active_tools": [dict(tool) for tool in kwargs.get("active_tools") or []],
            }
        )
        if self._compact_error is not None:
            raise self._compact_error
        if self._checkpoint is None:
            raise AssertionError("StubCompactionService requires checkpoint for successful compact")
        return self._checkpoint


class RecordingReflection:
    def __init__(self, *, raise_on_notify: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._raise_on_notify = raise_on_notify

    def notify_run_end(self, run: Any, agent: Any, *, internal: bool, outcome: str) -> None:
        if self._raise_on_notify:
            raise RuntimeError("reflection exploded")
        self.calls.append(
            {
                "agent_id": run.agent_id,
                "session_id": run.session_id,
                "iteration_count": run.iteration_count,
                "agent": agent,
                "internal": internal,
                "outcome": outcome,
            }
        )
