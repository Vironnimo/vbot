"""Shared lifecycle management for short-lived runtime files."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from threading import Event, RLock
from weakref import WeakValueDictionary

from core.storage._terminal_log_scopes import (
    SCOPE_NAME,
    SCOPE_SUFFIX,
    TERMINAL_TEMPORARY_CATEGORY,
    TerminalLogScope,
    read_scope_record,
    scope_record,
)
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_bytes
from core.utils.file_lock import acquire_file_lock
from core.utils.file_status import is_link_status
from core.utils.ids import is_reserved_name, new_id, write_id_file
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.tree_move import remove_tree
from core.utils.workers import BoundedWorkerPool

_LOGGER = get_logger("storage.temp_files")

TEMPORARY_FILE_RETENTION: Mapping[str, timedelta] = {
    "commands": timedelta(hours=72),
    "computer_use": timedelta(hours=72),
    "speech": timedelta(hours=72),
    "subagents": timedelta(hours=24),
    TERMINAL_TEMPORARY_CATEGORY: timedelta(hours=72),
    "web_fetch": timedelta(hours=72),
    "providers": timedelta(minutes=5),
}
# Categories whose files vBot hands to one Session: each such file lies in the
# folder of the Session it belongs to (``<category>/<owner>/``), so a restricted
# Session may read its own files and no other Session's (``session_artifact_dirs``).
SESSION_ARTIFACT_CATEGORIES: tuple[str, ...] = tuple(
    category
    for category in TEMPORARY_FILE_RETENTION
    if category not in {"providers", TERMINAL_TEMPORARY_CATEGORY}
)
TEMPORARY_FILE_SWEEP_INTERVAL_SECONDS = 60.0
_SUFFIX_PATTERN = re.compile(r"^\.[A-Za-z0-9][A-Za-z0-9._-]*$")
_CATEGORY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_OWNER_PATTERN = re.compile(r"^s[0-9a-f]{31}$")
_PROVIDER_DIRECTORY = re.compile(r"^work_[0-9a-hjkmnp-tv-z]{12}$")
_PROVIDER_LEASE = ".vbot-lease"
# A sweep lists every retained file (more than ten thousand on a busy install),
# so background sweeps never run on the Event Loop.
_SWEEP_WORKERS = BoundedWorkerPool(name="temporary-files", max_workers=1)


def artifact_owner(project_id: str | None, agent_id: str, session_id: str) -> str:
    """The folder name of one Session's temporary files, the same in every category.

    Derived from the full Session address, so Sessions of different Agents or
    Projects that share a Session id never share a folder.
    """
    address = "\0".join((project_id or "", agent_id, session_id))
    return "s" + hashlib.sha256(address.encode("utf-8")).hexdigest()[:31]


def session_artifact_dirs(data_dir: str | Path, owner: str) -> tuple[Path, ...]:
    """Every folder holding temporary files vBot handed to the Session ``owner`` names."""
    _require_owner(owner)
    temporary = DataDirectoryLayout(data_dir).temporary
    return tuple(temporary / category / owner for category in SESSION_ARTIFACT_CATEGORIES)


def terminal_log_scope(data_dir: str | Path, owner: str | None) -> TerminalLogScope:
    """The protected Terminal log category and the one owner a boundary can name."""
    if owner is not None:
        _require_owner(owner)
    return TerminalLogScope(DataDirectoryLayout(data_dir).terminal_temporary, owner)


def _require_owner(owner: str) -> None:
    if not _OWNER_PATTERN.fullmatch(owner):
        raise ValueError(f"Invalid temporary-file owner: {owner!r}")


@dataclass(slots=True)
class TemporaryFileLease:
    """One active temporary file protected from cleanup until completion."""

    path: Path
    _manager: TemporaryFileManager = field(repr=False)
    _companions: tuple[Path, ...] = field(default=(), repr=False)
    _finished: bool = field(default=False, init=False, repr=False)

    def finish(self) -> None:
        """End this lease; retention starts when the last lease finishes."""
        self._manager._finish(self)


@dataclass(frozen=True, slots=True)
class _SweepLeases:
    """Listing hints only. Recheck the live lease under the file lock before writing."""

    active: set[str]
    pending: set[str]


class TemporaryFileManager:
    """Allocate categorized files and remove expired inactive files."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        retention: Mapping[str, timedelta] | None = None,
        sweep_interval_seconds: float = TEMPORARY_FILE_SWEEP_INTERVAL_SECONDS,
    ) -> None:
        if sweep_interval_seconds <= 0:
            raise ValueError("Temporary-file sweep interval must be positive")

        policies = dict(TEMPORARY_FILE_RETENTION if retention is None else retention)
        if not policies:
            raise ValueError("Temporary-file retention policies must not be empty")
        for category, duration in policies.items():
            if not _CATEGORY_PATTERN.fullmatch(category):
                raise ValueError(f"Invalid temporary-file category: {category!r}")
            if duration <= timedelta(0):
                raise ValueError(f"Retention for {category!r} must be positive")

        self.root = DataDirectoryLayout(data_dir).temporary
        self._retention = policies
        self._sweep_interval_seconds = sweep_interval_seconds
        self._active: dict[Path, int] = {}
        self._unwritten_completions: dict[Path, float] = {}
        self._lock = RLock()
        self._path_locks: WeakValueDictionary[Path, RLock] = WeakValueDictionary()
        self._sweeper_task: asyncio.Task[None] | None = None
        self._restart_requested = False
        # Set by ``stop`` so an in-flight background sweep ends between files.
        self._stopping = Event()

    def _path_lock(self, path: Path) -> RLock:
        """Serialize filesystem changes to this file or folder only."""
        with self._lock:
            lock = self._path_locks.get(path)
            if lock is None:
                lock = RLock()
                self._path_locks[path] = lock
            return lock

    def _check_directory(self, directory: Path, *, create: bool = False) -> None:
        """Check each directory below the data root before entering or creating children."""
        current = self.root.parent.parent
        for name in directory.relative_to(current).parts:
            current /= name
            try:
                status = current.lstat()
            except FileNotFoundError:
                if not create:
                    raise
                current.mkdir(parents=current == self.root.parent, exist_ok=True)
                status = current.lstat()
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                raise OSError("Temporary-file storage requires real directories")

    @staticmethod
    def _check_file(path: Path) -> None:
        status = path.lstat()
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise OSError("Temporary-file storage requires regular files")

    def create(self, category: str, suffix: str, *, owner: str | None = None) -> TemporaryFileLease:
        """Create and protect one uniquely named file in a fixed category.

        ``owner`` (:func:`artifact_owner`) puts the file in the folder of the
        Session it belongs to; without one it lies in the category folder itself.
        """
        if category not in self._retention:
            raise ValueError(f"Unknown temporary-file category: {category}")
        # Windows strips a trailing dot, so the listing would miss the lease.
        if not _SUFFIX_PATTERN.fullmatch(suffix) or is_reserved_name(suffix):
            raise ValueError(f"Invalid temporary-file suffix: {suffix!r}")
        directory = self.root / category
        if owner is not None:
            _require_owner(owner)
            directory = directory / owner

        # Under the lock a sweep cannot remove the owner folder between its
        # creation and the file's.
        with self._path_lock(directory):
            self._check_directory(directory, create=True)
            path = write_id_file(directory, "tmp", suffix, b"")
            with self._lock:
                self._active[path] = 1
        return TemporaryFileLease(path=path, _manager=self)

    def reopen(self, path: Path) -> TemporaryFileLease:
        """Protect a file created by :meth:`create` again, recreating it if it was removed.

        A producer that writes one file across several active periods finishes
        its lease after each period and reopens it for the next, so retention
        counts from the end of the latest period. Blocking.
        """
        category = path.parent
        if category.parent != self.root and _OWNER_PATTERN.fullmatch(category.name):
            category = category.parent
        if (
            category.parent != self.root
            or category.name not in self._cleanup_retention()
            or is_reserved_name(path.name)
        ):
            raise ValueError(f"Not a temporary file of this manager: {path}")
        with self._path_lock(path), self._path_lock(path.parent):
            self._check_directory(path.parent, create=True)
            try:
                self._check_file(path)
            except FileNotFoundError:
                path.touch(exist_ok=False)
            else:
                path.touch(exist_ok=True)
            with self._lock:
                self._active[path] = self._active.get(path, 0) + 1
        return TemporaryFileLease(path=path, _manager=self)

    def provider_root(self) -> Path:
        """Check the path to Provider storage before a transport creates a directory."""
        parent = self.root / "providers"
        if "providers" not in self._retention:
            raise ValueError("Temporary Provider storage is disabled")
        self._check_directory(parent, create=True)
        return parent

    @contextmanager
    def provider_directory(self) -> Iterator[Path]:
        """Lease an owner-only subprocess workspace and remove its tree on exit. Blocking."""
        parent = self.provider_root()

        def claim(name: str) -> bool:
            candidate = parent / name
            with self._path_lock(candidate):
                try:
                    candidate.mkdir(mode=0o700)
                except FileExistsError:
                    return False
                with self._lock:
                    self._active[candidate] = 1
            return True

        path = parent / new_id("work", claim=claim)
        try:
            # A second manager checking the same data directory must also spare a
            # live, long-running turn. The OS releases this lock on process exit.
            with (path / _PROVIDER_LEASE).open("xb") as lease:
                acquire_file_lock(lease.fileno())
                yield path
        finally:
            try:
                remove_tree(path, within=self.root.parent)
            finally:
                with self._lock:
                    del self._active[path]

    def create_terminal_log(
        self, *, owner: str | None, scope: frozenset[str] | None
    ) -> TemporaryFileLease:
        """Allocate a raw Terminal log and retain its launch-scope record beside it."""
        if owner is None or scope is None:
            return self.create(TERMINAL_TEMPORARY_CATEGORY, ".log", owner=owner)
        _require_owner(owner)
        if TERMINAL_TEMPORARY_CATEGORY not in self._retention:
            raise ValueError("Unknown temporary-file category: terminals")
        name, data = scope_record(scope)
        parent = self.root / TERMINAL_TEMPORARY_CATEGORY / owner
        marker = parent / (name + SCOPE_SUFFIX)
        with self._path_lock(marker), self._path_lock(parent), self._path_lock(parent / name):
            self._check_directory(parent / name, create=True)
            # Its content-addressed name proves the same scope when a previous
            # launch already published this record. A missing record fails
            # closed for reads until a launch with this exact scope restores it.
            if read_scope_record(marker) != data:
                atomic_write_bytes(marker, data)
            path = write_id_file(parent / name, "tmp", ".log", b"")
            with self._lock:
                self._active[path] = 1
                self._active[marker] = self._active.get(marker, 0) + 1
        return TemporaryFileLease(path=path, _manager=self, _companions=(marker,))

    def start(self) -> None:
        """Sweep crash leftovers and start periodic cleanup when possible.

        With a running Event Loop the first and every later sweep run on the
        ``temporary-files`` worker pool; without one the first sweep runs inline
        and no periodic cleanup starts.
        """
        if self._sweeper_task is not None and not self._sweeper_task.done():
            if self._stopping.is_set():
                self._restart_requested = True
            return
        self._restart_requested = False
        self._stopping.clear()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.sweep()
            return
        self._sweeper_task = asyncio.create_task(
            self._sweep_loop(),
            name="temporary-files-sweep",
        )
        self._sweeper_task.add_done_callback(self._sweep_finished)

    def _sweep_finished(self, task: asyncio.Task[None]) -> None:
        if self._sweeper_task is task and self._restart_requested:
            self.start()

    def stop(self) -> None:
        """Stop periodic cleanup without finishing producer-owned leases.

        An in-flight background sweep ends after its current file.
        """
        self._restart_requested = False
        if self._stopping.is_set():
            return
        self._stopping.set()
        if self._sweeper_task is not None:
            self._sweeper_task.cancel()

    async def aclose(self) -> None:
        """Stop periodic cleanup and await its task, including an in-flight sweep."""
        sweeper_task = self._sweeper_task
        self.stop()
        if sweeper_task is not None and not sweeper_task.done():
            await asyncio.gather(sweeper_task, return_exceptions=True)
        if self._sweeper_task is sweeper_task:
            self._sweeper_task = None

    def sweep(self) -> None:
        """Remove expired inactive regular files, isolating filesystem errors.

        Blocking; async code relies on the periodic background sweep instead.
        """
        self._sweep(None)

    def _sweep(self, stopping: Event | None) -> None:
        cutoff_epoch = time.time()
        with self._lock:
            # Compared like ``Path`` equality: case-insensitive on Windows.
            oldest_completion = cutoff_epoch - max(self._retention.values()).total_seconds()
            self._unwritten_completions = {
                path: finished
                for path, finished in self._unwritten_completions.items()
                if finished >= oldest_completion
            }
            leases = _SweepLeases(
                active={os.path.normcase(path) for path in self._active},
                pending={os.path.normcase(path) for path in self._unwritten_completions},
            )

        for category, retention in self._cleanup_retention().items():
            category_dir = self.root / category
            try:
                self._check_directory(category_dir)
                with os.scandir(category_dir) as listing:
                    entries = list(listing)
            except FileNotFoundError:
                continue
            except OSError as error:
                _LOGGER.warning(
                    "Temporary-file category unavailable category=%s: %s",
                    category,
                    error,
                )
                continue

            expires_before = cutoff_epoch - retention.total_seconds()
            if not self._sweep_files(entries, leases, expires_before, stopping):
                return
            for entry in entries:
                if stopping is not None and stopping.is_set():
                    return
                if category == "providers" and _PROVIDER_DIRECTORY.fullmatch(entry.name):
                    if os.path.normcase(entry.path) not in leases.active:
                        path = Path(entry.path)
                        with self._path_lock(path):
                            with self._lock:
                                if path in self._active:
                                    continue
                            self._sweep_provider_directory(path, expires_before)
                    continue
                if not _OWNER_PATTERN.fullmatch(entry.name):
                    continue
                self._sweep_owner(
                    Path(entry.path),
                    leases,
                    expires_before,
                    stopping,
                    terminal_owner=category == TERMINAL_TEMPORARY_CATEGORY,
                )

    def _cleanup_retention(self) -> dict[str, timedelta]:
        """Include the retired shell-log folder under its replacement's policy."""
        policies = dict(self._retention)
        if "commands" in policies:
            policies.setdefault("bash", policies["commands"])
        return policies

    def _sweep_provider_directory(self, path: Path, expires_before: float) -> None:
        try:
            status = path.lstat()
            if (
                is_link_status(status)
                or not stat.S_ISDIR(status.st_mode)
                or status.st_mtime >= expires_before
            ):
                return
            marker = path / _PROVIDER_LEASE
            try:
                marker_status = marker.lstat()
            except FileNotFoundError:
                pass  # The process may have died between mkdir and creating its lease.
            else:
                if is_link_status(marker_status) or not stat.S_ISREG(marker_status.st_mode):
                    return
                with marker.open("r+b") as lease:
                    try:
                        acquire_file_lock(lease.fileno())
                    except OSError as error:
                        if error.errno in {errno.EACCES, errno.EAGAIN}:
                            return
                        raise
            remove_tree(path, within=self.root.parent)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            _LOGGER.warning("Temporary Provider directory cleanup failed: %s", error)

    def _sweep_owner(
        self,
        folder: Path,
        leases: _SweepLeases,
        expires_before: float,
        stopping: Event | None,
        *,
        terminal_owner: bool = False,
    ) -> None:
        """Sweep one Session's folder of a category; remove it once empty and expired."""
        try:
            status = folder.stat(follow_symlinks=False)
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                return
            with os.scandir(folder) as listing:
                entries = list(listing)
        except FileNotFoundError:
            return
        except OSError as error:
            _LOGGER.warning("Temporary-file folder unavailable path=%s: %s", folder, error)
            return
        if terminal_owner:
            for entry in entries:
                if stopping is not None and stopping.is_set():
                    return
                if SCOPE_NAME.fullmatch(entry.name):
                    self._sweep_owner(Path(entry.path), leases, expires_before, stopping)
        if not self._sweep_files(
            entries, leases, expires_before, stopping, terminal_owner=terminal_owner
        ):
            return
        try:
            with self._path_lock(folder):
                if folder.stat(follow_symlinks=False).st_mtime < expires_before:
                    # Fails while a file is left, which a create may just have added.
                    folder.rmdir()
        except FileNotFoundError:
            return
        except OSError:
            # Not empty: a later sweep removes it after its last file.
            return

    def _sweep_files(
        self,
        entries: list[os.DirEntry[str]],
        leases: _SweepLeases,
        expires_before: float,
        stopping: Event | None,
        *,
        terminal_owner: bool = False,
    ) -> bool:
        """Remove the expired inactive regular files listed; False once stopping."""
        for entry in entries:
            if stopping is not None and stopping.is_set():
                return False
            key = os.path.normcase(entry.path)
            if key in leases.active:
                continue
            try:
                # Listing data preselects without a per-file system call on
                # Windows (one stat elsewhere); it can lag behind a file
                # still open elsewhere, so a fresh stat confirms each removal.
                if not entry.is_file(follow_symlinks=False):
                    continue
                # Retry pending timestamps while the file is still young.
                # A restart loses the in-memory completion record.
                if (
                    key not in leases.pending
                    and entry.stat(follow_symlinks=False).st_mtime >= expires_before
                ):
                    continue
                candidate = Path(entry.path)
                # A finished file can be reopened after the sweep's initial
                # lease snapshot. Serialize its final check and removal with
                # reopening, which may recreate a file the sweep removed.
                with self._path_lock(candidate):
                    # A creator holds the folder lock until its new filename
                    # has a lease. Release that lock before filesystem I/O.
                    with self._path_lock(candidate.parent), self._lock:
                        if candidate in self._active:
                            continue
                        finished = self._unwritten_completions.get(candidate)
                    current = candidate.stat(follow_symlinks=False)
                    if is_link_status(current) or not stat.S_ISREG(current.st_mode):
                        continue
                    if finished is not None and finished >= expires_before:
                        if current.st_mtime < finished:
                            timestamps = (current.st_atime, finished)
                            if os.utime in os.supports_follow_symlinks:
                                os.utime(candidate, timestamps, follow_symlinks=False)
                            else:
                                # Windows lacks no-follow utime. The regular file
                                # was just checked under the file's lock.
                                os.utime(candidate, timestamps)
                        with self._lock:
                            self._unwritten_completions.pop(candidate, None)
                        continue
                    if current.st_mtime < expires_before:
                        if (
                            terminal_owner
                            and candidate.suffix == SCOPE_SUFFIX
                            and SCOPE_NAME.fullmatch(candidate.stem)
                            and _scope_retains_files(candidate.with_suffix(""))
                        ):
                            continue
                        candidate.unlink()
            except OSError as error:
                _LOGGER.warning(
                    "Temporary-file cleanup failed path=%s: %s",
                    entry.path,
                    error,
                )
        return True

    def _finish(self, lease: TemporaryFileLease) -> None:
        paths = (lease.path, *lease._companions)
        with ExitStack() as files:
            for path in paths:
                files.enter_context(self._path_lock(path))
            if lease._finished:
                return
            lease._finished = True
            for path in paths:
                with self._lock:
                    count = self._active[path]
                    if count > 1:
                        self._active[path] = count - 1
                        continue
                try:
                    self._check_directory(path.parent)
                    self._check_file(path)
                    os.utime(path, None)
                except OSError as error:
                    with self._lock:
                        self._unwritten_completions[path] = time.time()
                    _LOGGER.warning(
                        "Temporary-file completion timestamp failed path=%s: %s", path, error
                    )
                else:
                    with self._lock:
                        self._unwritten_completions.pop(path, None)
                finally:
                    with self._lock:
                        del self._active[path]

    async def _sweep_loop(self) -> None:
        # A cancelled pool call returns only after the started sweep settles, so
        # ``aclose`` never leaves a sweep deleting files behind it.
        conditions = LoggedConditions()
        try:
            while True:
                try:
                    await _SWEEP_WORKERS.run(self._sweep, self._stopping)
                except Exception as error:
                    if conditions.started("sweep", type(error).__name__):
                        _LOGGER.exception("Temporary-file cleanup failed and will retry")
                else:
                    if conditions.ended("sweep"):
                        _LOGGER.info("Temporary-file cleanup recovered")
                await asyncio.sleep(self._sweep_interval_seconds)
        except asyncio.CancelledError:
            return


def _scope_retains_files(directory: Path) -> bool:
    """Keep launch provenance even after a crash drops all in-memory leases."""
    try:
        status = directory.stat(follow_symlinks=False)
        if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
            return False
        with os.scandir(directory) as entries:
            return any(entry.is_file(follow_symlinks=False) for entry in entries)
    except FileNotFoundError:
        return False


__all__ = [
    "SESSION_ARTIFACT_CATEGORIES",
    "TEMPORARY_FILE_RETENTION",
    "TEMPORARY_FILE_SWEEP_INTERVAL_SECONDS",
    "TemporaryFileLease",
    "TemporaryFileManager",
    "artifact_owner",
    "session_artifact_dirs",
    "terminal_log_scope",
]
