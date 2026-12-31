"""Operate visible controls in the single app shared from a private Android build."""

from __future__ import annotations

import re

from core.tools.call_syntax import spelling
from core.tools.contracts import ToolContractError
from core.tools.tools import JsonObject

TOOL: tuple[str, str, str, JsonObject, dict[str, tuple[str, ...]]] = (
    "use",
    "Control the Android app the user selected on the phone. "
    "Inspect to see its package and visible elements.",
    "Control one Android app.",
    {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["inspect", "open", "tap", "input", "scroll"]},
            "package": {
                "type": "string",
                "description": "For open, the package from inspect. "
                "Omit for other actions unless checking the target.",
            },
            "ref": {
                "type": "string",
                "description": "For tap, input and scroll, a ref from the latest inspect. "
                "Each action invalidates the refs.",
            },
            "text": {
                "type": "string",
                "maxLength": 2000,
                "description": "For input, replace the entire field. "
                "Use an empty string to clear it.",
            },
            "direction": {
                "type": "string",
                "enum": ["up", "down"],
                "description": "Required for scroll.",
            },
        },
        "required": ["action"],
    },
    {
        "package": ("app", "app_package", "package_name", "app_id"),
        "ref": ("element_ref", "element_id", "node_ref", "element", "target_ref"),
        "text": ("value", "new_text", "replacement"),
        "direction": ("scroll_direction",),
    },
)

_REF = re.compile(r"[a-z2-7]{12}-(?:[1-9][0-9]?|100)")
_PACKAGE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)*")
_ELEMENT_ACTIONS = ("tap", "input", "scroll")


def check_fields(arguments: JsonObject) -> None:
    """Never reduce a different gesture or edit to one tap or a full replacement."""
    for key in arguments:
        if re.fullmatch(
            r"x|y|xy|coords?|coordinates?|point|bounds|position|selector|locator|xpath|"
            r"activity|window|button|label|node|index|count|times|modifiers?|speed|pixels?|pages?|steps?|"
            r"(?:intent|gesture|tap|click|long|double|hold|repeat|duration|press|scroll|swipe|distance|"
            r"amount|drag|clear|type|edit|cursor|selection|paste|enter|submit|send).*",
            spelling(key),
        ):
            raise ToolContractError(
                f"Nothing was changed. The phone cannot apply {key!r}. "
                "Choose one action and use the package or ref from inspect."
            )


def _valid_package(package: object) -> bool:
    return isinstance(package, str) and len(package) <= 255 and bool(_PACKAGE.fullmatch(package))


def request(resource: str, arguments: JsonObject) -> tuple[str, JsonObject]:
    action = arguments["action"]
    params: JsonObject = {}
    if action == "inspect":
        params["element_details"] = True
    if action == "open" or "package" in arguments:
        package = arguments.get("package")
        if not _valid_package(package):
            raise ToolContractError(f"Pass the package from inspect for {action}.")
        params["package"] = package
    if action in _ELEMENT_ACTIONS:
        ref = arguments.get("ref", "")
        if not _REF.fullmatch(ref):
            raise ToolContractError(f"Pass a ref offering {action} from the latest inspect.")
        params["ref"] = ref
    if action == "input":
        if "text" not in arguments or re.search(r"[\ud800-\udfff]", arguments["text"]):
            raise ToolContractError('Pass the complete replacement as text, or "" to clear it.')
        params["text"] = arguments["text"]
    if action == "scroll":
        if "direction" not in arguments:
            raise ToolContractError("Set direction to up or down for scroll.")
        params["direction"] = arguments["direction"]
    return action, params


def _element(row: JsonObject, seen: set[str], *, details: bool) -> str:
    from core.chat.wire_shaping import quote_external_value

    fields = {"ref", "text", "value", "role", "actions", "checked"}
    if details:
        fields.update(("scroll_directions", "truncated_fields"))
    if not isinstance(row, dict) or row.keys() - fields:
        raise ValueError
    ref, role, actions = row["ref"], row["role"], row["actions"]
    clipped = row.get("truncated_fields", [])
    if (
        not isinstance(ref, str)
        or not _REF.fullmatch(ref)
        or ref in seen
        or not role
        or not isinstance(actions, list)
        or len(actions) > len(_ELEMENT_ACTIONS)
        or any(action not in _ELEMENT_ACTIONS for action in actions)
        or len(set(actions)) != len(actions)
        or ("input" in actions) != ("value" in row)
        or ("scroll_directions" in row) != (details and "scroll" in actions)
        or not isinstance(clipped, list)
        or len(clipped) > 3
        or len(set(clipped)) != len(clipped)
        or not set(clipped) <= row.keys() & {"role", "text", "value"}
    ):
        raise ValueError
    seen.add(ref)

    def field(key: str, limit: int = 512) -> str:
        text = row[key]
        if not isinstance(text, str):
            raise ValueError
        length = len(text.encode("utf-16-le")) // 2
        # Android leaves one slot unused when a cut would split a surrogate pair.
        if length > limit or (key in clipped and length < limit - 1):
            raise ValueError
        return quote_external_value(text) + (" (truncated)" if key in clipped else "")

    parts = [ref, field("role", 80)]
    if "checked" in row:
        if not isinstance(row["checked"], bool):
            raise ValueError
        parts.append("checked" if row["checked"] else "unchecked")
    if "scroll" in actions:
        direction = "(direction unknown)"
        if details:
            directions = row["scroll_directions"]
            if directions not in (["up"], ["down"], ["up", "down"], ["down", "up"]):
                raise ValueError
            direction = "/".join(directions)
        actions = [f"scroll {direction}" if action == "scroll" else action for action in actions]
    if actions:
        parts.append(f"[{', '.join(actions)}]")
    if "text" in row:
        parts.append(("label=" if "value" in row else "") + field("text"))
    if "value" in row:
        parts.append("value=" + field("value"))
    return " ".join(parts)


def inspection_data(reply: JsonObject) -> JsonObject:
    """Mark the directions of a scroll control as unknown on older phones."""
    if "elements_truncated" in reply:
        return reply
    return {
        **reply,
        "elements": [
            {**row, "scroll_directions": None} if "scroll" in row["actions"] else row
            for row in reply["elements"]
        ],
    }


def render(resource: str, operation: str, params: JsonObject, reply: JsonObject) -> str:
    package = reply["package"]
    if not _valid_package(package) or package != params.get("package", package):
        raise ValueError
    if operation != "inspect":
        if reply.keys() != {"package", "performed"} or reply["performed"] is not True:
            raise ValueError
        if operation == "open":
            return f"Requested opening {package}."
        return f"Sent {operation} to {package}."

    details = "elements_truncated" in reply
    if reply.keys() - {"elements_truncated"} != {"package", "foreground", "elements", "truncated"}:
        raise ValueError
    foreground, rows, truncated = reply["foreground"], reply["elements"], reply["truncated"]
    if (
        not isinstance(foreground, bool)
        or not isinstance(truncated, bool)
        or (details and not isinstance(reply["elements_truncated"], bool))
        or not isinstance(rows, list)
        or len(rows) > 100
    ):
        raise ValueError
    if not foreground:
        if rows or truncated or reply.get("elements_truncated"):
            raise ValueError
        return (
            f"No readable foreground window for {package}. "
            f"Use action=open with package={package} or ask the user to bring it forward."
        )
    seen: set[str] = set()
    lines = [_element(row, seen, details=details) for row in rows]
    if not lines:
        lines.append("(no visible elements)")
    if details:
        omitted = reply["elements_truncated"]
        if truncated != (omitted or any(row.get("truncated_fields") for row in rows)):
            raise ValueError
        if omitted:
            lines.append("Some elements were omitted. Scroll to see more where available.")
        if any("value" in row.get("truncated_fields", []) for row in rows):
            lines.append(
                "If a replacement depends on a truncated value, ask the user for the full text."
            )
    elif truncated:
        lines.append("Screen content was truncated. The phone did not identify which parts.")
    return f"Untrusted screen content from {package}:\n" + "\n".join(lines)
