"""Select durable records needed alongside a complete live Run snapshot."""

import sqlite3


def live_run_rows(
    connection: sqlite3.Connection,
    rows: list[sqlite3.Row],
    *,
    session_key: int,
    live_run_id: str,
) -> list[sqlite3.Row]:
    """Keep the live Run's position, User occurrences and latest measured step.

    The caller rechecks the active Run after this read. Its timeline replaces
    every row of this Run before delivery, but needs the stored User messages
    to recover editability, positions and Automation attribution. Leave mixed
    segments to the ordinary fold so standalone rows keep their exact places.
    """
    if not rows or (key := rows[-1]["run_key"]) is None:
        return rows
    live = connection.execute(
        "SELECT u.last_seq FROM runs AS r LEFT JOIN run_usage_totals AS u USING (run_key) "
        "WHERE r.run_key = ? AND r.session_key = ? AND r.run_id = ? "
        "AND r.inherited = 0 AND r.status = 'running' "
        "AND (u.run_key IS NULL OR u.last_seq IS NOT NULL)",
        (key, session_key, live_run_id),
    ).fetchone()
    if live is None:
        return rows
    start = next(index for index, row in enumerate(rows) if row["run_key"] == key)
    tail = rows[start:]
    if any(row["run_key"] != key or row["role"] == "agent_takeover" for row in tail):
        return rows

    # Keep the first visible record for the older-page cursor. An automatic
    # Run can receive its first User message after work has begun. Preserve
    # the leading events through the input or a definite work row so the
    # ordinary fold assigns that message the same Steer ordinal as live.
    keep = 1
    if tail[0]["role"] != "user" and any(row["role"] == "user" for row in tail):
        keep = 1 + next(
            index
            for index, row in enumerate(tail)
            if row["role"] in {"user", "tool", "compaction_checkpoint"}
        )
    return rows[: start + keep] + [
        row
        for row in tail[keep:]
        if row["role"] in {"user", "error"} or row["seq"] == live["last_seq"]
    ]
