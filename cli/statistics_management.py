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
from collections.abc import Callable
from typing import Any

from cli._pagination import PAGE_CHARACTERS, fitting_count
from cli._recovery import format_command, target_options
from cli._statistics_diagnostics import (
    _format_compactions,
    _format_errors,
    _format_failures,
    _format_skills,
    _format_tools,
)
from cli._statistics_format import Section as Section
from cli._statistics_usage import (
    _format_activity,
    _format_extensions,
    _format_overlapping_runs,
    _format_overview,
    _format_runs,
    _format_usage,
)
from cli.formatting import inline_text
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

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

    if section != "run-activity" and section not in _SECTIONS:
        return CommandResult(
            ok=False,
            message=f"unsupported statistics section: {section}",
            instance=instance,
            refused=True,
        )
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
    path, formatter = _SECTIONS[section]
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
                f"RPC result missing '{'.'.join(path)}' section",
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
    if all_rows:
        params["include_revision"] = True
    if limit is not None:
        params["limit"] = limit
    if offset:
        params["offset"] = offset

    def invalid(message: str) -> CommandResult:
        return CommandResult(
            False, _report_error(message, json_output, "invalid_response"), instance
        )

    page_limit = limit or 200

    def command(start: int, count: int, *, as_json: bool = False) -> str:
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
            "--limit",
            str(count),
        ]
        if as_json:
            tokens.append("--json")
        return format_command((*tokens, *target_options(instance)))

    runs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    expected_total: int | None = None
    expected_revision: str | None = None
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
            len(batch) > min(page_limit, remaining)
            or (more and not batch)
            or ("truncated" in payload.data and payload.data["truncated"] is not more)
        ):
            return invalid("The server returned a Run activity page that disagrees with its total.")
        if all_rows and (runs or more):
            revision = payload.data.get("revision")
            if not isinstance(revision, str) or not revision:
                return invalid("The server returned an invalid Run activity page.")
            if expected_revision is not None and revision != expected_revision:
                return invalid(
                    "The overlapping Runs changed while reading pages. Repeat the query."
                )
            expected_revision = revision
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
        result.pop("revision", None)
        if not json_output or limit is not None or offset or all_rows:
            result.update(offset=offset, next_offset=following, truncated=following is not None)
        if json_output:
            return json.dumps(result, ensure_ascii=True), result
        message = _format_overlapping_runs(result, result.get("window"))
        if following is not None:
            message += "\nNext: " + command(following, page_limit)
        return message, result

    message, result = present(runs)
    if not all_rows and not json_output and len(message) + 1 > PAGE_CHARACTERS:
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
                message += "\nNext: " + command(next_offset, page_limit)
    return CommandResult(True, message, instance, data=result)


def _report_params(report_section: str, since: str | None, until: str | None) -> dict[str, Any]:
    """Request one report section, with a window bound only when it was given."""

    params: dict[str, Any] = {"sections": [report_section]}
    if since is not None:
        params["since"] = since
    if until is not None:
        params["until"] = until
    return params


# CLI section -> (path of the formatted object, formatter). The first path
# element selects the report section.
_SECTIONS: dict[str, tuple[tuple[str, ...], Formatter]] = {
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
