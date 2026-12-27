"""Detached Calendar read projections; no storage, callbacks or mutation authority."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, time, timedelta, tzinfo
from heapq import merge
from itertools import islice, takewhile

from core.calendar._events import (
    FIND_FREE_MAX_RESULTS,
    FIND_FREE_ROUNDING_MINUTES,
    MAX_DURATION_MINUTES,
    MAX_OCCURRENCES_PER_EVENT,
    CalendarEvent,
    EventOccurrence,
    FreeSlot,
    _clone_event,
    parse_occurrence_id,
)
from core.calendar._expansion import (
    iter_occurrences,
    occurrence_at,
    single_occurrence,
)
from core.calendar._time import (
    _as_utc,
    _parse_iso_datetime,
    _round_up_to_minutes,
)
from core.calendar.errors import (
    CalendarEventNotFoundError,
    CalendarStorageError,
    CalendarValidationError,
)
from core.calendar.recurrence import (
    parse_date_string,
)
from core.calendar.when import looks_like_date
from core.utils.timestamps import civil_date_edge

type _Interval = tuple[datetime, datetime]


class CalendarProjection:
    """A private copy of committed events and their application timezone.

    A projection has no shared mutable event records with its source service.
    It can be expanded in a worker while the live catalog changes on the loop.
    """

    def __init__(
        self,
        events: Iterable[CalendarEvent],
        timezone: tzinfo,
        *,
        load_error: CalendarStorageError | str | None = None,
        skipped_events: bool = False,
    ) -> None:
        self._events = {event.id: _clone_event(event) for event in events}
        self._skipped_events = skipped_events
        self._timezone = timezone
        self._storage_load_error = (
            CalendarStorageError(load_error) if isinstance(load_error, str) else load_error
        )

    def _ensure_events_loaded(self, *, allow_degraded: bool = False) -> None:
        """A snapshot retains the catalog availability observed when it was captured."""
        if self._storage_load_error is not None and not allow_degraded:
            raise type(self._storage_load_error)(str(self._storage_load_error))

    @property
    def catalog_incomplete(self) -> bool:
        """Whether stored entries may be missing, independent of any window cap."""
        self._ensure_events_loaded(allow_degraded=True)
        return self._storage_load_error is not None or self._skipped_events

    def system_timezone_name(self) -> str:
        """Return the calendar's configured canonical IANA timezone name."""
        return str(self._timezone)

    def list_events(self) -> list[CalendarEvent]:
        """List all persisted events in stable created-order."""
        self._ensure_events_loaded(allow_degraded=True)
        ordered = sorted(self._events.values(), key=lambda item: (item.created_at, item.id))
        return [_clone_event(event) for event in ordered]

    def get_event(self, event_id: str) -> CalendarEvent:
        """Get one event by id."""
        self._ensure_events_loaded()
        return _clone_event(self._event(event_id))

    def get_occurrence(self, occurrence_id: str) -> EventOccurrence:
        """Get one occurrence by its id; a single event's id names its one occurrence."""
        self._ensure_events_loaded()
        event, key = self._occurrence_target(occurrence_id)
        if key is None:
            return single_occurrence(event, self._timezone)
        return self._occurrence(event, key)

    def occurrences_in_window(
        self,
        window_start_utc: datetime,
        window_end_utc: datetime,
        *,
        max_per_event: int = MAX_OCCURRENCES_PER_EVENT,
    ) -> list[EventOccurrence]:
        """Expand all events into occurrences overlapping the half-open window."""
        occurrences, _ = self.preview_occurrences(
            window_start_utc, window_end_utc, max_per_event=max_per_event
        )
        return occurrences

    def preview_occurrences(
        self,
        window_start_utc: datetime,
        window_end_utc: datetime,
        *,
        max_per_event: int = MAX_OCCURRENCES_PER_EVENT,
        excluded_times: tuple[_Interval, ...] = (),
    ) -> tuple[list[EventOccurrence], bool]:
        """Return the capped preview and whether another occurrence exists."""
        if (
            isinstance(max_per_event, bool)
            or not isinstance(max_per_event, int)
            or max_per_event < 1
        ):
            raise CalendarValidationError("max_per_event must be a positive integer")
        incomplete = self.catalog_incomplete
        window_start, window_end = _checked_window(window_start_utc, window_end_utc)
        occurrences: list[EventOccurrence] = []
        for event in self._events.values():
            items = self._iter_event_window(event, window_start, window_end)
            if excluded_times:
                items = (
                    item
                    for item in items
                    if not _outside_dates(item, window_start, window_end, excluded_times)
                )
            occurrences.extend(islice(items, max_per_event))
            if not incomplete:
                incomplete = next(items, None) is not None
        occurrences.sort(key=lambda item: (item.start_utc, item.event_id, item.id))
        return occurrences, incomplete

    def iter_occurrences(self, event: CalendarEvent, after: datetime) -> Iterator[EventOccurrence]:
        """Yield spans still ongoing and reminders due at or after ``after``, in start order.

        Lazy: a repeating event without an end yields without end, so callers stop
        when they have what they need.
        """
        return iter_occurrences(event, _as_utc(after), self._timezone)

    def _iter_event_window(
        self, event: CalendarEvent, start: datetime, end: datetime
    ) -> Iterator[EventOccurrence]:
        return takewhile(lambda item: item.start_utc < end, self.iter_occurrences(event, start))

    def iter_window_occurrences(
        self, window_start_utc: datetime, window_end_utc: datetime
    ) -> Iterator[EventOccurrence]:
        """Stream every overlapping occurrence in stable start order, without list caps."""
        start, end = _checked_window(window_start_utc, window_end_utc)
        self._ensure_events_loaded()
        return self._ordered_occurrences(self._events.values(), start, end)

    def _ordered_occurrences(
        self, events: Iterable[CalendarEvent], start: datetime, end: datetime
    ) -> Iterator[EventOccurrence]:
        return merge(
            *(self._iter_event_window(event, start, end) for event in events),
            key=lambda item: (item.start_utc, item.event_id, item.id),
        )

    def find_free_slots(
        self,
        window_start_utc: datetime,
        window_end_utc: datetime,
        duration_minutes: int,
        *,
        max_results: int = FIND_FREE_MAX_RESULTS,
        now_utc: datetime | None = None,
    ) -> list[FreeSlot]:
        """Find the earliest free spans at least ``duration_minutes`` long in the window.

        Each slot is a whole gap between busy times, so callers see how much
        time is free rather than one duration-sized piece of it. Timed events
        block their span; all-day events block their whole local days. Slots
        start no earlier than the current time and on five-minute boundaries.
        """
        return list(
            islice(
                self.iter_free_slots(
                    window_start_utc, window_end_utc, duration_minutes, now_utc=now_utc
                ),
                max_results,
            )
        )

    def iter_free_slots(
        self,
        window_start_utc: datetime,
        window_end_utc: datetime,
        duration_minutes: int,
        *,
        now_utc: datetime | None = None,
    ) -> Iterator[FreeSlot]:
        """Stream whole free gaps, merging overlapping busy spans without materializing them."""
        if (
            isinstance(duration_minutes, bool)
            or not isinstance(duration_minutes, int)
            or duration_minutes <= 0
        ):
            raise CalendarValidationError("duration_minutes must be a positive integer")
        if duration_minutes > MAX_DURATION_MINUTES:
            raise CalendarValidationError(
                f"duration_minutes must not exceed {MAX_DURATION_MINUTES}"
            )
        window_start, window_end = _checked_window(window_start_utc, window_end_utc)
        reference_now = _as_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        self._ensure_events_loaded()
        if self._skipped_events:
            raise CalendarStorageError(
                "Cannot determine free time with unreadable calendar entries"
            )
        duration = timedelta(minutes=duration_minutes)
        cursor = _round_up_to_minutes(max(window_start, reference_now), FIND_FREE_ROUNDING_MINUTES)
        if cursor is None or window_end - cursor < duration:
            return
        busy_events = (event for event in self._events.values() if event.kind != "reminder")
        for item in self._ordered_occurrences(busy_events, cursor, window_end):
            busy_start, busy_end = item.start_utc, min(item.end_utc, window_end)
            if busy_start - cursor >= duration:
                yield FreeSlot(start_utc=cursor, end_utc=busy_start)
            cursor = _round_up_to_minutes(max(cursor, busy_end), FIND_FREE_ROUNDING_MINUTES)
            if cursor is None or window_end - cursor < duration:
                return
        yield FreeSlot(start_utc=cursor, end_utc=window_end)

    def _window_edge(self, value: str, *, is_end: bool) -> tuple[datetime, _Interval | None]:
        text = value.strip() if isinstance(value, str) else ""
        if not text:
            raise CalendarValidationError("window bounds must be non-empty strings")
        try:
            if looks_like_date(text):
                day = parse_date_string(text, field_name="window bound")
                wall = datetime.combine(day, time.min)
                if is_end:
                    # Reject an unrepresentable following midnight as before.
                    wall = wall + timedelta(days=1) - timedelta.resolution
                instant, gap = civil_date_edge(wall, self._timezone, end=is_end)
                return (instant + timedelta.resolution if is_end else instant), gap
            parsed = _parse_iso_datetime(text, field_name="window bound")
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=self._timezone)
            return parsed.astimezone(UTC), None
        except OverflowError as error:
            raise CalendarValidationError(
                f"window bound {text!r} falls outside the supported range"
            ) from error

    def parse_window_bound(self, value: str, *, is_end: bool) -> datetime:
        """Return one outer UTC bound of a local day or ISO 8601 datetime."""
        return self._window_edge(value, is_end=is_end)[0]

    def parse_window(self, window_start_value: str, window_end_value: str) -> _Interval:
        """Return the enclosing UTC interval. For civil previews keep the holes too."""
        start, end, _ = self.parse_preview_window(window_start_value, window_end_value)
        return start, end

    def parse_preview_window(
        self, window_start_value: str, window_end_value: str
    ) -> tuple[datetime, datetime, tuple[_Interval, ...]]:
        """Resolve both layers' shared half-open bounds before applying their preview caps."""
        start, lower_gap = self._window_edge(window_start_value, is_end=False)
        end, upper_gap = self._window_edge(window_end_value, is_end=True)
        # Adjacent reversed dates may overlap in UTC across a midnight rollback.
        if lower_gap and upper_gap and window_start_value.strip() > window_end_value.strip():
            raise CalendarValidationError("window end must be after its start")
        start, end = _checked_window(start, end)
        return start, end, tuple(gap for gap in (lower_gap, upper_gap) if gap)

    def _event(self, event_id: str) -> CalendarEvent:
        event = self._events.get(event_id)
        if event is None:
            raise CalendarEventNotFoundError(f"Calendar event not found: {event_id}")
        return event

    def _occurrence_target(self, occurrence_id: str) -> tuple[CalendarEvent, str | None]:
        """The event an occurrence id names and its occurrence key (None for a single event)."""
        parsed = parse_occurrence_id(occurrence_id)
        if parsed is None:
            event = self._event(occurrence_id)
            if event.recurring:
                raise CalendarEventNotFoundError(
                    f"Calendar occurrence not found: {occurrence_id} is a repeating event"
                )
            return event, None
        event_id, key = parsed
        series = self._events.get(event_id)
        if series is None or not series.recurring:
            raise CalendarEventNotFoundError(f"Calendar occurrence not found: {occurrence_id}")
        return series, key

    def _occurrence(self, event: CalendarEvent, key: str) -> EventOccurrence:
        occurrence = occurrence_at(event, key, self._timezone)
        if occurrence is None:
            raise CalendarEventNotFoundError(
                f"Calendar occurrence not found: {event.id} has no occurrence at {key}"
            )
        return occurrence


def _outside_dates(
    item: EventOccurrence, start: datetime, end: datetime, holes: tuple[_Interval, ...]
) -> bool:
    # A point or all-day label belongs to its start day. A timed span is
    # visible once even if it reaches the selection on both sides of a hole.
    if item.kind == "reminder" or item.all_day:
        return any(a <= item.start_utc < b for a, b in holes)
    return any(a <= max(start, item.start_utc) and min(end, item.end_utc) <= b for a, b in holes)


def _checked_window(window_start: datetime, window_end: datetime) -> tuple[datetime, datetime]:
    start, end = _as_utc(window_start), _as_utc(window_end)
    if end <= start:
        raise CalendarValidationError("window end must be after its start")
    return start, end
