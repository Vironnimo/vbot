"""Resolve batch paths and validate entries again as earlier steps take effect."""

from __future__ import annotations

import os
from pathlib import Path

from core.computers.ssh import SshOutcomeUnknown
from core.permissions import PermissionDenied
from core.tools._change_effects import ChangeBatch, _error_data
from core.tools._patch_entries import _entry_path, _resolve
from core.tools._patch_syntax import _PatchError
from core.tools._ssh_files import FileTarget, SshFile, SshFiles
from core.tools._tool_context import _local_path_text, _path_argument
from core.tools.tools import JsonObject, ToolContext

_FOLDER_PATH = 'it ends with "{separator}", so it names a folder, not a file. '


def _folder_problem(name: str, *, ssh: SshFiles | None, creating: bool) -> str | None:
    """Keep the folder intent that constructing a Path would discard."""
    windows = ssh.directory.platform == "windows" if ssh else os.name == "nt"
    text = str(_path_argument(name, windows=windows))
    if ssh is None:
        text = _local_path_text(text, windows=windows) or text
    separators = "/\\" if windows else "/"
    suffix = text[-2:] if text.endswith(".") else text[-1:]
    if not suffix or suffix[0] not in separators:
        return None
    reason = _FOLDER_PATH.format(separator=suffix)
    if creating:
        return (
            reason + f'Add the file name after "{text}"; missing folders are created with the file'
        )
    return reason + "Send the path of the file to change"


def _same_entry(context: ToolContext, left: str, right: str, batch: ChangeBatch) -> bool:
    """Compare the entries named by adjacent Delete and Add without following a final link."""
    if left == right:
        return True
    try:
        source = _resolve(context, left, access="write", follow_final_link=False, ssh=batch.ssh)
        target = _resolve(context, right, access="write", follow_final_link=False, ssh=batch.ssh)
        if (
            isinstance(source, Path)
            and isinstance(target, Path)
            and source == target
            and str(source) != str(target)
        ):
            try:
                return os.path.samestat(source.lstat(), target.lstat())
            except FileNotFoundError:
                return False
        return source == target
    except _PatchError, PermissionDenied, OSError:
        # An unusable spelling has its own recorded resolution failure.
        return False


def _move_destination_error(
    context: ToolContext,
    batch: ChangeBatch,
    source_name: str,
    target_name: str,
    locked: set[FileTarget],
    overlaps: set[FileTarget],
) -> JsonObject | None:
    """Refuse an unusable move destination before any hunk changes the source."""
    try:
        target = _current_path(
            context, target_name, entry=True, destination=True, locked=locked, ssh=batch.ssh
        )
        if target in overlaps:
            raise _PatchError("overlapping_paths", path=target)
        source = _current_path(
            context, source_name, entry=True, destination=False, locked=locked, ssh=batch.ssh
        )
        if isinstance(target, SshFile):
            if target == source:
                return None
            target.info(follow_links=False)
        else:
            info = target.lstat()
            if (
                isinstance(source, Path)
                and source == target
                and os.path.samestat(source.lstat(), info)
            ):
                return None
        raise _PatchError("destination_exists", path=target)
    except FileNotFoundError:
        return None
    except SshOutcomeUnknown:
        raise
    except (_PatchError, OSError, PermissionDenied) as error:
        return _error_data(error, batch)


def _current_path(
    context: ToolContext,
    name: str,
    *,
    entry: bool,
    destination: bool,
    locked: set[FileTarget],
    ssh: SshFiles | None,
) -> FileTarget:
    """Resolve ``name`` as the filesystem stands now, after the patch's earlier steps.

    A Delete or Move earlier in the patch can remove or rename a link, so a later
    Add at that name creates a file there instead of writing to the old target.
    """
    path = _resolve(context, name, access="write", ssh=ssh)
    if entry:
        path = _entry_path(context, name, path, destination=destination, ssh=ssh)
    if path not in locked:
        raise _PatchError("path_redirected", path=name)
    return path
