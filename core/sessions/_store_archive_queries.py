"""Read archive entries, payload trees, membership and pending work in one snapshot."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

from core.computers.ssh import SshDirectory
from core.sessions import (
    _store_retarget,
    _store_values,
)
from core.sessions._archive_types import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_OWNER_GROUP,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ArchiveEntry,
    ArchiveEntryCursor,
    ArchiveEntryFilter,
    ArchiveEntryPage,
    ArchiveMember,
    ArchiveScope,
    ArchiveTree,
)
from core.sessions._types import SessionAddress, SessionWorkingProject
from core.sessions.errors import (
    SessionStoreCorruptError,
)

# Whether the member ``s`` of the entry row ``m`` is a review fork of another member:
# it followed that member into the entry and keeps its own Session id on restore.
_MEMBER_REVIEW_FORK = (
    "EXISTS (SELECT 1 FROM sessions AS p JOIN archive_entry_sessions AS pm "
    "ON pm.session_key = p.session_key AND pm.entry_key = m.entry_key "
    f"WHERE {_store_values._review_fork_of('s', 'p')})"
)
# Agent and Project payloads name their scope even when recovery found no
# Sessions and therefore recorded no Session scope. Keep page() in sync.
_ENTRY_COLUMNS = (
    "e.entry_key, e.entry_id, e.kind, e.state, e.subject_id, "
    f"CASE WHEN e.kind = '{ARCHIVE_KIND_PROJECT}' THEN e.subject_id ELSE e.project_id END AS project_id, "
    f"CASE WHEN e.kind = '{ARCHIVE_KIND_AGENT}' THEN e.subject_id ELSE e.agent_id END AS agent_id, "
    "e.owner_name, e.archived_at, e.retention_start, e.origin, e.cleanup_pending, e.facts_json, "
    f"CASE e.kind WHEN '{ARCHIVE_KIND_SESSION}' THEN ("
    "SELECT COALESCE(NULLIF(s.title, ''), s.auto_title) FROM archive_entry_sessions AS m "
    "JOIN sessions AS s ON s.session_key = m.session_key WHERE m.entry_key = e.entry_key "
    "ORDER BY m.session_key LIMIT 1) "
    f"WHEN '{ARCHIVE_KIND_OWNER_GROUP}' THEN (SELECT g.title FROM temporary_group_titles AS g "
    "WHERE g.owner_name = e.owner_name AND g.group_id = e.subject_id) END AS subject_title, "
    "(SELECT COUNT(*) FROM archive_entry_sessions AS m WHERE m.entry_key = e.entry_key) "
    "AS session_count, "
    "(SELECT COUNT(*) FROM archive_entry_sessions AS m "
    "JOIN sessions AS s ON s.session_key = m.session_key "
    f"WHERE m.entry_key = e.entry_key AND {_MEMBER_REVIEW_FORK}) AS review_fork_count"
)


def _facts(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(str(row["facts_json"]))
    except json.JSONDecodeError as exc:
        raise SessionStoreCorruptError(f"invalid facts of archive entry {row['entry_id']}") from exc
    if not isinstance(value, dict):
        raise SessionStoreCorruptError(f"invalid facts of archive entry {row['entry_id']}")
    return value


def _entries(
    connection: sqlite3.Connection, rows: Sequence[sqlite3.Row]
) -> tuple[ArchiveEntry, ...]:
    """Decode entry rows, reading the trees of all of them in one indexed statement."""
    if not rows:
        return ()
    keys = [int(row["entry_key"]) for row in rows]
    trees: dict[int, list[ArchiveTree]] = {key: [] for key in keys}
    for tree in connection.execute(
        "SELECT t.entry_key, t.path, t.role, t.source_path FROM archive_entry_trees AS t "
        "WHERE t.entry_key IN (SELECT value FROM json_each(?)) ORDER BY t.entry_key, t.path",
        (_store_values._key_list(keys),),
    ):
        trees[int(tree["entry_key"])].append(
            ArchiveTree(str(tree["path"]), str(tree["role"]), tree["source_path"])
        )
    return tuple(
        ArchiveEntry(
            entry_key=int(row["entry_key"]),
            entry_id=str(row["entry_id"]),
            kind=str(row["kind"]),
            state=str(row["state"]),
            subject_id=str(row["subject_id"]),
            project_id=str(row["project_id"]),
            agent_id=str(row["agent_id"]),
            owner_name=None if row["owner_name"] is None else str(row["owner_name"]),
            archived_at=str(row["archived_at"]),
            retention_start=str(row["retention_start"]),
            origin=str(row["origin"]),
            cleanup_pending=bool(row["cleanup_pending"]),
            facts=_facts(row),
            trees=tuple(trees[int(row["entry_key"])]),
            session_count=int(row["session_count"]),
            review_fork_count=int(row["review_fork_count"]),
            subject_title=row["subject_title"],
        )
        for row in rows
    )


def entry_by_id(connection: sqlite3.Connection, entry_id: str) -> ArchiveEntry | None:
    row = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e WHERE e.entry_id = ?", (entry_id,)
    ).fetchone()
    return None if row is None else _entries(connection, [row])[0]


def entry_by_key(connection: sqlite3.Connection, entry_key: int) -> ArchiveEntry | None:
    row = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e WHERE e.entry_key = ?", (entry_key,)
    ).fetchone()
    return None if row is None else _entries(connection, [row])[0]


def _scope_predicate(scope: ArchiveScope) -> tuple[str, tuple[Any, ...]]:
    if scope.project_id is None and scope.agent_id:
        ids = (scope.agent_id, *scope.private_agent_ids)
        placeholders = ", ".join("?" for _ in ids)
        return f"s.project_id = '' AND s.agent_id IN ({placeholders}) AND s.state = 'live'", ids
    if scope.project_id and scope.agent_id is None:
        return "s.project_id = ? AND s.state = 'live'", (scope.project_id,)
    raise ValueError("an archive scope names an Identity Agent or a Project")


def _scope_members(
    connection: sqlite3.Connection, scope: ArchiveScope, *, idle: bool = False
) -> list[sqlite3.Row]:
    """Live scope members and their review followers, in one canonical read."""
    where, params = _scope_predicate(scope)
    running = (
        " AND NOT EXISTS (SELECT 1 FROM runs AS r "
        "WHERE r.session_key = f.session_key AND r.status = 'running')"
        if idle
        else ""
    )
    return list(
        connection.execute(
            "WITH RECURSIVE members (session_key) AS ("
            f"SELECT s.session_key FROM sessions AS s WHERE {where} UNION "
            "SELECT f.session_key FROM members AS m "
            "JOIN sessions AS p ON p.session_key = m.session_key "
            f"JOIN sessions AS f ON {_store_values._review_fork_of('f', 'p')} "
            f"WHERE f.state = 'live'{running}) "
            "SELECT s.session_key, s.project_id, s.agent_id, s.session_id "
            "FROM members AS m JOIN sessions AS s ON s.session_key = m.session_key "
            "ORDER BY s.session_key",
            params,
        )
    )


def scope_addresses(
    connection: sqlite3.Connection, scope: ArchiveScope
) -> tuple[SessionAddress, ...]:
    """Sessions whose work must be guarded before archiving an Agent or Project."""
    return tuple(_store_values._address(row) for row in _scope_members(connection, scope))


def pending_current_repair(connection: sqlite3.Connection, agent_id: str, session_id: str) -> bool:
    """Only archived Sessions whose Identity Agent survives need a new current pointer."""
    return (
        connection.execute(
            "SELECT 1 FROM sessions AS s "
            "JOIN archive_entry_sessions AS m ON m.session_key = s.session_key "
            "JOIN archive_entries AS e ON e.entry_key = m.entry_key "
            f"WHERE {_store_retarget.archived_identity_session('s')} "
            "AND s.session_id = ? AND e.cleanup_pending = 1 "
            "AND NOT EXISTS (SELECT 1 FROM sessions AS live WHERE live.state = 'live' "
            "AND live.project_id = '' AND live.agent_id = s.agent_id AND live.session_id = s.session_id) "
            "LIMIT 1",
            (agent_id, session_id),
        ).fetchone()
        is not None
    )


def page(
    connection: sqlite3.Connection,
    filters: ArchiveEntryFilter,
    cursor: ArchiveEntryCursor | None,
    limit: int,
) -> ArchiveEntryPage:
    """One page of entries, newest first, after ``cursor``.

    Scope and kind filters have dedicated indexes alongside the global
    archive order.
    """
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid archive page limit")
    clauses: list[str] = []
    params: list[Any] = []
    if filters.project_id is not None and filters.agent_id is not None:
        clauses.append("e.project_id = ? AND e.agent_id = ?")
        params.extend((filters.project_id, filters.agent_id))
    elif filters.project_id is not None:
        clauses.append("(e.project_id = ? OR (e.kind = ? AND e.subject_id = ?))")
        params.extend((filters.project_id, ARCHIVE_KIND_PROJECT, filters.project_id))
    elif filters.agent_id is not None:
        clauses.append(
            "((e.project_id = '' AND e.agent_id = ?) OR (e.kind = ? AND e.subject_id = ?))"
        )
        params.extend((filters.agent_id, ARCHIVE_KIND_AGENT, filters.agent_id))
    if filters.kind is not None:
        clauses.append("e.kind = ?")
        params.append(filters.kind)
    if cursor is not None:
        clauses.append("(e.archived_at, e.entry_id) < (?, ?)")
        params.extend((cursor.archived_at, cursor.entry_id))
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    rows = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e {where}"
        "ORDER BY e.archived_at DESC, e.entry_id DESC LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    entries = _entries(connection, rows[:limit])
    next_cursor = (
        ArchiveEntryCursor(entries[-1].archived_at, entries[-1].entry_id)
        if len(rows) > limit
        else None
    )
    return ArchiveEntryPage(entries, next_cursor)


def members(
    connection: sqlite3.Connection, entry_key: int, limit: int | None, offset: int = 0
) -> tuple[ArchiveMember, ...]:
    """The first ``limit`` member Sessions of an entry (all for ``None``), in archive order."""
    rows = connection.execute(
        "SELECT s.project_id, s.agent_id, s.session_id, s.generation_id, s.title, s.auto_title, "
        f"s.created_at, s.last_activity_at, {_MEMBER_REVIEW_FORK} AS review_fork "
        "FROM archive_entry_sessions AS m "
        "JOIN sessions AS s ON s.session_key = m.session_key WHERE m.entry_key = ? "
        "ORDER BY m.session_key LIMIT ? OFFSET ?",
        (entry_key, -1 if limit is None else limit, offset),
    ).fetchall()
    return tuple(
        ArchiveMember(
            address=_store_values._address(row),
            generation_id=str(row["generation_id"]),
            title=row["title"] or row["auto_title"],
            created_at=str(row["created_at"]),
            last_activity_at=str(row["last_activity_at"]),
            review_fork=bool(row["review_fork"]),
        )
        for row in rows
    )


def member_working_locations(
    connection: sqlite3.Connection, entry_key: int
) -> tuple[SessionWorkingProject, ...]:
    rows = connection.execute(
        "SELECT DISTINCT COALESCE(NULLIF(s.project_id, ''), s.working_project_id), s.ssh_directory_json "
        "FROM archive_entry_sessions AS m JOIN sessions AS s USING (session_key) "
        "WHERE m.entry_key = ? AND NOT EXISTS (SELECT 1 FROM session_working_project_archives a "
        "WHERE a.session_key = s.session_key)",
        (entry_key,),
    )
    return tuple(
        SessionWorkingProject(
            project_id,
            ssh_directory=SshDirectory.from_dict(json.loads(raw)) if raw is not None else None,
        )
        for project_id, raw in rows
    )


def member_agent_overrides(
    connection: sqlite3.Connection, entry_key: int
) -> tuple[dict[str, Any], ...]:
    rows = connection.execute(
        "SELECT s.agent_overrides_json FROM archive_entry_sessions AS m "
        "JOIN sessions AS s ON s.session_key = m.session_key "
        "WHERE m.entry_key = ? AND s.agent_overrides_json IS NOT NULL",
        (entry_key,),
    )
    return tuple(
        _store_values._json_from_payload(row[0], "Session agent overrides") for row in rows
    )


def holds_one_session(connection: sqlite3.Connection, entry_key: int) -> bool:
    """Whether the entry holds exactly one Session besides its review forks."""
    rows = connection.execute(
        "SELECT 1 FROM archive_entry_sessions AS m "
        "JOIN sessions AS s ON s.session_key = m.session_key "
        f"WHERE m.entry_key = ? AND NOT {_MEMBER_REVIEW_FORK} LIMIT 2",
        (entry_key,),
    ).fetchall()
    return len(rows) == 1


def is_recorded(connection: sqlite3.Connection, directory: str) -> bool:
    """Whether an entry records ``directory`` or a tree inside it, or a tree that holds it."""
    if (
        connection.execute(
            "SELECT 1 FROM archive_entry_trees WHERE path = ? OR (path > ? AND path < ?) LIMIT 1",
            (directory, f"{directory}/", f"{directory}0"),
        ).fetchone()
        is not None
    ):
        return True
    parts = directory.split("/")
    ancestors = ["/".join(parts[:index]) for index in range(1, len(parts))]
    return bool(ancestors) and (
        connection.execute(
            "SELECT 1 FROM archive_entry_trees WHERE path IN (SELECT value FROM json_each(?)) LIMIT 1",
            (_store_values._json_list(ancestors),),
        ).fetchone()
        is not None
    )


def unsettled(connection: sqlite3.Connection) -> tuple[ArchiveEntry, ...]:
    """Entries an interrupted operation left behind, oldest first."""
    rows = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e "
        "WHERE e.state <> 'archived' OR e.cleanup_pending = 1 ORDER BY e.state, e.entry_key"
    ).fetchall()
    return _entries(connection, sorted(rows, key=lambda row: int(row["entry_key"])))


def pending_purges(connection: sqlite3.Connection) -> tuple[ArchiveEntry, ...]:
    """Started purges and expired Ephemeral Session entries awaiting their purge."""
    rows = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e "
        "WHERE e.state = 'purging' OR (e.state = 'archived' AND e.kind = 'session' "
        "AND json_extract(e.facts_json, '$.ephemeral_expiry') = 1) ORDER BY e.entry_key"
    ).fetchall()
    return _entries(connection, rows)


def due(
    connection: sqlite3.Connection, before: str, after: ArchiveEntry | None, limit: int
) -> tuple[ArchiveEntry, ...]:
    """``archived`` entries whose retention started at or before ``before``, oldest first.

    With ``after``, the walk continues behind that entry.
    """
    clauses = ["e.state = 'archived'", "e.retention_start <= ?"]
    params: list[Any] = [before]
    if after is not None:
        clauses.append("(e.retention_start, e.entry_key) > (?, ?)")
        params.extend((after.retention_start, after.entry_key))
    rows = connection.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM archive_entries AS e WHERE {' AND '.join(clauses)} "
        "ORDER BY e.retention_start, e.entry_key LIMIT ?",
        (*params, limit),
    ).fetchall()
    return _entries(connection, rows)


def identity_agent_entry_ids(connection: sqlite3.Connection, agent_id: str) -> tuple[str, ...]:
    """The entries an Identity Agent rename from or to ``agent_id`` changes, oldest first.

    Those that hold archived Sessions following a rename of the Agent
    (``_store_retarget.archived_identity_session``) and its ``session`` entries.
    """
    rows = connection.execute(
        "SELECT e.entry_id FROM archive_entries AS e "
        "WHERE (e.kind = ? AND e.project_id = '' AND e.agent_id = ?) "
        "OR e.entry_key IN (SELECT m.entry_key FROM archive_entry_sessions AS m "
        "JOIN sessions AS s ON s.session_key = m.session_key "
        f"WHERE {_store_retarget.archived_identity_session('s')}) "
        "ORDER BY e.entry_key",
        (ARCHIVE_KIND_SESSION, agent_id, agent_id),
    ).fetchall()
    return tuple(str(row[0]) for row in rows)


def newest_entry_id(connection: sqlite3.Connection, kind: str, subject_id: str) -> str | None:
    """The newest entry archiving ``subject_id`` as ``kind``, or ``None``."""
    # Otherwise SQLite may walk every entry of this kind in date order for a missing subject.
    row = connection.execute(
        "SELECT entry_id FROM archive_entries INDEXED BY archive_entries_by_subject "
        "WHERE kind = ? AND subject_id = ? "
        "ORDER BY archived_at DESC, entry_id DESC LIMIT 1",
        (kind, subject_id),
    ).fetchone()
    return None if row is None else str(row[0])


def agent_entry_ids(connection: sqlite3.Connection, agent_id: str) -> tuple[str, ...]:
    """Entries holding an Agent's tree, including private members, newest first."""
    rows = connection.execute(
        "SELECT e.entry_id FROM archive_entries AS e WHERE e.kind = ? AND "
        "(e.subject_id = ? OR EXISTS (SELECT 1 FROM archive_entry_trees AS t "
        "WHERE t.entry_key = e.entry_key AND t.role = 'private_agent' AND t.source_path = ?)) "
        "ORDER BY e.archived_at DESC, e.entry_id DESC",
        (ARCHIVE_KIND_AGENT, agent_id, f"agents/{agent_id}"),
    ).fetchall()
    return tuple(str(row[0]) for row in rows)
