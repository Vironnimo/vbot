"""Post-ready startup Automations and once-only admission receipt recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from core.automation import _cron_delivery as delivery
from core.automation._cron_execution import _ceiling_kwargs, _execution_kwargs
from core.automation._cron_jobs import CronJob, CronJobValidationError, CronStorageError
from core.automation._cron_timing import _utc_now_iso
from core.database import DatabaseError
from core.runs import RunKind
from core.sessions import (
    BOOTSTRAP_WORK_ID_PREFIX,
    BootstrapRunReceipt,
    SessionAddress,
    SessionNotFoundError,
)
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.sessions import ChatSessionManager

_LOGGER = get_logger("automation.startup")


class StartupTriggers:
    def __init__(self, owner: CronService, startup_id: str | None) -> None:
        self._owner = owner
        self.startup_id = startup_id or str(uuid4())
        self._activation_task: asyncio.Task[None] | None = None
        self._running_job_ids: set[str] = set()
        self._active_runs: dict[str, Any] = {}
        self._system_continuation: Callable[[CronJob], Awaitable[str]] | None = None
        self._armed_tasks: dict[str, asyncio.Task[None]] = {}

    def bind_system_continuation(self, resolve: Callable[[CronJob], Awaitable[str]]) -> None:
        """Resolve application work before claiming its once Run, across server restarts."""
        self._system_continuation = resolve

    def follow_system_job(self, job_id: str) -> None:
        """A newly armed operation can finish without ever restarting this server."""
        job = self._owner._jobs.get(job_id)
        if (
            self._system_continuation is None
            or job is None
            or not job.system_owned
            or job.startup_mode != "once"
            or job.armed_after_startup_id != self.startup_id
            or job_id in self._armed_tasks
        ):
            return
        task = asyncio.create_task(self._run_job(job_id, newly_armed=True))
        self._armed_tasks[job_id] = task
        task.add_done_callback(lambda done: self._armed_tasks.pop(job_id, None))
        task.add_done_callback(self._log_activation_failure)

    def require_idle(self, job_id: str) -> None:
        if job_id in self._running_job_ids:
            raise CronJobValidationError("A running startup automation cannot be changed")

    def activate(self) -> None:
        """Called only after application-ready; a repeated call can retry an unavailable receipt."""
        if self._activation_task is None or self._activation_task.done():
            self._activation_task = asyncio.create_task(
                self._activate_jobs(), name=f"startup-automations:{self.startup_id}"
            )
            self._activation_task.add_done_callback(self._log_activation_failure)

    def stop(self) -> None:
        for task in self._armed_tasks.values():
            task.cancel()
        for run in tuple(self._active_runs.values()):
            request_cancel = getattr(run, "request_cancel", None)
            if callable(request_cancel):
                request_cancel(reason="shutdown", initiator="shutdown")
        if self._activation_task is not None and not self._activation_task.done():
            self._activation_task.cancel()

    async def aclose(self) -> None:
        task = self._activation_task
        armed = list(self._armed_tasks.values())
        self.stop()
        if armed:
            await asyncio.gather(*armed, return_exceptions=True)
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
        self._activation_task = None

    async def wait_until_idle(self) -> None:
        task = self._activation_task
        if task is not None:
            await asyncio.shield(task)
        if self._armed_tasks:
            await asyncio.shield(asyncio.gather(*self._armed_tasks.values()))

    async def _activate_jobs(self) -> None:
        await self._owner.wait_for_startup_catalog()
        jobs = [
            job
            for job in self._owner._jobs.values()
            if job.schedule_type == "startup" and job.status == "active"
        ]
        groups: dict[tuple[str, ...], list[str]] = {}
        for job in sorted(jobs, key=lambda item: item.created_at):
            session = job.session_id or job.same_session_id
            key = (job.project_id or "", job.agent_id, session) if session else (job.id,)
            groups.setdefault(key, []).append(job.id)

        async def run_group(job_ids: list[str]) -> None:
            # A different job in this group can claim the same fixed Session.
            for job_id in job_ids:
                await self._owner._scheduler.wait_for_resumes(job_id)
            for job_id in job_ids:
                try:
                    job = self._owner._jobs.get(job_id)
                    if (
                        job is None
                        or not await self._reconcile_once_job(job)
                        or not self._eligible(job)
                    ):
                        continue
                    await self._run_job(job_id)
                except Exception:
                    _LOGGER.exception("Bootstrap execution failed unexpectedly (job=%s)", job_id)

        await asyncio.gather(
            *(
                asyncio.create_task(run_group(ids), name=f"bootstrap-group:{ids[0]}")
                for ids in groups.values()
            )
        )

    def _eligible(self, job: CronJob, *, newly_armed: bool = False) -> bool:
        armed_here = job.armed_after_startup_id == self.startup_id
        return (
            job.schedule_type == "startup"
            and job.status == "active"
            and job.remaining_runs != 0
            and armed_here == newly_armed
            and job.last_started_startup_id != self.startup_id
        )

    def system_continuation_addresses(self) -> frozenset[SessionAddress]:
        """Sessions owned by an eligible system startup continuation (e.g. ``vbot update``)."""
        addresses: set[SessionAddress] = set()
        for job in self._owner._jobs.values():
            if not (
                job.system_owned
                and job.schedule_type == "startup"
                and (self._eligible(job) or job.last_started_startup_id == self.startup_id)
            ):
                continue
            session_id = job.session_id or job.same_session_id
            if session_id:
                addresses.add(SessionAddress(job.project_id, job.agent_id, session_id))
        return frozenset(addresses)

    async def _save(self) -> None:
        await self._owner._save_jobs_async()
        self._owner._notify_changed()

    async def _prompt(self, job: CronJob) -> str:
        if job.system_owned and self._system_continuation is not None:
            return await self._system_continuation(job)
        return job.prompt

    async def _run_job(self, job_id: str, *, newly_armed: bool = False) -> None:
        while (job := self._owner._jobs.get(job_id)) is not None:
            if not self._eligible(job, newly_armed=newly_armed):
                return
            # A shutdown during preparation leaves the durable job unclaimed for
            # the next startup. Neither the edit lock nor a Run slot is held here.
            prompt = await self._prompt(job)
            async with self._owner._run_slots:
                async with self._owner._edits:
                    if self._owner._jobs.get(job_id) is not job:
                        # An Agent rename preserves arming. Prepare the current
                        # job again outside both guards if it is still eligible.
                        continue
                    if not self._eligible(job, newly_armed=newly_armed):
                        return
                    self._running_job_ids.add(job_id)
                try:
                    # A manual retry may have started while this group waited for a slot.
                    await self._owner._scheduler.wait_for_resumes(job_id)
                    if self._owner._jobs.get(job_id) is not job:
                        continue
                    await self._fire(job, prompt)
                    return
                finally:
                    self._active_runs.pop(job_id, None)
                    self._running_job_ids.discard(job_id)

    async def _fire(self, job: CronJob, prompt: str) -> None:
        job.last_started_startup_id = self.startup_id
        job.last_started_at = job.last_attempt_at = _utc_now_iso()
        job.last_error = None
        if job.startup_mode == "once":
            job.last_work_id = new_id(BOOTSTRAP_WORK_ID_PREFIX)
            job.last_session_id = job.last_run_id = None
        execution = self._owner._execution
        destination = delivery.DeliveryTarget.capture(job)
        try:
            await self._save()
            # A rename can also finish while the claim saves or the directory is
            # verified. It carries the existing claim, so never issue a second one.
            while True:
                current = self._owner._jobs[job.id]
                if current is not job:
                    job = current
                    prompt = await self._prompt(job)
                with ssh_work_scope(job.ssh_target or False):
                    target = await self._owner.session_for_run(job)
                    await self._owner.verify_run_directory(job, target)
                if self._owner._jobs[job.id] is job:
                    break
            with ssh_work_scope(job.ssh_target or False):
                run = await self._owner._trigger_service.trigger_run(
                    job.agent_id,
                    prompt,
                    session_id=target,
                    expected_session_generation_id=(
                        job.same_session_generation
                        if target and job.session_rule == "same"
                        else None
                    ),
                    internal=job.system_owned,
                    project_id=job.project_id,
                    run_kind=RunKind.SYSTEM if job.system_owned else RunKind.CRON,
                    work_id=job.last_work_id,
                    contributes_to_agent_activity=False,
                    schedule_id=None if job.system_owned else job.id,
                    schedule_scope=None if job.system_owned else job.approval_scope(),
                    completion_activity=delivery.completion_activity(
                        lambda: self._owner._jobs.get(job.id)
                    ),
                    notification_policy=lambda: self._owner._jobs[job.id].notification_policy,
                    context_note=None if job.system_owned else delivery.delivery_note(job.delivery),
                    cron_approval_scope=job.operator_approval if job.operator_approved else None,
                    **_ceiling_kwargs(job),
                    **_execution_kwargs(job),
                )
        except Exception as error:
            job = self._owner._jobs[job.id]
            await execution.record_failure(job, None, error, destination)
            return
        self._active_runs[job.id] = run
        job = self._owner._jobs[job.id]
        job.last_session_id, job.last_run_id = run.session_id, run.id
        job.last_fired_at = _utc_now_iso()
        try:
            await self._owner.remember_run_session(
                job, run.session_id, getattr(run, "expected_session_generation_id", None)
            )
        except CronStorageError:
            _LOGGER.warning("Startup Session binding awaits the Run checkpoint (job=%s)", job.id)
        if job.remaining_runs is not None:
            job.remaining_runs = max(job.remaining_runs - 1, 0)
        # An admitted Run stays owned even when its references could not be saved.
        await execution._save_jobs_after_fire(job.id)
        try:
            result = await run.wait()
        except Exception as error:
            job = self._owner._jobs[job.id]
            await execution.record_failure(job, run.status, error, destination)
        else:
            job = self._owner._jobs[job.id]
            await execution.record_success(job, result, run.id, run.session_id, destination)
        _LOGGER.info("Startup automation finished (job=%s outcome=%s)", job.id, job.last_outcome)

    @staticmethod
    def _log_activation_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.error(
                "Bootstrap activation failed: %s",
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _reconcile_once_job(self, job: CronJob) -> bool:
        """Return whether admission may proceed after checking the previous claim."""
        sessions = self._owner._sessions
        if sessions is None:
            return True
        if (
            job.schedule_type != "startup"
            or job.startup_mode != "once"
            or job.status != "active"
            or not (job.last_started_startup_id or job.last_work_id or job.last_run_id)
        ):
            return True
        try:
            receipt = await sessions.run_async(self._previous_once_run, sessions, job)
        except DatabaseError as error:
            # A failed read cannot tell us whether the earlier Run already
            # finished. Leave the job armed for a readable reconciliation.
            _LOGGER.warning(
                "Deferred Bootstrap job with unavailable Run history (job=%s error=%s)",
                job.id,
                type(error).__name__,
            )
            return False
        if self._owner._jobs.get(job.id) is not job:
            # A user edit during the lookup has replaced the claim.
            return False
        if receipt is None and job.last_work_id is not None and job.remaining_runs != 0:
            # Admission and its receipt commit together. An absent receipt
            # proves that the claim never reached Run admission.
            return True
        baseline = self._owner._execution._failure_baseline(job.id)
        if receipt is None or receipt.status == "running":
            job.status = "failed"
            job.last_outcome = None
            job.last_error = (
                "Previous Bootstrap attempt has no verified outcome. "
                "Enable the job to run it again."
            )
            await self._owner._execution._alert_failure(job.id, baseline)
            await self._save()
            return False
        job.last_run_id = receipt.run_id
        job.last_session_id = receipt.session_id
        job.status = "completed" if receipt.status == "completed" else "failed"
        job.last_outcome = (
            "success"
            if receipt.status == "completed"
            else ("cancelled" if receipt.status == "cancelled" else "failed")
        )
        job.last_completed_at = receipt.completed_at
        if receipt.status != "completed":
            job.last_error = f"Previous Bootstrap Run ended with status {receipt.status}"
            await self._owner._execution._alert_failure(job.id, baseline, run_reports=True)
        await self._save()
        return False

    @staticmethod
    def _previous_once_run(
        sessions: ChatSessionManager, job: CronJob
    ) -> BootstrapRunReceipt | None:
        if job.last_work_id is not None:
            return sessions.bootstrap_run_receipt(job.last_work_id)
        session_id = job.last_session_id or job.session_id
        if job.last_run_id is None or session_id is None:
            return None
        try:
            summary = sessions.get(
                SessionAddress(job.project_id, job.agent_id, session_id)
            ).find_run_summary(run_id=job.last_run_id)
        except SessionNotFoundError:
            return None
        if summary is None or summary.status not in {
            "completed",
            "failed",
            "cancelled",
            "interrupted",
        }:
            return None
        return BootstrapRunReceipt(job.last_run_id, session_id, summary.status, summary.timestamp)
