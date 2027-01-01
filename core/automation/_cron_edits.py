"""Prepare, publish and roll back Cron catalog edits and their side effects."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from core.automation import _cron_targets as _targets
from core.automation import _cron_timing as _timing
from core.automation._cron_catalog import _DEFAULT_ACTOR
from core.automation._cron_jobs import (
    _MUTABLE_FIELDS,
    _RESTART_FIELDS,
    _SCHEDULE_FIELDS,
    TERMINAL_CRON_JOB_STATUSES,
    CronDurabilityError,
    CronEmailTrigger,
    CronJob,
    CronJobNotFoundError,
    CronJobValidationError,
    CronWatch,
    patch_run_overrides,
    require_editable_trigger,
)
from core.sessions import AGENT_DEFAULT_PROJECT
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.computers.ssh import SshDirectory

_EVENT_FIELDS = frozenset(("event_id", "event_edge", "event_offset_minutes"))
_EVENT_FIELDS_ELSEWHERE = (
    "event_id and the event time apply only to a job bound to a calendar event "
    "(schedule type event)"
)


async def edit(
    service: CronService,
    job_id: str,
    fields: dict[str, Any],
    *,
    expected_before_conversion: tuple[CronJob, str] | None = None,
    expected_triggers: Mapping[str, CronWatch | CronEmailTrigger | None] | None = None,
    rename: bool = False,
    actor: str = _DEFAULT_ACTOR,
    allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
) -> tuple[CronJob, CronJob, list[str], CronDurabilityError | None]:
    """Apply ``fields`` to memory and job tasks, undoing both only before publication.

    Return both job versions, the fields that changed and any durability warning.
    A job that gets a webhook schedule gets a new secret before the save,
    and one that leaves it loses its secret and waiting requests after it.
    """
    async with service._edits:
        current = service._jobs.get(job_id)
        if current is not None and expected_triggers:
            # A partial edit was completed from a detached read. Compare only
            # the trigger settings it retained, never unrelated Run state.
            for field, expected in expected_triggers.items():
                if field not in {"watch", "email"} or getattr(current, field) != expected:
                    raise CronJobValidationError(
                        "The Automation trigger changed. Read the Automation again before editing."
                    )
        # A changed edit saves the whole catalog again and supersedes this
        # warning. A no-op edit has no later checkpoint.
        warning = None
        if current is not None and current.pending_task_id is not None:
            warning = await service.tasks.reconcile(current)
        job, candidate, changed_fields, restart_task = stage_update(
            service, job_id, fields, validate_references=False, rename=rename, actor=actor
        )
        if job.event_id is not None and job.event_id != candidate.event_id:
            await service._event_binding.check_binding_removal(job)
        issued = False
        issued_task: CronJob | None = None
        try:
            if not rename and set(fields) != {"notification_policy"}:
                await _targets.check_ssh_target(service, candidate, allowed_ssh_directory)
            target_changed = False
            directory = job.ssh_target
            if (
                not rename
                and candidate.owner is None
                and set(fields) - {"notification_policy"}
                and fields.get("status") != "paused"
            ):
                directory = await _targets.configured_directory(service, candidate)
                target_changed = directory != job.ssh_target
            if (
                target_changed
                or (changed_fields and changed_fields != ["notification_policy"])
                or "delivery" in fields
            ):
                candidate = service._clone_job(candidate)
                snapshot_target = (
                    not rename
                    and "working_project_id" not in fields
                    and candidate.project_id is None
                    and candidate.session_id is None
                    and any(
                        getattr(job, name) != getattr(candidate, name)
                        for name in ("agent_id", "project_id", "session_id")
                    )
                )
                # A chat is checked when it or the job's Agent changes, so an
                # unrelated edit (pausing, say) works while its Channel is gone.
                await _targets.validate_references_async(
                    service,
                    candidate,
                    check_delivery="delivery" in fields or "agent_id" in changed_fields,
                    bind_delivery="delivery" in fields and not rename,
                    check_email=bool({"email", "agent_id", "schedule_type"} & set(changed_fields)),
                    snapshot_new=snapshot_target,
                    allowed_ssh_directory="operator" if rename else allowed_ssh_directory,
                )
                if candidate.owner is None and not rename and fields.get("status") != "paused":
                    directory = await _targets.configured_directory(service, candidate)
                    target_changed = directory != job.ssh_target
                if snapshot_target:
                    fields = {**fields, "working_project_id": candidate.working_project_id}
                if "delivery" in fields:
                    fields = {**fields, "delivery": candidate.delivery}
                if candidate.schedule_type == "webhook" and job.schedule_type != "webhook":
                    issued = True
                    await settle_before_cancelling(service._webhooks.prepare(job_id))
                if candidate.schedule_type == "task" and (
                    job.schedule_type != "task" or target_changed
                ):
                    candidate.ssh_target = directory
                    issued_task = candidate
                    await settle_before_cancelling(service.tasks.issue(candidate))
                # A fire may have changed the job during validation or credential issuance.
                job, candidate, changed_fields, restart_task = stage_update(
                    service, job_id, fields, validate_references=False, rename=rename, actor=actor
                )
            if candidate.owner is None and not rename:
                if target_changed or changed_fields:
                    candidate = service._clone_job(candidate)
                    candidate.ssh_target = directory
                if target_changed:
                    candidate.same_session_id = candidate.same_session_generation = None
                    changed_fields.append("ssh_target")
                if actor == "rpc" and (target_changed or "operator_approval" in changed_fields):
                    candidate.operator_approval = candidate.approval_scope()
            if expected_before_conversion is not None:
                from core.automation.reminders import checked_reminder

                original, revision = expected_before_conversion
                checked_reminder(service, job, revision)
                if job != original:
                    raise CronJobValidationError(
                        "The job changed during conversion. Reopen it and try again."
                    )
                # Conversion keeps the same Automation and its conversation.
                candidate.same_session_id = job.same_session_id
                candidate.same_session_generation = job.same_session_generation
            if changed_fields:
                job, candidate, changed_fields, warning = await apply_edit(
                    service,
                    job_id,
                    job,
                    candidate,
                    fields,
                    changed_fields,
                    restart_task,
                    rename=rename,
                    actor=actor,
                )
        except BaseException:
            live = service._jobs.get(job_id)
            if issued_task is not None and (
                live is None
                or live.schedule_type != "task"
                or live.ssh_target != issued_task.ssh_target
            ):
                await settle_before_cancelling(service.tasks.discard(issued_task))
            if issued and service._jobs[job_id].schedule_type != "webhook":
                await settle_before_cancelling(service._webhooks.discard_secret(job_id))
            raise
    return service._clone_job(job), service._clone_job(candidate), changed_fields, warning


async def apply_edit(
    service: CronService,
    job_id: str,
    job: CronJob,
    candidate: CronJob,
    fields: dict[str, Any],
    changed_fields: list[str],
    restart_task: bool,
    *,
    rename: bool = False,
    actor: str = _DEFAULT_ACTOR,
) -> tuple[CronJob, CronJob, list[str], CronDurabilityError | None]:
    """Complete every published edit, including credential and inbox changes."""
    directory = candidate.ssh_target
    edited = service._clone_job(candidate)
    warning: CronDurabilityError | None = None

    def publish() -> None:
        service._jobs[job_id] = candidate
        # Job tasks follow memory at once, so a fire in flight sees the edit.
        if service._started and restart_task:
            service._scheduler._restart_job_task(candidate)

    async def save() -> None:
        nonlocal job, candidate, changed_fields, restart_task, edited, warning
        # Runs and notification delivery can settle while the inbox
        # checkpoint writes. Apply only this edit to the current record.
        job, candidate, changed_fields, restart_task = stage_update(
            service, job_id, fields, validate_references=False, rename=rename, actor=actor
        )
        if directory != job.ssh_target:
            candidate = service._clone_job(candidate)
            candidate.same_session_id = candidate.same_session_generation = None
            changed_fields.append("ssh_target")
        candidate.ssh_target = directory
        if actor == "rpc" and (
            directory != job.ssh_target or "operator_approval" in changed_fields
        ):
            candidate.operator_approval = candidate.approval_scope()
        edited = service._clone_job(candidate)
        publish()
        warning = await service._save_edit(undo)

    def undo() -> None:
        if service._jobs.get(job_id) is candidate:
            # A fire during the save records on the live job; keep that.
            _take_back_edit(candidate, before=job, edited=edited)
            service._execution._restore_once_budget(candidate)
            if service._started and restart_task:
                service._scheduler._restart_job_task(candidate)

    reset_email = (None if job.email is None else job.email.channel_id) != (
        None if candidate.email is None else candidate.email.channel_id
    )

    pending = None
    if not reset_email:
        # Apply the staged fields and reserve publication before yielding to a fire.
        publish()
        pending = service._save_edit(undo)

    async def finish() -> None:
        nonlocal warning
        if pending is None:
            await service._emails.discard_after(
                job_id,
                save,
                previous_binding=None if job.email is None else job.email.channel_id,
            )
        else:
            warning = await pending
        if job.schedule_type == "webhook" and candidate.schedule_type != "webhook":
            await service._webhooks.discard(job_id)
        if job.schedule_type == "task" and (
            candidate.schedule_type != "task" or candidate.ssh_target != job.ssh_target
        ):
            await service.tasks.discard(job)
        if watch_check_changed(job, candidate, rename=rename):
            await renew_watch(service, candidate)

    await settle_before_cancelling(finish())
    return job, candidate, changed_fields, warning


async def renew_watch(service: CronService, job: CronJob) -> None:
    """After a saved watch change: forget the baseline, and check a new watch at once.

    The ordered writer removes the baseline before the first check can write one.
    """
    await service._watcher.remove_baseline(job.id)
    if service._started and job.status == "active" and job.watch is not None:
        service._watcher.start_first_check(job.id)


def stage_update(
    service: CronService,
    job_id: str,
    fields: dict[str, Any],
    *,
    validate_references: bool = True,
    rename: bool = False,
    actor: str = _DEFAULT_ACTOR,
) -> tuple[CronJob, CronJob, list[str], bool]:
    """Validate ``fields`` against a job without applying them.

    Returns the current job, the updated candidate, the names that changed
    and whether the job's task must restart. Without changes the candidate
    is the current job itself. ``validate_references=False`` leaves the
    blocking target and Session reads to the caller. ``rename`` moves the
    retained notifications of the job's earlier Agent id to the new one: an
    Agent rename moves their Channel too, while an ordinary edit never
    redirects an older message.
    """
    service._ensure_jobs_loaded()
    job = service._jobs.get(job_id)
    if job is None:
        raise CronJobNotFoundError(f"Cron job not found: {job_id}")

    if not rename:
        require_editable_trigger(job.schedule_type, actor)
        require_editable_trigger(fields.get("schedule_type", job.schedule_type), actor)

    unknown_fields = sorted(set(fields) - _MUTABLE_FIELDS)
    if unknown_fields:
        joined = ", ".join(unknown_fields)
        raise CronJobValidationError(f"Unsupported cron job fields: {joined}")

    if not fields:
        return job, job, [], False

    fields = dict(fields)
    if "session_id" in fields and "session_rule" not in fields:
        fields["session_rule"] = "pinned" if fields["session_id"] else "new"
    if fields.get("session_rule") in {"new", "same"}:
        fields.setdefault("session_id", None)
    if fields.get("schedule_type", job.schedule_type) == "task" and job.schedule_type != "task":
        fields.setdefault("prompt", "")
    if fields.get("schedule_type", job.schedule_type) != "startup" and job.startup_mode:
        fields.setdefault("startup_mode", None)
    if isinstance(fields.get("run_overrides"), dict):
        fields["run_overrides"] = patch_run_overrides(job.run_overrides, fields["run_overrides"])
    if (
        not rename
        and "working_project_id" not in fields
        and any(
            name in fields and fields[name] != getattr(job, name)
            for name in ("agent_id", "project_id", "session_id")
        )
    ):
        # A changed target derives its context anew. Fresh Identity targets
        # capture the current default during reference validation.
        fields["working_project_id"] = AGENT_DEFAULT_PROJECT

    if (
        job.status in TERMINAL_CRON_JOB_STATUSES
        and not rename
        and any(
            getattr(job, name) != value
            for name, value in fields.items()
            if name != "notification_policy"
        )
    ):
        raise CronJobValidationError(
            "Completed or missed jobs are immutable history and cannot be changed"
        )

    candidate = service._clone_job(job)
    for field_name, field_value in fields.items():
        setattr(candidate, field_name, field_value)
    if not rename and any(
        getattr(candidate, key) != getattr(job, key)
        for key in (
            "agent_id",
            "project_id",
            "working_project_id",
            "session_rule",
            "schedule_type",
        )
    ):
        candidate.same_session_id = candidate.same_session_generation = None
    if (
        not rename
        and actor != "skill_merge"
        and (candidate.schedule_type == "startup" or job.schedule_type == "startup")
        and any(
            getattr(candidate, key) != getattr(job, key)
            for key in fields
            if key != "notification_policy"
        )
    ):
        service.startup.require_idle(job_id)
        if candidate.schedule_type == "startup" and "status" not in fields:
            candidate.status = "active"
        candidate.armed_after_startup_id = (
            service.startup.startup_id if candidate.schedule_type == "startup" else None
        )
        candidate.last_started_startup_id = candidate.last_work_id = candidate.last_started_at = (
            None
        )
        candidate.last_session_id = candidate.last_run_id = candidate.last_completed_at = None
        candidate.last_completed_run_id = None
        candidate.last_outcome = candidate.last_error = None
    if rename and candidate.agent_id != job.agent_id:
        candidate.notifications = tuple(
            dataclasses.replace(item, agent_id=candidate.agent_id)
            if item.agent_id == job.agent_id
            else item
            for item in job.notifications
        )
    if candidate.schedule_type == "once":
        if "remaining_runs" in fields and candidate.remaining_runs is None:
            raise CronJobValidationError(
                "repeat cannot be null for a one-time schedule; use repeat: 1"
            )
        if (
            "schedule_type" in fields
            and job.schedule_type != "once"
            and "remaining_runs" not in fields
            and job.remaining_runs != 1
        ):
            raise CronJobValidationError("Changing to a one-time schedule requires repeat: 1")
    if candidate.schedule_type != "event" and any(
        fields.get(name) is not None for name in _EVENT_FIELDS
    ):
        raise CronJobValidationError(_EVENT_FIELDS_ELSEWHERE)
    if candidate.schedule_type == "event" and job.schedule_type != "event":
        # The event's occurrences drive the repetition; a run budget does not carry over.
        if "remaining_runs" not in fields:
            candidate.remaining_runs = None
        # Without an event time the job runs at each occurrence's start.
        if fields.get("event_edge") is None:
            candidate.event_edge = "start"
            candidate.event_offset_minutes = fields.get("event_offset_minutes") or 0
    if (
        candidate.schedule_type == "interval"
        and "interval_anchor_at" not in fields
        and (job.schedule_type != "interval" or candidate.interval_seconds != job.interval_seconds)
    ):
        candidate.interval_anchor_at = _timing._utc_now_iso()
    if candidate.status == "active" and job.status == "failed":
        candidate.consecutive_failures = 0
        # Enabling the stopped job again answers the alert about its failures.
        if candidate.unread_alert is not None and candidate.unread_alert.kind == "failure":
            candidate.unread_alert = None
        if candidate.remaining_runs == 0:
            candidate.remaining_runs = 1
    if candidate.schedule_type == "webhook" and job.schedule_type != "webhook":
        service._webhooks.check_available()
    watch_changed = watch_check_changed(job, candidate, rename=rename)
    if watch_changed:
        # Checks of an earlier watch say nothing about this one.
        candidate.last_checked_at = None
        candidate.last_changed_at = None
        candidate.last_check_error = None
    if job.watch_retry_at and (watch_changed or job.status != candidate.status):
        candidate.watch_retry_at = None
        candidate.consecutive_failures = 0
    if candidate.status == "active" and (
        job.status != "active"
        or watch_changed
        or any(getattr(job, name) != getattr(candidate, name) for name in _SCHEDULE_FIELDS)
    ):
        # Fires due while the job was inactive, on its earlier schedule or
        # under its earlier watch are not owed.
        candidate.covered_until = _timing._utc_now_iso()
        candidate.event_progress = None

    changed_fields = sorted(
        field_name
        for field_name in fields
        if getattr(job, field_name) != getattr(candidate, field_name)
    )
    scope_changed = bool(set(changed_fields) - {"name", "notification_policy", "status"})
    renew_approval = (actor == "rpc" and (scope_changed or fields.get("status") == "active")) or (
        rename and job.operator_approved
    )
    if scope_changed and not rename and not renew_approval:
        candidate.operator_approval = None
    if renew_approval or candidate.operator_approval != job.operator_approval:
        changed_fields.append("operator_approval")
    if not changed_fields:
        return job, job, [], False
    candidate.calendar_reminder = None

    service._validate_job(
        candidate,
        validate_references=validate_references and changed_fields != ["notification_policy"],
    )
    # A claim is keyed by job id. With no readable fire time a restart
    # would hold the replacement too, even after a successful edit.
    if job.once_fire_held and (
        candidate.schedule_type != job.schedule_type or candidate.run_at != job.run_at
    ):
        raise CronJobValidationError(
            "vBot cannot reschedule this job because it could not read its execution record. "
            "Disable the job and check whether it already ran before creating a new one."
        )
    if not rename and (candidate.agent_id, candidate.project_id) != (
        job.agent_id,
        job.project_id,
    ):
        candidate._delivery_agent = object()
    if watch_changed:
        service._check_watch_available(candidate)
    if (
        candidate.schedule_type == "once"
        and job.status not in TERMINAL_CRON_JOB_STATUSES
        and candidate.run_at != job.run_at
        and "remaining_runs" not in fields
    ):
        # A new once time arms a new fire even while the previous Run is
        # still settling with its own fire already consumed.
        candidate.remaining_runs = 1
    if set(_SCHEDULE_FIELDS) & set(changed_fields) or (
        candidate.status == "active" and job.status != "active"
    ):
        service._event_binding._check_event_binding(candidate)
    if {"run_at", "schedule_type"} & set(changed_fields) or (
        candidate.status == "active"
        and (job.status != "active" or (job.remaining_runs == 0 and candidate.remaining_runs == 1))
    ):
        # Restoring the budget of a still-running one-time job also
        # re-arms it, even though its status is already active.
        service._reject_past_once_run(candidate)
    service._validate_capacity(candidate, replacing_id=job_id)
    if renew_approval:
        candidate.operator_approval = candidate.approval_scope()
    if rename and job.is_calendar_reminder:
        # The same Agent still delivers this notification. Rebind only
        # a verified marker, never adopt a manually edited job.
        candidate.calendar_reminder = candidate.calendar_reminder_scope()
    restart_task = not _RESTART_FIELDS.isdisjoint(changed_fields)
    return job, candidate, changed_fields, restart_task


def _take_back_edit(live: CronJob, *, before: CronJob, edited: CronJob) -> None:
    """Undo an edit on the live job without losing what a fire recorded since.

    Each field the edit changed returns to its earlier value unless a fire changed
    it again; runs a fire spent from the edited budget are spent from the restored one.
    """
    for field_name in (item.name for item in dataclasses.fields(CronJob)):
        old, new = getattr(before, field_name), getattr(edited, field_name)
        current = getattr(live, field_name)
        if old == new:
            continue
        if current == new:
            setattr(live, field_name, old)
        elif field_name == "remaining_runs" and isinstance(new, int) and isinstance(current, int):
            live.remaining_runs = None if old is None else max(old - (new - current), 0)


def watch_check_changed(before: CronJob, after: CronJob, *, rename: bool = False) -> bool:
    """A new check or command context needs a fresh baseline; renames keep identity."""
    if before.watch is None:
        return after.watch is not None
    if not before.watch.same_check(after.watch):
        return True
    return (
        not rename
        and after.watch is not None
        and after.watch.kind == "command"
        and any(
            getattr(before, name) != getattr(after, name)
            for name in ("agent_id", "project_id", "working_project_id", "session_id")
        )
    )
