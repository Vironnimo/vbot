"""Working-directory identity, server-side OpenSSH invocation, and SFTP bounds."""

import base64
import errno
import io
import os
import shlex
import shutil
import stat
from contextlib import nullcontext
from pathlib import Path
from subprocess import Popen, TimeoutExpired, check_output
from typing import override
from unittest.mock import MagicMock

import paramiko
import pytest
from paramiko import sftp
from paramiko.message import Message

from core.computers import _ssh_process, ssh
from core.computers._sftp import open_sftp
from core.computers.policy import working_directory_execution
from core.computers.ssh import SftpClient, SshDirectory, SshError, SshOutcomeUnknown, SshSetupError


def test_ssh_directory_separates_remote_path_and_host_identity() -> None:
    root = SshDirectory.from_dict({"host": "alice@dev", "path": "/srv/repo"})
    other = SshDirectory(root.host, "/other")
    assert SshDirectory.from_dict(root.to_dict()) == root
    assert root.computer_id == other.computer_id != SshDirectory("bob@dev", other.path).computer_id
    observed = SshDirectory(root.host, root.path, os_name="macOS")
    grant = {"computer_id": root.computer_id, "ssh_directory": root.to_dict()}
    assert working_directory_execution(grant, observed)["computer_id"] == root.computer_id
    assert root.resolve("link/../name") == "/srv/repo/link/../name"
    assert root.resolve(r"path\name") == r"/srv/repo/path\name"
    assert root.resolve("D:/notes") == "/srv/repo/D:/notes"
    literal = SshDirectory.from_dict({"host": "dev", "path": r"/a:\b"})
    assert literal.path == literal.display_path == r"/a:\b"
    assert root.resolve("~/notes", home=literal.path) == r"/a:\b/notes"
    windows = SshDirectory("dev", r"C:\code\project", "windows")
    assert windows.path == "/C:/code/project"
    assert windows.resolve(r"D:\data\file") == "/D:/data/file"
    assert windows.resolve("/D:") == windows.resolve("D:/") == "/D:/"
    assert windows.resolve("/D:/file") == "/D:/file"
    assert windows.resolve(r"~\file") == "~/file"
    assert windows.resolve(r"~\file", home="/C:/Users/dev") == "/C:/Users/dev/file"
    assert root.resolve("./~/file") == "/srv/repo/~/file"
    with pytest.MonkeyPatch.context() as patch:
        files = MagicMock(spec=SftpClient)
        files.realpath.return_value = "/home/dev"
        patch.setattr(SshDirectory, "sftp", lambda self: nullcontext(files))
        assert root.resolve_workdir("~/projects") == "/home/dev/projects"
        files.realpath.assert_called_once_with(".")
    for ambiguous in ["/Windows/System32", r"\Windows", "/D:relative", "D:relative", "D:"]:
        with pytest.raises(ValueError):
            windows.resolve(ambiguous)
    assert SshDirectory("win", "C:/", "windows").path == "/C:/"
    assert SshDirectory("win", r"/a:\b", "windows").path == "/a:/b"
    assert SshDirectory("win", r"C:\pending").path == "/C:/pending"
    for host in ["user@domain.example@dev", "user@[::1]", "fe80::2%eth0", "[::ffff:192.0.2.1]"]:
        target = SshDirectory(host, root.path)
        assert SshDirectory.from_dict(target.to_dict()).host == host
    for host in [
        "-F",
        "dev host",
        "dev;bad",
        "user:password@dev",
        "dev\nname",
        "[::1",
        "deadbeef%x",
        "::1]",
        "[dev]",
        "::::",
        "user@@dev",
        "user@domain@-F",
        "[::1%bad zone]",
    ]:
        with pytest.raises(ValueError):
            SshDirectory(host, root.path)
    with pytest.raises(ValueError):
        root.resolve("ssh://other/etc/config")
    with pytest.raises(ValueError):
        SshDirectory.from_dict({"host": "dev", "path": "relative"})


def test_shell_and_pty_use_a_verified_target_and_no_local_project_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(ssh, "_ssh_executable", lambda: "/system/ssh")
    monkeypatch.setenv("VBOT_TEST_CREDENTIAL", "should-stay-local")
    monkeypatch.setenv("SSH_ASKPASS", "project-helper")
    root = SshDirectory("dev", "/repo with spaces/O'Reilly")
    command = "git diff -- 'one file'"
    argv = root.shell_argv(command, pty=True)
    assert argv[:1] == ["/system/ssh"] and argv[-4:-1] == ["-tt", "--", "dev"]
    assert {
        "StrictHostKeyChecking=yes",
        "ForwardAgent=no",
        "PermitLocalCommand=no",
        "ClearAllForwardings=yes",
        "EscapeChar=none",
        "ControlPath=none",
    } <= set(argv)
    assert "VBOT_TEST_CREDENTIAL" not in ssh.ssh_client_env()
    assert "SSH_ASKPASS" not in ssh.ssh_client_env()
    argument = "O'Reilly\\\\folder!\nlast\n"
    login_command = root.program_argv("printf", ["%s", argument])[-1]
    assert "\n" not in login_command
    if os.name == "posix":
        folder = tmp_path / "O'Reilly!"
        folder.mkdir()
        target = SshDirectory("dev", str(folder))
        command = 'printf "%s\\n" "$PWD"\n' + "printf %s " + shlex.quote(argument)
        for shell in ("sh", "bash", "fish", "csh", "tcsh"):
            if login := shutil.which(shell):
                output = check_output([login, "-c", target.shell_argv(command)[-1]])
                assert output == f"{folder}\n{argument}".encode()
                assert (
                    check_output([login, "-c", target.program_argv("printf", ["%s", argument])[-1]])
                    == argument.encode()
                )
    windows = SshDirectory("win", "C:/O\u2019Neill", "windows")
    args = windows.program_argv("program.exe", ["", 'one"quote', "two three"])
    source = base64.b64decode(args[-1].split()[-1]).decode("utf-16le")
    assert windows.path not in source
    assert '"" one\\"quote "two three"' in source
    assert "UseShellExecute = $false" in source
    interactive = windows.shell_argv(None, pty=True)[-1]
    setup = base64.b64decode(interactive.split()[-1]).decode("utf-16le")
    assert "-NoExit" in interactive and "catch" in setup and "exit 1" in setup


@pytest.mark.parametrize(
    ("canonical", "posix_reply", "shell_checks", "expected", "os_name"),
    [
        ("/real/work", b"vbot-ssh-shell\nLinux", [True], "linux", "Linux"),
        ("/real/work", b"vbot-ssh-shell\nDarwin", [True], "linux", "macOS"),
        ("/real/work", b"vbot-ssh-shell\nother", [True], "linux", "POSIX"),
        ("/D:/real/work", None, [True, True], "windows", "Windows"),
        ("/work", None, [False], None, None),
        ("/work", b"vbot-ssh-shell", [False], None, None),
    ],
)
def test_checked_requires_sftp_and_shell_to_reach_the_observed_directory(
    monkeypatch, canonical, posix_reply, shell_checks, expected, os_name
) -> None:
    candidate = SshDirectory("test-host", "/requested")
    files = MagicMock(spec=SftpClient)
    files.realpath.return_value = canonical
    files.stat.return_value.mode = stat.S_IFDIR
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(files))
    monkeypatch.setattr(ssh, "_ssh_executable", lambda: "/system/ssh")
    probe = MagicMock(side_effect=shell_checks)
    posix = MagicMock(return_value=posix_reply)
    monkeypatch.setattr(_ssh_process, "probe_output", posix)
    monkeypatch.setattr(_ssh_process, "probe_command", probe)
    if expected is None:
        with pytest.raises(SshSetupError) as failure:
            candidate.checked()
        assert failure.value.reason == ("shell" if posix_reply is None else "directory")
    else:
        checked = candidate.checked()
        assert (checked.host, checked.path, checked.platform) == (
            candidate.host,
            canonical,
            expected,
        )
        assert checked.os_name == SshDirectory.from_dict(checked.to_dict()).os_name == os_name
        older = SshDirectory.from_dict(checked.identity_dict())
        assert checked == older and hash(checked) == hash(older)
        argv = probe.call_args.args[0]
        if expected == "windows":
            script = base64.b64decode(argv[-1].split()[-1]).decode("utf-16le")
            assert checked.display_path in script
        else:
            assert checked.path in argv[-1]
    files.realpath.assert_called_once_with(candidate.path)
    files.stat.assert_called_once_with(canonical)
    assert probe.call_count == len(shell_checks)

    files.stat.return_value.mode = stat.S_IFREG
    probe.reset_mock()
    with pytest.raises(SshSetupError) as failure:
        candidate.probe()
    assert failure.value.reason == "directory"
    probe.assert_not_called()

    files.stat.side_effect = PermissionError(errno.EACCES, "untrusted SFTP diagnostic")
    with pytest.raises(SshSetupError) as failure:
        candidate.checked()
    assert failure.value.reason == "directory"
    assert "untrusted SFTP diagnostic" not in str(failure.value)
    probe.assert_not_called()


def _ssh_process_double(monkeypatch, stdout=b"", stderr=b"", code=0):
    process = MagicMock(spec=Popen)
    process.stdin = MagicMock()
    process.stdin.write.side_effect = len
    process.stdout = io.BytesIO(stdout)
    rfd, wfd = os.pipe()
    process.stderr = os.fdopen(rfd, "rb")
    with os.fdopen(wfd, "wb") as diagnostic:
        diagnostic.write(stderr)
    process.wait.return_value = code
    process.poll.return_value = None
    monkeypatch.setattr(_ssh_process.subprocess, "Popen", lambda *args, **kwargs: process)
    return process


def test_probe_checks_status_marker_and_output_bound(monkeypatch) -> None:
    for output, code, ok in [
        (b"test\n", 0, True),
        (b"test", 2, False),
        (b"test" + b" " * 4093, 0, False),
    ]:
        process = _ssh_process_double(monkeypatch, output, code=code)
        assert _ssh_process.probe_command(["ssh"], b"test", request=b"setup") is ok
        process.stdin.write.assert_called_once_with(b"setup")
        assert process.stdout.closed and process.stderr.closed


@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        (b"Host key verification failed.", "host_key"),
        (b"test-host: Permission denied (publickey).", "authentication"),
        (b"Load key identity-file: Permission denied", "connection"),
        (b"ssh: Could not resolve hostname test-host", "reachability"),
        (b"ssh: connect to host test-host port 22: Connection refused", "reachability"),
        (b"ssh: connect to host test-host port 22: Connection timed out", "reachability"),
        (b"subsystem request failed on channel 0", "sftp"),
        (b"unexpected connection close", "connection"),
    ],
)
def test_setup_reports_a_safe_reason_for_openssh_failure(monkeypatch, diagnostic, reason) -> None:
    target = SshDirectory("test-host", "/srv/project")
    monkeypatch.setattr(ssh, "_ssh_executable", lambda: "/system/ssh")
    origin = "the vBot server account operator on server-machine"
    monkeypatch.setattr(ssh, "_ssh_setup_origin", lambda: origin)
    secret = b"private-key-path-or-remote-banner"
    _ssh_process_double(monkeypatch, stderr=diagnostic + b"\n" + secret, code=255)
    with pytest.raises(SshSetupError) as failure:
        target.checked()
    assert failure.value.reason == reason
    assert secret.decode() not in str(failure.value)
    if reason in {"host_key", "authentication", "reachability", "connection"}:
        assert origin in str(failure.value)


def test_setup_reports_client_startup_failure_without_local_path_details(monkeypatch) -> None:
    target = SshDirectory("test-host", "/srv/project")
    monkeypatch.setattr(ssh, "_ssh_executable", lambda: "/system/ssh")
    start = MagicMock(side_effect=FileNotFoundError("local-private-key-directory"))
    monkeypatch.setattr(_ssh_process.subprocess, "Popen", start)
    with pytest.raises(SshSetupError) as failure:
        target.checked()
    assert failure.value.reason == "client"
    assert "local-private-key-directory" not in str(failure.value)


def test_pipe_failure_keeps_classified_diagnostics_and_releases_pipes(monkeypatch) -> None:
    process = _ssh_process_double(
        monkeypatch, stderr=b"Host key verification failed: private data\n"
    )
    process.stdin.write.side_effect = OSError(errno.EINVAL, "closed Windows CRT pipe")
    process.stdin.close.side_effect = OSError(errno.EINVAL, "closed Windows CRT pipe")
    with _ssh_process.open_ssh(["ssh"], timeout=10) as channel:
        with pytest.raises(SshError) as failure:
            channel.send(b"request")
        assert "known_hosts" in str(failure.value) and "private data" not in str(failure.value)
        with pytest.raises(SshError):
            channel.recv(1)
        channel._expire()
        with pytest.raises(SshError) as timed_out:
            channel.recv(1)
        assert str(timed_out.value) != str(failure.value)
    assert process.stdout.closed and process.stderr.closed
    process.stdin.close.assert_called()

    _ssh_process_double(
        monkeypatch, stderr=b"Load key identity-file: Permission denied\n", code=255
    )
    with _ssh_process.open_ssh(["ssh"], timeout=10) as channel:
        with pytest.raises(SshError) as failure:
            channel.recv(1)
        assert "authentication" not in str(failure.value)

    # A local helper still holding the writing end cannot strand teardown.
    process = _ssh_process_double(monkeypatch)
    process.stderr.close()
    reader, writer = os.pipe()
    process.stderr = os.fdopen(reader, "rb")
    with os.fdopen(writer, "wb"):
        with _ssh_process.open_ssh(["ssh"], timeout=10):
            pass
        assert process.stderr.closed


def _packet(kind: int, body: Message) -> bytes:
    packet = bytes([kind]) + bytes(body)
    return len(packet).to_bytes(4) + packet


@pytest.mark.parametrize("end", ["eof", "stalled", "error"])
def test_sftp_process_exits_on_eof_and_aborts_promptly_on_failure(monkeypatch, end) -> None:
    process = _ssh_process_double(monkeypatch, _packet(sftp.CMD_VERSION, Message().add_int(3)))
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        if timeout is not None:
            assert process.stdin.close.called
            if end == "stalled":
                raise TimeoutExpired("ssh", timeout)
        process.poll.return_value = 0
        return 0

    process.wait.side_effect = wait
    with pytest.raises(ValueError) if end == "error" else nullcontext(), open_sftp(["ssh"]):
        if end == "error":
            raise ValueError("read failed")
    if end == "error":
        assert waits == [None]
    else:
        assert 0 < waits[0] <= 1
        assert waits[1:] == ([None] if end == "stalled" else [])
    assert process.kill.call_count == (end != "eof")
    assert process.stdout.closed and process.stderr.closed


def _status(request: int, code: int) -> bytes:
    return _packet(
        sftp.CMD_STATUS,
        Message().add_int(request).add_int(code).add_string("status").add_string(""),
    )


@pytest.mark.parametrize(
    "operation, failure",
    [
        (sftp.CMD_WRITE, "pipe"),
        (sftp.CMD_WRITE, _status(2, sftp.SFTP_CONNECTION_LOST)),
        (sftp.CMD_WRITE, _status(2, sftp.SFTP_NO_CONNECTION)),
        (sftp.CMD_WRITE, _packet(sftp.CMD_HANDLE, Message().add_int(2))),
        (sftp.CMD_CLOSE, _packet(sftp.CMD_STATUS, Message().add_int(3))),
        (sftp.CMD_EXTENDED, _packet(sftp.CMD_NAME, Message().add_int(1))),
    ],
    ids=["pipe", "lost", "no-connection", "invalid-write", "missing-close-code", "invalid-rename"],
)
def test_interrupted_wire_mutation_preserves_uncertain_outcome_without_cleanup(
    monkeypatch, operation, failure
) -> None:
    packets = _packet(sftp.CMD_VERSION, Message().add_int(3))
    expected = [sftp.CMD_INIT]
    if operation != sftp.CMD_EXTENDED:
        packets += _packet(sftp.CMD_HANDLE, Message().add_int(1).add_string("opened"))
        expected.append(sftp.CMD_OPEN)
    if operation == sftp.CMD_CLOSE:
        packets += _status(2, sftp.SFTP_OK)
        expected.append(sftp.CMD_WRITE)
    if failure != "pipe":
        packets += failure
    process = _ssh_process_double(monkeypatch, packets)
    sent = []

    def write(packet):
        sent.append(packet[4])
        if failure == "pipe" and packet[4] == sftp.CMD_WRITE:
            raise OSError(errno.EINVAL, "closed Windows CRT pipe")
        return len(packet)

    process.stdin.write.side_effect = write
    process.stdin.close.side_effect = OSError(errno.EINVAL, "closed Windows CRT pipe")
    with open_sftp(["ssh"]) as files:
        with pytest.raises(SshOutcomeUnknown):
            if operation == sftp.CMD_EXTENDED:
                files.replace("/temporary", "/target")
            else:
                files.write_bytes("/temporary", b"data", exclusive=True)
        with pytest.raises(SshError):
            files.stat("/target")
    assert sent == [*expected, operation]


def _reply(*values: str) -> Message:
    message = Message()
    for value in values:
        message.add_string(value)
    return Message(bytes(message))


@pytest.mark.parametrize("failure", ["broken_pipe", "invalid_packet"])
@pytest.mark.parametrize("directory", [False, True])
def test_broken_sftp_releases_open_handles_without_further_requests(
    monkeypatch, failure, directory
) -> None:
    packets = _packet(sftp.CMD_VERSION, Message().add_int(3))
    packets += _packet(sftp.CMD_HANDLE, Message().add_int(1).add_string("file"))
    if directory:
        packets += _packet(sftp.CMD_HANDLE, Message().add_int(2).add_string("directory"))
    if failure == "invalid_packet":
        packets += _packet(sftp.CMD_HANDLE, Message().add_int(3 if directory else 2))
    process = _ssh_process_double(monkeypatch, packets)
    with open_sftp(["ssh"]) as client:
        with client.open_read("/file") as stream:
            with pytest.raises(SshError):
                if directory:
                    client.scandir("/dir", limit=2)
                else:
                    stream.read(1)
            with pytest.raises(SshError):
                client.stat("/another-file")
        assert stream.closed
    sent = [call.args[0][4] for call in process.stdin.write.call_args_list]
    expected = [sftp.CMD_OPENDIR, sftp.CMD_READDIR] if directory else [sftp.CMD_READ]
    assert sent == [sftp.CMD_INIT, sftp.CMD_OPEN, *expected]
    process.kill.assert_called_once()
    process.wait.assert_called_once_with()


def test_sftp_bounded_directory_read_closes_partial_listing() -> None:
    names = Message()
    names.add_int(3)
    for name in [".", "alpha", "beta"]:
        names.add_string(name)
        names.add_string(name)
        attrs = paramiko.SFTPAttributes()
        attrs.st_mode, attrs.st_size = stat.S_IFREG | 0o600, 3
        attrs.st_atime = attrs.st_mtime = 1
        attrs._pack(names)  # type: ignore[attr-defined]
    wire = MagicMock(spec=paramiko.SFTPClient)
    wire._request.side_effect = [
        (sftp.CMD_HANDLE, _reply("directory")),
        (sftp.CMD_NAME, Message(bytes(names))),
        (sftp.CMD_STATUS, Message()),
    ]
    entries, truncated = SftpClient(wire).scandir("/repo", limit=1)
    assert [(name, info.size) for name, info in entries] == [("alpha", 3)]
    assert truncated
    assert wire._request.call_args.args == (sftp.CMD_CLOSE, b"directory")

    for read_status, expected in [
        (EOFError(), PermissionError),
        (FileNotFoundError(), FileNotFoundError),
    ]:
        wire._request.side_effect = [
            (sftp.CMD_HANDLE, _reply("directory")),
            read_status,
            PermissionError("close refused"),
        ]
        with pytest.raises(expected):
            SftpClient(wire).scandir("/repo", limit=1)
        assert wire._request.call_args.args == (sftp.CMD_CLOSE, b"directory")


@pytest.mark.parametrize("mode", ["raw", "bounded", "rb", "r"])
@pytest.mark.parametrize("read_status", [sftp.SFTP_PERMISSION_DENIED, sftp.SFTP_EOF])
def test_sftp_read_reports_first_failure_and_closes_once(monkeypatch, mode, read_status) -> None:
    from core.tools._ssh_files import SshFile, SshFiles

    packets = _packet(sftp.CMD_VERSION, Message().add_int(3))
    packets += _packet(sftp.CMD_HANDLE, Message().add_int(1).add_string("file"))
    read_id = 2
    if mode == "bounded":
        attrs = paramiko.SFTPAttributes()
        attrs.st_size = attrs.st_atime = attrs.st_mtime = 1
        attrs.st_mode = stat.S_IFREG | 0o600
        reply = Message().add_int(2)
        attrs._pack(reply)  # type: ignore[attr-defined]
        packets += _packet(sftp.CMD_ATTRS, reply)
        read_id += 1
    packets += _status(read_id, read_status) + _status(read_id + 1, sftp.SFTP_NO_SUCH_FILE)
    process = _ssh_process_double(monkeypatch, packets)
    expected = PermissionError if read_status == sftp.SFTP_PERMISSION_DENIED else FileNotFoundError
    with pytest.raises(expected), open_sftp(["ssh"]) as files:
        if mode == "bounded":
            files.read_bytes("/file", limit=3)
        elif mode == "raw":
            with files.open_read("/file") as raw:
                raw.read(3)
        else:
            path = SshFile(SshFiles(SshDirectory("test", "/"), files), "/file")
            with path.open(mode) as stream:
                stream.read(3)
    sent = [call.args[0][4] for call in process.stdin.write.call_args_list]
    assert sent[-2:] == [sftp.CMD_READ, sftp.CMD_CLOSE] and sent.count(sftp.CMD_CLOSE) == 1


def test_sftp_reader_setup_closes_its_input_without_masking_the_failure() -> None:
    class Handle(io.BytesIO):
        @override
        def close(self) -> None:
            super().close()
            raise PermissionError("close refused")

    raw = Handle()
    with pytest.raises(ValueError):
        ssh.buffer_sftp_read(raw, buffer_size=0)
    assert raw.closed
    snapshot = Handle()
    with pytest.raises(LookupError):
        ssh.decode_sftp_read(snapshot, encoding="unknown-codec")
    assert snapshot.closed


def test_sftp_write_observes_close_failure_and_never_replays_lost_mutation() -> None:
    wire = MagicMock(spec=paramiko.SFTPClient)
    client = SftpClient(wire)
    wire._request.side_effect = [
        (sftp.CMD_HANDLE, _reply("file")),
        (sftp.CMD_STATUS, Message()),
        PermissionError("closed with error"),
    ]
    with pytest.raises(PermissionError):
        client.write_bytes("/tmp/new", b"data", exclusive=True)
    first = wire._request.call_args_list[0].args
    assert first[2] & sftp.SFTP_FLAG_EXCL and first[3].st_mode == 0o600
    wire.remove.assert_called_once_with("/tmp/new")
    wire.posix_rename.side_effect = SshError("link lost after request")
    with pytest.raises(SshOutcomeUnknown):
        client.replace("/tmp/new", "/repo/target")
    wire.posix_rename.assert_called_once_with("/tmp/new", "/repo/target")
