"""Synchronous SFTP v3 over the same system SSH client used for shell and PTY."""

from __future__ import annotations

import io
import logging
from collections.abc import Buffer, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Any, cast, override

import paramiko
from paramiko import sftp
from paramiko.file import BufferedFile
from paramiko.message import Message

from ._ssh_process import open_ssh
from .ssh import SshError, SshOutcomeUnknown

_MAX_LIST_ENTRIES = 100_000
_CHUNK = 32 * 1024
_STATUS_REQUESTS = frozenset(
    {
        sftp.CMD_WRITE,
        sftp.CMD_CLOSE,
        sftp.CMD_REMOVE,
        sftp.CMD_MKDIR,
        sftp.CMD_RENAME,
        sftp.CMD_SETSTAT,
    }
)
_LINK_FAILURES = (
    SshError,
    paramiko.SSHException,
    EOFError,
    ConnectionError,
    paramiko.SFTPError,
    UnicodeDecodeError,
)


class _WireClient(paramiko.SFTPClient):
    def _request(self, opcode: int, *args: Any) -> tuple[int, Message]:
        # Paramiko raises for an error STATUS but also returns unrelated reply
        # types to callers that expect only a status acknowledgement.
        kind, reply = super()._request(opcode, *args)  # type: ignore[misc]
        needs_status = opcode in _STATUS_REQUESTS or (
            opcode == sftp.CMD_EXTENDED and args[0] == "posix-rename@openssh.com"
        )
        if needs_status and kind != sftp.CMD_STATUS:
            raise paramiko.SFTPError("Expected an SFTP status reply")
        return kind, reply

    def _convert_status(self, msg: Message) -> None:
        # Paramiko maps both wire-level connection failures to unclassified
        # OSError(text), the same exception as a remote file-operation refusal.
        # Peek at the numeric status before that distinction is lost.
        code = msg.get_remainder()[:4]
        # Message.get_int() pads short fields with zeros, including SFTP_OK.
        if len(code) < 4:
            raise paramiko.SFTPError("Missing SFTP status code")
        status = int.from_bytes(code)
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
def _operation(client: SftpClient | None = None, *, mutation: bool = False) -> Iterator[None]:
    if client is not None and not client._usable:
        raise SshError("The SFTP connection did not complete the operation.")
    try:
        yield
    except _LINK_FAILURES as exc:
        if client is not None:
            client._usable = False
        if mutation:
            raise SshOutcomeUnknown(
                "The SFTP operation was interrupted. Inspect the remote file before repeating it."
            ) from exc
        if isinstance(exc, SshError):
            raise
        raise SshError("The SFTP connection did not complete the operation.") from exc


@contextmanager
def _close_on_error(close: Callable[[], object]) -> Iterator[None]:
    try:
        yield
    except BaseException:
        with suppress(Exception):
            close()
        raise


@contextmanager
def _closing_handle(close: Callable[[], object]) -> Iterator[None]:
    with _close_on_error(close):
        yield
    close()


def _exit_read(
    stream: io.IOBase,
    exc_type: type[BaseException] | None,
    error: BaseException | None,
    traceback: TracebackType | None,
) -> None:
    # Each outer buffering/decoding layer owns the raw handle's close.
    if error is None:
        stream.close()
    else:
        with suppress(Exception):
            stream.close()


class _SftpBufferedReader(io.BufferedReader):
    __exit__ = _exit_read


class _SftpTextReader(io.TextIOWrapper):
    __exit__ = _exit_read


def buffer_sftp_read(raw: io.RawIOBase | io.BytesIO, *, buffer_size: int) -> io.BufferedReader:
    """Take ownership of an already checked handle, preserving read errors on close."""
    with _close_on_error(raw.close):
        return _SftpBufferedReader(raw, buffer_size=buffer_size)


def decode_sftp_read(stream: io.BufferedReader | io.BytesIO, **options: Any) -> io.TextIOWrapper:
    """Decode a buffered handle or byte snapshot and close it with the same error priority."""
    with _close_on_error(stream.close):
        return _SftpTextReader(stream, **options)


class SftpReadFile(io.RawIOBase):
    __exit__ = _exit_read

    def __init__(self, client: SftpClient, handle: paramiko.SFTPFile) -> None:
        super().__init__()
        self._client = client
        self._handle = handle

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        with _operation(self._client):
            self._handle.seek(offset, whence)
            return self._handle.tell()

    @override
    def tell(self) -> int:
        return self._handle.tell()

    @override
    def readinto(self, b: Buffer, /) -> int:
        view = memoryview(b).cast("B")
        with _operation(self._client):
            data = self._handle.read(min(len(view), _CHUNK))
        view[: len(data)] = data
        return len(data)

    def stat(self) -> SftpStat:
        with _operation(self._client):
            return SftpStat.from_attrs(self._handle.stat())

    @override
    def close(self) -> None:
        if not self.closed:
            try:
                # Paramiko's SFTPFile.close() discards EOF and OSError from
                # CLOSE. Retire its read-only handle before sending a checked
                # request so its finalizer cannot close a reused handle.
                BufferedFile.close(self._handle)
                self._client._close_handle(cast(bytes, self._handle.handle))
            finally:
                super().close()


class SftpClient:
    """Paths belong to the remote host. File and Project owners apply scope checks."""

    def __init__(self, client: paramiko.SFTPClient) -> None:
        self._client = client
        self._usable = True

    def _request(self, opcode: int, *values: Any) -> tuple[int, Message]:
        # Low-level requests for operations absent from Paramiko's public API:
        # bounded readdir with prompt close, exclusive mode-0600 creates, and
        # observing errors from CLOSE on a mutating handle.
        return cast(tuple[int, Message], self._client._request(opcode, *values))  # type: ignore[attr-defined]

    def _close_handle(self, handle: bytes) -> None:
        # After a broken pipe or invalid response, even a cleanup request can
        # hang. The SSH process owns the remaining remote handles until exit.
        if self._usable:
            with _operation(self):
                self._request(sftp.CMD_CLOSE, handle)

    def realpath(self, path: str) -> str:
        with _operation(self):
            return self._client.normalize(path)

    def readlink(self, path: str) -> str:
        with _operation(self):
            target = self._client.readlink(path)
            if target is None:
                raise SshError("The SFTP server did not return a symbolic link target.")
            return target

    def stat(self, path: str, *, follow_symlinks: bool = True) -> SftpStat:
        with _operation(self):
            query = self._client.stat if follow_symlinks else self._client.lstat
            return SftpStat.from_attrs(query(path))

    def scandir(self, path: str, *, limit: int) -> tuple[list[tuple[str, SftpStat]], bool]:
        if limit < 0 or limit > _MAX_LIST_ENTRIES:
            raise ValueError(f"Directory entry limit must be between 0 and {_MAX_LIST_ENTRIES}.")
        result: list[tuple[str, SftpStat]] = []
        with _operation(self):
            kind, reply = self._request(sftp.CMD_OPENDIR, path)
            if kind != sftp.CMD_HANDLE:
                raise SshError("The SFTP server did not open the directory.")
            handle = reply.get_string()
        with _closing_handle(lambda: self._close_handle(handle)), _operation(self):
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

    def listdir_attr(self, path: str) -> list[tuple[str, SftpStat]]:
        entries, truncated = self.scandir(path, limit=_MAX_LIST_ENTRIES)
        if truncated:
            raise SshError("The remote directory exceeds the listing limit.")
        return entries

    def listdir(self, path: str) -> list[str]:
        return [name for name, _ in self.listdir_attr(path)]

    def open_read(self, path: str) -> SftpReadFile:
        with _operation(self):
            return SftpReadFile(self, self._client.open(path, "rb", bufsize=0))

    def read_bytes(self, path: str, *, limit: int) -> bytes:
        if limit < 0:
            raise ValueError("The SFTP read limit must not be negative.")
        with self.open_read(path) as raw:
            if raw.stat().size > limit:
                raise ValueError(f"The remote file exceeds the {limit}-byte read limit.")
            with buffer_sftp_read(raw, buffer_size=_CHUNK) as buffered:
                data = buffered.read(limit + 1)
                if len(data) > limit:
                    raise ValueError(f"The remote file exceeds the {limit}-byte read limit.")
        return data

    def write_bytes(
        self, path: str, data: bytes, *, exclusive: bool = False, create_mode: int = 0o600
    ) -> None:
        with _operation(self, mutation=True):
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
        with _operation(self, mutation=True):
            self._client.mkdir(path)

    def remove(self, path: str) -> None:
        with _operation(self, mutation=True):
            self._client.remove(path)

    def rename(self, source: str, destination: str) -> None:
        with _operation(self, mutation=True):
            self._client.rename(source, destination)

    def replace(self, source: str, destination: str) -> None:
        with _operation(self, mutation=True):
            self._client.posix_rename(source, destination)

    def chmod(self, path: str, mode: int) -> None:
        with _operation(self, mutation=True):
            self._client.chmod(path, mode)


@contextmanager
def open_sftp(argv: list[str], *, timeout: float = 120) -> Iterator[SftpClient]:
    with open_ssh(argv, timeout=timeout) as channel:
        with _operation():
            # Paramiko accepts a socket-like channel that already speaks SFTP.
            client = _WireClient(cast(paramiko.Channel, channel))
        client.logger = logging.Logger("ssh.sftp", level=logging.CRITICAL + 1)
        files = SftpClient(client)
        try:
            yield files
            # The pipe owns stdin/stdout. A normal subsystem ends on stdin EOF.
            if files._usable:
                channel.wait_for_eof()
        finally:
            files._usable = False
