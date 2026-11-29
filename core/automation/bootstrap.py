"""Persistent startup-triggered Agent Runs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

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
from core.database import DatabaseError
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
    has_retained_id,
    json_document,
    json_list,
    json_object,
    validate_collection_root,
    validate_unique_ids,
    write_json_document,
)
from core.projects._ssh_repository import require_source_access
from core.runs import RunKind, RunStatus
from core.sessions import BOOTSTRAP_WORK_ID_PREFIX, BootstrapRunReceipt, SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.settings import is_valid_agent_id, is_valid_project_id
from core.utils.errors import VBotError
from core.utils.ids import is_safe_id, new_id
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.automation.automation import TriggerService
    from core.projects import AgentResolver
    from core.sessions import ChatSessionManager

BootstrapMode = Literal["once", "always"]
BootstrapStatus = Literal["active", "paused", "completed", "failed"]
BootstrapOutcome = Literal["success", "failed", "cancelled"]

BOOTSTRAP_MODES = frozenset(("once", "always"))
BOOTSTRAP_STATUSES = frozenset(("active", "paused", "completed", "failed"))
BOOTSTRAP_OUTCOMES = frozenset(("success", "failed", "cancelled"))
TERMINAL_BOOTSTRAP_STATUSES = frozenset(("completed",))
MAX_STORED_BOOTSTRAP_JOBS = 512
MAX_ACTIVE_BOOTSTRAP_JOBS = 64
MAX_CONCURRENT_BOOTSTRAP_RUNS = 4
_LAST_ERROR_MAX_CHARS = 500
_MUTABLE_FIELDS = frozenset(("agent_id", "project_id", "name", "prompt", "mode", "session_id"))
_JOB_FIELDS = _MUTABLE_FIELDS | {
    "ssh_target",
    "id",
    "status",
    "created_at",
    "armed_after_startup_id",
    "last_started_startup_id",
    "last_started_at",
    "last_completed_at",
    "last_run_id",
    "last_work_id",
    "last_session_id",
    "last_outcome",
    "last_error",
}

BOOTSTRAP_JOBS_FORMAT_VERSION = 1
BOOTSTRAP_JOB_SHAPE = json_object(
    _JOB_FIELDS, {"ssh_target": json_object({"host", "path", "platform"})}
)
BOOTSTRAP_JOBS_SHAPE = json_document(
    {"jobs"}, {"jobs": json_list(BOOTSTRAP_JOB_SHAPE, key="id", retains_rejected=True)}
)

_LOGGER = get_logger("automation.bootstrap")
# Who caused a mutation when the caller does not say (direct in-process callers).
_DEFAULT_ACTOR = "internal"


class BootstrapServiceError(VBotError):
    """Base class for expected Bootstrap service failures."""


class BootstrapJobNotFoundError(BootstrapServiceError):
    """Raised when a Bootstrap id is unknown."""


class BootstrapJobValidationError(BootstrapServiceError):
    """Raised when a Bootstrap definition is invalid."""


class BootstrapStorageError(BootstrapServiceError):
    """Raised when Bootstrap persistence is unreadable or unwritable."""


@dataclass(slots=True)
class BootstrapJob:
    """One persisted startup-triggered Run definition and its health state."""

    id: str
    agent_id: str
    project_id: str | None
    name: str
    prompt: str
    mode: BootstrapMode
    session_id: str | None
    status: BootstrapStatus
    created_at: str
    armed_after_startup_id: str
    last_started_startup_id: str | None = None
    last_started_at: str | None = None
    last_completed_at: str | None = None
    last_run_id: str | None = None
    last_work_id: str | None = None
    last_session_id: str | None = None
    last_outcome: BootstrapOutcome | None = None
    last_error: str | None = None
    ssh_target: SshDirectory | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "project_id": self.project_id,
            "name": self.name,
            "prompt": self.prompt,
            "mode": self.mode,
            "session_id": self.session_id,
            "status": self.status,
            "created_at": self.created_at,
            "armed_after_startup_id": self.armed_after_startup_id,
            "last_started_startup_id": self.last_started_startup_id,
            "last_started_at": self.last_started_at,
            "last_completed_at": self.last_completed_at,
            "last_run_id": self.last_run_id,
            "last_session_id": self.last_session_id,
            "last_outcome": self.last_outcome,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BootstrapJob:
        return cls(
            id=str(payload["id"]),
            agent_id=str(payload["agent_id"]),
            project_id=payload.get("project_id"),
            name=str(payload["name"]),
            prompt=str(payload["prompt"]),
            mode=cast("BootstrapMode", payload["mode"]),
            session_id=payload.get("session_id"),
            status=cast("BootstrapStatus", payload.get("status") or "active"),
            created_at=str(payload["created_at"]),
            armed_after_startup_id=str(payload["armed_after_startup_id"]),
            last_started_startup_id=payload.get("last_started_startup_id"),
            last_started_at=payload.get("last_started_at"),
            last_completed_at=payload.get("last_completed_at"),
            last_run_id=payload.get("last_run_id"),
            last_work_id=payload.get("last_work_id"),
            last_session_id=payload.get("last_session_id"),
            last_outcome=payload.get("last_outcome"),
            last_error=payload.get("last_error"),
            ssh_target=SshDirectory.from_dict(payload["ssh_target"])
            if payload.get("ssh_target") is not None
            else None,
        )


def validate_bootstrap_jobs_file(jobs_path: str | Path) -> JsonValidationReport:
    """Validate persisted ``bootstrap/jobs.json`` without consuming it."""
    return validate_json_file(jobs_path, validate_bootstrap_jobs_data, missing_ok=True)


def validate_bootstrap_jobs_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``bootstrap/jobs.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    entries = _validate_root(diagnostics, data)
    for index, item in enumerate(entries or []):
        _validate_job_data(diagnostics, f"$.jobs[{index}]", item)
    validate_unique_ids(diagnostics, entries or [], "$.jobs")
    return diagnostics


def _validate_root(diagnostics: list[JsonDiagnostic], data: Any) -> list[Any] | None:
    return validate_collection_root(
        diagnostics,
        data,
        version=BOOTSTRAP_JOBS_FORMAT_VERSION,
        shape=BOOTSTRAP_JOBS_SHAPE,
        collection="jobs",
        label="Bootstrap jobs field",
    )


def _root_diagnostics(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    _validate_root(diagnostics, data)
    return diagnostics


# A Bootstrap job file keeps invalid entries verbatim, so only an unreadable
# document root refuses a write.
BOOTSTRAP_JOBS_FORMAT = JsonDocumentFormat(
    name="Bootstrap jobs",
    version=BOOTSTRAP_JOBS_FORMAT_VERSION,
    shape=BOOTSTRAP_JOBS_SHAPE,
    validate=_root_diagnostics,
    sort_keys=True,
)


def _validate_job_data(diagnostics: list[JsonDiagnostic], path: str, item: Any) -> None:
    if not isinstance(item, dict):
        add_error(diagnostics, path, "Expected a JSON object")
        return
    warn_unknown_keys(diagnostics, path, item, BOOTSTRAP_JOB_SHAPE.fields, "Bootstrap job field")
    if item.get("ssh_target") is not None:
        try:
            SshDirectory.from_dict(item["ssh_target"])
        except ValueError as error:
            add_error(diagnostics, f"{path}.ssh_target", str(error))
    for field in ("id", "agent_id", "name", "prompt", "created_at", "armed_after_startup_id"):
        validate_non_empty_string(diagnostics, f"{path}.{field}", item.get(field), required=True)
    agent_id = item.get("agent_id")
    if isinstance(agent_id, str) and agent_id and not is_valid_agent_id(agent_id):
        add_error(diagnostics, f"{path}.agent_id", "must be a valid Agent id")
    project_id = item.get("project_id")
    if isinstance(project_id, str) and project_id and not is_valid_project_id(project_id):
        add_error(diagnostics, f"{path}.project_id", "must be a valid Project id")
    validate_allowed_string(diagnostics, f"{path}.mode", item.get("mode"), BOOTSTRAP_MODES)
    validate_optional_allowed_string(
        diagnostics, f"{path}.status", item.get("status"), BOOTSTRAP_STATUSES
    )
    validate_optional_allowed_string(
        diagnostics, f"{path}.last_outcome", item.get("last_outcome"), BOOTSTRAP_OUTCOMES
    )
    work_id = item.get("last_work_id")
    if work_id is not None and (
        not isinstance(work_id, str)
        or not is_safe_id(work_id)
        or not work_id.startswith(f"{BOOTSTRAP_WORK_ID_PREFIX}_")
    ):
        add_error(diagnostics, f"{path}.last_work_id", "Invalid Bootstrap work id")
    for field in (
        "project_id",
        "session_id",
        "last_started_startup_id",
        "last_started_at",
        "last_completed_at",
        "last_run_id",
        "last_session_id",
        "last_error",
    ):
        validate_optional_string(diagnostics, f"{path}.{field}", item.get(field))


def _load_payload(path: Path) -> list[Any]:
    """Load the job entries without letting one bad job reject its siblings."""
    try:
        data = load_validated_json_file(path, _root_diagnostics, missing_ok=True)
    except JsonConfigValidationError as error:
        raise BootstrapStorageError(str(error)) from error
    return [] if data is None else list(cast("dict[str, list[Any]]", data)["jobs"])


class BootstrapService:
    """Manage Bootstrap CRUD and start eligible jobs once the server is ready."""

    def __init__(
        self,
        trigger_service: TriggerService,
        data_root: str | Path,
        *,
        startup_id: str,
        agent_resolver: AgentResolver | None = None,
        sessions: ChatSessionManager | None = None,
    ) -> None:
        self._trigger_service = trigger_service
        self._agent_resolver = agent_resolver
        self._sessions = sessions
        self._startup_id = startup_id
        self._jobs_path = Path(data_root).expanduser() / "bootstrap" / "jobs.json"
        self._jobs: dict[str, BootstrapJob] = {}
        self._invalid_entries: list[Any] = []
        self._storage_load_error: BootstrapStorageError | None = None
        self._loaded = False
        self._activation_task: asyncio.Task[None] | None = None
        self._running_job_ids: set[str] = set()
        self._active_runs: dict[str, Any] = {}
        self._changed_callbacks: set[Callable[[], None]] = set()

    @property
    def startup_id(self) -> str:
        return self._startup_id

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to committed job and Run-state changes; return an idempotent unsubscribe."""
        self._changed_callbacks.add(callback)

        def unsubscribe() -> None:
            self._changed_callbacks.discard(callback)

        return unsubscribe

    def create_job(
        self,
        *,
        agent_id: str,
        prompt: str,
        mode: BootstrapMode,
        name: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        actor: str = _DEFAULT_ACTOR,
    ) -> BootstrapJob:
        self._ensure_loaded()
        if len(self._jobs) >= MAX_STORED_BOOTSTRAP_JOBS:
            raise BootstrapJobValidationError(
                f"Bootstrap stores at most {MAX_STORED_BOOTSTRAP_JOBS} jobs; delete history first"
            )
        job = BootstrapJob(
            id=new_id(
                "boot",
                claim=lambda candidate: (
                    candidate not in self._jobs
                    and not has_retained_id(self._invalid_entries, candidate)
                ),
            ),
            agent_id=agent_id,
            project_id=project_id,
            name=name if name is not None else _derive_name(prompt),
            prompt=prompt,
            mode=mode,
            session_id=session_id,
            status="active",
            created_at=_utc_now_iso(),
            armed_after_startup_id=self._startup_id,
        )
        job.ssh_target = self._ssh_target(job)
        self._validate_job(job)
        self._validate_capacity(job)
        self._jobs[job.id] = job
        try:
            self._save()
        except Exception:
            self._jobs.pop(job.id, None)
            raise
        _LOGGER.info(
            "Bootstrap job created (job=%s agent=%s mode=%s actor=%s)",
            job.id,
            _agent_fields(job),
            job.mode,
            actor,
        )
        return replace(job)

    def list_jobs(self) -> list[BootstrapJob]:
        self._ensure_loaded(allow_degraded=True)
        return [
            replace(job) for job in sorted(self._jobs.values(), key=lambda item: item.created_at)
        ]

    def get_job(self, job_id: str) -> BootstrapJob:
        self._ensure_loaded()
        job = self._jobs.get(job_id)
        if job is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        return replace(job)

    def update_job(
        self, job_id: str, *, actor: str = _DEFAULT_ACTOR, **fields: Any
    ) -> BootstrapJob:
        self._ensure_loaded()
        current = self._jobs.get(job_id)
        if current is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        unknown = sorted(set(fields) - _MUTABLE_FIELDS)
        if unknown:
            raise BootstrapJobValidationError(f"Unsupported Bootstrap fields: {', '.join(unknown)}")
        if current.status == "completed":
            raise BootstrapJobValidationError("Completed Bootstrap jobs are immutable history")
        self._require_not_running(job_id)
        candidate = replace(current)
        for field, value in fields.items():
            setattr(candidate, field, value)
        if current.ssh_target is not None:
            require_source_access(current.ssh_target)
        candidate.ssh_target = self._ssh_target(candidate)
        changed = sorted(
            field for field in fields if getattr(current, field) != getattr(candidate, field)
        )
        if not changed and candidate.ssh_target == current.ssh_target:
            return replace(current)
        candidate.status = "active"
        candidate.armed_after_startup_id = self._startup_id
        candidate.last_started_startup_id = None
        candidate.last_run_id = None
        candidate.last_work_id = None
        candidate.last_session_id = None
        candidate.last_error = None
        self._validate_job(candidate)
        self._validate_capacity(candidate, replacing_id=job_id)
        self._jobs[job_id] = candidate
        try:
            self._save()
        except Exception:
            self._jobs[job_id] = current
            raise
        _LOGGER.info(
            "Bootstrap job updated (job=%s agent=%s fields=%s status=%s actor=%s)",
            job_id,
            _agent_fields(candidate),
            ",".join(changed),
            candidate.status,
            actor,
        )
        return replace(candidate)

    def retarget_agent(self, job_id: str, agent_id: str) -> BootstrapJob:
        """Point a job at another Agent id without arming it again.

        For a coordinated Agent rename, which moves the job's Sessions to the same
        id: status, arming and the last Run's reconciliation references stay as they
        were, so a paused job stays paused and a failed one keeps its error. Unlike
        ``update_job``, this is not an edit of what the job runs.
        """
        self._ensure_loaded()
        current = self._jobs.get(job_id)
        if current is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        if current.status == "completed":
            raise BootstrapJobValidationError("Completed Bootstrap jobs are immutable history")
        self._require_not_running(job_id)
        if current.agent_id == agent_id:
            return replace(current)
        candidate = replace(current, agent_id=agent_id)
        self._validate_job(candidate)
        self._replace_and_save(current, candidate)
        # One step of an Agent rename, which logs its own summary line.
        _LOGGER.debug(
            "Bootstrap job retargeted (job=%s agent=%s new_agent=%s)",
            job_id,
            current.agent_id,
            agent_id,
        )
        return replace(candidate)

    def rename_prompt_skill(
        self, job_id: str, prompt: str, *, actor: str = _DEFAULT_ACTOR
    ) -> BootstrapJob:
        """Replace a job's prompt whose Skill triggers now name another Skill.

        For a Skill merged into another one: the job runs the same work under the
        new name, so, unlike ``update_job``, status and arming stay as they were and
        a job that already ran this startup does not run again.
        """
        self._ensure_loaded()
        current = self._jobs.get(job_id)
        if current is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        if current.status == "completed":
            raise BootstrapJobValidationError("Completed Bootstrap jobs are immutable history")
        self._require_not_running(job_id)
        if current.prompt == prompt:
            return replace(current)
        candidate = replace(current, prompt=prompt)
        self._validate_job(candidate, validate_references=False)
        self._replace_and_save(current, candidate)
        _LOGGER.info(
            "Bootstrap job prompt renamed a Skill (job=%s agent=%s actor=%s)",
            job_id,
            _agent_fields(candidate),
            actor,
        )
        return replace(candidate)

    def delete_job(self, job_id: str, *, actor: str = _DEFAULT_ACTOR) -> None:
        self._ensure_loaded()
        self._require_not_running(job_id)
        if job_id in self._jobs and has_retained_id(self._invalid_entries, job_id):
            raise BootstrapStorageError(
                f"Bootstrap job {job_id} has a duplicate ID in {self._jobs_path}. "
                "Repair the duplicate before deleting the job."
            )
        removed = self._jobs.pop(job_id, None)
        if removed is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        try:
            self._save()
        except Exception:
            self._jobs[job_id] = removed
            raise
        _LOGGER.info(
            "Bootstrap job deleted (job=%s agent=%s actor=%s)",
            job_id,
            _agent_fields(removed),
            actor,
        )

    def enable_job(self, job_id: str, *, actor: str = _DEFAULT_ACTOR) -> BootstrapJob:
        self._ensure_loaded()
        current = self._jobs.get(job_id)
        if current is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        if current.status == "completed":
            raise BootstrapJobValidationError("Completed Bootstrap jobs cannot be re-enabled")
        self._require_not_running(job_id)
        candidate = replace(
            current,
            status="active",
            ssh_target=self._ssh_target(current),
            armed_after_startup_id=self._startup_id,
            last_started_startup_id=None,
            last_run_id=None,
            last_work_id=None,
            last_session_id=None,
            last_error=None,
        )
        if current.ssh_target is not None:
            require_source_access(current.ssh_target)
        if candidate == current:
            return replace(current)
        self._validate_capacity(candidate, replacing_id=job_id)
        self._replace_and_save(current, candidate)
        _LOGGER.info(
            "Bootstrap job enabled (job=%s agent=%s actor=%s)",
            job_id,
            _agent_fields(candidate),
            actor,
        )
        return replace(candidate)

    def disable_job(self, job_id: str, *, actor: str = _DEFAULT_ACTOR) -> BootstrapJob:
        self._ensure_loaded()
        current = self._jobs.get(job_id)
        if current is None:
            raise BootstrapJobNotFoundError(f"Bootstrap job not found: {job_id}")
        if current.status == "completed":
            raise BootstrapJobValidationError("Completed Bootstrap jobs cannot be paused")
        self._require_not_running(job_id)
        if current.status == "paused":
            return replace(current)
        candidate = replace(current, status="paused")
        self._replace_and_save(current, candidate)
        _LOGGER.info(
            "Bootstrap job disabled (job=%s agent=%s actor=%s)",
            job_id,
            _agent_fields(candidate),
            actor,
        )
        return replace(candidate)

    def activate(self) -> None:
        """Start eligible jobs in the background; idempotent per Runtime startup."""
        if self._activation_task is not None and not self._activation_task.done():
            return
        self._ensure_loaded(allow_degraded=True)
        if self._storage_load_error is not None:
            return
        self._activation_task = asyncio.create_task(
            self._activate_jobs(), name=f"bootstrap-activation:{self._startup_id}"
        )
        self._activation_task.add_done_callback(self._log_activation_failure)

    def stop(self) -> None:
        for run in tuple(self._active_runs.values()):
            request_cancel = getattr(run, "request_cancel", None)
            if callable(request_cancel):
                request_cancel(reason="shutdown", initiator="shutdown")
        if self._activation_task is not None and not self._activation_task.done():
            self._activation_task.cancel()

    async def aclose(self) -> None:
        task = self._activation_task
        self.stop()
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
        self._activation_task = None

    async def wait_until_idle(self) -> None:
        task = self._activation_task
        if task is not None:
            await asyncio.shield(task)

    async def _activate_jobs(self) -> None:
        held_jobs = await self._reconcile_once_jobs()
        eligible = [
            job for job in self._jobs.values() if job.id not in held_jobs and self._eligible(job)
        ]
        groups: dict[tuple[str, ...], list[str]] = {}
        for job in sorted(eligible, key=lambda item: item.created_at):
            key = (
                (
                    (job.project_id or ""),
                    job.agent_id,
                    job.session_id,
                )
                if job.session_id is not None
                else (job.id,)
            )
            groups.setdefault(cast("tuple[str, ...]", key), []).append(job.id)
        slots = asyncio.Semaphore(MAX_CONCURRENT_BOOTSTRAP_RUNS)

        async def run_group(job_ids: list[str]) -> None:
            async with slots:
                for job_id in job_ids:
                    try:
                        await self._run_job(job_id)
                    except Exception:
                        _LOGGER.exception(
                            "Bootstrap execution failed unexpectedly (job=%s)", job_id
                        )

        await asyncio.gather(
            *(
                asyncio.create_task(run_group(ids), name=f"bootstrap-group:{ids[0]}")
                for ids in groups.values()
            )
        )

    def _eligible(self, job: BootstrapJob) -> bool:
        return bool(
            job.status == "active"
            and job.armed_after_startup_id != self._startup_id
            and job.last_started_startup_id != self._startup_id
        )

    async def _run_job(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or not self._eligible(job):
            return
        self._running_job_ids.add(job_id)
        try:
            try:
                job.last_started_startup_id = self._startup_id
                job.last_started_at = _utc_now_iso()
                job.last_error = None
                if job.mode == "once":
                    job.last_work_id = new_id(BOOTSTRAP_WORK_ID_PREFIX)
                    job.last_run_id = None
                    job.last_session_id = None
                self._save()
                with ssh_work_scope(job.ssh_target or False):
                    if self._ssh_target(job) != job.ssh_target:
                        raise BootstrapJobValidationError(
                            "The working directory changed. Update or enable this Bootstrap job."
                        )
                    self._validate_references(job)
                    run = await self._trigger_service.trigger_run(
                        job.agent_id,
                        job.prompt,
                        session_id=job.session_id,
                        internal=True,
                        project_id=job.project_id,
                        run_kind=RunKind.SYSTEM,
                        work_id=job.last_work_id,
                        contributes_to_agent_activity=False,
                    )
            except Exception as error:
                self._record_terminal(job_id, "failed", error)
                return
            self._active_runs[job_id] = run
            latest = self._jobs.get(job_id)
            if latest is None:
                return
            latest.last_run_id = run.id
            latest.last_session_id = run.session_id
            try:
                self._save()
            except BootstrapStorageError:
                # The Run is already admitted. Keep its slot and save the
                # references together with the actual outcome when it settles.
                _LOGGER.warning("Bootstrap Run references could not be saved (job=%s)", job_id)
            try:
                await run.wait()
            except Exception as error:
                outcome: BootstrapOutcome = (
                    "cancelled" if run.status == RunStatus.CANCELLED else "failed"
                )
                self._record_terminal(job_id, outcome, error)
            else:
                self._record_terminal(job_id, "success", None)
        finally:
            self._active_runs.pop(job_id, None)
            self._running_job_ids.discard(job_id)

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

    def _record_terminal(
        self, job_id: str, outcome: BootstrapOutcome, error: BaseException | None
    ) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        job.last_completed_at = _utc_now_iso()
        job.last_outcome = outcome
        job.last_error = _bounded_error(error)
        if job.mode == "once":
            job.status = "completed" if outcome == "success" else "failed"
        try:
            self._save()
        except BootstrapStorageError:
            self._save()
        failed = outcome == "failed" or job.status == "failed"
        _LOGGER.log(
            logging.WARNING if failed else logging.INFO,
            "Bootstrap finished (job=%s outcome=%s status=%s)",
            job.id,
            outcome,
            job.status,
        )

    async def _reconcile_once_jobs(self) -> set[str]:
        held_jobs: set[str] = set()
        sessions = self._sessions
        if sessions is None:
            return held_jobs
        changed = False
        for job in tuple(self._jobs.values()):
            if (
                job.mode != "once"
                or job.status != "active"
                or not (job.last_started_startup_id or job.last_work_id or job.last_run_id)
            ):
                continue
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
                held_jobs.add(job.id)
                continue
            if self._jobs.get(job.id) is not job:
                # A user edit during the lookup has replaced the claim.
                held_jobs.add(job.id)
                continue
            if receipt is None and job.last_work_id is not None:
                # Admission and its receipt commit together. An absent receipt
                # proves that the claim never reached Run admission.
                continue
            if receipt is None or receipt.status == "running":
                job.status = "failed"
                job.last_outcome = None
                job.last_error = (
                    "Previous Bootstrap attempt has no verified outcome. "
                    "Enable the job to run it again."
                )
                changed = True
                continue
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
            changed = True
        if changed:
            self._save()
        return held_jobs

    @staticmethod
    def _previous_once_run(
        sessions: ChatSessionManager, job: BootstrapJob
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

    def _replace_and_save(self, current: BootstrapJob, candidate: BootstrapJob) -> None:
        self._jobs[current.id] = candidate
        try:
            self._save()
        except Exception:
            self._jobs[current.id] = current
            raise

    def _require_not_running(self, job_id: str) -> None:
        if job_id in self._running_job_ids:
            raise BootstrapJobValidationError(
                f"Bootstrap job is currently running and cannot be changed: {job_id}"
            )

    def _ensure_loaded(self, *, allow_degraded: bool = False) -> None:
        if not self._loaded:
            try:
                self._jobs = self._load()
                self._storage_load_error = None
            except BootstrapStorageError as error:
                self._jobs = {}
                self._invalid_entries = []
                self._storage_load_error = error
                _LOGGER.error("Bootstrap disabled because storage is invalid: %s", error)
            self._loaded = True
        if self._storage_load_error is not None and not allow_degraded:
            raise self._storage_load_error

    def _load(self) -> dict[str, BootstrapJob]:
        try:
            self._jobs_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise BootstrapStorageError(
                f"Cannot access {self._jobs_path.parent}: {error}"
            ) from error
        raw = _load_payload(self._jobs_path)
        jobs: dict[str, BootstrapJob] = {}
        self._invalid_entries = []
        for index, item in enumerate(raw):
            diagnostics: list[JsonDiagnostic] = []
            _validate_job_data(diagnostics, f"$.jobs[{index}]", item)
            errors = [item for item in diagnostics if item.severity == "error"]
            if errors or not isinstance(item, dict):
                self._invalid_entries.append(item)
                _LOGGER.warning("Skipping invalid Bootstrap job at $.jobs[%d]", index)
                continue
            try:
                job = BootstrapJob.from_dict(item)
                self._validate_job(job, validate_references=False)
            except (BootstrapJobValidationError, TypeError, ValueError) as error:
                self._invalid_entries.append(item)
                _LOGGER.warning("Skipping invalid Bootstrap job at $.jobs[%d]: %s", index, error)
                continue
            if job.id in jobs:
                self._invalid_entries.append(item)
                _LOGGER.warning(
                    "Skipping duplicate Bootstrap job id at $.jobs[%d]: %s", index, job.id
                )
                continue
            jobs[job.id] = job
        return jobs

    def _save(self) -> None:
        """Write the jobs, invalid entries verbatim, and unknown fields back.

        A file that no longer loads is never overwritten.
        """
        jobs = [
            dict(
                job.to_dict(),
                last_work_id=job.last_work_id,
                ssh_target=job.ssh_target.identity_dict() if job.ssh_target else None,
            )
            for job in sorted(self._jobs.values(), key=lambda item: item.created_at)
        ] + list(self._invalid_entries)
        try:
            write_json_document(self._jobs_path, {"jobs": jobs}, BOOTSTRAP_JOBS_FORMAT)
        except JsonDocumentWriteError as error:
            raise BootstrapStorageError(str(error)) from error
        except OSError as error:
            raise BootstrapStorageError(f"Cannot write {self._jobs_path}: {error}") from error
        for callback in tuple(self._changed_callbacks):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Bootstrap change callback failed")

    def _validate_job(self, job: BootstrapJob, *, validate_references: bool = True) -> None:
        if not is_valid_agent_id(job.agent_id):
            raise BootstrapJobValidationError("agent_id is invalid")
        if job.project_id is not None and not is_valid_project_id(job.project_id):
            raise BootstrapJobValidationError("project_id is invalid")
        if not job.name.strip():
            raise BootstrapJobValidationError("name must be non-empty")
        if not job.prompt.strip():
            raise BootstrapJobValidationError("prompt must be non-empty")
        if job.mode not in BOOTSTRAP_MODES:
            raise BootstrapJobValidationError("mode must be once or always")
        if job.status not in BOOTSTRAP_STATUSES:
            raise BootstrapJobValidationError("status is invalid")
        if job.session_id is not None and not job.session_id.strip():
            raise BootstrapJobValidationError("session_id must be non-empty")
        if validate_references:
            self._validate_references(job)

    def _ssh_target(self, job: BootstrapJob) -> SshDirectory | None:
        if self._agent_resolver is None:
            return None
        return self._agent_resolver.run_target_ssh_directory(
            job.project_id, job.agent_id, session_id=job.session_id
        )

    def _validate_references(self, job: BootstrapJob) -> None:
        if self._agent_resolver is not None:
            self._agent_resolver.resolve_agent(job.project_id, job.agent_id)
        if job.session_id is not None and self._sessions is not None:
            self._sessions.get(
                SessionAddress(
                    project_id=job.project_id, agent_id=job.agent_id, session_id=job.session_id
                )
            )

    def _validate_capacity(
        self, candidate: BootstrapJob, *, replacing_id: str | None = None
    ) -> None:
        active = sum(
            1 for job in self._jobs.values() if job.id != replacing_id and job.status == "active"
        )
        if candidate.status == "active" and active >= MAX_ACTIVE_BOOTSTRAP_JOBS:
            raise BootstrapJobValidationError(
                f"Bootstrap supports at most {MAX_ACTIVE_BOOTSTRAP_JOBS} active jobs"
            )


def _agent_fields(job: BootstrapJob) -> str:
    """The job's Agent id for a log line, followed by its Project when it has one."""
    return f"{job.agent_id} project={job.project_id}" if job.project_id else job.agent_id


def _derive_name(prompt: str) -> str:
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "Bootstrap")
    return first_line[:80]


def _bounded_error(error: BaseException | None) -> str | None:
    if error is None:
        return None
    message = str(error).strip() or type(error).__name__
    return message[:_LAST_ERROR_MAX_CHARS]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
