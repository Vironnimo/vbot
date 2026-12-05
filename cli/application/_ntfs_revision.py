"""NTFS change evidence for an otherwise fully verified, installed payload."""

from __future__ import annotations

import ctypes
import hashlib
import struct
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID

from core.utils.file_status import is_windows_link_tag

_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 1
_FILE_SHARE_WRITE = 2
_FILE_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FSCTL_READ_FILE_USN_DATA = 0x900EB
_FSCTL_QUERY_USN_JOURNAL = 0x900F4
_FILE_BASIC_INFO = 0
_FILE_STANDARD_INFO = 1
_FILE_ID_INFO = 18
_FILE_ID_EXTD_DIR_INFO = 19
_FILE_ID_EXTD_DIR_RESTART_INFO = 20
_ERROR_NO_MORE_FILES = 18
_SYSTEM_BOOT_ENVIRONMENT_INFORMATION = 90
_VOLUME_NAME_GUID = 1
_FILE_NAME_OPENED = 8
_INVALID_HANDLE = ctypes.c_void_p(-1).value

type Revision = tuple[int, str, int, int, int]
_DIRECTORY_HEADER = struct.Struct("<IIqqqqqqIIII16s")


@dataclass(frozen=True, slots=True)
class Journal:
    id: int
    first_usn: int
    next_usn: int
    lowest_valid_usn: int

    def covers(self, journal_id: int, watermark: int) -> bool:
        return (
            self.id == journal_id
            and max(self.first_usn, self.lowest_valid_usn) <= watermark <= self.next_usn
        )


class _BasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation", ctypes.c_int64),
        ("access", ctypes.c_int64),
        ("write", ctypes.c_int64),
        ("change", ctypes.c_int64),
        ("attributes", wintypes.DWORD),
    ]


class _StandardInfo(ctypes.Structure):
    _fields_ = [
        ("allocation", ctypes.c_int64),
        ("size", ctypes.c_int64),
        ("links", wintypes.DWORD),
        ("delete_pending", ctypes.c_ubyte),
        ("directory", ctypes.c_ubyte),
    ]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]


@cache
def _kernel() -> Any:
    if sys.platform != "win32":
        raise OSError("NTFS revision unavailable")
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
    api.GetFileInformationByHandleEx.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    api.GetFileInformationByHandleEx.restype = wintypes.BOOL
    api.GetVolumeInformationByHandleW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.LPWSTR,
        wintypes.DWORD,
    )
    api.GetVolumeInformationByHandleW.restype = wintypes.BOOL
    api.GetFinalPathNameByHandleW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    api.DeviceIoControl.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    api.DeviceIoControl.restype = wintypes.BOOL
    api.ReadFile.argtypes = (
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    api.ReadFile.restype = wintypes.BOOL
    return api


@cache
def boot_identity() -> str | None:
    """A receipt can be reused only on the same supported Windows boot."""
    if sys.platform != "win32":
        return None
    try:
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        query.argtypes = (
            wintypes.ULONG,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        )
        query.restype = wintypes.LONG
        record = ctypes.create_string_buffer(32)
        used = wintypes.ULONG()
        if query(_SYSTEM_BOOT_ENVIRONMENT_INFORMATION, record, len(record), ctypes.byref(used)):
            return None
        identifier = record.raw[:16]
        return identifier.hex() if used.value >= 16 and any(identifier) else None
    except AttributeError, OSError:
        return None


def _native_path(path: Path) -> str:
    spelling = str(path.absolute())
    if spelling.startswith("\\\\?\\"):
        return spelling
    if spelling.startswith("\\\\"):
        return "\\\\?\\UNC\\" + spelling[2:]
    return "\\\\?\\" + spelling


class NtfsFile:
    """One read handle that excludes write/delete sharing and writable mappings."""

    def __init__(self, handle: int, api: Any) -> None:
        self._handle = handle
        self._api = api

    def close(self) -> None:
        self._api.CloseHandle(self._handle)

    def local_volume(self) -> str | None:
        """A GUID path is available on local NTFS volumes, separate from the serial."""
        handle, api = self._handle, self._api
        filesystem = ctypes.create_unicode_buffer(16)
        if (
            not api.GetVolumeInformationByHandleW(
                handle, None, 0, None, None, None, filesystem, len(filesystem)
            )
            or filesystem.value != "NTFS"
        ):
            return None
        return self._volume_guid()

    def _volume_guid(self) -> str | None:
        handle, api = self._handle, self._api
        path = ctypes.create_unicode_buffer(1024)
        length = api.GetFinalPathNameByHandleW(
            handle, path, len(path), _VOLUME_NAME_GUID | _FILE_NAME_OPENED
        )
        if len(path) <= length <= 32768:
            path = ctypes.create_unicode_buffer(length + 1)
            length = api.GetFinalPathNameByHandleW(
                handle, path, len(path), _VOLUME_NAME_GUID | _FILE_NAME_OPENED
            )
        if not 0 < length < len(path):
            return None
        prefix = "\\\\?\\Volume{"
        text = path.value
        if not text.startswith(prefix) or text[len(prefix) + 36 : len(prefix) + 38] != "}\\":
            return None
        try:
            return UUID(text[len(prefix) : len(prefix) + 36]).hex
        except ValueError:
            return None

    def journal(self) -> Journal | None:
        """Feature-probe the actual journal epoch using this ordinary file handle."""
        record = ctypes.create_string_buffer(128)
        used = wintypes.DWORD()
        if (
            not self._api.DeviceIoControl(
                self._handle,
                _FSCTL_QUERY_USN_JOURNAL,
                None,
                0,
                record,
                len(record),
                ctypes.byref(used),
                None,
            )
            or used.value < 56
        ):
            return None
        journal_id, first, next_usn, lowest = struct.unpack_from("<Qqqq", record)
        if not journal_id or not (0 <= first <= next_usn and 0 <= lowest <= next_usn):
            return None
        return Journal(journal_id, first, next_usn, lowest)

    def revision(self) -> Revision | None:
        handle, api = self._handle, self._api
        # Windows Python's st_ctime is creation time. FILE_BASIC_INFO supplies
        # the distinct kernel ChangeTime and lets reparse entries fall back.
        basic, standard, identity = _BasicInfo(), _StandardInfo(), _FileIdInfo()
        if any(
            not api.GetFileInformationByHandleEx(
                handle, kind, ctypes.byref(info), ctypes.sizeof(info)
            )
            for kind, info in (
                (_FILE_BASIC_INFO, basic),
                (_FILE_STANDARD_INFO, standard),
                (_FILE_ID_INFO, identity),
            )
        ):
            return None
        if (
            basic.attributes & (_FILE_ATTRIBUTE_REPARSE_POINT | _FILE_ATTRIBUTE_DIRECTORY)
            or basic.change <= 0
            or standard.links != 1
            or standard.delete_pending
            or standard.size < 0
            or not any(identity.file_id)
        ):
            return None
        record = ctypes.create_string_buffer(1024)
        used = wintypes.DWORD()
        if (
            not api.DeviceIoControl(
                handle,
                _FSCTL_READ_FILE_USN_DATA,
                None,
                0,
                record,
                len(record),
                ctypes.byref(used),
                None,
            )
            or used.value < 8
        ):
            return None
        length, major, minor = struct.unpack_from("<IHH", record)
        offset = {2: 24, 3: 40}.get(major)
        if offset is None or minor != 0 or not offset + 8 <= length <= used.value:
            return None
        (usn,) = struct.unpack_from("<q", record, offset)
        if usn <= 0:
            return None
        return (
            int(identity.volume),
            bytes(identity.file_id).hex(),
            usn,
            int(basic.change),
            int(standard.size),
        )

    def _chunks(self, limit: int) -> Iterator[memoryview]:
        buffer = ctypes.create_string_buffer(min(max(limit, 1), 1024**2))
        used = wintypes.DWORD()
        while True:
            count = min(limit, len(buffer))
            if count <= 0:
                return
            if not self._api.ReadFile(self._handle, buffer, count, ctypes.byref(used), None):
                if sys.platform == "win32":
                    raise ctypes.WinError(ctypes.get_last_error())
                raise OSError("Could not read Windows payload file")
            if not used.value:
                return
            yield memoryview(buffer)[: used.value]
            limit -= used.value

    def read(self, limit: int) -> bytes:
        return b"".join(bytes(chunk) for chunk in self._chunks(limit))

    def digest(self, size: int) -> str:
        digest = hashlib.sha256()
        read = 0
        for chunk in self._chunks(size + 1):
            read += len(chunk)
            digest.update(chunk)
        if read != size:
            raise OSError("Windows payload size changed while verifying")
        return digest.hexdigest()

    def directory_files(
        self, volume: str, serial: int, buffer: ctypes.Array[ctypes.c_char]
    ) -> tuple[dict[str, str | None], bool] | None:
        """Read all regular file IDs in this directory in kernel-sized batches."""
        handle, api = self._handle, self._api
        basic, identity = _BasicInfo(), _FileIdInfo()
        if (
            self._volume_guid() != volume
            or not api.GetFileInformationByHandleEx(
                handle, _FILE_BASIC_INFO, ctypes.byref(basic), ctypes.sizeof(basic)
            )
            or basic.attributes & _FILE_ATTRIBUTE_REPARSE_POINT
            or not basic.attributes & _FILE_ATTRIBUTE_DIRECTORY
            or not api.GetFileInformationByHandleEx(
                handle, _FILE_ID_INFO, ctypes.byref(identity), ctypes.sizeof(identity)
            )
            or identity.volume != serial
        ):
            return None

        files: dict[str, str | None] = {}
        found_link = False
        data = memoryview(buffer)
        info_class = _FILE_ID_EXTD_DIR_RESTART_INFO
        while api.GetFileInformationByHandleEx(handle, info_class, buffer, len(buffer)):
            info_class = _FILE_ID_EXTD_DIR_INFO
            offset = 0
            while True:
                (next_offset, _, _, _, _, _, _, _, attributes, name_size, _, tag, file_id) = (
                    _DIRECTORY_HEADER.unpack_from(buffer, offset)
                )
                name_start = offset + _DIRECTORY_HEADER.size
                name_end = name_start + name_size
                if (
                    not name_size
                    or name_size % 2
                    or name_end > len(buffer)
                    or (
                        next_offset
                        and not name_end
                        <= offset + next_offset
                        <= len(buffer) - _DIRECTORY_HEADER.size
                    )
                ):
                    return None
                if attributes & _FILE_ATTRIBUTE_REPARSE_POINT and is_windows_link_tag(tag):
                    found_link = True
                elif not attributes & _FILE_ATTRIBUTE_DIRECTORY:
                    name = bytes(data[name_start:name_end]).decode(
                        "utf-16-le", errors="surrogatepass"
                    )
                    if name in files:
                        return None
                    files[name] = (
                        None if attributes & _FILE_ATTRIBUTE_REPARSE_POINT else file_id.hex()
                    )
                if not next_offset:
                    break
                offset += next_offset
        if sys.platform == "win32" and ctypes.get_last_error() == _ERROR_NO_MORE_FILES:
            return files, found_link
        return None


def open_file(path: Path, *, directory: bool = False) -> NtfsFile | None:
    """Open a caller-owned NTFS handle, with write/delete sharing denied for files."""
    if sys.platform != "win32":
        return None
    flags = _FILE_FLAG_OPEN_REPARSE_POINT
    share = _FILE_SHARE_READ
    if directory:
        flags |= _FILE_FLAG_BACKUP_SEMANTICS
        share |= _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
    try:
        api = _kernel()
        handle = api.CreateFileW(
            _native_path(path),
            _GENERIC_READ,
            share,
            None,
            _OPEN_EXISTING,
            flags,
            None,
        )
    except AttributeError, OSError:
        return None
    return None if handle == _INVALID_HANDLE or handle is None else NtfsFile(handle, api)


@contextmanager
def open_ntfs_file(path: Path) -> Iterator[NtfsFile | None]:
    """Yield a proof-capable handle, or let the caller use ordinary hashing."""
    file = open_file(path)
    try:
        yield file
    finally:
        if file is not None:
            file.close()


def matching_directory_files(
    directories: dict[Path, dict[str, tuple[str, str | None]]], *, volume: str, serial: int
) -> set[str] | None:
    """Match live named entries to files still protected by the same held handles."""
    buffer = ctypes.create_string_buffer(64 * 1024)
    matching: set[str] = set()
    for path, expected in directories.items():
        if not any(id_ is not None for _, id_ in expected.values()):
            continue
        handle = open_file(path, directory=True)
        if handle is None:
            return None
        try:
            directory = handle.directory_files(volume, serial, buffer)
            if directory is None:
                return None
            actual, found_link = directory
            if found_link or actual.keys() != expected.keys():
                # The complete native inventory observed a change since
                # the portable walk. Require a fresh inventory and hashes.
                return None
            matching.update(
                name
                for child, (name, id_) in expected.items()
                if id_ is not None and actual[child] == id_
            )
        finally:
            handle.close()
    return matching
