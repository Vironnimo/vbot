"""Bound the local keys of a dateutil rule by UTC instants."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import override

from dateutil.rrule import rrule, rrulebase


class InstantRule(rrulebase):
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
        zone: tzinfo,
        count: int | None,
        *,
        year_shift: int = 0,
    ) -> None:
        super().__init__()
        if until is not None:
            local_limit = until.replace(tzinfo=None)
            margin = min(timedelta(days=1), datetime.max - local_limit)
            local_limit += margin
            rule = rule.replace(until=local_limit.replace(year=local_limit.year - year_shift))
        self._year_shift = year_shift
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
            # Restore dates expanded in an earlier Gregorian cycle before
            # applying any zone or instant comparisons.
            if self._year_shift:
                year = moment.year + self._year_shift
                if year > datetime.max.year:
                    break
                moment = moment.replace(year=year)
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
