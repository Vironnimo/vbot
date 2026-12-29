"""Live Session discovery, Working Projects, descriptors and history revisions."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from core.sessions import _store_metadata, _store_values, _store_visibility
from core.sessions._types import (
    SessionAddress,
    SessionDescriptorSource,
    SessionHistoryRevision,
    SessionWorkingProject,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.sessions._types import SessionRecallVisibility


_DESCRIPTOR_SOURCE_BATCH_SIZE = 900

ARCHIVED_WORKING_PROJECT = (
    "EXISTS(SELECT 1 FROM session_working_project_archives a WHERE a.session_key = s.session_key)"
)


def exists(connection: sqlite3.Connection, address: SessionAddress) -> bool:
    """Probe the live address index for one Session."""
    return (
        connection.execute(
            "SELECT 1 FROM sessions WHERE project_id = ? AND agent_id = ? AND session_id = ? "
            "AND state = 'live'",
            _store_values._scope(address),
        ).fetchone()
        is not None
    )


def latest_side_chat(
    connection: sqlite3.Connection, source: SessionAddress
) -> tuple[str, SessionAddress | None]:
    """Return the latest child and its generation, or the source generation for a draft."""
    state = _store_values._require_live(connection, source)
    _store_values._reject_owner_managed_mutation(connection, state)
    child = connection.execute(
        "SELECT project_id, agent_id, session_id, generation_id FROM sessions WHERE fork_parent_key = ? "
        "AND state = 'live' AND project_id = ? AND agent_id = ? "
        "AND json_type(metadata_json, '$.side_chat') = 'true' "
        "ORDER BY session_key DESC LIMIT 1",
        (state["session_key"], source.project_id or "", source.agent_id),
    ).fetchone()
    if child is None:
        return str(state["generation_id"]), None
    return str(child["generation_id"]), _store_values._address(child)


def working_project(
    connection: sqlite3.Connection, address: SessionAddress
) -> SessionWorkingProject:
    """Read the Working Project and its archive binding in one live snapshot."""
    row = connection.execute(
        "SELECT s.project_id, s.working_project_id, s.ssh_directory_json, s.generation_id, "
        f"{ARCHIVED_WORKING_PROJECT} AS archived FROM sessions s "
        "WHERE s.project_id = ? AND s.agent_id = ? AND s.session_id = ? AND s.state = 'live'",
        _store_values._scope(address),
    ).fetchone()
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    ssh_directory = None
    if row["ssh_directory_json"] is not None:
        from core.computers.ssh import SshDirectory

        ssh_directory = SshDirectory.from_dict(
            _store_values._json_from_payload(row["ssh_directory_json"], "Session SSH directory")
        )
    return SessionWorkingProject(
        ssh_directory=ssh_directory,
        generation_id=str(row["generation_id"]),
        project_id=_store_metadata._working_project_from_state(row),
        archived=bool(row["archived"]),
    )


# Three bound values per address keep one batch well below SQLite's variable limit.
_EXISTING_ADDRESS_BATCH_SIZE = 300


def existing_addresses(
    connection: sqlite3.Connection,
    addresses: Sequence[SessionAddress],
    *,
    personal_only: bool = False,
) -> set[SessionAddress]:
    """Return the live subset of *addresses*, one indexed statement per batch."""
    visibility = (
        f" AND {_store_visibility._session_list_listable_sql()} AND {_store_visibility._PERSONAL_CHAT_SQL}"
        if personal_only
        else ""
    )
    wanted = list(dict.fromkeys(addresses))
    found: set[SessionAddress] = set()
    for batch in batched(wanted, _EXISTING_ADDRESS_BATCH_SIZE, strict=False):
        rows = connection.execute(
            "SELECT project_id, agent_id, session_id FROM sessions AS s WHERE state = 'live' "
            "AND (project_id, agent_id, session_id) IN (VALUES "
            + ", ".join("(?, ?, ?)" for _ in batch)
            + ")"
            + visibility,
            [value for address in batch for value in _store_values._scope(address)],
        ).fetchall()
        found.update(_store_values._address(row) for row in rows)
    return found


def live_addresses_with_metadata_field(
    connection: sqlite3.Connection, key: str, field: str, value: str
) -> dict[SessionAddress, str]:
    """Return matching addresses and their generations in one snapshot."""
    if not key.isidentifier() or not field.isidentifier():
        raise ValueError(f"invalid Session metadata path: {key}.{field}")
    rows = connection.execute(
        "SELECT project_id, agent_id, session_id, generation_id FROM sessions WHERE state = 'live' "
        "AND json_extract(metadata_json, ?) = ? ORDER BY session_key",
        (f"$.{key}.{field}", value),
    ).fetchall()
    return {_store_values._address(row): str(row["generation_id"]) for row in rows}


def _by_scope(addresses: Sequence[SessionAddress]) -> dict[tuple[str, str], list[str]]:
    by_scope: dict[tuple[str, str], list[str]] = {}
    for address in addresses:
        by_scope.setdefault((address.project_id or "", address.agent_id), []).append(
            address.session_id
        )
    return by_scope


def descriptor_sources(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress]
) -> Callable[[], dict[SessionAddress, SessionDescriptorSource]]:
    """Load each live Session's metadata, Recall visibility and generation together."""
    selected: list[sqlite3.Row] = []
    for (project_id, agent_id), session_ids in _by_scope(addresses).items():
        for chunk in batched(session_ids, _DESCRIPTOR_SOURCE_BATCH_SIZE, strict=False):
            selected.extend(
                connection.execute(
                    f"SELECT {_store_values._SESSION_STATE_COLUMNS}, "
                    f"{_store_values._DERIVED_METADATA_COLUMNS}, "
                    f"{_store_visibility._RECALL_VISIBILITY_SQL} AS recall_visibility "
                    f"FROM sessions AS s {_store_values._DERIVED_METADATA_JOIN} "
                    "WHERE s.project_id = ? AND s.agent_id = ? "
                    "AND s.state = 'live' AND s.session_id IN (SELECT value FROM json_each(?))",
                    (project_id, agent_id, _store_values._json_list(chunk)),
                )
            )
    return lambda: {
        _store_values._address(row): SessionDescriptorSource(
            metadata=_store_metadata._session_metadata_from_state(row),
            recall_visibility=cast("SessionRecallVisibility", str(row["recall_visibility"])),
            generation_id=str(row["generation_id"]),
        )
        for row in selected
    }


def _live_scope_filter(
    *,
    project_id: str | None,
    agent_id: str | None,
    include_all_scopes: bool,
    exclude_owner_managed: bool,
) -> tuple[str, list[str]]:
    clauses = ["s.state = 'live'"]
    params: list[str] = []
    if not include_all_scopes:
        clauses.append("s.project_id = ?")
        params.append(project_id or "")
    if agent_id is not None:
        clauses.append("s.agent_id = ?")
        params.append(agent_id)
    if exclude_owner_managed:
        clauses.append(_store_visibility._EXCLUDE_OWNER_MANAGED_SQL)
    return " AND ".join(clauses), params


def list_addresses(
    connection: sqlite3.Connection,
    *,
    project_id: str | None = None,
    agent_id: str | None = None,
    include_all_scopes: bool = False,
    exclude_owner_managed: bool = False,
) -> list[SessionAddress]:
    where, params = _live_scope_filter(
        project_id=project_id,
        agent_id=agent_id,
        include_all_scopes=include_all_scopes,
        exclude_owner_managed=exclude_owner_managed,
    )
    rows = connection.execute(
        "SELECT s.project_id, s.agent_id, s.session_id FROM sessions AS s "
        f"WHERE {where} ORDER BY s.session_id",
        params,
    ).fetchall()
    return [_store_values._address(row) for row in rows]


# last_activity_at is the last append's timestamp, which may go backwards.
# Check creation and entry timestamps before authorizing a permanent deletion.
_EXPIRED_EPHEMERAL = (
    "s.state = 'live' "
    f"AND (s.list_visibility_mask & {_store_visibility._LIST_VISIBILITY_EPHEMERAL}) != 0 "
    "AND s.last_activity_at < ?1 AND s.created_at < ?1 "
    "AND NOT EXISTS (SELECT 1 FROM entries AS e "
    "WHERE e.session_key = s.session_key AND e.created_at >= ?1)"
)


def is_expired_ephemeral(
    connection: sqlite3.Connection, address: SessionAddress, before: str
) -> bool:
    row = connection.execute(
        f"SELECT 1 FROM sessions AS s WHERE {_EXPIRED_EPHEMERAL} "
        "AND s.project_id = ? AND s.agent_id = ? AND s.session_id = ?",
        (before, *_store_values._scope(address)),
    ).fetchone()
    return row is not None


def expired_ephemeral_addresses(
    connection: sqlite3.Connection, before: str, limit: int, offset: int = 0
) -> list[SessionAddress]:
    """Live Ephemeral Sessions last active before *before*, least recently active first."""
    rows = connection.execute(
        "SELECT s.project_id, s.agent_id, s.session_id FROM sessions AS s "
        f"WHERE {_EXPIRED_EPHEMERAL} ORDER BY s.last_activity_at, s.session_key LIMIT ? OFFSET ?",
        (before, limit, offset),
    ).fetchall()
    return [_store_values._address(row) for row in rows]


def list_agent_ids(
    connection: sqlite3.Connection, project_id: str | None, *, exclude_owner_managed: bool
) -> list[str]:
    """Return each Agent id owning a live Session in one scope, sorted."""
    where, params = _live_scope_filter(
        project_id=project_id,
        agent_id=None,
        include_all_scopes=False,
        exclude_owner_managed=exclude_owner_managed,
    )
    rows = connection.execute(
        f"SELECT DISTINCT s.agent_id FROM sessions AS s WHERE {where} ORDER BY s.agent_id",
        params,
    ).fetchall()
    return [str(row["agent_id"]) for row in rows]


def metadata_value(connection: sqlite3.Connection, address: SessionAddress, key: str) -> Any:
    """Read one live Session's metadata facade value; a missing key reads as ``None``."""
    row = _store_values._find_live_metadata_row(connection, address)
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    return _store_metadata._session_metadata_from_state(row).get(key)


_HISTORY_REVISION_COLUMNS = (
    "s.project_id, s.agent_id, s.session_id, s.generation_id, s.history_revision, "
    f"s.session_key, {_store_visibility._RECALL_VISIBILITY_SQL} AS recall_visibility"
)


def list_history_revisions(
    connection: sqlite3.Connection, project_id: str | None, agent_id: str
) -> list[SessionHistoryRevision]:
    """Return every live Session version of one scope with its Recall visibility."""
    rows = connection.execute(
        f"SELECT {_HISTORY_REVISION_COLUMNS} FROM sessions AS s "
        "WHERE s.state = 'live' AND s.project_id = ? AND s.agent_id = ? ORDER BY s.session_id",
        (project_id or "", agent_id),
    ).fetchall()
    return [_history_revision(row) for row in rows]


def list_all_history_revisions(
    connection: sqlite3.Connection,
) -> Callable[[], list[SessionHistoryRevision]]:
    """Select every live Session version of every scope with its Recall visibility.

    Rows follow the live address index, ordered by scope and Session id; the
    returned decoder builds the records after the read transaction.
    """
    rows = connection.execute(
        f"SELECT {_HISTORY_REVISION_COLUMNS} FROM sessions AS s "
        "WHERE s.state = 'live' ORDER BY s.project_id, s.agent_id, s.session_id"
    ).fetchall()
    return lambda: [_history_revision(row) for row in rows]


def _history_revision(row: sqlite3.Row) -> SessionHistoryRevision:
    return SessionHistoryRevision(
        _store_values._address(row),
        str(row["generation_id"]),
        int(row["history_revision"]),
        cast("SessionRecallVisibility", str(row["recall_visibility"])),
        int(row["session_key"]),
    )


def list_history_versions(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress]
) -> dict[SessionAddress, tuple[str, int]]:
    """Return the generation id and history revision for many addresses at once.

    Addresses without a live row are absent. Derived projections (Statistics,
    Recall indexes) refresh their freshness stamps with one query per scope
    chunk instead of one query per Session.
    """
    versions: dict[SessionAddress, tuple[str, int]] = {}
    for (project_id, agent_id), session_ids in _by_scope(addresses).items():
        for chunk in batched(session_ids, _DESCRIPTOR_SOURCE_BATCH_SIZE, strict=False):
            for row in connection.execute(
                "SELECT project_id, agent_id, session_id, generation_id, history_revision "
                "FROM sessions WHERE project_id = ? AND agent_id = ? AND state = 'live' "
                "AND session_id IN (SELECT value FROM json_each(?))",
                (project_id, agent_id, _store_values._json_list(chunk)),
            ):
                versions[_store_values._address(row)] = (
                    str(row["generation_id"]),
                    int(row["history_revision"]),
                )
    return versions
