"""Shared value formatting, report windows and ranking limits for statistics."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

# Ranked breakdowns and Run lists are bounded so one command never floods the
# terminal; the report itself may carry more rows.
_TOP_ROWS = 20
_TOP_RUNS = 10

_MISSING = "-"

Section = Mapping[str, Any]


def _window_lines(window: object) -> list[str]:
    """Echo the applied time window so ranked output is never read out of context."""

    if not isinstance(window, dict):
        return []
    since = window.get("since")
    until = window.get("until")
    if since is None and until is None:
        return ["window: all time"]
    return [
        f"window: since={_text(since, missing=_MISSING)} until={_text(until, missing=_MISSING)}"
    ]


def _rows(
    entries: object,
    render: Callable[[Mapping[str, Any]], str],
    empty: str,
    *,
    limit: int = _TOP_ROWS,
) -> list[str]:
    rows = _dict_rows(entries)
    if not rows:
        return [empty]
    lines = [render(row) for row in rows[:limit]]
    if len(rows) > limit:
        lines.append(
            f"  Showing {limit} of {len(rows)} rows. "
            "Repeat this command with --json for the full list."
        )
    return lines


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _dict_rows(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    return f"{value:.2f}"


def _percent(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    return f"{value * 100:.1f}%"


def _usd(value: object) -> str:
    """A USD amount; ``unknown`` when no request of the figure has a price."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unknown"
    # A known nano-USD charge must remain distinguishable from free work.
    if 0 < value < 0.00005:
        return f"${value:.9f}".rstrip("0")
    return f"${value:.4f}"


def _duration(value: object) -> str:
    """Milliseconds as ``850ms``, ``12.3s``, ``4m05s`` or ``2h03m``; ``-`` when unknown."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MISSING
    ms = round(value)
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    seconds = ms // 1000
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _text(value: object, *, missing: str = "?") -> str:
    if isinstance(value, str) and value:
        return value
    return missing


def _join(values: object) -> str:
    if not isinstance(values, list):
        return _MISSING
    parts = [item for item in values if isinstance(item, str) and item]
    return ", ".join(parts) if parts else _MISSING
