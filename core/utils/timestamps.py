"""Canonical UTC timestamps for durable storage.

Every stored timestamp uses the fixed-width form ``YYYY-MM-DDTHH:MM:SS.ffffffZ``:
ISO 8601 with an explicit UTC designator, so plain text order equals time order.
This module is the one owner of that form: formatting, parsing and
normalization. Readers of incoming data still accept other ISO 8601 forms with
an explicit offset, such as ``+00:00`` or a missing fraction, and normalize
them on write. A value without an offset is never guessed and raises
``ValueError``. Readers of stored values use :func:`parse_canonical_timestamp`,
which accepts the canonical form only: anything else there is bad data.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

_CANONICAL_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_OFFSET_FIELDS = re.compile(r"[+-]\d{2}:?(\d{2})(?::?(\d{2}))?(?:[.,]\d+)?\Z")


def named_timezone(name: str) -> tzinfo:
    """Resolve an application timezone, including UTC on hosts without IANA data."""
    return UTC if name == "UTC" else ZoneInfo(name)


def first_offset_change(zone: tzinfo, low: datetime, high: datetime) -> datetime:
    """Bisect UTC seconds straddling one zone transition, returning its first second."""
    before = low.astimezone(zone).utcoffset()
    first, last = 0, int((high - low).total_seconds())
    while last - first > 1:
        middle = (first + last) // 2
        if (low + timedelta(seconds=middle)).astimezone(zone).utcoffset() == before:
            first = middle
        else:
            last = middle
    return low + timedelta(seconds=last)


def civil_date_edge(
    wall: datetime, zone: tzinfo, *, end: bool
) -> tuple[datetime, tuple[datetime, datetime] | None]:
    """Resolve local midnight or time.max to an inclusive UTC edge and a half-open hole."""
    early = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
    late = wall.replace(tzinfo=zone, fold=1).astimezone(UTC)
    if early == late:
        return early, None
    low, high = sorted((early.replace(microsecond=0), late.replace(microsecond=0)))
    transition = first_offset_change(zone, low, high)
    if early > late:
        # A skipped boundary (possibly an entire date) has no local reading.
        return (transition - timedelta.resolution if end else transition), None
    # A rollback across midnight interleaves dates. A normal repeated
    # midnight has no hole and both folds stay in the selection.
    gap = (early + timedelta.resolution, transition) if end else (transition, late)
    return (late if end else early), gap if gap[0] < gap[1] else None


def parse_schedule_datetime(text: str) -> datetime:
    """Read a local or offset date-time without carrying invalid offset fields."""
    parsed = datetime.fromisoformat(text)
    # fromisoformat accepts +05:75 as +06:15. Check the original fields
    # before normalizing to UTC. Stored timestamps always end in Z.
    if (
        parsed.tzinfo is not None
        and not text.endswith("Z")
        and (match := _OFFSET_FIELDS.search(text))
        and any(int(part) >= 60 for part in match.groups(default="0"))
    ):
        raise ValueError("invalid UTC offset")
    return parsed


def format_canonical_timestamp(value: datetime) -> str:
    """Format an aware *value* as a canonical UTC timestamp."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include timezone information")
    try:
        utc_value = value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("timestamp is outside the supported UTC range") from exc
    return utc_value.strftime(_CANONICAL_FORMAT)


def parse_timestamp(value: str) -> datetime:
    """Parse ISO 8601 with an explicit offset (``Z`` or ``±HH:MM``) as aware UTC.

    A malformed value or one without an offset raises ``ValueError``.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp must be a non-empty ISO 8601 string")
    text = value[:-1] + "Z" if value.endswith("z") else value
    try:
        parsed = parse_schedule_datetime(text)
    except ValueError as exc:
        raise ValueError(f"invalid ISO 8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp must include timezone information: {value!r}")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("timestamp is outside the supported UTC range") from exc


def parse_canonical_timestamp(value: str) -> datetime:
    """Parse a stored canonical timestamp as aware UTC.

    Any other form raises ``ValueError``, including valid ISO 8601 text with
    another offset spelling or fraction width: a stored value was written in
    the canonical form, so a different one is bad data, and text comparisons
    of stored values rely on the fixed width.
    """
    parsed = parse_timestamp(value)
    if format_canonical_timestamp(parsed) != value:
        raise ValueError(f"timestamp is not in the canonical stored form: {value!r}")
    return parsed


def is_canonical_timestamp(value: object) -> bool:
    """Whether *value* is text in the canonical stored form.

    For validating a stored record whose other damage is also reported as a
    whole, where a raised ``ValueError`` would carry nothing more.
    """
    if not isinstance(value, str):
        return False
    try:
        parse_canonical_timestamp(value)
    except ValueError:
        return False
    return True


def canonical_timestamp(value: str | datetime) -> str:
    """Return *value*, an aware datetime or ISO 8601 text, as a canonical UTC timestamp."""
    if isinstance(value, datetime):
        return format_canonical_timestamp(value)
    return format_canonical_timestamp(parse_timestamp(value))


def utc_now_timestamp() -> str:
    """Return the current time as a canonical UTC timestamp."""
    return format_canonical_timestamp(datetime.now(UTC))
