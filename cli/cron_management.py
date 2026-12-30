"""Automation management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from cli._cron_output import (
    _cron_rpc_error,
    _format_job_operation,
    _format_job_row,
    _format_job_rows,
    _format_webhook_secret,
    _job_data,
)
from cli._cron_reports import cron_events as cron_events
from cli._cron_reports import cron_report as cron_report
from cli._cron_reports import cron_runs as cron_runs
from cli._pagination import list_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, record_fields
from cli.rpc_client import RpcPayload, public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_INCOMPLETE_LIST = "The Automation list is incomplete. Check Automation storage on the server."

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


def _applied_change(
    payload: RpcPayload,
    message: str,
    *,
    data: Mapping[str, Any],
    as_json: bool = False,
) -> CommandResult:
    """Keep the mutation's normal result and flag an unconfirmed directory sync."""
    warning = payload.data.get("durability_warning")
    attention: tuple[str, ...] = ()
    if isinstance(warning, str) and warning:
        warning = inline_text(warning)
        attention = (warning,)
        # retry-delivery already includes the warning in its raw JSON result.
        if not as_json:
            message += f"\nWarning: {warning}"
    return CommandResult(True, message, payload.instance, data=data, attention=attention)


def cron_create(instance: ServerInstance, fields: Mapping[str, Any]) -> CommandResult:
    """Create an automation via `automation.create` RPC."""

    payload = _rpc_call(instance, "automation.create", dict(fields))
    if not payload.ok:
        return payload.to_command_result()
    result = _applied_change(
        payload,
        _format_job_operation("created", payload.data),
        data=_job_data(payload.data),
    )
    if fields.get("schedule_type") in {"webhook", "task"}:
        return _new_webhook_secret(result, payload.data.get("id"))
    return result


def _jobs(instance: ServerInstance) -> tuple[list[Any], dict[str, Any]] | CommandResult:
    payload = _rpc_call(instance, "automation.list", {})
    if not payload.ok:
        return payload.to_command_result()
    jobs = payload.data.get("jobs")
    if not isinstance(jobs, list):
        return CommandResult(ok=False, message="RPC result missing jobs list", instance=instance)
    context = public_fields(payload.data, "system_timezone")
    if payload.data.get("catalog_incomplete") is True:
        context["incomplete"] = True
    return jobs, context


def cron_list(instance: ServerInstance) -> CommandResult:
    """Return formatted automation list output from `automation.list` RPC."""

    catalog = _jobs(instance)
    if isinstance(catalog, CommandResult):
        return catalog
    jobs, context = catalog
    return list_result(
        instance,
        jobs,
        lambda rows: _format_job_rows(rows, context.get("system_timezone")),
        incomplete_notice=_INCOMPLETE_LIST if context.get("incomplete") else None,
        project=lambda rows: {"jobs": rows, **context},
    )


def cron_show(instance: ServerInstance, job_id: str) -> CommandResult:
    """Read the complete saved job, including its prompt and execution state."""
    catalog = _jobs(instance)
    if isinstance(catalog, CommandResult):
        return catalog
    jobs, context = catalog
    incomplete = context.pop("incomplete", False)
    job = next((item for item in jobs if isinstance(item, dict) and item.get("id") == job_id), None)
    if job is None:
        if incomplete:
            return CommandResult(
                ok=False,
                message=f"Could not verify Automation {inline_text(job_id)}. {_INCOMPLETE_LIST}",
                instance=instance,
                data={"incomplete": True},
            )
        return CommandResult(
            ok=False,
            message=f"Automation not found: {inline_text(job_id)}.",
            instance=instance,
        )
    detail = {**job, **context}
    return CommandResult(
        ok=True,
        message=json.dumps(detail, ensure_ascii=True, indent=2),
        instance=instance,
        data=detail,
    )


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
    return _applied_change(payload, message, data=data)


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
    return _applied_change(
        payload,
        message,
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
    result = _applied_change(
        payload,
        _format_job_operation("updated", payload.data, fallback_id=job_id),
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
    return _applied_change(
        payload,
        f"deleted automation {inline_text(job_id)}",
        data={"id": job_id, "deleted": True},
    )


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
    return _applied_change(payload, message, data=payload.data, as_json=as_json)


def cron_enable(instance: ServerInstance, job_id: str) -> CommandResult:
    """Enable an automation via `automation.enable` RPC."""

    payload = _rpc_call(instance, "automation.enable", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return _applied_change(
        payload,
        _format_job_operation("enabled", payload.data, fallback_id=job_id),
        data=_job_data(payload.data),
    )


def cron_disable(instance: ServerInstance, job_id: str) -> CommandResult:
    """Disable an automation via `automation.disable` RPC."""

    payload = _rpc_call(instance, "automation.disable", {"id": job_id})
    if not payload.ok:
        return payload.to_command_result()
    return _applied_change(
        payload,
        _format_job_operation("disabled", payload.data, fallback_id=job_id),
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
        return replace(
            result, message=f"{result.message}\nNote: {note}", attention=(*result.attention, note)
        )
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
            attention=(*result.attention, note),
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
