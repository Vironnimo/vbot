"""Chat Run input, resolved state, and context preparation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from functools import partial
from pathlib import Path
from sys import getsizeof
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.chat._effort_epoch import EffortState, thinking_effort
from core.chat._message_history import effective_compaction_messages
from core.chat._prompt_block_epoch import PromptBlockPin
from core.chat._quick_chat import FrameSource
from core.chat._run_permissions import (
    PermissionInputs,
    RunPermissions,
    live_run_permission_boundary,
    permitted_project_context,
    require_ssh_prompt_access,
)
from core.chat._step_outcomes import _ToolProgress
from core.chat._stream_draft import StreamDraft
from core.chat._tool_epoch import LiveToolCatalog, ToolChange, ToolEpochView
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import ContentBlock, MediaBlock, direct_inputs_suffix
from core.chat.errors import ChatError
from core.chat.events import _close_adapter
from core.chat.messages import (
    ChatMessage,
    InputOrigin,
    JsonObject,
    MessageSender,
    ReplySurface,
)
from core.chat.model_resolution import parse_model_with_connection
from core.chat.recovery import RecoveryBudget
from core.chat.usage import (
    RequestContextUsage,
    add_session_turn_usage,
    aggregate_session_usage,
)
from core.chat.wire_shaping import (
    RequestImageBudget,
    notes_missing_from_request,
    request_tail_notes,
)
from core.computers import normalize_execution
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory
from core.extensions._declarations import SessionCapabilityExpiredError
from core.json_documents import documents_written
from core.permissions import PermissionBoundary
from core.projects import (
    AgentOverrides,
    FolderInstructions,
    ProjectError,
    resolve_prompt_project,
    resolve_skill_scope,
    runtime_agent_body,
)
from core.projects._ssh_repository import SshSourceReads, ssh_source_resolution
from core.projects.instructions import SshFolderInstructions
from core.prompts import PinnedSkillCatalog, ProjectPromptContext
from core.prompts.pinned_context import (
    PINNED_AGENT_BODY_SLOT,
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_MEMORY_FILES_SLOT,
    PINNED_SKILL_CATALOG_SLOT,
    PINNED_SOUL_CONTEXT_SLOT,
    PINNED_WORKING_PROJECT_CONTEXT_SLOT,
    TextPin,
    memory_files_pin,
    pins_agent_body,
    skill_catalog_pin,
    soul_pin,
    stamp_prompt_files_read,
    working_project_pin,
)
from core.providers.accounts import ConnectionRef, split_connection_id
from core.providers.adapter import ChatTransportPreparer, TerminalOutcome
from core.providers.reasoning import (
    DEFAULT_REASONING_REPLAY_POLICY,
    ReasoningReplayPolicy,
)
from core.runs import Run, RunKind, RunStatus
from core.secrets.agent_secrets import EMPTY_MASKER
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SESSION_GOAL_OPEN_STATUSES,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    ChatSession,
    PromptEpoch,
    PromptPinCandidate,
    PromptStateSnapshot,
    SeenSkillsUpdate,
    SessionAddress,
    SessionReadBatch,
    SessionReadCursor,
    TemporarySessionBinding,
    ToolResultFacts,
    editable_session_message_index,
    latest_project_tool_context_id,
)
from core.tools import ToolContract
from core.tools.file_state import FileRead
from core.tools.update_plan import SessionPlans, StoredPlan
from core.usage import CacheProbe, classify_chat_origin
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.ssh_authority import (
    captured_ssh_target,
    intersect_ssh_authority,
    require_ssh_work,
    ssh_work_allowed,
    ssh_work_authority,
    ssh_work_scope,
)

if TYPE_CHECKING:
    from core.attachments.images import ImageResolution
    from core.chat._context_commands import ContextCommandRunner
    from core.chat._request_builder import RequestBuilder
    from core.chat._request_targets import _ChainRoute
    from core.extensions import ExtensionRegistry
    from core.models.models import ModelRegistry
    from core.projects import AgentResolver, Project, ProjectStore, RuntimeAgent
    from core.prompts import SystemPromptManager
    from core.providers.adapter import ProviderAdapter
    from core.providers.providers import ProviderRegistry
    from core.runs import ChatRunManager
    from core.runtime.interfaces import ProviderCredentialResolverProtocol
    from core.secrets.agent_secrets import AgentSecrets, SecretMasker
    from core.sessions import ChatSessionManager
    from core.skills.skills import SkillRegistry
    from core.storage import StorageManager
    from core.subagents._types import SubAgentState
    from core.tools.change_tracker import ChangeTracker
    from core.tools.command_manager import CommandManager
    from core.tools.file_state import FileReadState
    from core.tools.scratch_areas import ScratchAreas
    from core.tools.terminal_manager import TerminalManager
    from core.tools.tools import ToolRegistry
    from core.usage import ChatOrigin, UsageRecorder

_LOGGER = get_logger("chat")


@dataclass(frozen=True)
class RequestState:
    """One Provider request of a Run and the Tool state its Tool Calls dispatch with.

    ``tools`` is the request's Tool list; ``allowed_tool_names`` and
    ``tool_contracts`` follow ``tool_epoch``, the pinned Tools plus the Tool
    changes announced to the Model (``None`` only for a state assembled without
    a Session request build). ``prompt_blocks`` holds the dynamic block texts
    the System Prompt shows. ``tool_loads`` holds, per On-demand Tool the
    Model may load now, the ``loaded`` change a ``load_tools`` call records:
    its definition as the Run's primary route shows it (``None`` until a Tool
    catalog was measured for this state). ``effort`` holds the prompt epoch's
    pinned thinking effort, which the System Prompt shows, and the effort the
    requests use now (``None`` only without a Session request build).
    """

    messages: list[JsonObject]
    tools: list[JsonObject]
    allowed_tool_names: tuple[str, ...]
    session_tool_grants: tuple[str, ...]
    tool_contracts: Mapping[str, ToolContract] = field(default_factory=dict)
    tool_epoch: ToolEpochView | None = None
    prompt_blocks: PromptBlockPin | None = None
    tool_loads: Mapping[str, ToolChange] | None = None
    effort: EffortState | None = None
    # A Compaction projection owns this fresh budget until its checkpoint commits.
    image_budget: RequestImageBudget | None = None
    # Workspace includes in a projected prompt count as read only after commit.
    pending_prompt_reads: tuple[FileRead, ...] = ()
    model_shell_name: str | None = None

    # Measured for the first Tool pin, a Quick Chat image or the Scratch announcement.
    startup_catalog: tuple[int, bool, LiveToolCatalog] | None = None
    # Ready app names participate in search but never acquire a loadable schema.
    tool_groups: frozenset[str] = frozenset()

    @property
    def loadable_tools(self) -> dict[str, JsonObject]:
        """The definitions a ``load_tools`` call may return now, by registry name."""
        if self.tool_epoch is None or self.tool_loads is None:
            return {}
        entries: dict[str, JsonObject] = {}
        for name in self.tool_epoch.loadable_names:
            if name in self.tool_groups:
                entries[name] = {"name": name}
            elif (
                change := self.tool_loads.get(name)
            ) is not None and change.definition is not None:
                entries[name] = change.definition
        return entries

    @property
    def unloadable_tools(self) -> frozenset[str]:
        """The On-demand Tools the Model was told it can load that cannot be loaded now.

        They are not ready or not offered on the Run's primary route. Empty until
        a Tool catalog was measured for this state.
        """
        if self.tool_epoch is None or self.tool_loads is None:
            return frozenset()
        loadable = self.loadable_tools
        return frozenset(name for name in self.tool_epoch.loadable_names if name not in loadable)


_RequestState = RequestState


@dataclass(frozen=True)
class _AssistantStep:
    """One canonical Assistant message plus its Provider terminal meaning."""

    message: ChatMessage
    terminal_outcome: TerminalOutcome | None
    recovery: Literal["none", "continue", "interrupt"] = "none"
    recovery_note: str | None = None
    failure: Exception | None = None
    recovery_error: Exception | None = None


@dataclass(frozen=True)
class ChatLoopDependencies:
    """Explicit collaborators required by the Chat domain.

    Runtime owns construction of this contract. Chat owns its shape, so adding a
    Runtime service does not silently make that service available inside the
    Agentic Loop. Callbacks keep intentionally live reload seams and the
    bootstrap-late System Prompt manager explicit without reopening Runtime.
    """

    agent_resolver: AgentResolver
    projects: ProjectStore
    providers: ProviderRegistry
    models: ModelRegistry
    provider_credentials: ProviderCredentialResolverProtocol
    sessions: ChatSessionManager
    run_manager: ChatRunManager
    tools: ToolRegistry
    file_read_state: FileReadState
    change_tracker: ChangeTracker
    storage: StorageManager
    get_extension_registry: Callable[[], ExtensionRegistry | None]
    get_system_prompts: Callable[[], SystemPromptManager]
    local_date_reminder: Callable[[Sequence[ChatMessage]], str | None]
    get_adapter: Callable[[ConnectionRef], ProviderAdapter]
    resolve_skills: Callable[[str | None, str | None], SkillRegistry]
    refresh_skills: Callable[[str | None, str | None], SkillRegistry]
    get_local_context_windows: Callable[[], Mapping[str, Any]]
    image_understanding_available: Callable[[], Awaitable[bool]]
    deliver_background_completions: Callable[[Run, ChatSession], Awaitable[ChatMessage | None]]
    # The shell's commands; created after the Chat Loop.
    get_command_manager: Callable[[], CommandManager | None]
    usage_recorder: UsageRecorder | None = None
    scratch_areas: ScratchAreas | None = None
    # Agent Secrets: masking of results, input and requests.
    secrets: AgentSecrets | None = None
    # Runs the context commands a new Session starts with; created after the Chat Loop.
    # ``None`` (or a runner of ``None``) runs none.
    get_context_command_runner: Callable[[], ContextCommandRunner | None] | None = None

    # Called once an input changes a Sub-Agent's answer destination in history.
    subagent_reply_target_changed: Callable[[SessionAddress, str, str, str | None], None] | None = (
        None
    )
    # Called once a Run has persisted a message from another Session, whose
    # Session then receives the Run's final answer (``core/chat/_peer_replies.py``).
    peer_message_committed: Callable[[Run, MessageSender], None] | None = None
    # The vBot server's own port, which restricted Runs may not reach on loopback;
    # ``None`` outside a server.
    server_port: Callable[[], int | None] | None = None
    # Blocking: the further names and addresses that reach it on that port when it
    # listens beyond loopback (``BoundaryContext.own_hosts``).
    server_hosts: Callable[[], tuple[str, ...]] | None = None
    # Whether a Sub-Agent Session has a use for the ``subagent`` Tool (one at the
    # nesting limit has none); asked only for Sub-Agent Sessions. Blocking.
    # ``None`` offers the Tool to every Session whose Agent allows it.
    subagent_tool_usable: Callable[[SessionAddress], bool] | None = None
    subagent_ancestors: Callable[[SessionAddress], Awaitable[list[SessionAddress]]] | None = None
    # Whether background work (Sub-Agents, background commands, held results)
    # will still wake the Session by itself; created after the Chat Loop.
    # ``None`` counts nothing as pending.
    work_pending: Callable[[SessionAddress], Awaitable[bool]] | None = None
    # The plans Agents keep with ``update_plan``; ``None`` keeps none.
    plans: SessionPlans | None = None
    # Open interactive Terminals and descendant Sub-Agents for checkpoint active-work snapshots.
    get_terminal_manager: Callable[[], TerminalManager | None] | None = None
    list_subagents: Callable[[SessionAddress], Awaitable[list[SubAgentState]]] | None = None

    async def stored_plan(self, address: SessionAddress) -> StoredPlan | None:
        """The Session's open plan (``SessionPlans``), or ``None``."""
        return None if self.plans is None else await self.plans.get(address)

    async def background_work_pending(self, address: SessionAddress) -> bool:
        """Whether background work will still wake the Session; unreadable counts as pending."""
        if self.work_pending is None:
            return False
        try:
            return await self.work_pending(address)
        except Exception:
            # A plan reminder the Agent did not need costs more than one it misses.
            _LOGGER.warning(
                "Pending work unavailable; counted as pending (agent=%s session=%s)",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
            return True

    async def input_passed_only(self, address: SessionAddress) -> bool:
        return self.secrets is not None and isinstance(
            await self.sessions.metadata_value_async(address, SUBAGENT_PARENT_META_KEY), dict
        )

    def secret_masker_for(
        self, address: SessionAddress, *, passed_only: bool | None = None
    ) -> SecretMasker:
        """The receiving Session's view. Reading its parent when omitted is blocking."""
        if self.secrets is None:
            return EMPTY_MASKER
        if passed_only is None:
            passed_only = is_subagent_session(self.sessions, address)
        return self.secrets.masker_for(address, passed_only=passed_only)


def is_subagent_session(sessions: ChatSessionManager, address: SessionAddress) -> bool:
    """Return whether *address* is linked to a Parent Agent. Blocking."""
    return isinstance(sessions.metadata_value(address, SUBAGENT_PARENT_META_KEY), dict)


def withholds_subagent_tool(dependencies: ChatLoopDependencies, address: SessionAddress) -> bool:
    """Return whether the Sub-Agent Session at *address* is not offered ``subagent``. Blocking."""
    usable = dependencies.subagent_tool_usable
    return usable is not None and not usable(address)


def has_open_goal(sessions: ChatSessionManager, address: SessionAddress) -> bool:
    """Return whether *address* has a goal that grants ``update_goal``. Blocking."""
    goal = sessions.metadata_value(address, SESSION_GOAL_META_KEY)
    return goal_is_open(goal)


def goal_is_open(goal: object) -> bool:
    return isinstance(goal, dict) and goal.get("status") in SESSION_GOAL_OPEN_STATUSES


async def subagent_input_reply_target(
    context: _RunExecutionContext, request: _RunRequest, sessions: ChatSessionManager
) -> tuple[str | None, bool]:
    """Read the selected destination and whether it changes under the Session write lock."""
    if (
        not context.subagent_session
        or request.internal
        or request.input_already_persisted
        or request.session_message
    ):
        return None, False
    target = "parent" if request.parent_agent_input else "user"
    previous = await sessions.metadata_value_async(
        context.session.address, SUBAGENT_REPLY_TARGET_META_KEY
    )
    return target, target != ("user" if previous == "user" else "parent")


def report_subagent_reply_target(
    dependencies: ChatLoopDependencies, session: ChatSession, target: str, message_id: str
) -> None:
    """Report a switch only after the input and its destination committed together."""
    if dependencies.subagent_reply_target_changed is not None:
        try:
            dependencies.subagent_reply_target_changed(
                session.address, target, message_id, session.generation_id
            )
        except Exception, asyncio.CancelledError:
            _LOGGER.warning(
                "Sub-Agent reply destination report failed for %s", session.address, exc_info=True
            )


def report_peer_message(
    dependencies: ChatLoopDependencies, run: Run, sender: MessageSender
) -> None:
    """Have the sending Session receive *run*'s final answer once its message committed."""
    if dependencies.peer_message_committed is not None and sender.kind == "session":
        try:
            dependencies.peer_message_committed(run, sender)
        except Exception, asyncio.CancelledError:
            _LOGGER.warning("Peer reply registration failed for run %s", run.id, exc_info=True)


def joined_input_authority(
    left: bool | SshDirectory, right: bool | SshDirectory
) -> bool | SshDirectory:
    """Two incompatible execution targets cannot be combined into a local input."""
    if left is not True and right is not True and left != right:
        raise ChatError("These inputs require different SSH working directories.")
    return intersect_ssh_authority(left, right)


def ssh_scope_fields(scope: bool | SshDirectory) -> dict[str, Any]:
    return {
        "allow_ssh": scope is not False,
        "ssh_target": None if isinstance(scope, bool) else scope,
    }


type _ToolDenial = Callable[[str], str | None]


@dataclass(frozen=True)
class _CombinedDenial:
    checks: tuple[_ToolDenial, ...]

    def __call__(self, name: str) -> str | None:
        for check in self.checks:
            if (reason := check(name)) is not None:
                return reason
        return None


def combine_tool_denials(
    current: _ToolDenial | None, incoming: _ToolDenial | None
) -> _ToolDenial | None:
    """Every contributing sender's live ceiling applies to subsequent Tool calls."""
    if current is None:
        return incoming
    if incoming is None or incoming is current:
        return current
    checks = current.checks if isinstance(current, _CombinedDenial) else (current,)
    return _CombinedDenial((*checks, incoming))


@dataclass(frozen=True)
class _RunRequest:
    """Immutable input captured by one admitted Run executor."""

    content: str | list[ContentBlock] | None
    # Selected Queue input can prepare attachments while the Model is still working.
    preparing: asyncio.Task[str | list[ContentBlock]] | None = field(default=None, kw_only=True)
    allow_ssh: bool = field(default_factory=ssh_work_allowed)
    ssh_target: SshDirectory | None = field(default_factory=captured_ssh_target, kw_only=True)
    run_overrides: AgentOverrides | None = None
    internal: bool = False
    input_origin: InputOrigin | None = None
    sender: MessageSender | None = None
    reply_surface: ReplySurface | None = None
    tool_restriction: tuple[str, ...] | None = None
    tool_denial_resolver: Callable[[str], str | None] | None = None
    # Narrows the loop's dispatched Tool-iteration limit for this Run only.
    max_tool_iterations: int | None = None
    input_persisted_hook: Callable[[], None] | None = None
    edit_message_id: str | None = None
    temporary_binding: TemporarySessionBinding | None = None
    input_already_persisted: bool = False
    temporary_parent_binding: TemporarySessionBinding | None = None
    # Input the Parent Agent of this Sub-Agent Session wrote, not the user.
    parent_agent_input: bool = False
    # A note stored right before the input, such as what happened since the last Run.
    context_note: str | ChatMessage | None = None
    # The user's view at submission, including when this input steers another Run.
    app_view: ChatMessage | None = None
    # The program Automation that owns this durable input and its result.
    automation_id: str | None = None
    # A Cron fire attests the original task before masking its visible text.
    cron_approval_scope: str | None = None
    # Resolve this operator input's immutable Extension profile again as it leaves the Queue.
    extension_app_chat: bool = False
    owned_chat: bool = False

    @property
    def ssh_authority(self) -> bool | SshDirectory:
        if not self.allow_ssh:
            return False
        return self.ssh_target or True

    @property
    def session_message(self) -> bool:
        """Peer input keeps the recipient's authority and answer destination."""
        return self.sender is not None and self.sender.kind == "session"

    @property
    def supports_steering(self) -> bool:
        """Chat carries Channel attribution and intersects live Tool limits on delivery."""
        channel = self.reply_surface is not None and self.reply_surface.kind == "channel"
        return (
            not self.internal
            and (channel or self.sender is None or self.session_message)
            and self.tool_restriction is None
            and (channel or self.tool_denial_resolver is None)
            and self.max_tool_iterations is None
            and (self.run_overrides is None or self.run_overrides.is_empty)
            and self.input_persisted_hook is None
            and (self.context_note is None or self.owned_chat)
            and self.temporary_binding is None
            and self.temporary_parent_binding is None
            and not self.input_already_persisted
        )


@dataclass(frozen=True)
class _ModelTarget:
    """One resolved Provider target used for Model steps in a Run."""

    provider_id: str
    connection_id: str
    model_id: str
    model_reference: str
    # User-facing Model string recorded on this route's Assistant messages.
    public_model: str
    adapter: ProviderAdapter
    replay_policy: ReasoningReplayPolicy
    input_modalities: frozenset[str]
    wire_media_types: frozenset[str]
    chunk_timeout_seconds: float | None
    max_image_bytes: int | None = None
    image_resolution: ImageResolution | None = None
    # Configured or learned image-count limit of one request on this route, if known.
    max_request_images: int | None = None
    # The Model's family from the Model catalog ("" when unknown); on the primary
    # route it decides the file edit Tools a new Tool pin offers.
    model_family: str = ""

    @property
    def direct_inputs(self) -> str:
        return direct_inputs_suffix(self.input_modalities, self.wire_media_types)

    def supports_readable_replay(self, effort: str) -> bool:
        return self.adapter.supports_readable_reasoning_replay(
            self.model_id, thinking_effort=effort or None
        )


@dataclass
class _RunExecutionContext:
    """Resolved, Run-local state shared by progression, Tools, and Compaction."""

    run: Run
    request: _RunRequest
    session: ChatSession
    agent: Any
    agent_body: str
    primary_target: _ModelTarget
    project_id: str | None
    project_cwd: Path | None
    project_prompt_context: ProjectPromptContext | None
    working_project_context: str | None
    soul_context: str | None
    memory_files_context: str | None
    skill_project_id: str | None
    skill_registry: SkillRegistry
    skill_catalog: PinnedSkillCatalog
    prompt_cache_affinity_id: str
    initial_prompt_state: PromptStateSnapshot | None
    session_snapshot: _SessionSnapshot
    # Every Tool Call of this Run checks its accesses against this boundary.
    permissions: PermissionBoundary
    permission_sources: RunPermissions
    # A temporary choice can spell the Session's exact Model route differently.
    session_model_alias: tuple[str, str] | None = None
    ssh_directory: SshDirectory | None = None
    fallback_routes: list[_ChainRoute] = field(default_factory=list)
    # Snapshot on the event loop before a worker resolves a Summary Model.
    excluded_accounts: Callable[[], frozenset[str]] = frozenset
    # Admission owner only; descendants do not inherit private Session grants.
    owner_binding: TemporarySessionBinding | None = None
    execution: JsonObject = field(default_factory=lambda: normalize_execution(None))
    # The Session is linked to a Parent Agent (a Sub-Agent Session).
    subagent_session: bool = False
    chat_origin: ChatOrigin | None = None
    # Real human input admitted in this Run, including later steering.
    direct_user_input: bool = False
    # The Session leaves ``subagent`` out of its Tool list for this Run (a
    # Sub-Agent at the nesting limit).
    subagent_tool_withheld: bool = False
    # The Session has an open goal, which grants ``update_goal`` for this Run.
    goal_session: bool = False
    request_state: _RequestState | None = None
    # Finds the folder instruction files of the Working Project's subfolders;
    # ``None`` without a Working Project or with its folder instructions off.
    folder_instructions: FolderInstructions | SshFolderInstructions | None = None
    image_budget: RequestImageBudget = field(default_factory=RequestImageBudget)
    context_usage: RequestContextUsage = field(default_factory=RequestContextUsage)
    recovery: RecoveryBudget = field(default_factory=RecoveryBudget)
    tool_progress: _ToolProgress = field(default_factory=_ToolProgress)
    interruption_chain: list[ChatMessage] = field(default_factory=list)
    # perf_counter() at which the first step's request assembly began; the
    # progression consumes it for the ``chat.request_build`` measurement.
    request_build_started: float | None = None
    # Automatic Compaction attempts this Run started (the coordinator counts
    # them, whatever their outcome); an attempt's time is ``chat.compaction``'s,
    # so the progression restarts ``chat.request_build`` after one.
    compaction_attempts: int = 0
    # Set at the Run's first request when it reuses the previous request's
    # prompt prefix after a pause; its Usage teaches the cache retention.
    cache_probe: CacheProbe | None = None
    # The Compaction coordinator's settings for this Run's decisions with the
    # revisions they were resolved at (its own format).
    compaction_settings: Any = None
    metadata_revision: int | None = None
    metadata: JsonObject = field(default_factory=dict)
    stream_draft: StreamDraft = field(init=False)
    pending_quick_chat: set[int] = field(default_factory=set)

    def admit_quick_chat(self, message: ChatMessage) -> None:
        if isinstance(message.content, list):
            self.pending_quick_chat.update(
                block.image_reference
                for block in message.content
                if isinstance(block, MediaBlock) and block.quick_chat and block.image_reference
            )

    async def current_metadata(self, sessions: ChatSessionManager) -> JsonObject:
        revision = sessions.metadata_revision
        if revision != self.metadata_revision:
            self.metadata = await sessions.get_metadata_async(self.session.address)
            self.metadata_revision = revision
        return self.metadata

    def __post_init__(self) -> None:
        self.stream_draft = StreamDraft(self.session)

    @property
    def configured_model_inputs(self) -> str:
        target = self.primary_target
        if target.public_model == self.agent.model:
            return target.direct_inputs
        # A denied primary can leave another Account first. The Model and
        # Connection still determine the same direct inputs across Accounts.
        try:
            provider, model, suffix = parse_model_with_connection(self.agent.model)
            if not suffix or (provider, model) != (target.provider_id, target.model_id):
                return ""
            configured, _ = split_connection_id(provider, f"{provider}:{suffix}")
            resolved, _ = split_connection_id(provider, target.connection_id)
        except ChatError, ConfigError:
            return ""
        return target.direct_inputs if configured == resolved else ""

    def temporary_route(self, target: _ModelTarget) -> bool:
        """Whether this Run is borrowing a route outside the Session's normal Model."""
        overrides = self.request.run_overrides
        return (
            target is not self.primary_target
            or target.public_model != self.agent.model
            or (
                overrides is not None
                and overrides.model is not None
                and overrides.model != self.permission_sources.inputs.overrides.model
                and self.session_model_alias is None
            )
        )

    def fallback_lists_all_tools(self, target: _ModelTarget) -> bool:
        """Return whether *target* is a fallback route.

        A fallback lists every Tool the Model may call when its prompt epoch
        has no ``call_tool``, so its Model never needs an unlisted call.
        """
        return target is not self.primary_target


class _HistoryWrite(Protocol):
    def __call__(self, *, since: SessionReadCursor) -> Awaitable[SessionReadBatch | None]: ...


@dataclass
class _SessionSnapshot:
    """Run-local canonical Session state refreshed through append-only deltas.

    Notes that reach the snapshot with a delta rather than through its own
    appends are *arrived*: notes the Run added through its note buffers and
    notes other writers added (a Secret, a Channel or goal note).
    :meth:`missing_arrived_notes` checks them against the live request.
    """

    session_usage: JsonObject
    cursor: SessionReadCursor
    active_lineage: list[ChatMessage]
    pending_edit_message_id: str | None = None
    _arrived_note_ids: set[str] = field(default_factory=set, init=False, repr=False)
    _weighed_messages: int = field(default=0, init=False, repr=False)
    _retained_bytes: int = field(default=0, init=False, repr=False)
    # Session write ownership is scope-reentrant across a Run's child Tasks.
    # This mutex owns the mutable cursor and its in-memory delta application.
    _mutation_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @property
    def active_messages(self) -> list[ChatMessage]:
        """Return current lineage, including an admitted edit not yet persisted."""
        active = self.active_lineage
        if self.pending_edit_message_id is None:
            return active
        target_index = editable_session_message_index(active, self.pending_edit_message_id)
        return active[:target_index]

    def begin_edit(self, message_id: str) -> None:
        editable_session_message_index(self.active_lineage, message_id)
        self.pending_edit_message_id = message_id

    @classmethod
    async def load(cls, session: ChatSession) -> _SessionSnapshot:
        messages, cursor, usage = await session.load_run_history_async()
        return cls(session_usage=usage, cursor=cursor, active_lineage=messages)

    async def refresh(self, session: ChatSession) -> list[ChatMessage] | None:
        """Advance to the Session's newest entry.

        Returns the active messages appended since the previous cursor, or
        ``None`` when the cursor could not continue (an edit or takeover) and
        the whole snapshot was replaced.
        """
        async with self._mutation_lock:
            batch = await session.load_since_async(self.cursor)
            await self._apply(session, batch)
            return None if batch is None else list(batch.active_messages)

    async def cache_weight(self, limit: int) -> int:
        """Bound payload retention without serializing history or revisiting its old prefix."""
        self._retained_bytes += await _CHAT_TRANSFORM_WORKERS.run(
            _retained_history_bytes,
            self.active_lineage[self._weighed_messages :],
            limit - self._retained_bytes,
        )
        self._weighed_messages = len(self.active_lineage)
        return self._retained_bytes

    async def append(
        self,
        session: ChatSession,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        subagent_reply_target: str | None = None,
    ) -> None:
        """Persist *messages* and advance past them in the same transaction.

        *tool_results* reports how each appended Tool Result's call ended.
        *seen_skills* commits in that transaction too, so a Skill is marked
        seen exactly when the note announcing it persists, and so does
        *subagent_reply_target*, the destination for the Sub-Agent's next answers.
        """
        if not messages:
            raise ValueError("a snapshot append requires Messages")
        await self.commit(
            session,
            partial(
                session.append_many_async,
                messages,
                seen_skills=seen_skills,
                tool_results=tool_results,
                subagent_reply_target=subagent_reply_target,
            ),
            written=messages,
        )

    async def apply_edit(
        self,
        session: ChatSession,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> None:
        """Commit the admitted edit with its replacement *messages* in one transaction.

        *subagent_reply_target* commits in that transaction too. The snapshot is
        replaced by the Session's state after the edit.
        """
        async with self._mutation_lock:
            target = self.pending_edit_message_id
            if target is None:
                raise ValueError("no history edit was admitted")
            batch = await session.apply_edit_async(
                target,
                messages,
                seen_skills=seen_skills,
                subagent_reply_target=subagent_reply_target,
            )
            self.pending_edit_message_id = None
            self.session_usage = await _CHAT_TRANSFORM_WORKERS.run(
                aggregate_session_usage, batch.messages
            )
            self.active_lineage = list(batch.active_messages)
            self._weighed_messages = self._retained_bytes = 0
            self.cursor = batch.cursor

    async def commit_checkpoint(
        self,
        session: ChatSession,
        checkpoint: ChatMessage,
        *,
        epoch: PromptEpoch,
    ) -> bool:
        """Persist a Compaction *checkpoint* and its prompt *epoch* while this snapshot is current.

        Advances past the checkpoint and returns ``True``, or returns ``False``
        without writing or advancing when another writer changed the Session
        since this snapshot's cursor.
        """
        async with self._mutation_lock:
            committed = await session.commit_compaction_async(
                checkpoint, since=self.cursor, epoch=epoch
            )
            if committed is None:
                return False
            await self._apply(session, committed)
            return True

    async def commit(
        self,
        session: ChatSession,
        write: _HistoryWrite,
        *,
        written: Sequence[ChatMessage] = (),
    ) -> None:
        """Run one history *write* of this Session and advance to its result.

        *write* returns every record after *since* from its own transaction,
        including other writers' appends, exactly as :meth:`refresh` would.
        *written* are the Messages the write itself appends.
        """
        async with self._mutation_lock:
            committed = await write(since=self.cursor)
            if committed is not None:
                session.acknowledge_deferred_notes(committed.messages)
            await self._apply(session, committed, written={message.id for message in written})

    async def flush_deferred_notes(self, session: ChatSession) -> None:
        """Persist deferred notes, then include every newer record."""
        notes = session.take_deferred_notes()
        if notes:
            await self.append(session, notes)
        else:
            # A different writer can add a durable Note without touching this buffer.
            await self.refresh(session)

    async def missing_arrived_notes(
        self,
        request_messages: list[JsonObject],
        *,
        replay_policy: ReasoningReplayPolicy,
        agent_model: str | None,
        server_files: bool = True,
        delivering: Sequence[ChatMessage] = (),
    ) -> tuple[list[ChatMessage], bool]:
        """Check the arrived notes against the live *request_messages*.

        Returns the arrived notes the request does not show, in history order,
        and whether one of them precedes the request's last sent message: a
        note another writer added while the Model answered is replayed before
        that answer, where no request boundary can add it. *delivering* are
        notes the caller adds to the request itself. Arrived notes the request
        shows are forgotten; the missing ones stay arrived until
        :meth:`forget_arrived_notes`. The whole-history comparison runs only
        when a note arrived.
        """
        async with self._mutation_lock:
            self._arrived_note_ids.difference_update(note.id for note in delivering)
            if not self._arrived_note_ids:
                return [], False
            missing, misplaced = await _CHAT_TRANSFORM_WORKERS.run(
                _missing_arrived_notes,
                list(self.active_messages),
                list(request_messages),
                frozenset(self._arrived_note_ids),
                replay_policy,
                agent_model,
                server_files,
            )
            self._arrived_note_ids = {note.id for note in missing}
            return missing, misplaced

    def forget_arrived_notes(self) -> None:
        """Treat every note in the snapshot as shown, after a request build from it."""
        self._arrived_note_ids.clear()

    async def _apply(
        self,
        session: ChatSession,
        batch: SessionReadBatch | None,
        *,
        written: Collection[str] = (),
    ) -> None:
        if batch is None:
            replacement = await self.load(session)
            # Detaching a fork invalidates the cursor but preserves the visible
            # prefix. Earlier edits can leave gaps in the sequence numbers.
            arrived: Sequence[ChatMessage] = replacement.active_lineage[len(self.active_lineage) :]
            self.session_usage = replacement.session_usage
            self.cursor = replacement.cursor
            self.active_lineage = replacement.active_lineage
            self._weighed_messages = self._retained_bytes = 0
        else:
            for message in batch.messages:
                if message.role == "assistant" and message.usage is not None:
                    self.session_usage = add_session_turn_usage(self.session_usage, message.usage)
            arrived = batch.active_messages
            self.active_lineage.extend(arrived)
            self.cursor = batch.cursor
        self._arrived_note_ids.update(
            message.id
            for message in arrived
            if message.role == "note" and message.id not in written
        )


def _retained_history_bytes(messages: Sequence[ChatMessage], limit: int) -> int:
    """Conservatively size decoded records, with a cutoff for large histories."""
    remaining = limit - getsizeof(messages)
    pending: list[Iterator[Any]] = [iter(messages)]
    while pending and remaining >= 0:
        try:
            value = next(pending[-1])
        except StopIteration:
            pending.pop()
            continue
        remaining -= getsizeof(value)
        if remaining < 0:
            break
        if isinstance(value, dict):
            # Keys also occupy memory, even when many records use the same one.
            remaining -= sum(getsizeof(key) for key in value)
            pending.append(iter(value.values()))
        elif isinstance(value, (list, tuple)):
            pending.append(iter(value))
        elif is_dataclass(value):
            attrs = getattr(value, "__dict__", None)
            if attrs is not None:
                remaining -= getsizeof(attrs)
                pending.append(iter(attrs.values()))
            else:
                pending.append(iter(tuple(getattr(value, item.name) for item in fields(value))))
    return limit - remaining


def _missing_arrived_notes(
    history: list[ChatMessage],
    request_messages: list[JsonObject],
    arrived: frozenset[str],
    replay_policy: ReasoningReplayPolicy,
    agent_model: str | None,
    server_files: bool = True,
) -> tuple[list[ChatMessage], bool]:
    """Find the *arrived* notes a live request lacks, and whether one precedes its tail."""
    effective = effective_compaction_messages(history)
    missing = [
        note
        for note in notes_missing_from_request(
            effective,
            request_messages,
            replay_policy=replay_policy,
            agent_model=agent_model,
            server_files=server_files,
        )
        if note.id in arrived
    ]
    if not missing:
        return [], False
    tail = {
        note.id
        for note in request_tail_notes(
            effective, replay_policy=replay_policy, agent_model=agent_model
        )
    }
    return missing, any(note.id not in tail for note in missing)


@dataclass(frozen=True)
class _CompactionPromptRefresh:
    """Run and prompt inputs prepared together for the next prompt epoch."""

    run_agent: RuntimeAgent
    permission_sources: RunPermissions
    agent_body: str
    project_prompt_context: ProjectPromptContext | None
    working_project_context: str | None
    soul_context: str | None
    memory_files_context: str | None
    skill_registry: SkillRegistry
    skill_catalog: PinnedSkillCatalog
    # The Project whose Skill pool the refreshed catalog advertises (qualifies its pin).
    skill_project_id: str | None
    prompt_read_paths: tuple[FileRead, ...]
    available_skill_names: tuple[str, ...]
    memory_project_id: str | None = None
    # Whether ``agent_body`` is a prompt-epoch pin (a Workspace-less Agent's body).
    pins_agent_body: bool = False


@dataclass(frozen=True)
class RequestBuildInputs:
    """One immutable bundle of everything that shapes a provider request build.

    Groups the Model-target-derived wire inputs and the pinned prompt-epoch
    state so call sites pass one value instead of thirteen field-by-field
    kwargs, and so a Compaction prompt refresh derives the next epoch's inputs
    in one step instead of re-fusing each field.
    """

    # Derived from the resolved model target serving this request.
    replay_policy: ReasoningReplayPolicy = DEFAULT_REASONING_REPLAY_POLICY
    reasoning_scope_model: str | None = None
    # A Run adopts its admitted effort before sending. Manual Compaction
    # sends the effort folded from the prompt epoch instead.
    readable_replay: Callable[[str], bool] | None = None
    input_modalities: frozenset[str] | None = None
    wire_media_types: frozenset[str] = frozenset()
    max_image_bytes: int | None = None
    image_resolution: ImageResolution | None = None
    max_request_images: int | None = None
    # The Run's primary route, whose gates decide the Tools a new Tool pin
    # offers, also while a fallback target serves this request. ``None`` uses
    # this request's own route.
    tool_route_input_modalities: frozenset[str] | None = None
    tool_route_wire_media_types: frozenset[str] | None = None
    tool_route_model_family: str | None = None
    # The configured Model's description stays with its name on fallback requests.
    model_direct_inputs: str = ""
    session_model_alias: tuple[str, str] | None = None
    # Pinned prompt-epoch state; replaced wholesale by a Compaction refresh.
    agent_body: str = ""
    project_context: ProjectPromptContext | None = None
    working_project_context: str | None = None
    soul_context: str | None = None
    memory_files_context: str | None = None
    agent_project_id: str | None = None
    ssh_directory: SshDirectory | None = None
    skill_registry: SkillRegistry | None = None
    skill_catalog: PinnedSkillCatalog | None = None
    initial_prompt_state: PromptStateSnapshot | None = None
    # Request-only message source; ``None`` loads the Session transcript.
    session_messages_override: list[ChatMessage] | None = None
    image_budget: RequestImageBudget | None = None
    temporary_route: bool = False
    temporary_binding: TemporarySessionBinding | None = None
    # The Session is linked to a Parent Agent: the System Prompt shows the
    # Sub-Agent role and the Session grants the Sub-Agent's own Tools.
    subagent_session: bool = False
    # The Session leaves ``subagent`` out of its Tool list (a Sub-Agent at the
    # nesting limit).
    subagent_tool_withheld: bool = False
    # The Session has an open goal and grants ``update_goal``.
    goal_session: bool = False
    # The Run's Permission Boundary, which the ``core:permissions`` block
    # describes, pinned per prompt epoch like the temporary Session blocks;
    # ``None`` (a build outside a Run) shows no block.
    permissions: PermissionBoundary | None = None
    # Start a new prompt epoch's Tool pin and dynamic block pin from the current
    # Tools and blocks instead of reading the Session's pins; the caller persists
    # them (Compaction commit).
    fresh_prompt_epoch: bool = False
    # List every Tool the Model may call, On-demand Tools included: for a
    # fallback route whose Model calls only listed Tools.
    list_all_tools: bool = False
    # With ``fresh_prompt_epoch``: On-demand Tools the new Tool pin lists anyway
    # (those the Agent called in the epoch a Compaction ended).
    keep_listed_tools: frozenset[str] = frozenset()
    # With ``fresh_prompt_epoch``: the thinking effort the new epoch pins (the
    # effort the Run's requests use now); ``None`` pins the Agent's.
    fresh_thinking_effort: str | None = None
    quick_chat: FrameSource | None = None

    @classmethod
    def from_context(
        cls,
        context: _RunExecutionContext,
        target: _ModelTarget,
    ) -> RequestBuildInputs:
        """Collect the context's pinned epoch plus one target's wire inputs.

        Tools are always measured on the Run's primary route, so a Compaction
        on a fallback target pins what the primary route offers.
        """
        admitted_effort = thinking_effort(context.agent)
        return cls(
            replay_policy=target.replay_policy,
            quick_chat=FrameSource.from_context(context),
            reasoning_scope_model=target.model_reference,
            readable_replay=lambda _current: target.supports_readable_replay(admitted_effort),
            input_modalities=target.input_modalities,
            wire_media_types=target.wire_media_types,
            max_image_bytes=target.max_image_bytes,
            image_resolution=target.image_resolution,
            max_request_images=target.max_request_images,
            model_direct_inputs=context.configured_model_inputs,
            session_model_alias=context.session_model_alias,
            tool_route_input_modalities=context.primary_target.input_modalities,
            tool_route_wire_media_types=context.primary_target.wire_media_types,
            tool_route_model_family=context.primary_target.model_family,
            agent_body=context.agent_body,
            project_context=context.project_prompt_context,
            working_project_context=context.working_project_context,
            soul_context=context.soul_context,
            memory_files_context=context.memory_files_context,
            agent_project_id=context.project_id,
            ssh_directory=context.ssh_directory,
            skill_registry=context.skill_registry,
            skill_catalog=context.skill_catalog,
            initial_prompt_state=context.initial_prompt_state
            if context.request_state is None
            else None,
            image_budget=context.image_budget,
            temporary_route=context.temporary_route(target),
            temporary_binding=context.request.temporary_binding,
            subagent_session=context.subagent_session,
            subagent_tool_withheld=context.subagent_tool_withheld,
            goal_session=context.goal_session,
            permissions=context.permissions,
            list_all_tools=context.fallback_lists_all_tools(target),
        )

    def prompt_agent(self, agent: Any) -> Any:
        """Use the Session spelling only when rendering System Prompt blocks."""
        if self.session_model_alias is None:
            return agent
        return replace(agent, model=self.session_model_alias[0])

    def with_session_messages(self, messages: list[ChatMessage]) -> RequestBuildInputs:
        """Return the same bundle reading its request messages from *messages*."""
        return replace(self, session_messages_override=messages)

    def merged_with_refresh(
        self,
        refresh: _CompactionPromptRefresh | None,
    ) -> RequestBuildInputs:
        """Apply one prepared Compaction prompt refresh, or return unchanged."""
        if refresh is None:
            return self
        return replace(
            self,
            agent_body=refresh.agent_body,
            project_context=refresh.project_prompt_context,
            working_project_context=refresh.working_project_context,
            soul_context=refresh.soul_context,
            memory_files_context=refresh.memory_files_context,
            permissions=refresh.permission_sources.boundary,
            quick_chat=replace(
                self.quick_chat,
                agent=refresh.run_agent,
                permissions=refresh.permission_sources.boundary,
            )
            if self.quick_chat is not None
            else None,
            skill_registry=refresh.skill_registry,
            skill_catalog=refresh.skill_catalog,
        )


class ReflectionNotifier(Protocol):
    """Run-end hook of the background reflection service.

    The chat loop only reports that a run ended; cadence policy, exclusions
    beyond the cheap inline gates, and the review itself live in
    ``core/automation/reflection.py``. The callable must be non-blocking —
    anything with I/O belongs in a task the service schedules itself.
    """

    def notify_run_end(self, run: Run, agent: Any, *, internal: bool, outcome: str) -> None:
        """Account one finished run (``outcome``: success/error/cancelled)."""
        ...


class SessionTitleNotifier(Protocol):
    """Non-blocking User-message hook for automatic Session titles."""

    def notify_user_message(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None,
        agent: Any,
        run_id: str,
        cursor: SessionReadCursor,
    ) -> None:
        """Persist the local title and optionally schedule its Model replacement."""
        ...


class _RunProjectInputs:
    """Share the authorized Project prompt read with the dependent Skill lookup at Run start."""

    def __init__(self, dependencies: ChatLoopDependencies) -> None:
        self._dependencies = dependencies
        self._sources: SshSourceReads = {}
        self._target: bool | SshDirectory = True

    def working_project(
        self,
        working_project_id: str,
        resolve_cwd: bool,
        allow_ssh: bool | SshDirectory,
        check_ssh: Callable[[], None],
    ) -> tuple[Path | None, Project | None]:
        try:
            with ssh_source_resolution(self._sources):
                project = resolve_prompt_project(
                    self._dependencies.projects,
                    working_project_id,
                    allow_ssh=allow_ssh,
                    check_ssh=check_ssh,
                )
        except (ProjectError, OSError) as error:
            raise ChatError(str(error)) from error
        if project is not None:
            self._target = project.ssh_directory or False
        return project.local_cwd if resolve_cwd and project is not None else None, project

    def skills(self, project_id: str | None, identity_agent_id: str | None) -> SkillRegistry:
        # The worker checks its current authority. A concurrent Anchor edit cannot
        # redirect the read to a different target from the authorized Project prompt.
        with ssh_work_scope(self._target), ssh_source_resolution(self._sources):
            return self._dependencies.resolve_skills(project_id, identity_agent_id)


async def refresh_run_permissions(
    dependencies: ChatLoopDependencies,
    context: _RunExecutionContext,
    *,
    force: bool = False,
    metadata: JsonObject | None = None,
) -> bool:
    """Rebuild the Run's boundary when one of its rule sources changed, or on *force*.

    Called before each Tool round, so a rule edit applies to the next Tool
    Calls; whether it rebuilt, so the request boundary can tell the Model
    (``RequestBuilder.plan_permissions_change``). A rebuild that fails ends the Run.
    """
    # Project configuration and inherited Computer grants can change during a
    # Model stream or during the permission rebuild itself.
    current = context.permission_sources
    remote = context.ssh_directory
    check_target = remote is not None or (
        context.run.working_project_id is not None
        and (force or current.documents != documents_written())
    )

    async def check_directory() -> None:
        live_directory = await dependencies.sessions.run_async(
            dependencies.agent_resolver.session_ssh_directory, context.session.address
        )
        if live_directory != remote:
            raise ChatError("The SSH working directory changed during this Run. Start a new Run.")

    # A Team Agent may have to read its remote policy inputs during this check.
    # Confirm its current target and inherited Computer grant before that read.
    if remote is not None and current.address.project_id is not None:
        await check_directory()
        working_directory_execution(
            await dependencies.sessions.metadata_value_async(context.session.address, "execution"),
            remote,
        )
    require_ssh_work(remote)
    rebuilt = None
    with ssh_work_scope(remote if remote is not None else False):
        changed = force or await current.changed(dependencies, metadata=metadata)
        if (
            not changed
            and metadata is not None
            and context.metadata_revision != dependencies.sessions.metadata_revision
        ):
            # A Session edit raced the file checks. Validate its current overrides
            # before projecting attachments under this boundary.
            changed = await current.changed(dependencies)
        if changed:
            rebuilt = await live_run_permission_boundary(
                dependencies,
                context.run,
                partial(resolve_run_agent, dependencies, context.run, context.request),
                generation_id=context.session_snapshot.cursor.generation_id,
                address=current.address,
                project_root=current.project_root,
                skill_registry=context.skill_registry,
                sources=current.inputs.sources,
                ssh_work=remote is not None,
            )
    if check_target or (rebuilt is not None and context.run.working_project_id is not None):
        await check_directory()
    if (
        metadata is None
        or check_target
        or dependencies.sessions.metadata_revision != context.metadata_revision
    ):
        latest = await dependencies.sessions.metadata_value_async(
            context.session.address, "execution"
        )
    else:
        latest = metadata.get("execution")
    context.execution = working_directory_execution(latest, remote)
    if rebuilt is None:
        return False
    context.permission_sources = rebuilt
    context.permissions = rebuilt.boundary
    return True


async def resolve_run_agent(
    dependencies: ChatLoopDependencies,
    run: Run,
    request: _RunRequest,
    *,
    session_overrides: AgentOverrides,
) -> Any:
    """Resolve the Agent as the Run's Session runs it now, overrides included.

    Raises :class:`ChatError` when a temporary Session no longer matches the Run.
    """
    project_id = run.project_id
    temporary_binding = request.temporary_binding
    if temporary_binding is not None:
        if temporary_binding.address != SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        ):
            raise ChatError(
                "This Session no longer matches this Run. "
                "Ask the user to resume it through its Extension."
            )
        return await dependencies.agent_resolver.resolve_temporary_agent_async(
            temporary_binding.address,
            generation_id=temporary_binding.generation_id,
            session=temporary_binding.address,
            session_overrides=session_overrides,
        )
    if request.temporary_parent_binding is not None:
        parent = request.temporary_parent_binding
        owner = run.execution_owner
        if (
            owner is None
            or owner.extension != parent.owner_name
            or owner.group_id != parent.group_id
            or owner.participant_id != parent.participant_id
            or owner.generation_id != parent.generation_id
            or run.agent_id != parent.address.agent_id
            or run.project_id != parent.address.project_id
        ):
            raise ChatError(
                "This Session no longer matches this Run. "
                "Ask the user to resume it through its Extension."
            )
        return await dependencies.agent_resolver.resolve_temporary_agent_async(
            parent.address,
            generation_id=parent.generation_id,
            session=SessionAddress(
                project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
            ),
            session_overrides=session_overrides,
        )
    return await dependencies.agent_resolver.resolve_agent_async(
        project_id,
        run.agent_id,
        session_id=run.session_id,
        run_overrides=request.run_overrides,
        session_overrides=session_overrides,
        allow_ssh=request.allow_ssh,
    )


def owned_skill_registry(
    registry: SkillRegistry, binding: TemporarySessionBinding | None
) -> SkillRegistry:
    """Bound every owned descendant's catalogs and activation to its canonical owner."""
    if binding is None:
        return registry
    selected = binding.config.get("allowed_skills")
    if not isinstance(selected, list) or not all(isinstance(name, str) for name in selected):
        raise ChatError("Owned Session Skill selection is invalid")
    return registry.restricted_to(selected)


async def require_session_working_directory(
    dependencies: ChatLoopDependencies, address: SessionAddress
) -> None:
    """Check the caller's captured target before loading the selected Agent or its Project."""
    if ssh_work_authority() is not True:
        actual = await dependencies.sessions.run_async(
            dependencies.agent_resolver.session_ssh_directory, address
        )
        require_ssh_work(actual)


async def _resolve_text_pins(
    dependencies: ChatLoopDependencies,
    address: SessionAddress,
    state: PromptStateSnapshot,
    specs: Sequence[TextPin | None],
) -> dict[str, str]:
    texts: dict[str, str] = {}
    missing: list[TextPin] = []
    for spec in specs:
        if spec is None:
            continue
        stored = state.pins.get(spec.slot)
        if stored is not None and spec.accepts(stored):
            texts[spec.slot] = str(stored[spec.text_key])
        else:
            missing.append(spec)
    if missing:
        captured = await asyncio.gather(
            *(_CHAT_TRANSFORM_WORKERS.run(spec.capture) for spec in missing)
        )
        candidates = {
            spec.slot: PromptPinCandidate(value, spec.accepts)
            for spec, value in zip(missing, captured, strict=True)
        }
        winners = await dependencies.sessions.ensure_prompt_pins_async(
            address, candidates, generation_id=state.generation_id
        )
        for spec in missing:
            winner = winners[spec.slot]
            texts[spec.slot] = str(winner[spec.text_key])
            if winner[spec.text_key] == candidates[spec.slot].value[spec.text_key]:
                stamp_prompt_files_read(
                    dependencies.file_read_state, state.generation_id, spec.read_paths
                )
    return texts


def _session_model_alias(
    messages: Sequence[ChatMessage],
    prompt_state: PromptStateSnapshot,
    session_model: str,
    target: _ModelTarget,
) -> tuple[str, str] | None:
    """Require the Session Model's latest exact Connection and Account in this epoch."""
    alias = (session_model, target.model_reference)
    for message in reversed(messages):
        if message.role == "compaction_checkpoint":
            # The checkpoint may have been built while already using this alias.
            # Its own Model call identifies the Summary Model, not the Chat route.
            pin = PromptBlockPin.from_payload(prompt_state.pins.get(PINNED_DYNAMIC_BLOCKS_SLOT))
            return alias if pin and pin.session_model_alias == alias else None
        if (
            message.role == "assistant"
            and message.model == session_model
            and not message.interrupted
        ):
            return alias if message.reasoning_scope == target.model_reference else None
    return None


async def create_run_execution_context(
    dependencies: ChatLoopDependencies,
    requests: RequestBuilder,
    run: Run,
    request: _RunRequest,
    *,
    session: ChatSession,
    session_snapshot: _SessionSnapshot | None = None,
    metadata: JsonObject | None = None,
    metadata_revision: int | None = None,
) -> _RunExecutionContext:
    """Resolve all stable execution inputs once at the Run boundary."""
    if session_snapshot is None:
        session_snapshot = await _SessionSnapshot.load(session)
    project_id = run.project_id
    working_project_id = run.working_project_id
    temporary_binding = request.temporary_binding
    temporary_source = temporary_binding or request.temporary_parent_binding
    owner_binding = temporary_binding
    if owner_binding is None and run.execution_owner is not None:
        owner = run.execution_owner
        owner_binding = await dependencies.sessions.run_async(
            dependencies.sessions.temporary_binding_by_participant,
            owner_name=owner.extension,
            group_id=owner.group_id,
            participant_id=owner.participant_id,
        )
        if owner_binding is None or owner_binding.generation_id != owner.generation_id:
            raise SessionCapabilityExpiredError("session capability expired")
    project_cwd: Path | None
    permission_revision = documents_written()
    permission_inputs = await PermissionInputs.read(
        dependencies, session.address, metadata=metadata
    )
    agent = await resolve_run_agent(
        dependencies, run, request, session_overrides=permission_inputs.overrides
    )
    target, fallback_routes = await requests.targets.for_run_start(agent)
    try:
        run.add_cancel_callback(lambda: _close_adapter(target.adapter))
        session_address = SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        if metadata is None:
            metadata_revision = dependencies.sessions.metadata_revision
            metadata = await dependencies.sessions.get_metadata_async(session_address)
        commands = dependencies.get_command_manager()
        if commands is not None:
            # A cancelled Run stops the shell commands still inside their call;
            # commands already in the background keep running and deliver.
            run.add_cancel_callback(lambda: commands.cancel_run(run.id))

            async def release_command_scope(_status: RunStatus) -> None:
                # Completion observers run after the executor, every Tool task, and
                # all cancellation callbacks have settled, so no shell command for
                # this Run can race the release of its cancellation marker.
                commands.release_run(run.id)

            run.add_completion_observer(release_command_scope)
        temporary_cwd: Path | None = None
        if temporary_source is not None:
            temporary_cwd = getattr(agent, "cwd", None)
            if not isinstance(temporary_cwd, Path):
                raise ChatError(
                    "This Session has an invalid configuration. "
                    "Ask the user to check it through its Extension."
                )
        check_ssh = partial(require_ssh_prompt_access, agent, permission_inputs.overrides.ceiling())
        project_inputs = _RunProjectInputs(dependencies)
        if working_project_id is None:
            project_cwd, prompt_project = None, None
        else:
            # The Working Project's anchor and repository are read off the Event Loop.
            project_cwd, prompt_project = await _CHAT_TRANSFORM_WORKERS.run(
                project_inputs.working_project,
                working_project_id,
                temporary_source is None,
                request.allow_ssh,
                check_ssh,
            )
        ssh_directory = prompt_project.ssh_directory if prompt_project is not None else None
        if "ssh_directory" in metadata:
            ssh_directory = SshDirectory.from_dict(metadata["ssh_directory"])
            check_ssh()
        if ssh_directory is not None and not request.allow_ssh:
            raise ChatError("This input cannot use an SSH working directory.")
        require_ssh_work(ssh_directory)
        if temporary_cwd is not None:
            if ssh_directory is not None:
                raise ChatError("Temporary execution requires a server working directory.")
            project_cwd = temporary_cwd
        prompt_state = await dependencies.sessions.prompt_state_for_directory(
            session_address,
            ssh_directory.to_dict() if ssh_directory else None,
            generation_id=session_snapshot.cursor.generation_id,
        )
        prompt_cache_affinity_id = prompt_state.affinity_id
        if isinstance(target.adapter, ChatTransportPreparer):
            target.adapter.start_chat_transport(
                target.model_id,
                address=session_address,
                affinity_id=target.adapter.request_cache_affinity(
                    prompt_cache_affinity_id, session_address, working_project_id=working_project_id
                ),
                fast_mode=metadata.get("fast_mode") is True,
            )
        has_identity = temporary_source is None or temporary_source.config.get("identity_agent")
        if has_identity:
            skill_project_id, identity_agent_id = resolve_skill_scope(
                project_id, prompt_project, agent
            )
        else:
            skill_project_id, identity_agent_id = working_project_id, None
        registry_work = _CHAT_TRANSFORM_WORKERS.run(
            project_inputs.skills, skill_project_id, identity_agent_id
        )
        memory_workspace: Path | None
        if prompt_project is not None:
            skill_registry, memory_workspace, folder_instructions = await asyncio.gather(
                registry_work,
                _CHAT_TRANSFORM_WORKERS.run(
                    dependencies.projects.memory_workspace, prompt_project.project_id
                ),
                _CHAT_TRANSFORM_WORKERS.run(prompt_project.folder_instructions_finder)
                if prompt_project.ssh_directory == ssh_directory
                else asyncio.sleep(0, result=None),
            )
        else:
            skill_registry = await registry_work
            memory_workspace = folder_instructions = None
        if project_id is not None and temporary_source is None:
            skill_registry = skill_registry.for_project_team()
        skill_registry = owned_skill_registry(skill_registry, owner_binding)
        subagent_session = isinstance(metadata.get(SUBAGENT_PARENT_META_KEY), dict)
        subagent_tool_withheld = subagent_session and await _CHAT_TRANSFORM_WORKERS.run(
            withholds_subagent_tool, dependencies, session_address
        )
        goal_session = goal_is_open(metadata.get(SESSION_GOAL_META_KEY))
        permissions = await live_run_permission_boundary(
            dependencies,
            run,
            partial(resolve_run_agent, dependencies, run, request),
            generation_id=session_snapshot.cursor.generation_id,
            address=session_address,
            project_root=prompt_project.local_cwd if prompt_project is not None else None,
            skill_registry=skill_registry,
            resolved=(permission_revision, permission_inputs, agent),
            ssh_work=ssh_directory is not None,
        )
        # The frame carries only the instruction files the Run may read.
        project_prompt_context = (
            await _CHAT_TRANSFORM_WORKERS.run(
                permitted_project_context,
                prompt_project,
                permissions.boundary,
                memory_workspace=memory_workspace,
            )
            if prompt_project is not None
            else None
        )
        agent_body = runtime_agent_body(agent)
        text_pins = await _resolve_text_pins(
            dependencies,
            session_address,
            prompt_state,
            (
                TextPin(PINNED_AGENT_BODY_SLOT, lambda: agent_body)
                if pins_agent_body(agent)
                else None,
                soul_pin(dependencies, agent) if has_identity else None,
                skill_catalog_pin(dependencies, agent, skill_registry, skill_project_id),
                memory_files_pin(dependencies, agent, project_prompt_context),
                working_project_pin(dependencies, agent, project_prompt_context),
            ),
        )
        agent_body = text_pins.get(PINNED_AGENT_BODY_SLOT, agent_body)
        skill_catalog = PinnedSkillCatalog(catalog_text=text_pins[PINNED_SKILL_CATALOG_SLOT])
        soul_context = text_pins.get(PINNED_SOUL_CONTEXT_SLOT)
        memory_files_context = text_pins.get(PINNED_MEMORY_FILES_SLOT)
        working_project_context = text_pins.get(PINNED_WORKING_PROJECT_CONTEXT_SLOT)
        session.activated_skill_contents(session_snapshot.active_messages)
        session_model = permission_inputs.overrides.model
        override = request.run_overrides
        alias = None
        if (
            override is not None
            and override.model is not None
            and override.model == target.public_model == agent.model
            and session_model
            and session_model != override.model
            and session_model.partition("::")[0] == override.model.partition("::")[0]
        ):
            alias = await _CHAT_TRANSFORM_WORKERS.run(
                _session_model_alias,
                session_snapshot.active_messages,
                prompt_state,
                session_model,
                target,
            )
        context = _RunExecutionContext(
            run=run,
            request=request,
            owner_binding=owner_binding,
            session=session,
            agent=agent,
            agent_body=agent_body,
            primary_target=target,
            session_model_alias=alias,
            fallback_routes=fallback_routes,
            project_id=project_id,
            project_cwd=project_cwd,
            ssh_directory=ssh_directory,
            project_prompt_context=project_prompt_context,
            working_project_context=working_project_context,
            soul_context=soul_context,
            memory_files_context=memory_files_context,
            skill_project_id=skill_project_id,
            skill_registry=skill_registry,
            skill_catalog=skill_catalog,
            prompt_cache_affinity_id=prompt_cache_affinity_id,
            initial_prompt_state=prompt_state,
            session_snapshot=session_snapshot,
            subagent_session=subagent_session,
            chat_origin=classify_chat_origin(
                run.run_kind,
                subagent=subagent_session or metadata.get(SUBAGENT_SESSION_META_KEY) is True,
                owned=run.execution_owner is not None,
            ),
            direct_user_input=(
                not request.internal
                and not request.parent_agent_input
                and not request.session_message
                and run.run_kind in (RunKind.USER, RunKind.CHANNEL)
                and (request.sender is None or request.sender.kind != "session")
            ),
            subagent_tool_withheld=subagent_tool_withheld,
            goal_session=goal_session,
            permissions=permissions.boundary,
            execution=working_directory_execution(metadata.get("execution"), ssh_directory),
            permission_sources=permissions,
            metadata=metadata,
            metadata_revision=metadata_revision,
            folder_instructions=folder_instructions,
            # The Session's newest measurement still anchors this Run's Context.
            context_usage=RequestContextUsage.resume(
                session_snapshot.active_messages, dependencies.usage_recorder
            ),
        )
        if project_id is None and temporary_source is None:
            loaded_project_id = latest_project_tool_context_id(session_snapshot.active_messages)
            if loaded_project_id is not None:
                await requests._apply_project_skill_context(context, loaded_project_id)
        return context
    except BaseException:
        # Execution takes ownership only once the complete context is returned.
        await _close_adapter(target.adapter)
        raise
