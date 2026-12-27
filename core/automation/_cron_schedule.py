"""Pure Cron schedule parsing, normalization and occurrence projection."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from importlib import import_module
from types import ModuleType
from typing import cast

from core.automation._cron_events import format_event_time
from core.automation._cron_jobs import (
    CRON_EXPRESSION_FIELD_COUNT,
    MAX_EVENT_OFFSET_MINUTES,
    MIN_INTERVAL_SECONDS,
    CronJob,
    CronJobValidationError,
    CronOccurrence,
    ParsedSchedule,
    _as_utc,
    _format_duration,
    _parse_duration_seconds,
    _parse_iso_datetime,
    _parse_utc_timestamp,
)


def _cron_parser() -> ModuleType:
    try:
        return import_module("croniter")
    except ImportError as error:
        raise CronJobValidationError("Five-field Cron schedules require croniter") from error


def _cron_is_schedulable(expression: str, reference: datetime) -> bool:
    """Require deterministic valid syntax and a reachable fire within croniter's search horizon.

    croniter's random (``R``) and hashed (``H``) tokens are refused: they pick
    other times at every parse, so live scheduling, catch-up and projection
    would disagree. No month or weekday name starts with either letter.
    """
    if any(
        element[:1].upper() in {"H", "R"}
        for field in expression.split()
        for element in field.split(",")
    ):
        return False
    parser = _cron_parser()
    if not parser.croniter.is_valid(expression):
        return False
    try:
        parser.croniter(expression, reference).get_next(datetime)
    except parser.CroniterBadDateError:
        return False
    return True


def parse_schedule(
    timezone: tzinfo,
    now: datetime,
    schedule: str,
    *,
    reference_time: datetime | None = None,
) -> ParsedSchedule:
    """Parse the small agent-facing schedule language into persisted fields."""
    if not isinstance(schedule, str) or not schedule.strip():
        raise CronJobValidationError("schedule must be a non-empty string")

    normalized = " ".join(schedule.split())
    if normalized.casefold() == "webhook":
        return ParsedSchedule(schedule_type="webhook")
    if normalized.casefold() == "task":
        return ParsedSchedule(schedule_type="task")
    if normalized.casefold() == "startup":
        return ParsedSchedule(schedule_type="startup")
    if normalized.casefold() == "email":
        return ParsedSchedule(schedule_type="email")
    reference_utc = _as_utc(reference_time or now)

    relative_prefix, separator, duration_text = normalized.partition(" ")
    if separator and relative_prefix in {"in", "every"}:
        duration_seconds = _parse_duration_seconds(duration_text)
        try:
            first_fire_at = reference_utc + timedelta(seconds=duration_seconds)
        except OverflowError as error:
            raise CronJobValidationError("duration is too large") from error
        if relative_prefix == "in":
            return ParsedSchedule(
                schedule_type="once",
                run_at=first_fire_at.isoformat(),
            )
        return ParsedSchedule(
            schedule_type="interval",
            interval_seconds=duration_seconds,
            interval_anchor_at=reference_utc.isoformat(),
        )

    if len(normalized.split()) == CRON_EXPRESSION_FIELD_COUNT:
        if not _cron_is_schedulable(normalized, reference_utc.astimezone(timezone)):
            raise CronJobValidationError("schedule is not a valid five-field cron expression")
        return ParsedSchedule(schedule_type="cron", cron_expression=normalized)

    if "T" not in normalized and " " not in normalized:
        raise CronJobValidationError(
            "schedule must be an ISO 8601 timestamp, 'in <duration>', "
            "'every <duration>', a five-field cron expression, 'webhook' or 'email'"
        )
    try:
        parsed = _parse_iso_datetime(
            normalized,
            field_name="schedule",
            allow_naive=True,
        )
    except CronJobValidationError as error:
        raise CronJobValidationError(
            "schedule must be an ISO 8601 timestamp, 'in <duration>', "
            "'every <duration>', a five-field cron expression, 'webhook' or 'email'"
        ) from error
    return ParsedSchedule(schedule_type="once", run_at=_once_utc(parsed, timezone).isoformat())


# Earlier missed fires are counted up to this many; a count at the cap means "at least".
MAX_COUNTED_MISSED_FIRES = 100

# Schedule types whose fires no clock decides: calendar events, webhook requests and mails.
_UNTIMED_SCHEDULE_TYPES = frozenset(("event", "webhook", "email", "task", "startup"))


@dataclass(frozen=True, slots=True)
class OwedFire:
    """The most recent fire of a job that came due without starting a Run."""

    due_at: datetime
    """The UTC instant the fire was due."""
    earlier_missed: int = 0
    """Earlier owed fires it replaces, counted up to ``MAX_COUNTED_MISSED_FIRES``."""
    first_due_at: datetime | None = None
    """The UTC instant the first of those earlier fires was due."""


def owed_fire(timezone: tzinfo, now: datetime, job: CronJob) -> OwedFire | None:
    """Return the most recent fire due at or before ``now`` that no Run covers yet.

    Fires due at or before :func:`covered_until` are not owed: the job was
    created, activated, rescheduled, attempted or completed after them, or they
    were skipped. Several owed fires collapse into the most recent one. An event
    job's occurrences come from the calendar (``_cron_events``); a webhook job
    has no due times.
    """
    if (
        job.status != "active"
        or job.remaining_runs == 0
        or job.schedule_type in _UNTIMED_SCHEDULE_TYPES
    ):
        return None
    now_utc = _as_utc(now)
    if job.schedule_type == "once":
        run_at = _parse_run_at_utc(timezone, job)
        return OwedFire(due_at=run_at) if run_at <= now_utc else None
    after = covered_until(job)
    if job.schedule_type == "interval":
        return _owed_interval_fire(job, after, now_utc)
    if job.cron_expression is None:
        return None
    return _owed_cron_fire(timezone, job.cron_expression, after, now_utc)


def covered_until(job: CronJob) -> datetime:
    """The latest instant through which a recurring job owes no fire.

    A watching job's check covers its due time even when it starts no Run.
    """
    created = _parse_utc_timestamp(job.created_at, field_name="created_at")
    return max(created, _progress_until(job) or created)


def _progress_until(job: CronJob) -> datetime | None:
    """Coverage recorded after creation, including checks that started no Run."""
    instants = [
        _parse_utc_timestamp(value, field_name=field_name)
        for field_name, value in (
            ("covered_until", job.covered_until),
            ("last_attempt_at", job.last_attempt_at),
            ("last_completed_at", job.last_completed_at),
            ("last_checked_at", job.last_checked_at),
        )
        if value is not None
    ]
    return max(instants, default=None)


def _owed_interval_fire(job: CronJob, after: datetime, now_utc: datetime) -> OwedFire | None:
    if job.interval_seconds is None or job.interval_anchor_at is None:
        return None
    anchor = _parse_utc_timestamp(job.interval_anchor_at, field_name="interval_anchor_at")
    period = timedelta(seconds=job.interval_seconds)
    latest = (now_utc - anchor) // period
    if latest < 1:
        return None
    due_at = anchor + latest * period
    if due_at <= after:
        return None
    # Ticks are anchor + k * period for k >= 1, including a future anchor.
    first = max(1, (after - anchor) // period + 1)
    if first == latest:
        return OwedFire(due_at=due_at)
    return OwedFire(
        due_at=due_at,
        earlier_missed=min(latest - first, MAX_COUNTED_MISSED_FIRES),
        first_due_at=anchor + first * period,
    )


def _owed_cron_fire(
    timezone: tzinfo, expression: str, after: datetime, now_utc: datetime
) -> OwedFire | None:
    due_at = _previous_cron_fire_utc(timezone, expression, now_utc)
    if due_at is None or due_at <= after:
        return None
    first = _next_cron_fire_local(timezone, expression, after.astimezone(timezone))
    if first.astimezone(UTC) >= due_at:
        return OwedFire(due_at=due_at)
    earlier = 1
    cursor = _next_cron_fire_local(timezone, expression, first)
    while cursor.astimezone(UTC) < due_at and earlier < MAX_COUNTED_MISSED_FIRES:
        earlier += 1
        cursor = _next_cron_fire_local(timezone, expression, cursor)
    return OwedFire(due_at=due_at, earlier_missed=earlier, first_due_at=first.astimezone(UTC))


def _previous_cron_fire_utc(
    timezone: tzinfo, expression: str, reference_utc: datetime
) -> datetime | None:
    """Return the latest cron fire at or before ``reference_utc``, stepping wall-clock time.

    The mirror of :func:`_next_cron_fire_local`: a fire inside a spring-forward
    gap resolves to the shifted instant the live scheduler fires at. ``None``
    when croniter finds no earlier fire within its search horizon.
    """
    # Five-field ticks lie on the minute. Start one second into that minute
    # so an exact tick survives croniter's floating-point timestamps.
    reference_local = reference_utc.astimezone(timezone)
    wall_clock = reference_local.replace(tzinfo=None)
    if reference_local.fold:
        # During the repeated hour, later wall times in its first occurrence
        # have already elapsed. Include them in the search, then compare UTC.
        first_offset = reference_local.replace(fold=0).utcoffset()
        offset = reference_local.utcoffset()
        if first_offset is not None and offset is not None:
            wall_clock += first_offset - offset
    schedule = _wall_ticks(expression, wall_clock.replace(second=1), previous=True)
    prior_offset: timedelta | None = None
    latest: datetime | None = None
    try:
        while True:
            previous_local = next(schedule).replace(tzinfo=timezone)
            # Across a forward gap, wall-clock order need not be UTC order.
            # Keep looking until even the earlier offset cannot beat the best
            # tick (02:15 -> 02:45 can follow an ordinary 02:30 in Lord Howe).
            if (
                latest is not None
                and prior_offset is not None
                and previous_local.replace(tzinfo=UTC) - prior_offset <= latest
            ):
                return latest
            previous_utc = previous_local.astimezone(UTC)
            if previous_utc <= reference_utc:
                if latest is None:
                    # The due tick can precede a restart by days or months: the
                    # offset change must be checked there, not at the restart.
                    offset = previous_utc.astimezone(timezone).utcoffset()
                    prior_offset = (
                        (previous_utc - timedelta(days=1)).astimezone(timezone).utcoffset()
                    )
                    if offset is None or prior_offset is None or offset <= prior_offset:
                        return previous_utc
                latest = previous_utc if latest is None else max(latest, previous_utc)
    except OverflowError:
        return latest


def _wall_ticks(
    expression: str, wall_clock: datetime, *, previous: bool = False
) -> Iterator[datetime]:
    """Step a five-field schedule on a Gregorian cycle within the platform timestamp range."""
    shift = (wall_clock.year - 2000) // 400 * 400
    surrogate = wall_clock.replace(year=wall_clock.year - shift, microsecond=0)
    parser = _cron_parser()
    schedule = parser.croniter(expression, surrogate)
    step = schedule.get_prev if previous else schedule.get_next
    while True:
        try:
            tick = cast(datetime, step(datetime))
        except parser.CroniterBadDateError as error:
            raise OverflowError("No Cron tick within the search horizon") from error
        year = tick.year + shift
        if not datetime.min.year <= year <= datetime.max.year:
            raise OverflowError("Cron tick falls outside the datetime range")
        yield tick.replace(year=year)


def format_schedule(job: CronJob) -> str:
    """Return the canonical agent-facing schedule string for one job."""
    if job.schedule_type == "cron":
        return job.cron_expression or ""
    if job.schedule_type == "interval":
        return (
            f"every {_format_duration(job.interval_seconds)}"
            if job.interval_seconds is not None
            else ""
        )
    if job.schedule_type == "event":
        return format_event_time(job.event_edge, job.event_offset_minutes)
    if job.schedule_type in {"webhook", "email", "task", "startup"}:
        return job.schedule_type
    return job.run_at or ""


def _watch_retry_at(job: CronJob, now: datetime) -> datetime | None:
    if job.watch is None or not job.watch_retry_at:
        return None
    retry_at = _parse_utc_timestamp(job.watch_retry_at, field_name="watch_retry_at")
    return retry_at if retry_at >= now else None


def next_fire_at(
    timezone: tzinfo, now: datetime, job: CronJob, *, reference_time: datetime | None = None
) -> str | None:
    """Project the next UTC fire instant from the canonical schedule rules.

    An event job's next fire comes from the calendar (``_cron_events``); a
    webhook job has none.
    """
    if (
        job.status != "active"
        or job.remaining_runs == 0
        or job.schedule_type in _UNTIMED_SCHEDULE_TYPES
    ):
        return None
    if job.schedule_type == "once":
        return _parse_run_at_utc(timezone, job).isoformat()
    reference_utc = _as_utc(reference_time or now)
    retry = _watch_retry_at(job, reference_utc)
    if retry is not None:
        # An interval missed earlier in the wait still earns a check at retry.
        reference_utc = covered_until(job)
    if job.schedule_type == "interval":
        tick = _next_interval_fire_at(now, job, reference_time=reference_utc)
        if tick is None:
            return None
    elif job.cron_expression is not None:
        try:
            local = reference_utc.astimezone(timezone)
            tick = _next_cron_fire_local(timezone, job.cron_expression, local).astimezone(UTC)
        except OverflowError:
            return None
    else:
        return None
    return (max(tick, retry) if retry is not None else tick).isoformat()


def _next_cron_fire_local(
    timezone: tzinfo,
    expression: str,
    reference_local: datetime,
) -> datetime:
    """Return the next cron fire in ``timezone``, iterating local wall-clock time.

    croniter advances aware datetimes by a fixed offset, so a daylight-saving
    transition inside the step produces a spurious tick: a daily Expression asked
    after local midnight of a spring-forward day answers 23:00 that evening
    instead of the following midnight. Stepping naive wall-clock time and
    resolving the zone per tick keeps wall-clock schedules on their local time.
    A fire inside a spring-forward gap shifts forward by that gap; a fire
    inside a fall-back overlap resolves to its first occurrence. Already elapsed
    first occurrences are skipped while the clock repeats the overlapping hour.
    """
    wall_clock = reference_local.replace(tzinfo=None)
    reference_utc = reference_local.astimezone(UTC)
    schedule = _wall_ticks(expression, wall_clock)
    while True:
        next_local = next(schedule).replace(tzinfo=timezone)
        next_utc = next_local.astimezone(UTC)
        if next_utc > reference_utc:
            next_wall = next_local.replace(tzinfo=None)
            resolved_wall = next_utc.astimezone(timezone).replace(tzinfo=None)
            if resolved_wall > next_wall:
                # A gap tick can resolve after a later, valid wall-clock tick.
                # Find the end of the gap by bisection, then compare the first
                # scheduled tick after it. Later gap ticks cannot beat the
                # first one because they all use the same pre-transition offset.
                low, high = next_wall, resolved_wall
                while high - low > timedelta(microseconds=1):
                    middle = low + (high - low) // 2
                    resolved = middle.replace(tzinfo=timezone).astimezone(UTC).astimezone(timezone)
                    if resolved.replace(tzinfo=None) > middle:
                        low = middle
                    else:
                        high = middle
                after_gap = next(_wall_ticks(expression, high - timedelta(microseconds=1)))
                after_gap_utc = after_gap.replace(tzinfo=timezone).astimezone(UTC)
                if reference_utc < after_gap_utc < next_utc:
                    next_utc = after_gap_utc
            # Just after a forward jump, an earlier wall-clock tick can still
            # be in the future once shifted by the gap (02:30 -> 03:30).
            # Compare it with the ordinary next tick in UTC, including when
            # the gap is half an hour or a whole skipped date.
            offset = reference_local.utcoffset()
            prior_offset = (reference_utc - timedelta(days=1)).astimezone(timezone).utcoffset()
            if offset is not None and prior_offset is not None and offset > prior_offset:
                earlier_wall = wall_clock - (offset - prior_offset)
                earlier = earlier_wall.replace(tzinfo=timezone)
                resolved = earlier.astimezone(UTC).astimezone(timezone).replace(tzinfo=None)
                if resolved > earlier_wall:
                    gap_tick = next(_wall_ticks(expression, earlier_wall))
                    gap_utc = gap_tick.replace(tzinfo=timezone).astimezone(UTC)
                    if gap_tick < wall_clock and reference_utc < gap_utc < next_utc:
                        next_utc = gap_utc
            # Return the resolved wall time, so projection advances past a gap
            # exactly as the live scheduler does after the shifted fire.
            return next_utc.astimezone(timezone)


def _project_job_occurrences(
    timezone: tzinfo,
    job: CronJob,
    window_start: datetime,
    window_end: datetime,
    now_utc: datetime,
    step: Callable[[], None],
    next_tick: Callable[[CronJob, datetime], datetime],
) -> Iterator[CronOccurrence]:
    """Yield only proven ticks; recurrence work includes a finite budget's earlier ticks."""
    future_budget = job.remaining_runs
    if window_end > now_utc and (retry := _watch_retry_at(job, now_utc)) is not None:
        if window_start < now_utc:
            # A hold only changes the future half of a mixed window.
            yield from _project_job_occurrences(
                timezone, job, window_start, now_utc, now_utc, step, next_tick
            )
        if window_end <= retry:
            return
        if job.schedule_type == "cron":
            step()
        first_check = next_fire_at(timezone, now_utc, job)
        if first_check is None or (check := datetime.fromisoformat(first_check)) >= window_end:
            return
        if window_start <= check:
            yield CronOccurrence(
                job_id=job.id, name=job.name, fire_at_utc=check, schedule_type=job.schedule_type
            )
        if future_budget is not None:
            future_budget -= 1
            if future_budget == 0:
                return
        # A single check covers all skipped ticks including one exactly at retry.
        now_utc = check + timedelta(microseconds=1)
        window_start = max(window_start, now_utc)
    if future_budget is not None and job.schedule_type in ("interval", "cron"):
        # A preview may capture the very instant of a completed fire, or a
        # clock that moved back. Show covered ticks as history without spending
        # a remaining Run, even when counting ticks before the visible window.
        progress = _progress_until(job)
        if progress is not None and progress >= now_utc:
            now_utc = min(progress, window_end - timedelta.resolution) + timedelta.resolution
    if job.schedule_type == "interval":
        if future_budget is not None and window_start > now_utc:
            assert job.interval_anchor_at is not None and job.interval_seconds is not None
            anchor = _parse_utc_timestamp(job.interval_anchor_at, field_name="interval_anchor_at")
            period = timedelta(seconds=job.interval_seconds)
            first = max(1, -((anchor - now_utc) // period))
            stop = max(1, -((anchor - window_start) // period))
            future_budget = max(0, future_budget - (stop - first))
            if future_budget == 0:
                return
        ticks = _project_interval_ticks(job, window_start, window_end)
    elif job.schedule_type == "cron":
        scan_start = min(window_start, now_utc) if future_budget is not None else window_start
        ticks = _project_cron_ticks(timezone, job, scan_start, window_end, step, next_tick)
    elif job.schedule_type == "once":
        fire_at = _parse_run_at_utc(timezone, job)
        ticks = iter((fire_at,)) if window_start <= fire_at < window_end else iter(())
    else:
        return
    for tick in ticks:
        if tick >= now_utc and future_budget is not None:
            if future_budget == 0:
                return
            future_budget -= 1
        if tick >= window_start:
            yield CronOccurrence(
                job_id=job.id, name=job.name, fire_at_utc=tick, schedule_type=job.schedule_type
            )
        if future_budget == 0 and tick >= now_utc:
            return


def _project_interval_ticks(
    job: CronJob,
    window_start: datetime,
    window_end: datetime,
) -> Iterator[datetime]:
    if job.interval_seconds is None or job.interval_anchor_at is None:
        return
    anchor = _parse_utc_timestamp(
        job.interval_anchor_at,
        field_name="interval_anchor_at",
    )
    period = timedelta(seconds=job.interval_seconds)
    index = max(1, -((anchor - window_start) // period))
    if index * period >= window_end - anchor:
        return
    tick = anchor + index * period
    while tick < window_end:
        yield tick
        if window_end - tick <= period:
            return
        tick += period


def _project_cron_ticks(
    timezone: tzinfo,
    job: CronJob,
    window_start: datetime,
    window_end: datetime,
    step: Callable[[], None],
    next_tick: Callable[[CronJob, datetime], datetime],
) -> Iterator[datetime]:
    if job.cron_expression is None:
        return
    window_start = max(window_start, _parse_utc_timestamp(job.created_at, field_name="created_at"))
    if window_start >= window_end:
        return
    # get_next is exclusive; step back in UTC to include an exact window-start tick.
    cursor_local = (window_start - timedelta(microseconds=1)).astimezone(timezone)
    while True:
        step()
        try:
            fire_local = next_tick(job, cursor_local)
        except OverflowError:
            return
        next_utc = fire_local.astimezone(UTC)
        if next_utc >= window_end:
            break
        if next_utc >= window_start:
            yield next_utc
        cursor_local = fire_local


def _parse_run_at_utc(timezone: tzinfo, job: CronJob) -> datetime:
    if job.run_at is None:
        raise CronJobValidationError("run_at is required for once jobs")

    parsed = _parse_iso_datetime(job.run_at, field_name="run_at", allow_naive=True)
    return _once_utc(parsed, timezone)


def _once_utc(parsed: datetime, timezone: tzinfo) -> datetime:
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    try:
        return parsed.astimezone(UTC)
    except OverflowError as error:
        raise CronJobValidationError("once schedule is outside the UTC datetime range") from error


def _next_interval_fire_at(
    now: datetime,
    job: CronJob,
    *,
    reference_time: datetime | None = None,
) -> datetime | None:
    if job.interval_seconds is None or job.interval_anchor_at is None:
        raise CronJobValidationError(
            "interval_seconds and interval_anchor_at are required for interval jobs"
        )
    reference_utc = _as_utc(reference_time or now)
    anchor_utc = _parse_utc_timestamp(
        job.interval_anchor_at,
        field_name="interval_anchor_at",
    )
    period = timedelta(seconds=job.interval_seconds)
    elapsed_intervals = max(0, (reference_utc - anchor_utc) // period)
    offset = (elapsed_intervals + 1) * period
    if offset > datetime.max.replace(tzinfo=UTC) - anchor_utc:
        return None
    return anchor_utc + offset


class ScheduleFieldError(CronJobValidationError):
    """Name the stored field for catalog diagnostics, independent of the error text."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def normalize_job_schedule(timezone: tzinfo, now: datetime, job: CronJob) -> None:
    if job.schedule_type != "email":
        job.email = None
    elif job.email is None:
        raise ScheduleFieldError(
            "email", "an email schedule needs email.channel_id: the email Channel"
        )
    if job.schedule_type == "event":
        _normalize_event_schedule(job)
        return
    job.event_id = None
    job.event_edge = None
    job.event_offset_minutes = None
    if job.schedule_type in {"webhook", "email", "task", "startup"}:
        job.cron_expression = None
        job.interval_seconds = None
        job.interval_anchor_at = None
        job.run_at = None
        return
    if job.schedule_type == "cron":
        if not isinstance(job.cron_expression, str) or not job.cron_expression.strip():
            raise ScheduleFieldError("cron_expression", "cron_expression is required for cron jobs")
        normalized_expression = job.cron_expression.strip()
        if len(normalized_expression.split()) != CRON_EXPRESSION_FIELD_COUNT:
            raise ScheduleFieldError(
                "cron_expression",
                f"cron_expression must contain exactly {CRON_EXPRESSION_FIELD_COUNT} fields "
                "(minute hour day-of-month month day-of-week)",
            )
        if not _cron_is_schedulable(normalized_expression, now.astimezone(timezone)):
            raise ScheduleFieldError("cron_expression", "cron_expression is invalid")
        job.cron_expression = normalized_expression
        job.interval_seconds = None
        job.interval_anchor_at = None
        job.run_at = None
        return

    if job.schedule_type == "interval":
        if (
            isinstance(job.interval_seconds, bool)
            or not isinstance(job.interval_seconds, int)
            or job.interval_seconds < MIN_INTERVAL_SECONDS
            or job.interval_seconds % MIN_INTERVAL_SECONDS != 0
        ):
            raise ScheduleFieldError(
                "interval_seconds",
                "interval_seconds must be a whole number of minutes "
                f"({MIN_INTERVAL_SECONDS} seconds or more)",
            )
        if not isinstance(job.interval_anchor_at, str) or not job.interval_anchor_at.strip():
            raise ScheduleFieldError(
                "interval_anchor_at", "interval_anchor_at is required for interval jobs"
            )
        try:
            anchor_utc = _parse_utc_timestamp(
                job.interval_anchor_at.strip(), field_name="interval_anchor_at"
            )
        except CronJobValidationError as error:
            raise ScheduleFieldError("interval_anchor_at", str(error)) from error
        job.interval_anchor_at = anchor_utc.isoformat()
        try:
            _first_fire_at = anchor_utc + timedelta(seconds=job.interval_seconds)
        except OverflowError as error:
            raise ScheduleFieldError("interval_seconds", "interval_seconds is too large") from error
        job.cron_expression = None
        job.run_at = None
        return

    if not isinstance(job.run_at, str) or not job.run_at.strip():
        raise ScheduleFieldError("run_at", "run_at is required for once jobs")
    if job.remaining_runs is None:
        job.remaining_runs = 1
    if job.remaining_runs not in {0, 1}:
        raise ScheduleFieldError("remaining_runs", "once jobs require repeat to be 1")
    job.run_at = job.run_at.strip()
    try:
        job.run_at = _parse_run_at_utc(timezone, job).isoformat()
    except CronJobValidationError as error:
        raise ScheduleFieldError("run_at", str(error)) from error
    job.cron_expression = None
    job.interval_seconds = None
    job.interval_anchor_at = None


def _normalize_event_schedule(job: CronJob) -> None:
    """Check an event job's binding; the event itself is checked against the calendar."""
    if not isinstance(job.event_id, str) or not job.event_id.strip():
        raise ScheduleFieldError("event_id", "event_id is required for event jobs")
    job.event_id = job.event_id.strip()
    if job.event_edge not in ("start", "end"):
        raise ScheduleFieldError("event_edge", "event_edge must be start or end")
    offset = job.event_offset_minutes
    if offset is None:
        job.event_offset_minutes = 0
    elif (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or abs(offset) > MAX_EVENT_OFFSET_MINUTES
    ):
        raise ScheduleFieldError(
            "event_offset_minutes", "event_offset_minutes must be a whole number within 31 days"
        )
    if job.remaining_runs is not None:
        raise ScheduleFieldError(
            "remaining_runs",
            "repeat is not available for a job bound to a calendar event: "
            "it runs at every occurrence of the event",
        )
    job.cron_expression = None
    job.interval_seconds = None
    job.interval_anchor_at = None
    job.run_at = None
