"""Calendar-event binding changes and Cron target revalidation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from core.automation import _cron_events as _events
from core.automation import _cron_timing as _timing
from core.automation._cron_jobs import (
    MAX_STORED_CRON_JOBS,
    TERMINAL_CRON_JOB_STATUSES,
    CronConversionRequiredError,
    CronDelivery,
    CronJob,
    CronJobValidationError,
    CronStorageError,
)
from core.automation.reminders import REMINDER_PROMPT
from core.calendar import (
    BoundJob,
    CalendarEventNotFoundError,
    CalendarPendingRecoveryError,
    CalendarStorageError,
    CalendarValidationError,
    EventJobTargetMissingError,
)
from core.json_documents import has_retained_id
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.calendar import CalendarEvent
    from core.computers.ssh import SshDirectory


class CronEventBinding:
    def __init__(self, owner: CronService) -> None:
        self._owner = owner

    def has_persisted_event_binding(self, event_id: str, job_id: str | None = None) -> bool:
        """Recover a pending Calendar record using committed jobs, never an in-flight edit."""
        try:
            jobs, invalid = self._owner._load_jobs(initialize=False)
        except CronConversionRequiredError as exc:
            raise CalendarPendingRecoveryError(
                f"Cannot confirm whether calendar entry {event_id} and its jobs were saved. "
                f"{exc.recovery} Check that entry after conversion before retrying."
            ) from exc
        except (OSError, CronStorageError) as exc:
            raise CalendarStorageError(
                f"Cannot recover pending Calendar event {event_id}: {exc}"
            ) from exc
        if any(
            not isinstance(row, dict)
            or row.get("event_id") == event_id
            or (job_id is not None and row.get("id") == job_id)
            for row in invalid
        ):
            raise CalendarStorageError(
                f"Repair the Automation catalog before recovering pending Calendar event {event_id}"
            )
        if job_id is not None:
            job = jobs.get(job_id)
            return job is not None and job.event_id == event_id
        return any(
            job.event_id == event_id and job.schedule_type == "event" for job in jobs.values()
        )

    async def check_binding_removal(self, job: CronJob) -> None:
        calendar = self._owner._calendar
        if calendar is not None and job.event_id is not None:
            try:
                await calendar.check_binding_removal(job.event_id)
            except CalendarStorageError as error:
                raise CronStorageError(str(error)) from error

    async def set_reminders(
        self,
        event: CalendarEvent,
        minutes: tuple[int, ...],
        actor: str,
        prepare: Callable[[str, bool], Awaitable[None]] | None,
        *,
        agent_id: str,
        project_id: str | None = None,
        delivery: CronDelivery | None = None,
        permission_ceiling: dict[str, Any] | None = None,
        allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
    ) -> None:
        """Apply a complete set under the Cron edit lock and in a single durable write."""
        cron = self._owner
        async with cron._edits:
            cron._ensure_jobs_loaded()
            wanted = set(minutes)
            missing = dict.fromkeys(minutes)
            removed: dict[str, CronJob] = {}
            for job in cron._jobs.values():
                if job.event_id != event.id or not job.is_calendar_reminder:
                    continue
                offset = -(job.event_offset_minutes or 0)
                if offset in wanted:
                    missing.pop(offset, None)
                else:
                    cron._check_deletion_id(job.id)
                    removed[job.id] = job
            previous = None
            if prepare is not None:
                assert cron._calendar is not None
                previous = cron._calendar.get_event(event.id)
                if event.kind == "reminder" and any(
                    job.event_id == event.id
                    and job.schedule_type == "event"
                    and (job.event_offset_minutes or 0) == 0
                    for job in cron._jobs.values()
                ):
                    # A point's start and end coincide. Its on-time job can be a converted,
                    # manually edited or legacy binding; leave that delivery alone.
                    missing.pop(0, None)
                if previous != event:
                    await self.check_event_change(previous, event, excluding=removed)
            if not missing and not removed and previous == event:
                return
            if (
                sum(not job.system_owned for job in cron._jobs.values())
                + len(missing)
                - len(removed)
                > MAX_STORED_CRON_JOBS
            ):
                raise CronJobValidationError(
                    f"Cron stores at most {MAX_STORED_CRON_JOBS} jobs; delete history first"
                )
            added: dict[str, CronJob] = {}
            template = None
            now = _timing._utc_now()
            for offset in missing:
                key = new_id(
                    "cron",
                    claim=lambda key: (
                        key not in cron._jobs
                        and key not in added
                        and not has_retained_id(cron._invalid_job_entries, key)
                    ),
                )
                if template is None:
                    job = CronJob(
                        id=key,
                        agent_id=agent_id,
                        name=event.title[:80],
                        prompt=REMINDER_PROMPT,
                        schedule_type="event",
                        event_id=event.id,
                        event_edge="start",
                        event_offset_minutes=-offset,
                        created_at=now.isoformat(),
                        status="active",
                        run_at=None,
                        cron_expression=None,
                        session_id=None,
                        last_fired_at=None,
                        project_id=project_id,
                        delivery=delivery,
                        permission_ceiling=permission_ceiling,
                    )
                    await cron._prepare_new_job(job, actor, allowed_ssh_directory)
                    template = job
                else:
                    job = replace(template, id=key, event_offset_minutes=-offset)
                    cron._validate_job(job, validate_references=False)
                    if actor == "rpc":
                        job.operator_approval = job.approval_scope()
                # Only this edit validates the draft. The scheduler and readers
                # must still agree on the committed event until publication.
                assert cron._calendar is not None
                if _events.next_due(cron._calendar, event, job, now) is None:
                    raise CronJobValidationError(
                        "The requested reminder time has passed. Choose a future time."
                    )
                job.calendar_reminder = job.calendar_reminder_scope()
                added[key] = job
            # The staged event already accounts for revivals in can_fire().
            cron._check_active_capacity(
                len(added)
                - sum(
                    job.status == "active" and cron.can_fire(job, now=now)
                    for job in removed.values()
                ),
                system_owned=False,
            )
            if not added and not removed:
                return
            witness_id = next(iter(added or removed))
            if prepare is not None:
                # Every job change lands in the same replace. One id proves which side won.
                await prepare(witness_id, bool(added))
            for key in removed:
                cron._scheduler._cancel_job_task(key)
                del cron._jobs[key]
            cron._jobs.update(added)
            try:
                await cron._save_jobs_async()
            except CronStorageError as error:
                # A directory sync can fail after the atomic replace. Reconcile memory with
                # the same durable evidence Calendar will use, before admitting another edit.
                try:
                    persisted = await cron._writer.call_async(
                        lambda: self.has_persisted_event_binding(event.id, witness_id)
                    )
                except CalendarStorageError:
                    cron._degrade_invalid_storage(error)
                    raise error from None
                if persisted != bool(added):
                    for key in added:
                        cron._jobs.pop(key, None)
                    cron._jobs.update(removed)
                    for job in removed.values():
                        if cron._started and job.status == "active":
                            cron._scheduler._restart_job_task(job)
                    raise
            cron._notify_changed()
            if cron._started and previous == event:
                for job in added.values():
                    cron._scheduler._start_job_task(job)
            _LOGGER.info(
                "Calendar notification jobs changed (event=%s added=%s removed=%s actor=%s)",
                event.id,
                ",".join(added),
                ",".join(removed),
                actor,
            )

    async def check_event_change(
        self,
        before: CalendarEvent,
        after: CalendarEvent,
        *,
        excluding: dict[str, CronJob] | None = None,
    ) -> None:
        """Refuse an event change that would revive jobs into a target that is gone.

        A job that can no longer fire is history, so removing its Agent,
        Project or selected Session did not check it. When the change (for
        example, moving a past one-time event later) lets such a job fire
        again, its target is checked like a new job's; a target that exists but
        cannot run now is allowed, because it can recover. The Agent and
        Session reads run on the Session pool, and only for revived jobs.

        Raises:
            CronStorageError: the catalog needed to validate the change is unavailable.
            EventJobTargetMissingError: naming each revived job and what it misses.
        """
        if before.same_schedule(after):
            return
        if excluding is None:
            # A temporarily unavailable catalog can still contain jobs that would
            # run after recovery. A joint reminder edit already holds a loaded catalog.
            await self._owner.load_projection(allow_degraded=False)
        now = _timing._utc_now()
        revived = [
            self._owner._clone_job(job)
            for job in self._owner._jobs.values()
            if (excluding is None or job.id not in excluding)
            and job.schedule_type == "event"
            and job.event_id == after.id
            and job.status not in TERMINAL_CRON_JOB_STATUSES
            and not self._event_job_can_fire(job, before, now)
            and self._event_job_can_fire(job, after, now)
        ]
        if not revived:
            return
        try:
            if excluding is None and any(job.status == "active" for job in revived):
                # A change can retire some bindings while reviving others.
                self._owner._check_active_capacity(0, system_owned=False, event=after)
        except CronJobValidationError as exc:
            raise CalendarValidationError(str(exc)) from exc
        problems = (
            self._owner._missing_targets(revived)
            if self._owner._sessions is None
            else await self._owner._sessions.run_async(self._owner._missing_targets, revived)
        )
        if problems:
            raise EventJobTargetMissingError(problems)

    async def event_deleted(self, event_id: str, *, actor: str) -> tuple[BoundJob, ...]:
        """Delete the jobs bound to a deleted calendar event; return what was deleted."""
        async with self._owner._edits:
            try:
                self._owner._ensure_jobs_loaded()
            except CronStorageError:
                _LOGGER.error("Cron jobs of deleted calendar event %s cannot be read", event_id)
                raise
            removed = {
                job_id: job
                for job_id, job in self._owner._jobs.items()
                if job.schedule_type == "event" and job.event_id == event_id
            }
            if not removed:
                return ()
            for job_id in removed:
                self._owner._check_deletion_id(job_id)
            for job_id in removed:
                del self._owner._jobs[job_id]
                self._owner._scheduler._cancel_job_task(job_id)

            def undo() -> None:
                self._owner._jobs.update(removed)
                for job in removed.values():
                    if self._owner._started and job.status == "active":
                        self._owner._scheduler._restart_job_task(job)

            await settle_before_cancelling(self._owner._save_edit(undo))
        ordered = sorted(removed.values(), key=lambda item: (item.created_at, item.id))
        for job in ordered:
            _LOGGER.info(
                "Cron job deleted with its calendar event (job=%s event=%s actor=%s)",
                job.id,
                event_id,
                actor,
            )
        return tuple(BoundJob(id=job.id, name=job.name) for job in ordered)

    def _on_calendar_changed(self) -> None:
        """Wake the event jobs, and tell listeners their next fires may have moved."""
        previous = self._owner._calendar_changed
        self._owner._calendar_changed = asyncio.Event()
        previous.set()
        bound = [job for job in self._owner._jobs.values() if job.schedule_type == "event"]
        if bound:
            if self._owner._started:
                for job in bound:
                    task = self._owner._job_tasks.get(job.id)
                    if (
                        job.status == "active"
                        and (task is None or task.done())
                        and self._owner.can_fire(job)
                    ):
                        self._owner._scheduler._start_job_task(job)
            self._owner._notify_changed()

    def _event_of(self, job: CronJob, *, include_pending: bool = False) -> CalendarEvent | None:
        """The event of an event job; None when it is gone. Raises CalendarStorageError."""
        if self._owner._calendar is None or job.schedule_type != "event" or job.event_id is None:
            return None
        try:
            if include_pending:
                return self._owner._calendar.get_binding_event(job.event_id)
            return self._owner._calendar.get_event(job.event_id)
        except CalendarEventNotFoundError:
            return None

    def _bound_event(self, job: CronJob) -> CalendarEvent | None:
        """The committed event, with an unreadable calendar treated as no event."""
        try:
            return self._event_of(job)
        except CalendarStorageError:
            return None

    def _event_job_can_fire(self, job: CronJob, event: CalendarEvent, now: datetime) -> bool:
        if self._owner._calendar is None:
            return False
        if job.id in self._owner._executing_jobs:
            return True
        return _events.can_fire(self._owner._calendar, event, job, now)

    def _check_event_binding(self, job: CronJob) -> None:
        """Refuse an event job whose calendar event does not exist."""
        if job.schedule_type != "event":
            return
        assert job.event_id is not None
        self._require_event(job.event_id)

    def _require_event(self, event_id: str) -> None:
        """Validate an explicit event target without treating unavailable storage as absence."""
        if self._owner._calendar is None:
            raise CronJobValidationError("Calendar events are not available for cron jobs")
        try:
            self._owner._calendar.get_binding_event(event_id)
        except CalendarEventNotFoundError as error:
            raise CronJobValidationError(f"Calendar event not found: {event_id}") from error
        except CalendarStorageError as error:
            raise CronStorageError(f"The calendar cannot be read: {error}") from error


_LOGGER = get_logger("automation.cron")
