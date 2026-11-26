"""Runtime handling of disposable databases: lazy opening, failure policy, discard.

``open_database`` already rebuilds a disposable database whose projection
version, identity or file is bad when it opens. Damage an operation meets later
reaches the owner, which classifies the failure with
:func:`projection_failure` and, for ``rebuild``, calls
:meth:`DisposableDatabase.discard_for`: the handle closes, the files go, and the
next :meth:`DisposableDatabase.get` creates the projection empty. The same
failure discards at most once per process: when it comes back after the
rebuild, rebuilding cannot cure it, and the owner fails the operation instead.

A disposable database keeps one bounded worker pool for its whole life: its
own asynchronous operations and every handle it opens run on it, so a rebuild
never adds a pool and closing it ends all of them.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from core.database._connections import classify_write_error, is_busy_error
from core.database.database import Database, _discard, _open_disposable, database_worker_pool
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseFormatError,
    DatabaseUnavailableError,
)
from core.database.spec import DISPOSABLE, DatabaseSpec

ProjectionFailure = Literal["busy", "unavailable", "rebuild"]


def projection_failure(error: BaseException) -> ProjectionFailure | None:
    """Classify a failed operation on a disposable database.

    - ``busy``: another connection holds the file (busy or locked); retry later.
    - ``unavailable``: the file cannot be used right now (permission, full
      disk, I/O failure, a closed handle, or a copy still open elsewhere in
      this process).
    - ``rebuild``: the projection cannot be trusted: classified corruption,
      identity, format or schema failures, and every other SQLite failure of
      the owner's own statements, such as a missing table or a violated
      constraint.
    - ``None``: not a database failure (API misuse or a non-SQLite exception);
      the caller propagates it.

    Neither ``busy`` nor ``unavailable`` ever grounds a discard.
    """
    if isinstance(error, DatabaseUnavailableError):
        return "busy" if _caused_by_contention(error) else "unavailable"
    if isinstance(error, DatabaseCorruptError | DatabaseFormatError):
        return "rebuild"
    if not isinstance(error, sqlite3.DatabaseError) or isinstance(error, sqlite3.ProgrammingError):
        return None
    if is_busy_error(error):
        return "busy"
    if classify_write_error(error) == "unavailable":
        return "unavailable"
    return "rebuild"


def _failure_signature(error: BaseException) -> tuple[str, ...]:
    """Identify a failure by the types and messages of the error and its causes."""
    signature: list[str] = []
    current: BaseException | None = error
    while current is not None and len(signature) < 8:
        signature += (type(current).__qualname__, str(current))
        current = current.__cause__
    return tuple(signature)


def _caused_by_contention(error: BaseException) -> bool:
    cause = error.__cause__
    while cause is not None:
        if isinstance(cause, sqlite3.Error) and is_busy_error(cause):
            return True
        cause = cause.__cause__
    return False


class DisposableDatabase:
    """One owner's lazily opened disposable database.

    ``get`` opens the projection on first use and returns the open handle
    afterwards; ``discard`` closes it and deletes the files so the next ``get``
    rebuilds it; ``discard_for`` does so for damage an operation met, once per
    failure; ``close`` releases it for good. Operations that already hold the
    old handle when ``discard`` runs fail as unavailable.

    ``run_async``, ``get_async`` and ``discard_async`` run on the database's
    bounded worker pool, which every handle ``get`` opens shares; after
    ``close`` they raise :class:`DatabaseUnavailableError`.
    """

    def __init__(self, spec: DatabaseSpec) -> None:
        if spec.profile != DISPOSABLE:
            raise ValueError(f"{spec.name}: only a disposable database can be discarded")
        self.spec = spec
        self._lock = threading.Lock()
        self._database: Database | None = None
        self._closed = False
        self._workers = database_worker_pool(spec)
        # The failures that already discarded this database in this process.
        self._discarded_for: set[tuple[str, ...]] = set()

    @property
    def path(self) -> Path:
        return self.spec.path

    def is_closed(self) -> bool:
        return self._closed

    def get(self) -> Database:
        """Return the open database, opening (and if needed rebuilding) it first."""
        with self._lock:
            if self._closed:
                raise DatabaseUnavailableError(f"{self.spec.name} is closed")
            if self._database is None or self._database.is_closed():
                self._database = _open_disposable(self.spec, workers=self._workers)
            return self._database

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking work that uses this database on its bounded worker pool.

        After ``close`` it raises :class:`DatabaseUnavailableError`, including
        when ``close`` shut the pool down while this call waited for admission.
        """
        if self._closed:
            raise DatabaseUnavailableError(f"{self.spec.name} is closed")
        try:
            return await self._workers.run(function, *arguments, **keyword_arguments)
        except RuntimeError as exc:
            if self._closed:
                raise DatabaseUnavailableError(f"{self.spec.name} is closed") from exc
            raise

    async def get_async(self) -> Database:
        """``get`` for the Event Loop: opening runs on the database's worker pool."""
        database = self._database
        if database is not None and not database.is_closed() and not self._closed:
            return database
        return await self.run_async(self.get)

    def discard(self) -> None:
        """Close the handle and delete the files; the next ``get`` rebuilds them.

        Raises :class:`DatabaseUnavailableError` while another handle in this
        process still has the file open or the files cannot be removed.
        """
        with self._lock:
            self._discard_locked()

    def discard_for(self, error: BaseException) -> bool:
        """Discard for the damage ``error`` showed, at most once per failure.

        A failure (its exception types and messages, causes included) that
        already discarded this database in this process came back after the
        rebuild, so another rebuild cannot cure it: a defect in the owner's
        own statements, or damage that persists. Then nothing is discarded and
        it returns ``False``; the owner fails the operation instead of
        rebuilding on every call. Otherwise it discards like :meth:`discard`
        and returns ``True``.
        """
        signature = _failure_signature(error)
        with self._lock:
            if signature in self._discarded_for:
                return False
            self._discard_locked()
            self._discarded_for.add(signature)
            return True

    async def discard_async(self) -> None:
        """``discard`` for the Event Loop: closing and deleting run on the worker pool."""
        await self.run_async(self.discard)

    def close(self) -> None:
        """Close the handle and the worker pool; later calls fail as unavailable."""
        with self._lock:
            self._closed = True
            self._release()
        self._workers.shutdown(wait=False)

    def _discard_locked(self) -> None:
        self._release()
        _discard(self.spec)

    def _release(self) -> None:
        database, self._database = self._database, None
        if database is not None:
            database.close()
