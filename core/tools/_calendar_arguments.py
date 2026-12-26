"""Read ``calendar`` calls written in vBot's schema or another calendar dialect.

Models describe events with the fields of the calendar APIs they know, mostly
Google Calendar v3 and the MCP servers built on it: ``summary``, ``start`` and
``end`` objects with ``dateTime``/``date``/``timeZone``, ``recurrence`` lists of
RRULE strings, ``eventId``, ``originalStartTime``, ``timeMin``/``timeMax`` and
``q``. This owner maps them onto the canonical fields so a call whose intent is
clear executes; readings with different effects fail before any side effect
with the corrected call.

Personal reminders accept minute offsets, including Google Calendar popup overrides.
Custom instructions bound to events retain the event-job recovery path. Attendees (``attendees``,
``guests``, also as a JSON string) become the unadvertised ``attendees`` list
of names, which the handler refuses with a description line: only the handler
knows the stored description that line joins. A ``when`` phrase such as
``this week`` stays unadvertised for the handler, which resolves it against
the server clock and time zone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, date, timedelta, timezone, tzinfo
from typing import Any

from core.calendar.recurrence import resolve_local_span
from core.tools._durations import duration_minutes
from core.tools._named_zones import named_zone
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError
from core.utils.timestamps import parse_schedule_datetime

REFUSAL_PREFIX = "calendar was not run: "
WHEN_FIELD = "when"
REMINDER_FIELD = "reminder"
ATTENDEES_FIELD = "attendees"
UNADVERTISED_PARAMETERS: dict[str, Any] = {
    WHEN_FIELD: {"type": "string", "minLength": 1},
    # The schedule and instruction of a requested reminder; the handler refuses it.
    REMINDER_FIELD: {"type": "object"},
    # The names of requested attendees; the handler refuses them.
    ATTENDEES_FIELD: {"type": "array", "items": {"type": "string"}},
    "original_start": {"type": "string", "minLength": 1},
}
OMIT = object()
"""``render_call`` override that removes a field from the rendered call."""

WINDOW_ACTIONS = frozenset({"list", "find_free_time"})
READ_ACTIONS = frozenset({"list", "get", "search", "find_free_time"})
DEFAULT_FREE_TIME_MINUTES = 60
CHANGE_FIELDS = ("title", "start", "end", "description", "location", "rrule", "timezone")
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
_REMINDER_ACTION = "add_reminder"
_TEMPLATE = re.compile(r"^\s*<[^<>]+>\s*$")

_FIELD_ALIASES = SpellingAliases(
    {
        "id": (
            "event_id",
            "uid",
            "calendar_event_id",
            "occurrence_id",
            "instance_id",
            "recurring_event_id",
        ),
        "title": ("summary", "name", "subject", "event_title", "event_name"),
        "description": ("notes", "note", "details", "body", "event_description"),
        "start": (
            "start_time",
            "start_at",
            "starts_at",
            "start_datetime",
            "start_date",
            "datetime",
            "date",
            "begin",
            "dtstart",
        ),
        "end": ("end_time", "end_at", "ends_at", "end_datetime", "end_date", "dtend"),
        "location": ("place", "venue", "where", "address"),
        "rrule": ("recurrence", "recurrence_rule", "rule", "repeat", "repeats"),
        "time_min": ("from", "since", "window_start", "range_start"),
        "time_max": ("to", "till", "window_end", "range_end"),
        "query": ("q", "search", "search_text", "keyword", "keywords"),
        "duration": ("length", "minutes", "duration_minutes", "length_minutes", "slot_duration"),
        WHEN_FIELD: ("window", "range", "period", "time_range", "date_range", "timeframe"),
    }
)
_ACTION_SYNONYMS = SpellingAliases(
    {
        "get": ("get_event", "get_occurrence", "read_event"),
        "search": ("search_events", "query"),
        "list": (
            "show",
            "view",
            "read",
            "events",
            "list_events",
            "get_events",
            "agenda",
            "upcoming",
        ),
        "create": (
            "add",
            "new",
            "insert",
            "schedule",
            "make",
            "book",
            "create_event",
            "add_event",
            "insert_event",
        ),
        "update": (
            "edit",
            "modify",
            "change",
            "patch",
            "move",
            "reschedule",
            "rename",
            "update_event",
            "edit_event",
            "move_event",
        ),
        "delete": (
            "remove",
            "rm",
            "del",
            "cancel",
            "drop",
            "delete_event",
            "remove_event",
            "cancel_event",
        ),
        "find_free_time": (
            "find_free",
            "free",
            "free_time",
            "availability",
            "check_availability",
            "freebusy",
            "free_busy",
            "get_freebusy",
            "find_slot",
            "find_slots",
            "find_time",
        ),
        _REMINDER_ACTION: (
            "add_action",
            "create_action",
            "attach_action",
            "schedule_action",
            "set_reminder",
            "create_reminder",
            "remind",
        ),
    }
)

_WRAPPER_KEYS = frozenset({"event", "resource", "requestbody", "body", "data", "eventdata"})
_TIME_OBJECT_KEYS = frozenset(
    {"start", "end", "starttime", "endtime", "originalstarttime", "timemin", "timemax"}
)
_ORIGINAL_START_KEYS = frozenset(
    {"originalstart", "originalstarttime", "occurrencestart", "instancestart", "recurrenceid"}
)
_ZONE_KEYS = frozenset({"timezone", "tz", "zone", "timezonename"})
_RULE_KEYS = frozenset({"rrule", "recurrence", "recurrencerule", "rule", "repeat", "repeats"})
_REMINDER_KEYS = frozenset({"reminders", "reminder", "alarms", "alarm", "notifications"})
_BEFORE_KEYS = frozenset(
    {"minutesbefore", "beforeminutes", "reminderminutes", "remindminutesbefore", "leadminutes"}
)
_PROMPT_KEYS = frozenset({"prompt", "instruction", "instructions", "task", "actionprompt"})
_INERT_KEYS = frozenset(
    {
        "singleevents",
        "sendupdates",
        "sendnotifications",
        "colorid",
        "visibility",
        "guestscanmodify",
        "guestscaninviteothers",
        "guestscanseeotherguests",
        "showdeleted",
    }
)
_CALENDAR_KEYS = frozenset({"calendarid", "calendar", "calendarname"})
_DEFAULT_CALENDARS = frozenset({"primary", "default", "main", "mine", "local"})
_ATTENDEE_KEYS = frozenset({"attendees", "guests", "invitees", "participants"})
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Problems:
    """Refusals collected while a call is read, reported with one corrected call."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.choice: tuple[str, list[dict[str, Any]]] | None = None

    def add(self, text: str) -> None:
        self.texts.append(text)

    def choose(self, text: str, alternatives: list[dict[str, Any]]) -> None:
        if self.choice is None:
            self.choice = (text, alternatives)
        else:
            self.texts.append(text)

    def raise_if_any(self, arguments: Mapping[str, Any]) -> None:
        if self.choice is not None:
            text, alternatives = self.choice
            calls = " or ".join(render_call(arguments, **overrides) for overrides in alternatives)
            raise ToolContractError(REFUSAL_PREFIX + " ".join([*self.texts, text, calls]))
        if self.texts:
            raise ToolContractError(refusal(" ".join(self.texts), arguments))


def normalize_calendar_arguments(contract: ToolContract, arguments: Any) -> Any:
    """Return the canonical ``calendar`` arguments for one Model call."""
    value = _json_object(arguments)
    if value is None:
        return normalize_call_arguments(contract, arguments)
    problems = _Problems()
    value = _lift_wrappers(value, problems)
    value, date_zones = _read_time_objects(value, problems)
    zones = [value.pop(key) for key in list(value) if spelling(key) in _ZONE_KEYS]
    zone_name = _read_zone(zones, problems)
    original_start = _take_original_start(value, problems)
    if zone_name is not None:
        value["timezone"] = zone_name
    # Personal notifications take offsets; an explicit job instruction uses the Cron recovery.
    action_word = spelling(str(value.get("action") or ""))
    if (
        action_word in {"createreminder", "addreminder", "remind", "setreminder"}
        and not any(spelling(key) in {"id", "eventid", "occurrenceid"} for key in value)
        and not any(spelling(key) in _PROMPT_KEYS for key in value)
    ):
        if value.get("kind") not in (None, "", "reminder"):
            raise ToolContractError(
                REFUSAL_PREFIX + "the action requests a reminder but kind selects a different "
                "entry. Use create with kind reminder for a notification or kind event for an "
                "appointment."
            )
        value["action"] = "create"
        value["kind"] = "reminder"
    if value.get("kind") == "calendar#event":
        value.pop("kind")
    if _action_word(value.get("action", "create")) in {"create", "update"} and not any(
        spelling(key) in _PROMPT_KEYS for key in value
    ):
        _read_reminder_minutes(value, contract)
    # A delete must not silently discard even a zero offset or a request to
    # clear notifications. Capture these before consuming reminder aliases.
    has_offsets = any(
        spelling(key) in _REMINDER_KEYS | _BEFORE_KEYS and item not in (None, "")
        for key, item in value.items()
    )
    minutes = value.pop("reminder_minutes", None)
    reminder = _take_reminder(value)
    if minutes is not None:
        value["reminder_minutes"] = minutes
    for key in [key for key in value if spelling(key) in _RULE_KEYS]:
        value[key] = _rule_text(value[key], problems)
    normalized = normalize_call_arguments(
        contract,
        value,
        enum_fields=("action",),
        field_aliases=_FIELD_ALIASES,
        field_normalizers={"action": _action_word},
        empty_as_omitted=("id", "start", "end", "time_min", "time_max"),
    )
    if not isinstance(normalized, dict):
        return normalized
    if normalized.get("query") is None or normalized.get("query") == "":
        normalized.pop("query", None)
    _omit_placeholders(normalized)
    action = _read_action(normalized, reminder)
    if action == "delete" and (has_offsets or reminder is not None):
        raise ToolContractError(
            REFUSAL_PREFIX + "Nothing was changed. A deletion cannot also set reminders. "
            "To delete the entry, omit the reminder fields. To change its notifications, "
            "use update with reminder_minutes."
        )
    if date_zones and action in {"create", "update"}:
        zone_name = _read_zone([zone_name, *date_zones], problems)
    _read_extras(normalized, action)
    attendees = _take_attendees(normalized, action)
    if attendees:
        normalized[ATTENDEES_FIELD] = attendees
    if zone_name is not None:
        if action in WINDOW_ACTIONS:
            _apply_zone(normalized, zone_name, problems)
        elif action in {"create", "update"}:
            zone = named_zone(zone_name)
            if zone is None or (isinstance(zone, timezone) and zone is not UTC):
                problems.add(f'timezone "{zone_name}" is not an IANA zone.')
                normalized["timezone"] = STAND_INS["timezone"]
            else:
                normalized["timezone"] = str(zone)
    if action in WINDOW_ACTIONS:
        _read_window(normalized, problems)
    elif action in {"get", "search"}:
        if "title" in normalized and "query" not in normalized:
            normalized["query"] = normalized.pop("title")
        for name in CHANGE_FIELDS:
            normalized.pop(name, None)
    else:
        _read_event(normalized, original_start, problems)
    if action in ("get", "list") and "id" in normalized and original_start is not None:
        normalized["original_start"] = original_start
    if problems.texts or problems.choice:
        known = set(contract.input_schema["properties"])
        for key in normalized:
            if key not in known:
                problems.add(f'"{key}" is not a parameter.')
    problems.raise_if_any(normalized)
    return normalized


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


def length_text(minutes: int) -> str:
    """Render minutes in the largest exact unit: 90 -> 90m, 120 -> 2h, 1440 -> 1d."""
    for size, unit in ((1440, "d"), (60, "h")):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


# -- shapes ------------------------------------------------------------------------------


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return dict(value) if isinstance(value, dict) else None


def _lift_wrappers(arguments: dict[str, Any], problems: _Problems) -> dict[str, Any]:
    """Lift an ``event``/``resource``/``requestBody`` object into the call."""
    result = dict(arguments)
    for key in list(result):
        inner = _json_object(result[key]) if spelling(key) in _WRAPPER_KEYS else None
        if inner is None:
            continue
        del result[key]
        for name, item in inner.items():
            if name in result and result[name] != item:
                problems.add(f'"{name}" is given twice with different values; send one.')
            result[name] = item
    return result


def _time_fields(key: str, item: dict[str, Any]) -> dict[str, Any]:
    """Check aliases before flattening a Google time object."""
    fields: dict[str, Any] = {}
    originals: dict[str, str] = {}
    for name, value in item.items():
        field = spelling(name)
        if field not in {"date", "datetime", "timezone"}:
            continue
        if isinstance(value, str):
            value = value.strip()
        if field not in fields:
            fields[field] = value
            originals[field] = name
            continue
        if fields[field] == value or (
            field == "datetime" and isinstance(value, str) and _same_time(fields[field], value)
        ):
            continue
        previous = originals[field]
        raise ToolContractError(
            f'{REFUSAL_PREFIX}"{key}.{previous}" and "{key}.{name}" disagree. '
            f'Pass one value for "{key}.{previous}".'
        )
    return fields


def _read_time_objects(
    arguments: dict[str, Any], problems: _Problems
) -> tuple[dict[str, Any], list[Any]]:
    """Unpack Google ``{"dateTime" | "date", "timeZone"}`` objects into their time text."""
    result = dict(arguments)
    date_zones = []
    for key, item in arguments.items():
        if spelling(key) not in _TIME_OBJECT_KEYS or not isinstance(item, dict):
            continue
        fields = _time_fields(key, item)
        moment, day, zone = fields.get("datetime"), fields.get("date"), fields.get("timezone")
        if moment and day:
            raise ToolContractError(
                f'{REFUSAL_PREFIX}"{key}" contains both date and dateTime. '
                "Pass one date for an all-day entry or one date-time for a timed entry."
            )
        if isinstance(moment, str) and moment.strip():
            if spelling(key) in {"start", "starttime"} and zone:
                _merge(result, "timezone", zone, problems)
                result[key] = moment.strip()
            elif (
                spelling(key) in {"end", "endtime"}
                and zone
                and (
                    zone == result.get("timezone")
                    or isinstance(arguments.get("start"), dict)
                    and zone == arguments["start"].get("timeZone")
                )
            ):
                result[key] = moment.strip()
            else:
                result[key] = _in_zone(moment.strip(), zone, problems)
        elif isinstance(day, str) and day.strip():
            if spelling(key) in {"start", "starttime", "end", "endtime"} and zone:
                date_zones.append(zone)
            result[key] = day.strip()
        else:
            problems.add(f'"{key}" needs a date or dateTime.')
    return result, date_zones


def _in_zone(text: str, zone_name: Any, problems: _Problems) -> str:
    """A local date-time read in the named zone, as a time with that zone's offset."""
    if not isinstance(zone_name, str) or not zone_name.strip() or _DATE.match(text):
        return text
    try:
        moment = parse_schedule_datetime(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        return text
    zone = named_zone(zone_name)
    if zone is None:
        problems.add(f'"timeZone" "{zone_name}" is not a known time zone.')
        return text
    return moment.replace(tzinfo=zone).isoformat(timespec="seconds")


def _read_zone(zones: list[Any], problems: _Problems) -> str | None:
    if any(zone not in (None, "") and not isinstance(zone, str) for zone in zones):
        problems.add("timezone needs an IANA zone such as America/New_York.")
    if len({str(zone).strip() for zone in zones if zone not in (None, "")}) > 1:
        raise ToolContractError(REFUSAL_PREFIX + "time zones disagree; send one time zone.")
    return next((zone for zone in zones if isinstance(zone, str) and zone.strip()), None)


def _apply_zone(arguments: dict[str, Any], zone_name: str, problems: _Problems) -> None:
    """Read local date-times in a call's own time zone as exact times."""
    for name in ("start", "end", "time_min", "time_max"):
        item = arguments.get(name)
        if isinstance(item, str):
            arguments[name] = _in_zone(item.strip(), zone_name, problems)


def _take_original_start(arguments: dict[str, Any], problems: _Problems) -> str | None:
    """The original start that names one occurrence of a series, as local wall-clock text."""
    found = [arguments.pop(key) for key in list(arguments) if spelling(key) in _ORIGINAL_START_KEYS]
    keys = []
    for item in found:
        if not isinstance(item, str):
            problems.add(
                "original_start needs the occurrence's original date or date-time; "
                "use its occurrence id from list."
            )
            continue
        text = item.strip()
        if _DATE.match(text):
            try:
                date.fromisoformat(text)
                keys.append(text)
            except ValueError:
                problems.add("original_start is not a valid date; use the occurrence id from list.")
            continue
        try:
            moment = parse_schedule_datetime(text)
            if moment.microsecond:
                problems.add("original_start needs whole seconds; use the occurrence id from list.")
            keys.append(moment.isoformat(timespec="seconds"))
        except ValueError:
            problems.add(
                "original_start is not a date or date-time; use the occurrence id from list."
            )
    if len(set(keys)) > 1:
        problems.add("original_start values disagree; send one occurrence id from list.")
    return keys[0] if keys else None


def _read_reminder_minutes(value: dict[str, Any], contract: ToolContract) -> None:
    selected: list[int] | None = None
    for key in list(value):
        if spelling(key) not in _REMINDER_KEYS | _BEFORE_KEYS:
            continue
        item = value.pop(key)
        if isinstance(item, dict) and ("overrides" in item or "useDefault" in item):
            if (
                set(item) - {"useDefault", "overrides"}
                or item.get("useDefault", False) is not False
            ):
                raise ToolContractError(
                    REFUSAL_PREFIX + "default reminder settings and custom delivery options "
                    "are unavailable. Pass the requested minutes in reminder_minutes."
                )
            item = item.get("overrides", [])
        if item is None or item == "":
            continue
        if item is False and spelling(key) in _REMINDER_KEYS:
            item = []
        offsets: list[int] = []
        items = contract.normalize_arguments({"reminder_minutes": item})["reminder_minutes"]
        for offset in items if isinstance(items, list) else [items]:
            if (
                isinstance(offset, dict)
                and set(offset) <= {"method", "minutes"}
                and offset.get("method", "popup") == "popup"
            ):
                repaired = contract.normalize_arguments(
                    {"reminder_minutes": [offset.get("minutes")]}
                )
                offset = repaired["reminder_minutes"][0]
            minutes = offset if type(offset) is int and offset >= 0 else duration_minutes(offset)
            if minutes is None:
                raise ToolContractError(
                    REFUSAL_PREFIX + "reminder_minutes needs whole minutes before start, e.g. "
                    "[60, 10] or [0] at start. Correct the offsets and send the call again."
                )
            offsets.append(minutes)
        if selected is not None and set(offsets) != set(selected):
            raise ToolContractError(
                REFUSAL_PREFIX + "the reminder fields request different offsets. "
                "Send the intended offsets together in one reminder_minutes list."
            )
        selected = list(dict.fromkeys(offsets))
    if selected is not None:
        value["reminder_minutes"] = selected


def _take_reminder(arguments: dict[str, Any]) -> dict[str, str] | None:
    """Take reminder and instruction fields out of the call; None when none asks for one."""
    asked = False
    schedule: str | None = None
    prompt: str | None = None
    for key in list(arguments):
        word = spelling(key)
        if word in _REMINDER_KEYS:
            item = arguments.pop(key)
            if _requests_reminder(item):
                asked = True
                schedule = schedule or _before_start(_reminder_minutes(item))
        elif word in _BEFORE_KEYS:
            asked = True
            schedule = schedule or _before_start(duration_minutes(arguments.pop(key)))
        elif word in _PROMPT_KEYS:
            item = arguments.pop(key)
            if isinstance(item, str) and item.strip() and not _TEMPLATE.match(item):
                asked, prompt = True, item.strip()
    if not asked:
        return None
    result = {"prompt": prompt or REMINDER_PROMPT_STAND_IN}
    if schedule is not None:
        result["schedule"] = schedule
    return result


def _requests_reminder(item: Any) -> bool:
    return item not in (None, False, "", [], {})


def _reminder_minutes(item: Any) -> int | None:
    if isinstance(item, dict):
        overrides = item.get("overrides")
        if overrides is None:
            return duration_minutes(item.get("minutes"))
        item = overrides
    if isinstance(item, list) and item:
        return _reminder_minutes(item[0])
    return duration_minutes(item)


def _before_start(minutes: int | None) -> str | None:
    return None if minutes is None else f"start - {length_text(minutes)}"


def _rule_text(value: Any, problems: _Problems) -> Any:
    """Read ``RRULE:`` text, a one-rule list or a rule object as RRULE text; null is ""."""
    if value is None:
        return ""
    if isinstance(value, list):
        rules = [item for item in value if isinstance(item, str | dict)]
        if len(rules) > 1 or len(rules) != len(value):
            problems.add("rrule takes one rule such as FREQ=WEEKLY;BYDAY=MO.")
            return value
        value = rules[0] if rules else ""
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            name = {"byweekday": "BYDAY", "frequency": "FREQ"}.get(spelling(key), key.upper())
            text = ",".join(map(str, item)) if isinstance(item, list) else str(item)
            parts.append(f"{name}={text.replace('-', '') if name == 'UNTIL' else text}".upper())
        value = ";".join(sorted(parts, key=lambda part: not part.startswith("FREQ=")))
    if isinstance(value, str) and value.strip().upper().startswith("RRULE:"):
        return value.strip()[6:].strip() or value
    return value


def _action_word(value: Any) -> Any:
    return _ACTION_SYNONYMS.get(value, value) if isinstance(value, str) else value


# -- fields ------------------------------------------------------------------------------


def _read_extras(arguments: dict[str, Any], action: str | None) -> None:
    for key in list(arguments):
        word = spelling(key)
        if (
            word == "visibility"
            and action in {"create", "update"}
            and arguments[key] not in ("default", "")
        ):
            raise ToolContractError(
                REFUSAL_PREFIX + "this calendar has no per-entry visibility settings. "
                "Use it only if the calendar's ordinary visibility is intended."
            )
        if word == "status" and str(arguments[key]).casefold() not in {"confirmed", ""}:
            raise ToolContractError(
                REFUSAL_PREFIX
                + (
                    "status is not supported. Events are active; to cancel an existing"
                    " event, use delete with its id."
                )
            )
        if word == "transparency" and str(arguments[key]).casefold() not in {"opaque", ""}:
            raise ToolContractError(
                REFUSAL_PREFIX
                + (
                    "transparent appointments are not supported. Reminders leave time free;"
                    " omit transparency only when a blocking event is intended."
                )
            )
        if word in _INERT_KEYS or word in {"status", "transparency"}:
            arguments.pop(key)
        elif word in _CALENDAR_KEYS:
            item = arguments.pop(key)
            if not isinstance(item, str) or spelling(item) not in _DEFAULT_CALENDARS:
                raise ToolContractError(
                    REFUSAL_PREFIX + f'there is one local calendar; "{key}" cannot select '
                    "another. Use this Tool only if the local calendar is intended."
                )


def _take_attendees(arguments: dict[str, Any], action: str | None) -> list[str]:
    """Keep names for the event refusal and never answer a group query from one calendar."""
    names: list[str] = []
    for key in [key for key in arguments if spelling(key) in _ATTENDEE_KEYS]:
        item = arguments.pop(key)
        if action not in {"create", "update", "find_free_time"}:
            continue
        if isinstance(item, str) and item.strip().startswith(("[", "{")):
            with suppress(ValueError):
                item = json.loads(item)
        for entry in item if isinstance(item, list) else [item]:
            if entry is None or (isinstance(entry, str) and not entry.strip()):
                continue
            if action == "find_free_time":
                raise ToolContractError(
                    REFUSAL_PREFIX + "find_free_time cannot check other people's calendars. "
                    "To check only the user's availability, omit all attendees."
                )
            names.append(_attendee_name(entry))
    return names


def _attendee_name(entry: Any) -> str:
    """An attendee can be a name, an email address or a Google attendee object."""
    if isinstance(entry, dict):
        entry = entry.get("displayName") or entry.get("name") or entry.get("email")
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    raise ToolContractError(
        REFUSAL_PREFIX + "the calendar cannot invite attendees. To record attendees "
        "in the description, provide a name or email address for each person."
    )


def _omit_placeholders(arguments: dict[str, Any]) -> None:
    """Drop optional values that stand for nothing, such as "none" or "<title>"."""
    for name in ("id", "title", "description", "location", "start", "end", "query", WHEN_FIELD):
        item = arguments.get(name)
        if name in {"description", "location"} and item == "":
            continue  # An explicit empty value clears this field on update.
        if name in {"title", "description", "location", "query"}:
            continue
        if isinstance(item, str) and (is_placeholder(item) or _TEMPLATE.match(item)):
            del arguments[name]


def _read_action(arguments: dict[str, Any], reminder: dict[str, str] | None) -> str | None:
    """Settle the action, inferring a missing one, and attach a requested reminder."""
    action = arguments.get("action")
    if action == _REMINDER_ACTION:
        reminder = reminder or {"prompt": REMINDER_PROMPT_STAND_IN}
        action = None
    if action is None:
        if "id" in arguments and (
            reminder
            or any(name in arguments for name in (*CHANGE_FIELDS, "kind", "reminder_minutes"))
        ):
            action = "update"
        elif "id" in arguments:
            action = "get"
        elif "title" in arguments or reminder:
            action = "create"
        elif "duration" in arguments:
            action = "find_free_time"
        elif "query" in arguments:
            action = "search"
        else:
            action = "list"
    if action in ("list", "search"):
        # Settle the read before interpreting local bounds in the requested zone.
        if any(name in arguments for name in ("time_min", "time_max", "start", "end", WHEN_FIELD)):
            action = "list"
        elif "id" in arguments:
            action = "get"
    arguments["action"] = action
    if reminder is not None and action in {"create", "update"}:
        when = arguments.pop(WHEN_FIELD, None)
        if isinstance(when, str) and "schedule" not in reminder:
            reminder["schedule"] = when
        arguments[REMINDER_FIELD] = reminder
    return action if isinstance(action, str) else None


def _read_window(arguments: dict[str, Any], problems: _Problems) -> None:
    """list and find_free_time read a window: start and end name its bounds."""
    for edge, bound in (("start", "time_min"), ("end", "time_max")):
        if edge in arguments:
            _merge(arguments, bound, arguments.pop(edge), problems)
    if arguments["action"] == "list":
        if "title" in arguments and "query" not in arguments:
            arguments["query"] = arguments["title"]
        keep = {"action", "id", "time_min", "time_max", "query", "cursor", WHEN_FIELD}
    else:
        keep = {"action", "time_min", "time_max", "duration", "cursor", WHEN_FIELD}
        if "duration" in arguments:
            minutes = duration_minutes(arguments["duration"])
            if minutes is None:
                problems.add(f'duration "{arguments["duration"]}" is not a number of minutes.')
                arguments["duration"] = STAND_INS["duration"]
            else:
                arguments["duration"] = minutes
    for name in list(arguments):
        if name not in keep and name in {
            *CHANGE_FIELDS,
            "id",
            "duration",
            ATTENDEES_FIELD,
            REMINDER_FIELD,
        }:
            del arguments[name]


def _read_event(arguments: dict[str, Any], original_start: str | None, problems: _Problems) -> None:
    """create, update and delete: an event's times, rule and the occurrence they name."""
    action = arguments["action"]
    when = arguments.pop(WHEN_FIELD, None)
    if when is not None and action == "delete":
        raise ToolContractError(
            REFUSAL_PREFIX + f'when "{when}" cannot select what to delete. '
            "Use delete with the intended event or occurrence id from list."
        )
    if isinstance(when, str) and _is_time(when):
        when = when.strip()
        if "start" not in arguments:
            arguments["start"] = when
        elif action in {"create", "update"} and not _same_time(arguments["start"], when):
            raise ToolContractError(
                REFUSAL_PREFIX + f'start "{arguments["start"]}" and when "{when}" disagree. '
                "Send only the intended start."
            )
    elif when is not None and action in {"create", "update"}:
        raise ToolContractError(
            REFUSAL_PREFIX + f'when "{when}" does not specify one start. '
            "Send start as a date or date-time instead."
        )
    for name in ("time_min", "time_max", "query"):
        arguments.pop(name, None)
    if original_start is not None:
        arguments["original_start"] = original_start
    if action == "create":
        if arguments.get("rrule") == "":
            del arguments["rrule"]
        if "id" in arguments:
            problems.choose(
                f'create makes a new event and takes no id; to change "{arguments["id"]}" use '
                "update:",
                [{"action": "update"}, {"id": OMIT}],
            )
    if "duration" in arguments:
        _read_length(arguments, problems)
    if action == "delete":
        changes = [name for name in CHANGE_FIELDS if name in arguments]
        if changes and "id" in arguments:
            problems.choose(
                "delete removes the event, but the call also sends changes:",
                [dict.fromkeys(changes, OMIT), {"action": "update"}],
            )


def resolve_event_length(arguments: dict[str, Any], zone: tzinfo) -> dict[str, Any]:
    """Resolve the deferred length once the event's named zone is known."""
    resolved = dict(arguments)
    problems = _Problems()
    _read_length(resolved, problems, zone=zone)
    problems.raise_if_any(resolved)
    return resolved


def _read_length(
    arguments: dict[str, Any], problems: _Problems, *, zone: tzinfo | None = None
) -> None:
    """Turn a create or update length into the end it gives, counted from the start sent."""
    if arguments["action"] == "create" and arguments.get("kind") == "reminder":
        raise ToolContractError(
            REFUSAL_PREFIX + "a reminder has no duration. Send start without duration or end. "
            'For an appointment, use kind "event" with start and duration.'
        )
    length = arguments["duration"]
    minutes = duration_minutes(length)
    if arguments["action"] == "create" and "start" not in arguments:
        # Keep the length for create's missing-field recovery; end cannot replace start.
        if minutes is not None:
            arguments["duration"] = minutes
        return
    start = arguments.get("start")
    start = start.strip() if isinstance(start, str) else None
    if (
        zone is None
        and minutes is not None
        and (
            (arguments["action"] == "update" and "id" in arguments)
            or (arguments["action"] in {"create", "update"} and start and not _DATE.match(start))
        )
    ):
        # Even an update without start needs the stored kind before suggesting end.
        arguments["duration"] = minutes
        return
    del arguments["duration"]
    try:
        ends = None if minutes is None or start is None else _end_after(start, minutes, zone)
    except OverflowError:
        assert minutes is not None
        problems.add(
            f"a duration of {length_text(minutes)} exceeds the calendar range; send end instead."
        )
        arguments.setdefault("end", STAND_INS["end"])
        return
    if ends is None:
        if minutes is None:
            reason = f'duration "{length}" is not a length'
        elif start is None:
            reason = "duration counts from start, which this call does not send"
        elif _DATE.match(start):
            reason = f"an all-day event lasts whole days, but duration {length} is minutes"
        else:
            return  # The calendar explains a malformed start.
        problems.add(f"{reason}; send end instead.")
        arguments.setdefault("end", STAND_INS["end"])
        return
    if "end" in arguments and not any(_same_time(arguments["end"], end) for end in ends):
        problems.choose('"end" and "duration" give different ends:', [{}, {"end": ends[0]}])
        return
    arguments["end"] = ends[0]


def _end_after(start: str, minutes: int, zone: tzinfo | None) -> tuple[str, ...] | None:
    """The nominal end to store and, when distinct, its equivalent exact instant."""
    if _DATE.match(start):
        if minutes % 1440:
            return None
        try:
            return ((date.fromisoformat(start) + timedelta(days=minutes // 1440)).isoformat(),)
        except ValueError:
            return None
    try:
        begin = parse_schedule_datetime(start)
    except ValueError:
        return None
    length = timedelta(minutes=minutes)
    if zone is None:
        return ((begin + length).isoformat(timespec="seconds"),)
    if begin.tzinfo is not None:
        begin = begin.astimezone(zone).replace(tzinfo=None)
    end = begin + length
    if begin.fold:
        # A local time alone would select the first occurrence of this hour.
        return (end.replace(tzinfo=zone, fold=1).isoformat(timespec="seconds"),)
    # Preserve the nominal series length even when a spring gap shifts the endpoints.
    _, last = resolve_local_span(begin, zone, length)
    return end.isoformat(timespec="seconds"), last.isoformat(timespec="seconds")


def _is_time(text: str) -> bool:
    # Keep timestamp-shaped input for validation even if its offset is
    # malformed. Dropping it could silently accept a conflicting start.
    if re.match(r"^\d{4}-?\d{2}-?\d{2}[Tt ]\d", text.strip()):
        return True
    try:
        parse_schedule_datetime(text.strip())
    except ValueError:
        return False
    return True


def _merge(arguments: dict[str, Any], name: str, item: Any, problems: _Problems) -> None:
    if name in arguments and arguments[name] != item:
        problems.choose(
            f'"{name}" is given twice with different values:',
            [{name: arguments[name]}, {name: item}],
        )
        return
    arguments[name] = item


__all__ = [
    "ATTENDEES_FIELD",
    "CHANGE_FIELDS",
    "LONG_TEXT",
    "OMIT",
    "REFUSAL_PREFIX",
    "REMINDER_FIELD",
    "REMINDER_PROMPT_STAND_IN",
    "REMINDER_SCHEDULE_STAND_IN",
    "STAND_INS",
    "UNADVERTISED_PARAMETERS",
    "WHEN_FIELD",
    "WINDOW_ACTIONS",
    "CalendarCallRefusedError",
    "length_text",
    "normalize_calendar_arguments",
    "refusal",
    "render_call",
    "resolve_event_length",
]


def _same_time(left: object, right: str) -> bool:
    if not isinstance(left, str):
        return False
    left = left.strip()
    # A date and midnight on that date have different calendar semantics.
    if bool(_DATE.match(left)) != bool(_DATE.match(right)):
        return False
    try:
        return parse_schedule_datetime(left) == parse_schedule_datetime(right)
    except ValueError:
        return left == right
