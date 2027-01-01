"""Coalesce process-tree measurements for monitor ticks, RPCs and allocation captures."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any

from core.performance._errors import PerformanceError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.utils.workers import BoundedWorkerPool

_LOGGER = get_logger("performance")
_INTERVAL_SECONDS = 10


def _sample() -> dict[str, float]:
    from core.performance._process_memory import sample_memory

    return sample_memory()


def _busy(values: dict[str, float]) -> bool | None:
    if "runs.active" not in values or "runs.queued" not in values:
        return None
    return bool(values["runs.active"] or values["runs.queued"])


class MemoryMonitor:
    """Sample on phase transitions, every Recording tick and otherwise about every 10 s."""

    def __init__(
        self,
        workers: BoundedWorkerPool,
        run_counts: Callable[[], dict[str, float]],
        publish: Callable[[dict[str, float], str | None, float], None],
    ) -> None:
        from core.utils.workers import SharedRefresh

        self._workers = workers
        self._run_counts = run_counts
        self._publish = publish
        self._refresh = SharedRefresh(self._read, name="vbot-performance-memory")
        self._last = -math.inf
        self._busy: bool | None = None
        self._closed = False
        self._tick: asyncio.Task[None] | None = None
        self._again = False
        self._readers = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def schedule(self, values: dict[str, float], *, recording: bool, start: bool = False) -> None:
        if self._closed:
            return
        if self._tick is not None and not self._tick.done():
            self._again |= start
            return
        if (
            not recording
            and _busy(values) == self._busy
            and perf_counter() - self._last < _INTERVAL_SECONDS
        ):
            return
        self._tick = asyncio.create_task(self._run_tick(), name="vbot-performance-memory-tick")

    async def _run_tick(self) -> None:
        try:
            while not self._closed:
                self._again = False
                await self.read()
                if not self._again:
                    break
        except Exception:
            if not self._closed:
                _LOGGER.error("Process memory sampling failed", exc_info=True)

    async def read(self) -> dict[str, Any]:
        if self._closed:
            raise PerformanceError("The server is shutting down")
        self._readers += 1
        self._idle.clear()
        try:
            return await self._refresh.run()
        finally:
            self._readers -= 1
            if not self._readers:
                self._idle.set()

    async def _read(self) -> dict[str, Any]:
        if self._closed:
            raise PerformanceError("The server is shutting down")
        started = perf_counter()
        before = _busy(self._run_counts())
        values = await self._workers.run(_sample)
        taken_at = datetime.now(UTC).isoformat()
        runs = {} if self._closed else self._run_counts()
        active = _busy(runs)
        phase = None
        if active is not None and active == before and values["memory.complete"]:
            phase = "memory.active.uss_mb" if active else "memory.idle.uss_mb"
            values[phase] = values["memory.total.uss_mb"]
        if not self._closed:
            self._last = perf_counter()
            self._busy = before
            self._publish(values, phase, started)
        return {"taken_at": taken_at, "gauges": {**values, **runs}}

    def close(self) -> asyncio.Task[None] | None:
        self._closed = True
        task, self._tick = self._tick, None
        return task

    async def aclose(self) -> None:
        tick = self.close()
        if tick is not None:
            await tick
        await self._idle.wait()
