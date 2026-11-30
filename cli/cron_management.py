"""Automation management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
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


def cron_create(instance: ServerInstance, fields: Mapping[str, Any]) -> CommandResult:
    """Create an automation via `automation.create` RPC."""

    payload = _rpc_call(instance, "automation.create", dict(fields))
    if not payload.ok:
        return payload.to_command_result()
    message = _format_job_operation("created", payload.data)
    if fields.get("schedule_type") in {"webhook", "task"}:
        message += "\n" + _new_webhook_secret(instance, payload.data)
    return CommandResult(ok=True, message=message, instance=instance)


def cron_list(instance: ServerInstance) -> CommandResult:
    """Return formatted automation list output from `automation.list` RPC."""

    payload = _rpc_call(instance, "automation.list", {})
    if not payload.ok:
        return payload.to_command_result()
    jobs = payload.data.get("jobs")
    if not isinstance(jobs, list):
        return CommandResult(ok=False, message="RPC result missing jobs list", instance=instance)
    return CommandResult(ok=True, message=_format_job_rows(jobs), instance=instance)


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
            message=f"automation not found: {job_id}; use vbot automation list",
            instance=instance,
        )
    return CommandResult(
        ok=True, message=json.dumps(job, ensure_ascii=False, indent=2), instance=instance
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
    watch = changes.get("watch")
    if isinstance(watch, dict) and ("always" not in watch or len(watch) == 1):
        # The RPC replaces the whole watch: keep what this call does not name.
        stored, refusal = _stored_field(instance, job_id, "watch")
        if refusal is not None:
            return refusal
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
        changes["email"] = {**(stored_email or {}), **email}
    payload = _rpc_call(instance, "automation.update", {"id": job_id, **changes})
    if not payload.ok:
        return payload.to_command_result()
    message = _format_job_operation("updated", payload.data, fallback_id=job_id)
    if changes.get("schedule_type") in {"webhook", "task"}:
        message += "\n" + _new_webhook_secret(instance, {"id": job_id, **payload.data})
    return CommandResult(ok=True, message=message, instance=instance)


def _stored_field(
    instance: ServerInstance, job_id: str, name: str
) -> tuple[dict[str, Any] | None, CommandResult | None]:
    """The job's stored ``watch`` or ``email``, or the result that refuses the update."""
    shown = cron_show(instance, job_id)
    if not shown.ok:
        return None, shown
    value = json.loads(shown.message).get(name)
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
    return CommandResult(ok=True, message=f"deleted automation {job_id}", instance=instance)


def cron_retry_delivery(
    instance: ServerInstance, job_id: str, fields: Mapping[str, Any], *, as_json: bool = False
) -> CommandResult:
    """Retry the original snapshots or explicitly repair only their blocked platform bindings."""
    payload = _rpc_call(instance, "automation.retry_delivery", {"id": job_id, **fields})
    if not payload.ok:
        result = payload.to_command_result()
        if as_json:
            error: dict[str, Any] = {"message": result.message}
            if result.failure is not None:
                error.update(code=result.failure.code, request_state=result.failure.request_state)
            return replace(result, message=json.dumps({"ok": False, "error": error}))
        return result
    if as_json:
        message = json.dumps(payload.data, ensure_ascii=False, indent=2)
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
    return CommandResult(ok=True, message=message, instance=instance)


def cron_enable(instance: ServerInstance, job_id: str) -> CommandResult:
    """Enable an automation via `automation.enable` RPC."""

    payload = _rpc_call(instance, "automation.enable", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_job_operation("enabled", payload.data, fallback_id=job_id),
        instance=instance,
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
    )


def cron_secret(instance: ServerInstance, job_id: str, *, rotate: bool) -> CommandResult:
    """Show or replace a webhook job's secret via `automation.secret` or
    `automation.rotate_secret` RPC."""

    method = "automation.rotate_secret" if rotate else "automation.secret"
    payload = _rpc_call(instance, method, {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    if rotate:
        first = (
            f"replaced the secret of automation {job_id}; requests that send the old secret "
            "are refused from now on"
        )
    else:
        first = f"secret of automation {job_id}"
    return CommandResult(
        ok=True,
        message=f"{first}\n{_format_webhook_secret(job_id, payload.data)}",
        instance=instance,
    )


def _new_webhook_secret(instance: ServerInstance, job: Mapping[str, Any]) -> str:
    """The secret lines of a job that just became a webhook job."""
    job_id = _string_or_default(job.get("id"), "?")
    payload = _rpc_call(instance, "automation.secret", {"id": job_id})
    if not payload.ok:
        return (
            f"Note: the job's secret could not be read ({payload.message.rstrip('. ')}); "
            f"vbot automation secret {job_id} shows it."
        )
    return _format_webhook_secret(job_id, payload.data)


def _format_webhook_secret(job_id: str, data: Mapping[str, Any]) -> str:
    secret = _string_or_default(data.get("secret"), "?")
    webhook = data.get("webhook")
    webhook = webhook if isinstance(webhook, dict) else {}
    url = webhook.get("url")
    lines = []
    if isinstance(url, str) and url:
        reach = _WEBHOOK_REACH.get(str(webhook.get("reach")))
        lines.append(f"url: {url}" + (f" ({reach})" if reach else ""))
    else:
        path = _string_or_default(webhook.get("path"), f"/api/hooks/{job_id}")
        lines.append(f"url: {path} on vBot's server address")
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
    # ``builder@projekt`` and a bare identity target stays ``builder``; fall back
    # to the raw agent id for older payloads without ``target``.
    agent_id = _string_or_default(job.get("target"), _string_or_default(job.get("agent_id"), "?"))
    status = _string_or_default(job.get("status"), "?")
    schedule = _format_schedule(job)
    raw_remaining_runs = job.get("remaining_runs")
    if job.get("schedule_type") == "startup" and job.get("startup_mode") == "once":
        remaining_runs = "0" if status == "completed" else "1"
    elif isinstance(raw_remaining_runs, int):
        remaining_runs = str(raw_remaining_runs)
    else:
        remaining_runs = "1" if job.get("schedule_type") == "once" else "unlimited"
    next_fire_at = _string_or_default(job.get("next_fire_at"), "-")
    last_outcome = _string_or_default(job.get("last_outcome"), "-")
    prompt = _prompt_preview(job.get("prompt"))
    return record_fields(
        [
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
        ],
        separator="",
    )


def _format_execution(job: Mapping[str, Any]) -> list[str]:
    """The saved choices, including an explicit Workspace and Model default."""
    fields: list[str] = []
    if "working_project_id" in job:
        fields.append(f" working_project={job['working_project_id'] or 'Workspace'}")
    overrides = job.get("run_overrides")
    if isinstance(overrides, dict):
        if overrides.get("model"):
            fields.append(f" model={overrides['model']}")
        if overrides.get("thinking_effort_default"):
            fields.append(" thinking_effort=default")
        elif overrides.get("thinking_effort"):
            fields.append(f" thinking_effort={overrides['thinking_effort']}")
    rules = job.get("permission_rules")
    if isinstance(rules, dict):
        fields.append(f" permissions={json.dumps(rules, sort_keys=True)}")
    return fields


def _format_job_operation(action: str, job: Mapping[str, Any], *, fallback_id: str = "?") -> str:
    job_id = _string_or_default(job.get("id"), fallback_id)
    if set(job) <= {"id", "ok"}:
        return f"{action} automation {job_id}"
    name = _string_or_default(job.get("name"), _prompt_preview(job.get("prompt")))
    return f"{action} automation {name} ({job_id})\n{_format_job_row(job)}"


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
