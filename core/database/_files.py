"""Durable file helpers shared by data snapshots, the document set and recovery."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Iterable
from pathlib import Path

from core.utils.atomic import read_replaced_bytes, read_replaced_text
from core.utils.file_status import exists_strict, is_link_status, stat_or_none


def directories_present(*paths: Path) -> bool:
    """Check managed directories from parent to child without following links.

    Only a missing directory means there is no inventory yet. A redirected
    directory could hide protected records or send cleanup to another store.
    """
    for path in paths:
        status = stat_or_none(path, follow_symlinks=False)
        if status is None:
            return False
        if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
            raise NotADirectoryError(f"expected a directory without redirection: {path}")
    return True


def read_optional_record(path: Path, *, limit: int | None = None) -> str | None:
    """Return None only for an absent record. An unreadable link still owns its name."""
    try:
        if limit is None:
            return read_replaced_text(path)
        return read_replaced_bytes(path, limit=limit).decode("utf-8")
    except FileNotFoundError:
        if exists_strict(path, follow_symlinks=False):
            raise
        return None


class RestorePathNames:
    """Actual directory entry names, listed once per parent during restore planning."""

    def __init__(self) -> None:
        self._names: dict[Path, set[str]] = {}

    def contains(self, path: Path) -> bool:
        parent = path.parent
        if parent not in self._names:
            self._names[parent] = set(os.listdir(parent))
        return path.name in self._names[parent]


def file_digest_and_mode(path: Path) -> tuple[str, int]:
    """The content digest and permission bits of the same open file."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest(), stat.S_IMODE(
            os.fstat(source.fileno()).st_mode
        )


def sha256_file(path: Path) -> str:
    """The hex SHA-256 of one file's bytes."""
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def fsync_file(path: Path) -> None:
    """Flush one file's data to disk, a read-only file included."""
    if sys.platform != "win32":
        # POSIX syncs through any descriptor, so no write access is needed.
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return
    # Windows flushes only through a handle with write access, which a file with
    # the read-only attribute refuses: the attribute is cleared for the flush.
    try:
        _fsync_with_write_access(path)
    except PermissionError:
        mode = os.stat(path).st_mode
        if mode & stat.S_IWRITE:
            raise
        os.chmod(path, mode | stat.S_IWRITE)
        try:
            _fsync_with_write_access(path)
        finally:
            os.chmod(path, mode)


def _fsync_with_write_access(path: Path) -> None:
    # Binary mode: a Windows text-mode open can strip a trailing CTRL-Z.
    with Path(path).open("r+b") as handle:
        os.fsync(handle.fileno())


def fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def directory_sync_order(root: Path, directories: Iterable[Path]) -> list[Path]:
    """Include every parent through ``root``, once each and deepest first."""
    parents: set[Path] = set()
    for directory in directories:
        while directory.is_relative_to(root) and directory not in parents:
            parents.add(directory)
            directory = directory.parent
    return sorted(parents, key=lambda directory: (-len(directory.parts), directory))
