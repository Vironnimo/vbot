"""Shared report context, Totals, Run rows and ranking rules of the report sections.

Money is summed as integer nano-USD in SQL and converted to USD once, so a
total never depends on summation order. A cost is ``None`` (unknown) when
calls exist and none of them is priced; a Run's cost is unknown when every
one of its requests is unpriced.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import Any, NamedTuple

from core.projects.address import format_agent_address
from core.sessions import SessionAddress
from core.statistics._extensions import ExtensionSliceKey, extension_actor_key
from core.statistics._measurements import _nearest_rank_index
from core.statistics._period_aggregates import period_aggregate
from core.statistics._projection import MICROSECONDS_PER_HOUR
from core.statistics._rollups import USAGE_MEASURES
from core.statistics._sections.window import (
    LocalCalendar,
    ReportWindow,
    SeriesBuckets,
    instant_timestamp,
)
from core.statistics.skills import _ResolvedInventory

JsonObject = dict[str, Any]

NANO_USD = 1_000_000_000

# One Session address as the index stores it: project id ("" for none), Agent, Session.
_AddressKey = tuple[str, str, str]


class UsageAddress(NamedTuple):
    """Display fields and the durable identity of a Session's accounting address."""

    actor: str
    session_id: str
    title: str | None
    identity: tuple[_AddressKey, str]


@dataclass(frozen=True)
class LiveSession:
    """One listed Session that survived reconciliation, in report listing order."""

    session_key: int
    display_key: str
    address: SessionAddress
    generation_id: str
    title: str | None
    created_at: str | None
    offered_skills: tuple[str, ...]
    extension: ExtensionSliceKey | None = None
    # False for a background Session (``core.statistics.skills.counts_as_skill_use``).
    skill_use: bool = True


def usd(nusd: int) -> float:
    return nusd / NANO_USD


def cost_usd(calls: int, priced_calls: int, nusd: int) -> float | None:
    """The known cost of ``calls``; ``None`` when calls exist and none is priced."""
    if calls and not priced_calls:
        return None
    return usd(nusd)


def run_cost_usd(calls: int, unpriced_calls: int, nusd: int) -> float | None:
    """A Run's known cost; ``None`` when it has requests and none is priced."""
    if calls and unpriced_calls >= calls:
        return None
    return usd(nusd)


def percentile(sorted_values: Sequence[Any], percent: float) -> Any:
    """Nearest-rank percentile of an ascending sequence; ``None`` when empty."""
    if not sorted_values:
        return None
    return sorted_values[_nearest_rank_index(len(sorted_values), percent)]


def ratio(part: float, total: float) -> float | None:
    return part / total if total else None


def count_entries(counter: Mapping[str, int]) -> list[JsonObject]:
    """``[{key, count}]`` by count, then key."""
    return [
        {"key": key, "count": count}
        for key, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))
        if count
    ]


def cost_order(cost: float | None, calls: int, key: str) -> tuple[Any, ...]:
    """Sort key: highest known cost first, unknown costs last, then calls and key."""
    return (cost is None, -(cost or 0.0), -calls, key)


def provider_sql(column: str) -> str:
    """The Provider part of a bare Model key column: the text before its first ``/``."""
    return (
        f"CASE WHEN instr({column}, '/') > 0 "
        f"THEN substr({column}, 1, instr({column}, '/') - 1) ELSE {column} END"
    )


# ---------------------------------------------------------------------------
# Totals
# ---------------------------------------------------------------------------

# Integer measures of usage cube rows, in ``totals_sql`` order.
TOTALS_FIELDS = USAGE_MEASURES
_FIELD = {name: position for position, name in enumerate(TOTALS_FIELDS)}
_COST_FIELDS = (
    ("reported_cost_usd", "reported_nusd", "reported_calls"),
    ("estimated_cost_usd", "estimated_nusd", "estimated_calls"),
    ("list_cost_usd", "list_nusd", "list_calls"),
    ("allowance_usd", "allowance_nusd", "allowance_calls"),
)


# A failed attempt: a finished ledger request that did not complete.
def failed_calls_sql(alias: str = "a") -> str:
    """Failed attempts of ``agg_usage`` rows aliased ``alias``."""
    return f"CASE WHEN {alias}.status NOT IN ('completed', 'started') THEN {alias}.calls ELSE 0 END"


def failure_key_sql(alias: str = "a") -> str:
    """Why the failed attempts of ``agg_usage`` rows aliased ``alias`` did not complete.

    A failure's class, ``unknown`` for a failure recorded without one, or the
    status of a cancelled or interrupted attempt.
    """
    return (
        f"CASE WHEN {alias}.status = 'failed' "
        f"THEN COALESCE(NULLIF({alias}.failure_class, ''), 'unknown') ELSE {alias}.status END"
    )


def totals_sql(alias: str = "a") -> str:
    """Integer sums of every Totals measure over ``agg_usage`` rows aliased ``alias``."""
    return ", ".join(
        f"COALESCE(SUM({failed_calls_sql(alias)}), 0)"
        if name == "failed_calls"
        else f"COALESCE(SUM({alias}.{name}), 0)"
        for name in TOTALS_FIELDS
    )


class Totals:
    """Integer usage measures; ``json`` applies the money and unknown-cost rules."""

    __slots__ = ("values",)

    def __init__(self, values: Iterable[int | None] | None = None) -> None:
        self.values = [0] * len(TOTALS_FIELDS) if values is None else [v or 0 for v in values]

    def add(self, values: Sequence[int | None]) -> None:
        current = self.values
        for position, value in enumerate(values):
            if value:
                current[position] += value

    def merge(self, other: Totals) -> None:
        self.add(other.values)

    def __getitem__(self, name: str) -> int:
        return self.values[_FIELD[name]]

    @property
    def cost_nusd(self) -> int:
        return self["reported_nusd"] + self["estimated_nusd"]

    @property
    def cost_usd(self) -> float | None:
        return cost_usd(
            self["calls"],
            self["reported_calls"] + self["estimated_calls"] + self["included_calls"],
            self.cost_nusd,
        )

    def json(self) -> JsonObject:
        estimated_calls = self["estimated_calls"]
        return {
            "calls": self["calls"],
            "failed_calls": self["failed_calls"],
            "input_tokens": self["input_tokens"],
            "estimated_input_tokens": self["estimated_input_tokens"],
            "output_tokens": self["output_tokens"],
            "estimated_output_tokens": self["estimated_output_tokens"],
            "reasoning_tokens": self["reasoning_tokens"],
            "cache_read_tokens": self["cache_read_tokens"],
            "cache_write_tokens": self["cache_write_tokens"],
            "unreported_calls": self["unreported_calls"],
            "cost_usd": self.cost_usd,
            **{
                field: usd(self[amount]) if self[count] else None
                for field, amount, count in _COST_FIELDS
            },
            "reported_calls": self["reported_calls"],
            **({"included_calls": self["included_calls"]} if self["included_calls"] else {}),
            "estimated_calls": estimated_calls,
            "unpriced_calls": self["unpriced_calls"],
            "retrospective_calls": self["retrospective_calls"],
            "uncached_cost_usd": usd(self["uncached_nusd"]) if estimated_calls else None,
            **self._speed_json(),
            "duration_calls": self["duration_calls"],
            "avg_duration_ms": (
                round(self["duration_ms"] / self["duration_calls"])
                if self["duration_calls"]
                else None
            ),
        }

    def _speed_json(self) -> JsonObject:
        """Weight each rate by its own duration across the contributing calls."""
        window_ms = self["speed_window_ms"]
        first_token_calls = self["first_token_calls"]
        by_basis = []
        for basis, prefix in (
            ("streaming", ""),
            ("effective", "effective_"),
            ("provider", "provider_"),
        ):
            window = self[f"{prefix}speed_window_ms"]
            if window:
                tokens = self[f"{prefix}speed_tokens"]
                by_basis.append(
                    {
                        "basis": basis,
                        "calls": self[f"{prefix}speed_calls"],
                        "estimated_calls": self[f"{prefix}estimated_speed_calls"]
                        if basis != "provider"
                        else 0,
                        "tokens": tokens,
                        "window_ms": window,
                        "output_tokens_per_second": round(tokens * 1000 / window, 1),
                    }
                )
        return {
            "speed_calls": self["speed_calls"],
            "estimated_speed_calls": self["estimated_speed_calls"],
            "speed_tokens": self["speed_tokens"],
            "speed_window_ms": window_ms,
            "output_tokens_per_second": round(self["speed_tokens"] * 1000 / window_ms, 1)
            if window_ms
            else None,
            "speed_by_basis": by_basis,
            "first_token_calls": first_token_calls,
            "avg_first_token_ms": (
                round(self["first_token_ms"] / first_token_calls) if first_token_calls else None
            ),
        }


# ---------------------------------------------------------------------------
# Report context
# ---------------------------------------------------------------------------


class ReportContext:
    """One report's reconciled index connection, window and listed Sessions.

    ``sessions_table`` and ``units_table`` load the listed Sessions and the
    ledger units into temporary tables on first use, each with its report
    actor (the display key per-agent rows use), its Project id (``""`` for
    none) and an address id shared only by the same Session generation at
    the same accounting address. A known generation supplies its current
    title, including after a move; accounting actors retain their original
    attribution. Unknown generations keep their stored title snapshot.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        window: ReportWindow,
        sessions: Sequence[LiveSession],
        *,
        skill_inventory: _ResolvedInventory | None = None,
    ) -> None:
        self.connection = connection
        self.window = window
        self.calendar = LocalCalendar(window.zone)
        self.buckets = SeriesBuckets(window, self.calendar)
        self.sessions = tuple(sessions)
        self.skill_inventory = skill_inventory
        self.by_key: dict[int, LiveSession] = {}
        self._live_generations: dict[str, LiveSession] = {}
        for session in self.sessions:
            self.by_key.setdefault(session.session_key, session)
            if session.generation_id:
                self._live_generations.setdefault(session.generation_id, session)
        self._address_ids: dict[tuple[_AddressKey, str], int] = {}
        self.addresses: dict[int, UsageAddress] = {}
        # Listed Session key -> its address id.
        self.session_addresses: dict[int, int] = {}
        self._period_tables: dict[str, str] = {}

    def aggregate(self, table: str) -> str:
        """An hourly cube, with only the partial measurement-start hour replaced."""
        since = self.window.instants[0]
        if (
            not self.window.measurement_period
            or self.window.since is None
            or since % MICROSECONDS_PER_HOUR == 0
        ):
            return table
        if table not in self._period_tables:
            self._period_tables[table] = period_aggregate(self.connection, table, since)
        return self._period_tables[table]

    def query(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> list[Any]:
        return self.connection.execute(sql, params).fetchall()

    def scalar(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> Any:
        return self.connection.execute(sql, params).fetchone()[0]

    @cached_property
    def sessions_table(self) -> str:
        self.connection.execute(
            "CREATE TEMP TABLE report_sessions (session_key INTEGER PRIMARY KEY, "
            "actor TEXT NOT NULL, project TEXT NOT NULL, address INTEGER NOT NULL)"
        )
        for key, session in self.by_key.items():
            self.session_addresses[key] = self._address_id(
                _address_key(session.address),
                session.generation_id,
                session.display_key,
                session.title,
            )
        self.connection.executemany(
            "INSERT INTO temp.report_sessions VALUES (?, ?, ?, ?)",
            [
                (key, session.display_key, session.address.project_id or "", address)
                for (key, session), address in zip(
                    self.by_key.items(), self.session_addresses.values(), strict=True
                )
            ],
        )
        return "temp.report_sessions"

    @cached_property
    def units_table(self) -> str:
        self.sessions_table  # noqa: B018 - Session address ids come first.
        rows = []
        # Several execution groups can share an ordinary Session. Prefer a
        # saved title from its own requests, then a stable group order. Unit
        # keys instead follow ledger revisions and can change on rebuild.
        # A correction can move a request between units. Select the last
        # titled request still in each unit, skipping units left empty.
        for key, project, agent, session_id, owner, title, generation in self.connection.execute(
            """
            SELECT u.session_key, u.project_id, u.agent_id, u.session_id,
                u.actor_owner_name, r.session_title, u.session_generation_id
            FROM stat_usage_units u CROSS JOIN stat_usage_records r ON r.seq = (
                SELECT seq FROM stat_usage_records WHERE session_key = u.session_key
                ORDER BY title_revision DESC LIMIT 1
            )
            ORDER BY u.project_id, u.agent_id, u.session_id, u.owner_name,
                u.group_id, u.session_generation_id, u.actor_owner_name
            """
        ):
            address: int | None = None
            live = self._live_generations.get(generation)
            if live is not None:
                title = live.title
            if live is not None and _address_key(live.address) == (project, agent, session_id):
                actor = live.display_key
            elif owner:
                actor = extension_actor_key(owner)
            elif agent:
                actor = format_agent_address(agent, project or None)
            else:
                actor = ""
            if agent and session_id:
                address = self._address_id((project, agent, session_id), generation, actor, title)
            rows.append((key, actor, project, address))
        self.connection.execute(
            "CREATE TEMP TABLE report_units (unit_key INTEGER PRIMARY KEY, "
            "actor TEXT NOT NULL, project TEXT NOT NULL, address INTEGER)"
        )
        self.connection.executemany("INSERT INTO temp.report_units VALUES (?, ?, ?, ?)", rows)
        return "temp.report_units"

    def _address_id(self, key: _AddressKey, generation: str, actor: str, title: str | None) -> int:
        identity = (key, generation)
        address = self._address_ids.get(identity)
        if address is None:
            address = self._address_ids[identity] = len(self._address_ids)
            self.addresses[address] = UsageAddress(actor, key[2], title, identity)
        elif generation and title and not self.addresses[address].title:
            self.addresses[address] = self.addresses[address]._replace(title=title)
        return address

    # -- window conditions ---------------------------------------------------

    def hour_condition(self, alias: str, window: ReportWindow | None = None) -> str:
        selected = window or self.window
        low, high = selected.hours
        return _bounds(f"{alias}.hour", selected, low, high)

    def instant_condition(self, column: str, window: ReportWindow | None = None) -> str:
        selected = window or self.window
        low, high = selected.instants
        return _bounds(column, selected, low, high)

    # -- rows ------------------------------------------------------------------

    def run_row(self, row: Sequence[Any]) -> JsonObject:
        """A ``RunRow`` from an ``agg_runs`` row selected with ``RUN_ROW_SQL``."""
        session = self.by_key.get(row[0])
        return {
            "agent_id": session.display_key if session is not None else "",
            "session_id": session.address.session_id if session is not None else "",
            "session_title": session.title if session is not None else None,
            "run_id": row[1],
            "origin": row[2],
            "status": row[3],
            "started_at": instant_timestamp(row[4]),
            "duration_ms": row[5],
            "cost_usd": run_cost_usd(row[7], row[8], row[6]),
            **{
                field: usd(amount) if amount is not None else None
                for (field, _, _), amount in zip(_COST_FIELDS, row[16:], strict=True)
            },
            "input_tokens": row[9],
            "output_tokens": row[10],
            "calls": row[7],
            "model_steps": row[11],
            "tool_calls": row[12],
            "iterations": row[13],
            "primary_model": row[14],
            "models": json.loads(row[15]),
        }

    def run_rows(self, condition: str, order: str, limit: int) -> list[JsonObject]:
        """Up to ``limit`` RunRows of in-window Runs matching ``condition``, by ``order``."""
        return [
            self.run_row(row)
            for row in self.query(
                f"SELECT {RUN_ROW_SQL} FROM agg_runs r "
                "JOIN stat_sessions s ON s.session_key = r.session_key "
                f"WHERE {self.instant_condition('r.start_instant')} AND ({condition}) "
                f"ORDER BY {order}, {RUN_TIME_ORDER} "
                f"LIMIT {int(limit)}"
            )
        ]


# A rebuild can renumber Session keys. Use the same durable tie-break for
# ranked Runs and paged Run activity, including Run ids reused across Sessions.
RUN_TIME_ORDER = "r.start_instant DESC, s.generation_id, r.run_id"

# Columns of ``agg_runs r`` that ``ReportContext.run_row`` reads, in its order.
RUN_ROW_SQL = (
    "r.session_key, r.run_id, r.origin, r.status, r.start_instant, r.duration_ms, "
    "r.reported_nusd + r.estimated_nusd, r.calls, r.unpriced_calls, r.input_tokens, "
    "r.output_tokens, r.model_steps, r.tool_calls, r.iterations, r.primary_model, r.models, "
    + ", ".join(f"CASE WHEN r.{count} > 0 THEN r.{amount} END" for _, amount, count in _COST_FIELDS)
)
# Highest known Run cost first; a Run whose every request is unpriced sorts last.
RUN_COST_ORDER = (
    "(r.calls > 0 AND r.unpriced_calls >= r.calls), "
    "r.reported_nusd + r.estimated_nusd DESC, r.calls DESC"
)


def _bounds(column: str, window: ReportWindow, low: int, high: int) -> str:
    """``column`` within ``[low, high)``, naming only the bounded sides.

    An open side adds no condition, so an all-time read scans its table
    instead of walking a time index row by row.
    """
    conditions = []
    if window.since is not None:
        conditions.append(f"{column} >= {low}")
    if window.until is not None:
        conditions.append(f"{column} < {high}")
    return " AND ".join(conditions) or "1"


def _address_key(address: SessionAddress) -> _AddressKey:
    return (address.project_id or "", address.agent_id, address.session_id)


class RunFact(NamedTuple):
    """The measures of one in-window Run that whole-window Run figures read."""

    session_key: int
    origin: str
    status: str
    start_bucket: int
    duration_ms: int | None
    first_visible_ms: int | None
    cost_nusd: int
    calls: int
    unpriced_calls: int
    iterations: int | None
    model_steps: int
    tool_calls: int
    tool_ms: int
    changed_files: int | None
    lines_added: int | None
    lines_removed: int | None

    @property
    def cost(self) -> int | None:
        """The known cost in nano-USD; ``None`` when every request is unpriced."""
        if self.calls and self.unpriced_calls >= self.calls:
            return None
        return self.cost_nusd


def load_runs(context: ReportContext, window: ReportWindow | None = None) -> list[RunFact]:
    """Every Run that started in ``window`` (default: the report window)."""
    return [
        RunFact(*row)
        for row in context.query(
            f"""
            SELECT r.session_key, r.origin, r.status,
                {context.buckets.instant_sql("r.start_instant")},
                r.duration_ms, r.first_visible_ms, r.reported_nusd + r.estimated_nusd, r.calls,
                r.unpriced_calls, r.iterations, r.model_steps, r.tool_calls, r.tool_ms,
                r.changed_files, r.lines_added, r.lines_removed
            FROM agg_runs r
            WHERE {context.instant_condition("r.start_instant", window)}
            """
        )
    ]


def usage_totals(context: ReportContext, window: ReportWindow | None = None) -> Totals:
    """The usage cube's Totals over ``window`` (default: the report window)."""
    return Totals(
        context.query(
            f"SELECT {totals_sql()} FROM {context.aggregate('agg_usage')} a "
            f"WHERE {context.hour_condition('a', window)}"
        )[0]
    )


def grouped_totals(context: ReportContext, key_sql: str, joins: str = "") -> dict[Any, Totals]:
    """The report window's usage Totals per ``key_sql`` value of ``agg_usage a`` rows."""
    return {
        row[0]: Totals(row[1:])
        for row in context.query(
            f"SELECT {key_sql} AS key, {totals_sql()} "
            f"FROM {context.aggregate('agg_usage')} a {joins} "
            f"WHERE {context.hour_condition('a')} GROUP BY key"
        )
    }


def series_totals(context: ReportContext) -> dict[int, Totals]:
    """Fold UTC-hour Usage aggregates into the same buckets as exact Run starts."""
    result: dict[int, Totals] = {}
    for hour, totals in grouped_totals(context, "a.hour").items():
        bucket = context.buckets.from_hour(hour)
        if bucket in result:
            result[bucket].merge(totals)
        else:
            result[bucket] = totals
    return result


RUN_STATUSES = ("completed", "failed", "cancelled", "interrupted", "running")


def status_counts(runs: Iterable[RunFact]) -> JsonObject:
    """``{total, completed, failed, cancelled, interrupted, running}`` of ``runs``."""
    counts = dict.fromkeys(RUN_STATUSES, 0)
    total = 0
    for run in runs:
        total += 1
        if run.status in counts:
            counts[run.status] += 1
    return {"total": total, **counts}


def sorted_values(values: Iterable[int | None]) -> list[int]:
    return sorted(value for value in values if value is not None)
