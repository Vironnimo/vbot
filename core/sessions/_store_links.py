"""Indexed Sub-Agent links and generation-aware Parent checks."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from itertools import batched

from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import _store_metadata, _store_values
from core.sessions._store_catalog import _EXISTING_ADDRESS_BATCH_SIZE
from core.sessions._types import (
    SessionAddress,
    SubagentLinkSnapshot,
)
from core.sessions.errors import SessionNotFoundError

_SUBAGENT_TURN_KINDS_SQL = ", ".join(f"'{kind}'" for kind in sorted(FORWARDED_RUN_KINDS))
_SUBAGENT_LATEST_RUN_JOIN = f"""
    LEFT JOIN runs AS latest_turn ON latest_turn.run_key = (
        SELECT r.run_key FROM runs AS r
        WHERE r.session_key = s.session_key
          AND r.inherited = 0
          AND r.status != 'running'
          AND r.run_kind IN ({_SUBAGENT_TURN_KINDS_SQL})
        ORDER BY r.start_seq DESC, r.run_key DESC
        LIMIT 1)
"""
_SUBAGENT_LINK_COLUMNS = (
    f"{_store_values._SESSION_STATE_COLUMNS}, {_store_values._DERIVED_METADATA_COLUMNS}, "
    "latest_turn.status AS latest_turn_status, latest_turn.completion_reason AS latest_turn_reason"
)
_SUBAGENT_LINK_JOINS = f"{_store_values._DERIVED_METADATA_JOIN} {_SUBAGENT_LATEST_RUN_JOIN}"
_SUBAGENT_LIVE_PARENT = """
    (COALESCE(s.subagent_parent_generation_id, '') = ''
     OR s.subagent_parent_generation_id = (
        SELECT parent.generation_id FROM sessions AS parent
        WHERE parent.state = 'live'
          AND parent.project_id = COALESCE(s.subagent_parent_project_id, '')
          AND parent.agent_id = s.subagent_parent_agent_id
          AND parent.session_id = s.subagent_parent_session_id))
"""


def subagent_children(
    connection: sqlite3.Connection, parent: SessionAddress
) -> list[SessionAddress]:
    """Return the live Sub-Agent Sessions whose Parent link names *parent*, oldest first."""
    rows = connection.execute(
        "SELECT project_id, agent_id, session_id FROM sessions WHERE state = 'live' "
        "AND subagent_parent_agent_id = ? AND subagent_parent_session_id = ? "
        "AND subagent_parent_project_id IS ? "
        "AND (COALESCE(subagent_parent_generation_id, '') = '' "
        "OR subagent_parent_generation_id = (SELECT generation_id FROM sessions AS parent "
        "WHERE parent.project_id = ? AND parent.agent_id = ? "
        "AND parent.session_id = ? AND parent.state = 'live')) "
        "ORDER BY created_at, session_key",
        (parent.agent_id, parent.session_id, parent.project_id, *_store_values._scope(parent)),
    ).fetchall()
    return [_store_values._address(row) for row in rows]


def subagent_session(connection: sqlite3.Connection, subagent_id: str) -> SessionAddress | None:
    """Return the live Sub-Agent Session whose Parent link carries *subagent_id*."""
    row = connection.execute(
        "SELECT project_id, agent_id, session_id FROM sessions WHERE state = 'live' "
        "AND subagent_parent_id = ? ORDER BY session_key DESC LIMIT 1",
        (subagent_id,),
    ).fetchone()
    return _store_values._address(row) if row is not None else None


def subagent_link_metadata(
    connection: sqlite3.Connection, address: SessionAddress
) -> SubagentLinkSnapshot | None:
    """Read a Parent link and its live generation in the same canonical snapshot."""
    row = connection.execute(
        f"SELECT {_SUBAGENT_LINK_COLUMNS}, {_SUBAGENT_LIVE_PARENT} AS parent_is_live "
        f"FROM sessions AS s {_SUBAGENT_LINK_JOINS} WHERE {_store_values._LIVE_ADDRESS}",
        _store_values._scope(address),
    ).fetchone()
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    if row["subagent_parent_session_id"] is None or not row["parent_is_live"]:
        return None
    return _subagent_link_snapshot(row)


def _subagent_link_snapshot(row: sqlite3.Row) -> SubagentLinkSnapshot:
    generation = row["subagent_parent_generation_id"]
    return SubagentLinkSnapshot(
        metadata=_store_metadata._session_metadata_from_state(row),
        parent_generation_id=str(generation) if generation else None,
        generation_id=str(row["generation_id"]),
        last_run_status=str(row["latest_turn_status"]) if row["latest_turn_status"] else None,
        last_run_reason=str(row["latest_turn_reason"]) if row["latest_turn_reason"] else None,
    )


def subagent_child_links(
    connection: sqlite3.Connection, parents: Sequence[SessionAddress], *, strict: bool
) -> dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]]:
    """Read one breadth-first level, keeping oldest-first order for each Parent."""
    result: dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]] = {}
    for batch in batched(dict.fromkeys(parents), _EXISTING_ADDRESS_BATCH_SIZE, strict=False):
        rows = connection.execute(
            "WITH wanted(project_id, agent_id, session_id) AS (VALUES "
            + ", ".join("(?, ?, ?)" for _ in batch)
            + "), parents AS MATERIALIZED ("
            "SELECT wanted.project_id, wanted.agent_id, wanted.session_id, parent.generation_id "
            "FROM wanted LEFT JOIN sessions AS parent "
            "ON parent.state = 'live' AND parent.project_id = COALESCE(wanted.project_id, '') "
            "AND parent.agent_id = wanted.agent_id AND parent.session_id = wanted.session_id) "
            f"SELECT {_SUBAGENT_LINK_COLUMNS} FROM parents CROSS JOIN sessions AS s "
            f"{_SUBAGENT_LINK_JOINS} "
            "WHERE s.state = 'live' AND s.subagent_parent_agent_id = parents.agent_id "
            "AND s.subagent_parent_session_id = parents.session_id "
            "AND s.subagent_parent_project_id IS parents.project_id "
            "AND (COALESCE(s.subagent_parent_generation_id, '') = '' "
            "OR s.subagent_parent_generation_id = parents.generation_id) "
            "ORDER BY s.created_at, s.session_key",
            [
                value
                for parent in batch
                for value in (parent.project_id, parent.agent_id, parent.session_id)
            ],
        )
        for row in rows:
            try:
                link = _subagent_link_snapshot(row)
            except Exception:
                if strict:
                    raise
                continue
            parent = SessionAddress(
                row["subagent_parent_project_id"],
                row["subagent_parent_agent_id"],
                row["subagent_parent_session_id"],
            )
            result.setdefault(parent, {})[_store_values._address(row)] = link
    return result


def _subagent_link_rows(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress], *, metadata: bool
) -> Iterator[sqlite3.Row]:
    """Share the live Parent generation check between both link projections."""
    columns = (
        _SUBAGENT_LINK_COLUMNS
        if metadata
        else (
            "s.project_id, s.agent_id, s.session_id, s.subagent_parent_id, s.subagent_parent_project_id, "
            "s.subagent_parent_agent_id, s.subagent_parent_session_id"
        )
    )
    joins = _SUBAGENT_LINK_JOINS if metadata else ""
    for batch in batched(dict.fromkeys(addresses), _EXISTING_ADDRESS_BATCH_SIZE, strict=False):
        yield from connection.execute(
            f"SELECT {columns} FROM sessions AS s {joins} "
            "WHERE s.state = 'live' AND s.subagent_parent_session_id IS NOT NULL "
            "AND (s.project_id, s.agent_id, s.session_id) IN (VALUES "
            + ", ".join("(?, ?, ?)" for _ in batch)
            + f") AND {_SUBAGENT_LIVE_PARENT}",
            [value for address in batch for value in _store_values._scope(address)],
        )


def subagent_parents(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress]
) -> dict[SessionAddress, SessionAddress]:
    """Read only the projected addresses, independent of other Session metadata."""
    return {
        _store_values._address(row): SessionAddress(
            row["subagent_parent_project_id"],
            row["subagent_parent_agent_id"],
            row["subagent_parent_session_id"],
        )
        for row in _subagent_link_rows(connection, addresses, metadata=False)
        # A partial link cannot identify a Sub-Agent or its Parent.
        if row["subagent_parent_id"]
        and row["subagent_parent_agent_id"]
        and row["subagent_parent_session_id"]
    }


def subagent_links_metadata(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress], *, strict: bool = False
) -> dict[SessionAddress, SubagentLinkSnapshot]:
    """Read the valid Sub-Agent links among the supplied Session addresses."""
    result: dict[SessionAddress, SubagentLinkSnapshot] = {}
    for row in _subagent_link_rows(connection, addresses, metadata=True):
        try:
            link = _subagent_link_snapshot(row)
        except Exception:
            if strict:
                raise
            continue
        result[_store_values._address(row)] = link
    return result
