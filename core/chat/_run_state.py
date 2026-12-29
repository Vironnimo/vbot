"""Chat dependencies, admitted input and live Run state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.chat._effort_epoch import EffortState
from core.chat._prompt_block_epoch import PromptBlockPin
from core.chat._request_inputs import RequestBuildInputs as RequestBuildInputs
from core.chat._run_permissions import RunPermissions, live_run_permission_boundary
from core.chat._session_snapshot import _SessionSnapshot
from core.chat._step_outcomes import _ToolProgress
from core.chat._stream_draft import StreamDraft
from core.chat._tool_epoch import LiveToolCatalog, ToolChange, ToolEpochView
from core.chat.content_blocks import ContentBlock, MediaBlock, direct_inputs_suffix
from core.chat.errors import ChatError
from core.chat.messages import (
    ChatMessage,
    InputOrigin,
    JsonObject,
    MessageSender,
    ReplySurface,
)
from core.chat.model_resolution import parse_model_with_connection
from core.chat.recovery import RecoveryBudget
from core.chat.usage import RequestContextUsage
from core.chat.wire_shaping import RequestImageBudget
from core.computers import normalize_execution
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory
from core.json_documents import documents_written
from core.permissions import PermissionBoundary
from core.projects import AgentOverrides, FolderInstructions
from core.projects.instructions import SshFolderInstructions
from core.prompts import PinnedSkillCatalog, ProjectPromptContext
from core.providers.accounts import ConnectionRef, split_connection_id
from core.providers.adapter import TerminalOutcome
from core.providers.reasoning import ReasoningReplayPolicy
from core.runs import Run
from core.secrets.agent_secrets import EMPTY_MASKER
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SESSION_GOAL_OPEN_STATUSES,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    ChatSession,
    PromptStateSnapshot,
    SessionAddress,
    SessionReadCursor,
    TemporarySessionBinding,
)
from core.tools import ToolContract
from core.tools.file_state import FileRead
from core.tools.update_plan import SessionPlans, StoredPlan
from core.usage import CacheProbe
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
    from core.chat._request_targets import _ChainRoute
    from core.extensions import ExtensionRegistry
    from core.models.models import ModelRegistry
    from core.projects import AgentResolver, ProjectStore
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
    close_primary_adapter: Callable[[], Awaitable[None]]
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
