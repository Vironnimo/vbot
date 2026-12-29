"""Cyclic garbage collection pause observer.

CPython runs a collection on whichever thread crosses the allocation threshold.
The collector holds the GIL, but finalizers can release it long enough for an
Event Loop tick. The observer registers one ``gc.callbacks`` entry. That callback
runs inside the collector, possibly while its thread holds any lock of this
process, so it takes none: it only timestamps, adds to a running total and
appends to a bounded deque that the monitor drains on the Event Loop.
"""

from __future__ import annotations

import gc
from collections import deque
from contextlib import suppress
from time import perf_counter
from typing import Any

_MAX_PENDING = 4096


class GcObserver:
    """Time each collection of this process while installed."""

    def __init__(self, *, max_pending: int = _MAX_PENDING) -> None:
        # (generation, started, ended) perf_counter values; oldest dropped when full.
        self._pending: deque[tuple[int, float, float]] = deque(maxlen=max_pending)
        # Publish completed seconds and the current start as one snapshot.
        self._timing: tuple[float, float | None] = (0.0, None)
        self._installed = False

    @property
    def total_s(self) -> float:
        """Include the elapsed part of a collection spanning several heartbeats."""
        now = perf_counter()
        total, started = self._timing
        return total if started is None else total + max(0.0, now - started)

    def install(self) -> None:
        if not self._installed:
            gc.callbacks.append(self._on_collection)
            self._installed = True

    def uninstall(self) -> None:
        if self._installed:
            self._installed = False
            with suppress(ValueError):
                gc.callbacks.remove(self._on_collection)
            self._timing = (self.total_s, None)

    def drain(self) -> list[tuple[int, float, float]]:
        """Remove and return finished collections, oldest first."""
        drained: list[tuple[int, float, float]] = []
        pending = self._pending
        while True:
            try:
                drained.append(pending.popleft())
            except IndexError:
                return drained

    def _on_collection(self, phase: str, info: dict[str, Any]) -> None:
        now = perf_counter()
        total, started = self._timing
        if phase == "start":
            self._timing = (total, now)
            return
        if started is None:  # Installed during an ongoing collection.
            return
        self._timing = (total + (now - started), None)
        self._pending.append((info["generation"], started, now))
