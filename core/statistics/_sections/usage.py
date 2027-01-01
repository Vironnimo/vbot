"""Costs and tokens: Totals by dimension, the series, top Runs and Sessions, recent calls.

Every figure comes from the ledger's usage cube and Run rows; ``runs`` per
breakdown row counts the in-window Runs (by start) that touch the key, and
``sessions`` the Session addresses with in-window requests. A series point
holds its bucket's Totals and the Runs that started in it.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Literal

from core.statistics._projection import UNKNOWN_COST
from core.statistics._rollups import USAGE_ORIGIN_SQL
from core.statistics._sections.common import (
    RUN_COST_ORDER,
    JsonObject,
    ReportContext,
    Totals,
    cost_order,
    grouped_totals,
    provider_sql,
    series_totals,
    totals_sql,
    usage_totals,
)

TOP_RUNS = 50
TOP_SESSIONS = 50
RECENT_CALLS = 50
type UsageDetail = Literal["full", "summary", "calls"]


# Each breakdown's key over usage cube rows ``a`` and their report units ``u``.
_DIMENSIONS = {
    "agent": "u.actor",
    "model": "a.model_key",
    "provider": provider_sql("a.model_key"),
    "project": "u.project",
    "origin": "a.origin",
    "kind": "a.kind",
}


def build(
    context: ReportContext, *, detail: UsageDetail = "full", sparse_series: bool = False
) -> JsonObject:
    units = context.units_table
    if detail == "calls":
        return {"recent_calls": _recent_calls(context, units)}
    runs, session_runs = _run_counts(context)
    result: JsonObject = {
        "totals": {
            **usage_totals(context).json(),
            **_first_token_percentiles(context, "''").get("", _empty_percentiles()),
        },
        "breakdowns": {
            name: _breakdown(context, key_sql, runs[name]) for name, key_sql in _DIMENSIONS.items()
        },
        **_series(context, sparse=sparse_series),
        "top_runs": context.run_rows("1", RUN_COST_ORDER, TOP_RUNS),
        "top_sessions": _top_sessions(context, units, session_runs),
    }
    if detail == "full":
        result["recent_calls"] = _recent_calls(context, units)
    return result


def _run_counts(context: ReportContext) -> tuple[dict[str, Counter[str]], Counter[int]]:
    """In-window Runs per breakdown key and per listed Session address, from one scan.

    A Run counts once under each Model, Provider and request kind it used;
    Agent, Project and Session counts cover listed Sessions only.
    """
    counts: dict[str, Counter[str]] = {name: Counter() for name in _DIMENSIONS}
    by_address: Counter[int] = Counter()
    context.sessions_table  # noqa: B018 - resolves the Session address ids.
    parsed: dict[str, list[str]] = {}

    def values(text: str) -> list[str]:
        cached = parsed.get(text)
        if cached is None:
            cached = parsed[text] = json.loads(text)
        return cached

    for session_key, origin, models, kinds, runs in context.query(
        f"""
        SELECT r.session_key, r.origin, r.models, r.kinds, COUNT(*) FROM agg_runs r
        WHERE {context.instant_condition("r.start_instant")}
        GROUP BY r.session_key, r.origin, r.models, r.kinds
        """
    ):
        counts["origin"][origin] += runs
        run_models = values(models)
        for model in run_models:
            counts["model"][model] += runs
        for provider in {model.split("/", 1)[0] for model in run_models}:
            counts["provider"][provider] += runs
        for kind in values(kinds):
            counts["kind"][kind] += runs
        session = context.by_key.get(session_key)
        if session is not None:
            counts["agent"][session.display_key] += runs
            counts["project"][session.address.project_id or ""] += runs
            by_address[context.session_addresses[session_key]] += runs
    return counts, by_address


def _breakdown(context: ReportContext, key_sql: str, runs: Counter[str]) -> list[JsonObject]:
    percentiles = _first_token_percentiles(context, key_sql)
    usage: dict[str, tuple[int, Totals]] = {
        row[0]: (row[1], Totals(row[2:]))
        for row in context.query(
            f"""
            SELECT {key_sql} AS key, COUNT(DISTINCT u.address), {totals_sql()}
            FROM {context.aggregate("agg_usage")} a
            JOIN {context.units_table} u ON u.unit_key = a.unit_key
            WHERE {context.hour_condition("a")}
            GROUP BY key
            """
        )
    }
    rows = []
    for key in {*usage, *runs}:
        sessions, totals = usage.get(key, (0, Totals()))
        rows.append(
            {
                "key": key,
                **totals.json(),
                **percentiles.get(key, _empty_percentiles()),
                "runs": runs[key],
                "sessions": sessions,
            }
        )
    rows.sort(key=lambda row: cost_order(row["cost_usd"], row["calls"], row["key"]))
    return rows


def _empty_percentiles() -> JsonObject:
    return {"first_token_p50_ms": None, "first_token_p95_ms": None}


def _first_token_percentiles(context: ReportContext, key_sql: str) -> dict[str, JsonObject]:
    """Exact nearest-rank latency percentiles over aggregated millisecond frequencies.

    SQL folds the histogram and selects each rank, so reports never transfer
    individual requests or an unbounded histogram into Python.
    """
    return {
        row[0]: {"first_token_p50_ms": row[1], "first_token_p95_ms": row[2]}
        for row in context.query(
            f"""
            WITH frequencies AS (
                SELECT {key_sql} AS key, a.first_token_ms, SUM(a.calls) AS calls
                FROM {context.aggregate("agg_first_token")} a
                JOIN {context.units_table} u ON u.unit_key = a.unit_key
                WHERE {context.hour_condition("a")}
                GROUP BY key, a.first_token_ms
            ), ranked AS (
                SELECT key, first_token_ms,
                    SUM(calls) OVER (PARTITION BY key ORDER BY first_token_ms) AS cumulative,
                    SUM(calls) OVER (PARTITION BY key) AS total
                FROM frequencies
            )
            SELECT key,
                MIN(CASE WHEN cumulative >= (total + 1) / 2 THEN first_token_ms END),
                MIN(CASE WHEN cumulative >= (total * 95 + 99) / 100 THEN first_token_ms END)
            FROM ranked GROUP BY key
            """
        )
    }


def _series(context: ReportContext, *, sparse: bool) -> JsonObject:
    buckets = context.buckets
    usage = series_totals(context)
    run_counts: dict[int, int] = dict(
        context.query(
            f"SELECT {buckets.instant_sql('r.start_instant')} AS bucket, COUNT(*) FROM agg_runs r "
            f"WHERE {context.instant_condition('r.start_instant')} GROUP BY bucket"
        )
    )
    active = usage.keys() | run_counts.keys()
    extra: JsonObject = {}
    if sparse and (span := buckets.span(active)) is not None:
        first, bucket_count, skipped = span
        keys = sorted({buckets.key(bucket) for bucket in active})
        if bucket_count - len(keys) >= 2:
            # One empty row would cost less than the template and its bounds.
            extra["series_range"] = {
                "first": first,
                "count": bucket_count,
                **({"skipped_dates": skipped} if skipped else {}),
                "empty": {**Totals().json(), "runs": 0},
            }
        elif bucket_count != len(keys):
            keys = buckets.keys(active)
    else:
        keys = buckets.keys(active)
    points = {key: Totals() for key in keys}
    runs = dict.fromkeys(points, 0)
    for bucket, totals in usage.items():
        points[buckets.key(bucket)].merge(totals)
    for bucket, count in run_counts.items():
        runs[buckets.key(bucket)] += count
    return {
        "series": [
            {buckets.field: key, **totals.json(), "runs": runs[key]}
            for key, totals in points.items()
        ],
        **extra,
    }


def _top_sessions(context: ReportContext, units: str, runs: Counter[int]) -> list[JsonObject]:
    usage = grouped_totals(
        context,
        "u.address",
        f"JOIN {units} u ON u.unit_key = a.unit_key AND u.address IS NOT NULL",
    )
    ranked = sorted(
        usage.items(),
        key=lambda item: (
            cost_order(item[1].cost_usd, item[1]["calls"], context.addresses[item[0]].session_id),
            context.addresses[item[0]].identity,
        ),
    )[:TOP_SESSIONS]
    rows = []
    for address, totals in ranked:
        session = context.addresses[address]
        rows.append(
            {
                "agent_id": session.actor,
                "session_id": session.session_id,
                "session_title": session.title,
                "runs": runs.get(address, 0),
                **totals.json(),
            }
        )
    return rows


def _recent_calls(context: ReportContext, units: str) -> list[JsonObject]:
    rows = context.query(
        f"""
        SELECT r.timestamp, c.model_key, c.purpose, r.status, {USAGE_ORIGIN_SQL}, ru.actor,
            ru.address, c.input_tokens, c.output_tokens, c.cache_read_tokens,
            c.input_estimated OR c.output_estimated,
            c.retrospective = 1 AND c.cost_source = 2, c.cost_json,
            r.duration_ms, r.failure_class, r.http_status
        FROM stat_usage_records r
        CROSS JOIN stat_usage_calls c ON c.session_key = r.session_key AND c.seq = r.seq
        CROSS JOIN stat_usage_units u ON u.session_key = r.session_key
        CROSS JOIN {units} ru ON ru.unit_key = r.session_key
        LEFT JOIN stat_sessions s ON s.generation_id = u.session_generation_id
            AND s.generation_id <> ''
        LEFT JOIN stat_run_records rr ON rr.session_key = s.session_key AND rr.run_id = r.run_id
        WHERE {context.instant_condition("r.instant")}
        ORDER BY r.instant DESC, r.call_id DESC
        LIMIT {RECENT_CALLS}
        """
    )
    calls = []
    for (
        timestamp,
        model,
        kind,
        status,
        origin,
        actor,
        address,
        input_tokens,
        output_tokens,
        cache_read_tokens,
        estimated,
        retrospective,
        cost,
        duration_ms,
        failure_class,
        http_status,
    ) in rows:
        session = context.addresses.get(address)
        calls.append(
            {
                "timestamp": timestamp,
                "model": model,
                "kind": kind,
                "status": status,
                "origin": origin,
                "agent_id": actor,
                "session_id": session.session_id if session else None,
                "session_title": session.title if session else None,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read_tokens,
                "estimated_tokens": bool(estimated),
                "retrospective": bool(retrospective),
                "cost": json.loads(cost) if cost else dict(UNKNOWN_COST),
                "duration_ms": duration_ms,
                "failure_class": failure_class,
                "http_status": http_status,
            }
        )
    return calls
