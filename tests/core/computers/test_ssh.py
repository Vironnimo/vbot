"""Working-directory identity, server-side OpenSSH invocation, and SFTP bounds."""

import base64
import shlex
import stat
from unittest.mock import MagicMock

import paramiko
import pytest
from paramiko import sftp
from paramiko.message import Message

from core.computers import ssh
from core.computers._sftp import SftpClient
from core.computers.ssh import SshDirectory, SshError, SshOutcomeUnknown


def test_ssh_directory_separates_remote_path_and_host_identity() -> None:
    root = SshDirectory.from_dict({"host": "alice@dev", "path": "/srv/repo"})
    other = SshDirectory(root.host, "/other")
    assert SshDirectory.from_dict(root.to_dict()) == root
    assert root.computer_id == other.computer_id != SshDirectory("bob@dev", other.path).computer_id
    assert root.resolve("link/../name") == "/srv/repo/link/../name"
    assert root.resolve(r"path\name") == r"/srv/repo/path\name"
    assert root.resolve("D:/notes") == "/srv/repo/D:/notes"
    windows = SshDirectory("dev", r"C:\code\project", "windows")
    assert windows.path == "/C:/code/project"
    assert windows.resolve(r"D:\data\file") == "/D:/data/file"
    assert SshDirectory("win", "C:/", "windows").path == "/C:/"
    for host in ["-F", "dev host", "dev;bad", "user:password@dev", "dev\nname"]:
        with pytest.raises(ValueError):
            SshDirectory(host, root.path)
    with pytest.raises(ValueError):
        root.resolve("ssh://other/etc/config")
    with pytest.raises(ValueError):
        SshDirectory.from_dict({"host": "dev", "path": "relative"})


def test_shell_and_pty_use_a_verified_target_and_no_local_project_environment(
    monkeypatch: pytest.MonkeyPatch,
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
    assert shlex.split(shlex.split(argv[-1])[2]) == [
        "cd",
        "-P",
        "--",
        root.path,
        "&&",
        "exec",
        "bash",
        "-c",
        command,
    ]
    assert "VBOT_TEST_CREDENTIAL" not in ssh.ssh_client_env()
    assert "SSH_ASKPASS" not in ssh.ssh_client_env()
    windows = SshDirectory("win", "C:/O\u2019Neill", "windows")
    args = windows.program_argv("program.exe", ["", 'one"quote', "two three"])
    source = base64.b64decode(args[-1].split()[-1]).decode("utf-16le")
    assert windows.path not in source
    assert '"" one\\"quote "two three"' in source
    assert "UseShellExecute = $false" in source
    interactive = windows.shell_argv(None, pty=True)[-1]
    setup = base64.b64decode(interactive.split()[-1]).decode("utf-16le")
    assert "-NoExit" in interactive and "catch" in setup and "exit 1" in setup


def _reply(*values: str) -> Message:
    message = Message()
    for value in values:
        message.add_string(value)
    return Message(bytes(message))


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
