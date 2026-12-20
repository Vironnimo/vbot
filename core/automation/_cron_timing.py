"""Cron wall-clock waits and bounded retry timing."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta

# Recheck wall time after bounded monotonic sleeps so NTP corrections do not
# postpone jobs. An application timezone update may wake the current sleeper.
_ONCE_RETRY_DELAY_SECONDS = 60.0

_ONCE_RETRY_BACKOFF_FACTOR = 2.0

_ONCE_RETRY_MAX_DELAY_SECONDS = 3600.0

_WALL_CLOCK_RECHECK_SECONDS = 60.0

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep


def _once_retry_delay(attempt: int) -> float:
    """Backoff delay in seconds for the Nth (1-based) failed once-job fire."""
    maximum_exponent = math.ceil(
        math.log(
            _ONCE_RETRY_MAX_DELAY_SECONDS / _ONCE_RETRY_DELAY_SECONDS,
            _ONCE_RETRY_BACKOFF_FACTOR,
        )
    )
    exponent = min(max(attempt - 1, 0), maximum_exponent)
    delay = _ONCE_RETRY_DELAY_SECONDS * (_ONCE_RETRY_BACKOFF_FACTOR**exponent)
    return min(delay, _ONCE_RETRY_MAX_DELAY_SECONDS)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _retry_at(delay: float) -> datetime:
    """Honor external wait times up to the last representable UTC instant."""
    try:
        return _utc_now() + timedelta(seconds=delay)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


async def _sleep_until_utc(
    target_utc: datetime, *, wake_event: asyncio.Event | None = None
) -> bool:
    """Sleep until a UTC instant, returning false when a schedule change wakes it."""
    while True:
        remaining_seconds = (target_utc - _utc_now()).total_seconds()
        if remaining_seconds <= 0:
            return True
        nap_seconds = min(remaining_seconds, _WALL_CLOCK_RECHECK_SECONDS)
        if wake_event is None:
            await _sleep(nap_seconds)
            continue
        try:
            await asyncio.wait_for(wake_event.wait(), timeout=nap_seconds)
        except TimeoutError:
            continue
        return False


def _utc_now_iso() -> str:
    return _utc_now().isoformat()
