"""Tool calls, execution group inputs and the callback contracts shared with ToolContext."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from core.computers import normalize_execution
from core.permissions import (
    ApprovalRequirement,
    PermissionBoundary,
)
from core.runs import RunExecutionOwner, RunKind
from core.runs.run import ApprovalAnswer
from core.skills.policy import SkillPackageRef
from core.tools.change_tracker import ChangeTracker
from core.tools.contracts import JsonObject, ToolContract

if TYPE_CHECKING:
    from core.agents._types import ScopedDelegationBinding
    from core.chat.messages import ReplySurface
    from core.computers.ssh import SshDirectory
    from core.memory import MemoryPromptMode
    from core.sessions import SessionToolResultText
    from core.tools._tool_context import ToolContext

ToolEmitHook = Callable[[str, JsonObject], None | Awaitable[None]]
ToolCancellationHook = Callable[[], bool]
# A cancel callback may return an awaitable; the Run awaits it within its
# cancellation cleanup budget before it ends (``core.runs.Run.request_cancel``).
ToolCancelCallback = Callable[[], Awaitable[object] | None]
ToolCancelRegistrationHook = Callable[[ToolCancelCallback], None]
ToolCancelCheckHook = Callable[[], bool]
ToolCallCancelRegistrar = Callable[[str, ToolCancelCallback], None]
ToolCallCancelCheck = Callable[[str], bool]
ToolNoteHook = Callable[[str], None]
ToolApprovalHook = Callable[
    ["ToolContext", str, Sequence[ApprovalRequirement], JsonObject, Path | PurePosixPath | None],
    Awaitable[ApprovalAnswer],
]
ToolApprovalRefreshHook = Callable[[bool], Awaitable[tuple[PermissionBoundary, JsonObject]]]
ToolApprovalWaitHook = Callable[[Awaitable[Any]], Awaitable[Any]]
# Given a Tool, how to wait for its unfinished earlier calls; None when there are none.
ToolEarlierCallsHook = Callable[[str], Callable[[], Awaitable[object]] | None]


# (skill_name, wrapped_content, loaded_package) -> newly_activated. The content
# feeds epoch deduplication; the Tool Result carries the durable activation.
ToolSkillActivationHook = Callable[[str, str, SkillPackageRef | None], bool]
ToolCallSkillActivationHook = Callable[[str, str, str, SkillPackageRef | None], bool]
ToolResultPersistedCallback = Callable[[], None]
ToolResultPersistedHook = Callable[[ToolResultPersistedCallback], None]
ToolCallResultPersistedRegistrar = Callable[[str, ToolResultPersistedCallback], None]
ToolDeliveryReceipt = tuple[str, str, str]
ToolDeliveryReceiptHook = Callable[[str, ToolDeliveryReceipt], None]
ToolTurnEndHook = Callable[[str], None]
# (tool_call_id, registry names) for the Tools a successful ``load_tools`` call
# loaded; Chat records them with that call's Tool Result.
ToolLoadHook = Callable[[str, Sequence[str]], None]
# (tool_call_id, absolute paths) of the files and folders a call worked in;
# Chat gives the Agent the folder instructions governing them.
type WorkedPath = Path | tuple[str, str]
ToolWorkedPathsHook = Callable[[str, Sequence[WorkedPath]], None]
# (tool_call_id, tool_name, payload) -> payload_id. Chat stages the payload and
# persists it with this call's Tool Result in the same Session transaction.
ToolResultPayloadHook = Callable[[str, str, Any], str]
# The Session's stored Tool Results as the Model received them, newest first; with
# a canonical timestamp, only those of calls that started after it.
type ToolReceivedResultsHook = Callable[[str | None], Iterable[SessionToolResultText]]

ToolCallHook = Callable[["ToolContext", str, JsonObject, Sequence[Any]], Awaitable[JsonObject]]


@dataclass(frozen=True)
class ToolCall:
    """A provider-requested tool invocation to schedule."""

    id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class ToolExecutionConfig:
    """Runtime fields shared by every tool call in one execution group."""

    agent_id: str
    session_id: str
    run_id: str
    workspace: Path
    vbot_root: Path
    data_root: Path
    # See ``ToolContext.permissions``.
    permissions: PermissionBoundary = field(repr=False, compare=False)
    # Canonical immutable Session generation; no read authority without one.
    session_generation_id: str | None = None
    approval_hook: ToolApprovalHook | None = field(default=None, repr=False, compare=False)
    approval_refresh_hook: ToolApprovalRefreshHook | None = field(
        default=None, repr=False, compare=False
    )
    execution: JsonObject = field(default_factory=lambda: normalize_execution(None))
    # Completed Agentic Loop Iteration that produced this execution group.
    iteration_number: int = 0
    agent_model: str | None = None
    agent_thinking_effort: str | None = None
    execution_owner: RunExecutionOwner | None = field(default=None, repr=False)
    # Working directory for relative-path resolution; ``None`` falls back to
    # ``workspace`` so existing execution groups keep today's behavior. See
    # ``ToolContext.cwd`` for the contract.
    cwd: Path | None = None
    ssh_directory: SshDirectory | None = field(default=None, kw_only=True)
    # Project of the owning run, threaded onto every ``ToolContext`` built from
    # this group. ``None`` is the identity path. See ``ToolContext.project_id``.
    project_id: str | None = None
    # Effective skill project for this group; see ``ToolContext.skill_project_id``.
    skill_project_id: str | None = None
    # Working Project of the owning Run; see ``ToolContext.working_project_id``.
    working_project_id: str | None = None
    memory_prompt_mode: MemoryPromptMode = "agent_user"
    project_memory_enabled: bool = False
    # Agent whose Skills this group works on; see ``ToolContext.skill_agent_id``.
    skill_agent_id: str | None = None
    # Kind of the owning Run; see ``ToolContext.run_kind``.
    run_kind: RunKind | None = None
    direct_user_input: bool = False
    # See ``ToolContext.subagent_session``.
    subagent_session: bool = False
    programmatic: bool = False
    parent_tool_name: str | None = None
    tool_call_hook: ToolCallHook | None = field(default=None, repr=False, compare=False)
    reply_surface: ReplySurface | None = None
    allowed_tools: Sequence[str] | None = None
    emit_hook: ToolEmitHook | None = None
    cancellation_hook: ToolCancellationHook | None = None
    cancel_registration_hook: ToolCancelRegistrationHook | None = None
    cancel_check_hook: ToolCancelCheckHook | None = None
    tool_call_cancel_registrar: ToolCallCancelRegistrar | None = None
    tool_call_cancel_check: ToolCallCancelCheck | None = None
    # The parent call's earlier calls, for a batch whose own calls have no such order.
    earlier_calls_hook: ToolEarlierCallsHook | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    note_hook: ToolNoteHook | None = None
    skill_activation_hook: ToolCallSkillActivationHook | None = None
    tool_call_result_persisted_registrar: ToolCallResultPersistedRegistrar | None = None
    tool_delivery_receipt_registrar: ToolDeliveryReceiptHook | None = None
    tool_turn_end_registrar: ToolTurnEndHook | None = None
    tool_result_payload_registrar: ToolResultPayloadHook | None = None
    allowed_skills: Sequence[str] | None = None
    skill_ceiling: frozenset[str] | None = None
    temporary_agent: bool = field(default=False, kw_only=True)
    skill_env_keys: Sequence[str] = field(default_factory=tuple)
    tool_settings: Mapping[str, Any] | None = None
    delegation_bindings: Mapping[str, str | int] = field(default_factory=dict)
    scoped_delegation_bindings: Mapping[str, ScopedDelegationBinding] | None = field(
        default=None, kw_only=True
    )
    session_tool_grants: Sequence[str] = field(default_factory=tuple)
    # Model-facing contracts of the Tools in this cycle's Model request, by registry
    # name; empty when the group runs without a Model request. On-demand Tools
    # have one before they are loaded, so a direct call runs.
    input_contracts: Mapping[str, ToolContract] = field(default_factory=dict)
    # See ``ToolContext.loadable_tools``; these Tools count as not shown.
    loadable_tools: Mapping[str, JsonObject] = field(default_factory=dict)
    # See ``ToolContext.unloadable_tools``.
    unloadable_tools: Collection[str] = frozenset()
    tool_load_registrar: ToolLoadHook | None = None
    worked_paths_registrar: ToolWorkedPathsHook | None = None
    # See ``ToolContext._received_results_hook``.
    received_results_hook: ToolReceivedResultsHook | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    # Session-scoped file-content tracker for git-style change statistics.
    # ``None`` keeps direct/legacy execution groups without change tracking.
    change_tracker: ChangeTracker | None = field(
        default=None,
        repr=False,
        compare=False,
    )
