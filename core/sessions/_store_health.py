"""Cheap Session index status and the last explicit coverage check of this store."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

from core.database import DatabaseHealth
from core.database.recovery import latest_restore_id
from core.database.space import compaction_pending
from core.sessions import _store_fts
from core.sessions._space_reclaim import last_update_compaction, update_compaction_needed
from core.sessions.errors import FtsHealth, SessionStoreCorruptError
from core.utils.timestamps import utc_now_timestamp


class SessionHealth:
    """Keep coverage evidence local to the Session store, without writing on reads.

    Status reads lifecycle markers only. An explicit check retains its result
    for this store's lifetime; a result from an older index generation is
    historical evidence, never the current generation's health.
    """

    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._last_check: tuple[float, str, FtsHealth] | None = None
        self._coverage: dict[str, tuple[float, FtsHealth]] = {}
        self._data_dir = path.parent
        self._path = _store_fts.search_index_path(path)
        self.history_id: str | None = None

    def check(self, read: Callable[[], FtsHealth]) -> FtsHealth:
        started = time.monotonic()
        try:
            health = read()
        except SessionStoreCorruptError:
            raise
        except Exception as exc:
            health = FtsHealth(state="unavailable", reason=f"FTS health check failed: {exc}")
        checked_at = utc_now_timestamp()
        with self._lock:
            # A check of an older read snapshot can finish after a newer one.
            if self._last_check is None or started >= self._last_check[0]:
                self._last_check = (started, checked_at, health)
            generation = health.generation
            if generation is not None and health.state in {"healthy", "degraded"}:
                previous = self._coverage.get(generation)
                if previous is None or started >= previous[0]:
                    self._coverage[generation] = (started, health)
                if len(self._coverage) > 16:
                    oldest = min(self._coverage, key=lambda key: self._coverage[key][0])
                    del self._coverage[oldest]
        return health

    def trusts(self, generation: str | None) -> bool:
        """A proved coverage failure rejects that exact projection generation."""
        if generation is None:
            return True
        with self._lock:
            evidence = self._coverage.get(generation)
        return evidence is None or evidence[1].state != "degraded"

    def status(
        self, connection: sqlite3.Connection, *, verify_search: bool = False
    ) -> DatabaseHealth:
        history_id = self.history_id
        if history_id is None:
            row = connection.execute(
                "SELECT value FROM kernel_meta WHERE key = 'database_id'"
            ).fetchone()
            restore_id = latest_restore_id(self._data_dir, "sessions")
            history_id = f"{row[0] if row is not None else ''}:{restore_id or ''}"
        if verify_search:
            self.check(
                lambda: _store_fts.fts_health(
                    connection, self._path, history_id, verify_coverage=True
                )
            )
        current = _store_fts.fts_health(connection, self._path, history_id)
        with self._lock:
            last_check = self._last_check
            coverage = self._coverage.get(current.generation) if current.generation else None
        reported = current
        evidence = None
        if last_check is not None:
            _started, checked_at, checked = last_check
            evidence = {
                "checked_at": checked_at,
                "state": checked.state,
                "reason": checked.reason,
                "generation": checked.generation,
            }
        # A transient check cannot refute a previous failure of this generation.
        if current.available and coverage is not None and coverage[1].state == "degraded":
            reported = coverage[1]
        healthy = reported.state in {"healthy", "rebuilding"}
        return DatabaseHealth(
            "healthy" if healthy else "degraded",
            None if healthy else f"Session search: {reported.reason}",
            {
                "incremental_vacuum": int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
                == 2,
                "free_bytes": int(connection.execute("PRAGMA freelist_count").fetchone()[0])
                * int(connection.execute("PRAGMA page_size").fetchone()[0]),
                "compaction_pending": compaction_pending(connection),
                "update_compaction_needed": update_compaction_needed(connection),
                "last_update_compaction": last_update_compaction(self._data_dir),
                "fts": {
                    "state": reported.state,
                    "reason": reported.reason,
                    "generation": current.generation,
                    "target_high_water": current.target_high_water,
                    "completed_high_water": current.completed_high_water,
                    "last_coverage_check": evidence,
                },
            },
        )
