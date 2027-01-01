"""Launch an independent local command. Only observe the initial handoff.

Never leave vBot on the other end of an output pipe, or leave a growing
temporary log behind. The shell owns any redirections in the command.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from core.utils.processes import (
    outside_service_unit,
    record_shell_process,
    subprocess_creation_flags,
)

from ._command_launch import _write_and_close
from ._command_types import CommandLaunchError, NotRunReason
from ._powershell import PowerShellRequest
from ._shell_launch import HostShellStart
from .process_tree import RunningProcess, observe_process_tree

# Count from the shell's start, after systemd and the PowerShell bootstrap.
# This catches immediate exits, never promises application readiness.
_GRACE_SECONDS = 0.75
_START_SECONDS = 15


@dataclass(frozen=True, slots=True)
class DetachedStart:
    pid: int
    exit_code: int | None = None
    children: tuple[RunningProcess, ...] = ()
    not_run: NotRunReason | None = None
    powershell_error: bool = False


def launch_detached(start: HostShellStart, cwd: Path) -> DetachedStart | None:
    """Return None on lost confirmation. Only a proven failure permits retry."""
    try:
        if sys.platform == "win32":
            return _windows(start, cwd)
        return _posix(start, cwd)
    except (OSError, ValueError) as error:
        raise CommandLaunchError("Could not start the independent shell") from error


def _posix(start: HostShellStart, cwd: Path) -> DetachedStart | None:
    # Keep the caller's environment and directory away from systemd-run
    # and the isolated helper. Only the actual command receives them.
    helper = Path(__file__).with_name("_detached_posix.py").absolute()
    argv = outside_service_unit([sys.executable, "-I", "-S", "-B", "-X", "utf8", str(helper)])
    payload = json.dumps([start.argv, str(cwd), start.env, _GRACE_SECONDS]).encode("ascii")
    try:
        result = subprocess.run(
            argv,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            timeout=_START_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode:
        return None
    try:
        receipt = json.loads(result.stdout)
    except ValueError:
        return None
    if "errno" in receipt:
        raise OSError(receipt["errno"], "Bash launch failed")
    return DetachedStart(receipt["pid"], receipt["exit_code"])


if sys.platform == "win32":
    import _winapi
    import msvcrt

    def _spawn(start: HostShellStart, cwd: Path, reader: int) -> tuple[int, int]:
        # Own the native handles only through the handshake. There is no
        # Popen or asyncio transport to reap or terminate a released process.
        with open(os.devnull, "wb") as sink:
            stdin = msvcrt.get_osfhandle(reader)
            stdout = msvcrt.get_osfhandle(sink.fileno())
            os.set_handle_inheritable(stdin, True)
            os.set_handle_inheritable(stdout, True)
            info = subprocess.STARTUPINFO(
                dwFlags=subprocess.STARTF_USESTDHANDLES,
                hStdInput=stdin,
                hStdOutput=stdout,
                hStdError=stdout,
                lpAttributeList={"handle_list": [stdin, stdout]},
            )
            process, thread, pid, _ = _winapi.CreateProcess(
                start.argv[0],
                subprocess.list2cmdline(start.argv),
                None,
                None,
                True,
                subprocess_creation_flags(new_process_group=True, breakaway=True),
                start.env,
                str(cwd),
                info,
            )
            _winapi.CloseHandle(thread)
            return process, pid

    def _windows(start: HostShellStart, cwd: Path) -> DetachedStart | None:
        request = start.request
        if not isinstance(request, PowerShellRequest):
            raise ValueError("Detached PowerShell requires a local request")
        name = "Local\\vBot-shell-" + secrets.token_hex(16)
        data = request.with_receipt(name)
        with contextlib.ExitStack() as handles:
            receipt = _winapi.CreateEventW(0, True, False, name)
            handles.callback(_winapi.CloseHandle, receipt)
            error = _winapi.CreateEventW(0, True, False, name + "-error")
            handles.callback(_winapi.CloseHandle, error)
            reader, writer = os.pipe()
            try:
                try:
                    process, pid = _spawn(start, cwd, reader)
                    handles.callback(_winapi.CloseHandle, process)
                    record_shell_process(pid)
                finally:
                    os.close(reader)
                # PowerShell cannot execute the command before we send its
                # request. This Job only observes, so closing it leaves apps alive.
                tree = observe_process_tree(pid)
                handles.callback(tree.close)
                threading.Thread(
                    target=_write_and_close,
                    args=(writer, data),
                    name="command-request",
                    daemon=True,
                ).start()
            except BaseException:
                os.close(writer)
                raise
            try:
                signal = _winapi.WaitForMultipleObjects(
                    [receipt, process], False, _START_SECONDS * 1000
                )
                if signal == _winapi.WAIT_TIMEOUT:
                    return None
                if _winapi.WaitForSingleObject(receipt, 0) != _winapi.WAIT_OBJECT_0:
                    code = _winapi.GetExitCodeProcess(process)
                    return DetachedStart(
                        pid, not_run=request.not_run_codes.get(code, "request_unreadable")
                    )
                exited = _winapi.WaitForSingleObject(process, int(_GRACE_SECONDS * 1000))
                code_at_start = (
                    _winapi.GetExitCodeProcess(process) if exited == _winapi.WAIT_OBJECT_0 else None
                )
                children = tuple(
                    child
                    for child in tree.facts().running
                    if child.pid != pid and child.name.casefold() != "conhost.exe"
                )
                return DetachedStart(
                    pid,
                    code_at_start,
                    children,
                    powershell_error=_winapi.WaitForSingleObject(error, 0) == _winapi.WAIT_OBJECT_0,
                )
            except OSError:
                # PowerShell might already have executed the command.
                return None
