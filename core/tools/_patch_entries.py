"""Filesystem entries an apply_patch call observes, resolves, and renames.

Add and Update change file content, so their paths resolve through links to the
target file. Delete and Move act on the named directory entry: a final symbolic
link or Windows junction is deleted or moved itself, never its target. A snapshot
records a regular file's bytes and permission bits, or a link by its target text,
so drift checks compare exactly the entry a later step would change.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from core.tools._patch_syntax import _PatchError, quoted
from core.tools._ssh_files import FileStamp, FileTarget, SshFile, SshFiles, content_stamp
from core.tools._tool_context import PathResolveAccess, UnusablePathError, is_link_entry
from core.tools.tools import ToolContext


@dataclass(frozen=True)
class _Snapshot:
    payload: bytes | None
    mode: int | None = None
    link: str | None = None
    stamp: FileStamp | None = field(default=None, compare=False)

    @property
    def exists(self) -> bool:
        return self.payload is not None or self.link is not None


_ABSENT = _Snapshot(None)


def _snapshot(path: FileTarget) -> _Snapshot:
    try:
        if isinstance(path, SshFile):
            remote = path.info(follow_links=False)
            if stat.S_ISLNK(remote.mode):
                return _Snapshot(None, link=path.files.client.readlink(str(path)))
            if not stat.S_ISREG(remote.mode):
                raise _PatchError(
                    "not_a_file",
                    template="directory" if stat.S_ISDIR(remote.mode) else None,
                    path=path,
                )
            payload = path.read_bytes()
            return _Snapshot(payload, stat.S_IMODE(remote.mode), stamp=content_stamp(payload))
        info = path.lstat()
    except FileNotFoundError:
        return _ABSENT
    if is_link_entry(path):
        return _Snapshot(None, link=os.readlink(path))
    if not stat.S_ISREG(info.st_mode):
        raise _PatchError(
            "not_a_file", template="directory" if stat.S_ISDIR(info.st_mode) else None, path=path
        )
    try:
        payload = path.read_bytes()
    except OSError as error:
        # A failed read of the opened file names no file, unlike a failed open.
        if error.filename is None:
            error.filename = str(path)
        raise
    # Capture the stamp before the read, just as the read Tool does.
    return _Snapshot(payload, stat.S_IMODE(info.st_mode), stamp=(info.st_mtime, info.st_size))


def _resolve(
    context: ToolContext,
    path: str,
    *,
    access: PathResolveAccess,
    follow_final_link: bool = True,
    ssh: SshFiles | None = None,
) -> FileTarget:
    if "\x00" in path:
        raise _PatchError("invalid_path", template="nul_path", where=quoted(path))
    try:
        if ssh is not None:
            return ssh.resolve(path, access=access, follow_final_link=follow_final_link)
        if context.ssh_directory is not None:
            raise RuntimeError("The SSH file connection is unavailable.")
        return context.resolve_path(path, access=access, follow_final_link=follow_final_link)
    except UnusablePathError as error:
        raise _PatchError("invalid_path", path=path, reason=error.reason) from error
    except (ValueError, OSError, RuntimeError) as error:
        raise _PatchError("invalid_path", path=path, reason=str(error)) from error


def _entry_path(
    context: ToolContext,
    name: str,
    content: FileTarget,
    *,
    destination: bool,
    ssh: SshFiles | None = None,
) -> FileTarget:
    """Return the entry a Delete/Move names instead of the file behind a final link.

    A move destination keeps its requested final-name spelling, so a rename that
    only changes letter case still names a different entry on Windows.
    """
    entry = _resolve(context, name, access="write", follow_final_link=False, ssh=ssh)
    linked = entry.is_link() if isinstance(entry, SshFile) else is_link_entry(entry)
    return entry if destination or linked else content


def _renames_entry(source: FileTarget, destination: FileTarget, snapshot: _Snapshot) -> bool:
    """Return whether a move must rename the entry instead of copying content.

    A link moves as itself. A destination naming the same entry with another
    spelling (a case-only rename on Windows) cannot be copied onto its source.
    """
    return snapshot.link is not None or (source == destination and source.name != destination.name)


def _rename_entry(
    source: FileTarget, destination: FileTarget, before: dict[FileTarget, _Snapshot]
) -> None:
    """Rename ``source`` to ``destination`` after rechecking both entries.

    Precondition failures raise ``_PatchError`` before any effect; an ``OSError``
    means the rename itself did not happen.
    """
    snapshot = before[source]
    if not snapshot.exists:
        raise _PatchError("file_not_found", path=source)
    if destination != source:
        if before[destination].exists:
            raise _PatchError("destination_exists", path=destination)
    elif (
        isinstance(source, Path)
        and isinstance(destination, Path)
        and os.path.lexists(destination)
        and not os.path.samestat(os.lstat(source), os.lstat(destination))
    ):
        # A case-sensitive directory can hold both spellings as distinct files.
        raise _PatchError("destination_exists", path=destination)
    if isinstance(destination, SshFile):
        destination.make_parents()
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
    for path, expected in before.items():
        if _snapshot(path) != expected:
            raise _PatchError("file_changed", path=path)
    if isinstance(source, SshFile):
        source.files.client.rename(str(source), str(destination))
    else:
        os.rename(source, destination)


def _observe_renamed(destination: FileTarget, expected: _Snapshot) -> _Snapshot:
    """Verify a completed rename: same entry, now listed under the new spelling."""
    actual = _snapshot(destination)
    entries = (
        destination.files.client.listdir(str(destination.parent))
        if isinstance(destination, SshFile)
        else os.listdir(destination.parent)
    )
    if actual != expected or destination.name not in entries:
        raise _PatchError("file_changed", path=destination)
    return actual
