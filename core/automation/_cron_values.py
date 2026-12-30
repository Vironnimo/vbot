"""Schedule, owner, delivery and trigger values used in Cron job records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from core.config_validation import JsonConfigValidationError
from core.projects import (
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.utils.errors import VBotError
from core.utils.timestamps import parse_schedule_datetime

ScheduleType = Literal["cron", "interval", "once", "event", "webhook", "email", "task", "startup"]

EventEdge = Literal["start", "end"]

CronJobStatus = Literal["active", "paused", "completed", "failed", "missed"]

CronRunOutcome = Literal["success", "failed", "cancelled", "missed", "unknown"]

DeliveryKind = Literal["none", "chat", "app"]

WatchKind = Literal["command", "url"]

_ALLOWED_SCHEDULE_TYPES = frozenset(
    ("cron", "interval", "once", "event", "webhook", "email", "task", "startup")
)

# The schedule types a watch applies to: a check needs a time to repeat at.
WATCH_SCHEDULE_TYPES = frozenset(("cron", "interval"))

WATCH_COMMAND_MAX_CHARS = 4000

WATCH_URL_MAX_CHARS = 2048

# How many sender filters an email job takes, and how long its subject filter is.
EMAIL_SENDERS_MAX = 20
EMAIL_SUBJECT_MAX_CHARS = 200

_ALLOWED_EVENT_EDGES = frozenset(("start", "end"))

# How far an event job may run before or after its event edge.
MAX_EVENT_OFFSET_MINUTES = 31 * 24 * 60

_ALLOWED_STATUSES = frozenset(("active", "paused", "completed", "failed", "missed"))

_ALLOWED_RUN_OUTCOMES = frozenset(("success", "failed", "cancelled", "missed", "unknown"))

_ALLOWED_DELIVERY_KINDS = frozenset(("none", "chat", "app"))

# How much of a Run's final answer a job keeps for its next Run.
LAST_RESULT_MAX_CHARS = 2000

CRON_EXPRESSION_FIELD_COUNT = 5

MIN_INTERVAL_SECONDS = 60

MAX_ACTIVE_CRON_JOBS = 64

MAX_STORED_CRON_JOBS = 512

MAX_CONCURRENT_CRON_RUNS = 4

MAX_CONSECUTIVE_CRON_FAILURES = 5

MAX_PROJECTED_OCCURRENCES_PER_JOB = 500

TERMINAL_CRON_JOB_STATUSES = frozenset(("completed", "missed"))

_DELIVERY_FIELDS = frozenset(
    ("kind", "channel_id", "platform", "platform_target", "thread_id", "whatsapp_route")
)
_LAST_RESULT_FIELDS = frozenset(("text", "at", "run_id"))
_WATCH_KINDS = ("command", "url")
#: The schedule types a job that belongs to an Extension can have.
OWNED_SCHEDULE_TYPES = frozenset(("cron", "interval", "once", "webhook"))
_OWNER_KEY_MAX_LENGTH = 200
RUN_OVERRIDE_FIELDS = frozenset(("model", "thinking_effort"))
# The retired Provider default flag of older versions: read without a warning, then dropped.
_RETIRED_RUN_OVERRIDE_FIELDS = frozenset(("thinking_effort_default",))


class CronServiceError(VBotError):
    """Base class for expected cron service errors."""


class CronJobNotFoundError(CronServiceError):
    """Raised when a cron job id is missing."""


class CronJobValidationError(CronServiceError):
    """Raised when cron job data is invalid."""


class OperatorAutomationError(CronJobValidationError):
    """A non-operator attempted to configure a program or startup trigger."""


def require_editable_trigger(schedule_type: str, actor: str) -> None:
    if actor == "tool" and schedule_type in {"task", "startup"}:
        raise OperatorAutomationError("Only the user can change this automation.")


class CronJobInPastError(CronJobValidationError):
    """Raised when a one-time job would be created or armed for a past instant."""


class CronTargetError(CronJobValidationError):
    """The Cron job's target Agent cannot be resolved into a runnable Agent.

    Accessors branch on this type to give target guidance instead of schedule
    guidance.
    """


class CronTargetAgentNotFoundError(CronTargetError, ResolutionAgentNotFoundError):
    """The Cron target's Agent does not exist.

    Both a Cron validation error, for Cron's own catchers, and a resolver
    not-found error, so accessors report the missing Agent precisely.
    """


class CronTargetProjectNotFoundError(CronTargetError, ResolutionProjectNotFoundError):
    """The Cron target's Project does not exist.

    Both a Cron validation error, for Cron's own catchers, and a resolver
    not-found error, so accessors report the missing Project precisely.
    """


class CronTargetUnavailableError(CronTargetError):
    """The Cron target exists but cannot run (for example, no usable Model)."""


class CronStorageError(CronServiceError):
    """Raised when cron storage cannot be read or written."""

    @staticmethod
    def from_catalog_error(error: JsonConfigValidationError) -> CronStorageError:
        if any(
            d.code == "older_format" and d.path == "$.format_version" for d in error.diagnostics
        ):
            return CronConversionRequiredError(str(error))
        return CronStorageError(str(error))


class CronDurabilityError(CronStorageError):
    """The edit is visible. Its directory flush failed even on retry.

    Public mutations carry their normal return value in ``result`` so callers
    can report the applied change without repeating it or racing a later edit.
    """

    def __init__(self, *job_ids: str, event_id: str | None = None, result: Any = None) -> None:
        self.job_ids = job_ids
        self.job_id = job_ids[0] if len(job_ids) == 1 else None
        self.event_id = event_id
        self.result = result
        affected = f" ({', '.join(job_ids)})" if job_ids else ""
        super().__init__(
            f"The Automation catalog change{affected} took effect, but a crash or power loss "
            "could undo it. Do not repeat the change. Check server storage."
        )


class CronConversionRequiredError(CronStorageError):
    """The automation catalog requires the offline converter."""

    recovery = (
        "The automation catalog needs conversion. Ask the user to run "
        "vbot data-store convert --yes for this instance. The command temporarily "
        "stops a running server."
    )


@dataclass(frozen=True, slots=True)
class ParsedSchedule:
    """Canonical schedule fields derived from one agent-facing schedule string."""

    schedule_type: ScheduleType
    cron_expression: str | None = None
    interval_seconds: int | None = None
    interval_anchor_at: str | None = None
    run_at: str | None = None
    event_id: str | None = None
    event_edge: EventEdge | None = None
    event_offset_minutes: int | None = None

    def as_job_fields(self) -> dict[str, str | int | None]:
        """Return all persisted schedule fields, clearing incompatible kinds."""
        return {
            "schedule_type": self.schedule_type,
            "cron_expression": self.cron_expression,
            "interval_seconds": self.interval_seconds,
            "interval_anchor_at": self.interval_anchor_at,
            "run_at": self.run_at,
            "event_id": self.event_id,
            "event_edge": self.event_edge,
            "event_offset_minutes": self.event_offset_minutes,
        }


@dataclass(frozen=True, slots=True)
class CronOccurrence:
    """One projected fire instant of an active job, for read-only display.

    An event job's fire names the event and the occurrence it belongs to.
    """

    job_id: str
    name: str
    fire_at_utc: datetime
    schedule_type: ScheduleType
    event_id: str | None = None
    occurrence_id: str | None = None


@dataclass(frozen=True, slots=True)
class CronOwner:
    """The Extension a job belongs to and the key that Extension gave it.

    A fire of such a job calls the Extension's fire handler instead of starting
    a Run; it has no Agent, prompt or delivery.
    """

    extension: str
    key: str

    def to_dict(self) -> dict[str, str]:
        return {"extension": self.extension, "key": self.key}

    @classmethod
    def from_dict(cls, value: Any) -> CronOwner:
        if not isinstance(value, dict):
            raise CronJobValidationError("owner must name an Extension and a key")
        extension = value.get("extension")
        key = value.get("key")
        if not isinstance(extension, str) or not extension.strip():
            raise CronJobValidationError("owner.extension must be a non-empty string")
        if not isinstance(key, str) or not key or len(key) > _OWNER_KEY_MAX_LENGTH:
            raise CronJobValidationError(
                f"owner.key must be a string of 1-{_OWNER_KEY_MAX_LENGTH} characters"
            )
        # Trimming a legacy name would hand its triggers to a different Extension.
        return cls(extension=extension, key=key)


@dataclass(frozen=True, slots=True)
class EventProgress:
    """Consumed occurrence ids at one event job's coverage boundary.

    The timestamp binds the ids to their due time even if an older writer
    preserves this unknown field while advancing ``covered_until``.
    """

    due_at: str
    occurrence_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"due_at": self.due_at, "occurrence_ids": list(self.occurrence_ids)}

    @classmethod
    def from_dict(cls, value: Any) -> EventProgress:
        if not isinstance(value, dict):
            raise CronJobValidationError("event_progress must be an object or null")
        due_at = value.get("due_at")
        if not isinstance(due_at, str):
            raise CronJobValidationError("event_progress.due_at must be a UTC timestamp")
        _parse_utc_timestamp(due_at, field_name="event_progress.due_at")
        ids = value.get("occurrence_ids")
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(item, str) or not item for item in ids)
        ):
            raise CronJobValidationError(
                "event_progress.occurrence_ids must be a non-empty list of occurrence ids"
            )
        return cls(due_at=due_at, occurrence_ids=tuple(dict.fromkeys(ids)))


@dataclass(frozen=True, slots=True)
class CronDelivery:
    """Where a job's Run answers and failure alerts go.

    ``chat`` sends them to one chat of a Channel of the job's Identity Agent;
    ``app`` makes the Run's result available in vBot; its policy controls attention;
    ``none`` delivers nothing (a job stores it as no delivery at all).
    """

    kind: DeliveryKind
    channel_id: str | None = None
    platform_target: str | None = None
    thread_id: str | None = None
    platform: str | None = None
    # An internal conversation route. The public WhatsApp chat target stays "self".
    whatsapp_route: str | None = None

    def stored(self) -> CronDelivery | None:
        """The value a job keeps: ``none`` is stored as no delivery."""
        return None if self.kind == "none" else self

    def to_dict(self, *, include_binding: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind}
        for field_name in ("channel_id", "platform_target", "thread_id", "platform"):
            value = getattr(self, field_name)
            if value is not None:
                data[field_name] = value
        if include_binding and self.whatsapp_route is not None:
            data["whatsapp_route"] = self.whatsapp_route
        return data

    @classmethod
    def from_dict(cls, value: Any) -> CronDelivery:
        if not isinstance(value, dict):
            raise CronJobValidationError("delivery must be an object or null")
        kind = value.get("kind")
        if not isinstance(kind, str) or kind not in _ALLOWED_DELIVERY_KINDS:
            raise CronJobValidationError("delivery.kind must be none, chat or app")
        if kind != "chat":
            if any(value.get(name) is not None for name in _DELIVERY_FIELDS - {"kind"}):
                raise CronJobValidationError(
                    "delivery.channel_id, platform_target and thread_id apply only to kind chat"
                )
            return cls(kind=cast(DeliveryKind, kind))
        texts: dict[str, str | None] = {}
        for name in ("channel_id", "platform_target", "thread_id", "platform", "whatsapp_route"):
            raw = value.get(name)
            text = raw.strip() if isinstance(raw, str) else None
            if (raw is not None or name in {"channel_id", "platform_target"}) and not text:
                raise CronJobValidationError(f"delivery.{name} must be a non-empty string")
            texts[name] = text
        if texts["whatsapp_route"] is not None and (
            texts["platform"] != "whatsapp" or texts["platform_target"] != "self"
        ):
            raise CronJobValidationError("delivery.whatsapp_route requires a WhatsApp self chat")
        return cls(
            kind="chat",
            channel_id=texts["channel_id"],
            platform_target=texts["platform_target"],
            thread_id=texts["thread_id"],
            platform=texts["platform"],
            whatsapp_route=texts["whatsapp_route"],
        )


@dataclass(frozen=True, slots=True)
class CronResult:
    """The start of a Run's final answer, kept for the job's next Run."""

    text: str
    at: str
    run_id: str | None = None

    @classmethod
    def excerpt(cls, answer: str, *, at: str, run_id: str | None) -> CronResult:
        """Keep at most ``LAST_RESULT_MAX_CHARS`` of ``answer``; a cut ends with an ellipsis."""
        text = answer.strip()
        if len(text) > LAST_RESULT_MAX_CHARS:
            text = f"{text[: LAST_RESULT_MAX_CHARS - 1]}…"
        return cls(text=text, at=at, run_id=run_id)

    @property
    def cut(self) -> bool:
        """Whether the answer was longer than the excerpt."""
        return len(self.text) == LAST_RESULT_MAX_CHARS and self.text.endswith("…")

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"text": self.text, "at": self.at}
        if self.run_id is not None:
            data["run_id"] = self.run_id
        return data

    @classmethod
    def from_dict(cls, value: Any) -> CronResult:
        if not isinstance(value, dict):
            raise CronJobValidationError("last_result must be an object or null")
        text, at, run_id = value.get("text"), value.get("at"), value.get("run_id")
        if not isinstance(text, str) or not text or len(text) > LAST_RESULT_MAX_CHARS:
            raise CronJobValidationError(
                f"last_result.text must be a non-empty string of at most "
                f"{LAST_RESULT_MAX_CHARS} characters"
            )
        if not isinstance(at, str):
            raise CronJobValidationError("last_result.at must be a UTC timestamp")
        _parse_utc_timestamp(at, field_name="last_result.at")
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise CronJobValidationError("last_result.run_id must be a non-empty string")
        return cls(text=text, at=at, run_id=run_id)


@dataclass(frozen=True, slots=True)
class CronWatch:
    """What a job checks at each due time before its Run starts.

    ``command`` runs in the host shell (PowerShell on Windows, bash elsewhere)
    in the job's working directory; ``url`` is an http(s) address read with GET.
    The Run starts only when the check's output changed, or at every due time
    with the output when ``always`` is set (``_cron_watch``; written only when set).
    """

    kind: WatchKind
    target: str
    always: bool = False

    def same_check(self, other: CronWatch | None) -> bool:
        """Whether ``other`` runs this check; ``always`` only decides when a Run starts.

        Changing only ``always`` keeps the baseline and needs no first check.
        """
        return other is not None and (other.kind, other.target) == (self.kind, self.target)

    @classmethod
    def parse(cls, kind: str, target: object, *, always: bool = False) -> CronWatch:
        """Validate one watch; surrounding whitespace is dropped."""
        if kind not in _WATCH_KINDS:
            raise CronJobValidationError("watch must name a command or a url")
        if not isinstance(target, str) or not target.strip():
            raise CronJobValidationError(f"watch.{kind} must be a non-empty string")
        text = target.strip()
        if kind == "command":
            if len(text) > WATCH_COMMAND_MAX_CHARS:
                raise CronJobValidationError(
                    f"watch.command must be at most {WATCH_COMMAND_MAX_CHARS} characters"
                )
            return cls(kind="command", target=text, always=always)
        try:
            parts = urlsplit(text)
        except ValueError:
            parts = None
        if (
            parts is None
            or parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or any(character.isspace() for character in text)
            or len(text) > WATCH_URL_MAX_CHARS
        ):
            raise CronJobValidationError(
                f"watch.url must be an absolute http or https URL of at most "
                f"{WATCH_URL_MAX_CHARS} characters"
            )
        return cls(kind="url", target=text, always=always)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {self.kind: self.target}
        if self.always:
            data["always"] = True
        return data

    @classmethod
    def from_dict(cls, value: Any) -> CronWatch:
        if not isinstance(value, dict):
            raise CronJobValidationError("watch must be an object or null")
        kinds = [name for name in _WATCH_KINDS if value.get(name) is not None]
        if len(kinds) != 1:
            raise CronJobValidationError("watch must name exactly one of command or url")
        always = value.get("always", False)
        if not isinstance(always, bool):
            raise CronJobValidationError("watch.always must be true or false")
        return cls.parse(kinds[0], value[kinds[0]], always=always)


@dataclass(frozen=True, slots=True)
class CronEmailTrigger:
    """Which mails start the Runs of an ``email`` job.

    The mails an email Channel of the job's Identity Agent receives and no
    conversation takes. ``senders`` are lowercase full addresses or
    ``@domain`` suffixes, one of which the sender address must match;
    ``subject`` must occur in the subject, ignoring case. An omitted filter
    matches every mail.
    """

    channel_id: str
    senders: tuple[str, ...] = ()
    subject: str | None = None

    @classmethod
    def parse(
        cls, channel_id: object, senders: object = None, subject: object = None
    ) -> CronEmailTrigger:
        """Validate one email trigger; text is trimmed and senders lowercased."""
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise CronJobValidationError("email.channel_id must name an email Channel")
        if senders is None:
            senders = []
        if isinstance(senders, str) or not isinstance(senders, list | tuple):
            raise CronJobValidationError("email.senders must be a list of addresses or @domains")
        parsed: list[str] = []
        for sender in senders:
            text = sender.strip().casefold() if isinstance(sender, str) else ""
            local, at, domain = text.rpartition("@")
            if (
                not at
                or not domain
                or "@" in local
                or any(character.isspace() for character in text)
                or (not local and not text.startswith("@"))
            ):
                raise CronJobValidationError(
                    f"email.senders: {sender!r} is neither an address such as "
                    "name@example.com nor a domain such as @example.com"
                )
            if text not in parsed:
                parsed.append(text)
        if len(parsed) > EMAIL_SENDERS_MAX:
            raise CronJobValidationError(f"email.senders takes at most {EMAIL_SENDERS_MAX} entries")
        if subject is not None and not isinstance(subject, str):
            raise CronJobValidationError("email.subject must be text or null")
        subject_text = subject.strip() if subject is not None else ""
        if len(subject_text) > EMAIL_SUBJECT_MAX_CHARS:
            raise CronJobValidationError(
                f"email.subject must be at most {EMAIL_SUBJECT_MAX_CHARS} characters"
            )
        return cls(
            channel_id=channel_id.strip(), senders=tuple(parsed), subject=subject_text or None
        )

    def matches(self, sender: str, subject: str) -> bool:
        """Whether a mail from ``sender`` with ``subject`` starts the job's Run."""
        address = sender.strip().casefold()
        if self.senders and not any(
            address.endswith(entry) if entry.startswith("@") else address == entry
            for entry in self.senders
        ):
            return False
        return self.subject is None or self.subject.casefold() in subject.casefold()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"channel_id": self.channel_id}
        if self.senders:
            data["senders"] = list(self.senders)
        if self.subject is not None:
            data["subject"] = self.subject
        return data

    @classmethod
    def from_dict(cls, value: Any) -> CronEmailTrigger:
        if not isinstance(value, dict):
            raise CronJobValidationError("email must be an object or null")
        return cls.parse(value.get("channel_id"), value.get("senders"), value.get("subject"))


def _parse_iso_datetime(value: str, *, field_name: str, allow_naive: bool) -> datetime:
    if not isinstance(value, str) or not value:
        raise CronJobValidationError(f"{field_name} must be a non-empty ISO 8601 timestamp")

    try:
        parsed = parse_schedule_datetime(value)
    except ValueError as error:
        raise CronJobValidationError(f"{field_name} must be a valid ISO 8601 timestamp") from error

    if parsed.tzinfo is None and not allow_naive:
        raise CronJobValidationError(f"{field_name} must include timezone information")

    return parsed


def _parse_utc_timestamp(value: str, *, field_name: str) -> datetime:
    parsed = _parse_iso_datetime(value, field_name=field_name, allow_naive=False)
    if parsed.utcoffset() != UTC.utcoffset(parsed):
        raise CronJobValidationError(f"{field_name} must be a UTC timestamp")
    return parsed
