"""Memory file encoding and guarded replacement for an interrupted revert."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Sequence
from pathlib import Path

from core.memory import _revert_journal as journal
from core.memory._definitions import (
    _BULLET_PREFIX,
    _MAX_FILE_BYTES,
    MemoryError,
    MemoryRevertIncompleteError,
    MemoryScope,
    memory_file,
)
from core.tools.file_state import FileRead
from core.utils.atomic import atomic_write_bytes, sync_directory
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.paths import model_path


def _read_entries(path: Path) -> list[str]:
    """Read a memory file's entries — its optionally indented bullet lines, in order.

    The file holds only entries now (no preamble, no section heading), so every
    line whose left-stripped content starts with ``- `` is an entry and anything
    else is ignored. A not-yet-created file reads as no entries — lazy ownership:
    the file is created only on the first write. A file that cannot be read, or
    whose content is not UTF-8 text, raises :class:`MemoryError`.
    """
    return _decode_entries(path, _read_file(path))


def _read_file(
    path: Path,
    *,
    on_read: Callable[[FileRead], None] | None = None,
    on_status: Callable[[os.stat_result], None] | None = None,
) -> bytes | None:
    """Return a memory file's content, or ``None`` when it does not exist yet."""
    try:
        with path.open("rb") as handle:
            status = os.fstat(handle.fileno())
            stamp = (status.st_mtime, status.st_size)
            content = handle.read(_MAX_FILE_BYTES + 1)
            if on_status is not None:
                on_status(status)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MemoryError(
            f"failed to read memory file {model_path(path)}: {_os_error_text(exc)}"
        ) from exc
    if len(content) > _MAX_FILE_BYTES:
        raise MemoryError(
            f"Memory file {model_path(path)} exceeds the {_MAX_FILE_BYTES // 1024} KiB limit. "
            "Nothing was changed. Inspect and shorten this file with file tools or a text "
            "editor before using Memory again."
        )
    if on_read is not None:
        on_read((path.resolve(), stamp))
    return content


def _decode_entries(path: Path, content: bytes | None) -> list[str]:
    """Return the entries in a memory file's *content*; a missing file has none."""
    if content is None:
        return []
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise MemoryError(f"failed to read memory file {model_path(path)}: {exc}") from exc
    return _parse_entries(text)


def _parse_entries(text: str) -> list[str]:
    entries = [
        _strip_entry_bullet(line)
        for line in text.splitlines()
        if line.lstrip().startswith(_BULLET_PREFIX)
    ]
    return [entry for entry in entries if entry]


def _strip_entry_bullet(line: str) -> str:
    # Entries are normalized to a single line and written behind a "- " prefix, so a
    # leading-dash entry round-trips by stripping the prefix exactly once. No "\-"
    # unescaping: nothing writes it, and replacing it would corrupt literal "\-" content.
    return line.lstrip().removeprefix(_BULLET_PREFIX).strip()


def _write_entries(path: Path, entries: list[str]) -> None:
    # LF on every platform: the file is vBot-owned data, and reading accepts any line ending.
    _write_memory_file(path, _render_entries_file(entries))


def _write_memory_file(path: Path, text: str) -> None:
    try:
        atomic_write_bytes(path, text.encode("utf-8"))
    except OSError as exc:
        raise MemoryError(
            f"failed to write memory file {model_path(path)}: {_os_error_text(exc)}"
        ) from exc


def _os_error_text(error: OSError) -> str:
    """Return the OS reason without the path, which the error spells natively."""
    return error.strerror or str(error)


def _identity(status: os.stat_result) -> journal.FileIdentity:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


def _workspace_identity(path: Path) -> journal.WorkspaceIdentity | None:
    try:
        status = stat_or_none(path)
    except OSError as error:
        raise MemoryError("The Memory undo could not verify the Workspace.") from error
    if status is None:
        return None
    if not stat.S_ISDIR(status.st_mode):
        raise MemoryError("The Workspace no longer holds the Memory files.")
    return status.st_dev, status.st_ino


def _revert_file(path: Path) -> tuple[bytes | None, journal.FileIdentity | None]:
    """Capture the bytes and opened file's identity for compare-before-replace."""
    try:
        before = stat_or_none(path, follow_symlinks=False)
        if before is None:
            return None, None
        if is_link_status(before) or not stat.S_ISREG(before.st_mode):
            raise MemoryError(f"The Memory undo requires an ordinary file at {model_path(path)}.")
        opened: list[os.stat_result] = []
        content = _read_file(path, on_status=opened.append)
        after = stat_or_none(path, follow_symlinks=False)
    except OSError as error:
        raise MemoryError(f"The Memory undo could not verify {model_path(path)}.") from error
    if (
        content is None
        or after is None
        or is_link_status(after)
        or _identity(before) != _identity(opened[0])
        or _identity(before) != _identity(after)
    ):
        raise MemoryError(f"The Memory file {model_path(path)} changed during the undo.")
    return content, _identity(before)


def _scope_matches_after(path: Path, item: journal.RevertScope) -> bool:
    """Return whether a scope already has the intended bytes or can be written."""
    content, identity = _revert_file(path)
    if content == _render_entries_file(item.entries).encode("utf-8"):
        return True
    if (content, identity) == (item.original, item.identity):
        return False
    raise MemoryError(f"The Memory file {model_path(path)} changed during the undo.")


def _scope_states(workspace: Path, intent: journal.RevertIntent) -> dict[MemoryScope, bool]:
    if intent.workspace is not None and _workspace_identity(workspace) != intent.workspace:
        raise MemoryError("The Workspace changed while a Memory undo was pending.")
    return {
        item.scope: _scope_matches_after(memory_file(workspace, item.scope), item)
        for item in intent.scopes
    }


def _write_scopes(
    workspace: Path, intent: journal.RevertIntent, applied: dict[MemoryScope, bool]
) -> tuple[MemoryScope, ...]:
    """Apply the remaining writes and compensate this attempt if a write fails."""
    attempted: list[journal.RevertScope] = []
    try:
        for item in intent.scopes:
            if applied[item.scope]:
                continue
            path = memory_file(workspace, item.scope)
            if _scope_matches_after(path, item):
                applied[item.scope] = True
                continue
            # A durability failure can follow the successful atomic replacement.
            # Include this attempt; restoring unchanged original bytes is a no-op.
            attempted.append(item)
            _write_entries(path, list(item.entries))
    except Exception as failure:
        for item in attempted:
            try:
                _restore_file(
                    memory_file(workspace, item.scope),
                    item.original,
                    _render_entries_file(item.entries).encode("utf-8"),
                )
            except MemoryError:
                applied[item.scope] = True
        unrestored = [item.scope for item in intent.scopes if applied[item.scope]]
        if unrestored:
            raise MemoryRevertIncompleteError(unrestored, failure) from failure
        raise
    return tuple(item.scope for item in intent.scopes)


def _restore_file(path: Path, content: bytes | None, written: bytes) -> None:
    """Restore our write only while no newer outside change has replaced it."""
    current, _ = _revert_file(path)
    if current == content:
        return
    if current != written:
        raise MemoryError(f"memory file changed before it could be restored: {path}")
    try:
        if content is None:
            path.unlink(missing_ok=True)
            sync_directory(path.parent)
        else:
            atomic_write_bytes(path, content)
    except OSError as exc:
        raise MemoryError(f"failed to restore memory file {path}: {exc}") from exc


def _render_entries_file(entries: Sequence[str]) -> str:
    """Render the on-disk memory file: one ``- `` bullet per entry, nothing else.

    An empty entry list renders an empty file — the last ``remove`` leaves the file
    present but empty, which reads back as no entries.
    """
    if not entries:
        return ""
    lines = [f"{_BULLET_PREFIX}{_escape_entry_content(entry)}" for entry in entries]
    return "\n".join(lines) + "\n"


def _escape_entry_content(content: str) -> str:
    return content.replace("\n", " ").replace("\r", " ").strip()
