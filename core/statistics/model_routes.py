"""Which Connections serve each Model in the user's own Chat requests."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from core.runs import UNATTENDED_RUN_KINDS, RunKind
from core.statistics._projection import MICROSECONDS_PER_HOUR, datetime_instant


@dataclass(frozen=True)
class ModelRouteUse:
    """Completed Chat requests of one Model over one Connection.

    ``model`` is the bare ``provider/model``; ``connection_id`` is
    ``provider:connection``, or ``""`` for requests that recorded none (Chat
    before 2026-10-30).
    """

    model: str
    connection_id: str
    calls: int


# The user's own conversations: their Runs, Channel messages and scheduled
# instructions; Sub-Agent, Extension and background requests do not count.
_OWN_ORIGINS = ("user", "channel", "automation")
_OTHER_RUN_KINDS = {RunKind.SUBAGENT, RunKind.SYSTEM, *UNATTENDED_RUN_KINDS}
_EVIDENCE_BATCH = 1000


def load_model_route_use(
    connection: sqlite3.Connection,
    *,
    since: datetime,
    retained_origins: Callable[
        [Sequence[tuple[str, str | None]]],
        tuple[tuple[str, str | None, str | None, str | None, bool], ...],
    ],
) -> tuple[ModelRouteUse, ...]:
    """Sum the usage cube from the hour containing ``since``, most requests first."""
    since_hour = datetime_instant(since) // MICROSECONDS_PER_HOUR
    rows = connection.execute(
        f"""
        SELECT model_key, connection_id, SUM(calls) FROM agg_usage
        WHERE hour >= ? AND kind = 'chat' AND status = 'completed'
            AND origin IN ({", ".join("?" for _ in _OWN_ORIGINS)})
        GROUP BY model_key, connection_id
        """,
        (since_hour, *_OWN_ORIGINS),
    )
    counts = {(model, connection_id): calls for model, connection_id, calls in rows}
    if not counts:
        return ()
    # The cube's fallback origin is 'user' for Chat after its Session leaves the
    # projection. The retained Session and Run still establish its exact origin.
    pending = connection.execute(
        """
        SELECT u.session_generation_id, r.run_id, c.model_key,
            COALESCE(r.connection_id, ''), COUNT(*)
        FROM stat_usage_records r
        JOIN stat_usage_calls c ON c.session_key = r.session_key AND c.seq = r.seq
        JOIN stat_usage_units u ON u.session_key = r.session_key
        LEFT JOIN stat_sessions s ON s.generation_id = u.session_generation_id
            AND s.generation_id <> ''
        WHERE r.instant >= ? AND r.status = 'completed' AND c.purpose = 'chat'
            AND u.owner_name = '' AND u.session_generation_id <> '' AND s.session_key IS NULL
        GROUP BY u.session_generation_id, r.run_id, c.model_key, COALESCE(r.connection_id, '')
        """,
        (since_hour * MICROSECONDS_PER_HOUR,),
    )
    while batch := pending.fetchmany(_EVIDENCE_BATCH):
        exact = tuple(dict.fromkeys((generation, run_id) for generation, run_id, *_ in batch))
        excluded = {
            (generation, run_id)
            for generation, run_id, kind, owner, subagent in retained_origins(exact)
            if subagent or owner or kind in _OTHER_RUN_KINDS
        }
        for generation, run_id, model, connection_id, calls in batch:
            if (generation, run_id) in excluded:
                counts[model, connection_id] -= calls
    return tuple(
        ModelRouteUse(model, connection_id, calls)
        for (model, connection_id), calls in sorted(
            counts.items(), key=lambda item: (-item[1], *item[0])
        )
        if calls > 0
    )
