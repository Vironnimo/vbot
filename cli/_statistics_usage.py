"""Render statistics overviews, activity, Usage and Run breakdowns."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from cli._statistics_format import (
    _MISSING,
    _TOP_RUNS,
    Section,
    _dict_rows,
    _duration,
    _int,
    _mapping,
    _number,
    _percent,
    _rows,
    _text,
    _usd,
    _window_lines,
)
from cli.formatting import inline_text


def _format_activity(section: Section, window: object) -> str:
    totals = _mapping(section.get("totals"))
    streaks = _mapping(section.get("streaks"))
    return "\n".join(
        [
            "activity:",
            *_window_lines(window),
            f"active days: {_int(totals.get('active_days'))}, "
            f"user-initiated Runs: {_int(totals.get('your_runs'))}",
            f"streak: {_int(streaks.get('current'))} days, "
            f"longest: {_int(streaks.get('longest'))} days",
        ]
    )


def _format_overlapping_runs(section: Section, window: object) -> str:
    rows = _dict_rows(section.get("runs"))
    lines = [
        f"Overlapping Runs: {len(rows)} of {_int(section.get('total_runs'))}, newest start first.",
        *_window_lines(window),
    ]
    for row in rows:
        lines.append(
            f"  {inline_text(row.get('run_id'))} agent={inline_text(row.get('agent_id'))} "
            f"session={inline_text(row.get('session_id'))} status={inline_text(row.get('status'))} "
            f"started={inline_text(row.get('started_at'))} "
            f"completed={inline_text(row.get('completed_at'))}"
        )
    return "\n".join(lines)


def _format_extensions(section: Section, window: object) -> str:
    owners = _dict_rows(section.get("extensions"))
    lines = ["extensions:", *_window_lines(window)]
    for owner in owners:
        activity = _mapping(owner.get("activity"))
        totals = _mapping(activity.get("totals"))
        unpriced = _int(totals.get("unpriced_calls"))
        coverage = f" unpriced_calls={unpriced}" if unpriced else ""
        lines.append(
            f"  {inline_text(owner.get('name'))}: groups={_int(owner.get('total_groups'))} "
            f"runs={_int(_mapping(activity.get('runs')).get('total'))} "
            f"tool_calls={_int(activity.get('tool_calls'))} errors={_int(activity.get('errors'))} "
            f"calls={_int(totals.get('calls'))} cost={_usd(totals.get('cost_usd'))}{coverage}"
        )
    return "\n".join(lines if owners else [*lines, "  no Extension activity recorded"])


def _format_overview(section: Section, window: object) -> str:
    lines = ["overview:", *_window_lines(window)]
    totals = _mapping(section.get("totals"))
    lines.extend(_totals_lines(totals))
    lines.append(f"runs: {_status_counts(section.get('runs'))}")
    lines.append(f"user runs: {_user_runs(section.get('user_runs'))}")
    lines.append(
        f"active: agents={_int(section.get('active_agents'))} "
        f"sessions={_int(section.get('active_sessions'))}"
    )
    previous = section.get("previous")
    if isinstance(previous, dict):
        previous_runs = _mapping(section.get("previous_runs"))
        lines.append(
            "previous window of equal length: "
            f"cost={_usd(previous.get('cost_usd'))} "
            f"calls={_int(previous.get('calls'))} "
            f"runs={_int(previous_runs.get('total'))}"
        )
    else:
        lines.append("previous window: none")

    lines.append("")
    lines.append("by origin:")
    lines.extend(
        _rows(
            section.get("by_origin"),
            lambda row: (
                f"  {_text(row.get('origin'))}: runs={_int(row.get('runs'))} "
                f"calls={_int(row.get('calls'))} {_token_pair(row)} "
                f"cost={_usd(row.get('cost_usd'))}"
            ),
            "  no activity recorded",
        )
    )

    lines.append("")
    lines.append("top agents by cost:")
    lines.extend(
        _rows(
            section.get("top_agents"),
            lambda row: (
                f"  {_text(row.get('agent_id'))}: runs={_int(row.get('runs'))} "
                f"calls={_int(row.get('calls'))} {_token_pair(row)} "
                f"cost={_usd(row.get('cost_usd'))}"
            ),
            "  no agent activity recorded",
        )
    )

    lines.append("")
    lines.append("top models by cost:")
    lines.extend(
        _rows(
            section.get("top_models"),
            lambda row: (
                f"  {_text(row.get('model'))}: calls={_int(row.get('calls'))} "
                f"{_token_pair(row)} cache_hit={_cache_hit(row)} "
                f"cost={_usd(row.get('cost_usd'))}"
            ),
            "  no model calls recorded",
        )
    )

    lines.append("")
    lines.append("insights:")
    lines.extend(_rows(section.get("insights"), _insight_line, "  none"))
    return "\n".join(lines)


def _user_runs(value: object) -> str:
    runs = _mapping(value)
    return (
        f"count={_int(runs.get('count'))} "
        f"duration_p50={_duration(runs.get('duration_p50_ms'))} "
        f"duration_p90={_duration(runs.get('duration_p90_ms'))} "
        f"cost_p50={_usd(runs.get('cost_p50_usd'))} "
        f"cost_p90={_usd(runs.get('cost_p90_usd'))} "
        f"first_visible_p50={_duration(runs.get('first_visible_p50_ms'))}"
    )


def _insight_line(row: Mapping[str, Any]) -> str:
    insight = _text(row.get("id"))
    values = _mapping(row.get("values"))
    describe = _INSIGHTS.get(insight)
    if describe is None:
        text = " ".join(f"{key}={values[key]}" for key in sorted(values))
    else:
        text = describe(values)
    return f"  [{_text(row.get('severity'))}] {insight}: {text}"


def _top_runs_share(values: Section) -> str:
    share = _percent(values.get("share"))
    runs = _int(values.get("runs"))
    priced = _int(values.get("priced_runs"))
    total = _int(values.get("total_runs"))
    if not priced or not total:
        return f"top Runs by known cost ({runs}) account for {share} of known Run costs"
    return (
        f"{share} of known Run costs came from {runs} of the {priced} Runs "
        f"with cost data ({total} Runs in all)"
    )


def _failed_attempt_burst(values: Section) -> str:
    total = (
        f"{_int(values.get('failed'))} failed Model requests in the hour from "
        f"{_text(values.get('hour_start'))}"
    )
    count = _int(values.get("model_failed"))
    leaders = _int(values.get("top_models"))
    if leaders > 1:
        return f"{total}, {leaders} Models tied for the most failures ({count} each)"
    if count and values.get("model"):
        return f"{total}, {count} for {inline_text(values.get('model'))}"
    return total


_INSIGHTS: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "uncached_value": lambda values: (
        "estimated cost of calls that reported no cache counters is "
        f"{_usd(values.get('cost_usd'))}, {_percent(values.get('share'))} of estimated cost; "
        "these estimates assume no prompt caching "
        f"(top model {_text(values.get('top_model'))})"
    ),
    "cancelled_cost": lambda values: (
        f"cancelled Runs ({_int(values.get('runs'))}) cost {_usd(values.get('cost_usd'))}, "
        f"{_percent(values.get('share'))} of cost"
    ),
    "top_runs_share": _top_runs_share,
    "failed_attempt_burst": _failed_attempt_burst,
    "runaway_runs": lambda values: f"Runs with 100 or more iterations: {_int(values.get('runs'))}",
    "tool_failure": lambda values: (
        f"Tool {_text(values.get('tool'))} rejected {_percent(values.get('rate'))} "
        f"of {_int(values.get('calls'))} calls"
    ),
}


def _format_usage(section: Section, window: object) -> str:
    lines = ["usage:", *_window_lines(window)]
    lines.extend(_totals_lines(_mapping(section.get("totals"))))
    lines.append(
        "timing: completed Chat requests only; first token includes Reasoning or Tool output; "
        "earlier failed attempts are excluded"
    )
    lines.append(
        "speed: streaming measures delivery after first output. "
        "Effective throughput includes waiting. ~ marks estimated output tokens. "
        "Provider decode speed uses the Provider's own timing."
    )
    breakdowns = _mapping(section.get("breakdowns"))
    for dimension, title in (
        ("model", "by model"),
        ("provider", "by provider"),
        ("agent", "by agent"),
        ("project", "by project"),
        ("origin", "by origin"),
        ("kind", "by request kind"),
    ):
        lines.append("")
        lines.append(f"{title}:")
        lines.extend(
            _rows(
                breakdowns.get(dimension),
                partial(_breakdown_line, dimension=dimension),
                "  no model calls recorded",
            )
        )

    lines.append("")
    lines.append("costliest runs:")
    lines.extend(_run_lines(section.get("top_runs")))

    lines.append("")
    lines.append("costliest sessions:")
    lines.extend(
        _rows(
            section.get("top_sessions"),
            lambda row: (
                f"  {_text(row.get('agent_id'))} {_text(row.get('session_id'))}: "
                f"runs={_int(row.get('runs'))} calls={_int(row.get('calls'))} "
                f"{_token_pair(row)} cost={_usd(row.get('cost_usd'))}"
                f"{_title(row.get('session_title'))}"
            ),
            "  no sessions recorded",
            limit=_TOP_RUNS,
        )
    )
    return "\n".join(lines)


# Model and Provider breakdowns expose timing. Provider rows describe the
# actual workload mix, not an isolated Provider benchmark.
_SPEED_DIMENSIONS = frozenset({"model", "provider"})


def _breakdown_line(row: Mapping[str, Any], dimension: str) -> str:
    key = row.get("key")
    label = "(no project)" if dimension == "project" and key == "" else _text(key)
    line = (
        f"  {label}: calls={_int(row.get('calls'))} failed={_int(row.get('failed_calls'))} "
        f"runs={_int(row.get('runs'))} sessions={_int(row.get('sessions'))} "
        f"{_token_pair(row)} cache_hit={_cache_hit(row)} cost={_usd(row.get('cost_usd'))}"
    )
    if dimension not in _SPEED_DIMENSIONS:
        return line
    latency = (
        f"{line} first_token_median={_duration(row.get('first_token_p50_ms'))} "
        f"first_token_p95={_duration(row.get('first_token_p95_ms'))} "
        f"avg_first_token={_duration(row.get('avg_first_token_ms'))} "
        f"first_token_calls={_int(row.get('first_token_calls'))}"
    )
    speeds = _dict_rows(row.get("speed_by_basis"))
    return (
        "\n".join([latency, *(_speed_line(value) for value in speeds)])
        if speeds
        else (f"{latency}\n    speed=- speed_calls=0")
    )


def _speed_line(measurement: Mapping[str, Any]) -> str:
    basis = measurement.get("basis")
    if basis in ("streaming", "effective"):
        label, prefix = f"{basis}_speed", "~" if _int(measurement.get("estimated_calls")) else ""
    elif basis == "provider":
        label, prefix = "provider_decode_speed", ""
    else:
        label, prefix = "unknown_basis_speed", ""
    value = (
        _speed(measurement.get("output_tokens_per_second"))
        if basis in ("streaming", "effective", "provider")
        else _MISSING
    )
    return (
        f"    {label}={prefix if value != _MISSING else ''}{value} "
        f"speed_calls={_int(measurement.get('calls'))} "
        f"estimated_token_calls={_int(measurement.get('estimated_calls'))}"
    )


def _speed(value: object) -> str:
    """Tokens per second: one decimal below 10, else whole; ``-`` without a measurement."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    return f"{value:.1f}tok/s" if value < 10 else f"{round(value)}tok/s"


def _totals_lines(totals: Mapping[str, Any]) -> list[str]:
    """The shared ``Totals`` figures: cost and its coverage, calls, duration, tokens, cache."""

    return [
        f"cost: {_usd(totals.get('cost_usd'))} "
        f"(reported={_usd(totals.get('reported_cost_usd'))} "
        f"over {_int(totals.get('reported_calls'))} calls, "
        f"estimated={_usd(totals.get('estimated_cost_usd'))} "
        f"over {_int(totals.get('estimated_calls'))} calls, "
        f"unpriced calls={_int(totals.get('unpriced_calls'))})",
        f"model calls: {_int(totals.get('calls'))} "
        f"(failed={_int(totals.get('failed_calls'))}, "
        f"without usage={_int(totals.get('unreported_calls'))})",
        f"request duration: avg={_duration(totals.get('avg_duration_ms'))} "
        f"over {_int(totals.get('duration_calls'))} timed calls",
        f"tokens: {_token_pair(totals)} reasoning={_int(totals.get('reasoning_tokens'))} "
        f"(of which estimated: input={_int(totals.get('estimated_input_tokens'))} "
        f"output={_int(totals.get('estimated_output_tokens'))})",
        f"cache: hit_rate={_cache_hit(totals)} "
        f"(read={_int(totals.get('cache_read_tokens'))} "
        f"of input={_int(totals.get('input_tokens'))}) "
        f"write={_int(totals.get('cache_write_tokens'))}",
    ]


def _format_runs(section: Section, window: object) -> str:
    lines = ["runs:", *_window_lines(window)]
    lines.append(f"runs: {_status_counts(section.get('totals'))}")
    previous = section.get("previous")
    if isinstance(previous, dict):
        previous_user = _mapping(previous.get("user"))
        lines.append(
            "previous window of equal length: "
            f"{_status_counts(previous.get('totals'))} "
            f"user_duration_p50={_duration(previous_user.get('duration_p50_ms'))} "
            f"user_duration_p90={_duration(previous_user.get('duration_p90_ms'))}"
        )
    else:
        lines.append("previous window: none")
    cancelled = _mapping(section.get("cancelled"))
    lines.append(
        f"cancelled: runs={_int(cancelled.get('runs'))} "
        f"cost={_usd(cancelled.get('cost_usd'))} "
        f"wait_p50={_duration(cancelled.get('wait_p50_ms'))}"
    )
    errors = _mapping(section.get("errors"))
    lines.append(
        f"errors: {_int(errors.get('total'))} "
        f"(failed model requests={_int(errors.get('failed_attempts'))}; "
        "details: vbot statistics errors)"
    )
    lines.append(
        "run cost: the Model requests made inside each Run, counted in the window the Run "
        "started in; requests outside any Run (background work) count only in overview "
        "and usage"
    )

    lines.append("")
    lines.append("by origin:")
    lines.extend(
        _rows(
            section.get("by_origin"),
            lambda row: f"  {_text(row.get('origin'))}: {_run_group(row)}",
            "  no runs recorded",
        )
    )

    lines.append("")
    lines.append("by agent:")
    lines.extend(
        _rows(
            section.get("agents"),
            lambda row: (
                f"  {_text(row.get('agent_id'))}: {_run_group(row)} "
                f"tool_time={_duration(row.get('tool_ms'))} "
                f"changed_files={_int(row.get('changed_files'))} "
                f"lines=+{_int(row.get('lines_added'))}/-{_int(row.get('lines_removed'))}"
            ),
            "  no runs recorded",
        )
    )

    for key, title in (
        ("longest", "longest runs"),
        ("costliest", "costliest runs"),
        ("most_steps", "runs with most model steps"),
    ):
        lines.append("")
        lines.append(f"{title}:")
        lines.extend(_run_lines(section.get(key)))
    return "\n".join(lines)


def _run_group(row: Mapping[str, Any]) -> str:
    """Status counts, duration and cost percentiles and averages of a Run group."""

    return (
        f"runs={_int(row.get('runs'))} completed={_int(row.get('completed'))} "
        f"failed={_int(row.get('failed'))} cancelled={_int(row.get('cancelled'))} "
        f"interrupted={_int(row.get('interrupted'))} "
        f"duration_p50={_duration(row.get('duration_p50_ms'))} "
        f"duration_p90={_duration(row.get('duration_p90_ms'))} "
        f"cost={_usd(row.get('cost_usd'))} cost_p50={_usd(row.get('cost_p50_usd'))} "
        f"{_cost_p90(row)}avg_tool_calls={_number(row.get('avg_tool_calls'))} "
        f"avg_model_steps={_number(row.get('avg_model_steps'))}"
    )


def _cost_p90(row: Mapping[str, Any]) -> str:
    if "cost_p90_usd" not in row:
        return ""
    return f"cost_p90={_usd(row.get('cost_p90_usd'))} "


def _run_lines(runs: object) -> list[str]:
    return _rows(
        runs,
        lambda run: (
            f"  {_text(run.get('agent_id'))} {_text(run.get('session_id'))} "
            f"{_text(run.get('run_id'))}: origin={_text(run.get('origin'))} "
            f"status={_text(run.get('status'))} started={_text(run.get('started_at'))} "
            f"duration={_duration(run.get('duration_ms'))} cost={_usd(run.get('cost_usd'))} "
            f"model_steps={_int(run.get('model_steps'))} "
            f"tool_calls={_int(run.get('tool_calls'))} "
            f"model={_text(run.get('primary_model'), missing=_MISSING)}"
        ),
        "  no runs recorded",
        limit=_TOP_RUNS,
    )


def _status_counts(value: object) -> str:
    counts = _mapping(value)
    return " ".join(
        f"{status}={_int(counts.get(status))}"
        for status in ("total", "completed", "failed", "cancelled", "interrupted", "running")
    )


def _token_pair(row: Mapping[str, Any]) -> str:
    return f"input={_int(row.get('input_tokens'))} output={_int(row.get('output_tokens'))}"


def _cache_hit(row: Mapping[str, Any]) -> str:
    """Cache read share of all input; ``-`` without any input."""

    input_tokens = _int(row.get("input_tokens"))
    if not input_tokens:
        return _MISSING
    return _percent(_int(row.get("cache_read_tokens")) / input_tokens)


def _title(value: object) -> str:
    if isinstance(value, str) and value:
        return f' title="{value}"'
    return ""
