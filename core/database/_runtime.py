"""The connection owner behind one open database: writer, readers, retry, metrics."""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

from core.database._callers import transaction_source
from core.database._connections import (
    BUSY_TIMEOUT_MS,
    apply_wal_with_fallback,
    classified_error,
    classify_unavailable,
    connect_tracked,
    copy_database,
    readonly_sqlite_uri,
    release_read_attachment,
    remove_database_files,
    require_empty_copy_destination,
    reserve_read_attachment,
    tracked_connection_count,
)
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseError,
    DatabaseUnavailableError,
)
from core.performance import measure, record_span

_LOGGER = logging.getLogger("vbot.database")

WRITE_PATIENCE_S = 20.0
READ_CONNECTION_LIMIT = 8
# Page cache per connection, in KiB. Pooled readers exist in both journal modes. Ceiling per
# database: 64 MiB + READ_CONNECTION_LIMIT x 16 MiB = 192 MiB, reached only
# when every connection has read that many distinct pages.
WRITER_CACHE_KIB = 64 * 1024
READER_CACHE_KIB = 16 * 1024
READ_OPEN_RETRY_SECONDS = 60.0
_WRITE_RETRY_MIN_S = 0.020
_WRITE_RETRY_MAX_S = 0.150
_WRITE_RETRY_SLOW_MIN_S = 0.250
_WRITE_RETRY_SLOW_MAX_S = 1.000
_WRITE_RETRY_SLOW_AFTER_S = 2.0
_WAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
PERFORMANCE_TRACK = "sqlite"
_LOCK_WAIT_SPAN_MIN_MS = 1.0

Synchronous = Literal["FULL", "NORMAL", "OFF"]


def configure_writer(
    connection: sqlite3.Connection, setup: Callable[[sqlite3.Connection], None] | None
) -> None:
    """Set connection invariants shared by Runtime and offline migrations."""
    connection.row_factory = sqlite3.Row
    if setup is not None:
        setup(connection)
    connection.execute("PRAGMA foreign_keys=ON")
    # Admission and retry own the wait budget, rather than a native SQLite wait.
    connection.execute("PRAGMA busy_timeout=0")
    connection.execute(f"PRAGMA cache_size=-{WRITER_CACHE_KIB}")


class _ReadBusyError(DatabaseUnavailableError):
    """A read may be retried as a whole on a worker, never inside its callback."""


class ConnectionRuntime:
    """Own every live writer and reader connection for one database file.

    One serialized writer runs whole transactions under ``BEGIN IMMEDIATE`` with
    jittered busy retry; a bounded LIFO pool of read-only connections serves
    reads in both journal modes. Read admission is nonblocking by default;
    ``execute_read`` retries a complete read callback within its budget.
    Each write attempt is measured as ``sqlite.<name>.write`` after
    ``sqlite.<name>.write_wait`` for the connection lock; each read transaction,
    including the caller's work, as ``sqlite.<name>.read``. Both name the
    calling function as their source.
    """

    def __init__(
        self,
        path: Path,
        *,
        name: str,
        synchronous: Synchronous,
        application_id: int,
        format_generation: int,
        connection_setup: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        self.path = Path(path)
        self.name = name
        self._synchronous = synchronous
        self._connection_setup = connection_setup
        self._application_id = application_id
        self._format_generation = format_generation
        self._write_metric = f"sqlite.{name}.write"
        self._write_wait_metric = f"sqlite.{name}.write_wait"
        self._read_metric = f"sqlite.{name}.read"
        self._lock = threading.RLock()
        self._writer: sqlite3.Connection | None = None
        self._rollback_pending = False
        self._restore_query_only: int | None = None
        self._closed = False
        self._wal_active = False
        self._readers: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(
            maxsize=READ_CONNECTION_LIMIT
        )
        self._reader_connections: set[sqlite3.Connection] = set()
        self._reader_permits = threading.BoundedSemaphore(READ_CONNECTION_LIMIT)
        self._reader_lock = threading.Lock()
        self._reader_condition = threading.Condition(self._reader_lock)
        # Cold opens and claimed closes run outside the admission lock. Shutdown
        # waits for this I/O, but never for a caller's checked-out read callback.
        self._reader_io_pending = 0
        self._reader_access_closed = False
        self._reader_open_failed_at = 0.0
        self._reader_permit_exhausted = 0

    @property
    def label(self) -> str:
        return f"{self.name} ({self.path.name})"

    def open_writer(self, verify: Callable[[sqlite3.Connection], None]) -> sqlite3.Connection:
        """Open, verify and configure the writer; close it on every failure.

        ``verify`` inspects the file before the journal policy may change it, so
        a foreign or newer database is refused untouched.
        """
        with self._lock:
            with self._reader_lock:
                if self._reader_access_closed:
                    raise DatabaseUnavailableError(f"{self.label} is closed")
                if self._writer is not None:
                    return self._writer
            connection: sqlite3.Connection | None = None
            try:
                connection = connect_tracked(
                    self.path,
                    isolation_level=None,
                    check_same_thread=False,
                    timeout=BUSY_TIMEOUT_MS / 1000,
                )
                configure_writer(connection, self._connection_setup)
                verify(connection)
                wal_active = apply_wal_with_fallback(connection, db_label=self.label) == "wal"
                connection.execute(f"PRAGMA synchronous={self._synchronous}")
                connection.execute("PRAGMA wal_autocheckpoint=1000")
                connection.execute(f"PRAGMA journal_size_limit={_WAL_SIZE_LIMIT_BYTES}")
                with self._reader_lock:
                    if self._reader_access_closed:
                        raise DatabaseUnavailableError(f"{self.label} is closed")
                    self._wal_active = wal_active
                    self._writer = connection
                return connection
            except BaseException as exc:
                if connection is not None:
                    with contextlib.suppress(BaseException):
                        connection.close()
                if isinstance(exc, sqlite3.Error):
                    translated = classified_error(exc, f"{self.label} cannot be opened safely")
                    if translated is None and isinstance(exc, sqlite3.DatabaseError):
                        translated = DatabaseCorruptError(f"{self.label} cannot be opened safely")
                    if translated is not None:
                        raise translated from exc
                raise

    @property
    def writer(self) -> sqlite3.Connection:
        with self._lock:
            if self._writer is None or self._closed:
                raise DatabaseUnavailableError(f"{self.label} is closed")
            return self._writer

    def _ready_writer(self) -> sqlite3.Connection:
        """Complete interrupted cleanup before lending the serialized writer again."""
        writer = self.writer
        if self._rollback_pending:
            if writer.in_transaction:
                writer.execute("ROLLBACK")
            self._rollback_pending = False
        if self._restore_query_only is not None:
            writer.execute(f"PRAGMA query_only={self._restore_query_only}")
            self._restore_query_only = None
        return writer

    def _rollback_writer(self, writer: sqlite3.Connection) -> None:
        self._rollback_pending = True
        with contextlib.suppress(sqlite3.Error):
            if writer.in_transaction:
                writer.execute("ROLLBACK")
            self._rollback_pending = False

    def execute_write(
        self,
        operation: Callable[[sqlite3.Connection], Any],
        *,
        patience_s: float = WRITE_PATIENCE_S,
        transaction_finished: Callable[[bool], None] | None = None,
    ) -> Any:
        """Run one whole idempotent transaction with busy-only retry.

        Classified SQLite corruption and unavailability escape as kernel errors;
        constraint errors, API misuse and the operation's own exceptions reach
        the caller unchanged after the rollback.
        """
        source = transaction_source(operation)
        deadline = time.monotonic() + patience_s
        while True:
            committed = False
            try:
                waiting = time.perf_counter()
                with self._write_admission(deadline, patience_s):
                    record_span(
                        self._write_wait_metric,
                        waiting,
                        track=PERFORMANCE_TRACK,
                        name=f"{self.name} write wait",
                        min_span_ms=_LOCK_WAIT_SPAN_MIN_MS,
                    )
                    connection = self._ready_writer()
                    with measure(
                        self._write_metric,
                        track=PERFORMANCE_TRACK,
                        name=f"{self.name} write",
                        source=source,
                    ):
                        connection.execute("BEGIN IMMEDIATE")
                        try:
                            result = operation(connection)
                            connection.execute("COMMIT")
                            committed = True
                        except BaseException:
                            self._rollback_writer(connection)
                            raise
                        finally:
                            if transaction_finished is not None:
                                transaction_finished(committed)
                return result
            except DatabaseError:
                raise
            except BaseException as exc:
                if committed:
                    raise
                if classify_unavailable(exc):
                    if self._sleep_before_retry(deadline, patience_s):
                        continue
                    raise DatabaseUnavailableError(
                        f"{self.label} write stayed busy for {patience_s:.1f}s"
                    ) from exc
                translated = classified_error(exc, f"{self.label} write failed")
                if translated is not None:
                    raise translated from exc
                raise

    @contextlib.contextmanager
    def _write_admission(self, deadline: float, patience_s: float) -> Iterator[None]:
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise DatabaseUnavailableError(f"{self.label} write stayed busy for {patience_s:.1f}s")
        try:
            yield
        finally:
            self._lock.release()

    def execute_read[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        patience_s: float = WRITE_PATIENCE_S,
    ) -> Result:
        """Retry a side-effect-free read callback within one contention budget."""
        source = transaction_source(operation)
        deadline = time.monotonic() + patience_s
        while True:
            try:
                with self.read_ctx(source=source) as connection:
                    return operation(connection)
            except _ReadBusyError:
                if not self._sleep_before_retry(deadline, patience_s):
                    raise

    @staticmethod
    def _sleep_before_retry(deadline: float, patience_s: float) -> bool:
        now = time.monotonic()
        if now >= deadline:
            return False
        elapsed = now - (deadline - patience_s)
        if elapsed >= _WRITE_RETRY_SLOW_AFTER_S:
            delay = random.uniform(_WRITE_RETRY_SLOW_MIN_S, _WRITE_RETRY_SLOW_MAX_S)
        else:
            delay = random.uniform(_WRITE_RETRY_MIN_S, _WRITE_RETRY_MAX_S)
        time.sleep(min(delay, max(deadline - now, 0.001)))
        return True

    @contextlib.contextmanager
    def read_ctx(
        self,
        *,
        attachment: tuple[str, Path] | None = None,
        admission_patience_s: float = 0.0,
        source: str | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Yield one read connection, optionally waiting for admission on a worker.

        Caller errors pass through, except a connection closed during the read
        reports the database's shutdown as unavailability.
        """
        try:
            with (
                measure(
                    self._read_metric,
                    track=PERFORMANCE_TRACK,
                    name=f"{self.name} read",
                    source=source or transaction_source(),
                ),
                self._read_transaction(
                    attachment=attachment, admission_patience_s=admission_patience_s
                ) as connection,
            ):
                yield connection
        except sqlite3.Error as exc:
            if classify_unavailable(exc):
                raise _ReadBusyError(f"{self.label} read is busy") from exc
            raise

    @contextlib.contextmanager
    def _read_transaction(
        self, *, attachment: tuple[str, Path] | None, admission_patience_s: float
    ) -> Iterator[sqlite3.Connection]:
        deadline = time.monotonic() + admission_patience_s
        while (connection := self._checkout_reader()) is None:
            if attachment is not None:
                # Never attach a disposable projection to the canonical writer.
                raise _ReadBusyError(f"{self.label} read attachment is busy")
            if self._lock.acquire(blocking=False):
                break
            if not admission_patience_s or not self._sleep_before_retry(
                deadline, admission_patience_s
            ):
                raise _ReadBusyError(f"{self.label} read is busy")
        if connection is None:
            try:
                with self._reader_lock:
                    if self._reader_access_closed:
                        raise DatabaseUnavailableError(f"{self.label} is closed")
                writer = self._ready_writer()
                previous_query_only = int(writer.execute("PRAGMA query_only").fetchone()[0])
                writer.execute("PRAGMA query_only=ON")
                try:
                    writer.execute("BEGIN")
                    try:
                        yield writer
                        writer.execute("COMMIT")
                    except BaseException:
                        self._rollback_writer(writer)
                        raise
                finally:
                    self._restore_query_only = previous_query_only
                    writer.execute(f"PRAGMA query_only={previous_query_only}")
                    self._restore_query_only = None
            finally:
                self._lock.release()
            return
        healthy = True
        reservation = None
        try:
            with self._reader_lock:
                if self._reader_access_closed:
                    raise DatabaseUnavailableError(f"{self.label} is closed")
            alias = None
            if attachment is not None:
                name, path = attachment
                alias = '"' + name.replace('"', '""') + '"'
                reservation = reserve_read_attachment(path)
                connection.execute(f"ATTACH DATABASE ? AS {alias}", (readonly_sqlite_uri(path),))
            connection.execute("BEGIN")
            yield connection
            with self._reader_lock:
                if self._reader_access_closed:
                    raise DatabaseUnavailableError(f"{self.label} is closed")
                connection.execute("COMMIT")
            if alias is not None:
                connection.execute(f"DETACH DATABASE {alias}")
        except BaseException as exc:
            healthy = False
            with contextlib.suppress(BaseException):
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            if isinstance(exc, sqlite3.ProgrammingError) and self._reader_access_closed:
                raise DatabaseUnavailableError(f"{self.label} is closed") from exc
            raise
        finally:
            try:
                if not (healthy and self._return_reader(connection)):
                    self._close_reader(connection)
            finally:
                if reservation is not None:
                    release_read_attachment(reservation)

    def _checkout_reader(self) -> sqlite3.Connection | None:
        with self._reader_lock:
            if self._reader_access_closed or self._writer is None:
                raise DatabaseUnavailableError(f"{self.label} is closed")
            try:
                return self._readers.get_nowait()
            except queue.Empty:
                pass
            if self._reader_open_failed_at and (
                time.monotonic() - self._reader_open_failed_at < READ_OPEN_RETRY_SECONDS
            ):
                return None
            if not self._reader_permits.acquire(blocking=False):
                self._reader_permit_exhausted += 1
                return None
            self._reader_io_pending += 1
        connection: sqlite3.Connection | None = None
        published = False
        try:
            try:
                connection = connect_tracked(
                    self.path,
                    readonly=True,
                    isolation_level=None,
                    check_same_thread=False,
                    timeout=0.0,
                )
                connection.row_factory = sqlite3.Row
                if self._connection_setup is not None:
                    self._connection_setup(connection)
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute(f"PRAGMA cache_size=-{READER_CACHE_KIB}")
                application_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
                if application_id != self._application_id:
                    raise DatabaseCorruptError(
                        f"{self.label}: reader application identity mismatch"
                    )
                generation = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if generation != self._format_generation:
                    raise DatabaseCorruptError(f"{self.label}: reader format generation mismatch")
            except Exception as exc:
                if not classify_unavailable(exc):
                    with self._reader_lock:
                        self._reader_open_failed_at = time.monotonic()
                return None
            with self._reader_lock:
                if self._reader_access_closed:
                    raise DatabaseUnavailableError(f"{self.label} is closed")
                self._reader_connections.add(connection)
                published = True
            return connection
        finally:
            try:
                if not published:
                    if connection is not None:
                        with contextlib.suppress(BaseException):
                            connection.close()
                    self._reader_permits.release()
            finally:
                with self._reader_condition:
                    self._reader_io_pending -= 1
                    self._reader_condition.notify_all()

    def _return_reader(self, connection: sqlite3.Connection) -> bool:
        with self._reader_lock:
            if self._reader_access_closed:
                return False
            try:
                self._readers.put_nowait(connection)
                return True
            except queue.Full:
                return False

    def _close_reader(self, connection: sqlite3.Connection) -> None:
        with self._reader_lock:
            if connection not in self._reader_connections:
                return
            self._reader_connections.remove(connection)
            self._reader_io_pending += 1
        try:
            with contextlib.suppress(BaseException):
                connection.close()
            self._reader_permits.release()
        finally:
            with self._reader_condition:
                self._reader_io_pending -= 1
                self._reader_condition.notify_all()

    def checkpoint(self) -> None:
        """Run a non-blocking checkpoint without changing journal mode."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._writer is None or self._closed or not self._wal_active:
                return
            try:
                result = self._writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if result and len(result) > 2 and result[1] > 0:
                    _LOGGER.debug(
                        "WAL checkpoint ran (database=%s wal_frames=%s checkpointed=%s)",
                        self.name,
                        result[1],
                        result[2],
                    )
            except Exception as exc:
                _LOGGER.warning(
                    "WAL checkpoint failed (database=%s file=%s error_type=%s): %s",
                    self.name,
                    self.path.name,
                    type(exc).__name__,
                    exc,
                )
        finally:
            self._lock.release()

    def backup(
        self,
        destination: Path,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Write one consistent copy of the live database to ``destination``.

        The copy is a single ``copy_database`` pass from a read-only connection,
        so committing writers can neither restart nor tear it. It never owns the
        writer's transaction lock. WAL writers can commit during the copy; a
        rollback-journal commit waits within its own patience budget while other
        readers continue. The copy is not synced to disk: the caller makes it durable when
        it needs to, outside any freeze it holds. Returns ``False`` when
        ``cancelled`` stopped the copy.
        """
        destination = Path(destination).expanduser().absolute()
        try:
            require_empty_copy_destination(destination)
        except FileExistsError as exc:
            raise DatabaseUnavailableError(
                f"backup destination already exists: {destination}"
            ) from exc
        except OSError as exc:
            raise DatabaseUnavailableError(
                f"backup destination cannot be checked: {destination}"
            ) from exc
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        copied = False
        try:
            # Admission shares reader lifecycle protection, not the writer's
            # transaction lock. Shutdown waits until the copy closes its source.
            with self._reader_lock:
                if self._reader_access_closed or self._writer is None:
                    raise DatabaseUnavailableError(f"{self.label} is closed")
                self._reader_io_pending += 1
            try:
                source = connect_tracked(
                    self.path,
                    readonly=True,
                    isolation_level=None,
                    check_same_thread=False,
                    timeout=BUSY_TIMEOUT_MS / 1000,
                )
                try:
                    copied = copy_database(source, temporary, cancelled=cancelled)
                finally:
                    source.close()
            finally:
                with self._reader_condition:
                    self._reader_io_pending -= 1
                    self._reader_condition.notify_all()
            if not copied or (cancelled is not None and cancelled()):
                return False
            # The exclusive publish protects the main file only. Recheck for
            # sidecars that appeared while SQLite was copying the database.
            require_empty_copy_destination(destination)
            if os.name == "nt":
                os.rename(temporary, destination)
            else:
                os.link(temporary, destination)
            return True
        except FileExistsError as exc:
            raise DatabaseUnavailableError(
                f"backup destination already exists: {destination}"
            ) from exc
        except (sqlite3.Error, OSError) as exc:
            raise DatabaseUnavailableError(f"{self.label} backup failed: {destination}") from exc
        finally:
            if copied:
                remove_database_files(temporary)

    def close(self) -> None:
        """Close idle connections; checked-out readers close when their callbacks return."""
        with self._reader_condition:
            self._reader_access_closed = True
            self._reader_condition.wait_for(lambda: self._reader_io_pending == 0)
        while True:
            try:
                connection = self._readers.get_nowait()
            except queue.Empty:
                break
            self._close_reader(connection)
        with self._lock:
            self._closed = True
            with self._reader_lock:
                writer, self._writer = self._writer, None
            if writer is not None:
                if self._wal_active:
                    with contextlib.suppress(BaseException):
                        writer.execute("PRAGMA wal_checkpoint(PASSIVE)")
                with contextlib.suppress(BaseException):
                    writer.close()
        # A checked-out reader belongs to its callback until the read context exits.
        # Closing it here can clear CPython's native database pointer while execute()
        # has released the GIL, crashing in sqlite3_last_insert_rowid(NULL).
        # Its transaction boundary sees closed admission and closes it on return.
        with self._reader_condition:
            self._reader_condition.wait_for(lambda: self._reader_io_pending == 0)

    def is_closed(self) -> bool:
        # This monotonic flag is only an observation, not a connection lease.
        # Async admission must not wait on a writer transaction on the Event Loop;
        # actual connection access and close still check it under the lock.
        return self._closed

    def wal_active(self) -> bool:
        return self._wal_active

    def live_connection_count(self) -> int:
        return tracked_connection_count(self.path)

    def reader_stats(self) -> tuple[int, int]:
        with self._reader_lock:
            return len(self._reader_connections), self._reader_permit_exhausted
