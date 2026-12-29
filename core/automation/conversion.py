"""Offline conversion of the three Generation 1 automation catalogs into one.

Publish the complete catalog before retiring either source. A restart after publication
recognizes the exact imported records before removing a remaining source.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from core.config_validation import decode_json_document, decode_json_document_for_update
from core.json_documents import document_change
from core.utils.atomic import atomic_write_text, sync_directory
from core.utils.file_status import exists_strict, is_link_status, stat_or_none
from core.utils.ids import is_safe_id

if TYPE_CHECKING:
    from core.sessions import SessionAddress, SessionWorkingProject


class _SessionBindings(Protocol):
    def working_project(self, address: SessionAddress) -> SessionWorkingProject: ...


_ADDED_FIELDS = {
    "same_session_id",
    "same_session_generation",
    "pending_task_id",
    "pending_task_bind",
    "credential_owner",
    "armed_after_startup_id",
    "startup_mode",
    "last_started_startup_id",
    "last_started_at",
    "last_work_id",
    "last_session_id",
    "system_owned",
    "session_rule",
    "ssh_target",
}
CATALOG = "cron/jobs.json"
SOURCES = {"automation/inputs.json": "inputs", "bootstrap/jobs.json": "jobs"}
CONVERSION_HINT = "Run vbot data-store convert --yes to convert the automation catalog."


def _guard_path(root: Path, relative: str) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        status = stat_or_none(path, follow_symlinks=False)
        if status is not None and is_link_status(status):
            raise ValueError(f"Linked automation conversion path: {path}")
    return path


def _bind_scheduled_targets(
    data_dir: Path, rows: list[Any], sessions: _SessionBindings | None
) -> None:
    """Freeze the directory the v1 Project/Session selection currently resolves to."""
    from core.automation._cron_jobs import CronJob, validate_cron_jobs_data
    from core.projects import ProjectNotFoundError, ProjectStore
    from core.sessions import SessionAddress, SessionNotFoundError
    from core.settings import is_valid_agent_id, is_valid_project_id

    projects = ProjectStore(data_dir)
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (set(row) & _ADDED_FIELDS) or row.get("schedule_type") in ("task", "startup"):
            raise ValueError(f"Existing job {row.get('id')} contains fields reserved by format 2")
        if (
            row.get("owner")
            or row.get("status") in ("completed", "missed")
            or not isinstance(row.get("agent_id"), str)
            or not is_valid_agent_id(row["agent_id"])
        ):
            continue
        # A legacy catalog can contain rejected rows. Keep them unchanged for
        # diagnostics rather than trying to resolve or bind them during conversion.
        if any(
            item.severity == "error"
            for item in validate_cron_jobs_data({"format_version": 2, "jobs": [row]})
        ):
            continue
        project = row.get("project_id")
        directory = None
        if row.get("session_id"):
            if sessions is None:
                continue
            try:
                binding = sessions.working_project(
                    SessionAddress(project, row["agent_id"], row["session_id"])
                )
            except SessionNotFoundError:
                continue
            if binding.archived:
                continue
            project, directory = binding.project_id, binding.ssh_directory
        elif project is None:
            if "working_project_id" in row:
                project = row["working_project_id"]
            else:
                agent = _guard_path(data_dir, f"agents/{row['agent_id']}/agent.json")
                if exists_strict(agent):
                    project = _read(agent).get("root_project_id")
        if isinstance(project, str) and is_valid_project_id(project):
            _guard_path(data_dir, f"projects/{project}/project.json")
            try:
                _, directory = projects.repository_binding(project)
            except ProjectNotFoundError:
                continue
        if directory is not None:
            job = CronJob.from_dict(row)
            approved = job.operator_approved
            job.ssh_target = directory
            row["ssh_target"] = directory.identity_dict()
            if approved:
                row["operator_approval"] = job.approval_scope()


def _read(path: Path, *, for_update: bool = False) -> dict[str, Any]:
    decode = decode_json_document_for_update if for_update else decode_json_document
    try:
        value = decode(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(value, dict) or type(value.get("format_version")) is not int:
        raise ValueError(f"{path}: invalid configuration document")
    return value


def has_legacy_sources(data_dir: Path) -> bool:
    """Check the same source paths at runtime and before offline conversion."""
    return any(exists_strict(_guard_path(data_dir, relative)) for relative in SOURCES)


def pending_automation_documents(data_dir: Path) -> bool:
    if has_legacy_sources(data_dir):
        return True
    path = _guard_path(data_dir, CATALOG)
    return exists_strict(path) and _read(path)["format_version"] == 1


def _legacy_update_continuation(row: dict[str, Any]) -> bool:
    # Runtime retires update receipts after seven days. Older Bootstrap jobs have no
    # owner field, but private application.update_continuation always wrote this exact
    # name/prompt pair, with the same operation id and a pinned, one-shot target.
    from core.tools.update_handoff import UPDATE_CONTINUATION_PROMPT

    name = row.get("name")
    if not isinstance(name, str) or not name.startswith("Update continuation "):
        return False
    operation = name.removeprefix("Update continuation ")
    if (
        not row.get("session_id")
        or row.get("mode") != "once"
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", operation)
    ):
        return False
    prior_prompt = (
        "A vBot update was requested from this Session. Inspect its saved result with "
        "vbot update status {operation_id}. If it is still pending, wait for its terminal status. "
        "Report the verified outcome, then continue the original task when appropriate. Do not "
        "repeat the update or replay earlier Tool actions."
    )
    return any(
        row.get("prompt") == template.format(operation_id=operation)
        for template in (UPDATE_CONTINUATION_PROMPT, prior_prompt)
    )


def _converted_row(
    row: Any, *, tasks: bool, created_at: str, hidden_ids: set[str]
) -> dict[str, Any]:
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not is_safe_id(row["id"]):
        raise ValueError("Cannot convert an automation without a valid id")
    from core.automation._cron_jobs import CRON_JOB_SHAPE

    supported = {"id", "name", "agent_id", "project_id", "ssh_target"}
    if tasks:
        supported |= {"working_project_id", "enabled", "run_overrides"}
    else:
        supported |= {
            "prompt",
            "mode",
            "session_id",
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
    conflicts = set(row).intersection(CRON_JOB_SHAPE.fields) - supported
    if conflicts:
        raise ValueError(f"{row['id']}: conflicting configuration field {min(conflicts)}")
    result = dict(row)
    if tasks:
        enabled = result.pop("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{row['id']}: invalid enabled flag")
        result.update(
            schedule_type="task",
            status="active" if enabled else "paused",
            credential_owner="task",
            created_at=created_at,
        )
        result.setdefault("working_project_id", None)
    else:
        result.update(schedule_type="startup", startup_mode=result.pop("mode", None))
        if row["id"] in hidden_ids or _legacy_update_continuation(row):
            result["system_owned"] = True
        if result.get("last_started_at"):
            result["last_fired_at"] = result["last_started_at"]
    return result


def _system_jobs(data_dir: Path) -> set[str]:
    from core.tools.update_handoff import CONTINUATION_DIRECTORY

    directory = _guard_path(data_dir, CONTINUATION_DIRECTORY.as_posix())
    if not exists_strict(directory):
        return set()
    ids: set[str] = set()
    for path in directory.iterdir():
        if path.suffix != ".json":
            continue
        _guard_path(directory, path.name)
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(receipt, dict)
            and receipt.get("schema") == 1
            and receipt.get("operation_id") == path.stem
            and isinstance(receipt.get("bootstrap_job_id"), str)
        ):
            ids.add(receipt["bootstrap_job_id"])
    return ids


def _same_record(left: Any, right: Any) -> bool:
    """Match persisted types even in opaque nested fields (True == 1 in Python)."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def convert_automation_documents(
    data_dir: Path, *, sessions: _SessionBindings | None = None
) -> bool:
    from core.automation._cron_jobs import CronJob, normalize_job_fields, validate_cron_jobs_data

    if not pending_automation_documents(data_dir):
        return False
    path = _guard_path(data_dir, CATALOG)
    catalog = (
        _read(path, for_update=True) if exists_strict(path) else {"format_version": 1, "jobs": []}
    )
    version = catalog["format_version"]
    jobs = catalog.get("jobs")
    if version not in {1, 2} or not isinstance(jobs, list):
        raise ValueError(f"{path}: unsupported automation catalog")
    if version == 1:
        _bind_scheduled_targets(data_dir, jobs, sessions)
    hidden = _system_jobs(data_dir) if exists_strict(data_dir / "bootstrap/jobs.json") else set()
    existing = {
        row["id"]: row for row in jobs if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    retired: list[Path] = []
    for relative, collection in SOURCES.items():
        source = _guard_path(data_dir, relative)
        if not exists_strict(source):
            continue
        document = _read(source, for_update=True)
        rows = document.get(collection)
        if document["format_version"] != 1 or not isinstance(rows, list):
            raise ValueError(f"{source}: unsupported configuration document")
        # Permit a retry after publication, but never overwrite a colliding id or root field.
        for key, value in document.items():
            if key in {"format_version", collection}:
                continue
            if key == "jobs" or (key in catalog and not _same_record(catalog[key], value)):
                raise ValueError(f"{source}: conflicting catalog field {key}")
            catalog[key] = value
        stamp = datetime.fromtimestamp(source.stat().st_mtime, UTC).isoformat()
        for row in rows:
            converted = _converted_row(
                row, tasks=collection == "inputs", created_at=stamp, hidden_ids=hidden
            )
            identity = converted["id"]
            if identity in existing:
                if version == 2 and _same_record(existing[identity], converted):
                    continue
                raise ValueError(f"{source}: automation id {identity} already exists")
            errors = [
                item
                for item in validate_cron_jobs_data({"format_version": 2, "jobs": [converted]})
                if item.severity == "error"
            ]
            if errors:
                raise ValueError(f"{source}: {identity}: {errors[0].path} {errors[0].message}")
            normalize_job_fields(CronJob.from_dict(converted))
            existing[identity] = converted
            jobs.append(converted)
        retired.append(source)
    catalog["format_version"] = 2
    path.parent.mkdir(parents=True, exist_ok=True)
    with document_change(path):
        atomic_write_text(path, json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
        for source in retired:
            source.unlink()
            sync_directory(source.parent)
    return True
