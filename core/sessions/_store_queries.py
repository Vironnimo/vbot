"""Session catalog, list summaries, metadata and revision queries in a supplied snapshot."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from itertools import batched
from typing import TYPE_CHECKING, Any, Literal, cast

from core.chat.errors import ChatSessionError
from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import _store_values
from core.sessions._metadata import _completion_activity_from_state
from core.sessions._types import (
    SESSION_GOAL_META_KEY,
    JsonObject,
    SessionAddress,
    SessionDescriptorSource,
    SessionHistoryRevision,
    SessionListCursor,
    SessionListPage,
    SessionProjectGrouping,
    SessionWorkingProject,
    SubagentLinkSnapshot,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.sessions._types import SessionListFilters, SessionRecallVisibility

_LIST_FROM = f"FROM sessions AS s {_store_values._SESSION_LIST_JOINS}"
ARCHIVED_WORKING_PROJECT = (
    "EXISTS(SELECT 1 FROM session_working_project_archives a WHERE a.session_key = s.session_key)"
)
# Pinned Sessions one split list reads per group; pins are chosen by hand, so few exist.
_PINNED_READ_LIMIT = 200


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
        project_id=_store_values._working_project_from_state(row),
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
        f" AND {_store_values._session_list_listable_sql()} AND {_store_values._PERSONAL_CHAT_SQL}"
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
        metadata=_store_values._session_metadata_from_state(row),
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
        for chunk in batched(
            session_ids, _store_values._DESCRIPTOR_SOURCE_BATCH_SIZE, strict=False
        ):
            selected.extend(
                connection.execute(
                    f"SELECT {_store_values._SESSION_STATE_COLUMNS}, "
                    f"{_store_values._DERIVED_METADATA_COLUMNS}, "
                    f"{_store_values._RECALL_VISIBILITY_SQL} AS recall_visibility "
                    f"FROM sessions AS s {_store_values._DERIVED_METADATA_JOIN} "
                    "WHERE s.project_id = ? AND s.agent_id = ? "
                    "AND s.state = 'live' AND s.session_id IN (SELECT value FROM json_each(?))",
                    (project_id, agent_id, _store_values._json_list(chunk)),
                )
            )
    return lambda: {
        _store_values._address(row): SessionDescriptorSource(
            metadata=_store_values._session_metadata_from_state(row),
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
        clauses.append(_store_values._EXCLUDE_OWNER_MANAGED_SQL)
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


def expired_ephemeral_addresses(
    connection: sqlite3.Connection, before: str, limit: int, offset: int = 0
) -> list[SessionAddress]:
    """Live Ephemeral Sessions last active before *before*, least recently active first."""
    rows = connection.execute(
        "SELECT s.project_id, s.agent_id, s.session_id FROM sessions AS s "
        "WHERE s.state = 'live' "
        f"AND (s.list_visibility_mask & {_store_values._LIST_VISIBILITY_EPHEMERAL}) != 0 "
        "AND s.last_activity_at < ? ORDER BY s.last_activity_at, s.session_key LIMIT ? OFFSET ?",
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
    return _store_values._session_metadata_from_state(row).get(key)


def _summary_metadata_columns(metadata_keys: Sequence[str]) -> tuple[tuple[str, ...], str]:
    """Validate requested summary values and select each key as ``metadata_<key>_json``."""
    selected_keys = tuple(dict.fromkeys(metadata_keys))
    unknown = set(selected_keys) - _store_values._SUMMARY_METADATA_COLUMNS.keys()
    if unknown:
        raise ChatSessionError(
            f"unsupported Session summary metadata: {', '.join(sorted(unknown))}"
        )
    return selected_keys, "".join(
        f", {_store_values._SUMMARY_METADATA_COLUMNS[key]} AS metadata_{key}_json"
        for key in selected_keys
    )


def _summary(state: sqlite3.Row, metadata_keys: Sequence[str] = ()) -> JsonObject:
    """Decode one ``_SESSION_LIST_COLUMNS`` row into its Session-list summary."""
    summary: JsonObject = {
        "id": str(state["session_id"]),
        "project_id": str(state["project_id"]) or None,
        "agent_id": str(state["agent_id"]),
        "created_at": str(state["created_at"]),
        "last_active_at": str(state["last_activity_at"]),
    }
    for key in (
        "title",
        "auto_title",
        "source_channel_id",
        "platform",
        "platform_conv_id",
        "live_backend_session_id",
    ):
        if state[key] is not None:
            summary[key] = str(state[key])
    if state["fast_mode"] == 1:
        summary["fast_mode"] = True
    if state["is_subagent"]:
        summary["is_subagent_session"] = True
    parent = _store_values._subagent_parent_from_state(state)
    if parent is not None:
        summary["subagent_parent"] = parent
    summary.update(_store_values._derived_metadata_from_state(state))
    # A new live Session can already occupy the archived source's address.
    if state["fork_parent_state"] == "archived":
        summary[_store_values._FORK_SOURCE_KEY]["archived"] = True
    summary.setdefault(_store_values._WORKING_PROJECT_KEY, None)
    if state["pinned_at"] is not None:
        summary["pinned_at"] = str(state["pinned_at"])
    if state["compaction_policy_json"] is not None:
        summary["compaction_policy"] = _store_values._json_from_payload(
            str(state["compaction_policy_json"]), "Session compaction policy"
        )
    if state["agent_overrides_json"] is not None:
        summary[_store_values._AGENT_OVERRIDES_KEY] = _store_values._json_from_payload(
            str(state["agent_overrides_json"]), "Session agent overrides"
        )
    summary.update(_completion_activity_from_state(state))
    if state["latest_completion_status"] is not None:
        summary["latest_completion_status"] = str(state["latest_completion_status"])
    goal = _goal_from_state(state)
    if goal is not None:
        summary[SESSION_GOAL_META_KEY] = goal
    for key in metadata_keys:
        payload = state[f"metadata_{key}_json"]
        if payload is not None:
            summary[key] = json.loads(str(payload))
    return summary


# The goal fields a Session summary shows; the rest is the goal's bookkeeping.
_SUMMARY_GOAL_FIELDS = ("objective", "status", "pause_reason", "turns", "max_turns")


def _goal_from_state(state: sqlite3.Row) -> JsonObject | None:
    payload = state["goal_json"]
    if payload is None:
        return None
    goal = json.loads(str(payload))
    if not isinstance(goal, dict):
        return None
    return {key: goal[key] for key in _SUMMARY_GOAL_FIELDS if goal.get(key) is not None}


def list_summaries(
    connection: sqlite3.Connection,
    project_id: str | None,
    agent_id: str,
    *,
    metadata_keys: Sequence[str] = (),
) -> Callable[[], list[JsonObject]]:
    """Select one scope's live Session-list rows, most recently active first.

    The returned decoder builds the summaries after the read transaction.
    """
    selected_keys, metadata_columns = _summary_metadata_columns(metadata_keys)
    rows = connection.execute(
        f"SELECT {_store_values._SESSION_LIST_COLUMNS}{metadata_columns} {_LIST_FROM} "
        "WHERE s.state = 'live' AND s.project_id = ? AND s.agent_id = ? "
        "ORDER BY s.last_activity_at DESC, s.session_id",
        (project_id or "", agent_id),
    ).fetchall()
    return lambda: [_summary(row, selected_keys) for row in rows]


def _parent_filter_sql(
    connection: sqlite3.Connection, parent: SessionAddress | None
) -> tuple[str, tuple[Any, ...]]:
    """Restrict both activity and pin orders to the current Parent generation."""
    if parent is None:
        return "", ()
    generation = _store_values._require_live(connection, parent)["generation_id"]
    return (
        " AND s.subagent_parent_agent_id = ? AND s.subagent_parent_session_id = ?"
        " AND s.subagent_parent_project_id IS ?"
        " AND (COALESCE(s.subagent_parent_generation_id, '') = ''"
        " OR s.subagent_parent_generation_id = ?)",
        (parent.agent_id, parent.session_id, parent.project_id, generation),
    )


def _visibility_sql(filters: SessionListFilters) -> tuple[str, list[Any]]:
    return _store_values._session_list_visibility_sql(
        include_subagents=filters.include_subagents,
        include_memory_reflections=filters.include_memory_reflections,
        include_skill_reflections=filters.include_skill_reflections,
        include_cron=filters.include_cron,
        include_channels=filters.include_channels,
    )


def _counted_sql(visibility_sql: str, filters: SessionListFilters) -> str:
    """Match a single Session in either list order, within the selected scope."""
    if filters.split_pinned:
        return f"({visibility_sql}) OR ({_pinned_sql()})"
    return visibility_sql


def list_summaries_page(
    connection: sqlite3.Connection,
    scopes: Sequence[tuple[str | None, str]] | None,
    *,
    limit: int,
    cursor: SessionListCursor | None,
    filters: SessionListFilters,
    required_address: SessionAddress | None,
) -> Callable[[], SessionListPage]:
    """Read one bounded, globally ordered Session-list page.

    A live ``required_address`` within ``scopes`` is appended when the page lacks
    it; if the filters hide it, it also counts toward the total. The returned
    decoder builds the page after the read transaction.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ChatSessionError("Session list limit must be a positive integer")
    normalized_scopes = tuple(
        dict.fromkeys((project_id or "", agent_id) for project_id, agent_id in (scopes or ()))
    )
    if scopes is not None and not normalized_scopes:
        return lambda: SessionListPage(sessions=(), next_cursor=None, total_count=0)
    scope_sql = "1"
    count_scope_sql: str | None = None
    scope_params: list[Any] = []
    if len(normalized_scopes) == 1:
        scope_sql = "s.project_id = ? AND s.agent_id = ?"
        scope_params.extend(normalized_scopes[0])
    elif normalized_scopes:
        # Bind one set instead of an OR per Agent (SQLite's expression depth is
        # bounded). Unary + keeps the page on the global activity or pin index.
        # Counting needs no ordering and can seek directly to each Agent.
        membership = " IN (SELECT value ->> 0, value ->> 1 FROM json_each(?))"
        scope_sql = "(+s.project_id, +s.agent_id)" + membership
        count_scope_sql = "(s.project_id, s.agent_id)" + membership
        scope_params.append(json.dumps(normalized_scopes))
    visibility_sql, visibility_params = _visibility_sql(filters)
    parent_sql, parent_params = _parent_filter_sql(connection, filters.parent)
    live_scope_sql = f"s.state = 'live' AND {scope_sql}{parent_sql}"
    scope_params.extend(parent_params)
    listing_sql = f" AND {visibility_sql}{_unpinned_sql(filters)}"
    rows, total, has_more = _ordered_page(
        connection,
        live_scope_sql + listing_sql,
        [*scope_params, *visibility_params],
        count_where=(
            f"s.state = 'live' AND {count_scope_sql}{parent_sql}{listing_sql}"
            if count_scope_sql is not None
            else None
        ),
        limit=limit,
        cursor=cursor,
    )
    pinned_rows: list[sqlite3.Row] = []
    more_pins = False
    if filters.split_pinned:
        pinned_rows, pinned_total, more_pins = _ordered_page(
            connection,
            f"{live_scope_sql} AND {_pinned_sql()}",
            scope_params,
            limit=_PINNED_READ_LIMIT,
            cursor=cursor,
            pinned=True,
        )
        total += pinned_total
    required_row: sqlite3.Row | None = None
    if required_address is not None:
        required_scope = _store_values._scope(required_address)
        if scopes is None or (required_scope[0], required_scope[1]) in normalized_scopes:
            # Count a selected Session once even if it is hidden from both lists.
            counted_sql = _counted_sql(visibility_sql, filters)
            required_row = connection.execute(
                f"SELECT {_store_values._SESSION_LIST_COLUMNS}, "
                f"CASE WHEN {live_scope_sql} AND ({counted_sql}) THEN 1 ELSE 0 END AS counted "
                f"{_LIST_FROM} WHERE s.state = 'live' AND s.project_id = ? "
                "AND s.agent_id = ? AND s.session_id = ?",
                (*scope_params, *visibility_params, *required_scope),
            ).fetchone()
            if required_row is not None and not required_row["counted"]:
                total += 1
    listed_rows = [*rows, *pinned_rows, *([] if required_row is None else [required_row])]
    changes = change_totals(connection, [int(row["session_key"]) for row in listed_rows])
    return lambda: _summaries_page(
        rows,
        required_row,
        total,
        changes,
        has_more=has_more,
        pinned_rows=pinned_rows,
        more_pins=more_pins,
    )


def _unpinned_sql(filters: SessionListFilters) -> str:
    """Return the predicate suffix that leaves a split list's pinned Sessions out of its pages."""
    return " AND s.pinned_at IS NULL" if filters.split_pinned else ""


def _pinned_sql() -> str:
    return f"s.pinned_at IS NOT NULL AND {_store_values._session_list_listable_sql()}"


def _ordered_page(
    connection: sqlite3.Connection,
    base_where: str,
    base_params: Sequence[Any],
    *,
    limit: int,
    cursor: SessionListCursor | None,
    pinned: bool = False,
    count_where: str | None = None,
) -> tuple[list[sqlite3.Row], int, bool]:
    """Page one order independently, counting it even if its cursor is exhausted."""
    total = int(
        connection.execute(
            f"SELECT COUNT(*) FROM sessions AS s WHERE {count_where or base_where}", base_params
        ).fetchone()[0]
    )
    column = "s.pinned_at" if pinned else "s.last_activity_at"
    page_where = ""
    page_params: list[Any] = []
    if cursor is not None:
        position = cursor.pinned if pinned else cursor.activity
        if position is None:
            return [], total, False
        timestamp, address = position
        # Seek to the cursor timestamp before resolving ties by address.
        page_where = (
            f" AND {column} <= ? AND ({column} < ? OR "
            "(s.project_id, s.agent_id, s.session_id) > (?, ?, ?))"
        )
        page_params.extend((timestamp, timestamp, *_store_values._scope(address)))
    fetched = connection.execute(
        f"SELECT {_store_values._SESSION_LIST_COLUMNS} {_LIST_FROM} "
        f"WHERE {base_where}{page_where} "
        f"ORDER BY {column} DESC, s.project_id, s.agent_id, s.session_id LIMIT ?",
        (*base_params, *page_params, limit + 1),
    ).fetchall()
    return fetched[:limit], total, len(fetched) > limit


def _project_group_sql(grouping: SessionProjectGrouping) -> tuple[str, str, list[Any]]:
    """Return the ``sessions AS s`` group expression, the listed-Session predicate and its parameters.

    The group is the Working Project (the address Project, else the Session's
    own column) when it is registered, else ``''`` for the Sessions that work
    in no registered Project. The group expression takes the first parameter,
    the predicate the second.
    """
    working_project = "CASE WHEN s.project_id <> '' THEN s.project_id ELSE s.working_project_id END"
    group = (
        f"CASE WHEN {working_project} IN (SELECT value FROM json_each(?)) "
        f"AND NOT {ARCHIVED_WORKING_PROJECT} THEN {working_project} ELSE '' END"
    )
    listed = (
        "s.state = 'live' AND NOT (s.project_id = '' AND "
        "s.agent_id IN (SELECT value FROM json_each(?)))"
    )
    return (
        group,
        listed,
        [json.dumps(list(grouping.project_ids)), json.dumps(list(grouping.excluded_agent_ids))],
    )


def _list_page_check(limit: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ChatSessionError("Session list limit must be a positive integer")


def _grouped_page_rows(
    connection: sqlite3.Connection,
    group_sql: str,
    where: str,
    params: Sequence[Any],
    *,
    order_column: Literal["last_activity_at", "pinned_at"],
    limit: int,
) -> list[sqlite3.Row]:
    """Read the first page and full count of each group for one Session selection."""
    return connection.execute(
        f"WITH listed AS MATERIALIZED (SELECT s.session_key, s.{order_column} AS list_order, s.project_id, "
        f"s.agent_id, s.session_id, {group_sql} AS list_group FROM sessions AS s "
        f"WHERE {where}), "
        "ranked AS (SELECT session_key, list_group, ROW_NUMBER() OVER ("
        "PARTITION BY list_group ORDER BY list_order DESC, project_id, agent_id, "
        "session_id) AS list_position FROM listed), "
        "totals AS (SELECT list_group, COUNT(*) AS list_group_total FROM listed GROUP BY list_group) "
        f"SELECT {_store_values._SESSION_LIST_COLUMNS}, r.list_group, totals.list_group_total "
        "FROM ranked AS r JOIN totals USING (list_group) "
        "JOIN sessions AS s ON s.session_key = r.session_key "
        f"{_store_values._SESSION_LIST_JOINS} "
        "WHERE r.list_position <= ? ORDER BY r.list_group, r.list_position",
        (*params, limit),
    ).fetchall()


def list_project_groups(
    connection: sqlite3.Connection,
    grouping: SessionProjectGrouping,
    *,
    limit: int,
    filters: SessionListFilters,
) -> Callable[[], dict[str | None, SessionListPage]]:
    """Read the newest ``limit`` listed Sessions of every Project group in one statement.

    Every registered Project and the ``None`` group get a page, also when empty.
    """
    _list_page_check(limit)
    group_sql, listed_sql, group_params = _project_group_sql(grouping)
    visibility_sql, visibility_params = _visibility_sql(filters)
    parent_sql, parent_params = _parent_filter_sql(connection, filters.parent)
    listed_sql += parent_sql
    group_params.extend(parent_params)
    rows = _grouped_page_rows(
        connection,
        group_sql,
        f"{listed_sql} AND {visibility_sql}{_unpinned_sql(filters)}",
        (*group_params, *visibility_params),
        order_column="last_activity_at",
        limit=limit,
    )
    pinned_rows: list[sqlite3.Row] = []
    if filters.split_pinned:
        pinned_rows = _grouped_page_rows(
            connection,
            group_sql,
            f"{listed_sql} AND {_pinned_sql()}",
            group_params,
            order_column="pinned_at",
            limit=_PINNED_READ_LIMIT,
        )
    changes = change_totals(connection, [int(row["session_key"]) for row in (*rows, *pinned_rows)])

    def decode() -> dict[str | None, SessionListPage]:
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(str(row["list_group"]), []).append(row)
        pinned: dict[str, list[sqlite3.Row]] = {}
        for row in pinned_rows:
            pinned.setdefault(str(row["list_group"]), []).append(row)
        pages: dict[str | None, SessionListPage] = {}
        for project_id in (*grouping.project_ids, None):
            group_rows = grouped.get(project_id or "", [])
            group_pinned = pinned.get(project_id or "", [])
            unpinned_total = int(group_rows[0]["list_group_total"]) if group_rows else 0
            pinned_total = int(group_pinned[0]["list_group_total"]) if group_pinned else 0
            pages[project_id] = _summaries_page(
                group_rows,
                None,
                unpinned_total + pinned_total,
                changes,
                has_more=unpinned_total > len(group_rows),
                pinned_rows=group_pinned,
                more_pins=pinned_total > len(group_pinned),
            )
        return pages

    return decode


def list_project_page(
    connection: sqlite3.Connection,
    grouping: SessionProjectGrouping,
    project_id: str | None,
    *,
    limit: int,
    cursor: SessionListCursor | None,
    filters: SessionListFilters,
) -> Callable[[], SessionListPage]:
    """Read one keyset page of one Project group (``None``: no registered Project)."""
    _list_page_check(limit)
    group_sql, listed_sql, group_params = _project_group_sql(grouping)
    if project_id:
        if project_id not in grouping.project_ids:
            return lambda: SessionListPage(sessions=(), next_cursor=None, total_count=0)
        where = (
            f"{listed_sql} AND NOT {ARCHIVED_WORKING_PROJECT} AND s.session_key IN ("
            "SELECT session_key FROM sessions WHERE state = 'live' AND project_id = ? "
            "UNION ALL SELECT session_key FROM sessions INDEXED BY sessions_by_working_project "
            "WHERE working_project_id = ? AND project_id = '' AND state = 'live')"
        )
        params = [group_params[1], project_id, project_id]
    else:
        where = f"{listed_sql} AND {group_sql} = ''"
        params = [group_params[1], group_params[0]]
    visibility_sql, visibility_params = _visibility_sql(filters)
    parent_sql, parent_params = _parent_filter_sql(connection, filters.parent)
    where += parent_sql
    params.extend(parent_params)
    rows, total, has_more = _ordered_page(
        connection,
        f"{where} AND {visibility_sql}{_unpinned_sql(filters)}",
        [*params, *visibility_params],
        limit=limit,
        cursor=cursor,
    )
    pinned_rows: list[sqlite3.Row] = []
    more_pins = False
    if filters.split_pinned:
        pinned_rows, pinned_total, more_pins = _ordered_page(
            connection,
            f"{where} AND {_pinned_sql()}",
            params,
            limit=_PINNED_READ_LIMIT,
            cursor=cursor,
            pinned=True,
        )
        total += pinned_total
    changes = change_totals(connection, [int(row["session_key"]) for row in (*rows, *pinned_rows)])
    return lambda: _summaries_page(
        rows, None, total, changes, has_more=has_more, pinned_rows=pinned_rows, more_pins=more_pins
    )


def _summaries_page(
    rows: Sequence[sqlite3.Row],
    required_row: sqlite3.Row | None,
    total_count: int,
    changes: dict[int, JsonObject],
    *,
    has_more: bool,
    pinned_rows: Sequence[sqlite3.Row] = (),
    more_pins: bool = False,
) -> SessionListPage:
    summaries = [_with_changes(_summary(row), row, changes) for row in rows]
    if required_row is not None and _store_values._address(required_row) not in {
        _store_values._address(row) for row in (*rows, *pinned_rows)
    }:
        selected = _with_changes(_summary(required_row), required_row, changes)
        if not required_row["counted"]:
            selected["selection_only"] = True
        summaries.append(selected)
    cursor = None
    if has_more or more_pins:
        cursor = SessionListCursor(
            activity=(str(rows[-1]["last_activity_at"]), _store_values._address(rows[-1]))
            if has_more
            else None,
            pinned=(str(pinned_rows[-1]["pinned_at"]), _store_values._address(pinned_rows[-1]))
            if more_pins
            else None,
        )
    return SessionListPage(
        sessions=tuple(summaries),
        next_cursor=cursor,
        total_count=total_count,
        pinned=tuple(_with_changes(_summary(row), row, changes) for row in pinned_rows),
    )


def summary(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    metadata_keys: Sequence[str] = (),
    filters: SessionListFilters | None = None,
) -> Callable[[], JsonObject | None]:
    """Select one live Session's list columns by its exact address; absent is ``None``."""
    selected_keys, metadata_columns = _summary_metadata_columns(metadata_keys)
    where = "s.state = 'live' AND s.project_id = ? AND s.agent_id = ? AND s.session_id = ?"
    params: list[Any] = list(_store_values._scope(address))
    if filters is not None:
        visibility_sql, visibility_params = _visibility_sql(filters)
        parent_sql, parent_params = _parent_filter_sql(connection, filters.parent)
        where += f"{parent_sql} AND ({_counted_sql(visibility_sql, filters)})"
        params.extend(parent_params)
        params.extend(visibility_params)
    row = connection.execute(
        f"SELECT {_store_values._SESSION_LIST_COLUMNS}{metadata_columns} {_LIST_FROM} "
        f"WHERE {where}",
        params,
    ).fetchone()
    if row is None:
        return lambda: None
    changes = change_totals(connection, [int(row["session_key"])])
    return lambda: _with_changes(_summary(row, selected_keys), row, changes)


def _with_changes(
    summary: JsonObject, row: sqlite3.Row, changes: dict[int, JsonObject]
) -> JsonObject:
    totals = changes.get(int(row["session_key"]))
    if totals is not None:
        summary["change_stats"] = totals
    return summary


# Session keys per change-totals statement, far below SQLite's variable limit.
_CHANGE_TOTALS_BATCH_SIZE = 500

# Changed files listed by one Session's change statistics, in path order.
MAX_SESSION_CHANGE_PATHS = 500


def change_totals(
    connection: sqlite3.Connection, session_keys: Sequence[int]
) -> dict[int, JsonObject]:
    """Return ``{files, added, removed}`` per Session that changed files.

    Totals sum the Session's own Runs (inherited fork history excluded),
    running ones with the statistics recorded so far. ``files`` counts each
    changed file once, and at least as many as any one Run reported.
    """
    totals: dict[int, JsonObject] = {}
    for batch in batched(dict.fromkeys(session_keys), _CHANGE_TOTALS_BATCH_SIZE, strict=False):
        placeholders = ", ".join("?" for _key in batch)
        listed = {
            int(row["session_key"]): int(row["listed"])
            for row in connection.execute(
                "SELECT r.session_key, COUNT(DISTINCT p.path) AS listed "
                "FROM runs AS r JOIN run_change_paths AS p ON p.run_key = r.run_key "
                f"WHERE r.session_key IN ({placeholders}) AND r.inherited = 0 "
                "GROUP BY r.session_key",
                batch,
            )
        }
        for row in connection.execute(
            "SELECT session_key, MAX(changed_files) AS most_files, "
            "SUM(lines_added) AS added, SUM(lines_removed) AS removed FROM runs "
            f"WHERE session_key IN ({placeholders}) AND inherited = 0 "
            "AND changed_files IS NOT NULL GROUP BY session_key",
            batch,
        ):
            session_key = int(row["session_key"])
            files = max(int(row["most_files"]), listed.get(session_key, 0))
            if files:
                totals[session_key] = {
                    "files": files,
                    "added": int(row["added"] or 0),
                    "removed": int(row["removed"] or 0),
                }
    return totals


def session_change_stats(
    connection: sqlite3.Connection,
    address: SessionAddress,
    merged: Sequence[SessionAddress] = (),
) -> JsonObject | None:
    """Return one Session's change statistics with its changed files, or ``None``.

    Adds to ``change_totals`` the ``file_stats`` of up to
    ``MAX_SESSION_CHANGE_PATHS`` files in path order, each with its lines summed
    over the Runs; a count is ``None`` when a Run recorded the file without one.
    The own Runs of the live Sessions in *merged* count as the Session's own;
    absent ones are skipped. Paths are absolute, so a file several of them
    changed counts once.
    """
    keys = [int(_store_values._require_live(connection, address)["session_key"])]
    for other in merged:
        row = _store_values._find_live(connection, other)
        if row is not None:
            keys.append(int(row["session_key"]))
    # One bound JSON array keeps any tree size below SQLite's variable limit.
    selected = json.dumps(list(dict.fromkeys(keys)))
    in_tree = "r.session_key IN (SELECT value FROM json_each(?)) AND r.inherited = 0"
    totals_row = connection.execute(
        "SELECT MAX(r.changed_files) AS most_files, SUM(r.lines_added) AS added, "
        "SUM(r.lines_removed) AS removed, "
        "(SELECT COUNT(DISTINCT p.path) FROM runs AS r "
        f"JOIN run_change_paths AS p ON p.run_key = r.run_key WHERE {in_tree}) AS listed "
        f"FROM runs AS r WHERE {in_tree} AND r.changed_files IS NOT NULL",
        (selected, selected),
    ).fetchone()
    files = max(int(totals_row["most_files"] or 0), int(totals_row["listed"] or 0))
    if not files:
        return None
    rows = connection.execute(
        "SELECT p.path, SUM(p.lines_added) AS added, SUM(p.lines_removed) AS removed, "
        "COUNT(*) = COUNT(p.lines_added) AND COUNT(*) = COUNT(p.lines_removed) AS known "
        "FROM runs AS r JOIN run_change_paths AS p ON p.run_key = r.run_key "
        f"WHERE {in_tree} GROUP BY p.path ORDER BY p.path LIMIT ?",
        (selected, MAX_SESSION_CHANGE_PATHS),
    ).fetchall()
    return {
        "files": files,
        "added": int(totals_row["added"] or 0),
        "removed": int(totals_row["removed"] or 0),
        "file_stats": [
            {
                "path": str(row["path"]),
                "added": int(row["added"]) if row["known"] else None,
                "removed": int(row["removed"]) if row["known"] else None,
            }
            for row in rows
        ],
    }


# Two bound values per scope; the chunk stays far below SQLite's variable limit.
_COMPLETION_ACTIVITY_SCOPE_BATCH_SIZE = 400


def list_completion_activity(
    connection: sqlite3.Connection, scopes: Sequence[tuple[str | None, str]]
) -> dict[tuple[str | None, str], list[JsonObject]]:
    """Map every ``(project_id, agent_id)`` scope to its live Sessions with a completion.

    Ephemeral Sessions and Sessions without a latest completion are omitted.
    Each scope joins the live address index in the caller's snapshot.
    """
    result: dict[tuple[str | None, str], list[JsonObject]] = {
        (project_id or None, agent_id): [] for project_id, agent_id in scopes
    }
    normalized = tuple((project_id or "", agent_id) for project_id, agent_id in result)
    for chunk in batched(normalized, _COMPLETION_ACTIVITY_SCOPE_BATCH_SIZE, strict=False):
        values = ", ".join("(?, ?)" for _scope in chunk)
        for state in connection.execute(
            f"WITH scopes(project_id, agent_id) AS (VALUES {values}) "
            "SELECT s.project_id, s.agent_id, s.session_id, "
            f"{_store_values._COMPLETION_ACTIVITY_COLUMNS} "
            "FROM scopes JOIN sessions AS s "
            "ON s.project_id = scopes.project_id AND s.agent_id = scopes.agent_id "
            f"{_store_values._COMPLETION_ACTIVITY_JOIN} "
            "WHERE s.state = 'live' AND s.latest_completion_run_key IS NOT NULL "
            f"AND {_store_values._NON_EPHEMERAL_SESSION_SQL} "
            "ORDER BY s.project_id, s.agent_id, s.session_id",
            [value for scope in chunk for value in scope],
        ).fetchall():
            result[(state["project_id"] or None, state["agent_id"])].append(
                {"id": state["session_id"], **_completion_activity_from_state(state)}
            )
    return result


_HISTORY_REVISION_COLUMNS = (
    "s.project_id, s.agent_id, s.session_id, s.generation_id, s.history_revision, "
    f"s.session_key, {_store_values._RECALL_VISIBILITY_SQL} AS recall_visibility"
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
        for chunk in batched(
            session_ids, _store_values._DESCRIPTOR_SOURCE_BATCH_SIZE, strict=False
        ):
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
