"""Track old contributions and resolve which aggregate groups require rebuilding."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from core.statistics._projection import (
    hour_sql,
)
from core.statistics._rollup_sql import (
    TOOL_ORIGIN_SQL,
)
from core.statistics._usage_rollups import _USAGE_COLUMNS, _usage_select

# Session cubes: additive on validated tails, recomputed after replacement.
_SESSION_CUBES = ("agg_tools", "agg_tool_latency", "agg_records", "agg_cache", "agg_cache_breaks")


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
        row = connection.execute(
            f"SELECT {hour_sql('r.instant')}, r.session_key, {TOOL_ORIGIN_SQL}, r.name "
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
        run_ids: Iterable[str],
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
