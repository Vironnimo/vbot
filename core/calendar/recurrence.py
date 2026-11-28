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
from calendar import monthrange
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import cast, override
from zoneinfo import ZoneInfo

from dateutil.rrule import rrule, rrulebase, rrulestr

from core.calendar.errors import CalendarValidationError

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
_WEEKDAY = r"(?:MO|TU|WE|TH|FR|SA|SU)"
_ORDINAL_WEEKDAY = re.compile(rf"([+-]?[0-9]+){_WEEKDAY}|{_WEEKDAY}\(([+-]?[0-9]+)\)")
_PREFIX = "RRULE:"
_END_OF_DAY = time(23, 59, 59)
# The Gregorian calendar repeats every 400 years, weekdays included.
_CYCLE_YEARS = 400
_CYCLE_PERIODS = {"DAILY": 146097, "WEEKLY": 20871, "MONTHLY": 4800, "YEARLY": 400}
_MAX_YEAR = 9999
_RULE_EXAMPLE = "such as FREQ=WEEKLY;BYDAY=MO,WE"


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
    zone: ZoneInfo | None,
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
    text = "".join(value.split()).upper()
    if text.startswith(_PREFIX):
        text = text[len(_PREFIX) :]
    text = text.strip(";")
    if not text:
        return None
    if len(text) > MAX_RRULE_LENGTH:
        raise CalendarValidationError(f"rrule must not exceed {MAX_RRULE_LENGTH} characters")
    parts = _rule_parts(text)
    _check_parts(parts, all_day=zone is None)
    if new_rule and "BYDAY" in parts:
        for item in parts["BYDAY"].split(","):
            ordinal = _weekday_ordinal(item)
            if ordinal is not None and (
                not 1 <= abs(ordinal) <= 53
                or parts["FREQ"] not in {"MONTHLY", "YEARLY"}
                or "BYWEEKNO" in parts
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
    rule_text: str, start: datetime, zone: ZoneInfo | None, anchor_utc: str | None = None
) -> rrulebase:
    """The dateutil rule of a stored RRULE for an event starting at ``start``.

    ``start`` and ``zone`` mean what they mean for :func:`normalize_rrule`.
    """
    return _build(_rule_parts(rule_text), start, zone, anchor_utc)


def resolve_local_span(
    naive_start: datetime, tz: ZoneInfo, duration: timedelta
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
    starts = len(parts.get("BYHOUR", "0").split(",")) * len(parts.get("BYMINUTE", "0").split(","))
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
    parts: dict[str, str], start: datetime, zone: ZoneInfo | None, anchor_utc: str | None = None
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
    try:
        rule = cast(rrule, rrulestr(f"{_PREFIX}{expanded}", dtstart=start))
    except (ValueError, TypeError) as error:
        raise CalendarValidationError(f"rrule is not valid: {error}") from error
    until = parts.get("UNTIL")
    limit = None if until is None else _until(until, zone)
    if limit is not None and limit.tzinfo is None:
        rule = rule.replace(until=limit)
        limit = None
    if limit is not None or bound_start:
        assert zone is not None
        count = int(parts["COUNT"]) if bound_start and "COUNT" in parts else None
        return _InstantRule(rule, start, anchor, limit, zone, count)
    return rule


class _InstantRule(rrulebase):
    """Keep local rule keys, but bound resolved starts by exact DTSTART and UNTIL.

    Local order is not UTC order inside a forward gap: an excluded shifted
    start may precede another valid start. Stop only beyond the largest legal
    UTC offset, and filter rather than stopping at the first excluded start.
    """

    def __init__(
        self,
        rule: rrule,
        start: datetime,
        anchor: datetime | None,
        until: datetime | None,
        zone: ZoneInfo,
        count: int | None,
    ) -> None:
        super().__init__()
        if until is not None:
            local_limit = until.replace(tzinfo=None)
            margin = min(timedelta(days=1), datetime.max - local_limit)
            rule = rule.replace(until=local_limit + margin)
        self._rule = rule
        self._start = start
        self._anchor = anchor
        self._until = until
        self._zone = zone
        self._count = count

    @override
    def __iter__(self) -> Iterator[datetime]:
        count = 0
        for moment in self._rule:
            try:
                instant = (
                    self._anchor
                    if moment == self._start and self._anchor is not None
                    else moment.replace(tzinfo=self._zone, fold=0).astimezone(UTC)
                )
            except OverflowError:
                # This local start falls outside the representable UTC range.
                continue
            if self._anchor is not None and instant < self._anchor:
                continue
            if self._until is not None and instant > self._until:
                continue
            count += 1
            yield moment
            if self._count is not None and count >= self._count:
                break
        self._len = count


def _until(text: str, zone: ZoneInfo | None) -> datetime:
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
    if not FIRST_EVENT_YEAR <= start.year <= LAST_EVENT_YEAR:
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
    if "UNTIL" in parts and rule.after(first, inc=True) is None:
        raise CalendarValidationError("rrule UNTIL ends the repetition before its first occurrence")


__all__ = [
    "MAX_RRULE_COUNT",
    "MAX_RRULE_INTERVAL",
    "RRULE_FREQUENCIES",
    "build_rule",
    "normalize_rrule",
    "parse_date_string",
    "resolve_local_span",
]
