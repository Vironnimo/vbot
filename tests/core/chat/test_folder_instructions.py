"""Contracts of folder instruction notes: their ledger and their rendering."""

from __future__ import annotations

import io
import stat
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

from core.chat import ChatMessage
from core.chat._folder_instructions import (
    FOLDER_INSTRUCTIONS_NOTE_PREFIX,
    folder_instruction_notes,
)
from core.chat.wire_shaping import note_request_messages
from core.computers._sftp import SftpClient, SftpStat
from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.projects import FolderInstructions
from core.projects.instructions import SshFolderInstructions
from core.tools.file_state import ssh_file_read


def test_a_compaction_makes_shown_folder_instructions_due_again(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "AGENTS.md").write_text("App <rules>", encoding="utf-8")
    finder = FolderInstructions.for_project(tmp_path, [])
    worked = [tmp_path / "app" / "main.py"]

    def notes(history: list[ChatMessage]) -> list[ChatMessage]:
        return folder_instruction_notes(
            finder,
            worked,
            history,
            permissions=PermissionBoundary.UNRESTRICTED,
            tool_available=lambda _: False,
        )

    [note] = notes([])
    assert notes([note]) == []
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Summary", projection=[], compacted_token_count=10
    )
    assert [again.content for again in notes([note, checkpoint])] == [note.content]

    # The note renders as a System Reminder; a malformed one is left out.
    malformed = ChatMessage.note(FOLDER_INSTRUCTIONS_NOTE_PREFIX + "{")
    [request] = note_request_messages([malformed, note])
    content = str(request["content"])
    assert content.count("<system-reminder>") == 1
    assert "Folder instructions for `app/` from `app/AGENTS.md`." in content
    assert '<file name="app/AGENTS.md">\nApp <rules>\n</file>' in content


def test_ssh_folder_notes_follow_the_project_and_only_stamp_shown_remote_bytes(monkeypatch):
    target = SshDirectory("devbox", "/app")
    finder = SshFolderInstructions(target, ("manual/AGENTS.md",))
    files = {
        "/app/AGENTS.md": b"root",
        "/app/src/AGENTS.md": b"Outer rules\r\n",
        "/app/src/ui/CLAUDE.md": b"Inner rules",
        "/app/src/ui/GEMINI.md": b"shadowed",
        "/app/src/ui/widget": b"work",
        "/app/manual/AGENTS.md": b"already loaded",
        "/app/node_modules/lib/AGENTS.md": b"package",
        "/elsewhere/AGENTS.md": b"foreign",
    }

    class Handle(io.BytesIO):
        def stat(self):
            return SftpStat(self.getbuffer().nbytes, stat.S_IFREG | 0o644, 0)

    def info(path):
        if path in files:
            return SftpStat(len(files[path]), stat.S_IFREG | 0o644, 0)
        if any(name.startswith(path + "/") for name in files):
            return SftpStat(0, stat.S_IFDIR | 0o755, 0)
        raise FileNotFoundError(path)

    client = Mock(spec=SftpClient)
    client.stat.side_effect = info
    client.realpath.side_effect = lambda path: (
        "/elsewhere/AGENTS.md" if path == "/app/link/AGENTS.md" else path
    )
    client.open_read.side_effect = lambda path: Handle(files[path])
    connection = Mock(return_value=nullcontext(client))
    monkeypatch.setattr(SshDirectory, "sftp", connection)
    reads = []
    worked = [
        (target.host, "/app/src/ui/widget"),
        (target.host, "/app/src/ui"),
        (target.host, "/app/manual"),
        (target.host, "/app/link/file"),
        (target.host, "/app/node_modules/lib/file"),
        ("another", "/app/foreign"),
    ]

    def notes(history, *, paths=worked):
        return folder_instruction_notes(
            finder,
            paths,
            history,
            permissions=PermissionBoundary.UNRESTRICTED,
            tool_available=lambda _: True,
            on_read=reads.append,
        )

    assert notes([], paths=[("other", "/app/src/ui/widget"), Path("server-file")]) == []
    assert (
        folder_instruction_notes(
            finder,
            worked,
            [],
            permissions=Mock(spec=PermissionBoundary, restricted=True),
            tool_available=lambda _: True,
        )
        == []
    )
    connection.assert_not_called()
    outer, inner = notes([])
    assert "Outer rules" in str(outer.content) and "Inner rules" in str(inner.content)
    assert "ssh://devbox/app/src/ui/CLAUDE.md" in str(inner.content)
    assert reads == [
        ssh_file_read(target, path, files[path])
        for path in (
            "/app/src/AGENTS.md",
            "/app/src/ui/CLAUDE.md",
        )
    ]
    assert notes([outer, inner]) == []
    assert len(reads) == 2
    assert len(notes([], paths=[(target.host, "/app/src/ui/CLAUDE.md")])) == 1
