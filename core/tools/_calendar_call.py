"""Calendar field names, conflict choices and corrected-call rendering."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from core.tools._scheduling_call import _Problems

REFUSAL_PREFIX = "calendar was not run: "
WHEN_FIELD = "when"
REMINDER_FIELD = "reminder"
ATTENDEES_FIELD = "attendees"

OMIT = object()
"""``render_call`` override that removes a field from the rendered call."""


STAND_INS = {
    "id": "<event id from list>",
    "title": "<title>",
    "start": "<2030-01-10T15:00 or 2030-01-10>",
    "end": "<same form as start>",
    "timezone": "<IANA zone such as America/New_York>",
    "rrule": "<rule such as FREQ=WEEKLY;BYDAY=MO>",
    "time_min": "<2030-01-10 or 2030-01-10T15:00>",
    "time_max": "<2030-01-10 or 2030-01-10T15:00>",
    "duration": "<minutes>",
    WHEN_FIELD: "this week",
}
"""Values only the Agent can supply, shown in a corrected call in their field's place."""
REMINDER_SCHEDULE_STAND_IN = "<start or end, e.g. start - 30m>"
REMINDER_PROMPT_STAND_IN = "<instruction>"
LONG_TEXT = 120
"""Descriptions longer than this show as a stand-in in a corrected call."""


class CalendarCallRefusedError(ValueError):
    """A ``calendar`` call was refused before any side effect; the message names the fix."""


_CALL_ORDER = (
    "action",
    "id",
    "kind",
    "reminder_minutes",
    "title",
    "start",
    "end",
    "rrule",
    "timezone",
    "location",
    "description",
    "time_min",
    "time_max",
    "query",
    "duration",
    "cursor",
    "original_start",
    WHEN_FIELD,
    # Rendered so that a call refused for another reason still asks for its attendees.
    ATTENDEES_FIELD,
)


def render_call(arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Render a canonical ``calendar`` call as compact JSON; ``OMIT`` removes a field."""
    call = {**arguments, **overrides}
    ordered = {name: call[name] for name in _CALL_ORDER if name in call and call[name] is not OMIT}
    text = ordered.get("description")
    if isinstance(text, str) and len(text) > LONG_TEXT:
        ordered["description"] = "<the description from this call>"
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def refusal(text: str, arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Return a refusal message that ends with the corrected call."""
    return f"{REFUSAL_PREFIX}{text} Send: {render_call(arguments, **overrides)}"


def _merge(arguments: dict[str, Any], name: str, item: Any, problems: _Problems) -> None:
    if name in arguments and arguments[name] != item:
        problems.choose(
            f'"{name}" is given twice with different values:',
            [{name: arguments[name]}, {name: item}],
        )
        return
    arguments[name] = item
