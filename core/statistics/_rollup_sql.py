"""Shared origins, accounting measures and SQL updates for Statistics aggregates."""

from __future__ import annotations

from core.runs import UNATTENDED_RUN_KINDS
from core.statistics._projection import (
    COST_CATALOG,
    COST_INCLUDED,
    COST_PROVIDER_ESTIMATE,
    hour_sql,
)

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


TOOL_ORIGIN_SQL = (
    f"CASE WHEN rr.run_id IS NOT NULL THEN {run_origin_sql('s', 'rr.run_kind')} "
    f"ELSE {session_origin_sql('s')} END"
)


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
        "SUM((c.input_estimated = 1 AND c.input_tokens IS NOT NULL) "
        "OR (c.output_estimated = 1 AND c.output_tokens IS NOT NULL))"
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


def _additive_update(table: str, keys: str, sums: str, *, maxima: str = "") -> str:
    assignments = [f"{name} = {table}.{name} + excluded.{name}" for name in sums.split(", ")]
    for name in maxima.split(", ") if maxima else ():
        assignments.append(
            f"{name} = CASE WHEN {table}.{name} IS NULL THEN excluded.{name} "
            f"WHEN excluded.{name} IS NULL THEN {table}.{name} "
            f"ELSE MAX({table}.{name}, excluded.{name}) END"
        )
    return f" ON CONFLICT ({keys}) DO UPDATE SET {', '.join(assignments)}"
