"""Thread-safe log-scale duration histograms, last-value gauges and counters.

Durations are milliseconds. Buckets grow by a fixed factor (about 10% relative
width) from ``MIN_BUCKET_MS`` to ``MAX_BUCKET_MS``, with one underflow and one
overflow bucket, so percentiles cost no per-observation storage. A registry
caps its distinct names per kind; callers decide how a rejected new name is
reported.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field

DROPPED_METRICS_GAUGE = "performance.dropped_metrics"
BUCKET_FACTOR = 1.1
MIN_BUCKET_MS = 0.01
MAX_BUCKET_MS = 3_600_000.0
_LOG_FACTOR = math.log(BUCKET_FACTOR)
BUCKET_COUNT = math.ceil(math.log(MAX_BUCKET_MS / MIN_BUCKET_MS) / _LOG_FACTOR)
UNDERFLOW_BUCKET = 0
OVERFLOW_BUCKET = BUCKET_COUNT + 1
# The source of everything beyond a metric's largest sources.
OTHER_SOURCE = "other"
_KEPT_SOURCES = 15
_PERCENTILES = (("p50_ms", 0.50), ("p90_ms", 0.90), ("p99_ms", 0.99))
_MIDPOINT_FACTOR = math.sqrt(BUCKET_FACTOR)


def parse_finite_float(value: str) -> float:
    """Reject non-JSON constants and overflowing exponents when reading diagnostics."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Performance measurements must be finite")
    return number


def bucket_index(ms: float) -> int:
    """Return the histogram bucket for one non-negative duration."""
    if ms < MIN_BUCKET_MS:
        return UNDERFLOW_BUCKET
    if ms >= MAX_BUCKET_MS:
        return OVERFLOW_BUCKET
    return min(int(math.log(ms / MIN_BUCKET_MS) / _LOG_FACTOR) + 1, BUCKET_COUNT)


def bucket_bounds(index: int) -> tuple[float, float]:
    """Return the ``[lower, upper)`` millisecond range covered by one bucket."""
    if index <= UNDERFLOW_BUCKET:
        return 0.0, MIN_BUCKET_MS
    if index >= OVERFLOW_BUCKET:
        return MAX_BUCKET_MS, math.inf
    lower = MIN_BUCKET_MS * BUCKET_FACTOR ** (index - 1)
    return lower, lower * BUCKET_FACTOR


@dataclass(slots=True)
class HistogramData:
    """Raw counts of one histogram; summaries are derived outside any lock."""

    count: int = 0
    total_ms: float = 0.0
    min_ms: float = math.inf
    max_ms: float = 0.0
    buckets: dict[int, int] = field(default_factory=dict)

    def add(self, ms: float, index: int) -> None:
        self.count += 1
        self.total_ms += ms
        if ms < self.min_ms:
            self.min_ms = ms
        if ms > self.max_ms:
            self.max_ms = ms
        self.buckets[index] = self.buckets.get(index, 0) + 1

    def merge(self, other: HistogramData) -> None:
        """Add every observation of ``other``, a histogram over the same buckets."""
        self.count += other.count
        self.total_ms += other.total_ms
        self.min_ms = min(self.min_ms, other.min_ms)
        self.max_ms = max(self.max_ms, other.max_ms)
        for index, bucket_count in other.buckets.items():
            self.buckets[index] = self.buckets.get(index, 0) + bucket_count

    def copy(self) -> HistogramData:
        return HistogramData(
            self.count, self.total_ms, self.min_ms, self.max_ms, dict(self.buckets)
        )

    def since(self, earlier: HistogramData) -> HistogramData:
        """Return the observations added after ``earlier``, an older copy of this histogram.

        Count, total and buckets are exact. An extreme is exact when the window
        moved it; otherwise its outermost window bucket bounds it (about 10%).
        """
        buckets = {
            index: added
            for index, bucket_count in self.buckets.items()
            if (added := bucket_count - earlier.buckets.get(index, 0)) > 0
        }
        window = HistogramData(
            count=self.count - earlier.count,
            total_ms=max(0.0, self.total_ms - earlier.total_ms),
            buckets=buckets,
        )
        if not buckets:
            return window
        lowest, _upper = bucket_bounds(min(buckets))
        _lower, highest = bucket_bounds(max(buckets))
        window.min_ms = self.min_ms if self.min_ms < earlier.min_ms else max(lowest, self.min_ms)
        window.max_ms = self.max_ms if self.max_ms > earlier.max_ms else min(highest, self.max_ms)
        return window

    def summary(self) -> dict[str, float | int]:
        """Return count, sum, extremes and bucket-estimated percentiles."""
        result: dict[str, float | int] = {
            "count": self.count,
            "sum_ms": _rounded(self.total_ms),
            "min_ms": _rounded(self.min_ms if self.count else 0.0),
            "max_ms": _rounded(self.max_ms),
        }
        ordered = sorted(self.buckets.items())
        for key, quantile in _PERCENTILES:
            result[key] = _rounded(self._percentile(ordered, quantile))
        return result

    def distribution(self) -> list[int]:
        """Return the occupied buckets as a flat ``[index, count, ...]`` list."""
        return [value for item in sorted(self.buckets.items()) for value in item]

    def _percentile(self, ordered: list[tuple[int, int]], quantile: float) -> float:
        if self.count == 0:
            return 0.0
        rank = max(1, math.ceil(quantile * self.count))
        seen = 0
        for index, bucket_count in ordered:
            seen += bucket_count
            if seen >= rank:
                return self._estimate(index)
        return self.max_ms

    def _estimate(self, index: int) -> float:
        if index <= UNDERFLOW_BUCKET:
            return self.min_ms
        if index >= OVERFLOW_BUCKET:
            return self.max_ms
        lower, _upper = bucket_bounds(index)
        return min(max(lower * _MIDPOINT_FACTOR, self.min_ms), self.max_ms)


def _rounded(value: float) -> float:
    return round(value, 3)


class SourceTotals:
    """Which source a metric's time came from, counted until the next window.

    A source is a code-defined or configured name behind one observation, such
    as the function that read a database or the Model that answered. It gets a
    count, a sum and a maximum instead of a histogram, so many sources stay
    cheap. Beyond the caps an observation counts under ``OTHER_SOURCE``.
    """

    def __init__(self, *, max_metrics: int = 100, max_sources: int = 200) -> None:
        self._max_metrics = max_metrics
        self._max_sources = max_sources
        self._lock = threading.Lock()
        self._totals: dict[str, dict[str, list[float]]] = {}

    def add(
        self, metric: str, source: str, ms: float, *, count: int = 1, max_ms: float | None = None
    ) -> None:
        """Add ``count`` observations of together ``ms`` milliseconds."""
        longest = ms if max_ms is None else max_ms
        if not (0.0 <= ms < math.inf and 0.0 <= longest < math.inf):
            ms = longest = 0.0
        with self._lock:
            sources = self._totals.get(metric)
            if sources is None:
                if len(self._totals) >= self._max_metrics:
                    return
                sources = self._totals[metric] = {}
            total = sources.get(source)
            if total is None:
                if len(sources) >= self._max_sources:
                    source = OTHER_SOURCE
                total = sources.setdefault(source, [0, 0.0, 0.0])
            total[0] += count
            total[1] += ms
            if longest > total[2]:
                total[2] = longest

    def current(self) -> dict[str, dict[str, dict[str, float]]]:
        """Return the totals so far, each metric's largest sources by time."""
        with self._lock:
            copies = {
                metric: {source: total.copy() for source, total in sources.items()}
                for metric, sources in self._totals.items()
            }
        return _largest_sources(copies)

    def take(self) -> dict[str, dict[str, dict[str, float]]]:
        """Return the totals and start the next window empty."""
        with self._lock:
            taken, self._totals = self._totals, {}
        return _largest_sources(taken)


def _largest_sources(
    totals: dict[str, dict[str, list[float]]],
) -> dict[str, dict[str, dict[str, float]]]:
    result: dict[str, dict[str, dict[str, float]]] = {}
    for metric in sorted(totals):
        sources = totals[metric]
        rest = sources.pop(OTHER_SOURCE, None) or [0, 0.0, 0.0]
        ordered = sorted(sources.items(), key=lambda item: (-item[1][1], item[0]))
        for _source, (count, total_ms, max_ms) in ordered[_KEPT_SOURCES:]:
            rest = [rest[0] + count, rest[1] + total_ms, max(rest[2], max_ms)]
        rows = ordered[:_KEPT_SOURCES]
        if rest[0]:
            rows.append((OTHER_SOURCE, rest))
        result[metric] = {
            source: {
                "count": int(count),
                "sum_ms": _rounded(total_ms),
                "max_ms": _rounded(max_ms),
            }
            for source, (count, total_ms, max_ms) in rows
        }
    return result


class MetricRegistry:
    """Named histograms, gauges and counters guarded by one lock, with a distinct-name cap."""

    def __init__(self, *, max_names: int) -> None:
        self._max_names = max_names
        self._lock = threading.Lock()
        self._histograms: dict[str, HistogramData] = {}
        self._gauges: dict[str, float] = {}
        self._sampled: set[str] = set()
        self._window_only: dict[str, float] = {}
        # Highest value of each gauge since the last window boundary.
        self._peaks: dict[str, float] = {}
        self._counters: dict[str, int] = {}

    def observe(self, name: str, ms: float) -> bool:
        """Add one duration; return False when a new name exceeds the cap."""
        if not 0.0 <= ms < math.inf:
            # Negative (clock skew) and non-finite durations carry no usable timing.
            ms = 0.0
        index = bucket_index(ms)
        with self._lock:
            histogram = self._histograms.get(name)
            if histogram is None:
                if len(self._histograms) >= self._max_names:
                    return False
                histogram = self._histograms[name] = HistogramData()
            histogram.add(ms, index)
        return True

    def merge(self, name: str, data: HistogramData) -> bool:
        """Add a histogram measured elsewhere; return False when a new name exceeds the cap."""
        with self._lock:
            histogram = self._histograms.get(name)
            if histogram is None:
                if len(self._histograms) >= self._max_names:
                    return False
                histogram = self._histograms[name] = HistogramData()
            histogram.merge(data)
        return True

    def _accepts_gauge(self, name: str) -> bool:
        # The loss indicator has its own slot, even if a counter or histogram
        # hit its cap before the last ordinary gauge arrived.
        if name in self._gauges or name == DROPPED_METRICS_GAUGE:
            return True
        ordinary = len(self._gauges) - int(DROPPED_METRICS_GAUGE in self._gauges)
        return ordinary < self._max_names

    def set_gauge(self, name: str, value: float) -> bool:
        """Store the latest gauge value; return False when a new name exceeds the cap."""
        with self._lock:
            if not self._accepts_gauge(name):
                return False
            self._gauges[name] = value
            peak = self._peaks.get(name)
            if peak is None or value > peak:
                self._peaks[name] = value
        return True

    def replace_sample(self, values: dict[str, float], phase: str | None) -> bool:
        """Publish one coherent process-tree sample, dropping unavailable readings.

        Unlike levels, sampled peaks must never carry over to the next window.
        Keep the last complete reading in each workload phase for this window.
        """
        with self._lock:
            ordinary = len(self._gauges) - int(DROPPED_METRICS_GAUGE in self._gauges)
            for name in self._sampled:
                self._gauges.pop(name, None)
            if ordinary - len(self._sampled) + len(values) > self._max_names:
                self._sampled.clear()
                return False
            self._sampled = set(values)
            self._gauges.update(values)
            if phase is not None:
                self._window_only[phase] = values[phase]
            for name, value in values.items():
                self._peaks[name] = max(value, self._peaks.get(name, value))
        return True

    def take_window_gauges(self) -> tuple[dict[str, float], dict[str, float]]:
        """Sample the final values and peaks at the same window boundary.

        The next window starts from the current values, so a gauge that does
        not change still reports its level.
        """
        with self._lock:
            levels = {k: v for k, v in self._gauges.items() if k not in self._sampled}
            values = levels.copy()
            values.update((k, self._gauges[k]) for k in self._sampled if k in self._peaks)
            values.update(self._window_only)
            self._window_only.clear()
            peaks, self._peaks = self._peaks, levels
        return dict(sorted(values.items())), dict(sorted(peaks.items()))

    def window_gauges(self) -> tuple[dict[str, float], dict[str, float]]:
        """Return the open window's values and peaks without ending it."""
        with self._lock:
            values = {**self._gauges, **self._window_only}
            peaks = dict(self._peaks)
        return dict(sorted(values.items())), dict(sorted(peaks.items()))

    def raise_gauge(self, name: str, value: float) -> bool:
        """Keep the maximum value seen for one gauge name."""
        with self._lock:
            current = self._gauges.get(name)
            if current is None:
                if not self._accepts_gauge(name):
                    return False
                self._gauges[name] = value
            elif value > current:
                self._gauges[name] = value
        return True

    def add(self, name: str, amount: int) -> bool:
        """Add to one counter; return False when a new name exceeds the cap."""
        with self._lock:
            current = self._counters.get(name)
            if current is None:
                if len(self._counters) >= self._max_names:
                    return False
                current = 0
            self._counters[name] = current + amount
        return True

    def counters(self) -> dict[str, int]:
        """Return the counter totals sorted by name."""
        with self._lock:
            values = dict(self._counters)
        return {name: values[name] for name in sorted(values)}

    def histograms(self) -> dict[str, HistogramData]:
        """Return copies of every histogram, taken under the lock."""
        with self._lock:
            return {name: histogram.copy() for name, histogram in self._histograms.items()}

    def histogram_summaries(self) -> dict[str, dict[str, float | int]]:
        """Return per-name summaries sorted by name, computed outside the lock."""
        copies = self.histograms()
        return {name: copies[name].summary() for name in sorted(copies)}

    def gauges(self) -> dict[str, float]:
        """Return the current gauge values sorted by name."""
        with self._lock:
            values = dict(self._gauges)
        return {name: values[name] for name in sorted(values)}
