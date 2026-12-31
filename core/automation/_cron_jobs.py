"""Cron job records, their field types and validation for catalog consumers."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from core.automation._cron_diagnostics import (
    _MUTABLE_FIELDS,
    CRON_JOB_SHAPE,
    CRON_JOBS_FORMAT,
    _load_cron_jobs_payload,
    _validate_cron_job_data,
    validate_cron_jobs_data,
    validate_cron_jobs_file,
)
from core.automation._cron_fields import (
    _RESTART_FIELDS,
    _SCHEDULE_FIELDS,
    _as_utc,
    _derive_cron_job_name,
    _format_duration,
    _parse_duration_seconds,
    _resolve_timezone,
    _target_validation_error,
    _truncate_error,
    cron_run_overrides,
    job_permission_rules,
    normalize_job_fields,
    patch_run_overrides,
)
from core.automation._cron_notification_model import (
    CronAlert,
    CronNotification,
)
from core.automation._cron_timing import _utc_now_iso
from core.automation._cron_values import (
    _RETIRED_RUN_OVERRIDE_FIELDS,
    CRON_EXPRESSION_FIELD_COUNT,
    LAST_RESULT_MAX_CHARS,
    MAX_ACTIVE_CRON_JOBS,
    MAX_CONCURRENT_CRON_RUNS,
    MAX_CONSECUTIVE_CRON_FAILURES,
    MAX_EVENT_OFFSET_MINUTES,
    MAX_PROJECTED_OCCURRENCES_PER_JOB,
    MAX_STORED_CRON_JOBS,
    MIN_INTERVAL_SECONDS,
    OWNED_SCHEDULE_TYPES,
    RUN_OVERRIDE_FIELDS,
    TERMINAL_CRON_JOB_STATUSES,
    CronConversionRequiredError,
    CronDelivery,
    CronDurabilityError,
    CronEmailTrigger,
    CronJobInPastError,
    CronJobNotFoundError,
    CronJobStatus,
    CronJobValidationError,
    CronOccurrence,
    CronOwner,
    CronResult,
    CronRunOutcome,
    CronServiceError,
    CronStorageError,
    CronTargetAgentNotFoundError,
    CronTargetError,
    CronTargetProjectNotFoundError,
    CronTargetUnavailableError,
    CronWatch,
    DeliveryKind,
    EventEdge,
    EventProgress,
    OperatorAutomationError,
    ParsedSchedule,
    ScheduleType,
    WatchKind,
    _parse_iso_datetime,
    _parse_utc_timestamp,
    require_editable_trigger,
)
from core.computers.ssh import SshDirectory
from core.permissions import PermissionCeiling
from core.projects import AgentOverrides
from core.sessions import AGENT_DEFAULT_PROJECT, WorkingProjectChoice

__all__ = [
    "CRON_EXPRESSION_FIELD_COUNT",
    "CRON_JOBS_FORMAT",
    "CRON_JOB_SHAPE",
    "CronConversionRequiredError",
    "CronDelivery",
    "CronDurabilityError",
    "CronEmailTrigger",
    "CronJob",
    "CronJobInPastError",
    "CronJobNotFoundError",
    "CronJobStatus",
    "CronJobValidationError",
    "CronOccurrence",
    "CronOwner",
    "CronResult",
    "CronRunOutcome",
    "CronServiceError",
    "CronStorageError",
    "CronTargetAgentNotFoundError",
    "CronTargetError",
    "CronTargetProjectNotFoundError",
    "CronTargetUnavailableError",
    "CronWatch",
    "DeliveryKind",
    "EventEdge",
    "EventProgress",
    "LAST_RESULT_MAX_CHARS",
    "MAX_ACTIVE_CRON_JOBS",
    "MAX_CONCURRENT_CRON_RUNS",
    "MAX_CONSECUTIVE_CRON_FAILURES",
    "MAX_EVENT_OFFSET_MINUTES",
    "MAX_PROJECTED_OCCURRENCES_PER_JOB",
    "MAX_STORED_CRON_JOBS",
    "MIN_INTERVAL_SECONDS",
    "OWNED_SCHEDULE_TYPES",
    "OperatorAutomationError",
    "ParsedSchedule",
    "ScheduleType",
    "TERMINAL_CRON_JOB_STATUSES",
    "WatchKind",
    "_MUTABLE_FIELDS",
    "_RESTART_FIELDS",
    "_SCHEDULE_FIELDS",
    "_as_utc",
    "_derive_cron_job_name",
    "_format_duration",
    "_load_cron_jobs_payload",
    "_parse_duration_seconds",
    "_parse_iso_datetime",
    "_parse_utc_timestamp",
    "_resolve_timezone",
    "_target_validation_error",
    "_truncate_error",
    "_validate_cron_job_data",
    "cron_run_overrides",
    "job_permission_rules",
    "normalize_job_fields",
    "patch_run_overrides",
    "require_editable_trigger",
    "validate_cron_jobs_data",
    "validate_cron_jobs_file",
]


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
    last_completed_run_id: str | None = None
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
    # Process-local. Startup rechecks the claim before arming this job.
    once_fire_held: bool = field(default=False, repr=False, compare=False)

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
            "last_completed_run_id",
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
            last_completed_run_id=payload.get("last_completed_run_id"),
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
