"""Diagnoses the server saves by itself when something notable happens.

A RAM jump or a long Event Loop stall is over when somebody looks for its
cause. The collector therefore notes what was going on right then: gauges, the
window's sources, the running Tasks, the complete stall, and a heap census
where the live objects are the question. One diagnosis runs at a time and
another of its kind follows only after a cooldown, unless the event is at
least twice as large: a census holds the GIL like a full collection.

The files are diagnostic artifacts like the history: code locations, type
names, counts and sizes, never content, and only the newest are kept.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter, deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from core.performance._heap import HeapCensus, census_result, take_census
from core.performance._limits import RETAINED_EVIDENCE
from core.utils.atomic import atomic_write_text
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.utils.workers import BoundedWorkerPool

_LOGGER = get_logger("performance")

EVIDENCE_DIRECTORY = "evidence"
KIND_MEMORY = "memory"
KIND_STALL = "stall"
SERVER_MEMORY_GAUGE = "memory.server.uss_mb"
# The server process grew by this much within the growth window.
MEMORY_GROWTH_MB = 500.0
MEMORY_GROWTH_WINDOW_S = 600.0
# Loading the server's own data after a start is no jump.
STARTUP_S = 120.0
LONG_STALL_MS = 2_000.0
COOLDOWN_S = 3_600.0
_LARGER_EVENT = 2.0
_FILE_SUFFIX = ".json"
_CENSUS_ROWS = 40
_TASK_ROWS = 20


class EvidenceCollector:
    """Decide when a measurement deserves a diagnosis, take it and keep the newest."""

    def __init__(
        self,
        directory: Path,
        workers: BoundedWorkerPool,
        census_lock: asyncio.Lock,
        context: Callable[[], dict[str, Any]],
        *,
        clock: Callable[[], float] = perf_counter,
    ) -> None:
        self._directory = directory
        self._workers = workers
        self._census_lock = census_lock
        self._context = context
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = 0.0
        self._memory: deque[tuple[float, float]] = deque()
        # The last accepted event of each kind: when, and how large.
        self._accepted: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None
        self._previous: HeapCensus | None = None
        self._census_span: tuple[float, float] | None = None

    def start(self) -> None:
        """Begin to watch on the running Event Loop."""
        self._loop = asyncio.get_running_loop()
        self._started = self._clock()

    def close(self) -> asyncio.Task[None] | None:
        """Stop watching; return the diagnosis to cancel or wait for."""
        self._loop = None
        task, self._task = self._task, None
        return task

    def observe_memory(self, values: Mapping[str, float]) -> None:
        """Take one RAM sample, on the Event Loop."""
        size = values.get(SERVER_MEMORY_GAUGE)
        now = self._clock()
        if self._loop is None or size is None or now - self._started < STARTUP_S:
            return
        samples = self._memory
        while samples and now - samples[0][0] > MEMORY_GROWTH_WINDOW_S:
            samples.popleft()
        samples.append((now, size))
        lowest_at, lowest = min(samples, key=lambda sample: sample[1])
        if size - lowest < MEMORY_GROWTH_MB or not self._accept(KIND_MEMORY, size, now):
            return
        samples.clear()
        samples.append((now, size))
        self._begin(
            KIND_MEMORY,
            {
                "from_mb": round(lowest, 1),
                "to_mb": round(size, 1),
                "within_seconds": round(now - lowest_at),
            },
            census=True,
            stall=None,
        )

    def observe_stall(self, stall: Mapping[str, Any], started: float) -> None:
        """Take one finished stall that began at ``started``; any thread."""
        duration = float(stall["duration_ms"])
        loop = self._loop
        if loop is None or duration < LONG_STALL_MS:
            return
        span = self._census_span
        if span is not None and started <= span[1] and started + duration / 1000.0 >= span[0]:
            # Our own census held the GIL.
            return
        if not self._accept(KIND_STALL, duration, self._clock()):
            return
        gc_ms = float(stall.get("gc_ms") or 0.0)
        trigger = {"duration_ms": round(duration, 1), "gc_ms": round(gc_ms, 1)}
        try:
            # A census explains a collection pause, and nothing about other stalls.
            loop.call_soon_threadsafe(
                lambda: self._begin(KIND_STALL, trigger, census=gc_ms >= duration / 2, stall=stall)
            )
        except RuntimeError:
            # The loop closed meanwhile.
            return

    def _accept(self, kind: str, size: float, now: float) -> bool:
        with self._lock:
            last = self._accepted.get(kind)
            if last is not None and now - last[0] < COOLDOWN_S and size < last[1] * _LARGER_EVENT:
                return False
            self._accepted[kind] = (now, size)
            return True

    def _begin(
        self,
        kind: str,
        trigger: dict[str, Any],
        *,
        census: bool,
        stall: Mapping[str, Any] | None,
    ) -> None:
        if self._loop is None or (self._task is not None and not self._task.done()):
            return
        taken_at = datetime.now(UTC)
        record = {
            "evidence_id": f"{kind}-{taken_at:%Y%m%dT%H%M%SZ}",
            "kind": kind,
            "taken_at": taken_at.isoformat(),
            "trigger": trigger,
            **self._context(),
            "tasks": _running_tasks(),
            "stall": stall,
        }
        self._task = self._loop.create_task(
            self._collect(record, census=census), name="vbot-performance-evidence"
        )

    async def _collect(self, record: dict[str, Any], *, census: bool) -> None:
        try:
            # Whoever holds the lock inspects the heap already; do not queue
            # a census whose answer would no longer belong to this event.
            if census and not self._census_lock.locked():
                async with self._census_lock:
                    record["census"] = await self._workers.run(self._take_census)
            else:
                record["census"] = None
            await self._workers.run(write_evidence, self._directory, record)
        except Exception:
            _LOGGER.warning("Saving a performance diagnosis failed", exc_info=True)
            return
        _LOGGER.info(
            "Saved a performance diagnosis (evidence=%s trigger=%s)",
            record["evidence_id"],
            json.dumps(record["trigger"]),
        )

    def _take_census(self) -> dict[str, Any]:
        started = perf_counter()
        # Open ended until it is done: the stall it causes is reported first.
        self._census_span = (started, float("inf"))
        try:
            census = take_census(size_containers=True)
        finally:
            self._census_span = (started, perf_counter())
        previous, self._previous = self._previous, census
        result = census_result(census, previous, top=_CENSUS_ROWS)
        result["container_mb"] = {
            name: round(size / (1024 * 1024), 1)
            for name, size in sorted(census.container_bytes.items())
        }
        return result


def _running_tasks() -> list[dict[str, Any]]:
    """Count the loop's unfinished Tasks by the coroutine function they run."""
    names: Counter[str] = Counter()
    for task in asyncio.all_tasks():
        names[getattr(task.get_coro(), "__qualname__", None) or "unknown"] += 1
    return [{"name": name, "count": count} for name, count in names.most_common(_TASK_ROWS)]


def write_evidence(directory: Path, record: Mapping[str, Any]) -> None:
    """Save one diagnosis and delete the oldest beyond the retained number."""
    directory.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    atomic_write_text(directory / f"{record['evidence_id']}{_FILE_SUFFIX}", text + "\n")
    for path in _evidence_files(directory)[RETAINED_EVIDENCE:]:
        path.unlink(missing_ok=True)


def list_evidence(directory: Path) -> list[dict[str, Any]]:
    """Return what triggered each saved diagnosis, newest first."""
    rows = []
    for path in _evidence_files(directory):
        record = _read(path)
        if record is not None:
            rows.append({key: record.get(key) for key in _LIST_FIELDS})
    return rows


def read_evidence(directory: Path, evidence_id: str) -> dict[str, Any] | None:
    """Return one saved diagnosis, or ``None`` when no such file exists."""
    # Compared with the existing names, so an id never forms a path.
    for path in _evidence_files(directory):
        if path.stem == evidence_id:
            return _read(path)
    return None


_LIST_FIELDS = ("evidence_id", "kind", "taken_at", "trigger", "build")


def _evidence_files(directory: Path) -> list[Path]:
    try:
        paths = [path for path in directory.iterdir() if path.suffix == _FILE_SUFFIX]
    except FileNotFoundError:
        return []
    own = [path for path in paths if path.stem.partition("-")[0] in (KIND_MEMORY, KIND_STALL)]
    # Names end in their UTC time.
    return sorted(own, key=lambda path: path.stem.partition("-")[2], reverse=True)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(record, dict) or record.get("evidence_id") != path.stem:
        return None
    return record
