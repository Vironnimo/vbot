"""Model requests whose first output came much later than usual for their Model.

A mean or percentile says that some requests were slow, not which ones or in
which phase they waited. The few that stand out are therefore kept with their
timeline: ids, sizes and durations, never content.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Mapping
from statistics import median
from typing import Any

MIN_SLOW_MS = 10_000.0
SLOW_FACTOR = 3.0
# Until a Model has this many answers, its usual wait counts as ``MIN_SLOW_MS``.
MIN_USUAL_COUNT = 20
MAX_WINDOW_SLOW_REQUESTS = 20
_RECENT_WAITS = 200
_MAX_MODELS = 100


class SlowRequests:
    """Judge each wait against its Model's recent ones and keep a window's longest."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recent: dict[str, deque[float]] = {}
        self._kept: list[dict[str, Any]] = []
        self._dropped = 0

    def observe(
        self,
        model: str,
        waited_ms: float,
        *,
        answered: bool,
        describe: Callable[[], Mapping[str, Any]],
    ) -> None:
        with self._lock:
            recent = self._recent.get(model)
            usual = (
                median(recent)
                if waited_ms > MIN_SLOW_MS and recent is not None and len(recent) >= MIN_USUAL_COUNT
                else None
            )
            # A wait that ended without an answer says nothing about usual ones.
            if answered:
                if recent is None and len(self._recent) < _MAX_MODELS:
                    recent = self._recent[model] = deque(maxlen=_RECENT_WAITS)
                if recent is not None:
                    recent.append(waited_ms)
        if waited_ms <= max(MIN_SLOW_MS, SLOW_FACTOR * (MIN_SLOW_MS if usual is None else usual)):
            return
        record = {
            "model": model,
            "waited_ms": round(waited_ms, 1),
            "usual_ms": None if usual is None else round(usual, 1),
            "answered": answered,
            **describe(),
        }
        with self._lock:
            self._kept.append(record)
            if len(self._kept) > MAX_WINDOW_SLOW_REQUESTS:
                self._kept.remove(min(self._kept, key=lambda row: row["waited_ms"]))
                self._dropped += 1

    def current(self) -> tuple[list[dict[str, Any]], int]:
        """Return the kept requests and how many more were slow."""
        with self._lock:
            return list(self._kept), self._dropped

    def take(self) -> tuple[list[dict[str, Any]], int]:
        """Return the same and begin the next window; the usual waits stay."""
        with self._lock:
            taken = self._kept, self._dropped
            self._kept, self._dropped = [], 0
            return taken
