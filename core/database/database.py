"""Open, evolve and serve one vBot SQLite database.

``open_database`` applies the spec's profile:

- **canonical**: the data directory's marker must authorize the database; a
  listed database that is missing or corrupt is restored from the newest
  verified data snapshot containing it; an unlisted one is created (or an
  existing unlisted file adopted after verification) and registered.
- **disposable**: a projection version mismatch, a foreign or newer file, or
  corruption discards the file with its sidecars and rebuilds it empty. Busy or
  locked is unavailable and never grounds to discard.

Every open checks identity and format generation before the journal policy may
touch the file, refuses unknown ``breaks_older`` migrations, applies the
additive reconcile and pending migrations in one ``BEGIN IMMEDIATE``
transaction, runs the owner's ``after_open`` hook and probes every declared
table and view.

Only classified SQLite corruption and identity failures are
``DatabaseCorruptError``, the one class a canonical open answers with automatic
restore. A schema the reconcile cannot express, a declared change the existing
rows reject, or an unreadable declared relation is
``DatabaseSchemaMismatchError``; a failing migration or ``after_open`` check is
``DatabaseFormatError``. Both leave the file where it is.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from core.database._connections import (
    classified_error,
    has_live_connection,
    remove_database_files,
)
from core.database._runtime import WRITE_PATIENCE_S, ConnectionRuntime, Synchronous
from core.database._schema import (
    KERNEL_SCHEMA_SQL,
    DeclaredSchema,
    declared_schema,
    quote_identifier,
    schema_changes,
)
from core.database._staging import creation_staging_path
from core.database.errors import (
    DatabaseConversionRequiredError,
    DatabaseCorruptError,
    DatabaseError,
    DatabaseFormatError,
    DatabaseSchemaMismatchError,
    DatabaseUnavailableError,
)
from core.database.marker import (
    MarkerEntry,
    missing_marker_error,
    new_database_id,
    operation_lock,
    read_marker,
    register_database,
    require_no_maintenance,
    valid_database_id,
)
from core.database.snapshot_barrier import member_change
from core.database.spec import (
    CANONICAL,
    DISPOSABLE,
    HELD_CAPTURE,
    SPACE_COMPACTION_VERSION,
    SPACE_COMPACTION_VERSION_KEY,
    DatabaseHealth,
    DatabaseSpec,
    canonical_data_dir,
)
from core.performance.performance import measure
from core.utils.file_status import exists_strict
from core.utils.timestamps import utc_now_timestamp
from core.utils.version import detect_vbot_version
from core.utils.workers import BoundedWorkerPool, worker_call_name

_LOGGER = logging.getLogger("vbot.database")

IO_WORKERS = 8
#: Test seam: the SQLite ``synchronous`` level with which the kernel opens every
#: database instead of its profile's (canonical ``FULL``, disposable
#: ``NORMAL``). ``None`` in production; ``tests/conftest.py`` sets ``OFF``.
SYNCHRONOUS_OVERRIDE: Synchronous | None = None


class DatabaseWorkers:
    """Keep reads and general work off the one transaction writer's thread."""

    def __init__(self, spec: DatabaseSpec) -> None:
        self._name = spec.name
        self.general = BoundedWorkerPool(name=f"db-{spec.name}", max_workers=IO_WORKERS)
        self._writer = BoundedWorkerPool(name=f"db-{spec.name}-writer", max_workers=1)
        self._lock = threading.Lock()
        self._writes: deque[Future[None]] = deque()

    async def write[T](self, operation: Callable[[float], T], *, patience_s: float) -> T:
        # One FIFO across all calling loops, just like the one physical writer.
        # Waiting jobs can leave without submitting anything to the executor.
        deadline = time.monotonic() + patience_s
        turn: Future[None] = Future()
        with self._lock:
            self._writes.append(turn)
            if len(self._writes) == 1:
                turn.set_result(None)
        try:
            if not turn.done():
                with measure(f"sqlite.{self._name}.writer_queue", track="sqlite"):
                    ready = asyncio.wrap_future(turn)
                    done, _ = await asyncio.wait(
                        (ready,), timeout=max(0, deadline - time.monotonic())
                    )
                    if not done:
                        raise DatabaseUnavailableError(
                            f"{self._name} writer admission stayed busy for {patience_s:g}s"
                        )
            return await self._writer.run(operation, max(0.0, deadline - time.monotonic()))
        finally:
            with self._lock:
                was_first = self._writes[0] is turn
                self._writes.remove(turn)
                if was_first and self._writes:
                    self._writes[0].set_result(None)

    def close(self) -> None:
        self.general.shutdown(wait=False)
        self._writer.shutdown(wait=False)


class _ProjectionMismatchError(Exception):
    """A disposable database was built for another projection version; rebuild it."""

    def __init__(self, found: str, expected: int) -> None:
        super().__init__(f"projection version {found} is not {expected}")
        self.found = found
        self.expected = expected


class Database:
    """One open database with serialized writes and pooled reads.

    ``read()`` and ``write()`` block the calling thread; ``read_async``,
    ``write_async`` and ``run_async`` run blocking work on this database's
    workers. The serialized writer has a dedicated thread. A
    disposable database's :class:`~core.database.disposable.DisposableDatabase`
    lends its workers to every handle it opens, so they outlive rebuilds. A
    handle shuts down only workers it created.
    """

    def __init__(
        self,
        spec: DatabaseSpec,
        runtime: ConnectionRuntime,
        *,
        database_id: str,
        data_dir: Path | None,
        workers: DatabaseWorkers | None = None,
        restore_id: str | None = None,
    ) -> None:
        self.spec = spec
        self._runtime = runtime
        self._database_id = database_id
        self._data_dir = data_dir
        self._restore_id = restore_id
        self._owns_workers = workers is None
        self._workers = DatabaseWorkers(spec) if workers is None else workers
        self._writer_job = threading.local()
        self._held = spec.snapshot_capture == HELD_CAPTURE

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def path(self) -> Path:
        return self.spec.path

    @property
    def database_id(self) -> str:
        return self._database_id

    @property
    def data_dir(self) -> Path | None:
        """The data directory of a marker-registered canonical database."""
        return self._data_dir

    @property
    def restore_id(self) -> str | None:
        """The latest restore recorded for this database when it opened, or ``None``.

        A data snapshot restore keeps ``database_id`` but brings back older
        content. This id (the database's recovery incident id) changes whenever
        a restore began replacing the file and stays the same across ordinary
        reopens, so a projection that keys its cursor on both identities
        continues incrementally after a restart and rebuilds after a restore.
        Offline and disposable databases have none.
        """
        return self._restore_id

    @property
    def writer(self) -> sqlite3.Connection:
        """The serialized writer connection, for diagnostics and tests only."""
        return self._runtime.writer

    def read(
        self, *, admission_patience_s: float = 0.0
    ) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """One consistent read. By default contention fails immediately.

        Workers can wait for a free connection before the transaction starts.
        Only ``read_async`` retries the complete read callback.
        """
        return self._runtime.read_ctx(admission_patience_s=admission_patience_s)

    def read_with_attachment(
        self, name: str, path: Path
    ) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """One pooled read transaction with a read-only database attached.

        A caller comparing independent WAL databases must read a consistency
        token from each before relying on data from both. The attachment lives
        only for this reader checkout and is never visible to a writer.
        """
        return self._runtime.read_ctx(attachment=(name, path))

    def write[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        patience_s: float = WRITE_PATIENCE_S,
        transaction_finished: Callable[[bool], None] | None = None,
    ) -> Result:
        """Run ``operation`` in one ``BEGIN IMMEDIATE`` transaction with busy retry.

        A write to a held database of a data directory first passes the data
        snapshot freeze (``core.database.snapshot_barrier``), so it may wait
        while a snapshot copies the data: call it off the Event Loop.
        ``transaction_finished`` publishes in-process state after each committed
        or rolled back attempt, while the writer is still serialized.
        """
        if (deadline := getattr(self._writer_job, "deadline", None)) is not None:
            patience_s = min(patience_s, max(0.0, deadline - time.monotonic()))
        if self._data_dir is None:
            return self._runtime.execute_write(  # type: ignore[no-any-return]
                operation, patience_s=patience_s, transaction_finished=transaction_finished
            )
        with member_change(self._data_dir, held=self._held):
            return self._runtime.execute_write(  # type: ignore[no-any-return]
                operation, patience_s=patience_s, transaction_finished=transaction_finished
            )

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking work that uses this database on its bounded worker pool.

        A closed database raises :class:`DatabaseUnavailableError`, including when
        ``close()`` shut the pool down while this call waited for admission.
        """
        if self.is_closed():
            raise DatabaseUnavailableError(f"{self.name} is closed")
        try:
            return await self._workers.general.run(function, *arguments, **keyword_arguments)
        except RuntimeError as exc:
            if self.is_closed():
                raise DatabaseUnavailableError(f"{self.name} is closed") from exc
            raise

    async def read_async[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        patience_s: float = WRITE_PATIENCE_S,
    ) -> Result:
        """Run a side-effect-free read callback with bounded contention retry."""
        return await self.run_async(self._runtime.execute_read, operation, patience_s=patience_s)

    async def write_async[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        patience_s: float = WRITE_PATIENCE_S,
    ) -> Result:
        def write() -> Result:
            return self.write(operation, patience_s=patience_s)

        write.__qualname__ = worker_call_name(operation)
        return await self.run_writer_async(write, patience_s=patience_s)

    async def run_writer_async[Result](
        self,
        function: Callable[..., Result],
        *arguments: Any,
        patience_s: float = WRITE_PATIENCE_S,
        **keyword_arguments: Any,
    ) -> Result:
        """Admit an owner's synchronous write procedure to the same FIFO as write_async.

        The procedure opens its own transaction(s) via write(), retaining any
        domain-specific retry and commit hooks within the remaining budget.
        """
        if self.is_closed():
            raise DatabaseUnavailableError(f"{self.name} is closed")

        def admitted(remaining: float) -> Result:
            self._writer_job.deadline = time.monotonic() + remaining
            try:
                return function(*arguments, **keyword_arguments)
            finally:
                del self._writer_job.deadline

        # The writer pool's measurements name the procedure, not this wrapper.
        admitted.__qualname__ = worker_call_name(function)
        try:
            return await self._workers.write(admitted, patience_s=patience_s)
        except RuntimeError as exc:
            if self.is_closed():
                raise DatabaseUnavailableError(f"{self.name} is closed") from exc
            raise

    def backup(self, destination: Path, *, cancelled: Callable[[], bool] | None = None) -> bool:
        """Write one consistent standalone copy; ``False`` when ``cancelled`` stopped it.

        The copy is not synced to disk; the caller makes it durable.
        """
        return self._runtime.backup(destination, cancelled=cancelled)

    def checkpoint(self) -> None:
        self._runtime.checkpoint()

    def verify_read_write(self) -> None:
        """Exercise the read/write path without changing persistent rows."""

        def verify(connection: sqlite3.Connection) -> None:
            connection.execute("CREATE TEMP TABLE kernel_verify(value INTEGER NOT NULL)")
            try:
                connection.execute("INSERT INTO kernel_verify(value) VALUES (1)")
                row = connection.execute("SELECT value FROM kernel_verify").fetchone()
                if row is None or int(row[0]) != 1:
                    raise DatabaseUnavailableError(f"{self.name}: read/write verification failed")
            finally:
                connection.execute("DROP TABLE IF EXISTS temp.kernel_verify")

        self.write(verify)

    def health(self) -> DatabaseHealth:
        """The owner's health report; a failing check reports degraded."""
        if self.spec.health is None:
            return DatabaseHealth("healthy")
        try:
            with self.read() as connection:
                return self.spec.health(connection)
        except Exception as exc:
            return DatabaseHealth("degraded", f"health check failed: {exc}")

    def wal_active(self) -> bool:
        return self._runtime.wal_active()

    def reader_stats(self) -> tuple[int, int]:
        return self._runtime.reader_stats()

    def live_connection_count(self) -> int:
        return self._runtime.live_connection_count()

    def is_closed(self) -> bool:
        return self._runtime.is_closed()

    def close(self) -> None:
        """Stop admission and close idle connections; active readers close on return."""
        self._runtime.close()
        if self._owns_workers:
            self._workers.close()


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------


def open_database(spec: DatabaseSpec) -> Database:
    """Open ``spec`` under its profile's rules; see the module docstring."""
    if spec.profile == CANONICAL:
        return _open_canonical(spec)
    return _open_disposable(spec)


def open_offline_database(spec: DatabaseSpec) -> Database:
    """Create or open a canonical database outside the marker checks.

    For converters, staging directories and snapshot copies: the file may sit
    anywhere, no marker or maintenance guard is consulted, nothing is registered
    and nothing is restored. The kernel checks, reconcile and migrations still
    apply.
    """
    if spec.profile != CANONICAL:
        raise ValueError("offline opening is for canonical databases")
    if not _has_content(spec.path):
        _create_database_file(spec)
    return _open_existing(spec, expected_database_id=None, data_dir=None)


def _open_canonical(spec: DatabaseSpec) -> Database:
    from core.database.recovery import auto_restore_if_needed, latest_restore_id, pending_restore

    data_dir = canonical_data_dir(spec)
    require_no_maintenance(data_dir)
    marker = read_marker(data_dir)
    if marker is None:
        raise missing_marker_error(data_dir)
    entry = marker.databases.get(spec.name)
    if entry is None:
        return _bootstrap_canonical(spec, data_dir)
    _require_generation(spec, entry, data_dir)
    if pending_restore(data_dir, spec.name):
        auto_restore_if_needed(data_dir, spec, entry.database_id)
    try:
        present = exists_strict(spec.path)
    except OSError as exc:
        # Unknown is not missing: restoring over it could discard newer data.
        raise DatabaseUnavailableError(f"database file is unavailable: {spec.path}") from exc
    if not present and not auto_restore_if_needed(data_dir, spec, entry.database_id):
        raise DatabaseUnavailableError(
            f"the {spec.name} database is missing although the data store lists it: "
            f"{spec.path}; no verified data snapshot could restore it"
        )
    # Read before the guarded open: malformed incident evidence is never grounds
    # to restore the database itself.
    restore_id = latest_restore_id(data_dir, spec.name)
    try:
        return _open_existing(
            spec, expected_database_id=entry.database_id, data_dir=data_dir, restore_id=restore_id
        )
    except DatabaseCorruptError, OSError:
        # Only corruption, identity failures and unreadable files may be
        # restored; a format or schema mismatch is never grounds to replace data.
        if auto_restore_if_needed(data_dir, spec, entry.database_id):
            return _open_existing(
                spec,
                expected_database_id=entry.database_id,
                data_dir=data_dir,
                restore_id=latest_restore_id(data_dir, spec.name),
            )
        raise


def _require_generation(spec: DatabaseSpec, entry: MarkerEntry, data_dir: Path) -> None:
    if entry.format_generation > spec.format_generation:
        raise DatabaseFormatError(
            f"the {spec.name} database is format generation {entry.format_generation}, "
            f"newer than this vBot supports ({spec.format_generation})"
        )
    if entry.format_generation != spec.format_generation:
        raise DatabaseConversionRequiredError(
            f"the {spec.name} database is format generation {entry.format_generation}; "
            f"this vBot needs generation {spec.format_generation}",
            data_dir=data_dir,
            database=spec.name,
        )


def _bootstrap_canonical(spec: DatabaseSpec, data_dir: Path) -> Database:
    """Create or adopt an unlisted canonical database, then register it."""
    from core.database.recovery import latest_restore_id

    # A restore recorded under this name before (an unregistered and recreated
    # Extension database) keeps its id, so later reopens report the same one.
    restore_id = latest_restore_id(data_dir, spec.name)
    with operation_lock(data_dir):
        require_no_maintenance(data_dir)
        marker = read_marker(data_dir)
        if marker is None:
            raise missing_marker_error(data_dir)
        listed = spec.name in marker.databases
        created = False
        if not listed and not _has_content(spec.path):
            _create_database_file(spec)
            created = True
    if listed:
        # Another opener registered it while this one waited for the lock.
        return _open_canonical(spec)
    database = _open_existing(
        spec, expected_database_id=None, data_dir=data_dir, restore_id=restore_id
    )
    try:
        register_database(
            data_dir,
            spec.name,
            MarkerEntry(database.database_id, spec.format_generation),
        )
    except BaseException:
        database.close()
        raise
    if not created:
        _LOGGER.warning(
            "Registered existing unlisted database after verification (database=%s path=%s)",
            spec.name,
            spec.path,
        )
    return database


def _open_disposable(spec: DatabaseSpec, *, workers: DatabaseWorkers | None = None) -> Database:
    for attempt in range(2):
        if not _has_content(spec.path):
            _discard(spec)
            _create_database_file(spec)
        try:
            return _open_existing(spec, expected_database_id=None, data_dir=None, workers=workers)
        except DatabaseUnavailableError:
            raise
        except (DatabaseError, _ProjectionMismatchError, sqlite3.DatabaseError, OSError) as exc:
            if attempt:
                if isinstance(exc, DatabaseError):
                    raise
                raise DatabaseCorruptError(f"{spec.name}: rebuilt projection is unusable") from exc
            _discard(spec)
            if isinstance(exc, _ProjectionMismatchError):
                # The designed upgrade path, not damage: the new projection
                # version is rebuilt from its canonical sources.
                _LOGGER.info(
                    "Discarded projection for a new version (database=%s from=%s to=%s)",
                    spec.name,
                    exc.found,
                    exc.expected,
                )
            else:
                _LOGGER.warning(
                    "Discarded unusable projection (database=%s path=%s): %s",
                    spec.name,
                    spec.path,
                    exc,
                )
    raise AssertionError("unreachable")


def _discard(spec: DatabaseSpec) -> None:
    """Delete a disposable database with its sidecars, never under a live connection."""
    if has_live_connection(spec.path):
        raise DatabaseUnavailableError(
            f"{spec.name}: the projection is still open in this process and cannot be rebuilt"
        )
    remove_database_files(spec.path)
    try:
        remaining = any(
            exists_strict(f"{spec.path}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")
        )
    except OSError:
        remaining = True
    if remaining:
        raise DatabaseUnavailableError(f"{spec.name}: the projection files cannot be removed")


def _has_content(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise DatabaseUnavailableError(f"database file is unavailable: {path}") from exc


def _declared(spec: DatabaseSpec) -> DeclaredSchema:
    declared = declared_schema(KERNEL_SCHEMA_SQL + spec.schema_sql)
    retired = set(spec.retired_indexes).intersection(declared.object_text)
    if retired:
        raise ValueError(f"{spec.name}: retired indexes are still declared: {sorted(retired)}")
    return declared


def _create_database_file(spec: DatabaseSpec) -> None:
    """Build a complete new database beside ``spec.path`` and publish it atomically.

    The file at the final path is either absent or complete: identity, schema,
    and every declared migration recorded as applied.
    """
    declared = _declared(spec)
    path = spec.path
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = creation_staging_path(path)
    now = utc_now_timestamp()
    version = detect_vbot_version()
    meta = {
        "database_id": new_database_id(),
        "database_name": spec.name,
        "format_generation": str(spec.format_generation),
        "created_at": now,
        "created_by_version": version,
    }
    if spec.projection_version is not None:
        meta["projection_version"] = str(spec.projection_version)
    if spec.incremental_vacuum:
        meta[SPACE_COMPACTION_VERSION_KEY] = SPACE_COMPACTION_VERSION
    try:
        connection = sqlite3.connect(temporary, isolation_level=None)
        try:
            # The file is fsynced once below before it is published under its name;
            # a crash before that leaves only an unpublished temporary file.
            connection.execute("PRAGMA synchronous=OFF")
            if spec.incremental_vacuum:
                connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("BEGIN IMMEDIATE")
            for _kind, _name, sql in declared.objects:
                connection.execute(sql)
            connection.executemany(
                "INSERT INTO kernel_meta(key, value) VALUES (?, ?)", sorted(meta.items())
            )
            connection.executemany(
                "INSERT INTO kernel_migrations(name, applied_at, applied_by_version, breaks_older) "
                "VALUES (?, ?, ?, ?)",
                [
                    (migration.name, now, version, int(migration.breaks_older))
                    for migration in spec.migrations
                ],
            )
            connection.execute(f"PRAGMA application_id = {int(spec.application_id)}")
            connection.execute(f"PRAGMA user_version = {int(spec.format_generation)}")
            connection.execute("COMMIT")
        finally:
            connection.close()
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except sqlite3.Error as exc:
        remove_database_files(temporary)
        translated = classified_error(exc, f"{spec.name}: the new database cannot be created")
        raise (translated or DatabaseUnavailableError(f"{spec.name}: creation failed")) from exc
    except OSError as exc:
        remove_database_files(temporary)
        raise DatabaseUnavailableError(f"{spec.name}: the new database cannot be created") from exc
    except BaseException:
        remove_database_files(temporary)
        raise


def _fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open_existing(
    spec: DatabaseSpec,
    *,
    expected_database_id: str | None,
    data_dir: Path | None,
    workers: DatabaseWorkers | None = None,
    restore_id: str | None = None,
) -> Database:
    runtime = ConnectionRuntime(
        spec.path,
        name=spec.name,
        synchronous=SYNCHRONOUS_OVERRIDE or ("FULL" if spec.profile == CANONICAL else "NORMAL"),
        application_id=spec.application_id,
        format_generation=spec.format_generation,
        connection_setup=spec.connection_setup,
    )
    identity: dict[str, str] = {}

    def verify(connection: sqlite3.Connection) -> None:
        identity.update(_verify_identity(connection, spec, expected_database_id, data_dir))

    try:
        change = (
            contextlib.nullcontext()
            if data_dir is None
            else member_change(data_dir, held=spec.snapshot_capture == HELD_CAPTURE)
        )
        with change:
            writer = runtime.open_writer(verify)
            declared = _declared(spec)
            try:
                _evolve(writer, spec, declared)
                if spec.after_open is not None:
                    try:
                        spec.after_open(writer)
                    except DatabaseError, sqlite3.Error:
                        raise
                    except Exception as exc:
                        raise DatabaseFormatError(
                            f"the {spec.name} database failed its open check: {exc}"
                        ) from exc
                _probe_structure(writer, spec, declared)
            except sqlite3.Error as exc:
                # Evolve and the probe classify their own statements; what remains
                # unclassified here is the owner's after_open check failing on an
                # intact file, which is never grounds to restore.
                translated = classified_error(exc, f"{spec.name}: the database cannot be opened")
                if translated is None and isinstance(exc, sqlite3.DatabaseError):
                    translated = DatabaseFormatError(
                        f"the {spec.name} database failed its open check: {exc}"
                    )
                if translated is None:
                    raise
                raise translated from exc
    except BaseException:
        runtime.close()
        raise
    return Database(
        spec,
        runtime,
        database_id=identity["database_id"],
        data_dir=data_dir,
        workers=workers,
        restore_id=restore_id,
    )


def _verify_identity(
    connection: sqlite3.Connection,
    spec: DatabaseSpec,
    expected_database_id: str | None,
    data_dir: Path | None,
) -> dict[str, str]:
    """Check identity, generation, projection version and the ledger, read-only."""
    application_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
    generation = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if application_id != spec.application_id:
        raise DatabaseCorruptError(f"{spec.path} is not a vBot {spec.name} database")
    if generation > spec.format_generation:
        raise DatabaseFormatError(
            f"{spec.path} is format generation {generation}, newer than this vBot supports "
            f"({spec.format_generation})"
        )
    if generation != spec.format_generation:
        problem = (
            f"{spec.path} is format generation {generation}; this vBot needs generation "
            f"{spec.format_generation}"
        )
        if spec.profile == CANONICAL:
            raise DatabaseConversionRequiredError(problem, data_dir=data_dir, database=spec.name)
        raise DatabaseFormatError(problem)
    try:
        rows = connection.execute("SELECT key, value FROM kernel_meta").fetchall()
        ledger = connection.execute("SELECT name, breaks_older FROM kernel_migrations").fetchall()
    except sqlite3.OperationalError as exc:
        if classified_error(exc, "") is not None:
            raise
        raise DatabaseCorruptError(f"{spec.path} has no kernel identity") from exc
    identity = {str(key): str(value) for key, value in rows}
    if identity.get("database_name") != spec.name:
        raise DatabaseCorruptError(
            f"{spec.path} records database {identity.get('database_name')!r}, not {spec.name}"
        )
    if identity.get("format_generation") != str(generation):
        raise DatabaseCorruptError(f"{spec.path} records an inconsistent format generation")
    database_id = identity.get("database_id")
    if not valid_database_id(database_id):
        raise DatabaseCorruptError(f"{spec.path} has an invalid database identity")
    if expected_database_id is not None and database_id != expected_database_id:
        raise DatabaseCorruptError(f"{spec.path} identity does not match the data-store marker")
    if spec.profile == DISPOSABLE:
        projection_version = identity.get("projection_version")
        if projection_version is None:
            raise DatabaseCorruptError(f"{spec.path} has no projection version")
        if spec.projection_version is not None and projection_version != str(
            spec.projection_version
        ):
            raise _ProjectionMismatchError(projection_version, spec.projection_version)
    _refuse_unknown_breaking_migrations(spec, ledger)
    return identity


def _refuse_unknown_breaking_migrations(spec: DatabaseSpec, ledger: list[Any]) -> None:
    declared = {migration.name for migration in spec.migrations}
    breaking = sorted(
        str(name) for name, breaks_older in ledger if str(name) not in declared and breaks_older
    )
    if breaking:
        raise DatabaseFormatError(
            f"the {spec.name} database was changed by a newer vBot in a way this version "
            f"cannot read (migration {', '.join(breaking)}); update vBot or restore the "
            "data snapshot taken before that update"
        )


def _evolve(
    writer: sqlite3.Connection,
    spec: DatabaseSpec,
    declared: DeclaredSchema,
    *,
    preflight: Callable[[], None] | None = None,
) -> None:
    """Apply the additive reconcile, retired-index drops and pending migrations atomically.

    A planned statement the existing rows reject raises
    ``DatabaseSchemaMismatchError`` and a failing migration ``DatabaseFormatError``;
    either rolls back every change. Classified corruption and unavailability
    propagate as SQLite errors for the caller to classify.

    A physical maintenance command can check its capacity before any write and
    again before publishing the expanded schema and migration ledger.
    """
    planned = schema_changes(
        writer, declared, database=spec.name, retired_indexes=spec.retired_indexes
    )
    recorded = _recorded_migrations(writer)
    if not planned and all(migration.name in recorded for migration in spec.migrations):
        return
    writer.execute("BEGIN IMMEDIATE")
    try:
        if preflight is not None:
            preflight()
        planned = schema_changes(
            writer, declared, database=spec.name, retired_indexes=spec.retired_indexes
        )
        for change in planned:
            try:
                writer.execute(change.statement)
            except sqlite3.DatabaseError as exc:
                if classified_error(exc, "") is not None:
                    raise
                raise DatabaseSchemaMismatchError(
                    spec.name,
                    change.object_name,
                    f"cannot be {change.action} over the existing rows ({exc})",
                ) from exc
        ledger = writer.execute("SELECT name, breaks_older FROM kernel_migrations").fetchall()
        _refuse_unknown_breaking_migrations(spec, ledger)
        recorded = {str(row[0]) for row in ledger}
        pending = [migration for migration in spec.migrations if migration.name not in recorded]
        now = utc_now_timestamp()
        version = detect_vbot_version() if pending else ""
        for migration in pending:
            if migration.apply is not None:
                try:
                    migration.apply(writer)
                except DatabaseError:
                    raise
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and classified_error(exc, "") is not None:
                        raise
                    raise DatabaseFormatError(
                        f"the {spec.name} database migration {migration.name} failed: {exc}; "
                        "nothing was changed"
                    ) from exc
            writer.execute(
                "INSERT INTO kernel_migrations(name, applied_at, applied_by_version, breaks_older) "
                "VALUES (?, ?, ?, ?)",
                (migration.name, now, version, int(migration.breaks_older)),
            )
        if preflight is not None:
            preflight()
        writer.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(BaseException):
            if writer.in_transaction:
                writer.execute("ROLLBACK")
        raise
    if planned or pending:
        _LOGGER.info(
            "Evolved database schema (database=%s path=%s changes=%s)",
            spec.name,
            spec.path,
            ", ".join(
                [change.description for change in planned]
                + [f"applied migration {migration.name}" for migration in pending]
            ),
        )


def _recorded_migrations(connection: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in connection.execute("SELECT name FROM kernel_migrations")}


def _probe_structure(
    writer: sqlite3.Connection, spec: DatabaseSpec, declared: DeclaredSchema
) -> None:
    """Read one row from every declared table and view.

    Classified corruption and unavailability propagate for the caller to
    classify; any other failure, such as a view over a column the live table
    lacks, is a schema mismatch on an intact file.
    """
    for kind, name, _sql in declared.objects:
        if kind not in {"table", "view"}:
            continue
        try:
            writer.execute(f"SELECT 1 FROM {quote_identifier(name)} LIMIT 1").fetchone()
        except sqlite3.DatabaseError as exc:
            if classified_error(exc, "") is not None:
                raise
            raise DatabaseSchemaMismatchError(
                spec.name, f"{kind} {name}", f"cannot be read ({exc})"
            ) from exc
