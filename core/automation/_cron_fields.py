"""Cron field normalization for job creation, edits and catalog loading."""

from __future__ import annotations

import re
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfoNotFoundError

from core.automation._cron_values import (
    _ALLOWED_RUN_OUTCOMES,
    _ALLOWED_SCHEDULE_TYPES,
    _ALLOWED_STATUSES,
    OWNED_SCHEDULE_TYPES,
    RUN_OVERRIDE_FIELDS,
    WATCH_SCHEDULE_TYPES,
    CronDelivery,
    CronEmailTrigger,
    CronJobValidationError,
    CronOwner,
    CronTargetAgentNotFoundError,
    CronTargetError,
    CronTargetProjectNotFoundError,
    CronTargetUnavailableError,
    CronWatch,
    _parse_utc_timestamp,
)
from core.permissions import (
    PermissionRulesError,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects import (
    AgentOverrides,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.sessions import AGENT_DEFAULT_PROJECT
from core.settings import is_valid_agent_id, is_valid_project_id
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    from core.automation._cron_jobs import CronJob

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

_LAST_ERROR_MAX_CHARS = 500

_CRON_JOB_NAME_MAX_LENGTH = 80

_DURATION_PATTERN = re.compile(r"^(?P<amount>[1-9]\d*)(?P<unit>[mhd])$")

_DURATION_UNIT_SECONDS = {"m": 60, "h": 60 * 60, "d": 24 * 60 * 60}

_MARKDOWN_PREFIX_PATTERN = re.compile(r"^(?:(?:#{1,6}|>|[-*+])\s+|\d+[.)]\s+|\[[ xX]\]\s*)+")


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
    for field_name in ("last_run_id", "last_completed_run_id"):
        value = getattr(job, field_name)
        if value is not None and not isinstance(value, str):
            raise CronJobValidationError(f"{field_name} must be a string when provided")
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
