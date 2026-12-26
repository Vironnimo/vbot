"""Collect cron-call refusals and render their complete corrected calls."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from core.tools._scheduling_call import _Problems

TIMEZONE_FIELD = "timezone"
ENABLED_FIELD = "enabled"


OMIT = object()
"""``render_call`` override that removes a field from the rendered call."""


class CronCallRefusedError(ValueError):
    """A ``cron`` call was refused before any side effect; the message names the fix."""


REFUSAL_PREFIX = "cron was not run: "


_CALL_ORDER = (
    "action",
    "id",
    "event_id",
    "target",
    "name",
    "prompt",
    "schedule",
    "repeat",
    "session",
    "deliver",
    "working_project",
    "model",
    "thinking_effort",
    "notification_policy",
    "watch",
    "watch_runs",
    "email_channel",
    "email_from",
    "email_subject",
)


_LONG_PROMPT = 120
_LONG_PROMPT_STAND_IN = "<the prompt from this call>"


def render_call(arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Render a canonical ``cron`` call as compact JSON; ``OMIT`` removes a field."""
    # Import at call time: cron's definition imports these rendering helpers.
    from core.tools.cron import CRON_TOOL_PARAMETERS

    call = {**arguments, **overrides}
    ordered: dict[str, Any] = {}
    for name in (*_CALL_ORDER, *CRON_TOOL_PARAMETERS["properties"], TIMEZONE_FIELD, ENABLED_FIELD):
        if name in call and call[name] is not OMIT:
            ordered[name] = call[name]
    prompt = ordered.get("prompt")
    if isinstance(prompt, str) and len(prompt) > _LONG_PROMPT:
        ordered["prompt"] = _LONG_PROMPT_STAND_IN
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def refusal(text: str, arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Return a refusal message that ends with the corrected call."""
    return f"{REFUSAL_PREFIX}{text} Send: {render_call(arguments, **overrides)}"


def _set_field(arguments: dict[str, Any], name: str, item: Any, problems: _Problems) -> None:
    if name in arguments and arguments[name] != item:
        problems.add(f"it gives two different values for {name}; provide one.")
        return
    arguments[name] = item
