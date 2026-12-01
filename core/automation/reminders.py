"""Calendar entries with notifications delivered by their bound Automation jobs."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.automation import _cron_schedule
from core.automation._cron_jobs import MAX_EVENT_OFFSET_MINUTES, CronJobValidationError
from core.calendar import CalendarValidationError
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    from core.automation.cron import CronJob, CronService
    from core.calendar import CalendarEvent, CalendarService

REMINDER_PROMPT = "Remind the user about the calendar entry in the event details."


def reminder_offsets(kind: str, minutes: object) -> tuple[int, ...]:
    """Validate all offsets before either store is changed."""
    if kind not in {"event", "reminder"}:
        raise CalendarValidationError("kind must be event or reminder")
    if not isinstance(minutes, list) or any(
        type(n) is not int or not 0 <= n <= MAX_EVENT_OFFSET_MINUTES for n in minutes
    ):
        raise CalendarValidationError(
            f"reminder_minutes takes a list of whole minutes from 0 to {MAX_EVENT_OFFSET_MINUTES}"
        )
    # A standalone reminder always notifies at its own time.
    return tuple(dict.fromkeys(([0] if kind == "reminder" else []) + minutes))


async def create_with_reminders(
    calendar: CalendarService,
    cron: CronService,
    fields: dict[str, Any],
    minutes: tuple[int, ...],
    *,
    actor: str,
    job_fields: dict[str, Any],
) -> tuple[CalendarEvent, list[CronJob]]:
    """Create one entry and its bound notifications under the caller's reference lock."""

    await cron.load_projection(allow_degraded=False)

    async def bind(event: CalendarEvent) -> CronJob:
        return await cron.create_job(
            name=event.title[:80],
            prompt=REMINDER_PROMPT,
            schedule_type="event",
            event_id=event.id,
            event_edge="start",
            event_offset_minutes=-minutes[0],
            require_future_occurrence=True,
            additional_event_offsets=tuple(-n for n in minutes[1:]),
            actor=actor,
            **job_fields,
        )

    event, _ = await calendar.create_bound_event(bind, **fields, actor=actor)
    return event, cron.list_jobs(event_id=event.id)


def _calendar_rule(job: CronJob) -> str | None:
    """Represent conservative wall-clock and fixed-day schedules without approximation."""
    if job.schedule_type == "interval":
        days, remainder = divmod(job.interval_seconds or 0, 86400)
        if remainder == 0 and 1 <= days <= 1000:
            return f"FREQ=DAILY;INTERVAL={days}"
        return None
    parts = (job.cron_expression or "").split()
    if len(parts) != 5:
        return None
    minute, hour, month_day, month, weekday = parts
    if not minute.isdecimal() or not hour.isdecimal():
        return None
    # Cron uses OR between day-of-month and weekday. A single RRULE intersects
    # them. Exclude modifiers such as W, L and # before expanding lists/ranges.
    if month_day != "*" and weekday != "*":
        return None
    ordinary = r"(?:[0-9]+|[a-z]{3}|\*)(?:-(?:[0-9]+|[a-z]{3}))?(?:/[0-9]+)?"
    if not all(
        re.fullmatch(f"{ordinary}(?:,{ordinary})*", field, re.I)
        for field in (month_day, month, weekday)
    ):
        return None
    expanded, _ = _cron_schedule._cron_parser().croniter.expand(job.cron_expression)
    _, _, days, months, weekdays = expanded
    frequency = "DAILY"
    if days != ["*"]:
        frequency = "MONTHLY"
    elif weekdays != ["*"]:
        frequency = "WEEKLY"
    parts = [f"FREQ={frequency}"]
    if months != ["*"]:
        parts.append("BYMONTH=" + ",".join(map(str, months)))
    if days != ["*"]:
        parts.append("BYMONTHDAY=" + ",".join(map(str, days)))
    if weekdays != ["*"]:
        names = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
        parts.append("BYDAY=" + ",".join(names[d] for d in weekdays))
    return ";".join(parts)


def convertible_reminder(
    cron: CronService, job: CronJob, next_fire: str | None
) -> dict[str, Any] | None:
    """Return the exact future series, or None if any scheduling choice would be lost."""
    if (
        len(job.name) > 200
        or job.status not in {"active", "paused"}
        or job.owner
        or job.watch
        or job.schedule_type not in {"once", "interval", "cron"}
        or (job.schedule_type != "once" and job.remaining_runs is not None)
        or (
            job.last_attempt_at
            and (not job.last_completed_at or job.last_attempt_at > job.last_completed_at)
        )
    ):
        return None
    if job.status == "paused":
        next_fire = cron.next_fire_at(replace(job, status="active"))
    if not next_fire:
        return None
    start = datetime.fromisoformat(next_fire)
    if start.microsecond:
        return None
    fields: dict[str, Any] = {"title": job.name, "kind": "reminder", "start": next_fire}
    if job.schedule_type != "once":
        rule = _calendar_rule(job)
        if rule is None:
            return None
        fields["rrule"] = rule
    if job.schedule_type == "interval":
        fields["timezone"] = "UTC"
    elif job.schedule_type == "cron":
        # A gap-shifted first tick must retain its nominal hour for later occurrences.
        fields["timezone"] = cron.system_timezone_name()
        minute, hour, *_ = (job.cron_expression or "").split()
        local = start.astimezone(named_timezone(fields["timezone"]))
        if (local.hour, local.minute) != (int(hour), int(minute)):
            return None
    if not cron.ready_for_reminder_conversion(job):
        return None
    return fields


async def convert_to_reminder(
    calendar: CalendarService, cron: CronService, job_id: str, *, actor: str, operator: bool
) -> tuple[CalendarEvent, CronJob]:
    """Keep the job's id, instruction, delivery and history; replace only its trigger."""
    await cron.load_projection(allow_degraded=False)
    original = cron.get_job(job_id)
    if original.schedule_type == "event" and original.event_id:
        event = calendar.get_event(original.event_id)
        if event.kind == "reminder":
            return event, original
    first = cron.next_fire_at(original)
    fields = convertible_reminder(cron, original, first)
    if fields is None:
        raise CronJobValidationError("This job cannot be converted to an exact calendar reminder.")

    async def bind(event: CalendarEvent) -> CronJob:
        return await cron.update_job(
            job_id,
            schedule_type="event",
            event_id=event.id,
            event_edge="start",
            event_offset_minutes=0,
            expected_before_conversion=original,
            actor=actor,
            allowed_ssh_directory="operator" if operator else None,
        )

    return await calendar.create_bound_event(bind, **fields, actor=actor)
