"""Resolve reply markers and reopen canonical originals on their selected SSH host."""

from __future__ import annotations

import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from core.utils.ids import is_reserved_name
from core.utils.ssh_authority import require_ssh_work

if TYPE_CHECKING:
    from core.computers._sftp import SftpBufferedReader
    from core.computers.ssh import SftpClient, SftpStat, SshDirectory
    from core.permissions import PermissionBoundary


@contextmanager
def ssh_output_files(
    directory: SshDirectory, permissions: PermissionBoundary
) -> Iterator[SshOutputFiles]:
    """Share one admitted SFTP connection across the markers in a reply."""
    permissions.require_ssh_access()
    require_ssh_work(directory)
    with directory.sftp() as files:
        yield SshOutputFiles(directory, files)


def _reserved_path(directory: SshDirectory, path: str) -> bool:
    if directory.platform != "windows":
        return False
    names = PureWindowsPath(directory.native_path(path)).parts[1:]
    return any(is_reserved_name(name) for name in names)


def _validate_path(directory: SshDirectory, path: str) -> None:
    parts = PurePosixPath(path)
    if (
        not path.startswith("/")
        or not parts.name
        or ".." in parts.parts
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or directory.resolve(path) != path
        or _reserved_path(directory, path)
    ):
        raise ValueError("Expected a canonical remote file path")


@dataclass(frozen=True, slots=True)
class SshOutputFiles:
    directory: SshDirectory
    files: SftpClient

    def resolve(self, path: str) -> SshOutputFile | None:
        try:
            requested = self.directory.resolve(path)
            if requested == "~" or requested.startswith("~/"):
                requested = self.directory.resolve(requested, home=self.files.realpath("."))
            if _reserved_path(self.directory, requested):
                # Exclude devices, alternate streams and names Win32 silently trims.
                return None
            canonical = self.files.realpath(requested)
            if not stat.S_ISREG(self.files.stat(canonical, follow_symlinks=False).mode):
                return None
            _validate_path(self.directory, canonical)
            return SshOutputFile(self.files, canonical)
        except FileNotFoundError, NotADirectoryError:
            return None


@dataclass(frozen=True, slots=True)
class SshOutputFile:
    files: SftpClient
    path: str

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @contextmanager
    def open(self) -> Iterator[tuple[SftpBufferedReader, SftpStat]]:
        from core.computers._sftp import SftpBufferedReader

        # SFTP has no portable O_NOFOLLOW. Check the original spelling on
        # either side of OPEN and compare the current entry with the handle.
        if self.files.realpath(self.path) != self.path or not stat.S_ISREG(
            self.files.stat(self.path, follow_symlinks=False).mode
        ):
            raise OSError("Remote file is no longer a regular file at this location")
        with self.files.open_read(self.path) as raw:
            status = raw.stat()
            if (
                not stat.S_ISREG(status.mode)
                or status.size < 0
                or self.files.realpath(self.path) != self.path
                or self.files.stat(self.path, follow_symlinks=False) != status
            ):
                raise OSError("Remote file changed while opening")
            with SftpBufferedReader(raw, buffer_size=min(32 * 1024, status.size + 1)) as stream:
                yield stream, status

    def read_bytes(self, limit: int) -> bytes:
        with self.open() as (stream, status):
            if status.size > limit:
                raise OverflowError("Remote file exceeds the attachment limit")
            data = stream.read(status.size + 1)
            if len(data) != status.size:
                raise OSError("Remote file changed while saving a copy")
            return data


@contextmanager
def open_ssh_original(
    directory: SshDirectory, path: str
) -> Iterator[tuple[SftpBufferedReader, SftpStat]]:
    """Reopen only a previously authorized canonical name, never a new target."""
    _validate_path(directory, path)
    with directory.sftp() as files, SshOutputFile(files, path).open() as opened:
        yield opened
