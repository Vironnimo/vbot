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
from contextlib import suppress
from datetime import UTC, timezone
from typing import Any

from core.tools._argument_repair import coerce_boolean
from core.tools._calendar_call import (
    ATTENDEES_FIELD,
    LONG_TEXT,
    OMIT,
    REFUSAL_PREFIX,
    REMINDER_FIELD,
    REMINDER_PROMPT_STAND_IN,
    REMINDER_SCHEDULE_STAND_IN,
    STAND_INS,
    WHEN_FIELD,
    CalendarCallRefusedError,
    _merge,
    refusal,
    render_call,
)
from core.tools._calendar_times import (
    _ZONE_KEYS,
    _apply_zone,
    _is_time,
    _read_length,
    _read_time_objects,
    _read_zone,
    _same_time,
    _take_original_start,
    resolve_event_length,
)
from core.tools._cron_schedule_arguments import event_time_readings
from core.tools._durations import duration_minutes, length_text
from core.tools._named_zones import named_zone
from core.tools._scheduling_call import _TEMPLATE, _json_object, _Problems
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError

UNADVERTISED_PARAMETERS: dict[str, Any] = {
    WHEN_FIELD: {"type": "string", "minLength": 1},
    # The schedule and instruction of a requested reminder; the handler refuses it.
    REMINDER_FIELD: {"type": "object"},
    # The names of requested attendees; the handler refuses them.
    ATTENDEES_FIELD: {"type": "array", "items": {"type": "string"}},
    "original_start": {"type": "string", "minLength": 1},
    # An exact id needs the stored record to distinguish a series from a one-off.
    "single_events": {"type": "boolean"},
}

WINDOW_ACTIONS = frozenset({"list", "find_free_time"})
READ_ACTIONS = frozenset({"list", "get", "search", "find_free_time"})
DEFAULT_FREE_TIME_MINUTES = 60
CHANGE_FIELDS = ("title", "start", "end", "description", "location", "rrule", "timezone")

_REMINDER_ACTION = "add_reminder"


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

_RULE_KEYS = frozenset({"rrule", "recurrence", "recurrencerule", "rule", "repeat", "repeats"})
_REMINDER_KEYS = frozenset({"reminders", "reminder", "alarms", "alarm", "notifications"})
_BEFORE_KEYS = frozenset(
    {"minutesbefore", "beforeminutes", "reminderminutes", "remindminutesbefore", "leadminutes"}
)
_PROMPT_KEYS = frozenset({"prompt", "instruction", "instructions", "task", "actionprompt"})
_INERT_KEYS = frozenset(
    {
        "sendupdates",
        "sendnotifications",
        "colorid",
        "visibility",
        "guestscanmodify",
        "guestscaninviteothers",
        "guestscanseeotherguests",
    }
)
_CALENDAR_KEYS = frozenset({"calendarid", "calendar", "calendarname"})
_DEFAULT_CALENDARS = frozenset({"primary", "default", "main", "mine", "local"})
_ATTENDEE_KEYS = frozenset({"attendees", "guests", "invitees", "participants"})


def normalize_calendar_arguments(contract: ToolContract, arguments: Any) -> Any:
    """Return the canonical ``calendar`` arguments for one Model call."""
    value = _json_object(arguments)
    if value is None:
        return normalize_call_arguments(contract, arguments)
    problems = _Problems(REFUSAL_PREFIX, render_call)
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
    # Keep raw aliases (including [] to clear) until enum repair has settled
    # the action. Otherwise "Create" can succeed without its notifications.
    offsets = _take_offsets(value)
    reminder = _take_instruction(value)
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
    offsets.extend(_take_offsets(normalized))  # Shared call wrappers.
    if normalized.get("action") in (None, "create", "update", _REMINDER_ACTION):
        _read_reminder_minutes(normalized, offsets, contract)
    if normalized.get("query") is None or normalized.get("query") == "":
        normalized.pop("query", None)
    _omit_placeholders(normalized)
    listing = normalized.get("action") in ("list", "search")
    action = _read_action(normalized, reminder)
    if action == "delete" and (offsets or reminder is not None):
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
        if action == "get" and not listing:
            # An exact get can echo stale event fields. Only a listing requested a filter.
            if "cursor" not in normalized:
                normalized.pop("query", None)
        elif "title" in normalized and "query" not in normalized:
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


# -- shapes ------------------------------------------------------------------------------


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


def _take_offsets(value: dict[str, Any]) -> list[tuple[str, Any]]:
    fields = []
    for key in list(value):
        if spelling(key) in _REMINDER_KEYS | _BEFORE_KEYS:
            item = value.pop(key)
            if item not in (None, ""):
                fields.append((key, item))
    return fields


def _reminder_lists(fields: list[tuple[str, Any]], contract: ToolContract) -> list[list[Any]]:
    """Check delivery across all aliases before suggesting a minutes-only retry."""
    groups: list[list[Any]] = []
    unsupported_options = False
    for key, item in fields:
        if isinstance(item, dict) and ("overrides" in item or "useDefault" in item):
            if (
                set(item) - {"useDefault", "overrides"}
                or item.get("useDefault", False) is not False
            ):
                unsupported_options = True
            item = item.get("overrides", [])
        if item is None or item == "":
            continue
        if item is False and spelling(key) in _REMINDER_KEYS:
            item = []
        items = contract.normalize_arguments({"reminder_minutes": item})["reminder_minutes"]
        if not isinstance(items, list):
            items = [items]
        for offset in items:
            if isinstance(offset, dict) and offset.get("method", "popup") != "popup":
                method = json.dumps(offset["method"], ensure_ascii=False)
                raise ToolContractError(
                    REFUSAL_PREFIX + f"reminder delivery method {method} is unavailable. "
                    "Use reminder_minutes only if the user accepts the default delivery instead."
                )
        groups.append(items)
    if unsupported_options:
        raise ToolContractError(
            REFUSAL_PREFIX + "default reminder settings and custom delivery options "
            "are unavailable. Pass the requested minutes in reminder_minutes."
        )
    return groups


def _read_reminder_minutes(
    value: dict[str, Any], fields: list[tuple[str, Any]], contract: ToolContract
) -> None:
    selected: list[int] | None = None
    for items in _reminder_lists(fields, contract):
        offsets: list[int] = []
        for offset in items:
            if isinstance(offset, dict) and set(offset) <= {"method", "minutes"}:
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


def _take_instruction(arguments: dict[str, Any]) -> str | None:
    prompt: str | None = None
    for key in list(arguments):
        if spelling(key) in _PROMPT_KEYS:
            item = arguments.pop(key)
            if item in (None, ""):
                continue
            if (
                not isinstance(item, str)
                or not item.strip()
                or _TEMPLATE.match(item)
                or prompt is not None
                and prompt != item.strip()
            ):
                raise ToolContractError(
                    REFUSAL_PREFIX + "An event job needs one instruction. "
                    "Send one prompt or omit it for personal notifications."
                )
            prompt = item.strip()
    return prompt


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
    unsupported: list[str] = []
    for key in list(arguments):
        word = spelling(key)
        if word in {"singleevents", "showdeleted"}:
            value = arguments.pop(key)
            if action not in {"list", "search", "get"} or value in (None, ""):
                continue
            enabled = coerce_boolean(value)
            if enabled is None:
                unsupported.append(f"{key} needs true or false. Omit it for the usual results.")
            elif word == "showdeleted" and enabled:
                unsupported.append(
                    "showDeleted cannot include deleted events. To see removed occurrences, "
                    "use get with the series id."
                )
            elif word == "singleevents" and action == "list" and not enabled:
                unsupported.append(
                    "list expands recurring events and cannot use singleEvents=false. "
                    'For one entry per series across all dates, use {"action":"search"}.'
                )
            elif word == "singleevents" and action == "search" and enabled:
                unsupported.append(
                    "search returns one entry per series and cannot use singleEvents=true. "
                    "Use list with time_min and time_max to see individual occurrences."
                )
            elif word == "singleevents" and action == "get":
                arguments["single_events"] = enabled
            continue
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
    if unsupported:
        raise ToolContractError(REFUSAL_PREFIX + " ".join(unsupported))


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


def _read_action(arguments: dict[str, Any], reminder: str | None) -> str | None:
    """Settle the action, inferring a missing one, and attach a requested reminder."""
    action = arguments.get("action")
    if action == _REMINDER_ACTION:
        reminder = reminder or REMINDER_PROMPT_STAND_IN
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
        minutes = arguments.pop("reminder_minutes", [])
        when = arguments.get(WHEN_FIELD)
        # A date or timestamp still edits the appointment. Only a relative
        # event time can stand in for an otherwise unspecified job schedule.
        schedule = REMINDER_SCHEDULE_STAND_IN
        if (
            not minutes
            and isinstance(when, str)
            and not _is_time(when)
            and event_time_readings(when)
        ):
            schedule = arguments.pop(WHEN_FIELD)
        arguments[REMINDER_FIELD] = {
            "prompt": reminder,
            "minutes": minutes,
            "schedule": schedule,
        }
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
