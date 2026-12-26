"""Archive entry creation, membership and shared state transition guards.

An entry, its Session membership and the archived state of its Sessions change
in one transaction. State transitions name the state they leave so competing
operations on one entry cannot both succeed.
"""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from core.sessions import (
    _store_mutations,
    _store_values,
    _store_visibility,
)
from core.sessions._archive_types import (
    ARCHIVE_KIND_OWNER_GROUP,
    ARCHIVE_KIND_SESSION,
    ARCHIVE_ORIGIN_OPERATION,
    ARCHIVE_ORIGIN_RECOVERED,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_ARCHIVING,
    ArchiveEntry,
    ArchiveEntryRef,
    ArchiveScope,
    ArchiveTree,
)
from core.sessions._store_archive_queries import _facts, _scope_members
from core.sessions._types import SessionAddress
from core.sessions.errors import (
    ArchiveEntryBusyError,
    ArchiveEntryNotFoundError,
    EphemeralSessionNotExpiredError,
)
from core.utils.ids import new_id
from core.utils.timestamps import utc_now_timestamp

_NoTrees: Callable[[str], Sequence[ArchiveTree]] = lambda _entry_id: ()  # noqa: E731


# -- Entry rows ----------------------------------------------------------------


def _facts_json(facts: Mapping[str, Any]) -> str:
    return _store_values._json_object(dict(facts), "archive entry facts")


def insert_entry(
    connection: sqlite3.Connection,
    *,
    kind: str,
    state: str,
    subject_id: str,
    archived_at: str,
    retention_start: str,
    project_id: str = "",
    agent_id: str = "",
    owner_name: str | None = None,
    origin: str = ARCHIVE_ORIGIN_OPERATION,
    cleanup_pending: bool = False,
    facts: Mapping[str, Any] | None = None,
    trees: Callable[[str], Sequence[ArchiveTree]] = _NoTrees,
    entry_id: str | None = None,
) -> ArchiveEntryRef:
    """Insert one entry under a freshly claimed ``arc_`` id, with its payload trees.

    ``trees`` receives the claimed id, because new payloads live under
    ``archive/entries/<entry_id>/``. A tree path another entry already records
    raises: no two entries ever share a payload. A given ``entry_id`` is kept
    when it is free.
    """
    facts_json = _facts_json(facts or {})
    claimed: list[int] = []

    def claim(candidate: str) -> bool:
        cursor = connection.execute(
            "INSERT INTO archive_entries (entry_id, kind, state, subject_id, project_id, agent_id, "
            "owner_name, archived_at, retention_start, origin, cleanup_pending, facts_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (entry_id) DO NOTHING",
            (
                candidate,
                kind,
                state,
                subject_id,
                project_id,
                agent_id,
                owner_name,
                archived_at,
                retention_start,
                origin,
                int(cleanup_pending),
                facts_json,
            ),
        )
        if cursor.rowcount != 1 or cursor.lastrowid is None:
            return False
        claimed.append(int(cursor.lastrowid))
        return True

    if entry_id is None or not claim(entry_id):
        entry_id = new_id("arc", claim=claim)
    entry_key = claimed[-1]
    for tree in trees(entry_id):
        connection.execute(
            "INSERT INTO archive_entry_trees (path, entry_key, role, source_path) VALUES (?, ?, ?, ?)",
            (tree.path, entry_key, tree.role, tree.source_path),
        )
    return ArchiveEntryRef(entry_key, entry_id)


def _require_state(connection: sqlite3.Connection, entry_key: int, state: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT entry_key, entry_id, kind, state, facts_json FROM archive_entries WHERE entry_key = ?",
        (entry_key,),
    ).fetchone()
    if row is None:
        raise ArchiveEntryNotFoundError(f"#{entry_key}")
    if str(row["state"]) != state:
        raise ArchiveEntryBusyError(str(row["entry_id"]), str(row["state"]))
    return cast(sqlite3.Row, row)


def _merged_facts(row: sqlite3.Row, patch: Mapping[str, Any] | None) -> str:
    facts = _facts(row)
    if patch:
        facts.update(patch)
    return _facts_json(facts)


def _require_session_secrets_clean(entry: ArchiveEntry) -> None:
    if entry.facts.get("session_secrets_pending") is True:
        raise ArchiveEntryBusyError(
            entry.entry_id, entry.state, reason="Session Secret cleanup is pending."
        )


def update_facts(connection: sqlite3.Connection, entry_key: int, patch: Mapping[str, Any]) -> None:
    """Merge ``patch`` into an entry's facts, keeping every other key."""
    row = connection.execute(
        "SELECT entry_id, facts_json FROM archive_entries WHERE entry_key = ?", (entry_key,)
    ).fetchone()
    if row is None:
        raise ArchiveEntryNotFoundError(f"#{entry_key}")
    connection.execute(
        "UPDATE archive_entries SET facts_json = ? WHERE entry_key = ?",
        (_merged_facts(row, patch), entry_key),
    )


# -- Archive ---------------------------------------------------------------------


def begin(
    connection: sqlite3.Connection,
    kind: str,
    *,
    subject_id: str,
    project_id: str = "",
    agent_id: str = "",
    facts: Mapping[str, Any] | None = None,
    trees: Callable[[str], Sequence[ArchiveTree]] = _NoTrees,
) -> ArchiveEntryRef:
    """Record an archive about to move files: state ``archiving``, Sessions still live."""
    now = utc_now_timestamp()
    return insert_entry(
        connection,
        kind=kind,
        state=ARCHIVE_STATE_ARCHIVING,
        subject_id=subject_id,
        project_id=project_id,
        agent_id=agent_id,
        archived_at=now,
        retention_start=now,
        facts=facts,
        trees=trees,
    )


def _archive_members(connection: sqlite3.Connection, entry_key: int, now: str) -> None:
    # An explicit archive retires an unfinished Takeover. Restoring the same
    # generation must not unexpectedly resume its optional user task.
    connection.execute(
        "DELETE FROM session_takeovers WHERE session_key IN "
        "(SELECT session_key FROM archive_entry_sessions WHERE entry_key = ?)",
        (entry_key,),
    )
    connection.execute(
        "UPDATE sessions SET state = 'archived', archived_at = ?, state_revision = state_revision + 1 "
        "WHERE state = 'live' AND session_key IN "
        "(SELECT session_key FROM archive_entry_sessions WHERE entry_key = ?)",
        (now, entry_key),
    )


def commit_scope(
    connection: sqlite3.Connection,
    entry_key: int,
    scope: ArchiveScope,
    *,
    facts: Mapping[str, Any] | None = None,
    cleanup_pending: bool = False,
) -> int:
    """Archive every live Session of ``scope`` into an ``archiving`` entry; return how many.

    The membership rows, the archived Sessions and the entry's move to
    ``archived`` commit together. Owner-managed Sessions in the scope refuse the
    whole commit. A Project also freezes its Identity Sessions' Working Project
    associations, including archived Sessions but not an older incarnation's users.
    """
    row = _require_state(connection, entry_key, ARCHIVE_STATE_ARCHIVING)
    keys = [int(member["session_key"]) for member in _scope_members(connection, scope, idle=True)]
    encoded_keys = _store_values._key_list(keys)
    _store_values._reject_owner_managed_scope_mutation(
        connection, "s.session_key IN (SELECT value FROM json_each(?))", (encoded_keys,)
    )
    now = utc_now_timestamp()
    count = connection.execute(
        "INSERT INTO archive_entry_sessions (session_key, entry_key) "
        "SELECT value, ? FROM json_each(?)",
        (entry_key, encoded_keys),
    ).rowcount
    if scope.project_id is not None:
        connection.execute(
            "INSERT OR IGNORE INTO session_working_project_archives (session_key, archive_id) "
            "SELECT session_key, ? FROM sessions WHERE project_id = '' AND working_project_id = ?",
            (row["entry_id"], scope.project_id),
        )
        facts = {**(facts or {}), "working_project_provenance": True}
    _archive_members(connection, entry_key, now)
    connection.execute(
        "UPDATE archive_entries SET state = ?, archived_at = ?, retention_start = ?, "
        "cleanup_pending = ?, facts_json = ? WHERE entry_key = ?",
        (
            ARCHIVE_STATE_ARCHIVED,
            now,
            now,
            int(cleanup_pending),
            _merged_facts(row, facts),
            entry_key,
        ),
    )
    return int(count)


def abandon(connection: sqlite3.Connection, entry_key: int) -> None:
    """Delete an entry whose archive was rolled back; its Sessions never left ``live``."""
    connection.execute(
        "DELETE FROM archive_entries WHERE entry_key = ? AND state = ?",
        (entry_key, ARCHIVE_STATE_ARCHIVING),
    )


def finish_cleanup(connection: sqlite3.Connection, entry_key: int) -> None:
    connection.execute(
        "UPDATE archive_entries SET cleanup_pending = 0 WHERE entry_key = ?", (entry_key,)
    )


def archive_session(
    connection: sqlite3.Connection,
    address: SessionAddress,
    facts: Mapping[str, Any] | None,
    *,
    cleanup_pending: bool = False,
    ephemeral_idle_before: str | None = None,
) -> ArchiveEntryRef:
    """Archive one live Session generation as its own ``session`` entry.

    Its idle live review forks join the entry (``_store_mutations.review_forks``),
    so they leave, return and are purged with it.
    """
    state = _store_values._require_live(connection, address)
    _store_values._reject_owner_managed_mutation(connection, state)
    if ephemeral_idle_before is not None and (
        not state["list_visibility_mask"] & _store_visibility._LIST_VISIBILITY_EPHEMERAL
        or state["last_activity_at"] >= ephemeral_idle_before
    ):
        raise EphemeralSessionNotExpiredError
    now = utc_now_timestamp()
    project_id, agent_id, session_id = _store_values._scope(address)
    ref = insert_entry(
        connection,
        kind=ARCHIVE_KIND_SESSION,
        state=ARCHIVE_STATE_ARCHIVED,
        subject_id=session_id,
        project_id=project_id,
        agent_id=agent_id,
        archived_at=now,
        retention_start=now,
        facts=facts,
        cleanup_pending=cleanup_pending,
    )
    session_key = int(state["session_key"])
    keys = [
        session_key,
        *(
            int(row["session_key"])
            for row in _store_mutations.review_forks(connection, session_key, idle=True)
        ),
    ]
    connection.execute(
        "INSERT INTO archive_entry_sessions (session_key, entry_key) "
        "SELECT value, ? FROM json_each(?)",
        (ref.entry_key, _store_values._key_list(keys)),
    )
    _archive_members(connection, ref.entry_key, now)
    return ref


def archive_owner_group(
    connection: sqlite3.Connection, *, owner_name: str, group_id: str, reason: str
) -> tuple[int, ArchiveEntryRef | None]:
    """Archive one owner group's live bound Sessions as an ``owner_group`` entry.

    Returns how many Sessions it archived and the entry, or ``(0, None)`` when the
    group has no live Session. Bindings, titles, receipts and Run records stay.
    """
    keys = [
        int(row[0])
        for row in connection.execute(
            "SELECT s.session_key FROM temporary_session_bindings AS b "
            "JOIN sessions AS s ON s.session_key = b.session_key "
            "WHERE b.owner_name = ? AND b.group_id = ? AND s.state = 'live' ORDER BY s.session_key",
            (owner_name, group_id),
        )
    ]
    if not keys:
        return 0, None
    now = utc_now_timestamp()
    ref = insert_entry(
        connection,
        kind=ARCHIVE_KIND_OWNER_GROUP,
        state=ARCHIVE_STATE_ARCHIVED,
        subject_id=group_id,
        owner_name=owner_name,
        archived_at=now,
        retention_start=now,
        facts={"reason": reason},
    )
    connection.execute(
        "INSERT INTO archive_entry_sessions (session_key, entry_key) "
        "SELECT value, ? FROM json_each(?)",
        (ref.entry_key, _store_values._key_list(keys)),
    )
    _archive_members(connection, ref.entry_key, now)
    return len(keys), ref


def adopt_payload(
    connection: sqlite3.Connection,
    entry_id: str,
    kind: str,
    *,
    subject_id: str,
    archived_at: str,
    trees: Sequence[ArchiveTree],
    facts: Mapping[str, Any] | None = None,
) -> ArchiveEntryRef:
    """Record a payload without an entry as a ``recovered`` entry that holds no Session.

    Its retention clock starts now.
    """
    return insert_entry(
        connection,
        kind=kind,
        state=ARCHIVE_STATE_ARCHIVED,
        subject_id=subject_id,
        archived_at=archived_at,
        retention_start=utc_now_timestamp(),
        origin=ARCHIVE_ORIGIN_RECOVERED,
        facts=facts,
        trees=lambda _entry_id: trees,
        entry_id=entry_id,
    )
