"""Recompute Usage units or apply call and first-token frequency deltas."""

from __future__ import annotations

import sqlite3

from core.statistics._rollup_sql import (
    _HOUR,
    _MEASURE_SQL,
    USAGE_MEASURES,
    USAGE_ORIGIN_SQL,
    _additive_update,
)

_USAGE_CUBE_MEASURES = tuple(name for name in USAGE_MEASURES if name != "failed_calls")
# A request that did not fail has failure class '' and HTTP status 0; one that
# recorded no Connection (Chat before 2026-10-30) has connection_id ''.
_USAGE_KEYS = (
    "hour, unit_key, origin, model_key, connection_id, kind, status, failure_class, http_status"
)
_USAGE_COLUMNS = f"{_USAGE_KEYS}, {', '.join(_USAGE_CUBE_MEASURES)}"
_FIRST_TOKEN_KEYS = f"{_USAGE_KEYS}, first_token_ms"
_FIRST_TOKEN_COLUMNS = f"{_FIRST_TOKEN_KEYS}, calls"


def _usage_select(
    source: str, where: str, *, sequence: bool = False, first_token: bool = False
) -> str:
    measures = (
        "c.first_token_ms, COUNT(*)"
        if first_token
        else ", ".join(_MEASURE_SQL[name] for name in _USAGE_CUBE_MEASURES)
    )
    # SQLite resolves a GROUP BY name to a source column before a result
    # alias, and a before-image source has columns named like the keys, so
    # the keys group by their expressions. The Session join names its own
    # ``s.generation_id <> ''``: only that term lets SQLite use the partial
    # generation index instead of scanning ``stat_sessions`` per request.
    keys = (
        f"{'r.seq, ' if sequence else ''}{_HOUR}, r.session_key, {USAGE_ORIGIN_SQL}, "
        "c.model_key, COALESCE(r.connection_id, ''), c.purpose, r.status, "
        "COALESCE(r.failure_class, ''), COALESCE(r.http_status, 0)"
    )
    return f"""
        SELECT {"r.seq, " if sequence else ""}{_HOUR} AS hour, r.session_key,
            {USAGE_ORIGIN_SQL} AS origin,
            c.model_key, COALESCE(r.connection_id, '') AS connection_id, c.purpose, r.status,
            COALESCE(r.failure_class, '') AS failure_class,
            COALESCE(r.http_status, 0) AS http_status,
            {measures}
        FROM {source}
        CROSS JOIN stat_usage_units u ON u.session_key = r.session_key
        CROSS JOIN stat_usage_calls c ON c.session_key = r.session_key AND c.seq = r.seq
        LEFT JOIN stat_sessions s ON s.generation_id = u.session_generation_id
            AND s.generation_id <> ''
        LEFT JOIN stat_run_records rr ON rr.session_key = s.session_key AND rr.run_id = r.run_id
        WHERE {where}
            {"AND c.first_token_ms IS NOT NULL" if first_token else ""}
        GROUP BY {keys}{", c.first_token_ms" if first_token else ""}
    """


def _recompute_usage(connection: sqlite3.Connection) -> None:
    for table, columns, first_token in (
        ("agg_usage", _USAGE_COLUMNS, False),
        ("agg_first_token", _FIRST_TOKEN_COLUMNS, True),
    ):
        connection.execute(
            f"INSERT INTO {table} ({columns}) "
            + _usage_select(
                "temp.rollup_units d CROSS JOIN stat_usage_records r ON r.session_key = d.unit_key",
                "1",
                first_token=first_token,
            )
        )


def _apply_usage_deltas(connection: sqlite3.Connection) -> None:
    """Subtract original calls and add their final, repriced versions in exact integers."""
    connection.execute("DROP TABLE IF EXISTS temp.rollup_usage_deltas")
    connection.execute(
        f"CREATE TEMP TABLE rollup_usage_deltas AS SELECT {_USAGE_KEYS}, "
        + ", ".join(f"-{name} AS {name}" for name in _USAGE_CUBE_MEASURES)
        + " FROM temp.rollup_usage_before b WHERE b.unit_key IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM temp.rollup_units d WHERE d.unit_key = b.unit_key)"
    )
    connection.execute(
        f"INSERT INTO temp.rollup_usage_deltas ({_USAGE_COLUMNS}) "
        + _usage_select(
            "temp.rollup_usage_before b CROSS JOIN stat_usage_records r ON r.seq = b.seq",
            "NOT EXISTS (SELECT 1 FROM temp.rollup_units d WHERE d.unit_key = r.session_key)",
        )
    )
    connection.execute(
        f"INSERT INTO agg_usage ({_USAGE_COLUMNS}) SELECT {_USAGE_KEYS}, "
        + ", ".join(f"SUM({name})" for name in _USAGE_CUBE_MEASURES)
        + f" FROM temp.rollup_usage_deltas GROUP BY {_USAGE_KEYS}"
        + _additive_update("agg_usage", _USAGE_KEYS, ", ".join(_USAGE_CUBE_MEASURES))
    )
    connection.execute(
        f"DELETE FROM agg_usage WHERE ({_USAGE_KEYS}) IN "
        f"(SELECT {_USAGE_KEYS} FROM temp.rollup_usage_deltas) AND calls = 0"
    )
    connection.execute("DROP TABLE temp.rollup_usage_deltas")


def _apply_first_token_deltas(connection: sqlite3.Connection) -> None:
    """Maintain exact millisecond frequency counts from the same call before-images."""
    connection.execute("DROP TABLE IF EXISTS temp.rollup_first_token_deltas")
    connection.execute(
        f"CREATE TEMP TABLE rollup_first_token_deltas AS SELECT {_FIRST_TOKEN_KEYS}, "
        "-first_token_calls AS calls FROM temp.rollup_usage_before b "
        "WHERE b.first_token_calls > 0 "
        "AND NOT EXISTS (SELECT 1 FROM temp.rollup_units d WHERE d.unit_key = b.unit_key)"
    )
    connection.execute(
        f"INSERT INTO temp.rollup_first_token_deltas ({_FIRST_TOKEN_COLUMNS}) "
        + _usage_select(
            "temp.rollup_usage_before b CROSS JOIN stat_usage_records r ON r.seq = b.seq",
            "NOT EXISTS (SELECT 1 FROM temp.rollup_units d WHERE d.unit_key = r.session_key)",
            first_token=True,
        )
    )
    connection.execute(
        f"INSERT INTO agg_first_token ({_FIRST_TOKEN_COLUMNS}) "
        f"SELECT {_FIRST_TOKEN_KEYS}, SUM(calls) FROM temp.rollup_first_token_deltas "
        f"GROUP BY {_FIRST_TOKEN_KEYS}"
        + _additive_update("agg_first_token", _FIRST_TOKEN_KEYS, "calls")
    )
    connection.execute(
        f"DELETE FROM agg_first_token WHERE ({_FIRST_TOKEN_KEYS}) IN "
        f"(SELECT {_FIRST_TOKEN_KEYS} FROM temp.rollup_first_token_deltas) AND calls = 0"
    )
    connection.execute("DROP TABLE temp.rollup_first_token_deltas")
