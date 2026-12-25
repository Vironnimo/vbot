"""RFC 5545 repetition rules of calendar events.

An event repeats by one RRULE, stored without its ``RRULE:`` prefix. A timed
event repeats at a local wall-clock time in its IANA zone, so "every Monday
09:00" stays 09:00 across DST transitions: dateutil expands the rule on naive
local datetimes, and the zone is attached to each occurrence afterwards. An
all-day event repeats on dates, expanded from local midnight.

The calendar expands rules of daily or coarser frequency with every BY part
RFC 5545 defines except BYSECOND. A rule that never produces an occurrence is
refused instead of being stored.
"""

from __future__ import annotations

import math
import re
from calendar import firstweekday, monthrange
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from typing import TYPE_CHECKING, cast

from core.calendar.errors import CalendarStorageError, CalendarValidationError

if TYPE_CHECKING:
    from dateutil.rrule import rrule, rrulebase

RRULE_FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
MAX_RRULE_INTERVAL = 1000
MAX_RRULE_COUNT = 10000
MAX_RRULE_LENGTH = 500
# BYHOUR x BYMINUTE: how many starts a rule may give one day.
MAX_DAILY_STARTS = 24
# Events start in these years: the probe below shifts a start by whole Gregorian
# cycles towards the last year dateutil expands.
FIRST_EVENT_YEAR = 1000
LAST_EVENT_YEAR = 9000

_PARTS = (
    "FREQ",
    "INTERVAL",
    "COUNT",
    "UNTIL",
    "BYMONTH",
    "BYWEEKNO",
    "BYYEARDAY",
    "BYMONTHDAY",
    "BYDAY",
    "BYHOUR",
    "BYMINUTE",
    "BYSETPOS",
    "WKST",
)
_CALENDAR_SELECTORS = {
    "BYMONTH": (12, False),
    "BYMONTHDAY": (31, True),
    "BYYEARDAY": (366, True),
    "BYWEEKNO": (53, True),
}
_UNTIL = re.compile(r"(\d{8})(?:T(\d{6})(Z?))?")
_WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_WEEKDAY = "(?:" + "|".join(_WEEKDAYS) + ")"
_ORDINAL_WEEKDAY = re.compile(rf"([+-]?[0-9]+){_WEEKDAY}|{_WEEKDAY}\(([+-]?[0-9]+)\)")
_PREFIX = "RRULE:"
_END_OF_DAY = time(23, 59, 59)
# The Gregorian calendar repeats every 400 years, weekdays included.
_CYCLE_YEARS = 400
_CYCLE_PERIODS = {"DAILY": 146097, "WEEKLY": 20871, "MONTHLY": 4800, "YEARLY": 400}
_MAX_YEAR = 9999
_RULE_EXAMPLE = "such as FREQ=WEEKLY;BYDAY=MO,WE"


def is_event_year(year: int) -> bool:
    """Whether Calendar accepts a start in this year in the event's own zone."""
    return FIRST_EVENT_YEAR <= year <= LAST_EVENT_YEAR


def parse_date_string(value: object, *, field_name: str) -> date:
    """Parse a strict ``YYYY-MM-DD`` calendar date."""
    if not isinstance(value, str) or not value.strip():
        raise CalendarValidationError(f"{field_name} must be a date in YYYY-MM-DD form")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise CalendarValidationError(f"{field_name} must be a date in YYYY-MM-DD form") from error


def normalize_rrule(
    value: object,
    *,
    start: datetime,
    zone: tzinfo | None,
    anchor_utc: str | None = None,
    new_rule: bool = False,
) -> str | None:
    """Validate one RRULE text for an event starting at ``start``; return its stored form.

    ``start`` is the event's naive local start, midnight for an all-day event;
    ``zone`` is a timed event's zone and None for an all-day event. An ``RRULE:``
    prefix and any letter case are accepted. None or an empty text means no
    repetition. The stored form names FREQ first and keeps the other parts in
    the order given.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise CalendarValidationError(f"rrule must be a text {_RULE_EXAMPLE}")
    if value == "":
        return None
    text = value.strip().upper()
    # Permit spacing around separators without joining distinct numbers or words.
    if new_rule and re.search(r"[^:;=,\s]\s+[^:;=,\s]", text):
        raise CalendarValidationError("rrule allows spaces only around separators (: ; = ,)")
    text = "".join(text.split())
    if text.startswith(_PREFIX):
        text = text[len(_PREFIX) :]
    text = text.strip(";")
    if not text:
        raise CalendarValidationError(
            f'rrule needs a rule {_RULE_EXAMPLE}. To stop repeating, send rrule=""'
        )
    if len(text) > MAX_RRULE_LENGTH:
        raise CalendarValidationError(f"rrule must not exceed {MAX_RRULE_LENGTH} characters")
    parts = _rule_parts(text)
    _check_parts(parts, all_day=zone is None)
    if new_rule:
        # dateutil parses these lists with int(), silently joining 1_2 into 12.
        for name in ("BYHOUR", "BYMINUTE", "BYSETPOS"):
            if "_" in parts.get(name, ""):
                raise CalendarValidationError(
                    f"rrule is not valid: invalid '{name}': {parts[name]}"
                )
    if (
        new_rule
        and "BYSETPOS" in parts
        and not any(name.startswith("BY") and name != "BYSETPOS" for name in parts)
    ):
        raise CalendarValidationError("rrule BYSETPOS needs another BY part such as BYDAY")
    if "BYDAY" in parts:
        for item in parts["BYDAY"].split(","):
            ordinal = _weekday_ordinal(item)
            # dateutil accepts malformed parentheses and can index past the year
            # when a disguised ordinal bypasses the bounds in _build.
            if ordinal is None and item not in _WEEKDAYS:
                raise CalendarValidationError(
                    f"rrule is not valid: invalid 'BYDAY': {parts['BYDAY']}"
                )
            if (
                new_rule
                and ordinal is not None
                and (
                    not 1 <= abs(ordinal) <= 53
                    or parts["FREQ"] not in {"MONTHLY", "YEARLY"}
                    or "BYWEEKNO" in parts
                )
            ):
                raise CalendarValidationError(
                    "A numbered BYDAY needs an ordinal from 1 to 53 (positive or negative) "
                    "and a MONTHLY or YEARLY rule without BYWEEKNO."
                )
    if not text.isascii():
        raise CalendarValidationError(f"rrule must be plain ASCII text {_RULE_EXAMPLE}")
    rule = _build(parts, start, zone, anchor_utc)
    _check_first_occurrence(rule, parts, start)
    ordered = {"FREQ": parts["FREQ"]} | parts
    return ";".join(f"{key}={item}" for key, item in ordered.items())


def build_rule(
    rule_text: str,
    start: datetime,
    zone: tzinfo | None,
    anchor_utc: str | None = None,
    *,
    lower: datetime | None = None,
) -> rrulebase:
    """The dateutil rule of a stored RRULE for an event starting at ``start``.

    ``start`` and ``zone`` mean what they mean for :func:`normalize_rrule`.
    With a lower bound, the rule preserves all occurrences from that bound onward.
    """
    parts = _rule_parts(rule_text)
    cursor = _seek_start(parts, start, lower)
    return _build(parts, start, zone, anchor_utc, cursor=cursor)


def iter_rule_keys(
    rule_text: str,
    start: datetime,
    zone: tzinfo | None,
    anchor_utc: str | None,
    lower: datetime,
) -> Iterator[datetime]:
    """Expand from the lower bound, recovering dateutil's last incomplete week."""
    rule = build_rule(rule_text, start, zone, anchor_utc, lower=lower)
    try:
        yield from rule.xafter(lower, inc=True)
    except ValueError as error:
        parts = _rule_parts(rule_text)
        if parts["FREQ"] != "WEEKLY" or str(error) != "year must be in 1..9999, not 10000":
            raise
        # Without BYSETPOS dateutil already emitted all representable days.
        # With it the whole last week is built before any day is emitted.
        if "BYSETPOS" not in parts:
            return
        week_start = _WEEKDAYS.index(parts["WKST"]) if "WKST" in parts else firstweekday()
        last = datetime.combine(date.max, time.min)
        lower = max(lower, last - timedelta(days=(last.weekday() - week_start) % 7))
        cursor = _seek_start(parts, start, lower)
        safe = _build(parts, start, zone, anchor_utc, cursor=cursor, year_shift=_CYCLE_YEARS)
        yield from safe.xafter(lower, inc=True)


def _seek_start(parts: dict[str, str], start: datetime, lower: datetime | None) -> datetime:
    """Skip whole rule intervals; dateutil selects days within each period.

    Keep the anchor's time, weekday for weeks, day for months, and month/day
    for years so implicit BY defaults stay valid. Leave two whole periods
    before the requested one: the first week may be partial and BYSETPOS
    must see every key of the requested period.
    """
    if lower is None or lower <= start or "COUNT" in parts:
        return start
    step = int(parts.get("INTERVAL", "1"))
    freq = parts["FREQ"]
    if freq in {"DAILY", "WEEKLY"}:
        days = step * (7 if freq == "WEEKLY" else 1)
        periods = (lower.date() - start.date()).days // days
        return start + timedelta(days=max(0, periods - 2) * days)
    months = step * (12 if freq == "YEARLY" else 1)
    difference = (lower.year - start.year) * 12 + lower.month - start.month
    periods = difference // months
    while periods > 2:
        year, month = divmod(start.year * 12 + start.month - 1 + (periods - 2) * months, 12)
        if start.day <= monthrange(year, month + 1)[1]:
            return start.replace(year=year, month=month + 1)
        periods -= 1
    return start


@lru_cache(maxsize=256)
def _stored_rule(parser: Callable[..., rrulebase], rule_text: str, cursor: datetime) -> rrule:
    # Cache the parsed rule only. Each iterator expands independently and does
    # not accumulate historical occurrences in a dateutil cache.
    return cast("rrule", parser(rule_text, dtstart=cursor))


def resolve_local_span(
    naive_start: datetime, tz: tzinfo, duration: timedelta
) -> tuple[datetime, datetime]:
    """Return one wall-clock occurrence's UTC (start, end).

    A start in a DST gap is shifted forward by the gap (round-trip through the
    pre-transition offset, RFC 5545 section 3.3.5 / erratum 4271); ambiguous
    starts use the first occurrence (fold=0). The duration is wall-clock time.
    """
    local_start = naive_start.replace(tzinfo=tz).astimezone(UTC).astimezone(tz)
    return local_start.astimezone(UTC), (local_start + duration).astimezone(UTC)


def _rule_parts(text: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for item in text.split(";"):
        key, separator, part_value = item.partition("=")
        if not separator or not key or not part_value:
            raise CalendarValidationError(
                f'rrule part "{item}" must be NAME=VALUE, {_RULE_EXAMPLE}'
            )
        if key not in _PARTS:
            raise CalendarValidationError(f"rrule part {key} is not supported")
        if key in parts:
            raise CalendarValidationError(f"rrule gives {key} twice")
        parts[key] = part_value
    return parts


def _check_parts(parts: dict[str, str], *, all_day: bool) -> None:
    frequency = parts.get("FREQ")
    if frequency not in RRULE_FREQUENCIES:
        raise CalendarValidationError("rrule FREQ must be DAILY, WEEKLY, MONTHLY or YEARLY")
    _check_whole_number(parts, "INTERVAL", MAX_RRULE_INTERVAL)
    _check_whole_number(parts, "COUNT", MAX_RRULE_COUNT)
    if "COUNT" in parts and "UNTIL" in parts:
        raise CalendarValidationError("rrule must give COUNT or UNTIL, not both")
    if "UNTIL" in parts and _UNTIL.fullmatch(parts["UNTIL"]) is None:
        raise CalendarValidationError(
            "rrule UNTIL must be a date such as 20301231, or a time such as 20301231T235959Z"
        )
    for name, (maximum, signed) in _CALENDAR_SELECTORS.items():
        if name in parts:
            _check_calendar_selector(name, parts[name], maximum, signed=signed)
    if all_day and ("BYHOUR" in parts or "BYMINUTE" in parts):
        raise CalendarValidationError(
            "an all-day event repeats on days; rrule must not give BYHOUR or BYMINUTE"
        )
    starts = 1
    for name in ("BYHOUR", "BYMINUTE"):
        try:
            starts *= len({int(value) for value in parts.get(name, "0").split(",")})
        except ValueError as error:
            raise CalendarValidationError(f"rrule {name} must list whole numbers") from error
    if starts > MAX_DAILY_STARTS:
        raise CalendarValidationError(
            f"rrule must not repeat more than {MAX_DAILY_STARTS} times a day"
        )


def _check_whole_number(parts: dict[str, str], key: str, maximum: int) -> None:
    text = parts.get(key)
    if text is not None and (
        not (text.isascii() and text.isdecimal()) or not 1 <= int(text) <= maximum
    ):
        raise CalendarValidationError(f"rrule {key} must be a whole number from 1 to {maximum}")


def _check_calendar_selector(name: str, values: str, maximum: int, *, signed: bool) -> None:
    """Reject out-of-range selectors that dateutil can silently ignore."""
    allowed = f"1 to {maximum}" if not signed else f"-{maximum} to -1 or 1 to {maximum}"
    for value in values.split(","):
        if re.fullmatch(r"[+-]?[0-9]+", value):
            number = int(value)
            if 1 <= (abs(number) if signed else number) <= maximum:
                continue
        raise CalendarValidationError(f"rrule {name} value {value!r} must be from {allowed}")


def _weekday_ordinal(day: str) -> int | None:
    match = _ORDINAL_WEEKDAY.fullmatch(day)
    return int(match[1] or match[2]) if match else None


def _build(
    parts: dict[str, str],
    start: datetime,
    zone: tzinfo | None,
    anchor_utc: str | None = None,
    *,
    cursor: datetime | None = None,
    year_shift: int = 0,
) -> rrulebase:
    if "BYDAY" in parts and parts["FREQ"] in {"MONTHLY", "YEARLY"}:
        # dateutil can index beyond the year for a weekday ordinal larger
        # than its containing month or year.
        maximum = 5 if parts["FREQ"] == "MONTHLY" or "BYMONTH" in parts else 53
        weekdays = [
            day
            for day in parts["BYDAY"].split(",")
            if (ordinal := _weekday_ordinal(day)) is None or abs(ordinal) <= maximum
        ]
        if not weekdays:
            raise CalendarValidationError("rrule produces no occurrence")
        plain = set(weekdays).intersection(_WEEKDAYS)
        if plain and any(_weekday_ordinal(day) is not None for day in weekdays):
            # dateutil intersects its plain and numbered weekday masks. Give
            # it one numbered mask so BYDAY is a union, before BYSETPOS/COUNT.
            weekdays = [day for day in weekdays if day not in plain]
            weekdays.extend(f"{n}{day}" for day in sorted(plain) for n in range(1, maximum + 1))
        parts = {**parts, "BYDAY": ",".join(weekdays)}
    anchor = None if anchor_utc is None else datetime.fromisoformat(anchor_utc)
    bound_start = False
    if zone is not None:
        first_fold = start.replace(tzinfo=zone, fold=0).astimezone(UTC)
        anchor = anchor or first_fold
        # A later nominal key can resolve before DTSTART when the anchor
        # selects the second fold or shifts forward out of a gap.
        bound_start = first_fold != anchor or anchor.astimezone(zone).replace(tzinfo=None) != start
    expanded = ";".join(
        f"{key}={item}"
        for key, item in parts.items()
        if key != "UNTIL" and not (bound_start and key == "COUNT")
    )
    if "WKST" not in parts:
        # dateutil takes its default week start from Python's current calendar.
        expanded += ";WKST=" + _WEEKDAYS[firstweekday()]
    dtstart = cursor or start
    # Leave room for dateutil to finish the last week before we restore
    # local dates and apply any timezone-dependent bounds.
    if year_shift:
        dtstart = dtstart.replace(year=dtstart.year - year_shift)
    try:
        from dateutil.rrule import rrulestr

        rule = _stored_rule(rrulestr, f"{_PREFIX}{expanded}", dtstart)
    except ImportError as error:
        raise CalendarStorageError("Repeating calendar events require python-dateutil") from error
    except (ValueError, TypeError, OverflowError) as error:
        raise CalendarValidationError(f"rrule is not valid: {error}") from error
    until = parts.get("UNTIL")
    limit = None if until is None else _until(until, zone)
    if limit is not None and limit.tzinfo is None:
        rule = rule.replace(until=limit.replace(year=limit.year - year_shift))
        limit = None
    if limit is not None or bound_start or year_shift:
        count = int(parts["COUNT"]) if bound_start and "COUNT" in parts else None
        from core.calendar._instant_rule import InstantRule

        return InstantRule(rule, start, anchor, limit, zone or UTC, count, year_shift=year_shift)
    return rule


def _until(text: str, zone: tzinfo | None) -> datetime:
    """An inclusive local boundary, or an aware UTC instant for a timed UTC UNTIL."""
    match = _UNTIL.fullmatch(text)
    assert match is not None
    try:
        day = datetime.strptime(match.group(1), "%Y%m%d")
        clock = (
            None if match.group(2) is None else datetime.strptime(match.group(2), "%H%M%S").time()
        )
    except ValueError as error:
        raise CalendarValidationError(f"rrule UNTIL {text} is not a real date or time") from error
    if clock is None:
        # A date allows every start of that local day.
        return day if zone is None else datetime.combine(day.date(), _END_OF_DAY)
    moment = datetime.combine(day.date(), clock)
    if match.group(3):
        moment = moment.replace(tzinfo=UTC)
        if zone is not None:
            return moment
        moment = moment.replace(tzinfo=None)
    if zone is None:
        # All-day occurrences start at midnight: a time allows its own day.
        return datetime.combine(moment.date(), time.min)
    return moment


def _check_first_occurrence(rule: rrulebase, parts: dict[str, str], start: datetime) -> None:
    """Refuse a rule without any occurrence from the event's start on.

    dateutil looks for the next occurrence until the year 9999, which takes
    seconds for a rule that has none. Move the start by whole Gregorian cycles,
    keeping enough years for both the calendar and the rule's interval phase
    to repeat. Large intervals can need more than one 400-year cycle to match.
    """
    if not is_event_year(start.year):
        raise CalendarValidationError(
            f"a repeating event must start between the years {FIRST_EVENT_YEAR} and "
            f"{LAST_EVENT_YEAR}"
        )
    if "BYMONTH" in parts and "BYMONTHDAY" in parts:
        months = [int(value) for value in parts["BYMONTH"].split(",")]
        days = [abs(int(value)) for value in parts["BYMONTHDAY"].split(",")]
        if all(1 <= month <= 12 for month in months) and min(days) > max(
            monthrange(2000, month)[1] for month in months
        ):
            # Even a leap year cannot supply any requested day in these months.
            raise CalendarValidationError("rrule produces no occurrence")
    interval = int(parts.get("INTERVAL", "1"))
    cycle_years = _CYCLE_YEARS * interval // math.gcd(_CYCLE_PERIODS[parts["FREQ"]], interval)
    shift = max(0, (_MAX_YEAR - 2 * cycle_years - start.year) // _CYCLE_YEARS * _CYCLE_YEARS)
    unbounded = {key: item for key, item in parts.items() if key not in {"COUNT", "UNTIL"}}
    # Only the Gregorian rule repeats here. Timezone transitions in the
    # surrogate year must not exclude a key from the actual year.
    probe = _build(unbounded, start.replace(year=start.year + shift), None)
    first = next(iter(probe), None)
    if first is None:
        raise CalendarValidationError("rrule produces no occurrence")
    first = first.replace(year=first.year - shift)
    # The Gregorian probe ignores exact instants. A later local key can
    # precede the selected start across a gap or a second-fold anchor.
    if first == start and "UNTIL" not in parts:
        return
    if rule.after(first, inc=True) is not None:
        return
    if "UNTIL" in parts:
        raise CalendarValidationError("rrule UNTIL ends the repetition before its first occurrence")
    raise CalendarValidationError("rrule produces no occurrence")


__all__ = [
    "MAX_RRULE_COUNT",
    "MAX_RRULE_INTERVAL",
    "RRULE_FREQUENCIES",
    "build_rule",
    "is_event_year",
    "iter_rule_keys",
    "normalize_rrule",
    "parse_date_string",
    "resolve_local_span",
]
