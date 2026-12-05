"""Statistics report RPC commands for the vBot CLI.

Section commands request their section through ``statistics.report``, as text
or JSON. Overlap queries and shared measurement periods use their own RPCs.
``compactions`` reads ``diagnostics.compactions``,
``failures`` reads ``diagnostics.failed_attempts`` and ``errors`` reads
``runs.errors``. The report shape is the section contract
documented in ``.vorch/domain-maps/statistics.md``; the CLI reads its
JSON-native fields and never re-derives anything server-side.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from cli._pagination import PAGE_CHARACTERS, fitting_count
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

# Ranked breakdowns and Run lists are bounded so one command never floods the
# terminal; the report itself may carry more rows.
_TOP_ROWS = 20
_TOP_RUNS = 10

_MISSING = "-"

Section = Mapping[str, Any]
Formatter = Callable[[Section, object], str]


def statistics_period(instance: ServerInstance, command: str) -> CommandResult:
    method = {
        "period-show": "statistics.period",
        "period-start": "statistics.period.start",
        "period-clear": "statistics.period.clear",
    }[command]
    payload = _rpc_call(instance, method, {})
    if not payload.ok:
        return payload.to_command_result()
    if "started_at" not in payload.data:
        return CommandResult(
            ok=False, message="RPC result missing measurement period start", instance=instance
        )
    start = payload.data["started_at"]
    return CommandResult(
        ok=True,
        message=f"Shared measurement period started at {inline_text(start)}."
        if start is not None
        else "No shared measurement period is active. Reports with --period show all time.",
        data={"started_at": start},
        instance=instance,
    )


def statistics_report(
    instance: ServerInstance,
    section: str,
    *,
    since: str | None = None,
    until: str | None = None,
    period: bool = False,
    json_output: bool = False,
) -> CommandResult:
    """Request the report section behind one CLI ``section`` and format it.

    ``since``/``until`` are passed through verbatim as raw ISO-8601 strings; the
    server owns their validation and the hour alignment it echoes back.
    """

    route = _SECTIONS.get(section)
    if route is None:
        return CommandResult(
            ok=False,
            message=f"unsupported statistics section: {section}",
            instance=instance,
            refused=True,
        )
    path, formatter = route
    if period and (since is not None or until is not None):
        message = "Choose either --period or explicit --since/--until bounds."
        return CommandResult(
            ok=False,
            instance=instance,
            refused=True,
            message=_report_error(message, json_output, "invalid_request"),
        )
    if section == "run-activity":
        return statistics_run_activity(instance, since, until, json_output=json_output)
    params = _report_params(path[0], since, until)
    if period:
        params["period"] = True
    payload = _rpc_call(instance, "statistics.report", params)
    if not payload.ok:
        return CommandResult(
            ok=False,
            instance=instance,
            failure=payload.failure,
            message=_report_error(
                payload.message, json_output, payload.failure.code if payload.failure else None
            ),
        )

    section_data: object = payload.data
    for key in path:
        section_data = section_data.get(key) if isinstance(section_data, dict) else None
    if not isinstance(section_data, dict):
        return CommandResult(
            ok=False,
            message=_report_error(
                f"RPC result missing '{'.'.join(path) or 'runs'}' section",
                json_output,
                "invalid_response",
            ),
            instance=instance,
        )
    return CommandResult(
        ok=True,
        message=json.dumps(payload.data, ensure_ascii=True)
        if json_output
        else formatter(section_data, payload.data.get("window")),
        instance=instance,
    )


def _report_error(message: str, json_output: bool, code: str | None) -> str:
    return (
        json.dumps({"ok": False, "error": {"message": message, "code": code}})
        if json_output
        else message
    )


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


def statistics_run_activity(
    instance: ServerInstance,
    since: str | None,
    until: str | None,
    *,
    limit: int | None = None,
    offset: int = 0,
    all_rows: bool = False,
    json_output: bool = False,
) -> CommandResult:
    if (
        (limit is not None and not 1 <= limit <= 200)
        or not 0 <= offset < 2**63
        or (all_rows and offset)
    ):
        problem = (
            "--all starts at the beginning. Omit --offset."
            if all_rows and offset
            else "Use --limit 1–200 and a non-negative 64-bit --offset."
        )
        return CommandResult(
            False, _report_error(problem, json_output, "invalid_arguments"), instance, refused=True
        )
    params: dict[str, Any] = {"since": since, "until": until}
    if limit is not None:
        params["limit"] = limit
    if offset:
        params["offset"] = offset

    def invalid(message: str) -> CommandResult:
        return CommandResult(
            False, _report_error(message, json_output, "invalid_response"), instance
        )

    def command(start: int, count: int | None, *, as_json: bool = False) -> str:
        tokens = [
            "vbot",
            "statistics",
            "run-activity",
            "--since",
            str(since),
            "--until",
            str(until),
            "--offset",
            str(start),
        ]
        if count is not None:
            tokens.extend(("--limit", str(count)))
        if as_json:
            tokens.append("--json")
        return format_command((*tokens, *target_options(instance)))

    runs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    expected_total: int | None = None
    while True:
        payload = _rpc_call(instance, "statistics.run_activity", params)
        if not payload.ok:
            return CommandResult(
                False,
                _report_error(
                    payload.message, json_output, payload.failure.code if payload.failure else None
                ),
                instance,
                failure=payload.failure,
            )
        batch = payload.data.get("runs")
        total = payload.data.get("total_runs")
        if (
            not isinstance(batch, list)
            or type(total) is not int
            or total < 0
            or any(
                not isinstance(row, dict) or not isinstance(row.get("run_id"), str) for row in batch
            )
        ):
            return invalid("The server returned an invalid Run activity page.")
        if expected_total is not None and total != expected_total:
            return invalid(
                "The number of overlapping Runs changed while reading pages. Repeat the query."
            )
        expected_total = total
        remaining = max(0, total - offset - len(runs))
        more = len(batch) < remaining
        if (
            len(batch) > min(limit or 200, remaining)
            or (more and not batch)
            or ("truncated" in payload.data and payload.data["truncated"] is not more)
        ):
            return invalid("The server returned a Run activity page that disagrees with its total.")
        for row in batch:
            identity = (str(row.get("agent_id", "")), str(row.get("session_id", "")), row["run_id"])
            if identity in seen:
                return invalid(
                    "The overlapping Runs changed while reading pages. Repeat the query."
                )
            seen.add(identity)
        runs.extend(batch)
        if not all_rows or not more:
            break
        params["offset"] = offset + len(runs)

    def present(rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        following = offset + len(rows) if offset + len(rows) < total else None
        result = {**payload.data, "runs": rows}
        if limit is not None or offset or all_rows:
            result.update(offset=offset, next_offset=following, truncated=following is not None)
        if json_output:
            return json.dumps(result, ensure_ascii=True), result
        message = _format_overlapping_runs(result, result.get("window"))
        if following is not None:
            message += "\nNext: " + command(following, limit)
        return message, result

    message, result = present(runs)
    if (
        not all_rows
        and not json_output
        and (limit is not None or offset)
        and len(message) + 1 > PAGE_CHARACTERS
    ):
        if len(runs) > 1:
            count = fitting_count(
                len(runs), lambda n: len(present(runs[:n])[0]) + 1, PAGE_CHARACTERS
            )
            message, result = present(runs[:count])
        if len(message) + 1 > PAGE_CHARACTERS:
            message = "This Run exceeds the text page size. Read its full record: " + command(
                offset, 1, as_json=True
            )
            if (next_offset := result.get("next_offset")) is not None:
                message += "\nNext: " + command(next_offset, limit)
    return CommandResult(True, message, instance, data=result)


def _format_extensions(section: Section, window: object) -> str:
    owners = _dict_rows(section.get("extensions"))
    lines = ["extensions:", *_window_lines(window)]
    for owner in owners:
        activity = _mapping(owner.get("activity"))
        totals = _mapping(activity.get("totals"))
        lines.append(
            f"  {inline_text(owner.get('name'))}: groups={_int(owner.get('total_groups'))} "
            f"runs={_int(_mapping(activity.get('runs')).get('total'))} "
            f"tool_calls={_int(activity.get('tool_calls'))} errors={_int(activity.get('errors'))} "
            f"calls={_int(totals.get('calls'))} cost={_usd(totals.get('cost_usd'))}"
        )
    return "\n".join(lines if owners else [*lines, "  no Extension activity recorded"])


def _report_params(report_section: str, since: str | None, until: str | None) -> dict[str, Any]:
    """Request one report section, with a window bound only when it was given."""

    params: dict[str, Any] = {"sections": [report_section]}
    if since is not None:
        params["since"] = since
    if until is not None:
        params["until"] = until
    return params


# ---------------------------------------------------------------------------
# Section formatters - each renders one report section into plain text
# ---------------------------------------------------------------------------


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
        lines.append("previous window: none (all-time report; pass --since to compare)")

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
    "top_runs_share": lambda values: (
        f"the costliest 10% of Runs ({_int(values.get('runs'))}) hold "
        f"{_percent(values.get('share'))} of Run cost"
    ),
    "failed_attempt_burst": lambda values: (
        f"{_int(values.get('failed'))} failed Model requests in the hour from "
        f"{_text(values.get('hour_start'))}, most for {_text(values.get('model'))}"
    ),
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
        rows = [_breakdown_line(row, dimension) for row in _dict_rows(breakdowns.get(dimension))]
        lines.extend(rows[:_TOP_ROWS] or ["  no model calls recorded"])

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
        lines.append("previous window: none (all-time report; pass --since to compare)")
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


def _format_compactions(section: Section, window: object) -> str:
    lines = ["compactions:", *_window_lines(window)]
    lines.append(f"total compactions: {_int(section.get('total_compactions'))}")
    lines.append(f"sessions with compactions: {_int(section.get('sessions_with_compactions'))}")
    lines.append(
        "compactions per compacted session: "
        f"average={_number(section.get('average_per_compacted_session'))} "
        f"p50={_number(section.get('p50_per_compacted_session'))} "
        f"p95={_number(section.get('p95_per_compacted_session'))} "
        f"max={_int(section.get('max_per_session'))}"
    )

    reclaim = section.get("reclaim")
    if isinstance(reclaim, dict):
        lines.append(
            "estimated reclaimed tokens: "
            f"observations={_int(reclaim.get('observations'))} "
            f"total={_int(reclaim.get('total_tokens'))} "
            f"average={_number(reclaim.get('average_tokens'))} "
            f"p50={_number(reclaim.get('p50_tokens'))} "
            f"p95={_number(reclaim.get('p95_tokens'))}"
        )

    lines.append("")
    lines.append("by strategy:")
    lines.extend(
        _rows(
            section.get("by_strategy"),
            lambda row: f"  {_text(row.get('strategy'))}: {_int(row.get('compactions'))}",
            "  no compactions recorded",
        )
    )

    lines.append("")
    lines.append("most compacted sessions:")
    lines.extend(
        _rows(
            section.get("top_sessions"),
            lambda row: (
                f"  {_text(row.get('agent_id'))} {_text(row.get('session_id'))}: "
                f"compactions={_int(row.get('compactions'))} "
                f"estimated_reclaimed_tokens={_int(row.get('estimated_reclaimed_tokens'))} "
                f"last_compaction={_text(row.get('last_compaction'), missing=_MISSING)}"
            ),
            "  no compacted sessions",
        )
    )
    return "\n".join(lines)


def _format_errors(section: Section, window: object) -> str:
    lines = ["errors:", *_window_lines(window)]
    lines.append(f"total errors: {_int(section.get('total'))}")
    lines.append(
        f"failed model requests: {_int(section.get('failed_attempts'))} "
        "(by failure class: vbot statistics failures)"
    )
    lines.append(
        "attribution: persisted Run errors; provider/model use the last preceding "
        "Assistant Model step (proxy); failed model requests are failed attempts in "
        "the usage ledger, retried ones included; Tool rejections are separate "
        "(vbot statistics tools)"
    )
    for key, title in (
        ("by_kind", "by kind"),
        ("by_provider", "by provider"),
        ("by_model", "by model"),
        ("by_agent", "by agent"),
    ):
        lines.append("")
        lines.append(f"{title}:")
        lines.extend(_count_lines(section.get(key)))

    lines.append("")
    zone = _mapping(window).get("timezone")
    lines.append(f"by local hour ({_text(zone)}):")
    lines.extend(
        _rows(
            [row for row in _dict_rows(section.get("by_hour")) if _int(row.get("count"))],
            lambda row: f"  {_int(row.get('hour')):02d}: {_int(row.get('count'))}",
            "  no errors recorded",
            limit=24,
        )
    )
    return "\n".join(lines)


def _format_failures(section: Section, window: object) -> str:
    lines = ["failures:", *_window_lines(window)]
    lines.append(f"failed model requests: {_int(section.get('total'))}")
    lines.append(
        "attribution: failed, cancelled and interrupted attempts in the usage ledger, "
        "retried ones included; a failed attempt counts under its failure class "
        "(unknown: recorded without one); time to failure runs from dispatch to the "
        "outcome (timed: attempts with a measured duration)"
    )
    lines.append("")
    lines.append("by class:")
    lines.extend(
        _rows(
            section.get("by_class"),
            lambda row: (
                f"  {_text(row.get('key'))}: {_int(row.get('count'))} "
                f"avg_time_to_failure={_duration(row.get('avg_duration_ms'))} "
                f"(timed={_int(row.get('duration_calls'))}) "
                f"http={_key_counts(row.get('http_statuses'))} "
                f"providers={_key_counts(row.get('providers'))} "
                f"models={_key_counts(row.get('models'))}"
            ),
            "  no failed model requests",
        )
    )
    lines.append("")
    lines.append("worst hours (UTC):")
    lines.extend(
        _rows(
            section.get("hours"),
            lambda row: (
                f"  {_text(row.get('hour_start'))}: failed={_int(row.get('failed'))} "
                f"of calls={_int(row.get('calls'))} "
                f"classes={_key_counts(row.get('classes'))} "
                f"models={_key_counts(row.get('models'))} "
                f"agents={_key_counts(row.get('agents'))}"
            ),
            "  no failed model requests",
        )
    )
    return "\n".join(lines)


def _key_counts(entries: object) -> str:
    """``key:count`` pairs of a ranked ``{key, count}`` list; ``-`` when empty."""

    parts = [f"{_text(row.get('key'))}:{_int(row.get('count'))}" for row in _dict_rows(entries)]
    return ",".join(parts) if parts else _MISSING


def _count_lines(entries: object) -> list[str]:
    return _rows(
        entries,
        lambda row: f"  {_text(row.get('key'))}: {_int(row.get('count'))}",
        "  no errors recorded",
    )


def _format_tools(section: Section, window: object) -> str:
    lines = ["tools:", *_window_lines(window)]
    totals = _mapping(section.get("totals"))
    lines.append(
        f"calls: {_int(totals.get('calls'))} (accepted={_int(totals.get('accepted'))} "
        f"rejected={_int(totals.get('rejected'))} unknown={_int(totals.get('unknown'))}) "
        f"tools={_int(totals.get('tools'))} tool_time={_duration(totals.get('tool_ms'))}"
    )
    lines.append("latency: p50/p95 are approximate (from duration histograms)")
    lines.append("arguments: not read or included by Statistics")

    lines.append("")
    lines.append("tools:")
    lines.extend(
        _rows(
            section.get("tools"),
            lambda row: (
                f"  {_text(row.get('name'))}: calls={_int(row.get('calls'))} "
                f"rejected={_int(row.get('rejected'))} "
                f"({_percent(row.get('rejection_rate'))}) "
                f"p50={_duration(row.get('p50_ms'))} p95={_duration(row.get('p95_ms'))} "
                f"max={_duration(row.get('max_ms'))} total={_duration(row.get('total_ms'))} "
                f"time_share={_percent(row.get('time_share'))} "
                f"top_rejections={_codes(row.get('top_codes'))}"
            ),
            "  no tool calls recorded",
        )
    )

    lines.append("")
    lines.append("rejection codes:")
    lines.extend(
        _rows(
            section.get("rejection_codes"),
            lambda row: (
                f"  {_text(row.get('code'))}: {_int(row.get('count'))} "
                f"(tools: {_join(row.get('tools'))})"
            ),
            "  no rejections recorded",
        )
    )

    lines.append("")
    lines.append("by agent:")
    lines.extend(
        _rows(
            section.get("by_agent"),
            lambda row: (
                f"  {_text(row.get('agent_id'))}: calls={_int(row.get('calls'))} "
                f"rejected={_int(row.get('rejected'))} "
                f"tool_time={_duration(row.get('tool_ms'))}"
            ),
            "  no tool calls recorded",
        )
    )
    return "\n".join(lines)


def _codes(entries: object) -> str:
    rows = _dict_rows(entries)
    if not rows:
        return _MISSING
    return ",".join(f"{_text(row.get('code'))}:{_int(row.get('count'))}" for row in rows)


def _format_skills(section: Section, window: object) -> str:
    """Render evidence-backed Skill candidates separately from missing offer data."""

    lines = ["skills:", *_window_lines(window)]
    lines.append(f"total skills: {_int(section.get('total_skills'))}")
    lines.append(f"activated skills: {_int(section.get('used_skills'))}")
    lines.append(f"without offer conversion: {_int(section.get('offered_unactivated_skills'))}")
    lines.append(f"without offer data: {_int(section.get('skills_without_offer_data'))}")

    rows = _dict_rows(section.get("skills"))

    lines.append("")
    lines.append("without offer conversion:")
    lines.extend(_offered_unactivated_lines(rows))

    lines.append("")
    lines.append("without offer data:")
    lines.extend(_without_offer_data_lines(rows))

    lines.append("")
    lines.append("per skill:")
    lines.extend(_skill_usage_lines(rows))
    return "\n".join(lines)


def _offered_unactivated_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    candidates = [
        row
        for row in rows
        if _int(row.get("offered_sessions")) > 0
        and _int(row.get("activated_offered_sessions")) == 0
    ]
    if not candidates:
        return ["  no evidence-backed candidates"]
    return [f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]" for row in candidates]


def _without_offer_data_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    missing = [row for row in rows if _int(row.get("offered_sessions")) == 0]
    if not missing:
        return ["  all skills have offer data"]
    return [f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]" for row in missing]


def _skill_usage_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Per-Skill usage rows with conversion limited to observed offers."""

    if not rows:
        return ["  no skills recorded"]
    lines: list[str] = []
    for row in rows:
        lines.append(
            f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]: "
            f"offered={_int(row.get('offered_sessions'))} "
            f"activated={_int(row.get('activated_sessions'))} "
            f"activated_after_offer={_int(row.get('activated_offered_sessions'))} "
            f"offer_conversion={_number(row.get('usage_rate'))} "
            f"last_activated={_text(row.get('last_activated'), missing=_MISSING)}"
        )
    return lines


# ---------------------------------------------------------------------------
# Shared value/line helpers
# ---------------------------------------------------------------------------


def _window_lines(window: object) -> list[str]:
    """Echo the applied time window so ranked output is never read out of context."""

    if not isinstance(window, dict):
        return []
    since = window.get("since")
    until = window.get("until")
    if since is None and until is None:
        return ["window: all time"]
    return [
        f"window: since={_text(since, missing=_MISSING)} until={_text(until, missing=_MISSING)}"
    ]


def _rows(
    entries: object,
    render: Callable[[Mapping[str, Any]], str],
    empty: str,
    *,
    limit: int = _TOP_ROWS,
) -> list[str]:
    rows = _dict_rows(entries)
    if not rows:
        return [empty]
    return [render(row) for row in rows[:limit]]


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


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _dict_rows(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    return f"{value:.2f}"


def _percent(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    return f"{value * 100:.1f}%"


def _usd(value: object) -> str:
    """A USD amount; ``unknown`` when no request of the figure has a price."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unknown"
    return f"${value:.4f}"


def _duration(value: object) -> str:
    """Milliseconds as ``850ms``, ``12.3s``, ``4m05s`` or ``2h03m``; ``-`` when unknown."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    ms = round(value)
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    seconds = ms // 1000
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _text(value: object, *, missing: str = "?") -> str:
    if isinstance(value, str) and value:
        return value
    return missing


def _join(values: object) -> str:
    if not isinstance(values, list):
        return _MISSING
    parts = [item for item in values if isinstance(item, str) and item]
    return ", ".join(parts) if parts else _MISSING


# CLI section -> (path of the formatted object, formatter). The first path
# element selects the report section. Run activity's RPC returns its own root.
_SECTIONS: dict[str, tuple[tuple[str, ...], Formatter]] = {
    "run-activity": ((), _format_overlapping_runs),
    "activity": (("activity",), _format_activity),
    "extensions": (("extensions",), _format_extensions),
    "overview": (("overview",), _format_overview),
    "usage": (("usage",), _format_usage),
    "runs": (("runs",), _format_runs),
    "compactions": (("diagnostics", "compactions"), _format_compactions),
    "errors": (("runs", "errors"), _format_errors),
    "failures": (("diagnostics", "failed_attempts"), _format_failures),
    "tools": (("tools",), _format_tools),
    "skills": (("skills",), _format_skills),
}
