"""Connection lifetime, transaction admission and publication for the canonical Session store."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.database import Database, DatabaseUnavailableError, open_database
from core.secrets.store import SecretStore
from core.sessions import (
    _store_fts,
    _store_metadata,
    _store_usage,
)
from core.sessions._live_generations import LiveSessionGenerations
from core.sessions._search_events import source_state
from core.sessions._store_compression import session_payload_sql_errors
from core.sessions._store_health import SessionHealth
from core.sessions._store_schema import session_database_spec
from core.utils.workers import worker_call_name

WRITE_PATIENCE_S = 20.0


class _StoreTransactions:
    """Shared database handle and transaction boundaries for all SessionStore operations."""

    def __init__(self, path: Path, *, secrets: SecretStore | None, maintain_search: bool) -> None:
        self.path = Path(path)
        self._secrets = secrets if secrets is not None else SecretStore(self.path.parent)
        self._health = SessionHealth(self.path)
        self._database = open_database(session_database_spec(self.path, health=self._health))
        self._read_job = threading.local()
        self._index = _store_fts.SearchIndex(self._database, maintain=maintain_search)
        self._health.history_id = self._index.history_id
        self._maintain_search = maintain_search
        self._metadata_revision = 0
        self._metadata_revision_lock = threading.Lock()
        self._live_generations: LiveSessionGenerations | None = None
        self._index.kick()

    def live_generations(self) -> LiveSessionGenerations:
        """Initialize identities before the Runtime starts serving."""
        if self._live_generations is None:
            self._live_generations = self._database.write(LiveSessionGenerations)
        return self._live_generations

    @property
    def database(self) -> Database:
        """The kernel handle, for data snapshots, status and blocking-work offload."""
        return self._database

    @property
    def _writer(self) -> sqlite3.Connection:
        return self._database.writer

    @property
    def metadata_revision(self) -> int:
        """A process-local number that changes after every metadata write.

        It advances once a write transaction that rewrote any Session's
        metadata storage ends, committed or not, so an unchanged value proves
        that no Session's metadata changed in this process meanwhile. Read it
        before the metadata it validates.
        """
        return self._metadata_revision

    async def run_async[Decoded](
        self, function: Callable[..., Decoded], *arguments: Any, **keyword_arguments: Any
    ) -> Decoded:
        """Run blocking Session work on the database's bounded worker pool."""

        # A job may contain several reads, mutations or publication callbacks.
        # Share one admission budget across its reads without replaying the job.
        def run() -> Decoded:
            self._read_job.deadline = time.monotonic() + WRITE_PATIENCE_S
            try:
                return function(*arguments, **keyword_arguments)
            finally:
                del self._read_job.deadline

        # Keep the operation identifiable in worker spans and late failures.
        run.__qualname__ = worker_call_name(function)
        return await self._database.run_async(run)

    async def write_async[Decoded](
        self,
        function: Callable[..., Decoded],
        *arguments: Any,
        patience_s: float = WRITE_PATIENCE_S,
        **keyword_arguments: Any,
    ) -> Decoded:
        """Run the existing Session mutation, including commit hooks, on the writer."""
        return await self._database.run_writer_async(
            function, *arguments, patience_s=patience_s, **keyword_arguments
        )

    def _read[Decoded](self, select: Callable[[sqlite3.Connection], Decoded]) -> Decoded:
        deadline = getattr(self._read_job, "deadline", None)
        remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0
        with (
            self._database.read(admission_patience_s=remaining) as connection,
            session_payload_sql_errors(connection),
        ):
            return select(connection)

    def _read_decoded[Decoded](
        self, select: Callable[[sqlite3.Connection], Callable[[], Decoded]]
    ) -> Decoded:
        """Select rows in one read transaction, then decode them after it ends.

        A rollback-journal store serves reads under its runtime lock, so Message
        reconstruction outside the transaction never delays a writer.
        """
        decode = self._read(select)
        return decode()

    def _execute_write[WriteResult](
        self,
        func: Callable[[sqlite3.Connection], WriteResult],
        patience_s: float = WRITE_PATIENCE_S,
    ) -> WriteResult:
        generations = self._live_generations
        changed_search = False

        def tracked_write(connection: sqlite3.Connection) -> WriteResult:
            nonlocal changed_search
            previous = source_state(connection).revision if self._maintain_search else None
            result = func(connection)
            if generations is not None:
                generations.fence()
            changed_search = previous is not None and source_state(connection).revision != previous
            return result

        try:
            result = self._database.write(
                tracked_write,
                patience_s=patience_s,
                transaction_finished=generations.publish if generations is not None else None,
            )
            if changed_search:
                self._index.kick()
            return result
        except sqlite3.IntegrityError as exc:
            if str(exc) == _store_usage.HISTORY_DELETE_BLOCKED:
                raise DatabaseUnavailableError(str(exc)) from exc
            raise
        finally:
            # After the transaction ended, so a reader that sees the new
            # revision also reads the committed metadata.
            if _store_metadata.take_metadata_storage_written():
                with self._metadata_revision_lock:
                    self._metadata_revision += 1

    def close(self) -> None:
        try:
            self._index.close()
            self._database.close()
        finally:
            if self._live_generations is not None:
                self._live_generations.clear()

    def verify_read_write(self) -> None:
        """Exercise the opened read/write path without changing canonical rows."""
        self._database.verify_read_write()
