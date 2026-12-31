"""Cron jobs bound to a calendar event: event times, owed occurrences and the Run's event note.

An event job runs once at every occurrence of its calendar event, at the
occurrence's start or end plus a signed offset. An occurrence whose due time
passed without a Run may still start late while its event needs it: until the
occurrence starts for a job due before it, until it ends for one due during
it, and for one due at or after its end until the event's next occurrence
starts; after the last occurrence, however late.

The calendar is read through :class:`EventCalendar`: an event by id and its
occurrences with each occurrence's changes applied.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, cast

from core.automation._cron_jobs import (
    MAX_EVENT_OFFSET_MINUTES,
    CronJob,
    CronJobValidationError,
    EventEdge,
    EventProgress,
    _parse_utc_timestamp,
)
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    from core.calendar import CalendarEvent, EventOccurrence

_EVENT_TIME = re.compile(r"^(start|end)(?:\s*([+-])\s*([1-9][0-9]*)\s*([mhd]))?$")
_UNIT_MINUTES = {"m": 1, "h": 60, "d": 24 * 60}
_ONE_DAY = timedelta(days=1)
_UTC_MIN = datetime.min.replace(tzinfo=UTC)
_UTC_MAX = datetime.max.replace(tzinfo=UTC)
EVENT_TIME_GRAMMAR = "start or end, optionally + or - a duration such as 'start - 30m'"


class EventCalendarRead(Protocol):
    """What event jobs read from the calendar.

    ``get_event`` raises ``CalendarEventNotFoundError`` for an unknown id and
    ``CalendarStorageError`` while the calendar cannot be read.
    """

    def get_event(self, event_id: str) -> CalendarEvent:
        """The event ``event_id``."""
        ...

    def iter_occurrences(self, event: CalendarEvent, after: datetime) -> Iterator[EventOccurrence]:
        """The occurrences of ``event`` that end after ``after``, in start order, lazily."""
        ...

    def system_timezone_name(self) -> str:
        """The zone whose local days all-day events span."""
        ...


class EventCalendar(EventCalendarRead, Protocol):
    """Live event catalog with change subscriptions."""

    def has_pending_binding(self) -> bool:
        """Whether a stored Calendar change needs the original job catalog for recovery."""
        ...

    def get_binding_event(self, event_id: str) -> CalendarEvent:
        """The target for admission checks, including one still being set up."""
        ...

    async def check_binding_removal(self, event_id: str) -> None:
        """Refuse removal of a binding needed to resolve a pending Calendar change."""
        ...

    async def load(self, *, allow_degraded: bool = False) -> None:
        """Load or recover the live event catalog off the Event Loop."""
        ...

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` after every calendar change; return an unsubscribe function."""
        ...


@dataclass(frozen=True, slots=True)
class EventDue:
    """One occurrence of an event job's event and when the job is due for it."""

    occurrence: EventOccurrence
    due_at: datetime
    """The UTC instant the job is due for the occurrence."""
    zone_name: str
    """The zone the occurrence's local times are in."""


def parse_event_time(value: object) -> tuple[EventEdge, int]:
    """Read an event time such as ``start - 30m``: the edge and the signed offset in minutes."""
    text = " ".join(value.split()).lower() if isinstance(value, str) else ""
    match = _EVENT_TIME.fullmatch(text)
    if match is None:
        raise CronJobValidationError(f"event time must be {EVENT_TIME_GRAMMAR}")
    edge, sign, count, unit = match.groups()
    try:
        minutes = int(count) * _UNIT_MINUTES[unit] if count else 0
    except ValueError as error:
        raise CronJobValidationError("event time offset must not exceed 31 days") from error
    if minutes > MAX_EVENT_OFFSET_MINUTES:
        raise CronJobValidationError("event time offset must not exceed 31 days")
    return cast(EventEdge, edge), -minutes if sign == "-" else minutes


def format_event_time(edge: str | None, offset_minutes: int | None) -> str:
    """The canonical event time of an edge and offset, such as ``start - 30m`` or ``end + 1d``."""
    offset = offset_minutes or 0
    if not offset:
        return edge or ""
    minutes = abs(offset)
    amount = f"{minutes}m"
    for unit in ("d", "h"):
        if minutes % _UNIT_MINUTES[unit] == 0:
            amount = f"{minutes // _UNIT_MINUTES[unit]}{unit}"
            break
    return f"{edge} {'-' if offset < 0 else '+'} {amount}"


def coverage(job: CronJob) -> datetime:
    """The boundary before which an event job owes no occurrence.

    Its creation, activation or schedule change, or the due time of the last
    occurrence it started a Run for. The boundary itself is covered too,
    except for unconsumed ids in matching ``event_progress``.
    """
    instants = [_parse_utc_timestamp(job.created_at, field_name="created_at")]
    if job.covered_until is not None:
        instants.append(_parse_utc_timestamp(job.covered_until, field_name="covered_until"))
    return max(instants)


def owed_occurrence(
    calendar: EventCalendarRead,
    event: CalendarEvent,
    job: CronJob,
    now: datetime,
    *,
    after: datetime | None = None,
) -> EventDue | None:
    """The earliest occurrence due at or before ``now`` that the job owes a Run.

    It came due after :func:`coverage`, or exactly there with a still-unconsumed
    id, and can still start late. ``after`` covers its whole boundary.
    """
    floor = coverage(job) if after is None else max(coverage(job), after)
    consumed = _consumed_at(job, floor)
    # A settled scan covers its whole boundary; a fire covers only its own id.
    include_boundary = consumed is not None and (after is None or after < floor)
    scan_after = _scan_start(floor, timedelta(microseconds=1)) if include_boundary else floor
    latest_start: datetime | None = None
    for occurrence, due_at in _dues_between(calendar, event, job, scan_after, now):
        if due_at == floor and consumed is not None and occurrence.id in consumed:
            continue
        if due_at < occurrence.end_utc:
            closes_at = (
                occurrence.start_utc if due_at < occurrence.start_utc else occurrence.end_utc
            )
            if closes_at <= now:
                continue
        else:
            # Each past post-event reminder expires at the next start strictly
            # after its due time. One scan serves all candidates in due order.
            if latest_start is None:
                latest_start = due_at
                for following in calendar.iter_occurrences(event, due_at):
                    if following.start_utc > now:
                        break
                    latest_start = max(latest_start, following.start_utc)
            if due_at < latest_start:
                continue
        return _event_due(calendar, event, occurrence, due_at)
    return None


def consume(job: CronJob, due: EventDue) -> None:
    """Record one occurrence without consuming other ids due at the same time."""
    consumed = _consumed_at(job, due.due_at) or ()
    stamp = due.due_at.isoformat()
    job.covered_until = stamp
    job.event_progress = EventProgress(due_at=stamp, occurrence_ids=(*consumed, due.occurrence.id))


def _consumed_at(job: CronJob, instant: datetime) -> tuple[str, ...] | None:
    progress = job.event_progress
    if (
        progress is None
        or coverage(job) != instant
        or _parse_utc_timestamp(progress.due_at, field_name="event_progress.due_at") != instant
    ):
        return None
    return progress.occurrence_ids


def next_due(
    calendar: EventCalendarRead, event: CalendarEvent, job: CronJob, after: datetime
) -> EventDue | None:
    """The occurrence the job is next due for strictly after ``after``; None after the last."""
    offset = _offset(job)
    best: tuple[EventOccurrence, datetime] | None = None
    for occurrence in calendar.iter_occurrences(event, _scan_start(after, offset)):
        # A later occurrence starts later, so it is due no earlier than this bound.
        if best is not None and offset >= best[1] - occurrence.start_utc:
            break
        edge = _edge(job, occurrence)
        if after - edge < offset <= _UTC_MAX - edge:
            due_at = edge + offset
            if best is None or due_at < best[1]:
                best = (occurrence, due_at)
    return None if best is None else _event_due(calendar, event, *best)


def dues_in_window(
    calendar: EventCalendarRead,
    event: CalendarEvent,
    job: CronJob,
    window_start: datetime,
    window_end: datetime,
    step: Callable[[], None],
) -> Iterator[EventDue]:
    """Stream due candidates for a bounded preview; the consumer sorts their due times."""
    # The due time can outlive the start of an occurrence already in progress.
    window_start = max(window_start, _parse_utc_timestamp(job.created_at, field_name="created_at"))
    if window_start >= window_end:
        return
    tick = timedelta(microseconds=1)
    offset = _offset(job)
    scan_start = _scan_start(window_start, tick + offset)
    occurrences = calendar.iter_occurrences(event, scan_start)
    while True:
        step()
        occurrence = next(occurrences, None)
        if occurrence is None or offset >= window_end - occurrence.start_utc:
            return
        edge = _edge(job, occurrence)
        if window_start - edge <= offset < window_end - edge:
            yield _event_due(calendar, event, occurrence, edge + offset)


def can_fire(
    calendar: EventCalendarRead, event: CalendarEvent, job: CronJob, now: datetime
) -> bool:
    """Whether the job can still start a Run for ``event``: an owed or a later occurrence.

    An inactive job owes nothing: enabling it covers what came due before.
    """
    if job.status == "active" and owed_occurrence(calendar, event, job, now) is not None:
        return True
    return next_due(calendar, event, job, now) is not None


def context_note(job: CronJob, due: EventDue) -> str:
    """The note before the Run's input that names the event the job is due for."""
    occurrence = due.occurrence
    names = f"event {occurrence.event_id}"
    if occurrence.recurring:
        names += f", occurrence {occurrence.id}"
    lines = [
        f"Cron job {job.id} is due ({format_event_time(job.event_edge, job.event_offset_minutes)})"
        f' for the calendar event "{occurrence.title}" ({names}).',
        f"Event time: {_event_time_text(due)} ({due.zone_name})",
    ]
    if occurrence.location:
        lines.append(f"Location: {occurrence.location}")
    if occurrence.description:
        lines.append(f"Description: {occurrence.description}")
    return "\n".join(lines)


def _dues_between(
    calendar: EventCalendarRead,
    event: CalendarEvent,
    job: CronJob,
    after: datetime,
    until: datetime,
) -> list[tuple[EventOccurrence, datetime]]:
    """The occurrences the job is due for in ``(after, until]``, by due time."""
    offset = _offset(job)
    found: list[tuple[EventOccurrence, datetime]] = []
    # An occurrence due after ``after`` ends after ``after - offset``.
    for occurrence in calendar.iter_occurrences(event, _scan_start(after, offset)):
        # Its due time and every later occurrence's lie beyond ``until``.
        if offset > until - occurrence.start_utc:
            break
        edge = _edge(job, occurrence)
        if after - edge < offset <= until - edge:
            found.append((occurrence, edge + offset))
    found.sort(key=lambda item: (item[1], item[0].start_utc, item[0].id))
    return found


def _scan_start(reference: datetime, offset: timedelta) -> datetime:
    """Subtract the event offset within the range Calendar can scan."""
    return reference - max(reference - _UTC_MAX, min(offset, reference - _UTC_MIN))


def _edge(job: CronJob, occurrence: EventOccurrence) -> datetime:
    return occurrence.start_utc if job.event_edge == "start" else occurrence.end_utc


def _offset(job: CronJob) -> timedelta:
    return timedelta(minutes=job.event_offset_minutes or 0)


def _event_due(
    calendar: EventCalendarRead, event: CalendarEvent, occurrence: EventOccurrence, due_at: datetime
) -> EventDue:
    zone_name = event.tz_name or calendar.system_timezone_name()
    return EventDue(occurrence=occurrence, due_at=due_at, zone_name=zone_name)


def _event_time_text(due: EventDue) -> str:
    occurrence = due.occurrence
    if occurrence.all_day:
        if occurrence.kind == "reminder":
            return occurrence.start
        last_day = date.fromisoformat(occurrence.end) - _ONE_DAY
        if last_day.isoformat() == occurrence.start:
            return f"{occurrence.start}, all day"
        return f"{occurrence.start} to {last_day.isoformat()}, all day"

    zone = named_timezone(due.zone_name)

    def local(instant: datetime) -> str:
        value = instant.astimezone(zone)
        return value.isoformat(timespec="seconds" if value.second else "minutes")

    start = local(occurrence.start_utc)
    if occurrence.kind == "reminder":
        return start
    return f"{start} to {local(occurrence.end_utc)}"
