"""Expand calendar events into occurrences: in a window, or lazily from an instant on.

Pure functions of an event and the server zone (which places all-day days).
A repeating event's occurrences come from its rule, minus removed occurrences,
with each occurrence's changes applied; a changed occurrence may also start
far from its original start.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from core.calendar._events import CalendarEvent, EventOccurrence, occurrence_id
from core.calendar._time import _resolve_zone, span_length
from core.calendar.recurrence import build_rule, resolve_local_span

if TYPE_CHECKING:
    from dateutil.rrule import rrulebase

# Rule starts this much before a window still reach into it through their length.
_MARGIN = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class _Series:
    """An event read for expansion: anchor, length, zone and rule."""

    event: CalendarEvent
    zone: tzinfo | None
    system_tz: tzinfo
    start: datetime
    length: timedelta
    rule: rrulebase | None
    exdates: frozenset[str]


def event_series(event: CalendarEvent, system_tz: tzinfo) -> _Series:
    """Read ``event`` for expansion; raises CalendarValidationError for an unusable record."""
    zone = None if event.tz_name is None else _resolve_zone(event.tz_name)
    start = local_time(event.start)
    length = span_length(event.start, event.end, event.start_utc, event.end_utc)
    rule = None if event.rrule is None else build_rule(event.rrule, start, zone, event.start_utc)
    return _Series(event, zone, system_tz, start, length, rule, frozenset(event.exdates))


def local_time(text: str) -> datetime:
    """A stored start, end or key as a naive datetime: midnight for a date."""
    return datetime.fromisoformat(text)


def occurrence_key(moment: datetime, *, all_day: bool) -> str:
    """The stored form of a naive local start: a date, or a time to the second."""
    if all_day:
        return moment.date().isoformat()
    return moment.replace(microsecond=0).isoformat()


def iter_occurrences(
    event: CalendarEvent, after: datetime, system_tz: tzinfo
) -> Iterator[EventOccurrence]:
    """Yield spans extending past the lower bound and reminders due at or after it."""
    series = event_series(event, system_tz)
    if series.rule is None:
        single = _occurrence(series, series.start, None)
        if _visible_after(single, after, system_tz):
            yield single
        return
    moved = [item for item in _moved_occurrences(series) if _visible_after(item, after, system_tz)]
    yield from heapq.merge(
        _rule_occurrences(series, after),
        sorted(moved, key=lambda item: (item.start_utc, item.id)),
        key=lambda item: (item.start_utc, item.id),
    )


def _visible_after(item: EventOccurrence, after: datetime, system_tz: tzinfo) -> bool:
    if item.kind == "reminder":
        # A removed local day has no midnight at which to deliver a date-only reminder.
        return item.start_utc >= after and (
            not item.all_day
            or item.start_utc.astimezone(system_tz).date().isoformat() == item.start
        )
    return item.end_utc > max(after, item.start_utc)


def single_occurrence(event: CalendarEvent, system_tz: tzinfo) -> EventOccurrence:
    """The one occurrence of a single event."""
    series = event_series(event, system_tz)
    return _occurrence(series, series.start, None)


def occurrence_keys(event: CalendarEvent, keys: Iterable[str]) -> frozenset[str]:
    """Those of ``keys`` that are original starts of occurrences of a repeating ``event``.

    Walks the rule once up to the last key, so checking many keys costs one expansion.
    """
    return _produced_keys(event_series(event, UTC), keys)


def _produced_keys(series: _Series, keys: Iterable[str]) -> frozenset[str]:
    if series.rule is None:
        return frozenset()
    candidates: dict[datetime, str] = {}
    for key in keys:
        try:
            moment = local_time(key)
        except ValueError:
            continue
        if moment.tzinfo is None and occurrence_key(moment, all_day=series.zone is None) == key:
            candidates[moment] = key
    if not candidates:
        return frozenset()
    produced = set()
    last = max(candidates)
    for moment in series.rule.xafter(min(candidates), inc=True):
        if moment > last:
            break
        if moment in candidates:
            produced.add(candidates[moment])
    return frozenset(produced)


def occurrence_at(event: CalendarEvent, key: str, system_tz: tzinfo) -> EventOccurrence | None:
    """The occurrence of a repeating ``event`` that originally starts at ``key``, if any."""
    series = event_series(event, system_tz)
    if series.rule is None or key in series.exdates or not has_key(series.rule, key, series.zone):
        return None
    return _representable_occurrence(series, local_time(key), event.overrides.get(key))


def has_key(rule: rrulebase, key: str, zone: tzinfo | None) -> bool:
    """Whether ``rule`` produces an occurrence that originally starts at ``key``."""
    try:
        moment = local_time(key)
    except ValueError:
        return False
    if occurrence_key(moment, all_day=zone is None) != key:
        return False
    return moment in rule


def _rule_occurrences(series: _Series, after: datetime) -> Iterator[EventOccurrence]:
    """The occurrences at their original times that end after ``after``, in UTC order.

    Resolving a gap can move an earlier local start past the next one. Keep a
    bounded heap until the advancing local start proves nothing earlier can
    follow: UTC offsets are strictly between -24 and +24 hours. This also
    covers non-hour transitions and skipped dates without exhausting a rule.
    """
    assert series.rule is not None
    event = series.event
    try:
        local_after = _local(series, after)
    except OverflowError:
        local_after = datetime.min if after.year == datetime.min.year else datetime.max
    lookbehind = series.length + _MARGIN
    low = local_after - min(lookbehind, local_after - datetime.min)
    pending: list[tuple[datetime, str, EventOccurrence]] = []
    for moment in series.rule.xafter(low, inc=True):
        earliest_following = moment.replace(tzinfo=UTC) - _MARGIN
        while pending and pending[0][0] <= earliest_following:
            yield heapq.heappop(pending)[2]
        key = occurrence_key(moment, all_day=series.zone is None)
        override = event.overrides.get(key)
        if key in series.exdates or (override is not None and "start" in override):
            continue
        item = _representable_occurrence(series, moment, override)
        if item is not None and _visible_after(item, after, series.system_tz):
            heapq.heappush(pending, (item.start_utc, item.id, item))
    while pending:
        yield heapq.heappop(pending)[2]


def _moved_occurrences(series: _Series) -> Iterator[EventOccurrence]:
    """The occurrences whose override gives them another start."""
    event = series.event
    moved = {
        key: override
        for key, override in event.overrides.items()
        if "start" in override and key not in series.exdates
    }
    for key in _produced_keys(series, moved):
        item = _representable_occurrence(series, local_time(key), moved[key])
        if item is not None:
            yield item


def _representable_occurrence(
    series: _Series, original: datetime, override: dict[str, Any] | None
) -> EventOccurrence | None:
    try:
        return _occurrence(series, original, override)
    except OverflowError:
        # A recurrence can reach a span beyond the last representable year.
        return None


def _occurrence(
    series: _Series, original: datetime, override: dict[str, Any] | None
) -> EventOccurrence:
    event = series.event
    changes = override or {}
    start, length = original, series.length
    if "start" in changes:
        start = local_time(changes["start"])
        length = span_length(
            changes["start"], changes["end"], changes.get("start_utc"), changes.get("end_utc")
        )
    all_day = series.zone is None
    if series.zone is None:
        start_utc = _midnight(start.date(), series.system_tz)
        end_utc = _midnight((start + length).date(), series.system_tz)
    else:
        start_utc, end_utc = resolve_local_span(start, series.zone, length)
        if "start" in changes:
            first, last = changes.get("start_utc"), changes.get("end_utc")
        elif original == series.start:
            first, last = event.start_utc, event.end_utc
        else:
            first = last = None
        if first is not None and last is not None:
            start_utc, end_utc = datetime.fromisoformat(first), datetime.fromisoformat(last)
    shown_start = (
        start if series.zone is None else start_utc.astimezone(series.zone).replace(tzinfo=None)
    )
    shown_end = (
        start + length
        if series.zone is None
        else end_utc.astimezone(series.zone).replace(tzinfo=None)
    )
    recurring = series.rule is not None
    key = occurrence_key(original, all_day=all_day) if recurring else None
    return EventOccurrence(
        id=event.id if key is None else occurrence_id(event.id, key),
        event_id=event.id,
        kind=event.kind,
        title=changes.get("title", event.title),
        description=changes.get("description", event.description),
        location=changes.get("location", event.location),
        all_day=all_day,
        recurring=recurring,
        start=occurrence_key(shown_start, all_day=all_day),
        end=occurrence_key(shown_end, all_day=all_day),
        start_utc=start_utc,
        end_utc=end_utc,
        original_start=key,
        overridden=bool(changes),
        timezone=event.tz_name,
    )


def _local(series: _Series, instant: datetime) -> datetime:
    """A UTC instant as a naive time of the event: its zone, or the server's day for all-day."""
    if series.zone is None:
        return datetime.combine(instant.astimezone(series.system_tz).date(), time.min)
    return instant.astimezone(series.zone).replace(tzinfo=None)


def _midnight(day: date, zone: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
