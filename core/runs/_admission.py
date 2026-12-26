"""Run origins, outcomes, immutable admission decisions and queued input."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from core.utils.errors import VBotError

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.projects import AgentOverrides
    from core.runs.run import Run

JsonObject = dict[str, Any]
RunExecutor = Callable[["Run"], Awaitable[Any]]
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
DEFAULT_COMPLETED_RUN_RETENTION_LIMIT = 512
DEFAULT_WAITING_WORK_LIMIT = 32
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
