"""Disposable typed SQLite read model for Statistics-relevant Session facts.

One :class:`StatisticsIndex` owns the index database of a data directory, a
disposable projection opened through the shared kernel (``core/database``),
which also owns its identity, projection version, journal policy and rebuild
on open. Every read reconciles canonical Sessions into typed tables and then
hands one SQL connection to a consumer that aggregates in SQL; no projection
is hydrated or kept in memory between reads. Canonical history is only touched
for Sessions whose generation or revision changed, and an unchanged index is
read without any write. Each Session contributes its own audit only: a fork's
inherited history belongs to the Session that wrote it, so shared history
counts once however many forks show it.

Failure policy: a busy or locked index, or one another read holds for longer
than the write patience (a rebuild), raises :class:`StatisticsUnavailableError`
so the caller can retry; a damaged or inconsistent index is discarded and
rebuilt once; an index that cannot be used otherwise (or fails again after the
rebuild) computes the read from a transient in-memory projection with the same
code, so Statistics stay available. A failure that comes back after the rebuild
it caused is not rebuilt again in this process: the read fails with it and logs
an error, since rebuilding cannot cure a defect in the index's own statements.
After :meth:`StatisticsIndex.close` reads raise
:class:`~core.database.DatabaseUnavailableError`.

Reconcile also prices retrospective calls and maintains the aggregate tables
(``core/statistics/_rollups.py``) in the same write transaction, recomputing
only the units whose facts changed, so a consumer always reads aggregates that
match the facts.

Asynchronous callers run a read, with everything it touches, on the index
database's bounded worker pool through :meth:`StatisticsIndex.run_async`.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from core.database import (
    DatabaseError,
    DatabaseUnavailableError,
    DisposableDatabase,
    projection_failure,
)
from core.sessions import (
    ChatSession,
    SessionAddress,
    SessionNotFoundError,
    SessionRunRecord,
    session_worker_job,
)
from core.statistics._accounting import UsageSourceError, reconcile_usage
from core.statistics._costs import PricingLookup, prune_pricing, refresh_retrospective_costs
from core.statistics._index_schema import _SCHEMA, _prepare_connection, statistics_database_spec
from core.statistics._index_schema import SESSION_FACT_TABLES as SESSION_FACT_TABLES
from core.statistics._rollups import RollupChanges, maintain_rollups
from core.statistics._session_facts import (
    IndexedSession,
    _delete_facts,
    _Listed,
    _refresh,
    _refresh_running,
    _source,
    _SourceFailureError,
    _StoredSession,
    _write_flags,
)
from core.statistics.report import JsonObject
from core.utils.errors import VBotError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.statistics._extensions import ExtensionSliceKey
    from core.usage import UsageRecorder

_LOGGER = get_logger("statistics")

_INDEX_DIRECTORY = "statistics"
_INDEX_FILENAME = "session-statistics.sqlite"
_GLOBAL_SCOPE = ""
# A busy index fails the read quickly as retryable instead of queueing it,
# both on the SQLite writer and behind another read of this index.
_WRITE_PATIENCE_S = 1.0


class StatisticsUnavailableError(VBotError):
    """The Statistics index is busy; the read can be retried shortly."""


class StatisticsSessionSource(Protocol):
    """Session surface required by the derived index."""

    data_dir: Path

    @property
    def history_id(self) -> str: ...

    def get(self, address: SessionAddress) -> ChatSession: ...

    def list_history_versions(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]: ...

    def running_run_records(self) -> dict[tuple[str, int], list[SessionRunRecord]]: ...


@dataclass(frozen=True)
class StatisticsScope:
    """One identity, Project or Extension-owned Session scope in report order.

    ``owner_name`` names the Extension that owns the scope's Sessions; the
    aggregates attribute their Runs and requests to that Extension.
    """

    project_id: str | None
    agent_id: str
    display_key: str
    summaries: tuple[JsonObject, ...]
    owner_name: str | None = None
    extension: ExtensionSliceKey | None = None


@dataclass(frozen=True)
class IndexView:
    """A reconciled index read: one connection and the Sessions it covers."""

    connection: sqlite3.Connection
    sessions: Mapping[tuple[str, str, str], IndexedSession]
    scopes: Sequence[StatisticsScope]

    def session(
        self, project_id: str | None, agent_id: str, session_id: str
    ) -> IndexedSession | None:
        return self.sessions.get(statistics_session_key(project_id, agent_id, session_id))


class StatisticsIndex:
    """Own one disposable typed Statistics index and its reconciliation."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.index_path = self.data_dir / _INDEX_DIRECTORY / _INDEX_FILENAME
        self._database = DisposableDatabase(statistics_database_spec(self.index_path))
        self._lock = threading.RLock()

    def read[Result](
        self,
        sessions: StatisticsSessionSource,
        scopes: Sequence[StatisticsScope] | Callable[[], Sequence[StatisticsScope]],
        consume: Callable[[IndexView], Result],
        *,
        prune: bool = True,
        usage_recorder: UsageRecorder | None = None,
        pricing_lookup: PricingLookup | None = None,
    ) -> Result:
        """Reconcile ``scopes`` and run ``consume`` on one consistent index view.

        ``prune`` removes indexed Sessions outside ``scopes``; partial readers
        such as one Extension group pass ``False`` so they never shrink the
        shared index. ``pricing_lookup`` prices calls without a cost snapshot;
        readers of one index pass the same lookup, since a different one
        reprices. Recovery may retry ``consume`` after partial aggregation;
        mutable result state must be local to each call. A read that waits
        longer than the write patience for another one (a rebuild can take
        minutes) raises :class:`StatisticsUnavailableError`. After
        :meth:`close` it raises :class:`~core.database.DatabaseUnavailableError`.
        """
        if not self._lock.acquire(timeout=_WRITE_PATIENCE_S):
            if self._database.is_closed():
                raise DatabaseUnavailableError(f"{self._database.spec.name} is closed")
            raise StatisticsUnavailableError("Statistics are busy; retry shortly")
        try:
            if self._database.is_closed():
                raise DatabaseUnavailableError(f"{self._database.spec.name} is closed")
            # Take a full discovery snapshot after any previous reader has
            # finished, so waiting for a rebuild cannot age its versions.
            selected = scopes() if callable(scopes) else scopes
            sources = _Sources(sessions, selected, prune, usage_recorder, pricing_lookup)
            return self._recovering_read(sources, consume)
        except (_SourceFailureError, UsageSourceError) as failure:
            raise failure.error from failure.error.__cause__
        finally:
            self._lock.release()

    def _recovering_read[Result](
        self, sources: _Sources, consume: Callable[[IndexView], Result]
    ) -> Result:
        for attempt in range(2):
            try:
                return self._read_file(sources, consume)
            except Exception as error:
                failure = projection_failure(error)
                if failure is None:
                    raise
                if failure == "busy":
                    raise StatisticsUnavailableError(
                        "Statistics are busy; retry shortly"
                    ) from error
                if failure == "rebuild":
                    try:
                        discarded = self._database.discard_for(error)
                    except DatabaseError as discard_error:
                        _LOGGER.warning("Could not discard the Statistics index: %s", discard_error)
                        break
                    if not discarded:
                        _LOGGER.error(
                            "Statistics index failed again after a rebuild for the same "
                            "failure; not rebuilding it again: %s",
                            error,
                        )
                        raise
                    if not attempt:
                        _LOGGER.warning("Statistics index is inconsistent; rebuilding: %s", error)
                        continue
                _LOGGER.warning(
                    "Statistics index unavailable; using a transient projection: %s", error
                )
                break
        return self._read_memory(sources, consume)

    def discard(self) -> None:
        """Close and delete the disposable database with its SQLite sidecars."""
        with self._lock:
            self._database.discard()

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking Statistics work on the index database's bounded worker pool.

        After :meth:`close` it raises :class:`~core.database.DatabaseUnavailableError`.
        """
        return await self._database.run_async(
            session_worker_job(function, *arguments, **keyword_arguments)
        )

    def close(self) -> None:
        """Release the index database and its worker pool; later work is unavailable."""
        with self._lock:
            self._database.close()

    async def aclose(self) -> None:
        """``close`` for the Event Loop: it waits on the worker pool for a running read."""
        with contextlib.suppress(DatabaseUnavailableError):
            await self._database.run_async(self.close)

    def _read_file[Result](
        self, sources: _Sources, consume: Callable[[IndexView], Result]
    ) -> Result:
        database = self._database.get()
        consumed = database.write(
            lambda connection: _reconcile_and_consume(connection, sources, consume),
            patience_s=_WRITE_PATIENCE_S,
        )
        return consumed.result()

    def _read_memory[Result](
        self, sources: _Sources, consume: Callable[[IndexView], Result]
    ) -> Result:
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
            connection.row_factory = sqlite3.Row
            _prepare_connection(connection)
            connection.executescript(_SCHEMA)
            with _transaction(connection):
                consumed = _reconcile_and_consume(connection, sources, consume)
            return consumed.result()


@dataclass(frozen=True)
class _Consumed[Result]:
    """What a consumer returned, or the error it raised, once the reconcile committed."""

    value: Result | None = None
    error: Exception | None = None

    def result(self) -> Result:
        if self.error is not None:
            raise self.error
        return self.value  # type: ignore[return-value]


def _reconcile_and_consume[Result](
    connection: sqlite3.Connection, sources: _Sources, consume: Callable[[IndexView], Result]
) -> _Consumed[Result]:
    """Reconcile, then run ``consume`` in the same write transaction.

    Aggregation builds temporary tables, which read-only pooled readers refuse,
    so the consumer runs on the writer, in a savepoint: when it fails, its
    temporary tables roll back while the reconciled index still commits, and
    the caller raises its error after the commit. Temporary tables outlive a
    commit on the long-lived writer, and some shadow the fact tables by name,
    so none may survive into the next read.
    """
    indexed = _reconcile_sources(connection, sources)
    connection.execute("SAVEPOINT statistics_consume")
    try:
        _drop_temporary_tables(connection)
        value = consume(IndexView(connection, indexed, sources.scopes))
        _drop_temporary_tables(connection)
    except Exception as error:
        if not connection.in_transaction:
            # SQLite already rolled the whole transaction back; nothing commits.
            raise
        connection.execute("ROLLBACK TO statistics_consume")
        connection.execute("RELEASE statistics_consume")
        return _Consumed(error=error)
    connection.execute("RELEASE statistics_consume")
    return _Consumed(value)


def _drop_temporary_tables(connection: sqlite3.Connection) -> None:
    names = [
        str(row[0])
        for row in connection.execute("SELECT name FROM temp.sqlite_master WHERE type = 'table'")
    ]
    for name in names:
        connection.execute(f'DROP TABLE temp."{name}"')


@contextmanager
def _transaction(connection: sqlite3.Connection) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


@dataclass(frozen=True)
class _Sources:
    """The canonical sources and options of one index read."""

    sessions: StatisticsSessionSource
    scopes: Sequence[StatisticsScope]
    prune: bool
    usage_recorder: UsageRecorder | None
    pricing_lookup: PricingLookup | None


def _reconcile_sources(
    connection: sqlite3.Connection, sources: _Sources
) -> dict[tuple[str, str, str], IndexedSession]:
    """Reconcile facts, price new calls, then maintain the aggregates they changed."""
    changes = RollupChanges()
    indexed = _reconcile(
        connection, sources.sessions, sources.scopes, prune=sources.prune, changes=changes
    )
    if sources.usage_recorder is not None:
        reconcile_usage(connection, sources.usage_recorder, changes)
    refresh_retrospective_costs(connection, sources.pricing_lookup, changes)
    maintain_rollups(connection, changes)
    return indexed


def _reconcile(
    connection: sqlite3.Connection,
    sessions: StatisticsSessionSource,
    scopes: Sequence[StatisticsScope],
    *,
    prune: bool,
    changes: RollupChanges,
) -> dict[tuple[str, str, str], IndexedSession]:
    """Bring the index up to date, touching canonical history only for changes.

    Runs inside the caller's write transaction; an unchanged index writes
    nothing. ``changes`` learns every Session whose facts changed.
    """
    # A Session listed by several scopes keeps its first position and its last
    # listed summary; an Extension scope's owner sticks.
    listed: dict[tuple[str, str, str], _Listed] = {}
    for scope in scopes:
        for summary in scope.summaries:
            session_id = str(summary["id"])
            key = statistics_session_key(scope.project_id, scope.agent_id, session_id)
            prior = listed.get(key)
            owner_name = scope.owner_name or (prior.flags[0] if prior is not None else "")
            listed[key] = _Listed(
                SessionAddress(
                    project_id=scope.project_id,
                    agent_id=scope.agent_id,
                    session_id=session_id,
                ),
                summary,
                (owner_name, int(summary.get("is_subagent_session") is True)),
            )
    versions = {
        entry.address: (str(entry.summary["generation_id"]), int(entry.summary["history_revision"]))
        for entry in listed.values()
        if "history_revision" in entry.summary and "generation_id" in entry.summary
    }
    # Exact-address readers can supply just an id, independent of full discovery.
    missing = [entry.address for entry in listed.values() if entry.address not in versions]
    if missing:
        versions.update(_source(sessions.list_history_versions, missing))
    versions = {
        entry.address: version
        for entry in listed.values()
        if (version := versions.get(entry.address)) is not None
        and entry.summary.get("generation_id", version[0]) == version[0]
    }
    _follow_history(connection, _source(lambda: sessions.history_id), changes)
    stored = _stored_sessions(
        connection,
        selected=None if prune else tuple(listed),
        generations=tuple(version[0] for version in versions.values()),
    )
    # A scoped read need not prune other scopes, but an observed generation
    # at a new address proves its old projection obsolete. Retire it before
    # inserting the destination so ledger joins have exactly one Session.
    generation_addresses = {
        version[0]: key
        for key, entry in listed.items()
        if (version := versions.get(entry.address)) is not None
    }
    moved = [
        (key, row)
        for key, row in stored.items()
        if row.generation_id in generation_addresses
        and generation_addresses[row.generation_id] != key
    ]
    if moved:
        _delete_facts(connection, [row.session_key for _key, row in moved])
        connection.executemany(
            "DELETE FROM stat_sessions WHERE session_key = ?",
            [(row.session_key,) for _key, row in moved],
        )
        for moved_key, moved_row in moved:
            changes.session(moved_row.session_key, moved_row.generation_id)
            del stored[moved_key]
    current: dict[tuple[str, str, str], IndexedSession] = {}
    changed: list[tuple[tuple[str, str, str], _Listed, tuple[str, int], _StoredSession | None]] = []
    for key, entry in listed.items():
        version = versions.get(entry.address)
        if version is None:
            continue
        row = stored.get(key)
        if (
            row is not None
            and row.generation_id == version[0]
            and row.history_revision == version[1]
        ):
            current[key] = IndexedSession(row.session_key, row.generation_id, entry.summary)
            if row.flags != entry.flags:
                _write_flags(connection, row.session_key, entry.flags)
                changes.session(row.session_key, row.generation_id)
        else:
            changed.append((key, entry, version, row))
    # Admission and in-progress file changes don't append history. A Run that
    # settles between the listing and this read advances the history revision:
    # retain its prior state until the next history delta includes its summary.
    if current:
        for (generation, revision), runs in _source(sessions.running_run_records).items():
            address_key = generation_addresses.get(generation)
            if (
                address_key is not None
                and address_key in current
                and stored[address_key].history_revision == revision
            ):
                _refresh_running(connection, stored[address_key].session_key, runs, changes)
    stale = [row.session_key for key, row in stored.items() if key not in current] if prune else []
    if not changed and not stale:
        return current

    removed = False
    for key, entry, version, row in changed:
        try:
            handle = _source(sessions.get, entry.address)
            indexed = _refresh(connection, handle, key, entry, version, row, changes)
        except SessionNotFoundError:
            # The live generation vanished after the batched version read;
            # a stale derived row is pruned below.
            continue
        # Replacing or extending an existing Session may retire priced Models.
        removed = removed or row is not None
        current[key] = indexed
    if prune:
        stale_rows = [(key, row) for key, row in stored.items() if key not in current]
        if stale_rows:
            _delete_facts(connection, [row.session_key for _key, row in stale_rows])
            connection.executemany(
                "DELETE FROM stat_sessions WHERE session_key = ?",
                [(row.session_key,) for _key, row in stale_rows],
            )
            for _key, row in stale_rows:
                changes.session(row.session_key, row.generation_id)
            removed = True
    if removed:
        prune_pricing(connection)
    return current


def _follow_history(
    connection: sqlite3.Connection, history_id: str, changes: RollupChanges
) -> None:
    """Invalidate every Session projection when its canonical history changes.

    A restore can reuse generations and revisions with different content.
    Preserve the old generation identities for usage-origin recomputation, then
    discard their facts even during a scoped read; unlisted scopes are stale
    until their next canonical read. Durable accounting is unaffected.
    """
    row = connection.execute("SELECT history_id FROM stat_session_state").fetchone()
    if row is not None and row[0] == history_id:
        return
    stale = list(connection.execute("SELECT session_key, generation_id FROM stat_sessions"))
    for session_key, generation_id in stale:
        changes.session(int(session_key), str(generation_id))
    _delete_facts(connection, [int(session_key) for session_key, _generation_id in stale])
    connection.execute("DELETE FROM stat_sessions")
    connection.execute("DELETE FROM stat_session_state")
    connection.execute("INSERT INTO stat_session_state (history_id) VALUES (?)", (history_id,))


def _stored_sessions(
    connection: sqlite3.Connection,
    *,
    selected: Sequence[tuple[str, str, str]] | None,
    generations: Sequence[str],
) -> dict[tuple[str, str, str], _StoredSession]:
    columns = """
        project_id, agent_id, session_id, session_key, generation_id,
        history_revision, next_seq, last_message_id, min_instant, max_instant,
        owner_name, is_subagent, tool_revision
    """
    query = f"SELECT {columns} FROM stat_sessions"
    parameters: tuple[str, ...] = ()
    if selected is not None:
        # Exact addresses and the generations observed there are independent
        # indexed lookups: the latter also finds a moved Session's former row.
        query += """
            WHERE (project_id, agent_id, session_id) IN (
                SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'),
                    json_extract(value, '$[2]') FROM json_each(?)
            )
        """
        query += f"""
            UNION SELECT {columns} FROM stat_sessions
            WHERE generation_id <> '' AND generation_id IN (SELECT value FROM json_each(?))
        """
        parameters = (json.dumps(selected), json.dumps(generations))
    return {
        (str(row[0]), str(row[1]), str(row[2])): _StoredSession(
            session_key=int(row[3]),
            generation_id=str(row[4]),
            history_revision=int(row[5]),
            next_seq=int(row[6]),
            last_message_id=row[7],
            min_instant=row[8],
            max_instant=row[9],
            flags=(str(row[10]), int(row[11])),
            tool_revision=int(row[12]),
        )
        for row in connection.execute(query, parameters)
    }


def statistics_session_key(
    project_id: str | None,
    agent_id: str,
    session_id: str,
) -> tuple[str, str, str]:
    """Return the persisted composite key for one scoped Session."""
    return (project_id if project_id is not None else _GLOBAL_SCOPE, agent_id, session_id)
