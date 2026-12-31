"""Post-fire accounting, terminal checkpoints and failure alerts for Cron."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

from core.automation import _cron_delivery as _delivery
from core.automation import _cron_timing as _timing
from core.automation._cron_jobs import (
    CronDurabilityError,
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
from core.runs import RunStatus
from core.sessions import SessionNotFoundError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.automation.cron import CronService


class Checkpoint(Enum):
    """Only an unpublished checkpoint can be retried. Only a durable one releases a claim."""

    FAILED = auto()
    PUBLISHED = auto()
    DURABLE = auto()


@dataclass(frozen=True)
class CronRunOutcome:
    """Whether a fire admitted a Run and whether that Run succeeded."""

    succeeded: bool
    admitted: bool
    retry_admission: bool = False


class CronProgress:
    """Publish outcomes and alerts for admitted Runs and failed attempts."""

    def __init__(self, owner: CronService, count_failure: Callable[[CronJob], None]) -> None:
        self._owner = owner
        self._count_failure = count_failure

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
        latest.last_completed_run_id = run_id if isinstance(run_id, str) else None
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
        # Preserve the Run or watch outcome across a transient write error.
        # Retry only the catalog write, never the Run or the check.
        outcome = await self._save_jobs_after_fire(job.id)
        if outcome is Checkpoint.FAILED:
            outcome = await self._save_jobs_after_fire(job.id)
        return outcome is not Checkpoint.FAILED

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

    async def _record_run_failure(self, job_id: str, error: BaseException) -> None:
        if self._note_run_failure(job_id, error):
            await self._save_terminal(self._owner._jobs[job_id])

    def _masked_error(self, message: str) -> str:
        return _truncate_error(self._owner._secret_masker().mask(message))

    def _note_run_failure(self, job_id: str, error: BaseException) -> bool:
        """Account one failed execution in memory; ``False`` when the job is gone."""
        job = self._owner._jobs.get(job_id)
        if job is None:
            return False
        job.last_completed_at = _timing._utc_now_iso()
        job.last_completed_run_id = job.last_run_id
        job.last_outcome = "cancelled" if type(error).__name__ == "RunCancelledError" else "failed"
        job.last_error = self._masked_error(str(error) or type(error).__name__)
        job.last_run_silent = False
        self._count_failure(job)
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
            self._count_failure(job)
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

    async def _save_jobs_after_fire(self, job_id: str) -> Checkpoint:
        try:
            await self._owner._save_checkpoint()
        except CronDurabilityError:
            outcome = Checkpoint.PUBLISHED
        except CronStorageError as error:
            _log_fire_save_failure(job_id, error)
            return Checkpoint.FAILED
        else:
            outcome = Checkpoint.DURABLE
        self._owner._notify_changed()
        return outcome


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
