"""Resolve the current original or save a copy of files named in Assistant replies.

A restricted Run's references follow its Permission Rules. A live HTML
reference opens as a website preview that serves the file's whole folder.
A saved copy grants access to the named file alone.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.chat._file_markers import FileMarker, file_markers, is_valid_heading
from core.chat.errors import ChatMessageValidationError
from core.permissions import PermissionBoundary, PermissionDenied
from core.utils.canonical_file import open_canonical_file
from core.utils.file_status import is_file_strict
from core.utils.ids import is_safe_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.attachments import AttachmentStore
    from core.chat._ssh_output import SshOutputFile, SshOutputFiles
    from core.computers.ssh import SshDirectory

JsonObject = dict[str, Any]

_PREVIEWED_SUFFIXES = frozenset({".html", ".htm"})
_LOGGER = get_logger("chat.output_files")


@dataclass(frozen=True)
class OutputFileScope:
    """Where one Run's Assistant file markers resolve, and what its rules let it read."""

    cwd: Path | None
    permissions: PermissionBoundary
    attachment_store: AttachmentStore | None = None
    ssh_directory: SshDirectory | None = None
    refresh_permissions: Callable[[], Awaitable[PermissionBoundary]] | None = None


@dataclass(frozen=True)
class AssistantFileReference:
    """A live file, saved copy, or failed delivery in an Assistant-content line.

    ``start_index``/``end_index`` delimit the marker within that line; the server
    projection replaces exactly this span.
    """

    line_index: int
    path: str
    start_index: int
    end_index: int
    attachment_id: str | None = None
    label: str | None = None
    line: int | None = None
    ssh_directory: JsonObject | None = None
    error: str | None = None
    heading: str | None = None

    def to_dict(self) -> JsonObject:
        data: JsonObject = {
            "line_index": self.line_index,
            "path": self.path,
            "start_index": self.start_index,
            "end_index": self.end_index,
        }
        for field in ("attachment_id", "label", "line", "ssh_directory", "error", "heading"):
            if (value := getattr(self, field)) is not None:
                data[field] = value
        return data

    @classmethod
    def from_dict(cls, data: Any) -> AssistantFileReference:
        if not isinstance(data, dict):
            raise ChatMessageValidationError("output_files entries must be objects")
        line_index = data.get("line_index")
        if isinstance(line_index, bool) or not isinstance(line_index, int) or line_index < 0:
            raise ChatMessageValidationError(
                "output_files line_index must be a non-negative integer"
            )
        path = data.get("path")
        if not isinstance(path, str) or not path:
            raise ChatMessageValidationError("output_files path must be a non-empty string")
        start_index = data.get("start_index")
        end_index = data.get("end_index")
        if (
            isinstance(start_index, bool)
            or not isinstance(start_index, int)
            or start_index < 0
            or isinstance(end_index, bool)
            or not isinstance(end_index, int)
            or end_index <= start_index
        ):
            raise ChatMessageValidationError(
                "output_files start_index and end_index must be increasing non-negative integers"
            )
        attachment_id = data.get("attachment_id")
        label = data.get("label")
        line = data.get("line")
        heading = data.get("heading")
        ssh_directory = data.get("ssh_directory")
        error = data.get("error")
        if attachment_id is not None and not is_safe_id(attachment_id):
            raise ChatMessageValidationError("Invalid output_files attachment_id")
        if label is not None and (not isinstance(label, str) or not label):
            raise ChatMessageValidationError("Invalid output_files label")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise ChatMessageValidationError("Invalid output_files line")
        if heading is not None and (not isinstance(heading, str) or not is_valid_heading(heading)):
            raise ChatMessageValidationError("Invalid output_files heading")
        if ssh_directory is not None:
            from core.computers.ssh import SshDirectory

            try:
                SshDirectory.from_dict(ssh_directory)
            except ValueError as exc:
                raise ChatMessageValidationError("Invalid output_files ssh_directory") from exc
        if error is not None and error not in ("unavailable", "too_large"):
            raise ChatMessageValidationError("Invalid output_files error")
        if (
            sum(v is not None for v in (error, attachment_id, ssh_directory)) > 1
            or sum(v is not None for v in (line, heading, attachment_id)) > 1
        ):
            raise ChatMessageValidationError("Conflicting output_files sources")
        return cls(
            line_index=line_index,
            path=path,
            start_index=start_index,
            end_index=end_index,
            attachment_id=attachment_id,
            label=label,
            line=line,
            heading=heading,
            ssh_directory=ssh_directory,
            error=error,
        )


def resolve_assistant_file_references(
    content: str | None,
    *,
    cwd: Path | None,
    permissions: PermissionBoundary,
    attachment_store: AttachmentStore | None = None,
    ssh_directory: SshDirectory | None = None,
) -> list[AssistantFileReference] | None:
    """Resolve references in the Run's own filesystem on an output worker.

    Parse first so examples and ordinary links never open an SSH connection.
    A failed remote read cannot fall back to a file of the same name here.
    """
    if not content or not (markers := list(file_markers(content))):
        return None

    scope = OutputFileScope(cwd, permissions, attachment_store, ssh_directory)
    references: list[AssistantFileReference] = []
    # Repeated markers share the saved copy or the decision to link an oversized original.
    copies: dict[str, str | None] = {}
    connection: AbstractContextManager[SshOutputFiles | None]
    if ssh_directory is not None:
        from core.chat._ssh_output import ssh_output_files

        connection = ssh_output_files(ssh_directory, permissions)
    else:
        connection = nullcontext(None)
    ssh_errors: set[str] = set()
    try:
        with connection as remote:
            for marker in markers:
                try:
                    reference = _resolve_marker(marker, scope, remote, copies, ssh_errors)
                except OSError as exc:
                    if remote is not None:
                        ssh_errors.add(type(exc).__name__)
                    reference = _unavailable(marker)
                references.append(reference)
    except (OSError, PermissionDenied) as exc:
        # A failed connection makes every marker unavailable. A failed close
        # does not invalidate references already collected.
        if ssh_directory is None:
            raise
        ssh_errors.add(type(exc).__name__)
        if not references:
            references = [_unavailable(marker) for marker in markers]
    if ssh_errors:
        _LOGGER.warning(
            "SSH reply file resolution encountered errors (error_types=%s)",
            ",".join(sorted(ssh_errors)),
        )
    return references or None


def history_file_references(
    content: str, recorded: list[AssistantFileReference]
) -> list[AssistantFileReference]:
    """Fill unrecorded spans for display only, without resolving historical paths."""
    if content.count("file:") + content.count("attach:") <= len(recorded) and r"]\(" not in content:
        return recorded

    # Recorded spans win over a newer parse. Merge in source order so a
    # long list of files never scans the whole list for each new marker.
    pending = iter(sorted(recorded, key=lambda ref: (ref.line_index, ref.start_index)))
    current = next(pending, None)
    result = []
    lines = content.splitlines()
    for marker in file_markers(content):
        while current and (current.line_index, current.end_index) <= (marker.row, marker.start):
            result.append(current)
            current = next(pending, None)
        if current is None or (current.line_index, current.start_index) >= (marker.row, marker.end):
            result.append(_unavailable(marker))
            continue
        # An older Run could resolve the bare file: inside [label]\(...).
        # Include the wrapper in its display, retaining the exact source.
        line = lines[marker.row]
        if (
            marker.start < current.start_index
            and line[marker.start : current.start_index].endswith(r"]\(")
            and line[current.end_index : marker.end] in (")", r"\)")
        ):
            current = replace(
                current, start_index=marker.start, end_index=marker.end, label=marker.label
            )
    if current:
        result.append(current)
    result.extend(pending)
    return result


def _unavailable(marker: FileMarker) -> AssistantFileReference:
    path, end = marker.without_prose()
    return AssistantFileReference(
        marker.row, path, marker.start, end, label=marker.label, error="unavailable"
    )


def _resolve_marker(
    marker: FileMarker,
    scope: OutputFileScope,
    remote: SshOutputFiles | None,
    copies: dict[str, str | None],
    ssh_errors: set[str],
) -> AssistantFileReference:
    for candidate, end, line, heading in marker.candidates():
        try:
            file = (
                remote.resolve(candidate)
                if remote is not None
                else _resolve_regular_file(candidate, cwd=scope.cwd, permissions=scope.permissions)
            )
        except ValueError:
            return _unavailable(marker)
        if file is None:
            continue
        source = str(file) if isinstance(file, Path) else file.path
        resolved = AssistantFileReference(
            marker.row, source, marker.start, end, label=marker.label, line=line, heading=heading
        )
        if marker.attach:
            from core.attachments import AttachmentError, AttachmentTooLargeError

            if scope.attachment_store is None:
                return replace(resolved, error="unavailable")
            try:
                if source not in copies:
                    copies[source] = _save_copy(file, scope.attachment_store)
            except AttachmentTooLargeError:
                copies[source] = None
            except (OSError, ValueError, AttachmentError) as exc:
                if remote is not None and isinstance(exc, OSError):
                    ssh_errors.add(type(exc).__name__)
                return replace(resolved, error="unavailable")
            if (attachment_id := copies[source]) is not None:
                return replace(resolved, attachment_id=attachment_id)
        # Falling back to live HTML would also grant its preview directory.
        if isinstance(file, Path) and not _previewable(file, scope.permissions):
            return replace(resolved, error="too_large") if marker.attach else _unavailable(marker)
        if scope.ssh_directory is not None:
            return replace(resolved, ssh_directory=scope.ssh_directory.to_dict())
        return resolved
    return _unavailable(marker)


def _save_copy(file: Path | SshOutputFile, store: AttachmentStore) -> str:
    if isinstance(file, Path):
        with closing(open_canonical_file(file)) as handle:
            size = handle.status.st_size
            store.ensure_within_limit(size)
            data = handle.read(0, size + 1)
    else:
        with file.open() as (stream, status):
            size = status.size
            store.ensure_within_limit(size)
            data = stream.read(size + 1)
    if len(data) != size:
        raise OSError("File changed while saving a copy")
    return store.store_output(file.name, data).id


def _resolve_regular_file(
    candidate: str, *, cwd: Path | None, permissions: PermissionBoundary
) -> Path | None:
    try:
        path = Path(candidate).expanduser()
        if not path.is_absolute() and cwd is None:
            return None
        if not path.is_absolute():
            assert cwd is not None
            path = cwd / path
        if (refusal := permissions.check_path(path, "read")) is not None:
            # An exact grant may cover the file but not the spelling with
            # prose punctuation or a heading. Skip that spelling without
            # inspecting it. A hard refusal stops the whole marker.
            if refusal.reason == "not_permitted":
                return None
            raise PermissionError
        resolved = path.resolve(strict=True)
        if permissions.check_path(resolved, "read") is not None:
            raise PermissionError
        if sys.platform == "win32" and path.name.endswith(".") and not resolved.name.endswith("."):
            # Win32 strips trailing dots, so this is a path alias, not an exact
            # filename. Let marker parsing preserve the dot as prose instead.
            return None
        return resolved if is_file_strict(resolved) else None
    except FileNotFoundError, NotADirectoryError:
        return None
    except OSError as exc:
        # A trailing question mark or quote can be prose after a bare path.
        # Any access or I/O failure must stop before trying a different file.
        if sys.platform == "win32" and exc.winerror == 123:  # ERROR_INVALID_NAME
            return None
        raise
    except RuntimeError as exc:
        raise ValueError("Invalid file path") from exc


def _previewable(resolved: Path, permissions: PermissionBoundary) -> bool:
    """Whether a referenced file may open as the server presents it.

    The server opens an HTML file as a website preview of its folder
    (``FileDelivery.open_preview``), which never serves names starting with a
    dot. So the rules must permit reading that folder and refuse nothing below
    it but such names.
    """
    if not permissions.restricted or resolved.suffix.lower() not in _PREVIEWED_SUFFIXES:
        return True
    folder = resolved.parent
    if permissions.check_path(folder, "read") is not None:
        return False
    return all(
        any(segment.startswith(".") for segment in pattern.split("/"))
        for pattern in permissions.refusable_below(folder, "read")
    )
