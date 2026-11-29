"""Call-scoped SFTP paths for the built-in file Tools.

Remote paths never implement local filesystem access. The file Tools use the
same change planner and text renderer on both filesystems.
"""

from __future__ import annotations

import errno
import hashlib
import io
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import IO, TYPE_CHECKING, Any, Literal, Self, overload, override

from core.computers.ssh import SshOutcomeUnknown

if TYPE_CHECKING:
    from core.computers._sftp import SftpClient, SftpStat
    from core.computers.ssh import SshDirectory
    from core.tools._tool_context import PathResolveAccess, ToolContext

# A mutation keeps original, planned and verified bytes. Bound each SFTP transfer.
MAX_EDIT_BYTES = 16 * 1024 * 1024

type FileTarget = Path | SshFile
type FileStamp = tuple[float, int] | bytes
type FileKey = Path | tuple[str, str]


def content_stamp(payload: bytes) -> bytes:
    return hashlib.sha256(payload).digest()


def ssh_key(directory: SshDirectory, path: str) -> tuple[str, str]:
    return (directory.host, path.casefold() if directory.platform == "windows" else path)


def file_key(path: FileTarget) -> FileKey:
    return ssh_key(path.files.directory, str(path)) if isinstance(path, SshFile) else path


@contextmanager
def file_access(context: ToolContext) -> Iterator[SshFiles | None]:
    directory = context.ssh_directory
    if directory is None:
        yield None
        return
    context.permissions.require_ssh_access()
    with directory.sftp() as client:
        yield SshFiles(directory, client)


class SshFiles:
    def __init__(self, directory: SshDirectory, client: SftpClient):
        self.directory = directory
        self.client = client

    def resolve(
        self, name: str, *, access: PathResolveAccess = "read", follow_final_link: bool = True
    ) -> SshFile:
        """Resolve existing ancestors on the host, retaining missing final components."""
        if self.directory.platform == "windows":
            # Keep the same filename grammar on a Linux server reaching Windows.
            from core.tools._tool_context import _path_argument, _windows_name_problem

            name = str(_path_argument(name, windows=True)).replace("\\", "/")
        home = self.client.realpath(".") if name == "~" or name.startswith("~/") else None
        requested = PurePosixPath(self.directory.resolve(name, home=home))
        if self.directory.platform == "windows":
            native = self.directory.native_path(str(requested))
            problem = _windows_name_problem(native, PureWindowsPath(native), access)
            if problem is not None:
                raise ValueError(problem)

        if (
            not follow_final_link
            and requested.name not in ("", "..")
            and not self._is_root(requested)
        ):
            actual = self._canonical(requested.parent, set()) / requested.name
        else:
            actual = self._canonical(requested, set())
        return SshFile(self, str(actual))

    def _is_root(self, path: PurePosixPath) -> bool:
        return not path.name or (
            self.directory.platform == "windows"
            and re.fullmatch(r"/[A-Za-z]:", str(path)) is not None
        )

    def _canonical(self, path: PurePosixPath, followed: set[PurePosixPath]) -> PurePosixPath:
        # Resolve each prefix before consuming "..": a link may lead elsewhere,
        # while a missing component can be cancelled without creating it.
        current = PurePosixPath(path.anchor)
        for part in path.parts[1:]:
            if part == "..":
                current = self._resolve_prefix(current, followed)
                try:
                    prefix = self.client.stat(str(current))
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISDIR(prefix.mode):
                        raise NotADirectoryError(
                            errno.ENOTDIR, "a parent is not a directory", str(current)
                        )
                if not self._is_root(current):
                    current = current.parent
            else:
                current /= part
        return self._resolve_prefix(current, followed)

    def _resolve_prefix(
        self, current: PurePosixPath, followed: set[PurePosixPath]
    ) -> PurePosixPath:
        missing: list[str] = []
        while True:
            try:
                actual = self.client.realpath(str(current))
            except FileNotFoundError:
                if self._is_root(current):
                    raise
                try:
                    info = self.client.stat(str(current), follow_symlinks=False)
                except FileNotFoundError:
                    missing.append(current.name)
                    current = current.parent
                    continue
                if not stat.S_ISLNK(info.mode):
                    raise
                if current in followed or len(followed) >= 40:
                    raise OSError(errno.ELOOP, "too many symbolic links") from None
                followed.add(current)
                target = self.client.readlink(str(current))
                if self.directory.platform == "windows":
                    target = target.replace("\\", "/")
                    if PureWindowsPath(target).drive or target.startswith("/"):
                        target = self.directory.resolve(target)
                try:
                    resolved = self._canonical(current.parent / target, followed)
                finally:
                    followed.remove(current)
                return resolved.joinpath(*reversed(missing))
            if not PurePosixPath(actual).is_absolute():
                raise OSError("The SFTP server returned a non-absolute path.")
            return PurePosixPath(actual).joinpath(*reversed(missing))

    def shown(self, path: FileTarget) -> str:
        cwd, target = self.directory.path, str(path)
        if self.directory.platform == "windows":
            root = PureWindowsPath(self.directory.native_path(cwd))
            native = PureWindowsPath(self.directory.native_path(target))
            return (
                native.relative_to(root).as_posix()
                if native.is_relative_to(root)
                else native.as_posix()
            )
        pure = PurePosixPath(target)
        return pure.relative_to(cwd).as_posix() if pure.is_relative_to(cwd) else pure.as_posix()


class SshFile(PurePosixPath):
    """One remote entry, bound to exactly one Tool call's SFTP channel."""

    def __init__(self, files: SshFiles, name: str):
        super().__init__(name)
        self.files = files
        self.read_snapshot: bytes | None = None

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SshFile):
            return False
        return ssh_key(self.files.directory, str(self)) == ssh_key(
            other.files.directory, str(other)
        )

    @override
    def __hash__(self) -> int:
        return hash(ssh_key(self.files.directory, str(self)))

    @override
    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SshFile):
            return NotImplemented
        return ssh_key(self.files.directory, str(self)) < ssh_key(other.files.directory, str(other))

    @override
    def with_segments(self, *pathsegments: Any) -> Self:
        return type(self)(self.files, str(PurePosixPath(*pathsegments)))

    @override
    def __fspath__(self) -> str:
        raise TypeError("An SFTP path cannot be passed to a local filesystem operation.")

    def info(self, *, follow_links: bool = True) -> SftpStat:
        return self.files.client.stat(str(self), follow_symlinks=follow_links)

    def read_bytes(self) -> bytes:
        try:
            return self.files.client.read_bytes(str(self), limit=MAX_EDIT_BYTES)
        except ValueError as error:
            raise OSError(
                f"SFTP edits support files up to {MAX_EDIT_BYTES // (1024 * 1024)} MiB"
            ) from error

    def read_stamp(self) -> bytes:
        return content_stamp(self.read_bytes())

    def is_link(self) -> bool:
        try:
            return stat.S_ISLNK(self.info(follow_links=False).mode)
        except FileNotFoundError:
            return False

    def make_parents(self) -> None:
        missing = []
        for parent in self.parents:
            try:
                info = self.files.client.stat(str(parent))
            except FileNotFoundError:
                missing.append(parent)
                continue
            if not stat.S_ISDIR(info.mode):
                raise NotADirectoryError(errno.ENOTDIR, "a parent is not a directory", str(parent))
            break
        for parent in reversed(missing):
            try:
                self.files.client.mkdir(str(parent))
            except SshOutcomeUnknown:
                raise
            except OSError as create_error:
                # SFTP servers may report EEXIST as a generic failure. Only a
                # verified directory can explain that failure as a concurrent mkdir.
                try:
                    info = self.files.client.stat(str(parent))
                except OSError:
                    raise create_error from None
                if not stat.S_ISDIR(info.mode):
                    raise

    def unlink(self) -> None:
        self.files.client.remove(str(self))

    def install(
        self,
        payload: bytes,
        mode: int | None,
        *,
        replacing: bool,
        before_replace: Callable[[], None],
    ) -> None:
        if len(payload) > MAX_EDIT_BYTES:
            raise OSError(f"SFTP edits support files up to {MAX_EDIT_BYTES // (1024 * 1024)} MiB")
        windows = self.files.directory.platform == "windows"
        if replacing and windows and mode is not None and not mode & stat.S_IWUSR:
            raise PermissionError("the file is read-only")
        self.make_parents()
        client = self.files.client
        temporary = str(self.parent / f".vbot-tmp-{secrets.token_hex(16)}")
        # An exclusive open prevents clobbering another entry. Do not retry an
        # uncertain write/rename after losing the channel.
        client.write_bytes(
            temporary, payload, exclusive=True, create_mode=0o666 if mode is None else 0o600
        )
        try:
            if mode is not None and (not windows or not mode & stat.S_IWUSR):
                client.chmod(temporary, mode)
            before_replace()
            if replacing:
                client.replace(temporary, str(self))
            else:
                client.rename(temporary, str(self))
        except SshOutcomeUnknown:
            raise
        except BaseException:
            with suppress(OSError):
                client.remove(temporary)
            raise

    @overload
    def open(self, mode: Literal["rb"], **options: Any) -> IO[bytes]: ...

    @overload
    def open(self, mode: Literal["r"], **options: Any) -> IO[str]: ...

    def open(self, mode: str, **options: Any) -> IO[Any]:
        from core.computers._sftp import SftpBufferedReader, SftpTextReader

        if self.read_snapshot is not None:
            raw: IO[bytes] = io.BytesIO(self.read_snapshot)
        else:
            raw = SftpBufferedReader(self.files.client.open_read(str(self)), buffer_size=64 * 1024)
        if mode == "rb":
            return raw
        return SftpTextReader(raw, **options)
