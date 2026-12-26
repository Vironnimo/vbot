"""Aggregate tier: per-Run rows and hourly usage and Tool cubes over the facts.

The fact tables stay the source of truth. Reconcile records changed units,
validated Session tails and the original contributions of changed requests in
:class:`RollupChanges`. Maintenance adds tail contributions and request deltas;
replaced Sessions and affected Runs are recomputed. Everything happens in the
same write transaction, so readers see matching facts and aggregates. A full
rebuild uses the same aggregation expressions over every unit; incremental
maintenance yields exactly those rows.

Units and their tables:

- A Run (``agg_runs``, one row): its canonical Run record, its own records
  (Model steps, Tool calls, Compactions, errors) and its requests. Requests
  are the ledger requests recorded for its Session generation and Run id; a Run
  without any uses the usage saved in its own records instead.
- A Session's per-hour cubes over its own records: Tool calls (``agg_tools``
  and ``agg_tool_latency``, a duration histogram with
  ``bucket = floor(4 * log2(duration_ms + 1))``), records by role with their
  visible chat steps (``agg_records``), and prompt-cache turns (``agg_cache``
  per hour, ``agg_cache_breaks`` per suspected break). Each Chat turn is
  judged against its predecessor in the whole Session, so the
  judgement does not depend on a report window.
- A ledger unit's requests (``agg_usage``, per hour).

Every Run, Tool call and request has one origin; the first matching rule
wins: ``extension`` (an Extension owns the Session, or the request names an
owner), ``subagent`` (a Sub-Agent Run or Session), ``automation`` (cron and
calendar Runs), ``channel``, ``reflection`` (background learning: the
unattended kinds of Reflection reviews and Librarian passes),
``system``, ``user`` (user Runs and unknown kinds) and ``background`` (a
request without a Run that is not a chat or Compaction request). A request of
an indexed Run takes the Run's origin. Without a Run, Chat keeps its recorded
origin when available. Other requests in an Extension or Sub-Agent Session,
and remaining Chat or Compaction requests, take their Session's origin
(``extension``, ``subagent``, else ``user``). A Tool call takes its Run's
origin, else its Session's.

Money is integer nano-USD: each call's ``amount_usd * 1e9`` rounded half away
from zero, so sums are exact and independent of order.
"""

from __future__ import annotations

import sqlite3

from core.statistics._projection import (
    MICROSECONDS_PER_HOUR,
    hour_sql,
)
from core.statistics._rollup_changes import _WORK_TABLES, RollupChanges, _collect, _names
from core.statistics._rollup_schema import ROLLUP_SCHEMA as ROLLUP_SCHEMA
from core.statistics._rollup_schema import ROLLUP_TABLES
from core.statistics._rollup_sql import _HOUR, TOOL_ORIGIN_SQL, _additive_update
from core.statistics._rollup_sql import _NUSD as _NUSD
from core.statistics._rollup_sql import ORIGINS as ORIGINS
from core.statistics._rollup_sql import USAGE_MEASURES as USAGE_MEASURES
from core.statistics._rollup_sql import USAGE_ORIGIN_SQL as USAGE_ORIGIN_SQL
from core.statistics._run_rollups import _recompute_runs
from core.statistics._usage_rollups import (
    _apply_first_token_deltas,
    _apply_usage_deltas,
    _recompute_usage,
)

_RUN_BATCH = 500


def maintain_rollups(connection: sqlite3.Connection, changes: RollupChanges) -> None:
    """Recompute the aggregates of every unit ``changes`` touched; else write nothing."""
    if not changes.touched():
        return
    for name, columns in _WORK_TABLES.items():
        connection.execute(f"DROP TABLE IF EXISTS temp.{name}")
        connection.execute(
            f"CREATE TEMP TABLE {name} ({columns}, PRIMARY KEY ({_names(columns)})) WITHOUT ROWID"
        )
    if changes.rebuild:
        for table in ROLLUP_TABLES:
            connection.execute(f"DELETE FROM {table}")
        connection.execute(
            "INSERT INTO temp.rollup_runs SELECT session_key, run_id FROM stat_run_records"
        )
        connection.execute(
            "INSERT INTO temp.rollup_fact_sessions SELECT session_key FROM stat_sessions"
        )
        connection.execute("INSERT INTO temp.rollup_units SELECT session_key FROM stat_usage_units")
    else:
        _collect(connection, changes)
    _recompute_runs(connection, batch_size=_RUN_BATCH)
    _recompute_tools(connection)
    _recompute_records(connection)
    _recompute_cache(connection)
    _recompute_usage(connection)
    _recompute_tools(connection, groups=True)
    _recompute_records(connection, append=True)
    _recompute_cache(connection, append=True)
    if changes.usage_changed:
        if not changes.rebuild:
            _apply_usage_deltas(connection)
            _apply_first_token_deltas(connection)
        connection.execute("DROP TABLE temp.rollup_usage_before")
    for name in _WORK_TABLES:
        connection.execute(f"DROP TABLE temp.{name}")


# Prompt-cache-break heuristic (best-effort, derived). A turn is evaluated
# against its predecessor only when no legitimate prefix change explains a cache
# miss; the thresholds keep false positives low rather than catching every
# break.
CACHE_BREAK_READ_RATIO = 0.5
"""A cache read below this share of the previous turn's cache baseline is a suspected break."""
CACHE_BREAK_MAX_GAP_SECONDS = 300
"""Provider prompt caches expire after ~5 idle minutes; longer gaps are expected misses."""
CACHE_BREAK_MIN_BASELINE_TOKENS = 2048
"""Smaller baselines provide too little evidence to judge a drop."""
_MICROSECONDS_PER_SECOND = 1_000_000


def judged_cache_turns_sql(source: str, where: str, unit: str) -> str:
    """Select every Assistant turn of ``source`` that has Usage, with its judgement.

    ``source`` is a FROM clause yielding ``stat_records r`` rows, ``where``
    filters them and ``unit`` names the partition the turns are ordered in.
    Every turn with Usage contributes its accounting totals. A Compaction checkpoint, an
    Agent takeover or an Assistant record without Usage clears the baseline.
    A turn is evaluated against the immediately preceding turn when that turn
    used the same Model, had a large enough cache baseline and ran within the
    cache lifetime. Break detection uses measured cache counters of the final
    physical requests, including a reported zero for the current read.
    """
    return f"""
        WITH stream AS (
            SELECT {unit} AS unit, r.seq, r.timestamp, r.instant,
                CASE WHEN c.has_model = 1 THEN c.model_key END AS model_key,
                COALESCE(c.input_tokens, 0) AS input_tokens,
                COALESCE(c.cache_read_tokens, 0) AS cache_read_tokens,
                COALESCE(c.cache_write_tokens, 0) AS cache_write_tokens,
                r.request_input_tokens, r.request_cache_read_tokens,
                r.request_cache_baseline_tokens,
                (r.role = 'assistant' AND COALESCE(c.has_usage, 0) = 1) AS turn
            FROM {source}
            LEFT JOIN stat_calls c
                ON c.session_key = r.session_key AND c.seq = r.seq AND c.kind = 0
            WHERE {where}
                AND r.role IN ('assistant', 'compaction_checkpoint', 'agent_takeover')
        ),
        turns AS (
            SELECT unit, seq, timestamp, instant, model_key, input_tokens,
                cache_read_tokens, cache_write_tokens, request_cache_read_tokens, turn,
                LAG(turn) OVER turn_order AS previous_turn,
                LAG(model_key) OVER turn_order AS previous_model_key,
                LAG(request_input_tokens) OVER turn_order AS previous_input_tokens,
                LAG(request_cache_baseline_tokens) OVER turn_order AS cache_baseline_tokens,
                LAG(instant) OVER turn_order AS previous_instant
            FROM stream
            WINDOW turn_order AS (PARTITION BY unit ORDER BY seq)
        ),
        judged AS (
            SELECT unit, seq, timestamp, instant, model_key, input_tokens,
                cache_read_tokens, cache_write_tokens, request_cache_read_tokens,
                previous_input_tokens, cache_baseline_tokens,
                COALESCE(
                    previous_turn = 1
                    AND previous_model_key = model_key
                    AND request_cache_read_tokens IS NOT NULL
                    AND cache_baseline_tokens >= {CACHE_BREAK_MIN_BASELINE_TOKENS}
                    AND instant - previous_instant
                        BETWEEN 0 AND {CACHE_BREAK_MAX_GAP_SECONDS * _MICROSECONDS_PER_SECOND},
                    0
                ) AS evaluated
            FROM turns
            WHERE turn = 1
        )
        SELECT unit, seq, timestamp, instant, model_key, input_tokens, cache_read_tokens,
            cache_write_tokens, request_cache_read_tokens, previous_input_tokens,
            cache_baseline_tokens, evaluated,
            (evaluated = 1
                AND request_cache_read_tokens < cache_baseline_tokens * {CACHE_BREAK_READ_RATIO}
            ) AS incident
        FROM judged
    """


def _fact_source(table: str, *, append: bool) -> str:
    source = "temp.rollup_appends d" if append else "temp.rollup_fact_sessions d"
    return f"{source} CROSS JOIN {table} r ON r.session_key = d.session_key" + (
        " AND r.seq >= d.first_seq" if append else ""
    )


def _recompute_tools(connection: sqlite3.Connection, *, groups: bool = False) -> None:
    facts = (
        "temp.rollup_tool_groups d CROSS JOIN stat_tools r "
        "ON r.session_key = d.session_key AND r.name = d.name "
        f"AND r.instant >= d.hour * {MICROSECONDS_PER_HOUR} "
        f"AND r.instant < (d.hour + 1) * {MICROSECONDS_PER_HOUR}"
        if groups
        else _fact_source("stat_tools", append=False)
    )
    conditions = (
        f"{TOOL_ORIGIN_SQL} = d.origin AND NOT EXISTS ("
        "SELECT 1 FROM temp.rollup_fact_sessions f WHERE f.session_key = d.session_key)"
        if groups
        else "1"
    )
    source = f"""
        FROM {facts}
        CROSS JOIN stat_sessions s ON s.session_key = d.session_key
        LEFT JOIN stat_run_records rr ON rr.session_key = r.session_key AND rr.run_id = r.run_id
    """
    connection.execute(
        f"""
        INSERT INTO agg_tools (
            hour, session_key, origin, name, calls, accepted, rejected, unknown,
            duration_calls, duration_ms, max_ms
        )
        SELECT {_HOUR} AS hour, r.session_key, {TOOL_ORIGIN_SQL} AS origin, r.name, COUNT(*),
            SUM(r.outcome IS 1), SUM(r.outcome IS 0), SUM(r.outcome IS NULL),
            COUNT(r.duration_ms), COALESCE(SUM(r.duration_ms), 0), MAX(r.duration_ms)
        {source}
        WHERE {conditions}
        GROUP BY hour, r.session_key, origin, r.name
        """
    )
    connection.execute(
        f"""
        INSERT INTO agg_tool_latency (hour, session_key, origin, name, bucket, count)
        SELECT {_HOUR} AS hour, r.session_key, {TOOL_ORIGIN_SQL} AS origin, r.name,
            r.latency_bucket, COUNT(*)
        {source}
        WHERE r.latency_bucket IS NOT NULL AND {conditions}
        GROUP BY hour, r.session_key, origin, r.name, r.latency_bucket
        """
    )


def _recompute_records(connection: sqlite3.Connection, *, append: bool = False) -> None:
    """Records by hour and role; ``visible_steps`` are visible chat Model steps."""
    update = (
        _additive_update("agg_records", "hour, session_key, role", "records, visible_steps")
        if append
        else ""
    )
    connection.execute(
        f"""
        INSERT INTO agg_records (hour, session_key, role, records, visible_steps)
        SELECT {_HOUR} AS hour, r.session_key, r.role, COUNT(*), COUNT(c.seq)
        FROM {_fact_source("stat_records", append=append)}
        LEFT JOIN stat_calls c ON c.session_key = r.session_key AND c.seq = r.seq
            AND c.kind = 0 AND c.visible = 1
        GROUP BY hour, r.session_key, r.role
        {update}
        """
    )


def _recompute_cache(connection: sqlite3.Connection, *, append: bool = False) -> None:
    source = (
        "temp.rollup_fact_sessions d CROSS JOIN stat_records r ON r.session_key = d.session_key"
    )
    if append:
        # Include exactly the preceding cache-relevant record, even when it is
        # a reset (checkpoint, takeover or Assistant without Usage). Timestamps
        # need not be ordered and its hour may precede the appended tail's hour.
        source = """temp.rollup_appends d CROSS JOIN stat_records r
            ON r.session_key = d.session_key AND r.seq >= COALESCE((
                SELECT MAX(p.seq) FROM stat_records p
                WHERE p.session_key = d.session_key AND p.seq < d.first_seq
                    AND p.role IN ('assistant', 'compaction_checkpoint', 'agent_takeover')
            ), d.first_seq)"""
    judged = judged_cache_turns_sql(source, "1", "r.session_key")
    if append:
        columns = (
            "unit, seq, timestamp, instant, model_key, input_tokens, cache_read_tokens, "
            "cache_write_tokens, request_cache_read_tokens, previous_input_tokens, "
            "cache_baseline_tokens, evaluated, incident"
        )
        judged = (
            f"SELECT {', '.join('t.' + name for name in columns.split(', '))} "
            f"FROM ({judged}) t JOIN temp.rollup_appends d ON d.session_key = t.unit "
            "WHERE t.seq >= d.first_seq"
        )
    connection.execute("DROP TABLE IF EXISTS temp.rollup_cache_turns")
    connection.execute("CREATE TEMP TABLE rollup_cache_turns AS " + judged)
    update = (
        _additive_update(
            "agg_cache",
            "hour, session_key",
            "turns, input_tokens, cache_read_tokens, cache_write_tokens, "
            "evaluated_turns, suspected_turns",
            maxima="last_instant",
        )
        if append
        else ""
    )
    connection.execute(
        f"""
        INSERT INTO agg_cache (
            hour, session_key, turns, input_tokens, cache_read_tokens, cache_write_tokens,
            evaluated_turns, suspected_turns, last_instant
        )
        SELECT {hour_sql("t.instant")} AS hour, t.unit, COUNT(*),
            SUM(t.input_tokens), SUM(t.cache_read_tokens), SUM(t.cache_write_tokens),
            SUM(t.evaluated), SUM(t.incident), MAX(t.instant)
        FROM temp.rollup_cache_turns t
        GROUP BY hour, t.unit
        {update}
        """
    )
    connection.execute(
        """
        INSERT INTO agg_cache_breaks (
            session_key, seq, instant, model_key, previous_input_tokens, cache_baseline_tokens,
            cache_read_tokens
        )
        SELECT t.unit, t.seq, t.instant, t.model_key, t.previous_input_tokens,
            t.cache_baseline_tokens, t.request_cache_read_tokens
        FROM temp.rollup_cache_turns t WHERE t.incident = 1
        """
    )
    connection.execute("DROP TABLE temp.rollup_cache_turns")
