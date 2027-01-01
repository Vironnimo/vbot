"""Indexed Sub-Agent links and generation-aware Parent checks."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from core.database import read_rows_at_once
from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import _store_values
from core.sessions._types import (
    SUBAGENT_REPLY_TARGET_META_KEY,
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
_PARENT_LINK_COLUMNS = """
    s.project_id, s.agent_id, s.session_id, s.subagent_parent_id, s.subagent_parent_project_id,
    s.subagent_parent_agent_id, s.subagent_parent_session_id
"""
# What a link carries, not the Session's metadata: one tree can have hundreds of
# Sub-Agents, and the Session panel reads it after every change.
_SUBAGENT_LINK_COLUMNS = f"""
    {_PARENT_LINK_COLUMNS}, s.subagent_parent_generation_id, s.generation_id, s.title, s.auto_title,
    s.metadata_json ->> '{SUBAGENT_REPLY_TARGET_META_KEY}' AS reply_target,
    latest_turn.status AS latest_turn_status, latest_turn.completion_reason AS latest_turn_reason
"""
_PARENT_LINK_NAMES = (
    "project_id",
    "agent_id",
    "session_id",
    "subagent_parent_id",
    "subagent_parent_project_id",
    "subagent_parent_agent_id",
    "subagent_parent_session_id",
)
_SUBAGENT_LINK_NAMES = (
    *_PARENT_LINK_NAMES,
    "subagent_parent_generation_id",
    "generation_id",
    "title",
    "auto_title",
    "reply_target",
    "latest_turn_status",
    "latest_turn_reason",
)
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
        f"FROM sessions AS s {_SUBAGENT_LATEST_RUN_JOIN} WHERE {_store_values._LIVE_ADDRESS}",
        _store_values._scope(address),
    ).fetchone()
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    if row["subagent_parent_session_id"] is None or not row["parent_is_live"]:
        return None
    return _subagent_link_snapshot(dict(row))


def _subagent_link_snapshot(row: Mapping[str, Any]) -> SubagentLinkSnapshot:
    generation = row["subagent_parent_generation_id"]
    return SubagentLinkSnapshot(
        subagent_id=row["subagent_parent_id"] or "",
        parent=_linked_parent(row),
        title=row["title"] or row["auto_title"] or "",
        reply_target="user" if row["reply_target"] == "user" else "parent",
        parent_generation_id=str(generation) if generation else None,
        generation_id=str(row["generation_id"]),
        last_run_status=str(row["latest_turn_status"]) if row["latest_turn_status"] else None,
        last_run_reason=str(row["latest_turn_reason"]) if row["latest_turn_reason"] else None,
    )


def _linked_parent(row: Mapping[str, Any]) -> SessionAddress:
    return SessionAddress(
        row["subagent_parent_project_id"],
        row["subagent_parent_agent_id"],
        row["subagent_parent_session_id"],
    )


def _address_list(addresses: Sequence[SessionAddress], *, scoped: bool) -> str:
    """One bound JSON array of addresses, ``scoped`` as the ``sessions`` columns store them.

    The statement stays the same for any number of addresses: a VALUES list per
    address costs more to prepare than a level without children takes to read.
    """
    return json.dumps(
        [
            _store_values._scope(address)
            if scoped
            else (address.project_id, address.agent_id, address.session_id)
            for address in dict.fromkeys(addresses)
        ]
    )


def subagent_child_links(
    connection: sqlite3.Connection, parents: Sequence[SessionAddress], *, strict: bool
) -> dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]]:
    """Read one breadth-first level, keeping oldest-first order for each Parent."""
    result: dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]] = {}
    for row in read_rows_at_once(
        connection,
        _SUBAGENT_LINK_NAMES,
        # CROSS JOIN keeps the wanted Parents as the outer loop.
        f"SELECT {_SUBAGENT_LINK_COLUMNS} FROM json_each(?) AS wanted CROSS JOIN sessions AS s "
        f"{_SUBAGENT_LATEST_RUN_JOIN} "
        "WHERE s.state = 'live' AND s.subagent_parent_agent_id = wanted.value ->> 1 "
        "AND s.subagent_parent_session_id = wanted.value ->> 2 "
        "AND s.subagent_parent_project_id IS wanted.value ->> 0 "
        f"AND {_SUBAGENT_LIVE_PARENT} ORDER BY s.created_at, s.session_key",
        (_address_list(parents, scoped=False),),
    ):
        try:
            link = _subagent_link_snapshot(row)
        except Exception:
            if strict:
                raise
            continue
        result.setdefault(link.parent, {})[_store_values._address(row)] = link
    return result


def _subagent_link_rows(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress], *, metadata: bool
) -> list[dict[str, Any]]:
    """Share the live Parent generation check between both link projections."""
    columns = _SUBAGENT_LINK_COLUMNS if metadata else _PARENT_LINK_COLUMNS
    joins = _SUBAGENT_LATEST_RUN_JOIN if metadata else ""
    return read_rows_at_once(
        connection,
        _SUBAGENT_LINK_NAMES if metadata else _PARENT_LINK_NAMES,
        f"SELECT {columns} FROM sessions AS s {joins} "
        "WHERE s.state = 'live' AND s.subagent_parent_session_id IS NOT NULL "
        "AND (s.project_id, s.agent_id, s.session_id) IN "
        "(SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?)) "
        f"AND {_SUBAGENT_LIVE_PARENT}",
        (_address_list(addresses, scoped=True),),
    )


def subagent_parents(
    connection: sqlite3.Connection, addresses: Sequence[SessionAddress]
) -> dict[SessionAddress, SessionAddress]:
    """Read only the projected addresses, independent of other Session metadata."""
    return {
        _store_values._address(row): _linked_parent(row)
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
