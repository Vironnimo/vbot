"""Windows reads that keep a verified application file protected from writers."""

from __future__ import annotations

import os
import stat
import sys
from functools import cache
from typing import TYPE_CHECKING, Any

from core.utils.file_status import is_link_status

if TYPE_CHECKING:
    from collections.abc import Callable
    from io import BufferedReader
    from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    @cache
    def _kernel() -> Any:
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        api.CreateFileW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        api.CloseHandle.restype = wintypes.BOOL
        api.GetCurrentProcess.argtypes = ()
        api.GetCurrentProcess.restype = wintypes.HANDLE
        api.DuplicateHandle.argtypes = (
            wintypes.HANDLE,
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        api.DuplicateHandle.restype = wintypes.BOOL
        return api

    def _open_descriptor(spelling: str, flags: int) -> int:
        if not spelling.startswith("\\\\?\\"):
            spelling = (
                "\\\\?\\UNC\\" + spelling[2:]
                if spelling.startswith("\\\\")
                else "\\\\?\\" + spelling
            )
        api = _kernel()
        handle = api.CreateFileW(
            spelling,
            0x80000000,  # GENERIC_READ
            1,  # FILE_SHARE_READ
            None,
            3,  # OPEN_EXISTING
            flags,
            None,
        )
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            api.CloseHandle(handle)
            raise

    def _retain_handle(descriptor: int, retain: Callable[[Callable[[], None]], object]) -> None:
        # Keep a kernel handle only. The CRT descriptors used for hashing are
        # limited separately and must be released after each file has been read.
        api = _kernel()
        process = api.GetCurrentProcess()
        handle = wintypes.HANDLE()
        if not api.DuplicateHandle(
            process,
            msvcrt.get_osfhandle(descriptor),
            process,
            ctypes.byref(handle),
            0,
            False,
            2,  # DUPLICATE_SAME_ACCESS
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        def close() -> None:
            if handle.value is not None:
                api.CloseHandle(handle)
                handle.value = None

        try:
            retain(close)
        except BaseException:
            close()
            raise


def read_protected_file[Result](
    path: Path,
    read: Callable[[BufferedReader], Result],
    retain: Callable[[Callable[[], None]], object],
) -> Result:
    """Read the named regular file and retain its write and delete exclusion."""
    if sys.platform == "win32":
        spelling = os.path.abspath(path)
        if spelling.startswith("\\\\.\\"):
            raise OSError("Application file cannot use a Windows device path")
        expected = os.lstat(spelling)
        if is_link_status(expected) or not stat.S_ISREG(expected.st_mode):
            raise OSError("Expected a regular application file without links")
        # Cloud placeholders must open through their provider to read the bytes.
        flags = 0 if expected.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT else 0x00200000
        descriptor = _open_descriptor(spelling, flags)
        try:
            actual = os.fstat(descriptor)
            if (
                is_link_status(actual)
                or not stat.S_ISREG(actual.st_mode)
                or not os.path.samestat(expected, actual)
            ):
                raise OSError("Application file changed while opening")
            with os.fdopen(descriptor, "rb", closefd=False) as file:
                result = read(file)
                _retain_handle(descriptor, retain)
                return result
        finally:
            os.close(descriptor)
    raise OSError("Windows payload sharing is unavailable")
