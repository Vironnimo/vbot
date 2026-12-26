"""Read and page Automation reports, Calendar events and Run history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from cli._cron_output import _cron_rpc_error
from cli._pagination import encode_cursor
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, record_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_REPORT_TEXT_BUDGET = 10_000
_REPORT_PAGE_ROWS = 40


def _report_page(
    instance: ServerInstance,
    command: tuple[str, ...],
    headers: list[str],
    rows: list[tuple[tuple[str, ...], str]],
    cursor: dict[str, object] | None,
    limit: int | None,
    all_rows: bool,
) -> CommandResult:
    # Use the exact last row's identity, independent of refreshed counters and titles.
    # A fixed-size token leaves room for the full target even with long legacy ids.
    target = target_options(instance)

    def marker(key: tuple[str, ...]) -> str:
        data = json.dumps((target, command, key), ensure_ascii=True).encode("ascii")
        return hashlib.blake2s(data, digest_size=16).hexdigest()

    rows.sort(key=lambda row: row[0])
    if all_rows:
        return CommandResult(True, "\n".join([*headers, *(row for _, row in rows)]), instance)
    start = 0
    if cursor is not None:
        for index, (key, _) in enumerate(rows):
            if cursor == {"after": marker(key)}:
                start = index + 1
                break
        else:
            return CommandResult(
                False,
                "The cursor does not match this report or server. "
                "Use the previous page's Next command or start over without --cursor.",
                instance,
            )

    def next_line(after: str) -> str:
        tokens = (
            "vbot",
            "automation",
            *command,
            *(("--limit", str(limit)) if limit is not None else ()),
            "--cursor",
            encode_cursor({"after": after}),
            *target,
        )
        rendered = format_command(tokens)
        if len(rendered) > _REPORT_TEXT_BUDGET // 2 or inline_text(rendered) != rendered:
            return f"Continue this command with --cursor {encode_cursor({'after': after})}."
        return "Next: " + rendered

    lines = [*headers]
    clipped = "Note: A row is shortened. Use --json without --cursor for its full text."
    remaining = (
        _REPORT_TEXT_BUDGET - len("\n".join(headers)) - len(next_line("0" * 32)) - len(clipped) - 4
    )
    used = 0
    shortened = False
    for _, row in rows[start : start + (limit or _REPORT_PAGE_ROWS)]:
        if len(row) + 1 > remaining:
            if used:
                break
            row = row[: max(0, remaining - 4)] + "..."
            shortened = True
        lines.append(row)
        used += 1
        remaining -= len(row) + 1
    if shortened:
        lines.append(clipped)
    if start + used < len(rows):
        lines.append(next_line(marker(rows[start + used - 1][0])))
    return CommandResult(True, "\n".join(lines), instance)


def cron_report(
    instance: ServerInstance,
    command: str,
    cursor: dict[str, object] | None,
    as_json: bool,
    limit: int | None,
    all_rows: bool,
) -> CommandResult:
    """Show the operator's attention counts or the server's schedule projection."""
    payload = _rpc_call(instance, "automation." + command, {})
    if not payload.ok:
        return _cron_rpc_error(payload, as_json)
    data = payload.data
    lines: list[str] = []
    rows: list[tuple[tuple[str, ...], str]] = []
    if command == "activity":
        jobs = data.get("jobs")
        if (
            isinstance(jobs, dict)
            and all(isinstance(row, dict) for row in jobs.values())
            and type(data.get("notification_count")) is int
        ):
            lines.append(f"{data['notification_count']} Automation notifications.")
            for job_id, row in jobs.items():
                if row.get("notification_count") or row.get("unread_count") or row.get("alert_at"):
                    rows.append(
                        (
                            (job_id,),
                            record_fields(
                                [
                                    inline_text(job_id),
                                    *(
                                        f"{key}={inline_text(row.get(key))}"
                                        for key in (
                                            "notification_count",
                                            "unread_count",
                                            "read_through",
                                            "alert_at",
                                        )
                                    ),
                                ]
                            ),
                        )
                    )
    else:
        summary, upcoming = data.get("summary"), data.get("upcoming")
        if (
            isinstance(summary, dict)
            and all(isinstance(summary.get(key), dict) for key in ("day", "week"))
            and isinstance(upcoming, dict)
            and isinstance(upcoming.get("days"), list)
            and all(isinstance(row, dict) for row in upcoming["days"])
        ):
            lines.append(
                f"Automation overview at {inline_text(data.get('now'))}. "
                f"Running: {inline_text(summary.get('running'))}."
            )
            for label, period in (("Last 24 hours", "day"), ("Last 7 days", "week")):
                lines.append(
                    record_fields(
                        [
                            label,
                            *(
                                f"{key}={inline_text(summary[period].get(key))}"
                                for key in (
                                    "runs",
                                    "completed",
                                    "failed",
                                    "interrupted",
                                    "cancelled",
                                )
                            ),
                        ]
                    )
                )
            lines.append(
                f"Upcoming fires through {inline_text(upcoming.get('until'))}: "
                f"{len(upcoming['days'])} daily Automation entries."
            )
            for row in upcoming["days"]:
                count = inline_text(row.get("count")) + ("+" if row.get("capped") else "")
                rows.append(
                    (
                        (str(row.get("date")), str(row.get("job_id"))),
                        record_fields(
                            [
                                inline_text(row.get("job_id")),
                                inline_text(row.get("date")),
                                f"count={count}",
                                f"first={inline_text(row.get('first_fire_at'))}",
                            ]
                        ),
                    )
                )
            if all_rows and upcoming.get("incomplete") is not False:
                return _cron_error(
                    instance,
                    "The server did not confirm a complete schedule projection. "
                    "Read automation overview without --all to inspect the available data.",
                    as_json,
                    partial=data,
                )
            if upcoming.get("incomplete"):
                lines.append("Note: The schedule projection is incomplete.")
            timeline = data.get("timeline")
            if isinstance(timeline, dict) and timeline.get("runs_truncated"):
                history = format_command(
                    ("vbot", "automation", "runs", "--failed", *target_options(instance))
                )
                warning = f"The timeline omits older Runs. To check failures, run {history}"
                if all_rows:
                    return _cron_error(instance, warning, as_json, partial=data)
                lines.append(warning)
    if not lines:
        return _cron_error(
            instance, f"The server returned no valid Automation {command} report.", as_json
        )
    if as_json:
        return CommandResult(True, json.dumps(data, ensure_ascii=True), instance)
    return _report_page(instance, (command,), lines, rows, cursor, limit, all_rows)


def _cron_error(
    instance: ServerInstance,
    message: str,
    as_json: bool,
    *,
    refused: bool = False,
    partial: Mapping[str, Any] | None = None,
) -> CommandResult:
    if as_json:
        error: dict[str, Any] = {"ok": False, "error": {"message": message}}
        if partial is not None:
            error["result"] = partial
        message = json.dumps(error, ensure_ascii=True)
    return CommandResult(False, message, instance, refused=refused)


def cron_events(
    instance: ServerInstance,
    start: str,
    end: str,
    cursor: dict[str, object] | None,
    as_json: bool,
    limit: int | None,
    all_rows: bool,
) -> CommandResult:
    """Find the series id that an event-bound Automation requires."""
    payload = _rpc_call(instance, "calendar.window", {"from": start, "to": end})
    if not payload.ok:
        return _cron_rpc_error(payload, as_json)
    occurrences = payload.data.get("occurrences")
    if not isinstance(occurrences, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("event_id"), str)
        and isinstance(row.get("id"), str)
        for row in occurrences
    ):
        return _cron_error(
            instance, "The server returned no valid Calendar occurrence list.", as_json
        )
    reason = payload.data.get("calendar_incomplete_reason")
    if reason == "storage":
        guidance = "Some calendar data could not be read. Check calendar storage on this server."
    elif reason == "limit":
        guidance = "The calendar preview limit was reached. Use a smaller date range."
    else:
        guidance = (
            "Try a smaller date range for preview limits. "
            "If data is unavailable, check storage on this server."
        )
    if all_rows and (
        payload.data.get("calendar_incomplete") is not False
        or (as_json and payload.data.get("cron_incomplete") is not False)
    ):
        return _cron_error(
            instance,
            "The server did not confirm a complete projection for this window. "
            f"{guidance} Omit --all to inspect the available data.",
            as_json,
            partial=payload.data,
        )
    if as_json:
        return CommandResult(True, json.dumps(payload.data, ensure_ascii=True), instance)
    rows: list[tuple[tuple[str, ...], str]] = []
    lines = [f"Calendar occurrences: {len(occurrences)} in the requested window."]
    for row in occurrences:
        fields = [
            inline_text(row["event_id"]),
            inline_text(row.get("start")),
            inline_text(row.get("timezone") or payload.data.get("system_timezone")),
        ]
        if not row.get("all_day") and row.get("start_utc"):
            fields.append(f"start_utc={inline_text(row['start_utc'])}")
        fields.append(inline_text(row.get("title")))
        rows.append(
            (
                (str(row.get("start_utc") or row.get("start")), row["id"]),
                record_fields(fields),
            )
        )
    if payload.data.get("calendar_incomplete"):
        lines.append(f"Note: Some occurrences could not be shown. {guidance}")
    return _report_page(instance, ("events", start, end), lines, rows, cursor, limit, all_rows)


def cron_runs(
    instance: ServerInstance,
    job_id: str | None,
    before: int | None,
    limit: int,
    failed: bool,
    as_json: bool,
    all_pages: bool,
) -> CommandResult:
    """List recent completed Runs or the Runs of a single Automation."""
    error = None
    if not 1 <= limit <= 50 or (before is not None and before < 1):
        error = "--limit takes 1-50 and --before takes a positive run_key from the previous page."
    elif failed and job_id is not None:
        error = "--failed applies across all Automations. Omit the job id or omit --failed."
    if error:
        return _cron_error(instance, error, as_json, refused=True)
    params: dict[str, Any] = {"limit": limit}
    if before is not None:
        params["before"] = before
    if job_id is not None:
        params["id"] = job_id
    if failed:
        params["failed_only"] = True
    method = "automation.runs" if job_id is not None else "automation.recent_runs"
    rows: list[dict[str, Any]] = []
    seen = {before} if before is not None else set()
    previous: tuple[str, int] | None = None
    while True:
        payload = _rpc_call(instance, method, params)
        if not payload.ok:
            return _cron_rpc_error(payload, as_json)
        page = payload.data.get("runs")
        following = payload.data.get("next_before")
        if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
            return _cron_error(instance, "The server returned no valid Run history page.", as_json)
        if following is not None and (
            type(following) is not int
            or following < 1
            or not page
            or following != page[-1].get("run_key")
            or following in seen
        ):
            return _cron_error(
                instance, "The server returned an invalid Run history continuation.", as_json
            )
        if all_pages:
            if "next_before" not in payload.data and len(page) >= limit:
                return _cron_error(
                    instance,
                    "This server does not report whether older Runs exist. "
                    "Update the server to read all Runs.",
                    as_json,
                )
            for row in page:
                key = row.get("run_key")
                # The key breaks equal start times and need not decrease across different times.
                started = row.get("started_at", "")
                if (
                    type(key) is not int
                    or key < 1
                    or key in seen
                    or not isinstance(started, str)
                    or (previous is not None and (started, key) >= previous)
                ):
                    return _cron_error(
                        instance, "The server returned Run keys out of order.", as_json
                    )
                previous = (started, key)
                seen.add(key)
        rows.extend(page)
        if not all_pages or following is None:
            break
        before = following
        params = {**params, "before": before}
    if as_json:
        return CommandResult(
            True, json.dumps({**payload.data, "runs": rows}, ensure_ascii=True), instance
        )
    scope = f"for {inline_text(job_id)}" if job_id is not None else "across all Automations"
    kinds = "failed or interrupted" if failed else "completed" if job_id is None else "recorded"

    def next_command(key: int) -> str:
        command = (
            "vbot",
            "automation",
            "runs",
            *((job_id,) if job_id is not None else ()),
            *(("--failed",) if failed else ()),
            "--limit",
            str(limit),
            "--before",
            str(key),
            *target_options(instance),
        )
        rendered = format_command(command)
        if len(rendered) > _REPORT_TEXT_BUDGET // 2 or inline_text(rendered) != rendered:
            return f"Continue this command with --before {key}."
        return "Next: " + rendered

    shown: list[str] = []
    section = "" if all_pages else " on this page"
    header = f"{kinds} Runs {scope}{section}, newest first."
    note = "Note: A Run row is shortened. Use --json for its full fields."
    # SQLite Run keys fit a signed 64-bit integer, including for legacy Sessions.
    remaining = _REPORT_TEXT_BUDGET - len(header) - len(next_command(2**63 - 1)) - len(note) - 12
    shortened = False
    for index, row in enumerate(rows):
        agent = inline_text(row.get("agent_id"))
        if row.get("project_id"):
            agent += "@" + inline_text(row["project_id"])
        line = record_fields(
            [
                inline_text(row.get("run_id")),
                f"run_key={inline_text(row.get('run_key'))}",
                f"automation={inline_text(job_id or row.get('schedule_id'))}",
                f"agent={agent}",
                f"session={inline_text(row.get('session_id'))}",
                f"status={inline_text(row.get('status'))}",
                f"started={inline_text(row.get('started_at'))}",
                *([f"unread={'yes' if row['unread'] else 'no'}"] if "unread" in row else []),
            ]
        )
        if not all_pages and len(line) + 1 > remaining:
            if shown:
                following = rows[index - 1].get("run_key")
                if type(following) is not int or following < 1:
                    return _cron_error(
                        instance, "The Run page has no valid continuation key.", False
                    )
                break
            line = line[: max(0, remaining - 4)] + "..."
            shortened = True
        shown.append(line)
        remaining -= len(line) + 1
    lines = [f"{len(shown)} {header}", *shown]
    if shortened:
        lines.append(note)
    if following is not None:
        lines.append(next_command(following))
    return CommandResult(True, "\n".join(lines), instance)
