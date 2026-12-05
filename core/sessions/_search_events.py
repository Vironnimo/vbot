"""Canonical transaction evidence for the disposable Session search index."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from core.sessions._store_lineage import segment_admits

_MAX_PENDING = 32_768
SESSION_PAYLOAD_REENCODING_KEY = "session_payload_reencoding"


@dataclass(frozen=True)
class SearchSource:
    revision: int
    token: str
    floor: int


def source_state(connection: sqlite3.Connection) -> SearchSource:
    row = connection.execute(
        "SELECT revision, token, floor FROM main.search_source_state WHERE singleton = 1"
    ).fetchone()
    return SearchSource(0, "", 0) if row is None else SearchSource(*row)


def release_changes(connection: sqlite3.Connection, revision: int) -> None:
    """Advance the floor after a complete, durable projection commit."""
    connection.execute("DELETE FROM search_source_changes WHERE revision <= ?", (revision,))
    connection.execute(
        "UPDATE search_source_state SET floor = max(floor, ?), "
        "pending = (SELECT COUNT(*) FROM search_source_changes) WHERE singleton = 1",
        (revision,),
    )


def reconcile_pending(connection: sqlite3.Connection) -> None:
    """Repair the bounded ledger count on open, including databases from older writers."""
    connection.execute(
        "UPDATE search_source_state SET pending = (SELECT COUNT(*) FROM search_source_changes) "
        "WHERE singleton = 1 AND pending != (SELECT COUNT(*) FROM search_source_changes)"
    )


def _trigger(name: str, event: str, condition: str, keys: str) -> str:
    # Changes are in canonical transactions and contain only integer keys. A
    # large or long-unconsumed change set becomes a rebuild obligation instead
    # of accumulating unbounded canonical metadata.
    return f"""
CREATE TRIGGER {name} AFTER {event}
WHEN {condition}
BEGIN
  INSERT INTO search_source_state (singleton, revision, token, floor, pending)
  VALUES (1, 1, hex(randomblob(16)), 0, 0)
  ON CONFLICT(singleton) DO UPDATE SET revision = revision + 1, token = excluded.token;
  INSERT OR REPLACE INTO search_source_changes (entry_key, revision)
    SELECT changed.entry_key, s.revision FROM ({keys}) AS changed
    CROSS JOIN search_source_state AS s WHERE s.singleton = 1 LIMIT {_MAX_PENDING + 1};
  UPDATE search_source_state SET pending = pending + changes() WHERE singleton = 1;
  UPDATE search_source_state SET floor = revision, pending = 0
    WHERE singleton = 1 AND pending > {_MAX_PENDING};
  DELETE FROM search_source_changes
    WHERE revision <= (SELECT floor FROM search_source_state WHERE singleton = 1);
END;
"""


def _lineage_keys(segment: str) -> str:
    return (
        "SELECT e.entry_key FROM entries AS e WHERE e.searchable = 1 "
        f"AND e.superseded_at_seq IS NOT NULL AND ({segment_admits('e', segment)})"
    )


_OLD_LINEAGE = _lineage_keys("OLD")
_NEW_LINEAGE = _lineage_keys("NEW")

SEARCH_EVENTS_SCHEMA = (
    """
CREATE TABLE search_source_state (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  revision INTEGER NOT NULL,
  token TEXT NOT NULL,
  floor INTEGER NOT NULL,
  pending INTEGER NOT NULL
) STRICT;

CREATE TABLE search_source_changes (
  entry_key INTEGER PRIMARY KEY,
  revision INTEGER NOT NULL
) STRICT;

CREATE INDEX search_source_changes_by_revision ON search_source_changes (revision, entry_key);

-- Source triggers add every inserted or replaced key to pending via changes().
-- Offset that increment when a replacement only updates an existing key's revision.
CREATE TRIGGER search_change_replacement BEFORE INSERT ON search_source_changes
WHEN EXISTS (SELECT 1 FROM search_source_changes WHERE entry_key = NEW.entry_key)
BEGIN
  UPDATE search_source_state SET pending = pending - 1 WHERE singleton = 1;
END;
"""
    + _trigger(
        "search_entry_add",
        "INSERT ON entries",
        "NEW.searchable = 1",
        "SELECT NEW.entry_key AS entry_key",
    )
    + _trigger(
        "search_entry_remove",
        "DELETE ON entries",
        "OLD.searchable = 1",
        "SELECT OLD.entry_key AS entry_key",
    )
    + _trigger(
        "search_entry_change",
        "UPDATE OF role, searchable, superseded_at_seq, session_key, seq ON entries",
        "OLD.searchable = 1 OR NEW.searchable = 1",
        "SELECT NEW.entry_key AS entry_key",
    )
    + _trigger(
        "search_entry_text_change",
        "UPDATE OF content, search_text, content_zstd ON entry_text",
        "EXISTS (SELECT 1 FROM entries WHERE entry_key = NEW.entry_key AND searchable = 1) "
        "AND NOT EXISTS (SELECT 1 FROM kernel_meta "
        f"WHERE key = '{SESSION_PAYLOAD_REENCODING_KEY}')",
        "SELECT NEW.entry_key AS entry_key",
    )
    + _trigger(
        "search_entry_text_add",
        "INSERT ON entry_text",
        "EXISTS (SELECT 1 FROM entries WHERE entry_key = NEW.entry_key AND searchable = 1)",
        "SELECT NEW.entry_key AS entry_key",
    )
    + _trigger(
        "search_entry_text_remove",
        "DELETE ON entry_text",
        "EXISTS (SELECT 1 FROM entries WHERE entry_key = OLD.entry_key AND searchable = 1)",
        "SELECT OLD.entry_key AS entry_key",
    )
    + _trigger(
        "search_lineage_add", "INSERT ON session_lineage", f"EXISTS ({_NEW_LINEAGE})", _NEW_LINEAGE
    )
    + _trigger(
        "search_lineage_remove",
        "DELETE ON session_lineage",
        f"EXISTS ({_OLD_LINEAGE})",
        _OLD_LINEAGE,
    )
    + _trigger(
        "search_lineage_change",
        "UPDATE OF ancestor_key, from_seq, upto_seq, as_of_seq ON session_lineage",
        f"EXISTS ({_OLD_LINEAGE}) OR EXISTS ({_NEW_LINEAGE})",
        f"{_OLD_LINEAGE} UNION {_NEW_LINEAGE}",
    )
)
