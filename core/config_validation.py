"""Shared JSON configuration diagnostics, file loading, and shape primitives.

Domain modules own their persisted schemas. This module owns only the transport-
neutral mechanics those schemas share: stable diagnostics, JSON file handling,
and small reusable shape checks.
"""

from __future__ import annotations

import fnmatch
import json
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from core.utils.atomic import read_replaced_text
from core.utils.file_status import exists_strict, is_link_status, stat_or_none

DiagnosticSeverity = Literal["error", "warning"]
JsonObject = dict[str, Any]
JsonValidator = Callable[[Any], list["JsonDiagnostic"]]
FORMAT_VERSION_FIELD = "format_version"


def decode_json_document(text: str, *, diagnostics: list[JsonDiagnostic] | None = None) -> Any:
    """Reject ambiguous root versions. Other repeated keys read as their last value."""
    # Keep the fast decoder for ordinary documents, especially large catalogs.
    # Unicode escapes are the only other spelling of this ASCII key in JSON.
    if diagnostics is None and text.count(FORMAT_VERSION_FIELD) < 2 and "\\u" not in text:
        return json.loads(text)

    # Keep references even to shadowed objects so their ids cannot be reused.
    duplicates: dict[int, tuple[JsonObject, set[str]]] = {}

    def as_object(pairs: list[tuple[str, Any]]) -> JsonObject:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            seen: set[str] = set()
            repeated: set[str] = set()
            for key, _ in pairs:
                if key in seen:
                    repeated.add(key)
                seen.add(key)
            duplicates[id(fields)] = fields, repeated
        return fields

    document = json.loads(text, object_pairs_hook=as_object)
    if id(document) in duplicates and FORMAT_VERSION_FIELD in duplicates[id(document)][1]:
        raise json.JSONDecodeError("Multiple top-level format_version fields", text, 0)
    if duplicates and diagnostics is not None:
        # Object hooks run bottom up. Resolve paths only for affected documents,
        # once the enclosing objects and array indices are known.
        pending = [("$", document)]
        while pending:
            path, value = pending.pop()
            if isinstance(value, dict):
                entry = duplicates.get(id(value))
                for key, child in value.items():
                    if entry and key in entry[1]:
                        diagnostics.append(
                            JsonDiagnostic(
                                "warning",
                                child_path(path, key),
                                "Duplicate JSON key. Reads use the last value. "
                                "Saving is blocked until the duplicate is removed.",
                                code="duplicate_key",
                            )
                        )
                    if isinstance(child, (dict, list)):
                        pending.append((child_path(path, key), child))
            elif isinstance(value, list):
                pending.extend(
                    (f"{path}[{index}]", child)
                    for index, child in enumerate(value)
                    if isinstance(child, (dict, list))
                )
    return document


def decode_json_document_for_update(text: str) -> Any:
    """Protect source documents rewritten outside the regular writer during conversion."""
    diagnostics: list[JsonDiagnostic] = []
    data = decode_json_document(text, diagnostics=diagnostics)
    if diagnostics:
        first = diagnostics[0]
        raise JsonConfigValidationError(
            f"{first.path}: {first.message}", diagnostics=tuple(diagnostics)
        )
    return data


class ValidatedConfigFiles:
    """Store-local, read-only snapshots of successfully validated file contents.

    Callers copy mutable fields before passing them on. Each read checks the
    file's identity, and files less than two seconds old bypass the cache since
    a coarse timestamp may cover multiple same-size writes.
    """

    def __init__(self) -> None:
        self._entries: dict[str, tuple[tuple[int, ...], JsonObject]] = {}
        self._lock = Lock()

    @staticmethod
    def present(path: Path) -> bool:
        """Only a missing entry may drop a record from a complete catalog."""
        status = stat_or_none(path, follow_symlinks=False)
        if status is None:
            return False
        if is_link_status(status):
            status = path.stat()
        if not stat.S_ISREG(status.st_mode):
            raise OSError(f"Configuration path is not a regular file: {path}")
        return True

    def read(self, path: Path, load: Callable[[Path], JsonObject]) -> JsonObject:
        stamp = self._stamp(path)
        if stamp is None:
            return load(path)
        # Path equality folds case on Windows; directory ids are exact.
        key = str(path)
        with self._lock:
            cached = self._entries.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]

        document = load(path)
        if self._stamp(path) == stamp:
            with self._lock:
                self._entries[key] = stamp, document
                if len(self._entries) > 1024:
                    del self._entries[next(iter(self._entries))]
        return document

    @staticmethod
    def _stamp(path: Path) -> tuple[int, ...] | None:
        try:
            # Metadata can be visible while reading the file is forbidden (a
            # Windows sharing lock or ACL). Reuse only a readable file version.
            with path.open("rb") as source:
                status = os.fstat(source.fileno())
        except OSError:
            # The domain loader owns missing-file and unavailable-file diagnostics.
            return None
        if time.time_ns() - status.st_mtime_ns < 2_000_000_000:
            return None
        return (
            status.st_dev,
            status.st_ino,
            status.st_size,
            status.st_mtime_ns,
            status.st_ctime_ns,
            status.st_mode,
        )


class JsonConfigValidationError(ValueError):
    """Raised when a JSON configuration file cannot be consumed safely."""

    def __init__(self, message: str, *, diagnostics: tuple[JsonDiagnostic, ...] = ()) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


@dataclass(frozen=True)
class JsonDiagnostic:
    """One JSON configuration validation diagnostic."""

    severity: DiagnosticSeverity
    path: str
    message: str
    code: str = "invalid_value"


@dataclass(frozen=True)
class JsonValidationReport:
    """Validation result for one JSON configuration file."""

    file_path: Path
    exists: bool
    diagnostics: tuple[JsonDiagnostic, ...] = ()

    @property
    def ok(self) -> bool:
        return not any(diagnostic.severity == "error" for diagnostic in self.diagnostics)

    @property
    def error_count(self) -> int:
        return sum(1 for diagnostic in self.diagnostics if diagnostic.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for diagnostic in self.diagnostics if diagnostic.severity == "warning")


@dataclass(frozen=True)
class _ValidatedDocument:
    report: JsonValidationReport
    data: Any = None
    read_error: OSError | None = None


def validate_json_file(
    file_path: str | Path,
    validator: JsonValidator,
    *,
    missing_ok: bool,
) -> JsonValidationReport:
    """Validate one JSON file without mutating or consuming its decoded value."""
    return _load_and_validate_json_file(Path(file_path), validator, missing_ok=missing_ok).report


def read_json_file(
    file_path: str | Path,
    validator: JsonValidator,
    *,
    missing_ok: bool,
    owner_only: bool = False,
) -> tuple[JsonValidationReport, Any]:
    """Decode and validate one JSON file, returning its report and decoded value.

    The value is ``None`` when the file is missing or cannot be decoded.
    With ``owner_only``, protect the actual file handle and reject linked entries.
    """
    document = _load_and_validate_json_file(
        Path(file_path), validator, missing_ok=missing_ok, owner_only=owner_only
    )
    return document.report, document.data


def load_validated_json_file(
    file_path: str | Path,
    validator: JsonValidator,
    *,
    missing_ok: bool,
    missing_default: Any = None,
) -> Any:
    """Decode and validate one JSON file, raising a stable configuration error."""
    document = _load_and_validate_json_file(
        Path(file_path), validator, missing_ok=missing_ok, check_duplicates=False
    )
    if not document.report.ok:
        details = "; ".join(format_report_diagnostics(document.report))
        raise JsonConfigValidationError(
            f"{document.report.file_path}: {details}", diagnostics=document.report.diagnostics
        ) from document.read_error
    if not document.report.exists:
        return missing_default
    return document.data


def format_report_diagnostics(report: JsonValidationReport) -> list[str]:
    return [
        f"{diagnostic.severity} {diagnostic.path}: {diagnostic.message}"
        for diagnostic in report.diagnostics
    ]


def warn_unknown_keys(
    diagnostics: list[JsonDiagnostic],
    parent_path: str,
    data: Mapping[str, Any],
    known_keys: frozenset[str],
    label: str,
) -> None:
    for key in sorted(set(data) - known_keys):
        diagnostics.append(
            JsonDiagnostic(
                severity="warning",
                path=child_path(parent_path, key),
                message=f"unknown {label}: {key}",
                code="unknown_field",
            )
        )


def validate_required_fields(
    diagnostics: list[JsonDiagnostic],
    parent_path: str,
    data: Mapping[str, Any],
    required_fields: frozenset[str],
) -> None:
    for field in sorted(required_fields - set(data)):
        add_error(diagnostics, child_path(parent_path, field), "is required")


def validate_positive_integer(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, required: bool
) -> None:
    if value is None:
        if required:
            add_error(diagnostics, path, "is required")
        return
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        add_error(diagnostics, path, "must be a positive integer")


def validate_string(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, required: bool
) -> None:
    if value is None:
        if required:
            add_error(diagnostics, path, "is required")
        return
    if not isinstance(value, str):
        add_error(diagnostics, path, "must be a string")


def validate_optional_string(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if value is not None and not isinstance(value, str):
        add_error(diagnostics, path, "must be a string or null")


def validate_non_empty_string(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, required: bool
) -> None:
    if value is None:
        if required:
            add_error(diagnostics, path, "is required")
        return
    if not isinstance(value, str) or not value.strip():
        add_error(diagnostics, path, "must be a non-empty string")


def validate_allowed_string(
    diagnostics: list[JsonDiagnostic],
    path: str,
    value: Any,
    allowed: frozenset[str],
) -> None:
    if value is None:
        add_error(diagnostics, path, "is required")
        return
    if not isinstance(value, str) or value not in allowed:
        choices = ", ".join(sorted(allowed))
        add_error(diagnostics, path, f"must be one of: {choices}")


def validate_optional_allowed_string(
    diagnostics: list[JsonDiagnostic],
    path: str,
    value: Any,
    allowed: frozenset[str],
) -> None:
    if value is None:
        return
    if not isinstance(value, str) or value not in allowed:
        choices = ", ".join(sorted(allowed))
        add_error(diagnostics, path, f"must be one of: {choices}")


def validate_optional_path_string(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if value is None or value == "":
        return
    if not isinstance(value, str):
        add_error(diagnostics, path, "must be a path string")


def validate_string_list(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if value is None:
        add_error(diagnostics, path, "is required")
        return
    if not isinstance(value, list):
        add_error(diagnostics, path, "must be a list of strings")
        return
    for index, item in enumerate(value):
        if not isinstance(item, str):
            add_error(diagnostics, f"{path}[{index}]", "must be a string")


def validate_optional_string_list(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    """Validate an optional list whose present entries are non-empty strings."""
    if value is None:
        return
    if not isinstance(value, list):
        add_error(diagnostics, path, "must be a list of strings")
        return
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            add_error(diagnostics, f"{path}[{index}]", "must be a non-empty string")


def child_path(parent_path: str, key: str) -> str:
    if key.replace("_", "").isalnum():
        return f"{parent_path}.{key}"
    return f"{parent_path}[{key!r}]"


def add_error(diagnostics: list[JsonDiagnostic], path: str, message: str) -> None:
    diagnostics.append(error_diagnostic(path, message))


def error_diagnostic(path: str, message: str, *, code: str = "invalid_value") -> JsonDiagnostic:
    return JsonDiagnostic(severity="error", path=path, message=message, code=code)


def discover_json_documents(
    root: Path, pattern: str
) -> tuple[tuple[Path, ...], tuple[JsonValidationReport, ...]]:
    """Discover a diagnostic bundle without hiding inaccessible or non-file entries.

    Unlike ``Path.glob``, listing failures become reports and healthy siblings
    still get checked. Links are reported, never followed outside the bundle.
    Patterns are owner-declared relative paths, including recursive ``**``.
    """
    found: set[Path] = set()
    failures: dict[Path, JsonValidationReport] = {}

    def fail(path: Path, message: str, code: str = "discovery_failed") -> None:
        failures[path] = JsonValidationReport(
            path, True, (error_diagnostic("$", message, code=code),)
        )

    def visit(path: Path, parts: tuple[str, ...], *, wildcard: bool = False) -> None:
        try:
            status = stat_or_none(path, follow_symlinks=False)
            if status is None:
                return
            if is_link_status(status):
                fail(path, "Linked configuration path was not checked", "linked_path")
                return
            if not parts:
                if stat.S_ISREG(status.st_mode):
                    found.add(path)
                else:
                    fail(path, "Expected a regular JSON file", "wrong_file_type")
                return
            if not stat.S_ISDIR(status.st_mode):
                if wildcard:
                    return
                fail(path, "Expected a directory containing configuration files", "wrong_file_type")
                return
            segment, *remaining = parts
            if segment == "**":
                if remaining:
                    visit(path, tuple(remaining))
                for child in sorted(path.iterdir()):
                    visit(child, parts, wildcard=True)
            elif any(char in segment for char in "*?["):
                for child in sorted(path.iterdir()):
                    if fnmatch.fnmatchcase(child.name, segment):
                        visit(child, tuple(remaining), wildcard=True)
            else:
                visit(path / segment, tuple(remaining))
        except OSError:
            fail(path, "Cannot inspect this configuration path; the check is incomplete")

    visit(root, tuple(pattern.split("/")))
    return tuple(sorted(found)), tuple(failures.values())


def _load_and_validate_json_file(
    file_path: Path,
    validator: JsonValidator,
    *,
    missing_ok: bool,
    owner_only: bool = False,
    check_duplicates: bool = True,
) -> _ValidatedDocument:
    # Check the entry itself. A dangling link is an unreadable document,
    # not permission to load defaults or overwrite it as a new file.
    try:
        present = exists_strict(file_path, follow_symlinks=False)
    except OSError as exc:
        return _unreadable_document(file_path, exc)
    if not present:
        diagnostics: tuple[JsonDiagnostic, ...] = ()
        if not missing_ok:
            diagnostics = (error_diagnostic("$", "File does not exist", code="missing_file"),)
        return _ValidatedDocument(
            report=JsonValidationReport(file_path=file_path, exists=False, diagnostics=diagnostics)
        )

    findings: list[JsonDiagnostic] = []
    try:
        data = decode_json_document(
            read_replaced_text(file_path, owner_only=owner_only),
            diagnostics=findings if check_duplicates else None,
        )
    except UnicodeError:
        return _ValidatedDocument(
            report=JsonValidationReport(
                file_path=file_path,
                exists=True,
                diagnostics=(
                    error_diagnostic("$", "File is not valid UTF-8", code="invalid_encoding"),
                ),
            )
        )
    except json.JSONDecodeError as exc:
        return _ValidatedDocument(
            report=JsonValidationReport(
                file_path=file_path,
                exists=True,
                diagnostics=(
                    error_diagnostic(
                        "$",
                        f"Invalid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}",
                        code="invalid_json",
                    ),
                ),
            )
        )
    except ValueError, RecursionError:
        return _ValidatedDocument(
            report=JsonValidationReport(
                file_path=file_path,
                exists=True,
                diagnostics=(
                    error_diagnostic("$", "JSON exceeds decoder limits", code="invalid_json"),
                ),
            )
        )
    except OSError as exc:
        return _unreadable_document(file_path, exc)

    return _ValidatedDocument(
        report=JsonValidationReport(
            file_path=file_path,
            exists=True,
            diagnostics=(*findings, *validator(data)),
        ),
        data=data,
    )


def _unreadable_document(file_path: Path, error: OSError) -> _ValidatedDocument:
    return _ValidatedDocument(
        report=JsonValidationReport(
            file_path=file_path,
            exists=True,
            diagnostics=(
                error_diagnostic("$", f"Cannot read file: {error}", code="unreadable_file"),
            ),
        ),
        read_error=error,
    )
