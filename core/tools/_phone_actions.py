"""Phone readings and handoffs to Android apps over the shared phone connection."""

from __future__ import annotations

import math
import re

from core.tools.call_syntax import spelling
from core.tools.contracts import ToolContractError
from core.tools.tools import JsonObject

ACTION_TOOLS: tuple[tuple[str, str, str, JsonObject, dict[str, tuple[str, ...]]], ...] = (
    (
        "status",
        "Check the battery level and charging state of an Android phone.",
        "Check an Android phone's battery.",
        {"type": "object", "properties": {}},
        {},
    ),
    (
        "location",
        "Get an Android phone's approximate location while vBot is open on the phone.",
        "Locate an Android phone.",
        {"type": "object", "properties": {}},
        {},
    ),
    (
        "clock",
        "Request a timer or alarm on an Android phone. "
        "When vBot is in the background, the user confirms on the phone.",
        "Request Android timers and alarms.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["timer", "alarm"]},
                "seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                    "description": "For timer, duration in seconds.",
                },
                "time": {
                    "type": "string",
                    "description": (
                        "For alarm, the next occurrence of HH:MM on the phone's 24-hour clock."
                    ),
                },
                "label": {
                    "type": "string",
                    "maxLength": 100,
                    "description": "Omit for no custom label.",
                },
            },
            "required": ["action"],
        },
        {
            "seconds": ("duration_seconds", "duration_sec"),
            "time": ("alarm_time",),
            "label": ("title", "message"),
        },
    ),
    (
        "map",
        "Show a place in the Android phone's maps app. "
        "When vBot is in the background, the user confirms on the phone.",
        "Show places on an Android phone.",
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "maxLength": 300,
                    "description": "Place, address or latitude,longitude.",
                },
            },
            "required": ["query"],
        },
        {"query": ("address", "place", "destination", "location")},
    ),
)


# The shared unknown-field check handles generic switches and targets. These
# additional fields can change the receiving app, schedule, destination or route.
_HANDOFF_OPTIONS = re.compile(
    r"app$|^app(?:lication|package|name|id)|package|activity|component|handler|provider|intent|"
    r"launch|foreground|background|^open|^show|^send|^start|^end|delay|before|after|until|"
    r"alarm|timer|date|day|week|month|year|time|zone|tz$|utc|gmt|offset|repeat|recur|rrule|"
    r"schedule|interval|^every|frequency|^freq$|period|hour|minute|second|duration|unit|"
    r"vibrat|ringtone|snooze|maptype|mapstyle|layer|satellite|traffic|"
    r"latitude|longitude|coords?|coordinate|location|address|place|destination|origin|"
    r"route|navigat|direction|waypoint|transport|travel|avoid|distance|radius|zoom|"
    r"^(?:at|am|pm|ampm|hr|hrs|min|mins|sec|secs|ms|lat|lon|long|lng|latlon|latlng|"
    r"x|y|from|via|source|point|center|near|region|bounds|label|pin|map|maps|nav)$"
)


def check_fields(resource: str, arguments: JsonObject) -> None:
    """Refuse an unsupported handoff condition before dispatch can drop inert labels."""
    if resource == "clock":
        accepted = {
            "phone",
            "action",
            "label",
            "time" if arguments.get("action") == "alarm" else "seconds",
        }
        guidance = "Use seconds for a timer or time in HH:MM for the next local alarm."
    else:
        accepted = {"phone", "query"}
        guidance = "Pass one place, address or latitude,longitude in query."
    for key in arguments:
        if key not in accepted and _HANDOFF_OPTIONS.search(spelling(key)):
            raise ToolContractError(
                f"Nothing was changed. The phone cannot apply {key!r}. {guidance}"
            )


def _alarm_time(value: str) -> str:
    match = re.fullmatch(r"([0-9]{1,2}):([0-5][0-9])(?: *([ap])\.?m\.?)?", value.strip().lower())
    if match:
        hour = int(match[1])
        period = match[3]
        if not period and hour <= 23:
            return f"{hour:02}:{match[2]}"
        if period and 1 <= hour <= 12:
            hour = hour % 12 + (12 if period == "p" else 0)
            return f"{hour:02}:{match[2]}"
    raise ToolContractError(f"Received time={value!r}. Pass the phone's local alarm time as HH:MM.")


def _single_line(field: str, value: str) -> None:
    if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", value):
        raise ToolContractError(f"Pass {field} as one line of text without control characters.")


def request(resource: str, arguments: JsonObject) -> tuple[str, JsonObject]:
    if resource in ("status", "location"):
        return "get", {}
    if resource == "map":
        query = arguments["query"].strip()
        if not query:
            raise ToolContractError("Pass a place, address or latitude,longitude in query.")
        _single_line("query", query)
        return "show", {"query": query}

    action = arguments["action"]
    params: JsonObject = {}
    if action == "timer":
        if "seconds" not in arguments:
            raise ToolContractError("For a timer, pass seconds from 1 to 86400.")
        params["seconds"] = arguments["seconds"]
    else:
        params["time"] = _alarm_time(arguments.get("time", ""))
    label = arguments.get("label", "")
    if label.strip():
        _single_line("label", label)
        params["label"] = label
    return action, params


def render(resource: str, operation: str, params: JsonObject, reply: JsonObject) -> str:
    if not isinstance(reply, dict):
        raise ValueError
    if resource == "status":
        if reply.keys() != {"battery_percent", "charging", "power_source"}:
            raise ValueError
        level, charging = reply["battery_percent"], reply["charging"]
        source = reply["power_source"]
        if (
            type(level) is not int
            or not 0 <= level <= 100
            or type(charging) is not bool
            or source not in ("unplugged", "ac", "usb", "wireless", "dock", "other")
        ):
            raise ValueError
        state = "charging" if charging else "not charging"
        return f"Phone battery: {level}%, {state}. Power source: {source}."
    if resource == "location":
        if reply.keys() != {"latitude", "longitude", "accuracy_m", "age_seconds"}:
            raise ValueError
        latitude, longitude = reply["latitude"], reply["longitude"]
        accuracy, age = reply["accuracy_m"], reply["age_seconds"]
        if (
            type(latitude) not in (int, float)
            or not -90 <= latitude <= 90
            or type(longitude) not in (int, float)
            or not -180 <= longitude <= 180
            or type(accuracy) not in (int, float)
            or not math.isfinite(accuracy)
            or accuracy <= 0
            or type(age) is not int
            or not 0 <= age <= 60
        ):
            raise ValueError
        return (
            f"Approximate phone location: {latitude},{longitude}. "
            f"Accuracy: {accuracy} m. Reading age: {age} s."
        )
    if reply.keys() != {"status"}:
        raise ValueError
    status = reply["status"]
    if status == "notified":
        app = "clock" if resource == "clock" else "maps app"
        limit = f" and before {params['time']} local time" if operation == "alarm" else ""
        return (
            "Posted a notification on the phone. Ask the user to tap it and confirm "
            f"within 5 minutes{limit} to send the request to the {app}."
        )
    if status != "opened":
        raise ValueError
    if resource == "map":
        return "Sent the place to the phone's maps app."
    return f"Sent the {operation} request to the phone's clock. Check the clock for confirmation."
