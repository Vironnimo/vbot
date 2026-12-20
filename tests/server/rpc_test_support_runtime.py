"""Runtime and persistence doubles shared by server RPC tests."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

from core.activity import IDLE, FinishedWork, SessionActivityCallback, SessionActivityState
from core.archive import ArchiveService, ArchiveServices
from core.automation import (
    AutomationReferences,
    LearningChanges,
    ReflectionService,
    TriggerService,
)
from core.automation.cron import TERMINAL_CRON_JOB_STATUSES
from core.chat import (
    ChatMessage,
    ChatSessionManager,
    CommandDispatcher,
)
from core.computers import ComputerRegistry
from core.database import SnapshotBarrier
from core.extensions.services import ExtensionServiceCatalog
from core.memory import MemoryService
from core.permissions import BUILTIN_PERMISSION_PROFILES
from core.providers._wire_profile_files import WireProfileFile
from core.providers.accounts import (
    DEFAULT_ACCOUNT_ID,
    ConnectionRef,
    ProviderAccount,
    account_id_from_credential_key,
    derive_credential_key,
    split_connection_id,
)
from core.providers.reasoning import DEFAULT_REASONING_REPLAY_POLICY, ReasoningReplayPolicy
from core.providers.runtime import ProviderRuntime
from core.providers.usage import ProviderUsageService
from core.providers.wire_observations import ObservedFacts, WireObservations
from core.providers.wire_profile import ProfileStatus, Verification, WireProfile
from core.providers.wire_profiles import WireProfiles
from core.recall import IndexStatus
from core.runs import ChatRunManager
from core.runtime import AgentRenameOutcome, SettingsChangeEffects
from core.runtime._agent_rename import AgentRenameServices, rename_identity_agent
from core.runtime.runtime import Runtime
from core.sessions import SessionAddress
from core.skills import SkillAuthoringService
from core.skills.policy import SkillPolicyService
from core.storage import StorageManager
from core.tools import FileReadState, ToolRegistry
from core.tools.command_manager import CommandManager
from core.tools.file_state import FileRead
from core.tools.portal_registry import PortalRegistry
from core.utils.errors import ConfigError
from core.utils.version import BuildIdentity
from server.events import ServerEventBus
from server.file_delivery import FileDelivery
from tests.core.chat.chat_loop_support import build_chat_loop
from tests.core.providers.adapter_test_support import AdapterHookDefaults
from tests.server.rpc_test_support_common import (
    StubAgent,
    StubAgentResolver,
    StubAgents,
    StubModels,
    StubProjects,
    StubProviders,
)
from tests.session_store_support import prepare_session_store

JsonObject = dict[str, Any]


class StubPrompts:
    vbot_root = Path("app")

    def __init__(self, tools: ToolRegistry) -> None:
        self._tools = tools

    def validate_scope(self, scope: object = None) -> Any:
        # The preview handler validates an explicit scope through the manager; mirror
        # the real PromptScope shape the handler reads (``type`` / ``agent_id``).
        if isinstance(scope, dict) and scope.get("type") == "agent":
            return SimpleNamespace(type="agent", agent_id=scope.get("agent_id"))
        return SimpleNamespace(type="default", agent_id=None)

    def build_system_prompt(
        self,
        agent: StubAgent,
        scope: object = None,
        *,
        agent_body: str = "",
        project_context: object = None,
        working_project_context: str | None = None,
        ssh_directory: Any = None,
        soul_context: str | None = None,
        memory_files_context: str | None = None,
        agent_project_id: str | None = None,
        subagent_session: bool = False,
        skill_registry: object = None,
        skill_catalog: object = None,
        read_paths: list[FileRead] | None = None,
        effective_tool_definitions: object = None,
        on_demand_tools: object = None,
        tool_groups: Collection[str] = (),
        session_tool_grants: object = (),
        pinned_blocks: object = None,
        workspace_includes: object = None,
        pinned_block_order: Sequence[str] = (),
        request_block_definitions: object = (),
        block_details: list[JsonObject] | None = None,
        thinking_effort: str | None = None,
        model_direct_inputs: str = "",
    ) -> str:
        del agent_project_id, pinned_blocks, request_block_definitions, on_demand_tools, tool_groups
        del thinking_effort, pinned_block_order, model_direct_inputs
        if getattr(scope, "type", None) == "agent":
            scope_agent_id = getattr(scope, "agent_id", None)
            return f"Custom system for {scope_agent_id}"
        if scope is None and agent.custom_system_prompt_enabled:
            base = f"Effective custom system for {agent.id}"
        else:
            base = f"System for {agent.id}"
        # Echo the two project-preview inputs so wiring tests can assert they
        # reached the builder; both empty for an identity preview, leaving the
        # identity-path output byte-identical.
        extras = []
        if agent_body:
            extras.append(f"body={agent_body}")
        if project_context is not None:
            extras.append(f"project_cwd={getattr(project_context, 'cwd', '')}")
        if working_project_context is not None:
            extras.append(f"working_project={working_project_context}")
        return " ".join([base, *extras])

    def render_working_project_context(
        self,
        _agent: StubAgent,
        project_context: object,
        *,
        on_read: object = None,
    ) -> str:
        del on_read
        return str(getattr(project_context, "project_id", ""))

    def render_dynamic_blocks(self, _agent: StubAgent, **_options: object) -> dict[str, Any]:
        return {}

    def render_soul(self, _agent: StubAgent, *, on_read: object = None) -> str:
        return ""

    def render_memory_files(
        self, _agent: StubAgent, *, project_context: object = None, on_read: object = None
    ) -> str:
        return ""

    def render_skill_catalog(self, _agent: StubAgent, skill_registry: object = None) -> Any:
        from core.prompts import PinnedSkillCatalog

        return PinnedSkillCatalog(catalog_text="")

    def provider_tool_definitions(
        self,
        _agent: StubAgent,
        *,
        skill_registry: object = None,
        skill_catalog: object = None,
        session_tool_grants: tuple[str, ...] = (),
        ready_only: bool = True,
    ) -> list[JsonObject]:
        assert _agent.tool_access is not None
        return self._tools.provider_definitions(
            ["*"] if _agent.tool_access.mode == "all" else list(_agent.tool_access.allowed),
            session_grants=session_tool_grants,
            ready_only=ready_only,
        )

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
    # Read where a restricted Run lists the folders of its allowed Skills.
    path: Path = Path("SKILL.md")
    package_ref: Any = None


class StubSkills:
    def __init__(self) -> None:
        self._skills = [
            StubSkill("debugging", "Debug failures."),
            StubSkill("warned", "Loads with warnings."),
        ]
        self._warnings = {"debugging": [], "warned": ["Name does not match directory."]}
        self._invalid = [
            SimpleNamespace(
                name="broken",
                path=Path("/skills/broken/SKILL.md"),
                valid=False,
                warnings=["missing description"],
                loadable=False,
            )
        ]

    # The Agent's own Skills in a scoped registry.
    always_allowed = frozenset({"debugging"})

    def list_all(self) -> list[StubSkill]:
        return list(self._skills)

    def get(self, name: str) -> StubSkill:
        return next(skill for skill in self._skills if skill.name == name)

    def is_allowed(self, name: str, allowed_skills: Sequence[str] | None) -> bool:
        return any(skill.name == name for skill in self._skills) and (
            name in self.always_allowed
            or allowed_skills is None
            or "*" in allowed_skills
            or name in allowed_skills
        )

    def filter_allowed(self, allowed_skills: list[str]) -> list[StubSkill]:
        return [
            skill
            for skill in self.list_all()
            if "*" in allowed_skills or skill.name in allowed_skills
        ]

    def warnings_for(self, name: str) -> list[str]:
        return list(self._warnings[name])

    def availability_for(self, _name: str) -> Any:
        return SimpleNamespace(state="available", missing=(), optional_missing=())

    def invalid_diagnostics(self) -> list[Any]:
        return list(self._invalid)


class ReloadableStubRuntimeSkills:
    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def list_all(self) -> list[StubSkill]:
        return [
            StubSkill(name, f"{name} skill.")
            for name in self._runtime.storage.load_skill_directory_settings()
        ]

    def filter_allowed(self, allowed_skills: list[str]) -> list[StubSkill]:
        return [
            skill
            for skill in self.list_all()
            if "*" in allowed_skills or skill.name in allowed_skills
        ]

    def warnings_for(self, _name: str) -> list[str]:
        return []

    def availability_for(self, _name: str) -> Any:
        return SimpleNamespace(state="available", missing=(), optional_missing=())

    def invalid_diagnostics(self) -> list[Any]:
        return []


class StubAdapter(AdapterHookDefaults):
    def __init__(
        self,
        responses: list[JsonObject] | None = None,
        *,
        stream_deltas: list[Any] | None = None,
        block: bool = False,
    ) -> None:
        """Answer ``send`` from ``responses`` and ``stream`` from ``stream_deltas``.

        ``stream_deltas`` is one delta list replayed for every stream, or one delta
        list per stream request. Without ``stream_deltas``, ``stream`` streams the
        ``send`` responses (recorded in ``requests``).
        """

        self._responses = responses or []
        self._stream_deltas: list[Any] | None = stream_deltas
        self._block = block
        self.request_started = asyncio.Event()
        self.release = asyncio.Event()
        self.requests: list[JsonObject] = []
        self.stream_requests: list[JsonObject] = []

    async def send(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> JsonObject:
        self.requests.append(
            {"messages": deepcopy(messages), "model_id": model_id, "kwargs": deepcopy(kwargs)}
        )
        self.request_started.set()
        if self._block:
            await self.release.wait()
        if not self._responses:
            return {"content": "OK", "tool_calls": None}
        return self._responses.pop(0)

    def normalize_response(
        self, response: JsonObject, *, model_id: str | None = None
    ) -> JsonObject:
        return response

    def reasoning_replay_policy(self, _model_id: str) -> ReasoningReplayPolicy:
        return DEFAULT_REASONING_REPLAY_POLICY

    def wire_media_support(self, _model_id: str) -> frozenset[str]:
        return frozenset()

    @override
    async def stream(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> Any:
        if self._stream_deltas is None:
            async for delta in super().stream(messages, model_id=model_id, **kwargs):
                yield delta
            return
        self.stream_requests.append(
            {"messages": deepcopy(messages), "model_id": model_id, "kwargs": deepcopy(kwargs)}
        )
        self.request_started.set()
        if self._block:
            await self.release.wait()
        deltas = self._next_stream_deltas()
        for delta in deltas:
            yield deepcopy(delta)

    def _next_stream_deltas(self) -> list[JsonObject]:
        assert self._stream_deltas is not None
        if self._stream_deltas and isinstance(self._stream_deltas[0], list):
            return cast(list[JsonObject], self._stream_deltas.pop(0))
        return cast(list[JsonObject], self._stream_deltas)


def _unsubscribe() -> None:
    return None


class RecordingCompactionService:
    def __init__(self) -> None:
        self.calls = 0

    async def compact(self, *args: Any, **kwargs: Any) -> ChatMessage:
        self.calls += 1
        context_tokens_before = kwargs.get("context_tokens_before")
        return ChatMessage.compaction_checkpoint(
            summary="Compacted context",
            projection=[ChatMessage.user("tail")],
            compacted_token_count=1,
            context_tokens_before=context_tokens_before,
            context_tokens_after=1_234 if context_tokens_before is not None else None,
        )


class StubScratchAreas:
    """RPC fixtures do not allocate scratch files; archive cleanup has nothing to remove."""

    async def roots_for_archive(self, addresses: Sequence[SessionAddress]) -> tuple[str, ...]:
        return ()

    async def remove_areas(self, root_ids: Sequence[str]) -> None:
        pass


class StubTerminalManager:
    async def close_scope(self, _owner: Any) -> None:
        return None

    async def close_agent_scope(self, _agent_id: str, _project_id: str | None) -> None:
        return None

    async def close_project_scope(self, _project_id: str) -> None:
        return None

    async def transfer_scope(self, _source: Any, _target: Any) -> int:
        return 0

    async def transfer_agent_scope(self, _agent_id: str, _new_agent_id: str) -> int:
        return 0

    def add_changed_callback(self, _callback: Callable[[str], None]) -> Callable[[], None]:
        return _unsubscribe


class StubJobService:
    """Cron or Bootstrap service double listing ``jobs``."""

    def __init__(self, jobs: Sequence[Any] = ()) -> None:
        self.jobs: list[Any] = list(jobs)

    def list_jobs(self) -> list[Any]:
        return list(self.jobs)

    def reference_jobs(self) -> list[Any]:
        return self.list_jobs()

    def can_fire(self, job: Any) -> bool:
        """Whether a cron job can start another Run: it is not finished history."""
        return job.status not in TERMINAL_CRON_JOB_STATUSES

    def references_project(self, job: Any, project_id: str) -> bool:
        return (
            job.project_id == project_id or getattr(job, "working_project_id", None) == project_id
        )

    def add_changed_callback(self, _callback: Callable[[], None]) -> Callable[[], None]:
        return _unsubscribe

    def add_failure_alert_callback(self, _callback: Callable[[Any], None]) -> Callable[[], None]:
        return _unsubscribe

    def bind_webhook_url(self, _base_url: str, _reach: str) -> None:
        """Cron's webhook address; the stub has no webhook jobs."""

    async def receive_webhook(self, _job_id: str, _headers: Any, _body: bytes) -> str:
        return "refused"

    def retarget_notifications(self, _agent_id: str, _new_agent_id: str) -> tuple[str, ...]:
        return ()

    async def retarget_notifications_async(
        self, _agent_id: str, _new_agent_id: str
    ) -> tuple[str, ...]:
        return ()


class StubChannelService:
    """Channel service double that holds no Channels."""

    def __init__(self) -> None:
        self.owed_reply_route_lock = asyncio.Lock()

    def setup_activities(self) -> list[Any]:
        return []

    def list_channels(self) -> list[Any]:
        return []

    async def list_channels_async(self) -> list[Any]:
        return []

    async def retarget_agent_async(self, _agent_id: str, _new_agent_id: str) -> tuple[str, ...]:
        return ()

    async def owed_reply_keys_moving_with_agent(
        self, _agent_id: str
    ) -> tuple[tuple[str, str], ...]:
        return ()

    async def retarget_agent_routes_async(
        self, _agent_id: str, _new_agent_id: str, keys: Sequence[tuple[str, str]]
    ) -> None:
        assert not keys


class StubCalendarService:
    """Calendar double without events."""

    def list_events(self) -> list[Any]:
        return []

    def add_changed_callback(self, _callback: Callable[[], None]) -> Callable[[], None]:
        return _unsubscribe


class StubStatisticsIndex:
    """Statistics index double: the startup warmup finds nothing to reconcile."""

    async def run_async(
        self, _function: Callable[..., Any], /, *_args: Any, **_kwargs: Any
    ) -> None:
        return None


class StubRecall:
    """Recall integration double: a fixed index status and recorded calls."""

    def __init__(self) -> None:
        self.status = IndexStatus(semantic_enabled=False, state="disabled")
        self.listeners: list[Callable[[IndexStatus], None]] = []
        self.rebuilds = 0
        self.binding_changes = 0
        self.removed_agents: list[str] = []
        self.removed_sessions: list[tuple[str | None, str, str]] = []

    async def index_status(self) -> IndexStatus:
        return self.status

    async def rebuild_index(self) -> IndexStatus:
        self.rebuilds += 1
        return self.status

    def add_index_status_listener(
        self, listener: Callable[[IndexStatus], None]
    ) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def embedding_binding_changed(self) -> None:
        self.binding_changes += 1

    async def remove_agent_from_recall(self, agent_id: str, project_id: str | None = None) -> None:
        self.removed_agents.append(agent_id)


class StubSessionActivity:
    """Session activity the test sets; ``publish`` announces a change like ``SessionActivity``."""

    def __init__(self) -> None:
        self.states: dict[SessionAddress, SessionActivityState] = {}
        self._callbacks: list[SessionActivityCallback] = []

    def state(self, address: SessionAddress) -> SessionActivityState:
        return self.states.get(address, IDLE)

    def snapshot(self) -> list[tuple[SessionAddress, SessionActivityState]]:
        return list(self.states.items())

    def add_changed_callback(self, callback: SessionActivityCallback) -> Callable[[], None]:
        self._callbacks.append(callback)
        return lambda: self._callbacks.remove(callback)

    def publish(
        self,
        address: SessionAddress,
        state: SessionActivityState,
        finished: FinishedWork | None = None,
    ) -> None:
        if state.state == "idle":
            self.states.pop(address, None)
        else:
            self.states[address] = state
        for callback in list(self._callbacks):
            callback(address, state, finished)


def provider_runtime_for(runtime: Any) -> ProviderRuntime:
    """Use the real Provider owner behind RPC doubles, with their replaceable inputs."""
    dependencies: dict[str, Any] = {
        "providers": runtime.providers,
        "models": runtime.models,
        "credentials": runtime.provider_credentials,
        "token_store": getattr(runtime, "token_store", None),
        "storage": runtime.storage,
        "logger": logging.getLogger("vbot.providers.runtime"),
    }
    owner = getattr(runtime, "_provider_runtime", None)
    if owner is None:
        owner = ProviderRuntime(**dependencies, resources_path=runtime.storage.resources_dir)
        runtime._provider_runtime = owner
    else:
        owner.rebind(**dependencies)
    owner._wire_profiles.replace_files(runtime.wire_profile_files())
    if hasattr(runtime, "model_catalog_changed_callbacks"):
        owner._catalog_changed_callbacks = runtime.model_catalog_changed_callbacks
    if hasattr(runtime, "external_status_changed_callbacks"):
        owner._external_status_changed_callbacks = runtime.external_status_changed_callbacks
    if hasattr(runtime, "maybe_refresh_local_catalogs"):
        cast(Any, owner).maybe_refresh_local_catalogs = runtime.maybe_refresh_local_catalogs
    if hasattr(runtime, "get_connection_token_extra"):
        cast(Any, owner).get_connection_token_extra = runtime.get_connection_token_extra
    return cast(ProviderRuntime, owner)


class StubRuntime:
    def __init__(
        self, tmp_path: Path, adapter: StubAdapter, *, initial_agent: StubAgent | None = None
    ) -> None:
        self._started = True
        self._startup_id = "stub-startup"
        self._provider_runtime: ProviderRuntime | None = None
        # Connection ids the stub's credential resolver reports as disabled.
        self.disabled_connections: set[str] = set()
        self.storage = StorageManager(tmp_path)
        self.build = BuildIdentity("0.4.4", "a" * 40, branch="main")
        self.agents = StubAgents(
            initial_agent
            if initial_agent is not None
            # Like the user's first Agent, the test Agent has full access.
            else StubAgent(
                id="coder",
                allowed_tools=["*"],
                permission_rules=BUILTIN_PERMISSION_PROFILES["full_access"],
            ),
            defaults_provider=lambda: self.storage.load_defaults().get("agent", {}),
        )
        self.memory = MemoryService(history_root=self.storage.layout.agents)
        self.skill_authoring = SkillAuthoringService()
        self.skill_policy = SkillPolicyService(self.storage)
        self.learning_changes = LearningChanges(
            memory=self.memory,
            skills=self.skill_authoring,
            skill_home=lambda agent_id: self.storage.layout.agents / agent_id / "skills",
            run_active=lambda run_id: self.chat_run_manager.is_running(run_id),
        )
        self.projects = StubProjects()
        prepare_session_store(tmp_path)
        # Search and data-store RPC tests open their own indexed Session stores.
        self.chat_sessions = ChatSessionManager(tmp_path, maintain_search=False)
        self.snapshot_barrier = SnapshotBarrier()
        self.agent_resolver = StubAgentResolver(
            self.agents, sessions=self.chat_sessions, projects=self.projects
        )
        self.file_read_state = FileReadState()
        self.tools = ToolRegistry()
        self.system_prompts = StubPrompts(self.tools)
        self.skills: Any = StubSkills()
        self.models: Any = StubModels()
        self.providers = StubProviders()
        self.provider_usage = ProviderUsageService(cast(Any, self))
        self.adapter = adapter
        # Real wire profile resolution over no files; tests add files with
        # ``wire_profiles.replace_files`` and learned facts on ``wire_observations``.
        self.wire_observations = WireObservations(None, save_delay=None)
        self.wire_profiles = WireProfiles(
            files={},
            protocol_support=lambda _provider_id: None,
            model_resolver=self._wire_profile_model,
            report=lambda _issue: None,
            observations=self.wire_observations,
        )
        self.chat_runs: ChatRunManager | None = None
        self.extensions: Any = None
        self.extension_services = ExtensionServiceCatalog()
        self.terminal_manager = StubTerminalManager()
        self.computers = ComputerRegistry()
        self.portals = PortalRegistry()
        self.command_manager = CommandManager()
        self.cron_service: Any = StubJobService()
        self.bootstrap_service: Any = StubJobService()
        self.calendar_service: Any = StubCalendarService()
        self.automation_references = AutomationReferences(
            cron=cast(Any, self.cron_service),
        )
        self.channel_service: Any = StubChannelService()
        self.subagents: Any = SimpleNamespace(references_identity_agent=lambda _agent_id: False)
        self.speech: Any = SimpleNamespace(
            preload_configured=lambda task_types=(): None, local_activities=list
        )
        self.embeddings: Any = SimpleNamespace(local_activities=list)
        self.statistics_index: Any = StubStatisticsIndex()
        self.usage_recorder: Any = None
        self.trigger_service: Any = None
        self.session_activity = StubSessionActivity()
        self.recall_reload_count = 0
        self.recall: Any = StubRecall()
        self.extension_reload_count = 0
        self.skill_changed_callbacks: list[Callable[[], None]] = []
        self.model_catalog_changed_callbacks: list[Callable[[], None]] = []
        self.external_status_changed_callbacks: list[Callable[[], None]] = []
        self.extension_disabled_changes: list[set[str]] = []
        self.chat_loop = build_chat_loop(cast(Any, self))
        self.command_dispatcher = CommandDispatcher(
            self.chat_run_manager,
            agent_resolver=cast(Any, self.agent_resolver),
            sessions=self.chat_sessions,
            models=cast(Any, self.models),
            projects=cast(Any, self.projects),
            agents=cast(Any, self.agents),
            storage=cast(Any, self.storage),
            terminal_manager=cast(Any, self.terminal_manager),
            command_manager=self.command_manager,
            automation_references=self.automation_references,
        )

    @property
    def chat_run_manager(self) -> ChatRunManager:
        if self.chat_runs is None:
            self.chat_runs = ChatRunManager(persistence=self.chat_sessions)
        return self.chat_runs

    async def rename_agent(self, agent_id: str, new_agent_id: str) -> AgentRenameOutcome:
        return await rename_identity_agent(self._rename_services(), agent_id, new_agent_id)

    @property
    def archive(self) -> ArchiveService:
        """The real archive service over these doubles, built per use so a test can swap a store."""
        return ArchiveService(
            ArchiveServices(
                data_dir=self.storage.data_dir,
                sessions=self.chat_sessions,
                agents=cast(Any, self.agents),
                projects=cast(Any, self.projects),
                agent_resolver=cast(Any, self.agent_resolver),
                runs=self.chat_run_manager,
                automation=self.automation_references,
                terminals=cast(Any, self.terminal_manager),
                commands=self.command_manager,
                scratch_areas=cast(Any, StubScratchAreas()),
                snapshot_barrier=self.snapshot_barrier,
                agent_references=self.agent_references,
                import_usage=lambda: None,
                remove_agent_from_recall=self.recall.remove_agent_from_recall,
                remove_session_from_recall=self.remove_session_from_recall,
                invalidate_agent_skills=self.invalidate_agent_skills,
                invalidate_project=lambda _project_id: None,
            )
        )

    async def remove_session_from_recall(
        self, agent_id: str, session_id: str, project_id: str | None
    ) -> None:
        self.recall.removed_sessions.append((project_id, agent_id, session_id))

    async def agent_references(self, agent_id: str) -> tuple[str, ...]:
        references = [
            f"channel:{channel.id}"
            for channel in await self.channel_service.list_channels_async()
            if channel.references_agent(agent_id)
        ]
        references.extend(
            reference.label for reference in self.automation_references.agent_references(agent_id)
        )
        return tuple(sorted(references))

    def _rename_services(self) -> AgentRenameServices:
        return AgentRenameServices(
            agents=cast(Any, self.agents),
            sessions=self.chat_sessions,
            channels=cast(Any, self.channel_service),
            cron=cast(Any, self.cron_service),
            snapshot_barrier=self.snapshot_barrier,
            terminals=cast(Any, self.terminal_manager),
            commands=self.command_manager,
            portals=None,
            skill_policy=self.skill_policy,
        )

    def skills_for(self, _project_id: str | None = None, _agent_id: str | None = None) -> Any:
        return self.skills

    def invalidate_agent_skills(self, _agent_id: str | None = None) -> None:
        return None

    def project_skill_names(self, _project_id: str | None = None) -> frozenset[str]:
        return frozenset()

    def add_skill_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        self.skill_changed_callbacks.append(callback)
        return lambda: self.skill_changed_callbacks.remove(callback)

    def add_model_catalog_changed_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        self.model_catalog_changed_callbacks.append(callback)
        return lambda: self.model_catalog_changed_callbacks.remove(callback)

    def add_external_status_changed_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        self.external_status_changed_callbacks.append(callback)
        return lambda: self.external_status_changed_callbacks.remove(callback)

    def start_background(self) -> None:
        pass

    def start(self, *, defer_background: bool = False) -> None:
        return None

    async def start_async(self, *, defer_background: bool = False) -> None:
        self.start(defer_background=defer_background)

    def activate_bootstrap(self) -> None:
        return None

    def set_server_port(
        self,
        _port: int,
        *,
        listen_host: str,
        own_hosts: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        return None

    def set_extension_change_publisher(
        self, publisher: Callable[[str, str, Sequence[str], int], None] | None
    ) -> None:
        self._extension_change_publisher = publisher

    def set_extension_notification_publisher(
        self, publisher: Callable[[JsonObject], None] | None
    ) -> None:
        self._extension_notification_publisher = publisher

    def set_new_tools_publisher(self, publisher: Callable[[], None] | None) -> None:
        self._new_tools_publisher = publisher

    async def maybe_refresh_local_catalogs(self, *, force: bool = False) -> None:
        return None

    def local_context_windows(self) -> Mapping[str, Any]:
        return cast(Mapping[str, Any], self.storage.load_local_models_settings()["context_windows"])

    def stop(self) -> None:
        return None

    def get_adapter(self, connection: ConnectionRef) -> StubAdapter:
        return self.adapter

    async def suggest_agent_description(
        self, agent_id: str, *, expected_incarnation: str | None = None
    ) -> str:
        return await Runtime.suggest_agent_description(
            cast(Any, self), agent_id, expected_incarnation=expected_incarnation
        )

    def _wire_profile_model(self, provider_id: str, model_id: str) -> Any:
        try:
            return self.models.get(provider_id, model_id)
        except KeyError:
            return None

    def wire_profile(self, provider_id: str, connection_id: str, model_id: str) -> WireProfile:
        return self.wire_profiles.resolve(provider_id, connection_id, model_id)

    def wire_status(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> tuple[ProfileStatus, Verification | None]:
        return self.wire_profiles.status(provider_id, connection_id, model_id)

    def forget_wire_facts(
        self, provider_id: str, connection_id: str | None = None, model_id: str | None = None
    ) -> int:
        return self.wire_observations.forget(provider_id, connection_id, model_id)

    def wire_profile_files(self) -> Mapping[str, WireProfileFile]:
        return self.wire_profiles.files

    def learned_wire_facts(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> ObservedFacts:
        return self.wire_observations.facts_for(provider_id, connection_id, model_id)

    def _provider_operations(self) -> ProviderRuntime:
        return provider_runtime_for(self)

    model_database_refresh = Runtime.model_database_refresh
    refresh_model_database = Runtime.refresh_model_database
    provider_discovery_credential = Runtime.provider_discovery_credential
    start_auto_catalog_refresh = Runtime.start_auto_catalog_refresh
    start_account_catalog_refresh = Runtime.start_account_catalog_refresh
    start_external_catalog_refresh = Runtime.start_external_catalog_refresh
    start_installation_catalog_restore = Runtime.start_installation_catalog_restore
    shutdown_catalog_refreshes = Runtime.shutdown_catalog_refreshes

    def has_provider_credentials(self, provider_id: str) -> bool:
        provider = cast(Any, self.providers.get(provider_id))
        return any(
            bool(self._credential_value(connection.auth.credential_key))
            for connection in provider.connections
        )

    def resolve_environment_credential(self, key: str) -> str:
        return self._credential_value(key)

    def environment_credential_source(self, key: str) -> str | None:
        if key in os.environ:
            return "process_environment"
        if key in self.storage.load_environment():
            return "data_dir"
        return None

    def _credential_value(self, key: str) -> str:
        if key in os.environ:
            return os.environ[key]
        return self.storage.load_environment().get(key, "")

    def _connection(self, provider_id: str, local_connection_id: str) -> Any:
        provider = cast(Any, self.providers.get(provider_id))
        return next(
            connection
            for connection in provider.connections
            if connection.id == local_connection_id
        )

    @property
    def provider_credentials(self) -> Any:
        runtime = self

        class CredentialResolver:
            def snapshot_connection_settings(
                self, overrides: Mapping[str, bool] | None = None
            ) -> CredentialResolver:
                return self

            def list_accounts(
                self, provider_id: str, local_connection_id: str
            ) -> list[ProviderAccount]:
                connection = runtime._connection(provider_id, local_connection_id)
                if getattr(connection, "oauth", None) is not None:
                    return []
                base_key = connection.auth.credential_key
                accounts: dict[str, ProviderAccount] = {}
                sources: list[tuple[str, dict[str, str]]] = [
                    ("process_env", dict(os.environ)),
                    ("data_dir", runtime.storage.load_environment()),
                ]
                for source, mapping in sources:
                    for env_key, value in mapping.items():
                        account_id = account_id_from_credential_key(base_key, env_key)
                        if account_id is None or account_id in accounts:
                            continue
                        accounts[account_id] = ProviderAccount(
                            id=account_id,
                            usable=bool(value),
                            source=source,
                            credential_key=derive_credential_key(base_key, account_id),
                        )
                return sorted(
                    accounts.values(),
                    key=lambda account: (account.id != DEFAULT_ACCOUNT_ID, account.id),
                )

            def has_credentials(self, provider_id: str, connection_id: str | None = None) -> bool:
                if connection_id is None:
                    return runtime.has_provider_credentials(provider_id)
                local_id, account_id = split_connection_id(provider_id, connection_id)
                accounts = self.list_accounts(provider_id, local_id)
                if account_id is None:
                    return any(account.usable for account in accounts)
                return any(account.id == account_id and account.usable for account in accounts)

            def is_connection_enabled(
                self, provider_id: str, connection_id: str | None = None
            ) -> bool:
                return connection_id not in runtime.disabled_connections

            def is_usable(self, provider_id: str, connection_id: str | None = None) -> bool:
                return self.is_connection_enabled(
                    provider_id, connection_id
                ) and self.has_credentials(provider_id, connection_id)

            def resolve_account_id(
                self,
                provider_id: str,
                local_connection_id: str,
                account_id: str | None = None,
            ) -> str:
                accounts = self.list_accounts(provider_id, local_connection_id)
                if account_id is not None:
                    if any(account.id == account_id and account.usable for account in accounts):
                        return account_id
                    raise ConfigError(f"Provider account not usable: {account_id}")
                for account in accounts:
                    if account.usable:
                        return account.id
                # This lightweight runtime can inject a fake adapter without a
                # backing environment credential; keep that legacy test seam on
                # the implicit default account.
                return DEFAULT_ACCOUNT_ID

            def get_credentials(self, provider_id: str, connection_id: str | None = None) -> str:
                provider = cast(Any, runtime.providers.get(provider_id))
                if connection_id is None:
                    for connection in provider.connections:
                        credential = runtime._credential_value(connection.auth.credential_key)
                        if credential:
                            return credential
                    raise ConfigError(
                        f"Provider credentials not found for provider '{provider_id}'"
                    )
                local_id, account_id = split_connection_id(provider_id, connection_id)
                accounts = self.list_accounts(provider_id, local_id)
                if account_id is not None:
                    accounts = [account for account in accounts if account.id == account_id]
                for account in accounts:
                    if account.usable:
                        return runtime._credential_value(account.credential_key)
                raise ConfigError(f"Provider credentials not found for provider '{provider_id}'")

        return CredentialResolver()

    def _ensure_started(self) -> None:
        pass

    async def apply_settings_change(
        self,
        previous: Mapping[str, Any],
        current: Mapping[str, Any],
        *,
        refresh_sections: Collection[str] = (),
    ) -> SettingsChangeEffects:
        return await Runtime.apply_settings_change(
            cast(Runtime, self), previous, current, refresh_sections=refresh_sections
        )

    def reload_keep_awake(self, settings: Mapping[str, Any] | None = None) -> None:
        pass

    def reload_timezone(self, settings: Mapping[str, Any] | None = None) -> None:
        pass

    def reload_skills(self) -> None:
        self.skills = ReloadableStubRuntimeSkills(self)

    async def reload_skills_async(self) -> None:
        self.reload_skills()

    def reload_recall_backend(self, settings: Mapping[str, Any] | None = None) -> None:
        self.recall_reload_count += 1

    async def reload_extensions(self) -> None:
        self.extension_reload_count += 1

    async def apply_extension_disabled_change(self, newly_disabled: set[str]) -> None:
        self.extension_disabled_changes.append(set(newly_disabled))

    def reload_environment_credentials(self) -> None:
        return None

    async def reload_environment_credentials_async(self) -> None:
        self.reload_environment_credentials()


def make_state(
    tmp_path: Path,
    adapter: StubAdapter,
    *,
    compaction_service: Any | None = None,
    initial_agent: StubAgent | None = None,
) -> SimpleNamespace:
    from core.runtime._setup import observe_setup

    runtime: Any = StubRuntime(tmp_path, adapter, initial_agent=initial_agent)
    observe_setup(runtime, actor="startup")
    chat_runs = ChatRunManager(persistence=runtime.chat_sessions)
    runtime.chat_runs = chat_runs
    chat_loop = build_chat_loop(runtime, compaction_service=compaction_service)
    runtime.chat_loop = chat_loop
    runtime.trigger_service = TriggerService(chat_loop, chat_runs, cast(Any, runtime))
    runtime.reflection = ReflectionService(cast(Any, runtime))
    return SimpleNamespace(
        runtime=runtime,
        chat_runs=chat_runs,
        chat_loop=chat_loop,
        command_dispatcher=CommandDispatcher(
            chat_runs,
            agent_resolver=cast(Any, runtime.agent_resolver),
            sessions=runtime.chat_sessions,
            models=cast(Any, runtime.models),
            projects=cast(Any, runtime.projects),
            agents=cast(Any, runtime.agents),
            trigger_service=runtime.trigger_service,
            reflection_service=runtime.reflection,
            storage=cast(Any, runtime.storage),
        ),
        event_bus=ServerEventBus(),
        run_event_bridge_run_ids=OrderedDict(),
        file_delivery=FileDelivery(),
        agent_delete_lock=asyncio.Lock(),
        server_bind={"listen_host": "127.0.0.1", "listen_port": 8420, "port_source": "default"},
    )
