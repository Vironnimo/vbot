"""``result.json`` shape, console and Markdown reports, and run comparison.

A result without ``scenario`` comes from the sessions scenario; rows whose
figures a level does not have are left out of the tables.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.perf_load_suite.memory import GROUPS

RESULT_KIND = "vbot-perf-load"
RESULT_SCHEMA = 1
DEFAULT_SCENARIO = "sessions"
_PROFILE_NOTICE = (
    "Python allocation profile. Shell and Terminal output are processed inline. "
    "The repeated cycles include tracemalloc overhead. Measure timings and RAM "
    "separately without --memory-allocations."
)
TOP_REPORTED_RPC_METHODS = 12
TOP_REPORTED_COUNTERS = 25
SCROLL_PAGE_GROUPS = 5


def _p50_p99_max(prefix: str) -> tuple[str, str, str]:
    return (f"{prefix}.p50", f"{prefix}.p99", f"{prefix}.max")


def _browser_rows(label: str, prefix: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """The browser's own counters of one UI phase (see ``ui_probe``)."""
    return (
        (
            f"{label} task / script ms",
            (f"{prefix}.browser.task_ms", f"{prefix}.browser.script_ms"),
        ),
        (
            f"{label} layout / style ms",
            (f"{prefix}.browser.layout_ms", f"{prefix}.browser.recalc_style_ms"),
        ),
        (
            f"{label} layouts / style recalcs",
            (f"{prefix}.browser.layout_count", f"{prefix}.browser.recalc_style_count"),
        ),
        (
            f"{label} DOM nodes / layout objects / JS heap MB",
            (
                f"{prefix}.browser.nodes",
                f"{prefix}.browser.layout_objects",
                f"{prefix}.browser.js_heap_mb",
            ),
        ),
    )


# (label, dotted paths into one level). Several paths render as "a / b / c".
TABLE_ROWS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Runs ok / total", ("client.runs.ok", "client.runs.total")),
    ("Swarm participants / Runs", ("swarm.participants", "swarm.participant_runs")),
    ("Swarm turns scripted / idle", ("swarm.turns.scripted", "swarm.turns.idle")),
    (
        "Board posts total / participants / kicks",
        ("swarm.board_posts", "swarm.participant_posts", "swarm.kicks"),
    ),
    ("Tool calls / Tool errors", ("client.runs.tool_calls", "client.runs.tool_errors")),
    ("TTFT p50 / p95 ms", ("client.ttft_ms.p50", "client.ttft_ms.p95")),
    ("TTFT overhead p50 / p95 ms", ("client.ttft_overhead_ms.p50", "client.ttft_overhead_ms.p95")),
    ("Send->1st request p50 / p95 ms", ("client.admission_ms.p50", "client.admission_ms.p95")),
    ("Step overhead p50 / p95 ms", ("client.step_overhead_ms.p50", "client.step_overhead_ms.p95")),
    (
        "Step excl. Tool exec p50 / p95 ms",
        ("client.step_overhead_excl_tool_ms.p50", "client.step_overhead_excl_tool_ms.p95"),
    ),
    (
        "Delta latency p50 / p95 / p99 ms",
        (
            "client.delta_latency_ms.p50",
            "client.delta_latency_ms.p95",
            "client.delta_latency_ms.p99",
        ),
    ),
    ("Run duration p50 / ideal ms", ("client.run_duration_ms.p50", "client.run_ideal_ms.p50")),
    ("Run excess p50 / p95 ms", ("client.run_excess_ms.p50", "client.run_excess_ms.p95")),
    ("Run duration / ideal p50", ("client.run_duration_ratio.p50",)),
    (
        "Start->1st request p50 / max ms",
        ("client.start_to_first_request_ms.p50", "client.start_to_first_request_ms.max"),
    ),
    ("Turn duration p50 / ideal ms", ("client.turn_duration_ms.p50", "client.turn_ideal_ms")),
    ("Turn excess p50 / p95 ms", ("client.turn_excess_ms.p50", "client.turn_excess_ms.p95")),
    ("Server CPU avg / max %", ("server_process.cpu_avg", "server_process.cpu_max")),
    ("Server tree CPU avg / max %", ("server_process.tree_cpu_avg", "server_process.tree_cpu_max")),
    ("Server RSS max MB", ("server_process.rss_max_mb",)),
    (
        "Tree USS before / peak / idle MiB",
        ("memory.before.uss_mb.total", "memory.peak_mb.total", "memory.after.uss_mb.total"),
    ),
    (
        "Server USS before / peak / idle MiB",
        ("memory.before.uss_mb.server", "memory.peak_mb.server", "memory.after.uss_mb.server"),
    ),
    (
        "USS idle change tree / server MiB",
        ("memory.change_mb.total", "memory.change_mb.server"),
    ),
    (
        "USS warm growth tree / server MiB",
        ("memory.warm_growth_mb.total", "memory.warm_growth_mb.server"),
    ),
    (
        "Event loop lag p50 / p99 / max ms",
        (
            "server.event_loop_lag_ms.p50",
            "server.event_loop_lag_ms.p99",
            "server.event_loop_lag_ms.max",
        ),
    ),
    ("Event loop utilization max", ("server.event_loop_utilization_max",)),
    ("Stalls count / worst ms", ("server.stalls.count", "server.stalls.worst.duration_ms")),
    ("Runs active / queued max", ("server.runs_active_max", "server.runs_queued_max")),
    ("sqlite.sessions.write p50 / p99 / max ms", _p50_p99_max("server.sqlite_write_ms")),
    ("sqlite.sessions.write_wait p50 / p99 / max ms", _p50_p99_max("server.sqlite_write_wait_ms")),
    ("sqlite.sessions.read p50 / p99 / max ms", _p50_p99_max("server.sqlite_read_ms")),
    ("chat.request_build p50 / p99 / max ms", _p50_p99_max("server.chat_request_build_ms")),
    ("chat.persist p50 / p99 / max ms", _p50_p99_max("server.chat_persist_ms")),
    ("chat.tool_round p50 / p99 / max ms", _p50_p99_max("server.chat_tool_round_ms")),
    (
        "Fake Provider CPU avg / max %",
        ("provider_process.tree_cpu_avg", "provider_process.tree_cpu_max"),
    ),
    ("Fake Provider max emit lag ms", ("client.provider.max_emit_lag_ms",)),
    (
        "Aux / retried Provider requests",
        ("client.provider.aux_requests", "client.provider.retried_requests"),
    ),
    ("UI long tasks count / max ms", ("ui.long_tasks.count", "ui.long_tasks.max_ms")),
    ("UI frame gaps >50ms count / max", ("ui.frame_gaps.count", "ui.frame_gaps.max_ms")),
    (
        "UI page frame gaps >50ms count / max",
        ("ui.page_frame_gaps.count", "ui.page_frame_gaps.max_ms"),
    ),
    (
        "UI marker latency p50 / p95 ms",
        ("ui.dom_marker_latency_ms.p50", "ui.dom_marker_latency_ms.p95"),
    ),
    ("UI RPC calls / per s", ("ui.rpc.count", "ui.rpc.per_second")),
    *_browser_rows("UI", "ui"),
    ("UI history turns / seeding s", ("ui_history.turns", "ui_history.seed_seconds")),
    (
        "UI scroll: pages / timeline items / ms",
        (
            "ui.scroll_through.pages",
            "ui.scroll_through.timeline_items",
            "ui.scroll_through.duration_ms",
        ),
    ),
    (
        "UI scroll: page p50 / p95 / max ms",
        (
            "ui.scroll_through.page_ms.p50",
            "ui.scroll_through.page_ms.p95",
            "ui.scroll_through.page_ms.max",
        ),
    ),
    (
        "UI scroll: page RPC p50 / max ms",
        ("ui.scroll_through.rpc_ms.p50", "ui.scroll_through.rpc_ms.max"),
    ),
    (
        "UI scroll: long tasks count / max ms",
        ("ui.scroll_through.long_tasks.count", "ui.scroll_through.long_tasks.max_ms"),
    ),
    (
        "UI scroll: frame gaps >50ms count / max",
        ("ui.scroll_through.frame_gaps.count", "ui.scroll_through.frame_gaps.max_ms"),
    ),
    *_browser_rows("UI scroll:", "ui.scroll_through"),
    (
        "RSS first / last / max MB",
        (
            "timeline.trends.rss_mb.first",
            "timeline.trends.rss_mb.last",
            "timeline.trends.rss_mb.max",
        ),
    ),
    (
        "asyncio Tasks first / last / max",
        (
            "timeline.trends.asyncio_tasks.first",
            "timeline.trends.asyncio_tasks.last",
            "timeline.trends.asyncio_tasks.max",
        ),
    ),
    (
        "gc.gen2 collections first / last",
        ("timeline.trends.gc_gen2_count.first", "timeline.trends.gc_gen2_count.last"),
    ),
    ("gc.gen2 max pause ms", ("timeline.trends.gc_gen2_max_ms.last",)),
    ("Heap tracked start / end", ("heap.tracked_start", "heap.tracked_end")),
)

# Scalar metrics compared between two result files, all "lower is better"
# except where noted in HIGHER_IS_BETTER.
COMPARE_KEYS: tuple[str, ...] = (
    "client.runs.ok",
    "client.runs.failed",
    "client.ttft_overhead_ms.p50",
    "client.ttft_overhead_ms.p95",
    "client.admission_ms.p50",
    "client.admission_ms.p95",
    "client.step_overhead_ms.p50",
    "client.step_overhead_ms.p95",
    "client.step_overhead_excl_tool_ms.p50",
    "client.step_overhead_excl_tool_ms.p95",
    "client.delta_latency_ms.p50",
    "client.delta_latency_ms.p95",
    "client.delta_latency_ms.p99",
    "client.run_duration_ms.p50",
    "client.run_excess_ms.p50",
    "client.run_excess_ms.p95",
    "server_process.cpu_avg",
    "server_process.cpu_max",
    "server_process.rss_max_mb",
    *(
        f"memory.{metric}.{group}"
        for group in GROUPS
        for metric in ("before.uss_mb", "peak_mb", "after.uss_mb", "change_mb", "warm_growth_mb")
    ),
    "server.event_loop_lag_ms.p50",
    "server.event_loop_lag_ms.p99",
    "server.event_loop_lag_ms.max",
    "server.event_loop_utilization_max",
    "server.sqlite_write_ms.p99",
    "server.sqlite_write_ms.max",
    "server.sqlite_write_wait_ms.p99",
    "server.sqlite_read_ms.p99",
    "server.chat_request_build_ms.p50",
    "server.chat_request_build_ms.p99",
    "server.chat_persist_ms.p50",
    "server.chat_persist_ms.p99",
    "server.chat_tool_round_ms.p50",
    "server.chat_tool_round_ms.p99",
    "server.stalls.count",
    "ui.long_tasks.count",
    "ui.long_tasks.max_ms",
    "ui.frame_gaps.count",
    "ui.frame_gaps.max_ms",
    "ui.rpc.count",
    "ui.browser.task_ms",
    "ui.browser.script_ms",
    "ui.browser.layout_ms",
    "ui.browser.recalc_style_ms",
    "ui.browser.nodes",
    "ui.browser.js_heap_mb",
    "ui.scroll_through.page_ms.p50",
    "ui.scroll_through.page_ms.p95",
    "ui.scroll_through.page_ms.max",
    "ui.scroll_through.long_tasks.count",
    "ui.scroll_through.long_tasks.max_ms",
    "ui.scroll_through.frame_gaps.max_ms",
    "ui.scroll_through.browser.task_ms",
    "ui.scroll_through.browser.script_ms",
    "ui.scroll_through.browser.layout_ms",
    "ui.scroll_through.browser.recalc_style_ms",
    "ui.scroll_through.browser.nodes",
    "ui.scroll_through.browser.js_heap_mb",
    "client.turn_duration_ms.p50",
    "client.turn_excess_ms.p50",
    "client.turn_excess_ms.p95",
    "client.start_to_first_request_ms.p50",
    "timeline.trends.rss_mb.change",
    "timeline.trends.asyncio_tasks.change",
    "heap.tracked_change",
)
HIGHER_IS_BETTER = frozenset({"client.runs.ok"})


def get_path(data: Any, dotted: str) -> Any:
    """Return ``data[a][b][c]`` for ``"a.b.c"``; ``None`` when any step is missing."""
    current = data
    for key in dotted.split("."):
        if not isinstance(current, Mapping) or key not in current:
            return None
        current = current[key]
    return current


def format_value(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if abs(value) >= 100:
            return f"{value:.0f}"
        if abs(value) >= 10:
            return f"{value:.1f}"
        return f"{value:.2f}"
    return str(value)


def scenario_of(data: Mapping[str, Any]) -> str:
    """The scenario of a result or level; older results are sessions runs."""
    scenario = data.get("scenario")
    return scenario if isinstance(scenario, str) else DEFAULT_SCENARIO


def level_label(level: Mapping[str, Any]) -> str:
    agents = level.get("agents")
    return f"{agents} agent" if agents == 1 else f"{agents} agents"


def table_rows(levels: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """Metric rows (label + one cell per level) shared by console and Markdown."""
    rows = []
    for label, paths in TABLE_ROWS:
        cells = [
            " / ".join(format_value(get_path(level, path)) for path in paths) for level in levels
        ]
        if all(set(cell) <= {"-", " ", "/"} for cell in cells):
            continue
        rows.append([label, *cells])
    return rows


def render_console(result: Mapping[str, Any]) -> str:
    levels = list(result.get("levels") or [])
    header = ["Metric", *(level_label(level) for level in levels)]
    rows = [header, *table_rows(levels)]
    for level in levels:
        if level.get("status") != "ok":
            rows.append([f"{level_label(level)} FAILED", str(level.get("error") or "")[:60]])
    widths = [
        max(len(row[index]) for row in rows if index < len(row)) for index in range(len(header))
    ]
    lines = [_PROFILE_NOTICE, ""] if get_path(result, "config.memory_allocations") else []
    for position, row in enumerate(rows):
        lines.append(
            "  ".join(
                cell.ljust(widths[index]) if index == 0 else cell.rjust(widths[index])
                for index, cell in enumerate(row)
            ).rstrip()
        )
        if position == 0:
            lines.append("  ".join("-" * width for width in widths))
    return "\n".join(lines)


def _markdown_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return lines


def render_markdown(result: Mapping[str, Any]) -> str:
    levels = list(result.get("levels") or [])
    config = result.get("config") or {}
    machine = result.get("machine") or {}
    git = result.get("git") or {}
    scenario = scenario_of(result)
    duration = config.get("duration_minutes")
    per = "participant" if scenario == "swarm" else "Session"
    shape = (
        f"{duration} min of turns per {per}"
        if duration is not None
        else f"{config.get('turns')} turn(s) per {per}"
    )
    lines = [
        "# vBot load report",
        "",
        f"- Started: {result.get('started_at')} (finished {result.get('finished_at')})",
        f"- Checkout: {git.get('commit')} on {git.get('branch')}"
        + (" (uncommitted changes)" if git.get("dirty") else ""),
        f"- Machine: {machine.get('platform')}, Python {machine.get('python')}, "
        f"{machine.get('cpu_logical')} logical CPUs, {machine.get('memory_gb')} GB RAM",
        f"- Scenario: {scenario}, {shape}, steps={config.get('steps')}, "
        f"tokens={config.get('tokens')}, rate={config.get('rate')}/s, "
        f"think_ms={config.get('think_ms')}, tools={','.join(config.get('tools') or [])}, "
        f"calls={config.get('calls')}, history_tokens={config.get('history_tokens')}"
        + (
            f", ui_history_turns={config.get('ui_history_turns')}"
            if config.get("ui_history_turns") is not None
            else ""
        ),
        "",
        "Definitions: *TTFT* is send -> first `assistant_output_delta`; *TTFT overhead* subtracts "
        "`think_ms` and therefore still contains every Tool round of the turn. *Step overhead* "
        "is the gap between the fake Provider finishing a Tool-call response and receiving the "
        "next request (Tool execution + persistence + request build + scheduling); *excl. Tool "
        "exec* subtracts vBot's own Tool duration. *Delta latency* is marker emission -> SSE "
        "receipt (includes vBot's 40 ms delta batching). *Ideal* Run duration is the scripted "
        "Provider time (think + tokens / rate).",
        "",
    ]
    if config.get("memory_allocations"):
        lines.extend([f"**{_PROFILE_NOTICE}**", ""])
    if scenario == "swarm":
        lines.extend(
            [
                "Swarm: one Swarm per level with one participant per agent. A *turn* is one "
                "scripted round trip of a participant (Tool rounds, then text); turn 1 starts "
                "with reading the goal post. *Turn duration* runs from the turn's first Model "
                "request to its final text as the fake Provider sees them; *turn excess* "
                "subtracts the scripted text time. *Idle* turns are plain answers of "
                "participants without work left; *kicks* are harness posts that wake a Swarm "
                "that fell idle with turns left. Participant Runs are counted from their "
                "histories.",
                "",
            ]
        )
    if any(level.get("ui") for level in levels):
        lines.extend(
            [
                "UI: *RPC calls* are the `/api/rpc` requests the browser made while measuring, "
                "including Extension page frames; *page frame gaps* come from Extension frames. "
                "*Task / script / layout / style* are the browser's own busy times over the "
                "phase (CDP `Performance.getMetrics`); *DOM nodes*, *layout objects* and *JS "
                "heap* are read after a forced garbage collection at the phase end.",
                "",
            ]
        )
    if any(get_path(level, "ui.scroll_through") for level in levels):
        lines.extend(
            [
                "UI scroll: before the load phase, the browser scrolled the watched Session's "
                "timeline to the top until no older History remained. *Page* runs from the "
                "scroll to the second frame after the older page's items appeared (it includes "
                "the page's `chat.history` request, *page RPC*); the other UI rows then cover "
                "the load phase at the bottom of that timeline.",
                "",
            ]
        )
    lines.extend(["## Summary", ""])
    header = ["Metric", *(level_label(level) for level in levels)]
    lines.extend(_markdown_table(header, table_rows(levels)))
    for level in levels:
        lines.extend(["", f"## {level_label(level)}", ""])
        lines.extend(_level_details(level))
    # Sections separate themselves with blank lines; keep at most one in a row.
    collapsed = [line for index, line in enumerate(lines) if line or index == 0 or lines[index - 1]]
    return "\n".join(collapsed).rstrip("\n") + "\n"


def _level_details(level: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    if level.get("status") != "ok":
        lines.extend([f"**Failed:** {level.get('error')}", ""])
    lines.extend(f"- Note: {note}" for note in level.get("notes") or [])
    lines.extend(_memory_details(level))
    by_tool = get_path(level, "client.step_overhead_by_tool_ms") or {}
    if by_tool:
        lines.extend(["", "Step overhead by Tool round (ms):", ""])
        rows = [
            [
                tools,
                format_value(get_path(values, "gap.count")),
                format_value(get_path(values, "gap.p50")),
                format_value(get_path(values, "gap.p95")),
                format_value(get_path(values, "tool_exec.p50")),
                format_value(get_path(values, "tool_exec.p95")),
            ]
            for tools, values in by_tool.items()
        ]
        lines.extend(
            _markdown_table(
                ["Tools", "Rounds", "Gap p50", "Gap p95", "Tool exec p50", "Tool exec p95"], rows
            )
        )
    server = level.get("server") or {}
    pools = server.get("worker_pools") or []
    if pools:
        lines.extend(["", "Worker pools by wait p99:", ""])
        rows = [
            [
                str(pool.get("pool")),
                format_value(pool.get("wait_count")),
                format_value(pool.get("wait_p99_ms")),
                format_value(pool.get("wait_max_ms")),
                format_value(pool.get("run_p99_ms")),
                format_value(pool.get("active_max")),
                format_value(pool.get("waiting_max")),
            ]
            for pool in pools
        ]
        header = [
            "Pool",
            "Waits",
            "Wait p99 ms",
            "Wait max ms",
            "Run p99 ms",
            "Active max",
            "Waiting max",
        ]
        lines.extend(_markdown_table(header, rows))
    tools = server.get("tools_ms") or {}
    if tools:
        lines.extend(["", "Tool dispatch measured by the server (`tool.<name>`):", ""])
        rows = [
            [
                name,
                format_value(values.get("count")),
                format_value(values.get("p50")),
                format_value(values.get("p99")),
                format_value(values.get("max")),
            ]
            for name, values in tools.items()
        ]
        lines.extend(_markdown_table(["Tool", "Count", "p50 ms", "p99 ms", "Max ms"], rows))
    top = server.get("top_metrics") or []
    if top:
        lines.extend(["", "Server metrics by total time:", ""])
        rows = [
            [
                str(metric.get("name")),
                format_value(metric.get("count")),
                format_value(metric.get("sum")),
                format_value(metric.get("p50")),
                format_value(metric.get("p99")),
                format_value(metric.get("max")),
            ]
            for metric in top
        ]
        lines.extend(
            _markdown_table(["Metric", "Count", "Total ms", "p50 ms", "p99 ms", "Max ms"], rows)
        )
    lines.extend(_swarm_details(level))
    lines.extend(_scroll_details(level))
    lines.extend(_rpc_details(level))
    lines.extend(_counter_details(level))
    lines.extend(_timeline_details(level))
    lines.extend(_heap_details(level))
    worst = get_path(level, "server.stalls.worst")
    if worst:
        lines.extend(
            [
                "",
                f"Worst Event Loop stall: {format_value(worst.get('duration_ms'))} ms at "
                f"{worst.get('started_at')} (most frequent sampled stack, innermost frame first):",
                "",
                "```",
                *[str(frame) for frame in worst.get("frames") or []],
                "```",
            ]
        )
    bullets = []
    profile = level.get("profile")
    if profile:
        bullets.append(f"- Profile: {json.dumps(profile, sort_keys=True)}")
    ui = level.get("ui")
    if ui and ui.get("status") != "ok":
        bullets.append(f"- UI probe {ui.get('status')}: {ui.get('reason')}")
    files = level.get("files") or {}
    bullets.extend(f"- File `{name}`: `{path}`" for name, path in sorted(files.items()))
    if bullets:
        lines.extend(["", *bullets])
    errors = get_path(level, "client.errors") or []
    if errors:
        lines.extend(["", "Run errors (first distinct):", ""])
        lines.extend(f"- {error}" for error in errors)
    return lines


def _memory_details(level: Mapping[str, Any]) -> list[str]:
    memory = level.get("memory")
    if not memory:
        return []
    lines = [
        "",
        "Private resident RAM (USS, MiB) of the server and its descendants. "
        f"Sampled peaks include Recording overhead ({memory['samples']} readings, "
        f"{memory['incomplete']} incomplete). Each peak can occur at a different time. "
        "Idle readings require zero active and queued Runs.",
        "",
    ]
    columns = ("before.uss_mb", "peak_mb", "after.uss_mb", "change_mb", "after.processes")
    rows = [
        [group, *(format_value(get_path(memory, f"{column}.{group}")) for column in columns)]
        for group in GROUPS
    ]
    lines.extend(
        _markdown_table(["Group", "Before", "Peak", "Idle", "Idle change", "Idle processes"], rows)
    )
    cycles = memory["cycles"]
    if cycles:
        traced = memory.get("traced_baseline")
        baseline = (
            f"with tracemalloc active ({traced['uss_mb']['total']} MiB)"
            if traced
            else "at the end of the recorded pass"
        )
        lines.extend(
            [
                "",
                "Additional cycles on the same warmed Sessions, without Recording. "
                "History grows with each cycle. Changes are relative to the previous idle "
                f"reading, starting {baseline}.",
                "",
            ]
        )
        rows = [
            [
                str(cycle["cycle"]),
                str(cycle["runs"]),
                format_value(cycle["after"]["uss_mb"]["total"]),
                *(format_value(cycle["change_mb"][group]) for group in GROUPS),
            ]
            for cycle in cycles
        ]
        lines.extend(
            _markdown_table(
                ["Cycle", "Runs", "Idle MiB", *(f"Change {group}" for group in GROUPS)], rows
            )
        )
    if profile := memory.get("allocations"):
        lines.extend(
            [
                "",
                "Python allocations made during the extra cycles and still allocated at stop "
                f"({profile['bytes']:,} bytes in {profile['blocks']:,} blocks). "
                f"After a full collection, {profile['after_gc_bytes']:,} bytes in "
                f"{profile['after_gc_blocks']:,} blocks. "
                f"Peak traced bytes {profile['peak_bytes']:,}. "
                f"Tracer bookkeeping at stop {profile['tracer_bytes']:,} bytes. "
                "Top locations omit unknown paths. Totals include them.",
                "",
            ]
        )
        lines.extend(
            _markdown_table(
                [
                    "Allocation site",
                    "Live bytes",
                    "Live blocks",
                    "Bytes after GC",
                    "Blocks after GC",
                ],
                [
                    [
                        f"`{row['file']}:{row['line']}`",
                        str(row["bytes"]),
                        str(row["blocks"]),
                        str(row["after_gc_bytes"]),
                        str(row["after_gc_blocks"]),
                    ]
                    for row in profile["sites"]
                ],
            )
        )
    return lines


def _swarm_details(level: Mapping[str, Any]) -> list[str]:
    by_name = get_path(level, "swarm.tool_calls_by_name") or {}
    if not by_name:
        return []
    lines = ["", "Participant Tool calls:", ""]
    rows = [[name, format_value(count)] for name, count in by_name.items()]
    lines.extend(_markdown_table(["Tool", "Calls"], rows))
    return lines


def _scroll_details(level: Mapping[str, Any]) -> list[str]:
    """Scroll-through pages in consecutive groups: how page cost grows with the timeline."""
    samples = [
        sample
        for sample in get_path(level, "ui.scroll_through.page_samples") or []
        if isinstance(sample, Mapping)
    ]
    if not samples:
        return []
    size = -(-len(samples) // SCROLL_PAGE_GROUPS)
    rows = []
    for start in range(0, len(samples), size):
        group = samples[start : start + size]
        page_ms = [s["page_ms"] for s in group if isinstance(s.get("page_ms"), int | float)]
        rpc_ms = [s["rpc_ms"] for s in group if isinstance(s.get("rpc_ms"), int | float)]
        rows.append(
            [
                f"{start + 1}-{start + len(group)}",
                format_value(group[-1].get("items")),
                format_value(sum(page_ms) / len(page_ms) if page_ms else None),
                format_value(max(page_ms) if page_ms else None),
                format_value(sum(rpc_ms) / len(rpc_ms) if rpc_ms else None),
            ]
        )
    lines = ["", "UI scroll-through pages (timeline items after the group):", ""]
    lines.extend(
        _markdown_table(["Pages", "Items", "Page mean ms", "Page max ms", "RPC mean ms"], rows)
    )
    return lines


def _rpc_details(level: Mapping[str, Any]) -> list[str]:
    calls = get_path(level, "ui.rpc_calls") or {}
    if not calls:
        return []
    ordered = sorted(calls.items(), key=lambda item: (-int(item[1].get("count") or 0), item[0]))
    rows = [
        [
            f"`{method}`",
            format_value(values.get("count")),
            format_value(values.get("total_ms")),
            format_value(values.get("max_ms")),
            format_value(values.get("failed")),
        ]
        for method, values in ordered[:TOP_REPORTED_RPC_METHODS]
    ]
    lines = ["", f"UI RPC calls by method (top {TOP_REPORTED_RPC_METHODS}):", ""]
    lines.extend(_markdown_table(["Method", "Calls", "Total ms", "Max ms", "Failed"], rows))
    return lines


def _counter_details(level: Mapping[str, Any]) -> list[str]:
    counters = get_path(level, "server.counters") or {}
    if not counters:
        return []
    ordered = sorted(counters.items(), key=lambda item: (-float(item[1]), item[0]))
    lines = ["", f"Server counters in the recording (top {TOP_REPORTED_COUNTERS}):", ""]
    rows = [[f"`{name}`", format_value(value)] for name, value in ordered[:TOP_REPORTED_COUNTERS]]
    lines.extend(_markdown_table(["Counter", "Total"], rows))
    return lines


_TIMELINE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("t s", "t_s"),
    ("RSS MB", "rss_mb"),
    ("Tree USS MiB", "tree_uss_mb"),
    ("Server USS MiB", "server_uss_mb"),
    ("Tasks", "asyncio_tasks"),
    ("Threads", "python_threads"),
    ("Runs", "runs_active"),
    ("gen2 n", "gc_gen2_count"),
    ("gen2 max ms", "gc_gen2_max_ms"),
    ("gen2 sum ms", "gc_gen2_sum_ms"),
    ("lag p99 ms", "lag_p99_ms"),
    ("Counters", "counters_total"),
)


def _timeline_details(level: Mapping[str, Any]) -> list[str]:
    samples = get_path(level, "timeline.samples") or []
    if not samples:
        return []
    interval = get_path(level, "timeline.interval_seconds")
    lines = [
        "",
        f"Server snapshots every {format_value(interval)} s (gen2 and lag figures are "
        "cumulative since the server started):",
        "",
    ]
    rows = [
        [format_value(sample.get(key)) for _label, key in _TIMELINE_COLUMNS]
        for sample in samples
        if "error" not in sample
    ]
    lines.extend(_markdown_table([label for label, _key in _TIMELINE_COLUMNS], rows))
    failed = [sample for sample in samples if "error" in sample]
    if failed:
        lines.append("")
        lines.extend(
            f"- Snapshot at {format_value(sample.get('t_s'))} s failed: {sample['error']}"
            for sample in failed
        )
    return lines


def _heap_details(level: Mapping[str, Any]) -> list[str]:
    heap = level.get("heap")
    if not isinstance(heap, Mapping):
        return []
    lines = [
        "",
        f"Heap census: {format_value(heap.get('tracked_start'))} -> "
        f"{format_value(heap.get('tracked_end'))} tracked objects "
        f"({format_value(heap.get('tracked_change'))}; "
        f"{format_value(heap.get('frozen_end'))} frozen startup objects not included).",
    ]
    for title, key in (("Types", "growth"), ("Modules", "module_growth")):
        rows = [
            [
                f"`{row.get('name')}`",
                format_value(row.get("count")),
                format_value(row.get("change")),
            ]
            for row in heap.get(key) or []
        ]
        if rows:
            lines.extend(["", f"{title} that grew most:", ""])
            lines.extend(_markdown_table(["Name", "Objects", "Change"], rows))
    return lines


def _memory_workload(result: Mapping[str, Any]) -> dict[str, Any]:
    # Compare the workload at the shared level. The rendered example directive
    # references the first level, and the extra cycles follow the timed pass.
    ignore = {
        "levels",
        "sample_directive",
        "memory_cycles",
        "memory_allocations",
        "output_root",
        "keep",
    }
    return {k: v for k, v in (result.get("config") or {}).items() if k not in ignore}


def _complete_peak(level: Mapping[str, Any]) -> bool:
    # A truncated trace still updates the summary's maxima. An early stop
    # or failed sample can hide a larger peak.
    return (
        get_path(level, "server.stopped_reason") == "requested"
        and get_path(level, "memory.incomplete") == 0
        and not get_path(level, "memory.end_sample_failed")
        and get_path(level, "memory.peak_mb.total") is not None
    )


def compare_results(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
    """Per level and metric: old, new, absolute and relative change."""
    if any(get_path(result, "config.memory_allocations") for result in (old, new)):
        return (
            "Python allocation profiles use inline Shell and Terminal processing and tracemalloc. "
            "Compare timings and RAM from ordinary runs without --memory-allocations."
        )
    old_levels = {level.get("agents"): level for level in old.get("levels") or []}
    new_levels = {level.get("agents"): level for level in new.get("levels") or []}
    shared = sorted(key for key in old_levels.keys() & new_levels.keys() if isinstance(key, int))
    lines = [
        f"Comparing {old.get('started_at')} ({get_path(old, 'git.commit')}) -> "
        f"{new.get('started_at')} ({get_path(new, 'git.commit')})"
    ]
    if scenario_of(old) != scenario_of(new):
        lines.append(
            f"Note: comparing a {scenario_of(old)} run with a {scenario_of(new)} run; "
            "the same metric can mean different work."
        )
    if not shared:
        lines.append("No concurrency level appears in both results.")
        return "\n".join(lines)
    same_load = _memory_workload(old) == _memory_workload(new)
    cycles_match = get_path(old, "config.memory_cycles") == get_path(new, "config.memory_cycles")
    for agents in shared:
        left, right = old_levels[agents], new_levels[agents]
        has_memory = left.get("memory") and right.get("memory")
        compare_memory = (
            same_load
            and left.get("status") == right.get("status") == "ok"
            and get_path(left, "profile.status") == get_path(right, "profile.status")
            and get_path(left, "ui.status") == get_path(right, "ui.status")
        )
        if has_memory and not compare_memory:
            lines.append(
                f"{agents} agent(s): skipping USS comparison for different or failed loads"
            )
        compare_peaks = _complete_peak(left) and _complete_peak(right)
        if has_memory and compare_memory:
            if not compare_peaks:
                lines.append(
                    f"{agents} agent(s): skipping USS peaks because samples were incomplete "
                    "or a Recording stopped early"
                )
            if not cycles_match:
                lines.append(f"{agents} agent(s): skipping warm growth for different cycle counts")
            if get_path(old, "config.duration_minutes") is not None:
                old_runs = get_path(left, "client.runs.total")
                new_runs = get_path(right, "client.runs.total")
                if old_runs != new_runs:
                    lines.append(
                        f"{agents} agent(s): the timed loads ran {old_runs} vs {new_runs} Runs. "
                        "Differences in Session History can affect retained RAM."
                    )
        rows = [["Metric", "old", "new", "delta", "change"]]
        for key in COMPARE_KEYS:
            before = get_path(left, key)
            after = get_path(right, key)
            if not isinstance(before, int | float) or not isinstance(after, int | float):
                continue
            if key.startswith("memory."):
                if not compare_memory or (not before and not after):
                    continue
                if key.startswith("memory.peak_mb.") and not compare_peaks:
                    continue
                if key.startswith("memory.warm_growth_mb.") and not cycles_match:
                    continue
            delta = after - before
            signed = key.startswith(("memory.change_mb.", "memory.warm_growth_mb."))
            percent = f"{delta / before * 100:+.1f}%" if before and not signed else "-"
            worse = delta < 0 if key in HIGHER_IS_BETTER else delta > 0
            flag = " (worse)" if worse and delta != 0 else ""
            rows.append(
                [
                    key,
                    format_value(before),
                    format_value(after),
                    f"{'+' if delta > 0 else ''}{format_value(delta)}",
                    percent + flag,
                ]
            )
        widths = [max(len(row[index]) for row in rows) for index in range(5)]
        lines.extend(["", f"== {agents} agent(s) =="])
        for row in rows:
            lines.append(
                "  ".join(
                    cell.ljust(widths[index]) if index == 0 else cell.rjust(widths[index])
                    for index, cell in enumerate(row)
                )
            )
    return "\n".join(lines)


def load_result(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("kind") != RESULT_KIND:
        raise ValueError(f"{path} is not a perf_load result.json")
    levels = data.get("levels")
    if not isinstance(levels, list) or not levels:
        raise ValueError(f"{path} has no load levels to compare")
    if any(not isinstance(level, dict) or type(level.get("agents")) is not int for level in levels):
        raise ValueError(f"{path} has a load level without an integer agent count")
    return data


def write_result(run_dir: Path, result: Mapping[str, Any]) -> None:
    """Write ``result.json`` and ``report.md`` (atomically replaced per call)."""
    run_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("result.json", json.dumps(result, indent=2, sort_keys=False) + "\n"),
        ("report.md", render_markdown(result)),
    ):
        temporary = run_dir / f".{name}.tmp"
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(run_dir / name)
