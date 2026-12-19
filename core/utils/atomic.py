"""Atomic file-write primitives shared across the app.

Every write goes to a unique temp file that is flushed to durable storage and
then moved into place with ``os.replace``, so a reader never observes a
partially written file. On POSIX, the affected directory entries are also
flushed after the replace. The temp file lives adjacent to the target by
default (guaranteeing the same filesystem for the replace); pass ``data_dir``
to stage it under the data directory's canonical atomic-temporary area instead.
``atomic_write_text`` writes the text verbatim: newlines stay ``\n`` on every
platform instead of turning into ``\r\n`` on Windows.
``atomic_write_bytes(..., replace_existing=False)`` publishes the completed
temporary file with an exclusive hard link instead: an existing destination
raises ``FileExistsError`` and stays untouched, including one created while
the temporary file was being written.
Pass ``mode`` (e.g. ``0o600`` for secret control records) to create the temp
file with those exact permissions and re-assert them on the target after the
replace. ``owner_only=True`` makes the file accessible to the current user
alone (``core.utils.owner_only``: mode ``0600``, or a protected access list on
Windows) before any content is written; the replace keeps that protection.
On Windows a replace that fails because another program briefly holds
the target or the temp file open (antivirus scanners, search indexers) is
retried for at most about 0.4 s in total. On failure the temp file is removed
and the error (normally an ``OSError``) re-raised for the caller to translate
into its own domain error. A reader that opens the file during a replace on
Windows is refused for a moment as well; ``read_replaced_text`` retries that
with the same budget.

``write_new_bytes`` is the counterpart for a file that must never replace
another: it creates the target exclusively and writes it in place with the
same flush, fsync and POSIX directory flush. A reader can observe that file
while it is written, so its caller publishes it through a later step.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from core.storage.layout import DataDirectoryLayout
from core.utils.owner_only import OWNER_ONLY_MODE, read_owner_only_text, restrict_to_owner

# Tests patch this seam instead of the process-wide ``time.sleep``.
_sleep = time.sleep

# Windows refuses ``os.replace`` while another program holds the target (or the
# freshly written temp file) open without delete sharing. Scanners and indexers
# release such handles within milliseconds, so a short bounded retry hides them;
# the delays add up to about 0.4 s, so a longer hold still surfaces its error
# promptly.
_REPLACE_RETRY_DELAYS = (0.01, 0.02, 0.05, 0.1, 0.2)
# ACCESS_DENIED, SHARING_VIOLATION and LOCK_VIOLATION, the codes a held file reports.
_TRANSIENT_WINDOWS_ERRORS = frozenset({5, 32, 33})
_ACCESS_DENIED = 5


class AtomicWriteSyncError(OSError):
    """The target was published, but flushing its directory entries failed."""


def temporary_path(data_dir: Path, target_path: Path) -> Path:
    """Return a unique canonical temp path for an atomic replace."""

    return DataDirectoryLayout(data_dir).atomic_temporary / f".{target_path.name}.{uuid4().hex}.tmp"


def remove_temporary_file(temp_path: Path) -> None:
    """Best-effort removal of a leftover temporary file."""

    with suppress(OSError):
        temp_path.unlink(missing_ok=True)


def atomic_write_bytes(
    target_path: Path,
    data: bytes,
    *,
    data_dir: Path | None = None,
    mode: int | None = None,
    owner_only: bool = False,
    replace_existing: bool = True,
) -> None:
    """Atomically write ``data`` to ``target_path`` (see module docstring)."""

    def write(temp_path: Path) -> None:
        with temp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

    _atomic_write(
        target_path,
        write,
        data_dir=data_dir,
        mode=mode,
        owner_only=owner_only,
        replace_existing=replace_existing,
    )


def atomic_write_text(
    target_path: Path,
    text: str,
    *,
    data_dir: Path | None = None,
    encoding: str = "utf-8",
    mode: int | None = None,
    owner_only: bool = False,
    write_through: bool = False,
) -> None:
    """Atomically write text, opting into a Windows write-through rename if needed."""

    def write(temp_path: Path) -> None:
        with temp_path.open("w", encoding=encoding, newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

    _atomic_write(
        target_path,
        write,
        data_dir=data_dir,
        mode=mode,
        owner_only=owner_only,
        write_through=write_through,
    )


def atomic_write_stream(
    target_path: Path,
    write: Callable[[BinaryIO], None],
    *,
    data_dir: Path | None = None,
    mode: int | None = None,
) -> None:
    """Atomically write the bytes ``write`` streams into a binary handle.

    For documents too large to hold as one ``bytes`` value; the flush, fsync and
    replace follow the module docstring.
    """

    def write_temporary(temp_path: Path) -> None:
        with temp_path.open("wb") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())

    _atomic_write(target_path, write_temporary, data_dir=data_dir, mode=mode)


def write_new_bytes(target_path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Durably create ``target_path`` holding ``data``; never replace anything there.

    Raises ``FileExistsError`` when an entry already exists at ``target_path``
    and leaves it untouched. The data is flushed and fsynced and, on POSIX, the
    new directory entry too - the durability of the atomic writes. The file is
    written in place, not staged. The optional ``mode`` applies before any bytes
    are written. The caller publishes the file through a later
    step (for example metadata written afterwards). On any failure after the
    file was created it is removed and the error re-raised.
    """

    target_path.parent.mkdir(parents=True, exist_ok=True)

    def open_with_mode(path: str, flags: int) -> int:
        return os.open(path, flags, mode if mode is not None else 0o666)

    created = False
    try:
        with open(target_path, "xb", opener=open_with_mode if mode is not None else None) as handle:
            created = True
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            sync_directory(target_path.parent)
    except BaseException:
        if created:
            with suppress(OSError):
                target_path.unlink(missing_ok=True)
        raise


def _atomic_write(
    target_path: Path,
    write: Callable[[Path], None],
    *,
    data_dir: Path | None,
    mode: int | None = None,
    owner_only: bool = False,
    replace_existing: bool = True,
    write_through: bool = False,
) -> None:
    if owner_only:
        mode = OWNER_ONLY_MODE if mode is None else mode & stat.S_IRWXU
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if data_dir is not None:
        temp_path = temporary_path(data_dir, target_path)
        temp_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        temp_path = target_path.with_name(f".{target_path.name}.{uuid4().hex}.tmp")
    try:
        creation_mode = OWNER_ONLY_MODE if owner_only else mode
        if creation_mode is not None:
            # The owner must be able to write the staging file. Apply a custom
            # owner-only mode once the contents are ready to publish.
            descriptor = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, creation_mode)
            os.close(descriptor)
        if owner_only:
            # Before any content: the secret never sits in a file others can read.
            restrict_to_owner(temp_path)
        write(temp_path)
        if owner_only and mode is not None and mode != OWNER_ONLY_MODE:
            # Publish the final mode with the file. The destination pathname
            # may already refer to a different entry after replacement.
            with suppress(OSError):
                os.chmod(temp_path, mode)
        if replace_existing:
            if write_through:
                replace_path(temp_path, target_path, write_through=True)
            else:
                replace_path(temp_path, target_path)
        else:
            os.link(temp_path, target_path)
            temp_path.unlink()
        try:
            _fsync_replace_directories(temp_path, target_path)
        except OSError as error:
            raise AtomicWriteSyncError(error.errno, str(error), target_path) from error
    except BaseException:
        # A streamed writer can fail outside the OS layer; never leave its temp.
        remove_temporary_file(temp_path)
        raise
    if mode is not None and not owner_only:
        # Best-effort exactness after the replace: exotic filesystems may ignore
        # creation modes, but a permission-tightening miss must not fail a write
        # that already succeeded.
        with suppress(OSError):
            os.chmod(target_path, mode)


def replace_path(temp_path: Path, target_path: Path, *, write_through: bool = False) -> None:
    """Replace a file or directory, retrying short-lived Windows sharing violations.

    Like ``os.replace`` this only renames; the caller owns staging, rollback,
    cleanup and on POSIX flushes the affected directories where durability is
    required. On Windows, ``write_through`` requests durable same-volume publication.
    """

    replace = (
        _replace_path_write_through if sys.platform == "win32" and write_through else os.replace
    )
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            replace(temp_path, target_path)
            return
        except OSError as error:
            if not _is_transient_sharing_error(error, target_path):
                raise
        _sleep(delay)
    replace(temp_path, target_path)


def _replace_path_write_through(temp_path: Path, target_path: Path) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        move_file = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move_file.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move_file.restype = wintypes.BOOL
        # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH, without cross-volume copy.
        if not move_file(str(temp_path), str(target_path), 0x1 | 0x8):
            raise ctypes.WinError(ctypes.get_last_error())


def read_replaced_text(path: Path, *, owner_only: bool = False) -> str:
    """Read a UTF-8 file that atomic writes replace, outlasting a replace on Windows."""

    def read() -> str:
        return read_owner_only_text(path) if owner_only else path.read_text(encoding="utf-8")

    return _read_replaced(path, read)


def read_replaced_bytes(path: Path, *, limit: int) -> bytes:
    """Read an atomically replaced file and reject content larger than the byte limit."""
    if limit < 0:
        raise ValueError("The byte limit must be non-negative")

    def read() -> bytes:
        with path.open("rb") as file:
            data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"{path.name} exceeds {limit} bytes")
        return data

    return _read_replaced(path, read)


def _read_replaced[T](path: Path, read: Callable[[], T]) -> T:
    """Retry a read refused by a brief atomic replacement on Windows.

    While ``os.replace`` swaps a file on Windows, opening it fails with
    "permission denied" for a moment: a live probe (2026-10-22) saw about one
    failed read per replace while one thread read continuously. Python's
    ``open`` reports no Windows error code for it, so on Windows every
    ``PermissionError`` except a directory's is retried with the replace's
    delays (about 0.4 s in total) before it surfaces.
    """

    for delay in _REPLACE_RETRY_DELAYS:
        try:
            return read()
        except PermissionError:
            if os.name != "nt" or path.is_dir():
                raise
        _sleep(delay)
    return read()


def preserve_windows_file_metadata(source: Path, replacement: Path) -> None:
    """Copy an existing file's DACL and display/indexing flags before replacement.

    Called after writing a same-directory staged file, before publishing it.
    A missing source means a new file; other failures abort the write. The
    source is never changed. File identity, hard links, timestamps and archive
    state are deliberately not copied: this publishes new content at one path.
    """
    if sys.platform != "win32":
        return

    import ctypes
    from ctypes import wintypes

    try:
        source_status = source.stat()
    except FileNotFoundError:
        return
    attributes = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
    attributes |= stat.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED
    flags = (replacement.stat().st_file_attributes & ~attributes) | (
        source_status.st_file_attributes & attributes
    )
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetFileAttributesW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    kernel.SetFileAttributesW.restype = wintypes.BOOL
    if not kernel.SetFileAttributesW(str(replacement), flags):
        raise ctypes.WinError(ctypes.get_last_error())

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    security.GetFileSecurityW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    security.GetFileSecurityW.restype = wintypes.BOOL
    security.SetFileSecurityW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    security.SetFileSecurityW.restype = wintypes.BOOL
    security.GetSecurityDescriptorControl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    )
    security.GetSecurityDescriptorControl.restype = wintypes.BOOL
    size = wintypes.DWORD()
    dacl_information = 4
    security.GetFileSecurityW(str(source), dacl_information, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not security.GetFileSecurityW(
        str(source), dacl_information, descriptor, size.value, ctypes.byref(size)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    control, revision = wintypes.WORD(), wintypes.DWORD()
    if not security.GetSecurityDescriptorControl(
        descriptor, ctypes.byref(control), ctypes.byref(revision)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    # Preserve the descriptor's inheritance model. The raw setter drops the
    # modern auto-inherited bit; the named setter upgrades legacy descriptors.
    protection = 0x80000000 if control.value & 0x1000 else 0x20000000
    if control.value & 0x400:
        security.GetSecurityDescriptorDacl.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.BOOL),
        )
        security.GetSecurityDescriptorDacl.restype = wintypes.BOOL
        security.SetNamedSecurityInfoW.argtypes = (
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        security.SetNamedSecurityInfoW.restype = wintypes.DWORD
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not security.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        error = security.SetNamedSecurityInfoW(
            str(replacement), 1, dacl_information | protection, None, None, dacl, None
        )
        if error:
            raise ctypes.WinError(error)
    elif not security.SetFileSecurityW(str(replacement), dacl_information | protection, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _is_transient_sharing_error(error: OSError, target_path: Path) -> bool:
    """Whether ``error`` can be a hold that another program is about to release.

    Only Windows sets ``winerror``, so nothing is retried elsewhere.
    """

    winerror = getattr(error, "winerror", None)
    if winerror not in _TRANSIENT_WINDOWS_ERRORS:
        return False
    return winerror != _ACCESS_DENIED or not _is_permanent_denial(target_path)


def _is_permanent_denial(target_path: Path) -> bool:
    """Whether "access denied" comes from the target itself: read-only or a directory."""

    try:
        status = target_path.stat()
    except OSError:
        return False
    read_only = getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY
    return bool(read_only) or stat.S_ISDIR(status.st_mode)


def _fsync_replace_directories(temp_path: Path, target_path: Path) -> None:
    """Persist the directory entries changed by a successful replace on POSIX."""

    if os.name != "posix":
        return

    sync_directory(target_path.parent)
    if temp_path.parent != target_path.parent:
        sync_directory(temp_path.parent)


def sync_directory(path: Path) -> None:
    """Flush directory entries to storage on POSIX."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
