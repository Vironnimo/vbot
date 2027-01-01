"""Format Automation jobs, webhook secrets and RPC failures for the CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import RpcPayload, public_fields
from cli.server_management import CommandResult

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
        "notification_policy",
    )


def _cron_rpc_error(payload: RpcPayload, as_json: bool) -> CommandResult:
    result = payload.to_command_result()
    if as_json:
        error: dict[str, Any] = {"message": result.message}
        if result.failure is not None:
            error.update(code=result.failure.code, request_state=result.failure.request_state)
        return replace(result, message=json.dumps({"ok": False, "error": error}))
    return result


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


def _format_job_rows(jobs: Sequence[object], system_timezone: str | None) -> str:
    header = "automations:" if jobs else "no automations configured"
    if system_timezone:
        header += f" system_timezone={inline_text(system_timezone)}"
    lines = [header]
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
        f" session_id={inline_text(job['session_id'])}"
        if job.get("session_id")
        else f" session={job.get('session_rule') or 'new'}",
        *_format_execution(job),
        f" delivery={_format_delivery(job.get('delivery'))}",
        f" watch={_format_watch(job.get('watch'))}",
        *([f" last_check_error={job['last_check_error']}"] if job.get("last_check_error") else []),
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
    if "notification_policy" in job:
        fields.append(f" notification_policy={job['notification_policy']}")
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
    command = _string_or_default(watch.get("command"), "-")
    preview = inline_text(command.replace("\\", "\\\\"))
    return f"command[{_preview(preview)}]{runs}"


def _prompt_preview(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "-"
    return _preview(" ".join(value.split()))


def _preview(text: str) -> str:
    if len(text) <= _PROMPT_PREVIEW_LIMIT:
        return text
    return text[: _PROMPT_PREVIEW_LIMIT - 3] + "..."
