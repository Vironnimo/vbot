"""Cron Run admission, terminal outcomes and post-fire persistence."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from core.automation import _cron_context as _context
from core.automation import _cron_delivery as _delivery
from core.automation import _cron_events as _events
from core.automation import _cron_schedule as _schedule
from core.automation import _cron_timing as _timing
from core.automation._cron_jobs import (
    MAX_CONSECUTIVE_CRON_FAILURES,
    CronJob,
    CronResult,
    CronStorageError,
    _target_validation_error,
    _truncate_error,
)
from core.projects import (
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    format_agent_address,
)
from core.runs import (
    RunAdmissionBlockedError,
    RunCancelledError,
    RunKind,
    RunStatus,
    WaitingWorkLimitError,
)
from core.sessions import AGENT_DEFAULT_PROJECT, SessionAddress, SessionNotFoundError
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.automation._cron_inbox import CronInbox, InboxBatch
    from core.automation._cron_watch import WatchChange
    from core.automation.cron import CronService
    from core.runs import Run, RunContinuationSource


@dataclass(frozen=True)
class CronRunOutcome:
    """Whether a fire admitted a Run and whether that Run succeeded."""

    succeeded: bool
    admitted: bool
    retry_admission: bool = False


@dataclass(frozen=True, slots=True)
class CronFire:
    """One fire of a job that belongs to an Extension, as its fire handler receives it."""

    job_id: str
    key: str
    """The key the Extension gave the job."""
    schedule_type: str
    fired_at: str
    """When the fire started, UTC."""
    due_at: str | None = None
    """When a scheduled fire was due, UTC; None for a webhook fire."""
    late_by_seconds: int = 0
    earlier_missed: int = 0
    """Earlier due fires this one replaces after vBot did not run."""
    requests: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    """A webhook fire's requests, oldest first: ``received_at``, ``headers``, ``body``, ``cut``."""
    dropped: int = 0
    """Earlier webhook requests dropped before this fire because too many waited."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_id": self.job_id,
            "key": self.key,
            "schedule_type": self.schedule_type,
            "fired_at": self.fired_at,
            "due_at": self.due_at,
            "late_by_seconds": self.late_by_seconds,
            "earlier_missed": self.earlier_missed,
            "requests": [dict(item) for item in self.requests],
            "dropped": self.dropped,
        }


#: What an Extension's job fires call; raising counts as a failed fire.
type OwnerFireHandler = Callable[[CronFire], Awaitable[None]]


class _EventFireInvalidatedError(RunAdmissionBlockedError):
    """An unadmitted occurrence changed or expired while its Run waited."""


_RETRY_WORK_ID_PREFIX = "cron_retry"


def is_manual_retry(work_id: str | None) -> bool:
    """An Auto-Resume of this Run must also leave fire accounting alone."""
    return work_id is not None and work_id.startswith(f"{_RETRY_WORK_ID_PREFIX}_")


class CronExecution:
    def __init__(self, owner: CronService) -> None:
        self._owner = owner
        # Only in-flight admitted once Runs, so a failed scheduling edit can
        # restore the consumed budget of the fire it rolls back to.
        self._admitted_once_runs: dict[str, str] = {}
        # A taken batch can still spend a Run until admission settles, even
        # while its inbox is being cleared or replaced by a schedule edit.
        self._pending_inbox_runs: set[str] = set()

    def can_queue_arrival(self, job_id: str) -> bool:
        """A new arrival needs a Run of its own once the current batch is taken."""
        job = self._owner._jobs.get(job_id)
        if job is None or job.remaining_runs == 0:
            return False
        if job.remaining_runs == 1 and job_id in self._pending_inbox_runs:
            # A refused admission leaves the last Run available for a retry.
            raise CronStorageError("The last Run is awaiting admission. Retry the delivery.")
        return True

    def _spend_run(self, job: CronJob, firing_once_at: str | None) -> None:
        """Publish the consumed budget and release any reservation in the same loop turn."""
        if job.remaining_runs is not None and not _replacement_once_fire(job, firing_once_at):
            job.remaining_runs = max(job.remaining_runs - 1, 0)
        self._pending_inbox_runs.discard(job.id)

    def _restore_once_budget(self, job: CronJob) -> None:
        """After edit rollback, an admitted fire stays consumed."""
        if job.schedule_type == "once" and job.run_at == self._admitted_once_runs.get(job.id):
            job.remaining_runs = 0

    async def retry_run(
        self,
        address: SessionAddress,
        *,
        run_id: str,
        run_kind: RunKind,
        source: RunContinuationSource,
        message: str,
    ) -> Run:
        owner = self._owner
        job_id = source.schedule_id
        if (
            not job_id
            or not source.generation_id
            or run_kind not in (RunKind.CRON, RunKind.SYSTEM)
            or not owner.can_retry_run(address, job_id, source.schedule_scope)
        ):
            raise RunAdmissionBlockedError("The original automation is no longer available")

        def check_target() -> None:
            if not owner.can_retry_run(address, job_id, source.schedule_scope):
                raise RunAdmissionBlockedError("The automation changed before the retry started")

        # Share the scheduler's capacity and per-job exclusion. Never queue a
        # manual retry behind another fire or repeat its trigger or Task receipt.
        if job_id in owner._executing_jobs or owner._run_slots.locked():
            raise RunAdmissionBlockedError("The automation is busy")
        owner.startup.require_idle(job_id)
        await owner._run_slots.acquire()
        release_job = owner._scheduler.hold_for_resume(job_id)
        job = owner._jobs[job_id]
        target = _delivery.DeliveryTarget.capture(job)
        retry_kind = RunKind.SYSTEM if job.schedule_type == "task" else run_kind
        deliver = retry_kind is RunKind.CRON and _delivery.delivery_kind(job) == "chat"
        answer: str | None = ""

        def completion(status: RunStatus, result: object) -> bool:
            nonlocal answer
            # A background follow-up may inherit this callback. Only retain
            # the retry's own answer until its terminal commit.
            if answer is not None and status is RunStatus.COMPLETED:
                answer = _delivery.final_answer_text(result)
            return source.completion_activity is not None and source.completion_activity(
                status, result
            )

        def release() -> None:
            owner._run_slots.release()
            release_job()

        async def finished(status: RunStatus) -> None:
            nonlocal answer
            try:
                if answer and status is RunStatus.COMPLETED:
                    await self.deliver_continuation(run, answer, target)
            finally:
                answer = None
                release()

        try:
            with ssh_work_scope(job.ssh_target or False):
                await owner.verify_run_directory(job, address.session_id)
                run = await owner._trigger_service.trigger_run(
                    address.agent_id,
                    message,
                    session_id=address.session_id,
                    project_id=address.project_id,
                    internal=True,
                    run_kind=retry_kind,
                    work_id=new_id(_RETRY_WORK_ID_PREFIX) if retry_kind is RunKind.CRON else None,
                    schedule_id=job_id,
                    schedule_scope=source.schedule_scope,
                    expected_session_generation_id=source.generation_id,
                    continuation_source=source,
                    retry_of=run_id,
                    start_guard=check_target,
                    notification_policy=source.notification_policy,
                    contributes_to_agent_activity=False,
                    completion_activity=completion if deliver else source.completion_activity,
                    run_overrides=source.run_overrides,
                    **_ceiling_kwargs(job),
                )
            run.add_completion_observer(finished)
            return run
        except BaseException:
            release()
            raise

    async def deliver_continuation(
        self, run: Run, answer: str, target: _delivery.DeliveryTarget
    ) -> None:
        """Stage a missing answer without changing the original fire's outcome."""
        job_id = run.schedule_id
        if not job_id or _delivery.is_silent(answer):
            return
        job = self._owner._jobs.get(job_id)
        if job and self._owner._notifications.stage(
            job, answer, target=target, session_id=run.session_id
        ):
            await self._save_jobs_after_fire(job_id)
            self._owner._notifications.wake()

    async def _trigger_job_run(
        self,
        job: CronJob,
        *,
        owed: _schedule.OwedFire | None = None,
        event_due: _events.EventDue | None = None,
        change: WatchChange | None = None,
        inbox: bool = False,
        claim_once: bool = False,
    ) -> CronRunOutcome:
        """Start the job's Run and record its outcome.

        ``owed`` is the due time a late Run is told about; ``change`` is the
        watched output that started the Run (the watcher passes ``owed`` only
        for a watch with ``always``, whose Run the due time starts). With
        ``inbox`` (webhook and email jobs) the Run takes the arrivals waiting
        for the job once it holds a Run slot and starts only when some wait;
        they are forgotten once it is admitted and wait for the next attempt
        otherwise.
        """
        admitted = False
        once_claim_started = False
        admission_reached = False
        queue: CronInbox[Any] | None = self._owner._inbox_of(job) if inbox else None
        batch: InboxBatch[Any] | None = None
        event_claim: tuple[CronJob, CronJob] | None = None
        scheduled_zone = self._owner._timezone
        await self._owner._scheduler.wait_for_resumes(job.id)
        self._owner._executing_jobs.add(job.id)
        try:
            async with self._owner._run_slots:
                latest = self._owner._jobs.get(job.id)
                if (
                    latest is None
                    or latest.status != "active"
                    or job.id in self._owner._pending_restarts
                    or (change is not None and not change.applies_to(latest))
                ):
                    return CronRunOutcome(succeeded=False, admitted=admitted)

                attempt_at = _timing._utc_now()
                if owed is not None and change is None:
                    # The clock can step back while capacity is full. Recording
                    # an attempt before its tick would leave that tick owed again.
                    if attempt_at < owed.due_at:
                        return CronRunOutcome(succeeded=False, admitted=False, retry_admission=True)
                    if latest.schedule_type == "cron" and self._owner._timezone != scheduled_zone:
                        owed = _schedule.owed_fire(self._owner._timezone, attempt_at, latest)
                        if owed is None:
                            return CronRunOutcome(succeeded=False, admitted=False)
                if event_due is not None:
                    before_claim = self._owner._clone_job(latest)
                    prepared = await self._owner._scheduler._prepare_event_fire(latest)
                    if prepared is None:
                        return CronRunOutcome(succeeded=False, admitted=admitted)
                    latest, event_due = prepared
                    event_claim = before_claim, self._owner._clone_job(latest)
                    owed = _schedule.OwedFire(due_at=event_due.due_at)
                else:
                    latest.last_attempt_at = attempt_at.isoformat()
                    latest.last_error = None
                    self._owner._jobs[latest.id] = latest
                    await self._save_jobs_after_fire(latest.id)
                    if claim_once:
                        once_claim_started = True
                        if not await self._owner._scheduler._claim_once_fire(latest):
                            return CronRunOutcome(succeeded=False, admitted=False)
                # Before admission begins, a scheduling edit withdraws this fire;
                # the replacement task must wait for the new schedule.
                latest = self._owner._jobs.get(job.id)
                if (
                    latest is None
                    or latest.status != "active"
                    or job.id in self._owner._pending_restarts
                    or (change is not None and not change.applies_to(latest))
                ):
                    return CronRunOutcome(succeeded=False, admitted=admitted)
                # Capacity and claim persistence can delay even an on-time fire.
                # Keep its due-time evidence until all pre-admission waits settle.
                late = _context.late_fire(owed, self._owner._timezone) if owed is not None else None
                if queue is not None:
                    batch = await queue.take(job.id)
                    latest = self._owner._jobs.get(job.id)
                    if (
                        batch is None
                        or latest is None
                        or latest.status != "active"
                        or job.id in self._owner._pending_restarts
                    ):
                        return CronRunOutcome(succeeded=False, admitted=admitted)
                    self._pending_inbox_runs.add(job.id)
                _LOGGER.info(
                    "Cron job fired (job=%s agent=%s session=%s%s%s%s%s)",
                    latest.id,
                    latest.agent_id,
                    latest.session_id,
                    f" project={latest.project_id}" if latest.project_id else "",
                    (
                        f" late_by={late.late_by_seconds}s"
                        f" earlier_missed={late.owed.earlier_missed}"
                        if late is not None
                        else ""
                    ),
                    (
                        f" watched_output_changed={str(change.changed).lower()}"
                        if change is not None
                        else ""
                    ),
                    (
                        f" {queue.kind.log_fields[0]}={len(batch.items)}"
                        f" {queue.kind.log_fields[1]}={batch.dropped}"
                        if queue is not None and batch is not None
                        else ""
                    ),
                )
                if latest.owner is not None:
                    handler = self._owner._owner_handler(latest)
                    if handler is None:
                        await self._record_trigger_failure(
                            job.id,
                            RuntimeError(f"Extension {latest.owner.extension} is not running"),
                        )
                        return CronRunOutcome(succeeded=False, admitted=False)
                    admission_reached = True
                    outcome = await self._fire_owned(
                        latest, handler, owed=owed, late=late, batch=batch, queue=queue
                    )
                    admitted = outcome.admitted
                    return outcome
                email_batch = batch if latest.schedule_type == "email" else None
                target = _delivery.DeliveryTarget.capture(latest)
                context = _context.run_context(
                    latest,
                    self._owner._timezone,
                    late=late,
                    event_due=event_due,
                    change=change,
                    webhook=batch if latest.schedule_type == "webhook" else None,
                    email=email_batch,
                )
                run: Any | None = None
                result: Any = None
                firing_once_at = latest.run_at if latest.schedule_type == "once" else None
                start_options: dict[str, Any] = {}
                if latest.operator_approved:
                    start_options["cron_approval_scope"] = latest.operator_approval
                if owed is not None:
                    # Chat calls the factory at actual admission, after any Queue wait.
                    firing_job, scheduled_fire = latest, owed

                    def context_at_start() -> str:
                        nonlocal admission_reached
                        if event_claim is not None and event_due is not None:
                            note = self._event_context_at_start(*event_claim, event_due)
                        else:
                            zone = self._owner._timezone
                            note = _context.run_context(
                                firing_job,
                                zone,
                                late=_context.late_fire(scheduled_fire, zone),
                                change=change,
                            )
                        admission_reached = True
                        return note

                    start_options["context_note_factory"] = context_at_start
                elif email_batch is not None and any(
                    mail.mailbox_reference is not None for mail in email_batch.items
                ):
                    email_job = latest

                    def email_context_at_start() -> str:
                        return _context.run_context(
                            email_job,
                            self._owner._timezone,
                            email=email_batch,
                            email_account=self._owner._emails.mailbox_account(email_job),
                        )

                    start_options["context_note_factory"] = email_context_at_start
                try:
                    # Cron Runs never show as the Agent's running work; a job that
                    # delivers to vBot reports the finished Run there, decided by
                    # its answer and notification policy.
                    target_session = await self._owner.session_for_run(latest)
                    if (
                        target_session
                        and latest.session_rule == "same"
                        and latest.same_session_generation
                    ):
                        start_options["expected_session_generation_id"] = (
                            latest.same_session_generation
                        )
                    with ssh_work_scope(latest.ssh_target or False):
                        await self._owner.verify_run_directory(latest, target_session)
                        run = await self._owner._trigger_service.trigger_run(
                            latest.agent_id,
                            latest.prompt,
                            target_session,
                            project_id=latest.project_id,
                            run_kind=RunKind.CRON,
                            schedule_id=latest.id,
                            schedule_scope=latest.approval_scope(),
                            notification_policy=lambda: (
                                self._owner.get_job(job.id).notification_policy
                                if job.id in self._owner._jobs
                                else "muted"
                            ),
                            contributes_to_agent_activity=False,
                            context_note=context,
                            completion_activity=_delivery.completion_activity(
                                partial(self._owner._jobs.get, job.id)
                            ),
                            **_ceiling_kwargs(latest),
                            **_execution_kwargs(latest),
                            **start_options,
                        )
                    admitted = True
                    try:
                        await self._owner.remember_run_session(
                            latest,
                            getattr(run, "session_id", None),
                            getattr(run, "expected_session_generation_id", None),
                        )
                    except CronStorageError:
                        # The binding is already in memory and the next Run checkpoint
                        # includes it. Keep ownership of the admitted Run and its answer.
                        _LOGGER.warning(
                            "Cron Session binding awaits the Run checkpoint (job=%s)", job.id
                        )
                    if queue is not None and batch is not None:
                        await settle_before_cancelling(queue.consume(job.id, batch))
                    if firing_once_at is not None:
                        self._admitted_once_runs[job.id] = firing_once_at
                    latest = self._owner._jobs.get(job.id)
                    if latest is None:
                        wait_for_run = getattr(run, "wait", None)
                        if callable(wait_for_run):
                            await wait_for_run()
                        return CronRunOutcome(succeeded=False, admitted=admitted)
                    latest.last_fired_at = _timing._utc_now_iso()
                    run_id = getattr(run, "id", None)
                    latest.last_run_id = run_id if isinstance(run_id, str) else None
                    self._spend_run(latest, firing_once_at)
                    self._owner._jobs[latest.id] = latest
                    await self._persist_after_fire(latest.id)

                    wait_for_run = getattr(run, "wait", None)
                    if callable(wait_for_run):
                        result = await wait_for_run()
                except asyncio.CancelledError:
                    if event_claim is not None and not admitted and not admission_reached:
                        # Clean shutdown cancelled the producer before admission. A
                        # queued Run cannot install after its Future was cancelled.
                        await settle_before_cancelling(
                            self._owner._scheduler._withdraw_event_fire(*event_claim)
                        )
                    raise
                except _EventFireInvalidatedError:
                    assert event_claim is not None
                    await settle_before_cancelling(
                        self._owner._scheduler._withdraw_event_fire(*event_claim)
                    )
                    return CronRunOutcome(succeeded=False, admitted=False)
                except RunCancelledError as error:
                    baseline = self._failure_baseline(job.id, target)
                    if run is not None:
                        await self._record_run_failure(job.id, error)
                        await self._finalize_exhausted_job(job.id)
                    else:
                        await self._record_trigger_failure(job.id, error)
                        latest = self._owner._jobs.get(job.id)
                        if (
                            latest is not None
                            and latest.schedule_type == "once"
                            and not _replacement_once_fire(latest, firing_once_at)
                        ):
                            latest.status = "failed"
                            await self._save_jobs_after_fire(latest.id)
                        if latest is not None:
                            # No Run started, so no Run line reports this firing.
                            _LOGGER.log(
                                logging.WARNING if latest.status == "failed" else logging.INFO,
                                "Cron job Run cancelled before admission (job=%s status=%s)",
                                job.id,
                                latest.status,
                            )
                    await self._alert_failure(job.id, baseline, run_reports=run is not None)
                    return CronRunOutcome(succeeded=False, admitted=admitted)
                except Exception as error:
                    if run is None and await self._record_unavailable_target(job.id, error, target):
                        return CronRunOutcome(succeeded=False, admitted=admitted)
                    if run is None:
                        # Pre-admission failure - the Run never started. A full Queue
                        # or a shutdown window must not burn a recurring job's
                        # five-strike execution-failure budget; once jobs keep their
                        # own fire-claim retry via the False return either way.
                        retry_admission = event_claim is not None and isinstance(
                            error, WaitingWorkLimitError
                        )
                        if retry_admission:
                            assert event_claim is not None
                            # The Queue refused the work: no Run can have acted on
                            # this occurrence. Keep it owed within its existing window.
                            await settle_before_cancelling(
                                self._owner._scheduler._withdraw_event_fire(*event_claim)
                            )
                        await self._record_trigger_failure(job.id, error)
                        _LOGGER.error(
                            "Cron job trigger failed before admission for job=%s: %s",
                            job.id,
                            error,
                            exc_info=(type(error), error, error.__traceback__),
                        )
                        return CronRunOutcome(
                            succeeded=False, admitted=admitted, retry_admission=retry_admission
                        )
                    baseline = self._failure_baseline(job.id, target)
                    await self._record_run_failure(job.id, error)
                    await self._finalize_exhausted_job(job.id)
                    _LOGGER.error(
                        "Cron job Run failed for job=%s: %s",
                        job.id,
                        error,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    await self._alert_failure(job.id, baseline, run_reports=True)
                    return CronRunOutcome(succeeded=False, admitted=admitted)

                latest = self._owner._jobs.get(job.id)
                if latest is None:
                    return CronRunOutcome(succeeded=False, admitted=admitted)
                return await self.record_success(
                    latest,
                    result,
                    getattr(run, "id", None),
                    getattr(run, "session_id", None),
                    target,
                )
        except asyncio.CancelledError:
            if once_claim_started and not admitted and not admission_reached:
                # The writer has settled and Chat (or the Extension) did not start work.
                await settle_before_cancelling(self._owner._scheduler._remove_claim(job.id))
            raise
        finally:
            try:
                if queue is not None and batch is not None and not admitted:
                    await settle_before_cancelling(queue.release(job.id, batch))
            finally:
                self._admitted_once_runs.pop(job.id, None)
                self._pending_inbox_runs.discard(job.id)
                self._owner._executing_jobs.discard(job.id)

    async def record_success(
        self,
        latest: CronJob,
        result: object,
        run_id: str | None,
        session_id: str | None,
        target: _delivery.DeliveryTarget,
    ) -> CronRunOutcome:
        """Commit a Run's outcome and its outbound notification in the same save."""
        completed_at = _timing._utc_now_iso()
        answer = _delivery.final_answer_text(result)
        silent = _delivery.is_silent(answer)
        answer = self._owner._secret_masker().mask(answer)
        latest.last_completed_at = completed_at
        latest.last_outcome = "success"
        if latest.startup_mode == "once" and latest.status == "active":
            latest.status = "completed"
        latest.last_error = None
        latest.consecutive_failures = 0
        end_failure_alert(latest)
        latest.last_run_silent = silent
        staged = False
        if not silent:
            latest.last_result = CronResult.excerpt(answer, at=completed_at, run_id=run_id)
            staged = self._owner._notifications.stage(
                latest,
                answer,
                target=target,
                session_id=session_id,
            )
        saved = await self._save_terminal(latest)
        await self._finalize_exhausted_job(latest.id)
        if staged:
            self._owner._notifications.wake()
        return CronRunOutcome(succeeded=saved or not latest.notifications, admitted=True)

    async def _save_terminal(self, job: CronJob) -> bool:
        saved = await self._save_jobs_after_fire(job.id)
        if not saved and job.schedule_type == "startup":
            # Startup Runs cannot re-fire to retry their terminal checkpoint.
            return await self._save_jobs_after_fire(job.id)
        return saved

    async def record_failure(
        self,
        job: CronJob,
        status: RunStatus | None,
        error: BaseException,
        target: _delivery.DeliveryTarget,
    ) -> None:
        """Record a failure. No Run status means admission itself failed."""
        baseline = self._failure_baseline(job.id, target)
        # Startup provisionally completed this interrupted final fire. Its Run now has an outcome.
        unknown_final = job.status == "completed" and job.last_outcome == "unknown"
        if status is None:
            self._note_trigger_failure(job, error)
        elif self._note_run_failure(job.id, error):
            if status == RunStatus.CANCELLED:
                job.last_outcome = "cancelled"
        else:
            return
        if job.startup_mode == "once" or (status is not None and unknown_final):
            # The first durable terminal checkpoint includes the failure notification.
            job.status = "failed"
            await self._save_and_alert(job.id, baseline, run_reports=status is not None)
            return
        await self._save_terminal(job)
        if status is not None:
            await self._finalize_exhausted_job(job.id)
        await self._alert_failure(job.id, baseline, run_reports=status is not None)

    async def _fire_owned(
        self,
        job: CronJob,
        handler: OwnerFireHandler,
        *,
        owed: _schedule.OwedFire | None,
        late: _context.LateFire | None,
        batch: InboxBatch[Any] | None,
        queue: CronInbox[Any] | None,
    ) -> CronRunOutcome:
        """Call the owning Extension's fire handler instead of starting a Run.

        The fire counts as admitted only when the handler returned: a webhook
        fire's requests are forgotten then and wait for the next attempt
        otherwise. A handler that raises counts like a failed Run.
        """
        assert job.owner is not None
        firing_once_at = job.run_at if job.schedule_type == "once" else None
        fire = CronFire(
            job_id=job.id,
            key=job.owner.key,
            schedule_type=job.schedule_type,
            fired_at=_timing._utc_now_iso(),
            due_at=None if owed is None else owed.due_at.isoformat(),
            late_by_seconds=0 if late is None else late.late_by_seconds,
            earlier_missed=0 if owed is None else owed.earlier_missed,
            requests=() if batch is None else tuple(item.to_dict() for item in batch.items),
            dropped=0 if batch is None else batch.dropped,
        )
        try:
            await handler(fire)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.error(
                "Cron job fire handler failed (job=%s extension=%s): %s",
                job.id,
                job.owner.extension,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
            await self._record_run_failure(job.id, error)
            return CronRunOutcome(succeeded=False, admitted=False)
        if queue is not None and batch is not None:
            await settle_before_cancelling(queue.consume(job.id, batch))
        latest = self._owner._jobs.get(job.id)
        if latest is None:
            return CronRunOutcome(succeeded=True, admitted=True)
        completed_at = _timing._utc_now_iso()
        latest.last_fired_at = fire.fired_at
        latest.last_completed_at = completed_at
        latest.last_outcome = "success"
        latest.last_error = None
        latest.consecutive_failures = 0
        self._spend_run(latest, firing_once_at)
        self._owner._jobs[latest.id] = latest
        await self._persist_after_fire(latest.id)
        await self._finalize_exhausted_job(latest.id)
        return CronRunOutcome(succeeded=True, admitted=True)

    def _event_context_at_start(
        self, before: CronJob, claimed: CronJob, due: _events.EventDue
    ) -> str:
        """Use only current in-memory state at the manager's synchronous start boundary."""
        ready = self._owner._scheduler._current_event_fire(before, claimed, due)
        if ready is None:
            raise _EventFireInvalidatedError("The calendar occurrence no longer permits this Run")
        latest, current = ready
        late = _context.late_fire(_schedule.OwedFire(due_at=current.due_at), self._owner._timezone)
        return _context.run_context(latest, self._owner._timezone, late=late, event_due=current)

    async def _record_run_failure(self, job_id: str, error: BaseException) -> None:
        if self._note_run_failure(job_id, error):
            await self._save_jobs_after_fire(job_id)

    def _masked_error(self, message: str) -> str:
        return _truncate_error(self._owner._secret_masker().mask(message))

    def _note_run_failure(self, job_id: str, error: BaseException) -> bool:
        """Account one failed execution in memory; ``False`` when the job is gone."""
        job = self._owner._jobs.get(job_id)
        if job is None:
            return False
        job.last_completed_at = _timing._utc_now_iso()
        job.last_outcome = "cancelled" if type(error).__name__ == "RunCancelledError" else "failed"
        job.last_error = self._masked_error(str(error) or type(error).__name__)
        job.last_run_silent = False
        _count_consecutive_failure(job)
        self._owner._jobs[job_id] = job
        return True

    async def _record_unavailable_target(
        self, job_id: str, error: Exception, target: _delivery.DeliveryTarget
    ) -> bool:
        """Record a fire that could not start because its target is unavailable.

        Returns ``False`` for any other error, which the caller records as a
        trigger failure. No Run started, so no finite run is consumed. A pinned
        Session or a target Agent or Project that no longer exists lasts until
        the job is edited (for example, an Agent Takeover moved the Session, or
        the Agent was removed), so unlike a capacity or shutdown rejection it
        counts toward the stop rule like a failed Run; a once job keeps its
        bounded fire retries. A single miss, such as one during an Agent rename,
        is cleared by the next success. A target that exists but cannot run (for
        example, no usable Model) can recover without an edit, so it is recorded
        without counting.
        """
        if not isinstance(error, (SessionNotFoundError, AgentResolutionError)):
            return False
        job = self._owner._jobs.get(job_id)
        if job is None:
            return True
        baseline = self._failure_baseline(job_id, target)
        if isinstance(error, SessionNotFoundError):
            reason = _missing_session_text(job)
            counts = True
        else:
            reason = str(_target_validation_error(job, error))
            counts = isinstance(
                error, (ResolutionAgentNotFoundError, ResolutionProjectNotFoundError)
            )
        job.last_outcome = "failed"
        job.last_error = self._masked_error(reason)
        job.last_run_silent = False
        _LOGGER.warning(
            "Cron job could not start its Run (job=%s reason=%s)", job_id, job.last_error
        )
        if counts:
            _count_consecutive_failure(job)
        self._owner._jobs[job_id] = job
        await self._save_jobs_after_fire(job_id)
        await self._alert_failure(job_id, baseline)
        return True

    async def _record_trigger_failure(self, job_id: str, error: BaseException) -> None:
        """Record a pre-admission trigger failure without execution accounting.

        The Run never started, so ``consecutive_failures`` must not advance and a
        recurring job must not fatal-stop over capacity or shutdown windows. The
        error stays visible on the job for operators.
        """
        job = self._owner._jobs.get(job_id)
        if job is None:
            return
        self._note_trigger_failure(job, error)
        await self._save_jobs_after_fire(job_id)

    def _note_trigger_failure(self, job: CronJob, error: BaseException) -> None:
        job.last_outcome = "failed"
        job.last_error = self._masked_error(str(error) or type(error).__name__)
        job.last_run_silent = False

    async def _finalize_exhausted_job(self, job_id: str) -> None:
        job = self._owner._jobs.get(job_id)
        if job is None or job.remaining_runs != 0:
            return
        # A pause prevents new admissions. It cannot undo the last one.
        if job.schedule_type == "task":
            # Concurrent observers may reach us after all the Runs already ended.
            # Chat's last committed finish wins even if an earlier observer was late.
            if not await self._owner.tasks.budget_settled(job):
                return
        elif job.status not in {"active", "paused"}:
            return
        job.status = "completed" if job.last_outcome == "success" else "failed"
        self._owner._jobs[job_id] = job
        await self._save_jobs_after_fire(job_id)
        _LOGGER.log(
            logging.INFO if job.status == "completed" else logging.WARNING,
            "Cron job finished its last run (job=%s outcome=%s status=%s)",
            job_id,
            job.last_outcome,
            job.status,
        )

    def _failure_baseline(
        self, job_id: str, target: _delivery.DeliveryTarget | None = None
    ) -> FailureBaseline | None:
        """The failure state a job had before Cron records a new failure on it."""
        job = self._owner._jobs.get(job_id)
        if job is None:
            return None
        return FailureBaseline(
            was_failed=job.status == "failed",
            failures=job.consecutive_failures,
            target=target or _delivery.DeliveryTarget.capture(job),
            task_run_id=job.last_run_id if job.schedule_type == "task" else None,
        )

    async def _save_and_alert(
        self, job_id: str, baseline: FailureBaseline | None, *, run_reports: bool = False
    ) -> bool:
        """Persist a failure together with any alert it raises."""
        alerted = await self._alert_failure(job_id, baseline, run_reports=run_reports)
        if alerted is not None:
            return alerted
        job = self._owner._jobs.get(job_id)
        return job is not None and await self._save_terminal(job)

    async def _alert_failure(
        self,
        job_id: str,
        baseline: FailureBaseline | None,
        *,
        check: bool = False,
        run_reports: bool = False,
    ) -> bool | None:
        """Send the fixed failure alert to the job's delivery once a failure is recorded.

        It goes out at the second failure of a streak and when the job stops;
        ``check`` says the failure was a watch check's. A chat gets the alert as
        a message. A job delivering to vBot reports a failed Run through that Run
        (``run_reports``); any other failure, such as a failed check or a Run
        that could not start, is stored on the job as its unread alert and
        raised as a :class:`CronFailureAlert`. ``none`` gets nothing.
        """
        job = self._owner._jobs.get(job_id)
        if job is None or baseline is None:
            return None
        # Only the Run owning the error can alert. At budget exhaustion Chat
        # restores that Run's id and error even if an earlier observer was late.
        if baseline.task_run_id is not None and (
            job.last_run_id != baseline.task_run_id
            or (job.remaining_runs != 0 and job.consecutive_failures != baseline.failures + 1)
        ):
            return None
        kind = _delivery.delivery_kind(job)
        if kind == "none" or (kind == "app" and run_reports):
            return None
        text = _delivery.failure_alert(
            job, was_failed=baseline.was_failed, failures_before=baseline.failures, check=check
        )
        if text is None:
            return None
        if kind == "app":
            return await self._owner._record_alert(job.id, text)
        if not self._owner._notifications.stage(job, text, target=baseline.target):
            return None
        saved = await self._save_terminal(job)
        self._owner._notifications.wake()
        return saved

    async def _persist_after_fire(self, job_id: str) -> bool:
        """Persist job state after a fire, giving up after bounded retries.

        A persistently unwritable jobs file must not hang the firing task
        forever: the previous unbounded retry loop stalled the job task for as
        long as the storage fault lasted. After the cap this logs at error and
        continues - in-memory state stays authoritative for the process, and
        the next successful save anywhere re-syncs the file.
        """
        for _attempt in range(_POST_FIRE_SAVE_MAX_ATTEMPTS):
            if await self._save_jobs_after_fire(job_id):
                return True
            await _timing._sleep(_POST_FIRE_SAVE_RETRY_SECONDS)
        _LOGGER.error(
            "Cron job state could not be persisted after %d attempts (job=%s); "
            "continuing with in-memory state",
            _POST_FIRE_SAVE_MAX_ATTEMPTS,
            job_id,
        )
        return False

    async def _save_jobs_after_fire(self, job_id: str) -> bool:
        try:
            await self._owner._save_jobs_async()
        except CronStorageError as error:
            _log_fire_save_failure(job_id, error)
            return False

        self._owner._notify_changed()
        return True


@dataclass(frozen=True, slots=True)
class FailureBaseline:
    """A job's failure state before a new failure, which decides whether it alerts."""

    was_failed: bool
    failures: int
    target: _delivery.DeliveryTarget
    task_run_id: str | None


def end_failure_alert(job: CronJob) -> None:
    """A success ends the job's failure streak and the unread alert about it."""
    if job.unread_alert is not None and job.unread_alert.kind == "failure":
        job.unread_alert = None


def _replacement_once_fire(job: CronJob, firing_once_at: str | None) -> bool:
    return job.schedule_type == "once" and job.run_at != firing_once_at


_POST_FIRE_SAVE_MAX_ATTEMPTS = 3


_POST_FIRE_SAVE_RETRY_SECONDS = 5.0


def _count_consecutive_failure(job: CronJob) -> None:
    """Count one failed fire; a recurring job stops as ``failed`` at the limit."""
    job.consecutive_failures += 1
    if (
        job.schedule_type != "once"
        and job.status != "failed"
        and job.consecutive_failures >= MAX_CONSECUTIVE_CRON_FAILURES
    ):
        job.status = "failed"
        _LOGGER.warning(
            "Cron job stopped after consecutive failures (job=%s failures=%d status=%s)",
            job.id,
            job.consecutive_failures,
            job.status,
        )


def _missing_session_text(job: CronJob) -> str:
    target = format_agent_address(job.agent_id, job.project_id)
    return f"Session does not exist for cron target {target}: {job.session_id}"


def _log_fire_save_failure(job_id: str, error: CronStorageError) -> None:
    _LOGGER.error(
        "Cron job state save failed after firing job=%s: %s",
        job_id,
        error,
        exc_info=(type(error), error, error.__traceback__),
    )


_LOGGER = get_logger("automation.cron")


def _ceiling_kwargs(job: CronJob) -> dict[str, Any]:
    """The creator boundary a fire runs under; omitted for full access."""
    ceiling = job.ceiling()
    return {} if ceiling is None else {"permission_ceiling": ceiling}


def _execution_kwargs(job: CronJob) -> dict[str, Any]:
    """Explicit context for fresh Identity Sessions and temporary settings for every Run."""
    fields: dict[str, Any] = {}
    if (
        job.session_id is None
        and job.project_id is None
        and job.working_project_id is not AGENT_DEFAULT_PROJECT
    ):
        fields["working_project_id"] = job.working_project_id
    if (settings := job.run_settings()) is not None:
        fields["run_overrides"] = settings
    return fields
