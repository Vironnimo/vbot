"""Read local and SSH directory entries, applying local visibility and response limits."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from core.computers.ssh import SshError
from core.tools import _programmatic_results as bridge
from core.tools import _read_programmatic as program
from core.tools._read_listing import _entry_name, _listing_name
from core.tools._read_text import render_directory_listing
from core.tools._refused_notes import listing_note
from core.tools._ssh_files import SshFile
from core.tools.file_state import os_error_reason
from core.tools.tools import JsonObject, ToolContext, tool_failure, tool_success


@dataclass(frozen=True)
class _RemoteEntry:
    name: str
    mode: int
    st_size: int | None

    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)

    def stat(self) -> _RemoteEntry:
        return self


def _list_ssh_directory(
    resolved: SshFile, arguments: JsonObject, label: str, context: ToolContext
) -> JsonObject:
    entries = []
    for name, attributes in resolved.files.client.listdir_attr(str(resolved)):
        if stat.S_ISLNK(attributes.mode):
            try:
                attributes = (resolved / name).info()
            except SshError:
                raise
            except OSError:
                # SFTP v3 can report a target error without a specific errno.
                entries.append(_RemoteEntry(name, attributes.mode, None))
                continue
        entries.append(_RemoteEntry(name, attributes.mode, attributes.size))
    try:
        if context.programmatic:
            return tool_success(program.directory_data(entries, arguments, label))
        return tool_success(render_directory_listing(entries, arguments, label).data())
    except ValueError as error:
        return tool_failure("invalid_arguments", str(error))


def _list_directory(
    resolved: Path,
    arguments: JsonObject,
    label: str,
    context: ToolContext,
    scandir: Callable[[Path], AbstractContextManager[Iterator[os.DirEntry[str]]]],
) -> JsonObject:
    """List a directory's entries; reading a directory never counts as reading a file.

    Entries the permission rules refuse to read are left out and named in a note.
    """
    try:
        with scandir(resolved) as scan:
            if context.programmatic and "limit" not in arguments and "offset" not in arguments:
                # Every direct name must appear either in content or among the
                # denied entries. Stop before retaining an oversized listing.
                entries = []
                available = bridge.MAX_RESPONSE_BYTES
                for entry in scan:
                    available -= len(_listing_name(entry.name).encode("utf-8")) + 1
                    if available < 0:
                        return bridge.result_too_large()
                    entries.append(entry)
            else:
                entries = list(scan)
    except OSError as error:
        return tool_failure(
            "file_read_error",
            f"Could not list {label}: {os_error_reason(error)}. "
            "Check directory access before retrying.",
        )
    readable = context.permissions.readable_entries(resolved, entries)
    root = context.path_target(arguments["path"], access="read")
    known = {entry.path for entry in readable}
    readable.extend(
        entry
        for entry in entries
        if entry.path not in known
        and context.permission_access.listing_read_allowed(root / entry.name, root)
    )
    kept = {entry.path for entry in readable}
    # Folders first: when the note counts the rest, it still names what holds the most.
    hidden = sorted(
        (_entry_name(entry) for entry in entries if entry.path not in kept),
        key=lambda name: (not name.endswith("/"), name.casefold()),
    )
    hidden = [_listing_name(name) for name in hidden]
    try:
        if context.programmatic:
            return tool_success(program.directory_data(readable, arguments, label, hidden))
        page = render_directory_listing(
            readable, arguments, label, note=listing_note(hidden) if hidden else ""
        )
    except ValueError as error:
        return tool_failure("invalid_arguments", str(error))
    return tool_success(page.data())
