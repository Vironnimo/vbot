"""Shared notification policy, independent of an outcome's read state."""

import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from core.utils.logging import get_logger

ACTIVITY_WRITE_PATIENCE_S = 0.5

if TYPE_CHECKING:
    from core.sessions._types import JsonObject, SessionAddress
    from core.sessions.store import SessionStore


class NotificationPolicy(StrEnum):
    ALL = "all"
    ERRORS = "errors"
    MUTED = "muted"


def notification_allowed(policy: str, status: str) -> bool:
    return policy == NotificationPolicy.ALL or (
        policy == NotificationPolicy.ERRORS and status in {"failed", "interrupted"}
    )


class SessionNotifications:
    """Notification settings and read acknowledgements on canonical Session data."""

    def __init__(self, store: SessionStore, read: Callable[[SessionAddress, str], None]) -> None:
        self._store = store
        self._read = read

    def set_policy(self, address: SessionAddress, policy: str) -> None:
        from core.sessions import _store_notifications

        changed = self._store._execute_write(
            lambda db: _store_notifications.set_policy(db, address, policy)
        )
        if changed:
            get_logger("sessions").info(
                "Session notification policy changed (agent=%s project=%s session=%s policy=%s)",
                address.agent_id,
                address.project_id,
                address.session_id,
                policy,
            )

    def mark_read(
        self, address: SessionAddress, run_ids: Sequence[str] = (), *, through: str | None = None
    ) -> JsonObject:
        """Acknowledge exact Run ids or all completions through one Run."""
        from core.sessions import _store_notifications, _store_runs, _store_values
        from core.sessions._metadata import _completion_activity_from_state

        def write(db: sqlite3.Connection) -> tuple[list[str], JsonObject]:
            changed = (
                _store_notifications.mark_runs_read_through(db, address, through)
                if through is not None
                else _store_notifications.mark_runs_read(db, address, run_ids)
            )
            key = int(_store_values._require_live(db, address)["session_key"])
            activity = _completion_activity_from_state(_store_runs._completion_activity(db, key))
            if through is None:
                activity["read_run_ids"] = (
                    list(run_ids)
                    if len(changed) == len(run_ids)
                    else _store_notifications.confirmed_read_runs(db, key, run_ids)
                )
            return changed, activity

        changed, activity = self._store._execute_write(write, patience_s=ACTIVITY_WRITE_PATIENCE_S)
        for run_id in changed:
            self._read(address, run_id)
        activity["marked_read"] = bool(changed)
        return activity

    def schedule_activity(self, busy: Sequence[SessionAddress] = ()) -> dict[str, JsonObject]:
        from core.sessions import _store_notifications

        return self._store._read(lambda db: _store_notifications.schedule_activity(db, busy))

    def schedule_runs(
        self, schedule_id: str, *, before: int | None = None, limit: int = 5
    ) -> JsonObject:
        from core.sessions import _store_notifications

        if not 1 <= limit <= 50 or (before is not None and before < 1):
            raise ValueError("Invalid schedule history page")
        return self._store._read(
            lambda db: _store_notifications.schedule_runs(
                db, schedule_id, before=before, limit=limit
            )
        )

    def recent_schedule_runs(
        self,
        schedule_ids: Sequence[str],
        *,
        before: int | None = None,
        limit: int = 20,
        failed_only: bool = False,
    ) -> JsonObject:
        """Finished Runs across the given Automations, newest start first, in pages.

        ``failed_only`` keeps failed and interrupted Runs.
        """
        from core.sessions import _store_notifications

        if not 1 <= limit <= 50 or (before is not None and before < 1):
            raise ValueError("Invalid schedule history page")
        return self._store._read(
            lambda db: _store_notifications.recent_schedule_runs(
                db, schedule_ids, before=before, limit=limit, failed_only=failed_only
            )
        )

    def schedule_overview(
        self,
        schedule_ids: Sequence[str],
        *,
        day_since: datetime,
        week_since: datetime,
        now: datetime,
        timeline_limit: int = 1000,
    ) -> JsonObject:
        """Run counts of the given Automations since two instants, and the Runs of the day.

        ``summary`` counts Runs by start since ``day_since`` and ``week_since``
        (status counts and the mean duration of finished Runs) plus the Runs
        still running. ``runs`` lists all active Runs and up to ``timeline_limit``
        finished Runs started from ``day_since`` through ``now``, newest start first.
        A non-null ``next_before`` continues finished history via recent_schedule_runs.
        """
        from core.sessions import _store_notifications
        from core.utils.timestamps import format_canonical_timestamp

        if timeline_limit < 1:
            raise ValueError("Invalid schedule timeline limit")
        return self._store._read(
            lambda db: _store_notifications.schedule_overview(
                db,
                schedule_ids,
                day_since=format_canonical_timestamp(day_since),
                week_since=format_canonical_timestamp(week_since),
                now=format_canonical_timestamp(now),
                timeline_limit=timeline_limit,
            )
        )

    def mark_schedule_read(self, schedule_id: str, through: int) -> int:
        from core.sessions import _store_notifications

        changed = self._store._execute_write(
            lambda db: _store_notifications.mark_schedule_read(db, schedule_id, through)
        )
        for address, run_id in changed:
            self._read(address, run_id)
        return len(changed)

    def adopt_schedule_runs(
        self, sources: Sequence[tuple[str, str, str | None, str | None, str]]
    ) -> None:
        from core.sessions import _store_notifications

        if sources:
            self._store._execute_write(
                lambda db: _store_notifications.adopt_schedule_runs(db, sources)
            )

    def run_status(self, address: SessionAddress, run_id: str) -> JsonObject:
        from core.sessions import _store_notifications

        return self._store._read(lambda db: _store_notifications.run_status(db, address, run_id))
