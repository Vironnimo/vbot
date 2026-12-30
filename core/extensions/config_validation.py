"""Offline Extension document validation without importing registration entry points."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from core.config_validation import JsonDiagnostic, JsonValidationReport, discover_json_documents
from core.extensions._loading import (
    _discover_extension_paths,
    _discovery_name_error,
    _read_manifest_text,
)
from core.extensions.dependencies import managed_site
from core.utils.config import VBOT_ROOT
from core.utils.file_status import exists_strict, is_dir_strict
from core.utils.processes import subprocess_creation_flags
from core.utils.python_process import python_executable

_VALIDATOR_TIMEOUT = 10.0
_MAX_REPORT_BYTES = 8 * 1024 * 1024
_WORKER = Path(__file__).resolve().with_name("_config_validator_worker.py")


def validate_extension_documents(
    data_dir: Path, directories: list[Path]
) -> tuple[JsonValidationReport, ...]:
    """Run manifest-declared validators for installed owners, even when disabled.

    ``config_documents`` maps owner-state-relative glob patterns to
    ``module:function`` validators. Validation modules load under a temporary
    package with the Extension's path; its ``__init__`` and ``register`` never run.
    Shadowing follows runtime root order. Validators are trusted Extension code,
    expected to read only, and receive the absolute document path.
    """
    reports: list[JsonValidationReport] = []
    seen: set[str] = set()
    site = managed_site(data_dir.absolute())
    roots = [data_dir / "extensions", *directories, VBOT_ROOT / "resources" / "extensions"]
    for root in roots:
        try:
            if not is_dir_strict(root):
                if root in directories or exists_strict(root, follow_symlinks=False):
                    reports.append(
                        _failure(
                            root, "Configured Extension directory is missing or is not a directory"
                        )
                    )
                continue
            # Runtime discovery logs unavailable roots and returns None. Doctor
            # must also put that failure in its report and exit status.
            list(root.iterdir())
        except OSError:
            reports.append(_failure(root, "Cannot inspect Extension directory"))
            continue
        candidates = _discover_extension_paths(root)
        if candidates is None:
            reports.append(_failure(root, "Cannot inspect Extension directory"))
            continue
        for name, copies in candidates.items():
            if name in seen:
                continue
            seen.add(name)
            candidate = copies[0]
            if name_error := _discovery_name_error(copies):
                reports.append(_failure(candidate.entry_path, name_error))
                continue
            if candidate.error:
                reports.append(
                    _failure(candidate.entry_path, "Cannot inspect Extension entry point")
                )
                continue
            manifest = candidate.root_path / "extension.json"
            if candidate.root_path == candidate.entry_path:
                continue
            try:
                text = _read_manifest_text(manifest)
                if text is None:
                    continue
                raw = json.loads(text)
            except OSError, ValueError, RecursionError:
                reports.append(
                    _failure(manifest, "Cannot read Extension manifest as a JSON object")
                )
                continue
            declarations = raw.get("config_documents", {}) if isinstance(raw, dict) else None
            try:
                validators = _declarations(declarations)
            except ValueError as error:
                reports.append(_failure(manifest, str(error)))
                continue
            state = data_dir / "extension-data" / candidate.name
            timed_out: set[str] = set()
            for pattern, entry in validators.items():
                paths, failures = discover_json_documents(state, pattern)
                reports.extend(failures)
                for path in paths:
                    if entry in timed_out:
                        reports.append(_failure(path, "Extension validator timed out earlier"))
                        continue
                    try:
                        reports.append(_validate_document(candidate.root_path, entry, path, site))
                    except subprocess.TimeoutExpired:
                        timed_out.add(entry)
                        reports.append(_failure(path, "Extension validator timed out"))
    return tuple(reports)


def _validate_document(
    root: Path, entry: str, path: Path, site: Path | None
) -> JsonValidationReport:
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                [
                    python_executable(),
                    "-P",
                    "-B",
                    str(_WORKER),
                    str(root.absolute()),
                    entry,
                    str(path.absolute()),
                    str(site) if site is not None else "",
                ],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=_VALIDATOR_TIMEOUT,
                creationflags=subprocess_creation_flags(),
            )
            if result.returncode:
                return _failure(path, "Extension validator exited without a report")
            output.seek(0)
            data = output.read(_MAX_REPORT_BYTES + 1)
        if len(data) <= _MAX_REPORT_BYTES:
            payload = json.loads(data)
            match payload:
                case {"failure": "load"} if len(payload) == 1:
                    return _failure(path, "Cannot load Extension validator")
                case {"failure": "validate"} if len(payload) == 1:
                    return _failure(path, "Extension validator failed")
                case {"exists": bool() as exists, "diagnostics": list() as items} if (
                    len(payload) == 2
                ):
                    diagnostics: list[JsonDiagnostic] = []
                    for item in items:
                        match item:
                            case [
                                ("error" | "warning") as severity,
                                str() as field,
                                str() as message,
                                str() as code,
                            ]:
                                diagnostics.append(JsonDiagnostic(severity, field, message, code))
                            case _:
                                raise ValueError
                    return JsonValidationReport(path, exists, tuple(diagnostics))
    except OSError, ValueError, RecursionError:
        pass
    return _failure(path, "Extension validator did not return a valid report")


def _declarations(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(
            "config_documents must map relative file patterns to module:function validators"
        )
    for pattern, entry in value.items():
        if not isinstance(pattern, str) or not pattern or "\\" in pattern or ":" in pattern:
            raise ValueError("config_documents needs owner-state-relative file patterns")
        path = PurePosixPath(pattern)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(
                "config_documents patterns must stay inside the Extension state directory"
            )
        if not isinstance(entry, str) or entry.count(":") != 1:
            raise ValueError("config_documents validators use module:function")
        module, function = entry.split(":")
        if (
            not module
            or not all(part.isidentifier() for part in module.split("."))
            or not function.isidentifier()
        ):
            raise ValueError("config_documents validators use module:function")
        if module.split(".")[0].casefold() == "__init__":
            raise ValueError("config_documents validators cannot load the Extension's __init__")
    return value


def _failure(path: Path, message: str) -> JsonValidationReport:
    return JsonValidationReport(
        path, True, (JsonDiagnostic("error", "$", message, code="extension_validation_failed"),)
    )
