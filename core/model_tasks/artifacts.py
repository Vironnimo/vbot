"""Shared blob + JSON-sidecar artifact persistence for task execution services.

Speech execution uses the sidecar-backed :class:`TaskArtifactStore`; image
execution owns its separate caller-directory writer. Video and Music use
:func:`write_generated_media_artifact` for caller-owned
exclusive files without a central sidecar. Both paths use compact typed ids.
Generated media in caller-owned folders checks the folder with
:func:`ensure_output_dir` before the billed request and reports a failed save
as :class:`OutputWriteError`.
"""

from __future__ import annotations

import errno
import stat
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    error_diagnostic,
    load_validated_json_file,
    validate_json_file,
    validate_non_empty_string,
    warn_unknown_keys,
)
from core.json_documents import (
    json_document,
    render_json_document,
    strip_unknown_fields,
    validate_format_version,
)
from core.utils.atomic import atomic_write_text, write_new_bytes
from core.utils.errors import TaskError
from core.utils.file_status import is_file_strict, is_link_status, stat_or_none
from core.utils.ids import is_safe_id, new_id, write_exclusive_bytes, write_id_file
from core.utils.workers import OwnerWorkerPools

_PERSISTENCE_WORKERS = OwnerWorkerPools[object](name="task-artifacts", max_workers=1)


async def persist_artifacts[Result](
    operation: Callable[..., Result], *args: Any, resource: object | None = None, **kwargs: Any
) -> Result:
    """Run one complete persistence operation; admitted writes settle on cancellation."""
    # An output whose id is allocated exclusively by the write has no prior owner.
    owner = resource if resource is not None else object()
    return await _PERSISTENCE_WORKERS.for_owner(owner).run(operation, *args, **kwargs)


type BeforeOutputWrite = Callable[[Path], Awaitable[None]]


async def persist_guarded_artifact[Result](
    path: Path, before_write: BeforeOutputWrite, operation: Callable[..., Result], *args: Any
) -> Result:
    """Run the final authorization after worker admission and immediately before publication."""
    return await _PERSISTENCE_WORKERS.for_owner(path.absolute()).run_guarded(
        lambda: before_write(path), operation, *args
    )


async def guarded_artifact_path[Result](
    directory: Path,
    prefix: str,
    extension: str,
    before_output_write: BeforeOutputWrite,
    write: Callable[[Path], Result],
    *,
    saved: tuple[Path, ...] = (),
) -> Result:
    """Authorize the concrete name before the exclusive write, retrying collisions."""
    while True:
        # The first 60 bits of an unclaimed id are a candidate, not a claim.
        # The worker opens it exclusively; a collision is checked again with a
        # fresh candidate before any write.
        identifier = new_id(prefix)[: len(prefix) + 13]
        path = directory / f"{identifier}.{extension}"

        async def guard(path: Path = path) -> None:
            try:
                await before_output_write(path)
            except Exception as exc:
                raise OutputWriteError(
                    directory, str(exc) or "output access changed", saved=saved
                ) from exc

        try:
            return await _PERSISTENCE_WORKERS.for_owner(path.absolute()).run_guarded(
                guard, write, path
            )
        except FileExistsError:
            continue
        except OutputWriteError as exc:
            if exc.saved == saved:
                raise
            raise OutputWriteError(exc.directory, exc.reason, saved=saved) from exc
        except OSError as exc:
            raise OutputWriteError(directory, os_error_reason(exc), saved=saved) from exc


TASK_ARTIFACT_FORMAT_VERSION = 1
TASK_ARTIFACT_SHAPE = json_document({"id", "filename", "media_type", "size_bytes"})


def validate_task_artifact_metadata_data(data: Any) -> list[JsonDiagnostic]:
    """Validate one decoded artifact sidecar (``artifacts/speech/<id>.json``)."""

    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    diagnostics: list[JsonDiagnostic] = []
    if not validate_format_version(diagnostics, data, TASK_ARTIFACT_FORMAT_VERSION):
        return diagnostics
    warn_unknown_keys(diagnostics, "$", data, TASK_ARTIFACT_SHAPE.fields, "artifact metadata field")
    for name in ("id", "filename", "media_type"):
        validate_non_empty_string(diagnostics, f"$.{name}", data.get(name), required=True)
    size_bytes = data.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
        add_error(diagnostics, "$.size_bytes", "must be a non-negative integer")
    return diagnostics


def validate_task_artifact_metadata_file(path: str | Path) -> JsonValidationReport:
    """Validate one artifact sidecar without reading its blob."""

    return validate_json_file(path, validate_task_artifact_metadata_data, missing_ok=False)


@dataclass(frozen=True)
class StoredArtifact:
    """One persisted artifact: blob location plus sidecar metadata."""

    id: str
    filename: str
    media_type: str
    size_bytes: int
    file_path: Path


class TaskArtifactStore:
    """Blob + sidecar artifact storage for one task's artifact directory.

    *kind* names the task in error messages (currently ``"speech"``);
    *error* is the task's configuration-error class; *not_found_error* can
    distinguish missing artifacts from invalid or unreadable ones.
    """

    def __init__(
        self,
        artifact_dir: str | Path,
        *,
        kind: str,
        error: type[TaskError],
        not_found_error: type[TaskError] | None = None,
    ) -> None:
        self._artifact_dir = Path(artifact_dir)
        self._kind = kind
        self._error = error
        self._not_found_error = not_found_error or error

    def write(self, payload: bytes, *, extension: str, media_type: str) -> StoredArtifact:
        """Persist one blob and its sidecar; returns the stored artifact.

        Reserves the id by creating its sidecar exclusively, the id's only
        uniqueness claim across every extension, then creates the blob durably
        without replacing any file: a blob an interrupted write left behind keeps
        its bytes, and the store releases the reservation and draws a fresh id.
        The complete metadata is written last. Interrupted writes can leave
        invalid metadata or an orphaned blob; those names stay occupied and
        reads fail closed. A sidecar is written once and never rewritten.
        """
        self._artifact_dir.mkdir(parents=True, exist_ok=True)

        def claim(candidate: str) -> bool:
            metadata_path = self._artifact_dir / f"{candidate}.json"
            try:
                with metadata_path.open("x", encoding="utf-8"):
                    pass
            except FileExistsError:
                return False
            try:
                write_new_bytes(self._artifact_dir / f"{candidate}.{extension}", payload)
            except FileExistsError:
                metadata_path.unlink()
                return False
            except BaseException:
                with suppress(OSError):
                    metadata_path.unlink(missing_ok=True)
                raise
            return True

        artifact_id = new_id("aud" if self._kind == "speech" else "img", claim=claim)
        filename = f"{artifact_id}.{extension}"
        file_path = self._artifact_dir / filename
        metadata_path = self._artifact_dir / f"{artifact_id}.json"
        metadata = {
            "id": artifact_id,
            "filename": filename,
            "media_type": media_type,
            "size_bytes": len(payload),
        }
        try:
            atomic_write_text(
                metadata_path,
                render_json_document(
                    metadata, version=TASK_ARTIFACT_FORMAT_VERSION, sort_keys=True
                ),
            )
        except BaseException:
            for path in (file_path, metadata_path):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            raise
        return StoredArtifact(
            id=artifact_id,
            filename=filename,
            media_type=media_type,
            size_bytes=len(payload),
            file_path=file_path,
        )

    def read(self, artifact_id: str) -> StoredArtifact:
        """Load one artifact by id with the task's missing/configuration error types."""
        label = self._kind.capitalize()
        if not is_safe_id(artifact_id):
            raise self._error(f"Invalid {self._kind} artifact id")
        metadata_path = self._artifact_dir / f"{artifact_id}.json"
        try:
            if not is_file_strict(metadata_path) or metadata_path.is_symlink():
                raise self._not_found_error(f"{label} artifact not found")
            data = load_validated_json_file(
                metadata_path, validate_task_artifact_metadata_data, missing_ok=False
            )
        except (OSError, JsonConfigValidationError) as exc:
            # The cause names the file and its diagnostics; the message stays generic.
            raise self._error(f"{label} artifact metadata is unreadable") from exc

        metadata = strip_unknown_fields(data, TASK_ARTIFACT_SHAPE)
        filename = metadata["filename"]
        prefix = f"{artifact_id}."
        if (
            metadata["id"] != artifact_id
            or not filename.startswith(prefix)
            or not is_safe_id(filename[len(prefix) :])
            or filename == metadata_path.name
        ):
            raise self._error(f"{label} artifact metadata is invalid")
        file_path = self._artifact_dir / filename
        try:
            status = stat_or_none(file_path, follow_symlinks=False)
            if (
                status is None
                or is_link_status(status)
                or not stat.S_ISREG(status.st_mode)
                or file_path.resolve().parent != self._artifact_dir.resolve()
            ):
                raise self._not_found_error(f"{label} artifact file not found")
        except OSError as exc:
            raise self._error(f"{label} artifact file is unreadable") from exc
        if status.st_size != metadata["size_bytes"]:
            raise self._error(f"{label} artifact file does not match its recorded size")
        return StoredArtifact(
            id=artifact_id,
            filename=filename,
            media_type=metadata["media_type"],
            size_bytes=metadata["size_bytes"],
            file_path=file_path,
        )


@dataclass(frozen=True)
class GeneratedMediaArtifact:
    """Generated media persisted in a caller-owned working directory."""

    id: str
    filename: str
    media_type: str
    size_bytes: int
    file_path: Path
    index: int = field(default=0, kw_only=True)


# English causes by error number; the system's own message follows the host
# language ("Zugriff verweigert") and names no next step.
_OS_ERROR_REASONS = {
    errno.EACCES: "access is denied",
    errno.EPERM: "access is denied",
    errno.ENOENT: "the path or its drive does not exist",
    errno.ENOTDIR: "a part of the path is a file",
    errno.EEXIST: "a file with that name exists",
    errno.ENOSPC: "the disk is full",
    errno.EROFS: "the drive is read-only",
    errno.ENAMETOOLONG: "the path is too long",
    errno.EINVAL: "the path is not valid on this system",
}


def os_error_reason(error: OSError) -> str:
    """Return why a file operation failed, in English and independent of the host."""

    if isinstance(error.errno, int):
        known = _OS_ERROR_REASONS.get(error.errno)
        if known is not None:
            return known
        return f"the system refused it ({errno.errorcode.get(error.errno, error.errno)})"
    return "the system refused it"


class OutputDirectoryError(TaskError):
    """Raised before generation when the caller-selected folder cannot hold files."""

    code = "output_dir_unusable"
    retryable = False

    def __init__(self, directory: Path, reason: str) -> None:
        self.directory = directory
        self.reason = reason
        super().__init__(f"Cannot use {directory} as the output folder: {reason}")


class OutputWriteError(TaskError):
    """Raised when generated media could not be written after a successful request.

    ``saved`` lists the files of the same request written before the failure.
    """

    code = "output_write_failed"
    retryable = False

    def __init__(self, directory: Path, reason: str, *, saved: tuple[Path, ...] = ()) -> None:
        self.directory = directory
        self.reason = reason
        self.saved = saved
        super().__init__(f"Generated media could not be saved in {directory}: {reason}")


def ensure_output_dir(output_dir: str | Path, *, probe_path: Path | None = None) -> Path:
    """Create the caller-selected output folder before a billed request is sent.

    Exclusively create a write-only empty probe, matching artifact permissions.
    Remove it when allowed; a create-only output folder may retain the probe.
    """

    directory = Path(output_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        raise OutputDirectoryError(directory, "a file with that name exists") from None
    except OSError as exc:
        raise OutputDirectoryError(directory, os_error_reason(exc)) from exc
    try:
        if probe_path is None:
            probe = write_id_file(directory, ".vb", ".tmp", b"")
        else:
            with probe_path.open("xb"):
                pass
            probe = probe_path
    except FileExistsError:
        if probe_path is not None:
            raise
        raise OutputDirectoryError(directory, "a file with that name exists") from None
    except OSError as exc:
        raise OutputDirectoryError(directory, os_error_reason(exc)) from exc
    with suppress(OSError):
        probe.unlink()
    return directory


async def prepare_guarded_output_dir(
    output_dir: str | Path, before_output_preflight: BeforeOutputWrite
) -> Path:
    """Check the concrete probe after admission before creating the folder or probe."""
    directory = Path(output_dir)
    while True:
        identifier = new_id(".vb")[: len(".vb") + 13]
        probe = directory / f"{identifier}.tmp"

        async def guard(probe: Path = probe) -> None:
            await before_output_preflight(probe)

        try:
            return await _PERSISTENCE_WORKERS.for_owner(probe.absolute()).run_guarded(
                guard, ensure_output_dir, directory, probe_path=probe
            )
        except FileExistsError:
            continue


def write_generated_media_artifact(
    payload: bytes,
    *,
    output_dir: str | Path,
    extension: str,
    media_type: str,
    file_path: Path | None = None,
    index: int = 0,
) -> GeneratedMediaArtifact:
    """Write generated media exclusively, never overwriting an existing file."""

    destination = Path(output_dir)
    try:
        prefix = "vid" if media_type.startswith("video/") else "mus"
        if file_path is None:
            file_path = write_id_file(destination, prefix, f".{extension}", payload)
        else:
            write_exclusive_bytes(file_path, payload)
    except FileExistsError:
        raise
    except OSError as exc:
        raise OutputWriteError(destination, os_error_reason(exc)) from exc
    return GeneratedMediaArtifact(
        id=file_path.stem,
        filename=file_path.name,
        media_type=media_type,
        size_bytes=len(payload),
        file_path=destination / file_path.name,
        index=index,
    )
