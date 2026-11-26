"""Which Connections serve each Model in the user's own Chat requests."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from core.statistics._projection import MICROSECONDS_PER_HOUR, datetime_instant
from core.usage import OWN_CHAT_ORIGINS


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


def load_model_route_use(
    connection: sqlite3.Connection, *, since: datetime
) -> tuple[ModelRouteUse, ...]:
    """Count proven own requests from the hour containing ``since``."""
    since_hour = datetime_instant(since) // MICROSECONDS_PER_HOUR
    rows = connection.execute(
        f"""
        SELECT c.model_key, COALESCE(r.connection_id, '') AS connection_id, COUNT(*) AS calls
        FROM stat_usage_records r
        JOIN stat_usage_calls c ON c.session_key = r.session_key AND c.seq = r.seq
        WHERE r.instant >= ? AND r.status = 'completed' AND c.purpose = 'chat'
            AND r.chat_origin IN ({", ".join("?" for _ in OWN_CHAT_ORIGINS)})
        GROUP BY c.model_key, COALESCE(r.connection_id, '')
        ORDER BY calls DESC, c.model_key, connection_id
        """,
        (since_hour * MICROSECONDS_PER_HOUR, *OWN_CHAT_ORIGINS),
    )
    return tuple(ModelRouteUse(model, connection_id, calls) for model, connection_id, calls in rows)
