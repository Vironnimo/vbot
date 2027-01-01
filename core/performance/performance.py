"""Always-on performance measurement for the vBot server process.

Instrumented code records through module-level functions into one
process-wide sink, the same way it logs: ``record_duration``, ``record_span``,
``set_gauge``, ``count`` and the ``measure`` context manager. This is the documented
exception to constructor injection; the sink holds only measurements, never
behavior other code depends on.

Durations are milliseconds in log-scale histograms; gauges keep their last
value; counters add up occurrences (``count``). Metric names are
low-cardinality dotted lowercase words and never carry ids or content. While a
recording is active, measurements given a ``track`` also become Chrome Trace
Event spans (counters: instant events) for Perfetto.

The Runtime-owned :class:`PerformanceService` runs the Event Loop monitor and
stall watchdog and owns recordings and their files.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections import deque
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain
from pathlib import Path
from time import perf_counter
from typing import Any, Self

from core.performance._allocation_session import AllocationSession
from core.performance._errors import PerformanceError, RecordingActiveError, RecordingInactiveError
from core.performance._evidence import (
    EVIDENCE_DIRECTORY,
    EvidenceCollector,
    list_evidence,
    read_evidence,
)
from core.performance._heap import HeapCensus, census_result, take_census
from core.performance._history import (
    HISTORY_DIRECTORY,
    MAX_WINDOW_STALLS,
    REASON_INTERVAL,
    REASON_OPEN,
    REASON_SHUTDOWN,
    WindowStart,
    append_window,
    read_history,
    stored_windows,
    window_record,
)
from core.performance._limits import (
    DEFAULT_ALLOCATION_SECONDS,
    DEFAULT_HEAP_TOP,
    DEFAULT_HISTORY_WINDOWS,
    DEFAULT_RECORDING_SECONDS,
    DEFAULT_REPORT_HOURS,
    HISTORY_INTERVAL_SECONDS,
    HISTORY_RETENTION_DAYS,
    MAX_HEAP_TOP,
    MAX_HISTORY_NAMES,
    MAX_HISTORY_WINDOWS,
    MAX_LABEL_LENGTH,
    MAX_RECORDING_SECONDS,
    RETAINED_RECORDINGS,
)
from core.performance._memory_monitor import MemoryMonitor
from core.performance._metrics import (
    DROPPED_METRICS_GAUGE,
    MAX_BUCKET_MS,
    MIN_BUCKET_MS,
    OVERFLOW_BUCKET,
    UNDERFLOW_BUCKET,
    HistogramData,
    MetricRegistry,
    SourceTotals,
    bucket_bounds,
    bucket_index,
)
from core.performance._monitor import LoopMonitor, StallRecord, is_project_frame
from core.performance._recording import (
    STOPPED_MAX_SECONDS,
    STOPPED_REQUESTED,
    Recording,
    list_recordings,
    new_recording_id,
    write_recording,
)
from core.performance._report import Period, build_report, matches_build
from core.performance._slow_requests import SlowRequests
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates, without_lone_surrogates
from core.utils.timestamps import parse_timestamp

_LOGGER = get_logger("performance")

MAX_METRIC_NAMES = 1000
# CPU time of this process; its sources are the kinds of threads.
THREAD_CPU = "process.cpu"
RUNTIME_TRACK = "runtime"
MAX_RECORDING_EVENTS = 500_000
RETAINED_STALLS = 50
HISTORY_MAX_BYTES = 96 * 1024 * 1024
EVENT_LOOP_LAG_METRIC = "event_loop.lag"
_STALL_WARNING_MS = 1000.0
_STALL_WARNING_INTERVAL_S = 30.0
_STALL_WARNING_FRAMES = 5
_STALL_WARNING_PROJECT_FRAMES = 3
_GC_SPAN_MIN_MS = 1.0
_MAX_HOURS = HISTORY_RETENTION_DAYS * 24


class _Sink:
    """Process-wide histograms, gauges and the active recording."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.started_at = datetime.now(UTC)
            self.started_perf = perf_counter()
            self.window_started = self.started_perf
            self.metrics = MetricRegistry(max_names=MAX_METRIC_NAMES)
            self.sources = SourceTotals()
            self.slow_requests = SlowRequests()
            self.recording: Recording | None = None
            self.gauge_tracks: dict[str, str] = {}
            self.dropped = 0
            self.drop_warned = False

    def observe(
        self, metric: str, ms: float, started: float | None = None, source: str | None = None
    ) -> bool:
        if not self.metrics.observe(metric, ms):
            self.drop()
            return False
        if source is not None:
            self.sources.add(metric, source, ms)
        recording = self.recording
        if recording is not None and (started is None or started >= recording.started_perf):
            recording.observe(metric, ms)
        return True

    def count(self, name: str, amount: int, track: str | None, args: dict[str, Any] | None) -> None:
        if not self.metrics.add(name, amount):
            self.drop()
            return
        recording = self.recording
        if recording is not None:
            recording.count(
                name, amount, track, perf_counter(), category=_category(name), args=args
            )

    def merge(self, metric: str, data: HistogramData) -> None:
        if not self.metrics.merge(metric, data):
            self.drop()
            return
        recording = self.recording
        if recording is not None:
            recording.merge(metric, data)

    def set_gauge(self, name: str, value: float, track: str | None) -> None:
        # The value and track either seed the next Recording or enter it as a
        # sample, never both. Serialize both writes with start and detach.
        with self.lock:
            if self._set_gauge_locked(name, value, track):
                return
        self.drop()

    def memory(self, values: dict[str, float], phase: str | None, started: float) -> None:
        """A read can span a History boundary while wholly inside a Recording."""
        with self.lock:
            in_window = started >= self.window_started
            accepted = not in_window or self.metrics.replace_sample(values, phase)
            recording = self.recording
            if recording is not None and started < recording.started_perf:
                recording = None
            if accepted:
                now = perf_counter()
                if recording is not None:
                    for name, value in values.items():
                        recording.gauge(name, value, RUNTIME_TRACK, now)
                counters = ["memory.samples"]
                if not values["memory.complete"]:
                    counters.append("memory.incomplete")
                for counter in counters:
                    if in_window and not self.metrics.add(counter, 1):
                        accepted = False
                    elif recording is not None:
                        recording.count(counter, 1, None, now, category="memory", args=None)
        if not accepted:
            self.drop()

    def _set_gauge_locked(self, name: str, value: float, track: str | None) -> bool:
        if not self.metrics.set_gauge(name, value):
            return False
        if track is not None:
            self.gauge_tracks[name] = track
        if self.recording is not None:
            self.recording.gauge(
                name, value, self.gauge_tracks.get(name, RUNTIME_TRACK), perf_counter()
            )
        return True

    def drop(self) -> None:
        with self.lock:
            self.dropped += 1
            warn = not self.drop_warned
            self.drop_warned = True
            self._set_gauge_locked(DROPPED_METRICS_GAUGE, self.dropped, RUNTIME_TRACK)
        if warn:
            _LOGGER.warning(
                "Performance metric name limit reached (limit=%d); new names are dropped",
                MAX_METRIC_NAMES,
            )


_SINK = _Sink()


class Measurement:
    """Context manager returned by :func:`measure`; usable across awaits."""

    __slots__ = ("_args", "_keep", "_metric", "_name", "_source", "_span", "_started", "_track")

    def __init__(
        self,
        metric: str,
        track: str | None,
        name: str | None,
        args: dict[str, Any] | None,
        source: str | None = None,
    ) -> None:
        self._metric = metric
        self._source = source
        self._track = track
        self._name = name
        self._args = args
        self._started = 0.0
        self._span: Any = None
        self._keep = True

    def __enter__(self) -> Self:
        started = perf_counter()
        self._started = started
        if self._track is not None:
            recording = _SINK.recording
            if recording is not None:
                self._span = recording.open_span(self._track, started)
        return self

    def __exit__(self, *_exc_info: object) -> None:
        ended = perf_counter()
        accepted = self._keep and _SINK.observe(
            self._metric, (ended - self._started) * 1000.0, self._started, self._source
        )
        span = self._span
        if span is not None:
            self._span = None
            span.recording.close_span(
                span,
                self._started,
                ended,
                name=self._name or self._metric,
                category=_category(self._metric),
                args=self._args,
                keep=accepted and _SINK.recording is span.recording,
            )

    def annotate(self, **args: Any) -> None:
        """Add span args (ids, counts or names only; never content)."""
        self._args = {**(self._args or {}), **args}

    def discard(self) -> None:
        """Record neither the histogram observation nor the span."""
        self._keep = False


def record_duration(metric: str, ms: float) -> None:
    """Add one duration in milliseconds to the ``metric`` histogram."""
    _SINK.observe(metric, ms)


def record_source(
    metric: str, source: str, ms: float, *, count: int = 1, max_ms: float | None = None
) -> None:
    """Attribute ``ms`` milliseconds of ``metric`` to ``source`` without a histogram.

    For time that is only known as a sum, such as CPU per thread. Pass
    ``source`` to :func:`measure` or :func:`record_span` for a timed operation.
    """
    _SINK.sources.add(metric, source, ms, count=count, max_ms=max_ms)


def record_request_wait(
    model: str, waited_ms: float, *, answered: bool, describe: Callable[[], Mapping[str, Any]]
) -> None:
    """Report how long one Model request waited for its first output.

    A wait over 10 seconds and over three times the usual for ``model`` enters
    the History Window with what ``describe`` returns: ids, sizes and durations,
    never content. ``describe`` runs only then. ``answered`` is false when the
    wait ended without output.
    """
    _SINK.slow_requests.observe(model, waited_ms, answered=answered, describe=describe)


@dataclass(frozen=True, slots=True)
class ExternalHistogram:
    """Durations measured elsewhere, already sorted into this module's buckets.

    ``buckets`` maps a bucket index (log-scale buckets growing by 10% from
    0.01 ms: index ``floor(ln(ms / 0.01) / ln(1.1)) + 1`` up to 3,600,000 ms,
    0 below and ``OVERFLOW_BUCKET`` above) to its observation count; the counts
    add up to ``count``. Construction raises ``ValueError`` for data that
    cannot come from such observations.
    """

    count: int
    total_ms: float
    min_ms: float
    max_ms: float
    buckets: Mapping[int, int]

    def __post_init__(self) -> None:
        if self.count < 1 or sum(self.buckets.values()) != self.count:
            raise ValueError("bucket counts must add up to a positive count")
        if any(
            not UNDERFLOW_BUCKET <= index <= OVERFLOW_BUCKET or bucket_count < 1
            for index, bucket_count in self.buckets.items()
        ):
            raise ValueError(
                f"bucket indexes must be {UNDERFLOW_BUCKET}..{OVERFLOW_BUCKET} with counts"
            )
        if not (0.0 <= self.min_ms <= self.max_ms < math.inf and 0.0 <= self.total_ms < math.inf):
            raise ValueError("durations must be finite with 0 <= min_ms <= max_ms")
        first, last = min(self.buckets), max(self.buckets)
        for value, index in ((self.min_ms, first), (self.max_ms, last)):
            if bucket_index(value) == index:
                continue
            # JS and Python logarithms can put a boundary value on opposite
            # sides of an internal edge. Underflow and overflow compare directly.
            if (
                index in (UNDERFLOW_BUCKET, OVERFLOW_BUCKET)
                or not MIN_BUCKET_MS <= value < MAX_BUCKET_MS
                or not any(
                    math.isclose(value, edge, rel_tol=1e-12) for edge in bucket_bounds(index)
                )
            ):
                raise ValueError("min_ms and max_ms must match the outermost occupied buckets")

        if self.count == 1:
            if not self.total_ms == self.min_ms == self.max_ms:
                raise ValueError("one observation must equal both extremes and the sum")
            return

        # Reserve one observation for each exact extreme. The remaining
        # observations can range only within their buckets and those extremes.
        least = most = self.min_ms + self.max_ms
        for index, count in self.buckets.items():
            remaining = count - (index == first) - (index == last)
            lower, upper = bucket_bounds(index)
            least += remaining * max(lower, self.min_ms)
            most += remaining * min(upper, self.max_ms)
        # The browser sums up to one million floating-point readings in order.
        if (self.total_ms < least and not math.isclose(self.total_ms, least)) or (
            self.total_ms > most and not math.isclose(self.total_ms, most)
        ):
            raise ValueError("sum_ms must agree with the bucket counts and observed extremes")


def merge_histogram(metric: str, histogram: ExternalHistogram) -> None:
    """Add durations measured elsewhere to the ``metric`` histogram."""
    _SINK.merge(
        metric,
        HistogramData(
            count=histogram.count,
            total_ms=histogram.total_ms,
            min_ms=histogram.min_ms,
            max_ms=histogram.max_ms,
            buckets=dict(histogram.buckets),
        ),
    )


def set_gauge(name: str, value: float, *, track: str | None = None) -> None:
    """Store the latest value of one gauge; ``track`` places its trace counter."""
    _SINK.set_gauge(name, value, track)


def count(
    metric: str,
    amount: int = 1,
    *,
    track: str | None = None,
    args: dict[str, Any] | None = None,
) -> None:
    """Add ``amount`` occurrences to the ``metric`` counter.

    With ``track`` and an active recording, the occurrence also becomes an
    instant event named ``metric``.
    """
    _SINK.count(metric, amount, track, args)


def measure(
    metric: str,
    *,
    track: str | None = None,
    name: str | None = None,
    args: dict[str, Any] | None = None,
    source: str | None = None,
) -> Measurement:
    """Measure the wall-clock duration of a ``with`` block into ``metric``.

    The histogram is always updated. With ``track`` and an active recording,
    the block also becomes a span named ``name`` (default: the metric).
    ``source`` names what caused the block, from the same kind of fixed names
    as metrics: History Windows then show which sources the metric's time came from.
    """
    return Measurement(metric, track, name, args, source)


def record_span(
    metric: str,
    started: float,
    *,
    ended: float | None = None,
    track: str | None = None,
    name: str | None = None,
    args: dict[str, Any] | None = None,
    min_span_ms: float = 0.0,
    source: str | None = None,
) -> None:
    """Record a duration that began at ``started`` (a ``time.perf_counter()`` value).

    The histogram is always updated. A span is emitted only with ``track``, an
    active recording that began before ``started``, and at least ``min_span_ms``.
    ``source`` works as for :func:`measure`.
    """
    end = perf_counter() if ended is None else ended
    ms = (end - started) * 1000.0
    if not _SINK.observe(metric, ms, started, source) or track is None or ms < min_span_ms:
        return
    recording = _SINK.recording
    if recording is not None:
        recording.add_span(
            track, started, end, name=name or metric, category=_category(metric), args=args
        )


def session_track(agent_id: str, session_id: str, project_id: str | None = None) -> str:
    """Return the trace track name of one Session address."""
    if project_id:
        return f"{agent_id}@{project_id}/{session_id}"
    return f"{agent_id}/{session_id}"


def reset_for_tests() -> None:
    """Clear every process-wide measurement and detach any recording (tests only)."""
    _SINK.reset()


def _category(metric: str) -> str:
    return metric.split(".", 1)[0]


class PerformanceService:
    """Own the Event Loop monitor, stall watchdog, recordings, history and their files."""

    def __init__(
        self,
        recordings_dir: Path,
        *,
        samplers: Mapping[str, Callable[[], float]] | None = None,
        monitor_interval_s: float = 0.1,
        sample_interval_s: float = 1.0,
        stall_threshold_s: float = 0.25,
        watchdog_cadence_s: float = 0.05,
        max_recording_events: int = MAX_RECORDING_EVENTS,
        retained_recordings: int = RETAINED_RECORDINGS,
        history_interval_s: float | None = HISTORY_INTERVAL_SECONDS,
        history_retention_days: int = HISTORY_RETENTION_DAYS,
        history_max_bytes: int = HISTORY_MAX_BYTES,
        build: Mapping[str, Any] | None = None,
    ) -> None:
        self._build = None if build is None else dict(build)
        self._recordings_dir = recordings_dir
        self._history_dir = recordings_dir / HISTORY_DIRECTORY
        self._history_interval_s = history_interval_s
        self._history_retention_days = history_retention_days
        self._history_max_bytes = history_max_bytes
        self._max_recording_events = max_recording_events
        self._retained_recordings = retained_recordings
        self._monitor = LoopMonitor(
            interval_s=monitor_interval_s,
            sample_interval_s=sample_interval_s,
            stall_threshold_s=stall_threshold_s,
            watchdog_cadence_s=watchdog_cadence_s,
            samplers=samplers or {},
            record_lag=self._record_lag,
            record_gauge=self._record_gauge,
            record_gc=self._record_gc,
            on_stall=self._record_stall,
            on_sample=lambda values: self._memory.schedule(
                values, recording=self._recording is not None
            ),
            record_cpu=partial(record_source, THREAD_CPU),
        )
        # Worker pools record their own metrics through this module, so the pool
        # type is imported only once a service exists, never at module import.
        from core.utils.workers import BoundedWorkerPool

        self._workers = BoundedWorkerPool(name="performance", max_workers=2)
        self._memory = MemoryMonitor(self._workers, self._monitor.run_counts, self._publish_memory)
        self._stall_lock = threading.Lock()
        self._stalls: deque[dict[str, Any]] = deque(maxlen=RETAINED_STALLS)
        self._last_stall_warning: float | None = None
        self._suppressed_stall_warnings = 0
        self._recording: Recording | None = None
        self._auto_stop: asyncio.TimerHandle | None = None
        self._finishing: dict[asyncio.Task[dict[str, Any]], str] = {}
        self._failed_recording: Recording | None = None
        self._newer_saved = 0
        self._recording_write_lock = asyncio.Lock()
        self._census_lock = asyncio.Lock()
        self._allocations = AllocationSession(self._workers, self._census_lock, self.memory)
        self._last_census: HeapCensus | None = None
        self._evidence_dir = recordings_dir / EVIDENCE_DIRECTORY
        self._evidence = EvidenceCollector(
            self._evidence_dir, self._workers, self._census_lock, self._evidence_context
        )
        self._window_lock = threading.Lock()
        self._window: WindowStart | None = None
        self._pending_window: dict[str, Any] | None = None
        self._window_stalls: list[dict[str, Any]] = []
        self._window_stalls_dropped = 0
        self._history_task: asyncio.Task[None] | None = None

    @property
    def monitoring(self) -> bool:
        """Return whether the Event Loop monitor is running."""
        return self._monitor.running

    def start(self) -> None:
        """Start the monitor, watchdog and history windows on the running Event Loop."""
        self._monitor.start()
        self._evidence.start()
        if self._history_interval_s is None or self._history_task is not None:
            return
        with self._window_lock:
            self._window = self._window_start(datetime.now(UTC))
        self._history_task = asyncio.get_running_loop().create_task(
            self._write_windows(self._history_interval_s), name="vbot-performance-history"
        )

    def stop(self) -> None:
        """Discard the active recording, write the last history window and stop monitoring."""
        self._allocations.close()
        self._discard_recording()
        self._monitor.stop()
        self._cancel_task(self._memory.close())
        self._cancel_task(self._evidence.close())
        self._cancel_task(self._history_task)
        self._history_task = None
        try:
            self._close_window(REASON_SHUTDOWN)
        except Exception:
            _LOGGER.warning("Writing the last performance history window failed", exc_info=True)
        self._workers.shutdown(wait=False)

    async def aclose(self) -> None:
        """Discard the active recording, finish pending writes and stop monitoring."""
        from core.utils.workers import settle_before_cancelling

        await settle_before_cancelling(self._close())

    async def _close(self) -> None:
        from core.utils.workers import cancel_and_wait

        self._discard_recording()
        await self._allocations.aclose()
        await self._monitor.aclose()
        await self._memory.aclose()
        diagnosis = self._evidence.close()
        if diagnosis is not None:
            await cancel_and_wait(diagnosis)
        task, self._history_task = self._history_task, None
        if task is not None:
            await cancel_and_wait(task)
        if self._window is not None or self._pending_window is not None:
            await self._write_window(REASON_SHUTDOWN)
        if self._finishing:
            await asyncio.gather(*self._finishing, return_exceptions=True)
        self._workers.shutdown(wait=False)

    async def snapshot(self) -> dict[str, Any]:
        """Return process-wide metrics, gauges, counters, recent stalls and recording status."""
        snapshot = await self._workers.run(self._snapshot)
        # Capture both the active recording and the outstanding writes on the
        # Event Loop, where stops and write completions change ownership.
        snapshot["recording"] = self.recording_status()
        if (status := self._allocations.status()) is not None:
            snapshot["allocations"] = status
        writes = [
            {"recording_id": recording_id, "state": "writing"}
            for task, recording_id in self._finishing.items()
            if not task.done()
        ]
        failed = self._failed_recording
        if failed is not None and not any(
            row["recording_id"] == failed.recording_id for row in writes
        ):
            writes.append({"recording_id": failed.recording_id, "state": "failed"})
        if writes:
            snapshot["recording_writes"] = writes
        return snapshot

    async def start_allocations(
        self, *, max_seconds: int = DEFAULT_ALLOCATION_SECONDS
    ) -> dict[str, Any]:
        """Start bounded, opt-in memory growth diagnosis."""
        return await self._allocations.start(max_seconds)

    async def stop_allocations(self) -> dict[str, Any]:
        """Finish sampling or retrieve the last automatic result once."""
        return await self._allocations.stop()

    async def memory(self) -> dict[str, Any]:
        """Return a fresh private RAM sample, sharing concurrent requests."""
        return await self._memory.read()

    async def heap_census(self, *, top: int = DEFAULT_HEAP_TOP) -> dict[str, Any]:
        """Count tracked objects by generation, type and module, off the Event Loop.

        Changes are relative to this service's previous census. Censuses run one
        at a time; each holds the GIL about as long as a full collection.
        """
        if not isinstance(top, int) or isinstance(top, bool) or not 1 <= top <= MAX_HEAP_TOP:
            raise ValueError(f"top must be an integer from 1 to {MAX_HEAP_TOP}")
        async with self._census_lock:
            census = await self._workers.run(take_census)
            previous, self._last_census = self._last_census, census
        return await self._workers.run(census_result, census, previous, top=top)

    async def evidence(self, evidence_id: str | None = None) -> dict[str, Any]:
        """Return the diagnoses the service saved by itself, newest first, or one in full."""
        if evidence_id is None:
            return {"evidence": await self._workers.run(list_evidence, self._evidence_dir)}
        record = await self._workers.run(read_evidence, self._evidence_dir, evidence_id)
        if record is None:
            raise ValueError("No saved performance diagnosis has this evidence_id")
        return record

    async def history(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = DEFAULT_HISTORY_WINDOWS,
        names: Collection[str] | None = None,
    ) -> dict[str, Any]:
        """Return the newest stored windows overlapping ``since``..``until``, oldest first."""
        for bound in (since, until):
            if bound is not None and bound.tzinfo is None:
                raise ValueError("since and until must include a time zone offset")
        if since is not None and until is not None and since > until:
            raise ValueError("since must be earlier than or equal to until")
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_HISTORY_WINDOWS
        ):
            raise ValueError(f"limit must be an integer from 1 to {MAX_HISTORY_WINDOWS}")
        if names is not None and len(names) > MAX_HISTORY_NAMES:
            raise ValueError(f"names must list at most {MAX_HISTORY_NAMES} names")
        history = await self._workers.run(
            read_history,
            self._history_dir,
            since=since,
            until=until,
            limit=limit,
            names=None if names is None else frozenset(names),
        )
        return {
            "interval_seconds": self._history_interval_s,
            "retention_days": self._history_retention_days,
            **history,
        }

    async def report(
        self, *, hours: int = DEFAULT_REPORT_HOURS, compare: str | None = None
    ) -> dict[str, Any]:
        """Rank what stands out in the last ``hours``, including the window still open.

        The baseline is the equally long period before, or every stored window
        of the build ``compare`` names by version or revision.
        """
        if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= _MAX_HOURS:
            raise ValueError(f"hours must be an integer from 1 to {_MAX_HOURS}")
        return await self._workers.run(self._report, hours, compare)

    def _report(self, hours: int, compare: str | None) -> dict[str, Any]:
        now = datetime.now(UTC)
        since = now - timedelta(hours=hours)
        period, baseline, others = Period(), Period(), Period()
        complete = True
        oldest = None if compare is not None else since - timedelta(hours=hours)
        for window in chain(
            stored_windows(self._history_dir, since=oldest), filter(None, [self._open_window()])
        ):
            if window is None:
                complete = False
                continue
            recent = parse_timestamp(window["ended_at"]) > since
            if compare is None:
                target = period if recent else baseline
            elif matches_build(window.get("build"), compare):
                target = baseline
            else:
                target = period if recent else others
            try:
                target.add(window)
            except KeyError, TypeError, ValueError, AttributeError:
                complete = False
        if compare is not None and not baseline.windows:
            known = {**others.builds, **period.builds}
            names = ", ".join(" ".join(filter(None, key)) for key in known) or "none"
            raise ValueError(f"compare must name a build with stored windows; stored: {names}")
        return {
            "hours": hours,
            "compare": compare,
            "complete": complete,
            **build_report(period, baseline),
            "evidence": [
                row
                for row in list_evidence(self._evidence_dir)
                if parse_timestamp(row["taken_at"]) > since
            ],
        }

    def start_recording(
        self,
        *,
        label: str | None = None,
        max_seconds: int = DEFAULT_RECORDING_SECONDS,
    ) -> dict[str, Any]:
        """Start the single active recording on the running Event Loop."""
        _validate_recording_request(label, max_seconds)
        loop = asyncio.get_running_loop()
        if _SINK.recording is not None:
            raise RecordingActiveError("A performance recording is already active")
        reserved = set(self._finishing.values())
        if self._failed_recording is not None:
            reserved.add(self._failed_recording.recording_id)
        # Keep file checks outside the lock shared by all gauge writers.
        recording_id = new_recording_id(self._recordings_dir, reserved=reserved)
        with _SINK.lock:
            if _SINK.recording is not None:
                raise RecordingActiveError("A performance recording is already active")
            # File checks can take time. Start both clocks only once the id is available.
            started_perf = perf_counter()
            recording = Recording(
                recording_id=recording_id,
                label=replace_lone_surrogates(label) if label is not None else None,
                max_seconds=max_seconds,
                max_events=self._max_recording_events,
                max_metric_names=MAX_METRIC_NAMES,
                started_at=datetime.now(UTC),
                started_perf=started_perf,
            )
            _SINK.recording = recording
            for gauge, value in _SINK.metrics.gauges().items():
                # A previous process-tree sample can include processes that have
                # already exited. Its peak does not belong to this Recording.
                if gauge.startswith("memory."):
                    continue
                recording.gauge(
                    gauge, value, _SINK.gauge_tracks.get(gauge, RUNTIME_TRACK), started_perf
                )
        self._recording = recording
        if self.monitoring:
            self._memory.schedule(self._monitor.run_counts(), recording=True, start=True)
        self._auto_stop = loop.call_later(max_seconds, self._stop_at_limit, recording)
        _LOGGER.info(
            "Performance recording started (recording=%s max_seconds=%d)",
            recording.recording_id,
            max_seconds,
        )
        return recording.status(perf_counter())

    async def stop_recording(self) -> dict[str, Any]:
        """Stop the current capture or, while idle, finish an outstanding save."""
        from core.utils.workers import settle_before_cancelling

        if _SINK.recording is None:
            for task in reversed(self._finishing):
                if not task.done():
                    return await settle_before_cancelling(task)
            if self._failed_recording is not None:
                return await settle_before_cancelling(self._finish_task(self._failed_recording))
        recording = self._detach(STOPPED_REQUESTED)
        return await settle_before_cancelling(self._finish_task(recording))

    def recording_status(self) -> dict[str, Any] | None:
        """Return the active recording status, or ``None``."""
        recording = _SINK.recording
        return None if recording is None else recording.status(perf_counter())

    async def list_recordings(self, *, limit: int = RETAINED_RECORDINGS) -> list[dict[str, Any]]:
        """Return retained recordings newest first."""
        return await self._workers.run(list_recordings, self._recordings_dir, limit=limit)

    async def _write_windows(self, interval_s: float) -> None:
        while True:
            await asyncio.sleep(interval_s)
            await self._write_window(REASON_INTERVAL)

    async def _write_window(self, reason: str) -> None:
        try:
            await self._workers.run(self._close_window, reason)
        except Exception:
            _LOGGER.warning(
                "Writing a performance history window failed (reason=%s)", reason, exc_info=True
            )

    @staticmethod
    def _cancel_task(task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        loop = task.get_loop()
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        # A closed loop never runs the task again; cancelling it would raise.
        with suppress(RuntimeError):
            if running is loop:
                task.cancel()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)

    @staticmethod
    def _window_start(started_at: datetime) -> WindowStart:
        metrics = _SINK.metrics
        # Seed the first window with current levels, excluding pre-start peaks.
        with _SINK.lock:
            _SINK.window_started = perf_counter()
            metrics.take_window_gauges()
            _SINK.sources.take()
            _SINK.slow_requests.take()
            counters = metrics.counters()
        return WindowStart(started_at, metrics.histograms(), counters)

    def _close_window(self, reason: str) -> None:
        """Append the window ending now; a shutdown window ends the history."""
        with self._window_lock:
            # A failed append may already have reached disk. Retry the same
            # captured window before taking another; append_window is idempotent.
            if self._pending_window is not None:
                self._append_pending_window()
            start = self._window
            if start is None:
                return
            ended_at = datetime.now(UTC)
            metrics = _SINK.metrics
            histograms = metrics.histograms()
            with _SINK.lock:
                # The next window counts from exactly these readings.
                counters = metrics.counters()
                _SINK.window_started = perf_counter()
                gauges, gauges_max = metrics.take_window_gauges()
                sources = _SINK.sources.take()
                slow_requests, slow_dropped = _SINK.slow_requests.take()
            with self._stall_lock:
                stalls, self._window_stalls = self._window_stalls, []
                dropped, self._window_stalls_dropped = self._window_stalls_dropped, 0
            self._window = (
                None if reason == REASON_SHUTDOWN else WindowStart(ended_at, histograms, counters)
            )
            self._pending_window = window_record(
                start,
                ended_at=ended_at,
                reason=reason,
                process_started_at=_SINK.started_at,
                histograms=histograms,
                counters=counters,
                gauges=gauges,
                gauges_max=gauges_max,
                stalls=stalls,
                stalls_dropped=dropped,
                slow_requests=slow_requests,
                slow_requests_dropped=slow_dropped,
                sources=sources,
                build=self._build,
            )
            self._append_pending_window()

    def _open_window(self) -> dict[str, Any] | None:
        """Return the window measured so far without ending it."""
        with self._window_lock:
            start = self._window
            if start is None:
                return None
            metrics = _SINK.metrics
            gauges, gauges_max = metrics.window_gauges()
            slow_requests, slow_dropped = _SINK.slow_requests.current()
            with self._stall_lock:
                stalls = list(self._window_stalls)
                dropped = self._window_stalls_dropped
            return window_record(
                start,
                ended_at=datetime.now(UTC),
                reason=REASON_OPEN,
                process_started_at=_SINK.started_at,
                histograms=metrics.histograms(),
                counters=metrics.counters(),
                gauges=gauges,
                gauges_max=gauges_max,
                stalls=stalls,
                stalls_dropped=dropped,
                slow_requests=slow_requests,
                slow_requests_dropped=slow_dropped,
                sources=_SINK.sources.current(),
                build=self._build,
            )

    def _append_pending_window(self) -> None:
        """Publish the retained window; only success releases its measurements."""
        assert self._pending_window is not None
        append_window(
            self._history_dir,
            self._pending_window,
            retention_days=self._history_retention_days,
            max_bytes=self._history_max_bytes,
        )
        self._pending_window = None

    def _publish_memory(self, values: dict[str, float], phase: str | None, started: float) -> None:
        _SINK.memory(values, phase, started)
        self._evidence.observe_memory(values)

    def _evidence_context(self) -> dict[str, Any]:
        return {
            "process_started_at": _SINK.started_at.isoformat(),
            "build": self._build,
            "gauges": _SINK.metrics.gauges(),
            # What the window so far spent its time on.
            "sources": _SINK.sources.current(),
        }

    def _snapshot(self) -> dict[str, Any]:
        with self._stall_lock:
            stalls = list(self._stalls)
        return {
            "started_at": _SINK.started_at.isoformat(),
            "uptime_seconds": round(perf_counter() - _SINK.started_perf, 3),
            "metrics": _SINK.metrics.histogram_summaries(),
            "gauges": _SINK.metrics.gauges(),
            "counters": _SINK.metrics.counters(),
            "stalls": stalls,
        }

    def _detach(self, reason: str, expected: Recording | None = None) -> Recording:
        with _SINK.lock:
            recording = _SINK.recording
            if recording is None or (expected is not None and recording is not expected):
                raise RecordingInactiveError("No performance recording is active")
            _SINK.recording = None
            recording.close(perf_counter(), reason)
        if self._recording is recording:
            self._recording = None
            if self._auto_stop is not None:
                self._auto_stop.cancel()
                self._auto_stop = None
        return recording

    async def _finish(self, recording: Recording) -> dict[str, Any]:
        try:
            # Retention must see each earlier publication's complete pair,
            # rather than ranking an in-flight trace by its write time.
            async with self._recording_write_lock:
                retry = self._failed_recording
                result = await self._workers.run(
                    write_recording,
                    recording,
                    self._recordings_dir,
                    keep=self._retained_recordings,
                    retry=retry.recording_id if retry is not None else None,
                )
        except Exception as error:
            _LOGGER.error(
                "Writing a performance recording failed (recording=%s)",
                recording.recording_id,
                exc_info=True,
            )
            if isinstance(error, OSError):
                # The buffer is closed. Rewriting both atomic files under its
                # original id also recovers a trace published without a summary.
                if self._failed_recording is not recording:
                    self._failed_recording = recording
                    self._newer_saved = 0
                raise PerformanceError(
                    f"Recording {recording.recording_id} stopped, but saving it failed. "
                    "Only the last failed recording is kept in memory. "
                    "Retry stop when no recording is active."
                ) from error
            raise
        if self._failed_recording is recording:
            self._failed_recording = None
        elif self._failed_recording is not None:
            # Once displaced by retention, a retry would immediately prune the
            # very files returned by the stop command.
            self._newer_saved += 1
            if self._newer_saved >= self._retained_recordings:
                self._failed_recording = None
        _LOGGER.info(
            "Performance recording stopped (recording=%s reason=%s duration_seconds=%.1f "
            "events=%d truncated=%s)",
            recording.recording_id,
            result["stopped_reason"],
            result["duration_seconds"],
            result["event_count"],
            result["truncated"],
        )
        return result

    def _stop_at_limit(self, recording: Recording) -> None:
        self._auto_stop = None
        try:
            detached = self._detach(STOPPED_MAX_SECONDS, expected=recording)
        except RecordingInactiveError:
            return
        self._finish_task(detached)

    def _finish_task(self, recording: Recording) -> asyncio.Task[dict[str, Any]]:
        task = asyncio.get_running_loop().create_task(
            self._finish(recording), name="vbot-performance-recording-finish"
        )
        self._finishing[task] = recording.recording_id
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task[dict[str, Any]]) -> None:
        self._finishing.pop(task, None)
        if not task.cancelled():
            # _finish already logged a failure; retrieving it keeps asyncio quiet.
            task.exception()

    def _discard_recording(self) -> None:
        recording = self._recording
        if recording is None:
            return
        try:
            self._detach("discarded", expected=recording)
        except RecordingInactiveError:
            self._recording = None
            return
        _LOGGER.info(
            "Performance recording discarded at shutdown (recording=%s)", recording.recording_id
        )

    def _record_lag(self, lag_ms: float, at: float) -> None:
        if not _SINK.observe(EVENT_LOOP_LAG_METRIC, lag_ms):
            return
        recording = _SINK.recording
        if recording is not None:
            recording.counter(EVENT_LOOP_LAG_METRIC, round(lag_ms, 3), RUNTIME_TRACK, at)

    @staticmethod
    def _record_gauge(name: str, value: float) -> None:
        _SINK.set_gauge(name, value, RUNTIME_TRACK)

    @staticmethod
    def _record_gc(generation: int, started: float, ended: float) -> None:
        record_span(
            f"gc.gen{generation}",
            started,
            ended=ended,
            track=RUNTIME_TRACK,
            name=f"gc gen{generation}",
            min_span_ms=_GC_SPAN_MIN_MS,
        )

    def _record_stall(self, stall: StallRecord) -> None:
        # Python can represent undecodable filenames in sampled frames with surrogates.
        record = without_lone_surrogates(stall.to_dict())
        with self._stall_lock:
            self._stalls.append(record)
            if len(self._window_stalls) < MAX_WINDOW_STALLS:
                self._window_stalls.append(record)
            else:
                self._window_stalls_dropped += 1
        recording = _SINK.recording
        if recording is not None:
            recording.add_stall(record, stall.started_perf, RUNTIME_TRACK)
        self._evidence.observe_stall(record, stall.started_perf)
        if stall.duration_ms >= _STALL_WARNING_MS:
            self._warn_stall(stall)

    def _warn_stall(self, stall: StallRecord) -> None:
        now = perf_counter()
        with self._stall_lock:
            last = self._last_stall_warning
            if last is not None and now - last < _STALL_WARNING_INTERVAL_S:
                self._suppressed_stall_warnings += 1
                return
            suppressed = self._suppressed_stall_warnings
            self._suppressed_stall_warnings = 0
            self._last_stall_warning = now
        stack = stall.samples[0][1] if stall.samples else ()
        _LOGGER.warning(
            "Event Loop stalled for %d ms (gc_ms=%d loop_cpu_ms=%s samples=%d "
            "suppressed_warnings=%d); top frames: %s; innermost vBot frames: %s; "
            "busiest other thread: %s",
            round(stall.duration_ms),
            round(stall.gc_ms),
            _cpu_text(stall.loop_cpu_ms, stall.cpu_window_ms),
            sum(count for count, _stack in stall.samples),
            suppressed,
            " <- ".join(stack[:_STALL_WARNING_FRAMES]) or "-",
            _loop_project_frames(stack, stall.awaited_by),
            _busiest_thread(stall),
        )


def _project_frames(stack: tuple[str, ...]) -> str:
    # The innermost frames are usually asyncio or library code; the innermost
    # vBot frames name the code that owns the blocking call.
    frames = [frame for frame in stack if is_project_frame(frame)]
    return " <- ".join(frames[:_STALL_WARNING_PROJECT_FRAMES]) or "-"


def _loop_project_frames(stack: tuple[str, ...], awaited_by: tuple[str, ...]) -> str:
    # A Task that runs only library code (a client's own Task, a stream reader)
    # has no vBot frame on the stack; the vBot code awaiting it owns the work.
    frames = _project_frames(stack)
    if frames != "-":
        return frames
    awaiting = _project_frames(awaited_by)
    return frames if awaiting == "-" else f"- (awaited by: {awaiting})"


def _cpu_text(cpu_ms: float | None, window_ms: float | None) -> str:
    if cpu_ms is None or window_ms is None:
        return "-"
    return f"{round(cpu_ms)}/{round(window_ms)}"


def _busiest_thread(stall: StallRecord) -> str:
    if not stall.threads:
        return "-"
    thread = stall.threads[0]
    stack = thread.samples[0][1] if thread.samples else ()
    location = _project_frames(stack)
    if location == "-":
        location = " <- ".join(stack[:_STALL_WARNING_PROJECT_FRAMES]) or "-"
    return f"{thread.name} (cpu_ms={_cpu_text(thread.cpu_ms, stall.cpu_window_ms)}) at {location}"


def _validate_recording_request(label: str | None, max_seconds: int) -> None:
    if label is not None and (
        not isinstance(label, str) or not label.strip() or len(label) > MAX_LABEL_LENGTH
    ):
        raise ValueError(
            f"label must be a non-empty string of at most {MAX_LABEL_LENGTH} characters"
        )
    if (
        not isinstance(max_seconds, int)
        or isinstance(max_seconds, bool)
        or not 1 <= max_seconds <= MAX_RECORDING_SECONDS
    ):
        raise ValueError(f"max_seconds must be an integer from 1 to {MAX_RECORDING_SECONDS}")
