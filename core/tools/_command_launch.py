"""Start a command process on pipes, contained in its process tree from creation on.

A command never gets input and never has a terminal: stdout and stderr share one
pipe (their order is kept), no PTY is attached, and stdin is empty by the time
the command runs: a program that asks for input reads EOF at once, and
``isatty()`` is false for all three. POSIX gives it the null device unless the
shell takes a request over stdin. Its new session has no controlling terminal.
Windows gives it a pipe: the null device is
a character device there, which programs take for a console. A launch with a
request writes the request into that pipe and closes it; the shell reads the
request up to the end of its input before it runs the command (``_powershell``).
Without a request the pipe has no writer. A windowless process on Windows still
has a hidden console of its own, whose input nothing writes: a program that
reads that console directly instead of stdin, such as Python's ``getpass``,
waits until it is stopped.

Containment leaves no moment in which the command could start a process that
escapes:

- Windows: the shell is created suspended, windowless and in a new process group
  (``CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP``). The
  tracker assigns it to a kill-on-close Job Object before its first instruction,
  and only then is its main thread resumed; every process it creates inherits
  the Job. A windowless console still has a console host (``conhost.exe``) in
  the Job, which the command's end detection ignores.
- POSIX: the shell (or the server-lifetime guardian that runs it) starts a new
  session before it executes anything, so everything it starts belongs to that
  session and process group unless it explicitly starts its own.

A process that cannot be tracked is killed and not started.

Warm shells (Windows). Starting PowerShell takes about half a second, and it
reads its command only from the request. ``PipeLauncher`` therefore keeps shells
started ahead of time, created and contained exactly like a command's, in a
directory no user deletes, waiting for their request. A launch whose program,
arguments, environment and tracker equal the warm shells' claims the oldest one
whose process exists: the request goes to that shell, and its process tree
becomes the command's. Any other launch, and every launch while no warm shell is
created, starts its own shell. A shell serves one command and exits with it;
nothing of one command reaches the next. After every launch with a request the
launcher refills the warm shells for the same program and environment, one
start at a time: ``WARM_SHELLS`` while launches keep coming, so a follow-up call
and a pair of parallel calls find a prepared shell. The first call of a server
starts cold, and a burst of parallel calls starts at most one warm shell at a
time beside its own. ``WARM_SPARE_IDLE_SECONDS`` after the last launch only one
warm shell remains, and after ``WARM_SHELL_IDLE_SECONDS`` none; a launch that no
longer matches ends them all. A launch whose environment holds values of its own
call (``warm=False``) starts its own shell and leaves the warm shells as they
are. One that exited or could not start is passed over, and a warning is logged
once per kind of failure. A warm shell is never a command: no list, count or
limit of commands includes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol, cast

import psutil  # type: ignore[import-untyped]

from core.utils.logging import get_logger
from core.utils.processes import (
    GuardedChildExit,
    create_subprocess_exec,
    guarded_process_launch,
    record_shell_process,
    subprocess_creation_flags,
    wait_for_exit,
)

from ._command_types import CommandProcess
from ._powershell import PowerShellRequest
from .process_tree import ProcessTree, ProcessTreeTracker

_LOGGER = get_logger("tools.command_launch")

# While launches keep coming, this many warm shells wait (about 49 MB each).
WARM_SHELLS = 2
# This long after the last launch, one warm shell remains.
WARM_SPARE_IDLE_SECONDS = 60.0
# This long after the last launch, no warm shell remains.
WARM_SHELL_IDLE_SECONDS = 10 * 60.0

_CREATE_SUSPENDED = 0x00000004
_READ_BYTES = 65_536


class PipeCommandProcess:
    """A command process started on pipes; with a request, its stdin is still open."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        tree: ProcessTree,
        writer: int | None = None,
        child_exit: GuardedChildExit | None = None,
    ) -> None:
        self._process = process
        self._tree = tree
        self._writer = writer
        self._child_exit = child_exit
        self._receipt: int | None = None
        self._error_events: dict[bool, int] = {}
        self._powershell_error: bool | None = None
        self._ssh_header: asyncio.Task[bytes] | None = None
        self._ssh_banner: asyncio.Queue[bytes] | None = None
        self._ssh_outcome_prefix: bytes | None = None
        self._ssh_pending = b""
        self._remote_refusal: int | None = None

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def tree(self) -> ProcessTree:
        return self._tree

    async def read(self) -> bytes:
        stdout = self._process.stdout
        if stdout is None:
            return b""
        if self._ssh_banner is not None:
            try:
                return await self._ssh_banner.get()
            except asyncio.QueueShutDown:
                pass
            assert self._ssh_header is not None
            initial = await asyncio.shield(self._ssh_header)
            self._ssh_banner = None
            if initial:
                return initial
        while self._ssh_outcome_prefix is not None:
            chunk = await stdout.read(_READ_BYTES)
            if not chunk:
                pending, self._ssh_pending = self._ssh_pending, b""
                self._ssh_outcome_prefix = None
                return pending
            output = self._ssh_output(chunk, self._ssh_outcome_prefix)
            if output:
                return output
        return await stdout.read(_READ_BYTES)

    def _ssh_output(self, chunk: bytes, prefix: bytes) -> bytes:
        """Remove the confirmed host outcome. Deliver other bytes as they arrive."""
        data, self._ssh_pending = self._ssh_pending + chunk, b""
        last_start = data.rfind(b"\x1e")
        if last_start < 0:
            return data
        error, clean = prefix + b"E\r\n", prefix + b"C\r\n"
        for observed, frame in ((True, error), (False, clean)):
            index = data.find(frame)
            if index >= 0:
                self._powershell_error = observed
                self._ssh_outcome_prefix = None
                return data[:index] + data[index + len(frame) :]
        if len(data) - last_start < len(error):
            tail = data[last_start:]
            if error.startswith(tail) or clean.startswith(tail):
                self._ssh_pending = tail
                return data[:last_start]
        return data

    async def wait(self) -> int:
        if self._child_exit is not None:
            code = await self._child_exit.wait()
            if code is not None:
                return await self._wire_exit(code)
        code = await wait_for_exit(self._process)
        return await self._wire_exit(code)

    async def _wire_exit(self, code: int) -> int:
        if self._ssh_header is not None:
            await asyncio.shield(self._ssh_header)
            if self._remote_refusal is not None:
                return self._remote_refusal
        return code

    async def _read_ssh_header(
        self, request: PowerShellRequest, banner: asyncio.Queue[bytes]
    ) -> bytes:
        """Find the launch frame, streaming excess startup bytes under pipe backpressure."""
        reader = self._process.stdout
        prefix = request.ssh_prefix
        assert reader is not None and prefix is not None
        frames = tuple(prefix + status + b"\r\n" for status in (b"R", b"0", b"1", b"2", b"3"))
        try:
            while True:
                try:
                    initial = await reader.readuntil(frames)
                    break
                except asyncio.LimitOverrunError as error:
                    # consumed excludes any possible start of a frame.
                    await banner.put(await reader.read(min(error.consumed, _READ_BYTES)))
                except asyncio.IncompleteReadError as error:
                    return error.partial
            status = initial[-3:-2]
            if status == b"R":
                self._ssh_outcome_prefix = b"\x1e" + prefix
            else:
                self._remote_refusal = min(request.not_run_codes) + int(status)
            return initial[: -len(frames[0])]
        finally:
            banner.shutdown()

    @property
    def request_received(self) -> bool | None:
        if self._ssh_header is not None:
            # A missing frame, such as a dropped connection, cannot prove the command did not run.
            return self._remote_refusal is None
        if sys.platform == "win32" and self._receipt is not None:
            import _winapi

            return _winapi.WaitForSingleObject(self._receipt, 0) == _winapi.WAIT_OBJECT_0
        return None

    @property
    def powershell_error(self) -> bool | None:
        if sys.platform == "win32" and self._powershell_error is None and self._error_events:
            import _winapi

            for observed, event in self._error_events.items():
                if _winapi.WaitForSingleObject(event, 0) == _winapi.WAIT_OBJECT_0:
                    self._powershell_error = observed
                    break
        return self._powershell_error

    def interrupt(self) -> bool:
        if sys.platform == "win32":
            # A windowless process shares no console with vBot, so no console
            # control event reaches it; the stop kills the Job instead.
            return False
        try:
            os.killpg(self._process.pid, signal.SIGINT)
        except ProcessLookupError, PermissionError:
            return False
        return True

    def close_output(self) -> bool:
        transport = cast(Any, self._process)._transport
        pipe = transport.get_pipe_transport(1) if transport is not None else None
        if pipe is not None and not pipe.is_closing():
            # Windows may hold one already-read chunk in the paused transport,
            # outside the StreamReader; resuming schedules its delivery before
            # the close schedules EOF.
            pipe.resume_reading()
            pipe.close()
            return True
        return False

    def close(self) -> None:
        self._close_writer()
        if self._ssh_header is not None and not self._ssh_header.done():
            loop = self._ssh_header.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._ssh_header.cancel)
        if sys.platform == "win32" and self._receipt is not None:
            import _winapi

            self._powershell_error = self.powershell_error
            for event in self._error_events.values():
                _winapi.CloseHandle(event)
            self._error_events.clear()
            _winapi.CloseHandle(self._receipt)
            self._receipt = None
        if self._child_exit is not None:
            self._child_exit.close()
        transport = cast(Any, self._process)._transport
        if transport is not None:
            # The process has exited; closing only releases the transport.
            transport.close()

    # The launcher's side

    def running(self) -> bool:
        """Whether the process has not exited, as far as the Event Loop has seen."""
        return self._process.returncode is None

    def send(self, request: bytes | PowerShellRequest) -> None:
        """Write *request* to stdin and close it, on a thread of its own.

        The write waits while the pipe is full, until the shell reads or exits;
        a PowerShell bootstrap confirms receipt before it can run the command.
        """
        writer, self._writer = self._writer, None
        if writer is None:
            raise RuntimeError("This process takes no request")
        try:
            if isinstance(request, PowerShellRequest) and request.ssh_prefix is not None:
                self._ssh_banner = asyncio.Queue(maxsize=1)
                self._ssh_header = asyncio.create_task(
                    self._read_ssh_header(request, self._ssh_banner)
                )
                data = request.data
            elif isinstance(request, PowerShellRequest):
                if sys.platform != "win32":
                    raise ValueError("PowerShell requests require Windows")
                import _winapi

                name = "Local\\vBot-shell-" + secrets.token_hex(16)
                self._receipt = _winapi.CreateEventW(0, True, False, name)
                for observed, suffix in ((True, "-error"), (False, "-clean")):
                    # Outcome evidence is optional; the launch receipt alone
                    # still confirms admission. A missing signal stays unknown.
                    with contextlib.suppress(OSError):
                        self._error_events[observed] = _winapi.CreateEventW(
                            0, True, False, name + suffix
                        )
                data = request.with_receipt(name)
            else:
                data = request
            threading.Thread(
                target=_write_and_close, args=(writer, data), name="command-request", daemon=True
            ).start()
        except BaseException:
            # Nothing would write the request: end the shell and release its pipe and Job.
            self._writer = writer
            self.kill()
            raise

    def kill(self) -> None:
        """End the process tree now and release it: a shell no command claimed."""
        self._close_writer()
        if sys.platform != "win32":
            # Killing the root transport first would abandon the guardian's
            # escaped descendants. A refused stop retains its custody.
            self._tree.terminate()
            self.close()
            return
        with contextlib.suppress(OSError):
            # The kill-on-close Job ends every process in it.
            self._tree.close()
        with contextlib.suppress(OSError, RuntimeError):
            # Kills the root where the tree cannot (POSIX) and closes the pipes.
            self.close()

    def _close_writer(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            with contextlib.suppress(OSError):
                os.close(writer)


def _write_and_close(writer: int, request: bytes) -> None:
    try:
        view = memoryview(request)
        while view:
            written = os.write(writer, view)
            if not written:
                raise OSError("The command request pipe stopped accepting bytes")
            view = view[written:]
    except OSError:
        _LOGGER.debug("Writing a shell request failed", exc_info=True)
    finally:
        with contextlib.suppress(OSError):
            os.close(writer)


async def launch_pipe_process(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    tracker: ProcessTreeTracker,
    *,
    request_pipe: bool = False,
) -> PipeCommandProcess:
    """Start *argv* in *cwd* with exactly *env*, on pipes, tracked by *tracker* from creation.

    With *request_pipe*, stdin is a pipe whose writing end the
    process keeps for ``send``; otherwise stdin is empty. Raises OSError (or the
    tracker's error) when the process cannot be started or tracked; nothing then
    keeps running.
    """
    trees: list[ProcessTree] = []

    def created(pid: int) -> None:
        record_shell_process(pid)
        tree = tracker(pid)
        try:
            if sys.platform == "win32":
                psutil.Process(pid).resume()
        except BaseException:
            with contextlib.suppress(OSError):
                tree.terminate()
            tree.close()
            raise
        trees.append(tree)

    writer: int | None = None
    child_exit: GuardedChildExit | None = None
    try:
        stdin = subprocess.DEVNULL
        if sys.platform == "win32" or request_pipe:
            stdin, writer = os.pipe()
            if not request_pipe:
                os.close(writer)
                writer = None
        try:
            if sys.platform == "win32":
                process = await create_subprocess_exec(
                    *argv,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=cwd,
                    env=dict(env),
                    creationflags=subprocess_creation_flags(new_process_group=True)
                    | _CREATE_SUSPENDED,
                    on_created=created,
                )
            else:
                launch = guarded_process_launch(argv, env=env, report_exit=True)
                child_exit = launch.child_exit
                process = await create_subprocess_exec(
                    *launch.argv,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=cwd,
                    env=dict(env),
                    start_new_session=True,
                    pass_fds=launch.pass_fds,
                    on_created=created,
                )
        finally:
            if stdin != subprocess.DEVNULL:
                os.close(stdin)
            if child_exit is not None:
                child_exit.spawned()
    except BaseException:
        if child_exit is not None:
            child_exit.close()
        if writer is not None:
            os.close(writer)
        for tree in trees:
            with contextlib.suppress(OSError):
                tree.terminate()
            tree.close()
        raise
    return PipeCommandProcess(process, trees[0], writer, child_exit)


class ShellProcess(CommandProcess, Protocol):
    """A process ``PipeLauncher`` started (``PipeCommandProcess``)."""

    def running(self) -> bool: ...

    def send(self, request: bytes | PowerShellRequest) -> None: ...

    def kill(self) -> None: ...


# Starts a process on pipes, with a request pipe when asked: ``launch_pipe_process``.
ShellStart = Callable[..., Awaitable[ShellProcess]]


@dataclass(eq=False)
class _WarmShell:
    argv: tuple[str, ...]
    env: dict[str, str]
    tracker: ProcessTreeTracker
    task: asyncio.Future[ShellProcess]

    def serves(self, argv: Sequence[str], env: Mapping[str, str], tracker: object) -> bool:
        return self.argv == tuple(argv) and self.env == env and self.tracker == tracker


def _neutral_directory() -> Path:
    """Where a warm shell waits: a directory that always exists and no user deletes.

    Windows' system directory; nobody can plant a program or library there that
    the shell would load from its working directory.
    """
    if sys.platform == "win32":
        root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
        return Path(root) / "System32"
    return Path("/")


class PipeLauncher:
    """Start command processes on pipes; on Windows keep warm shells ready.

    ``CommandManager``'s launcher (``CommandLauncher``). *warm* turns the warm
    shells on (by default on Windows); *start* starts a process
    (``launch_pipe_process``) and *sleep* measures the idle time; both are seams
    for tests.
    """

    def __init__(
        self,
        *,
        warm: bool | None = None,
        start: ShellStart = launch_pipe_process,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        idle_seconds: float = WARM_SHELL_IDLE_SECONDS,
        spare_idle_seconds: float = WARM_SPARE_IDLE_SECONDS,
    ) -> None:
        self._warm_enabled = sys.platform == "win32" if warm is None else warm
        self._start = start
        self._sleep = sleep
        self._idle_seconds = idle_seconds
        self._spare_idle_seconds = min(spare_idle_seconds, idle_seconds)
        # Oldest first; all share one program, environment and tracker.
        self._warm: list[_WarmShell] = []
        # How many warm shells to keep: WARM_SHELLS while active, fewer when quiet.
        self._wanted = 0
        self._quiet: asyncio.Future[None] | None = None
        self._warned: set[str] = set()
        self._closed = False

    async def launch(
        self,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        tracker: ProcessTreeTracker,
        request: bytes | PowerShellRequest | None = None,
        *,
        warm: bool = True,
    ) -> ShellProcess:
        """Start *argv* in *cwd* with exactly *env*, tracked by *tracker* from creation.

        *request*, when given, is written to the process's stdin, which then
        ends. The process can be a warm shell, started earlier with the same
        *argv*, *env* and *tracker* in another directory: the request carries
        everything the call adds to the shell, the workdir included. With
        *warm* False, *env* holds values of this call: the launch starts its own
        shell, and the warm shells neither serve it nor end or start for it.
        Raises OSError (or the tracker's error) when the process cannot be
        started or tracked; nothing then keeps running.
        """
        if request is None:
            return await self._start(argv, cwd, env, tracker)
        shared = warm and self._warm_enabled
        shell = self._claim(argv, env, tracker) if shared else None
        if shell is None:
            shell = await self._start(argv, cwd, env, tracker, request_pipe=True)
        shell.send(request)
        if shared and not self._closed:
            self._wanted = WARM_SHELLS
            self._restart_quiet()
            self._fill(argv, env, tracker)
        return shell

    async def aclose(self) -> None:
        """End the warm shells without delay; no launch starts another one."""
        waits = self._close()
        await asyncio.gather(*waits, return_exceptions=True)

    def close(self) -> None:
        """``aclose`` without an Event Loop: a warm shell still starting ends with its start."""
        self._close()

    def _close(self) -> list[asyncio.Future[Any]]:
        self._closed = True
        waits: list[asyncio.Future[Any]] = []
        quiet, self._quiet = self._quiet, None
        if quiet is not None:
            # A closed Event Loop refuses the cancellation; its tasks never run again.
            with contextlib.suppress(RuntimeError):
                quiet.cancel()
            waits.append(quiet)
        warm, self._warm = self._warm, []
        for shell in warm:
            self._end(shell)
            waits.append(shell.task)
        return waits

    def _claim(
        self, argv: Sequence[str], env: Mapping[str, str], tracker: ProcessTreeTracker
    ) -> ShellProcess | None:
        if self._warm and not self._warm[0].serves(argv, env, tracker):
            self._trim(0)
            return None
        for warm in list(self._warm):
            if not warm.task.done():
                # Still being created: its start is no further than a new one, and
                # claiming it would start the next warm shell beside the launches
                # of a burst, slowing each of them. It stays for a later launch.
                continue
            self._warm.remove(warm)
            if warm.task.cancelled() or warm.task.exception() is not None:
                # The done callback reports a failed start, even after removal.
                continue
            shell = warm.task.result()
            if not shell.running():
                self._warn(
                    "exited", "The warm shell %s exited before a command claimed it", shell.pid
                )
                shell.kill()
                continue
            return shell
        return None

    def _fill(
        self, argv: Sequence[str], env: Mapping[str, str], tracker: ProcessTreeTracker
    ) -> None:
        """Start the next warm shell in the background, unless enough wait or one is starting."""
        if (
            self._closed
            or len(self._warm) >= self._wanted
            or any(not warm.task.done() for warm in self._warm)
        ):
            return
        task = asyncio.ensure_future(
            self._start(list(argv), _neutral_directory(), dict(env), tracker, request_pipe=True)
        )
        warm = _WarmShell(tuple(argv), dict(env), tracker, task)
        self._warm.append(warm)
        task.add_done_callback(partial(self._started, warm))

    def _started(self, warm: _WarmShell, task: asyncio.Future[ShellProcess]) -> None:
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            self._warn("start", "A warm shell could not start: %s", error)
            if warm in self._warm:
                self._warm.remove(warm)
        elif warm in self._warm:
            self._fill(warm.argv, warm.env, warm.tracker)

    def _restart_quiet(self) -> None:
        if self._quiet is not None:
            self._quiet.cancel()
        self._quiet = asyncio.ensure_future(self._wind_down())

    async def _wind_down(self) -> None:
        """After the last launch keep one warm shell for a while, then none."""
        await self._sleep(self._spare_idle_seconds)
        self._trim(1)
        await self._sleep(self._idle_seconds - self._spare_idle_seconds)
        self._trim(0)

    def _trim(self, count: int) -> None:
        """Keep at most *count* warm shells, the oldest; end the others."""
        self._wanted = min(self._wanted, count)
        while len(self._warm) > count:
            self._end(self._warm.pop())

    def _end(self, warm: _WarmShell) -> None:
        if not warm.task.done():
            # A cancelled start ends the process it created. A closed Event
            # Loop refuses the cancellation; its tasks never run again.
            with contextlib.suppress(RuntimeError):
                warm.task.cancel()
            return
        if not warm.task.cancelled() and warm.task.exception() is None:
            warm.task.result().kill()

    def _warn(self, kind: str, message: str, *args: object) -> None:
        if kind not in self._warned:
            self._warned.add(kind)
            _LOGGER.warning(message, *args)


__all__ = [
    "WARM_SHELLS",
    "WARM_SHELL_IDLE_SECONDS",
    "WARM_SPARE_IDLE_SECONDS",
    "PipeCommandProcess",
    "PipeLauncher",
    "ShellProcess",
    "launch_pipe_process",
]
