"""Performance measurement RPC commands for the vBot CLI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from cli._pagination import list_result, paging_requested
from cli._recovery import format_command, target_options
from cli.formatting import bool_text as _bool_text
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.formatting import value_text as _value_text
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.performance import HISTORY_RETENTION_DAYS, MAX_HISTORY_WINDOWS, RETAINED_RECORDINGS

PERFETTO_URL = "https://ui.perfetto.dev"
_TOP_METRICS = 10
_SUMMARY_METRICS = 5
_RECENT_STALLS = 5
_STALL_FRAMES = 3
_STALL_THREADS = 2
_MEMORY_GROUPS = ("total", "server", "embedding", "mcp", "shell", "other")
# The phases of a slow Model request in their order; together they are its wait.
_SLOW_PHASES = {
    "prepare_ms": "preparing",
    "retry_ms": "earlier attempts",
    "send_ms": "sending",
    "reply_ms": "until the Provider's first reply",
    "start_ms": "from then until the Model started",
    "output_ms": "from then to the first output",
}
_KEY_GAUGES = (
    "event_loop.utilization",
    "process.cpu_percent",
    "process.rss_mb",
    "process.python_threads",
    "asyncio.tasks",
    "runs.active",
    "runs.queued",
    "performance.dropped_metrics",
)
_HISTORY_NAMES = (
    "process.rss_mb",
    "process.cpu_percent",
    "runs.active",
    "event_loop.lag",
    "gc.gen2",
    "memory.total.uss_mb",
    "memory.idle.uss_mb",
    "memory.active.uss_mb",
    "memory.samples",
    "memory.incomplete",
)


def performance_status(instance: ServerInstance) -> CommandResult:
    """Summarize the `performance.snapshot` RPC result."""

    payload = _rpc_call(instance, "performance.snapshot", {})
    if not payload.ok:
        return payload.to_command_result()
    metrics = payload.data.get("metrics")
    gauges = payload.data.get("gauges")
    stalls = payload.data.get("stalls")
    if (
        not isinstance(metrics, dict)
        or not isinstance(gauges, dict)
        or not isinstance(stalls, list)
    ):
        return CommandResult(
            ok=False, message="RPC result missing performance snapshot fields", instance=instance
        )
    lines = [
        f"started_at={_string_or_default(payload.data.get('started_at'), '-')} "
        f"uptime_seconds={_value_text(payload.data.get('uptime_seconds'))}",
        _recording_line(payload.data.get("recording")),
        *_recording_writes(payload.data, instance),
        *_allocation_status(payload.data.get("allocations"), instance),
        _gauge_line(gauges),
        *_memory_lines(gauges),
        *_metric_section("top metrics by p99", metrics, "p99_ms", _TOP_METRICS),
        *_metric_section("top metrics by total time", metrics, "sum_ms", _TOP_METRICS),
        *_counter_section(_mapping(payload.data.get("counters"))),
        *_stall_section(stalls, f"recent stalls (newest first, {len(stalls)} retained):"),
    ]
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=payload.data)


def performance_record_start(
    instance: ServerInstance, label: str | None, max_seconds: int
) -> CommandResult:
    """Start a recording via `performance.recording_start` RPC."""

    params: dict[str, Any] = {"max_seconds": max_seconds}
    if label is not None:
        params["label"] = label
    payload = _rpc_call(instance, "performance.recording_start", params)
    if not payload.ok:
        return payload.to_command_result()
    recording_id = _string_or_default(payload.data.get("recording_id"), "?")
    return CommandResult(
        ok=True,
        message=(
            f"recording started: id={recording_id} "
            f"label={inline_text(_string_or_default(payload.data.get('label'), '-'))} "
            f"max_seconds={_value_text(payload.data.get('max_seconds'))}\n"
            "stop it with: "
            + format_command(("vbot", "performance", "record", "stop", *target_options(instance)))
        ),
        data=payload.data,
        instance=instance,
    )


def performance_record_stop(instance: ServerInstance) -> CommandResult:
    """Stop the active recording via `performance.recording_stop` RPC."""

    payload = _rpc_call(instance, "performance.recording_stop", {})
    if not payload.ok:
        return payload.to_command_result()
    data = payload.data
    summary = _mapping(data.get("summary"))
    metrics = _mapping(summary.get("metrics"))
    stalls = _sequence(summary.get("stalls"))
    lines = [
        f"recording stopped: id={_string_or_default(data.get('recording_id'), '?')} "
        f"reason={_string_or_default(data.get('stopped_reason'), '-')} "
        f"duration_seconds={_value_text(data.get('duration_seconds'))} "
        f"events={_value_text(data.get('event_count'))} "
        f"truncated={_bool_text(data.get('truncated'))} "
        f"stalls={len(stalls)}",
        f"trace: {_string_or_default(data.get('trace_path'), '-')}",
        f"open the trace file at {PERFETTO_URL}",
        *_memory_peaks(summary),
        *_metric_section("top metrics by p99", metrics, "p99_ms", _SUMMARY_METRICS),
    ]
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=data)


def performance_recordings(instance: ServerInstance, limit: int) -> CommandResult:
    """List stored recordings via `performance.recording_list` RPC."""

    if not 1 <= limit <= 100:
        return CommandResult(False, "Use --limit between 1 and 100.", instance, refused=True)
    # The server prunes the catalog to RETAINED_RECORDINGS after each save.
    request_limit = max(limit, RETAINED_RECORDINGS) if paging_requested() else limit
    payload = _rpc_call(instance, "performance.recording_list", {"limit": request_limit})
    if not payload.ok:
        return payload.to_command_result()
    recordings = payload.data.get("recordings")
    if not isinstance(recordings, list):
        return CommandResult(
            ok=False, message="RPC result missing recordings list", instance=instance
        )
    return list_result(
        instance,
        recordings,
        lambda page: (
            "\n".join(["recordings:", *(_recording_row(entry) for entry in page)])
            if page
            else "no performance recordings stored"
        ),
        key="recordings",
    )


def performance_memory(instance: ServerInstance) -> CommandResult:
    """Read a fresh private RAM sample including local subprocesses."""
    payload = _rpc_call(instance, "performance.memory", {})
    if not payload.ok:
        return payload.to_command_result()
    data = payload.data
    gauges = _mapping(data.get("gauges"))
    lines = [
        f"taken_at={inline_text(data.get('taken_at'))} "
        f"runs.active={inline_text(gauges.get('runs.active'))} "
        f"runs.queued={inline_text(gauges.get('runs.queued'))}",
        *_memory_lines(gauges, with_counts=True),
    ]
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=data)


def _memory_lines(gauges: Mapping[str, Any], *, with_counts: bool = False) -> list[str]:
    if not with_counts and "memory.complete" not in gauges:
        return []
    complete = gauges.get("memory.complete")
    coverage = _bool_text(None if complete is None else complete == 1)
    title = f"private RAM (USS, MiB) complete={coverage}"
    if with_counts:
        return [
            title,
            *(
                f"- {group} uss_mb={inline_text(gauges.get(f'memory.{group}.uss_mb'))} "
                f"processes={inline_text(gauges.get(f'memory.{group}.processes'))}"
                for group in _MEMORY_GROUPS
            ),
        ]
    return [f"{title} {_memory_groups(gauges)}"]


def _memory_groups(gauges: Mapping[str, Any]) -> str:
    return " ".join(
        f"{group}={inline_text(gauges.get(f'memory.{group}.uss_mb'))}" for group in _MEMORY_GROUPS
    )


def _memory_peaks(summary: Mapping[str, Any]) -> list[str]:
    peaks = _mapping(summary.get("gauges_max"))
    counters = _mapping(summary.get("counters"))
    if "memory.samples" not in counters and "memory.total.uss_mb" not in peaks:
        return []
    return [
        f"independent private RAM peaks (USS, MiB) {_memory_groups(peaks)} "
        f"active={inline_text(peaks.get('memory.active.uss_mb'))} "
        f"idle={inline_text(peaks.get('memory.idle.uss_mb'))} "
        f"samples={inline_text(counters.get('memory.samples'))} "
        f"incomplete={inline_text(counters.get('memory.incomplete', 0))}"
    ]


def performance_allocations_start(instance: ServerInstance, max_seconds: int) -> CommandResult:
    """Start a bounded allocation sample on the target server."""
    payload = _rpc_call(instance, "performance.allocations_start", {"max_seconds": max_seconds})
    if not payload.ok:
        return payload.to_command_result()
    lines = _allocation_status(payload.data, instance)
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=payload.data)


def _allocation_status(status: object, instance: ServerInstance) -> list[str]:
    if not isinstance(status, dict):
        return []
    command = format_command(
        ("vbot", "performance", "allocations", "stop", *target_options(instance))
    )
    if status.get("state") == "ready":
        guidance = f"Retrieve the automatic report once with {command}"
    elif status.get("state") == "finishing":
        guidance = f"Sampling is finishing. Read the report with {command}"
    else:
        guidance = f"After reproducing the growth, stop sampling and read the report with {command}"
    return [
        f"Python allocation sampling {inline_text(status.get('state'))} "
        f"started_at={inline_text(status.get('started_at'))} "
        f"elapsed_seconds={inline_text(status.get('elapsed_seconds'))} "
        f"max_seconds={inline_text(status.get('max_seconds'))}",
        guidance,
    ]


def performance_allocations_stop(instance: ServerInstance) -> CommandResult:
    """Finish the sample and show growth indicators alongside process memory."""
    payload = _rpc_call(instance, "performance.allocations_stop", {})
    if not payload.ok:
        return payload.to_command_result()
    data = payload.data
    lines = [
        f"Python allocation sampling stopped reason={inline_text(data.get('stopped_reason'))} "
        f"started_at={inline_text(data.get('started_at'))} "
        f"elapsed_seconds={inline_text(data.get('elapsed_seconds'))}",
    ]
    for phase in ("before", "after"):
        gauges = _mapping(_mapping(data.get(phase)).get("gauges"))
        lines.extend(f"{phase} {line}" for line in _memory_lines(gauges))
    lines.extend(
        (
            f"server RSS (bytes) before={inline_text(data.get('rss_before_bytes'))} "
            f"after={inline_text(data.get('rss_after_bytes'))} "
            f"sampled_peak={inline_text(data.get('rss_peak_bytes'))}",
            f"tracked objects before={inline_text(data.get('tracked_before'))} "
            f"after={inline_text(data.get('tracked_after'))}",
            f"samples={inline_text(data.get('samples'))} "
            f"growth_samples={inline_text(data.get('growth_samples'))} "
            f"truncated={_bool_text(data.get('truncated'))}",
        )
    )
    locations = _sequence(data.get("locations"))
    if locations:
        lines.append(
            "Code active during RSS growth. Samples can overlap. Bytes per line are unknown."
        )
    else:
        lines.append("No Python locations captured during RSS growth.")
    for row in locations:
        if isinstance(row, dict):
            lines.append(
                f"- {inline_text(row.get('file'))}:{inline_text(row.get('line'))} "
                f"{inline_text(row.get('function'))} samples={inline_text(row.get('samples'))} "
                f"observed_growth_bytes={inline_text(row.get('observed_growth_bytes'))}"
            )
    containers = _sequence(data.get("containers"))
    lines.append("Tracked containers (shallow sizes)" if containers else "No tracked containers.")
    for row in containers:
        if isinstance(row, dict):
            lines.append(
                f"- {inline_text(row.get('name'))} bytes={inline_text(row.get('bytes'))} "
                f"change_bytes={inline_text(row.get('change_bytes'))}"
            )
    lines.extend(_census_section("growth by tracked type", _sequence(data.get("growth"))))
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=data)


def performance_heap(instance: ServerInstance, top: int) -> CommandResult:
    """Summarize a garbage collector census via `performance.heap` RPC."""

    payload = _rpc_call(instance, "performance.heap", {"top": top})
    if not payload.ok:
        return payload.to_command_result()
    data = payload.data
    generations = [entry for entry in _sequence(data.get("generations")) if isinstance(entry, dict)]
    growth = _sequence(data.get("growth"))
    previous = data.get("previous_taken_at")
    lines = [
        f"heap census: taken_at={_string_or_default(data.get('taken_at'), '-')} "
        f"duration_ms={_value_text(data.get('duration_ms'))} "
        f"tracked={_value_text(data.get('tracked'))} frozen={_value_text(data.get('frozen'))}",
        "generations: "
        + (
            " | ".join(
                f"gen{index} objects={_value_text(entry.get('objects'))} "
                f"collections={_value_text(entry.get('collections'))}"
                for index, entry in enumerate(generations)
            )
            or "-"
        ),
        *_census_section("top types", _sequence(data.get("types"))),
        *_census_section("top modules", _sequence(data.get("modules"))),
    ]
    if previous is None:
        lines.append("growth: first census of this server process; run it again later to compare")
    else:
        lines.extend(
            _census_section(f"largest growth since {_string_or_default(previous, '-')}", growth)
        )
    return CommandResult(ok=True, message="\n".join(lines), instance=instance, data=data)


def performance_history(
    instance: ServerInstance, hours: int, at: str | None, metrics: Sequence[str]
) -> CommandResult:
    """Show stored window summaries via `performance.history` RPC.

    Without options it prints one health line per window of the last ``hours``;
    ``metrics`` prints those metrics per window instead, and ``at`` prints the
    full windows containing that time (local time unless it has an offset).
    """

    params: dict[str, Any] = {"limit": MAX_HISTORY_WINDOWS}
    if at is not None:
        try:
            moment = _parse_local_time(at)
        except ValueError as error:
            return CommandResult(
                ok=False,
                message=str(error),
                instance=instance,
                refused=True,
            )
        params["since"] = params["until"] = moment.isoformat()
    else:
        if not 1 <= hours <= HISTORY_RETENTION_DAYS * 24:
            return CommandResult(
                ok=False,
                message=f"--hours must be between 1 and {HISTORY_RETENTION_DAYS * 24}.",
                instance=instance,
                refused=True,
            )
        now = datetime.now(UTC)
        params["since"] = (now - timedelta(hours=hours)).isoformat()
        params["until"] = now.isoformat()
    if metrics or at is None:
        params["names"] = list(metrics or _HISTORY_NAMES)
    windows: list[dict[str, Any]] = []
    overlap = 0
    complete: bool | None = True
    incomplete_days: set[str] = set()
    while True:
        payload = _rpc_call(instance, "performance.history", params)
        if not payload.ok:
            return payload.to_command_result()
        if payload.data.get("complete") is False:
            complete = False
        elif complete and payload.data.get("complete") is not True:
            complete = None
        incomplete_days.update(
            inline_text(day)
            for day in _sequence(payload.data.get("incomplete_days"))
            if isinstance(day, str)
        )
        batch = payload.data.get("windows")
        if not isinstance(batch, list) or any(not isinstance(window, dict) for window in batch):
            return CommandResult(
                False, "The server returned an invalid performance history.", instance
            )
        if overlap:
            if batch[-overlap:] != windows[:overlap]:
                return CommandResult(
                    False,
                    "The performance history changed while reading older windows. Read it again.",
                    instance,
                )
            windows = batch[:-overlap] + windows
        else:
            windows = batch
        if len(batch) < MAX_HISTORY_WINDOWS:
            break
        # The RPC takes an inclusive upper bound on window start times. Keep its
        # overlapping boundary rows exactly once, including equal timestamps.
        first_start = batch[0].get("started_at")
        first_time = _local_datetime(first_start)
        if first_time is not None and first_time < datetime.fromisoformat(params["since"]):
            # The oldest window already straddles the inclusive lower bound.
            break
        if first_time is None or first_start == params.get("until"):
            return CommandResult(
                False, "The server could not advance to older performance windows.", instance
            )
        params["until"] = first_start
        overlap = sum(window.get("started_at") == first_start for window in batch)
    interval = payload.data.get("interval_seconds")
    days = sorted(incomplete_days)
    return list_result(
        instance,
        windows,
        lambda page: _format_history(page, interval, metrics, at, complete, days),
        project=lambda page: {
            "windows": page,
            "interval_seconds": interval,
            "complete": complete,
            "incomplete_days": days,
        },
    )


def _format_history(
    windows: list[Any],
    interval: object,
    metrics: Sequence[str],
    at: str | None,
    complete: bool | None,
    days: Sequence[str],
) -> str:
    lines = []
    if complete is None:
        lines.append("The server did not report whether performance history is complete.")
    elif not complete:
        missing = f" (UTC days: {', '.join(days)})" if days else ""
        lines.append(
            f"Incomplete performance history{missing}. "
            "The server could not read all files or skipped damaged records."
        )
    if not windows:
        return lines[0] if lines else "no performance history stored for this period"
    lines.append(
        f"performance history: {len(windows)} windows of "
        f"{_value_text(interval)} s, oldest first, "
        "window times in local time with UTC offsets"
    )
    previous_process: object = None
    for window in windows:
        process = window.get("process_started_at")
        if process != previous_process:
            lines.append(f"server started {_local_time(process)}")
            previous_process = process
        if metrics:
            lines.extend(_window_series(window, metrics))
        elif at is not None:
            lines.extend(_window_details(window))
        else:
            lines.append(_window_health(window))
    return "\n".join(lines)


def _window_health(window: Mapping[str, Any]) -> str:
    gauges_max = _mapping(window.get("gauges_max"))
    gauges = _mapping(window.get("gauges"))
    counters = _mapping(window.get("counters"))
    memory = ""
    if "memory.samples" in counters or "memory.total.uss_mb" in gauges_max:
        memory = (
            f"uss_mb_last={inline_text(gauges.get('memory.total.uss_mb'))} "
            f"uss_mb_max={inline_text(gauges_max.get('memory.total.uss_mb'))} "
            f"idle_uss_mb_last={inline_text(gauges.get('memory.idle.uss_mb'))} "
            f"active_uss_mb_max={inline_text(gauges_max.get('memory.active.uss_mb'))} "
            f"ram_samples={inline_text(counters.get('memory.samples'))} "
            f"incomplete={inline_text(counters.get('memory.incomplete', 0))} "
        )
    metrics = _mapping(window.get("metrics"))
    lag = _mapping(metrics.get("event_loop.lag"))
    gen2 = _mapping(metrics.get("gc.gen2"))
    stalls = len(_sequence(window.get("stalls")))
    dropped = window.get("stalls_dropped")
    if type(dropped) is int and dropped > 0:
        stalls += dropped
    return (
        f"- {_window_span(window)} "
        f"rss_mb_max={_value_text(gauges_max.get('process.rss_mb'))} "
        f"{memory}"
        f"cpu_percent_max={_value_text(gauges_max.get('process.cpu_percent'))} "
        f"runs_active_max={_value_text(gauges_max.get('runs.active'))} "
        f"lag_p99_ms={_value_text(lag.get('p99_ms'))} "
        f"gc_gen2={_value_text(gen2.get('count', 0))}x max_ms={_value_text(gen2.get('max_ms'))} "
        f"stalls={stalls}"
    )


def _window_series(window: Mapping[str, Any], names: Sequence[str]) -> list[str]:
    metrics = _mapping(window.get("metrics"))
    counters = _mapping(window.get("counters"))
    gauges = _mapping(window.get("gauges"))
    gauges_max = _mapping(window.get("gauges_max"))
    lines: list[str] = []
    for name in names:
        if isinstance(metrics.get(name), dict):
            row = _metric_row(name, metrics[name]).removeprefix("- ")
        elif name in counters:
            row = f"{name}=+{_value_text(counters[name])}"
        elif name in gauges or name in gauges_max:
            row = (
                f"{name} last={_value_text(gauges.get(name))} "
                f"max={_value_text(gauges_max.get(name))}"
            )
        else:
            row = f"{name} -"
        lines.append(f"- {_window_span(window)} {row}")
    return lines


def _window_details(window: Mapping[str, Any]) -> list[str]:
    metrics = _mapping(window.get("metrics"))
    gauges_max = _mapping(window.get("gauges_max"))
    stalls = _sequence(window.get("stalls"))
    dropped = window.get("stalls_dropped")
    extra = f", {dropped} more not stored" if isinstance(dropped, int) and dropped else ""
    slow = [row for row in _sequence(window.get("slow_requests")) if isinstance(row, dict)]
    return [
        f"window {_window_span(window)} reason={_string_or_default(window.get('reason'), '-')}",
        _gauge_line(gauges_max, "gauges max"),
        *_memory_lines(_mapping(window.get("gauges"))),
        *_memory_peaks(window),
        *_metric_section("top metrics by p99", metrics, "p99_ms", _TOP_METRICS),
        *_metric_section("top metrics by total time", metrics, "sum_ms", _TOP_METRICS),
        *_counter_section(_mapping(window.get("counters"))),
        *_stall_section(stalls, f"stalls (newest first, {len(stalls)} stored{extra}):"),
        *(["unusually slow Model requests:", *map(_slow_request_row, slow)] if slow else []),
    ]


def _window_span(window: Mapping[str, Any]) -> str:
    started = _local_datetime(window.get("started_at"))
    ended = _local_datetime(window.get("ended_at"))
    if started is None or ended is None:
        return "?"
    if "clock_reversed_from" in window:
        original = _local_time(window["clock_reversed_from"])
        return f"{_local_time(window.get('ended_at'))} (clock moved back from {original})"
    end_text = _window_time(ended)
    if started.date() == ended.date():
        end_text = end_text.split(" ", 1)[1]
    return f"{_window_time(started)} to {end_text}"


def _window_time(moment: datetime) -> str:
    precision = "auto" if moment.second or moment.microsecond else "minutes"
    return moment.isoformat(sep=" ", timespec=precision)


def _local_time(value: object) -> str:
    moment = _local_datetime(value)
    return "?" if moment is None else moment.isoformat(sep=" ")


def _local_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone()
    except ValueError:
        return None


def _parse_local_time(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError as error:
        raise ValueError(f"invalid --at time: {value} (expected e.g. 2026-09-28 16:40)") from error
    if moment.tzinfo is not None:
        return moment
    try:
        first = moment.astimezone()
        second = moment.replace(fold=1).astimezone()
        real_local_time = first.astimezone(UTC).astimezone(first.tzinfo).replace(tzinfo=None)
    except (OSError, OverflowError, ValueError) as error:
        raise ValueError(
            "This local --at time is outside the system's supported range. "
            "Supply an ISO timestamp with an explicit UTC offset."
        ) from error
    if real_local_time != moment:
        raise ValueError(
            f"--at {value} does not occur locally. Use a valid local time or an explicit offset."
        )
    if (
        first.utcoffset() != second.utcoffset()
        and first.replace(tzinfo=None) == moment
        and second.replace(tzinfo=None) == moment
    ):
        raise ValueError(
            f"--at time occurs twice locally. Use an explicit offset: "
            f"{first.isoformat(sep=' ')} or {second.isoformat(sep=' ')}."
        )
    return first


def _census_section(title: str, rows: Sequence[object]) -> list[str]:
    entries = [row for row in rows if isinstance(row, dict)]
    if not entries:
        return [f"{title}: -"]
    lines = [f"{title}:"]
    for row in entries:
        change = row.get("change")
        change_text = "" if not isinstance(change, int) else f" change={change:+d}"
        lines.append(
            f"- {inline_text(_string_or_default(row.get('name'), '?'))} "
            f"count={inline_text(row.get('count'))}{change_text}"
        )
    return lines


def _recording_writes(snapshot: Mapping[str, Any], instance: ServerInstance) -> list[str]:
    lines = []
    writes = _sequence(snapshot.get("recording_writes"))
    for row in writes:
        if not isinstance(row, dict):
            continue
        recording_id = inline_text(_string_or_default(row.get("recording_id"), "?"))
        if row.get("state") == "writing":
            lines.append(f"Saving recording {recording_id}")
        elif row.get("state") == "failed":
            lines.append(f"Saving recording {recording_id} failed.")
            if snapshot.get("recording") is None and len(writes) == 1:
                command = format_command(
                    ("vbot", "performance", "record", "stop", *target_options(instance))
                )
                lines.append(f"Retry saving before restarting the server with {command}")
            else:
                lines.append("Check status again after the current recording finishes.")
    return lines


def _recording_line(recording: object) -> str:
    if not isinstance(recording, dict):
        return "recording: none"
    return (
        f"recording: id={_string_or_default(recording.get('recording_id'), '?')} "
        f"label={inline_text(_string_or_default(recording.get('label'), '-'))} "
        f"elapsed_seconds={_value_text(recording.get('elapsed_seconds'))} "
        f"max_seconds={_value_text(recording.get('max_seconds'))} "
        f"events={_value_text(recording.get('event_count'))} "
        f"truncated={_bool_text(recording.get('truncated'))}"
    )


def _gauge_line(gauges: Mapping[str, Any], title: str = "gauges") -> str:
    fields = [f"{name}={_value_text(gauges[name])}" for name in _KEY_GAUGES if name in gauges]
    return f"{title}: " + (" ".join(fields) if fields else "-")


def _metric_section(title: str, metrics: Mapping[str, Any], key: str, limit: int) -> list[str]:
    rows = [
        (name, values)
        for name, values in metrics.items()
        if isinstance(values, dict) and isinstance(values.get(key), int | float)
    ]
    if not rows:
        return [f"{title}: -"]
    rows.sort(key=lambda row: (-row[1][key], row[0]))
    return [f"{title}:", *(_metric_row(name, values) for name, values in rows[:limit])]


def _counter_section(counters: Mapping[str, Any]) -> list[str]:
    rows = [(name, value) for name, value in counters.items() if isinstance(value, int)]
    if not rows:
        return ["top counters: -"]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return ["top counters:", *(f"- {name}={value}" for name, value in rows[:_TOP_METRICS])]


def _metric_row(name: str, values: Mapping[str, Any]) -> str:
    return (
        f"- {name} count={_value_text(values.get('count'))} "
        f"p50_ms={_value_text(values.get('p50_ms'))} p90_ms={_value_text(values.get('p90_ms'))} "
        f"p99_ms={_value_text(values.get('p99_ms'))} max_ms={_value_text(values.get('max_ms'))} "
        f"sum_ms={_value_text(values.get('sum_ms'))}"
    )


def _stall_section(stalls: Sequence[object], title: str) -> list[str]:
    if not stalls:
        return [f"{title.split(' (', 1)[0]}: none"]
    lines = [title]
    for stall in list(reversed(stalls))[:_RECENT_STALLS]:
        if not isinstance(stall, dict):
            lines.append("- invalid stall entry")
            continue
        samples = [sample for sample in stall.get("samples") or [] if isinstance(sample, dict)]
        window = stall.get("cpu_window_ms")
        lines.append(
            f"- started_at={_string_or_default(stall.get('started_at'), '-')} "
            f"duration_ms={_value_text(stall.get('duration_ms'))} "
            f"gc_ms={_value_text(stall.get('gc_ms'))} "
            f"loop_cpu_ms={_cpu_share(stall.get('loop_cpu_ms'), window)} "
            f"samples={sum(_count(sample) for sample in samples)}"
        )
        lines.extend(_common_stack(samples))
        awaited_by = [
            frame for frame in _sequence(stall.get("awaited_by")) if isinstance(frame, str)
        ]
        if awaited_by:
            lines.append("  awaited by")
            lines.extend(f"    {frame}" for frame in awaited_by[:_STALL_FRAMES])
        threads = [thread for thread in _sequence(stall.get("threads")) if isinstance(thread, dict)]
        for thread in threads[:_STALL_THREADS]:
            lines.append(
                f"  thread {_string_or_default(thread.get('name'), '?')} "
                f"cpu_ms={_cpu_share(thread.get('cpu_ms'), window)}"
            )
            lines.extend(
                _common_stack(
                    [
                        sample
                        for sample in _sequence(thread.get("samples"))
                        if isinstance(sample, dict)
                    ]
                )
            )
    return lines


def _common_stack(samples: Sequence[Mapping[str, Any]]) -> list[str]:
    if not samples:
        return []
    stack = _sequence(max(samples, key=_count).get("stack"))
    return [f"    {frame}" for frame in stack[:_STALL_FRAMES]]


def _cpu_share(cpu_ms: object, window_ms: object) -> str:
    if cpu_ms is None:
        return "-"
    return f"{_value_text(cpu_ms)}/{_value_text(window_ms)}"


def _recording_row(entry: object) -> str:
    if not isinstance(entry, dict):
        return "- invalid recording entry"
    return (
        f"- id={_string_or_default(entry.get('recording_id'), '?')} "
        f"started_at={_string_or_default(entry.get('started_at'), '-')} "
        f"duration_seconds={_value_text(entry.get('duration_seconds'))} "
        f"events={_value_text(entry.get('event_count'))} "
        f"truncated={_bool_text(entry.get('truncated'))} "
        f"reason={_string_or_default(entry.get('stopped_reason'), '-')} "
        f"label={inline_text(_string_or_default(entry.get('label'), '-'))}\n"
        f"  trace={_string_or_default(entry.get('trace_path'), '-')}"
    )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _sequence(value: object) -> Sequence[Any]:
    return value if isinstance(value, list) else []


def _count(sample: Mapping[str, Any]) -> int:
    count = sample.get("count")
    return count if isinstance(count, int) else 0


def _slow_request_row(request: Mapping[str, Any]) -> str:
    """One Model request's wait for its first output, split into its known phases."""
    waited = _duration(request.get("waited_ms"))
    if request.get("answered"):
        wait = f"{waited} to the first output"
    else:
        ended = "stopped" if request.get("cancelled") else "failed"
        wait = f"{ended} after {waited} without output"
    usual = request.get("usual_ms")
    known = f" (usually {_duration(usual)})" if usual is not None else ""
    phases = ", ".join(
        f"{label} {_duration(request[name])}"
        for name, label in _SLOW_PHASES.items()
        if request.get(name)
    )
    sizes = []
    if request.get("input_tokens") is not None:
        cached = _whole(request.get("cache_read_tokens") or 0)
        sizes.append(f"{_whole(request['input_tokens'])} input tokens, {cached} from cache")
    attempts = request.get("attempts")
    if isinstance(attempts, int) and attempts > 1:
        sizes.append(f"{attempts} attempts")
    lines = [
        f"- {_time(request.get('started_at'))} {inline_text(request.get('model'))}: {wait}{known}",
        f"  {'; '.join([phases, *sizes])}",
        f"  Run {inline_text(request.get('run_id'))}, Model step {request.get('iteration')}",
    ]
    if (total := request.get("provider_total_ms")) is not None:
        generating = request.get("provider_generating_ms")
        part = f", {_duration(generating)} of it generating" if generating is not None else ""
        lines.insert(2, f"  the Provider reports {_duration(total)} for the whole answer{part}")
    traces = [inline_text(trace) for trace in _sequence(request.get("trace_ids"))]
    if traces:
        lines[-1] += f", debug trace {', '.join(traces)}"
    return "\n".join(lines)


def _duration(value: object) -> str:
    if not isinstance(value, int | float):
        return "-"
    if value < 1000:
        return f"{_number(value)} ms"
    seconds = value / 1000
    if seconds < 120:
        return f"{_number(seconds)} s"
    return f"{_number(seconds / 60)} min" if seconds < 7200 else f"{_number(seconds / 3600)} h"


def _number(value: object) -> str:
    if not isinstance(value, int | float):
        return "-"
    if value >= 100:
        return str(round(value))
    return f"{value:.1f}" if value >= 1 or value == 0 else f"{value:.2g}"


def _whole(value: object) -> str:
    return str(round(value)) if isinstance(value, int | float) else "-"


def _time(value: object) -> str:
    moment = _local_datetime(value)
    if moment is None:
        return "?"
    # Rounded to whole seconds, which is how precisely a reader looks things up.
    moment = (moment + timedelta(milliseconds=500)).replace(microsecond=0)
    return moment.isoformat(sep=" ")
