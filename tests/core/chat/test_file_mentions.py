"""Tests for @-mention file listing, snapshot expansion, and provider rendering."""

from __future__ import annotations

import asyncio
import io
import os
import stat
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from core.chat.content_blocks import (
    ContentBlock,
    FileMentionBlock,
    TextBlock,
    content_block_to_dict,
)
from core.chat.errors import ChatError
from core.chat.file_mentions import (
    MENTION_FILE_LIST_LIMIT,
    MENTION_INLINE_MAX_BYTES,
    MentionDirectory,
    MentionIndex,
    MentionRead,
    expand_file_mentions,
    file_mention_request_text,
    list_mention_directory,
    list_mention_files,
    record_mention_reads,
    resolve_mention_root,
)
from core.computers._sftp import SftpClient, SftpStat
from core.computers.ssh import SshDirectory
from core.projects import AgentResolutionError, AgentResolver, WorkingProjectMissingError
from core.sessions import SessionAddress, SessionNotFoundError, SessionWorkingProject
from core.tools.file_state import FileReadState, StaleReason
from core.utils.directory_listing import DirectoryListingError, ListingPathError
from tests.directory_links import link_directory

# ---------------------------------------------------------------------------
# list_mention_files / list_mention_directory
# ---------------------------------------------------------------------------


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("ssh", [False, True], ids=["local-roots", "ssh-hosts"])
async def test_index_on_another_root_remains_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ssh: bool
) -> None:
    blocked: Path | SshDirectory
    available: Path | SshDirectory
    if ssh:
        blocked, available = SshDirectory("busy", "/repo"), SshDirectory("available", "/repo")
    else:
        blocked, available = tmp_path / "busy", tmp_path / "available"
    loop = asyncio.get_running_loop()
    started: asyncio.Queue[None] = asyncio.Queue()
    resume = threading.Event()

    def scan(root: Path | SshDirectory, *_args: Any) -> MentionIndex:
        if root == blocked:
            loop.call_soon_threadsafe(started.put_nowait, None)
            assert resume.wait(3)
        return MentionIndex(("file.txt",), (), False)

    target = "core.chat._ssh_file_picker.list_index" if ssh else "core.chat.file_mentions._index"
    monkeypatch.setattr(target, scan)
    scans = [asyncio.create_task(list_mention_files(blocked)) for _ in range(2)]
    try:
        async with asyncio.timeout(2):
            for _ in scans:
                await started.get()
            assert (await list_mention_files(available)).files == ("file.txt",)
    finally:
        resume.set()
        await asyncio.gather(*scans)


@pytest.mark.asyncio
async def test_index_lists_hidden_files_and_respects_ignore_rules(tmp_path: Path) -> None:
    files = {
        ".git/HEAD": "ref: refs/heads/main\n",
        ".git/info/exclude": "excluded.txt\n",
        ".gitignore": "ignored/\n*.log\n",
        ".env": "x",
        "README.md": "x",
        "debug.log": "x",
        "excluded.txt": "x",
        "ignored/secret.txt": "x",
        "src/.gitignore": "generated.py\n",
        "src/app.py": "x",
        "src/generated.py": "x",
        "src/deep/mod.py": "x",
        "src/__pycache__/app.cpython-314.pyc": "x",
    }
    expected = [
        ".env",
        ".gitignore",
        "README.md",
        "src/.gitignore",
        "src/app.py",
        "src/deep/mod.py",
    ]
    if os.name != "nt":
        # Outside Windows a name can hold a line break; the index keeps it whole.
        files["src/line\nbreak.py"] = "x"
        expected.append("src/line\nbreak.py")
    _write(tmp_path, files)
    (tmp_path / "empty").mkdir()

    index = await list_mention_files(tmp_path)

    assert index == MentionIndex(
        files=tuple(expected), directories=("src", "src/deep"), truncated=False
    )
    assert await list_mention_files(tmp_path / "does-not-exist") == MentionIndex((), (), False)


@pytest.mark.asyncio
async def test_remote_mentions_browse_and_snapshot_the_operator_selected_tree(monkeypatch) -> None:
    directory = SshDirectory("lab", "/Repo", "windows")
    regular = SftpStat(3, stat.S_IFREG | 0o644, 100)
    link = SftpStat(0, stat.S_IFLNK | 0o777, 100)
    folder = SftpStat(0, stat.S_IFDIR, 100)
    client = Mock(spec=SftpClient)

    def canonical(path):
        if path.endswith("/link"):
            return "/elsewhere"
        if path.endswith("/loop"):
            raise OSError("symbolic link loop")
        return "/Repo" if path == directory.path else path.lower()

    def info(path, *, follow_symlinks=True):
        if path.endswith("/.ignore") or path.endswith("/.rgignore"):
            raise FileNotFoundError(path)
        return folder if path == directory.path else regular

    def read(path, *, limit):
        if path.endswith("/.rgignore"):
            raise ValueError("ignore file is too large")
        if path.endswith("/unreadable"):
            raise PermissionError("file access denied")
        if path.endswith("/growing"):
            raise ValueError("file grew past read limit")
        return b"ignored" if path.endswith("/.gitignore") else b"ssh"

    def children(path, *, limit):
        if path.endswith("/protected"):
            raise PermissionError("directory access denied")
        if path.endswith("/src"):
            return [("ignored", regular), ("main", regular)], False
        return [
            (".gitignore", regular),
            (".rgignore", regular),
            ("ignored", regular),
            ("note", regular),
            ("link", link),
            ("loop", link),
            ("protected", folder),
            ("src", folder),
        ], False

    client.realpath.side_effect = canonical
    client.stat.side_effect = info
    client.scandir.side_effect = children
    client.read_bytes.side_effect = read
    open_sftp = Mock(return_value=nullcontext(client))
    monkeypatch.setattr(SshDirectory, "sftp", open_sftp)
    assert (await list_mention_files(directory)).files == (
        ".gitignore",
        ".rgignore",
        "note",
        "src/main",
    )
    timeout = open_sftp.call_args.kwargs["timeout"]
    assert 0 < timeout <= 5
    listing = await list_mention_directory(directory, "")
    assert {item.name: item.ignored for item in listing.entries} == {
        ".gitignore": False,
        ".rgignore": False,
        "note": False,
        "ignored": True,
        "protected": False,
        "src": False,
    }
    client.scandir.reset_mock()
    listing = await list_mention_directory(directory, "src")
    assert {item.name: item.ignored for item in listing.entries} == {"main": False, "ignored": True}
    assert [call.args[0] for call in client.scandir.call_args_list] == ["/repo/src"]
    with pytest.raises(ListingPathError):
        await list_mention_directory(directory, "link")
    state = Mock(spec=FileReadState)
    captured: list[MentionRead] = []
    blocks = expand_file_mentions(
        "see @note",
        ["note", "unreadable", "loop", "growing"],
        root=directory,
        generation_id=None,
        file_state=state,
        on_read=captured.append,
    )
    assert isinstance(blocks, list) and isinstance(blocks[1], FileMentionBlock)
    assert blocks[1].text == "ssh"
    assert [b.status for b in blocks[2:] if isinstance(b, FileMentionBlock)] == [
        "unreadable",
        "unreadable",
        "too_large",
    ]
    record_mention_reads(state, "accepted-generation", captured)
    state.record_ssh_read.assert_called_with("accepted-generation", directory, "/repo/note", b"ssh")
    with pytest.raises(ListingPathError):
        expand_file_mentions(
            "see @link", ["link"], root=directory, generation_id=None, file_state=state
        )
    with monkeypatch.context() as small_index:
        from core.chat import _ssh_file_picker

        small_index.setattr(_ssh_file_picker, "MENTION_FILE_LIST_LIMIT", 2)
        client.scandir.side_effect = None
        client.scandir.return_value = ([("one", regular), ("two", regular)], False)
        assert await list_mention_files(directory) == MentionIndex(("one", "two"), (), False)
        client.scandir.return_value = ([("one", regular), ("two", regular)], True)
        assert (await list_mention_files(directory)).truncated
        # A partial index is usable, but a directory lookup interrupted
        # after reading the entries cannot establish a file's absence.
        clock = Mock(return_value=0)
        small_index.setattr(_ssh_file_picker, "time", SimpleNamespace(monotonic=clock))

        def delayed_scan(path, *, limit):
            clock.return_value = float("inf")
            return [], False

        client.scandir.side_effect = delayed_scan
        assert (await list_mention_files(directory)).truncated
        clock.return_value = 0
        with pytest.raises(DirectoryListingError) as timeout_error:
            await list_mention_directory(directory, "")
        assert timeout_error.value.reason == "timeout"
    client.scandir.side_effect = OSError("SSH disconnected")
    with pytest.raises(ChatError):
        await list_mention_files(directory)


@pytest.mark.asyncio
async def test_index_never_enters_directory_links(tmp_path: Path) -> None:
    root = tmp_path / "project"
    outside = tmp_path / "outside"
    _write(root, {"src/app.py": "print()"})
    _write(outside, {"secret.txt": "x"})
    link_directory(root / "linked", outside)

    index = await list_mention_files(root)

    assert (index.files, index.truncated) == (("src/app.py",), False)


@pytest.mark.asyncio
async def test_index_marks_truncation_at_the_file_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real cap must hold real repositories; the test lowers it to observe truncation.
    assert MENTION_FILE_LIST_LIMIT >= 1000
    monkeypatch.setattr("core.chat.file_mentions.MENTION_FILE_LIST_LIMIT", 3)
    _write(tmp_path, {f"file-{index}.txt": "x" for index in range(5)})

    index = await list_mention_files(tmp_path)

    assert len(index.files) == 3
    assert index.truncated is True


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Linux reports an approximate RSS in statm")
@pytest.mark.parametrize("mapped_mib", [2, 513])
async def test_picker_confirms_the_linux_memory_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapped_mib: int
) -> None:
    mib = 1024 * 1024
    monitor = SimpleNamespace(
        memory_info=lambda: SimpleNamespace(rss=600 * mib),
        memory_maps=lambda *, grouped: [SimpleNamespace(rss=mapped_mib * mib)],
    )
    monkeypatch.setattr("core.chat._file_picker.psutil.Process", lambda _pid: monitor)
    _write(tmp_path, {"notes.txt": "x"})
    if mapped_mib == 513:
        with pytest.raises(RuntimeError, match="search memory limit"):
            await list_mention_files(tmp_path)
    else:
        assert await list_mention_files(tmp_path) == MentionIndex(("notes.txt",), (), False)


@pytest.mark.asyncio
async def test_picker_reaps_a_child_that_closes_its_pipe_before_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A child can close its output, then stall before exiting. A partial index
    # keeps complete paths, but a partial ignore check must not mark files as included.
    class Child:
        pid = os.getpid()

        def __init__(self, *args: Any, **options: Any) -> None:
            self.stdout = io.BytesIO(b"seen\0") if options["stdout"] == subprocess.PIPE else None
            self.stderr = io.BytesIO() if options["stderr"] == subprocess.PIPE else None
            self.returncode: int | None = None
            children.append(self)

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            self.returncode = 1

        def wait(self, timeout: float) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired("rg", timeout)
            return self.returncode

    children: list[Child] = []
    monkeypatch.setattr("core.chat._file_picker.subprocess.Popen", Child)
    monkeypatch.setattr(
        "core.chat._file_picker.psutil.Process",
        lambda _pid: SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=0)),
    )
    assert await list_mention_files(tmp_path) == MentionIndex(("seen",), (), True)
    with pytest.raises(DirectoryListingError, match="did not answer in time"):
        await list_mention_directory(tmp_path, "")
    assert len(children) == 2
    assert all(child.returncode is not None for child in children)
    assert children[0].stdout is not None and children[0].stdout.closed
    assert children[1].stderr is not None and children[1].stderr.closed


@pytest.mark.parametrize(
    ("directory", "expected"),
    [
        pytest.param(
            "",
            [
                (".git", "directory", True),
                ("build", "directory", True),
                ("src", "directory", False),
                (".gitignore", "file", False),
                ("debug.log", "file", True),
            ],
            id="root",
        ),
        pytest.param(
            "src",
            [("gen", "directory", True), (".gitignore", "file", False), ("app.py", "file", False)],
            id="nested-ignore-file",
        ),
        pytest.param("build/out", [("bundle.js", "file", True)], id="inside-an-ignored-directory"),
    ],
)
@pytest.mark.asyncio
async def test_directory_lists_ignored_entries_and_marks_them(
    tmp_path: Path, directory: str, expected: list[tuple[str, str, bool]]
) -> None:
    _write(
        tmp_path,
        {
            ".git/HEAD": "ref: refs/heads/main\n",
            ".gitignore": "build/\n*.log\n",
            "build/out/bundle.js": "x",
            "debug.log": "x",
            "src/.gitignore": "gen/\n",
            "src/app.py": "x",
            "src/gen/types.py": "x",
        },
    )

    if os.name != "nt" and directory == "src":
        # A single skipped filename can span two lines in ripgrep's debug stream.
        _write(tmp_path, {"src/line\nbreak.log": "x"})
        expected = [*expected, ("line\nbreak.log", "file", True)]

    listed = await list_mention_directory(tmp_path, directory)

    assert [(entry.name, entry.kind, entry.ignored) for entry in listed.entries] == expected
    assert listed.truncated is False


@pytest.mark.asyncio
async def test_directory_of_a_missing_root_lists_as_empty(tmp_path: Path) -> None:
    assert await list_mention_directory(tmp_path / "missing", "") == MentionDirectory((), False)


# ---------------------------------------------------------------------------
# expand_file_mentions
# ---------------------------------------------------------------------------


def _expand(content: Any, mentions: list[str], root: Path, state: FileReadState) -> Any:
    return expand_file_mentions(content, mentions, root=root, generation_id="s1", file_state=state)


def test_no_mentions_returns_content_unchanged(tmp_path: Path) -> None:
    assert _expand("hello", [], tmp_path, FileReadState()) == "hello"


@pytest.mark.parametrize(
    ("name", "changed_during_read"),
    [("notes.md", False), ("notes.md", True), ("~/notes.md", False)],
    ids=["unchanged", "concurrent-edit", "literal-tilde"],
)
def test_inlines_text_file_and_stamps_a_session_scoped_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, changed_during_read: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    target = tmp_path / name
    target.parent.mkdir(exist_ok=True)
    target.write_text("line one\nline two\n", encoding="utf-8", newline="\n")
    state = FileReadState()
    if changed_during_read:
        read_bytes = Path.read_bytes

        def read_then_change(path: Path) -> bytes:
            raw = read_bytes(path)
            if path == target:
                target.write_text("unseen concurrent replacement", encoding="utf-8")
            return raw

        monkeypatch.setattr(Path, "read_bytes", read_then_change)

    result = _expand(f"check @{name}", [name], tmp_path, state)

    assert isinstance(result, list)
    assert result[0] == TextBlock(type="text", text=f"check @{name}")
    mention = result[1]
    assert isinstance(mention, FileMentionBlock)
    assert (mention.status, mention.path, mention.text) == (
        "inlined",
        name,
        "line one\nline two\n",
    )
    # The snapshot counts as a read: an edit without a prior read tool call
    # must pass the read-before-write guard, but only in this Session.
    assert state.check_stale("s1", target.resolve()) == (
        StaleReason.MODIFIED if changed_during_read else None
    )
    assert state.check_stale("other-session", target.resolve()) is not None


@pytest.mark.parametrize(
    ("name", "payload", "status", "size_bytes"),
    [
        ("gone.txt", None, "missing", None),
        ("big.txt", b"x" * 50, "too_large", 50),
        ("image.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "not_text", None),
    ],
    ids=["missing", "too-large", "not-text"],
)
def test_unreadable_mentions_degrade_without_a_read_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    payload: bytes | None,
    status: str,
    size_bytes: int | None,
) -> None:
    # Source files must comfortably inline; the cap exists for logs and dumps.
    assert MENTION_INLINE_MAX_BYTES >= 64 * 1024
    if status == "too_large":
        monkeypatch.setattr("core.chat.file_mentions.MENTION_INLINE_MAX_BYTES", 10)
    target = tmp_path / name
    if payload is not None:
        target.write_bytes(payload)
    state = FileReadState()

    result = _expand(f"@{name}", [name], tmp_path, state)

    mention = result[1]
    assert isinstance(mention, FileMentionBlock)
    assert (mention.status, mention.text) == (status, None)
    if size_bytes is not None:
        assert mention.size_bytes == size_bytes
    # Not stamped: the Agent has not seen this content.
    assert state.check_stale("s1", target.resolve()) is not None


def test_duplicate_and_blank_mentions_collapse(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")

    result = _expand("@a.txt twice @a.txt", ["a.txt", "a.txt", "  "], tmp_path, FileReadState())

    assert isinstance(result, list)
    assert len(result) == 2


def test_block_content_keeps_existing_blocks(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    existing: list[ContentBlock] = [TextBlock(type="text", text="see @a.txt")]

    result = _expand(existing, ["a.txt"], tmp_path, FileReadState())

    assert result[0] is existing[0]
    assert isinstance(result[1], FileMentionBlock)


# ---------------------------------------------------------------------------
# file_mention_request_text
# ---------------------------------------------------------------------------


def test_inlined_request_text_carries_origin_framing_and_content(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8", newline="\n")
    mention = _expand("@app.py", ["app.py"], tmp_path, FileReadState())[1]
    assert isinstance(mention, FileMentionBlock)

    text = file_mention_request_text(content_block_to_dict(mention))

    assert "@app.py" in text
    assert "attached automatically" in text
    assert "snapshot" in text
    assert text.endswith("value = 1\n")


@pytest.mark.parametrize(
    ("block", "expected_parts"),
    [
        (
            {"type": "file_mention", "path": "big.log", "status": "too_large", "size_bytes": 999},
            ("big.log", "999", "read"),
        ),
        ({"type": "file_mention", "path": "img.png", "status": "not_text"}, ("img.png", "read")),
        (
            {"type": "file_mention", "path": "gone.txt", "status": "missing"},
            ("gone.txt", "did not exist"),
        ),
        (
            {"type": "file_mention", "path": "closed", "status": "unreadable"},
            ("closed", "could not be read"),
        ),
    ],
    ids=["too-large", "not-text", "missing", "unreadable"],
)
def test_degraded_request_text_names_the_file_and_the_next_step(
    block: dict[str, Any], expected_parts: tuple[str, ...]
) -> None:
    text = file_mention_request_text(block)

    for part in expected_parts:
        assert part in text


# ---------------------------------------------------------------------------
# resolve_mention_root
# ---------------------------------------------------------------------------


class _FakeProject:
    ssh_directory = None

    def __init__(self, cwd: str) -> None:
        self.cwd = cwd


class _FakeProjects:
    """The single Project ``vbot``, whose repo is *cwd*."""

    def __init__(self, cwd: str) -> None:
        self._cwd = cwd

    def exists(self, project_id: str) -> bool:
        return project_id == "vbot"

    def get(self, project_id: str) -> _FakeProject:
        if project_id != "vbot":
            raise KeyError(project_id)
        return _FakeProject(self._cwd)


class _FakeAgent:
    def __init__(self, agent_id: str, workspace: str, root_project_id: str | None) -> None:
        self.id = agent_id
        self.workspace = workspace
        self.root_project_id = root_project_id


class _SessionProjects:
    """Session store double: the working Project each existing Session stores."""

    def __init__(self, projects: dict[str, str | None]) -> None:
        self._projects = projects

    def working_project(self, address: SessionAddress) -> SessionWorkingProject:
        if address.session_id not in self._projects:
            raise SessionNotFoundError(f"session does not exist: {address.session_id}")
        return SessionWorkingProject(address.project_id or self._projects[address.session_id])


class _FakeResolver:
    """Serves one Agent; the working-Project policy is the real resolver's."""

    def __init__(
        self, agent: _FakeAgent, projects: _FakeProjects, sessions: _SessionProjects
    ) -> None:
        self._agent = agent
        self._working_projects = AgentResolver(
            cast(Any, None),
            cast(Any, projects),
            cast(Any, None),
            dict,
            sessions=cast(Any, sessions),
        )

    def resolve_agent(self, project_id: str | None, agent_id: str, **options: Any) -> Any:
        return self._agent

    def resolve_working_project(self, project_id: str | None, agent: Any, **options: Any) -> Any:
        return self._working_projects.resolve_working_project(project_id, agent, **options)


class _FakeStorage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir


class _FakeRuntime:
    def __init__(
        self,
        *,
        projects: _FakeProjects,
        agent: _FakeAgent,
        data_dir: Path,
        session_projects: dict[str, str | None],
    ) -> None:
        self.projects = projects
        self.chat_sessions = _SessionProjects(session_projects)
        self.agent_resolver = _FakeResolver(agent, projects, self.chat_sessions)
        self.storage = _FakeStorage(data_dir)


def _runtime(
    tmp_path: Path,
    *,
    agent_id: str = "main",
    workspace: str,
    root_project_id: str | None,
    session_projects: dict[str, str | None] | None = None,
) -> Any:
    (tmp_path / "repo").mkdir()
    return cast(
        Any,
        _FakeRuntime(
            projects=_FakeProjects(str(tmp_path / "repo")),
            agent=_FakeAgent(agent_id, workspace, root_project_id),
            data_dir=tmp_path,
            session_projects=session_projects or {},
        ),
    )


@pytest.mark.parametrize(
    ("agent_id", "project_id", "workspace", "root_project_id", "options", "expected"),
    [
        ("builder", "vbot", "workspace", None, {}, "repo"),
        ("main", None, "workspace", None, {}, "workspace"),
        ("main", None, "workspace", "vbot", {}, "repo"),
        ("main", None, "workspace", "vbot", {"working_project_id": None}, "workspace"),
        ("main", None, "workspace", None, {"working_project_id": "vbot"}, "repo"),
        ("main", None, "workspace", None, {"session_id": "in-vbot"}, "repo"),
        ("main", None, "workspace", "vbot", {"session_id": "in-workspace"}, "workspace"),
        ("main", None, "", None, {}, "agents/main/workspace"),
    ],
    ids=[
        "project-cwd",
        "identity-workspace",
        "draft-in-the-default-project",
        "draft-in-the-workspace",
        "draft-in-a-project",
        "session-in-a-project",
        "session-in-the-workspace",
        "no-workspace-data-dir",
    ],
)
def test_mention_root_follows_the_working_project(
    tmp_path: Path,
    agent_id: str,
    project_id: str | None,
    workspace: str,
    root_project_id: str | None,
    options: dict[str, Any],
    expected: str,
) -> None:
    runtime = _runtime(
        tmp_path,
        agent_id=agent_id,
        workspace=str(tmp_path / workspace) if workspace else "",
        root_project_id=root_project_id,
        session_projects={"in-vbot": "vbot", "in-workspace": None},
    )

    assert resolve_mention_root(runtime, agent_id, project_id, **options) == tmp_path / expected


@pytest.mark.parametrize(
    ("root_project_id", "options", "remove_repo", "error"),
    [
        ("missing", {}, False, AgentResolutionError),
        (None, {"session_id": "in-removed"}, False, WorkingProjectMissingError),
        ("vbot", {}, True, ChatError),
    ],
    ids=["missing-default-project", "missing-session-project", "missing-cwd"],
)
def test_mention_root_never_falls_back_to_the_workspace(
    tmp_path: Path,
    root_project_id: str | None,
    options: dict[str, Any],
    remove_repo: bool,
    error: type[Exception],
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = _runtime(
        tmp_path,
        workspace=str(workspace),
        root_project_id=root_project_id,
        session_projects={"in-removed": "removed"},
    )
    if remove_repo:
        (tmp_path / "repo").rmdir()

    with pytest.raises(error):
        resolve_mention_root(runtime, "main", None, **options)
