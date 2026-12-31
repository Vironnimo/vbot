"""Sparse background command outcomes in the Session's own current history."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from heapq import merge
from typing import TYPE_CHECKING

from core.sessions._store_compression import decode_payload
from core.sessions._types import SessionBackgroundRecord

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage


# One entry can contain several deliveries. Keep one fact per command there,
# so reads can start at any cursor and edits can reveal an earlier status.
# A fork never owns commands in its prefix, even when the prefix is copied.
COMMAND_STATUS_SCHEMA = """
CREATE TABLE entry_command_statuses (
  session_key INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  command_id TEXT NOT NULL,
  status TEXT NOT NULL,
  PRIMARY KEY (session_key, seq, command_id),
  FOREIGN KEY (session_key, seq) REFERENCES entries (session_key, seq) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- An older writer cannot extract command statuses. Its unprojected keys
-- stay visible to the reader. Current writers resolve them before commit.
CREATE TABLE pending_command_statuses (
  session_key INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  PRIMARY KEY (session_key, seq),
  FOREIGN KEY (session_key, seq) REFERENCES entries (session_key, seq) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TRIGGER command_status_pending AFTER INSERT ON entries
WHEN NEW.role IN ('note', 'tool') AND NEW.superseded_at_seq IS NULL
  AND NEW.seq >= COALESCE((SELECT fork_point_seq FROM sessions
                            WHERE session_key = NEW.session_key), 0)
BEGIN
  INSERT INTO pending_command_statuses (session_key, seq) VALUES (NEW.session_key, NEW.seq);
END;

CREATE TRIGGER command_status_superseded AFTER UPDATE OF superseded_at_seq ON entries
WHEN NEW.role IN ('note', 'tool') AND NEW.superseded_at_seq IS NOT NULL
BEGIN
  DELETE FROM entry_command_statuses WHERE session_key = NEW.session_key AND seq = NEW.seq;
  DELETE FROM pending_command_statuses WHERE session_key = NEW.session_key AND seq = NEW.seq;
END;
"""


def _outcomes(record: ChatMessage | SessionBackgroundRecord) -> Iterator[tuple[str, str]]:
    from core.tools._shell_status import background_command_statuses

    for command, status in background_command_statuses((record,)).items():
        # Only CommandManager knows which commands are still running. Ignore
        # late running observations, even across cursor or restart boundaries.
        if status != "running":
            yield command, status


def _insert(
    connection: sqlite3.Connection,
    session_key: int,
    seq: int,
    record: ChatMessage | SessionBackgroundRecord,
) -> None:
    for command, status in _outcomes(record):
        connection.execute(
            "INSERT INTO entry_command_statuses (session_key, seq, command_id, status) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(session_key, seq, command_id) DO NOTHING",
            (session_key, seq, command, status),
        )


def record(
    connection: sqlite3.Connection, session_key: int, seq: int, message: ChatMessage
) -> None:
    """Project a Note or Tool Result while the writer still has its plain text."""
    _insert(connection, session_key, seq, message)
    connection.execute(
        "DELETE FROM pending_command_statuses WHERE session_key = ? AND seq = ?",
        (session_key, seq),
    )


# Only legacy rows need their full body. Drive these joins from the entry
# keys so an empty pending set never touches any text.
_CANDIDATES = (
    "LEFT JOIN tool_calls AS c ON c.result_entry_key = e.entry_key "
    "CROSS JOIN entry_text AS t ON t.entry_key = e.entry_key "
    "WHERE ((e.role = 'tool' AND c.name IN (?, ?)) OR "
    "(e.role = 'note' AND (t.content_zstd IS NOT NULL OR instr(t.content, ?) > 0))) "
)


_PENDING_RECORDS = (
    "SELECT p.session_key, p.seq, e.role, c.name, t.content, t.content_zstd "
    "FROM pending_command_statuses AS p CROSS JOIN entries AS e "
    "ON e.session_key = p.session_key AND e.seq = p.seq "
    f"{_CANDIDATES}"
)


def _filters() -> tuple[str, ...]:
    from core.tools._shell_status import COMMAND_STATUS_NOTE_MARKER, COMMAND_STATUS_TOOL_NAMES

    return (*COMMAND_STATUS_TOOL_NAMES, COMMAND_STATUS_NOTE_MARKER)


def _project(connection: sqlite3.Connection, sql: str) -> None:
    for key, seq, role, name, plain, frame in connection.execute(sql, _filters()):
        _insert(
            connection, key, seq, SessionBackgroundRecord(role, name, decode_payload(plain, frame))
        )


def backfill(connection: sqlite3.Connection) -> None:
    """Extract the sparse facts once, streaming old bodies one at a time."""
    _project(
        connection,
        "SELECT e.session_key, e.seq, e.role, c.name, t.content, t.content_zstd "
        "FROM entries AS e JOIN sessions AS s ON s.session_key = e.session_key "
        f"{_CANDIDATES}"
        "AND e.superseded_at_seq IS NULL AND e.seq >= COALESCE(s.fork_point_seq, 0)",
    )


def reconcile_pending(connection: sqlite3.Connection) -> None:
    """On open, catch up with older writers without locking an up-to-date store."""
    if connection.execute("SELECT 1 FROM pending_command_statuses LIMIT 1").fetchone() is None:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        _project(connection, _PENDING_RECORDS)
        connection.execute("DELETE FROM pending_command_statuses")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _pending(rows: sqlite3.Cursor) -> Iterator[tuple[int, str, str]]:
    """An older writer may have committed more entries since this store opened."""
    for _, seq, role, name, plain, frame in rows:
        record = SessionBackgroundRecord(role, name, decode_payload(plain, frame))
        for command, status in _outcomes(record):
            yield seq, command, status


def read(
    connection: sqlite3.Connection, session_key: int, lower: int, upper: int
) -> dict[str, str]:
    """Take the latest terminal status per command in the requested range."""
    params = (session_key, lower, upper)
    events = connection.execute(
        "SELECT seq, command_id, status FROM entry_command_statuses "
        "WHERE session_key = ? AND seq >= ? AND seq < ? ORDER BY seq",
        params,
    )
    pending = connection.execute(
        f"{_PENDING_RECORDS}AND p.session_key = ? AND p.seq >= ? AND p.seq < ? ORDER BY p.seq",
        (*_filters(), *params),
    )
    return {
        command: status
        for _, command, status in merge(events, _pending(pending), key=lambda row: row[0])
    }
