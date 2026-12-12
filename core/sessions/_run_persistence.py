"""Run admission, terminal persistence and restart recovery at the Session boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from core.database.errors import DatabaseUnavailableError
from core.runs import RunStatus
from core.sessions._execution_store import TRANSCRIPT_WRITE_PATIENCE_S
from core.sessions._types import (
    JsonObject,
    SessionAddress,
    SessionRunAdmission,
    SessionRunCompletion,
)
from core.sessions.store import SessionStore
from core.utils.logging import get_logger
from core.utils.retry import sleep_for_retry

if TYPE_CHECKING:
    from core.runs import Run


_LOGGER = get_logger("sessions")


class SessionRunPersistence:
    """Translate live Runs into canonical Session execution records and notifications."""

    def __init__(
        self, store: SessionStore, completion_read: Callable[[SessionAddress, str], None]
    ) -> None:
        self._store = store
        self._completion_read = completion_read
        self._recovered_activity_at: dict[str, str] = {}

    @property
    def recovered_activity_at(self) -> dict[str, str]:
        """Pre-recovery activity timestamps captured during ``recover_interrupted_runs``."""
        return dict(self._recovered_activity_at)

    def recover_interrupted_runs(self) -> list[JsonObject]:
        """Settle the Runs a previous process left running, each with its terminal line.

        These Runs never reach the Run manager, which logs every other Run's outcome.
        Returns the approval requests those Runs waited for, which nobody answered.
        """
        unanswered: list[JsonObject] = []
        self._recovered_activity_at.clear()
        for run in self._store.execution.recover_interrupted_runs():
            if run.pre_recovery_activity_at is not None:
                self._recovered_activity_at[run.run_id] = run.pre_recovery_activity_at
            address = run.address
            project = "" if address.project_id is None else f" project={address.project_id}"
            _LOGGER.warning(
                "Run interrupted (run=%s agent=%s session=%s%s kind=%s started=%s "
                "iterations=%d cause=process_restart)",
                run.run_id,
                address.agent_id,
                address.session_id,
                project,
                run.run_kind,
                run.started_at,
                run.iteration_count,
            )
            if run.unanswered_approval is not None:
                unanswered.append(
                    {
                        **run.unanswered_approval,
                        "id": str(run.unanswered_approval.get("request_id") or run.run_id),
                        "run_id": run.run_id,
                        "project_id": address.project_id,
                        "agent_id": address.agent_id,
                        "session_id": address.session_id,
                    }
                )
        return unanswered

    async def record_approval_wait(
        self, run: Run, request_id: str, wait: JsonObject | None
    ) -> None:
        """Note that *run* waits for approval request *request_id*, or that it ended."""
        address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        await self._store.write_async(
            self._store.execution.record_approval_wait, address, run.id, request_id, wait
        )

    async def record_refused_approval(self, run: Run, refused: JsonObject) -> None:
        """Add a request *run* refused without asking to its list of refused accesses."""
        address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        await self._store.write_async(
            self._store.execution.record_refused_approval, address, run.id, refused
        )

    async def start_run(self, run: Run) -> None:
        """Admit *run* with its Run kind and execution owner in one transaction.

        A Session the admission creates works in the Run's working Project.
        """
        address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        admission = SessionRunAdmission(
            run_id=run.id,
            run_kind=run.run_kind.value,
            started_at=run.created_at,
            work_id=run.work_id,
            contributes_to_activity=run.contributes_to_agent_activity,
            owner=run.execution_owner,
            input_id=run.execution_input_id,
            owner_carrier=run.owner_carrier,
            expected_generation_id=run.expected_session_generation_id,
            working_project_id=None if run.project_id is not None else run.working_project_id,
            accessor_input_id=run.accessor_input_id,
            schedule_id=run.schedule_id,
            schedule_scope=run.schedule_scope,
            run_overrides=run.run_overrides,
            parent_source=run.parent_source,
            notification_policy=run.notification_policy() if run.notification_policy else "all",
            notification_eligible=bool(
                run.completion_activity and run.completion_activity(RunStatus.INTERRUPTED, None)
            ),
            history_edit=run.history_edit,
            auto_resume_of=run.auto_resume_of,
            retry_of=run.retry_of,
        )
        try:
            await self._store.write_async(self._admit, address, admission)
        except DatabaseUnavailableError:
            # Re-admitting this exact Run and receipt is idempotent, even after
            # a lost acknowledgement. No executor has run yet.
            _LOGGER.warning("Retrying Session admission after storage failure (run=%s)", run.id)
            await sleep_for_retry(0)
            await self._store.write_async(self._admit, address, admission)

    def _admit(self, address: SessionAddress, admission: SessionRunAdmission) -> None:
        for run_id in self._store.execution.admit_run(address, admission):
            self._completion_read(address, run_id)

    async def finish_run(
        self, run: Run, status: str, payload: JsonObject, *, completion_reason: str | None
    ) -> JsonObject:
        address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        completion = SessionRunCompletion(
            run_id=run.id,
            work_id=run.work_id,
            status=status,
            timing=payload["timing"],
            iteration_count=run.iteration_count,
            change_stats=payload.get("change_stats"),
            completion_reason=completion_reason,
            notification_policy=run.notification_policy() if run.notification_policy else None,
            contributes_to_activity=run.contributes_to_agent_activity,
            cancelled_by_user=(
                status == RunStatus.CANCELLED
                and completion_reason not in {"shutdown", "update", "process_restart"}
                and (
                    run.cancel_initiator == "rpc"
                    or (
                        completion_reason == "user"
                        and not (run.cancel_initiator or "").startswith("extension")
                    )
                )
            ),
        )
        return await self._store.write_async(
            self._store.execution.finish_run,
            address,
            completion,
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )
