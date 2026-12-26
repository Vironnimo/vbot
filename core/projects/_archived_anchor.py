"""Archived Project configuration inspection, conversion and recovery checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config_validation import (
    JsonObject,
    JsonValidationReport,
    decode_json_document_for_update,
    format_report_diagnostics,
)
from core.json_documents import (
    JsonDocumentWriteError,
    document_version_state,
    preserve_unknown_fields,
    write_json_document,
)
from core.projects.conversion import converted_project_document, is_convertible_project_version
from core.projects.projects import (
    PROJECT_FORMAT_VERSION,
    Project,
    ProjectError,
    project_config_fields,
    project_format,
    project_from_dict,
    validate_project_data,
)
from core.utils.timestamps import parse_timestamp


@dataclass(frozen=True)
class ArchivedProjectPayload:
    """An archived Anchor as read from its payload: the Project, or why it cannot return.

    ``problem`` is ``payload_missing``, ``payload_invalid``, ``older_format`` or
    ``newer_format``.
    """

    project: Project | None
    problem: str | None = None
    format_version: int | None = None


def _read_restore_config(path: Path, raw: Any) -> tuple[Project, JsonObject | None]:
    """Validate a configuration, using the converter for an older archive."""
    converted = converted_project_document(raw)
    data = raw if converted is None else converted
    report = JsonValidationReport(path, True, tuple(validate_project_data(data)))
    if not report.ok:
        details = "; ".join(format_report_diagnostics(report))
        raise ProjectError(f"{path}: {details}")
    return project_from_dict(project_config_fields(data)), converted


def write_restore_config(path: Path, project: Project, converted: JsonObject | None) -> None:
    fmt = project_format()
    body = project.to_dict()
    if converted is not None:
        # Its source was validated in memory. Preserve converted data from that
        # document, since the normal writer cannot merge from an older format.
        body = preserve_unknown_fields(converted, body, fmt.shape)
    try:
        write_json_document(path, body, fmt, reset=converted is not None)
    except JsonDocumentWriteError as error:
        raise ProjectError(str(error)) from error


def inspect_archived(path: Path) -> ArchivedProjectPayload:
    """Read an archived Anchor directory without changing it; report why it cannot return."""
    try:
        raw = decode_json_document_for_update(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ArchivedProjectPayload(None, "payload_missing")
    except OSError, ValueError, RecursionError:
        return ArchivedProjectPayload(None, "payload_invalid")
    version = document_version_state(raw, PROJECT_FORMAT_VERSION)
    recorded = raw.get("format_version") if isinstance(raw, dict) else None
    if version != "current" and not is_convertible_project_version(recorded):
        return ArchivedProjectPayload(None, f"{version}_format")
    try:
        project, _converted = _read_restore_config(path, raw)
        return ArchivedProjectPayload(project, format_version=recorded)
    except ProjectError, OSError, ValueError:
        return ArchivedProjectPayload(None, "payload_invalid")


def read_for_restore(config: Path) -> tuple[bytes, Project, JsonObject | None]:
    """Retain the exact payload bytes for rollback before rewriting the Anchor."""
    try:
        archived_document = config.read_bytes()
        raw = decode_json_document_for_update(archived_document.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ProjectError(f"Project restore failed: {error}") from error
    project, converted = _read_restore_config(config, raw)
    return archived_document, project, converted


def read_for_recovery(
    config: Path, target_id: str, source_id: str, expected_created_at: str | None
) -> tuple[Project, JsonObject | None]:
    """Accept only the recorded incarnation before replaying a rewrite at the live path."""
    try:
        raw = decode_json_document_for_update(config.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ProjectError(f"Project restore failed: {error}") from error
    project, converted = _read_restore_config(config, raw)
    if project.project_id not in (source_id, target_id):
        raise ProjectError(f"Project restore target belongs to another Project: {target_id}")
    try:
        if not isinstance(expected_created_at, str):
            raise ValueError
        parse_timestamp(expected_created_at)
        if raw.get("created_at") != expected_created_at:
            raise ValueError
    except ValueError as error:
        raise ProjectError(
            f"The restore target cannot be verified as the archived Project: {target_id}"
        ) from error
    return project, converted
