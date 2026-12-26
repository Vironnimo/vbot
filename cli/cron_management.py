"""Automation management RPC commands for the vBot CLI."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from cli._pagination import encode_cursor, list_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import RpcPayload, public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

CRON_UPDATE_FLAGS = (
    "--agent",
    "--name",
    "--prompt",
    "--cron",
    "--every",
    "--at",
    "--event",
    "--webhook",
    "--on-startup",
    "--task",
    "--same-session",
    "--notification-policy",
    "--email",
    "--email-from",
    "--clear-email-from",
    "--email-subject",
    "--clear-email-subject",
    "--event-time",
    "--repeat",
    "--clear-repeat",
    "--session",
    "--clear-session",
    "--working-project",
    "--no-project",
    "--model",
    "--clear-model",
    "--thinking-effort",
    "--clear-thinking-effort",
    "--permissions",
    "--clear-permissions",
    "--status",
    "--deliver",
    "--watch",
    "--clear-watch",
    "--watch-runs",
)
_PROMPT_PREVIEW_LIMIT = 60
# Who can send requests to a webhook job's URL, by the reach the server reports.
_WEBHOOK_REACH = {
    "internet": "reachable from the internet",
    "network": "reachable from this computer and the home network",
    "computer": "reachable from this computer only",
}


def _job_data(job: Mapping[str, Any]) -> dict[str, Any]:
    return public_fields(
        job,
        "id",
        "target",
        "name",
        "agent_id",
        "project_id",
        "schedule_type",
        "schedule",
        "status",
        "next_fire_at",
        "remaining_runs",
        "event_id",
        "session_id",
        "session_rule",
    )


def cron_create(instance: ServerInstance, fields: Mapping[str, Any]) -> CommandResult:
    """Create an automation via `automation.create` RPC."""

    payload = _rpc_call(instance, "automation.create", dict(fields))
    if not payload.ok:
        return payload.to_command_result()
    result = CommandResult(
        True,
        _format_job_operation("created", payload.data),
        instance,
        data=_job_data(payload.data),
    )
    if fields.get("schedule_type") in {"webhook", "task"}:
        return _new_webhook_secret(result, payload.data.get("id"))
    return result


def cron_list(instance: ServerInstance) -> CommandResult:
    """Return formatted automation list output from `automation.list` RPC."""

    payload = _rpc_call(instance, "automation.list", {})
    if not payload.ok:
        return payload.to_command_result()
    jobs = payload.data.get("jobs")
    if not isinstance(jobs, list):
        return CommandResult(ok=False, message="RPC result missing jobs list", instance=instance)
    return list_result(instance, jobs, _format_job_rows, key="jobs")


def cron_show(instance: ServerInstance, job_id: str) -> CommandResult:
    """Read the complete saved job, including its prompt and execution state."""
    payload = _rpc_call(instance, "automation.list", {})
    if not payload.ok:
        return payload.to_command_result()
    jobs = payload.data.get("jobs")
    if not isinstance(jobs, list):
        return CommandResult(ok=False, message="RPC result missing jobs list", instance=instance)
    job = next((item for item in jobs if isinstance(item, dict) and item.get("id") == job_id), None)
    if job is None:
        return CommandResult(
            ok=False,
            message=f"Automation not found: {inline_text(job_id)}.",
            instance=instance,
        )
    return CommandResult(
        ok=True, message=json.dumps(job, ensure_ascii=True, indent=2), instance=instance, data=job
    )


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


def cron_mark_read(
    instance: ServerInstance, job_id: str, through: int | None, alert_at: str | None
) -> CommandResult:
    """Acknowledge only the requested Runs or the alert the operator saw."""
    if through is None and alert_at is None:
        return CommandResult(
            False,
            "Pass --through with a run_key from automation runs or --alert-at with "
            "unread_alert.at from automation show.",
            instance,
            refused=True,
        )
    if through is not None and through < 1:
        return CommandResult(
            False,
            "--through needs a positive run_key from automation runs.",
            instance,
            refused=True,
        )
    params: dict[str, Any] = {"id": job_id}
    if through is not None:
        params["through"] = through
    if alert_at is not None:
        params["alert_at"] = alert_at
    payload = _rpc_call(instance, "automation.mark_read", params)
    if not payload.ok:
        return payload.to_command_result()
    count = payload.data.get("marked_read")
    if type(count) is not int or count < 0:
        return CommandResult(
            False,
            "The server did not confirm the read count. Inspect the Automation before retrying.",
            instance,
        )
    message = f"Automation {inline_text(job_id)}: marked {count} Run notifications as read."
    data: dict[str, Any] = {"id": job_id, "marked_read": count}
    if alert_at is not None:
        remaining = payload.data.get("unread_alert_at")
        if "unread_alert_at" in payload.data and remaining is None:
            data["unread_alert_at"] = None
            message += " No alert remains unread."
        elif isinstance(remaining, str) and remaining:
            data["unread_alert_at"] = remaining
            message += f" The alert from {inline_text(remaining)} remains unread."
        else:
            message += " The server did not confirm the alert state. Check automation show."
    return CommandResult(True, message, instance, data=data)


def cron_convert_to_reminder(instance: ServerInstance, job_id: str) -> CommandResult:
    """Convert the job using the Calendar owner's exact schedule equivalence check."""
    payload = _rpc_call(instance, "automation.convert_to_reminder", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    event, job = payload.data.get("event"), payload.data.get("job")
    if (
        not isinstance(event, dict)
        or not event.get("id")
        or not isinstance(job, dict)
        or job.get("id") != job_id
    ):
        return CommandResult(
            False,
            "The server did not confirm the reminder and Automation ids. "
            "Inspect the Automation before retrying.",
            instance,
        )
    message = (
        f"Created reminder {inline_text(event['id'])} for Automation {inline_text(job_id)}."
        f"\n{_format_job_row(job)}"
    )
    return CommandResult(
        True,
        message,
        instance,
        data={
            "event_id": event["id"],
            "job": public_fields(job, "id", "name", "status", "schedule_type", "event_id"),
        },
    )


def cron_update(
    instance: ServerInstance,
    job_id: str,
    changes: Mapping[str, Any],
) -> CommandResult:
    """Update an automation via `automation.update` RPC."""

    if not changes:
        return CommandResult(
            ok=False,
            message=f"no automation fields provided; use one of: {', '.join(CRON_UPDATE_FLAGS)}",
            instance=instance,
            refused=True,
        )
    changes = dict(changes)
    trigger_base: dict[str, Any] = {}
    watch = changes.get("watch")
    if isinstance(watch, dict) and ("always" not in watch or len(watch) == 1):
        # The RPC replaces the whole watch: keep what this call does not name.
        stored, refusal = _stored_field(instance, job_id, "watch")
        if refusal is not None:
            return refusal
        trigger_base["watch"] = stored
        if len(watch) == 1 and "always" in watch:
            if stored is None:
                return CommandResult(
                    ok=False,
                    message=f"--watch-runs needs a watch, and automation {job_id} has none; add "
                    "--watch <command-or-url>. Nothing was changed.",
                    instance=instance,
                    refused=True,
                )
            changes["watch"] = {**stored, "always": watch["always"]}
        elif stored is not None and stored.get("always") is True:
            changes["watch"] = {**watch, "always": True}
    email = changes.get("email")
    if isinstance(email, dict) and set(email) != {"channel_id", "senders", "subject"}:
        # The RPC replaces the whole email trigger: keep what this call does not name.
        stored_email, refusal = _stored_field(instance, job_id, "email")
        if refusal is not None:
            return refusal
        if stored_email is None and "channel_id" not in email:
            return CommandResult(
                ok=False,
                message=f"--email-from and --email-subject narrow an email job, and automation "
                f"{job_id} runs on no mail; add --email <channel-id>. Nothing was changed.",
                instance=instance,
                refused=True,
            )
        trigger_base["email"] = stored_email
        changes["email"] = {**(stored_email or {}), **email}
    if trigger_base:
        changes["trigger_base"] = trigger_base
    payload = _rpc_call(instance, "automation.update", {"id": job_id, **changes})
    if not payload.ok:
        return payload.to_command_result()
    result = CommandResult(
        True,
        _format_job_operation("updated", payload.data, fallback_id=job_id),
        instance,
        data=_job_data(payload.data),
    )
    if changes.get("schedule_type") in {"webhook", "task"}:
        return _new_webhook_secret(result, job_id)
    return result


def _stored_field(
    instance: ServerInstance, job_id: str, name: str
) -> tuple[dict[str, Any] | None, CommandResult | None]:
    """The job's stored ``watch`` or ``email``, or the result that refuses the update."""
    shown = cron_show(instance, job_id)
    if not shown.ok:
        return None, shown
    value = shown.data.get(name) if isinstance(shown.data, dict) else None
    if not isinstance(value, dict):
        return None, None
    if name == "email":
        # The payload adds the mails' status to the trigger.
        value = {key: value[key] for key in ("channel_id", "senders", "subject") if key in value}
    return value, None


def cron_delete(instance: ServerInstance, job_id: str) -> CommandResult:
    """Delete an automation via `automation.delete` RPC."""

    payload = _rpc_call(instance, "automation.delete", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=f"deleted automation {inline_text(job_id)}",
        instance=instance,
        data={"id": job_id, "deleted": True},
    )


def _cron_rpc_error(payload: RpcPayload, as_json: bool) -> CommandResult:
    result = payload.to_command_result()
    if as_json:
        error: dict[str, Any] = {"message": result.message}
        if result.failure is not None:
            error.update(code=result.failure.code, request_state=result.failure.request_state)
        return replace(result, message=json.dumps({"ok": False, "error": error}))
    return result


def cron_retry_delivery(
    instance: ServerInstance, job_id: str, fields: Mapping[str, Any], *, as_json: bool = False
) -> CommandResult:
    """Retry the original snapshots or explicitly repair only their blocked platform bindings."""
    payload = _rpc_call(instance, "automation.retry_delivery", {"id": job_id, **fields})
    if not payload.ok:
        return _cron_rpc_error(payload, as_json)
    if as_json:
        message = json.dumps(payload.data, ensure_ascii=True, indent=2)
    else:
        if "delivery" in fields:
            message = (
                f"reselected destination for {payload.data.get('rebound_notifications', 0)} "
                f"blocked notifications of automation {inline_text(job_id)}\n"
                "Note: Other messages and the job's future destination were unchanged."
            )
        else:
            message = f"requested delivery retry for automation {inline_text(job_id)}"
        progress = payload.data.get("delivery_progress", {})
        message += "\n" + record_fields(
            [
                f"{name}={inline_text(progress.get(name, 0))}"
                for name in ("waiting", "uncertain", "platform_blocked")
            ]
        )
    return CommandResult(ok=True, message=message, instance=instance, data=payload.data)


def cron_enable(instance: ServerInstance, job_id: str) -> CommandResult:
    """Enable an automation via `automation.enable` RPC."""

    payload = _rpc_call(instance, "automation.enable", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_job_operation("enabled", payload.data, fallback_id=job_id),
        instance=instance,
        data=_job_data(payload.data),
    )


def cron_disable(instance: ServerInstance, job_id: str) -> CommandResult:
    """Disable an automation via `automation.disable` RPC."""

    payload = _rpc_call(instance, "automation.disable", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_job_operation("disabled", payload.data, fallback_id=job_id),
        instance=instance,
        data=_job_data(payload.data),
    )


def cron_secret(instance: ServerInstance, job_id: str, *, rotate: bool) -> CommandResult:
    """Show or replace a webhook job's secret via `automation.secret` or
    `automation.rotate_secret` RPC."""

    method = "automation.rotate_secret" if rotate else "automation.secret"
    payload = _rpc_call(instance, method, {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    if not isinstance(payload.data.get("secret"), str) or not payload.data["secret"]:
        return CommandResult(
            False,
            "The server returned no secret. Read the current secret before rotating it again.",
            instance,
        )
    if rotate:
        first = (
            f"replaced the secret of automation {inline_text(job_id)}; requests that send "
            "the old secret "
            "are refused from now on"
        )
    else:
        first = f"secret of automation {inline_text(job_id)}"
    return CommandResult(
        ok=True,
        message=f"{first}\n{_format_webhook_secret(job_id, payload.data)}",
        instance=instance,
        data={"id": job_id, **public_fields(payload.data, "secret", "webhook")},
    )


def _new_webhook_secret(result: CommandResult, job_id: object) -> CommandResult:
    """Keep the saved job and the outcome of reading its secret distinct."""
    if not isinstance(job_id, str) or not job_id or inline_text(job_id) != job_id:
        note = "The server returned no usable Automation id for reading its secret."
        return replace(result, message=f"{result.message}\nNote: {note}", attention=(note,))
    payload = _rpc_call(result.instance, "automation.secret", {"id": job_id})
    if (
        not payload.ok
        or not isinstance(payload.data.get("secret"), str)
        or not payload.data["secret"]
    ):
        command = format_command(
            ("vbot", "automation", "secret", job_id, *target_options(result.instance))
        )
        reason = payload.message if not payload.ok else "The response contained no secret."
        note = "The Automation was saved. Its secret could not be read."
        return replace(
            result,
            message=f"{result.message}\nNote: {note} {reason}\nNext: {command}",
            attention=(note,),
            failure=payload.failure,
        )
    return replace(
        result,
        message=result.message + "\n" + _format_webhook_secret(job_id, payload.data),
        data={
            **(result.data if isinstance(result.data, dict) else {}),
            **public_fields(payload.data, "secret", "webhook"),
        },
    )


def _format_webhook_secret(job_id: str, data: Mapping[str, Any]) -> str:
    secret = inline_text(data["secret"])
    webhook = data.get("webhook")
    webhook = webhook if isinstance(webhook, dict) else {}
    url = webhook.get("url")
    lines = []
    if isinstance(url, str) and url:
        reach = _WEBHOOK_REACH.get(str(webhook.get("reach")))
        lines.append(f"url: {inline_text(url)}" + (f" ({reach})" if reach else ""))
    else:
        path = _string_or_default(webhook.get("path"), f"/api/hooks/{job_id}")
        lines.append(f"url: {inline_text(path)} on vBot's server address")
    lines.append(f"secret: {secret}")
    if str(webhook.get("path", "")).startswith("/api/inputs/"):
        lines.append(
            'POST JSON containing "prompt" with Authorization: Bearer <secret>. '
            "GET status_url with the same secret for the result."
        )
    else:
        lines.append(
            f'Send each request as POST to url with the header "Authorization: Bearer {secret}", '
            "or enter secret as the secret of a GitHub webhook (X-Hub-Signature-256)."
        )
    if webhook.get("reach") in {"network", "computer"}:
        lines.append(
            "Note: services on the internet, such as GitHub, cannot reach this URL until the "
            "user opens vBot to the internet (vbot application access show)."
        )
    return "\n".join(lines)


def _format_job_rows(jobs: Sequence[object]) -> str:
    if not jobs:
        return "no automations configured"

    lines = ["automations:"]
    for job in jobs:
        lines.append(_format_job_row(job))
    return "\n".join(lines)


def _format_job_row(job: object) -> str:
    if not isinstance(job, dict):
        return "- invalid automation entry"

    job_id = _string_or_default(job.get("id"), "?")
    name = _string_or_default(job.get("name"), _prompt_preview(job.get("prompt")))
    # Prefer the server-provided address form so a project target shows as
    # ``builder@project`` and a bare identity target stays ``builder``; fall back
    # to the raw agent id for older payloads without ``target``.
    agent_id = _string_or_default(job.get("target"), _string_or_default(job.get("agent_id"), "?"))
    status = _string_or_default(job.get("status"), "?")
    schedule = _format_schedule(job)
    raw_remaining_runs = job.get("remaining_runs")
    if type(raw_remaining_runs) is int:
        remaining_runs = str(raw_remaining_runs)
    elif job.get("schedule_type") == "startup" and job.get("startup_mode") == "once":
        remaining_runs = "0" if status == "completed" else "1"
    else:
        remaining_runs = "1" if job.get("schedule_type") == "once" else "unlimited"
    next_fire_at = _string_or_default(job.get("next_fire_at"), "-")
    last_outcome = _string_or_default(job.get("last_outcome"), "-")
    prompt = _prompt_preview(job.get("prompt"))
    fields = [
        f"- name={name}",
        f" id={job_id}",
        f" agent={agent_id}",
        f" status={status}",
        f" schedule={schedule}",
        f" remaining_runs={remaining_runs}",
        f" next_fire_at={next_fire_at}",
        f" session={job.get('session_id') or job.get('session_rule') or 'new'}",
        *_format_execution(job),
        f" delivery={_format_delivery(job.get('delivery'))}",
        f" watch={_format_watch(job.get('watch'))}",
        f" last_outcome={last_outcome}",
        f" last_error={job.get('last_error') or '-'}",
        *_format_alert(job.get("unread_alert")),
        f" prompt={prompt}",
    ]
    return record_fields([inline_text(field) for field in fields], separator="")


def _format_execution(job: Mapping[str, Any]) -> list[str]:
    """The saved choices, including an explicit Workspace."""
    fields: list[str] = []
    if "working_project_id" in job:
        fields.append(f" working_project={job['working_project_id'] or 'Workspace'}")
    overrides = job.get("run_overrides")
    if isinstance(overrides, dict):
        if overrides.get("model"):
            fields.append(f" model={overrides['model']}")
        if overrides.get("thinking_effort"):
            fields.append(f" thinking_effort={overrides['thinking_effort']}")
    rules = job.get("permission_rules")
    if isinstance(rules, dict):
        fields.append(f" permissions={json.dumps(rules, sort_keys=True)}")
    return fields


def _format_job_operation(action: str, job: Mapping[str, Any], *, fallback_id: str = "?") -> str:
    job_id = _string_or_default(job.get("id"), fallback_id)
    if set(job) <= {"id", "ok"}:
        return f"{action} automation {inline_text(job_id)}"
    name = _string_or_default(job.get("name"), _prompt_preview(job.get("prompt")))
    return (
        f"{action} automation {inline_text(name)} ({inline_text(job_id)})\n{_format_job_row(job)}"
    )


def _format_schedule(job: Mapping[str, Any]) -> str:
    schedule_type = job.get("schedule_type")
    if schedule_type == "cron":
        return f"cron[{_string_or_default(job.get('cron_expression'), '?')}]"
    if schedule_type == "interval":
        return f"interval[{_string_or_default(job.get('schedule'), '?')}]"
    if schedule_type == "once":
        return f"once[{_string_or_default(job.get('run_at'), '?')}]"
    if schedule_type == "event":
        event_id = _string_or_default(job.get("event_id"), "?")
        return f"event[{event_id} {_string_or_default(job.get('schedule'), '?')}]"
    if schedule_type == "task":
        return "task from a program"
    if schedule_type == "startup":
        return f"on server start ({job.get('startup_mode')})"
    if schedule_type == "webhook":
        webhook = job.get("webhook")
        address = (webhook.get("url") or webhook.get("path")) if isinstance(webhook, dict) else None
        return f"webhook[{_string_or_default(address, '?')}]"
    if schedule_type == "email":
        return f"email[{_format_email(job.get('email'))}]"
    return "?"


def _format_email(email: object) -> str:
    """An email trigger as ``<channel> from=<senders> subject=<text>``."""
    if not isinstance(email, dict):
        return "?"
    parts = [_string_or_default(email.get("channel_id"), "?")]
    senders = email.get("senders")
    if isinstance(senders, list) and senders:
        parts.append("from=" + ",".join(str(sender) for sender in senders))
    if isinstance(email.get("subject"), str):
        parts.append("subject=" + json.dumps(email["subject"], ensure_ascii=False))
    waiting = email.get("waiting")
    if isinstance(waiting, int) and waiting:
        parts.append(f"mails_waiting={waiting}")
    return " ".join(parts)


def _format_delivery(delivery: object) -> str:
    if not isinstance(delivery, dict):
        return "none"
    kind = _string_or_default(delivery.get("kind"), "none")
    if kind != "chat":
        return kind
    target = " ".join(
        str(delivery[name])
        for name in ("channel_id", "platform_target", "thread_id")
        if delivery.get(name)
    )
    return f"chat[{target}]"


def _format_alert(alert: object) -> list[str]:
    """The unread alert of a job, only while it has one."""
    if not isinstance(alert, dict) or not isinstance(alert.get("message"), str):
        return []
    return [f" alert={alert['message']}"]


def _format_watch(watch: object) -> str:
    if not isinstance(watch, dict):
        return "-"
    runs = ",always" if watch.get("always") is True else ""
    if isinstance(watch.get("url"), str):
        return f"url[{watch['url']}]{runs}"
    return f"command[{_prompt_preview(watch.get('command'))}]{runs}"


def _prompt_preview(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "-"
    collapsed = " ".join(value.split())
    if len(collapsed) <= _PROMPT_PREVIEW_LIMIT:
        return collapsed
    return collapsed[: _PROMPT_PREVIEW_LIMIT - 3] + "..."
