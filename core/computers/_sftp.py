"""Synchronous SFTP v3 over the same system SSH client used for shell and PTY."""

from __future__ import annotations

import io
import logging
from collections.abc import Buffer, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, cast, override

import paramiko
from paramiko import sftp
from paramiko.message import Message

from ._ssh_process import open_ssh
from .ssh import SshError, SshOutcomeUnknown

_MAX_LIST_ENTRIES = 100_000
_CHUNK = 32 * 1024
_LINK_FAILURES = (SshError, paramiko.SSHException, EOFError, ConnectionError, paramiko.SFTPError)


class _WireClient(paramiko.SFTPClient):
    def _convert_status(self, msg: Message) -> None:
        # Paramiko maps both wire-level connection failures to unclassified
        # OSError(text), the same exception as a remote file-operation refusal.
        # Peek at the numeric status before that distinction is lost.
        status = int.from_bytes(msg.get_remainder()[:4])
        if status in {sftp.SFTP_NO_CONNECTION, sftp.SFTP_CONNECTION_LOST}:
            raise SshError("The SFTP connection did not complete the operation.")
        super()._convert_status(msg)  # type: ignore[misc]


@dataclass(frozen=True, slots=True)
class SftpStat:
    size: int
    mode: int
    mtime: int

    @classmethod
    def from_attrs(cls, attrs: paramiko.SFTPAttributes) -> SftpStat:
        if attrs.st_size is None or attrs.st_mode is None or attrs.st_mtime is None:
            raise SshError("The SFTP server returned incomplete file attributes.")
        return cls(attrs.st_size, attrs.st_mode, int(attrs.st_mtime))


@contextmanager
def _operation(*, mutation: bool = False) -> Iterator[None]:
    try:
        yield
    except _LINK_FAILURES as exc:
        if mutation:
            raise SshOutcomeUnknown(
                "The SFTP operation was interrupted. Inspect the remote file before repeating it."
            ) from exc
        if isinstance(exc, SshError):
            raise
        raise SshError("The SFTP connection did not complete the operation.") from exc


class SftpReadFile(io.RawIOBase):
    def __init__(self, handle: paramiko.SFTPFile) -> None:
        super().__init__()
        self._handle = handle

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        with _operation():
            self._handle.seek(offset, whence)
            return self._handle.tell()

    @override
    def tell(self) -> int:
        return self._handle.tell()

    @override
    def readinto(self, b: Buffer, /) -> int:
        view = memoryview(b).cast("B")
        with _operation():
            data = self._handle.read(min(len(view), _CHUNK))
        view[: len(data)] = data
        return len(data)

    def stat(self) -> SftpStat:
        with _operation():
            return SftpStat.from_attrs(self._handle.stat())

    @override
    def close(self) -> None:
        if not self.closed:
            try:
                with _operation():
                    self._handle.close()
            finally:
                super().close()


class SftpClient:
    """Paths belong to the remote host. File and Project owners apply scope checks."""

    def __init__(self, client: paramiko.SFTPClient) -> None:
        self._client = client

    def _request(self, opcode: int, *values: Any) -> tuple[int, Message]:
        # Low-level requests for operations absent from Paramiko's public API:
        # bounded readdir with prompt close, exclusive mode-0600 creates, and
        # observing errors from CLOSE on a mutating handle.
        return cast(tuple[int, Message], self._client._request(opcode, *values))  # type: ignore[attr-defined]

    def realpath(self, path: str) -> str:
        with _operation():
            return self._client.normalize(path)

    def readlink(self, path: str) -> str:
        with _operation():
            target = self._client.readlink(path)
            if target is None:
                raise SshError("The SFTP server did not return a symbolic link target.")
            return target

    def stat(self, path: str, *, follow_symlinks: bool = True) -> SftpStat:
        with _operation():
            query = self._client.stat if follow_symlinks else self._client.lstat
            return SftpStat.from_attrs(query(path))

    def scandir(self, path: str, *, limit: int) -> tuple[list[tuple[str, SftpStat]], bool]:
        if limit < 0 or limit > _MAX_LIST_ENTRIES:
            raise ValueError(f"Directory entry limit must be between 0 and {_MAX_LIST_ENTRIES}.")
        result: list[tuple[str, SftpStat]] = []
        with _operation():
            kind, reply = self._request(sftp.CMD_OPENDIR, path)
            if kind != sftp.CMD_HANDLE:
                raise SshError("The SFTP server did not open the directory.")
            handle = reply.get_string()
            try:
                while True:
                    try:
                        kind, reply = self._request(sftp.CMD_READDIR, handle)
                    except EOFError:  # SSH_FX_EOF. Pipe loss raises SshError instead.
                        return result, False
                    count = reply.get_int()
                    if kind != sftp.CMD_NAME or not 0 < count <= _MAX_LIST_ENTRIES:
                        raise SshError("The SFTP server returned an invalid directory listing.")
                    for _ in range(count):
                        name = reply.get_text()
                        reply.get_string()  # longname is presentation text only
                        attrs = paramiko.SFTPAttributes._from_msg(reply)  # type: ignore[attr-defined]
                        if name in {".", ".."}:
                            continue
                        if not name or "/" in name or "\0" in name:
                            raise SshError("The SFTP server returned an invalid directory entry.")
                        if len(result) >= limit:
                            return result, True
                        result.append((name, SftpStat.from_attrs(attrs)))
            finally:
                self._request(sftp.CMD_CLOSE, handle)

    def listdir_attr(self, path: str) -> list[tuple[str, SftpStat]]:
        entries, truncated = self.scandir(path, limit=_MAX_LIST_ENTRIES)
        if truncated:
            raise SshError("The remote directory exceeds the listing limit.")
        return entries

    def listdir(self, path: str) -> list[str]:
        return [name for name, _ in self.listdir_attr(path)]

    def open_read(self, path: str) -> SftpReadFile:
        with _operation():
            return SftpReadFile(self._client.open(path, "rb", bufsize=0))

    def read_bytes(self, path: str, *, limit: int) -> bytes:
        if limit < 0:
            raise ValueError("The SFTP read limit must not be negative.")
        with self.open_read(path) as raw:
            if raw.stat().size > limit:
                raise ValueError(f"The remote file exceeds the {limit}-byte read limit.")
            with io.BufferedReader(raw, buffer_size=_CHUNK) as buffered:
                data = buffered.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"The remote file exceeds the {limit}-byte read limit.")
        return data

    def write_bytes(
        self, path: str, data: bytes, *, exclusive: bool = False, create_mode: int = 0o600
    ) -> None:
        with _operation(mutation=True):
            flags = sftp.SFTP_FLAG_CREATE | sftp.SFTP_FLAG_WRITE
            flags |= sftp.SFTP_FLAG_EXCL if exclusive else sftp.SFTP_FLAG_TRUNC
            attrs = paramiko.SFTPAttributes()
            attrs.st_mode = create_mode
            kind, reply = self._request(sftp.CMD_OPEN, path, flags, attrs)
            if kind != sftp.CMD_HANDLE:
                raise SshError("The SFTP server did not open the file.")
            handle = reply.get_string()
            refused_write: OSError | None = None
            try:
                try:
                    for offset in range(0, len(data), _CHUNK):
                        self._request(
                            sftp.CMD_WRITE,
                            handle,
                            sftp.int64(offset),
                            data[offset : offset + _CHUNK],
                        )
                except _LINK_FAILURES:
                    raise
                except OSError as exc:
                    refused_write = exc
                self._request(sftp.CMD_CLOSE, handle)
                if refused_write is not None:
                    raise refused_write
            except _LINK_FAILURES:
                raise
            except OSError:
                if exclusive:
                    self._client.remove(path)
                raise

    def mkdir(self, path: str) -> None:
        with _operation(mutation=True):
            self._client.mkdir(path)

    def remove(self, path: str) -> None:
        with _operation(mutation=True):
            self._client.remove(path)

    def rename(self, source: str, destination: str) -> None:
        with _operation(mutation=True):
            self._client.rename(source, destination)

    def replace(self, source: str, destination: str) -> None:
        with _operation(mutation=True):
            self._client.posix_rename(source, destination)

    def chmod(self, path: str, mode: int) -> None:
        with _operation(mutation=True):
            self._client.chmod(path, mode)


@contextmanager
def open_sftp(argv: list[str], *, timeout: float = 120) -> Iterator[SftpClient]:
    with open_ssh(argv, timeout=timeout) as channel:
        with _operation():
            # Paramiko accepts a socket-like channel that already speaks SFTP.
            client = _WireClient(cast(paramiko.Channel, channel))
        client.logger = logging.Logger("ssh.sftp", level=logging.CRITICAL + 1)
        try:
            yield SftpClient(client)
        finally:
            client.close()
