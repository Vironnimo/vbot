"""Cron job records, raw storage validation and field normalization."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

from core.automation._cron_notification_model import (
    ALERT_FIELDS,
    NOTIFICATION_FIELDS,
    CronAlert,
    CronNotification,
)
from core.automation._cron_timing import _utc_now_iso
from core.computers.ssh import SshDirectory
from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    load_validated_json_file,
    validate_allowed_string,
    validate_json_file,
    validate_non_empty_string,
    validate_optional_allowed_string,
    validate_optional_string,
    warn_unknown_keys,
)
from core.json_documents import (
    JsonDocumentFormat,
    json_document,
    json_list,
    json_object,
    validate_collection_root,
    validate_unique_ids,
)
from core.permissions import (
    PermissionCeiling,
    PermissionRulesError,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects import (
    AgentOverrides,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.sessions import AGENT_DEFAULT_PROJECT, WorkingProjectChoice
from core.settings import is_valid_agent_id, is_valid_project_id
from core.utils.errors import VBotError
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone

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

_RESTART_FIELDS = frozenset(
    (
        "schedule_type",
        "cron_expression",
        "interval_seconds",
        "interval_anchor_at",
        "run_at",
        "event_id",
        "event_edge",
        "event_offset_minutes",
        "remaining_runs",
        "status",
        "watch",
    )
)

CRON_EXPRESSION_FIELD_COUNT = 5

MIN_INTERVAL_SECONDS = 60

MAX_ACTIVE_CRON_JOBS = 64

MAX_STORED_CRON_JOBS = 512

MAX_CONCURRENT_CRON_RUNS = 4

MAX_CONSECUTIVE_CRON_FAILURES = 5

MAX_PROJECTED_OCCURRENCES_PER_JOB = 500

TERMINAL_CRON_JOB_STATUSES = frozenset(("completed", "missed"))

_LAST_ERROR_MAX_CHARS = 500

_CRON_JOB_NAME_MAX_LENGTH = 80

_DURATION_PATTERN = re.compile(r"^(?P<amount>[1-9]\d*)(?P<unit>[mhd])$")

_DURATION_UNIT_SECONDS = {"m": 60, "h": 60 * 60, "d": 24 * 60 * 60}

_MARKDOWN_PREFIX_PATTERN = re.compile(r"^(?:(?:#{1,6}|>|[-*+])\s+|\d+[.)]\s+|\[[ xX]\]\s*)+")

_MUTABLE_FIELDS = frozenset(
    (
        "agent_id",
        "name",
        "prompt",
        "schedule_type",
        "cron_expression",
        "interval_seconds",
        "interval_anchor_at",
        "run_at",
        "event_id",
        "event_edge",
        "event_offset_minutes",
        "remaining_runs",
        "session_id",
        "status",
        "project_id",
        "working_project_id",
        "run_overrides",
        "delivery",
        "watch",
        "email",
        "permission_ceiling",
        "permission_rules",
        "notification_policy",
        "owner_schedule",
        "session_rule",
        "startup_mode",
    )
)

_CRON_JOB_FIELDS = _MUTABLE_FIELDS | {
    "operator_approval",
    "calendar_reminder",
    "same_session_id",
    "same_session_generation",
    "system_owned",
    "credential_owner",
    "pending_task_id",
    "pending_task_bind",
    "armed_after_startup_id",
    "last_started_startup_id",
    "last_started_at",
    "last_work_id",
    "last_session_id",
    "ssh_target",
    "consecutive_failures",
    "covered_until",
    "event_progress",
    "created_at",
    "id",
    "last_attempt_at",
    "last_changed_at",
    "last_check_error",
    "watch_retry_at",
    "last_checked_at",
    "last_completed_at",
    "last_error",
    "last_fired_at",
    "last_outcome",
    "last_result",
    "last_run_id",
    "last_run_silent",
    "notifications",
    "last_delivered_at",
    "dropped_notifications",
    "unread_alert",
    "owner",
}

CRON_JOBS_FORMAT_VERSION = 2

_EVENT_PROGRESS_FIELDS = frozenset(("due_at", "occurrence_ids"))
_DELIVERY_FIELDS = frozenset(
    ("kind", "channel_id", "platform", "platform_target", "thread_id", "whatsapp_route")
)
_LAST_RESULT_FIELDS = frozenset(("text", "at", "run_id"))
_WATCH_KINDS = ("command", "url")
_WATCH_FIELDS = frozenset((*_WATCH_KINDS, "always"))
_EMAIL_FIELDS = frozenset(("channel_id", "senders", "subject"))
_OWNER_FIELDS = frozenset(("extension", "key"))
#: The schedule types a job that belongs to an Extension can have.
OWNED_SCHEDULE_TYPES = frozenset(("cron", "interval", "once", "webhook"))
_OWNER_KEY_MAX_LENGTH = 200
RUN_OVERRIDE_FIELDS = frozenset(("model", "thinking_effort"))
# The retired Provider default flag of older versions: read without a warning, then dropped.
_RETIRED_RUN_OVERRIDE_FIELDS = frozenset(("thinking_effort_default",))
CRON_JOB_SHAPE = json_object(
    _CRON_JOB_FIELDS,
    {
        "ssh_target": json_object({"host", "path", "platform", "os_name"}),
        "event_progress": json_object(_EVENT_PROGRESS_FIELDS),
        "owner": json_object(_OWNER_FIELDS),
        "delivery": json_object(_DELIVERY_FIELDS),
        "last_result": json_object(_LAST_RESULT_FIELDS),
        "watch": json_object(_WATCH_FIELDS),
        "email": json_object(_EMAIL_FIELDS),
        "run_overrides": json_object(RUN_OVERRIDE_FIELDS | _RETIRED_RUN_OVERRIDE_FIELDS),
        "notifications": json_list(json_object(NOTIFICATION_FIELDS), key="id"),
        "unread_alert": json_object(ALERT_FIELDS),
    },
)

CRON_JOBS_SHAPE = json_document(
    {"jobs"}, {"jobs": json_list(CRON_JOB_SHAPE, key="id", retains_rejected=True)}
)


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


class CronConversionRequiredError(CronStorageError):
    """The automation catalog requires the offline converter."""

    recovery = (
        "The automation catalog needs conversion. Ask the user to run "
        "vbot data-store convert --yes for this instance. The command temporarily "
        "stops a running server."
    )


def cron_run_overrides(value: Any, *, strict: bool = False) -> AgentOverrides | None:
    """Read the Model/Reasoning settings of an Automation, ignoring future stored fields.

    Public input uses ``strict`` to reject fields this surface cannot set.
    An absent or empty object inherits the Session's ordinary settings.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise CronJobValidationError("run_overrides must be an object or null")
    if strict and (unknown := sorted(set(value) - RUN_OVERRIDE_FIELDS)):
        raise CronJobValidationError(f"Unsupported run_overrides fields: {', '.join(unknown)}")
    try:
        overrides = AgentOverrides(
            **{key: value[key] for key in RUN_OVERRIDE_FIELDS if key in value}
        )
    except (ValueError, TypeError) as error:
        raise CronJobValidationError(f"run_overrides: {error}") from error
    return None if overrides.is_empty else overrides


def job_permission_rules(rules: Any) -> dict[str, Any] | None:
    """Normalize a job's own Permission Rules to their stored form; None keeps the Agent's."""
    if rules is None:
        return None
    if not isinstance(rules, dict):
        raise CronJobValidationError("permission_rules must be an object or null")
    try:
        return permission_rules_to_dict(normalize_permission_rules(rules))
    except PermissionRulesError as error:
        raise CronJobValidationError(f"permission_rules: {error}") from error


def patch_run_overrides(
    previous: AgentOverrides | None, changes: dict[str, Any]
) -> AgentOverrides | None:
    """Apply only supplied override leaves, with null clearing an inherited setting."""
    cron_run_overrides(changes, strict=True)
    merged = previous.as_dict() if previous is not None else {}
    for key, value in changes.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return cron_run_overrides(merged, strict=True)


def _target_validation_error(job: CronJob, error: Exception) -> CronTargetError:
    """Describe why a Cron job's target Agent cannot be resolved.

    Only a missing Agent or Project says the target does not exist; a target
    that exists but cannot run (for example, no usable Model) keeps the
    resolver's reason.
    """
    target = f"{job.agent_id}@{job.project_id}" if job.project_id else job.agent_id
    if isinstance(error, ResolutionAgentNotFoundError):
        return CronTargetAgentNotFoundError(f"Cron target does not exist: {target}")
    if isinstance(error, ResolutionProjectNotFoundError):
        return CronTargetProjectNotFoundError(f"Cron target does not exist: {target}")
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (OSError, UnicodeError)):
            return CronTargetUnavailableError(
                f"Cron target {target} cannot run because its configuration could not be read"
            )
        cause = cause.__cause__
    return CronTargetUnavailableError(f"Cron target {target} cannot run: {error}")


def validate_cron_jobs_file(jobs_path: str | Path) -> JsonValidationReport:
    """Validate persisted ``cron/jobs.json`` without consuming it."""
    return validate_json_file(jobs_path, validate_cron_jobs_data, missing_ok=True)


def _load_cron_jobs_payload(jobs_path: str | Path) -> list[Any]:
    """Load the job entries without letting one bad job reject its siblings."""
    try:
        data = load_validated_json_file(jobs_path, _validate_cron_jobs_root, missing_ok=True)
    except JsonConfigValidationError as error:
        raise CronStorageError.from_catalog_error(error) from error
    return [] if data is None else list(data["jobs"])


def _validate_cron_jobs_root(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    validate_collection_root(
        diagnostics,
        data,
        version=CRON_JOBS_FORMAT_VERSION,
        shape=CRON_JOBS_SHAPE,
        collection="jobs",
        label="cron jobs field",
        older_hint="run vbot data-store convert --yes",
    )
    return diagnostics


def validate_cron_jobs_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``cron/jobs.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    entries = validate_collection_root(
        diagnostics,
        data,
        version=CRON_JOBS_FORMAT_VERSION,
        shape=CRON_JOBS_SHAPE,
        collection="jobs",
        label="cron jobs field",
        older_hint="run vbot data-store convert --yes",
    )
    for index, item in enumerate(entries or []):
        _validate_cron_job_data(diagnostics, f"$.jobs[{index}]", item)
    validate_unique_ids(diagnostics, entries or [], "$.jobs")
    return diagnostics


# A Cron job file keeps invalid entries verbatim, so only an unreadable document
# root refuses a write.
CRON_JOBS_FORMAT = JsonDocumentFormat(
    name="Cron jobs",
    version=CRON_JOBS_FORMAT_VERSION,
    shape=CRON_JOBS_SHAPE,
    validate=_validate_cron_jobs_root,
    sort_keys=True,
)


def _validate_cron_job_data(diagnostics: list[JsonDiagnostic], item_path: str, item: Any) -> None:
    if not isinstance(item, dict):
        add_error(diagnostics, item_path, "Expected a JSON object")
        return
    warn_unknown_keys(diagnostics, item_path, item, CRON_JOB_SHAPE.fields, "cron job field")
    overrides = item.get("run_overrides")
    if isinstance(overrides, dict):
        warn_unknown_keys(
            diagnostics,
            f"{item_path}.run_overrides",
            overrides,
            RUN_OVERRIDE_FIELDS | _RETIRED_RUN_OVERRIDE_FIELDS,
            "run override field",
        )
    try:
        cron_run_overrides(overrides)
    except CronJobValidationError as error:
        add_error(diagnostics, f"{item_path}.run_overrides", str(error))
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.notification_policy",
        item.get("notification_policy"),
        frozenset({"all", "errors", "muted"}),
    )
    validate_non_empty_string(diagnostics, f"{item_path}.id", item.get("id"), required=True)
    owner = item.get("owner")
    if owner is None:
        _validate_cron_agent_id(diagnostics, f"{item_path}.agent_id", item.get("agent_id"))
    else:
        try:
            CronOwner.from_dict(owner)
        except CronJobValidationError as error:
            add_error(diagnostics, f"{item_path}.owner", str(error))
        if isinstance(owner, dict):
            warn_unknown_keys(
                diagnostics, f"{item_path}.owner", owner, _OWNER_FIELDS, "owner field"
            )
    validate_non_empty_string(diagnostics, f"{item_path}.name", item.get("name"), required=True)
    if item.get("schedule_type") != "task":
        validate_non_empty_string(
            diagnostics, f"{item_path}.prompt", item.get("prompt"), required=owner is None
        )
    else:
        if item.get("prompt") not in ("", None):
            add_error(diagnostics, f"{item_path}.prompt", "the program supplies the prompt")
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.session_rule",
        item.get("session_rule"),
        frozenset({"new", "same", "pinned"}),
    )
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.startup_mode",
        item.get("startup_mode"),
        frozenset({"once", "always"}),
    )
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.credential_owner",
        item.get("credential_owner"),
        frozenset({"task", "webhook"}),
    )
    if "system_owned" in item and not isinstance(item["system_owned"], bool):
        add_error(diagnostics, f"{item_path}.system_owned", "must be a boolean")
    if item.get("ssh_target") is not None:
        try:
            SshDirectory.from_dict(item["ssh_target"])
        except ValueError as error:
            add_error(diagnostics, f"{item_path}.ssh_target", str(error))
    if "pending_task_id" in item and (
        item.get("schedule_type") != "task"
        or not isinstance(item["pending_task_id"], str)
        or not item["pending_task_id"]
    ):
        add_error(diagnostics, f"{item_path}.pending_task_id", "must identify a task submission")
    if "pending_task_bind" in item and not isinstance(item["pending_task_bind"], bool):
        add_error(diagnostics, f"{item_path}.pending_task_bind", "must be a boolean")
    validate_allowed_string(
        diagnostics,
        f"{item_path}.schedule_type",
        item.get("schedule_type"),
        _ALLOWED_SCHEDULE_TYPES,
    )
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.status",
        item.get("status"),
        _ALLOWED_STATUSES,
    )
    for field_name in (
        "cron_expression",
        "interval_anchor_at",
        "run_at",
        "event_id",
        "session_id",
        "project_id",
        "working_project_id",
        "last_fired_at",
        "same_session_id",
        "same_session_generation",
        "armed_after_startup_id",
        "last_started_startup_id",
        "last_started_at",
        "last_session_id",
        "last_work_id",
        "last_attempt_at",
        "last_completed_at",
        "last_error",
        "last_run_id",
        "covered_until",
        "last_checked_at",
        "last_changed_at",
        "watch_retry_at",
        "last_check_error",
    ):
        validate_optional_string(
            diagnostics,
            f"{item_path}.{field_name}",
            item.get(field_name),
        )
    validate_optional_allowed_string(
        diagnostics, f"{item_path}.event_edge", item.get("event_edge"), _ALLOWED_EVENT_EDGES
    )
    event_offset = item.get("event_offset_minutes")
    if event_offset is not None and (
        isinstance(event_offset, bool)
        or not isinstance(event_offset, int)
        or abs(event_offset) > MAX_EVENT_OFFSET_MINUTES
    ):
        add_error(
            diagnostics,
            f"{item_path}.event_offset_minutes",
            f"must be a whole number of minutes from -{MAX_EVENT_OFFSET_MINUTES} "
            f"to {MAX_EVENT_OFFSET_MINUTES}",
        )
    validate_optional_allowed_string(
        diagnostics,
        f"{item_path}.last_outcome",
        item.get("last_outcome"),
        _ALLOWED_RUN_OUTCOMES,
    )
    consecutive_failures = item.get("consecutive_failures")
    if consecutive_failures is not None and (
        isinstance(consecutive_failures, bool)
        or not isinstance(consecutive_failures, int)
        or consecutive_failures < 0
    ):
        add_error(
            diagnostics,
            f"{item_path}.consecutive_failures",
            "must be a non-negative integer",
        )
    interval_seconds = item.get("interval_seconds")
    if interval_seconds is not None and (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, int)
        or interval_seconds < MIN_INTERVAL_SECONDS
        or interval_seconds % MIN_INTERVAL_SECONDS != 0
    ):
        add_error(
            diagnostics,
            f"{item_path}.interval_seconds",
            f"must be a whole number of minutes ({MIN_INTERVAL_SECONDS} seconds or more)",
        )
    remaining_runs = item.get("remaining_runs")
    if remaining_runs is not None and (
        isinstance(remaining_runs, bool)
        or not isinstance(remaining_runs, int)
        or remaining_runs < 0
    ):
        add_error(
            diagnostics,
            f"{item_path}.remaining_runs",
            "must be a non-negative integer or null",
        )
    validate_non_empty_string(
        diagnostics, f"{item_path}.created_at", item.get("created_at"), required=False
    )
    nested: tuple[tuple[str, Callable[[Any], object], frozenset[str], str], ...] = (
        ("event_progress", EventProgress.from_dict, _EVENT_PROGRESS_FIELDS, "event progress"),
        ("delivery", CronDelivery.from_dict, _DELIVERY_FIELDS, "delivery"),
        ("last_result", CronResult.from_dict, _LAST_RESULT_FIELDS, "last result"),
        ("watch", CronWatch.from_dict, _WATCH_FIELDS, "watch"),
        ("email", CronEmailTrigger.from_dict, _EMAIL_FIELDS, "email"),
    )
    for field_name, parse, known, label in nested:
        value = item.get(field_name)
        if value is None:
            continue
        try:
            parse(value)
        except CronJobValidationError as error:
            add_error(diagnostics, f"{item_path}.{field_name}", str(error))
        if isinstance(value, dict):
            warn_unknown_keys(
                diagnostics, f"{item_path}.{field_name}", value, known, f"{label} field"
            )
    notifications = item.get("notifications", [])
    if not isinstance(notifications, list):
        add_error(diagnostics, f"{item_path}.notifications", "must be a list")
    else:
        seen: set[str] = set()
        for index, raw in enumerate(notifications):
            try:
                notification = CronNotification.from_dict(raw)
                if notification.id in seen:
                    raise ValueError("duplicate notification id")
                seen.add(notification.id)
            except ValueError as error:
                add_error(diagnostics, f"{item_path}.notifications[{index}]", str(error))
    validate_optional_string(
        diagnostics, f"{item_path}.last_delivered_at", item.get("last_delivered_at")
    )
    dropped = item.get("dropped_notifications")
    if dropped is not None and (
        isinstance(dropped, bool) or not isinstance(dropped, int) or dropped < 0
    ):
        add_error(
            diagnostics, f"{item_path}.dropped_notifications", "must be a non-negative integer"
        )
    alert = item.get("unread_alert")
    if alert is not None:
        try:
            CronAlert.from_dict(alert)
        except ValueError as error:
            add_error(diagnostics, f"{item_path}.unread_alert", str(error))
        if isinstance(alert, dict):
            warn_unknown_keys(
                diagnostics, f"{item_path}.unread_alert", alert, ALERT_FIELDS, "alert field"
            )
    silent = item.get("last_run_silent")
    if silent is not None and not isinstance(silent, bool):
        add_error(diagnostics, f"{item_path}.last_run_silent", "must be a boolean")
    for name in ("operator_approval", "calendar_reminder"):
        scope = item.get(name)
        if scope is not None and (
            not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{64}", scope)
        ):
            add_error(diagnostics, f"{item_path}.{name}", "must be a SHA-256 scope digest")
    ceiling = item.get("permission_ceiling")
    if ceiling is not None:
        try:
            PermissionCeiling.from_ceiling_dict(ceiling)
        except PermissionRulesError as error:
            add_error(diagnostics, f"{item_path}.permission_ceiling", str(error))
    try:
        job_permission_rules(item.get("permission_rules"))
    except CronJobValidationError as error:
        add_error(diagnostics, f"{item_path}.permission_rules", str(error))


def _validate_cron_agent_id(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if not isinstance(value, str) or not value:
        add_error(diagnostics, path, "must be a non-empty string")
    elif not is_valid_agent_id(value):
        add_error(
            diagnostics,
            path,
            "must be 1-64 characters using only letters, numbers, hyphen, or underscore",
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


@dataclass(slots=True)
class CronJob:
    """Persisted cron job record.

    ``project_id`` is the project dimension the job fires into: ``None`` is a
    global/identity-agent target (today's behavior, byte-identical), a set value
    scopes the fired Session and Run to that project's anchor. It is the
    structured half of the outside ``agent@project`` address form (parsed once at
    the RPC edge), never an ``@`` string stored in ``agent_id``.

    ``covered_until`` marks the instant through which no fire is owed even
    though no Run started: activation or a schedule change. Fires due after it,
    after ``created_at`` and after the last attempt and completion are owed.

    An ``event`` job runs at every occurrence of the calendar event
    ``event_id``, ``event_offset_minutes`` before (negative) or after its
    ``event_edge``. Its occurrences are owed one by one, so its
    ``covered_until`` is the due time of the last occurrence it fired for (or
    its activation), not its last attempt. Optional ``event_progress`` names
    consumed occurrences at that exact due time; without matching progress,
    coverage includes every occurrence at its boundary as in earlier files.
    """

    id: str
    agent_id: str
    name: str
    prompt: str
    schedule_type: ScheduleType
    cron_expression: str | None
    run_at: str | None
    session_id: str | None
    status: CronJobStatus
    last_fired_at: str | None
    created_at: str
    project_id: str | None = None
    interval_seconds: int | None = None
    interval_anchor_at: str | None = None
    remaining_runs: int | None = None
    event_id: str | None = None
    event_edge: EventEdge | None = None
    event_offset_minutes: int | None = None
    last_attempt_at: str | None = None
    last_completed_at: str | None = None
    last_run_id: str | None = None
    last_outcome: CronRunOutcome | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    covered_until: str | None = None
    event_progress: EventProgress | None = None
    # Where each Run's final answer goes; None delivers it nowhere.
    delivery: CronDelivery | None = None
    notification_policy: str = "all"
    # The latest final answer that was not [SILENT], for the next Run's context.
    last_result: CronResult | None = None
    # Whether the latest Run succeeded with a [SILENT] (or empty) answer.
    last_run_silent: bool = False
    # What the job checks at each due time; its Run starts only when the output changed.
    watch: CronWatch | None = None
    # When the watch was last checked, whatever the result.
    last_checked_at: str | None = None
    # When the watched output last changed and a Run handled the change.
    last_changed_at: str | None = None
    # Why the latest check failed; the next successful check clears it.
    last_check_error: str | None = None
    watch_retry_at: str | None = None
    # Which mails of which email Channel start the Runs of an ``email`` job.
    email: CronEmailTrigger | None = None
    notifications: tuple[CronNotification, ...] = ()
    last_delivered_at: str | None = None
    # Chat messages dropped without delivery confirmation when the backlog filled.
    dropped_notifications: int = 0
    # The latest alert no Run reports, until the user acknowledges it or it is resolved.
    unread_alert: CronAlert | None = None
    # The boundary of the restricted Session that created or last changed the job
    # through the ``cron`` Tool, in its stored ceiling form; every fire applies it.
    # ``None``: the job was set up by the user or a full-access Session.
    permission_ceiling: dict[str, Any] | None = None
    # The operator supplied or explicitly enabled this exact task configuration.
    # Tool changes to its scope revoke this provenance; old files have none.
    operator_approval: str | None = None
    # Creation provenance bound to this exact notification configuration.
    calendar_reminder: str | None = None
    # Absence keeps legacy jobs' Agent-default behavior; explicit None is Workspace.
    working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT
    run_overrides: AgentOverrides | None = None
    # The user's Permission Rules for this job's Runs, in stored form: they
    # replace the Agent's and Session's rules per part, as a Session's own rules
    # do, and never lift ``permission_ceiling``. A copy, never a profile reference.
    permission_rules: dict[str, Any] | None = None
    # The Extension a job belongs to; its fires call that Extension instead of starting a Run.
    owner: CronOwner | None = None
    # Preserve relative source expressions across Extension reconciliation.
    owner_schedule: str | None = None
    session_rule: str = "new"
    same_session_id: str | None = None
    same_session_generation: str | None = None
    startup_mode: str | None = None
    system_owned: bool = False
    # Keep each HTTP protocol's credentials distinct across trigger edits.
    credential_owner: str = "webhook"
    pending_task_id: str | None = None
    pending_task_bind: bool = False
    armed_after_startup_id: str | None = None
    last_started_startup_id: str | None = None
    last_started_at: str | None = None
    last_work_id: str | None = None
    last_session_id: str | None = None
    ssh_target: SshDirectory | None = None
    # Retain the container even when only future fields remain after known settings clear.
    _run_overrides_unknown: dict[str, Any] = field(default_factory=dict, repr=False)
    # Process-local identity shared by snapshots of the same Agent binding.
    # An Agent rename keeps it, an edit assigning another Agent replaces it.
    _delivery_agent: object = field(default_factory=object, repr=False, compare=False)
    # Process-local. Only the original normalized UTC fire is uncertain.
    _held_once_at: str | None = field(default=None, repr=False, compare=False)

    @property
    def once_fire_held(self) -> bool:
        return self._held_once_at is not None and self.run_at == self._held_once_at

    @property
    def reported_error(self) -> str | None:
        """Include an unresolved startup hold without overwriting the stored Run error."""
        if not self.once_fire_held:
            return self.last_error
        reason = (
            "This job is on hold because vBot could not read its execution record. "
            "Check whether it already ran before scheduling it again."
        )
        return f"{reason} {self.last_error}" if self.last_error else reason

    def notification_activity(self, runs: dict[str, Any]) -> dict[str, Any]:
        unread = int(runs.get("unread_count", 0))
        errors = int(runs.get("unread_error_count", 0))
        alert = int(self.unread_alert is not None)
        count = (
            0
            if self.notification_policy == "muted"
            else int(
                runs.get("visible_unread_error_count", errors)
                if self.notification_policy == "errors"
                else runs.get("visible_unread_count", unread)
            )
            + alert
        )
        return {
            **runs,
            "unread_count": unread,
            "alert_at": self.unread_alert.at if self.unread_alert else None,
            "notification_count": count,
            "last_activity_at": max(
                filter(
                    None,
                    (
                        runs.get("last_activity_at"),
                        self.last_completed_at,
                        self.last_attempt_at,
                        self.created_at,
                        self.unread_alert.at if self.unread_alert else None,
                    ),
                ),
                key=datetime.fromisoformat,
            ),
        }

    def ceiling(self) -> PermissionCeiling | None:
        """The stored creator boundary every fire of this job runs under."""
        if self.permission_ceiling is None:
            return None
        return PermissionCeiling.from_ceiling_dict(self.permission_ceiling)

    def run_settings(self) -> AgentOverrides | None:
        """What this job's Runs replace of their Session's settings: Model and permissions."""
        if self.permission_rules is None:
            return self.run_overrides
        base = self.run_overrides if self.run_overrides is not None else AgentOverrides()
        return replace(base, permission_rules=deepcopy(self.permission_rules))

    def approval_scope(self) -> str:
        """Bind operator provenance to task configuration, including across older writers."""
        return self._configuration_digest(
            _MUTABLE_FIELDS
            - {"name", "notification_policy", "status", "remaining_runs", "owner_schedule"}
        )

    def calendar_reminder_scope(self) -> str:
        """An older writer may keep the marker when editing the job. Verify its full settings."""
        return self._configuration_digest(_MUTABLE_FIELDS | {"owner", "system_owned"})

    def _configuration_digest(self, fields: frozenset[str]) -> str:
        data = self.to_dict()
        scope = {key: data[key] for key in fields if key in data}
        if "status" in fields:
            # Pausing is an explicit edit. A failed Run may change active to failed by itself.
            scope["status"] = "paused" if self.status == "paused" else "enabled"
        if self.ssh_target is not None:
            scope["ssh_target"] = self.ssh_target.identity_dict()
        scope["id"] = self.id
        return hashlib.sha256(
            json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    @property
    def is_calendar_reminder(self) -> bool:
        return (
            self.calendar_reminder is not None
            and self.calendar_reminder == self.calendar_reminder_scope()
        )

    @property
    def operator_approved(self) -> bool:
        return (
            self.operator_approval is not None and self.operator_approval == self.approval_scope()
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize one CronJob to a JSON-compatible payload.

        Delivery, result, watch and email fields appear only when set, so jobs without
        them keep the format earlier versions wrote.
        """
        data: dict[str, Any] = {
            "id": self.id,
            "agent_id": self.agent_id,
            "name": self.name,
            "prompt": self.prompt,
            "notification_policy": self.notification_policy,
            "schedule_type": self.schedule_type,
            "cron_expression": self.cron_expression,
            "interval_seconds": self.interval_seconds,
            "interval_anchor_at": self.interval_anchor_at,
            "run_at": self.run_at,
            "event_id": self.event_id,
            "event_edge": self.event_edge,
            "event_offset_minutes": self.event_offset_minutes,
            "remaining_runs": self.remaining_runs,
            "session_id": self.session_id,
            "status": self.status,
            "last_fired_at": self.last_fired_at,
            "created_at": self.created_at,
            "project_id": self.project_id,
            "last_attempt_at": self.last_attempt_at,
            "last_completed_at": self.last_completed_at,
            "last_run_id": self.last_run_id,
            "last_outcome": self.last_outcome,
            "last_error": self.last_error,
            "consecutive_failures": self.consecutive_failures,
            "covered_until": self.covered_until,
            "event_progress": (
                None if self.event_progress is None else self.event_progress.to_dict()
            ),
        }
        if self.session_rule == "same":
            data["session_rule"] = self.session_rule
        if self.pending_task_id is not None:
            data["pending_task_id"] = self.pending_task_id
            data["pending_task_bind"] = self.pending_task_bind
        if self.credential_owner != "webhook":
            data["credential_owner"] = self.credential_owner
        if self.system_owned:
            data["system_owned"] = True
        if self.ssh_target is not None:
            data["ssh_target"] = self.ssh_target.to_dict()
        for key in (
            "startup_mode",
            "same_session_generation",
            "same_session_id",
            "armed_after_startup_id",
            "last_started_startup_id",
            "last_started_at",
            "last_work_id",
            "last_session_id",
        ):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        if self.schedule_type == "task":
            del data["prompt"]
        if self.delivery is not None:
            data["delivery"] = self.delivery.to_dict(include_binding=True)
        if self.last_result is not None:
            data["last_result"] = self.last_result.to_dict()
        if self.last_run_silent:
            data["last_run_silent"] = True
        if self.watch is not None:
            data["watch"] = self.watch.to_dict()
        if self.email is not None:
            data["email"] = self.email.to_dict()
        for field_name in (
            "last_checked_at",
            "last_changed_at",
            "last_check_error",
            "watch_retry_at",
        ):
            value = getattr(self, field_name)
            if value is not None:
                data[field_name] = value
        if self.notifications:
            data["notifications"] = [item.to_dict() for item in self.notifications]
        if self.last_delivered_at is not None:
            data["last_delivered_at"] = self.last_delivered_at
        if self.dropped_notifications:
            data["dropped_notifications"] = self.dropped_notifications
        if self.unread_alert is not None:
            data["unread_alert"] = self.unread_alert.to_dict()
        if self.permission_ceiling is not None:
            data["permission_ceiling"] = deepcopy(self.permission_ceiling)
        if self.permission_rules is not None:
            data["permission_rules"] = deepcopy(self.permission_rules)
        if self.calendar_reminder is not None:
            data["calendar_reminder"] = self.calendar_reminder
        if self.operator_approval is not None:
            data["operator_approval"] = self.operator_approval
        if self.working_project_id is not AGENT_DEFAULT_PROJECT:
            data["working_project_id"] = self.working_project_id
        if self.owner is not None:
            # An Extension's trigger has neither an Agent nor a prompt.
            del data["agent_id"], data["prompt"]
            data["owner"] = self.owner.to_dict()
            if self.owner_schedule is not None:
                data["owner_schedule"] = self.owner_schedule
        if self.run_overrides is not None or self._run_overrides_unknown:
            data["run_overrides"] = {
                **deepcopy(self._run_overrides_unknown),
                **({} if self.run_overrides is None else self.run_overrides.as_dict()),
            }
        return data

    def delivery_progress(self) -> dict[str, Any]:
        return {
            "waiting": len(self.notifications),
            "uncertain": sum(item.state in {"sending", "uncertain"} for item in self.notifications),
            "platform_blocked": sum(
                item.state == "pending" and item.platform_blocked for item in self.notifications
            ),
            "error": next((item.error for item in self.notifications if item.error), None),
            "last_delivered_at": self.last_delivered_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CronJob:
        """Create one CronJob from persisted JSON data."""
        return cls(
            id=str(payload["id"]),
            agent_id=str(payload.get("agent_id") or ""),
            name=str(payload["name"]),
            prompt=str(payload.get("prompt") or ""),
            schedule_type=payload["schedule_type"],
            cron_expression=payload.get("cron_expression"),
            interval_seconds=payload.get("interval_seconds"),
            interval_anchor_at=payload.get("interval_anchor_at"),
            run_at=payload.get("run_at"),
            event_id=payload.get("event_id"),
            event_edge=payload.get("event_edge"),
            event_offset_minutes=payload.get("event_offset_minutes"),
            remaining_runs=(
                payload.get("remaining_runs")
                if payload.get("remaining_runs") is not None
                else 1
                if payload["schedule_type"] == "once"
                else None
            ),
            session_id=payload.get("session_id"),
            session_rule=payload.get(
                "session_rule", "pinned" if payload.get("session_id") else "new"
            ),
            same_session_id=payload.get("same_session_id"),
            same_session_generation=payload.get("same_session_generation"),
            startup_mode=payload.get("startup_mode"),
            armed_after_startup_id=payload.get("armed_after_startup_id"),
            last_started_startup_id=payload.get("last_started_startup_id"),
            last_started_at=payload.get("last_started_at"),
            last_work_id=payload.get("last_work_id"),
            last_session_id=payload.get("last_session_id"),
            system_owned=payload.get("system_owned", False),
            credential_owner=payload.get("credential_owner", "webhook"),
            pending_task_id=payload.get("pending_task_id"),
            pending_task_bind=payload.get("pending_task_bind", False),
            ssh_target=SshDirectory.from_dict(payload["ssh_target"])
            if payload.get("ssh_target") is not None
            else None,
            status=payload.get("status") or "active",
            last_fired_at=payload.get("last_fired_at"),
            created_at=str(payload.get("created_at") or _utc_now_iso()),
            project_id=payload.get("project_id"),
            working_project_id=payload.get("working_project_id", AGENT_DEFAULT_PROJECT),
            run_overrides=cron_run_overrides(payload.get("run_overrides")),
            _run_overrides_unknown=deepcopy(
                {
                    key: value
                    for key, value in (payload.get("run_overrides") or {}).items()
                    if key not in RUN_OVERRIDE_FIELDS | _RETIRED_RUN_OVERRIDE_FIELDS
                }
            ),
            last_attempt_at=payload.get("last_attempt_at"),
            last_completed_at=payload.get("last_completed_at"),
            last_run_id=payload.get("last_run_id"),
            notification_policy=payload.get("notification_policy", "all"),
            last_outcome=payload.get("last_outcome"),
            last_error=payload.get("last_error"),
            consecutive_failures=int(payload.get("consecutive_failures") or 0),
            covered_until=payload.get("covered_until"),
            event_progress=(
                None
                if payload.get("event_progress") is None
                else EventProgress.from_dict(payload["event_progress"])
            ),
            delivery=(
                None
                if payload.get("delivery") is None
                else CronDelivery.from_dict(payload["delivery"]).stored()
            ),
            last_result=(
                None
                if payload.get("last_result") is None
                else CronResult.from_dict(payload["last_result"])
            ),
            last_run_silent=payload.get("last_run_silent") is True,
            watch=None if payload.get("watch") is None else CronWatch.from_dict(payload["watch"]),
            last_checked_at=payload.get("last_checked_at"),
            last_changed_at=payload.get("last_changed_at"),
            last_check_error=payload.get("last_check_error"),
            watch_retry_at=payload.get("watch_retry_at"),
            email=(
                None
                if payload.get("email") is None
                else CronEmailTrigger.from_dict(payload["email"])
            ),
            notifications=tuple(
                CronNotification.from_dict(item) for item in payload.get("notifications", [])
            ),
            last_delivered_at=payload.get("last_delivered_at"),
            dropped_notifications=int(payload.get("dropped_notifications") or 0),
            unread_alert=(
                None
                if payload.get("unread_alert") is None
                else CronAlert.from_dict(payload["unread_alert"])
            ),
            permission_ceiling=(
                None
                if payload.get("permission_ceiling") is None
                else deepcopy(dict(payload["permission_ceiling"]))
            ),
            permission_rules=(
                None
                if payload.get("permission_rules") is None
                else deepcopy(dict(payload["permission_rules"]))
            ),
            operator_approval=payload.get("operator_approval"),
            calendar_reminder=payload.get("calendar_reminder"),
            owner=None if payload.get("owner") is None else CronOwner.from_dict(payload["owner"]),
            owner_schedule=payload.get("owner_schedule"),
        )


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
        return cls(extension=extension.strip(), key=key)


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


def _derive_cron_job_name(prompt: object) -> str:
    """Derive the stable name of a new job created without one."""
    for line in str(prompt).splitlines():
        collapsed_line = " ".join(line.split())
        if not collapsed_line:
            continue
        without_markdown = _MARKDOWN_PREFIX_PATTERN.sub("", collapsed_line).strip()
        if without_markdown:
            return without_markdown[:_CRON_JOB_NAME_MAX_LENGTH]
    return "Scheduled Run"


def _parse_duration_seconds(value: str) -> int:
    match = _DURATION_PATTERN.fullmatch(value)
    if match is None:
        raise CronJobValidationError(
            "duration must be a positive whole number followed by m, h, or d"
        )
    try:
        amount = int(match.group("amount"))
    except ValueError as error:
        raise CronJobValidationError("duration is too large") from error
    return amount * _DURATION_UNIT_SECONDS[match.group("unit")]


def _format_duration(seconds: int) -> str:
    for unit in ("d", "h", "m"):
        unit_seconds = _DURATION_UNIT_SECONDS[unit]
        if seconds % unit_seconds == 0:
            return f"{seconds // unit_seconds}{unit}"
    return f"{seconds // _DURATION_UNIT_SECONDS['m']}m"


def _truncate_error(message: str) -> str:
    normalized = " ".join(message.split())
    if len(normalized) <= _LAST_ERROR_MAX_CHARS:
        return normalized
    return f"{normalized[: _LAST_ERROR_MAX_CHARS - 1]}…"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _resolve_timezone(value: str | tzinfo | None) -> tzinfo:
    if isinstance(value, tzinfo):
        return value
    if isinstance(value, str):
        try:
            return named_timezone(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise CronJobValidationError(
                f"timezone is not a known IANA timezone: {value}"
            ) from error
    try:
        from tzlocal import get_localzone

        return get_localzone()
    except Exception as error:
        get_logger("automation.cron").warning("Could not resolve system timezone: %s", error)
        return UTC


def _parse_iso_datetime(value: str, *, field_name: str, allow_naive: bool) -> datetime:
    if not isinstance(value, str) or not value:
        raise CronJobValidationError(f"{field_name} must be a non-empty ISO 8601 timestamp")

    try:
        parsed = datetime.fromisoformat(value)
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


def normalize_job_fields(job: CronJob) -> None:
    if not isinstance(job.notification_policy, str) or job.notification_policy not in {
        "all",
        "errors",
        "muted",
    }:
        raise CronJobValidationError("notification_policy must be all, errors or muted")
    if not isinstance(job.id, str) or not job.id:
        raise CronJobValidationError("id must be a non-empty string")

    if job.owner is not None:
        _normalize_owned_job(job)
        return
    if job.owner_schedule is not None:
        raise CronJobValidationError("owner_schedule requires an Extension owner")
    if not isinstance(job.agent_id, str) or not is_valid_agent_id(job.agent_id.strip()):
        raise CronJobValidationError(
            "agent_id must be 1-64 characters using only letters, numbers, hyphen, or underscore"
        )
    job.agent_id = job.agent_id.strip()

    if not isinstance(job.name, str) or not job.name.strip():
        raise CronJobValidationError("name must be a non-empty string")
    job.name = job.name.strip()

    if job.session_rule not in {"new", "same", "pinned"} or (job.session_rule == "pinned") != bool(
        job.session_id
    ):
        raise CronJobValidationError("Only the pinned Session rule requires a session_id")
    if job.session_rule != "same" and job.same_session_id is not None:
        raise CronJobValidationError("same_session_id requires the same Session rule")
    if job.schedule_type == "startup":
        if job.startup_mode not in {"once", "always"} or not job.armed_after_startup_id:
            raise CronJobValidationError(
                "A startup automation needs its startup mode and arming identity"
            )
    elif job.startup_mode is not None or job.system_owned:
        raise CronJobValidationError(
            "startup_mode and system ownership require a startup automation"
        )
    if job.schedule_type == "task":
        if job.prompt:
            raise CronJobValidationError("The program supplies the prompt for each request")
    elif not isinstance(job.prompt, str) or not job.prompt.strip():
        raise CronJobValidationError("prompt must be a non-empty string")
    job.prompt = job.prompt.strip()

    if job.schedule_type not in _ALLOWED_SCHEDULE_TYPES:
        raise CronJobValidationError("unknown automation trigger")

    if job.status not in _ALLOWED_STATUSES:
        raise CronJobValidationError("status must be active, paused, completed, failed, or missed")

    if job.permission_ceiling is not None:
        try:
            job.ceiling()
        except PermissionRulesError as error:
            raise CronJobValidationError(f"permission_ceiling: {error}") from error
    job.permission_rules = job_permission_rules(job.permission_rules)

    if job.session_id is not None and not isinstance(job.session_id, str):
        raise CronJobValidationError("session_id must be a string when provided")
    if job.session_id is not None:
        normalized_session_id = job.session_id.strip()
        job.session_id = normalized_session_id or None

    if job.project_id is not None:
        if not isinstance(job.project_id, str):
            raise CronJobValidationError("project_id must be a string when provided")
        normalized_project_id = job.project_id.strip()
        if normalized_project_id and not is_valid_project_id(normalized_project_id):
            raise CronJobValidationError(
                "project_id must be 1-64 characters using only letters, numbers, "
                "hyphen, or underscore"
            )
        job.project_id = normalized_project_id or None

    if (
        job.working_project_id is not AGENT_DEFAULT_PROJECT
        and job.working_project_id is not None
        and (
            not isinstance(job.working_project_id, str)
            or not is_valid_project_id(job.working_project_id)
        )
    ):
        raise CronJobValidationError(
            "working_project_id must be a Project id or null for Workspace"
        )
    if (
        job.project_id is not None
        and job.working_project_id is not AGENT_DEFAULT_PROJECT
        and job.working_project_id != job.project_id
    ):
        raise CronJobValidationError("A Project Agent works in its own Project")
    if job.run_overrides is not None:
        if not isinstance(job.run_overrides, AgentOverrides):
            raise CronJobValidationError("run_overrides must contain Model/Reasoning settings")
        if job.run_overrides.permission_ceiling is not None:
            raise CronJobValidationError("run_overrides cannot change permissions")
        job.run_overrides = cron_run_overrides(job.run_overrides.as_dict(), strict=True)

    _parse_utc_timestamp(job.created_at, field_name="created_at")
    if job.last_fired_at is not None:
        _parse_utc_timestamp(job.last_fired_at, field_name="last_fired_at")
    for field_name in (
        "last_attempt_at",
        "last_completed_at",
        "last_checked_at",
        "last_changed_at",
        "watch_retry_at",
    ):
        value = getattr(job, field_name)
        if value is not None:
            _parse_utc_timestamp(value, field_name=field_name)
    if job.last_outcome is not None and job.last_outcome not in _ALLOWED_RUN_OUTCOMES:
        raise CronJobValidationError(
            "last_outcome must be success, failed, cancelled, missed, unknown, or null"
        )
    if (
        isinstance(job.consecutive_failures, bool)
        or not isinstance(job.consecutive_failures, int)
        or job.consecutive_failures < 0
    ):
        raise CronJobValidationError("consecutive_failures must be a non-negative integer")
    if job.remaining_runs is not None and (
        isinstance(job.remaining_runs, bool)
        or not isinstance(job.remaining_runs, int)
        or job.remaining_runs < 0
    ):
        raise CronJobValidationError("remaining_runs must be a non-negative integer or null")
    if job.last_error is not None:
        if not isinstance(job.last_error, str):
            raise CronJobValidationError("last_error must be a string when provided")
        job.last_error = _truncate_error(job.last_error)
    if job.covered_until is not None:
        _parse_utc_timestamp(job.covered_until, field_name="covered_until")
    if job.last_run_id is not None and not isinstance(job.last_run_id, str):
        raise CronJobValidationError("last_run_id must be a string when provided")
    if job.delivery is not None:
        if not isinstance(job.delivery, CronDelivery):
            raise CronJobValidationError("delivery must be a delivery target or null")
        job.delivery = job.delivery.stored()
    if job.delivery is not None and job.delivery.kind == "chat" and job.project_id is not None:
        raise CronJobValidationError(
            "a job of a Project Agent cannot deliver to a chat: Channels belong to Identity Agents"
        )
    if job.email is not None and not isinstance(job.email, CronEmailTrigger):
        raise CronJobValidationError("email must name an email Channel and its filters, or null")
    if job.schedule_type == "email" and job.project_id is not None:
        raise CronJobValidationError(
            "a job of a Project Agent cannot run on email: Channels belong to Identity Agents"
        )
    if job.last_check_error is not None:
        if not isinstance(job.last_check_error, str):
            raise CronJobValidationError("last_check_error must be a string when provided")
        job.last_check_error = _truncate_error(job.last_check_error)
    if job.watch is not None:
        if not isinstance(job.watch, CronWatch):
            raise CronJobValidationError("watch must be a command or URL to check, or null")
        if job.schedule_type not in WATCH_SCHEDULE_TYPES:
            raise CronJobValidationError(
                "watch applies only to a repeating schedule (a cron expression or an "
                "interval), not to a one-time, event, webhook or email schedule"
            )


def _normalize_owned_job(job: CronJob) -> None:
    """An Extension's job has a name and a schedule, and nothing that starts a Run."""
    if not isinstance(job.owner, CronOwner):
        raise CronJobValidationError("owner must name an Extension and a key")
    if job.owner_schedule is not None and (
        not isinstance(job.owner_schedule, str) or not job.owner_schedule.strip()
    ):
        raise CronJobValidationError("owner_schedule must be a non-empty string")
    if not isinstance(job.name, str) or not job.name.strip():
        raise CronJobValidationError("name must be a non-empty string")
    job.name = job.name.strip()
    if job.schedule_type not in OWNED_SCHEDULE_TYPES:
        raise CronJobValidationError(
            "an Extension's trigger runs on a cron expression, an interval, "
            "a one-time instant or a webhook"
        )
    if job.status not in _ALLOWED_STATUSES:
        raise CronJobValidationError("status must be active, paused, completed, failed, or missed")
    if (
        job.agent_id
        or job.prompt
        or job.session_id is not None
        or job.project_id is not None
        or job.working_project_id is not AGENT_DEFAULT_PROJECT
        or job.run_overrides is not None
        or job.delivery is not None
        or job.watch is not None
        or job.email is not None
        or job.permission_ceiling is not None
        or job.permission_rules is not None
    ):
        raise CronJobValidationError(
            "an Extension's trigger has no Agent, prompt, Session, Project, delivery, "
            "watch, email or permissions"
        )
    _parse_utc_timestamp(job.created_at, field_name="created_at")
    for field_name in ("last_fired_at", "last_attempt_at", "last_completed_at", "covered_until"):
        value = getattr(job, field_name)
        if value is not None:
            _parse_utc_timestamp(value, field_name=field_name)
    if job.remaining_runs is not None and (
        isinstance(job.remaining_runs, bool)
        or not isinstance(job.remaining_runs, int)
        or job.remaining_runs < 0
    ):
        raise CronJobValidationError("remaining_runs must be a non-negative integer or null")
    if job.last_error is not None:
        job.last_error = _truncate_error(str(job.last_error))


_SCHEDULE_FIELDS = (
    "schedule_type",
    "cron_expression",
    "interval_seconds",
    "interval_anchor_at",
    "run_at",
    "event_id",
    "event_edge",
    "event_offset_minutes",
)
