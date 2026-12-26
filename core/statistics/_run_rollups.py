"""Compute retained Run totals and Model contributions in bounded batches."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from core.statistics._rollup_sql import (
    _MEASURE_SQL,
    USAGE_MEASURES,
    run_origin_sql,
)

# Measures of ledger requests only: saved Session usage keeps no request record.
_REQUEST_MEASURES = ("failed_calls", "duration_calls", "duration_ms")
# A per-Model and purpose row of a Run: key, run id, Model, has Model, purpose,
# first use, then ``USAGE_MEASURES``.
_MODEL_KEY, _HAS_MODEL, _PURPOSE, _FIRST_USE, _MEASURES = 2, 3, 4, 5, 6
_MEASURE = {name: _MEASURES + position for position, name in enumerate(USAGE_MEASURES)}
_RUN_MODEL_SQL = ", ".join(_MEASURE_SQL[name] for name in USAGE_MEASURES)
# Saved usage has no request record, so it records no failed attempts or durations.
_SAVED_RUN_MODEL_SQL = ", ".join(
    "0" if name in _REQUEST_MEASURES else _MEASURE_SQL[name] for name in USAGE_MEASURES
)
# The request measures ``agg_runs`` keeps, in its column order.
_RUN_MEASURES = (
    "calls",
    "failed_calls",
    "input_tokens",
    "estimated_input_tokens",
    "output_tokens",
    "estimated_output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reported_nusd",
    "reported_calls",
    "included_calls",
    "estimated_nusd",
    "estimated_calls",
    "list_nusd",
    "list_calls",
    "allowance_nusd",
    "allowance_calls",
    "unpriced_calls",
)

_RUN_RANGE = "(d.session_key, d.run_id) BETWEEN (?, ?) AND (?, ?)"
_RUN_COLUMNS = (
    "session_key, run_id, origin, run_kind, status, completion_reason, start_instant, "
    "end_instant, duration_ms, iterations, model_steps, visible_messages, user_messages, "
    "first_visible_ms, tool_calls, tool_rejected, tool_ms, compactions, errors, "
    f"{', '.join(_RUN_MEASURES)}, "
    "primary_model, models, kinds, changed_files, lines_added, lines_removed"
)


def _recompute_runs(connection: sqlite3.Connection, *, batch_size: int) -> None:
    cursor = connection.execute(
        f"""
        SELECT d.session_key, d.run_id, {run_origin_sql("s", "rr.run_kind")}, rr.run_kind,
            rr.status, rr.completion_reason, rr.start_instant, rr.end_instant, rr.duration_ms,
            rr.iteration_count, rr.changed_files, rr.lines_added, rr.lines_removed
        FROM temp.rollup_runs d
        CROSS JOIN stat_run_records rr ON rr.session_key = d.session_key AND rr.run_id = d.run_id
        CROSS JOIN stat_sessions s ON s.session_key = d.session_key
        ORDER BY d.session_key, d.run_id
        """
    )
    while runs := cursor.fetchmany(batch_size):
        _write_run_batch(connection, runs)


def _write_run_batch(connection: sqlite3.Connection, runs: list[tuple[Any, ...]]) -> None:
    # The cursor follows rollup_runs' primary key. Restrict every grouped query
    # to the same range so a rebuild holds just one batch of Run facts in memory.
    bounds = (*runs[0][:2], *runs[-1][:2])
    steps = {
        (row[0], row[1]): row[2:]
        for row in connection.execute(
            f"""
            SELECT d.session_key, d.run_id,
                SUM(r.role = 'assistant'), COUNT(v.seq), MIN(v.instant),
                SUM(r.role = 'user'), SUM(r.role = 'compaction_checkpoint'),
                SUM(r.role = 'error')
            FROM temp.rollup_runs d
            CROSS JOIN stat_records r ON r.session_key = d.session_key AND r.run_id = d.run_id
            LEFT JOIN stat_calls v ON v.session_key = r.session_key AND v.seq = r.seq
                AND v.kind = 0 AND v.visible = 1
            WHERE {_RUN_RANGE}
            GROUP BY d.session_key, d.run_id
            """,
            bounds,
        )
    }
    # SQLite may otherwise scan all the Session's Tool invocations for each Run.
    tools = {
        (row[0], row[1]): row[2:]
        for row in connection.execute(
            "SELECT d.session_key, d.run_id, COUNT(t.invocation_key), SUM(t.outcome IS 0), "
            "COALESCE(SUM(t.duration_ms), 0) FROM temp.rollup_runs d "
            "CROSS JOIN stat_tools t INDEXED BY stat_tools_run "
            "ON t.session_key = d.session_key AND t.run_id = d.run_id "
            f"WHERE {_RUN_RANGE} GROUP BY d.session_key, d.run_id",
            bounds,
        )
    }
    ledger = _model_rows(
        connection,
        f"""
        SELECT d.session_key, d.run_id, c.model_key, c.has_model, c.purpose, MIN(c.instant),
            {_RUN_MODEL_SQL}
        FROM temp.rollup_runs d
        CROSS JOIN stat_sessions s ON s.session_key = d.session_key
        CROSS JOIN stat_usage_units u ON u.session_generation_id = s.generation_id
            AND u.session_generation_id <> ''
        CROSS JOIN stat_usage_records r ON r.session_key = u.session_key AND r.run_id = d.run_id
        CROSS JOIN stat_usage_calls c ON c.session_key = r.session_key AND c.seq = r.seq
        WHERE {_RUN_RANGE}
        GROUP BY d.session_key, d.run_id, c.model_key, c.has_model, c.purpose
        """,
        bounds,
    )
    if any(run[:2] not in ledger for run in runs):
        saved = _model_rows(
            connection,
            f"""
            SELECT d.session_key, d.run_id, c.model_key, c.has_model, c.purpose, MIN(c.instant),
                {_SAVED_RUN_MODEL_SQL}
            FROM temp.rollup_runs d
            CROSS JOIN stat_records r ON r.session_key = d.session_key AND r.run_id = d.run_id
            CROSS JOIN stat_calls c ON c.session_key = r.session_key AND c.seq = r.seq
            WHERE {_RUN_RANGE}
            GROUP BY d.session_key, d.run_id, c.model_key, c.has_model, c.purpose
            """,
            bounds,
        )
    else:
        saved = {}
    rows = []
    model_rows: list[tuple[Any, ...]] = []
    for run in runs:
        key = (run[0], run[1])
        start_instant = run[6]
        (
            model_steps,
            visible_messages,
            first_visible,
            user_messages,
            compactions,
            errors,
        ) = steps.get(key, (0, 0, None, 0, 0, 0))
        tool_calls, tool_rejected, tool_ms = tools.get(key, (0, 0, 0))
        # Ledger requests are authoritative; saved usage covers Runs without any.
        models = ledger.get(key) or saved.get(key, [])
        model_rows.extend(_run_model_rows(key, models))
        rows.append(
            (
                *run[:9],
                run[9],
                model_steps,
                visible_messages,
                user_messages,
                None if first_visible is None else max(0, (first_visible - start_instant) // 1000),
                tool_calls,
                tool_rejected,
                tool_ms,
                compactions,
                errors,
                *_run_usage(models),
                *run[10:],
            )
        )
    connection.executemany(
        f"INSERT INTO agg_runs ({_RUN_COLUMNS}) "
        f"VALUES ({', '.join('?' for _column in _RUN_COLUMNS.split(','))})",
        rows,
    )
    connection.executemany(
        f"INSERT INTO agg_run_models (session_key, run_id, model_key, "
        f"{', '.join(USAGE_MEASURES)}) VALUES ({', '.join('?' * (3 + len(USAGE_MEASURES)))})",
        model_rows,
    )


def _model_rows(
    connection: sqlite3.Connection, sql: str, bounds: tuple[Any, ...]
) -> dict[tuple[int, str], list[tuple[Any, ...]]]:
    grouped: dict[tuple[int, str], list[tuple[Any, ...]]] = {}
    for row in connection.execute(sql, bounds):
        grouped.setdefault((row[0], row[1]), []).append(tuple(row))
    return grouped


def _run_usage(models: list[tuple[Any, ...]]) -> tuple[Any, ...]:
    """Sum a Run's per-Model and purpose request rows; name its Models by first use.

    The primary Model is the one with the most input tokens (ties by name);
    ``kinds`` lists the distinct request purposes by name.
    """
    sums = [sum(row[_MEASURE[name]] or 0 for row in models) for name in _RUN_MEASURES]
    first_use: dict[str, int] = {}
    inputs: dict[str, int] = {}
    for row in models:
        if row[_HAS_MODEL]:
            key = row[_MODEL_KEY]
            first_use[key] = min(first_use.get(key, row[_FIRST_USE]), row[_FIRST_USE])
            inputs[key] = inputs.get(key, 0) + row[_MEASURE["input_tokens"]]
    primary = min(inputs, key=lambda key: (-inputs[key], key), default=None)
    ordered = sorted(first_use, key=lambda key: (first_use[key], key))
    return (
        *sums,
        primary,
        json.dumps(ordered, separators=(",", ":")),
        json.dumps(sorted({row[_PURPOSE] for row in models}), separators=(",", ":")),
    )


def _run_model_rows(key: tuple[int, str], models: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """The Run's ``agg_run_models`` rows: its request measures summed per Model key."""
    by_model: dict[str, list[int]] = {}
    for row in models:
        sums = by_model.setdefault(row[_MODEL_KEY], [0] * len(USAGE_MEASURES))
        for position in range(len(USAGE_MEASURES)):
            sums[position] += row[_MEASURES + position] or 0
    return [(*key, model, *sums) for model, sums in sorted(by_model.items())]
