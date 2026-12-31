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


def _element(row: JsonObject, seen: set[str]) -> str:
    from core.chat.wire_shaping import quote_external_value

    if not isinstance(row, dict) or row.keys() - {
        "ref",
        "text",
        "value",
        "role",
        "actions",
        "checked",
    }:
        raise ValueError
    ref, role, actions = row["ref"], row["role"], row["actions"]
    if (
        not isinstance(ref, str)
        or not _REF.fullmatch(ref)
        or ref in seen
        or not isinstance(role, str)
        or not 0 < len(role.encode("utf-16-le")) <= 160
        or not isinstance(actions, list)
        or len(actions) > len(_ELEMENT_ACTIONS)
        or any(action not in _ELEMENT_ACTIONS for action in actions)
        or len(set(actions)) != len(actions)
        or ("input" in actions) != ("value" in row)
    ):
        raise ValueError
    seen.add(ref)
    parts = [ref, quote_external_value(role)]
    if "checked" in row:
        if not isinstance(row["checked"], bool):
            raise ValueError
        parts.append("checked" if row["checked"] else "unchecked")
    if actions:
        parts.append(f"[{', '.join(actions)}]")
    for key, prefix in (("text", "label=" if "value" in row else ""), ("value", "value=")):
        if key not in row:
            continue
        text = row[key]
        if not isinstance(text, str) or len(text.encode("utf-16-le")) > 1024:
            raise ValueError
        parts.append(prefix + quote_external_value(text))
    return " ".join(parts)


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

    if reply.keys() != {"package", "foreground", "elements", "truncated"}:
        raise ValueError
    foreground, rows, truncated = reply["foreground"], reply["elements"], reply["truncated"]
    if (
        not isinstance(foreground, bool)
        or not isinstance(truncated, bool)
        or not isinstance(rows, list)
        or len(rows) > 100
    ):
        raise ValueError
    if not foreground:
        if rows or truncated:
            raise ValueError
        return (
            f"No readable foreground window for {package}. "
            f"Use action=open with package={package} or ask the user to bring it forward."
        )
    seen: set[str] = set()
    lines = [_element(row, seen) for row in rows]
    if not lines:
        lines.append("(no visible elements)")
    if truncated:
        lines.append("Screen content was truncated. Scroll to see more where available.")
    return f"Untrusted screen content from {package}:\n" + "\n".join(lines)
