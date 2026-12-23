"""One directory of the server's filesystem at a time, for path pickers.

Accessors may run on another host than the server, so every path a user picks on
the server is browsed here: the "places" to start from (filesystem roots and the
home directory), or the entries of one directory. Listings are lazy (one directory
per call), bounded (``DIRECTORY_LISTING_LIMIT`` entries) and timed: a directory
that does not answer within ``DIRECTORY_LISTING_TIMEOUT_SECONDS``, such as one on
an unresponsive network share, fails with the reason ``timeout`` instead of
holding the caller.

An optional ``root`` confines a listing to one directory tree: paths are relative
to it, ``..`` cannot climb out of it, and a link or junction that resolves outside
it is refused. Paths in results use ``/`` separators. An optional name ``prefix``
keeps only the entries whose names start with it, ignoring case, before the entry
limit applies, so a large directory still yields every entry a typed name can reach.

A directory that exists but cannot be read is ``unreadable``, never ``not_found``.

Pickers also create folders and empty files where the user is browsing,
under the same path rules and budget: one new entry with one name, inside an
existing directory, never parents along the way and never an existing entry.
"""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Literal

from core.utils.errors import VBotError
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import is_reserved_name
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools

_LOGGER = get_logger("utils.directory_listing")

# Entries one listing returns at most; a larger directory is marked truncated.
DIRECTORY_LISTING_LIMIT = 5000

# Wall-clock budget for one listing, from the request until the result.
DIRECTORY_LISTING_TIMEOUT_SECONDS = 3.0

# Windows error for a path whose syntax cannot name an entry (``C:/a:b``).
_ERROR_INVALID_NAME = 123

type EntryKind = Literal["directory", "file"]
type FailureReason = Literal["not_found", "not_a_directory", "unreadable", "timeout"]
type CreationFailureReason = Literal[
    "exists", "not_found", "not_a_directory", "denied", "invalid_name", "timeout", "failed"
]

_pools = OwnerWorkerPools[str](name="directory-listing", max_workers=4)


def _picker_owner(path: str | None, root: str | None) -> str:
    # Use the declared root for confined views and group UNC paths by share.
    # Keying must be lexical so an unavailable directory cannot stall the loop.
    target = os.path.normcase(os.path.normpath(root or path or ""))
    drive, _ = os.path.splitdrive(target)
    return drive if drive.startswith(("\\\\", "//")) else target


# Clock seam: tests move it to expire a listing's budget without waiting.
_monotonic = time.monotonic


@dataclass(frozen=True)
class DirectoryEntry:
    """One entry of a listed directory."""

    name: str
    kind: EntryKind
    # A symbolic link or Windows junction; it is listed and can be entered.
    link: bool
    # A dot-name, or an entry with the Windows hidden attribute.
    hidden: bool


@dataclass(frozen=True)
class DirectoryListing:
    """The entries of one directory, or the places listing.

    ``path`` is the listed directory: absolute with ``/`` separators, or relative to
    the listing's root (``""`` is the root itself); the places listing has ``""``.
    ``parent`` is the parent in the same form, ``None`` at a filesystem root, at the
    listing's root and for the places listing. ``home`` is set only for the places
    listing. ``separator`` is the server's native path separator.
    """

    path: str
    parent: str | None
    entries: tuple[DirectoryEntry, ...]
    truncated: bool
    separator: str
    home: str | None = None


class DirectoryListingError(VBotError):
    """A directory could not be listed; ``reason`` says why."""

    def __init__(self, reason: FailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: FailureReason = reason


class DirectoryCreationError(VBotError):
    """An entry could not be created; ``reason`` says why."""

    def __init__(self, reason: CreationFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: CreationFailureReason = reason


class ListingPathError(VBotError):
    """The requested path is not one a listing may name: relative without a root,
    or outside the listing's root."""


async def list_directory(
    path: str | None,
    *,
    root: str | None = None,
    include_files: bool = False,
    prefix: str | None = None,
) -> DirectoryListing:
    """List ``path`` off the Event Loop within the listing budget.

    ``path`` ``None`` lists the places (filesystem roots, plus ``home``); with
    ``root`` it lists the root. Otherwise ``path`` is absolute, or ``~`` / ``~/...``,
    and with ``root`` relative to it (``""`` is the root). ``include_files=False``
    lists only directories. A non-empty ``prefix`` lists only entries whose names
    start with it, ignoring case; ``truncated`` then refers to those entries.

    Raises :class:`ListingPathError` for a path the request may not name and
    :class:`DirectoryListingError` when the directory cannot be listed, also with
    the reason ``timeout`` when the filesystem does not answer within the budget;
    the listing then finishes in the background without a receiver.
    """
    timeout_seconds = DIRECTORY_LISTING_TIMEOUT_SECONDS
    deadline = _monotonic() + timeout_seconds
    future = None
    try:
        async with asyncio.timeout(timeout_seconds):
            future = await _pools.for_owner(_picker_owner(path, root)).submit_guarded(
                None,
                _list,
                path,
                root=root,
                include_files=include_files,
                prefix=prefix,
                deadline=deadline,
            )
            return await asyncio.shield(future)
    except TimeoutError:
        raise _timeout(path or root or "The filesystem") from None
    finally:
        if future is not None and not future.done():
            future.add_done_callback(_settle_abandoned)


def list_directory_sync(
    path: str | None,
    *,
    root: str | None = None,
    include_files: bool = False,
    prefix: str | None = None,
    timeout_seconds: float | None = None,
) -> DirectoryListing:
    """List ``path`` like :func:`list_directory`, blocking the calling thread.

    The budget is checked between entries, so a directory whose first read does
    not return holds the caller; :func:`list_directory` does not wait for it.
    """
    budget = DIRECTORY_LISTING_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    return _list(
        path,
        root=root,
        include_files=include_files,
        prefix=prefix,
        deadline=_monotonic() + budget,
    )


def _list(
    path: str | None,
    *,
    root: str | None,
    include_files: bool,
    prefix: str | None,
    deadline: float,
) -> DirectoryListing:
    if "\x00" in (path or "") or "\x00" in (root or ""):
        raise ListingPathError("A path cannot contain a NUL character.")
    needle = (prefix or "").casefold()
    if root is None and path is None:
        return _places(needle)
    if root is None:
        assert path is not None
        absolute = _absolute(path)
        parent = os.path.dirname(absolute)
        shown = PurePath(absolute).as_posix()
        entries, truncated = _read(
            absolute, shown, include_files=include_files, needle=needle, deadline=deadline
        )
        return DirectoryListing(
            path=shown,
            parent=None if parent == absolute else PurePath(parent).as_posix(),
            entries=entries,
            truncated=truncated,
            separator=os.sep,
        )
    parts = _relative_parts(path or "")
    target = _inside_root(_root(root), parts)
    relative = "/".join(parts)
    entries, truncated = _read(
        str(target),
        relative or "The listing root",
        include_files=include_files,
        needle=needle,
        deadline=deadline,
    )
    return DirectoryListing(
        path=relative,
        parent="/".join(parts[:-1]) if parts else None,
        entries=entries,
        truncated=truncated,
        separator=os.sep,
    )


async def create_directory(path: str, name: str, *, root: str | None = None) -> str:
    """Create one folder in the browsed directory without replacing an entry."""
    return await create_entry(path, name, kind="directory", root=root)


async def create_entry(path: str, name: str, *, kind: EntryKind, root: str | None = None) -> str:
    """Create one directory or empty file under the same path rules and budget as a listing."""
    timeout_seconds = DIRECTORY_LISTING_TIMEOUT_SECONDS
    future = None
    try:
        async with asyncio.timeout(timeout_seconds):
            future = await _pools.for_owner(_picker_owner(path, root)).submit_guarded(
                None, _create, path, name, kind=kind, root=root
            )
            return await asyncio.shield(future)
    except TimeoutError:
        detail = "the entry may still appear" if future is not None else "the entry was not created"
        raise DirectoryCreationError(
            "timeout", f"{path or root} did not answer in time; {detail}."
        ) from None
    finally:
        if future is not None and not future.done():
            future.add_done_callback(_settle_abandoned)


def _create(path: str, name: str, *, kind: EntryKind, root: str | None) -> str:
    if "\x00" in path or "\x00" in (root or ""):
        raise ListingPathError("A path cannot contain a NUL character.")
    _check_entry_name(name)
    if root is None:
        parent = _absolute(path)
        shown_parent = PurePath(parent).as_posix()
        shown = PurePath(parent, name).as_posix()
    else:
        parts = _relative_parts(path)
        parent = str(_inside_root(_root(root), parts))
        shown_parent = "/".join(parts) or "The listing root"
        shown = "/".join([*parts, name])
    try:
        target = Path(parent, name)
        if kind == "directory":
            target.mkdir()
        else:
            with target.open("xb"):
                pass
    except FileExistsError as error:
        raise DirectoryCreationError("exists", f"{shown} already exists.") from error
    except OSError as error:
        raise _creation_failure(parent, shown_parent, name, error) from error
    return shown


def _check_entry_name(name: str) -> None:
    """One name the server's system accepts; Windows also refuses its reserved names."""
    separators = "/\\" if os.sep == "\\" else "/"
    invalid = (
        name in {"", ".", ".."}
        or "\x00" in name
        or any(separator in name for separator in separators)
        or (sys.platform == "win32" and is_reserved_name(name))
    )
    if invalid:
        raise DirectoryCreationError("invalid_name", f"{name!r} cannot name a file or folder here.")


def _creation_failure(
    parent: str, shown_parent: str, name: str, error: OSError
) -> DirectoryCreationError:
    if getattr(error, "winerror", None) == _ERROR_INVALID_NAME:
        return DirectoryCreationError(
            "invalid_name", f"{name!r} cannot name a file or folder here."
        )
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        try:
            status = stat_or_none(parent)
        except OSError:
            status = None
        if status is not None and not stat.S_ISDIR(status.st_mode):
            return DirectoryCreationError("not_a_directory", f"{shown_parent} is not a directory.")
        return DirectoryCreationError("not_found", f"No such directory: {shown_parent}")
    # Windows reports access denied when exclusive file creation meets a directory.
    if isinstance(error, (PermissionError, IsADirectoryError)):
        try:
            existing = stat_or_none(os.path.join(parent, name), follow_symlinks=False)
        except OSError:
            existing = None
        if existing is not None:
            return DirectoryCreationError("exists", f"{name} already exists in {shown_parent}.")
    if isinstance(error, PermissionError) or error.errno == errno.EROFS:
        return DirectoryCreationError(
            "denied", f"An entry cannot be created in {shown_parent}: access is denied."
        )
    # The operating system's own text may be localized; the reason is what counts.
    return DirectoryCreationError("failed", f"An entry could not be created in {shown_parent}.")


def _places(needle: str) -> DirectoryListing:
    if sys.platform == "win32":
        roots = sorted(PurePath(drive).as_posix() for drive in os.listdrives())
    else:
        roots = ["/"]
    return DirectoryListing(
        path="",
        parent=None,
        entries=tuple(
            DirectoryEntry(name=name, kind="directory", link=False, hidden=False)
            for name in roots
            if name.casefold().startswith(needle)
        ),
        truncated=False,
        separator=os.sep,
        home=Path.home().as_posix(),
    )


def _expand_home(path: str) -> str:
    """Expand ``~`` and ``~/...``; ``~user`` forms stay as they are."""
    separators = ("/", os.sep)
    if path == "~" or path.startswith(tuple(f"~{separator}" for separator in separators)):
        return os.path.expanduser(path)
    return path


def _absolute(path: str) -> str:
    expanded = _expand_home(path)
    if not os.path.isabs(expanded):
        raise ListingPathError(f'"{path}" is not an absolute path.')
    return os.path.normpath(expanded)


def _root(root: str) -> Path:
    expanded = _expand_home(root)
    if not os.path.isabs(expanded):
        raise ListingPathError(f'The listing root "{root}" is not an absolute path.')
    return Path(expanded).resolve()


def _inside_root(base: Path, parts: list[str]) -> Path:
    """``base`` joined with ``parts``; refused when a link or junction leads outside it."""
    target = base.joinpath(*parts)
    resolved = target.resolve()
    if resolved != base and base not in resolved.parents:
        raise ListingPathError(f'"{"/".join(parts)}" leads outside the listing root.')
    return target


def _relative_parts(path: str) -> list[str]:
    """Split a root-relative path into names, resolving ``.`` and ``..`` lexically."""
    if PurePath(path).anchor:
        raise ListingPathError(f'"{path}" must be relative to the listing root.')
    separators = "/\\" if os.sep == "\\" else "/"
    parts: list[str] = []
    for name in _split(path, separators):
        if name in {"", "."}:
            continue
        if name == "..":
            if not parts:
                raise ListingPathError(f'"{path}" leads outside the listing root.')
            parts.pop()
            continue
        parts.append(name)
    return parts


def _split(path: str, separators: str) -> list[str]:
    names = [path]
    for separator in separators:
        names = [part for name in names for part in name.split(separator)]
    return names


def _read(
    directory: str, shown: str, *, include_files: bool, needle: str, deadline: float
) -> tuple[tuple[DirectoryEntry, ...], bool]:
    """Read ``directory``'s entries whose casefolded names start with ``needle``."""
    _check_deadline(deadline, shown)
    entries: list[DirectoryEntry] = []
    truncated = False
    try:
        with os.scandir(directory) as listing:
            for entry in listing:
                _check_deadline(deadline, shown)
                # Filtered before the limit: the entries a typed name reaches all fit.
                if needle and not entry.name.casefold().startswith(needle):
                    continue
                described = _describe(entry, include_files=include_files)
                if described is None:
                    continue
                if len(entries) >= DIRECTORY_LISTING_LIMIT:
                    truncated = True
                    break
                entries.append(described)
    except DirectoryListingError:
        raise
    except OSError as error:
        raise _failure(directory, shown, error) from error
    entries.sort(key=lambda item: (item.kind != "directory", item.name.casefold(), item.name))
    return tuple(entries), truncated


def _describe(entry: os.DirEntry[str], *, include_files: bool) -> DirectoryEntry | None:
    try:
        status = entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None  # Removed while the directory was being read.
    except OSError:
        status = None
    try:
        directory = entry.is_dir()
    except OSError:
        directory = False
    if not directory and not include_files:
        return None
    hidden = entry.name.startswith(".")
    if sys.platform == "win32" and status is not None:
        hidden = hidden or bool(status.st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
    return DirectoryEntry(
        name=entry.name,
        kind="directory" if directory else "file",
        link=status is not None and is_link_status(status),
        hidden=hidden,
    )


def _failure(directory: str, shown: str, error: OSError) -> DirectoryListingError:
    if isinstance(error, NotADirectoryError):
        try:
            status = stat_or_none(directory)
        except OSError:
            status = None
        if status is not None and not stat.S_ISDIR(status.st_mode):
            return DirectoryListingError("not_a_directory", f"{shown} is not a directory.")
        return DirectoryListingError("not_found", f"No such directory: {shown}")
    if isinstance(error, FileNotFoundError) or (
        getattr(error, "winerror", None) == _ERROR_INVALID_NAME
    ):
        return DirectoryListingError("not_found", f"No such directory: {shown}")
    # The operating system's own text may be localized; the reason is what counts.
    detail = ": access is denied" if isinstance(error, PermissionError) else ""
    return DirectoryListingError("unreadable", f"{shown} cannot be read{detail}.")


def _check_deadline(deadline: float, shown: str) -> None:
    if _monotonic() > deadline:
        raise _timeout(shown)


def _timeout(shown: str) -> DirectoryListingError:
    return DirectoryListingError("timeout", f"{shown} did not answer in time; try again later.")


def _settle_abandoned[T](task: asyncio.Future[T]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    expected = (DirectoryListingError, DirectoryCreationError, ListingPathError)
    if error is not None and not isinstance(error, expected):
        _LOGGER.error("Directory operation failed after its caller stopped waiting", exc_info=error)


__all__ = [
    "DIRECTORY_LISTING_LIMIT",
    "DIRECTORY_LISTING_TIMEOUT_SECONDS",
    "DirectoryCreationError",
    "DirectoryEntry",
    "DirectoryListing",
    "DirectoryListingError",
    "ListingPathError",
    "create_directory",
    "create_entry",
    "list_directory",
    "list_directory_sync",
]
