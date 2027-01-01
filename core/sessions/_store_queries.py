"""Session summaries, pinned and ordinary pages, Project groups and completion activity."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from itertools import batched
from typing import TYPE_CHECKING, Any, Literal

from core.chat.errors import ChatSessionError
from core.database import read_rows_at_once
from core.sessions import _store_metadata, _store_values, _store_visibility
from core.sessions._metadata import _completion_activity_from_state
from core.sessions._store_catalog import ARCHIVED_WORKING_PROJECT
from core.sessions._store_change_stats import change_totals
from core.sessions._types import (
    SESSION_GOAL_META_KEY,
    JsonObject,
    SessionAddress,
    SessionListCursor,
    SessionListPage,
    SessionProjectGrouping,
)

if TYPE_CHECKING:
    from core.sessions._types import SessionListFilters


_SESSION_LIST_JOINS = (
    f"{_store_values._DERIVED_METADATA_JOIN} {_store_visibility._COMPLETION_ACTIVITY_JOIN}"
)
_SESSION_LIST_COLUMNS = f"""
    s.session_key,
    s.project_id,
    s.agent_id,
    s.session_id,
    s.created_at,
    s.last_activity_at,
    s.title,
    s.auto_title,
    s.source_channel_id,
    s.platform,
    s.platform_conv_id,
    s.is_subagent,
    s.subagent_parent_id,
    s.subagent_parent_project_id,
    s.subagent_parent_agent_id,
    s.subagent_parent_session_id,
    s.subagent_parent_run_id,
    s.subagent_parent_tool_call_id,
    s.subagent_parent_tool_call_index,
    s.forked_at,
    s.fork_point_seq,
    fork_parent.state AS fork_parent_state,
    s.compaction_policy_json,
    s.agent_overrides_json,
    s.working_project_id, s.ssh_directory_json,
    s.pinned_at,
    s.latest_completion_status,
    s.metadata_json -> '$.goal' AS goal_json,
    json_extract(s.metadata_json, '$.fast_mode') AS fast_mode,
    CASE WHEN s.agent_id = 'live-voice' AND s.project_id = '' THEN (
      SELECT backend.session_id FROM sessions AS backend INDEXED BY sessions_live_backend_voice_order
      WHERE backend.state = 'live' AND backend.project_id = ''
        AND backend.agent_id = 'live-backend'
        AND json_extract(backend.metadata_json, '$.live_voice_session_id') IS NOT NULL
        AND CAST(json_extract(backend.metadata_json, '$.live_voice_session_id') AS TEXT) = s.session_id
      ORDER BY backend.last_activity_at DESC, backend.session_id LIMIT 1
    ) END AS live_backend_session_id,
    {_store_visibility._COMPLETION_ACTIVITY_COLUMNS},
    {_store_values._DERIVED_METADATA_COLUMNS}
"""


# Summary values a Session list may add on request, by name.
_SUMMARY_METADATA_COLUMNS = {
    "execution": "s.metadata_json -> '$.execution'",
    # The plan the Agent keeps with update_plan (owner: ``core/tools/update_plan.py``).
    "plan": "s.metadata_json -> '$.plan'",
    "generation_id": "json_quote(s.generation_id)",
    "seen_skills": (
        "CASE WHEN s.seen_skills_initialized = 1 THEN "
        "(SELECT json_group_array(k.skill_name) FROM (SELECT skill_name FROM session_seen_skills "
        "WHERE session_key = s.session_key ORDER BY skill_name) AS k) END"
    ),
}

_LIST_FROM = f"FROM sessions AS s {_SESSION_LIST_JOINS}"


# Pinned Sessions one split list reads per group; pins are chosen by hand, so few exist.
_PINNED_READ_LIMIT = 200


def _summary_metadata_columns(metadata_keys: Sequence[str]) -> tuple[tuple[str, ...], str]:
    """Validate requested summary values and select each key as ``metadata_<key>_json``."""
    selected_keys = tuple(dict.fromkeys(metadata_keys))
    unknown = set(selected_keys) - _SUMMARY_METADATA_COLUMNS.keys()
    if unknown:
        raise ChatSessionError(
            f"unsupported Session summary metadata: {', '.join(sorted(unknown))}"
        )
    return selected_keys, "".join(
        f", {_SUMMARY_METADATA_COLUMNS[key]} AS metadata_{key}_json" for key in selected_keys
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
    summary.update(_store_metadata._derived_metadata_from_state(state))
    # A new live Session can already occupy the archived source's address.
    if state["fork_parent_state"] == "archived":
        summary[_store_metadata._FORK_SOURCE_KEY]["archived"] = True
    summary.setdefault(_store_metadata._WORKING_PROJECT_KEY, None)
    if state["pinned_at"] is not None:
        summary["pinned_at"] = str(state["pinned_at"])
    if state["compaction_policy_json"] is not None:
        summary["compaction_policy"] = _store_values._json_from_payload(
            str(state["compaction_policy_json"]), "Session compaction policy"
        )
    if state["agent_overrides_json"] is not None:
        summary[_store_metadata._AGENT_OVERRIDES_KEY] = _store_values._json_from_payload(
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
        f"SELECT {_SESSION_LIST_COLUMNS}{metadata_columns} {_LIST_FROM} "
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
    return _store_visibility._session_list_visibility_sql(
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
                f"SELECT {_SESSION_LIST_COLUMNS}, "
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
    return f"s.pinned_at IS NOT NULL AND {_store_visibility._session_list_listable_sql()}"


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
        f"SELECT {_SESSION_LIST_COLUMNS} {_LIST_FROM} "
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
        f"SELECT {_SESSION_LIST_COLUMNS}, r.list_group, totals.list_group_total "
        "FROM ranked AS r JOIN totals USING (list_group) "
        "JOIN sessions AS s ON s.session_key = r.session_key "
        f"{_SESSION_LIST_JOINS} "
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
        f"SELECT {_SESSION_LIST_COLUMNS}{metadata_columns} {_LIST_FROM} WHERE {where}",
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
        for state in read_rows_at_once(
            connection,
            ("project_id", "agent_id", "session_id", *_store_visibility.COMPLETION_ACTIVITY_NAMES),
            f"WITH scopes(project_id, agent_id) AS (VALUES {values}) "
            "SELECT s.project_id, s.agent_id, s.session_id, "
            f"{_store_visibility._COMPLETION_ACTIVITY_COLUMNS} "
            "FROM scopes JOIN sessions AS s "
            "ON s.project_id = scopes.project_id AND s.agent_id = scopes.agent_id "
            f"{_store_visibility._COMPLETION_ACTIVITY_JOIN} "
            "WHERE s.state = 'live' AND s.latest_completion_run_key IS NOT NULL "
            f"AND {_store_visibility._NON_EPHEMERAL_SESSION_SQL} "
            "ORDER BY s.project_id, s.agent_id, s.session_id",
            [value for scope in chunk for value in scope],
        ):
            result[(state["project_id"] or None, state["agent_id"])].append(
                {"id": state["session_id"], **_completion_activity_from_state(state)}
            )
    return result
