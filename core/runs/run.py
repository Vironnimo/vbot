"""One Run: events, cancellation, execution records and terminal state."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from core.event_stream import ReplayEventStream
from core.runs._errors import detached_error, error_message
from core.runs._timeline import RunTimeline
from core.utils.errors import VBotError

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.projects import AgentOverrides
    from core.sessions import SessionAddress

JsonObject = dict[str, Any]
type ApprovalAnswer = bool | Literal["permitted"]
RunExecutor = Callable[["Run"], Awaitable[Any]]
CancelCallback = Callable[[], Any]
type ToolBackgroundReason = Literal["user", "steering"]
type ToolBackgroundCallback = Callable[[ToolBackgroundReason], bool]
# Decides from the final status and result whether a finished Run counts as
# Agent activity (a Session completion the user is told about).
CompletionActivity = Callable[["RunStatus", Any], bool]
# Active runs, queues, and guards key on ``SessionAddress`` (born in
# ``core.sessions``): the project anchor is part of the identity because
# ``session.create`` accepts caller-chosen session ids, so identity ``builder``
# and project ``builder@vbot`` may both own a session named ``main`` and must
# never block/cancel/guard each other. ``project_id`` is ``None`` for an
# identity session. Public lookup methods take an explicit required
# ``project_id`` so no caller can silently fall into the identity scope.
_LOGGER = logging.getLogger("vbot.runs")
DEFAULT_RUN_EVENT_RETENTION_LIMIT = 4096
DEFAULT_RUN_SUBSCRIBER_QUEUE_LIMIT = 4096
DEFAULT_COMPLETED_RUN_RETENTION_LIMIT = 512
DEFAULT_WAITING_WORK_LIMIT = 32
_CANCEL_CLEANUP_TIMEOUT_SECONDS = 5.0

RUN_STARTED_EVENT = "run_started"
USER_MESSAGE_EVENT = "user_message_persisted"
COMPACTION_STARTED_EVENT = "compaction_started"
COMPACTION_ABORTED_EVENT = "compaction_aborted"
COMPACTION_COMPLETED_EVENT = "compaction_completed"
REASONING_EVENT = "reasoning"
ASSISTANT_OUTPUT_DELTA_EVENT = "assistant_output_delta"
REASONING_DELTA_EVENT = "reasoning_delta"
TOOL_CALL_DELTA_EVENT = "tool_call_delta"
STREAM_ATTEMPT_RESTARTED_EVENT = "stream_attempt_restarted"
TOOL_CALL_OUTPUT_EVENT = "tool_call_output"
TOOL_CALL_STARTED_EVENT = "tool_call_started"
TOOL_CALL_RESULT_EVENT = "tool_call_result"
ASSISTANT_OUTPUT_EVENT = "assistant_output"
ERROR_MESSAGE_PERSISTED_EVENT = "error_message_persisted"
MODEL_FALLBACK_ACTIVATED_EVENT = "model_fallback_activated"
GOAL_EVENT_RECORDED_EVENT = "goal_event_recorded"
SUBAGENT_MESSAGE_RECORDED_EVENT = "subagent_message_recorded"
WIDGET_STATE_RECORDED_EVENT = "widget_state_recorded"
MODEL_STEP_USAGE_EVENT = "model_step_usage"
RUN_CHANGE_STATS_EVENT = "run_change_stats"
PROVIDER_HEARTBEAT_EVENT = "provider_heartbeat"
PROVIDER_REQUEST_STATUS_EVENT = "provider_request_status"
PROVIDER_USAGE_LIMIT_WARNING_EVENT = "provider_usage_limit_warning"
RUN_COMPLETED_EVENT = "run_completed"
RUN_FAILED_EVENT = "run_failed"
RUN_CANCELLED_EVENT = "run_cancelled"
RUN_INTERRUPTED_EVENT = "run_interrupted"
TERMINAL_EVENT_TYPES = {
    RUN_COMPLETED_EVENT,
    RUN_FAILED_EVENT,
    RUN_CANCELLED_EVENT,
    RUN_INTERRUPTED_EVENT,
}
# High-rate fragments that only matter to a consumer following the Run live:
# streamed text and Tool argument chunks, Tool output chunks, attempt resets
# and Provider liveness. The authoritative events they build up to follow them
# (``reasoning``, ``assistant_output``, ``tool_call_result``), and none of them
# is Session history.
TRANSIENT_EVENT_TYPES = frozenset(
    {
        ASSISTANT_OUTPUT_DELTA_EVENT,
        REASONING_DELTA_EVENT,
        TOOL_CALL_DELTA_EVENT,
        TOOL_CALL_OUTPUT_EVENT,
        STREAM_ATTEMPT_RESTARTED_EVENT,
        PROVIDER_HEARTBEAT_EVENT,
        "speech_playback",
    }
)
# Replay bound for a terminal Run: the terminal event plus the unbroken run of
# non-transient events right before it. The final Model step ends with at most
# its reasoning, Assistant output, request status, usage and change totals, so
# the settled ending, including the final answer, fits with headroom while
# every retained terminal Run costs O(1) events instead of the live window.
FINISHED_RUN_REPLAY_LIMIT = 16
RUN_AGENT_ACTIVITY_FIELD = "contributes_to_agent_activity"
RUN_KIND_FIELD = "run_kind"


class RunStatus(StrEnum):
    """Terminal and active states for a chat run."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class RunKind(StrEnum):
    """Stable origin category for one admitted Run."""

    USER = "user"
    CHANNEL = "channel"
    CRON = "cron"
    CALENDAR = "calendar"
    REFLECTION = "reflection"
    MEMORY_REFLECTION = "memory_reflection"
    SKILL_REFLECTION = "skill_reflection"
    LIBRARIAN = "librarian"
    # A Live voice call: the voice Agent's recorded call and the backend Agent's
    # answers to the requests the voice Model hands on.
    LIVE = "live"
    SUBAGENT = "subagent"
    SESSION_MESSAGE = "session_message"
    SYSTEM = "system"


# Conversational Runs can switch recipient while running, including user Runs
# whose message_parent call restores Parent-directed final answers.
FORWARDED_RUN_KINDS = frozenset({"subagent", "system", "user", "channel", "session_message"})


# Run kinds that act for the Agent while no person is attending the Session:
# background learning Runs (Reflection reviews and Librarian passes). Tool guards
# and Statistics share this one definition, so a new background kind is added
# here only.
UNATTENDED_RUN_KINDS: frozenset[RunKind] = frozenset(
    {
        RunKind.REFLECTION,
        RunKind.MEMORY_REFLECTION,
        RunKind.SKILL_REFLECTION,
        RunKind.LIBRARIAN,
    }
)


def is_unattended_run_kind(kind: RunKind | str | None) -> bool:
    """Return whether *kind* names an unattended (background learning) Run kind."""
    if kind is None:
        return False
    try:
        return RunKind(kind) in UNATTENDED_RUN_KINDS
    except ValueError:
        return False


class RunError(VBotError):
    """Base error for run coordination failures."""


class ActiveRunError(RunError):
    """Raised when a session already has an active run."""


class RunAdmissionBlockedError(ActiveRunError):
    """Raised when Run activity and a lifecycle admission guard conflict."""


class RunNotFoundError(RunError):
    """Raised when a run id is unknown."""


class RunCancelledError(RunError):
    """Raised when awaiting a cancelled run."""


class RunInterruptedError(RunError):
    """Signal that bounded automatic recovery could not finish a Run."""

    def __init__(self, cause: str, *, result: Any | None = None) -> None:
        super().__init__(f"run interrupted: {cause}")
        self.cause = cause
        self.result = result

    def underlying(self) -> Exception | None:
        """The last failure behind the interruption, past those a fallback chain wrapped."""
        error = self.__cause__
        seen = {id(self)}
        while isinstance(error, RunInterruptedError) and id(error) not in seen:
            seen.add(id(error))
            error = error.__cause__
        if isinstance(error, Exception) and not isinstance(error, RunInterruptedError):
            return error
        return None


class WaitingWorkLimitError(RunError):
    """Raised when accepting more waiting work would exceed a queue limit."""


@dataclass(frozen=True, slots=True)
class WaitingWorkAdmission:
    """One reserved waiting-work slot held before a Run can be enqueued.

    Channel ingress obtains this reservation before downloading media. The
    reservation is either released once work begins or atomically transferred
    to a queued Run, so the shared manager remains the authority for all
    waiting-work capacity.
    """

    id: str
    scope: str


@dataclass(frozen=True, slots=True)
class RunExecutionOwner:
    """Immutable Extension-owned execution identity carried by a Run."""

    extension: str
    group_id: str
    participant_id: str
    generation_id: str
    epoch: str


@dataclass(frozen=True, slots=True)
class RunContinuationSource:
    """Captured continuation settings, without retaining a Run or its authority."""

    agent_id: str
    session_id: str
    project_id: str | None
    generation_id: str | None
    schedule_id: str | None
    notification_policy: Callable[[], str] | None
    completion_activity: CompletionActivity | None
    run_overrides: AgentOverrides | None
    parent_source: RunContinuationSource | None = None
    schedule_scope: str | None = None


@dataclass(frozen=True, slots=True)
class RunAdmission:
    """Immutable admission decisions carried with one inbound Run request.

    Every :meth:`ChatRunManager.start` / :meth:`ChatRunManager.enqueue` call
    supplies these once as one bundle instead of repeating individual kwargs. The
    values are stored unchanged on the created ``Run`` (or its queued item).
    Session persistence validates an optional expected generation at admission.
    """

    working_project_id: str | None = None
    run_kind: RunKind = RunKind.USER
    contributes_to_agent_activity: bool = True
    work_id: str | None = None
    owner: RunExecutionOwner | None = None
    input_id: str | None = None
    accessor_input_id: str | None = None
    # Persist a root Extension delivery in the same commit as its Run.
    owner_carrier: tuple[ChatMessage, str, str] | None = None
    resume_carrier: bool = False
    # Return a settlement callback for one WIP reservation, or defer the head.
    reserve_start: (
        Callable[[RunExecutionOwner], Awaitable[Callable[[Run | None], Awaitable[None]] | None]]
        | None
    ) = None
    # The Session a background review Run examines from its own fork; accessors
    # attribute the review to that Session without reading fork metadata.
    source_session_id: str | None = None
    parent_source: RunContinuationSource | None = None
    expected_session_generation_id: str | None = None
    # Overrides ``contributes_to_agent_activity`` for the finished Run once its
    # outcome is known, before the completion is recorded or announced.
    completion_activity: CompletionActivity | None = None
    schedule_id: str | None = None
    schedule_scope: str | None = None
    run_overrides: AgentOverrides | None = None
    notification_policy: Callable[[], str] | None = None

    # Synchronous, in-memory preparation at the actual start, including Queue
    # drain. May refuse before a Run exists; never retained by the created Run.
    prepare_executor: Callable[[RunExecutor], RunExecutor] | None = None
    # Sessions uses this to serialize ordinary forks against the whole edit Run.
    history_edit: bool = False
    # Interrupted Run id this Run automatically continues after a restart.
    auto_resume_of: str | None = None
    # Manual continuation is valid only while this Run is still the failed tail.
    retry_of: str | None = None


# Module-level singleton so ``admission`` can default without a call at the
# signature (ruff B008); the instance is immutable.
DEFAULT_RUN_ADMISSION = RunAdmission()


@dataclass
class QueuedRunItem:
    """One queued run request waiting for a session turn slot."""

    item_id: str
    display_content: str
    executor: RunExecutor
    internal: bool
    future: asyncio.Future[Run]
    editable: bool = False
    steerable: bool = False
    steering: bool = False
    steering_in_flight: bool = field(default=False, repr=False)
    # Serializes only the final steering append and durable withdrawal for this item.
    steering_commit: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    # Cleared while its append was in flight: it must leave the Queue, not start a Run.
    withdrawn: bool = field(default=False, repr=False)
    admission: RunAdmission = field(default_factory=RunAdmission, repr=False)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    waiting_scope: str | None = field(default=None, repr=False)

    @property
    def abandoned(self) -> bool:
        """Only transient work is abandoned when its waiter cancels."""
        return self.future.cancelled() and self.admission.accessor_input_id is None

    @property
    def parked(self) -> bool:
        owner = self.admission.owner
        return self.admission.reserve_start is not None and owner is not None and not owner.epoch

    def to_dict(self) -> JsonObject:
        """Return a server-safe queued item dictionary."""
        parked = self.parked
        return {
            "id": self.item_id,
            "content": self.display_content,
            "editable": self.editable and not self.steering and not parked,
            "steerable": self.steerable and not parked,
            **({"unavailable": True} if parked else {}),
            "steering": self.steering,
            "internal": self.internal,
            RUN_KIND_FIELD: self.admission.run_kind.value,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RunEvent:
    """Provider-agnostic visible event in a run timeline."""

    sequence: int
    run_id: str
    agent_id: str
    session_id: str
    type: str
    # The project anchor the emitting run executes under (``None`` for an
    # identity run). ``agent_id`` stays bare; the project rides as a sibling
    # field so a consumer can rebuild the outside ``agent@project`` address.
    project_id: str | None = None
    run_kind: RunKind = RunKind.USER
    contributes_to_agent_activity: bool = True
    payload: JsonObject = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> JsonObject:
        """Return a JSON-compatible event dictionary."""
        data: JsonObject = {
            "sequence": self.sequence,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            RUN_KIND_FIELD: self.run_kind.value,
            "type": self.type,
            "payload": dict(self.payload),
            "timestamp": self.timestamp,
        }
        if not self.contributes_to_agent_activity:
            data[RUN_AGENT_ACTIVITY_FIELD] = False
        return data


class _CancelledToolCallSentinel:
    """Internal marker that a per-tool-call cancel was already invoked."""


_CANCELLED_TOOL_CALL = _CancelledToolCallSentinel()


class _ActiveToolCallSentinel:
    """Internal marker for a started call whose cancel callback is not ready yet."""


_ACTIVE_TOOL_CALL = _ActiveToolCallSentinel()


class Run:
    """One execution inside a persisted chat session."""

    def __init__(
        self,
        *,
        run_id: str,
        agent_id: str,
        session_id: str,
        project_id: str | None = None,
        working_project_id: str | None = None,
        run_kind: RunKind = RunKind.USER,
        contributes_to_agent_activity: bool = True,
        work_id: str | None = None,
        execution_owner: RunExecutionOwner | None = None,
        execution_input_id: str | None = None,
        owner_carrier: tuple[ChatMessage, str, str] | None = None,
        accessor_input_id: str | None = None,
        source_session_id: str | None = None,
        parent_source: RunContinuationSource | None = None,
        expected_session_generation_id: str | None = None,
        completion_activity: CompletionActivity | None = None,
        schedule_id: str | None = None,
        schedule_scope: str | None = None,
        run_overrides: AgentOverrides | None = None,
        notification_policy: Callable[[], str] | None = None,
        steering_pending: Callable[[Run], bool] | None = None,
        event_retention_limit: int = DEFAULT_RUN_EVENT_RETENTION_LIMIT,
        subscriber_queue_limit: int = DEFAULT_RUN_SUBSCRIBER_QUEUE_LIMIT,
        history_edit: bool = False,
        auto_resume_of: str | None = None,
        retry_of: str | None = None,
    ) -> None:
        self.id = run_id
        self.agent_id = agent_id
        self.session_id = session_id
        # The project anchor the run executes under (``None`` for an identity
        # run). Carried solely so the executor's session I/O finds the
        # project-scoped transcript path — it is not part of the run/queue key.
        self.project_id = project_id
        self.execution_owner = execution_owner
        self.execution_input_id = execution_input_id
        self.owner_carrier = owner_carrier
        self.accessor_input_id = accessor_input_id
        # Internal working context. This never participates in Session identity,
        # public addressing, events, or queue keys.
        self.working_project_id = working_project_id
        self.run_kind = run_kind
        # Accessors may exclude system work from Agent/Session status while the
        # Run remains fully executable, observable, and persisted.
        self.contributes_to_agent_activity = contributes_to_agent_activity
        # Optional decision that replaces the flag above once the Run finished.
        self.completion_activity = completion_activity
        self.schedule_id = schedule_id
        self.schedule_scope = schedule_scope
        self.notification_policy = notification_policy
        # Stable public correlation for work whose durable result must remain
        # addressable after the in-memory Run has been pruned. It is internal
        # to Run orchestration and is persisted only on the terminal summary.
        self.work_id = work_id
        # Accessor-only attribution of a review Run to the Session it examines.
        self.source_session_id = source_session_id
        self.parent_source = parent_source
        self.expected_session_generation_id = expected_session_generation_id
        self.history_edit = history_edit
        self.auto_resume_of = auto_resume_of
        self.retry_of = retry_of
        self.status = RunStatus.RUNNING
        self.created_at = datetime.now(UTC).isoformat()
        # The current semantic output must survive bounded raw-event replay.
        # Attached readers may retain this object through settlement; late
        # readers reconstruct the finished Run from canonical Session history.
        self.timeline: RunTimeline | None = RunTimeline(run_id, timestamp=self.created_at)
        self._timeline_changed: asyncio.Event | None = None
        self.updated_at = self.created_at
        self.result: Any | None = None
        self.error: BaseException | None = None
        self.cancel_requested = False
        self.cancel_reason: str | None = None
        self.approval_pending_at_cancel: bool | None = None
        # Who asked for the cancel, for the terminal log line only.
        self.cancel_initiator: str | None = None
        self._next_sequence = 1
        self._event_stream = ReplayEventStream[RunEvent](
            event_retention_limit=event_retention_limit,
            subscriber_queue_limit=subscriber_queue_limit,
            sequence_of=lambda event: event.sequence,
            terminal_when=lambda event: event.type in TERMINAL_EVENT_TYPES,
            # Capturing self would keep every pruned Run and its result until cyclic GC.
            on_lagged=lambda: _LOGGER.warning("Evicted lagging run subscriber for run %s", run_id),
        )
        self._done = asyncio.Event()
        self._approval_ids: dict[str, tuple[asyncio.Future[ApprovalAnswer], bool]] = {}
        self._approvals_changed = asyncio.Event()
        # Set once the Run's Session admission committed (or the Run needs none).
        self._admitted = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # ``Task.cancel()`` before a newly created task gets its first event-loop
        # step bypasses the coroutine's try/finally entirely. Keep the task alive
        # for that one step so the manager can mark the Run terminal and release
        # the session; once execution has entered, normal forceful cancellation
        # remains unchanged.
        self._execution_started = False
        self._completion_started = False
        self._cancel_callbacks: list[CancelCallback] = []
        self._completion_finalizers: list[Callable[[RunStatus], Awaitable[None]]] = []
        self._completion_observers: list[Callable[[RunStatus], Awaitable[None]]] | None = []
        self._tool_cancel_callbacks: dict[
            str,
            CancelCallback | _ActiveToolCallSentinel | _CancelledToolCallSentinel,
        ] = {}
        self._cancel_cleanup_futures: set[asyncio.Future[Any]] = set()
        self._cancel_cleanup_deadline: float | None = None
        self._cancel_cleanup_expired = False
        self._started_from_queue_item_id: str | None = None
        # Executor-supplied extras merged into every terminal event payload
        # (e.g. the chat loop's end-of-run session usage totals). Filled by the
        # executor before it returns/raises; the manager merges it alongside
        # ``timing`` regardless of the terminal outcome.
        self.terminal_payload_extras: JsonObject = {}
        # Canonical Agentic Loop iteration count. Chat increments this only
        # after one Model request has returned a response; callers must never
        # reconstruct it from Assistant messages or Tool Calls. Token totals
        # sum the per-turn usage payloads (estimated turns included — the log
        # line cares about magnitude; Statistics owns real-vs-estimated rigor).
        self.iteration_count = 0
        self.tool_call_count = 0
        self.top_level_tool_call_count = 0
        self.tool_call_names: set[str] = set()
        self.memory_write_called = False
        self.input_token_total = 0
        self.output_token_total = 0
        # Executor-supplied facts for the terminal log line: the Model route
        # serving the Run, retried Model requests, partial answers preserved
        # after a broken stream, and whether the Run executes internal work.
        self.model: str | None = None
        self.model_reference: str | None = None  # Exact route while this Run is serving.
        self.thinking_effort: str | None = None
        # Chat captures temporary settings for this Run's automatic follow-ups.
        # They are never Session defaults or changes to the Agent itself.
        self.run_overrides = run_overrides
        self.retry_count = 0
        self.stream_recovery_count = 0
        self.internal = False
        self.compaction_state = "unavailable"
        self._user_compaction_requested = False
        self._tool_background_callbacks: dict[str, ToolBackgroundCallback] = {}
        self._steering_pending = steering_pending

    @classmethod
    def from_completed_history(
        cls,
        address: SessionAddress,
        *,
        run_id: str,
        run_kind: RunKind,
        generation_id: str,
        status: RunStatus = RunStatus.COMPLETED,
        completion_reason: str | None = None,
    ) -> Self:
        """Reconstruct the identity of a Run whose settled result lives in history."""
        run = cls(
            run_id=run_id,
            agent_id=address.agent_id,
            session_id=address.session_id,
            project_id=address.project_id,
            run_kind=run_kind,
            expected_session_generation_id=generation_id,
        )
        run.status = status
        if status == RunStatus.CANCELLED:
            run.cancel_reason = completion_reason
        elif status == RunStatus.INTERRUPTED:
            run.error = RunInterruptedError(completion_reason or "internal")
        run._mark_admitted()
        run._settle()
        return run

    def capture_continuation_source(self) -> RunContinuationSource:
        """Keep this Session's continuation settings beyond completed-Run retention."""
        return RunContinuationSource(
            agent_id=self.agent_id,
            session_id=self.session_id,
            project_id=self.project_id,
            generation_id=self.expected_session_generation_id,
            schedule_id=self.schedule_id,
            schedule_scope=self.schedule_scope,
            notification_policy=self.notification_policy,
            completion_activity=self.completion_activity,
            run_overrides=self.run_overrides,
            parent_source=self.parent_source,
        )

    def controls(self) -> JsonObject:
        """Project live accessor controls; terminal Runs expose no actions."""
        active = self.status == RunStatus.RUNNING and not self.cancel_requested
        return {
            "compaction": self.compaction_state if active else "unavailable",
            "background_tool_call_ids": list(self._tool_background_callbacks) if active else [],
        }

    def set_compaction_state(self, state: str) -> None:
        if self.compaction_state != state:
            self.compaction_state = state
            self.emit("run_controls_changed", self.controls())

    def request_compaction(self) -> bool:
        if self.controls()["compaction"] not in {"idle", "pending", "running"}:
            return False
        if self.compaction_state == "idle":
            self._user_compaction_requested = True
            self.set_compaction_state("pending")
            _LOGGER.debug("Compaction requested (run=%s session=%s)", self.id, self.session_id)
        return True

    def record_tool_call(self, name: str, *, programmatic: bool = False) -> None:
        """Track all admissions for execution and just the outer calls for Chat."""
        self.tool_call_names.add(name)
        self.tool_call_count += 1
        if not programmatic:
            self.top_level_tool_call_count += 1

    def register_tool_background(self, tool_call_id: str, callback: ToolBackgroundCallback) -> None:
        """Offer a Tool wait for release, to the user and to a pending Steer.

        A Tool that declined a Steer for now registers again once it accepts one.
        """
        if (
            self.status != RunStatus.RUNNING
            or self.cancel_requested
            or self.tool_call_cancelled(tool_call_id)
        ):
            return
        # A Tool can reach its wait after the Steer, even while the Model is
        # still streaming. Consult the live selection in case it was withdrawn.
        released = self._has_pending_steering() and self._release_for_steering(
            tool_call_id, callback
        )
        offered = tool_call_id in self._tool_background_callbacks
        if released:
            self._tool_background_callbacks.pop(tool_call_id, None)
        else:
            self._tool_background_callbacks[tool_call_id] = callback
        if released == offered:
            self.emit("run_controls_changed", self.controls())

    def release_tool_waits_for_steering(self) -> None:
        """Release only waits whose Tool accepts an automatic handoff."""
        if not self._tool_background_callbacks or not self._has_pending_steering():
            return
        changed = False
        for tool_call_id in tuple(self._tool_background_callbacks):
            callback = self._tool_background_callbacks.get(tool_call_id)
            if self.cancel_requested:
                break
            if callback is not None and self._release_for_steering(tool_call_id, callback):
                self._tool_background_callbacks.pop(tool_call_id, None)
                changed = True
        if changed:
            self.emit("run_controls_changed", self.controls())

    def _has_pending_steering(self) -> bool:
        return self._steering_pending is not None and self._steering_pending(self)

    def _release_for_steering(self, tool_call_id: str, callback: ToolBackgroundCallback) -> bool:
        try:
            return callback("steering")
        except Exception, asyncio.CancelledError:
            # The input was already accepted. A failed optimization must
            # leave this Tool waiting normally and let siblings proceed.
            _LOGGER.exception(
                "Could not release Tool wait for steering (run=%s tool_call=%s)",
                self.id,
                tool_call_id,
            )
            return False

    def background_tool_call(self, tool_call_id: str) -> bool:
        if (
            self.status != RunStatus.RUNNING
            or self.cancel_requested
            or self.tool_call_cancelled(tool_call_id)
        ):
            return False
        callback = self._tool_background_callbacks.pop(tool_call_id, None)
        if callback is None:
            return False
        accepted = callback("user")
        self.emit("run_controls_changed", self.controls())
        if accepted:
            _LOGGER.debug("Tool background requested (run=%s tool_call=%s)", self.id, tool_call_id)
        return accepted

    @property
    def events(self) -> list[RunEvent]:
        """Return a new list holding the retained replay window.

        Each access copies the window; read :attr:`last_sequence` when only
        the newest sequence is needed.
        """
        return self._event_stream.events

    @property
    def last_sequence(self) -> int:
        """Return the newest emitted event sequence, or 0 before the first event."""
        return self._next_sequence - 1

    @property
    def subscriber_count(self) -> int:
        """Return the number of active live event subscribers."""

        return self._event_stream.subscriber_count

    def set_task(self, task: asyncio.Task[None]) -> None:
        """Attach the background execution task for cancellation."""
        self._task = task

    def add_completion_observer(self, observer: Callable[[RunStatus], Awaitable[None]]) -> bool:
        """Observe the post-commit outcome. Return False if notification has closed."""
        if self.status != RunStatus.RUNNING or self._completion_observers is None:
            return False
        self._completion_observers.append(observer)
        return True

    def add_completion_finalizer(self, finalizer: Callable[[RunStatus], Awaitable[None]]) -> None:
        """Finalize execution after Stop closes, while Run history can still be written."""
        if self.status != RunStatus.RUNNING or self._completion_started:
            return
        self._completion_finalizers.append(finalizer)

    async def finalize_completion(self, status: RunStatus) -> list[str]:
        """Run finalizers before the terminal commit; failures cannot strand a Run."""
        errors = []
        for finalizer in self._completion_finalizers:
            try:
                await finalizer(status)
            except (Exception, asyncio.CancelledError) as exc:
                errors.append(error_message(exc) or type(exc).__name__)
                _LOGGER.exception("Run completion finalizer failed: %s", self.id)
        return errors

    async def notify_completion(self, status: RunStatus) -> list[str]:
        errors = []
        try:
            for observer in self._completion_observers or ():
                try:
                    await observer(status)
                except (Exception, asyncio.CancelledError) as exc:
                    # A notification cannot undo a committed execution result.
                    errors.append(error_message(exc) or type(exc).__name__)
                    _LOGGER.exception("Run completion observer failed: %s", self.id)
        finally:
            # Cancellation cleanup can still yield before terminal publication.
            self._completion_observers = None
        return errors

    def add_cancel_callback(self, callback: CancelCallback) -> None:
        """Register cleanup work to trigger when cancellation is requested."""
        if self.cancel_requested:
            self._schedule_cancel_callback(callback)
            return
        if self.status != RunStatus.RUNNING or self._completion_started:
            # A Run with a frozen outcome can no longer accept a new cancel request.
            return
        self._cancel_callbacks.append(callback)

    def request_cancel(self, reason: str | None = None, *, initiator: str | None = None) -> None:
        """Request best-effort cancellation of this run.

        ``reason`` is the semantic cause Run owners act on; ``initiator`` names
        who asked for settlement's read-state decision and the terminal log line.
        """
        if self.status != RunStatus.RUNNING or self.cancel_requested or self._completion_started:
            return
        self.cancel_reason = reason
        self.cancel_initiator = initiator
        # Cancelling the executor retires its waiters before terminal persistence.
        # A shutdown must remember even one unanswered sibling request.
        self.approval_pending_at_cancel = any(
            not future.done() for future, _ in self._approval_ids.values()
        )
        self.cancel_requested = True
        self._approvals_changed.set()
        # A Run cancel subsumes every still-active per-call cancel. Fire those
        # callbacks before cancelling the executor task so Tool-owned processes,
        # connections, and other resources receive their cleanup signal even
        # when no Run-level owner (such as the TerminalManager) tracks them.
        # Registration order is stable and completed calls have already cleared
        # their entries, so only active calls participate.
        for tool_call_id in list(self._tool_cancel_callbacks):
            self.cancel_tool_call(tool_call_id)
        for callback in list(self._cancel_callbacks):
            self._schedule_cancel_callback(callback)
        if self._task is not None and self._execution_started:
            self._task.cancel()

    def register_tool_cancel(self, tool_call_id: str, callback: CancelCallback) -> None:
        """Register a per-tool-call cancel callback without cancelling the run."""
        if (
            self.cancel_requested
            or self._tool_cancel_callbacks.get(tool_call_id) is _CANCELLED_TOOL_CALL
        ):
            # Close both registration races: a callback may arrive after the
            # whole Run was cancelled or after this started Tool Call received
            # its own early cancel request.
            self._tool_cancel_callbacks[tool_call_id] = _CANCELLED_TOOL_CALL
            self._schedule_cancel_callback(callback)
            return
        if self.status != RunStatus.RUNNING:
            return
        self._tool_cancel_callbacks[tool_call_id] = callback

    def begin_tool_call(self, tool_call_id: str) -> None:
        """Make a started tool call cancellable before its callback is ready."""
        if self.cancel_requested:
            self._tool_cancel_callbacks[tool_call_id] = _CANCELLED_TOOL_CALL
            return
        if self.status != RunStatus.RUNNING:
            return
        self._tool_cancel_callbacks.setdefault(tool_call_id, _ACTIVE_TOOL_CALL)

    def cancel_tool_call(self, tool_call_id: str) -> bool:
        """Cancel a specific tool call without cancelling the run itself."""
        entry = self._tool_cancel_callbacks.get(tool_call_id)
        if entry is None or entry is _CANCELLED_TOOL_CALL:
            return False
        self._tool_cancel_callbacks[tool_call_id] = _CANCELLED_TOOL_CALL
        if self._tool_background_callbacks.pop(tool_call_id, None) is not None:
            self.emit("run_controls_changed", self.controls())
        if entry is not _ACTIVE_TOOL_CALL:
            self._schedule_cancel_callback(cast(CancelCallback, entry))
        return True

    def _schedule_cancel_callback(self, callback: CancelCallback) -> None:
        future = _schedule_callback(callback)
        if future is None:
            return
        if self._cancel_cleanup_expired:
            future.cancel()
            return
        self._cancel_cleanup_futures.add(future)
        future.add_done_callback(self._cancel_cleanup_futures.discard)

    async def _wait_for_cancel_cleanup(self) -> None:
        """Drain async cancellation callbacks within one shared time budget.

        Callbacks may register further cancellation work while an earlier
        callback is completing, so drain snapshots until the owned set is
        empty. Callback failures are logged by their completion callback and do
        not prevent the Run from reaching its terminal cancelled state. At the
        deadline, cancel remaining work without waiting for cancellation-resistant
        callbacks; cleanup remains best effort and the Session can advance.
        """
        loop = asyncio.get_running_loop()
        if self._cancel_cleanup_deadline is None:
            self._cancel_cleanup_deadline = loop.time() + _CANCEL_CLEANUP_TIMEOUT_SECONDS
        deadline = self._cancel_cleanup_deadline
        while self._cancel_cleanup_futures:
            cleanup_futures = tuple(self._cancel_cleanup_futures)
            done, pending = await asyncio.wait(
                cleanup_futures,
                timeout=max(0.0, deadline - loop.time()),
            )
            # Retire settled Futures directly while preserving cleanup work
            # registered by a callback in this snapshot.
            self._cancel_cleanup_futures.difference_update(done)
            if pending or (self._cancel_cleanup_futures and loop.time() >= deadline):
                self._cancel_cleanup_expired = True
                _LOGGER.warning(
                    "Run cancel cleanup timed out (run=%s pending=%d)",
                    self.id,
                    len(self._cancel_cleanup_futures),
                )
                for future in self._cancel_cleanup_futures:
                    future.cancel()
                self._cancel_cleanup_futures.clear()
                return

    def tool_call_cancelled(self, tool_call_id: str) -> bool:
        """Return whether a tool call was user-cancelled."""
        return self._tool_cancel_callbacks.get(tool_call_id) is _CANCELLED_TOOL_CALL

    def clear_tool_cancel(self, tool_call_id: str) -> None:
        """Remove the per-tool-call cancel registry entry."""
        self._tool_cancel_callbacks.pop(tool_call_id, None)
        if self._tool_background_callbacks.pop(tool_call_id, None) is not None:
            self.emit("run_controls_changed", self.controls())

    def raise_if_cancelled(self) -> None:
        """Stop executor progress once cancellation has been requested."""
        if self.cancel_requested:
            raise asyncio.CancelledError

    @property
    def refuses_approvals(self) -> bool:
        """Whether every approval request is refused at once, since nobody answers it.

        Background Runs and a Cron job's Runs, including the follow-ups that report
        their results (user decision 2026-11-30): their Tools get the ordinary
        Permission Rules refusal, and the job's own rules say what they may do.
        """
        return (
            is_unattended_run_kind(self.run_kind)
            or self.run_kind == RunKind.CRON
            or self.schedule_id is not None
        )

    def set_approval_pending(
        self, request_id: str, future: asyncio.Future[ApprovalAnswer] | None
    ) -> None:
        """Publish live approval waits independently of bounded event replay."""
        if future is not None:
            self._approval_ids.setdefault(request_id, (future, False))
        else:
            self._approval_ids.pop(request_id, None)
        self._approvals_changed.set()

    def claim_approval_notice(self, request_id: str) -> bool:
        """Claim one Channel notice while this approval still needs attention."""
        pending = self._approval_ids.get(request_id)
        if (
            self.status != RunStatus.RUNNING
            or self.cancel_requested
            or pending is None
            or pending[0].done()
            or pending[1]
        ):
            return False
        self._approval_ids[request_id] = (pending[0], True)
        return True

    async def watch_approvals(self) -> AsyncGenerator[str]:
        """Observe pending requests, including ones predating this subscriber."""
        while self.status == RunStatus.RUNNING and not self.cancel_requested:
            self._approvals_changed.clear()
            for request_id, (future, announced) in tuple(self._approval_ids.items()):
                if not future.done() and not announced:
                    yield request_id
            await self._approvals_changed.wait()

    def emit(
        self,
        event_type: str,
        payload: JsonObject | None = None,
        *,
        allow_after_cancel: bool = False,
    ) -> RunEvent | None:
        """Append and publish one visible run event.

        After cancellation is requested, only terminal events are forwarded. This
        keeps late provider/tool results from becoming visible. The one deliberate
        escape is ``allow_after_cancel``: an executor may still publish an event
        that settles already published output or activity (a partial answer or
        an announced Compaction) or reports a result the cancel could no longer
        stop from being stored (a committed Compaction checkpoint).
        """
        if self.status != RunStatus.RUNNING and event_type not in TERMINAL_EVENT_TYPES:
            return None
        if (
            self.cancel_requested
            and event_type not in TERMINAL_EVENT_TYPES
            and not allow_after_cancel
        ):
            return None
        if self._user_compaction_requested and event_type in {
            COMPACTION_STARTED_EVENT,
            COMPACTION_ABORTED_EVENT,
            COMPACTION_COMPLETED_EVENT,
        }:
            payload = {**(payload or {}), "requested_by_user": True}
        event = RunEvent(
            sequence=self._next_sequence,
            run_id=self.id,
            agent_id=self.agent_id,
            session_id=self.session_id,
            project_id=self.project_id,
            run_kind=self.run_kind,
            contributes_to_agent_activity=self.contributes_to_agent_activity,
            type=event_type,
            payload=dict(payload or {}),
        )
        self._next_sequence += 1
        if self.timeline is not None:
            try:
                if event_type not in {
                    ASSISTANT_OUTPUT_DELTA_EVENT,
                    REASONING_DELTA_EVENT,
                } or not self.timeline.append_text_delta(
                    event_type, event.payload, event.sequence, event.timestamp
                ):
                    self.timeline.apply(event.to_dict())
            except Exception, asyncio.CancelledError:
                if event_type not in TERMINAL_EVENT_TYPES:
                    raise
                # The outcome is already committed. A broken live projection
                # must still wake subscribers and release the Session Queue.
                _LOGGER.exception("Terminal timeline update failed for Run %s", self.id)
        if self._timeline_changed is not None:
            self._timeline_changed.set()
            self._timeline_changed = None
        self._event_stream.publish(event)
        self.updated_at = event.timestamp
        if self.compaction_state != "unavailable":
            if event_type == COMPACTION_STARTED_EVENT:
                self.set_compaction_state("running")
            elif event_type in {COMPACTION_COMPLETED_EVENT, COMPACTION_ABORTED_EVENT}:
                self._user_compaction_requested = False
                self.set_compaction_state("idle")
        return event

    async def wait_timeline_change(self, after_sequence: int) -> None:
        """Wait for newer semantic output without retaining a queue of deltas."""
        while self.last_sequence <= after_sequence:
            if self._timeline_changed is None:
                self._timeline_changed = asyncio.Event()
            await self._timeline_changed.wait()

    async def subscribe(
        self, *, after_sequence: int = 0, exclude_types: frozenset[str] = frozenset()
    ) -> AsyncGenerator[RunEvent]:
        """Replay retained events, then stream live events until a terminal event.

        A subscription opened after the Run finished replays only the settled
        ending that terminal retention keeps, always including the terminal event.
        """
        async with aclosing(
            self._event_stream.subscribe(
                after_sequence=after_sequence,
                live=self.status == RunStatus.RUNNING,
                include=(lambda event: event.type not in exclude_types) if exclude_types else None,
            )
        ) as events:
            async for event in events:
                yield event

    async def subscribe_with_heartbeats(
        self,
        *,
        after_sequence: int = 0,
        idle_interval_seconds: float,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[RunEvent | None]:
        """Follow Run events, yielding None when the live subscription is idle."""
        async with aclosing(
            self._event_stream.subscribe(
                after_sequence=after_sequence,
                live=self.status == RunStatus.RUNNING,
                idle_interval_seconds=idle_interval_seconds,
                stop_event=stop_event,
            )
        ) as events:
            async for event in events:
                yield event

    async def wait_admitted(self) -> None:
        """Wait until the Run's Session admission committed.

        The admission durably records the Run with its Run kind and execution
        owner before any output. A Run that ends before its admission commits
        raises its terminal error (or ``RunCancelledError``) instead.
        """
        if not self._admitted.is_set():
            admitted = asyncio.ensure_future(self._admitted.wait())
            done = asyncio.ensure_future(self._done.wait())
            try:
                await asyncio.wait({admitted, done}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                admitted.cancel()
                done.cancel()
        if self._admitted.is_set():
            return
        if self.error is not None:
            raise detached_error(self.error)
        raise RunCancelledError(f"run ended before admission: {self.id}")

    def _mark_admitted(self) -> None:
        self._admitted.set()

    async def wait_settled(self) -> None:
        """Wait for any terminal outcome without reading its result or error."""
        await self._done.wait()

    async def wait(self) -> Any:
        """Wait for terminal state and return the run result."""
        await self.wait_settled()
        if self.status == RunStatus.CANCELLED:
            raise RunCancelledError(f"run cancelled: {self.id}")
        if self.status == RunStatus.INTERRUPTED and self.error is not None:
            raise detached_error(self.error)
        if self.status == RunStatus.FAILED and self.error is not None:
            raise detached_error(self.error)
        return self.result

    def _settle(self) -> None:
        """Release execution resources after the terminal event, then wake waiters.

        Live Runs call this after publishing the terminal event. The manager
        has already drained cancellation cleanup and notified completion
        observers, so every callback registry is dead weight from here on:
        dropping it lets adapters, clients and Tool resources those closures
        captured be freed while the Run stays addressable. Per-call cancel
        markers remain so :meth:`tool_call_cancelled` keeps answering. Replay
        shrinks to the settled ending (see ``FINISHED_RUN_REPLAY_LIMIT``);
        sequences stay monotonic because nothing is ever renumbered.
        """
        self._cancel_callbacks.clear()
        self._approval_ids.clear()
        self._approvals_changed.set()
        self._completion_finalizers.clear()
        self._completion_observers = None
        self._tool_background_callbacks.clear()
        self._steering_pending = None
        self._tool_cancel_callbacks = {
            tool_call_id: entry
            for tool_call_id, entry in self._tool_cancel_callbacks.items()
            if entry is _CANCELLED_TOOL_CALL
        }
        self._event_stream.compact(
            limit=FINISHED_RUN_REPLAY_LIMIT,
            keep=lambda event: event.type not in TRANSIENT_EVENT_TYPES,
        )
        self.timeline = None
        self._done.set()

    # Terminal bookkeeping below is the single log owner of a Run's outcome:
    # every executor (interactive, cron, channel, sub-agent, manual Compaction)
    # reaches exactly one ``mark_*`` call, which writes exactly one line.

    def mark_completed(self, result: Any, payload_extras: JsonObject | None = None) -> None:
        """Move the run to completed, log its outcome and publish the terminal event."""
        if self.status != RunStatus.RUNNING:
            return
        self.result = result
        self.status = RunStatus.COMPLETED
        payload: JsonObject = {"status": self.status.value}
        if payload_extras:
            payload.update(payload_extras)
        _LOGGER.info("Run completed (%s)", self._terminal_log_fields(payload))
        self.emit(RUN_COMPLETED_EVENT, payload)
        self._settle()

    def mark_failed(self, error: BaseException, payload_extras: JsonObject | None = None) -> None:
        """Move the run to failed, log its outcome and publish the terminal event.

        Expected ``VBotError`` failures log at ``warning`` with their error
        summary and without a traceback; any other exception, and a failed
        terminal commit, logs at ``error`` with the traceback.
        """
        if self.status != RunStatus.RUNNING:
            return
        self.error = detached_error(error)
        self.status = RunStatus.FAILED
        payload: JsonObject = {"status": self.status.value, "error": error_message(error)}
        if payload_extras:
            payload.update(payload_extras)
        fields = self._terminal_log_fields(payload)
        if isinstance(error, VBotError) and payload.get("history_persisted") is not False:
            _LOGGER.warning("Run failed (%s): %s", fields, _error_summary(error))
        else:
            _LOGGER.error(
                "Run failed unexpectedly (%s error=%s)",
                fields,
                type(error).__name__,
                exc_info=error,
            )
        self.emit(RUN_FAILED_EVENT, payload)
        self._settle()

    def mark_interrupted(
        self,
        error: RunInterruptedError,
        payload_extras: JsonObject | None = None,
    ) -> None:
        """Move the run to interrupted, log its outcome and publish the terminal event."""
        if self.status != RunStatus.RUNNING:
            return
        self.result = error.result
        self.error = detached_error(error)
        self.status = RunStatus.INTERRUPTED
        payload: JsonObject = {"status": self.status.value, "cause": error.cause}
        if payload_extras:
            payload.update(payload_extras)
        fields = f"{self._terminal_log_fields(payload)} cause={error.cause}"
        if (underlying := error.underlying()) is not None:
            _LOGGER.warning("Run interrupted (%s): %s", fields, _error_summary(underlying))
        else:
            _LOGGER.warning("Run interrupted (%s)", fields)
        self.emit(RUN_INTERRUPTED_EVENT, payload)
        self._settle()

    def mark_cancelled(self, payload_extras: JsonObject | None = None) -> None:
        """Move the run to cancelled, log its outcome and publish the terminal event."""
        if self.status != RunStatus.RUNNING:
            return
        self.status = RunStatus.CANCELLED
        payload: JsonObject = {"status": self.status.value}
        if self.cancel_reason is not None:
            payload["reason"] = self.cancel_reason
        if payload_extras:
            payload.update(payload_extras)
        fields = self._terminal_log_fields(payload)
        if self.cancel_reason is not None:
            fields += f" reason={self.cancel_reason}"
        if self.cancel_initiator is not None:
            fields += f" cancelled_by={self.cancel_initiator}"
        _LOGGER.info("Run cancelled (%s)", fields)
        self.emit(RUN_CANCELLED_EVENT, payload)
        self._settle()

    def _terminal_log_fields(self, payload: JsonObject) -> str:
        """Render the outcome facts every terminal log line carries."""
        fields = [f"run={self.id}", f"agent={self.agent_id}", f"session={self.session_id}"]
        if self.project_id is not None:
            fields.append(f"project={self.project_id}")
        fields.append(f"kind={self.run_kind.value}")
        if self.internal:
            fields.append("internal=true")
        if self.model is not None:
            fields.append(f"model={self.model}")
        timing = payload.get("timing")
        if isinstance(timing, dict) and "duration_ms" in timing:
            fields.append(f"duration_ms={timing['duration_ms']}")
        fields.extend(
            (
                f"iterations={self.iteration_count}",
                f"tool_calls={self.tool_call_count}",
                f"input_tokens={self.input_token_total}",
                f"output_tokens={self.output_token_total}",
                f"retries={self.retry_count}",
            )
        )
        if self.stream_recovery_count:
            fields.append(f"stream_recoveries={self.stream_recovery_count}")
        if payload.get("history_persisted") is False:
            fields.append("history_persisted=false")
        return " ".join(fields)


def _error_summary(error: BaseException) -> str:
    """Name an error's type with its message, as the terminal line's trailing summary."""
    message = error_message(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


def _schedule_callback(callback: CancelCallback) -> asyncio.Future[Any] | None:
    try:
        result = callback()
    except Exception, asyncio.CancelledError:
        _LOGGER.warning("Run cancel callback failed", exc_info=True)
        return None
    if inspect.isawaitable(result):
        future = asyncio.ensure_future(cast(Coroutine[Any, Any, Any], result))
        future.add_done_callback(_on_cancel_callback_done)
        return future
    return None


def _on_cancel_callback_done(future: asyncio.Future[Any]) -> None:
    if future.cancelled():
        return
    try:
        future.result()
    except Exception:
        _LOGGER.warning("Run async cancel callback failed", exc_info=True)
