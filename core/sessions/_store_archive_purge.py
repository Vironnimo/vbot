"""Remove archived Sessions and finish the purge of their archive entry."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from core.sessions import (
    _store_mutations,
)
from core.sessions._archive_types import (
    ARCHIVE_KIND_OWNER_GROUP,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_PURGING,
    ArchiveEntry,
)
from core.sessions._store_archive import _require_session_secrets_clean, _require_state
from core.sessions._store_archive_queries import entry_by_id, entry_by_key
from core.sessions.errors import (
    ArchiveEntryBusyError,
    ArchiveEntryNotFoundError,
)


def delete_empty_owner_group_entries(
    connection: sqlite3.Connection, *, owner_name: str, group_id: str
) -> int:
    """Delete this group's ``owner_group`` entries that no longer hold a Session."""
    return int(
        connection.execute(
            "DELETE FROM archive_entries WHERE kind = ? AND subject_id = ? AND owner_name = ? "
            "AND NOT EXISTS (SELECT 1 FROM archive_entry_sessions AS m "
            "WHERE m.entry_key = archive_entries.entry_key)",
            (ARCHIVE_KIND_OWNER_GROUP, group_id, owner_name),
        ).rowcount
    )


def begin_purge(
    connection: sqlite3.Connection,
    entry_id: str,
    *,
    check: Callable[[ArchiveEntry], None] | None = None,
) -> ArchiveEntry:
    """Claim an ``archived`` entry for deletion; a ``purging`` one is resumed."""
    entry = entry_by_id(connection, entry_id)
    if entry is None:
        raise ArchiveEntryNotFoundError(entry_id)
    _require_session_secrets_clean(entry)
    if entry.state == ARCHIVE_STATE_PURGING:
        return entry
    _require_state(connection, entry.entry_key, ARCHIVE_STATE_ARCHIVED)
    if check is not None:
        check(entry)
    connection.execute(
        "UPDATE archive_entries SET state = ? WHERE entry_key = ?",
        (ARCHIVE_STATE_PURGING, entry.entry_key),
    )
    claimed = entry_by_key(connection, entry.entry_key)
    assert claimed is not None
    return claimed


def purge_next_session(connection: sqlite3.Connection, entry_key: int) -> bool:
    """Delete the member with the highest key of a ``purging`` entry; ``False`` when none remain.

    Forks always have larger keys than their sources, so a member's fork inside
    the same entry goes first and is never materialized only to be deleted.
    """
    _require_state(connection, entry_key, ARCHIVE_STATE_PURGING)
    row = connection.execute(
        "SELECT session_key FROM archive_entry_sessions WHERE entry_key = ? "
        "ORDER BY session_key DESC LIMIT 1",
        (entry_key,),
    ).fetchone()
    if row is None:
        return False
    _store_mutations.delete_session(connection, int(row[0]))
    return True


def finish_purge(connection: sqlite3.Connection, entry_key: int) -> None:
    """Delete a ``purging`` entry whose Sessions are gone, with its tree records.

    An Extension group's title goes with it once no Session of that group remains.
    """
    row = connection.execute(
        "SELECT entry_id, kind, state, subject_id, owner_name FROM archive_entries WHERE entry_key = ?",
        (entry_key,),
    ).fetchone()
    if row is None:
        return
    if str(row["state"]) != ARCHIVE_STATE_PURGING:
        raise ArchiveEntryBusyError(str(row["entry_id"]), str(row["state"]))
    if connection.execute(
        "SELECT 1 FROM archive_entry_sessions WHERE entry_key = ? LIMIT 1", (entry_key,)
    ).fetchone():
        raise ArchiveEntryBusyError(str(row["entry_id"]), ARCHIVE_STATE_PURGING)
    if str(row["kind"]) == ARCHIVE_KIND_OWNER_GROUP and row["owner_name"] is not None:
        connection.execute(
            "DELETE FROM temporary_group_titles WHERE owner_name = ? AND group_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM temporary_session_bindings "
            "WHERE owner_name = ? AND group_id = ?)",
            (row["owner_name"], row["subject_id"], row["owner_name"], row["subject_id"]),
        )
    connection.execute("DELETE FROM archive_entries WHERE entry_key = ?", (entry_key,))
