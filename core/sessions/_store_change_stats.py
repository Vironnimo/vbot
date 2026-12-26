"""Changed files across own Runs of one Session or a merged Agent tree."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from itertools import batched

from core.sessions import _store_values
from core.sessions._types import (
    JsonObject,
    SessionAddress,
)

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
