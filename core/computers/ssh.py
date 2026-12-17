"""An operator-selected directory on an SSH host reached by the server account."""

from __future__ import annotations

import base64
import hashlib
import ntpath
import os
import posixpath
import re
import shlex
import socket
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from ipaddress import IPv6Address
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ._sftp import SftpClient as SftpClient
    from ._sftp import SftpStat as SftpStat
    from ._sftp import buffer_sftp_read as buffer_sftp_read
    from ._sftp import decode_sftp_read as decode_sftp_read


def __getattr__(name: str) -> Any:
    if name in {"SftpClient", "SftpStat", "buffer_sftp_read", "decode_sftp_read"}:
        from . import _sftp

        return getattr(_sftp, name)
    raise AttributeError(name)


type SshPlatform = Literal["linux", "windows"]
type SshShell = Literal["bash", "powershell"]
type SshSetupReason = Literal[
    "client",
    "host_key",
    "authentication",
    "reachability",
    "connection",
    "sftp",
    "directory",
    "shell",
]

# Host aliases can be expanded into commands by an operator's OpenSSH config.
# Restrict both username and host to literal connection identifiers.
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_DRIVE = re.compile(r"^/?[A-Za-z]:[/\\]")
_UNIX_NAMES = {
    b"Linux": "Linux",
    b"Darwin": "macOS",
    b"FreeBSD": "FreeBSD",
    b"OpenBSD": "OpenBSD",
    b"NetBSD": "NetBSD",
    b"SunOS": "Solaris",
    b"AIX": "AIX",
    b"DragonFly": "DragonFly BSD",
}
_OPTIONS = (
    "BatchMode=yes",
    "ConnectionAttempts=1",
    "ConnectTimeout=10",
    "StrictHostKeyChecking=yes",
    "VerifyHostKeyDNS=no",
    "UpdateHostKeys=no",
    "ControlMaster=no",
    "ControlPath=none",
    "ControlPersist=no",
    "ForkAfterAuthentication=no",
    "ClearAllForwardings=yes",
    "ForwardAgent=no",
    "ForwardX11=no",
    "Tunnel=no",
    "PermitLocalCommand=no",
    "EscapeChar=none",
    "RemoteCommand=none",
    "StdinNull=no",
    "ProxyCommand=none",
    "KnownHostsCommand=none",
    "AddKeysToAgent=no",
    "ServerAliveInterval=10",
    "ServerAliveCountMax=2",
    "LogLevel=ERROR",
)


class SshError(OSError):
    """SSH, SFTP, remote path or session capability failure."""


class SshTransportError(SshError):
    """A fixed transport diagnosis shared with the operator setup check."""

    def __init__(self, reason: SshSetupReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class SshSetupError(SshError):
    """A setup refusal with a safe operator hint and a stable reason."""

    def __init__(self, reason: SshSetupReason, host: str, *, hint: str | None = None) -> None:
        super().__init__(hint if hint is not None else _ssh_setup_hint(reason, host))
        self.reason = reason


class SshOutcomeUnknown(SshError):  # noqa: N818 (the outcome, not a remote refusal)
    """A connection failed after a mutating operation began."""


def _ssh_setup_origin() -> str:
    try:
        if sys.platform == "win32":
            account = os.getlogin()
        else:
            import pwd

            account = pwd.getpwuid(os.getuid()).pw_name
    except OSError, KeyError:
        account = ""
    try:
        computer = socket.gethostname()
    except OSError:
        computer = ""
    origin = "the vBot server account"
    if account:
        origin += f" {account}"
    if computer:
        origin += f" on {computer}"
    return origin


def _ssh_setup_hint(reason: SshSetupReason, host: str) -> str:
    if reason == "sftp":
        return f"vBot could not use SFTP on {host}. Check that the SSH account can open SFTP."
    if reason == "directory":
        return (
            f"vBot could not use that directory on {host}. Check that it is an absolute path "
            "to an existing directory and that the SSH account can access it."
        )
    if reason == "shell":
        return (
            f"vBot could not confirm shell access on {host}. Check that the SSH account allows "
            "remote commands and can run Bash or Windows PowerShell without extra startup output."
        )
    origin = _ssh_setup_origin()
    if reason == "client":
        return (
            "vBot could not use OpenSSH. Check that the system SSH client is installed "
            f"and can run under {origin}."
        )
    if reason == "host_key":
        return (
            f"OpenSSH could not verify the host key for {host}. Confirm its fingerprint with a "
            f"trusted source before adding or updating the key in known_hosts for {origin}."
        )
    if reason == "authentication":
        return (
            f"OpenSSH could not sign in to {host} without prompting. Check the SSH user and "
            f"IdentityFile in OpenSSH configuration for {origin}, or make the correct key "
            "available through its SSH agent."
        )
    if reason == "reachability":
        return (
            f"OpenSSH could not reach {host}. Check the SSH alias and port for {origin}, "
            "and check that the server can reach the host's SSH service."
        )
    return (
        f"The SSH check for {host} did not complete. Check that OpenSSH can connect as "
        f"{origin} and that the remote account allows both SFTP and remote commands."
    )


@contextmanager
def ssh_setup_probe(host: str, *, step: Literal["sftp", "shell"]) -> Iterator[None]:
    try:
        yield
    except SshSetupError:
        raise
    except SshTransportError as error:
        raise SshSetupError(error.reason, host) from None
    except SshError:
        raise SshSetupError(step, host) from None
    except OSError:
        raise SshSetupError("client", host) from None


def ssh_client_cwd() -> Path:
    """The SSH client runs in its owner's home, independent of all Agent work."""
    return Path.home()


def ssh_client_env() -> dict[str, str]:
    # Keep agent authentication, OS process startup and per-account SSH config.
    # In particular no run secrets, askpass, shell startup scripts or loader options.
    keys = (
        "HOME",
        "USER",
        "LOGNAME",
        "SSH_AUTH_SOCK",
        "USERPROFILE",
        "SystemRoot",
        "WINDIR",
        "ProgramData",
        "HOMEDRIVE",
        "HOMEPATH",
        "TEMP",
        "TMP",
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if sys.platform == "win32":
        env["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")
    else:
        env["PATH"] = os.defpath
    env["TERM"] = "xterm-256color"
    return env


def _ssh_executable() -> str:
    if sys.platform == "win32":
        candidate = Path(os.environ["SYSTEMROOT"]) / "System32" / "OpenSSH" / "ssh.exe"
    else:
        candidate = Path("/usr/bin/ssh")
    if not candidate.is_file():
        raise SshTransportError("client", "Install the OpenSSH client on the vBot server.")
    return str(candidate)


def _ssh_options(host: str) -> list[str]:
    return [_ssh_executable(), *(arg for option in _OPTIONS for arg in ("-o", option))]


def _valid_destination(value: str) -> bool:
    if not isinstance(value, str) or len(value) > 255:
        return False
    login, separator, host = value.rpartition("@")
    if separator:
        # OpenSSH splits at the last @, including for a user principal name.
        user, at, domain = login.partition("@")
        if not _IDENTIFIER.fullmatch(user) or (at and not _IDENTIFIER.fullmatch(domain)):
            return False
    if _IDENTIFIER.fullmatch(host):
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    address, percent, zone = host.partition("%")
    if percent and not re.fullmatch(r"[A-Za-z0-9_.-]+", zone):
        return False
    try:
        IPv6Address(address)
    except ValueError:
        return False
    return True


def _validate_path(path: str) -> None:
    if not isinstance(path, str) or not path or len(path) > 32768 or "\0" in path:
        raise ValueError("Enter a valid remote path.")


def _absolute(path: str, *, windows: bool) -> str:
    _validate_path(path)
    if re.fullmatch(r"/[A-Za-z]:/", path):
        return path
    if windows and re.fullmatch(r"/[A-Za-z]:", path):
        return path + "/"
    # A native C:\path is unambiguous even before setup discovers the host OS.
    # A leading slash already denotes an SFTP path, with literal POSIX backslashes.
    if (windows or not path.startswith("/")) and _DRIVE.match(path):
        path = "/" + path.lstrip("/").replace("\\", "/")
        if len(path) == 4:
            return path
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Enter an absolute SSH directory, such as /srv/project or C:/project.")
    # Let the SSH host traverse ".." after any symlink it resolved. Collapsing
    # it here can silently select a different file on the remote machine.
    return str(PurePosixPath(path))


def _ps_literal(value: str) -> str:
    # PowerShell accepts typographic quotation marks as syntactic quotes too.
    if any(mark in value for mark in "\u2018\u2019\u201a\u201b"):
        data = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{data}')))"
    return "'" + value.replace("'", "''") + "'"


def _bash_argument(value: str) -> str:
    # The login shell sees one single-quoted line. Bash printf %b restores the
    # few bytes with special meaning to csh, tcsh, fish or single quotes.
    encoded = re.sub(r"['\\!\x00-\x1f\x7f]", lambda m: rf"\x{ord(m[0]):02x}", value)
    return f"'{encoded}'"


def _powershell(script: str, *, interactive: bool = False) -> str:
    # The remote account may launch exec requests with cmd.exe or PowerShell.
    # An encoded script crosses either command-line parser as a single argument.
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    flags = "-NoExit" if interactive else "-NonInteractive"
    return f"powershell.exe -NoLogo -NoProfile {flags} -EncodedCommand {encoded}"


@dataclass(frozen=True, slots=True)
class SshDirectory:
    host: str
    path: str
    platform: SshPlatform = "linux"
    os_name: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not _valid_destination(self.host):
            raise ValueError("Enter an SSH host or user@host. Configure its port in SSH config.")
        if self.platform not in ("linux", "windows"):
            raise ValueError("Unknown SSH host platform.")
        if self.platform == "windows":
            object.__setattr__(self, "os_name", "Windows")
        elif self.os_name not in _UNIX_NAMES.values() and self.os_name != "Windows":
            object.__setattr__(self, "os_name", "POSIX")
        if not isinstance(self.path, str) or any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            raise ValueError("Enter a remote directory without control characters.")
        object.__setattr__(self, "path", _absolute(self.path, windows=self.platform == "windows"))

    @classmethod
    def from_dict(cls, value: object) -> SshDirectory:
        if not isinstance(value, dict):
            raise ValueError("An SSH working directory requires a host and an absolute path.")
        host, path = value.get("host"), value.get("path")
        if not isinstance(host, str) or not isinstance(path, str):
            raise ValueError("An SSH working directory requires a host and an absolute path.")
        return cls(host, path, value.get("platform", "linux"), value.get("os_name", ""))

    def identity_dict(self) -> dict[str, str]:
        return {"host": self.host, "path": self.path, "platform": self.platform}

    def to_dict(self) -> dict[str, str]:
        value = self.identity_dict()
        if self.platform != "windows" and self.os_name != "POSIX":
            value["os_name"] = self.os_name
        return value

    @property
    def computer_id(self) -> str:
        return "ssh_" + hashlib.sha256(self.host.encode("utf-8")).hexdigest()[:24]

    @property
    def shell_name(self) -> SshShell:
        return "powershell" if self.platform == "windows" else "bash"

    def native_path(self, path: str) -> str:
        """Spell an SFTP path for the target's shell, including Windows drive roots."""
        if self.platform == "windows" and (_DRIVE.match(path) or re.fullmatch(r"/[A-Za-z]:", path)):
            path = path.lstrip("/")
            if path.endswith(":"):
                path += "/"
        return path

    @property
    def display_path(self) -> str:
        return self.native_path(self.path)

    def resolve(self, path: str, *, home: str | None = None) -> str:
        _validate_path(path)
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", path):
            raise ValueError("Use a path on the selected SSH host.")
        if self.platform == "windows":
            path = path.replace("\\", "/")
            if _DRIVE.match(path) or re.fullmatch(r"/[A-Za-z]:", path):
                return _absolute(path, windows=True)
            if path.startswith("/") or ntpath.splitdrive(path)[0]:
                raise ValueError(
                    "Use an absolute remote drive path or a path in the SSH directory."
                )
        if path.startswith("//"):
            raise ValueError("Use a path on the selected SSH host.")
        if path == "~" or path.startswith("~/"):
            if home is None:
                return str(PurePosixPath(path))
            absolute_home = _absolute(home, windows=self.platform == "windows")
            return str(PurePosixPath(absolute_home) / path[1:].lstrip("/"))
        return str(PurePosixPath(posixpath.join(self.path, path)))

    def resolve_workdir(self, path: str) -> str:
        """Resolve a shell/Terminal cwd on a worker. Only a home argument needs SFTP."""
        resolved = self.resolve(path)
        if resolved == "~" or resolved.startswith("~/"):
            with self.sftp() as files:
                return self.resolve(resolved, home=files.realpath("."))
        return resolved

    def _argv(self, *, pty: bool = False, subsystem: bool = False) -> list[str]:
        from core.utils.ssh_authority import require_ssh_work

        require_ssh_work(self)
        argv = _ssh_options(self.host)
        argv.append("-tt" if pty else "-T")
        if subsystem:
            argv.append("-s")
        return [*argv, "--", self.host]

    def powershell_bootstrap_argv(self, script: str) -> list[str]:
        """Launch the guarded Windows command runner. Its stdin request owns cwd and status."""
        if self.platform != "windows":
            raise ValueError("The guarded PowerShell launcher requires a Windows SSH host.")
        return [*self._argv(), _powershell(script)]

    def shell_argv(
        self,
        command: str | None,
        *,
        cwd: str | None = None,
        shell: str | None = None,
        pty: bool = False,
    ) -> list[str]:
        directory = self.path if cwd is None else self.resolve_workdir(cwd)
        shell = shell or self.shell_name
        if shell != self.shell_name:
            raise ValueError(f"The SSH host uses {self.shell_name}.")
        if command is not None and "\0" in command:
            raise ValueError("SSH commands cannot contain a NUL character.")
        if self.platform == "windows":
            directory = self.native_path(directory)
            script = (
                "$ProgressPreference = 'SilentlyContinue'\n"
                "try {\n"
                f"  Set-Location -LiteralPath {_ps_literal(directory)} -ErrorAction Stop\n"
                "  [Environment]::CurrentDirectory = (Get-Location).ProviderPath\n"
                "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }\n"
            )
            if command is not None:
                script += (
                    command + "\nif (!$?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }"
                )
            remote = _powershell(script, interactive=command is None)
        else:
            # Pass data as positional parameters. Only the target Bash parses
            # the command, after entering the selected directory.
            launch = (
                'exec "${SHELL:-/bin/bash}" -i'
                if command is None
                else 'printf -v cmd %b "$2" && exec bash -c "$cmd"'
            )
            setup = f'printf -v cwd %b "$1" && cd -P -- "$cwd" && {launch}'
            remote = f"bash -c '{setup}' bash {_bash_argument(directory)}"
            if command is not None:
                remote += " " + _bash_argument(command)
        return [*self._argv(pty=pty), remote]

    def program_argv(
        self,
        program: str,
        args: Sequence[str],
        *,
        cwd: str | None = None,
        shell: str | None = None,
        pty: bool = False,
    ) -> list[str]:
        if not program or any("\0" in value for value in (program, *args)):
            raise ValueError("Enter a remote program and valid arguments.")
        if self.platform == "windows":
            # Windows PowerShell 5.1's native argument binder discards empty
            # arguments and rewrites quotes. Supply the CreateProcess command
            # line directly and keep the child's three native stdio handles.
            source = (
                "$start = New-Object System.Diagnostics.ProcessStartInfo\n"
                "$start.UseShellExecute = $false\n"
                "$start.WorkingDirectory = (Get-Location).ProviderPath\n"
                f"$start.FileName = {_ps_literal(program)}\n"
                f"$start.Arguments = {_ps_literal(subprocess.list2cmdline(args))}\n"
                "$child = [System.Diagnostics.Process]::Start($start)\n"
                "if ($null -eq $child) { exit 1 }\n"
                "$child.WaitForExit()\nexit $child.ExitCode"
            )
        else:
            source = "exec " + shlex.join((program, *args))
        return self.shell_argv(source, cwd=cwd, shell=shell, pty=pty)

    @contextmanager
    def sftp(self, *, timeout: float = 120) -> Iterator[SftpClient]:
        from ._sftp import open_sftp

        with open_sftp([*self._argv(subsystem=True), "sftp"], timeout=timeout) as client:
            yield client

    def checked(self) -> SshDirectory:
        """Read-only setup check. Return the SFTP canonical path and observed shell family."""
        from core.utils.ssh_authority import require_ssh_work

        from ._ssh_process import probe_command, probe_output

        require_ssh_work(self)
        with ssh_setup_probe(self.host, step="sftp"), self.sftp() as files:
            try:
                canonical = files.realpath(self.path)
                mode = files.stat(canonical).mode
            except SshError:
                raise
            except OSError:
                raise SshSetupError("directory", self.host) from None
            if not stat.S_ISDIR(mode):
                raise SshSetupError("directory", self.host)
        # The server's OS and the SSH account's actual command interpreter can
        # differ (e.g. an MSYS SSH server). Probe with fixed, data-free commands.
        marker = b"vbot-ssh-shell"
        # Quoting the command name works in POSIX shells, fish and csh. Native
        # cmd and PowerShell must not accidentally select a PATH-provided Bash.
        posix_probe = r"""'bash' -c 'printf "%s\n" vbot-ssh-shell; uname -s 2>/dev/null || :'"""
        with ssh_setup_probe(self.host, step="shell"):
            reply = (probe_output([*self._argv(), posix_probe]) or b"").splitlines()
            if reply and reply[0] == marker:
                platform: SshPlatform = "linux"
                kernel = reply[1] if len(reply) == 2 else b""
                os_name = _UNIX_NAMES.get(kernel, "POSIX")
                if kernel.startswith((b"CYGWIN_NT-", b"MSYS_NT-", b"MINGW64_NT-", b"MINGW32_NT-")):
                    os_name = "Windows"
                confirm = "printf %s vbot-ssh-cwd"
            elif probe_command(
                [*self._argv(), _powershell("[Console]::Write('vbot-ssh-shell')")], marker
            ):
                platform = "windows"
                os_name = "Windows"
                confirm = "[Console]::Write('vbot-ssh-cwd')"
            else:
                raise SshSetupError("shell", self.host)
        try:
            target = replace(self, path=canonical, platform=platform, os_name=os_name)
        except ValueError:
            raise SshSetupError("directory", self.host) from None
        require_ssh_work(target)
        with ssh_setup_probe(self.host, step="shell"):
            if not probe_command(target.shell_argv(confirm), b"vbot-ssh-cwd"):
                raise SshSetupError(
                    "directory",
                    self.host,
                    hint=(
                        f"SFTP found the directory on {self.host}. The SSH shell did not confirm "
                        "its working directory. Check the path and access in the SSH account's "
                        "shell, and check for extra shell startup output."
                    ),
                )
        return target

    def probe(self) -> SshPlatform:
        return self.checked().platform
