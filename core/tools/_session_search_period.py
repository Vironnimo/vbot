"""Resolve inclusive Session search dates and times in the configured timezone."""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import time as datetime_time
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from core.tools._named_zones import first_offset_change, local_readings, offset
from core.tools._session_recall_results import _SessionSearchError
from core.tools._session_search_arguments import alias_interval
from core.tools.tools import JsonObject
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone, parse_schedule_datetime

_LOGGER = get_logger("tools.session_search")


@dataclass(frozen=True)
class _Zone:
    """The timezone that reads dates and times given without an offset."""

    tz: tzinfo
    name: str


_UTC_ZONE = _Zone(UTC, "UTC")


@dataclass(frozen=True)
class _Period:
    since: datetime | None
    until: datetime | None
    # The inclusive range searched, as the Model should read it back.
    text: str
    excluded_times: tuple[tuple[datetime, datetime], ...]


def _search_period(arguments: JsonObject, zone: _Zone) -> _Period | None:
    period = _parse_period(arguments.get("period"), zone)
    if "since" in arguments or "until" in arguments:
        interval = _parse_period(alias_interval(arguments), zone)
        if (
            period is None
            or interval is None
            or (period.since, period.until) != (interval.since, interval.until)
            or period.excluded_times != interval.excluded_times
        ):
            raise _SessionSearchError(
                "invalid_arguments",
                "period and since/until specify different times. Send only the intended range.",
            )
    return period


def _local_zone(timezone_name_loader: Callable[[], str] | None) -> _Zone:
    if timezone_name_loader is None:
        return _UTC_ZONE
    try:
        name = timezone_name_loader()
        return _Zone(named_timezone(name), name)
    except ZoneInfoNotFoundError, ValueError, OSError:
        _LOGGER.warning("session_search could not load the configured timezone; using UTC")
        return _UTC_ZONE


_MONTH = re.compile(r"\d{4}-\d{2}")
_DAY = re.compile(r"\d{4}(?:-\d{2}-\d{2}|\d{4}|-W\d{2}-\d|W\d{3})")


@dataclass(frozen=True)
class _Endpoint:
    instant: datetime
    local: bool
    excluded: tuple[datetime, datetime] | None = None


def _date_edge(wall: datetime, zone: tzinfo, end: bool) -> _Endpoint:
    """Select the inclusive civil boundary and any intervening piece of another date."""
    early = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
    late = wall.replace(tzinfo=zone, fold=1).astimezone(UTC)
    if early == late:
        return _Endpoint(early.astimezone(zone), True)
    low, high = sorted((early.replace(microsecond=0), late.replace(microsecond=0)))
    transition = first_offset_change(zone, low, high, offset(zone, low))
    if early > late:
        # Midnight or the end of the day fell in a gap. The nearest real
        # endpoint can even be on another date when a whole day was skipped.
        boundary = transition - timedelta.resolution if end else transition
        return _Endpoint(boundary.astimezone(zone), True)
    # A rollback across midnight interleaves dates. In a normal repeated
    # midnight hour the exclusion has zero length and both folds stay in.
    gap = (early + timedelta.resolution, transition) if end else (transition, late)
    return _Endpoint(
        (late if end else early).astimezone(zone), True, gap if gap[0] < gap[1] else None
    )


def _parse_datetime(value: str, name: str, *, end_of_range: bool, zone: _Zone) -> _Endpoint:
    """Parse one period endpoint; also report whether it was read in local time.

    A date or month covers all of it; a value without an offset is local time.
    """
    raw = value.strip()
    day: date | None = None
    try:
        if _DAY.fullmatch(raw) or _MONTH.fullmatch(raw):
            if _MONTH.fullmatch(raw):
                year, month = int(raw[:4]), int(raw[5:7])
                day = date(year, month, calendar.monthrange(year, month)[1] if end_of_range else 1)
            else:
                day = date.fromisoformat(raw)
            parsed = datetime.combine(day, datetime_time.max if end_of_range else datetime_time.min)
            local = True
        else:
            parsed = parse_schedule_datetime(raw[:-1] + "Z" if raw.endswith("z") else raw)
            local = parsed.tzinfo is None
    except ValueError as error:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{name} '{raw}' is not an ISO-8601 date or time, such as 2026-07-01 or "
            "2026-07-01T09:00.",
        ) from error
    try:
        if day is not None:
            # A zone can skip midnight or even a whole calendar day. Show the
            # real boundary, but never search a neighbouring date in its place.
            edge = _date_edge(parsed, zone.tz, end_of_range)
            actual = edge.instant.date()
            if actual != day and not (
                _MONTH.fullmatch(raw) and (actual.year, actual.month) == (day.year, day.month)
            ):
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' does not exist in {zone.name}. "
                    "Use a valid local date or include a UTC offset.",
                )
            return edge
        if parsed.tzinfo is None:
            readings = local_readings(parsed, zone.tz)
            if not readings:
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' does not exist in {zone.name}. "
                    "Use a valid local time or include a UTC offset.",
                )
            if len(readings) > 1:
                choices = " or ".join(t.astimezone(zone.tz).isoformat() for t in readings)
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' occurs twice in {zone.name}. Use {choices}.",
                )
            parsed = readings[0].astimezone(zone.tz)
        # A local date or explicit offset near the year bounds can overflow in UTC.
        parsed.astimezone(UTC)
    except OverflowError as error:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{name} '{raw}' falls outside years 1-9999 in UTC. "
            "Choose another date or omit this endpoint.",
        ) from error
    return _Endpoint(parsed, local)


def _parse_period(value: Any, zone: _Zone = _UTC_ZONE) -> _Period | None:
    """Resolve a period to UTC bounds plus the range text the result states."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {value!r}. Use an ISO-8601 range such as 2026-07-01/2026-07-31.",
        )
    raw = value.strip()
    if "/" not in raw and (_MONTH.fullmatch(raw) or _DAY.fullmatch(raw)):
        raw = f"{raw}/{raw}"
    if raw.count("/") != 1:
        hint = ""
        if "/" not in raw:
            try:
                _parse_datetime(raw, "period", end_of_range=False, zone=zone)
            except _SessionSearchError:
                pass  # The proposed open range would still have an invalid endpoint.
            else:
                hint = f' For everything from {raw} on, use "{raw}/".'
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {raw!r}. Use start/end, such as 2026-07-01/2026-07-31. Omit "
            f"period to search all dates.{hint}",
        )
    start_raw, end_raw = (part.strip() for part in raw.split("/", 1))
    if not start_raw and not end_raw:
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {raw!r} without a start or end. Supply a date, "
            "or omit period to search all dates.",
        )
    start = _endpoint(start_raw, "period start", end_of_range=False, zone=zone)
    end = _endpoint(end_raw, "period end", end_of_range=True, zone=zone)
    # Compare civil boundaries in their shared zone: adjacent reversed dates
    # can still overlap in UTC when a rollback crosses midnight.
    if start is not None and end is not None and start.instant > end.instant:
        start_raw, end_raw = end_raw, start_raw
        start = _endpoint(start_raw, "period start", end_of_range=False, zone=zone)
        end = _endpoint(end_raw, "period end", end_of_range=True, zone=zone)
    local = any(bound is not None and bound.local for bound in (start, end))
    text = "/".join(
        bound.instant.isoformat() if bound is not None else "" for bound in (start, end)
    )
    excluded = tuple(bound.excluded for bound in (start, end) if bound and bound.excluded)
    if excluded:
        # A single pair of instants would misstate this civil date selection.
        text = start_raw if start_raw == end_raw else f"{start_raw}/{end_raw}"
    return _Period(
        since=start.instant.astimezone(UTC) if start is not None else None,
        until=end.instant.astimezone(UTC) if end is not None else None,
        text=f"{text} ({zone.name})" if local else text,
        excluded_times=excluded,
    )


def _endpoint(raw: str, name: str, *, end_of_range: bool, zone: _Zone) -> _Endpoint | None:
    if not raw:
        return None
    return _parse_datetime(raw, name, end_of_range=end_of_range, zone=zone)
