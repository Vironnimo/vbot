"""Resolve and prepare one-shot shell launches on the server or an SSH host."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from core.tools._powershell import PowerShellRequest, powershell_bootstrap, powershell_request
from core.utils.file_status import is_file_strict

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.tools.shell_environment import CommandEnvironment


@dataclass(frozen=True)
class HostShellStart:
    """How a command's host shell starts, without input or terminal."""

    argv: list[str]
    env: dict[str, str]
    # PowerShell reads this request on its execution host before running the command.
    request: bytes | PowerShellRequest | None = None
    # Whether a shell started before the call can serve it (``CommandManager.launch``).
    warm: bool = True


class HostShellMissingError(Exception):
    """This host has no shell to run commands in; the message names it, without a final period."""


class PowerShellAccessError(OSError):
    """No usable pwsh was found and at least one PATH candidate was inaccessible."""


def powershell_executable(search_path: str | None) -> Path | None:
    """The native PowerShell 7 executable in an absolute directory on *search_path*.

    The Shell Tool and Permission Rules use the same lookup. A bare-name
    lookup on Windows can select a file in the server's working directory.
    """
    name = "pwsh.exe" if sys.platform == "win32" else "pwsh"
    unavailable: OSError | None = None
    entries = os.get_exec_path(None if search_path is None else {"PATH": search_path})
    for candidate in _powershell_candidates(tuple(entries), name):
        try:
            if not is_file_strict(candidate):
                continue
            if os.access(candidate, os.X_OK):
                return candidate
            unavailable = PermissionError(f"Cannot execute {candidate}")
        except OSError as error:
            unavailable = error
    if unavailable is not None:
        raise PowerShellAccessError(
            "vBot could not access PowerShell 7 on PATH. Ask the user to check that the "
            f"vBot server account can find and run {name}."
        ) from unavailable
    return None


@lru_cache(maxsize=32)
def _powershell_candidates(entries: tuple[str, ...], name: str) -> tuple[Path, ...]:
    """Parse PATH once, while testing every candidate against the live filesystem."""
    directories = (Path(entry) for entry in entries)
    return tuple(directory / name for directory in directories if directory.is_absolute())


def host_shell_start(
    command: str,
    workdir: Path,
    environment: CommandEnvironment,
    protected: Iterable[str] = (),
) -> HostShellStart:
    """The host shell for *command* in *workdir*, without input or terminal; blocking.

    PowerShell 7 on Windows, bash elsewhere. PowerShell's argv and start
    environment are the same for every call, so a shell started before the call
    can serve it: the command, its workdir and the call's layer of the
    environment travel as the request on stdin. The request cannot carry an
    empty value, which ``SetEnvironmentVariable`` removes on .NET 8 (pwsh 7.4):
    a call that sets one starts a shell of its own with its whole environment.
    *protected* are the folders PowerShell's guards keep besides their own
    (``_powershell.py``, Guards); bash has no such guards.
    Raises ``HostShellMissingError`` when this host has no such shell.
    """
    complete = environment.complete()
    if sys.platform == "win32":
        search_path = next(
            (value for name, value in complete.items() if name.upper() == "PATH"), None
        )
        pwsh = powershell_executable(search_path)
        if pwsh is None:
            raise HostShellMissingError("PowerShell 7 (pwsh) is not installed on this host")
        argv = [str(pwsh), "-NoProfile", "-NonInteractive", "-Command", powershell_bootstrap()]
        if "" in environment.changes.values():
            request = powershell_request(command, str(workdir), {}, protected)
            return HostShellStart(argv, complete, request, warm=False)
        request = powershell_request(command, str(workdir), environment.changes, protected)
        return HostShellStart(argv, environment.base, request)
    # exec searches relative and empty PATH entries from the child's cwd.
    directory = workdir.absolute()
    for entry in os.get_exec_path(complete):
        bash = shutil.which(str(directory / entry / "bash"))
        if bash is not None:
            return HostShellStart([bash, "-c", command], complete)
    raise HostShellMissingError("bash is not installed on this host")


def ssh_shell_start(
    directory: SshDirectory, command: str, cwd: str | None = None
) -> HostShellStart:
    """Prepare one remote command with no server-side variables or working paths."""
    from core.computers.ssh import ssh_client_env

    workdir = directory.resolve_workdir(cwd or ".")
    if directory.platform == "windows":
        from core.tools._powershell import remote_powershell_command

        launch, request = remote_powershell_command(
            command, directory.native_path(workdir), directory.display_path
        )
        return HostShellStart(
            directory.powershell_bootstrap_argv(launch),
            ssh_client_env(),
            request,
            warm=False,
        )
    return HostShellStart(directory.shell_argv(command, cwd=workdir), ssh_client_env(), warm=False)


def check_ssh_workdir(directory: SshDirectory) -> SshDirectory:
    """Check both the directory transport and the Windows command runner before binding."""
    from core.computers._ssh_process import probe_output
    from core.computers.ssh import SshSetupError, ssh_setup_probe

    target = directory.checked()
    if target.platform == "windows":
        with ssh_setup_probe(target.host, step="shell"):
            start = ssh_shell_start(
                target,
                "if ((Get-Command Remove-Item).ImplementingType.Name -eq 'VBotRemoveItem') { "
                "[Console]::Write('vbot-ssh-guards') }",
            )
            if not isinstance(start.request, PowerShellRequest) or start.request.ssh_prefix is None:
                raise SshSetupError(
                    "shell",
                    target.host,
                    hint=(
                        "vBot could not prepare its Windows SSH guard check. "
                        "Check the vBot server installation."
                    ),
                )
            prefix = start.request.ssh_prefix
            marker = prefix + b"R\r\nvbot-ssh-guards"
            reply = probe_output(start.argv, request=start.request.data)
            if reply not in (marker, marker + b"\x1e" + prefix + b"C"):
                raise SshSetupError(
                    "shell",
                    target.host,
                    hint=(
                        f"vBot could not confirm the PowerShell command guards on {target.host}. "
                        "Check that the SSH account can use FullLanguage PowerShell with Add-Type "
                        "to compile the guards, and check for extra shell startup output."
                    ),
                )
    return target
