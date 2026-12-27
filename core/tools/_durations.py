"""Read durations written by Models, and the late-start limits ``cron`` ignores.

Models limit how late a missed start can still happen under the names of
schedulers they know (``max_delay``, APScheduler ``misfire_grace_time``,
Kubernetes ``startingDeadlineSeconds``, Hermes ``catch_up_missed``, OpenClaw
``skipMissedJobs``). ``cron`` takes no such limit: a missed start happens late
and its Run is told how late it is. A call that sends one still executes, and
its result says that the field has no effect.
"""

from __future__ import annotations

import json
import re
from fractions import Fraction
from typing import Any

from core.tools.call_syntax import is_placeholder, spelling
from core.tools.contracts import JsonObject

LATE_LIMITS_FIELD = "late_limits_note"
"""Unadvertised field that carries the note on ignored late-start limits to the handler."""
LATE_LIMITS_PARAMETER: dict[str, Any] = {"type": "string", "minLength": 1}

_DURATION_WORDS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "week": 604800,
    "weeks": 604800,
}
_DURATION = re.compile(r"^(\d+)\s*([a-z]+)$")
_DECIMAL_DURATION = re.compile(r"^(\d+\.\d+)\s*(h|hr|hrs|hours?|d|days?)$")
_UNIT_MINUTES = {"m": 1, "h": 60, "d": 1440}
_ISO_DURATION = re.compile(
    r"^p(?:(\d+)w)?(?:(\d+)d)?(?:t(?=\d)(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?)?$", re.IGNORECASE
)
# Spellings of a limit on how late a missed start can still happen.
_LATE_LIMIT_KEYS = frozenset(
    {
        "maxdelay",
        "maxlateness",
        "maxlate",
        "latelimit",
        "catchupwindow",
        "catchupwithin",
        "misfiregrace",
        "gracetime",
        "graceperiod",
        "startingdeadline",
        "maxdelayseconds",
        "misfiregracetime",
        "misfiregraceseconds",
        "startingdeadlineseconds",
        "gracetimeseconds",
        "graceperiodseconds",
        # Hermes ``catch_up_missed`` and OpenClaw ``skipMissedJobs`` flags.
        "catchup",
        "catchupmissed",
        "runmissed",
        "startwhenavailable",
        "skipmissed",
        "skipmissedjobs",
        "skipmissedruns",
    }
)


def duration_text(text: str) -> str | None:
    """Return ``30m``, ``2h`` or ``1d`` for a duration such as ``30 minutes`` or ``PT2H``."""
    text = text.strip().casefold()
    match = _DURATION.match(text)
    if match is not None:
        size = _DURATION_WORDS.get(match.group(2))
        if size is None:
            return None
        return duration_from_seconds(int(match.group(1)) * size)
    iso = _ISO_DURATION.match(text)
    if iso is not None and any(iso.groups()):
        weeks, days, hours, minutes, seconds = (int(part or 0) for part in iso.groups())
        total = (((weeks * 7 + days) * 24 + hours) * 60 + minutes) * 60 + seconds
        return duration_from_seconds(total)
    return None


def duration_minutes(value: Any) -> int | None:
    """Whole positive minutes a length names: 90, "90", "1.5h", "PT1H30M" or "2 days"."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    if isinstance(value, int | float):
        return int(value) if value > 0 and float(value).is_integer() else None
    text = value.strip().casefold()
    if text.isdecimal():
        return int(text) or None
    decimal = _DECIMAL_DURATION.match(text)
    if decimal is not None:
        minutes = Fraction(decimal.group(1)) * _UNIT_MINUTES[decimal.group(2)[0]]
        return int(minutes) if minutes > 0 and minutes.is_integer() else None
    canonical = duration_text(text)
    return None if canonical is None else int(canonical[:-1]) * _UNIT_MINUTES[canonical[-1]]


def duration_from_seconds(seconds: float) -> str | None:
    """Return ``30m``, ``2h`` or ``1d`` for a positive whole number of minutes in seconds."""
    if seconds <= 0 or seconds % 60:
        return None

    return length_text(int(seconds // 60))


def length_text(minutes: int) -> str:
    """Render minutes in the largest exact unit: 90 -> 90m, 120 -> 2h, 1440 -> 1d."""
    for size, unit in ((1440, "d"), (60, "h")):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


def take_late_limits(arguments: dict[str, Any], behavior: str) -> str | None:
    """Remove every late-start limit from a call; return the note for the result, if any.

    ``behavior`` says what happens to a missed start instead. Empty values and
    placeholders request nothing and leave no note.
    """
    sent: list[str] = []
    for key in list(arguments):
        if spelling(key) in _LATE_LIMIT_KEYS and not is_placeholder(arguments.pop(key)):
            sent.append(f'"{key}"')
    if not sent:
        return None
    names = sent[0] if len(sent) == 1 else f"{', '.join(sent[:-1])} and {sent[-1]}"
    return f"{names} {'has' if len(sent) == 1 else 'have'} no effect. {behavior}"


def with_late_limits_note(result: JsonObject, note: str, refusal_prefix: str) -> JsonObject:
    """Add the note to a Tool result; a refusal keeps its cause first and its call last."""
    if result.get("ok"):
        data = result["data"]
        data["note"] = f"{data['note']} {note}" if data.get("note") else note
        return result
    error = result["error"]
    error["message"] = late_limit_refusal(str(error["message"]), note, refusal_prefix)
    return result


def late_limit_refusal(message: str, note: str, refusal_prefix: str) -> str:
    """Keep a corrected call or choice of calls at the end of a refusal."""
    head, separator, call = message.partition(" Send: ")
    if separator and call.startswith("{"):
        # The same words can also appear inside the prompt of a suggested call.
        try:
            json.loads(call)
        except ValueError:
            pass
        else:
            return f"{head} {note}{separator}{call}"
    if message.startswith(refusal_prefix) and message.endswith("}"):
        # A choice ends with its calls; the note goes before its cause.
        return f"{refusal_prefix}{note} {message.removeprefix(refusal_prefix)}"
    return f"{message} {note}"


__all__ = [
    "LATE_LIMITS_FIELD",
    "LATE_LIMITS_PARAMETER",
    "duration_from_seconds",
    "duration_minutes",
    "duration_text",
    "length_text",
    "late_limit_refusal",
    "take_late_limits",
    "with_late_limits_note",
]
