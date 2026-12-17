"""What a filesystem entry is, without mistaking "cannot tell" for "missing".

Since Python 3.14, ``Path.exists``, ``Path.is_dir`` and ``Path.is_file`` behave like
``os.path.exists`` always did: when the check itself fails - a permission or I/O
error, a network share or cloud-file provider that does not answer - they return
``False``, so an entry that cannot be checked reads as missing. Where that answer
decides about data (seeding, overwriting, deleting, restoring, adopting), use the
checks here instead: they report an entry that does not exist as missing and raise
the ``OSError`` otherwise, so the caller can treat it as unavailable.

The module also owns how vBot recognizes links in ``lstat`` results:
:func:`is_link_status` reports symbolic links and Windows junctions, for
everything that walks, verifies or removes trees without following links. Other
Windows reparse points, such as cloud-file placeholders (OneDrive Files
On-Demand), are ordinary files and directories everywhere.
"""

from __future__ import annotations

import os
import stat
import sys

# What an entry that does not exist raises: no such file, a parent that is a file,
# or a path that cannot exist at all (an embedded NUL character).
_MISSING = (FileNotFoundError, NotADirectoryError, ValueError)


def file_revision(status: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identity and observed content revision of one filesystem entry."""
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def stat_or_none(
    path: str | os.PathLike[str], *, follow_symlinks: bool = True
) -> os.stat_result | None:
    """The status of ``path``, or ``None`` when nothing exists there.

    Raises ``OSError`` when the entry may exist but cannot be checked. With
    ``follow_symlinks=False`` a link is reported itself, a dangling one included.
    """

    try:
        return os.stat(path, follow_symlinks=follow_symlinks)
    except _MISSING:
        return None


def exists_strict(path: str | os.PathLike[str], *, follow_symlinks: bool = True) -> bool:
    """Whether ``path`` exists; raises ``OSError`` when that cannot be told."""

    return stat_or_none(path, follow_symlinks=follow_symlinks) is not None


def is_dir_strict(path: str | os.PathLike[str], *, follow_symlinks: bool = True) -> bool:
    """Whether ``path`` is a directory, optionally excluding symlinks and junctions."""

    status = stat_or_none(path, follow_symlinks=follow_symlinks)
    return (
        status is not None
        and stat.S_ISDIR(status.st_mode)
        and (follow_symlinks or not is_link_status(status))
    )


def is_file_strict(path: str | os.PathLike[str], *, follow_symlinks: bool = True) -> bool:
    """Whether ``path`` is a regular file, optionally excluding symlinks."""

    status = stat_or_none(path, follow_symlinks=follow_symlinks)
    return status is not None and stat.S_ISREG(status.st_mode)


def is_link_status(status: os.stat_result) -> bool:
    """Whether an unfollowed status describes a symbolic link or a Windows junction.

    ``Path.is_symlink`` does not report junctions, which are directory links all
    the same. Other reparse points, such as cloud-file placeholders, are ordinary
    entries.
    """

    if sys.platform == "win32" and is_windows_link_tag(status.st_reparse_tag):
        return True
    return stat.S_ISLNK(status.st_mode)


def is_windows_link_tag(tag: int) -> bool:
    """Apply the same link policy to native Windows reparse metadata."""
    if sys.platform == "win32":
        return tag in {stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT}
    return False


__all__ = [
    "exists_strict",
    "file_revision",
    "is_dir_strict",
    "is_file_strict",
    "is_link_status",
    "is_windows_link_tag",
    "stat_or_none",
]
