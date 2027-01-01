"""Calendar entries with notifications delivered by their bound Automation jobs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from core.automation import _cron_schedule
from core.automation._cron_jobs import (
    MAX_EVENT_OFFSET_MINUTES,
    CronDurabilityError,
    CronJobValidationError,
)
from core.calendar import CalendarValidationError
from core.calendar.recurrence import is_event_year
from core.storage.errors import SettingsConflictError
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

    async def bind(event: CalendarEvent) -> CronDurabilityError | None:
        try:
            await cron.set_calendar_reminders(event, minutes, actor=actor, **job_fields)
        except CronDurabilityError as warning:
            # The jobs exist. Publish the event before reporting the uncertainty.
            return warning
        return None

    event, warning = await calendar.create_bound_event(bind, **fields, actor=actor)
    result = event, cron.list_jobs(event_id=event.id)
    if warning is not None:
        raise CronDurabilityError(*warning.job_ids, event_id=event.id, result=result) from warning
    return result


def _calendar_rule(job: CronJob, first: datetime) -> str | None:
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
    # RRULE starts at the resolved local instant. A skipped date can move a
    # Friday to Saturday without changing the hour, losing that very first fire.
    fields = (first.minute, first.hour, first.day, first.month, first.isoweekday() % 7)
    if first.second or any(
        allowed != ["*"] and value not in allowed
        for value, allowed in zip(fields, expanded, strict=True)
    ):
        return None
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


@lru_cache(maxsize=16)
def _date_line_gaps(zone: ZoneInfo) -> tuple[tuple[datetime, datetime], ...]:
    """Skipped wall-clock ranges large enough to collapse two fixed daily ticks.

    ZoneInfo has no public transition iterator. Use CPython's TZif reader with
    the same system-file / tzdata lookup as ZoneInfo. Seasonal POSIX tail
    rules cannot describe a one-off change of date line.
    """
    from zoneinfo import _common, _tzpath

    assert zone.key is not None
    path = _tzpath.find_tzfile(zone.key)
    with open(path, "rb") if path else _common.load_tzdata(zone.key) as data:
        _, transitions, *_ = _common.load_data(data)
    gaps = []
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for seconds in transitions:
        try:
            at = epoch + timedelta(seconds=seconds)
            start = (at - timedelta.resolution).astimezone(zone).replace(
                tzinfo=None
            ) + timedelta.resolution
            end = at.astimezone(zone).replace(tzinfo=None)
        except OverflowError:
            continue  # TZif can include sentinels outside the datetime range.
        if end - start >= timedelta(days=1):
            gaps.append((start, end))
    return tuple(gaps)


def _colliding_ticks(expression: str, first: datetime) -> bool:
    zone = first.tzinfo
    if not isinstance(zone, ZoneInfo):
        return False
    for start, end in _date_line_gaps(zone):
        if end <= first.replace(tzinfo=None):
            continue
        ticks = _cron_schedule._wall_ticks(expression, start - timedelta.resolution)
        skipped = next(ticks)
        if skipped < end and skipped + (end - start) == next(ticks):
            return True
    return False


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
            and (
                not job.last_completed_at
                or datetime.fromisoformat(job.last_attempt_at)
                > datetime.fromisoformat(job.last_completed_at)
            )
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
    zone = "UTC" if job.schedule_type == "interval" else cron.system_timezone_name()
    fields: dict[str, Any] = {
        "title": job.name,
        "kind": "reminder",
        "start": next_fire,
        "timezone": zone,
    }
    try:
        local = start.astimezone(named_timezone(zone))
    except OverflowError:
        return None
    if not is_event_year(local.year):
        return None
    if job.schedule_type != "once":
        rule = _calendar_rule(job, local)
        if rule is None:
            return None
        fields["rrule"] = rule
    # Calendar keeps distinct nominal occurrences even at an identical
    # instant; Cron advances past that instant after just one fire.
    if job.schedule_type == "cron" and _colliding_ticks(job.cron_expression or "", local):
        return None
    if not cron.ready_for_reminder_conversion(job):
        return None
    return fields


def reminder_revision(job_id: str, fields: dict[str, Any]) -> str:
    """Identify the offered Calendar schedule independently of unrelated job edits."""
    schedule = (job_id, fields["start"], fields.get("rrule"), fields["timezone"])
    return hashlib.sha256(json.dumps(schedule).encode()).hexdigest()


def checked_reminder(
    cron: CronService, job: CronJob, expected_revision: str | None
) -> dict[str, Any]:
    """Check the offer before staging the event and again at Cron publication."""
    fields = convertible_reminder(cron, job, cron.next_fire_at(job))
    if expected_revision is not None and (
        fields is None or reminder_revision(job.id, fields) != expected_revision
    ):
        raise SettingsConflictError(("automation.schedule",))
    if fields is None:
        raise CronJobValidationError("This job cannot be converted to an exact calendar reminder.")
    return fields


async def convert_to_reminder(
    calendar: CalendarService,
    cron: CronService,
    job_id: str,
    *,
    actor: str,
    operator: bool,
    expected_revision: str | None = None,
) -> tuple[CalendarEvent, CronJob]:
    """Keep the job's id, instruction, delivery and history; replace only its trigger."""
    await cron.load_projection(allow_degraded=False)
    original = cron.get_job(job_id)
    if original.schedule_type == "event" and original.event_id:
        event = calendar.get_event(original.event_id)
        if event.kind == "reminder":
            return event, original
    fields = checked_reminder(cron, original, expected_revision)

    async def bind(event: CalendarEvent) -> CronJob | CronDurabilityError:
        try:
            return await cron.update_job(
                job_id,
                schedule_type="event",
                event_id=event.id,
                event_edge="start",
                event_offset_minutes=0,
                expected_before_conversion=(original, reminder_revision(job_id, fields)),
                actor=actor,
                allowed_ssh_directory="operator" if operator else None,
            )
        except CronDurabilityError as warning:
            return warning

    event, bound = await calendar.create_bound_event(bind, **fields, actor=actor)
    if isinstance(bound, CronDurabilityError):
        raise CronDurabilityError(
            job_id, event_id=event.id, result=(event, bound.result)
        ) from bound
    return event, bound
