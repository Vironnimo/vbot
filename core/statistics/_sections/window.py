"""Report windows: bounds, the previous window and series buckets.

A window is half-open: ``since`` (floored to the hour) is inside it and
``until`` (ceiled to the next hour) is not. A measurement period preserves its
exact start instead. Aggregates keyed by UTC hour and
facts keyed by instant select with the same bounds, so every section of one
report covers exactly the same time. Run starts and errors use exact local
dates. Hourly Usage aggregates fold into the local date of their start. A window of at
most ``HOUR_BUCKET_SPAN`` has hour buckets in its series, a longer or
all-time window local days.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfoNotFoundError

from core.statistics._projection import MICROSECONDS_PER_HOUR, datetime_instant, hour_sql
from core.utils.timestamps import civil_date_edge, format_canonical_timestamp, named_timezone

JsonObject = dict[str, object]

_HOUR = timedelta(hours=1)
# The longest window whose series have one point per hour instead of per day.
HOUR_BUCKET_SPAN = timedelta(hours=48)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Bounds of an open window side, beyond every stored instant and hour.
_MIN = -(2**62)
_MAX = 2**62
_FIRST_INSTANT = datetime.min.replace(tzinfo=UTC)


class StatisticsWindowBoundsError(ValueError):
    """The requested time window cannot be represented by a Statistics report."""


def _in_zone(value: datetime, zone: tzinfo) -> datetime:
    try:
        return value.astimezone(zone)
    except OverflowError as error:
        raise StatisticsWindowBoundsError(
            "The requested time is outside the range supported in this timezone"
        ) from error


def floor_hour(value: datetime) -> datetime:
    """Return the start of the UTC hour containing an aware ``value``."""
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def ceil_hour(value: datetime) -> datetime:
    """Return the first UTC hour start at or after an aware ``value``."""
    utc = value.astimezone(UTC)
    floored = floor_hour(utc)
    try:
        return floored if floored == utc else floored + _HOUR
    except OverflowError as error:
        raise StatisticsWindowBoundsError("until exceeds the last UTC hour boundary") from error


def zone_for(name: str) -> tzinfo:
    """Return the IANA zone ``name``; an unknown or malformed name raises ``ValueError``."""
    try:
        return named_timezone(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"unknown timezone: {name!r}") from error


def hour_start(hour: int) -> datetime:
    """Return the UTC start of an hour number (``instant // MICROSECONDS_PER_HOUR``)."""
    return _EPOCH + timedelta(hours=hour)


def hour_timestamp(hour: int) -> str:
    return format_canonical_timestamp(hour_start(hour))


def instant_timestamp(instant: int) -> str:
    """Return the canonical timestamp of an instant in UTC microseconds."""
    return format_canonical_timestamp(_EPOCH + timedelta(microseconds=instant))


@dataclass(frozen=True)
class ReportWindow:
    """One report's window, its calendar zone and the report clock."""

    since: datetime | None
    until: datetime | None
    zone: tzinfo
    now: datetime
    measurement_period: bool = False

    @classmethod
    def create(
        cls,
        *,
        since: datetime | None,
        until: datetime | None,
        timezone: str,
        now: datetime,
        measurement_period: bool = False,
    ) -> ReportWindow:
        """Align requested bounds to hours; ``since`` after ``until`` raises ``ValueError``."""
        since = _in_zone(since, UTC) if since is not None else None
        until = _in_zone(until, UTC) if until is not None else None
        if since is not None and until is not None and since > until:
            raise ValueError("since must not be after until")
        window = cls(
            since=since if measurement_period or since is None else floor_hour(since),
            until=None if until is None else ceil_hour(until),
            zone=zone_for(timezone),
            now=now,
            measurement_period=measurement_period,
        )
        # Even reports without local day buckets expose both aligned bounds.
        for bound in (window.since, window.until):
            if bound is not None:
                _in_zone(bound, window.zone)
        return window

    @property
    def instants(self) -> tuple[int, int]:
        """The half-open ``[low, high)`` instant bounds (UTC microseconds)."""
        return (
            _MIN if self.since is None else datetime_instant(self.since),
            _MAX if self.until is None else datetime_instant(self.until),
        )

    @property
    def hours(self) -> tuple[int, int]:
        """The half-open ``[low, high)`` hour-number bounds."""
        low, high = self.instants
        return (
            _MIN if self.since is None else low // MICROSECONDS_PER_HOUR,
            _MAX if self.until is None else high // MICROSECONDS_PER_HOUR,
        )

    @property
    def windowed(self) -> bool:
        return self.since is not None or self.until is not None

    @property
    def length(self) -> timedelta | None:
        """The window's length; ``None`` without ``since``.

        Without ``until`` the window runs to the current hour's end.
        """
        if self.since is None:
            return None
        # An open series includes the current hour even at its first instant.
        if self.until is None:
            return max(floor_hour(self.now) - self.since + _HOUR, timedelta(0))
        return max(self.until - self.since, timedelta(0))

    @property
    def bucket(self) -> str:
        """``"hour"`` for a window of at most ``HOUR_BUCKET_SPAN``, else ``"day"``."""
        length = self.length
        return "hour" if length is not None and length <= HOUR_BUCKET_SPAN else "day"

    def previous(self) -> ReportWindow | None:
        """The window of equal length that ends at ``since``; ``None`` without ``since``."""
        length = self.length
        if self.measurement_period or self.since is None or length is None:
            return None
        if length > self.since - _FIRST_INSTANT:
            return None
        return ReportWindow(self.since - length, self.since, self.zone, self.now)

    def echo(self) -> JsonObject:
        return {
            "since": None if self.since is None else format_canonical_timestamp(self.since),
            "until": None if self.until is None else format_canonical_timestamp(self.until),
            "timezone": str(self.zone),
            "bucket": self.bucket,
        }


class LocalCalendar:
    """Convert instants to wall hours, keeping the local date and hour together."""

    def __init__(self, zone: tzinfo) -> None:
        self._zone = zone
        self._days: dict[int, int] = {}

    def wall_hour(self, instant: int) -> int:
        """SQL grouping key. Both occurrences of a repeated hour count together."""
        if self._zone is UTC:
            return _EPOCH.toordinal() * 24 + instant // MICROSECONDS_PER_HOUR
        local = _in_zone(_EPOCH + timedelta(microseconds=instant), self._zone)
        return local.toordinal() * 24 + local.hour

    def day(self, hour: int) -> int:
        """Local date ordinal at the start of a UTC hour, for Usage aggregates."""
        cached = self._days.get(hour)
        if cached is None:
            cached = _in_zone(hour_start(hour), self._zone).toordinal()
            self._days[hour] = cached
        return cached


def local_day_exists(ordinal: int, zone: tzinfo) -> bool:
    """A midnight gap can skip part of a day or the entire local date."""
    midnight = datetime.fromordinal(ordinal)
    if zone.utcoffset(midnight) == zone.utcoffset(midnight.replace(fold=1)):
        return True
    first, _ = civil_date_edge(midnight, zone, end=False)
    return first.astimezone(zone).toordinal() == ordinal


class SeriesBuckets:
    """The points of one report's time series: hours of a short window, else local days.

    A day point is keyed ``date`` (local ISO date), an hour point
    ``hour_start`` (canonical UTC timestamp of the hour). Every bucket from
    the series start to its end is present, gaps included.
    """

    def __init__(self, window: ReportWindow, calendar: LocalCalendar) -> None:
        self._window = window
        self._calendar = calendar
        self._hourly = window.bucket == "hour"
        self._keys: dict[int, str] = {}
        self._skipped: dict[range, frozenset[int]] = {}
        self.field = "hour_start" if self._hourly else "date"

    def instant_sql(self, column: str) -> str:
        """UTC hour number for a short series, local date ordinal otherwise."""
        return hour_sql(column) if self._hourly else f"(stats_wall_hour({column}) / 24)"

    def from_hour(self, hour: int) -> int:
        return hour if self._hourly else self._calendar.day(hour)

    def keys(self, active: Collection[int]) -> list[str]:
        """Every bucket key around the active buckets, in order."""
        buckets = self._range(active)
        skipped = self._skipped_dates(buckets)
        return [self.key(bucket) for bucket in buckets if bucket not in skipped]

    def span(self, active: Collection[int]) -> tuple[str, int, list[str]] | None:
        """Describe empty buckets without materializing their rows."""
        buckets = self._range(active)
        if not buckets:
            return None
        skipped = self._skipped_dates(buckets)
        return (
            self.key(buckets.start),
            len(buckets) - len(skipped),
            [self.key(day) for day in sorted(skipped)],
        )

    def _skipped_dates(self, buckets: range) -> frozenset[int]:
        zone = self._window.zone
        if self._hourly or zone is UTC:
            return frozenset()
        if buckets not in self._skipped:
            # The endpoints are observed instants, possibly at datetime's limits.
            self._skipped[buckets] = frozenset(
                day for day in buckets[1:-1] if not local_day_exists(day, zone)
            )
        return self._skipped[buckets]

    def _from_instant(self, instant: int) -> int:
        if self._hourly:
            return instant // MICROSECONDS_PER_HOUR
        return self._calendar.wall_hour(instant) // 24

    def _range(self, active: Collection[int]) -> range:
        window = self._window
        low, high = window.instants
        # Midnight may lie inside the final UTC hour, even in an empty series.
        last = high - 1 if window.until is not None else datetime_instant(window.now)
        if not active and (last < low or window.since is None):
            return range(0)
        first_bucket = self._from_instant(low) if window.since is not None else min(active)
        last_bucket = self._from_instant(last)
        # A zone can briefly return to the previous date after midnight.
        # Include every date with activity, even when it lies past an edge.
        if active:
            first_bucket = min(first_bucket, min(active))
            last_bucket = max(last_bucket, max(active))
        return range(first_bucket, last_bucket + 1)

    def key(self, bucket: int) -> str:
        """Render a UTC hour number or local date ordinal."""
        key = self._keys.get(bucket)
        if key is None:
            key = hour_timestamp(bucket) if self._hourly else date.fromordinal(bucket).isoformat()
            self._keys[bucket] = key
        return key
