"""Execution and authenticated HTTP receipts for tasks supplied by a program."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.automation import _cron_delivery as delivery
from core.automation._cron_jobs import (
    CronDurabilityError,
    CronJob,
    CronJobNotFoundError,
    CronStorageError,
    patch_run_overrides,
)
from core.automation._cron_progress import Checkpoint
from core.automation._cron_timing import _utc_now_iso
from core.automation._cron_webhooks import WebhookReach, WebhookStatus
from core.computers.ssh import SshDirectory
from core.database import DatabaseError
from core.projects import AgentOverrides
from core.projects._ssh_repository import require_source_access
from core.projects.projects import SshProjectAccessError
from core.runs import Run, RunStatus
from core.secrets import WEBHOOK_SECRETS, SecretStoreError
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.errors import VBotError
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.chat import ChatLoop
    from core.secrets import SecretStore
    from core.sessions import ChatSessionManager

INPUT_PATH = "/api/inputs/"
_CLAIM_UNAVAILABLE = "The task was not accepted. Its request could not be saved reliably."
_OVERRIDES = {"model", "thinking_effort"}
# The retired Provider default flag: accepted from older programs and ignored, so the
# Run inherits the Agent's effort.
_RETIRED_OVERRIDES = {"thinking_effort_default"}
_WORKERS = BoundedWorkerPool(name="program-tasks", max_workers=2)


def _task_input_note(name: str) -> str:
    """The note before a Task input's prompt: it comes from a program, not a person."""

    return (
        f'This task came from the program behind the automation "{name}", not from a person '
        "in a chat, and your final answer goes back to that program. When something you need "
        "is missing, say what in your final answer."
    )


_LOGGER = get_logger("automation.inputs")


class DirectInputError(VBotError):
    """An input or its request cannot be used."""


class DirectInputNotFoundError(DirectInputError):
    """The authenticated input does not own this resource."""


class DirectInputUnavailableError(DirectInputError):
    """The catalog could not secure the request before admission."""


def input_overrides(value: Any) -> AgentOverrides:
    if not isinstance(value, dict) or set(value) - _OVERRIDES - _RETIRED_OVERRIDES:
        raise DirectInputError("run_overrides accepts model and thinking_effort")
    try:
        return AgentOverrides(**{key: value[key] for key in _OVERRIDES if key in value})
    except (TypeError, ValueError) as error:
        raise DirectInputError(str(error)) from error


def credential_key(job: CronJob) -> str:
    """Request receipts, Session provenance and the credential share this namespace."""
    namespace = job.id if job.credential_owner == "task" else "task_" + job.id
    if job.ssh_target is None:
        return namespace
    binding = json.dumps(job.ssh_target.identity_dict(), sort_keys=True).encode()
    return f"{namespace}_{hashlib.sha256(binding).hexdigest()}"


class ProgramTasks:
    """The task trigger's ingress; the owner stores configuration and Chat accepts work."""

    def __init__(self, owner: CronService) -> None:
        self._owner = owner
        self._chat: ChatLoop | None = None
        self.store: SecretStore | None = None
        self._base_url = ""
        self._reach: WebhookReach | None = None
        self._decoy = secrets.token_urlsafe(32)
        self._open_budgets: set[str] = set()
        self._unobserved_runs: set[str] = set()
        self._queue_check: asyncio.Task[None] | None = None
        self._check_requested = False

    def bind_chat(self, chat: ChatLoop) -> None:
        self._chat = chat

    @property
    def sessions(self) -> ChatSessionManager:
        if self._owner._sessions is None:
            raise DirectInputError("Task submission is unavailable")
        return self._owner._sessions

    @property
    def chat(self) -> ChatLoop:
        if self._chat is None:
            raise DirectInputError("Task submission is unavailable")
        return self._chat

    def bind_url(self, base: str | None, reach: WebhookReach | None) -> None:
        self._base_url = base.rstrip("/") if base else ""
        self._reach = reach

    def status(self, job: CronJob) -> WebhookStatus:
        path = INPUT_PATH + job.id
        return WebhookStatus(
            self._base_url + path if self._base_url else None,
            path,
            self._reach,
            job.last_attempt_at,
            0,
            0,
        )

    def get(self, identity: str) -> CronJob:
        job = self._owner._jobs.get(identity)
        if job is None or job.schedule_type != "task" or job.system_owned:
            raise DirectInputNotFoundError("Program automation not found")
        return job

    def history_job(self, source_id: str) -> CronJob:
        """Resolve an older Session's receipt namespace into the creating Automation."""
        try:
            return self._owner.get_job(source_id)
        except CronJobNotFoundError:
            identity, _, binding = source_id.rpartition("_")
            if not identity or not re.fullmatch(r"[0-9a-f]{64}", binding):
                raise
            job = self._owner.get_job(identity)
            if job.credential_owner != "task":
                raise
            return job

    async def live_target(self, job: CronJob, session_id: str | None) -> SshDirectory | None:
        resolve = self._owner._ssh_target
        if resolve is None:
            return None
        return await _WORKERS.run(resolve, replace(job, session_id=session_id))

    async def check_binding(self, job: CronJob) -> None:
        if job.ssh_target is not None:
            require_source_access(job.ssh_target)
        if await self.live_target(job, job.session_id) != job.ssh_target:
            raise DirectInputError("Update the automation to authorize its current directory.")

    def _store(self) -> SecretStore:
        if self.store is None:
            raise CronStorageError("Program tasks require a Secret Store")
        return self.store

    async def issue(self, job: CronJob) -> str:
        value = "vbi_" + secrets.token_urlsafe(32)
        await _WORKERS.run(self._store().set_entry, WEBHOOK_SECRETS, credential_key(job), value)
        return value

    async def discard(self, job: CronJob) -> None:
        try:
            await _WORKERS.run(self._store().remove_entry, WEBHOOK_SECRETS, credential_key(job))
        except SecretStoreError:
            _LOGGER.warning("Inactive program credential could not be removed (job=%s)", job.id)

    async def secret(self, job: CronJob) -> str:
        value = await _WORKERS.run(self._store().entry, WEBHOOK_SECRETS, credential_key(job))
        if not value:
            raise DirectInputError("Program automation has no secret; rotate it to create one")
        return value

    async def authenticate(
        self, identity: str, authorization: str, *, submitting: bool
    ) -> str | None:
        await self._owner.load_projection()
        try:
            job = self.get(identity)
            expected = await self.secret(job)
        except DirectInputError, SecretStoreError, CronStorageError:
            job, expected = None, self._decoy
        scheme, _, token = authorization.partition(" ")
        valid = hmac.compare_digest(expected.encode(), token.encode())
        if job is None or scheme.lower() != "bearer" or not valid:
            return None
        if submitting and job.status == "paused":
            return None
        try:
            with ssh_work_scope(job.ssh_target or False):
                await self.check_binding(job)
        except DirectInputError, SshProjectAccessError:
            return None
        return credential_key(job)

    async def submit(
        self, identity: str, body: dict[str, Any], *, request_id: str
    ) -> dict[str, Any]:
        # Serialize the durable acceptance and its configuration checkpoint with
        # edits and other admissions. No HTTP wait holds the catalog lock.
        await self._owner.load_projection()
        async with self._owner._edits:
            return await settle_before_cancelling(
                self._submit(identity, body, request_id=request_id)
            )

    async def reconcile(
        self, job: CronJob, *, recovering: bool = False
    ) -> CronDurabilityError | None:
        """Resolve the previous in-flight checkpoint from Chat's durable receipt.

        No receipt means admission never happened. A committed receipt identifies
        both the consumed slot and the Session, even if the submission process died.
        The caller holds the catalog edit lock.
        """
        if job.pending_task_id is None:
            return None
        record = await self.sessions.lookup_accessor_input_async(job.pending_task_id)
        if (
            recovering
            and record is not None
            and record.run_id is not None
            and record.run_id != job.last_run_id
            and record.run_status in {"completed", "cancelled", "failed", "interrupted"}
        ):
            # The process can die between Chat's terminal receipt and our completion
            # observer. Record the outcome before clearing the claim so retry is idempotent.
            status = RunStatus(record.run_status)
            # A pending claim is reconciled under the edit lock before any edit.
            target = delivery.DeliveryTarget.for_task(
                job, record.address.agent_id, record.address.project_id
            )
            final_message = None
            if status == RunStatus.COMPLETED and record.live:
                try:
                    session = await self.sessions.get_async(record.address)
                    if session.generation_id == record.generation_id:
                        answer = await session.load_run_result_async(run_id=record.run_id)
                        final_message = answer.assistant if answer else None
                except SessionNotFoundError:
                    pass
            job.last_fired_at, job.last_run_id = record.created_at, record.run_id
            if status == RunStatus.COMPLETED:
                await self._owner._execution.record_success(
                    job, final_message, record.run_id, record.address.session_id, target
                )
            else:
                await self._owner._execution.record_failure(
                    job, status, RuntimeError(f"Program task {status.value}"), target
                )
        remaining, bound, generation = (
            job.remaining_runs,
            job.same_session_id,
            job.same_session_generation,
        )
        claim, bind = job.pending_task_id, job.pending_task_bind
        if record is not None:
            if remaining is not None:
                job.remaining_runs = max(0, remaining - 1)
            if bind:
                job.same_session_id = record.address.session_id
                job.same_session_generation = record.generation_id
        job.pending_task_id, job.pending_task_bind = None, False

        def undo() -> None:
            job.pending_task_id, job.pending_task_bind = claim, bind
            job.remaining_runs, job.same_session_id, job.same_session_generation = (
                remaining,
                bound,
                generation,
            )

        warning = await settle_before_cancelling(self._owner._save_edit(undo))
        if job.remaining_runs == 0:
            await self._owner._execution._finalize_exhausted_job(job.id)
        return warning

    async def _submit(
        self, identity: str, body: dict[str, Any], *, request_id: str
    ) -> dict[str, Any]:
        allowed = {"prompt", "session_id", "run_overrides", "wait", "wait_timeout_seconds"}
        if set(body) - allowed:
            raise DirectInputError(
                "Unsupported request fields; send prompt, session_id, run_overrides, "
                "wait or wait_timeout_seconds"
            )
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise DirectInputError("prompt must be a non-empty string")
        supplied_session = body.get("session_id")
        if supplied_session is not None and (
            not isinstance(supplied_session, str) or not supplied_session
        ):
            raise DirectInputError("session_id must be a non-empty string")
        requested = body.get("run_overrides", {})
        input_overrides(requested)
        digest = hashlib.sha256(
            json.dumps(
                {k: v for k, v in body.items() if k not in {"wait", "wait_timeout_seconds"}},
                sort_keys=True,
                ensure_ascii=True,
            ).encode()
        ).hexdigest()
        job = self.get(identity)
        key = credential_key(job)
        input_id = f"{key}:{request_id}"
        prior = await self.chat.lookup_accessor_input(input_id, request_hash=digest)
        claimed = False
        if prior is None:
            try:
                pending = await self.reconcile(job)
            except CronStorageError as error:
                raise DirectInputUnavailableError(_CLAIM_UNAVAILABLE) from error
            if pending is not None:
                raise DirectInputUnavailableError(_CLAIM_UNAVAILABLE) from pending
            if job.status != "active" or job.remaining_runs == 0:
                raise DirectInputNotFoundError("Program automation is inactive")
            overrides = patch_run_overrides(job.run_overrides, requested) or AgentOverrides()
            overrides = replace(
                overrides,
                permission_rules=job.permission_rules,
                permission_ceiling=job.permission_ceiling,
            )
            with ssh_work_scope(job.ssh_target or False):
                target = supplied_session or await self._owner.session_for_run(job)
                generation = None
                if target is not None:
                    session = await self.sessions.get_async(
                        SessionAddress(job.project_id, job.agent_id, target)
                    )
                    if supplied_session or job.session_rule == "same":
                        source = await self.sessions.metadata_value_async(
                            session.address, "input_source_id"
                        )
                        if source != key:
                            if supplied_session:
                                raise DirectInputNotFoundError(
                                    "Session does not belong to this automation"
                                )
                            # An older or recovered binding can originate from a previous
                            # SSH authority. Its conversation never crosses credentials.
                            target = None
                    if target is not None:
                        generation = (
                            job.same_session_generation
                            if job.session_rule == "same" and supplied_session is None
                            else session.generation_id
                        )
                if await self.live_target(job, target) != job.ssh_target:
                    raise DirectInputError(
                        "The working directory changed. Update the automation before submitting."
                    )
                bind_session = (
                    supplied_session is None and job.session_rule == "same" and target is None
                )
                claimed = bind_session or job.remaining_runs is not None
                previous_attempt = job.last_attempt_at
                job.last_attempt_at = _utc_now_iso()
                if claimed:
                    job.pending_task_id, job.pending_task_bind = input_id, bind_session

                    def undo() -> None:
                        job.last_attempt_at = previous_attempt
                        job.pending_task_id, job.pending_task_bind = None, False

                    try:
                        pending = await self._owner._save_edit(undo)
                    except CronStorageError as error:
                        raise DirectInputUnavailableError(_CLAIM_UNAVAILABLE) from error
                    if pending is not None:
                        # No Chat receipt exists. Reconciliation will release this claim.
                        raise DirectInputUnavailableError(_CLAIM_UNAVAILABLE) from pending
                await self.chat.submit_accessor_input(
                    job.agent_id,
                    prompt,
                    input_id=input_id,
                    request_hash=digest,
                    project_id=job.project_id,
                    session_id=target,
                    new_session=target is None,
                    working_project_id=job.working_project_id,
                    run_overrides=overrides,
                    input_source_id=key,
                    expected_generation_id=generation,
                    automation_id=job.id,
                    schedule_scope=job.approval_scope(),
                    context_note=_task_input_note(job.name),
                )
        # From here on Chat owns the request. Even an unpublished settlement
        # leaves a durable claim for recovery and must not hide the receipt.
        warning: CronStorageError | None = None
        if prior is not None or claimed:
            try:
                warning = await self.reconcile(job)
            except CronStorageError as error:
                warning = error
        else:
            checkpoint = await self._owner._execution._save_jobs_after_fire(identity)
            if checkpoint is not Checkpoint.DURABLE:
                warning = CronDurabilityError()
        result = await self.result(identity, request_id, credential_key=key)
        if warning is not None:
            raise CronDurabilityError(identity, result=result) from warning
        return result

    async def budget_settled(self, job: CronJob) -> bool:
        pending, run_id, status = await self.sessions.program_task_progress_async(job.id)
        if self._owner._jobs.get(job.id) is not job or job.remaining_runs != 0:
            return False
        if pending:
            self._open_budgets.add(job.id)
            return False
        self._open_budgets.discard(job.id)
        # Chat commits a finish before calling its observer. Let the final
        # Run record its own outcome and alert baseline before closing the job.
        if run_id in self._unobserved_runs:
            return False
        if status is not None:
            same_run = job.last_run_id == run_id
            job.last_run_id = run_id
            job.last_outcome = (
                "success"
                if status == "completed"
                else "cancelled"
                if status == "cancelled"
                else "failed"
            )
            if status == "completed":
                job.last_error = None
            elif not same_run or not job.last_error:
                job.last_error = f"Program task {status}"
        return True

    def queue_changed(self, _address: SessionAddress) -> None:
        # A withdrawn queued request has no Run completion observer. Recheck only
        # exhausted budgets still waiting on Chat, including ones recovered at startup.
        if not self._open_budgets:
            return
        self._check_requested = True
        if self._queue_check is None or self._queue_check.done():
            self._queue_check = asyncio.create_task(self._check_open_budgets())

    async def _check_open_budgets(self) -> None:
        while self._check_requested:
            self._check_requested = False
            async with self._owner._edits:
                for job_id in tuple(self._open_budgets):
                    job = self._owner._jobs.get(job_id)
                    if not job or job.remaining_runs != 0 or job.status not in {"active", "paused"}:
                        self._open_budgets.discard(job_id)
                        continue
                    try:
                        await self._owner._execution._finalize_exhausted_job(job_id)
                    except (DatabaseError, CronStorageError) as error:
                        _LOGGER.warning("Deferred task completion (job=%s): %s", job_id, error)

    async def aclose(self) -> None:
        self._open_budgets.clear()
        if self._queue_check is not None:
            await self._queue_check

    def resume_started(self, job: CronJob, run: Run) -> None:
        # Startup can already have settled the budget from the interrupted
        # receipt. The admitted continuation still owns that fire and its alert.
        if job.remaining_runs == 0 and job.status in {"completed", "failed"}:
            job.status = "active"
            job.last_error = None
        self._unobserved_runs.add(run.id)

    async def settle_after_edit(self, job_id: str) -> None:
        # A reconfigured Automation cannot inherit the fire's result or alert.
        # Its accepted requests still own the exhausted budget.
        async with self._owner._edits:
            job = self._owner._jobs.get(job_id)
            if job is not None and job.schedule_type == "task" and job.remaining_runs == 0:
                await self._owner._execution._finalize_exhausted_job(job_id)

    def observe_outcome(self, run: Run, job: CronJob | None) -> None:
        self._unobserved_runs.discard(run.id)
        if job is not None and job.schedule_type == "task":
            # A different submission may have started since this Run did.
            job.last_run_id = run.id
            job.last_fired_at = run.created_at
            if run.auto_resume_of is not None:
                job.last_session_id = run.session_id

    def run_started(self, run: Run) -> None:
        if not run.schedule_id or not run.accessor_input_id:
            return
        job_id = run.schedule_id
        admitted = self._owner._jobs.get(job_id)
        target = delivery.DeliveryTarget.for_task(admitted, run.agent_id, run.project_id)
        decides_activity = delivery.completion_activity(lambda: self._owner._jobs.get(job_id))
        final_result: object | None = None

        def completion(status: RunStatus, result: object) -> bool:
            nonlocal final_result
            final_result = result
            return decides_activity(status, result)

        # Silent answers bypass the activity callback and deliver no content.
        run.completion_activity = completion
        run.notification_policy = lambda: (
            self._owner._jobs[job_id].notification_policy
            if job_id in self._owner._jobs
            else "muted"
        )

        self._unobserved_runs.add(run.id)

        async def finished(status: RunStatus) -> None:
            job = self._owner._jobs.get(job_id)
            self.observe_outcome(run, job)
            if job is None or job.schedule_type != "task":
                return
            if status == RunStatus.COMPLETED:
                await self._owner._execution.record_success(
                    job, final_result, run.id, run.session_id, target
                )
            else:
                await self._owner._execution.record_failure(
                    job, status, RuntimeError(f"Program task {status.value}"), target
                )

        run.add_completion_observer(finished)

    def _namespace(self, identity: str) -> str:
        return credential_key(self.get(identity))

    async def wait(
        self, identity: str, request_id: str, timeout: float, *, credential_key: str | None = None
    ) -> dict[str, Any]:
        key = credential_key or self._namespace(identity)
        record = await self.sessions.lookup_accessor_input_async(f"{key}:{request_id}")
        if record is None:
            raise DirectInputNotFoundError("Request not found")
        submission = await self.chat.lookup_accessor_input(
            record.input_id, request_hash=record.request_hash
        )
        if submission is not None:
            try:
                async with asyncio.timeout(timeout):
                    run = submission.run
                    if run is None and submission.queued_item is not None:
                        queued = submission.queued_item.future
                        await asyncio.wait((queued,))
                        if queued.cancelled():
                            return await self.result(identity, request_id, credential_key=key)
                        run = queued.result()
                    if run is not None:
                        await run.wait()
            except Exception as error:
                # Terminal failures are returned as durable status. A deadline
                # ends only the HTTP wait, never the accepted work.
                settled = await self.result(identity, request_id, credential_key=key)
                if settled["status"] not in {
                    "completed",
                    "failed",
                    "cancelled",
                    "interrupted",
                    "removed",
                    "unavailable",
                } and not isinstance(error, TimeoutError):
                    raise
        return await self.result(identity, request_id, credential_key=key)

    async def result(
        self, identity: str, request_id: str, *, credential_key: str | None = None
    ) -> dict[str, Any]:
        key = credential_key or self._namespace(identity)
        record = await self.sessions.lookup_accessor_input_async(f"{key}:{request_id}")
        if record is None:
            raise DirectInputNotFoundError("Request not found")
        status = record.run_status or record.state
        result: dict[str, Any] = {
            "request_id": request_id,
            "session_id": record.address.session_id,
            "run_id": record.run_id,
            "status": status,
            "status_url": f"{self._base_url}{INPUT_PATH}{identity}/requests/{request_id}",
        }
        if not record.live:
            result["status"] = "unavailable"
        elif record.run_id and status in {"completed", "failed", "cancelled", "interrupted"}:
            try:
                session = await self.sessions.get_async(record.address)
                if session.generation_id == record.generation_id:
                    answer = await session.load_run_result_async(run_id=record.run_id)
                    content = delivery.final_answer_text(answer.assistant if answer else None)
                    result["content"] = "" if delivery.is_silent(content) else content
                    return result
            except SessionNotFoundError:
                pass
            result["status"] = "unavailable"
        return result
