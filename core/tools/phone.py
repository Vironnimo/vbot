"""Tools for capabilities shared from an Android phone.

The ComputerRegistry owns phone selection and Agent grants. No path in a
phone call is ever interpreted as a server or Session Computer path.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from core.calendar import WHEN_GRAMMAR, CalendarValidationError, parse_when
from core.computers import ComputerError, ComputerRegistry
from core.tools import _phone_actions, _phone_use
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments
from core.tools.contracts import ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.timestamps import named_timezone

_PHONE = {
    "type": "string",
    "description": "Phone name or id. Omit unless you have access to several phones.",
}
_HANDOFF = {"clock", "map"}
_UNCERTAIN = "The phone did not confirm the action. Check the app before trying again."
_MAX_OFFSET = 2_147_483_647 - 50  # Android needs room for one more page.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_OFFSET = {
    "type": "integer",
    "minimum": 0,
    "maximum": _MAX_OFFSET,
    "default": 0,
    "description": "Omit unless continuing with the returned offset.",
}
_FILES: JsonObject = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["list", "read", "create", "edit"]},
        "path": {
            "type": "string",
            "description": "Relative to the shared folder. Only list can omit it for the root.",
        },
        "content": {"type": "string", "description": "Required for create."},
        "old_string": {
            "type": "string",
            "description": "For edit, exact text that occurs once.",
        },
        "new_string": {"type": "string", "description": "Replacement for edit."},
        "offset": {
            **_OFFSET,
            "description": "For list, omit unless continuing with the returned offset.",
        },
    },
    "required": ["action"],
}
_CALENDAR: JsonObject = {
    "type": "object",
    "properties": {
        "when": {
            "type": "string",
            "description": f"Choose up to 31 days using {WHEN_GRAMMAR}. End dates are inclusive.",
        },
        "offset": _OFFSET,
    },
    "required": ["when"],
}
_CONTACTS: JsonObject = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "All or part of a contact's name."},
        "offset": _OFFSET,
    },
    "required": ["query"],
}


def register_phone_tools(
    registry: ToolRegistry, computers: ComputerRegistry, timezone_name: Callable[[], str]
) -> None:
    def register(
        resource: str,
        description: str,
        summary: str,
        parameters: JsonObject,
        aliases: dict[str, tuple[str, ...]],
    ) -> None:
        name = f"phone_{resource}"
        capability = f"extension:android:{resource}"
        parameters = {**parameters, "properties": {**parameters["properties"], "phone": _PHONE}}
        contract = compile_tool_contract(
            name=name, input_schema=parameters, require_closed_input=False
        )
        fields = SpellingAliases(
            {
                "phone": ("phone_id", "device", "device_id", "computer", "computer_id"),
                **({"offset": ("next_offset",)} if "offset" in parameters["properties"] else {}),
                **aliases,
            }
        )

        def normalize(arguments: Any) -> Any:
            omitted = {
                "clock": ("phone", "time", "label", "seconds"),
                "use": ("phone", "direction", "ref", "package"),
            }.get(resource, ("phone", "offset"))
            normalized = normalize_call_arguments(
                contract,
                arguments,
                enum_fields=("action", "direction") if resource == "use" else ("action",),
                field_aliases=fields,
                empty_as_omitted=omitted,
            )
            if isinstance(normalized, dict):
                if resource in _HANDOFF:
                    _phone_actions.check_fields(resource, normalized)
                elif resource == "use":
                    _phone_use.check_fields(normalized)
            return normalized

        def profile(context: ToolDefinitionProfileContext) -> ToolDefinitionProfile | None:
            if not computers.has_phone_grant(context.agent_id, context.project_id, capability):
                return None
            return ToolDefinitionProfile(
                key=resource, description=description, parameters=parameters
            )

        async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
            try:
                operation, params = _request(resource, arguments, timezone_name)
            except (ToolContractError, CalendarValidationError) as error:
                return tool_failure("invalid_arguments", f"Nothing was changed. {error}")
            action = resource in _HANDOFF or resource == "use" and operation != "inspect"
            try:
                reply = await computers.call_phone(
                    context, arguments.get("phone"), capability, operation, params
                )
            except ComputerError as error:
                if action and error.code == "computer_execution_error":
                    return tool_failure(error.code, _UNCERTAIN)
                if operation in ("create", "edit") and error.code == "computer_execution_error":
                    return tool_failure(
                        error.code, "The file might have changed. Read it before trying again."
                    )
                return tool_failure(error.code, error.message)
            try:
                text = _render(resource, operation, params, reply)
                if context.programmatic and resource == "use" and operation == "inspect":
                    reply = _phone_use.inspection_data(reply)
                if resource == "calendar":
                    # The phone supplies rows and a position, never the next Tool call.
                    reply = {key: value for key, value in reply.items() if key != "next_call"}
                    if "next_offset" in reply:
                        follow = _calendar_continuation(
                            params, reply["next_offset"], arguments.get("phone")
                        )
                        reply["next_call"] = follow
                        text += (
                            "\nContinue with "
                            + json.dumps(follow, ensure_ascii=False, separators=(",", ":"))
                            + "."
                        )
            except KeyError, ValueError, TypeError, OverflowError, OSError:
                if action:
                    return tool_failure("phone_invalid_result", _UNCERTAIN)
                message = (
                    "The phone did not confirm the change. Read the file before trying again."
                    if operation in ("create", "edit")
                    else "The phone returned an invalid result. Check the Android app version."
                )
                return tool_failure("phone_invalid_result", message)
            return tool_success(reply if context.programmatic else {"content": text})

        summary_fields = {
            "clock": ("action", "seconds", "time", "label", "phone"),
            "use": ("action", "package", "ref", "direction", "phone"),
            "status": ("phone",),
            "location": ("phone",),
        }.get(resource, ("action", "path", "when", "query", "phone"))
        share = {
            "status": "share Battery",
            "location": "share Approximate location and keep vBot open",
            "clock": "enable Alarms and timers",
            "map": "enable Maps",
            "use": "start Handy-Use for the intended app",
        }.get(resource, f"share {resource}")
        registry.register(
            name,
            description,
            parameters,
            handler,
            summary=summary,
            family="phone",
            # The Android worker admits one request and has no backlog, even for reads.
            parallel_safe=False,
            open_input_schema=True,
            argument_normalizer=normalize,
            definition_profile_resolver=profile,
            ready=lambda: computers.phone_ready(capability),
            readiness_hint=(
                f"Ask the user to connect the Android app, {share} and "
                "allow this Agent in Settings."
            ),
            display=ToolDisplay(summary_fields=summary_fields),
            result_schema={"type": "object"},
        )

    register(
        "files",
        "Work with text files in the folder shared from an Android phone.",
        "Work with shared Android files.",
        _FILES,
        {
            "path": ("file_path", "file"),
            "content": ("text",),
            "old_string": ("old_text",),
            "new_string": ("new_text", "replacement"),
        },
    )
    register(
        "calendar",
        "List events on the calendars of an Android phone.",
        "List Android calendar events.",
        _CALENDAR,
        {"when": ("date", "range")},
    )
    register(
        "contacts",
        "Look up phone numbers and email addresses by contact name on an Android phone.",
        "Look up Android contacts.",
        _CONTACTS,
        {"query": ("name", "contact_name", "search")},
    )
    for tool in (*_phone_actions.ACTION_TOOLS, _phone_use.TOOL):
        register(*tool)


def _request(
    resource: str, arguments: JsonObject, timezone_name: Callable[[], str]
) -> tuple[str, JsonObject]:
    if resource == "use":
        return _phone_use.request(resource, arguments)
    if resource in ("status", "location", "clock", "map"):
        return _phone_actions.request(resource, arguments)
    offset = arguments.get("offset", 0)
    if resource == "contacts":
        query = arguments["query"].strip()
        if not query:
            raise ToolContractError("Pass all or part of a contact's name in query.")
        return "search", {"query": query, "offset": offset}
    if resource == "calendar":
        return "list", _calendar_request(arguments["when"], offset, timezone_name)

    action = arguments["action"]
    path = arguments.get("path", "")
    if action == "list" and path in ("", "."):
        return action, {"path": "", "offset": offset}
    if (
        not path
        or "\\" in path
        or ":" in path
        or any(not part or part in (".", "..") for part in path.split("/"))
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        raise ToolContractError(
            f"{action} needs a path relative to the shared folder without . or .. segments."
        )
    params: JsonObject = {"path": path}
    if action == "list":
        params["offset"] = offset
    elif action == "create":
        if "content" not in arguments:
            raise ToolContractError(
                "Pass content for create, including an empty string for an empty file."
            )
        params["content"] = arguments["content"]
    elif action == "edit":
        if not arguments.get("old_string") or "new_string" not in arguments:
            raise ToolContractError(
                "Pass old_string matching one passage and its replacement new_string for edit."
            )
        params["old_string"] = arguments["old_string"]
        params["new_string"] = arguments["new_string"]
    return action, params


def _calendar_request(when: str, offset: int, timezone_name: Callable[[], str]) -> JsonObject:
    # A continuation also pins the zone that Android uses to filter all-day events.
    when = when.strip()
    if offset and "Z.." in when and "Z[" in when and when.endswith("]"):
        when, _, zone = when[:-1].rpartition("[")
    else:
        zone = timezone_name()
    try:
        tz = named_timezone(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise ToolContractError(
            f"Unknown time zone {zone!r}. Remove the [zone] suffix and offset to start over "
            "in the current time zone."
        ) from error
    start, end = parse_when(when, now_utc=datetime.now(UTC), tz=tz)
    start_ms, end_ms = round(start.timestamp() * 1000), round(end.timestamp() * 1000)
    if not 0 <= start_ms < end_ms <= 253_402_300_799_999:
        raise ToolContractError("Use a positive range within UTC years 1970 through 9999.")
    # Count the same local dates as Android's half-open, millisecond window.
    try:
        first = (_EPOCH + timedelta(milliseconds=start_ms)).astimezone(tz).date()
        last = (_EPOCH + timedelta(milliseconds=end_ms - 1)).astimezone(tz).date()
    except OverflowError as error:
        raise ToolContractError("Use calendar dates before year 10000.") from error
    if (last - first).days >= 31:
        raise ToolContractError("Split when into windows of at most 31 days each.")
    return {"start": start_ms, "end": end_ms, "zone": zone, "offset": offset}


def _calendar_continuation(params: JsonObject, offset: int, phone: str | None) -> JsonObject:
    """Reuse the UTC interval and the local calendar even across Settings changes."""
    bounds = [
        (_EPOCH + timedelta(milliseconds=params[key])).isoformat().replace("+00:00", "Z")
        for key in ("start", "end")
    ]
    call: JsonObject = {"when": f"{'..'.join(bounds)}[{params['zone']}]", "offset": offset}
    if phone is not None:
        call["phone"] = phone
    return call


def _page_entries(resource: str, reply: JsonObject) -> list[JsonObject]:
    entries = reply["events" if resource == "calendar" else resource]
    if not isinstance(entries, list):
        raise ValueError
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError
        if resource == "calendar":
            if (
                type(entry["start"]) is not int
                or type(entry["end"]) is not int
                or not isinstance(entry["all_day"], bool)
                or not isinstance(entry["title"], str)
            ):
                raise ValueError
        elif not isinstance(entry["name"], str):
            raise ValueError
        elif resource == "contacts":
            for key in ("phones", "emails"):
                values = entry[key]
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise ValueError
        elif not isinstance(entry["directory"], bool):
            raise ValueError
    return entries


def _render(resource: str, operation: str, params: JsonObject, reply: JsonObject) -> str:
    if resource == "use":
        return _phone_use.render(resource, operation, params, reply)
    if resource in ("status", "location", "clock", "map"):
        return _phone_actions.render(resource, operation, params, reply)
    if operation in ("create", "edit"):
        outcome = "created" if operation == "create" else "edited"
        if reply[outcome] is not True:
            raise ValueError
        return f"{outcome.capitalize()} {params['path']} on the phone."
    if operation == "read":
        content = reply["content"]
        if not isinstance(content, str):
            raise ValueError
        return "Phone file content:\n" + content

    entries = _page_entries(resource, reply)
    if resource == "calendar":
        label = f"Phone calendar events ({params['zone']})"
        rows = [_event(event, params["zone"]) for event in entries]
    elif resource == "contacts":
        label = "Phone contacts"
        rows = [
            " | ".join([contact["name"], *contact["phones"], *contact["emails"]])
            for contact in entries
        ]
    else:
        label = "Phone folder entries"
        rows = [item["name"] + ("/" if item["directory"] else "") for item in entries]
    text = label + ":\n" + ("\n".join(rows) if rows else "(none)")
    if "next_offset" in reply:
        offset = reply["next_offset"]
        if type(offset) is not int or not params["offset"] < offset <= _MAX_OFFSET:
            raise ValueError
        if resource != "calendar":
            text += f"\nContinue with offset={offset}."
    return text


def _event(event: JsonObject, zone: str) -> str:
    start = datetime.fromtimestamp(event["start"] / 1000, UTC)
    end = datetime.fromtimestamp(event["end"] / 1000, UTC)
    if event["all_day"]:
        # Android stores all-day date boundaries at midnight UTC in every zone.
        first, last = start.date(), (end - timedelta(milliseconds=1)).date()
        span = f"{first} to {last}" if first < last else str(first)
        span += " (all day)"
    else:
        tz = named_timezone(zone)
        span = f"{start.astimezone(tz).isoformat()} to {end.astimezone(tz).isoformat()}"
    return f"{span} | {event['title']}"
