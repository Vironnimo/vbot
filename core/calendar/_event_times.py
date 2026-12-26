"""Resolve Calendar edit inputs against the current zone and retained exact endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any

from core.calendar._events import (
    DEFAULT_ALL_DAY_DURATION_DAYS,
    DEFAULT_EVENT_DURATION_MINUTES,
    CalendarEvent,
    EventOccurrence,
    _check_stored_span,
    _check_year,
    occurrence_key,
)
from core.calendar._expansion import local_time
from core.calendar._time import (
    _parse_iso_datetime,
    _resolve_zone,
    input_span,
    span_in_new_zone,
    span_length,
)
from core.calendar.errors import CalendarValidationError
from core.calendar.recurrence import (
    FIRST_EVENT_YEAR,
    LAST_EVENT_YEAR,
    parse_date_string,
)
from core.calendar.when import looks_like_date

_DEFAULT_LENGTH = timedelta(minutes=DEFAULT_EVENT_DURATION_MINUTES)
_DEFAULT_DAYS = timedelta(days=DEFAULT_ALL_DAY_DURATION_DAYS)
_ONE_DAY = timedelta(days=1)


class EventTimeResolver:
    """Resolve both ends of an edit with the application zone captured at its start."""

    _timezone: tzinfo

    def _event_times(
        self, fields: dict[str, Any], event: CalendarEvent | None, *, point: bool
    ) -> tuple[str, str, str | None, str | None, str | None]:
        """Read an event's local anchor, named zone and exact anchor endpoints."""
        system_zone = self._timezone
        requested = _resolve_zone(fields["timezone"]) if "timezone" in fields else None
        zone = requested or (
            _resolve_zone(event.tz_name) if event and event.tz_name else system_zone
        )
        input_zone = requested or system_zone
        existing_span = None
        if "start" in fields:
            start, own_zone = self._input_time(fields["start"], "start", zone, input_zone)
        else:
            assert event is not None
            start = local_time(event.start)
            own_zone = None if event.all_day else zone
        if (
            event is not None
            and own_zone is not None
            and event.start_utc is not None
            and event.end_utc is not None
            and start == local_time(event.start)
        ):
            existing_span = (event.start_utc, event.end_utc)
            if requested is not None and str(requested) != event.tz_name:
                existing_span = span_in_new_zone(
                    start, local_time(event.end), *existing_span, own_zone
                )
            # Echoing the start keeps an exact end across a fold. Choosing
            # the other instant of that same wall clock is still a move.
            if "start" in fields:
                requested_start = start.replace(tzinfo=own_zone).astimezone(UTC)
                if requested_start != datetime.fromisoformat(existing_span[0]):
                    existing_span = None
        all_day = own_zone is None
        if all_day and requested is not None:
            raise CalendarValidationError(
                "timezone applies to timed events; an all-day event uses dates"
            )
        if fields.get("end") is not None:
            end, end_zone = self._input_time(fields["end"], "end", zone, input_zone)
            if (end_zone is None) != all_day:
                raise CalendarValidationError(
                    "end must have the same date or date-time form as start"
                )
        elif point:
            end = start
        elif event is not None and event.all_day == all_day:
            if "start" not in fields or existing_span is not None:
                end = local_time(event.end)
            else:
                end = (
                    start + span_length(event.start, event.end, event.start_utc, event.end_utc)
                ).replace(fold=start.fold)
        else:
            end = (start + (_DEFAULT_DAYS if all_day else _DEFAULT_LENGTH)).replace(fold=start.fold)
        start_key, end_key, first, last = _stored_span(
            start, end, own_zone, fields.get("end"), point=point, existing_span=existing_span
        )
        return start_key, end_key, None if all_day else str(zone), first, last

    def _occurrence_times(
        self,
        event: CalendarEvent,
        current: EventOccurrence,
        fields: dict[str, Any],
        *,
        times_in_event_zone: bool,
    ) -> tuple[str, str, str | None, str | None] | None:
        system_zone = self._timezone
        event_zone = _resolve_zone(event.tz_name) if event.tz_name else system_zone
        zone = None if event.all_day else event_zone
        input_zone = event_zone if times_in_event_zone else system_zone
        if zone is None:
            start = local_time(current.start)
        else:
            start = current.start_utc.astimezone(zone).replace(tzinfo=None)
        if fields.get("start") is not None:
            start, _ = self._input_time(
                fields["start"], "start", event_zone, input_zone, kind_of=event
            )
            if (
                zone is not None
                and fields.get("end") is None
                and start.replace(tzinfo=zone).astimezone(UTC) == current.start_utc
            ):
                # Keep the original span, including any exact end selection.
                return None
        if fields.get("end") is not None:
            end, _ = self._input_time(fields["end"], "end", event_zone, input_zone, kind_of=event)
        elif "start" not in fields:
            end = (
                local_time(current.end)
                if zone is None
                else current.end_utc.astimezone(zone).replace(tzinfo=None)
            )
        else:
            # A displayed end inside a spring gap has already shifted forward.
            # Move the stored wall-clock length of the override or the series.
            assert current.original_start is not None
            changes = event.overrides.get(current.original_start, {})
            if "start" in changes:
                length = span_length(
                    changes["start"],
                    changes["end"],
                    changes.get("start_utc"),
                    changes.get("end_utc"),
                )
            else:
                length = span_length(event.start, event.end, event.start_utc, event.end_utc)
            end = (start + length).replace(fold=start.fold)
        return _stored_span(start, end, zone, fields.get("end"), point=event.kind == "reminder")

    @staticmethod
    def _input_time(
        value: object,
        field_name: str,
        event_zone: tzinfo,
        input_zone: tzinfo,
        *,
        kind_of: CalendarEvent | None = None,
    ) -> tuple[datetime, tzinfo | None]:
        """Read local clock values in the event's zone; an offset names an exact instant."""
        if not isinstance(value, str) or not value.strip():
            raise CalendarValidationError(
                f"{field_name} must be a date (YYYY-MM-DD) or an ISO 8601 datetime"
            )
        text = value.strip()
        if looks_like_date(text):
            day = parse_date_string(text, field_name=field_name)
            if kind_of is not None and not kind_of.all_day:
                raise CalendarValidationError(
                    f"{field_name} must be a date-time: an occurrence keeps the event's kind"
                )
            _check_year(day.year, field_name)
            return datetime.combine(day, time.min), None
        if kind_of is not None and kind_of.all_day:
            raise CalendarValidationError(
                f"{field_name} must be a date: an occurrence keeps the event's kind"
            )
        parsed = _parse_iso_datetime(text, field_name=field_name)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=input_zone)
        try:
            local = parsed.astimezone(event_zone).replace(tzinfo=None)
        except OverflowError as error:
            raise CalendarValidationError(
                f"{field_name} must be between the years {FIRST_EVENT_YEAR} and {LAST_EVENT_YEAR}"
            ) from error
        local = local.replace(microsecond=0)
        _check_year(local.year, field_name)
        return local, event_zone


def _stored_span(
    start: datetime,
    end: datetime,
    zone: tzinfo | None,
    end_text: Any,
    *,
    point: bool,
    existing_span: tuple[str, str] | None = None,
) -> tuple[str, str, str | None, str | None]:
    """Validate local keys and exact instants after selecting the input wall times."""
    all_day = zone is None
    if zone is None:
        if end == start and not point:
            end = start + _ONE_DAY
        first, last = None, None
    else:
        explicit_end = (
            end_text is not None and datetime.fromisoformat(end_text.strip()).tzinfo is not None
        )
        first, last = input_span(start, end, zone, explicit_end=explicit_end)
        if existing_span is not None:
            first = existing_span[0]
            if end_text is None:
                last = existing_span[1]
        if end <= start:
            end = start + (datetime.fromisoformat(last) - datetime.fromisoformat(first))
    _check_stored_span(start, end, first, last, all_day=all_day, point=point)
    return (
        occurrence_key(start, all_day=all_day),
        occurrence_key(end, all_day=all_day),
        first,
        last,
    )
