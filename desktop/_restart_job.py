"""Own the Windows update launcher and its descendants until the window hands over."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from ctypes import wintypes
from typing import Any, cast

from desktop._windows import win32_last_error, win32_library

_CREATE_SUSPENDED = 0x4
_KILL_ON_JOB_CLOSE = 0x2000
_SILENT_BREAKAWAY_OK = 0x1000
_EXTENDED_LIMIT_INFORMATION = 9


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class RestartJob:
    """No breakaway during startup. On release future children leave this Job."""

    _kernel: ctypes.CDLL
    _job: int
    _process: subprocess.Popen[bytes]

    def __init__(self, command: tuple[str, ...], environment: dict[str, str]) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        from core.utils.processes import subprocess_creation_flags

        kernel = self._kernel = win32_library("kernel32")
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL

        self._job = kernel.CreateJobObjectW(None, None)
        if not self._job:
            raise ctypes.WinError(win32_last_error())
        try:
            self._limits(_KILL_ON_JOB_CLOSE)
            self._process = subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess_creation_flags(new_process_group=True, breakaway=True)
                | _CREATE_SUSPENDED,
            )
            try:
                # Popen owns the original process handle throughout admission.
                process_handle = cast(Any, self._process)._handle
                if not kernel.AssignProcessToJobObject(self._job, process_handle):
                    raise ctypes.WinError(win32_last_error())
                ntdll = win32_library("ntdll")
                ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
                ntdll.NtResumeProcess.restype = wintypes.LONG
                status = ntdll.NtResumeProcess(process_handle)
                if status < 0:
                    raise OSError(f"Could not resume the Desktop launcher (NTSTATUS {status:#x})")
            except BaseException:
                self._process.kill()
                self._process.wait()
                raise
        except BaseException:
            kernel.CloseHandle(self._job)
            raise

    def _limits(self, flags: int) -> None:
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = flags
        if not self._kernel.SetInformationJobObject(
            self._job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise OSError(win32_last_error(), "Could not set Desktop restart Job limits")

    def poll(self) -> int | None:
        return self._process.poll()

    def finish(self, *, release: bool) -> None:
        if release:
            # Drop kill-on-close and let every later child silently leave. The
            # released Desktop can launch Terminals and its next update normally.
            self._limits(_SILENT_BREAKAWAY_OK)
        self._kernel.CloseHandle(self._job)
