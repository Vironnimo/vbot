"""Calendar timezone, instant parsing and interval arithmetic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.calendar.errors import CalendarStorageError, CalendarValidationError
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone, parse_schedule_datetime

_LOGGER = get_logger("calendar.service")
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UTC_MAX = datetime.max.replace(tzinfo=UTC)


def _default_timezone() -> tzinfo:
    """Resolve the server's local zone, falling back to UTC when undetectable."""
    try:
        from tzlocal import get_localzone

        return get_localzone()
    except Exception as error:
        _LOGGER.warning("Could not resolve system timezone: %s", error)
        return UTC


def _resolve_zone(tz_name: str) -> tzinfo:
    try:
        return named_timezone(tz_name)
    except ZoneInfoNotFoundError as error:
        # An incomplete calendar must never report an occupied time as free.
        # UTC in the database distinguishes a bad event zone from missing zone data.
        try:
            ZoneInfo("UTC")
        except (ZoneInfoNotFoundError, OSError) as unavailable:
            raise CalendarStorageError("Calendar timezone data is unavailable") from unavailable
        raise CalendarValidationError(
            f"timezone is not a known IANA timezone: {tz_name}"
        ) from error
    except OSError as error:
        raise CalendarStorageError(f"Calendar timezone cannot be read: {tz_name}") from error
    except (ValueError, TypeError) as error:
        raise CalendarValidationError(
            f"timezone is not a known IANA timezone: {tz_name}"
        ) from error


def span_length(
    start: str, end: str, start_utc: str | None = None, end_utc: str | None = None
) -> timedelta:
    """Nominal wall-clock length, or elapsed length for an interval crossing back over itself."""
    length = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    if length <= timedelta(0) and start_utc is not None and end_utc is not None:
        return datetime.fromisoformat(end_utc) - datetime.fromisoformat(start_utc)
    return length


def input_span(
    start: datetime, end: datetime, zone: tzinfo, *, explicit_end: bool = False
) -> tuple[str, str]:
    """Resolve both endpoints, retaining explicit overlap instants and gap wall-clock lengths."""
    first = start.replace(tzinfo=zone).astimezone(UTC)
    shift = first.astimezone(zone).replace(tzinfo=None) - start
    last = end if explicit_end else (end + shift).replace(fold=end.fold)
    return first.isoformat(), last.replace(tzinfo=zone).astimezone(UTC).isoformat()


def endpoints_match_zone(
    start: datetime, end: datetime, first: datetime, last: datetime, zone: tzinfo
) -> bool:
    """Whether these instants realize the stored wall interval in this zone."""

    def wall(moment: datetime) -> datetime:
        return moment.astimezone(zone).replace(tzinfo=None)

    normalized_start = wall(start.replace(tzinfo=zone).astimezone(UTC))
    shift = normalized_start - start
    possible_ends = {
        wall(value.replace(tzinfo=zone).astimezone(UTC)) for value in (end, end + shift)
    }
    backwards_overlap = wall(last) <= wall(first) and last - first == end - start
    return wall(first) == normalized_start and (wall(last) in possible_ends or backwards_overlap)


def span_in_new_zone(
    start: datetime, end: datetime, first: str | None, last: str | None, zone: tzinfo
) -> tuple[str, str]:
    """Keep an exact overlap selection when its endpoints fit the destination zone."""
    if (
        first is not None
        and last is not None
        and endpoints_match_zone(
            start, end, datetime.fromisoformat(first), datetime.fromisoformat(last), zone
        )
    ):
        return first, last
    return input_span(start, end, zone)


def _parse_iso_datetime(value: str, *, field_name: str) -> datetime:
    try:
        return parse_schedule_datetime(value)
    except ValueError as error:
        raise CalendarValidationError(f"{field_name} must be a valid ISO 8601 datetime") from error


def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _round_up_to_minutes(value: datetime, minutes: int) -> datetime | None:
    """Align in UTC even outside the platform timestamp range."""
    instant = _as_utc(value)
    shift = (_UTC_EPOCH - instant) % timedelta(minutes=minutes)
    return instant + shift if shift <= _UTC_MAX - instant else None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
