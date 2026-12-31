"""Cron catalog format, raw JSON validation and per-record diagnostics."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any

from core.automation._cron_fields import (
    cron_run_overrides,
    job_permission_rules,
    normalize_job_fields,
)
from core.automation._cron_notification_model import (
    ALERT_FIELDS,
    NOTIFICATION_FIELDS,
    CronAlert,
    CronNotification,
)
from core.automation._cron_values import (
    _ALLOWED_EVENT_EDGES,
    _ALLOWED_RUN_OUTCOMES,
    _ALLOWED_SCHEDULE_TYPES,
    _ALLOWED_STATUSES,
    _DELIVERY_FIELDS,
    _LAST_RESULT_FIELDS,
    _RETIRED_RUN_OVERRIDE_FIELDS,
    _WATCH_KINDS,
    MAX_EVENT_OFFSET_MINUTES,
    MIN_INTERVAL_SECONDS,
    RUN_OVERRIDE_FIELDS,
    CronDelivery,
    CronEmailTrigger,
    CronJobValidationError,
    CronOwner,
    CronResult,
    CronStorageError,
    CronWatch,
    EventProgress,
)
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
)
from core.settings import is_valid_agent_id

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
    "last_completed_run_id",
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
_WATCH_FIELDS = frozenset((*_WATCH_KINDS, "always"))
_EMAIL_FIELDS = frozenset(("channel_id", "senders", "subject"))
_OWNER_FIELDS = frozenset(("extension", "key"))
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


def validate_cron_jobs_file(jobs_path: str | Path) -> JsonValidationReport:
    """Validate persisted ``cron/jobs.json`` without consuming it."""
    return validate_json_file(jobs_path, validate_cron_jobs_data, missing_ok=True)


def _load_cron_jobs_payload(jobs_path: str | Path) -> list[Any]:
    """Load the job entries without letting one bad job reject its siblings."""
    try:
        data = load_validated_json_file(jobs_path, _validate_cron_jobs_root, missing_ok=False)
    except JsonConfigValidationError as error:
        raise CronStorageError.from_catalog_error(error) from error
    return list(data["jobs"])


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
    from core.automation._cron_jobs import CronJob
    from core.automation._cron_schedule import ScheduleFieldError, normalize_job_schedule
    from core.automation._cron_timing import _utc_now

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
    now = _utc_now()
    for index, item in enumerate(entries or []):
        path = f"$.jobs[{index}]"
        before = len(diagnostics)
        _validate_cron_job_data(diagnostics, path, item)
        if any(d.severity == "error" for d in diagnostics[before:]):
            continue
        # Decode a detached record like the loader. No live target lookups or
        # effective timezone are available in a standalone file check.
        try:
            job = CronJob.from_dict(item)
            normalize_job_fields(job)
            normalize_job_schedule(UTC, now, job)
        except ScheduleFieldError as error:
            hint = {
                "cron_expression": " Use five valid cron fields, e.g. 0 9 * * *.",
                "interval_anchor_at": " Supply an ISO 8601 timestamp in UTC.",
                "run_at": " Supply an ISO 8601 timestamp.",
            }.get(error.field, "")
            add_error(diagnostics, f"{path}.{error.field}", f"{error}{hint}")
        except (CronJobValidationError, TypeError, ValueError) as error:
            add_error(diagnostics, path, str(error))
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
        "last_completed_run_id",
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
