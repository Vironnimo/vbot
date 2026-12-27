"""Passive subscription windows observed from native Claude streams."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from threading import Lock
from typing import Any, NamedTuple, TypeGuard

from core.providers._usage_parsers import _as_number, _epoch_to_iso, clamp_percent
from core.providers._usage_types import UsageWindow

_WINDOWS: dict[str, tuple[str, int | None]] = {
    "five_hour": ("5h", 5 * 3600),
    "seven_day": ("Week", 7 * 24 * 3600),
    "seven_day_opus": ("Week (Opus)", 7 * 24 * 3600),
    "seven_day_sonnet": ("Week (Sonnet)", 7 * 24 * 3600),
    "overage": ("Extra usage", None),
}


class _Reading(NamedTuple):
    window: UsageWindow
    observed_at: datetime
    tick: float


class ClaudeAgentUsage:
    """Keep only normalized public window facts, never raw SDK or login data."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._windows: dict[str, _Reading] = {}
        self._lock = Lock()

    def observe(self, info: object) -> None:
        if not isinstance(info, Mapping):
            return
        unified = info.get("unifiedWindows")
        raw = info.get("raw")
        if not isinstance(unified, Mapping) and isinstance(raw, Mapping):
            unified = raw.get("unifiedWindows")
        if isinstance(unified, Mapping):
            # Claude Code reports every active window here; its top-level entry
            # names only the window that decides the status and has no utilization.
            windows = {
                window_type: window
                for window_type, entry in unified.items()
                if isinstance(entry, Mapping)
                and _known(window_type, entry.get("status", info.get("status")))
                and (window := _window(window_type, entry)) is not None
            }
            with self._lock:
                now = self._now()
                tick = self._monotonic()
                self._windows = {
                    key: _Reading(window, now, tick) for key, window in windows.items()
                }
            return
        window_type = info.get("rate_limit_type") or info.get("rateLimitType")
        if not _known(window_type, info.get("status")):
            return
        window = _window(window_type, info)
        with self._lock:
            if window is None:
                # A new window with unknown consumption cannot reuse a previous
                # observation's percentage, even when its label stayed unchanged.
                self._windows.pop(window_type, None)
            else:
                self._windows[window_type] = _Reading(window, self._now(), self._monotonic())

    def age_seconds(self) -> float | None:
        """Age of the oldest active measurement, or None when no window remains."""
        with self._lock:
            oldest = self._oldest_active()
            return None if oldest is None else self._monotonic() - oldest.tick

    def observation(self) -> tuple[datetime | None, tuple[UsageWindow, ...]]:
        """Read fresh immutable facts and their measurement time together."""
        with self._lock:
            oldest = self._oldest_active()
            windows = tuple(self._windows[key].window for key in _WINDOWS if key in self._windows)
            return oldest.observed_at if oldest else None, windows

    def _oldest_active(self) -> _Reading | None:
        now = self._now()
        for window_type, reading in tuple(self._windows.items()):
            reset = reading.window.reset_at
            if reset is not None and datetime.fromisoformat(reset) <= now:
                self._windows.pop(window_type)
        return min(self._windows.values(), key=lambda reading: reading.tick, default=None)

    def clear(self) -> None:
        with self._lock:
            self._windows.clear()

    def _now(self) -> datetime:
        now = self._clock()
        return now.replace(tzinfo=UTC) if now.tzinfo is None else now


def _known(window_type: object, status: object) -> TypeGuard[str]:
    return (
        isinstance(window_type, str)
        and window_type in _WINDOWS
        and isinstance(status, str)
        and status in {"allowed", "allowed_warning", "rejected"}
    )


def window_reset(entry: Mapping[str, Any]) -> str | None:
    """Read the SDK and raw forms identically for observations, warnings and rejections."""
    value = entry.get("resets_at")
    return _epoch_to_iso(value if value is not None else entry.get("resetsAt"))


def _window(window_type: str, entry: Mapping[str, Any]) -> UsageWindow | None:
    utilization = _as_number(entry.get("utilization"))
    if utilization is None or utilization < 0:
        return None
    label, duration = _WINDOWS[window_type]
    return UsageWindow(
        label=label,
        used_percent=clamp_percent(min(utilization, 1.0) * 100),
        reset_at=window_reset(entry),
        window_seconds=duration,
    )
