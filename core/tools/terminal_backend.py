"""Private PTY/ConPTY transport, Windows command lines, and process-tree control."""

from __future__ import annotations

import codecs
import contextlib
import errno
import functools
import ntpath
import os
import re
import selectors
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from core.utils.processes import (
    GuardedChildExit,
    guarded_process_launch,
    kill_process_tree,
    record_shell_process,
)

_WINDOWS_INTERACTIVE_SHELLS = ("pwsh.exe", "powershell.exe")
TERMINAL_READ_TIMEOUT_SECONDS = 0.2
# A POSIX child's exit status follows the end of its output by moments; closing
# the PTY gives its session this long to end on the hangup before it is killed.
_EXIT_STATUS_GRACE_SECONDS = 0.5
_CLOSE_GRACE_SECONDS = 0.1
# How long a Windows program's output must pause after its exit before a read
# reports the exit; ConPTY delivered all output before the exit in measurements.
_EXIT_OUTPUT_QUIET_SECONDS = 0.2
# One million Unicode characters occupy at most four MiB, plus one native read.
_MAX_BUFFERED_CHARS = 1024 * 1024
_CLOSE_READER_SECONDS = 2.0
# ASCII characters that neither cmd.exe nor the C runtime acts on; an argument
# with any other ASCII character is quoted on a cmd.exe command line.
_CMD_PLAIN = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#$*+-./:?@\\_"
)
# Text cmd.exe cannot pass on: a line break ends its command line.
_CMD_UNPASSABLE = re.compile(r"[\r\n\x00]")
# cmd.exe options for running one command line: command extensions on (the
# percent-sign protection needs them) and delayed !variable! expansion off.
WINDOWS_COMMAND_PROCESSOR_OPTIONS = "/d /e:on /v:off"


class UnpassableArgumentError(ValueError):
    """An argument that cmd.exe cannot hand to a program unchanged.

    *index* counts the arguments after the program from 1; None names the
    program itself. *value* is that argument.
    """

    def __init__(self, message: str, *, index: int | None, value: str = "") -> None:
        super().__init__(message)
        self.index = index
        self.value = value


class TerminalWriteClosedError(EOFError):
    """The adapter refused input before attempting its first byte."""


class TerminalAdapter(Protocol):
    """Blocking terminal-process adapter used through worker threads."""

    @property
    def pid(self) -> int: ...

    def read(self, size: int) -> str:
        """Output as UTF-8 text; a byte that is no UTF-8 is a lone surrogate
        (``surrogateescape``)."""
        ...

    def write(self, text: str) -> None: ...

    def resize(self, rows: int, columns: int) -> None: ...

    def is_alive(self) -> bool: ...

    def exit_code(self) -> int | None: ...

    def terminate(self) -> None: ...

    def close(self) -> None: ...


class TerminalAdapterFactory(Protocol):
    """Start a terminal process.

    *command_line* is, on Windows, the exact command line after the
    executable, for a program that does not parse its arguments with the C
    runtime rules (cmd.exe); *argv* then names only the executable.
    """

    def __call__(
        self,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        rows: int,
        columns: int,
        *,
        command_line: str | None = None,
    ) -> TerminalAdapter: ...


def command_words(command: str) -> list[str]:
    """Split a command line using this computer's quoting and path spelling."""
    if os.name != "nt":
        return shlex.split(command)
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    return list(lexer)


def split_terminal_command(
    command: str, environment: Mapping[str, str], *, cwd: Path | None = None
) -> list[str] | None:
    """Return the words of a command line sent as command, or None for one program.

    A command with spaces is one program only when it names one, such as a path
    with spaces; otherwise its first word must be a program.
    """
    if not any(character.isspace() for character in command):
        return None
    path = environment.get("PATH")
    candidate = Path(command)
    if cwd is not None and not candidate.is_absolute():
        candidate = cwd / candidate
    if candidate.is_file() or shutil.which(command, path=path) is not None:
        return None
    try:
        words = command_words(command)
    except ValueError:
        return None
    if len(words) < 2:
        return None
    program = words[0]
    if cwd is not None and os.path.dirname(program):
        program = str(cwd / program)
    if shutil.which(program, path=path) is None:
        return None
    return words


def default_terminal_argv(env: Mapping[str, str] | None = None) -> list[str]:
    """Return the host user's default interactive shell command."""
    environment = os.environ if env is None else env
    login_shell = None if os.name == "nt" else _posix_login_shell()
    return _select_default_terminal_argv(
        os.name,
        environment,
        executable_lookup=shutil.which,
        posix_login_shell=login_shell,
    )


def _select_default_terminal_argv(
    platform_name: str,
    environment: Mapping[str, str],
    *,
    executable_lookup: Callable[..., str | None],
    posix_login_shell: str | None,
) -> list[str]:
    if platform_name == "nt":
        search_path = environment.get("PATH", "")
        for command in _WINDOWS_INTERACTIVE_SHELLS:
            if executable_lookup(command, path=search_path) is not None:
                return [command]
        return [environment.get("COMSPEC") or "cmd.exe"]

    environment_shell = environment.get("SHELL")
    return [environment_shell or posix_login_shell or "/bin/sh"]


def _posix_login_shell() -> str | None:
    try:
        import pwd

        get_user_id = getattr(os, "getuid", None)
        get_password_entry = getattr(pwd, "getpwuid", None)
        if not callable(get_user_id) or not callable(get_password_entry):
            return None
        shell = getattr(get_password_entry(get_user_id()), "pw_shell", None)
    except ImportError, KeyError, OSError:
        return None
    return str(shell) if shell else None


class _WindowsTerminalAdapter:
    """A ConPTY and its program, read by a dedicated thread.

    pywinpty's ``PtyProcess`` relays output through a socket thread that
    sleeps a millisecond after every read, about one line per 1.5 ms, so
    large output reached the reader seconds after the program ended. ConPTY
    also never ends its output when the program exits. This adapter reads
    the ConPTY directly and wakes a waiting read once the program has exited
    and its output paused, so the reader learns of the exit at once.
    """

    def __init__(self, pty: Any) -> None:
        self._pty = pty
        self._pid = int(pty.pid)
        self._condition = threading.Condition()
        self._chunks: deque[str] = deque()
        self._buffered = 0
        self._read_error: Exception | None = None
        self._last_output_at = time.monotonic()
        self._reading = True
        self._closed = False
        self._exit_wake = False
        kernel = _windows_kernel()
        self._process_handle = kernel.open_process(self._pid)
        try:
            self._close_event = kernel.create_event()
        except BaseException:
            kernel.close_handle(self._process_handle)
            raise
        self._pump = threading.Thread(target=self._read_output, name="vbot-conpty", daemon=True)
        self._watcher = threading.Thread(
            target=self._watch_exit, name="vbot-conpty-exit", daemon=True
        )
        try:
            self._watcher.start()
        except BaseException:
            kernel.close_handle(self._process_handle)
            kernel.close_handle(self._close_event)
            raise
        try:
            self._pump.start()
        except BaseException:
            self.close()
            raise

    @property
    def pid(self) -> int:
        return self._pid

    def _read_output(self) -> None:
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(
                        lambda: self._closed or self._buffered < _MAX_BUFFERED_CHARS
                    )
                    if self._closed:
                        break
                text = self._pty.read(blocking=True)
                if text:
                    with self._condition:
                        self._buffered += len(text)
                        self._chunks.append(text)
                        self._last_output_at = time.monotonic()
                        self._condition.notify_all()
                elif self._pty.iseof():
                    break
        except EOFError:
            pass
        except Exception as error:
            with self._condition:
                if not self._closed:
                    self._read_error = error
        finally:
            with self._condition:
                self._reading = False
                self._condition.notify_all()

    def _watch_exit(self) -> None:
        kernel = _windows_kernel()
        if not kernel.wait_for_either(self._process_handle, self._close_event):
            return
        with self._condition:
            self._last_output_at = time.monotonic()
            while not self._closed:
                if self._chunks:
                    self._condition.wait()
                    continue
                remaining = _EXIT_OUTPUT_QUIET_SECONDS - (time.monotonic() - self._last_output_at)
                if remaining <= 0:
                    self._exit_wake = True
                    self._condition.notify_all()
                    return
                self._condition.wait(remaining)

    def read(self, size: int) -> str:
        with self._condition:
            if not (self._chunks or self._exit_wake or self._closed or not self._reading):
                self._condition.wait(TERMINAL_READ_TIMEOUT_SECONDS)
            if self._chunks:
                return self._take(size)
            if self._closed:
                raise EOFError
            if self._read_error is not None:
                raise OSError(f"ConPTY output failed: {self._read_error}") from self._read_error
            if not self._reading or self._exit_wake:
                raise EOFError
            # An ordinary read timeout must not let a caller skip the exit drain.
            return ""

    def _take(self, size: int) -> str:
        parts: list[str] = []
        remaining = size
        while self._chunks and remaining > 0:
            chunk = self._chunks.popleft()
            if len(chunk) > remaining:
                self._chunks.appendleft(chunk[remaining:])
                chunk = chunk[:remaining]
            parts.append(chunk)
            remaining -= len(chunk)
        self._buffered -= size - remaining
        if not self._chunks:
            self._last_output_at = time.monotonic()
        self._condition.notify_all()
        return "".join(parts)

    def write(self, text: str) -> None:
        if self._closed or not self.is_alive():
            raise TerminalWriteClosedError
        # ConPTY via pywinpty returns zero even for a successful write.
        with _winpty_errors():
            self._pty.write(text)

    def resize(self, rows: int, columns: int) -> None:
        with _winpty_errors():
            self._pty.set_size(columns, rows)

    def is_alive(self) -> bool:
        with _winpty_errors():
            return bool(self._pty.isalive())

    def exit_code(self) -> int | None:
        with _winpty_errors():
            value = self._pty.get_exitstatus()
        return int(value) if isinstance(value, int) else None

    def terminate(self) -> None:
        if self.is_alive():
            with contextlib.suppress(OSError):
                os.kill(self._pid, signal.SIGTERM)

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        kernel = _windows_kernel()
        kernel.set_event(self._close_event)
        self._watcher.join()
        kernel.close_handle(self._close_event)
        kernel.close_handle(self._process_handle)
        # A cancel reaches only a read in progress: repeat it until the pump ends.
        deadline = time.monotonic() + _CLOSE_READER_SECONDS
        while self._pump.is_alive() and time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                self._pty.cancel_io()
            self._pump.join(_CLOSE_GRACE_SECONDS / 10)
        # As with pywinpty's close, a program that outlived its tree kill ends here.
        self.terminate()


@contextlib.contextmanager
def _winpty_errors() -> Iterator[None]:
    from winpty import WinptyError

    try:
        yield
    except WinptyError as error:
        raise OSError(str(error)) from error


class _WindowsKernel:
    """The kernel32 calls the ConPTY adapter waits with."""

    _SYNCHRONIZE = 0x00100000
    _INFINITE = 0xFFFFFFFF

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = (
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        )
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.WaitForMultipleObjects.argtypes = (
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.BOOL,
            wintypes.DWORD,
        )
        kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._ctypes = ctypes
        self._handle_type = wintypes.HANDLE
        self._kernel32 = kernel32

    def open_process(self, pid: int) -> int:
        # The ConPTY holds the program's own handle, so its pid stays unique.
        handle = self._kernel32.OpenProcess(self._SYNCHRONIZE, False, pid)
        if not handle:
            raise self._ctypes.WinError(self._ctypes.get_last_error())  # type: ignore[attr-defined]
        return int(handle)

    def create_event(self) -> int:
        handle = self._kernel32.CreateEventW(None, True, False, None)
        if not handle:
            raise self._ctypes.WinError(self._ctypes.get_last_error())  # type: ignore[attr-defined]
        return int(handle)

    def set_event(self, handle: int) -> None:
        self._kernel32.SetEvent(handle)

    def wait_for_either(self, process: int, event: int) -> bool:
        """Wait until *process* exits (True) or *event* is set (False)."""
        handles = (self._handle_type * 2)(process, event)
        result = self._kernel32.WaitForMultipleObjects(2, handles, False, self._INFINITE)
        return bool(result == 0)

    def close_handle(self, handle: int) -> None:
        self._kernel32.CloseHandle(handle)


@functools.cache
def _windows_kernel() -> _WindowsKernel:
    return _WindowsKernel()


class _PosixTerminalAdapter:
    """A PTY master and the session-leading child process that holds its slave."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        master_fd: int,
        child_exit: GuardedChildExit | None = None,
    ) -> None:
        self._process = process
        self._child_exit = child_exit
        self._fd = master_fd
        # A byte that is no UTF-8 reads as a lone surrogate, so the Session can
        # log the bytes exactly as they came.
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")
        self._lock = threading.Lock()
        self._users = 0
        self._closed = False
        self._read_selector: selectors.BaseSelector | None = None
        self._resources = contextlib.ExitStack()
        self._resources.callback(os.close, master_fd)
        # Release the master and its selector once, after the last operation,
        # even when a naturally finished adapter is dropped without close().
        self._release = weakref.finalize(self, self._resources.close)
        os.set_blocking(master_fd, False)

    @property
    def pid(self) -> int:
        return int(self._process.pid)

    @contextlib.contextmanager
    def _master(self, *, writing: bool = False) -> Iterator[int]:
        """Hold the master open for one operation, so its number cannot be reused meanwhile."""
        with self._lock:
            if self._closed:
                if writing:
                    raise TerminalWriteClosedError
                raise EOFError
            self._users += 1
        try:
            yield self._fd
        finally:
            with self._lock:
                self._users -= 1
                release = self._closed and not self._users
            if release:
                self._release()

    def _ready(self, fd: int, events: int) -> bool:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, events)
            return bool(selector.select(TERMINAL_READ_TIMEOUT_SECONDS))

    def _read_ready(self, fd: int) -> bool:
        with self._lock:
            selector = self._read_selector
            if selector is None:
                # The active master lease keeps the fd live through registration.
                selector = selectors.DefaultSelector()
                try:
                    selector.register(fd, selectors.EVENT_READ)
                except BaseException:
                    selector.close()
                    raise
                self._resources.callback(selector.close)
                self._read_selector = selector
        return bool(selector.select(TERMINAL_READ_TIMEOUT_SECONDS))

    def read(self, size: int) -> str:
        with self._master() as fd:
            if not self._read_ready(fd):
                raise TimeoutError
            try:
                data = os.read(fd, size)
            except BlockingIOError:
                raise TimeoutError from None
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                # Linux reports EIO once every holder of the terminal closed it.
                data = b""
        if not data:
            # The output ended: the bytes of a character it cut off still
            # reach the Session, which logs them as they came.
            rest = self._decoder.decode(b"", final=True)
            if rest:
                return rest
            raise EOFError
        return self._decoder.decode(data, final=False)

    def write(self, text: str) -> None:
        remaining = memoryview(text.encode("utf-8"))
        with self._master(writing=True) as fd:
            started = False
            while remaining:
                if self._closed:
                    if not started:
                        raise TerminalWriteClosedError
                    raise EOFError
                try:
                    written = os.write(fd, remaining)
                except BlockingIOError:
                    self._ready(fd, selectors.EVENT_WRITE)
                    continue
                if not written:
                    raise EOFError
                started = True
                remaining = remaining[written:]

    def resize(self, rows: int, columns: int) -> None:
        with self._master() as fd:
            _set_window_size(fd, rows, columns)

    def is_alive(self) -> bool:
        if self._child_exit is not None and self._child_exit.poll() is not None:
            return False
        return self._process.poll() is None

    def exit_code(self) -> int | None:
        if self._child_exit is not None:
            code = self._child_exit.wait_blocking(_EXIT_STATUS_GRACE_SECONDS)
            if code is not None:
                return code
        # Output ends while the kernel still finishes the child's exit.
        try:
            return_code = self._process.wait(timeout=_EXIT_STATUS_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            return None
        return return_code if return_code >= 0 else 128 - return_code

    def terminate(self) -> None:
        kill_process_tree(self._process)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            release = not self._users
        if release:
            self._release()
        # Closing the master hangs up the terminal, which signals its session.
        try:
            self._process.wait(timeout=_CLOSE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            kill_process_tree(self._process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._process.wait(timeout=_CLOSE_GRACE_SECONDS)
        finally:
            if self._child_exit is not None:
                self._child_exit.close()


def _spawn_posix_terminal(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str], rows: int, columns: int
) -> _PosixTerminalAdapter:
    """Start *argv* as a session leader on a new PTY, without Python code in the fork.

    A ``preexec_fn`` or ``os.forkpty`` would run Python in the child of this
    multi-threaded server, where a lock another thread held at fork can
    deadlock it. Without one, CPython starts the child in C. The PTY becomes the
    controlling terminal in the guardian, after exec.
    """
    if sys.platform == "win32":
        raise OSError("POSIX terminals are not available on Windows")
    _require_program(argv[0], cwd, env)
    master_fd, slave_fd = os.openpty()
    child_exit: GuardedChildExit | None = None
    try:
        launch = guarded_process_launch(argv, env=env, controlling_terminal=True, report_exit=True)
        child_exit = launch.child_exit
        _set_window_size(master_fd, rows, columns)
        process = subprocess.Popen(
            launch.argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=cwd,
            env=dict(env),
            start_new_session=True,
            pass_fds=launch.pass_fds,
        )
    except BaseException:
        os.close(master_fd)
        if child_exit is not None:
            child_exit.close()
        raise
    finally:
        os.close(slave_fd)
        if child_exit is not None:
            child_exit.spawned()
    record_shell_process(process.pid)
    return _PosixTerminalAdapter(process, master_fd, child_exit)


def _require_program(program: str, cwd: Path, env: Mapping[str, str]) -> None:
    """Report a missing program at launch; the guardian would only find out inside the PTY."""
    if os.path.dirname(program):
        found = shutil.which(os.path.join(cwd, program))
    else:
        found = shutil.which(program, path=env.get("PATH", os.defpath))
    if found is None:
        raise FileNotFoundError(errno.ENOENT, "No executable program found", program)


def _set_window_size(fd: int, rows: int, columns: int) -> None:
    if sys.platform == "win32":
        raise OSError("PTY window sizes exist only on POSIX")
    import fcntl
    import termios

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


def spawn_terminal_adapter(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    rows: int,
    columns: int,
    *,
    command_line: str | None = None,
    platform_name: str = os.name,
) -> TerminalAdapter:
    if platform_name == "nt":
        executable, arguments = _windows_command(argv, env, command_line, cwd=cwd)
        with _winpty_errors():
            pty = _spawn_windows_process(executable, arguments, cwd, env, rows, columns)
            try:
                record_shell_process(pty.pid)
                return _WindowsTerminalAdapter(pty)
            except BaseException:
                if pty.isalive():
                    os.kill(pty.pid, signal.SIGTERM)
                raise
    if command_line is not None:
        raise ValueError("An exact command line exists only on Windows")
    return _spawn_posix_terminal(argv, cwd, env, rows, columns)


def terminate_process_tree(adapter: TerminalAdapter, *, targets: list[Any] | None = None) -> None:
    """Terminate the captured tree, retaining surviving identities for a retry."""
    if not adapter.is_alive() and not targets:
        return
    try:
        kill_process_tree(adapter, targets=targets)
    except ProcessLookupError:
        return


def windows_command_processor_line(command: str, arguments: Sequence[str]) -> str:
    """Render a program and its arguments as a cmd.exe command line.

    Inside ``cmd /s /c "<line>"`` or ``/k`` the line works as if it were typed
    at the prompt, and the program receives every argument unchanged. A batch
    program, such as an npm program shim, hands its arguments to cmd once
    more with ``%*``; cmd then reads them as commands where its quote state
    differs from the C runtime's (BatBadBut, CVE-2024-24576). So every
    argument cmd or the C runtime could act on is quoted, with each quote
    inside it doubled, which both read alike: cmd's metacharacters stay inside
    quotes on both readings. A percent sign stands alone between quotes, so
    every %name% that cmd or PowerShell's ``--%`` could expand has quotes in
    its name, which no variable has.

    Raises UnpassableArgumentError for a line break or NUL in the command or
    an argument, and for a quote in the command: cmd ends its command line at
    a line break, and a program name cannot hold a quote.
    """
    if _CMD_UNPASSABLE.search(command) or '"' in command:
        raise UnpassableArgumentError(
            "the program name contains a quote or line break, which cmd.exe cannot run",
            index=None,
        )
    words = [_command_processor_word(command)]
    for index, value in enumerate(arguments, start=1):
        if _CMD_UNPASSABLE.search(value):
            raise UnpassableArgumentError(
                f"argument {index} contains a line break or NUL character, which cmd.exe cannot "
                "pass to a program",
                index=index,
                value=value,
            )
        words.append(_command_processor_word(value))
    return " ".join(words)


def _command_processor_word(value: str) -> str:
    """Quote *value* for cmd.exe and the C runtime that parses it afterwards."""
    quote = (
        not value
        or value.endswith("\\")
        or any(
            (character.isascii() and character not in _CMD_PLAIN) or not character.isprintable()
            for character in value
        )
    )
    word: list[str] = []
    backslashes = 0
    for character in value:
        if character == "\\":
            backslashes += 1
            word.append(character)
            continue
        # Backslashes before a quote are doubled to stay literal.
        if character == '"':
            # A doubled quote is one literal quote inside a quoted argument.
            word.append("\\" * backslashes + '""')
        elif character == "%":
            # Close the quotes before the percent sign and open them after it.
            word.append("\\" * backslashes + '"%"')
        else:
            word.append(character)
        backslashes = 0
    text = "".join(word)
    if not quote:
        return text
    return f'"{text}{"\\" * backslashes}"'


def windows_program(command: str, search_path: str | None, *, cwd: Path | None = None) -> str:
    """Return the program file Windows starts for *command*.

    A name without a folder is looked up on *search_path*. Windows starts a
    program by its full path, which drops the trailing dots and spaces of the
    last part: ``tool.cmd.`` and ``tool.cmd `` start the batch program
    ``tool.cmd`` (CVE-2024-43402). The returned name is normalized the same
    way, so a check of its extension sees the program that runs. A name that
    is no file comes back unchanged.
    """
    if cwd is not None and ntpath.dirname(command):
        command = ntpath.join(str(cwd), command)
    found = shutil.which(command, path=search_path)
    if found is None:
        if not os.path.isfile(command):
            return command
        found = command
    full = ntpath.abspath(found)
    folder, name = ntpath.split(full)
    trimmed = name.rstrip(". ")
    return ntpath.join(folder, trimmed) if trimmed else full


def is_batch_program(program: str) -> bool:
    """Whether Windows runs *program* (from ``windows_program``) through cmd.exe."""
    return ntpath.splitext(program)[1].lower() in {".bat", ".cmd"}


def _windows_command(
    argv: Sequence[str],
    env: Mapping[str, str],
    command_line: str | None,
    *,
    cwd: Path | None = None,
) -> tuple[str, str]:
    """Return the executable and the command line after it.

    Batch launchers (``.cmd``/``.bat``, such as npm's program shims) run
    through the command processor, whose own grammar the line follows; other
    programs get the C runtime quoting of their arguments.
    """
    executable = windows_program(argv[0], env.get("PATH"), cwd=cwd)
    if command_line is not None:
        return executable, command_line
    if not is_batch_program(executable):
        return executable, subprocess.list2cmdline(argv[1:])
    command_processor = env.get("COMSPEC") or os.environ.get("COMSPEC") or "cmd.exe"
    line = windows_command_processor_line(executable, argv[1:])
    return (
        shutil.which(command_processor, path=env.get("PATH")) or command_processor,
        f'{WINDOWS_COMMAND_PROCESSOR_OPTIONS} /s /c "{line}"',
    )


def _spawn_windows_process(
    executable: str, arguments: str, cwd: Path, env: Mapping[str, str], rows: int, columns: int
) -> Any:
    """Start *executable* with an exact command line behind ConPTY; return the PTY.

    ``PtyProcess.spawn`` would join an argument list with the C runtime rules,
    which cmd.exe does not use; the line is kept as given.
    """
    from winpty import PTY

    if not os.path.isfile(executable):
        raise FileNotFoundError(errno.ENOENT, "No executable program found", executable)
    _accept_console_interrupts()
    backend = os.environ.get("PYWINPTY_BACKEND")
    pty = PTY(columns, rows, backend=int(backend) if backend is not None else None)
    environment = "\0".join(f"{key}={value}" for key, value in env.items()) + "\0"
    if arguments:
        spawned = pty.spawn(executable, cwd=str(cwd), env=environment, cmdline=" " + arguments)
    else:
        spawned = pty.spawn(executable, cwd=str(cwd), env=environment)
    if not spawned:
        raise OSError(f"ConPTY could not start {executable}")
    return pty


def _accept_console_interrupts() -> None:
    """Let Terminal programs receive Ctrl+C.

    A process started in a new process group, as the managed Server is,
    ignores Ctrl+C, and its children inherit that, ConPTY children included:
    Ctrl+C typed into a Terminal would then not stop a console program. The
    managed Server's own console is hidden, so it clears the inherited
    setting for itself and its children; a Server run in the foreground
    already processes Ctrl+C.
    """
    if sys.platform == "win32":
        import ctypes

        ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)


__all__ = [
    "WINDOWS_COMMAND_PROCESSOR_OPTIONS",
    "TerminalAdapter",
    "TerminalAdapterFactory",
    "UnpassableArgumentError",
    "default_terminal_argv",
    "is_batch_program",
    "spawn_terminal_adapter",
    "terminate_process_tree",
    "windows_command_processor_line",
    "windows_program",
]
