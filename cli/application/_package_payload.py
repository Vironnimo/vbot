"""Materialize payload files and verify their bytes as they enter a private staging tree."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from cli.application.state import ApplicationError
from core.utils.file_status import is_link_status
from core.utils.ids import is_reserved_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import IO
    from zipfile import ZipFile, ZipInfo

MAX_PAYLOAD_BYTES = 12 * 1024**3
MAX_FILES = 100_000
MAX_MANIFEST_BYTES = 32 * 1024**2
#: Overlap file opens and antivirus scans when reading an installed payload.
FILE_WORKERS = 16
_BLOCK_SIZE = 1024**2


class PackageWriteError(ApplicationError):
    """The candidate cannot be written to the installation."""

    def __init__(self, path: Path, error: OSError) -> None:
        if error.errno in {errno.ENOSPC, errno.EDQUOT} or getattr(error, "winerror", None) in {
            39,  # ERROR_HANDLE_DISK_FULL
            112,  # ERROR_DISK_FULL
        }:
            super().__init__("The installation drive is out of space. Free space and retry.")
        else:
            super().__init__(f"Could not write staged package file or directory: {path.name}")


def concurrently[Item, Result](
    function: Callable[[Item], Result], items: Iterable[Item]
) -> list[Result]:
    items = list(items)
    if len(items) < 2:
        return [function(item) for item in items]
    pool = ThreadPoolExecutor(max_workers=min(FILE_WORKERS, len(items)))
    try:
        return list(pool.map(function, items))
    finally:
        pool.shutdown(cancel_futures=True)


def relative_path(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or ":" in name
        or path.is_absolute()
        or any(part in {"", ".", ".."} or part.endswith((".", " ")) for part in name.split("/"))
    ):
        raise ApplicationError("Unsafe release archive path")
    # Device names such as CON, COM0 or COM¹, including with an extension or
    # trailing spaces ("nul .txt"), and characters Windows cannot store.
    for part in path.parts:
        if is_reserved_name(part):
            raise ApplicationError(f"Reserved Windows filename in release: {part!r}")
    return path.as_posix()


def _shown(names: set[str]) -> str:
    listed = ", ".join(
        "".join(character if character.isprintable() else "?" for character in name[:160])
        for name in sorted(names)[:3]
    )
    return listed + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def require_inventory(expected: set[str], actual: set[str]) -> None:
    if actual == expected:
        return
    mismatch = [
        f"{label}: {_shown(names)}"
        for label, names in (("unexpected", actual - expected), ("missing", expected - actual))
        if names
    ]
    raise ApplicationError(
        f"Release file inventory does not match its payload ({'; '.join(mismatch)})"
    )


def zip_members(
    bundle: ZipFile, *, max_bytes: int = MAX_PAYLOAD_BYTES, max_entries: int = MAX_FILES
) -> tuple[dict[str, ZipInfo], int]:
    entries = bundle.infolist()
    size = sum(item.file_size for item in entries)
    if len(entries) > max_entries or size > max_bytes:
        raise ApplicationError("Release payload exceeds extraction limits")
    members: dict[str, ZipInfo] = {}
    seen: set[str] = set()
    for item in entries:
        name = relative_path(
            item.orig_filename.rstrip("/") if item.is_dir() else item.orig_filename
        )
        if name.casefold() in seen:
            raise ApplicationError("Duplicate release archive entry")
        seen.add(name.casefold())
        mode = stat.S_IFMT(item.external_attr >> 16)
        if mode not in {0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG}:
            raise ApplicationError("Release archive contains special files")
        if item.flag_bits & 1:
            raise ApplicationError("Encrypted release entries are not supported")
        if not item.is_dir():
            members[name] = item
    return members, size


def unpack_manifest(bundle: ZipFile, member: ZipInfo, target: Path) -> bytes:
    if member.file_size > MAX_MANIFEST_BYTES:
        raise ApplicationError("Release manifest exceeds the size limit")
    content = bundle.read(member)
    if len(content) != member.file_size:
        raise ApplicationError("Release archive entry has an invalid size")
    try:
        with target.open("xb") as output:
            output.write(content)
    except OSError as exc:
        raise PackageWriteError(target, exc) from exc
    return content


def _mkdir(target: Path) -> None:
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PackageWriteError(target, exc) from exc


def _read(source: IO[bytes], name: str) -> bytes:
    try:
        return source.read(_BLOCK_SIZE)
    except OSError as exc:
        raise ApplicationError(f"Could not read release file: {name}") from exc


def _write_checked(
    source: IO[bytes],
    target: Path,
    *,
    name: str,
    expected: str,
    size: int,
    mode: int,
) -> None:
    hasher = hashlib.sha256()
    written = 0
    try:
        with target.open("xb") as output:
            while chunk := _read(source, name):
                written += len(chunk)
                if written > size:
                    raise ApplicationError(f"Release archive entry has an invalid size: {name}")
                hasher.update(chunk)
                output.write(chunk)
        if written != size or hasher.hexdigest() != expected:
            raise ApplicationError(f"Release file verification failed: {name}")
        if os.name != "nt" and mode & 0o111:
            target.chmod(0o755)
    except OSError as exc:
        raise PackageWriteError(target, exc) from exc


def unpack_files(
    bundle: ZipFile, members: dict[str, ZipInfo], root: Path, files: dict[str, str]
) -> None:
    directories: set[Path] = set()
    for name, expected in files.items():
        member = members[name]
        target = root / name
        if target.parent not in directories:
            _mkdir(target.parent)
            directories.add(target.parent)
        with bundle.open(member) as source:
            _write_checked(
                source,
                target,
                name=name,
                expected=expected,
                size=member.file_size,
                mode=member.external_attr >> 16,
            )


def copy_runtime(
    source: Path,
    target: Path,
    files: dict[str, str],
    max_bytes: int,
    executables: set[str],
) -> None:
    """Copy only inventoried runtime files, checking the target release hashes."""
    root = source.lstat()
    if is_link_status(root) or not stat.S_ISDIR(root.st_mode):
        raise ApplicationError("Installed runtime contains a link or special file")
    directories = {source}
    size = 0
    entries: list[tuple[str, os.stat_result]] = []
    for name in files:
        path = source / name
        missing_dirs = []
        directory = path.parent
        while directory not in directories:
            missing_dirs.append(directory)
            directory = directory.parent
        for directory in reversed(missing_dirs):
            info = directory.lstat()
            if is_link_status(info) or not stat.S_ISDIR(info.st_mode):
                raise ApplicationError("Installed runtime contains a link or special file")
            directories.add(directory)
        info = path.lstat()
        if is_link_status(info) or not stat.S_ISREG(info.st_mode):
            raise ApplicationError("Installed runtime contains a link or special file")
        size += info.st_size
        if size > max_bytes:
            raise ApplicationError("Release payload exceeds extraction limits")
        entries.append((name, info))

    for directory in directories:
        _mkdir(target / directory.relative_to(source))

    def copy(entry: tuple[str, os.stat_result]) -> None:
        name, info = entry
        path = source / name
        # A regular file raced with a pipe must not block the updater on open.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                info.st_dev,
                info.st_ino,
            ):
                raise ApplicationError("Installed runtime changed during preparation")
            _write_checked(
                stream,
                target / name,
                name=name,
                expected=files[name],
                size=info.st_size,
                mode=0o755 if name in executables else 0o644,
            )

    concurrently(copy, entries)
