"""Session addresses, metadata keys and immutable read records."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from core.runs import RunExecutionOwner

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage, ReplySurface
    from core.computers.ssh import SshDirectory
    from core.projects import AgentOverrides
    from core.runs import RunContinuationSource


JsonObject = dict[str, Any]
# Visible candidates, newest first: (Usage call id, message id, Model, reported output count).


@dataclass(frozen=True)
class ToolResultPayload:
    """One JSON payload a Tool attached to its call's result.

    ``payload_id`` is an opaque safe token; ``owner_name`` names the owner that
    alone may load the payload again: the Tool's Extension, or ``tool:<name>``
    for a built-in Tool.
    """

    payload_id: str
    owner_name: str
    payload_json: str
    # Filled only by SessionStore, before its write transaction. The original
    # JSON remains in memory for attachment reachability; only ciphertext is stored.
    sealed_payload: str | None = None


@dataclass(frozen=True)
class ToolResultFacts:
    """What Chat reports about one Tool Result when it persists it.

    ``status`` is the Tool call's terminal status (``completed``, ``failed`` or
    ``cancelled``); the other fields repeat the result envelope's outcome so
    normal Chat writes need no Tool-output parsing. Imported or historical
    Results without scalar facts decode a valid envelope once. ``payloads``
    and the matching ``invocation_key`` settle with the Result transaction.
    """

    status: str
    ok: bool | None = None
    error_code: str | None = None
    error_retryable: bool | None = None
    error_attempts: int | None = None
    payloads: tuple[ToolResultPayload, ...] = ()
    invocation_key: int | None = None


@dataclass(frozen=True)
class SessionToolInvocation:
    """One own Tool dispatch, including work without a stored Result."""

    invocation_key: int
    run_id: str | None
    name: str
    started_at: str
    status: str
    result_ok: bool | None
    error_code: str | None
    duration_ms: int | None
    source_revision: int


@dataclass(frozen=True)
class SessionToolInvocationBatch:
    revision: int
    invocations: tuple[SessionToolInvocation, ...]


@dataclass(frozen=True)
class PromptStateSnapshot:
    """One transaction's view of the live Session's prompt inputs."""

    pins: dict[str, JsonObject]
    seen_skills: frozenset[str] | None
    affinity_id: str
    generation_id: str


class PromptPinCandidate(NamedTuple):
    value: JsonObject
    accept: Callable[[JsonObject], bool]


@dataclass(frozen=True)
class SeenSkillsUpdate:
    """One change to the Skills a Session has seen.

    A Session without a recorded set starts from ``baseline`` (every Skill
    offered so far, announced or not); afterwards only ``added`` is merged in.
    """

    baseline: tuple[str, ...]
    added: tuple[str, ...] = ()


@dataclass(frozen=True)
class PromptEpoch:
    """The prompt state a committed Compaction checkpoint starts.

    ``pins`` sets each named pin slot, ``None`` removing it; slots not named
    keep their value. ``seen_skills``, when given, replaces the seen Skills.
    """

    pins: Mapping[str, JsonObject | None]
    seen_skills: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SessionRunAdmission:
    """One Run to admit into a Session before it writes output.

    ``owner`` binds an Extension-owned execution to the Session's temporary
    binding in the same transaction; ``input_id`` names the owner input the Run
    answers, at most once per Session. ``expected_generation_id`` requires that
    exact live generation; without it, admission may create a missing Session.
    """

    run_id: str
    run_kind: str
    started_at: str
    work_id: str | None = None
    contributes_to_activity: bool = True
    owner: RunExecutionOwner | None = None
    input_id: str | None = None
    owner_carrier: tuple[ChatMessage, str, str] | None = None
    expected_generation_id: str | None = None
    # The working Project a Session this admission creates starts in.
    working_project_id: str | None = None
    # An ordinary Accessor input claimed atomically with this Run's admission.
    accessor_input_id: str | None = None
    schedule_id: str | None = None
    notification_policy: str = "all"
    notification_eligible: bool = False
    schedule_scope: str | None = None
    run_overrides: AgentOverrides | None = None
    parent_source: RunContinuationSource | None = None
    history_edit: bool = False
    auto_resume_of: str | None = None
    retry_of: str | None = None


@dataclass(frozen=True)
class SessionRunCompletion:
    run_id: str
    status: str
    timing: JsonObject
    iteration_count: int
    work_id: str | None = None
    change_stats: JsonObject | None = None
    completion_reason: str | None = None
    contributes_to_activity: bool = True
    notification_policy: str | None = None
    cancelled_by_user: bool = False
    approval_pending_at_cancel: bool | None = None
    expected_generation_id: str | None = None


BOOTSTRAP_WORK_ID_PREFIX = "boot_work"


@dataclass(frozen=True)
class BootstrapRunReceipt:
    """Admission and terminal evidence retained after the Session is removed."""

    run_id: str
    session_id: str
    status: str
    completed_at: str | None


SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SESSION_TITLE_KEY = "title"
SESSION_AUTO_TITLE_KEY = "auto_title"
SESSION_TITLE_FOLLOWUP_KEY = "auto_title_followup"
SESSION_AUTO_TITLE_INITIALIZED_KEY = "auto_title_initialized"
SESSION_TITLE_MAX_LENGTH = 200
FORK_SOURCE_META_KEY = "fork_source"
# The Sub-Agent Session marker and its Parent link (``subagent_parent``).
SUBAGENT_SESSION_META_KEY = "is_subagent_session"
SUBAGENT_PARENT_META_KEY = "subagent_parent"
# Historical metadata, retained and stripped on forks.
SUBAGENT_TAKEN_OVER_AT_META_KEY = "subagent_taken_over_at"
SUBAGENT_REPLY_TARGET_META_KEY = "subagent_reply_target"
SESSION_RUN_KINDS_META_KEY = "run_kinds"
# Marks an Ephemeral Session: set when it is created, never current, listed or
# recalled, and deleted permanently after EPHEMERAL_SESSION_LIFETIME without
# activity (owner of the expiry: ``core/archive``).
SESSION_EPHEMERAL_META_KEY = "ephemeral"
# Marks a persistent same-scope fork created for a side conversation.
SESSION_SIDE_CHAT_META_KEY = "side_chat"
# Spaces distinguish a payload-free popup launch from every Accessor input id.
SIDE_CHAT_LAUNCH_PREFIX = "side chat: "
EPHEMERAL_SESSION_LIFETIME = timedelta(hours=24)
# The Session's working Project: its address Project, or for a Session of an
# Identity Agent the Project chosen when it was created (absent: the Workspace).
# Sessions manage it; a metadata write may repeat it but never change it.
SESSION_WORKING_PROJECT_META_KEY = "working_project_id"
# The Session goal the user set with /goal (owner: ``core/automation/goals.py``).
# Chat grants the ``update_goal`` Tool while its status is an open one.
SESSION_GOAL_META_KEY = "goal"
SESSION_GOAL_OPEN_STATUSES = frozenset({"active", "blocked", "paused"})
# The System Reminder that sets the goal; Chat keeps the latest one across
# Compaction while the goal is open.
SESSION_GOAL_NOTE_PREFIX = "The user set a goal for this session with /goal:"


class WorkingProjectDefault(Enum):
    """The working Project choice of a creator that names none."""

    AGENT_DEFAULT = "agent_default"


# A new Session of an Identity Agent starts in the Agent's default Project.
AGENT_DEFAULT_PROJECT: Final = WorkingProjectDefault.AGENT_DEFAULT
# The working Project a creator asks for: a Project id, ``None`` for the
# Workspace, or the Agent's default Project.
type WorkingProjectChoice = str | None | Literal[WorkingProjectDefault.AGENT_DEFAULT]
SESSION_FORK_ALWAYS_STRIP_META_KEYS = frozenset(
    {
        "source_channel_id",
        "input_source_id",
        "user_steered",
        "app_chat_launch_id",
        "live_assistant_owner",
        "platform",
        "platform_conv_id",
        "last_reply_target",
        SUBAGENT_SESSION_META_KEY,
        SUBAGENT_PARENT_META_KEY,
        SUBAGENT_TAKEN_OVER_AT_META_KEY,
        SUBAGENT_REPLY_TARGET_META_KEY,
        "reflection_counters",
        "scratch_announced",
        SESSION_RUN_KINDS_META_KEY,
        SESSION_GOAL_META_KEY,
        SESSION_EPHEMERAL_META_KEY,
        SESSION_SIDE_CHAT_META_KEY,
        # The plan of the source's Agent (owner: ``core/tools/update_plan.py``).
        "plan",
    }
)
# Prompt pin slots rendered from the Session's Agent: its Skill catalog, SOUL
# block, pinned-memory text, Tool definitions, Tool and Extension prompt block
# texts, thinking effort, and Workspace-less Agent body. A fork or move into another
# scope drops them, together with the seen Skills, and starts a new prompt-cache
# affinity, so the destination renders its own Agent's snapshots instead of the
# source's.
AGENT_BOUND_PROMPT_PIN_SLOTS = frozenset(
    {
        "pinned_skill_catalog",
        "pinned_soul_context",
        "pinned_memory_files",
        "pinned_tool_definitions",
        "pinned_dynamic_blocks",
        "pinned_thinking_effort",
        "pinned_agent_body",
    }
)
SKILL_CONTEXT_NOTE_PREFIX = "[skill-context] "
SKILL_TOOL_MESSAGE_NAME = "skill"
SKILL_TOOL_LOADED_STATUS = "loaded"
PROJECT_TOOL_MESSAGE_NAME = "project"
PROJECT_TOOL_LOADED_STATUS = "loaded"
CHANNEL_MESSAGE_NOTE_PREFIX = "[channel-message] "
IMPORT_REMINDER_PREFIX = "[imported-conversation] "
SKILL_AVAILABLE_NOTE_PREFIX = "[skill-available] "
# A Tool that became available, was removed or changed after the Session pinned
# its Tool definitions; the JSON payload follows the prefix (``core.chat._tool_epoch``).
TOOL_CHANGE_NOTE_PREFIX = "[tool-change] "
# Tool or Extension prompt blocks that changed after the Session pinned their
# texts; the JSON payload follows the prefix (``core.chat._prompt_block_epoch``).
PROMPT_BLOCK_CHANGE_NOTE_PREFIX = "[prompt-block-change] "
# The thinking effort a Session's requests use from this point of its prompt
# epoch on; the JSON payload follows the prefix (``core.chat._effort_epoch``).
EFFORT_CHANGE_NOTE_PREFIX = "[effort-change] "
_CHAT_HISTORY_CURSOR_PREFIX = "vh1."


@dataclass(frozen=True)
class SessionAddress:
    project_id: str | None
    agent_id: str
    session_id: str


@dataclass(frozen=True)
class AccessorInputRecord:
    """An accepted ordinary Accessor input and its durable execution disposition.

    ``payload`` is opaque Chat-owned execution context; the immutable original
    request hash detects conflicting retries even after a queued input is edited.
    Receipts follow their Session generation through moves and are not inherited.
    """

    input_id: str
    address: SessionAddress
    generation_id: str
    request_hash: str
    payload: JsonObject
    queue_id: str
    state: str
    run_id: str | None
    created_at: str
    live: bool
    run_status: str | None = None
    attachment_ids: tuple[str, ...] = ()
    fallback_notes: tuple[ChatMessage, ...] = ()
    task_input: bool = False
    owned_chat: tuple[str, str, str, str] | None = None
    ephemeral: bool = False


@dataclass(frozen=True)
class SessionIdentityReferenceUpdate:
    address: SessionAddress
    previous_parent: JsonObject
    updated_parent: JsonObject


@dataclass(frozen=True)
class TemporarySessionBinding:
    address: SessionAddress
    generation_id: str
    owner_name: str
    group_id: str
    participant_id: str
    config: JsonObject


@dataclass(frozen=True)
class OwnedSessionSummary:
    """One live owner-managed Session projected for derived consumers.

    ``summary`` carries the fields of the requesting projection (Session list
    or Statistics). The group title and participant labels are display values.
    They never grant access.
    """

    address: SessionAddress
    owner_name: str
    group_id: str
    group_title: str | None
    participant_id: str
    participant_name: str | None
    model: str | None
    summary: JsonObject


# The append API also accepts plain tuples from existing callers.
type DeliveryReceiptFields = tuple[int, str, str, str, str]


class DeliveryReceiptWrite(NamedTuple):
    """A delivery linked to a carrier by its index within this append."""

    carrier_index: int
    receipt_id: str
    content_hash: str
    effect_kind: str
    carrier_kind: str


@dataclass(frozen=True)
class DeliveryReceipt:
    receipt_id: str
    content_hash: str
    effect_kind: str
    carrier_location: JsonObject


@dataclass(frozen=True)
class OwnedRunRecord:
    """Canonical execution attribution; never part of copied Message context."""

    record_key: int
    address: SessionAddress
    generation_id: str
    run_id: str
    owner: RunExecutionOwner
    start_sequence: int
    terminal_status: str | None
    terminal_sequence: int | None
    input_id: str | None = None
    completion_reason: str | None = None


@dataclass(frozen=True)
class SessionRunRecord:
    """One Run the Session itself admitted, with its canonical completion facts.

    ``status`` is ``running`` until the Run finishes; the completion fields are
    ``None`` while it runs. ``timing_started_at`` is the measured start when the
    Run reported one, else ``None``.
    """

    run_id: str
    run_kind: str
    status: str
    started_at: str
    completed_at: str | None
    duration_ms: int | None
    timing_started_at: str | None
    completion_reason: str | None
    iteration_count: int | None
    changed_files: int | None
    lines_added: int | None
    lines_removed: int | None


@dataclass(frozen=True)
class RecoveredRun:
    """A Run a previous process left running, which restart recovery settled interrupted."""

    address: SessionAddress
    run_id: str
    run_kind: str
    started_at: str
    iteration_count: int
    #: The approval request the Run waited for when the process stopped.
    unanswered_approval: JsonObject | None = None


@dataclass(frozen=True)
class ClosedTerminalRecord:
    """An Agent-attached interactive Terminal that was open when vBot stopped."""

    terminal_id: str
    address: SessionAddress
    generation_id: str
    call_name: str
    program: str
    computer_id: str
    started_at: str


@dataclass(frozen=True)
class RunRetryCandidate:
    """A failed or interrupted turn whose stored work can still be continued."""

    run_id: str
    run_kind: str
    work_id: str | None
    schedule_id: str | None
    schedule_scope: str | None
    contributes_to_activity: bool
    reply_surface: ReplySurface | None
    parent_source: RunContinuationSource | None = None


@dataclass(frozen=True)
class AutoResumeCandidate:
    """One interrupted working Run eligible for automatic continuation after restart."""

    address: SessionAddress
    generation_id: str
    run_id: str
    run_kind: str
    work_id: str | None
    schedule_id: str | None
    contributes_to_activity: bool
    subagent_parent_id: str | None = None
    subagent_title: str | None = None
    parent_address: SessionAddress | None = None
    parent_generation_id: str | None = None
    subagent_reply_target: str | None = None
    has_active_goal: bool = False


@dataclass(frozen=True)
class SkippedSubAgentResume:
    """A Sub-Agent Run interrupted by restart that did not qualify for Auto-Resume."""

    subagent_id: str
    title: str | None
    address: SessionAddress
    parent_address: SessionAddress
    parent_generation_id: str | None


@dataclass(frozen=True)
class IdleActiveGoalCandidate:
    """An active Session Goal whose Session had no interrupted Run of its own."""

    address: SessionAddress
    generation_id: str
    has_pending_wake: bool


@dataclass(frozen=True)
class AutoResumeRecoverySnapshot:
    """Durable restart-recovery state claimed once per startup."""

    candidates: tuple[AutoResumeCandidate, ...]
    skipped_subagents: tuple[SkippedSubAgentResume, ...]
    closed_terminals: tuple[ClosedTerminalRecord, ...]
    idle_active_goals: tuple[IdleActiveGoalCandidate, ...]


@dataclass(frozen=True)
class SessionReadCursor:
    """Where a reader stopped: the next sequence and the entry just before it."""

    generation_id: str
    history_revision: int
    next_seq: int
    last_message_id: str | None


@dataclass(frozen=True)
class RunHistoryPrefix:
    """Session-wide facts from current entries omitted at a Compaction boundary."""

    checkpoints: int = 0
    image_count: int = 0
    highest_image_reference: int = 0
    project_id: str | None = None
    import_sources: frozenset[str] = frozenset()
    transition_seen: bool = False


@dataclass(frozen=True)
class SessionRunHistory:
    """The current entries a Run needs, their canonical positions and own-audit spend."""

    messages: list[ChatMessage]
    sequences: tuple[int, ...]
    cursor: SessionReadCursor
    usage: JsonObject
    prefix: RunHistoryPrefix


@dataclass(frozen=True)
class SessionReadBatch:
    """Records read after a cursor, from one snapshot.

    ``messages`` are the Session's own new entries in seq order, superseded
    ones included (the audit view). ``active_messages`` is the current view
    after the cursor: all of it on a full load. Its first ``inherited_count``
    Messages precede the Session's fork point, so a fork's own conversation is
    ``active_messages[inherited_count:]``. ``active_owned`` marks entries stored
    by this Session rather than read through lineage, including materialized
    copies; those copies still precede the audit fork point. ``active_sequences``
    gives their canonical positions in the current view, not array indices.
    """

    messages: tuple[ChatMessage, ...]
    cursor: SessionReadCursor
    active_messages: tuple[ChatMessage, ...] = ()
    inherited_count: int = 0
    active_owned: tuple[bool, ...] = ()
    active_sequences: tuple[int, ...] = ()


@dataclass(frozen=True)
class SessionToolResultText:
    """One stored Tool Result the Model received, with the arguments of its call as JSON text."""

    arguments_json: str
    content: str


@dataclass(frozen=True)
class SessionMessagePage:
    messages: tuple[ChatMessage, ...]
    has_more: bool
    editable_sequences: frozenset[int] = frozenset()
    before_cursor: str | None = None
    record_sequences: tuple[int, ...] = ()
    record_run_ids: tuple[str | None, ...] = ()
    fork_point: int = 0  # Earlier sequences are inherited, even after materialization.
    # Internal fold inputs only for children outside a requested Timeline window.
    timeline_structure: tuple[JsonObject, ...] = ()

    @property
    def editable_message_ids(self) -> frozenset[str]:
        """Public ids an edit can address on this page; sequence identifies the row."""
        return frozenset(
            message.id
            for seq, message in zip(self.record_sequences, self.messages, strict=True)
            if seq in self.editable_sequences
        )


@dataclass(frozen=True)
class SessionBackgroundRecord:
    """One active Note or Tool Result, reduced to what a status fold reads."""

    role: str
    name: str | None
    content: str | None


@dataclass(frozen=True)
class SessionChatHistorySnapshot:
    """One History page and whole-Session facts from a single read.

    ``command_statuses`` holds the Session's own recorded terminal command
    outcomes, limited to the appended range on an incremental snapshot.
    ``unchanged`` marks an ``after`` read already at the Session's
    end when the caller asked to skip it: the page is empty, and usage, context
    and command statuses were not read.
    """

    page: SessionMessagePage
    session_usage: JsonObject
    context_messages: tuple[ChatMessage, ...]
    command_statuses: dict[str, str]
    generation_id: str = ""
    after_cursor: str = ""
    incremental: bool = False
    has_newer: bool = False
    runs: tuple[JsonObject, ...] = ()
    retry: RunRetryCandidate | None = None
    unchanged: bool = False
    run_usage: JsonObject | None = None
    output_speed: JsonObject | None = None
    output_latency: JsonObject | None = None


@dataclass(frozen=True)
class SessionStatusSnapshot:
    """Whole-Session status facts; ``context_messages`` are the Context projection inputs."""

    first_message_at: str | None
    user_message_count: int
    latest_assistant_usage: JsonObject | None
    session_usage: JsonObject
    context_messages: tuple[ChatMessage, ...]


@dataclass(frozen=True)
class SessionRunResult:
    assistant: ChatMessage | None
    summary: ChatMessage
    latest_tool_name: str | None
    # The latest response can be a Tool call after the last text answer.
    latest_model: str | None
    latest_thinking_effort: str | None


# How Session Recall treats one live Session: an ordinary conversation, a
# delegated Sub-Agent Session searched only on request, or an internal Session
# (reflection, system-only) that search never returns.
SessionRecallVisibility = Literal["conversation", "subagent", "hidden"]


def recall_visibilities(*, include_subagents: bool) -> tuple[SessionRecallVisibility, ...]:
    """Return the Recall visibilities one search admits."""
    return ("conversation", "subagent") if include_subagents else ("conversation",)


@dataclass(frozen=True)
class SessionWorkingProject:
    """A Session's Project and whether its original Project is still archived.

    An archived binding stays unavailable after its archive is purged, even when
    another Project reuses the public id. Only restoring that original clears it.
    """

    project_id: str | None
    archived: bool = False
    ssh_directory: SshDirectory | None = None
    generation_id: str | None = None


@dataclass(frozen=True)
class SubagentAnswerHandoff:
    child: SessionAddress
    generation_id: str
    run_id: str
    run_kind: str
    parent_generation_id: str
    status: str = "completed"
    completion_reason: str | None = None
    resumed: bool = False


@dataclass(frozen=True)
class SubagentLinkSnapshot:
    """A Parent link, its Session generations and latest turn outcome from one snapshot.

    An incomplete link has an empty ``subagent_id`` or Parent address part.
    """

    subagent_id: str
    parent: SessionAddress
    title: str
    reply_target: str
    parent_generation_id: str | None
    generation_id: str | None = None
    last_run_status: str | None = None
    last_run_reason: str | None = None


@dataclass(frozen=True)
class SessionDescriptorSource:
    """What a Recall result needs to describe one live Session."""

    metadata: JsonObject
    recall_visibility: SessionRecallVisibility
    generation_id: str | None = None


@dataclass(frozen=True)
class SessionConversationMessage:
    """Bounded public conversation text, without Tool payloads or Reasoning."""

    sequence: int
    message_id: str
    role: str
    timestamp: str
    text: str
    truncated: bool
    sender_kind: str | None = None
    sender_id: str | None = None
    subagent_reply_target: str | None = None

    # Trusted ingress facts for consumers that distinguish requests from consent.
    sender_role: str | None = None
    run_kind: str | None = None
    schedule_id: str | None = None
    input_source_id: str | None = None
    run_id: str | None = None
    cron_approval_scope: str | None = None


@dataclass(frozen=True)
class SessionConversationPage:
    """A generation-checked current-view page and its latest task/completion."""

    generation_id: str
    history_revision: int
    next_sequence: int
    cursor_floor_sequence: int
    messages: tuple[SessionConversationMessage, ...]
    latest_user: SessionConversationMessage | None
    latest_message_sequence: int | None
    latest_response_sequence: int | None
    latest_completion_sequence: int | None
    latest_completion_status: str | None
    has_more: bool
    # Latest canonical User carrier, including peer and text-empty inputs;
    # unlike latest_user, this is ingress provenance, not the human task.
    latest_input: SessionConversationMessage | None = None


@dataclass(frozen=True)
class SessionHistoryRevision:
    """Canonical history version and Recall visibility of one live Session.

    ``creation_order`` increases with every created Session generation, so the
    larger value is the newer Session; projections use it to report inherited
    history for the newest Session that shows it, as store search does.
    """

    address: SessionAddress
    generation_id: str
    history_revision: int
    recall_visibility: SessionRecallVisibility
    creation_order: int


SessionSearchOrder = Literal["relevance", "newest", "oldest"]


@dataclass(frozen=True)
class SessionSearchHit:
    """One active Message whose conversation text matched a Session search.

    ``text`` is the Message's conversation text; ``rank`` is its bm25 rank for
    relevance-ordered FTS searches and ``0.0`` otherwise.
    """

    address: SessionAddress
    message_id: str
    role: str
    timestamp: str
    text: str
    rank: float
    message_index: int | None = None
    run_id: str | None = None


class TimelineSearchView(NamedTuple):
    """History continuity and exclusive entry bound captured with one search page."""

    generation_id: str
    floor_sequence: int
    floor_revision: int
    end_sequence: int


@dataclass(frozen=True)
class SessionSearchResult:
    """Exactly matching Messages of one Session search, in the requested order.

    ``complete`` is false when the candidate budget ended before the search
    found its limit or ran out of candidates, so more matches may exist.
    ``method`` names what enumerated candidates; ``fallback_reason`` says why a
    requested FTS search scanned instead: ``fts_unavailable``, ``fts_error``,
    ``tool_inclusive`` (no indexed Tool-inclusive hit), or ``timeline_substring``
    (no usable trigram anchor for the displayed Session).
    """

    hits: tuple[SessionSearchHit, ...]
    complete: bool
    method: Literal["fts", "scan"]
    fallback_reason: str | None = None
    rank_revision: str | None = None
    agent_revisions: tuple[SessionHistoryRevision, ...] = ()
    next_candidate: tuple[str, int] | None = None
    timeline_view: TimelineSearchView | None = None


@dataclass(frozen=True)
class SessionListFilters:
    """Which Sessions a Session list shows.

    With ``split_pinned``, pinned Sessions leave the activity order and its
    pages: they arrive in ``SessionListPage.pinned``, whatever the other
    filters hide, and ``total_count`` counts them on every page.
    """

    include_subagents: bool = True
    include_memory_reflections: bool = True
    include_skill_reflections: bool = True
    include_cron: bool = True
    include_channels: bool = True
    split_pinned: bool = False
    parent: SessionAddress | None = None


@dataclass(frozen=True)
class SessionListCursor:
    """Each order continues after its own timestamp and address, or is exhausted."""

    activity: tuple[str, SessionAddress] | None
    pinned: tuple[str, SessionAddress] | None = None


@dataclass(frozen=True)
class SessionListPage:
    sessions: tuple[JsonObject, ...]
    next_cursor: SessionListCursor | None
    total_count: int
    pinned: tuple[JsonObject, ...] = ()


@dataclass(frozen=True)
class SessionProjectGrouping:
    """How a Session list groups live Sessions of every Agent by Working Project.

    ``project_ids`` are the registered Projects. A Session working in none of
    them (the Workspace, or a Project no longer registered) belongs to the
    ``None`` group. Global-scope Sessions of ``excluded_agent_ids`` (the
    built-in Agents) are left out of every group.
    """

    project_ids: tuple[str, ...]
    excluded_agent_ids: tuple[str, ...] = ()
