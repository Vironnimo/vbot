"""Window summaries of the process-wide measurements, kept on disk across restarts.

At the end of every window (10 minutes by default) and at shutdown, the
service appends one JSON line to the file of the window's UTC end date: what
the histograms and counters gained during the window, the gauges' last and
highest values, the window's stalls and slow Model requests, and the build
that ran. Earlier processes thus stay inspectable next to their log files.

The files are diagnostic artifacts like logs, not durable state: lines are
only appended, a line torn by a crash is skipped on read, and whole days are
pruned by age and total size.
"""

from __future__ import annotations

import heapq
import json
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from core.performance._metrics import HistogramData, parse_finite_float
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.timestamps import parse_timestamp

_LOGGER = get_logger("performance")
_RETENTION_ERRORS = LoggedConditions()

HISTORY_DIRECTORY = "history"
REASON_INTERVAL = "interval"
REASON_SHUTDOWN = "shutdown"
# Never stored: the window still being measured.
REASON_OPEN = "open"
MAX_WINDOW_STALLS = 20
_FILE_SUFFIX = ".jsonl"
_STALL_SAMPLES = 3
_STALL_THREAD_SAMPLES = 1
# The key of a stored metric's buckets; history readers do not receive it.
DISTRIBUTION = "buckets"
_FILTERED_SECTIONS = ("metrics", "sources", "counters", "gauges", "gauges_max")


@dataclass(frozen=True, slots=True)
class WindowStart:
    """The cumulative measurements a window's changes are counted from."""

    started_at: datetime
    histograms: Mapping[str, HistogramData]
    counters: Mapping[str, int]


def window_record(
    start: WindowStart,
    *,
    ended_at: datetime,
    reason: str,
    process_started_at: datetime,
    histograms: Mapping[str, HistogramData],
    counters: Mapping[str, int],
    gauges: Mapping[str, float],
    gauges_max: Mapping[str, float],
    stalls: Sequence[Mapping[str, Any]],
    stalls_dropped: int,
    slow_requests: Sequence[Mapping[str, Any]],
    slow_requests_dropped: int,
    sources: Mapping[str, Mapping[str, Any]] | None = None,
    build: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one window line: the changes since ``start``, stalls and slow requests."""
    metrics: dict[str, dict[str, Any]] = {}
    for name in sorted(histograms):
        current = histograms[name]
        earlier = start.histograms.get(name)
        # A smaller count means the measurements were reset (tests only).
        if earlier is None or current.count < earlier.count:
            window = current
        else:
            window = current.since(earlier)
        if window.count > 0:
            # Percentiles of several windows can only be combined from buckets.
            metrics[name] = {**window.summary(), DISTRIBUTION: window.distribution()}
    counter_changes: dict[str, int] = {}
    for name in sorted(counters):
        value = counters[name]
        earlier_value = start.counters.get(name, 0)
        change = value if value < earlier_value else value - earlier_value
        if change:
            counter_changes[name] = change
    return {
        **_bounds(start.started_at, ended_at),
        "reason": reason,
        "process_started_at": process_started_at.isoformat(),
        "build": None if build is None else dict(build),
        "metrics": metrics,
        "sources": dict(sources or {}),
        "counters": counter_changes,
        "gauges": dict(gauges),
        "gauges_max": dict(gauges_max),
        "stalls": [_compact_stall(stall) for stall in stalls],
        "stalls_dropped": stalls_dropped,
        "slow_requests": list(slow_requests),
        "slow_requests_dropped": slow_requests_dropped,
    }


def _bounds(started_at: datetime, ended_at: datetime) -> dict[str, str]:
    # A backwards clock jump cannot establish an elapsed interval. Keep the
    # opening reading but index all observations at the recorded close.
    bounds = {"started_at": min(started_at, ended_at).isoformat(), "ended_at": ended_at.isoformat()}
    if started_at > ended_at:
        bounds["clock_reversed_from"] = started_at.isoformat()
    return bounds


def append_window(
    directory: Path, record: Mapping[str, Any], *, retention_days: int, max_bytes: int
) -> None:
    """Append one window line to its day file, then prune old and excess days."""
    day = parse_timestamp(record["ended_at"]).date()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{day.isoformat()}{_FILE_SUFFIX}"
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False, sort_keys=True) + "\n"
    encoded = line.encode("utf-8")
    with path.open("a+b") as handle:
        end = handle.tell()
        start = max(0, end - len(encoded) - 1)
        handle.seek(start)
        tail = handle.read(end - start)
        # Give a first record the same boundary as every later LF-delimited one.
        bounded_tail = tail if start else b"\n" + tail
        if bounded_tail.endswith(b"\n" + encoded[:-1]):
            # The complete JSON landed, but its LF did not.
            handle.write(b"\n")
        elif not bounded_tail.endswith(b"\n" + encoded):
            # Leave a genuinely torn record on its own line and start fresh.
            separator = b"\n" if tail and not tail.endswith(b"\n") else b""
            handle.write(separator + encoded)
    prune_history(directory, today=day, retention_days=retention_days, max_bytes=max_bytes)


def prune_history(directory: Path, *, today: date, retention_days: int, max_bytes: int) -> None:
    """Delete day files older than ``retention_days`` or beyond ``max_bytes`` in total.

    Reserve the current day's space first, even after a clock correction.
    """
    total = 0
    try:
        files = _day_files(directory)
    except OSError:
        # The window is already written. Retry retention on the next append.
        if _RETENTION_ERRORS.started(directory):
            _LOGGER.warning("Could not list performance history for retention")
        return
    if _RETENTION_ERRORS.ended(directory):
        _LOGGER.info("Performance history listing for retention recovered")
    # Keep the remaining days in newest-first order.
    files.sort(key=lambda item: item[0] != today)
    for day, path in files:
        try:
            total += path.stat().st_size
        except OSError:
            continue
        if day == today or ((today - day).days < retention_days and total <= max_bytes):
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.warning("Could not delete a pruned performance history file (day=%s)", day)


def read_history(
    directory: Path,
    *,
    since: datetime | None,
    until: datetime | None,
    limit: int,
    names: Collection[str] | None,
) -> dict[str, Any]:
    """Return the newest ``limit`` windows that overlap ``since``..``until``, oldest first.

    With ``names``, each window keeps only those metrics, sources, counters and
    gauges.
    """
    windows: list[dict[str, Any]] = []
    since_day = None if since is None else since.astimezone(UTC).date()
    incomplete_days: set[str] = set()
    try:
        days = _day_files(directory)
    except OSError:
        return {"windows": [], "complete": False, "incomplete_days": []}
    for day, path in days:
        if since_day is not None and day < since_day:
            break
        try:
            lines = path.read_bytes().split(b"\n")
        except OSError:
            incomplete_days.add(day.isoformat())
            _LOGGER.warning("Skipped an unreadable performance history file (day=%s)", day)
            continue
        # A clock correction can append an earlier window to the same UTC
        # day. Keep only the newest closes, breaking ties by append order.
        remaining = limit - len(windows)
        newest: list[tuple[datetime, int, dict[str, Any]]] = []
        for position, line in enumerate(lines):
            window = _parse_window(line)
            if window is None:
                if line.strip():
                    incomplete_days.add(day.isoformat())
                continue
            started_at, ended_at, record = window
            if since is not None and ended_at < since:
                continue
            if until is not None and started_at > until:
                continue
            record = _filtered(record, names)
            _drop_distributions(record)
            candidate = (ended_at, position, record)
            if len(newest) < remaining:
                heapq.heappush(newest, candidate)
            else:
                heapq.heappushpop(newest, candidate)
        windows.extend(record for _, _, record in sorted(newest, reverse=True))
        if len(windows) >= limit:
            break
    return {
        "windows": windows[::-1],
        "complete": not incomplete_days,
        "incomplete_days": sorted(incomplete_days),
    }


def stored_windows(
    directory: Path, *, since: datetime | None = None
) -> Iterator[dict[str, Any] | None]:
    """Yield the whole windows that end after ``since`` one by one, oldest first.

    A record or day that cannot be read yields ``None``. Only one day's lines
    and one window are in memory at a time.
    """
    since_day = None if since is None else since.astimezone(UTC).date()
    try:
        days = _day_files(directory)
    except OSError:
        yield None
        return
    for day, path in reversed(days):
        if since_day is not None and day < since_day:
            continue
        try:
            lines = path.read_bytes().split(b"\n")
        except OSError:
            yield None
            continue
        for line in lines:
            if not line.strip():
                continue
            window = _parse_window(line)
            if window is None:
                yield None
            elif since is None or window[1] > since:
                yield window[2]


def _drop_distributions(window: dict[str, Any]) -> None:
    for metric in window["metrics"].values():
        if isinstance(metric, dict):
            metric.pop(DISTRIBUTION, None)


def _day_files(directory: Path) -> list[tuple[date, Path]]:
    """Return the day files of ``directory``, newest day first."""
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return []
    files: list[tuple[date, Path]] = []
    for path in paths:
        try:
            day = date.fromisoformat(path.name.removesuffix(_FILE_SUFFIX))
        except ValueError:
            continue
        # fromisoformat also accepts compact dates and ISO week dates that
        # the History writer never creates. Leave those files alone.
        if path.name == f"{day.isoformat()}{_FILE_SUFFIX}":
            files.append((day, path))
    files.sort(reverse=True)
    return files


def _parse_window(line: bytes) -> tuple[datetime, datetime, dict[str, Any]] | None:
    try:
        record = json.loads(
            line.decode("utf-8"), parse_float=parse_finite_float, parse_constant=parse_finite_float
        )
        started_at = parse_timestamp(record["started_at"])
        ended_at = parse_timestamp(record["ended_at"])
    except ValueError, TypeError, KeyError, RecursionError:
        return None
    if started_at > ended_at:
        record.update(_bounds(started_at, ended_at))
        started_at = ended_at
    return started_at, ended_at, record


def _filtered(record: dict[str, Any], names: Collection[str] | None) -> dict[str, Any]:
    if names is None:
        return record
    for section in _FILTERED_SECTIONS:
        values = record.get(section)
        if isinstance(values, dict):
            record[section] = {name: value for name, value in values.items() if name in names}
    return record


def _compact_stall(stall: Mapping[str, Any]) -> dict[str, Any]:
    compact = dict(stall)
    samples = compact.get("samples")
    if isinstance(samples, list):
        compact["samples"] = samples[:_STALL_SAMPLES]
    threads = compact.get("threads")
    if isinstance(threads, list):
        compact["threads"] = [
            {**thread, "samples": thread.get("samples", [])[:_STALL_THREAD_SAMPLES]}
            for thread in threads
            if isinstance(thread, dict)
        ]
    return compact
