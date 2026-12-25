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

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from core.runs import UNATTENDED_RUN_KINDS
from core.statistics._projection import (
    COST_CATALOG,
    COST_INCLUDED,
    COST_PROVIDER_ESTIMATE,
    MICROSECONDS_PER_HOUR,
    hour_sql,
)
from core.statistics._rollup_schema import ROLLUP_SCHEMA as ROLLUP_SCHEMA
from core.statistics._rollup_schema import ROLLUP_TABLES

# Session cubes: additive on validated tails, recomputed after replacement.
_SESSION_CUBES = ("agg_tools", "agg_tool_latency", "agg_records", "agg_cache", "agg_cache_breaks")

_CHAT_ORIGINS = (
    "extension",
    "subagent",
    "automation",
    "channel",
    "reflection",
    "system",
    "user",
)
ORIGINS = (*_CHAT_ORIGINS, "background")

# One Session address as the index stores it: project id ("" for none), Agent, Session.
SessionKey = tuple[str, str, str]


@dataclass
class RollupChanges:
    """The aggregate units one reconcile touched.

    ``rebuild`` recomputes every aggregate. ``sessions`` recompute a Session's
    Runs and per-Session cubes whole (also after its removal);
    ``fact_sessions`` recompute the cubes when historical Tool origins changed;
    ``appends`` adds only the tail beginning at its first sequence.
    ``generations`` recompute the ledger units tied to a Session generation,
    whose requests take their origin from that Session. ``runs`` are ``(session_key, run_id)``;
    ``units`` are ledger unit keys; ``unit_runs`` are ``(unit_key, run_id)`` of changed requests,
    which recompute the Run in that unit's Session generation. Changed requests stage their
    original contributions once, before mutation; maintenance adds their final
    difference unless their whole unit is already being recomputed.
    """

    rebuild: bool = False
    sessions: set[int] = field(default_factory=set)
    generations: set[str] = field(default_factory=set)
    runs: set[tuple[int, str]] = field(default_factory=set)
    fact_sessions: set[int] = field(default_factory=set)
    appends: dict[int, int] = field(default_factory=dict)
    tool_groups: set[tuple[int, int, str, str]] = field(default_factory=set)
    units: set[int] = field(default_factory=set)
    unit_runs: set[tuple[int, str]] = field(default_factory=set)
    usage_changed: bool = False

    def session(self, session_key: int, generation_id: str) -> None:
        """A Session's facts were replaced, added or removed, or its flags changed."""
        self.sessions.add(session_key)
        self.generations.add(generation_id)

    def session_runs(self, session_key: int, run_ids: Iterable[str]) -> None:
        self.runs.update((session_key, run_id) for run_id in run_ids)

    def usage_call(self, unit_key: int, run_id: str | None) -> None:
        """A ledger request of ``unit_key`` and ``run_id`` was added, changed or moved away."""
        if run_id:
            self.unit_runs.add((unit_key, run_id))

    def tool_call(
        self, connection: sqlite3.Connection, session_key: int, invocation_key: int
    ) -> None:
        """Retain a changed Tool's old or new hourly group, before/after its upsert."""
        if self.rebuild:
            return
        origin = (
            f"CASE WHEN rr.run_id IS NOT NULL THEN {run_origin_sql('s', 'rr.run_kind')} "
            f"ELSE {session_origin_sql('s')} END"
        )
        row = connection.execute(
            f"SELECT {hour_sql('r.instant')}, r.session_key, {origin}, r.name "
            "FROM stat_tools r CROSS JOIN stat_sessions s ON s.session_key = r.session_key "
            "LEFT JOIN stat_run_records rr ON rr.session_key = r.session_key "
            "AND rr.run_id = r.run_id "
            "WHERE r.session_key = ? AND r.invocation_key = ?",
            (session_key, invocation_key),
        ).fetchone()
        if row is not None:
            self.tool_groups.add((int(row[0]), int(row[1]), str(row[2]), str(row[3])))

    def run_origins(
        self,
        connection: sqlite3.Connection,
        session_key: int,
        address: SessionKey,
        run_ids: Iterable[str],
        first_seq: int,
    ) -> None:
        """Retain old origins before Run identities change.

        A newly admitted Run usually has no indexed contributions yet. Older
        requests can precede admission, however, and gain the Run's origin.
        Only historical Tools require a Session cube rebuild; records and cache
        judgements never depend on a Run identity.
        """
        if self.rebuild:
            return
        for run_id in run_ids:
            if connection.execute(
                "SELECT 1 FROM stat_tools WHERE session_key = ? AND run_id = ? LIMIT 1",
                (session_key, run_id),
            ).fetchone():
                self.fact_sessions.add(session_key)
            for (seq,) in connection.execute(
                "SELECT r.seq FROM stat_sessions s CROSS JOIN stat_usage_units u "
                "ON u.session_generation_id = s.generation_id AND u.session_generation_id <> '' "
                "CROSS JOIN stat_usage_records r "
                "ON r.session_key = u.session_key WHERE s.session_key = ? AND r.run_id = ?",
                (session_key, run_id),
            ):
                self.usage_record(connection, int(seq))

    def usage_record(self, connection: sqlite3.Connection, seq: int) -> None:
        """Retain the original contribution before a call changes, including pricing.

        A new request has its record but no call yet, and stages an empty marker.
        Repeated ledger pages and later repricing keep the first contribution.
        Temp storage keeps catch-up pages bounded instead of retaining all calls
        in Python. A full rebuild needs no old contributions.
        """
        if self.rebuild:
            return
        if not self.usage_changed:
            connection.execute("DROP TABLE IF EXISTS temp.rollup_usage_before")
            connection.execute(
                "CREATE TEMP TABLE rollup_usage_before AS SELECT "
                f"NULL AS seq, {_USAGE_COLUMNS} FROM agg_usage WHERE 0"
            )
            connection.execute(
                "CREATE UNIQUE INDEX temp.rollup_usage_before_seq ON rollup_usage_before(seq)"
            )
            self.usage_changed = True
        if connection.execute(
            "SELECT 1 FROM temp.rollup_usage_before WHERE seq = ?", (seq,)
        ).fetchone():
            return
        connection.execute(
            f"INSERT INTO temp.rollup_usage_before (seq, {_USAGE_COLUMNS}) "
            + _usage_select("stat_usage_records r", "r.seq = ?", sequence=True),
            (seq,),
        )
        connection.execute(
            "INSERT OR IGNORE INTO temp.rollup_usage_before (seq) VALUES (?)", (seq,)
        )

    def touched(self) -> bool:
        return self.rebuild or any(
            (
                self.sessions,
                self.generations,
                self.runs,
                self.fact_sessions,
                self.appends,
                self.tool_groups,
                self.units,
                self.unit_runs,
                self.usage_changed,
            )
        )


# Work tables of one maintenance pass, each keyed by its columns.
_WORK_TABLES = {
    "rollup_sessions": "session_key INTEGER",
    "rollup_runs": "session_key INTEGER, run_id TEXT",
    "rollup_fact_sessions": "session_key INTEGER",
    "rollup_appends": "session_key INTEGER, first_seq INTEGER",
    "rollup_tool_groups": "hour INTEGER, session_key INTEGER, origin TEXT, name TEXT",
    "rollup_units": "unit_key INTEGER",
    "rollup_generations": "generation_id TEXT",
    "rollup_unit_runs": "unit_key INTEGER, run_id TEXT",
}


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
    _recompute_runs(connection)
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


def _names(columns: str) -> str:
    return ", ".join(column.split()[0] for column in columns.split(","))


def _collect(connection: sqlite3.Connection, changes: RollupChanges) -> None:
    """Resolve the touched units and delete their current aggregate rows."""

    def insert(name: str, rows: Iterable[tuple[Any, ...]]) -> None:
        count = len(_WORK_TABLES[name].split(","))
        connection.executemany(
            f"INSERT OR IGNORE INTO temp.{name} VALUES ({', '.join('?' * count)})", rows
        )

    insert("rollup_sessions", ((key,) for key in changes.sessions))
    insert("rollup_runs", changes.runs)
    insert("rollup_fact_sessions", ((key,) for key in changes.sessions | changes.fact_sessions))
    insert(
        "rollup_appends",
        (
            (key, first)
            for key, first in changes.appends.items()
            if key not in changes.sessions and key not in changes.fact_sessions
        ),
    )
    insert("rollup_units", ((key,) for key in changes.units))
    insert("rollup_generations", ((generation,) for generation in changes.generations))
    insert("rollup_unit_runs", changes.unit_runs)
    insert("rollup_tool_groups", changes.tool_groups)
    # Whole Sessions recompute every current Run; changed requests recompute
    # the Run of their unit's Session (through the partial generation index,
    # see ``_usage_select``); a changed Session recomputes the ledger units at
    # its address.
    connection.execute(
        "INSERT OR IGNORE INTO temp.rollup_runs SELECT rr.session_key, rr.run_id "
        "FROM temp.rollup_sessions d CROSS JOIN stat_run_records rr "
        "ON rr.session_key = d.session_key"
    )
    connection.execute(
        "INSERT OR IGNORE INTO temp.rollup_runs SELECT s.session_key, d.run_id "
        "FROM temp.rollup_unit_runs d CROSS JOIN stat_usage_units u ON u.session_key = d.unit_key "
        "CROSS JOIN stat_sessions s ON s.generation_id = u.session_generation_id "
        "AND s.generation_id <> ''"
    )
    connection.execute(
        "INSERT OR IGNORE INTO temp.rollup_units SELECT u.session_key "
        "FROM temp.rollup_generations g CROSS JOIN stat_usage_units u "
        "ON u.session_generation_id = g.generation_id"
    )
    for table in ("agg_runs", "agg_run_models"):
        connection.execute(
            f"DELETE FROM {table} WHERE session_key IN "
            "(SELECT session_key FROM temp.rollup_sessions)"
        )
        connection.execute(
            f"DELETE FROM {table} WHERE (session_key, run_id) IN "
            "(SELECT session_key, run_id FROM temp.rollup_runs)"
        )
    for table in _SESSION_CUBES:
        connection.execute(
            f"DELETE FROM {table} WHERE session_key IN "
            "(SELECT session_key FROM temp.rollup_fact_sessions)"
        )
    for table in ("agg_tools", "agg_tool_latency"):
        connection.execute(
            f"DELETE FROM {table} WHERE (hour, session_key, origin, name) IN "
            "(SELECT hour, session_key, origin, name FROM temp.rollup_tool_groups)"
        )
    for table in ("agg_usage", "agg_first_token"):
        connection.execute(
            f"DELETE FROM {table} WHERE unit_key IN (SELECT unit_key FROM temp.rollup_units)"
        )


# Background learning Runs (Reflection reviews, Librarian passes) share one origin.
_UNATTENDED_KINDS_SQL = (
    "(" + ", ".join(sorted(f"'{kind.value}'" for kind in UNATTENDED_RUN_KINDS)) + ")"
)


def run_origin_sql(session: str, run_kind: str) -> str:
    """The origin of a Run of ``run_kind`` in the ``stat_sessions`` row ``session``."""
    return (
        f"CASE WHEN {session}.owner_name <> '' THEN 'extension' "
        f"WHEN {run_kind} = 'subagent' OR {session}.is_subagent = 1 THEN 'subagent' "
        f"WHEN {run_kind} IN ('cron', 'calendar') THEN 'automation' "
        f"WHEN {run_kind} = 'channel' THEN 'channel' "
        f"WHEN {run_kind} IN {_UNATTENDED_KINDS_SQL} THEN 'reflection' "
        f"WHEN {run_kind} = 'system' THEN 'system' "
        "ELSE 'user' END"
    )


def session_origin_sql(session: str) -> str:
    """The origin of Session-level work in the ``stat_sessions`` row ``session``."""
    return (
        f"CASE WHEN {session}.owner_name <> '' THEN 'extension' "
        f"WHEN {session}.is_subagent = 1 THEN 'subagent' ELSE 'user' END"
    )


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


# The origin of a ledger request: ``r`` its record, ``c`` its call, ``u`` its
# unit, and the LEFT JOINed ``s`` (the unit's Session generation) and
# ``rr`` (that Session's Run record of the request's Run id).
_CHAT_ORIGINS_SQL = "(" + ", ".join(f"'{origin}'" for origin in _CHAT_ORIGINS) + ")"
USAGE_ORIGIN_SQL = f"""CASE WHEN u.owner_name <> '' THEN 'extension'
    WHEN rr.run_id IS NOT NULL THEN {run_origin_sql("s", "rr.run_kind")}
    WHEN c.purpose = 'chat' AND r.chat_origin IN {_CHAT_ORIGINS_SQL} THEN r.chat_origin
    WHEN s.owner_name <> '' OR s.is_subagent = 1
        OR c.purpose IN ('chat', 'compaction') THEN {session_origin_sql("s")}
    ELSE 'background' END"""
# A failed attempt: a finished ledger request that did not complete.
FAILED_STATUS_SQL = "r.status NOT IN ('completed', 'started')"
_HOUR = hour_sql("r.instant")
_NUSD = "CAST(ROUND(c.cost_usd * 1000000000) AS INTEGER)"
_ESTIMATED_COST = f"c.cost_source IN ({COST_CATALOG}, {COST_PROVIDER_ESTIMATE})"
# Catalog-priced calls that report usage but no cache counter.
_UNCACHED = "(c.cost_source = 2 AND c.input_tokens IS NOT NULL AND c.has_cache = 0)"
# The usage measures of ``agg_usage`` and ``agg_run_models`` rows, in report
# order. ``failed_calls`` is a column of ``agg_run_models`` only: usage rows
# keep the request status instead.
USAGE_MEASURES = (
    "calls",
    "failed_calls",
    "input_tokens",
    "estimated_input_tokens",
    "output_tokens",
    "estimated_output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "unreported_calls",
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
    "retrospective_calls",
    "uncached_nusd",
    "uncached_calls",
    "estimated_token_calls",
    "speed_calls",
    "estimated_speed_calls",
    "speed_tokens",
    "speed_window_ms",
    "first_token_calls",
    "first_token_ms",
    "effective_speed_calls",
    "effective_estimated_speed_calls",
    "effective_speed_tokens",
    "effective_speed_window_ms",
    "provider_speed_calls",
    "provider_speed_tokens",
    "provider_speed_window_ms",
    "duration_calls",
    "duration_ms",
)
# Each measure's sum over calls ``c`` of requests ``r``. Output speed stays
# additive: the calls with a measured window, their tokens and window
# durations (a token-weighted speed divides the sums), and the calls with a
# time to first token with its sum (an average divides it by their count).
_MEASURE_SQL = {
    "calls": "COUNT(*)",
    "failed_calls": f"SUM({FAILED_STATUS_SQL})",
    "input_tokens": "SUM(COALESCE(c.input_tokens, 0))",
    "estimated_input_tokens": (
        "SUM(CASE WHEN c.input_estimated = 1 THEN COALESCE(c.input_tokens, 0) ELSE 0 END)"
    ),
    "output_tokens": "SUM(COALESCE(c.output_tokens, 0))",
    "estimated_output_tokens": (
        "SUM(CASE WHEN c.output_estimated = 1 THEN COALESCE(c.output_tokens, 0) ELSE 0 END)"
    ),
    "reasoning_tokens": "SUM(COALESCE(c.reasoning_tokens, 0))",
    "cache_read_tokens": "SUM(COALESCE(c.cache_read_tokens, 0))",
    "cache_write_tokens": "SUM(COALESCE(c.cache_write_tokens, 0))",
    "unreported_calls": "SUM(c.input_tokens IS NULL OR c.output_tokens IS NULL)",
    "reported_nusd": f"SUM(CASE WHEN c.cost_source = 1 THEN {_NUSD} ELSE 0 END)",
    "reported_calls": "SUM(c.cost_source = 1)",
    "included_calls": f"SUM(c.cost_source = {COST_INCLUDED})",
    "estimated_nusd": f"SUM(CASE WHEN {_ESTIMATED_COST} THEN {_NUSD} ELSE 0 END)",
    "estimated_calls": f"SUM({_ESTIMATED_COST})",
    "list_nusd": "COALESCE(SUM(CAST(ROUND(c.list_cost_usd * 1000000000) AS INTEGER)), 0)",
    "list_calls": "COUNT(c.list_cost_usd)",
    "allowance_nusd": "COALESCE(SUM(CAST(ROUND(c.allowance_usd * 1000000000) AS INTEGER)), 0)",
    "allowance_calls": "COUNT(c.allowance_usd)",
    "unpriced_calls": "SUM(c.cost_source = 0)",
    "retrospective_calls": "SUM(c.cost_source = 2 AND c.retrospective = 1)",
    "uncached_nusd": f"SUM(CASE WHEN {_UNCACHED} THEN {_NUSD} ELSE 0 END)",
    "uncached_calls": f"SUM({_UNCACHED})",
    "estimated_token_calls": (
        "SUM((c.input_estimated = 1 OR c.output_estimated = 1) "
        "AND c.input_tokens IS NOT NULL AND c.output_tokens IS NOT NULL)"
    ),
    **{
        f"{prefix}{name}": f"COALESCE({expression} FILTER (WHERE c.speed_basis = '{basis}'), 0)"
        for prefix, basis in (("", "streaming"), ("effective_", "effective"))
        for name, expression in (
            ("speed_calls", "COUNT(c.speed_window_ms)"),
            ("estimated_speed_calls", "SUM(c.speed_estimated)"),
            ("speed_tokens", "SUM(c.speed_tokens)"),
            ("speed_window_ms", "SUM(c.speed_window_ms)"),
        )
    },
    "first_token_calls": "SUM(c.first_token_ms IS NOT NULL)",
    "first_token_ms": "SUM(COALESCE(c.first_token_ms, 0))",
    "provider_speed_calls": "COUNT(c.provider_speed_window_ms)",
    "provider_speed_tokens": "SUM(COALESCE(c.provider_speed_tokens, 0))",
    "provider_speed_window_ms": "SUM(COALESCE(c.provider_speed_window_ms, 0))",
    # Request durations, which only the ledger measures.
    "duration_calls": "SUM(r.duration_ms IS NOT NULL)",
    "duration_ms": "SUM(COALESCE(r.duration_ms, 0))",
}
# Measures of ledger requests only: saved Session usage keeps no request record.
_REQUEST_MEASURES = ("failed_calls", "duration_calls", "duration_ms")
_USAGE_CUBE_MEASURES = tuple(name for name in USAGE_MEASURES if name != "failed_calls")
# A request that did not fail has failure class '' and HTTP status 0; one that
# recorded no Connection (Chat before 2026-10-30) has connection_id ''.
_USAGE_KEYS = (
    "hour, unit_key, origin, model_key, connection_id, kind, status, failure_class, http_status"
)
_USAGE_COLUMNS = f"{_USAGE_KEYS}, {', '.join(_USAGE_CUBE_MEASURES)}"
_FIRST_TOKEN_KEYS = f"{_USAGE_KEYS}, first_token_ms"
_FIRST_TOKEN_COLUMNS = f"{_FIRST_TOKEN_KEYS}, calls"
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

_RUN_BATCH = 500
_RUN_RANGE = "(d.session_key, d.run_id) BETWEEN (?, ?) AND (?, ?)"
_RUN_COLUMNS = (
    "session_key, run_id, origin, run_kind, status, completion_reason, start_instant, "
    "end_instant, duration_ms, iterations, model_steps, visible_messages, user_messages, "
    "first_visible_ms, tool_calls, tool_rejected, tool_ms, compactions, errors, "
    f"{', '.join(_RUN_MEASURES)}, "
    "primary_model, models, kinds, changed_files, lines_added, lines_removed"
)


def _recompute_runs(connection: sqlite3.Connection) -> None:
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
    while runs := cursor.fetchmany(_RUN_BATCH):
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


def _fact_source(table: str, *, append: bool) -> str:
    source = "temp.rollup_appends d" if append else "temp.rollup_fact_sessions d"
    return f"{source} CROSS JOIN {table} r ON r.session_key = d.session_key" + (
        " AND r.seq >= d.first_seq" if append else ""
    )


def _additive_update(table: str, keys: str, sums: str, *, maxima: str = "") -> str:
    assignments = [f"{name} = {table}.{name} + excluded.{name}" for name in sums.split(", ")]
    for name in maxima.split(", ") if maxima else ():
        assignments.append(
            f"{name} = CASE WHEN {table}.{name} IS NULL THEN excluded.{name} "
            f"WHEN excluded.{name} IS NULL THEN {table}.{name} "
            f"ELSE MAX({table}.{name}, excluded.{name}) END"
        )
    return f" ON CONFLICT ({keys}) DO UPDATE SET {', '.join(assignments)}"


def _recompute_tools(connection: sqlite3.Connection, *, groups: bool = False) -> None:
    origin = (
        f"CASE WHEN rr.run_id IS NOT NULL THEN {run_origin_sql('s', 'rr.run_kind')} "
        f"ELSE {session_origin_sql('s')} END"
    )
    facts = (
        "temp.rollup_tool_groups d CROSS JOIN stat_tools r "
        "ON r.session_key = d.session_key AND r.name = d.name "
        f"AND r.instant >= d.hour * {MICROSECONDS_PER_HOUR} "
        f"AND r.instant < (d.hour + 1) * {MICROSECONDS_PER_HOUR}"
        if groups
        else _fact_source("stat_tools", append=False)
    )
    conditions = (
        f"{origin} = d.origin AND NOT EXISTS ("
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
        SELECT {_HOUR} AS hour, r.session_key, {origin} AS origin, r.name, COUNT(*),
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
        SELECT {_HOUR} AS hour, r.session_key, {origin} AS origin, r.name, r.latency_bucket,
            COUNT(*)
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
