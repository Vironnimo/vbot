"""Windows process creation flags and immediate Job inspection."""

import ctypes
import os
import subprocess
import sys
from functools import cache, lru_cache
from typing import Any, cast

_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
_JOB_OBJECT_BASIC_LIMIT_INFORMATION_CLASS = 2
_JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS = 3
_ERROR_MORE_DATA = 234
_UOI_FLAGS = 1
_WSF_VISIBLE = 1


def windows_process_session_id(pid: int) -> int | None:
    """Return a Windows Terminal Services session id, if the process can be queried."""
    if sys.platform != "win32" or not 0 < pid <= 0xFFFFFFFF:
        return None

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel32.ProcessIdToSessionId
    query.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    session = wintypes.DWORD()
    return int(session.value) if query(pid, ctypes.byref(session)) else None


def windows_has_visible_window_station() -> bool:
    """Whether the current process can open windows in its Windows session."""
    if sys.platform != "win32":
        return False

    from ctypes import wintypes

    class UserObjectFlags(ctypes.Structure):
        _fields_ = [
            ("inherit", wintypes.BOOL),
            ("reserved", wintypes.BOOL),
            ("flags", wintypes.DWORD),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    station = user32.GetProcessWindowStation
    station.argtypes = []
    station.restype = wintypes.HANDLE
    get_info = user32.GetUserObjectInformationW
    get_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.LPDWORD,
    ]
    get_info.restype = wintypes.BOOL
    flags = UserObjectFlags()
    needed = wintypes.DWORD()
    return bool(
        get_info(
            station(), _UOI_FLAGS, ctypes.byref(flags), ctypes.sizeof(flags), ctypes.byref(needed)
        )
        and flags.flags & _WSF_VISIBLE
    )


def subprocess_creation_flags(
    *,
    new_process_group: bool = False,
    breakaway: bool = False,
    platform_name: str = os.name,
) -> int:
    """Return platform flags for a windowless child process."""
    if platform_name != "nt":
        return 0

    flags = int(cast(Any, subprocess).CREATE_NO_WINDOW)
    if new_process_group:
        flags |= int(cast(Any, subprocess).CREATE_NEW_PROCESS_GROUP)
    if breakaway and _windows_explicit_breakaway_allowed():
        flags |= int(cast(Any, subprocess).CREATE_BREAKAWAY_FROM_JOB)
    return flags


@cache
def _immediate_job_api() -> tuple[Any, Any]:
    """Bind the native functions and their fixed-size limit structure once."""
    from ctypes import wintypes

    windows_ctypes = cast(Any, ctypes)

    class BasicLimitInformation(ctypes.Structure):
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

    kernel32 = windows_ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.LPBOOL]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    return kernel32, BasicLimitInformation


def _immediate_limit_flags() -> int | None:
    """Read the current limit flags; Job membership can change between calls."""
    from ctypes import wintypes

    windows_ctypes = cast(Any, ctypes)
    kernel32, limit_type = _immediate_job_api()
    in_job = wintypes.BOOL()
    if not kernel32.IsProcessInJob(kernel32.GetCurrentProcess(), None, ctypes.byref(in_job)):
        raise windows_ctypes.WinError(windows_ctypes.get_last_error())
    if not in_job.value:
        return None
    limits = limit_type()
    if not kernel32.QueryInformationJobObject(
        None,
        _JOB_OBJECT_BASIC_LIMIT_INFORMATION_CLASS,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
        None,
    ):
        raise windows_ctypes.WinError(windows_ctypes.get_last_error())
    return int(limits.LimitFlags)


def _windows_explicit_breakaway_allowed() -> bool:
    flags = _immediate_limit_flags()
    return bool(
        flags
        and flags & _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        and not flags & _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
    )


def windows_immediate_job() -> tuple[frozenset[int], int] | None:
    """Return the member pids and limit flags of this process's immediate Job."""
    flags = _immediate_limit_flags()
    if flags is None:
        return None
    return windows_job_members(None), flags


@lru_cache(maxsize=16)
def windows_job_pid_list_type(capacity: int) -> type[ctypes.Structure]:
    class ProcessIdList(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", ctypes.c_uint32),
            ("NumberOfProcessIdsInList", ctypes.c_uint32),
            ("ProcessIdList", ctypes.c_size_t * capacity),
        ]

    return ProcessIdList


def windows_job_members(handle: int | None) -> frozenset[int]:
    """Read all members of a given Job, or the immediate one for a null handle."""
    windows_ctypes = cast(Any, ctypes)
    kernel32, _ = _immediate_job_api()
    capacity = 256
    while True:
        listed = windows_job_pid_list_type(capacity)()
        if kernel32.QueryInformationJobObject(
            handle,
            _JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS,
            ctypes.byref(listed),
            ctypes.sizeof(listed),
            None,
        ):
            count = int(listed.NumberOfProcessIdsInList)
            return frozenset(int(pid) for pid in listed.ProcessIdList[:count])
        error = windows_ctypes.get_last_error()
        if error != _ERROR_MORE_DATA or capacity >= 65536:
            raise windows_ctypes.WinError(error)
        capacity = min(65536, max(capacity * 4, int(listed.NumberOfAssignedProcesses) + 64))
