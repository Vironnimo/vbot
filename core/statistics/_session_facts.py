"""Reconcile an individual Session and its running or revised facts."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.sessions import (
    ChatSession,
    SessionAddress,
    SessionNotFoundError,
    SessionReadBatch,
    SessionReadCursor,
    SessionRunRecord,
    SessionToolInvocationBatch,
)
from core.statistics._projection import (
    ProjectedRows,
    timestamp_instant,
)
from core.statistics._rollups import RollupChanges
from core.statistics._tool_lifecycle import project_tool_invocations

if TYPE_CHECKING:
    pass


from core.statistics._index_schema import _INSERT_ROWS, _RUN_RECORD_COLUMNS, SESSION_FACT_TABLES

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class IndexedSession:
    """One reconciled Session: its index key, canonical generation and summary.

    ``summary`` is the last listed summary of the Session across all scopes;
    reports read its title, creation and last activity times, and offered
    Skills from it.
    """

    session_key: int
    generation_id: str
    summary: JsonObject


@dataclass(frozen=True)
class _StoredSession:
    session_key: int
    generation_id: str
    history_revision: int
    tool_revision: int
    next_seq: int
    last_message_id: str | None
    min_instant: int | None
    max_instant: int | None
    flags: tuple[str, int]


@dataclass(frozen=True)
class _Listed:
    """One listed Session: its address, last listed summary and stored flags.

    ``flags`` are the owning Extension (``""`` for none) and whether it is a
    Sub-Agent Session; they decide the origin of its Runs and requests.
    """

    address: SessionAddress
    summary: JsonObject
    flags: tuple[str, int]


class _SourceFailureError(Exception):
    """Carries a canonical Session failure through index error handling."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def _refresh(
    connection: sqlite3.Connection,
    session: ChatSession,
    key: tuple[str, str, str],
    entry: _Listed,
    version: tuple[str, int],
    row: _StoredSession | None,
    changes: RollupChanges,
) -> IndexedSession:
    # Run records are read after the history they describe: a Run that
    # finishes in between changes the revision, so the next read refreshes it.
    if row is not None and row.generation_id == version[0]:
        batch = _source(
            session.load_since,
            SessionReadCursor(
                generation_id=row.generation_id,
                history_revision=row.history_revision,
                next_seq=row.next_seq,
                last_message_id=row.last_message_id,
            ),
        )
        if batch is not None and batch.cursor.generation_id == version[0]:
            tools = _source(
                session.tool_invocations_since,
                row.tool_revision,
                expected_generation_id=batch.cursor.generation_id,
            )
            runs = _source(session.run_records, batch.cursor.generation_id)
            _append(connection, entry, row, batch, runs, tools, changes)
            return IndexedSession(row.session_key, batch.cursor.generation_id, entry.summary)
    batch = _source(session.load_since)
    if batch is None or batch.cursor.generation_id != version[0]:
        raise SessionNotFoundError(f"Session {key[2]} changed before its history could be read")
    tools = _source(
        session.tool_invocations_since, expected_generation_id=batch.cursor.generation_id
    )
    runs = _source(session.run_records, batch.cursor.generation_id)
    return _replace(connection, key, entry, batch, runs, tools, row, changes)


def _replace(
    connection: sqlite3.Connection,
    key: tuple[str, str, str],
    entry: _Listed,
    batch: SessionReadBatch,
    runs: Sequence[SessionRunRecord],
    tools: SessionToolInvocationBatch,
    row: _StoredSession | None,
    changes: RollupChanges,
) -> IndexedSession:
    if row is None:
        cursor = connection.execute(
            """
            INSERT INTO stat_sessions (
                project_id, agent_id, session_id, generation_id, history_revision, tool_revision,
                next_seq, last_message_id, min_instant, max_instant, owner_name, is_subagent
            ) VALUES (?, ?, ?, '', 0, 0, 0, NULL, NULL, NULL, '', 0)
            """,
            key,
        )
        session_key = int(cursor.lastrowid or 0)
    else:
        session_key = row.session_key
        changes.generations.add(row.generation_id)
        _delete_facts(connection, [session_key])
    rows = _project_batch(session_key, batch)
    _insert_rows(connection, rows)
    _write_run_records(connection, session_key, runs, {})
    _tool_runs, tool_min, tool_max = project_tool_invocations(
        connection, session_key, tools, changes
    )
    _write_session_state(
        connection,
        session_key,
        batch.cursor,
        tool_revision=tools.revision,
        min_instant=_bound(min, rows.min_instant, tool_min),
        max_instant=_bound(max, rows.max_instant, tool_max),
    )
    _write_flags(connection, session_key, entry.flags)
    changes.session(session_key, batch.cursor.generation_id)
    return IndexedSession(session_key, batch.cursor.generation_id, entry.summary)


def _append(
    connection: sqlite3.Connection,
    entry: _Listed,
    row: _StoredSession,
    batch: SessionReadBatch,
    runs: Sequence[SessionRunRecord],
    tools: SessionToolInvocationBatch,
    changes: RollupChanges,
) -> None:
    session_key = row.session_key
    rows = _project_batch(session_key, batch)
    _insert_rows(connection, rows)
    stored = {
        str(values[1]): tuple(values)
        for values in connection.execute(
            f"SELECT {_RUN_RECORD_COLUMNS} FROM stat_run_records WHERE session_key = ?",
            (session_key,),
        )
    }
    _write_run_records(connection, session_key, runs, stored, changes)
    tool_runs, tool_min, tool_max = project_tool_invocations(
        connection, session_key, tools, changes
    )
    _write_session_state(
        connection,
        session_key,
        batch.cursor,
        tool_revision=tools.revision,
        min_instant=_bound(min, row.min_instant, _bound(min, rows.min_instant, tool_min)),
        max_instant=_bound(max, row.max_instant, _bound(max, rows.max_instant, tool_max)),
    )
    if row.flags != entry.flags:
        _write_flags(connection, session_key, entry.flags)
        changes.session(session_key, batch.cursor.generation_id)
        return
    changes.session_runs(
        session_key,
        {str(record[5]) for record in rows.records if record[5]} | tool_runs,
    )
    if rows.records:
        # A validated own-audit tail cannot change an earlier contribution.
        changes.appends[session_key] = int(rows.records[0][1])


def _refresh_running(
    connection: sqlite3.Connection,
    session_key: int,
    runs: Sequence[SessionRunRecord],
    changes: RollupChanges,
) -> None:
    """Compare only the still-running Runs, leaving all other records untouched."""
    stored = {}
    for run in runs:
        row = connection.execute(
            f"SELECT {_RUN_RECORD_COLUMNS} FROM stat_run_records "
            "WHERE session_key = ? AND run_id = ?",
            (session_key, run.run_id),
        ).fetchone()
        if row is not None:
            stored[run.run_id] = tuple(row)
    _write_run_records(connection, session_key, runs, stored, changes)


def _write_run_records(
    connection: sqlite3.Connection,
    session_key: int,
    runs: Sequence[SessionRunRecord],
    stored: Mapping[str, tuple[Any, ...]],
    changes: RollupChanges | None = None,
) -> None:
    """Replace the selected Run records, tracking deltas outside whole Session rebuilds."""
    current = {
        record.run_id: (
            session_key,
            record.run_id,
            record.run_kind,
            record.status,
            timestamp_instant(record.timing_started_at or record.started_at),
            None if record.completed_at is None else timestamp_instant(record.completed_at),
            record.duration_ms,
            record.completion_reason,
            record.iteration_count,
            record.changed_files,
            record.lines_added,
            record.lines_removed,
        )
        for record in runs
    }
    removed = [run_id for run_id in stored if run_id not in current]
    written = [values for run_id, values in current.items() if stored.get(run_id) != values]
    if changes is not None and (removed or written):
        changed = {*removed, *(str(values[1]) for values in written)}
        changes.session_runs(session_key, changed)
        changes.run_origins(
            connection,
            session_key,
            (
                run_id
                for run_id in changed
                if run_id not in stored
                or run_id not in current
                or stored[run_id][2] != current[run_id][2]
            ),
        )
    if removed:
        connection.executemany(
            "DELETE FROM stat_run_records WHERE session_key = ? AND run_id = ?",
            [(session_key, run_id) for run_id in removed],
        )
    if written:
        connection.executemany(
            f"INSERT OR REPLACE INTO stat_run_records ({_RUN_RECORD_COLUMNS}) "
            f"VALUES ({', '.join('?' for _column in _RUN_RECORD_COLUMNS.split(','))})",
            written,
        )


def _bound(pick: Callable[[int, int], int], stored: int | None, added: int | None) -> int | None:
    if stored is None:
        return added
    if added is None:
        return stored
    return pick(stored, added)


def _project_batch(session_key: int, batch: SessionReadBatch) -> ProjectedRows:
    """Project a batch of the Session's own audit.

    Own audit entries occupy consecutive sequence numbers up to the batch's
    cursor, so the first entry's sequence follows from the batch length.
    """
    rows = ProjectedRows(session_key)
    first_seq = batch.cursor.next_seq - len(batch.messages)
    for offset, message in enumerate(batch.messages):
        rows.add(first_seq + offset, message)
    return rows


def _insert_rows(connection: sqlite3.Connection, rows: ProjectedRows) -> None:
    for name, statement in _INSERT_ROWS.items():
        values = getattr(rows, name)
        if values:
            connection.executemany(statement, values)


def _write_flags(connection: sqlite3.Connection, session_key: int, flags: tuple[str, int]) -> None:
    connection.execute(
        "UPDATE stat_sessions SET owner_name = ?, is_subagent = ? WHERE session_key = ?",
        (*flags, session_key),
    )


def _write_session_state(
    connection: sqlite3.Connection,
    session_key: int,
    cursor: SessionReadCursor,
    *,
    tool_revision: int,
    min_instant: int | None,
    max_instant: int | None,
) -> None:
    connection.execute(
        """
        UPDATE stat_sessions SET
            generation_id = ?,
            history_revision = ?,
            tool_revision = ?,
            next_seq = ?,
            last_message_id = ?,
            min_instant = ?,
            max_instant = ?
        WHERE session_key = ?
        """,
        (
            cursor.generation_id,
            cursor.history_revision,
            tool_revision,
            cursor.next_seq,
            cursor.last_message_id,
            min_instant,
            max_instant,
            session_key,
        ),
    )


def _delete_facts(connection: sqlite3.Connection, session_keys: Sequence[int]) -> None:
    parameters = [(session_key,) for session_key in session_keys]
    for table in (*SESSION_FACT_TABLES, "stat_run_records"):
        connection.executemany(f"DELETE FROM {table} WHERE session_key = ?", parameters)


def _source[Result](call: Callable[..., Result], *args: Any, **kwargs: Any) -> Result:
    """Run one canonical Session read, keeping its failures apart from index failures."""
    try:
        return call(*args, **kwargs)
    except SessionNotFoundError:
        raise
    except Exception as error:
        raise _SourceFailureError(error) from error
