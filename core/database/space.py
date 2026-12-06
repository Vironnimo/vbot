"""Offline conversion of a registered database to incremental vacuum."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from core.database._connections import (
    classified_error,
    connect_tracked,
    has_live_connection,
    is_busy_error,
    is_wal_reset_vulnerable,
)
from core.database._runtime import configure_writer
from core.database.database import _declared, _evolve, _require_generation, _verify_identity
from core.database.errors import DatabaseError, DatabaseFormatError, DatabaseUnavailableError
from core.database.marker import operation_lock, read_marker, require_no_maintenance
from core.database.spec import (
    CANONICAL,
    SPACE_COMPACTION_VERSION,
    SPACE_COMPACTION_VERSION_KEY,
    DatabaseSpec,
    canonical_data_dir,
)
from core.utils.file_status import is_file_strict, is_link_status, stat_or_none
from core.utils.logging import get_logger

_LOGGER = get_logger("database.space")
_COMPACTION_PENDING_KEY = "space_compaction_pending"


@dataclass(frozen=True, slots=True)
class DatabaseCompaction:
    compacted: bool
    converted: bool
    bytes_before: int
    bytes_after: int


class CompactionSpaceError(DatabaseUnavailableError):
    """The safe headroom for database compaction is unavailable."""


class CompactionUnregisteredError(DatabaseFormatError):
    """Compaction cannot change a database before canonical open registers it."""


def compact_database(
    spec: DatabaseSpec,
    *,
    prepare: Callable[[sqlite3.Connection], Iterator[int]] | None = None,
    admit: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> DatabaseCompaction:
    """Compact an offline canonical member and enable incremental vacuum.

    The server-admission and data-store operation locks exclude startup and
    snapshot/restore. SQLite's exclusive lock also excludes an independent
    SQLite connection and stays held from identity check through the rebuild.
    SQLite journals the rebuild in place, keeping the file and restore identity.
    The owner's ``prepare`` yields a changed-row count after each unpublished
    batch. Every batch must preserve logical data on its own and leave no
    active cursors. The kernel commits each changed batch together with a
    pending marker, then clears the marker once the physical rebuild succeeds.
    """
    from core.database.recovery import pending_restore
    from core.utils.server_control import offline_data_change

    if spec.profile != CANONICAL or not spec.incremental_vacuum:
        raise ValueError(f"{spec.name} does not support incremental vacuum")
    if is_link_status(spec.path.lstat()):
        raise DatabaseFormatError(f"{spec.name}: database path is a link: {spec.path}")
    data_dir = canonical_data_dir(spec)
    with offline_data_change(data_dir), operation_lock(data_dir):
        require_no_maintenance(data_dir)
        marker = read_marker(data_dir)
        if marker is None:
            raise DatabaseFormatError(f"{spec.name} is absent from the data-store marker")
        entry = marker.databases.get(spec.name)
        if entry is None:
            raise CompactionUnregisteredError(f"{spec.name} is absent from the data-store marker")
        _require_generation(spec, entry, data_dir)
        if pending_restore(data_dir, spec.name) or has_live_connection(spec.path):
            raise DatabaseUnavailableError(f"{spec.name} is open or has a pending restore")
        _require_regular_files(spec.path)
        try:
            with contextlib.closing(
                connect_tracked(spec.path, existing=True, isolation_level=None, timeout=0)
            ) as connection:
                configure_writer(connection, spec.connection_setup)
                if cancelled is not None:
                    connection.set_progress_handler(lambda: int(cancelled()), 10_000)
                connection.execute("PRAGMA locking_mode=EXCLUSIVE")
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN EXCLUSIVE")
                _verify_identity(connection, spec, entry.database_id, data_dir)
                if admit is not None:
                    admit(entry.database_id)
                # The connection retains its exclusive lock after COMMIT.
                connection.execute("COMMIT")
                _evolve(
                    connection,
                    spec,
                    _declared(spec),
                    preflight=lambda: _require_disk_space(
                        connection, spec.path, _database_bytes(connection)
                    ),
                )
                result = _compact_locked(
                    connection, spec, entry.database_id, data_dir, prepare, cancelled
                )
        except sqlite3.Error as exc:
            if is_busy_error(exc):
                raise DatabaseUnavailableError(
                    f"{spec.path.name} is busy. Close other database connections and retry."
                ) from exc
            message = f"{spec.name}: SQLite could not compact the database ({exc})"
            raise (classified_error(exc, message) or DatabaseError(message)) from exc
    if result.compacted:
        _LOGGER.info(
            "Compacted database (database=%s bytes_before=%s bytes_after=%s)",
            spec.name,
            result.bytes_before,
            result.bytes_after,
        )
    return result


def compaction_pending(connection: sqlite3.Connection) -> bool:
    """Whether an offline maintenance batch committed before its final rebuild."""
    return (
        connection.execute(
            "SELECT 1 FROM kernel_meta WHERE key = ?", (_COMPACTION_PENDING_KEY,)
        ).fetchone()
        is not None
    )


def compaction_needed(connection: sqlite3.Connection) -> bool:
    """Cheaply tell whether an update still owes this database its one-time compaction."""
    if int(connection.execute("PRAGMA auto_vacuum").fetchone()[0]) != 2:
        return True
    row = connection.execute(
        "SELECT value FROM kernel_meta WHERE key = ?", (SPACE_COMPACTION_VERSION_KEY,)
    ).fetchone()
    return row is None or row[0] != SPACE_COMPACTION_VERSION or compaction_pending(connection)


def compaction_needed_on_disk(path: Path, check: Callable[[sqlite3.Connection], bool]) -> bool:
    """Inspect an existing database's maintenance state without evolving it."""
    if not is_file_strict(path):
        return False
    with contextlib.closing(connect_tracked(path, readonly=True, timeout=0)) as connection:
        connection.execute("BEGIN")
        return check(connection)


def _record_completed_compaction(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO kernel_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE value != excluded.value",
        (SPACE_COMPACTION_VERSION_KEY, SPACE_COMPACTION_VERSION),
    )
    connection.execute("DELETE FROM kernel_meta WHERE key = ?", (_COMPACTION_PENDING_KEY,))


def _compact_locked(
    connection: sqlite3.Connection,
    spec: DatabaseSpec,
    database_id: str,
    data_dir: Path,
    prepare: Callable[[sqlite3.Connection], Iterator[int]] | None,
    cancelled: Callable[[], bool] | None,
) -> DatabaseCompaction:
    connection.execute("BEGIN EXCLUSIVE")
    mode = int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
    size = _database_bytes(connection)
    before = max(size, spec.path.stat().st_size)
    free = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    needs_rebuild = mode != 2 or compaction_pending(connection) or free > 0 or before > size
    if needs_rebuild:
        _require_disk_space(connection, spec.path, before)
    if prepare is not None:
        for changed in prepare(connection):
            if cancelled is not None and cancelled():
                raise DatabaseUnavailableError("Database compaction was interrupted")
            if not changed:
                continue
            if not needs_rebuild:
                _require_disk_space(connection, spec.path, before)
                needs_rebuild = True
            connection.execute(
                "INSERT OR IGNORE INTO kernel_meta(key, value) VALUES (?, '1')",
                (_COMPACTION_PENDING_KEY,),
            )
            connection.execute("COMMIT")
            connection.execute("BEGIN EXCLUSIVE")
    if not needs_rebuild:
        _record_completed_compaction(connection)
        connection.execute("COMMIT")
        return DatabaseCompaction(False, False, before, before)
    connection.execute("COMMIT")
    _truncate_wal(connection)
    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
    _vacuum(connection)
    _truncate_wal(connection)
    _verify_identity(connection, spec, database_id, data_dir)
    if int(connection.execute("PRAGMA auto_vacuum").fetchone()[0]) != 2:
        raise DatabaseUnavailableError(f"{spec.name}: incremental vacuum is unavailable")
    connection.execute("BEGIN EXCLUSIVE")
    _record_completed_compaction(connection)
    connection.execute("COMMIT")
    _truncate_wal(connection)
    return DatabaseCompaction(True, mode != 2, before, spec.path.stat().st_size)


def _vacuum(connection: sqlite3.Connection) -> None:
    connection.execute("VACUUM")


def _truncate_wal(connection: sqlite3.Connection) -> None:
    busy, _frames, _copied = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise DatabaseUnavailableError("Could not finish the database WAL checkpoint")


def passive_checkpoint(path: Path) -> bool:
    """Try to catch up a WAL without borrowing its domain writer's connection."""
    if is_wal_reset_vulnerable(sqlite3.sqlite_version_info):
        raise DatabaseUnavailableError("Concurrent checkpoints require a corrected SQLite build")
    try:
        with contextlib.closing(
            connect_tracked(path, existing=True, isolation_level=None, timeout=0)
        ) as connection:
            busy, frames, copied = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            return not busy and int(frames) == int(copied)
    except sqlite3.Error as exc:
        message = f"Could not checkpoint {path.name} ({exc})"
        raise (classified_error(exc, message) or DatabaseUnavailableError(message)) from exc


def _database_bytes(connection: sqlite3.Connection) -> int:
    pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
    page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
    return pages * page_size


def _sqlite_temp_directory(connection: sqlite3.Connection) -> Path:
    setting = connection.execute("PRAGMA temp_store_directory").fetchone()
    if sys.platform == "win32":
        return Path(setting[0] if setting else tempfile.gettempdir())
    # SQLite's Unix VFS takes the first writable, searchable directory in this order.
    for candidate in (
        setting[0] if setting else None,
        os.environ.get("SQLITE_TMPDIR"),
        os.environ.get("TMPDIR"),
        "/var/tmp",
        "/usr/tmp",
        "/tmp",
        ".",
    ):
        if candidate and Path(candidate).is_dir() and os.access(candidate, os.W_OK | os.X_OK):
            return Path(candidate)
    raise CompactionSpaceError("SQLite has no writable temporary directory for compaction")


def _require_disk_space(connection: sqlite3.Connection, path: Path, size: int) -> None:
    # SQLite's VACUUM may need both a full temporary database and a journal.
    # Account for the original file if an existing WAL has yet to shrink it.
    size = max(size, path.stat().st_size)
    for directory, required in (
        (path.parent, 2 * size),
        (_sqlite_temp_directory(connection), size),
    ):
        free = shutil.disk_usage(directory).free
        if free < required:
            raise CompactionSpaceError(
                f"Compaction needs {required:,} free bytes on {directory} "
                f"and only {free:,} are available"
            )


def _require_regular_files(path: Path) -> None:
    sidecars = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    for file in (path, *sidecars):
        status = stat_or_none(file, follow_symlinks=False)
        if status is None and file != path:
            continue
        if status is None or is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise DatabaseFormatError(f"Database file is missing or is not a regular file: {file}")
