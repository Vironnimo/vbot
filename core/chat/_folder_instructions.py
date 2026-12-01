"""Folder instructions: the instruction files of the subfolders an Agent works in.

When the calls of a Tool batch worked in a subfolder of the Working Project,
Chat persists one note per folder instruction file that governs those paths
(``core/projects/instructions.py``) right after the batch's Tool Results. The
notes visible since the latest Compaction checkpoint are the ledger: a file shown
there is not shown again, and a file a Compaction summarized away is shown again
the next time the Agent works in its folder. Each note keeps the file as it was
rendered then, so every later request repeats it byte for byte.
"""

from __future__ import annotations

import io
import json
import os
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from core.chat._message_history import effective_compaction_messages
from core.chat.messages import ChatMessage
from core.permissions import PermissionBoundary
from core.projects import FolderInstructions
from core.projects.instructions import SshFolderInstructions
from core.prompts.blocks import (
    INLINE_FILE_MAX_BYTES,
    ToolAvailability,
    oversized_file_frame,
    render_prompt_file,
    wrap_include_file,
)
from core.tools._tool_context import WorkedPath
from core.tools.file_state import FileRead, ssh_file_read
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

_LOGGER = get_logger("chat")
_SSH_CONDITIONS = LoggedConditions()
FOLDER_INSTRUCTIONS_NOTE_PREFIX = "[folder-instructions] "
_NOTE_VERSION = 1


@dataclass(frozen=True)
class FolderInstructionsNote:
    """One folder instruction file as the Agent received it."""

    # Absolute path of the file, the ledger key.
    file: str
    # The file and its folder relative to the repository, with ``/`` separators.
    label: str
    folder: str
    # The file as ``render_prompt_file`` framed it.
    text: str

    def note_content(self) -> str:
        payload = {
            "v": _NOTE_VERSION,
            "file": self.file,
            "label": self.label,
            "folder": self.folder,
            "text": self.text,
        }
        return FOLDER_INSTRUCTIONS_NOTE_PREFIX + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        )

    def reminder_text(self) -> str:
        return (
            f"Folder instructions for `{self.folder}/` from `{self.label}`. They apply to "
            "work in that folder and below; where they conflict with your Project Context "
            "or the instructions of an enclosing folder, follow them.\n\n"
            f"{self.text}"
        )


def is_folder_instructions_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(FOLDER_INSTRUCTIONS_NOTE_PREFIX)
    )


def folder_instructions_from_note(message: ChatMessage) -> FolderInstructionsNote | None:
    """Parse a ``[folder-instructions]`` note; ``None`` for other or malformed notes."""
    if not is_folder_instructions_note(message):
        return None
    assert isinstance(message.content, str)
    try:
        payload = json.loads(message.content.removeprefix(FOLDER_INSTRUCTIONS_NOTE_PREFIX))
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("v") != _NOTE_VERSION:
        return None
    fields = [payload.get(name) for name in ("file", "label", "folder", "text")]
    values = [value for value in fields if isinstance(value, str) and value]
    if len(values) != len(fields):
        return None
    file, label, folder, text = values
    return FolderInstructionsNote(file=file, label=label, folder=folder, text=text)


def folder_instruction_notes(
    finder: FolderInstructions | SshFolderInstructions,
    worked_paths: Sequence[WorkedPath],
    session_messages: list[ChatMessage],
    *,
    permissions: PermissionBoundary,
    tool_available: ToolAvailability,
    on_read: Callable[[FileRead], None] | None = None,
) -> list[ChatMessage]:
    """Return the notes for the folder instruction files *worked_paths* lead to.

    Files a note since the latest Compaction checkpoint already showed are left
    out, and so is a file that cannot be read or that *permissions* refuses to
    read (a deny rule, a link out of the readable area); one too large to inline
    shows its frame with the reader's notice. Blocking: reads the filesystem.
    """
    seen = {
        note.file
        for message in effective_compaction_messages(session_messages)
        if (note := folder_instructions_from_note(message)) is not None
    }
    if isinstance(finder, SshFolderInstructions):
        if permissions.restricted:
            return []
        remote_paths = [
            item[1]
            for item in worked_paths
            if isinstance(item, tuple)
            and item[0] == finder.target.host
            and item[1] != finder.target.path
        ]
        return _ssh_notes(
            finder, remote_paths, seen, tool_available=tool_available, on_read=on_read
        )
    notes: list[ChatMessage] = []
    local_paths = [path for path in worked_paths if isinstance(path, Path)]
    for file in finder.files_for(
        local_paths, seen=(Path(item) for item in seen if not item.startswith("ssh://"))
    ):
        if permissions.check_path(file, "read") is not None:
            continue
        label = _relative(file, finder.root)
        text = render_prompt_file(file, label, tool_available=tool_available, on_read=on_read)
        if text is None:
            continue
        note = FolderInstructionsNote(
            file=file.as_posix(),
            label=label,
            folder=_relative(file.parent, finder.root),
            text=text,
        )
        notes.append(ChatMessage.note(note.note_content()))
    return notes


def _ssh_notes(
    finder: SshFolderInstructions,
    paths: list[str],
    seen: set[str],
    *,
    tool_available: ToolAvailability,
    on_read: Callable[[FileRead], None] | None,
) -> list[ChatMessage]:
    if not paths:
        return []
    target = finder.target
    root = PurePosixPath(target.path)
    prefix = finder.key(root).rstrip("/") + "/"
    dir_key = ("dir", target.host, target.path)
    notes: list[ChatMessage] = []
    try:
        with target.sftp() as client:
            for file in finder.files_for(client, paths, seen=seen):
                file_key = ("file", target.host, str(file))
                # Read the canonical target we checked, independently of either
                # local paths or a subsequent retargeting of the instruction link.
                try:
                    actual = client.realpath(str(file))
                    if not finder.key(PurePosixPath(actual)).startswith(prefix):
                        continue
                    with client.open_read(actual) as stream:
                        info = stream.stat()
                        if not stat.S_ISREG(info.mode):
                            continue
                        with io.BufferedReader(stream) as reader:
                            data = reader.read(INLINE_FILE_MAX_BYTES + 1)
                    # Slice components, preserving the host's case even when its
                    # returned canonical root uses another case on Windows.
                    relative = PurePosixPath(*file.parts[len(root.parts) :])
                    label = relative.as_posix()
                    if len(data) > INLINE_FILE_MAX_BYTES:
                        text = oversized_file_frame(
                            label,
                            max(info.size, len(data)),
                            target.native_path(str(file)),
                            tool_available,
                        )
                    else:
                        content = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                        text = wrap_include_file(label, content)
                        if on_read is not None:
                            on_read(ssh_file_read(target, actual, data))
                except FileNotFoundError:
                    _SSH_CONDITIONS.ended(file_key)
                    continue
                except (PermissionError, UnicodeError) as error:
                    if _SSH_CONDITIONS.started(file_key, type(error).__name__):
                        _LOGGER.warning(
                            "Skipped unreadable SSH folder instruction file "
                            "(host=%s path=%s error=%s): %s",
                            target.host,
                            file,
                            type(error).__name__,
                            error,
                        )
                    continue
                if _SSH_CONDITIONS.ended(file_key):
                    _LOGGER.info(
                        "Loaded SSH folder instruction file again (host=%s path=%s)",
                        target.host,
                        file,
                    )
                note = FolderInstructionsNote(
                    file=finder.file_id(file),
                    label=label,
                    folder=relative.parent.as_posix(),
                    text=text,
                )
                notes.append(ChatMessage.note(note.note_content()))
    except OSError as error:
        # The Tool Results remain valid. An unread file can be tried by the next batch.
        if _SSH_CONDITIONS.started(dir_key, type(error).__name__):
            _LOGGER.warning(
                "SSH Project folder instructions could not be read (host=%s path=%s error=%s): %s",
                target.host,
                target.path,
                type(error).__name__,
                error,
            )
    else:
        if _SSH_CONDITIONS.ended(dir_key):
            _LOGGER.info(
                "SSH Project folder instructions available again (host=%s path=%s)",
                target.host,
                target.path,
            )
    return notes


def _relative(path: Path, root: Path) -> str:
    return Path(os.path.relpath(path, root)).as_posix()
