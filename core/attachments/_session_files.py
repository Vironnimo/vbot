"""Readable copies of attachments for restricted Sessions and full-access fork families."""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_stream
from core.utils.file_status import file_revision, is_link_status, stat_or_none
from core.utils.ids import is_safe_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from typing import BinaryIO

    from core.attachments import AttachmentRecord

_LOGGER = get_logger("attachments")


def session_attachment_dir(data_dir: Path, generation_id: str) -> Path:
    """Resolve a private generation id or a full-access delivery scope beneath the same root."""
    if not is_safe_id(generation_id):
        raise ValueError("Invalid Session attachment delivery id")
    folder = DataDirectoryLayout(data_dir).session_attachments / generation_id
    if (
        folder.resolve()
        != DataDirectoryLayout(data_dir.resolve()).session_attachments / generation_id
    ):
        raise OSError("Session attachment folder is redirected")
    return folder


def _check_directory(path: Path) -> None:
    status = path.lstat()
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        raise OSError("Session attachment storage requires real directories")


def _blob_chunks(source: Path, size: int) -> Iterator[bytes]:
    with source.open("rb") as blob:
        while size:
            chunk = blob.read(min(size, 1024 * 1024))
            if not chunk:
                raise OSError("Attachment blob changed size during Session delivery")
            yield chunk
            size -= len(chunk)
        if blob.read(1):
            raise OSError("Attachment blob changed size during Session delivery")


def _comparison_revision(path: Path, status: os.stat_result) -> tuple[int, ...]:
    """Detect in-place restores that preserve the file size and modification time."""
    if sys.platform == "win32":
        # Windows path stat can report creation time as ctime. As for downloads,
        # get the change time from the handle before consulting the cache.
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
        if file_revision(opened)[:4] != file_revision(status)[:4]:
            raise OSError("Attachment changed during Session delivery")
        status = opened
    return file_revision(status)


@lru_cache(maxsize=2048)
def _same_contents(
    source: Path,
    target: Path,
    size: int,
    _source_revision: tuple[int, ...],
    _target_revision: tuple[int, ...],
) -> bool:
    """Compare once per pair of file revisions without retaining any attachment bytes."""
    with target.open("rb") as copy:
        for chunk in _blob_chunks(source, size):
            if copy.read(len(chunk)) != chunk:
                return False
        return not copy.read(1)


def publish(data_dir: Path, generation_id: str, record: AttachmentRecord) -> Path:
    """Copy a validated blob once. Concurrent readers never see a partial file."""
    folder = session_attachment_dir(data_dir, generation_id)
    source = Path(record.file_path)
    original = source.lstat()
    if is_link_status(original) or not stat.S_ISREG(original.st_mode):
        raise OSError("Attachment blob is not a regular file")
    target = folder / source.name
    for directory in (folder.parent.parent, folder.parent, folder):
        try:
            _check_directory(directory)
        except FileNotFoundError:
            directory.mkdir(mode=0o700, exist_ok=True)
            _check_directory(directory)
    status = stat_or_none(target, follow_symlinks=False)
    if status is not None:
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise OSError("Session attachment path is not a regular file")
        if status.st_size == record.size_bytes and _same_contents(
            source,
            target,
            record.size_bytes,
            _comparison_revision(source, original),
            _comparison_revision(target, status),
        ):
            return target

    def copy_exact_bytes(output: BinaryIO) -> None:
        for chunk in _blob_chunks(source, record.size_bytes):
            output.write(chunk)

    atomic_write_stream(target, copy_exact_bytes, mode=0o600)
    return target


def session_files_for_ids(
    data_dir: Path, attachment_ids: set[str]
) -> tuple[dict[str, list[Path]], bool]:
    """Index candidate names and report whether every generation could be listed."""
    files: dict[str, list[Path]] = {}
    root = DataDirectoryLayout(data_dir).session_attachments
    try:
        _check_directory(root.parent)
        _check_directory(root)
    except FileNotFoundError:
        return files, True
    complete = True
    for folder in root.iterdir():
        if not is_safe_id(folder.name):
            continue
        try:
            status = folder.lstat()
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                continue
            for path in folder.iterdir():
                if path.stem in attachment_ids:
                    files.setdefault(path.stem, []).append(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            complete = False
            _LOGGER.warning(
                "Session attachment inventory incomplete (generation=%s reason=%s)",
                folder.name,
                type(exc).__name__,
            )
    return files, complete


def remove_session_files(paths: Iterable[Path]) -> None:
    """Remove the copies of one validated original and leave other files alone."""
    for path in paths:
        try:
            entry = path.lstat()
        except FileNotFoundError:
            continue
        if is_link_status(entry) or not stat.S_ISREG(entry.st_mode):
            continue
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                raise
