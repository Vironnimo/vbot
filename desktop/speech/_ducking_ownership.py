"""Coordinate Windows mixer writes and recording holds across Desktop processes."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

from core.utils.file_lock import acquire_file_lock, release_file_lock

_OWNER_LOCK = "owner.lock"
_INTEREST_LOCK = "recording.lock"


def default_ducking_directory() -> Path:
    """Return the machine-local directory shared by this Windows user's Desktops."""
    configured = Path(os.environ.get("LOCALAPPDATA", ""))
    local = configured if configured.is_absolute() else Path.home() / "AppData" / "Local"
    return local / "vbot" / "audio-ducking"


class DuckingOwnership:
    """One worker's leases for a mixer shared by several Desktop processes.

    Desktops with recordings share a read lock. The mixer owner uses an
    exclusive probe on that same file to detect when the last recording is
    gone. A separate exclusive lock protects the mixer and recovery journal
    until restoration finishes. The OS drops both kinds of locks on process
    exit. The lock files stay empty and are never removed by any participant.

    All calls belong to the ducking worker. The caller schedules retries when
    another process owns the mixer and releases ownership after restoring it.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._owner: int | None = None
        self._interest: int | None = None

    def set_interested(self, wanted: bool) -> None:
        """Advertise this worker's active, enabled recordings until they end."""
        if not wanted:
            descriptor, self._interest = self._interest, None
            if descriptor is not None:
                _unlock_and_close(descriptor)
        elif self._interest is None:
            descriptor = self._open(_INTEREST_LOCK)
            try:
                _acquire_shared_lock(descriptor)
            except BaseException:
                os.close(descriptor)
                raise
            self._interest = descriptor

    def has_interest(self) -> bool:
        """Check whether any worker currently advertises a recording."""
        if self._interest is not None:
            return True
        descriptor = self._try_exclusive(_INTEREST_LOCK)
        if descriptor is None:
            return True
        _unlock_and_close(descriptor)
        return False

    def try_acquire(self) -> bool:
        """Acquire the mixer without waiting, or keep existing ownership."""
        if self._owner is None:
            self._owner = self._try_exclusive(_OWNER_LOCK)
        return self._owner is not None

    def release(self) -> None:
        """Allow another worker to take over the mixer after restoration."""
        descriptor, self._owner = self._owner, None
        if descriptor is not None:
            _unlock_and_close(descriptor)

    def close(self) -> None:
        """Withdraw interest and release ownership, even if one cleanup fails."""
        try:
            self.set_interested(False)
        finally:
            self.release()

    def _open(self, name: str) -> int:
        self._directory.mkdir(parents=True, exist_ok=True)
        return os.open(self._directory / name, os.O_CREAT | os.O_RDWR, 0o600)

    def _try_exclusive(self, name: str) -> int | None:
        descriptor = self._open(name)
        try:
            acquire_file_lock(descriptor)
        except BaseException as error:
            os.close(descriptor)
            if isinstance(error, OSError) and error.errno in {
                errno.EACCES,
                errno.EAGAIN,
                errno.EWOULDBLOCK,
            }:
                return None
            raise
        return descriptor


def _unlock_and_close(descriptor: int) -> None:
    try:
        release_file_lock(descriptor)
    finally:
        os.close(descriptor)


def _acquire_shared_lock(descriptor: int) -> None:
    # The only conflicting lock is the owner's brief exclusive probe. A shared
    # acquisition can wait for that probe without waiting for any recording.
    if sys.platform != "win32":
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_SH)
        return

    import ctypes
    import msvcrt
    from ctypes import wintypes

    from desktop._windows import win32_last_error, win32_library

    class Overlapped(ctypes.Structure):
        _fields_ = (
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        )

    lock_file = win32_library("kernel32").LockFileEx
    lock_file.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(Overlapped),
    ]
    lock_file.restype = wintypes.BOOL
    if not lock_file(msvcrt.get_osfhandle(descriptor), 0, 0, 1, 0, ctypes.byref(Overlapped())):
        raise ctypes.WinError(win32_last_error())
