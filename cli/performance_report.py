"""``vbot performance report`` and ``evidence``: the findings in words and units."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from cli._pagination import PAGE_CHARACTERS
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.performance_management import (
    _SLOW_PHASES,
    _census_section,
    _duration,
    _gauge_line,
    _mapping,
    _memory_lines,
    _number,
    _sequence,
    _slow_request_row,
    _stall_section,
    _time,
    _whole,
)
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.performance import HISTORY_RETENTION_DAYS

_SECTION_ROWS = 5
_SOURCES = 3
_TASKS = 10
_CAUSES = {
    "startup": "server start (first 60 seconds)",
    "garbage_collection": "garbage collection",
    "other_thread": "another thread was busy",
    "loop_code": "code on the Event Loop",
    "waiting": "waiting without using CPU",
    "unknown": "unknown cause",
}


def performance_report(instance: ServerInstance, hours: int, compare: str | None) -> CommandResult:
    """Show what stands out in the stored measurements via `performance.report`."""
    if not 1 <= hours <= HISTORY_RETENTION_DAYS * 24:
        return CommandResult(
            ok=False,
            message=f"--hours must be between 1 and {HISTORY_RETENTION_DAYS * 24}.",
            instance=instance,
            refused=True,
        )
    params: dict[str, Any] = {"hours": hours}
    if compare is not None:
        params["compare"] = compare
    payload = _rpc_call(instance, "performance.report", params)
    if not payload.ok:
        return payload.to_command_result()
    report = payload.data
    if not isinstance(report.get("period"), dict):
        return CommandResult(False, "The server returned an invalid report.", instance)
    message = ""
    # Long names can fill the page, so fewer rows each instead of a cut section.
    for rows in range(_SECTION_ROWS, 0, -1):
        message = "\n".join(_report_lines(report, rows, instance))
        if len(message) <= PAGE_CHARACTERS:
            break
    return CommandResult(ok=True, message=message, instance=instance, data=report)


def _report_lines(report: Mapping[str, Any], limit: int, instance: ServerInstance) -> list[str]:
    period, baseline = _mapping(report.get("period")), _mapping(report.get("baseline"))
    span = "1 hour" if report.get("hours") == 1 else f"{report.get('hours')} hours"
    if not period.get("measured_hours") and not period.get("stalls"):
        return [f"No performance measurements stored for the last {span}."]
    lines = [
        f"Performance report for the last {span}: {_coverage(period)}.",
    ]
    if baseline:
        name = report.get("compare")
        what = f"build {inline_text(name)}" if name else "the period before"
        lines.append(
            f"Compared with {what}, {_time(baseline.get('started_at'))} to "
            f"{_time(baseline.get('ended_at'))}: {_coverage(baseline)}."
        )
    else:
        lines.append("Note: No earlier measurements to compare with.")
    if report.get("complete") is not True:
        lines.append("Note: Some stored measurements could not be read and are missing here.")
    builds = [row for row in _sequence(period.get("builds")) if isinstance(row, dict)]
    if builds:
        lines.append("Builds: " + ", ".join(_build(row) for row in builds[:limit]))
    lines.extend(_overview(report, period, baseline))

    shortened = False

    def section(title: str, rows: object, render: Callable[[Mapping[str, Any]], str]) -> None:
        nonlocal shortened
        entries = [row for row in _sequence(rows) if isinstance(row, dict)]
        if entries:
            shortened = shortened or len(entries) > limit
            shown = entries[:limit]
            count = f" ({len(shown)} of {len(entries)})" if len(shown) < len(entries) else ""
            lines.extend(["", f"{title}{count}:", *(render(row) for row in shown)])

    memory = _mapping(report.get("memory"))
    section("Slower than before, by added time", report.get("slower"), _change)
    section("Faster than before, by saved time", report.get("faster"), _change)
    section("Event Loop stalls by cause, by total time", report.get("stalls"), _stall)
    slow = _mapping(report.get("slow_requests"))
    section(
        "Model requests with an unusually slow first output, longest first",
        slow.get("requests"),
        _slow_request_row,
    )
    section("Request storms, by calls", report.get("storms"), _storm)
    section("Operations by total time", report.get("operations"), _operation)
    section("Further operations by longest call", report.get("slowest"), _operation)
    section("Waits for a free worker or writer, by total time", report.get("queues"), _queue)
    section("What the WebUI measured", report.get("waits"), _operation)
    section("Time to the first readable output, by total time", report.get("models"), _model)
    section("CPU time by thread", report.get("cpu"), _cpu)
    peak = _mapping(memory.get("peak"))
    if peak:
        lines.extend(["", "RAM:", _memory_peak(peak)])
    section("RAM jumps within one 10-minute window", memory.get("jumps"), _jump)
    section("RAM growth while idle", memory.get("idle_growth"), _growth)
    evidence = [row for row in _sequence(report.get("evidence")) if isinstance(row, dict)]
    section("Saved diagnoses, newest first", evidence, _evidence_row)
    if shortened:
        lines.extend(["", "Note: --json shows up to 20 rows of every list."])
    following = _next_command(report, evidence, instance)
    if following:
        lines.append(f"Next: {following}")
    return lines


def _next_command(
    report: Mapping[str, Any], evidence: Sequence[Mapping[str, Any]], instance: ServerInstance
) -> str | None:
    """The closest look at the worst moment: a saved diagnosis, else the window of a stall."""
    if evidence:
        found = str(evidence[0].get("evidence_id"))
        return format_command(("vbot", "performance", "evidence", found, *target_options(instance)))
    stalls = [row for row in _sequence(report.get("stalls")) if isinstance(row, dict)]
    causes = [row for row in stalls if row.get("cause") != "startup"]
    if not causes:
        return None
    longest = max(causes, key=lambda row: row.get("max_ms") or 0)
    moment = str(longest.get("longest_at"))
    return format_command(
        ("vbot", "performance", "history", "--at", moment, *target_options(instance))
    )


def performance_evidence(instance: ServerInstance, evidence_id: str | None) -> CommandResult:
    """List the diagnoses the server saved by itself, or show one in full."""
    payload = _rpc_call(instance, "performance.evidence", {})
    if not payload.ok:
        return payload.to_command_result()
    rows = [row for row in _sequence(payload.data.get("evidence")) if isinstance(row, dict)]
    if evidence_id is None:
        lines = [f"Saved diagnoses: {len(rows)}, newest first", *map(_evidence_row, rows)]
        if not rows:
            lines = [
                "No saved diagnoses. The server saves one when its RAM grows by 500 MB within "
                "10 minutes or the Event Loop stalls for 2 seconds."
            ]
        return CommandResult(True, "\n".join(lines), instance, data=payload.data)
    if all(row.get("evidence_id") != evidence_id for row in rows):
        newest = ", ".join(str(row.get("evidence_id")) for row in rows[:_SECTION_ROWS])
        known = f"The newest are {newest}." if rows else "None are saved."
        return CommandResult(
            False, f"No saved diagnosis has id {inline_text(evidence_id)}. {known}", instance
        )
    payload = _rpc_call(instance, "performance.evidence", {"evidence_id": evidence_id})
    if not payload.ok:
        return payload.to_command_result()
    message = "\n".join(_evidence_lines(payload.data))
    return CommandResult(ok=True, message=message, instance=instance, data=payload.data)


def _evidence_lines(record: Mapping[str, Any]) -> list[str]:
    gauges = _mapping(record.get("gauges"))
    lines = [
        f"Diagnosis {_evidence_row(record).removeprefix('- ')}",
        f"Server started {_time(record.get('process_started_at'))}",
        _gauge_line(gauges),
        *_memory_lines(gauges),
    ]
    stall = record.get("stall")
    if isinstance(stall, dict):
        lines.extend(_stall_section([stall], "stall:"))
    tasks = [row for row in _sequence(record.get("tasks")) if isinstance(row, dict)]
    if tasks:
        lines.append("unfinished asyncio Tasks by function:")
        lines.extend(
            f"- {inline_text(row.get('name'))} count={inline_text(row.get('count'))}"
            for row in tasks[:_TASKS]
        )
    census = record.get("census")
    if not isinstance(census, dict):
        lines.append("No object census: nothing pointed to objects, or another census was running.")
        return lines
    sizes = _mapping(census.get("container_mb"))
    if sizes:
        shown = " ".join(f"{name}={inline_text(size)}" for name, size in sizes.items())
        lines.append(f"tracked containers, shallow MB: {shown}")
    lines.extend(_census_section("top types", _sequence(census.get("types"))[:_TASKS]))
    lines.extend(_census_section("top modules", _sequence(census.get("modules"))[:_TASKS]))
    if census.get("previous_taken_at") is not None:
        title = f"largest growth since {_time(census.get('previous_taken_at'))}"
        lines.extend(_census_section(title, _sequence(census.get("growth"))[:_TASKS]))
    return lines


def _coverage(period: Mapping[str, Any]) -> str:
    processes = period.get("server_processes")
    return (
        f"{_number(period.get('measured_hours'))} hours measured, {_whole(period.get('runs'))} "
        f"Runs, {_whole(processes)} server {'process' if processes == 1 else 'processes'}"
    )


def _overview(
    report: Mapping[str, Any], period: Mapping[str, Any], baseline: Mapping[str, Any]
) -> list[str]:
    def stalls(values: Mapping[str, Any]) -> str:
        if not values.get("stalls"):
            return "none"
        measured = values.get("measured_hours") or 0
        rate = (values.get("stalls") or 0) / measured if measured else 0
        return (
            f"{_whole(values.get('stalls'))} ({_number(rate)} per hour), "
            f"longest {_duration(values.get('longest_stall_ms'))}"
        )

    before = f"; before {stalls(baseline)}" if baseline else ""
    lines = [f"Event Loop stalls: {stalls(period)}{before}"]
    slow = period.get("slow_requests")
    if slow:
        # None: the earlier windows were written before vBot kept slow requests.
        earlier = baseline.get("slow_requests")
        before = "" if earlier is None else f"; before {_whole(earlier)}"
        lines.append(f"Unusually slow Model requests: {_whole(slow)}{before}{_slow_time(report)}")
    return lines


def _slow_time(report: Mapping[str, Any]) -> str:
    """Name where the slow requests waited, all together."""
    phases = _mapping(_mapping(report.get("slow_requests")).get("phases"))
    shown = ", ".join(
        f"{label} {_duration(phases[name])}"
        for name, label in _SLOW_PHASES.items()
        if phases.get(name)
    )
    return f". Their waits together: {shown}" if shown else ""


def _build(row: Mapping[str, Any]) -> str:
    revision = str(row.get("revision") or "")[:9]
    name = " ".join(filter(None, (str(row.get("version") or ""), revision)))
    hours = row.get("hours") or 0
    shown = _number(hours) if hours >= 0.1 else "under 0.1"
    return f"{inline_text(name or 'unknown')} ({shown} hours)"


def _change(row: Mapping[str, Any]) -> str:
    difference = row.get("difference_ms")
    return (
        f"- {inline_text(row.get('name'))}: mean {_duration(row.get('before_mean_ms'))} -> "
        f"{_duration(row.get('mean_ms'))}, {_whole(row.get('count'))} calls, "
        f"difference {_duration(difference)}"
    )


def _stall(row: Mapping[str, Any]) -> str:
    cause = str(row.get("cause"))
    text = _CAUSES.get(cause, inline_text(cause))
    if row.get("thread"):
        text += f" ({inline_text(row['thread'])})"
    if row.get("place"):
        text += f" in {inline_text(row['place'])}"
    elif cause not in ("startup", "garbage_collection"):
        text += ", no vBot code seen"
    return (
        f"- {text}: {_whole(row.get('count'))} stalls, {_duration(row.get('sum_ms'))} total, "
        f"longest {_duration(row.get('max_ms'))} at {_time(row.get('longest_at'))}"
    )


def _storm(row: Mapping[str, Any]) -> str:
    return (
        f"- {inline_text(row.get('name'))}: {_whole(row.get('count'))} calls, up to "
        f"{_number(row.get('peak_per_second'))} per second, {_time(row.get('first_at'))} to "
        f"{_time(row.get('last_at'))}"
    )


def _operation(row: Mapping[str, Any]) -> str:
    before = _mapping(row.get("before"))
    earlier = f" (before {_duration(before.get('mean_ms'))})" if before else ""
    about = "about " if row.get("approximate") else ""
    text = (
        f"- {inline_text(row.get('name'))}: {_duration(row.get('sum_ms'))} total, "
        f"{_whole(row.get('count'))} times, mean {_duration(row.get('mean_ms'))}{earlier}, "
        f"p99 {about}{_duration(row.get('p99_ms'))}, longest {_duration(row.get('max_ms'))}"
    )
    sources = [entry for entry in _sequence(row.get("sources")) if isinstance(entry, dict)]
    if sources:
        named, total = row.get("sourced_ms") or 0, row.get("sum_ms") or 0
        known = f" (known for {_duration(named)} of it)" if named < total * 0.9 else ""
        text += f"\n  from{known} " + "; ".join(
            f"{inline_text(entry.get('source'))} {_duration(entry.get('sum_ms'))}"
            for entry in sources[:_SOURCES]
        )
    return text


def _queue(row: Mapping[str, Any]) -> str:
    text = _operation(row)
    longest = row.get("longest_queue")
    return f"{text}, up to {_whole(longest)} waiting" if longest else text


def _model(row: Mapping[str, Any]) -> str:
    hidden = row.get("hidden_mean_ms")
    return (
        f"- {inline_text(row.get('source'))}: {_whole(row.get('count'))} answers, "
        f"longest {_duration(row.get('max_ms'))}, mean {_duration(row.get('mean_ms'))}, "
        + (
            "start of the Model unknown"
            if hidden is None
            else f"{_duration(hidden)} of it after the Model started"
        )
    )


def _cpu(row: Mapping[str, Any]) -> str:
    return f"- {inline_text(row.get('source'))}: {_duration(row.get('sum_ms'))}"


def _memory_peak(peak: Mapping[str, Any]) -> str:
    what = (
        "the server and its subprocesses together"
        if peak.get("measure") == "memory.total.uss_mb"
        else "the server process, including shared memory"
    )
    groups = ", ".join(
        f"{name} {_megabytes(size)}" for name, size in _mapping(peak.get("groups")).items() if size
    )
    detail = f"; each group's own peak in that window: {groups}" if groups else ""
    return (
        f"- peak {_megabytes(peak.get('mb'))} for {what}, at {_time(peak.get('at'))} "
        f"with up to {_whole(peak.get('runs'))} Runs{detail}"
    )


def _jump(row: Mapping[str, Any]) -> str:
    return (
        f"- {_megabytes(row.get('from_mb'))} -> {_megabytes(row.get('to_mb'))} by "
        f"{_time(row.get('at'))} with up to {_whole(row.get('runs'))} Runs"
    )


def _growth(row: Mapping[str, Any]) -> str:
    return (
        f"- {_megabytes(row.get('from_mb'))} -> {_megabytes(row.get('to_mb'))} from "
        f"{_time(row.get('started_at'))} to {_time(row.get('ended_at'))}"
    )


def _evidence_row(row: Mapping[str, Any]) -> str:
    trigger = _mapping(row.get("trigger"))
    if row.get("kind") == "memory":
        what = (
            f"server RAM grew from {_megabytes(trigger.get('from_mb'))} to "
            f"{_megabytes(trigger.get('to_mb'))} within {_whole(trigger.get('within_seconds'))} "
            "seconds"
        )
    else:
        what = (
            f"the Event Loop stalled for {_duration(trigger.get('duration_ms'))}, "
            f"{_duration(trigger.get('gc_ms'))} of it garbage collection"
        )
    return f"- {inline_text(row.get('evidence_id'))}: {what}, at {_time(row.get('taken_at'))}"


def _megabytes(value: object) -> str:
    if not isinstance(value, int | float):
        return "-"
    return f"{value / 1024:.1f} GB" if value >= 1024 else f"{value:.0f} MB"
