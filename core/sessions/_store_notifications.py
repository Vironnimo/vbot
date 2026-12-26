"""Per-Run read state and Schedule provenance, in the Session transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from core.chat.errors import ChatSessionError
from core.sessions import _store_values, _store_visibility
from core.sessions._types import JsonObject, SessionAddress
from core.sessions.notifications import NotificationPolicy


def backfill(connection: sqlite3.Connection) -> None:
    # Only the old latest result has a known read state. Never turn the whole
    # conversation's past into newly unread results during an update.
    connection.execute(
        "INSERT OR IGNORE INTO run_notifications (run_key, session_key, eligible, is_read) "
        "SELECT r.run_key, r.session_key, 1, "
        "CASE WHEN s.read_completion_run_key = r.run_key THEN 1 ELSE 0 END "
        "FROM sessions AS s JOIN runs AS r ON r.run_key = s.latest_completion_run_key "
        "WHERE r.inherited = 0 AND r.completed_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.entry_key = r.end_entry_key "
        "AND e.superseded_at_seq IS NOT NULL)"
    )


def set_policy(connection: sqlite3.Connection, address: SessionAddress, policy: str) -> bool:
    policy = NotificationPolicy(policy)
    key = int(_store_values._require_live(connection, address)["session_key"])
    return (
        connection.execute(
            "UPDATE sessions SET notification_policy = ?, state_revision = state_revision + 1 "
            "WHERE session_key = ? AND notification_policy != ?",
            (policy, key, policy),
        ).rowcount
        > 0
    )


def mark_runs_read(
    connection: sqlite3.Connection, address: SessionAddress, run_ids: Sequence[str]
) -> list[str]:
    key = int(_store_values._require_live(connection, address)["session_key"])
    changed = _mark_read(
        connection,
        key,
        "r.run_id IN (SELECT value FROM json_each(?))",
        (_store_values._json_list(run_ids),),
    )
    if changed:
        _store_values._touch_state(connection, key)
    return changed


def confirmed_read_runs(
    connection: sqlite3.Connection, session_key: int, run_ids: Sequence[str]
) -> list[str]:
    """Include previously read results, in request order, in the write transaction."""
    confirmed = {
        row[0]
        for row in connection.execute(
            "SELECT r.run_id FROM runs AS r "
            "JOIN entries AS e ON e.entry_key = r.end_entry_key "
            "JOIN run_notifications AS n ON n.run_key = r.run_key "
            "AND n.session_key = r.session_key "
            "WHERE r.session_key = ? AND r.run_id IN (SELECT value FROM json_each(?)) "
            "AND r.inherited = 0 AND e.superseded_at_seq IS NULL AND n.is_read = 1",
            (session_key, _store_values._json_list(run_ids)),
        )
    }
    return [run_id for run_id in dict.fromkeys(run_ids) if run_id in confirmed]


def mark_runs_read_through(
    connection: sqlite3.Connection, address: SessionAddress, run_id: str
) -> list[str]:
    key = int(_store_values._require_live(connection, address)["session_key"])
    boundary = connection.execute(
        "SELECT e.seq FROM runs AS r JOIN entries AS e ON e.entry_key = r.end_entry_key "
        "WHERE r.session_key = ? AND r.run_id = ? AND r.inherited = 0 "
        "AND e.superseded_at_seq IS NULL",
        (key, run_id),
    ).fetchone()
    if boundary is None:
        return []
    changed = mark_through_sequence(connection, key, boundary["seq"])
    if changed:
        _store_values._touch_state(connection, key)
    return changed


def mark_through_sequence(
    connection: sqlite3.Connection, session_key: int, through: int
) -> list[str]:
    return _mark_read(connection, session_key, "e.seq <= ?", (through,))


def _mark_read(
    connection: sqlite3.Connection, session_key: int, predicate: str, params: tuple[str | int, ...]
) -> list[str]:
    rows = connection.execute(
        "UPDATE run_notifications SET is_read = 1 WHERE session_key = ? AND is_read = 0 "
        "AND EXISTS (SELECT 1 FROM runs AS r "
        "JOIN entries AS e ON e.entry_key = r.end_entry_key "
        "WHERE r.run_key = run_notifications.run_key "
        "AND r.session_key = run_notifications.session_key "
        "AND r.inherited = 0 AND e.superseded_at_seq IS NULL "
        f"AND {predicate}) "
        "RETURNING (SELECT run_id FROM runs WHERE runs.run_key = run_notifications.run_key)",
        (session_key, *params),
    ).fetchall()
    if rows:
        # Maintain the Generation 1 legacy read field for older writers and readers.
        connection.execute(
            "UPDATE sessions SET read_completion_run_key = latest_completion_run_key "
            "WHERE session_key = ? AND EXISTS (SELECT 1 FROM run_notifications AS n "
            "WHERE n.run_key = latest_completion_run_key AND n.is_read = 1)",
            (session_key,),
        )
    return [row[0] for row in rows]


def schedule_activity(
    connection: sqlite3.Connection, busy: Sequence[SessionAddress] = ()
) -> dict[str, JsonObject]:
    # A Run key identifies the acknowledgement boundary, but its order is
    # admission order. Summary entries are allocated at durable completion.
    activity = {
        row["schedule_id"]: dict(row)
        for row in connection.execute(
            "WITH activity AS ("
            "SELECT n.schedule_id, MAX(r.started_at) AS last_activity_at, "
            "MAX(r.end_entry_key) AS last_completion, "
            "COUNT(*) AS run_count, "
            "SUM(n.eligible = 1 AND n.is_read = 0) AS unread_count, "
            "SUM(n.eligible = 1 AND n.is_read = 0 AND "
            "r.status IN ('failed', 'interrupted')) AS unread_error_count "
            "FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key "
            "JOIN sessions AS s ON s.session_key = n.session_key "
            "WHERE n.schedule_id IS NOT NULL AND s.state = 'live' "
            "AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.entry_key = r.end_entry_key "
            "AND e.superseded_at_seq IS NOT NULL) "
            "GROUP BY n.schedule_id) "
            "SELECT a.schedule_id, a.last_activity_at, last.run_key AS read_through, "
            "a.run_count, a.unread_count, a.unread_error_count FROM activity AS a "
            "LEFT JOIN runs AS last ON last.end_entry_key = a.last_completion"
        )
    }

    for row in activity.values():
        row["visible_unread_count"] = row["unread_count"]
        row["visible_unread_error_count"] = row["unread_error_count"]
    if not any(item["unread_count"] for item in activity.values()):
        return activity

    # Only Sessions with unread schedule results can change the badge on a
    # work-state transition. Read their addresses and counts together.
    busy_addresses = set(busy)
    for row in connection.execute(
        "SELECT n.schedule_id, s.project_id, s.agent_id, s.session_id, COUNT(*) AS unread_count, "
        "SUM(r.status IN ('failed', 'interrupted')) AS error_count "
        "FROM run_notifications AS n JOIN sessions AS s ON s.session_key = n.session_key "
        "JOIN runs AS r ON r.run_key = n.run_key WHERE n.is_read = 0 AND n.eligible = 1 "
        "AND n.schedule_id IS NOT NULL AND s.state = 'live' "
        "AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.entry_key = r.end_entry_key "
        "AND e.superseded_at_seq IS NOT NULL) GROUP BY n.schedule_id, n.session_key "
        "ORDER BY n.schedule_id, n.session_key"
    ):
        item = activity[row["schedule_id"]]
        address = SessionAddress(row["project_id"] or None, row["agent_id"], row["session_id"])
        item.setdefault("unread_sessions", []).append(
            {
                "project_id": address.project_id,
                "agent_id": address.agent_id,
                "session_id": address.session_id,
            }
        )
        if address in busy_addresses:
            item["visible_unread_count"] -= row["unread_count"]
            item["visible_unread_error_count"] -= row["error_count"]
    return activity


def _before_start(connection: sqlite3.Connection, before: int | None) -> str | None:
    """Use the existing Run key cursor to recover the full ordering key."""
    if before is None:
        return None
    row = connection.execute("SELECT started_at FROM runs WHERE run_key = ?", (before,)).fetchone()
    if row is None:
        raise ChatSessionError("The Run history cursor expired. Read the first page again.")
    return str(row["started_at"])


_RUN_PAGE = (
    "AND (? IS NULL OR (r.started_at, r.run_key) < (?, ?)) "
    "ORDER BY r.started_at DESC, r.run_key DESC LIMIT ?"
)


def schedule_runs(
    connection: sqlite3.Connection, schedule_id: str, *, before: int | None, limit: int
) -> JsonObject:
    rows = connection.execute(
        "SELECT r.run_key, r.run_id, r.status, r.started_at, r.completed_at, "
        "r.duration_ms, s.agent_id, s.project_id, s.session_id, "
        "COALESCE(s.title, s.auto_title, s.session_id) AS title, "
        "n.eligible = 1 AND n.is_read = 0 AS unread "
        "FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key "
        "JOIN sessions AS s ON s.session_key = n.session_key "
        "WHERE n.schedule_id = ? AND s.state = 'live' "
        "AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.entry_key = r.end_entry_key "
        "AND e.superseded_at_seq IS NOT NULL) " + _RUN_PAGE,
        (schedule_id, before, _before_start(connection, before), before, limit + 1),
    ).fetchall()
    return {
        "runs": [dict(row) | {"unread": bool(row["unread"])} for row in rows[:limit]],
        "next_before": rows[limit - 1]["run_key"] if len(rows) > limit else None,
    }


_SCHEDULE_RUNS = (
    "FROM run_notifications AS n INDEXED BY run_notifications_by_schedule "
    "CROSS JOIN runs AS r ON r.run_key = n.run_key "
    "JOIN sessions AS s ON s.session_key = n.session_key "
    "WHERE n.schedule_id IN (SELECT value FROM json_each(?)) AND s.state = 'live' "
    "AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.entry_key = r.end_entry_key "
    "AND e.superseded_at_seq IS NOT NULL) "
)
_SCHEDULE_RUN_FIELDS = (
    "SELECT n.schedule_id, r.run_key, r.run_id, r.status, r.started_at, r.completed_at, "
    "r.duration_ms, s.agent_id, s.project_id, s.session_id "
)


def recent_schedule_runs(
    connection: sqlite3.Connection,
    schedule_ids: Sequence[str],
    *,
    before: int | None,
    limit: int,
    failed_only: bool,
) -> JsonObject:
    rows = connection.execute(
        _SCHEDULE_RUN_FIELDS + _SCHEDULE_RUNS + "AND r.completed_at IS NOT NULL "
        "AND (? = 0 OR r.status IN ('failed', 'interrupted')) " + _RUN_PAGE,
        (
            _store_values._json_list(schedule_ids),
            int(failed_only),
            before,
            _before_start(connection, before),
            before,
            limit + 1,
        ),
    ).fetchall()
    return {
        "runs": [dict(row) for row in rows[:limit]],
        "next_before": rows[limit - 1]["run_key"] if len(rows) > limit else None,
    }


def schedule_overview(
    connection: sqlite3.Connection,
    schedule_ids: Sequence[str],
    *,
    day_since: str,
    week_since: str,
    now: str,
    timeline_limit: int,
) -> JsonObject:
    ids = _store_values._json_list(schedule_ids)
    # Compute each aggregate for both cutoffs while walking matching Runs once.
    statuses = ("completed", "failed", "interrupted", "cancelled")
    fields = []
    for window in ("day", "week"):
        fields.append(f"COUNT(*) FILTER (WHERE {window}) AS {window}_runs")
        for status in statuses:
            fields.append(
                f"COUNT(*) FILTER (WHERE {window} AND status = '{status}') AS {window}_{status}"
            )
        fields.append(
            f"AVG(duration_ms) FILTER (WHERE {window} AND completed_at IS NOT NULL) "
            f"AS {window}_average"
        )
    counts = connection.execute(
        "WITH measured AS (SELECT r.started_at >= ? AS day, r.started_at >= ? AS week, "
        "r.status, r.completed_at, r.duration_ms "
        + _SCHEDULE_RUNS
        + "AND r.started_at BETWEEN ? AND ?) SELECT "
        + ", ".join(fields)
        + " FROM measured",
        (day_since, week_since, ids, min(day_since, week_since), now),
    ).fetchone()
    summary: JsonObject = {}
    for window in ("day", "week"):
        values = {key: counts[f"{window}_{key}"] for key in ("runs", *statuses)}
        average = counts[f"{window}_average"]
        values["avg_duration_ms"] = None if average is None else round(average)
        summary[window] = values
    running = connection.execute(
        _SCHEDULE_RUN_FIELDS + _SCHEDULE_RUNS + "AND r.status = 'running'", (ids,)
    ).fetchall()
    summary["running"] = len(running)
    rows = connection.execute(
        _SCHEDULE_RUN_FIELDS + _SCHEDULE_RUNS + "AND r.started_at BETWEEN ? AND ? "
        "AND r.completed_at IS NOT NULL ORDER BY r.started_at DESC, r.run_key DESC LIMIT ?",
        (ids, day_since, now, timeline_limit + 1),
    ).fetchall()
    truncated = len(rows) > timeline_limit
    if truncated:
        rows.pop()
    next_before = rows[-1]["run_key"] if truncated else None
    rows.extend(running)
    rows.sort(key=lambda row: (row["started_at"], row["run_key"]), reverse=True)
    return {"summary": summary, "runs": [dict(row) for row in rows], "next_before": next_before}


def mark_schedule_read(
    connection: sqlite3.Connection, schedule_id: str, through: int
) -> list[tuple[SessionAddress, str]]:
    rows = connection.execute(
        "SELECT s.project_id, s.agent_id, s.session_id, r.run_id FROM run_notifications AS n "
        "JOIN runs AS r ON r.run_key = n.run_key "
        "JOIN sessions AS s ON s.session_key = n.session_key "
        "WHERE n.schedule_id = ? AND n.is_read = 0 "
        "AND r.end_entry_key <= (SELECT boundary.end_entry_key FROM runs AS boundary "
        "JOIN run_notifications AS marker ON marker.run_key = boundary.run_key "
        "WHERE boundary.run_key = ? AND marker.schedule_id = ?) "
        "AND r.completed_at IS NOT NULL AND s.state = 'live'",
        (schedule_id, through, schedule_id),
    ).fetchall()
    by_address: dict[SessionAddress, list[str]] = {}
    for row in rows:
        address = SessionAddress(row["project_id"] or None, row["agent_id"], row["session_id"])
        by_address.setdefault(address, []).append(row["run_id"])
    return [
        (address, run_id)
        for address, run_ids in by_address.items()
        for run_id in mark_runs_read(connection, address, run_ids)
    ]


def adopt_schedule_runs(
    connection: sqlite3.Connection, sources: Sequence[tuple[str, str, str | None, str | None, str]]
) -> None:
    for schedule_id, agent_id, project_id, run_id, policy in sources:
        row = connection.execute(
            "SELECT r.run_key, r.session_key FROM runs AS r "
            "JOIN sessions AS s ON s.session_key = r.session_key "
            "WHERE s.agent_id = ? AND s.project_id = ? AND r.run_id = ? AND r.inherited = 0",
            (agent_id, project_id or "", run_id),
        ).fetchone()
        if row is None:
            continue
        changed = connection.execute(
            "INSERT INTO run_notifications (run_key, session_key, schedule_id, policy) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(run_key) DO UPDATE SET schedule_id = excluded.schedule_id, "
            "policy = excluded.policy "
            "WHERE run_notifications.schedule_id IS NULL",
            (*row, schedule_id, policy),
        ).rowcount
        if changed:
            _store_values._touch_state(connection, row["session_key"])


def run_status(connection: sqlite3.Connection, address: SessionAddress, run_id: str) -> JsonObject:
    key = int(_store_values._require_live(connection, address)["session_key"])
    row = connection.execute(
        "SELECT n.schedule_id, n.eligible, n.is_read, r.status, "
        f"{_store_visibility._CHAT_NOTIFICATION_POLICY_SQL} AS policy "
        "FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key "
        "JOIN sessions AS s ON s.session_key = n.session_key "
        "WHERE n.session_key = ? AND r.run_id = ?",
        (key, run_id),
    ).fetchone()
    return dict(row) if row is not None else {"eligible": False, "is_read": True}
