"""What stands out in a period of stored windows, compared with an earlier one.

The report ranks what the windows already hold; it measures nothing itself.
Windows are added one at a time, so a period of any length needs the memory of
one window. Rates use the measured time, not the calendar: a server that was
off half the day has half the calls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from statistics import median
from typing import Any

from core.performance._history import DISTRIBUTION
from core.performance._metrics import OTHER_SOURCE, HistogramData, bucket_index
from core.performance._monitor import thread_group
from core.utils.timestamps import parse_timestamp

MAX_REPORT_ROWS = 20
_ROW_SOURCES = 5
_STARTUP_SECONDS = 60
# Calls per second over a whole window that no user causes by hand.
_STORM_RATES = (("rpc.", 5.0), ("events.resource_changed.", 1.0))
_STORM_WINDOW_SECONDS = 60
_RAM_JUMP_MB = 500
_IDLE_GROWTH_MB = 200
_IDLE_WINDOWS = 6
_QUEUE_MIN_MS = 1000
# A mean moves by chance between small groups of calls.
_CHANGE_MIN_COUNT = 20
_CHANGE_FACTOR = 1.5
_CHANGE_MIN_MS = 1000
# These last as long as a Model, a Tool or the user takes, not as vBot does.
_OUTSIDE_WORK = frozenset({"chat.run", "chat.tool_round", "chat.compaction"})
_WAITS = (
    "webui.session_open",
    "webui.first_answer",
    "webui.rpc",
    "webui.long_animation_frame",
    "webui.long_task",
)
# Stored frames name their file relative to the source tree that ran.
_SOURCE_FOLDERS = ("core/", "server/", "cli/", "resources/")
_FIRST_OUTPUT = "provider.first_output"
# The part of that wait in which the Model already worked, where its Provider shows it.
_HIDDEN_WORK = "provider.hidden_work"
_THREAD_CPU = "process.cpu"
SLOW_REQUEST_PHASES = ("prepare_ms", "retry_ms", "send_ms", "reply_ms", "start_ms", "output_ms")
_MEMORY_GROUPS = ("server", "embedding", "mcp", "shell", "other")

CAUSE_STARTUP = "startup"
CAUSE_GC = "garbage_collection"
CAUSE_THREAD = "other_thread"
CAUSE_LOOP = "loop_code"
CAUSE_WAITING = "waiting"
CAUSE_UNKNOWN = "unknown"


@dataclass(slots=True)
class _StallGroup:
    count: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0
    longest_at: str = ""
    last_at: str = ""


@dataclass(slots=True)
class _Storm:
    count: int = 0
    total_ms: float = 0.0
    peak_per_second: float = 0.0
    windows: int = 0
    first_at: str = ""
    last_at: str = ""


@dataclass(slots=True)
class Period:
    """The combined measurements of some windows, added oldest first."""

    windows: int = 0
    seconds: float = 0.0
    first_at: str = ""
    last_at: str = ""
    builds: dict[tuple[str, ...], tuple[dict[str, Any], float]] = field(default_factory=dict)
    _processes: set[str] = field(default_factory=set)
    _metrics: dict[str, HistogramData] = field(default_factory=dict)
    _approximate: set[str] = field(default_factory=set)
    _sources: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    _peaks: dict[str, float] = field(default_factory=dict)
    _stalls: dict[tuple[str, str, str], _StallGroup] = field(default_factory=dict)
    _stalls_dropped: int = 0
    _storms: dict[str, _Storm] = field(default_factory=dict)
    _memory_peaks: dict[str, dict[str, Any]] = field(default_factory=dict)
    _memory_jumps: list[dict[str, Any]] = field(default_factory=list)
    _memory_levels: tuple[str, dict[str, float]] = ("", {})
    _idle: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    # None until a window counts them; older vBot versions did not.
    _slow_requests: int | None = None
    _slow_phases: dict[str, float] = field(default_factory=dict)
    _slowest_requests: list[dict[str, Any]] = field(default_factory=list)

    def add(self, window: Mapping[str, Any]) -> None:
        """Add one window record; raise for a record this module cannot read."""
        started, ended = window["started_at"], window["ended_at"]
        seconds = (parse_timestamp(ended) - parse_timestamp(started)).total_seconds()
        process = window["process_started_at"]
        self.windows += 1
        self.seconds += seconds
        self.first_at = self.first_at or started
        self.last_at = ended
        self._processes.add(process)
        build = window.get("build")
        if build:
            key = build_key(build)
            self.builds[key] = (build, self.builds.get(key, (build, 0.0))[1] + seconds)
        for name, values in window["metrics"].items():
            self._add_metric(name, values)
        for metric, sources in window.get("sources", {}).items():
            totals = self._sources.setdefault(metric, {})
            for source, values in sources.items():
                total = totals.setdefault(source, [0, 0.0, 0.0])
                total[0] += values["count"]
                total[1] += values["sum_ms"]
                total[2] = max(total[2], values["max_ms"])
        for stall in window["stalls"]:
            self._add_stall(stall, process)
        self._stalls_dropped += window["stalls_dropped"]
        self._add_slow_requests(window)
        if seconds >= _STORM_WINDOW_SECONDS:
            self._add_storms(window, seconds)
        self._add_memory(window, process)

    def _add_metric(self, name: str, values: Mapping[str, Any]) -> None:
        flat = values.get(DISTRIBUTION)
        if flat:
            buckets = dict(zip(flat[::2], flat[1::2], strict=True))
        else:
            self._approximate.add(name)
            buckets = _buckets_from_summary(values)
        data = HistogramData(
            values["count"], values["sum_ms"], values["min_ms"], values["max_ms"], buckets
        )
        total = self._metrics.get(name)
        if total is None:
            self._metrics[name] = data
        else:
            total.merge(data)

    def _add_stall(self, stall: Mapping[str, Any], process: str) -> None:
        group = self._stalls.setdefault(_stall_cause(stall, process), _StallGroup())
        duration = stall["duration_ms"]
        group.count += 1
        group.total_ms += duration
        group.last_at = stall["started_at"]
        if duration > group.max_ms:
            group.max_ms, group.longest_at = duration, stall["started_at"]

    def _add_slow_requests(self, window: Mapping[str, Any]) -> None:
        if "slow_requests" not in window:
            return
        requests = window["slow_requests"]
        self._slow_requests = (
            (self._slow_requests or 0) + len(requests) + window["slow_requests_dropped"]
        )
        for request in requests:
            for name in SLOW_REQUEST_PHASES:
                self._slow_phases[name] = self._slow_phases.get(name, 0.0) + (
                    request.get(name) or 0.0
                )
        self._slowest_requests.extend(requests)
        self._slowest_requests.sort(key=lambda request: -request["waited_ms"])
        del self._slowest_requests[MAX_REPORT_ROWS:]

    def _add_storms(self, window: Mapping[str, Any], seconds: float) -> None:
        for prefix, limit in _STORM_RATES:
            section = window["metrics" if prefix == "rpc." else "counters"]
            for name, values in section.items():
                if not name.startswith(prefix):
                    continue
                count = values if isinstance(values, int) else values["count"]
                rate = count / seconds
                if rate < limit:
                    continue
                storm = self._storms.setdefault(name, _Storm(first_at=window["started_at"]))
                storm.count += count
                storm.windows += 1
                storm.last_at = window["ended_at"]
                storm.peak_per_second = max(storm.peak_per_second, rate)
                if not isinstance(values, int):
                    storm.total_ms += values["sum_ms"]

    def _add_memory(self, window: Mapping[str, Any], process: str) -> None:
        gauges, peaks = window["gauges"], window["gauges_max"]
        for name, value in peaks.items():
            self._peaks[name] = max(value, self._peaks.get(name, value))
        for name in ("memory.total.uss_mb", "process.rss_mb"):
            if name in peaks and peaks[name] > self._memory_peaks.get(name, {"mb": -1.0})["mb"]:
                self._memory_peaks[name] = {
                    "mb": peaks[name],
                    "measure": name,
                    "at": window["ended_at"],
                    "runs": peaks.get("runs.active"),
                    "groups": {
                        group: peaks[f"memory.{group}.uss_mb"]
                        for group in _MEMORY_GROUPS
                        if f"memory.{group}.uss_mb" in peaks
                    },
                }
        earlier_process, levels = self._memory_levels
        # Windows from before private RAM was measured only know the RSS.
        for name in ("memory.server.uss_mb", "process.rss_mb"):
            if name in peaks and name in levels and earlier_process == process:
                if peaks[name] - levels[name] >= _RAM_JUMP_MB:
                    self._memory_jumps.append(
                        {
                            "at": window["ended_at"],
                            "from_mb": levels[name],
                            "to_mb": peaks[name],
                            "runs": peaks.get("runs.active"),
                        }
                    )
                break
        self._memory_levels = (process, dict(gauges))
        idle = gauges.get("memory.idle.uss_mb")
        if idle is not None:
            self._idle.setdefault(process, []).append((window["ended_at"], idle))

    def describe(self) -> dict[str, Any]:
        hours = self.seconds / 3600
        stalled = sum(group.total_ms for group in self._stalls.values())
        stalls = sum(group.count for group in self._stalls.values()) + self._stalls_dropped
        runs = self._metrics.get("chat.run")
        return {
            "started_at": self.first_at,
            "ended_at": self.last_at,
            "measured_hours": round(hours, 2),
            "server_processes": len(self._processes),
            "builds": [
                {**build, "hours": round(seconds / 3600, 2)}
                for build, seconds in sorted(self.builds.values(), key=lambda item: -item[1])
            ],
            "runs": runs.count if runs else 0,
            "stalls": stalls,
            # A window details its first stalls only; the others count without a duration.
            "stalls_without_detail": self._stalls_dropped,
            "stalled_ms": round(stalled, 1),
            "longest_stall_ms": max((g.max_ms for g in self._stalls.values()), default=0.0),
            "slow_requests": self._slow_requests,
            "memory_total_mb": self._peaks.get("memory.total.uss_mb"),
            "memory_rss_mb": self._peaks.get("process.rss_mb"),
        }

    def row(self, name: str, baseline: Period | None) -> dict[str, Any] | None:
        data = self._metrics.get(name)
        if data is None or not data.count:
            return None
        before = baseline._metrics.get(name) if baseline is not None else None
        return {
            "name": name,
            **data.summary(),
            "mean_ms": _mean(data),
            "approximate": name in self._approximate,
            "sources": self.sources(name)[:_ROW_SOURCES],
            # Less than the sum when older windows or clients named no source.
            "sourced_ms": round(sum(total[1] for total in self._sources.get(name, {}).values()), 3),
            "before": None
            if before is None or not before.count
            else {"count": before.count, "mean_ms": _mean(before), **_p99(before)},
        }

    def rows(
        self, baseline: Period | None, chosen: Callable[[str], bool], key: str = "sum_ms"
    ) -> list[dict[str, Any]]:
        names = [name for name in self._metrics if chosen(name)]
        rows = [row for name in names if (row := self.row(name, baseline)) is not None]
        return sorted(rows, key=lambda row: (-row[key], row["name"]))

    def sources(self, metric: str) -> list[dict[str, Any]]:
        rows = [
            {
                "source": source,
                "count": int(count),
                "sum_ms": round(total_ms, 1),
                "max_ms": max_ms,
                "mean_ms": round(total_ms / count, 3) if count else 0.0,
            }
            for source, (count, total_ms, max_ms) in self._sources.get(metric, {}).items()
        ]
        # The remainder is no source to look at, however large it is.
        return sorted(
            rows, key=lambda row: (row["source"] == OTHER_SOURCE, -row["sum_ms"], row["source"])
        )

    def models(self) -> list[dict[str, Any]]:
        """Each Model's wait for its first output and, when known, its hidden work in it."""
        hidden = {row["source"]: row["sum_ms"] for row in self.sources(_HIDDEN_WORK)}
        return [
            {
                **row,
                "hidden_mean_ms": round(hidden[row["source"]] / row["count"], 3)
                if row["source"] in hidden
                else None,
            }
            for row in self.sources(_FIRST_OUTPUT)
        ]

    def stalls(self) -> list[dict[str, Any]]:
        ordered = sorted(self._stalls.items(), key=lambda item: -item[1].total_ms)
        return [
            {
                "cause": cause,
                "thread": thread,
                "place": place,
                "count": group.count,
                "sum_ms": round(group.total_ms, 1),
                "max_ms": group.max_ms,
                "longest_at": group.longest_at,
                "last_at": group.last_at,
            }
            for (cause, thread, place), group in ordered[:MAX_REPORT_ROWS]
        ]

    def slow_requests(self) -> dict[str, Any]:
        return {
            "count": self._slow_requests or 0,
            # Where the detailed requests spent their wait, all together.
            "phases": {name: round(total, 1) for name, total in self._slow_phases.items()},
            "requests": self._slowest_requests,
        }

    def storms(self) -> list[dict[str, Any]]:
        ordered = sorted(self._storms.items(), key=lambda item: -item[1].count)
        return [
            {
                "name": name,
                "count": storm.count,
                "sum_ms": round(storm.total_ms, 1),
                "peak_per_second": round(storm.peak_per_second, 1),
                "windows": storm.windows,
                "first_at": storm.first_at,
                "last_at": storm.last_at,
            }
            for name, storm in ordered[:MAX_REPORT_ROWS]
        ]

    def queues(self, baseline: Period | None) -> list[dict[str, Any]]:
        rows = [
            {**row, "longest_queue": self._peaks.get(row["name"] + "ing")}
            for row in self.rows(baseline, _is_queue)
            if row["sum_ms"] >= _QUEUE_MIN_MS
        ]
        return rows[:MAX_REPORT_ROWS]

    def memory(self) -> dict[str, Any]:
        growth: list[dict[str, Any]] = []
        for process, readings in self._idle.items():
            if len(readings) < _IDLE_WINDOWS:
                continue
            first = median(value for _at, value in readings[:3])
            last = median(value for _at, value in readings[-3:])
            if last - first >= _IDLE_GROWTH_MB:
                growth.append(
                    {
                        "process_started_at": process,
                        "started_at": readings[0][0],
                        "ended_at": readings[-1][0],
                        "from_mb": first,
                        "to_mb": last,
                    }
                )
        growth.sort(key=lambda row: row["from_mb"] - row["to_mb"])
        jumps = sorted(self._memory_jumps, key=lambda row: row["from_mb"] - row["to_mb"])
        return {
            "peak": self._memory_peaks.get("memory.total.uss_mb")
            or self._memory_peaks.get("process.rss_mb"),
            "jumps": jumps[:MAX_REPORT_ROWS],
            "idle_growth": growth[:MAX_REPORT_ROWS],
        }


def build_report(period: Period, baseline: Period | None) -> dict[str, Any]:
    """Return the ranked findings of ``period``, each list with its largest entry first."""
    if baseline is not None and not baseline.windows:
        baseline = None
    operations = period.rows(baseline, _is_operation)
    frequent = operations[:MAX_REPORT_ROWS]
    named = {row["name"] for row in frequent}
    slowest = [
        row for row in sorted(operations, key=lambda r: -r["max_ms"]) if row["name"] not in named
    ]
    waits = [row for name in _WAITS if (row := period.row(name, baseline)) is not None]
    first_output = period.row(_FIRST_OUTPUT, baseline)
    compared = [*operations, *waits, *([first_output] if first_output else [])]
    return {
        "period": period.describe(),
        "baseline": None if baseline is None else baseline.describe(),
        "slower": _changes(compared, slower=True),
        "faster": _changes(compared, slower=False),
        "stalls": period.stalls(),
        "slow_requests": period.slow_requests(),
        "operations": frequent,
        "slowest": slowest[:MAX_REPORT_ROWS],
        "storms": period.storms(),
        "memory": period.memory(),
        "queues": period.queues(baseline),
        "waits": waits,
        "first_output": first_output,
        "models": period.models()[:MAX_REPORT_ROWS],
        "cpu": period.sources(_THREAD_CPU)[:MAX_REPORT_ROWS],
    }


def build_key(build: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(build.get(key) or "") for key in ("version", "revision"))


def matches_build(build: Mapping[str, Any] | None, name: str) -> bool:
    """Return whether ``name`` is the build's version or the start of its revision."""
    if not build:
        return False
    version, revision = build_key(build)
    wanted = name.strip().lower()
    return wanted.removeprefix("v") == version.lower().removeprefix("v") or (
        len(wanted) >= 7 and revision.lower().startswith(wanted)
    )


def _changes(rows: Iterable[Mapping[str, Any]], *, slower: bool) -> list[dict[str, Any]]:
    changes = []
    for row in rows:
        before = row["before"]
        if before is None or min(row["count"], before["count"]) < _CHANGE_MIN_COUNT:
            continue
        mean, earlier = row["mean_ms"], before["mean_ms"]
        low, high = (earlier, mean) if slower else (mean, earlier)
        difference = (high - low) * row["count"]
        if high >= low * _CHANGE_FACTOR and difference >= _CHANGE_MIN_MS:
            changes.append(
                {
                    "name": row["name"],
                    "count": row["count"],
                    "mean_ms": mean,
                    "before_mean_ms": earlier,
                    "difference_ms": round(difference, 1),
                }
            )
    changes.sort(key=lambda change: -change["difference_ms"])
    return changes[:MAX_REPORT_ROWS]


def _is_operation(name: str) -> bool:
    area, _, rest = name.partition(".")
    if area == "worker_pool":
        # Database pools repeat what `sqlite.*` measures closer to the query.
        return rest.endswith(".run") and not rest.startswith("db-")
    if area == "sqlite":
        return rest.endswith((".read", ".write"))
    return area in {"rpc", "chat", "gc"} and name not in _OUTSIDE_WORK


def _is_queue(name: str) -> bool:
    if name.startswith("worker_pool."):
        return name.endswith(".wait") and not name.startswith("worker_pool.db-")
    return name.startswith("sqlite.") and name.endswith((".writer_queue", ".write_wait"))


def _stall_cause(stall: Mapping[str, Any], process: str) -> tuple[str, str, str]:
    """Return why the Event Loop stood still: the cause, its thread and its vBot function."""
    started = parse_timestamp(stall["started_at"])
    if started - parse_timestamp(process) < timedelta(seconds=_STARTUP_SECONDS):
        return CAUSE_STARTUP, "", ""
    if stall["gc_ms"] >= stall["duration_ms"] / 2:
        # Collections start wherever the allocation count runs over, so the
        # function they interrupt says nothing.
        return CAUSE_GC, "", ""
    window, loop_cpu = stall.get("cpu_window_ms"), stall.get("loop_cpu_ms")
    place = _place(stall["samples"]) or _place([{"stack": stall.get("awaited_by") or []}])
    if not window or loop_cpu is None:
        return CAUSE_UNKNOWN, "", place
    if loop_cpu >= window / 2:
        return CAUSE_LOOP, "", place
    threads = stall.get("threads") or []
    if threads:
        return CAUSE_THREAD, thread_group(threads[0]["name"]), _place(threads[0]["samples"])
    return CAUSE_WAITING, "", place


def _place(samples: Iterable[Mapping[str, Any]]) -> str:
    """Return ``file function`` of the innermost vBot frame, without its line number.

    A shared helper only counts when no other vBot code called it.
    """
    helper = ""
    for sample in samples:
        for frame in sample["stack"]:
            location, _, function = frame.partition(" ")
            # The server's own entry point is below every Event Loop stack.
            if location.startswith(_SOURCE_FOLDERS) and not location.startswith("server/main.py:"):
                place = f"{location.rpartition(':')[0]} {function}"
                if not location.startswith("core/utils/"):
                    return place
                helper = helper or place
    return helper


def _buckets_from_summary(values: Mapping[str, Any]) -> dict[int, int]:
    """Place a window's observations at its percentiles, for windows without buckets."""
    count = values["count"]
    buckets: dict[int, int] = {}
    placed = 0
    # Only one observation is known to have lasted the maximum.
    ranks = (("p50_ms", round(count * 0.5)), ("p90_ms", round(count * 0.9)))
    for key, upto in (*ranks, ("p99_ms", count - 1), ("max_ms", count)):
        if upto > placed:
            index = bucket_index(values[key])
            buckets[index] = buckets.get(index, 0) + upto - placed
            placed = upto
    return buckets


def _mean(data: HistogramData) -> float:
    return round(data.total_ms / data.count, 3)


def _p99(data: HistogramData) -> dict[str, float]:
    return {"p99_ms": data.summary()["p99_ms"]}
