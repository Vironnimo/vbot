"""Cron catalog, durable fire claims and execution lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, tzinfo
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast, override

from core.automation import _cron_claims as _claims
from core.automation import _cron_edits as _changes
from core.automation import _cron_schedule as _schedule
from core.automation import _cron_targets as _targets
from core.automation import _cron_timing as _timing
from core.automation._cron_binding import CronEventBinding
from core.automation._cron_catalog import _DEFAULT_ACTOR, EventCalendar, _owner_name
from core.automation._cron_catalog import CronCatalog as _CronCatalog
from core.automation._cron_delivery import (
    ChatDelivery,
    CronFailureAlert,
)
from core.automation._cron_edits import _EVENT_FIELDS_ELSEWHERE, watch_check_changed
from core.automation._cron_email import CronEmails
from core.automation._cron_execution import (
    CronExecution,
    CronFire,
    OwnerFireHandler,
)
from core.automation._cron_inbox import InboxCounts
from core.automation._cron_jobs import (
    _SCHEDULE_FIELDS,
    CRON_EXPRESSION_FIELD_COUNT,
    CRON_JOBS_FORMAT,
    LAST_RESULT_MAX_CHARS,
    MAX_ACTIVE_CRON_JOBS,
    MAX_CONCURRENT_CRON_RUNS,
    MAX_CONSECUTIVE_CRON_FAILURES,
    MAX_PROJECTED_OCCURRENCES_PER_JOB,
    MAX_STORED_CRON_JOBS,
    MIN_INTERVAL_SECONDS,
    TERMINAL_CRON_JOB_STATUSES,
    CronConversionRequiredError,
    CronDelivery,
    CronDurabilityError,
    CronEmailTrigger,
    CronJob,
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
    ParsedSchedule,
    ScheduleType,
    WatchKind,
    _derive_cron_job_name,
    _load_cron_jobs_payload,
    _validate_cron_job_data,
    cron_run_overrides,
    job_permission_rules,
    normalize_job_fields,
    require_editable_trigger,
    validate_cron_jobs_data,
    validate_cron_jobs_file,
)
from core.automation._cron_notification_model import CronAlert
from core.automation._cron_notification_model import CronNotification as CronNotification
from core.automation._cron_notifications import CronNotifications
from core.automation._cron_scheduler import CronScheduler
from core.automation._cron_watch import WatchCheckError, WatchChecks
from core.automation._cron_watcher import CronWatcher
from core.automation._cron_webhook_events import WEBHOOK_BODY_MAX_BYTES, WEBHOOK_PATH_PREFIX
from core.automation._cron_webhooks import (
    CronWebhooks,
    WebhookReach,
    WebhookReceipt,
    WebhookStatus,
)
from core.automation.bootstrap import StartupTriggers
from core.automation.inputs import ProgramTasks
from core.calendar import CalendarStorageError
from core.config_validation import JsonDiagnostic
from core.json_documents import JsonDocumentWriteError, has_retained_id, write_json_document
from core.projects import AgentOverrides
from core.secrets._references import EMPTY_MASKER, SecretMasker
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    WorkingProjectChoice,
)
from core.utils.atomic import AtomicWriteSyncError, sync_directory
from core.utils.file_status import exists_strict
from core.utils.ids import new_id
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.automation import TriggerService
    from core.calendar import CalendarEvent
    from core.computers.ssh import SshDirectory
    from core.projects import AgentResolver
    from core.sessions import ChatSessionManager

__all__ = [
    "CRON_EXPRESSION_FIELD_COUNT",
    "ChatDelivery",
    "CronAlert",
    "CronConversionRequiredError",
    "CronDelivery",
    "CronDurabilityError",
    "CronEmailTrigger",
    "CronFailureAlert",
    "CronJob",
    "CronJobInPastError",
    "CronJobNotFoundError",
    "CronJobStatus",
    "CronJobValidationError",
    "CronOccurrence",
    "CronResult",
    "CronRunOutcome",
    "CronFire",
    "CronOwner",
    "CronServiceError",
    "CronStorageError",
    "CronTargetAgentNotFoundError",
    "CronTargetError",
    "CronTargetProjectNotFoundError",
    "CronTargetUnavailableError",
    "CronWatch",
    "DeliveryKind",
    "EventCalendar",
    "InboxCounts",
    "LAST_RESULT_MAX_CHARS",
    "MAX_ACTIVE_CRON_JOBS",
    "MAX_CONCURRENT_CRON_RUNS",
    "MAX_CONSECUTIVE_CRON_FAILURES",
    "MAX_PROJECTED_OCCURRENCES_PER_JOB",
    "MAX_STORED_CRON_JOBS",
    "MIN_INTERVAL_SECONDS",
    "OwnerFireHandler",
    "ParsedSchedule",
    "ScheduleType",
    "TERMINAL_CRON_JOB_STATUSES",
    "WEBHOOK_BODY_MAX_BYTES",
    "WEBHOOK_PATH_PREFIX",
    "WatchCheckError",
    "WatchChecks",
    "WatchKind",
    "WebhookReach",
    "WebhookReceipt",
    "WebhookStatus",
    "validate_cron_jobs_data",
    "validate_cron_jobs_file",
    "CronService",
    "cron_run_overrides",
    "cron_change_result",
    "job_permission_rules",
    "watch_check_changed",
]


_LOGGER = get_logger("automation.cron")


async def cron_change_result[T](change: Awaitable[T]) -> tuple[T, bool]:
    """Return the applied result and whether durability is unconfirmed.

    Wrap one catalog mutation at an edge that can display a warning alongside
    success. A failure before publication still propagates.
    """
    try:
        return await change, False
    except CronDurabilityError as error:
        return error.result, True


class CronService(_CronCatalog):
    """Manage cron jobs, persistence, and per-job scheduling tasks.

    Job tasks and job edits run on the Event Loop and await their writes on the
    ``cron`` ordered writer. An edit checks its target Agent and Session on the
    Session database's pool, then applies to memory and the job tasks at once and
    saves. Only failure before publication undoes the edit. A published edit
    whose durability cannot be confirmed raises CronDurabilityError with its
    result. Edits run one at a time and finish even when their caller is cancelled.

    With a ``calendar``, jobs can run at the occurrences of a calendar event
    (schedule type ``event``). The calendar asks this service before an event
    change and after an event is deleted (``check_event_change`` and
    ``event_deleted``), and its change notifications wake the event jobs.

    A job with a ``watch`` checks a command or URL at each due time and runs
    only when the output changed (``_cron_watcher``); the Runtime wires the
    checks in (``set_watch_checks``).

    A ``webhook`` job runs when its URL receives a request that proves the
    job's secret (``_cron_webhooks``). The secrets live in the Secret Store the
    Runtime wires in (``set_webhook_secrets``); the server tells the service
    its address (``bind_webhook_url``) and hands it each request
    (``receive_webhook``).

    An ``email`` job runs when an email Channel of its Identity Agent receives
    a mail that matches its filters (``_cron_email``). The service is the
    Channels' mail sink: they hand it each mail no conversation takes
    (``accept_mail``).
    """

    def __init__(
        self,
        trigger_service: TriggerService,
        data_root: str | Path,
        *,
        agent_resolver: AgentResolver | None = None,
        ssh_target: Callable[[CronJob], SshDirectory | None] | None = None,
        sessions: ChatSessionManager | None = None,
        tz: str | tzinfo | None = None,
        calendar: EventCalendar | None = None,
        startup_id: str | None = None,
        secret_masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER,
    ) -> None:
        self._secret_masker = secret_masker
        self._storage_conditions = LoggedConditions()
        super().__init__(data_root, tz, calendar, sessions)
        self._trigger_service = trigger_service
        self._agent_resolver = agent_resolver
        self._ssh_target = ssh_target
        self._notifications = CronNotifications(self)
        # The fire handlers of the Extensions that own jobs, by Extension name.
        self._owner_handlers: dict[str, OwnerFireHandler] = {}
        self._crash_saves: set[asyncio.Task[bool]] = set()
        self._scheduler: CronScheduler = CronScheduler(self)
        self._execution: CronExecution = CronExecution(self)
        self._event_binding: CronEventBinding = CronEventBinding(self)
        self._watcher: CronWatcher = CronWatcher(self)
        self._webhooks: CronWebhooks = CronWebhooks(self)
        self._emails: CronEmails = CronEmails(self)
        self.tasks = ProgramTasks(self)
        self.startup = StartupTriggers(self, startup_id)
        if calendar is not None:
            calendar.add_changed_callback(self._event_binding._on_calendar_changed)

    async def create_job(
        self,
        *,
        agent_id: str,
        name: str | None = None,
        prompt: str = "",
        schedule_type: ScheduleType,
        cron_expression: str | None = None,
        interval_seconds: int | None = None,
        interval_anchor_at: str | None = None,
        run_at: str | None = None,
        event_id: str | None = None,
        event_edge: EventEdge | None = None,
        event_offset_minutes: int | None = None,
        remaining_runs: int | None = None,
        session_id: str | None = None,
        session_rule: str | None = None,
        startup_mode: str | None = None,
        system_owned: bool = False,
        status: CronJobStatus = "active",
        project_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        run_overrides: AgentOverrides | None = None,
        delivery: CronDelivery | None = None,
        notification_policy: str = "all",
        watch: CronWatch | None = None,
        email: CronEmailTrigger | None = None,
        permission_ceiling: dict[str, Any] | None = None,
        permission_rules: dict[str, Any] | None = None,
        actor: str = _DEFAULT_ACTOR,
        allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
        owner: CronOwner | None = None,
        owner_schedule: str | None = None,
    ) -> CronJob:
        """Create and persist a new cron job.

        ``project_id=None`` is a global/identity target (unchanged); a set value
        scopes the fired Session/Run to that project's anchor. An ``event`` job
        names an existing calendar event; occurrences due before it was created
        are not owed. ``delivery`` says where each Run's final answer goes; a
        chat must belong to a Channel of the job's Identity Agent. ``watch``
        makes a recurring job run only when the output of its check changed;
        an active job checks it at once (:meth:`await_first_check`). An
        ``email`` job names in ``email`` an email Channel of its Agent and the
        filters its mails must match.
        ``permission_ceiling`` is the creating Session's boundary
        (``PermissionBoundary.to_ceiling_dict(source="cron")``); every fire
        runs under it. ``permission_rules`` are the user's rules for this job's
        Runs, which replace the Agent's per part; only the user's surfaces set them.

        With ``owner`` the job belongs to an Extension (use
        :meth:`create_owned_job`): it has no Agent or prompt, and its fires
        call that Extension's fire handler instead of starting a Run.
        """
        require_editable_trigger(schedule_type, actor)
        if schedule_type != "event" and (
            event_id is not None or event_edge is not None or event_offset_minutes is not None
        ):
            raise CronJobValidationError(_EVENT_FIELDS_ELSEWHERE)
        async with self._edits:
            self._ensure_jobs_loaded()
            # Update continuations are private to the updater, including their history.
            if (
                not system_owned
                and sum(not job.system_owned for job in self._jobs.values()) >= MAX_STORED_CRON_JOBS
            ):
                raise CronJobValidationError(
                    f"Cron stores at most {MAX_STORED_CRON_JOBS} jobs; delete history first"
                )
            if schedule_type == "interval" and interval_anchor_at is None:
                interval_anchor_at = _timing._utc_now_iso()
            job = CronJob(
                id=new_id(
                    "cron",
                    claim=lambda candidate: (
                        candidate not in self._jobs
                        and not has_retained_id(self._invalid_job_entries, candidate)
                    ),
                ),
                agent_id=agent_id,
                name=name if name is not None else _derive_cron_job_name(prompt),
                prompt=prompt,
                schedule_type=schedule_type,
                cron_expression=cron_expression,
                interval_seconds=interval_seconds,
                interval_anchor_at=interval_anchor_at,
                run_at=run_at,
                event_id=event_id,
                event_edge=event_edge,
                event_offset_minutes=event_offset_minutes,
                remaining_runs=remaining_runs,
                session_id=session_id,
                session_rule=session_rule
                if session_rule is not None
                else ("pinned" if session_id else "new"),
                startup_mode=startup_mode,
                system_owned=system_owned,
                credential_owner="task" if schedule_type == "task" else "webhook",
                armed_after_startup_id=self.startup.startup_id
                if schedule_type == "startup"
                else None,
                status=status,
                last_fired_at=None,
                created_at=_timing._utc_now_iso(),
                project_id=project_id,
                working_project_id=working_project_id,
                run_overrides=run_overrides,
                delivery=delivery,
                notification_policy=notification_policy,
                watch=watch,
                email=email,
                permission_ceiling=permission_ceiling,
                permission_rules=permission_rules,
                owner=owner,
                owner_schedule=owner_schedule,
            )
            await self._prepare_new_job(job, actor, allowed_ssh_directory)
            self._validate_capacity(job)
            self._jobs[job.id] = job

            def undo() -> None:
                self._jobs.pop(job.id, None)

            async def save() -> CronDurabilityError | None:
                if job.schedule_type in {"webhook", "task"}:
                    try:
                        if job.schedule_type == "task":
                            await self.tasks.issue(job)
                        else:
                            await self._webhooks.issue_secret(job.id)
                    except BaseException:
                        self._jobs.pop(job.id, None)
                        raise
                try:
                    warning = await self._save_edit(undo)
                except BaseException:
                    if job.schedule_type == "webhook":
                        await self._webhooks.discard_secret(job.id)
                    elif job.schedule_type == "task":
                        await self.tasks.discard(job)
                    raise
                if self._started and job.status == "active":
                    self._scheduler._start_job_task(job)
                    if job.watch is not None:
                        self._watcher.start_first_check(job.id)
                return warning

            warning = await settle_before_cancelling(save())

        _LOGGER.info(
            "Cron job created (job=%s %s%s schedule_type=%s status=%s actor=%s%s)",
            job.id,
            f"agent={job.agent_id}" if owner is None else f"extension={owner.extension}",
            f" project={job.project_id}" if job.project_id else "",
            job.schedule_type,
            job.status,
            actor,
            " restricted=true" if job.permission_ceiling is not None else "",
        )
        result = self._clone_job(job)
        if warning is not None:
            raise CronDurabilityError(job.id, result=result) from warning
        return result

    async def _prepare_new_job(
        self,
        job: CronJob,
        actor: str,
        allowed_ssh_directory: SshDirectory | Literal["operator"] | None,
    ) -> None:
        self._validate_job(job, validate_references=False)
        await _targets.check_ssh_target(self, job, allowed_ssh_directory)
        self._check_watch_available(job)
        if job.schedule_type == "webhook":
            self._webhooks.check_available()
        self._event_binding._check_event_binding(job)
        await _targets.validate_references_async(
            self,
            job,
            check_delivery=True,
            bind_delivery=True,
            check_email=True,
            snapshot_new=True,
            allowed_ssh_directory=allowed_ssh_directory,
        )
        self._reject_past_once_run(job)
        if job.owner is None:
            job.ssh_target = await _targets.configured_directory(self, job)
        if actor == "rpc" and job.owner is None:
            job.operator_approval = job.approval_scope()

    async def create_owned_job(
        self,
        owner: CronOwner,
        *,
        name: str,
        schedule: str,
        status: CronJobStatus = "active",
        remaining_runs: int | None = None,
    ) -> CronJob:
        """Create a job that belongs to an Extension: a trigger with a name and a schedule.

        ``schedule`` uses the schedule language of :meth:`parse_schedule`: a
        five-field cron expression, ``every <duration>``, ``in <duration>``, an
        ISO instant, or ``webhook``. Each fire calls the Extension's handler
        (:meth:`set_owner_handler`) with a :class:`CronFire`.
        """
        parsed = self.parse_owned_schedule(schedule)
        return await self.create_job(
            agent_id="",
            name=name,
            prompt="",
            status=status,
            remaining_runs=remaining_runs,
            owner=owner,
            owner_schedule=schedule.strip(),
            actor=f"extension:{owner.extension}",
            **parsed.as_job_fields(),  # type: ignore[arg-type]
        )

    async def update_owned_job(
        self,
        owner: str,
        job_id: str,
        *,
        name: str | None = None,
        schedule: str | None = None,
        status: CronJobStatus | None = None,
    ) -> CronJob:
        """Change an Extension's trigger: its name, schedule or status (active or paused)."""
        await self.load_projection()
        self._ensure_jobs_loaded()
        current = self._owned_job(job_id, owner)
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = name
        if schedule is not None and schedule.strip() != (
            current.owner_schedule or _schedule.format_schedule(current)
        ):
            parsed = self.parse_owned_schedule(schedule)
            fields["owner_schedule"] = schedule.strip()
            same_interval = (
                parsed.schedule_type == current.schedule_type == "interval"
                and parsed.interval_seconds == current.interval_seconds
            )
            if not same_interval:
                fields.update(parsed.as_job_fields())
                if parsed.schedule_type != current.schedule_type:
                    fields["remaining_runs"] = 1 if parsed.schedule_type == "once" else None
        if status is not None:
            if status not in {"active", "paused"}:
                raise CronJobValidationError("status must be active or paused")
            if status != current.status:
                if current.status in {"completed", "missed"}:
                    raise CronJobValidationError("A finished trigger cannot be enabled or paused")
                fields["status"] = status
        return await self.update_job(job_id, owner=owner, actor=f"extension:{owner}", **fields)

    def set_owner_handler(self, extension: str, handler: OwnerFireHandler | None) -> None:
        """Set or clear the handler an Extension's job fires call.

        While an Extension has no handler, its jobs' fires fail without counting
        toward the failure stop and webhook requests keep waiting; setting a
        handler starts the waiting requests at once.
        """
        if handler is None:
            self._owner_handlers.pop(extension, None)
            return
        self._owner_handlers[extension] = handler
        if not self._started:
            return
        for job in tuple(self._jobs.values()):
            if (
                _owner_name(job) == extension
                and job.status == "active"
                and job.schedule_type == "webhook"
            ):
                self._scheduler._restart_job_task(job)

    def _owner_handler(self, job: CronJob) -> OwnerFireHandler | None:
        return None if job.owner is None else self._owner_handlers.get(job.owner.extension)

    async def update_job(
        self,
        job_id: str,
        *,
        actor: str = _DEFAULT_ACTOR,
        owner: str | None = None,
        allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
        expected_before_conversion: CronJob | None = None,
        expected_triggers: Mapping[str, CronWatch | CronEmailTrigger | None] | None = None,
        **fields: Any,
    ) -> CronJob:
        """Update mutable cron job fields and persist changes.

        ``owner`` names the Extension whose job it is; None for the user's jobs.
        """
        await self.load_projection()
        self._ensure_jobs_loaded()
        if self._owned_job(job_id, owner).owner is not None and set(fields) - _OWNED_MUTABLE_FIELDS:
            joined = ", ".join(sorted(set(fields) - _OWNED_MUTABLE_FIELDS))
            raise CronJobValidationError(f"An Extension's trigger cannot change: {joined}")
        _job, updated, changed_fields, warning = await _changes.edit(
            self,
            job_id,
            fields,
            actor=actor,
            allowed_ssh_directory=allowed_ssh_directory,
            expected_before_conversion=expected_before_conversion,
            expected_triggers=expected_triggers,
        )
        if set(changed_fields) - {"operator_approval"} == {"status"} and updated.status in {
            "active",
            "paused",
        }:
            _LOGGER.info(
                "Cron job %s (job=%s actor=%s)",
                "enabled" if updated.status == "active" else "disabled",
                job_id,
                actor,
            )
        elif changed_fields:
            _LOGGER.info(
                "Cron job updated (job=%s fields=%s actor=%s)",
                job_id,
                ",".join(changed_fields),
                actor,
            )
        if warning is not None:
            raise CronDurabilityError(job_id, result=updated) from warning
        return updated

    async def rename_prompt_skill(
        self, job_id: str, agent_id: str, name: str, new_name: str
    ) -> None:
        """Follow a Skill merge on the job's existing Identity Agent."""
        from core.skills import rename_skill_triggers
        from core.skills.skill_validator import SKILL_NAME_TRIGGER_PATTERN

        if not SKILL_NAME_TRIGGER_PATTERN.fullmatch(new_name):
            raise CronJobValidationError("Invalid replacement Skill name.")
        async with self._edits:
            job = self.get_job(job_id)
            if job.agent_id != agent_id or job.project_id is not None:
                raise CronJobValidationError("The Cron job belongs to a different Agent.")
            prompt = rename_skill_triggers(job.prompt, name, new_name)
            fields = {"prompt": prompt}
            before, candidate, changed, restart = _changes.stage_update(
                self, job_id, fields, validate_references=False, actor="skill_merge"
            )
            if changed:
                *_, warning = await _changes.apply_edit(
                    self, job_id, before, candidate, fields, changed, restart, actor="skill_merge"
                )
                if warning is not None:
                    raise CronDurabilityError(job_id) from warning

    def retarget_agent(self, job_id: str, agent_id: str) -> CronJob:
        """Point a job at another Agent id as one step of an Identity Agent rename.

        For a service that is not started, such as during a rename that completes
        at startup: blocking. The jobs of a started service belong to the Event
        Loop, so :meth:`retarget_agent_async` changes them there. The same change
        as ``update_job(job_id, agent_id=...)``, except that the job's retained
        chat notifications of the earlier id follow it, as their Channel does;
        the rename logs one summary line, so this step logs at DEBUG only.
        """
        if self._scheduler._startup is not None:
            raise RuntimeError("Retarget the jobs of a started Cron service on its Event Loop")
        job, candidate, changed_fields, _restart = _changes.stage_update(
            self, job_id, {"agent_id": agent_id}, rename=True
        )
        if changed_fields:
            self._jobs[job_id] = candidate
            try:
                warning = self._save_jobs()
            except Exception:
                self._jobs[job_id] = job
                raise
            self._notify_changed()
            _log_retarget(job_id, job.agent_id, agent_id)
            if warning is not None:
                raise CronDurabilityError(job_id, result=self._clone_job(candidate)) from warning
        return self._clone_job(candidate)

    async def retarget_agent_async(self, job_id: str, agent_id: str) -> CronJob:
        """:meth:`retarget_agent` for a started service, on the Event Loop that owns its jobs.

        An edit like :meth:`update_job`: it applies at once and awaits its save off
        the loop.
        """
        job, updated, changed_fields, warning = await _changes.edit(
            self, job_id, {"agent_id": agent_id}, rename=True
        )
        if changed_fields:
            _log_retarget(job_id, job.agent_id, agent_id)
        if warning is not None:
            raise CronDurabilityError(job_id, result=updated) from warning
        return updated

    async def delete_job(
        self, job_id: str, *, actor: str = _DEFAULT_ACTOR, owner: str | None = None
    ) -> None:
        """Delete one cron job and cancel any active task.

        ``owner`` names the Extension whose job it is; None for the user's jobs.
        """
        async with self._edits:
            self._ensure_jobs_loaded()
            job = self._owned_job(job_id, owner)
            require_editable_trigger(job.schedule_type, actor)
            await self._event_binding.check_binding_removal(job)
            self._check_deletion_id(job_id)
            self.startup.require_idle(job_id)

            removed = self._jobs.pop(job_id)
            # A fire in flight withdraws at once; the claim removal follows the save.
            self._scheduler._cancel_job_task(job_id)

            def undo() -> None:
                self._jobs[job_id] = removed
                if self._started and removed.status == "active":
                    self._scheduler._restart_job_task(removed)

            async def save() -> CronDurabilityError | None:
                warning = await self._save_edit(undo)
                if warning is None:
                    # A crash could still restore the old job. Keep its replay guard.
                    await self._writer.call_async(
                        partial(_claims.remove, self._once_fire_claims_dir, job_id)
                    )
                if removed.watch is not None:
                    await self._watcher.remove_baseline(job_id)
                self._watcher.forget(job_id)
                if removed.schedule_type == "webhook":
                    await self._webhooks.discard(
                        job_id, task_credential=removed.credential_owner == "task"
                    )
                if removed.schedule_type == "task":
                    await self.tasks.discard(removed)
                if removed.schedule_type == "email":
                    await self._emails.discard(job_id)
                return warning

            warning = await settle_before_cancelling(save())
        _LOGGER.info("Cron job deleted (job=%s actor=%s)", job_id, actor)
        if warning is not None:
            raise CronDurabilityError(job_id) from warning

    async def enable_job(
        self,
        job_id: str,
        *,
        actor: str = _DEFAULT_ACTOR,
        allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
    ) -> CronJob:
        """Set one of the user's cron jobs active."""
        await self.load_projection()
        self._ensure_jobs_loaded()
        existing = self._owned_job(job_id, None)
        if existing.status in {"completed", "missed"}:
            raise CronJobValidationError("Completed or missed jobs cannot be re-enabled")
        return await self.update_job(
            job_id, status="active", actor=actor, allowed_ssh_directory=allowed_ssh_directory
        )

    async def disable_job(self, job_id: str, *, actor: str = _DEFAULT_ACTOR) -> CronJob:
        """Pause one of the user's cron jobs."""
        await self.load_projection()
        self._ensure_jobs_loaded()
        existing = self._owned_job(job_id, None)
        if existing.status in {"completed", "missed"}:
            raise CronJobValidationError("Completed or missed jobs cannot be paused")
        # Stopping an existing job does not start work at its SSH target.
        return await self.update_job(
            job_id, status="paused", actor=actor, allowed_ssh_directory="operator"
        )

    def start(self) -> asyncio.Future[None]:
        """Start scheduling. The returned Future waits for the initial reconciliation attempt."""
        return asyncio.shield(self._scheduler.start())

    def stop(self) -> None:
        """Cancel all running cron tasks. Idempotent."""
        self.startup.stop()
        self._scheduler.stop()

    async def aclose(self) -> None:
        """Stop cron scheduling and await canceled job tasks and pending saves."""
        await self.startup.aclose()
        await self.tasks.aclose()
        await self._scheduler.aclose()

    @override
    def _load_jobs(self, *, initialize: bool = True) -> tuple[dict[str, CronJob], list[Any]]:
        """Load valid jobs while preserving invalid sibling entries verbatim."""
        self._prepare_storage(initialize=initialize)
        raw_payload = _load_cron_jobs_payload(self._jobs_path)
        invalid: list[Any] = []
        jobs: dict[str, CronJob] = {}
        for index, item in enumerate(raw_payload):
            diagnostics: list[JsonDiagnostic] = []
            _validate_cron_job_data(diagnostics, f"$.jobs[{index}]", item)
            errors = [diagnostic for diagnostic in diagnostics if diagnostic.severity == "error"]
            if errors:
                details = "; ".join(
                    f"{diagnostic.path}: {diagnostic.message}" for diagnostic in errors
                )
                _LOGGER.warning("Skipping invalid Cron job: %s", details)
                invalid.append(item)
                continue
            try:
                job = CronJob.from_dict(cast("dict[str, Any]", item))
                self._validate_job(job, validate_references=False)
            except (CronJobValidationError, TypeError, ValueError) as error:
                _LOGGER.warning("Skipping invalid Cron job at $.jobs[%d]: %s", index, error)
                invalid.append(item)
                continue
            if job.id in jobs:
                _LOGGER.warning("Skipping duplicate Cron job id at $.jobs[%d]: %s", index, job.id)
                invalid.append(item)
                continue
            jobs[job.id] = job
        return jobs, invalid

    @override
    def _write_jobs(self, jobs: list[Any]) -> None:
        """Write one snapshot to <data_root>/cron/jobs.json using atomic replace.

        Invalid entries are written back verbatim and unknown fields of the file
        on disk are kept; a file that no longer loads is never overwritten.
        """
        try:
            self._publish_snapshot(
                jobs, replace_existing=exists_strict(self._jobs_path, follow_symlinks=False)
            )
        except JsonDocumentWriteError as error:
            raise CronStorageError.from_catalog_error(error) from error
        except OSError as error:
            raise CronStorageError(f"Cannot write {self._jobs_path}: {error}") from error

    def _publish_snapshot(self, jobs: list[Any], *, replace_existing: bool) -> None:
        try:
            write_json_document(
                self._jobs_path, {"jobs": jobs}, CRON_JOBS_FORMAT, replace_existing=replace_existing
            )
        except AtomicWriteSyncError:
            # The snapshot is visible. Retry only the missing directory flush.
            try:
                sync_directory(self._cron_dir)
            except OSError as error:
                if self._storage_conditions.started("directory_sync"):
                    _LOGGER.warning(
                        "Cron catalog published with unconfirmed durability (cause=%s)",
                        type(error).__name__,
                    )
                raise CronDurabilityError() from error
        if self._storage_conditions.ended("directory_sync"):
            _LOGGER.info("Cron catalog durability confirmed again")

    def _prepare_storage(self, *, initialize: bool) -> None:
        from core.automation.conversion import CONVERSION_HINT, has_legacy_sources

        try:
            if has_legacy_sources(self._data_root):
                raise CronConversionRequiredError(CONVERSION_HINT)
            if not initialize:
                return
            self._cron_dir.mkdir(parents=True, exist_ok=True)
            if not exists_strict(self._jobs_path, follow_symlinks=False):
                # A new empty catalog would falsely prove a pending removal
                # succeeded or a pending addition failed.
                if self._calendar is not None and self._calendar.has_pending_binding():
                    raise CronStorageError(
                        "A pending Calendar change needs the missing Automation catalog."
                    )
                # Read whichever catalog landed. An empty seed is not the
                # caller's mutation. Its own write will confirm durability.
                with suppress(FileExistsError, CronDurabilityError):
                    self._publish_snapshot([], replace_existing=False)
        except (CalendarStorageError, ValueError, OSError) as error:
            raise CronStorageError(
                f"Cannot initialize cron storage at {self._cron_dir}: {error}"
            ) from error

    def _missing_targets(self, jobs: list[CronJob]) -> list[tuple[str, str]]:
        """Pair each job whose target is partly gone with what is missing; blocking."""
        return [
            (job.id, problem) for job in jobs if (problem := _targets.missing_target(self, job))
        ]

    def _validate_job(self, job: CronJob, *, validate_references: bool = True) -> None:
        normalize_job_fields(job)
        if validate_references:
            _targets.validate_references(self, job)
        _schedule.normalize_job_schedule(self._timezone, _timing._utc_now(), job)

    async def verify_run_directory(self, job: CronJob, session_id: str | None) -> None:
        """Verify the saved location, including when an SSH Project has moved to the server."""
        if self._ssh_target is None or job.owner is not None:
            return
        target = job if session_id == job.session_id else replace(job, session_id=session_id)
        if await _targets.configured_directory(self, target) != job.ssh_target:
            raise CronJobValidationError(
                "The working directory changed. Update or enable the automation."
            )

    def _check_watch_available(self, job: CronJob) -> None:
        if job.watch is not None and self._watch_checks is None:
            raise CronJobValidationError(
                "watch is unavailable: this vBot process runs no watch checks"
            )

    def _validate_capacity(self, candidate: CronJob, *, replacing_id: str | None = None) -> None:
        previous = self._jobs.get(replacing_id) if replacing_id is not None else None
        if candidate.status != "active":
            return
        if (
            previous is not None
            and previous.status == "active"
            and (
                previous.schedule_type != "event"
                or all(
                    getattr(previous, field) == getattr(candidate, field)
                    for field in _SCHEDULE_FIELDS
                )
                or self.can_fire(previous)
            )
        ):
            return  # This edit consumes no additional slot.
        if candidate.schedule_type == "event" and not self.can_fire(candidate):
            return
        self._check_active_capacity(1, system_owned=candidate.system_owned)

    def _check_active_capacity(
        self, additional: int, *, system_owned: bool, event: CalendarEvent | None = None
    ) -> None:
        active = [
            job
            for job in self._jobs.values()
            if job.status == "active" and job.system_owned == system_owned
        ]
        if len(active) + additional <= MAX_ACTIVE_CRON_JOBS:
            return
        now = _timing._utc_now()
        occupied = sum(
            self._event_binding._event_job_can_fire(job, event, now)
            if event is not None and job.event_id == event.id
            else self.can_fire(job, now=now)
            for job in active
        )
        if occupied + additional > MAX_ACTIVE_CRON_JOBS:
            raise CronJobValidationError(
                f"At most {MAX_ACTIVE_CRON_JOBS} cron jobs may be active at once"
            )

    def _reject_past_once_run(self, job: CronJob) -> None:
        if job.schedule_type != "once":
            return
        now = _timing._utc_now()
        run_at = _schedule._parse_run_at_utc(self._timezone, job)
        if run_at >= now:
            return

        def local(value: datetime) -> str:
            return value.astimezone(self._timezone).isoformat(timespec="seconds")

        raise CronJobInPastError(
            f"The one-time schedule {local(run_at)} is in the past: it is now {local(now)} "
            f"in the configured timezone {self._timezone}. Choose a future time"
        )


def _log_retarget(job_id: str, agent_id: str, new_agent_id: str) -> None:
    # One step of an Agent rename, which logs its own summary line.
    _LOGGER.debug(
        "Cron job retargeted (job=%s agent=%s new_agent=%s)", job_id, agent_id, new_agent_id
    )


#: What an Extension's trigger can change after it was created.
_OWNED_MUTABLE_FIELDS = frozenset(
    (
        "owner_schedule",
        "name",
        "status",
        "remaining_runs",
        "schedule_type",
        "cron_expression",
        "interval_seconds",
        "interval_anchor_at",
        "run_at",
        "event_id",
        "event_edge",
        "event_offset_minutes",
    )
)
