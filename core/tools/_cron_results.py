"""List and render cron jobs with saved settings, schedules and delivery choices."""

from __future__ import annotations

from datetime import datetime, tzinfo
from typing import TYPE_CHECKING

from core.automation.cron import CronDelivery
from core.projects import format_agent_address
from core.tools._cron_arguments import (
    DEDICATED_SESSION,
    REFUSAL_PREFIX,
    WATCH_RUNS_ALWAYS,
    WATCH_RUNS_FIELD,
    CronCallRefusedError,
    pinned_session_choice,
)
from core.tools._cron_run_options import execution_fields
from core.tools._programmatic_results import MAX_RESPONSE_BYTES, result_too_large
from core.tools.tools import (
    JsonObject,
    tool_success,
)
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    from core.automation.cron import CronJob, CronService

# Who can send requests to a webhook job's URL, by the reach Cron reports.
_WEBHOOK_REACH = {
    "internet": "the internet",
    "network": "this computer and the home network",
    "computer": "this computer only",
}


def _handle_list(
    cron_service: CronService, arguments: JsonObject, *, programmatic: bool
) -> JsonObject:
    if "id" in arguments:
        job = cron_service.get_job(arguments["id"])
        if "event_id" in arguments and job.event_id != arguments["event_id"]:
            raise CronCallRefusedError(
                f'{REFUSAL_PREFIX}job "{job.id}" does not belong to event '
                f'"{arguments["event_id"]}". Use id to inspect the job or event_id to list '
                "the event's jobs."
            )
        jobs = [job]
    else:
        jobs = cron_service.list_jobs(event_id=arguments.get("event_id"))
    if "status" in arguments:
        jobs = [job for job in jobs if job.status == arguments["status"]]
    zone = named_timezone(cron_service.system_timezone_name())
    data: JsonObject = {"jobs": len(jobs), "timezone": cron_service.system_timezone_name()}
    if "id" not in arguments and cron_service.catalog_incomplete:
        data["catalog_warning"] = (
            "Some saved jobs could not be read. "
            "Ask the user to check Automation storage before creating a replacement."
        )
    if jobs:
        blocks = []
        remaining = MAX_RESPONSE_BYTES
        for job in jobs:
            block = _job_block(
                cron_service, job, zone, full_prompt=programmatic or "id" in arguments
            )
            if programmatic:
                remaining -= len(block.encode("utf-8"))
                if remaining < 0:
                    return result_too_large()
            blocks.append(block)
        data["content"] = "\n\n".join(blocks)
    return tool_success(data)


def _email_detail(detail: str) -> str:
    """A CronService email message in the Tool's parameter names."""
    for stored, name in (
        ("email.channel_id", "email_channel"),
        ("email.senders", "email_from"),
        ("email.subject", "email_subject"),
    ):
        detail = detail.replace(stored, name)
    return detail


def cron_warning(uncertain: bool) -> dict[str, str]:
    if not uncertain:
        return {}
    return {
        "durability_warning": (
            "The change took effect, but a crash or power loss could undo it. "
            "Do not repeat the change. Ask the user to check server storage."
        )
    }


def _job_success(
    cron_service: CronService,
    job: CronJob,
    notes: list[str] | None = None,
    *,
    secret: str | None = None,
    uncertain: bool,
) -> JsonObject:
    data = _job_fields(cron_service, job, named_timezone(cron_service.system_timezone_name()))
    data.update(cron_warning(uncertain))
    if secret is not None:
        data["secret"] = secret
        data["authenticate"] = (
            f'Send each request as POST to url with the header "Authorization: Bearer {secret}", '
            "or enter secret as the secret of a GitHub webhook (X-Hub-Signature-256)."
        )
    if notes:
        data["note"] = " ".join(notes)
    return tool_success(data)


def _job_fields(cron_service: CronService, job: CronJob, zone: tzinfo) -> JsonObject:
    data: JsonObject = {
        "id": job.id,
        "name": job.name,
        "status": job.status,
        "schedule": _schedule_text(cron_service, job, zone),
    }
    if job.schedule_type == "event":
        event = cron_service.bound_event(job)
        data["event"] = job.event_id if event is None else f"{event.title} ({job.event_id})"
    webhook = cron_service.webhook_status(job)
    if webhook is not None:
        if webhook.error is not None:
            data["webhook_error"] = webhook.error
        data["url"] = webhook.url or f"{webhook.path} on vBot's server address"
        if webhook.reach is not None:
            data["reachable_from"] = _WEBHOOK_REACH[webhook.reach]
    if job.email is not None:
        data["email_channel"] = job.email.channel_id
        if job.email.senders:
            data["email_from"] = ", ".join(job.email.senders)
        if job.email.subject is not None:
            data["email_subject"] = job.email.subject
    # A one-time schedule is its own next run; webhook and email jobs have none.
    if job.schedule_type not in {"once", "webhook", "email", "task", "startup"}:
        data["next_run"] = _local_time(cron_service.next_fire_at(job), zone)
    if job.schedule_type == "event" and job.status == "active" and data["next_run"] is None:
        data["next_run"] = "none; no occurrence of the event lies ahead"
    data["target"] = format_agent_address(job.agent_id, job.project_id)
    if job.session_rule == "same":
        data["session"] = DEDICATED_SESSION
    if job.session_id:
        data["session"] = pinned_session_choice(job.session_id)
    data.update(execution_fields(job))
    data["deliver"] = _delivery_text(job.delivery)
    data["notification_policy"] = job.notification_policy
    if job.notifications:
        progress = job.delivery_progress()
        parts = [f"{progress['waiting']} waiting"]
        if progress["uncertain"]:
            parts.append(f"{progress['uncertain']} uncertain")
        if progress["platform_blocked"]:
            parts.append(f"{progress['platform_blocked']} blocked by the platform")
        if progress["last_delivered_at"]:
            parts.append(f"last delivered {_local_time(progress['last_delivered_at'], zone)}")
        if progress["error"]:
            parts.append(progress["error"])
        data["delivery_progress"] = ", ".join(parts)
    if job.schedule_type != "once" and job.remaining_runs is not None:
        data["repeat"] = job.remaining_runs
    if job.watch is not None:
        data["watch"] = job.watch.target
        if job.watch.always:
            data[WATCH_RUNS_FIELD] = WATCH_RUNS_ALWAYS
    if webhook is not None and webhook.last_received_at:
        data["last_request"] = _local_time(webhook.last_received_at, zone)
    if webhook is not None and webhook.waiting:
        data["requests_waiting"] = webhook.waiting
    mails = cron_service.email_status(job)
    if mails is not None and mails.last_received_at:
        data["last_mail"] = _local_time(mails.last_received_at, zone)
    if mails is not None and mails.waiting:
        data["mails_waiting"] = mails.waiting
    last_run = job.last_fired_at or job.last_attempt_at
    if last_run:
        data["last_run"] = _local_time(last_run, zone)
    if job.last_outcome:
        silent = job.last_outcome == "success" and job.last_run_silent
        data["last_outcome"] = "success (answered [SILENT])" if silent else job.last_outcome
    if error := job.reported_error:
        data["last_error"] = error
    if job.watch is not None and job.last_checked_at:
        data["last_check"] = _local_time(job.last_checked_at, zone)
    if job.watch is not None and job.last_check_error:
        data["last_check_error"] = job.last_check_error
    if job.consecutive_failures:
        data["failures_in_a_row"] = job.consecutive_failures
    return data


def _delivery_text(delivery: CronDelivery | None) -> str:
    if delivery is None or delivery.kind != "chat":
        return "none" if delivery is None else delivery.kind
    thread = f", thread {delivery.thread_id}," if delivery.thread_id else ""
    return f"chat {delivery.platform_target}{thread} of Channel {delivery.channel_id}"


def _job_block(cron_service: CronService, job: CronJob, zone: tzinfo, *, full_prompt: bool) -> str:
    fields = {
        key: value
        for key, value in _job_fields(cron_service, job, zone).items()
        if value is not None
    }
    if fields.get("notification_policy") == "all":
        del fields["notification_policy"]
    lines = [f"{key}: {value}" for key, value in fields.items()]
    if job.schedule_type in {"task", "startup"}:
        lines.append("Only the user can change this automation.")
        if job.schedule_type == "task":
            return "\n".join(lines)
    prompt_lines = job.prompt.splitlines() or [""]
    truncated = not full_prompt and (len(prompt_lines) > 1 or len(prompt_lines[0]) > 200)
    if not full_prompt:
        prompt_lines = [prompt_lines[0][:200]]
    lines.append("prompt: " + "\n  ".join(prompt_lines))
    if truncated:
        lines.append(
            f'note: prompt shortened; {{"action":"list","id":"{job.id}"}} shows it in full.'
        )
    if job.status == "failed" and job.schedule_type != "startup":
        lines.append(
            f"note: stopped after {'failed checks or runs' if job.watch else 'failed runs'}; "
            f'{{"action":"enable","id":"{job.id}"}} restarts it.'
        )
    return "\n".join(lines)


def _schedule_text(cron_service: CronService, job: CronJob, zone: tzinfo) -> str:
    if job.schedule_type == "once":
        return _local_time(job.run_at, zone) or ""
    return cron_service.format_schedule(job)


def _local_time(value: str | None, zone: tzinfo) -> str | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone).replace(microsecond=0).isoformat()
