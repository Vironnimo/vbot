"""Calendar time objects, original occurrence selectors and wall-clock durations."""

from __future__ import annotations

import re
from datetime import date, timedelta, tzinfo
from typing import Any

from core.calendar.recurrence import resolve_local_span
from core.tools._calendar_call import REFUSAL_PREFIX, STAND_INS, _merge, render_call
from core.tools._durations import duration_minutes, length_text
from core.tools._named_zones import named_zone
from core.tools._scheduling_call import _Problems
from core.tools.call_syntax import spelling
from core.tools.contracts import ToolContractError
from core.utils.timestamps import parse_schedule_datetime

_TIME_OBJECT_KEYS = frozenset(
    {"start", "end", "starttime", "endtime", "originalstarttime", "timemin", "timemax"}
)
_ORIGINAL_START_KEYS = frozenset(
    {"originalstart", "originalstarttime", "occurrencestart", "instancestart", "recurrenceid"}
)
_ZONE_KEYS = frozenset({"timezone", "tz", "zone", "timezonename"})

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _time_fields(key: str, item: dict[str, Any]) -> dict[str, Any]:
    """Check aliases before flattening a Google time object."""
    fields: dict[str, Any] = {}
    originals: dict[str, str] = {}
    for name, value in item.items():
        field = spelling(name)
        if field not in {"date", "datetime", "timezone"}:
            continue
        if isinstance(value, str):
            value = value.strip()
        if field not in fields:
            fields[field] = value
            originals[field] = name
            continue
        if fields[field] == value or (
            field == "datetime" and isinstance(value, str) and _same_time(fields[field], value)
        ):
            continue
        previous = originals[field]
        raise ToolContractError(
            f'{REFUSAL_PREFIX}"{key}.{previous}" and "{key}.{name}" disagree. '
            f'Pass one value for "{key}.{previous}".'
        )
    return fields


def _read_time_objects(
    arguments: dict[str, Any], problems: _Problems
) -> tuple[dict[str, Any], list[Any]]:
    """Unpack Google ``{"dateTime" | "date", "timeZone"}`` objects into their time text."""
    result = dict(arguments)
    date_zones = []
    for key, item in arguments.items():
        if spelling(key) not in _TIME_OBJECT_KEYS or not isinstance(item, dict):
            continue
        fields = _time_fields(key, item)
        moment, day, zone = fields.get("datetime"), fields.get("date"), fields.get("timezone")
        if moment and day:
            raise ToolContractError(
                f'{REFUSAL_PREFIX}"{key}" contains both date and dateTime. '
                "Pass one date for an all-day entry or one date-time for a timed entry."
            )
        if isinstance(moment, str) and moment.strip():
            if spelling(key) in {"start", "starttime"} and zone:
                _merge(result, "timezone", zone, problems)
                result[key] = moment.strip()
            elif (
                spelling(key) in {"end", "endtime"}
                and zone
                and (
                    zone == result.get("timezone")
                    or isinstance(arguments.get("start"), dict)
                    and zone == arguments["start"].get("timeZone")
                )
            ):
                result[key] = moment.strip()
            else:
                result[key] = _in_zone(moment.strip(), zone, problems)
        elif isinstance(day, str) and day.strip():
            if spelling(key) in {"start", "starttime", "end", "endtime"} and zone:
                date_zones.append(zone)
            result[key] = day.strip()
        else:
            problems.add(f'"{key}" needs a date or dateTime.')
    return result, date_zones


def _in_zone(text: str, zone_name: Any, problems: _Problems) -> str:
    """A local date-time read in the named zone, as a time with that zone's offset."""
    if not isinstance(zone_name, str) or not zone_name.strip() or _DATE.match(text):
        return text
    try:
        moment = parse_schedule_datetime(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        return text
    zone = named_zone(zone_name)
    if zone is None:
        problems.add(f'"timeZone" "{zone_name}" is not a known time zone.')
        return text
    return moment.replace(tzinfo=zone).isoformat(timespec="seconds")


def _read_zone(zones: list[Any], problems: _Problems) -> str | None:
    if any(zone not in (None, "") and not isinstance(zone, str) for zone in zones):
        problems.add("timezone needs an IANA zone such as America/New_York.")
    if len({str(zone).strip() for zone in zones if zone not in (None, "")}) > 1:
        raise ToolContractError(REFUSAL_PREFIX + "time zones disagree; send one time zone.")
    return next((zone for zone in zones if isinstance(zone, str) and zone.strip()), None)


def _apply_zone(arguments: dict[str, Any], zone_name: str, problems: _Problems) -> None:
    """Read local date-times in a call's own time zone as exact times."""
    for name in ("start", "end", "time_min", "time_max"):
        item = arguments.get(name)
        if isinstance(item, str):
            arguments[name] = _in_zone(item.strip(), zone_name, problems)


def _take_original_start(arguments: dict[str, Any], problems: _Problems) -> str | None:
    """The original start that names one occurrence of a series, as local wall-clock text."""
    found = [arguments.pop(key) for key in list(arguments) if spelling(key) in _ORIGINAL_START_KEYS]
    keys = []
    for item in found:
        if not isinstance(item, str):
            problems.add(
                "original_start needs the occurrence's original date or date-time; "
                "use its occurrence id from list."
            )
            continue
        text = item.strip()
        if _DATE.match(text):
            try:
                date.fromisoformat(text)
                keys.append(text)
            except ValueError:
                problems.add("original_start is not a valid date; use the occurrence id from list.")
            continue
        try:
            moment = parse_schedule_datetime(text)
            if moment.microsecond:
                problems.add("original_start needs whole seconds; use the occurrence id from list.")
            keys.append(moment.isoformat(timespec="seconds"))
        except ValueError:
            problems.add(
                "original_start is not a date or date-time; use the occurrence id from list."
            )
    if len(set(keys)) > 1:
        problems.add("original_start values disagree; send one occurrence id from list.")
    return keys[0] if keys else None


def resolve_event_length(arguments: dict[str, Any], zone: tzinfo) -> dict[str, Any]:
    """Resolve the deferred length once the event's named zone is known."""
    resolved = dict(arguments)
    problems = _Problems(REFUSAL_PREFIX, render_call)
    _read_length(resolved, problems, zone=zone)
    problems.raise_if_any(resolved)
    return resolved


def _read_length(
    arguments: dict[str, Any], problems: _Problems, *, zone: tzinfo | None = None
) -> None:
    """Turn a create or update length into the end it gives, counted from the start sent."""
    if arguments["action"] == "create" and arguments.get("kind") == "reminder":
        raise ToolContractError(
            REFUSAL_PREFIX + "a reminder has no duration. Send start without duration or end. "
            'For an appointment, use kind "event" with start and duration.'
        )
    length = arguments["duration"]
    minutes = duration_minutes(length)
    if arguments["action"] == "create" and "start" not in arguments:
        # Keep the length for create's missing-field recovery; end cannot replace start.
        if minutes is not None:
            arguments["duration"] = minutes
        return
    start = arguments.get("start")
    start = start.strip() if isinstance(start, str) else None
    if (
        zone is None
        and minutes is not None
        and (
            (arguments["action"] == "update" and "id" in arguments)
            or (arguments["action"] in {"create", "update"} and start and not _DATE.match(start))
        )
    ):
        # Even an update without start needs the stored kind before suggesting end.
        arguments["duration"] = minutes
        return
    del arguments["duration"]
    try:
        ends = None if minutes is None or start is None else _end_after(start, minutes, zone)
    except OverflowError:
        assert minutes is not None
        problems.add(
            f"a duration of {length_text(minutes)} exceeds the calendar range; send end instead."
        )
        arguments.setdefault("end", STAND_INS["end"])
        return
    if ends is None:
        if minutes is None:
            reason = f'duration "{length}" is not a length'
        elif start is None:
            reason = "duration counts from start, which this call does not send"
        elif _DATE.match(start):
            reason = f"an all-day event lasts whole days, but duration {length} is minutes"
        else:
            return  # The calendar explains a malformed start.
        problems.add(f"{reason}; send end instead.")
        arguments.setdefault("end", STAND_INS["end"])
        return
    if "end" in arguments and not any(_same_time(arguments["end"], end) for end in ends):
        problems.choose('"end" and "duration" give different ends:', [{}, {"end": ends[0]}])
        return
    arguments["end"] = ends[0]


def _end_after(start: str, minutes: int, zone: tzinfo | None) -> tuple[str, ...] | None:
    """The nominal end to store and, when distinct, its equivalent exact instant."""
    if _DATE.match(start):
        if minutes % 1440:
            return None
        try:
            return ((date.fromisoformat(start) + timedelta(days=minutes // 1440)).isoformat(),)
        except ValueError:
            return None
    try:
        begin = parse_schedule_datetime(start)
    except ValueError:
        return None
    length = timedelta(minutes=minutes)
    if zone is None:
        return ((begin + length).isoformat(timespec="seconds"),)
    if begin.tzinfo is not None:
        begin = begin.astimezone(zone).replace(tzinfo=None)
    end = begin + length
    if begin.fold:
        # A local time alone would select the first occurrence of this hour.
        return (end.replace(tzinfo=zone, fold=1).isoformat(timespec="seconds"),)
    # Preserve the nominal series length even when a spring gap shifts the endpoints.
    _, last = resolve_local_span(begin, zone, length)
    return end.isoformat(timespec="seconds"), last.isoformat(timespec="seconds")


def _is_time(text: str) -> bool:
    # Keep timestamp-shaped input for validation even if its offset is
    # malformed. Dropping it could silently accept a conflicting start.
    if re.match(r"^\d{4}-?\d{2}-?\d{2}[Tt ]\d", text.strip()):
        return True
    try:
        parse_schedule_datetime(text.strip())
    except ValueError:
        return False
    return True


def _same_time(left: object, right: str) -> bool:
    if not isinstance(left, str):
        return False
    left = left.strip()
    # A date and midnight on that date have different calendar semantics.
    if bool(_DATE.match(left)) != bool(_DATE.match(right)):
        return False
    try:
        return parse_schedule_datetime(left) == parse_schedule_datetime(right)
    except ValueError:
        return left == right
