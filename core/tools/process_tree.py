"""Every process a command starts: liveness, CPU time, child exit codes and the kill.

Shared by the shell's ``CommandManager`` and the interactive terminals. A
command's shell is the root of a process tree whose members can outlive it,
detach from it (``Start-Process``, ``nohup``, ``&``) or fail while the shell
reports success. ``track_process_tree`` captures the tree right after the
root starts:

- Windows: a Job Object holds the root and, by inheritance, every process it
  creates; children that explicitly break away (``CREATE_BREAKAWAY_FROM_JOB``)
  leave it, which the vBot update handoff needs. Job notifications record the
  exit codes of the root's direct children, so a native program's failure is a
  fact even when PowerShell reduces it to exit code 1. PowerShell's job hosts
  (``&``, ``Start-Job``) are counted apart: PowerShell ends them as it exits,
  always with code 0xFFFFFFFF, which is no failure of theirs. A root that already runs
  when it is tracked can create a process in the moment before the job
  assignment, which escapes; a root created suspended and resumed only after
  tracking has no such moment.
- Linux guarded launches: the root is a subreaper which retains orphaned
  descendants across ``setsid`` and double-fork. Its exit confirms the whole
  tree ended. Other POSIX launches retain session-based observation.

``observe_process_tree`` captures an interactive program's tree the same way,
for its liveness and CPU time only: closing it kills nothing.

Facts are best effort where the platform is: Windows does not guarantee job
notifications, and a child is opened only once the notification of its start
is handled, so a child that has ended and been released by its parent by then
leaves no exit code. A missing child exit code proves nothing. Liveness and CPU
time come from authoritative queries. Windows facts identify MSVC telemetry
helpers by their full executable path; only CommandManager uses that fact to
clean up a tree containing no remaining command work.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PureWindowsPath
from typing import Any, Protocol, cast

import psutil  # type: ignore[import-untyped]

from core.utils.processes import find_process_guardian, stop_process_guardian

# CPU time a whole tree may use within a quiet or idle window and still count
# as quiet: a trace, not work.
IDLE_CPU_SECONDS = 0.15
# How often an owner whose output ended - a command's after its shell exited -
# checks whether the tree's processes ended.
TREE_POLL_SECONDS = 1.0

_TERMINATE_CONFIRM_SECONDS = 5.0
_TERMINATE_POLL_SECONDS = 0.05
_MAX_LISTED_PROCESSES = 64


@dataclass(frozen=True, slots=True)
class RunningProcess:
    pid: int
    name: str
    # An incidental toolchain process safe to end once no command work remains.
    helper: bool = False


@dataclass(frozen=True, slots=True)
class ProgramExit:
    """A direct child of the root that exited with a non-zero code."""

    name: str
    exit_code: int
    # Best-effort invocation selector, without code, revisions or trailing arguments.
    invocation: str = ""

    def describe(self) -> str:
        code = f"{self.exit_code}"
        if self.exit_code >= 0x80000000:
            code += f" (0x{self.exit_code:08X})"
        identity = f" ({self.invocation})" if self.invocation else ""
        return f"{self.name} exited with code {code}{identity}"


@dataclass(frozen=True, slots=True)
class ProcessTreeFacts:
    # Processes of the tree still running, the root included while it runs.
    running: tuple[RunningProcess, ...]
    # Total CPU time the tree has used so far, in seconds.
    cpu_seconds: float
    # Processes ever started in the tree; a change means new activity.
    started: int
    nonzero_exits: tuple[ProgramExit, ...]
    # PowerShell job hosts of the root that ended, whatever their exit code.
    jobs_ended: int = 0


class KillNotConfirmedError(OSError):
    """The kill reached the tree, but not every process ended within the wait.

    Processes that end later end because of the kill.
    """


class ProcessTree(Protocol):
    """The process tree of one shell command or of one terminal's program."""

    def facts(self) -> ProcessTreeFacts: ...

    def exit_count(self) -> int:
        """How many failed child exits are recorded so far; does not block."""

    def terminate(self) -> None:
        """Kill every process of the tree and wait until none runs.

        Raises ``KillNotConfirmedError`` when the kill was sent but processes
        still ran after the wait or could not be checked, and another OSError
        when the operating system refused the kill, so no process got it.
        """

    def close(self) -> None:
        """Release tracking resources once the tree has ended or was terminated.

        On Windows a process still in a command's tree is killed (kill-on-close job).
        """


ProcessTreeTracker = Callable[[int], ProcessTree]


def track_process_tree(root_pid: int) -> ProcessTree:
    """Start tracking the tree of the just-started *root_pid*."""
    if sys.platform == "win32":
        return _WindowsJobTree(root_pid, kill_on_close=True)
    return _PosixSessionTree(root_pid)


def listening_pids() -> frozenset[int]:
    """The ids of the processes listening on a TCP port now, in one socket read. Blocks.

    Raises ``psutil.AccessDenied`` where the platform keeps sockets private
    (macOS without root); a socket whose process is not visible has no id here.
    """
    return frozenset(
        connection.pid
        for connection in psutil.net_connections(kind="tcp")
        if connection.status == psutil.CONN_LISTEN and connection.pid
    )


def observe_process_tree(root_pid: int) -> ProcessTree:
    """Observe the tree of the just-started interactive *root_pid*.

    Unlike ``track_process_tree``, closing the observer leaves every process
    running: an interactive program's lifetime stays with its terminal.
    """
    if sys.platform == "win32":
        return _WindowsJobTree(root_pid, kill_on_close=False)
    return _PosixSessionTree(root_pid)


def sample_process_tree(tree: ProcessTree) -> tuple[frozenset[int], float, int]:
    """Return the running PIDs, accumulated CPU seconds and start count for activity."""
    if isinstance(tree, _WindowsJobTree):
        return tree.activity_sample()
    facts = tree.facts()
    return frozenset(process.pid for process in facts.running), facts.cpu_seconds, facts.started


# POSIX


class _PosixSessionTree:
    def __init__(self, root_pid: int) -> None:
        self._sid = root_pid
        self._started: set[int] = set()
        self._guardian = find_process_guardian(root_pid)

    def _members(self) -> list[Any]:
        if self._guardian is not None:
            try:
                # The live subreaper adopts double-forked/setsid descendants.
                # It stays alive until every descendant has been reaped.
                children = list(self._guardian.children(recursive=True))
                # A reparent can race psutil's enumeration. Only the guardian's
                # own exit proves the tree empty (waitpid reported ECHILD).
                return children or [self._guardian]
            except psutil.NoSuchProcess:
                return []
        members = []
        getsid = cast(Any, os).getsid
        # Membership needs only the PID. Gather names after the session check.
        for process in psutil.process_iter():
            try:
                if getsid(process.pid) == self._sid:
                    members.append(process)
            except OSError:
                continue
        return members

    def facts(self) -> ProcessTreeFacts:
        running: list[RunningProcess] = []
        cpu = 0.0
        for process in self._members():
            try:
                times = process.cpu_times()
                if process.status() == psutil.STATUS_ZOMBIE:
                    continue
            except psutil.Error:
                continue
            cpu += float(times.user) + float(times.system)
            self._started.add(process.pid)
            try:
                name = process.name()
            except psutil.NoSuchProcess:
                continue
            running.append(RunningProcess(process.pid, name))
        if not running and self._guardian is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                if self._guardian.is_running() and self._guardian.status() != psutil.STATUS_ZOMBIE:
                    # Enumeration can catch the old parent as a zombie while
                    # its children are being adopted. Keep the task live until
                    # the guardian itself confirms no child remains.
                    running.append(RunningProcess(self._sid, self._guardian.name()))
        return ProcessTreeFacts(
            running=tuple(running[:_MAX_LISTED_PROCESSES]),
            cpu_seconds=cpu,
            started=len(self._started),
            nonzero_exits=(),
        )

    def exit_count(self) -> int:
        return 0

    def terminate(self) -> None:
        if self._guardian is not None:
            try:
                stop_process_guardian(self._guardian, timeout=_TERMINATE_CONFIRM_SECONDS)
            except PermissionError:
                raise
            except OSError as error:
                raise KillNotConfirmedError(str(error)) from error
            return
        kill = cast(Any, os).killpg
        hard = getattr(signal, "SIGKILL", signal.SIGTERM)
        # Whether the kill reached a process: only then can the tree be ending of it.
        sent = False
        try:
            kill(self._sid, hard)
            sent = True
        except ProcessLookupError, PermissionError:
            # No process left in the group, or none vBot may signal; members
            # in other groups of the session are killed one by one below.
            pass
        deadline = time.monotonic() + _TERMINATE_CONFIRM_SECONDS
        while True:
            members = self._live_members()
            if not members:
                return
            for process in members:
                try:
                    process.kill()
                except Exception:
                    continue
                sent = True
            if not sent:
                raise OSError(
                    f"The operating system refused to kill the {len(members)} processes "
                    "of the command"
                )
            if time.monotonic() >= deadline:
                raise KillNotConfirmedError(
                    f"{len(members)} processes of the command survived the kill"
                )
            time.sleep(_TERMINATE_POLL_SECONDS)

    def _live_members(self) -> list[Any]:
        live = []
        for process in self._members():
            with contextlib.suppress(psutil.Error):
                if process.status() != psutil.STATUS_ZOMBIE:
                    live.append(process)
        return live

    def close(self) -> None:
        return


# Windows

_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_BASIC_ACCOUNTING = 1
_JOB_BASIC_PROCESS_ID_LIST = 3
_JOB_ASSOCIATE_COMPLETION_PORT = 7
_JOB_EXTENDED_LIMITS = 9
_MSG_ACTIVE_PROCESS_ZERO = 4
_MSG_NEW_PROCESS = 6
_MSG_EXIT_PROCESS = 7
_MSG_ABNORMAL_EXIT_PROCESS = 8
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_NAME_NATIVE = 0x00000001
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF
_STILL_ACTIVE = 259


class _Kernel:
    """kernel32/ntdll entry points with explicit signatures, loaded once."""

    _instance: _Kernel | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        from ctypes import wintypes

        windll = cast(Any, ctypes).WinDLL
        self.kernel32 = k = windll("kernel32", use_last_error=True)
        self.ntdll = n = windll("ntdll")
        handle = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k.CreateJobObjectW.restype = handle
        k.SetInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = (
            handle,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (handle, handle)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = (handle, wintypes.UINT)
        k.TerminateJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.OpenProcess.restype = handle
        k.GetExitCodeProcess.argtypes = (handle, ctypes.POINTER(wintypes.DWORD))
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.QueryFullProcessImageNameW.argtypes = (
            handle,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.CloseHandle.argtypes = (handle,)
        k.CloseHandle.restype = wintypes.BOOL
        k.CreateIoCompletionPort.argtypes = (handle, handle, ctypes.c_size_t, wintypes.DWORD)
        k.CreateIoCompletionPort.restype = handle
        k.GetQueuedCompletionStatus.argtypes = (
            handle,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.DWORD,
        )
        k.GetQueuedCompletionStatus.restype = wintypes.BOOL
        n.NtQueryInformationProcess.argtypes = (
            handle,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
        )
        n.NtQueryInformationProcess.restype = ctypes.c_long

    @classmethod
    def get(cls) -> _Kernel:
        with cls._lock:
            if cls._instance is None:
                cls._instance = _Kernel()
            return cls._instance

    def error(self) -> OSError:
        windows_ctypes = cast(Any, ctypes)
        return cast(OSError, windows_ctypes.WinError(windows_ctypes.get_last_error()))


@lru_cache(maxsize=16)
def _job_pid_list_type(capacity: int) -> type[ctypes.Structure]:
    class ProcessIdList(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", ctypes.c_uint32),
            ("NumberOfProcessIdsInList", ctypes.c_uint32),
            ("ProcessIdList", ctypes.c_size_t * capacity),
        ]

    return ProcessIdList


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _AssociateCompletionPort(ctypes.Structure):
    _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", ctypes.c_void_p)]


class _ProcessBasicInformation(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_long),
        ("PebBaseAddress", ctypes.c_void_p),
        ("AffinityMask", ctypes.c_size_t),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


class _JobNotifications:
    """One completion port and thread that route job messages to their trees."""

    _instance: _JobNotifications | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._kernel = _Kernel.get()
        port = self._kernel.kernel32.CreateIoCompletionPort(ctypes.c_void_p(-1), None, 0, 1)
        if not port:
            raise self._kernel.error()
        self.port = port
        self._trees: dict[int, _WindowsJobTree] = {}
        self._next_key = 1
        self._trees_lock = threading.Lock()
        threading.Thread(target=self._run, name="vbot-command-jobs", daemon=True).start()

    @classmethod
    def get(cls) -> _JobNotifications:
        with cls._lock:
            if cls._instance is None:
                cls._instance = _JobNotifications()
            return cls._instance

    def register(self, tree: _WindowsJobTree) -> int:
        with self._trees_lock:
            key = self._next_key
            self._next_key += 1
            self._trees[key] = tree
            return key

    def unregister(self, key: int) -> None:
        with self._trees_lock:
            self._trees.pop(key, None)

    def _run(self) -> None:
        from ctypes import wintypes

        message = wintypes.DWORD()
        key = ctypes.c_size_t()
        value = ctypes.c_void_p()
        while True:
            if not self._kernel.kernel32.GetQueuedCompletionStatus(
                self.port, ctypes.byref(message), ctypes.byref(key), ctypes.byref(value), _INFINITE
            ):
                continue
            with self._trees_lock:
                tree = self._trees.get(int(key.value))
            if tree is not None:
                with contextlib.suppress(Exception):
                    tree.notify(int(message.value), int(value.value or 0))


class _WindowsJobTree:
    def __init__(self, root_pid: int, *, kill_on_close: bool) -> None:
        self._kernel = kernel = _Kernel.get()
        self._k = k = kernel.kernel32
        self._root_pid = root_pid
        self._lock = threading.Lock()
        # Per child: its handle, image name, invocation and whether it is a job host.
        self._children: dict[int, tuple[Any, str, str, bool]] = {}
        self._exits: list[ProgramExit] = []
        self._jobs_ended = 0
        self._empty = threading.Event()
        self._closed = False
        self._job_users = 0
        job = k.CreateJobObjectW(None, None)
        if not job:
            raise kernel.error()
        self._job = job
        self._notifications = _JobNotifications.get()
        self._key = self._notifications.register(self)
        try:
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_BREAKAWAY_OK | (
                _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE if kill_on_close else 0
            )
            self._set(_JOB_EXTENDED_LIMITS, limits)
            association = _AssociateCompletionPort(self._key, self._notifications.port)
            self._set(_JOB_ASSOCIATE_COMPLETION_PORT, association)
            root = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, root_pid)
            if not root:
                raise kernel.error()
            try:
                if not k.AssignProcessToJobObject(job, root):
                    raise kernel.error()
            finally:
                k.CloseHandle(root)
        except BaseException:
            self._notifications.unregister(self._key)
            k.CloseHandle(job)
            raise

    def _set(self, information_class: int, value: ctypes.Structure) -> None:
        if not self._k.SetInformationJobObject(
            self._job, information_class, ctypes.byref(value), ctypes.sizeof(value)
        ):
            raise self._kernel.error()

    def notify(self, message: int, pid: int) -> None:
        if message == _MSG_NEW_PROCESS:
            self._remember_child(pid)
        elif message in (_MSG_EXIT_PROCESS, _MSG_ABNORMAL_EXIT_PROCESS):
            self._record_exit(pid)
        elif message == _MSG_ACTIVE_PROCESS_ZERO:
            self._empty.set()

    def _remember_child(self, pid: int) -> None:
        if pid == self._root_pid:
            return
        handle = self._k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
        if not handle:
            return
        information = _ProcessBasicInformation()
        status = self._kernel.ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(information), ctypes.sizeof(information), None
        )
        if status != 0 or int(information.InheritedFromUniqueProcessId) != self._root_pid:
            self._k.CloseHandle(handle)
            return
        name = _image_name(self._k, handle) or f"process {pid}"
        invocation = _invocation(pid, name)
        job_host = _job_host(pid, name)
        with self._lock:
            if self._closed:
                self._k.CloseHandle(handle)
                return
            self._children[pid] = (handle, name, invocation, job_host)

    def _record_exit(self, pid: int) -> None:
        from ctypes import wintypes

        with self._lock:
            child = self._children.pop(pid, None)
        if child is None:
            return
        handle, name, invocation, job_host = child
        code = wintypes.DWORD()
        try:
            if job_host:
                with self._lock:
                    self._jobs_ended += 1
            elif self._k.GetExitCodeProcess(handle, ctypes.byref(code)):
                value = int(code.value)
                if value not in (0, _STILL_ACTIVE):
                    with self._lock:
                        self._exits.append(ProgramExit(name, value, invocation))
        finally:
            self._k.CloseHandle(handle)

    @contextlib.contextmanager
    def _use_job(self) -> Iterator[None]:
        with self._lock:
            if self._closed:
                raise OSError("Process tree is closed")
            self._job_users += 1
        try:
            yield
        finally:
            with self._lock:
                self._job_users -= 1
                if self._closed and not self._job_users:
                    self._k.CloseHandle(self._job)

    def facts(self) -> ProcessTreeFacts:
        with self._use_job():
            return self._facts()

    def activity_sample(self) -> tuple[frozenset[int], float, int]:
        with self._use_job():
            accounting = self._accounting()
            pids = self._running_pids() if accounting.ActiveProcesses else ()
            return frozenset(pids), _cpu_seconds(accounting), int(accounting.TotalProcesses)

    def _facts(self) -> ProcessTreeFacts:
        accounting = self._accounting()
        running = self._running() if accounting.ActiveProcesses else ()
        with self._lock:
            exits = tuple(self._exits)
            jobs_ended = self._jobs_ended
        return ProcessTreeFacts(
            running=running,
            cpu_seconds=_cpu_seconds(accounting),
            started=int(accounting.TotalProcesses),
            nonzero_exits=exits,
            jobs_ended=jobs_ended,
        )

    def exit_count(self) -> int:
        with self._lock:
            return len(self._exits)

    def _running_pids(self) -> tuple[int, ...]:
        capacity = _MAX_LISTED_PROCESSES
        while True:
            listing = _job_pid_list_type(capacity)()
            if self._k.QueryInformationJobObject(
                self._job,
                _JOB_BASIC_PROCESS_ID_LIST,
                ctypes.byref(listing),
                ctypes.sizeof(listing),
                None,
            ):
                break
            error = self._kernel.error()
            if getattr(error, "winerror", None) != 234:  # ERROR_MORE_DATA
                raise error
            # A partial list cannot prove that only disposable helpers remain.
            capacity = max(capacity * 2, int(listing.NumberOfAssignedProcesses))
        return tuple(
            int(listing.ProcessIdList[index])
            for index in range(min(int(listing.NumberOfProcessIdsInList), capacity))
        )

    def _running(self) -> tuple[RunningProcess, ...]:
        processes = []
        for pid in self._running_pids():
            handle = self._k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            image = ""
            if handle:
                try:
                    image = _image_path(self._k, handle)
                finally:
                    self._k.CloseHandle(handle)
            name = PureWindowsPath(image).name if image else f"process {pid}"
            processes.append(
                RunningProcess(pid, name, helper=bool(_MSVC_TELEMETRY.fullmatch(image)))
            )
        return tuple(processes)

    def terminate(self) -> None:
        with self._use_job():
            self._terminate()

    def _terminate(self) -> None:
        if not self._k.TerminateJobObject(self._job, 1):
            # Refused: no process of the Job got the kill.
            raise self._kernel.error()
        deadline = time.monotonic() + _TERMINATE_CONFIRM_SECONDS
        try:
            while self._active() and time.monotonic() < deadline:
                self._empty.wait(_TERMINATE_POLL_SECONDS)
            active = self._active()
        except OSError as error:
            raise KillNotConfirmedError(
                f"Whether the processes of the command ended after the kill is unknown: {error}"
            ) from error
        if active:
            raise KillNotConfirmedError("Processes of the command survived the job termination")

    def _accounting(self) -> _BasicAccounting:
        accounting = _BasicAccounting()
        if not self._k.QueryInformationJobObject(
            self._job,
            _JOB_BASIC_ACCOUNTING,
            ctypes.byref(accounting),
            ctypes.sizeof(accounting),
            None,
        ):
            raise self._kernel.error()
        return accounting

    def _active(self) -> int:
        return int(self._accounting().ActiveProcesses)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            children, self._children = self._children, {}
            if not self._job_users:
                self._k.CloseHandle(self._job)
        self._notifications.unregister(self._key)
        for handle, *_identity in children.values():
            self._k.CloseHandle(handle)


def _cpu_seconds(accounting: _BasicAccounting) -> float:
    return float((accounting.TotalUserTime + accounting.TotalKernelTime) / 10_000_000)


def _image_name(kernel32: Any, handle: Any) -> str:
    return PureWindowsPath(_image_path(kernel32, handle)).name


def _image_path(kernel32: Any, handle: Any) -> str:
    from ctypes import wintypes

    size = wintypes.DWORD(1024)
    buffer = ctypes.create_unicode_buffer(size.value)
    # The native path still answers once the process has exited, the Win32 path
    # fails then, and a short-lived child may only be opened after its exit.
    if not kernel32.QueryFullProcessImageNameW(
        handle, _PROCESS_NAME_NATIVE, buffer, ctypes.byref(size)
    ):
        return ""
    return buffer.value


# Match the toolchain layout, never an arbitrary program called vctip.exe.
# QueryFullProcessImageNameW supplies a native absolute path, including for
# custom Visual Studio installation directories. Other processes stay work.
_MSVC_TELEMETRY = re.compile(
    r".+[\\/]VC[\\/]Tools[\\/]MSVC[\\/]\d+\.\d+\.\d+[\\/]bin[\\/]"
    r"Host(?:x86|x64|arm64)[\\/](?:x86|x64|arm|arm64|arm64ec)[\\/]vctip\.exe",
    re.IGNORECASE,
)


_PYTHON_IMAGE = re.compile(r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", re.IGNORECASE)
_NODE_IMAGE = re.compile(r"node(?:\.exe)?", re.IGNORECASE)
_POWERSHELL_IMAGE = re.compile(r"(?:pwsh|powershell)(?:\.exe)?", re.IGNORECASE)
# How PowerShell starts the process that runs a job (``pwsh -s -NoLogo -NoProfile``).
_JOB_HOST_OPTIONS = frozenset({"-s", "-servermode"})
# Node options that take the next argument as their value.
_NODE_VALUE_OPTIONS = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "--input-type",
        "-C",
        "--conditions",
        "--env-file",
        "--title",
        "--watch-path",
    }
)
# Node options without a value that do not select what runs.
_NODE_FLAGS = frozenset(
    {
        "--watch",
        "--trace-warnings",
        "--no-warnings",
        "--enable-source-maps",
        "--experimental-vm-modules",
        "--experimental-strip-types",
        "--experimental-transform-types",
        "--inspect",
        "--inspect-brk",
        "--expose-gc",
        "--no-deprecation",
        "--trace-deprecation",
        "--throw-deprecation",
        "--pending-deprecation",
        "--preserve-symlinks",
        "--abort-on-uncaught-exception",
        "--trace-uncaught",
    }
)
_NPM_COMMAND = re.compile(r"[a-z][a-z-]{0,30}")
_NPM_RUN = frozenset({"run", "run-script", "rum", "urn"})
_NPM_TEST = frozenset({"test", "t", "tst"})
# package.json script names; no "/" or "@", which could start a URL.
_NPM_SCRIPT = re.compile(r"[\w:.-]{1,100}")
# A registry package with an optional version, never a URL or a path.
_NPM_PACKAGE = re.compile(r"(?:@[\w.-]{1,50}/)?[\w.-]{1,60}(?:@[\w.^~-]{1,30})?")


def _job_host(pid: int, name: str) -> bool:
    """Whether a PowerShell child is the host of a background job (``&``, ``Start-Job``)."""
    if not _POWERSHELL_IMAGE.fullmatch(name):
        return False
    try:
        arguments = psutil.Process(pid).cmdline()
    except psutil.Error, OSError:
        return False
    return any(argument.casefold() in _JOB_HOST_OPTIONS for argument in arguments[1:])


def _invocation(pid: int, name: str) -> str:
    """Retain only a known interpreter selector or Git command from the child's argv.

    The command line can already be unavailable for a short-lived child. Its
    retained process handle still lets the exit code be recorded without it.
    Unknown interpreter options leave the selector unknown rather than risk
    mistaking an option's value for the script.
    """
    if _PYTHON_IMAGE.fullmatch(name):
        selector = _python_selector
    elif _NODE_IMAGE.fullmatch(name):
        selector = _node_selector
    elif name.casefold() in {"git", "git.exe"}:
        selector = _git_selector
    else:
        return ""
    try:
        arguments = psutil.Process(pid).cmdline()
    except psutil.Error, OSError:
        return ""
    return selector(arguments[1:])


def _git_selector(arguments: list[str]) -> str:
    """Identify a command whose exit code 1 is an answer: the ancestry predicate and
    ``diff``. Paths, config and object names are not retained."""
    index = 0
    while index < len(arguments):
        if arguments[index] in ("-C", "-c"):
            index += 2
        elif arguments[index] in ("--no-pager", "-P"):
            index += 1
        else:
            break
    if arguments[index : index + 1] == ["diff"]:
        return "diff"
    if arguments[index : index + 2] != ["merge-base", "--is-ancestor"]:
        return ""
    revisions = arguments[index + 2 :]
    if revisions[:1] == ["--"]:
        revisions = revisions[1:]
    if len(revisions) != 2 or any(not rev or rev.startswith("-") for rev in revisions):
        return ""
    return "merge-base --is-ancestor"


def _script(argument: str) -> str:
    """A script path as its identity; everything after it belongs to the script
    and can contain credentials. Long or control-bearing paths are rejected."""
    if not argument or len(argument) > 200 or not argument.isprintable():
        return ""
    return PureWindowsPath(argument).as_posix()


def _python_selector(arguments: list[str]) -> str:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument.startswith("-c"):
            return "-c"
        if argument.startswith("-m"):
            module = argument[2:] or (arguments[index] if index < len(arguments) else "")
            if len(module) <= 200 and all(part.isidentifier() for part in module.split(".")):
                return f"-m {module}"
            return ""
        if argument in ("-W", "-X", "--check-hash-based-pycs"):
            index += 1
            continue
        if argument.startswith(("-W", "-X", "--check-hash-based-pycs=")):
            continue
        if argument == "--":
            argument = arguments[index] if index < len(arguments) else ""
        elif argument == "-":
            return "-"
        elif argument.startswith("-"):
            if argument[1:] and all(flag in "bBdEiIOPqsSuvx" for flag in argument[1:]):
                continue
            return ""
        return _script(argument)
    return ""


def _node_selector(arguments: list[str]) -> str:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument in ("-e", "--eval") or argument.startswith("--eval="):
            return "-e"
        if argument in ("-p", "--print") or argument.startswith("--print="):
            return "-p"
        if argument in ("-pe", "-ep"):
            return "-p"
        if argument in ("-", "--test"):
            return argument
        if argument in _NODE_VALUE_OPTIONS:
            index += 1
            continue
        if argument in _NODE_FLAGS or (argument.startswith("--") and "=" in argument):
            continue
        if argument == "--":
            argument = arguments[index] if index < len(arguments) else ""
            index += 1
        elif argument.startswith("-"):
            return ""
        script = _script(argument)
        # npm and npx run as Node scripts; their command and script or package
        # name what ran, their other arguments are not read.
        tool = script.rsplit("/", 1)[-1].lower()
        if tool == "npm-cli.js":
            return _npm_selector(arguments[index:])
        if tool == "npx-cli.js":
            return _npx_selector(arguments[index:])
        return script
    return ""


def _npm_selector(arguments: list[str]) -> str:
    command = arguments[0] if arguments else ""
    if not _NPM_COMMAND.fullmatch(command):
        return "npm"
    if command in _NPM_TEST:
        return "npm test"
    if command not in _NPM_RUN:
        return f"npm {command}"
    script = arguments[1] if len(arguments) > 1 else ""
    if script.startswith("-") or not _NPM_SCRIPT.fullmatch(script):
        return "npm run"
    return f"npm run {script}"


def _npx_selector(arguments: list[str]) -> str:
    for argument in arguments:
        if argument in ("-y", "--yes", "--no"):
            continue
        if _NPM_PACKAGE.fullmatch(argument) and not argument.startswith(("-", ".")):
            return f"npx {argument}"
        break
    return "npx"


__all__ = [
    "IDLE_CPU_SECONDS",
    "TREE_POLL_SECONDS",
    "KillNotConfirmedError",
    "ProcessTree",
    "ProcessTreeFacts",
    "ProcessTreeTracker",
    "ProgramExit",
    "RunningProcess",
    "listening_pids",
    "observe_process_tree",
    "sample_process_tree",
    "track_process_tree",
]
