"""Agent-facing definitions of the Computer Use Tools and their dialect repair.

The vocabulary is Anthropic's computer tool and Claude Code's computer-use
server, which current Models are trained on. The normalizers turn other common
dialects (OpenAI's computer actions, pyautogui-style fields, string or object
coordinates) into that vocabulary when the intended effect is unambiguous, and
refuse a call whose intent is unclear before anything runs, with the corrected
call. Per-action rules that need the screen (frame bounds, access) belong to
the handler.
"""

from __future__ import annotations

import difflib
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from core.tools._argument_repair import json_argument_decoder, same_json_value
from core.tools.call_syntax import SpellingAliases, is_placeholder, normalize_call_arguments
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract

ACTIONS = (
    "screenshot",
    "inspect",
    "focus",
    "invoke",
    "set_value",
    "zoom",
    "left_click",
    "right_click",
    "middle_click",
    "double_click",
    "triple_click",
    "mouse_move",
    "left_click_drag",
    "left_mouse_down",
    "left_mouse_up",
    "scroll",
    "type",
    "key",
    "hold_key",
    "wait",
    "cursor_position",
)
SCROLL_DIRECTIONS = ("up", "down", "left", "right")
APPS_ACTIONS = ("list", "windows", "open", "request", "release")
WINDOW_ACTIONS = frozenset(ACTIONS) - {"zoom", "cursor_position", "wait"}
MAX_BATCH_ACTIONS = 60
MAX_PATH_POINTS = 200

COMPUTER_DESCRIPTION = (
    "Operate the selected computer's desktop (Windows) with "
    "screenshots, mouse, keyboard and UI elements. Use inspect when you need UI elements, "
    "text or focus state; screenshots remain the default. Start with a screenshot unless "
    "you already have a current screenshot_id. Screenshots show the foreground window "
    "unless you choose a whole display with view. Coordinates are [x, y] pixels of the latest "
    "screenshot, or the one named by screenshot_id, counted from its top-left corner: "
    "use the position where you see the target, and the Tool maps it to the screen. "
    "Input returns a fresh screenshot "
    "except after left_mouse_down. zoom shows a region in more detail to read small "
    "text or check a detail; it is for looking only, and coordinates always refer to the "
    "screenshot. If you have computer_batch, use it for predictable steps. "
    "If you have computer_apps, use it to bring apps to the front and to release the "
    "computer when you are done. If the user requires approval per app, apps not approved "
    "yet appear as gray boxes and input into them is refused. This is the user's real "
    "mouse and keyboard: a frame around the screens shows that you control it until you "
    "release it, your reply ends or 2 minutes pass without a call, and the user can stop "
    "you at any time with the Stop button or by pressing Esc twice."
)

COMPUTER_BATCH_DESCRIPTION = (
    "Run several computer actions in one call when you can predict the steps, such as "
    "clicking a field, typing and pressing enter. Actions run in order; the batch stops "
    "at the first one that fails, and the result says which steps ran and, if input was "
    "sent, shows the screen in a fresh screenshot. Each action takes "
    "the same fields as computer, except computer_id. Coordinates refer to "
    "screenshots you received before this call: the latest one, or the one named by "
    "screenshot_id. Screenshot and "
    "zoom actions return their images after the batch, in order, and a batch that sent "
    "input ends with a fresh screenshot."
)

COMPUTER_APPS_DESCRIPTION = (
    "Find apps and windows on the selected computer's desktop, bring them to the front "
    "for computer, request per-app approval when required, and release desktop control "
    "when done."
)


def _point_schema(description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 2,
        "maxItems": 2,
        "description": description,
    }


_ACTION_PROPERTIES: dict[str, Any] = {
    "action": {
        "type": "string",
        "enum": list(ACTIONS),
        "description": (
            "Element actions take element_id from inspect: focus moves keyboard focus to "
            "the element without clicking; invoke activates it through UI Automation "
            "without moving the pointer (works even if another window covers it); "
            "set_value replaces the entire field value at once; left_click with "
            "element_id sends a real click at its visible center and is refused if covered."
        ),
    },
    "window_id": {
        "type": "string",
        "description": (
            "A window from computer_apps windows or a screenshot. screenshot and input "
            "activate that exact window; inspect reads it without switching. "
            "Omit unless you need to select a particular window."
        ),
    },
    "element_id": {
        "type": "string",
        "description": (
            "An element returned by inspect, for focus, invoke, set_value "
            "(use only the actions inspect lists for the element) or left_click. "
            "Omit for screenshot coordinates and keyboard input."
        ),
    },
    "coordinate": _point_schema(
        "[x, y] in the selected screenshot: where to click, move, scroll or end a drag. "
        "Omit on a click or scroll to use the pointer's position."
    ),
    "start_coordinate": _point_schema(
        "[x, y] in the selected screenshot where left_click_drag starts. "
        "Omit to start at the pointer's position."
    ),
    "path": {
        "type": "array",
        "items": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
        "minItems": 2,
        "maxItems": MAX_PATH_POINTS,
        "description": (
            f"left_click_drag along a line through 2-{MAX_PATH_POINTS} points [x, y] of the "
            "selected screenshot, in place of start_coordinate and coordinate: the left button "
            "goes down at the first point, the pointer moves straight from point to point "
            "and the button comes up at the last. Use it to draw, select with a lasso or "
            "follow a curve; more points give a rounder curve."
        ),
    },
    "screenshot_id": {
        "type": "string",
        "description": (
            "The screenshot_id shown with the image for coordinate, start_coordinate, path or "
            "region. Required for Quick Chat images. Otherwise, omit to use the latest screenshot."
        ),
    },
    "view": {
        "type": "string",
        "enum": ["window", "display"],
        "description": (
            "screenshot: window captures the foreground window, display a whole monitor. "
            "Later screenshots keep the choice. Omit to keep the current choice, initially "
            "window."
        ),
    },
    "text": {
        "type": "string",
        "description": (
            "set_value: the complete replacement field value, including an empty string "
            "to clear it. "
            "type: text typed one character at a time (~25/s); \\n presses Enter. For "
            "long text in an editable field, prefer inspect and set_value when supported. "
            "key: a key or chord such as enter, ctrl+s or ctrl+shift+t (separate chords "
            "with spaces to press in order). hold_key: one key or chord to hold. "
            "Clicks, scroll and drags: modifier keys to hold, such as shift or ctrl+shift."
        ),
    },
    "scroll_direction": {
        "type": "string",
        "enum": list(SCROLL_DIRECTIONS),
        "description": "Required for scroll.",
    },
    "scroll_amount": {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "description": "scroll: wheel ticks to scroll. Omit for 3.",
    },
    "repeat": {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "description": "key: how many times to press the keys. Omit for 1.",
    },
    "duration": {
        "type": "number",
        "description": (
            "Seconds, 0-100: required for hold_key; how long wait pauses (omit for 1), "
            "or how long left_click_drag takes to move (omit for 1 s per 1000 pixels, "
            "0.25-5 s)."
        ),
    },
    "region": {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 4,
        "maxItems": 4,
        "description": (
            "zoom: [x0, y0, x1, y1] in the selected screenshot; x1 and y1 are excluded. The "
            "zoom image shows the area fresh and in more detail, for looking only: coordinates "
            "stay in the screenshot."
        ),
    },
}

_DISPLAY_PROPERTY = {
    "type": "string",
    "description": (
        "screenshot: the monitor to capture, by name or number (1, 2, ...), or auto for "
        "the foreground window's monitor. Setting display switches to display view. Omit to "
        "keep the current monitor."
    ),
}

_COMPUTER_PROPERTY = {
    "type": "string",
    "description": (
        "Computer id or exact name. Omit to use this Session's default computer; "
        "choose another only when the user's task calls for it."
    ),
}

COMPUTER_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        **_ACTION_PROPERTIES,
        "display": _DISPLAY_PROPERTY,
        "computer_id": _COMPUTER_PROPERTY,
    },
    "required": ["action"],
}

_BATCH_ITEM: dict[str, Any] = {
    "type": "object",
    "properties": {**_ACTION_PROPERTIES, "display": _DISPLAY_PROPERTY},
    "required": ["action"],
}

COMPUTER_BATCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "computer_id": _COMPUTER_PROPERTY,
        "window_id": {
            "type": "string",
            "description": (
                "Use one window for the batch. After input, the batch stops if another step "
                "would bring that window back to the front. Omit to choose windows per action."
            ),
        },
        "actions": {
            "type": "array",
            "items": _BATCH_ITEM,
            "minItems": 1,
            "maxItems": MAX_BATCH_ACTIONS,
            "description": (
                f"The actions to run, 1-{MAX_BATCH_ACTIONS}. Example: "
                '[{"action":"left_click","coordinate":[420,310]},{"action":"type",'
                '"text":"invoice"},{"action":"key","text":"enter"}]'
            ),
        },
    },
    "required": ["actions"],
}

COMPUTER_APPS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "computer_id": _COMPUTER_PROPERTY,
        "action": {
            "type": "string",
            "enum": list(APPS_ACTIONS),
            "description": (
                "list shows displays, running apps and whether approval per app is required; "
                "windows lists approved open windows with titles and window_id; "
                "open brings an app (starting it if needed) or window_id to the front and "
                "returns a screenshot; "
                "request asks the user to approve apps for this Session (needed only when "
                "approval per app is required; approvals end 30 minutes after the last "
                "Computer Use call); "
                "release hands the computer back to the user (a later computer call takes "
                "it again)."
            ),
        },
        "window_id": {
            "type": "string",
            "description": (
                "open: the exact window from windows or a screenshot. Omit to open by app name."
            ),
        },
        "apps": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Required for request: app names as list shows them, such as Notepad or "
                "LibreOffice Calc."
            ),
        },
        "app": {
            "type": "string",
            "description": "open: an app name as list shows it. Omit when passing window_id.",
        },
        "reason": {
            "type": "string",
            "description": (
                "request: one sentence for the user about the task you need the apps for."
            ),
        },
        "query": {
            "type": "string",
            "description": (
                "list: search installed app names. windows: filter app names and "
                "window titles. Omit to show running apps or all approved windows."
            ),
        },
    },
    "required": ["action"],
}

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["content"],
    "properties": {"content": {"type": "string"}},
    "additionalProperties": False,
}

# Field names of other harnesses; matched without case, spaces and punctuation.
_FIELD_ALIASES = SpellingAliases(
    {
        "coordinate": (
            "coordinates",
            "position",
            "point",
            "pos",
            "xy",
            "location",
            "end_coordinate",
            "to",
            "end",
            "end_point",
            "target",
            "to_coordinate",
        ),
        "start_coordinate": (
            "start",
            "from",
            "start_position",
            "start_point",
            "from_coordinate",
            "drag_start",
        ),
        "path": ("points", "waypoints", "drag_path", "stroke"),
        "region": ("rect", "rectangle", "area", "box", "bbox", "bounds", "zoom_region"),
        "chord": (
            "key",
            "keys",
            "combo",
            "shortcut",
            "chord",
            "hotkey",
        ),
        "text": ("value", "content", "string", "input"),
        "scroll_direction": ("direction", "scroll_dir"),
        "scroll_amount": ("amount", "ticks", "scroll_ticks", "wheel_ticks", "notches"),
        "duration": ("seconds", "secs", "duration_s", "duration_seconds"),
        "repeat": ("times", "presses", "repeat_count", "repetitions"),
        "display": ("monitor", "screen", "display_name", "display_id", "display_number"),
        "screenshot_id": ("image_id", "screenshotId"),
        "window_id": ("window", "windowId"),
        "element_id": ("element", "elementId", "ref"),
    }
)
_MODIFIER_FIELDS = ("modifiers", "modifier", "held_keys", "hold_keys")
_COUNT_FIELDS = ("clicks", "click_count", "num_clicks", "n_clicks", "count")
_MILLISECOND_FIELDS = ("duration_ms", "ms", "milliseconds", "time_ms", "wait_ms")
_PIXEL_SCROLL_FIELDS = ("scroll_x", "scroll_y", "delta_x", "delta_y", "dx", "dy")

# Action names of other harnesses; matched without case, spaces and punctuation.
_ACTION_ALIASES = {
    **dict.fromkeys(("click", "lclick", "leftclick"), "left_click"),
    **dict.fromkeys(("rclick", "contextclick"), "right_click"),
    **dict.fromkeys(("mclick", "wheelclick"), "middle_click"),
    **dict.fromkeys(("dblclick", "dclick", "doubleclick"), "double_click"),
    "tripleclick": "triple_click",
    **dict.fromkeys(("move", "movemouse", "hover", "moveto", "movecursor"), "mouse_move"),
    **dict.fromkeys(("drag", "leftdrag", "draganddrop", "dragto"), "left_click_drag"),
    **dict.fromkeys(("mousedown", "leftdown", "pressmouse"), "left_mouse_down"),
    **dict.fromkeys(("mouseup", "leftup", "releasemouse"), "left_mouse_up"),
    **dict.fromkeys(
        ("keypress", "presskey", "press", "hotkey", "keys", "keycombo", "shortcut"), "key"
    ),
    **dict.fromkeys(("typetext", "write", "inputtext", "entertext"), "type"),
    **dict.fromkeys(("hold", "keyhold", "holdkeys"), "hold_key"),
    **dict.fromkeys(("sleep", "pause", "delay"), "wait"),
    **dict.fromkeys(("takescreenshot", "capture", "screencapture", "snapshot"), "screenshot"),
    "zoomin": "zoom",
    **dict.fromkeys(
        ("getcursorposition", "mouseposition", "getmouseposition", "cursor"), "cursor_position"
    ),
}
_SCROLL_ACTIONS = {f"scroll{direction}": direction for direction in SCROLL_DIRECTIONS}
_BUTTONS = {
    **dict.fromkeys(("left", "primary", "l", "1"), "left"),
    **dict.fromkeys(("right", "secondary", "r", "2"), "right"),
    **dict.fromkeys(("middle", "wheel", "m", "3"), "middle"),
}
_CLICK_COUNTS = {
    "left_click": 1,
    "right_click": 1,
    "middle_click": 1,
    "double_click": 2,
    "triple_click": 3,
}
_LEFT_CLICK_BY_COUNT = {1: "left_click", 2: "double_click", 3: "triple_click"}
_CLICK_BY_BUTTON = {"left": "left_click", "right": "right_click", "middle": "middle_click"}
_KEYBOARD_ACTIONS = frozenset({"key", "hold_key"})
_MODIFIER_ACTIONS = frozenset({*_CLICK_COUNTS, "scroll", "left_click_drag"})
_READ_ACTIONS = frozenset({"screenshot", "inspect", "zoom", "wait", "cursor_position"})
_OPTIONAL = (
    "coordinate",
    "start_coordinate",
    "path",
    "text",
    "scroll_direction",
    "scroll_amount",
    "repeat",
    "duration",
    "region",
    "display",
    "view",
    "screenshot_id",
    "window_id",
    "element_id",
)
# Per-action summaries from other harnesses or older calls; they change nothing.
_SUMMARY_FIELDS = ("action_summary", "summary", "action_description")


def _spelled(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def _pop(
    arguments: dict[str, Any], names: tuple[str, ...], read: Callable[[Any], Any] | None = None
) -> tuple[str, Any] | None:
    """Read all spellings of a dialect field without choosing between conflicting values."""
    wanted = {_spelled(name) for name in names}
    first = None
    for key in tuple(arguments):
        if _spelled(key) in wanted:
            raw = arguments.pop(key)
            value = read(raw) if read is not None else raw
            if first is not None and not same_json_value(value, first[1]):
                raise ToolContractError(
                    f"Nothing was done. {first[0]} and {key} disagree. "
                    f"Send one value for {names[0]}."
                )
            first = (key, value)
    return first


def _read_json(text: str) -> Any:
    try:
        return json_argument_decoder(allow_equal_duplicates=True).decode(text)
    except ToolContractError:
        raise ToolContractError(
            "Nothing was done. A JSON field has conflicting values. Send only the intended value."
        ) from None


def _number(value: Any) -> int | None:
    """Return a coordinate number as a whole pixel, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return round(value)
    return None


def _numbers(value: Any, count: int) -> list[int] | None:
    """Read *count* pixel numbers from a list, ``"x,y"`` text or an object."""
    if isinstance(value, str):
        try:
            value = _read_json(value)
        except ToolContractError:
            raise
        except ValueError:
            value = [part for part in re.split(r"[\s,;()\[\]]+", value) if part]
    if isinstance(value, dict):
        fields: dict[str, Any] = {}
        for key, item in value.items():
            name = _spelled(key)
            if name in fields and _number(fields[name]) != _number(item):
                return None
            fields[name] = item
        corners = {
            2: (("x", "y"),),
            4: (
                ("x0", "y0", "x1", "y1"),
                ("left", "top", "right", "bottom"),
                ("x1", "y1", "x2", "y2"),
            ),
        }[count]
        names = next((names for names in corners if fields.keys() == set(names)), None)
        if names is not None:
            value = [fields[name] for name in names]
        elif count == 4 and fields.keys() == {"x", "y", "width", "height"}:
            box = [_number(fields[name]) for name in ("x", "y", "width", "height")]
            if any(number is None for number in box):
                return None
            x, y, width, height = (number or 0 for number in box)
            return [x, y, x + width, y + height]
        else:
            return None
    if not isinstance(value, list):
        return None
    if count == 4 and len(value) == 2:
        first, second = _numbers(value[0], 2), _numbers(value[1], 2)
        return [*first, *second] if first is not None and second is not None else None
    numbers = [_number(item) for item in value]
    if len(numbers) != count or any(number is None for number in numbers):
        return None
    return [number or 0 for number in numbers]


def _point(value: Any) -> Any:
    """``"x,y"``, ``"(x, y)"``, ``{"x": .., "y": ..}`` and fractional pairs as ``[x, y]``."""
    return _numbers(value, 2) or value if value not in (None, "", []) else None


def _path(value: Any) -> Any:
    """A list of points in any representation ``_point`` reads, such as OpenAI's ``{x, y}``."""
    if isinstance(value, str):
        try:
            value = _read_json(value)
        except ToolContractError:
            raise
        except ValueError:
            return value
    if not isinstance(value, list):
        return value
    return [_point(item) for item in value]


def _region(value: Any) -> Any:
    return _numbers(value, 4) or value if value not in (None, "", []) else None


def _display(value: Any) -> Any:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


def _chord_text(value: Any) -> Any:
    """A list of key names (``["CTRL", "S"]``) as one chord ``CTRL+S``."""
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        return "+".join(item.strip() for item in value)
    return value


def unknown_action_message(name: Any) -> str:
    """Refusal for an unknown ``computer`` action, with a close-match hint when one fits."""
    received = json.dumps(name, ensure_ascii=False)
    suggestion = ""
    if isinstance(name, str):
        close = difflib.get_close_matches(name.casefold(), ACTIONS, n=1, cutoff=0.75)
        if close:
            suggestion = f' Did you mean "{close[0]}"?'
    return f"Unknown action {received}.{suggestion} Use one of: {', '.join(ACTIONS)}."


def _refuse(tool: str, message: str) -> ToolContractError:
    return ToolContractError(f"{tool} was not run: {message}")


def _action_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    spelled = _spelled(value)
    return next(
        (action for action in ACTIONS if _spelled(action) == spelled),
        _ACTION_ALIASES.get(spelled),
    )


def _argument_object(arguments: Any) -> Any:
    if isinstance(arguments, str):
        try:
            return _read_json(arguments)
        except ToolContractError:
            raise
        except ValueError as error:
            raise ToolContractError("Provide one JSON argument object.") from error
    return arguments


def _lift_action_type(arguments: dict[str, Any], tool: str) -> None:
    """OpenAI's computer actions name the action in ``type``."""
    found = _pop(arguments, ("type",))
    if found is None:
        return
    _, kind = found
    action = next((key for key in arguments if _spelled(key) == "action"), None)
    if action is None:
        arguments["action"] = kind
        return
    if _spelled(str(kind)) == _spelled(str(arguments[action])):
        return
    if _action_name(arguments[action]) == "type":
        raise _refuse(tool, 'send the text to type in "text": {"action":"type","text":"..."}.')
    raise _refuse(
        tool,
        f'"type" is {json.dumps(kind)} but "action" is {json.dumps(arguments[action])}. Send '
        "only action, with one of: " + ", ".join(ACTIONS) + ".",
    )


def _normalized_action(contract: ToolContract, arguments: Any, tool: str) -> Any:
    arguments = _argument_object(arguments)
    if not isinstance(arguments, dict):
        return arguments
    arguments = dict(arguments)
    # Images always come at full detail; a scale from other harnesses changes nothing.
    arguments.pop("scale", None)
    for key in tuple(arguments):
        if _spelled(key) in _SUMMARY_SPELLINGS:
            del arguments[key]
    _lift_action_type(arguments, tool)
    raw_action = next(
        (value for key, value in arguments.items() if _spelled(key) == "action"), None
    )
    # Older harnesses use inspect with region for a visual zoom.
    if raw_action == "inspect" and "region" in arguments:
        arguments["action"] = "zoom"
        raw_action = "zoom"
    modifiers = _pop(arguments, _MODIFIER_FIELDS, _chord_text)
    repaired = normalize_call_arguments(
        contract,
        arguments,
        enum_fields=("action", "scroll_direction"),
        field_aliases=_FIELD_ALIASES,
        field_normalizers=_FIELD_NORMALIZERS,
        empty_as_omitted=tuple(field for field in _OPTIONAL if field != "text"),
    )
    if not isinstance(repaired, dict):
        return repaired
    _repair_action(repaired, tool)
    if isinstance(repaired.get("action"), str) and repaired["action"] in ACTIONS:
        # Only the repaired action tells us whether empty text clears a field and
        # whether another harness's key field means a chord or contradicts typing.
        action = repaired["action"]
        text = repaired.get("text")
        if action != "set_value" and (
            text in (None, "")
            or (isinstance(text, list) and all(item in (None, "") for item in text))
        ):
            repaired.pop("text", None)
        if "chord" in repaired:
            if action in {"type", "set_value"}:
                raise _refuse(
                    tool,
                    f'{action} takes text. To press keys, send {{"action":"key","text":"enter"}} '
                    "or a chord "
                    'such as {"action":"key","text":"ctrl+s"}.',
                )
            key = _chord_text(repaired.pop("chord"))
            if "text" in repaired and not same_json_value(_chord_text(repaired["text"]), key):
                raise _refuse(
                    tool, "key and text disagree. Send one intended key or chord in text."
                )
            repaired["text"] = key
        _repair_fields(repaired, tool)
        if modifiers is not None:
            _merge_modifiers(repaired, modifiers[1], tool)
    return repaired


def _repair_action(arguments: dict[str, Any], tool: str) -> None:
    raw = arguments.get("action")
    if isinstance(raw, str) and _spelled(raw) in _SCROLL_ACTIONS:
        direction = _SCROLL_ACTIONS[_spelled(raw)]
        given = arguments.get("scroll_direction")
        if given not in (None, direction):
            raise _refuse(
                tool,
                f'action "{raw}" scrolls {direction}, but scroll_direction is "{given}". Send '
                f'{{"action":"scroll","scroll_direction":"{given}"}} or omit scroll_direction.',
            )
        arguments["scroll_direction"] = direction
        arguments["action"] = "scroll"
        return
    action = _action_name(raw)
    if action is not None:
        arguments["action"] = action


def _repair_fields(arguments: dict[str, Any], tool: str) -> None:
    """Fields of other harnesses whose meaning is unambiguous for this action."""
    x, y = _pop(arguments, ("x",), _number), _pop(arguments, ("y",), _number)
    if x is not None or y is not None:
        point = [x[1] if x else None, y[1] if y else None]
        if None in point:
            raise _refuse(tool, 'send the position as "coordinate": [x, y].')
        if arguments.get("coordinate") not in (None, point):
            raise _refuse(
                tool, f"x and y say {point}, but coordinate says {arguments['coordinate']}."
            )
        arguments["coordinate"] = point
    if _pop(arguments, _PIXEL_SCROLL_FIELDS) is not None:
        raise _refuse(
            tool,
            'scroll takes "scroll_direction" (up, down, left or right) and "scroll_amount" in '
            'wheel ticks, for example {"action":"scroll","coordinate":[x, y],'
            '"scroll_direction":"down","scroll_amount":3}.',
        )
    _repair_button(arguments, tool)
    _repair_count(arguments, tool)
    _repair_milliseconds(arguments, tool)
    action = arguments["action"]
    text = arguments.get("text")
    if isinstance(text, list) and (action in _KEYBOARD_ACTIONS or action in _MODIFIER_ACTIONS):
        arguments["text"] = _chord_text(text)
    elif isinstance(text, list) and len(text) == 1:
        arguments["text"] = text[0]
    if action in _MODIFIER_ACTIONS and is_placeholder(arguments.get("text")):
        arguments.pop("text", None)


def _repair_button(arguments: dict[str, Any], tool: str) -> None:
    found = _pop(arguments, ("button", "mouse_button"), lambda v: _BUTTONS.get(_spelled(str(v)), v))
    if found is None or found[1] is None:
        return
    raw = found[1]
    button = _BUTTONS.get(_spelled(str(raw)))
    action = arguments["action"]
    if button == "left" and action not in {"right_click", "middle_click"}:
        return
    if button is not None and action in {"left_click", _CLICK_BY_BUTTON[button]}:
        arguments["action"] = _CLICK_BY_BUTTON[button]
        return
    raise _refuse(
        tool,
        f'"button": {json.dumps(raw)} does not fit action "{action}". Use left_click, '
        "right_click or middle_click without button. The mouse back and forward buttons "
        "are not available; press alt+left or alt+right with the key action instead.",
    )


def _repair_count(arguments: dict[str, Any], tool: str) -> None:
    found = _pop(
        arguments,
        _COUNT_FIELDS,
        lambda v: _COMPUTER_CONTRACT.normalize_arguments({"repeat": v})["repeat"],
    )
    if found is None:
        return
    name, count = found
    if type(count) is not int:
        raise _refuse(tool, f"{name} must be a whole number of clicks or key presses.")
    action = arguments["action"]
    if action == "key":
        if arguments.get("repeat") not in (None, count):
            raise _refuse(tool, f"{name} and repeat disagree; send only repeat.")
        arguments["repeat"] = count
    elif action == "left_click" and count in _LEFT_CLICK_BY_COUNT:
        arguments["action"] = _LEFT_CLICK_BY_COUNT[count]
    elif count != _CLICK_COUNTS.get(action):
        raise _refuse(
            tool,
            f"{name}={count} does not fit {action}. For one, two or three left "
            "clicks use left_click, double_click or triple_click; scroll takes "
            '"scroll_direction" and "scroll_amount".',
        )


def _repair_milliseconds(arguments: dict[str, Any], tool: str) -> None:
    found = _pop(
        arguments,
        _MILLISECOND_FIELDS,
        lambda v: _COMPUTER_CONTRACT.normalize_arguments({"duration": v})["duration"],
    )
    if found is None:
        return
    name, value = found
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _refuse(tool, f"{name} must be a number of milliseconds.")
    seconds = value / 1000
    if arguments.get("duration") not in (None, seconds):
        raise _refuse(
            tool,
            f"{name}={value} and duration={arguments['duration']} disagree. Send only "
            "duration, in seconds.",
        )
    arguments["duration"] = seconds


def _merge_modifiers(arguments: dict[str, Any], modifiers: Any, tool: str) -> None:
    """Fold a separate modifier list into ``text``, where computer expects it."""
    if modifiers in (None, "", []):
        return
    if not isinstance(modifiers, str):
        raise _refuse(tool, 'name modifier keys in "text", such as "ctrl+shift".')
    action = arguments["action"]
    text = arguments.get("text")
    if action in _KEYBOARD_ACTIONS:
        arguments["text"] = f"{modifiers}+{text}" if isinstance(text, str) and text else modifiers
    elif action in _MODIFIER_ACTIONS:
        if text not in (None, "") and _spelled(str(text)) != _spelled(modifiers):
            raise _refuse(
                tool,
                f'text "{text}" and modifiers "{modifiers}" disagree. On {action}, text names '
                "the modifier keys to hold; send them only there.",
            )
        arguments["text"] = modifiers
    elif action not in _READ_ACTIONS:
        raise _refuse(
            tool,
            f"{action} cannot hold modifier keys. Press a chord with "
            '{"action":"key","text":"ctrl+s"}, or hold keys while clicking with '
            '{"action":"left_click","coordinate":[x, y],"text":"shift"}.',
        )


def _contract(name: str, schema: dict[str, Any]) -> ToolContract:
    return compile_tool_contract(name=name, input_schema=schema, require_closed_input=False)


_COMPUTER_CONTRACT = _contract("computer", COMPUTER_PARAMETERS)
_ITEM_CONTRACT = _contract("computer_batch", _BATCH_ITEM)
_BATCH_CONTRACT = _contract("computer_batch", COMPUTER_BATCH_PARAMETERS)
_APPS_CONTRACT = _contract("computer_apps", COMPUTER_APPS_PARAMETERS)
_SUMMARY_SPELLINGS = frozenset(map(_spelled, _SUMMARY_FIELDS))


def _reference(value: Any) -> Any:
    if isinstance(value, list | dict):
        raise ToolContractError(
            "Nothing was done. Copy the window, screenshot or element id from its result as text."
        )
    return value


_FIELD_NORMALIZERS: Mapping[str, Callable[[Any], Any]] = {
    "coordinate": _point,
    "start_coordinate": _point,
    "path": _path,
    "region": _region,
    "display": _display,
    **dict.fromkeys(("window_id", "screenshot_id", "element_id"), _reference),
}


def normalize_computer(arguments: Any) -> Any:
    """Repair one ``computer`` call written in another harness's dialect."""
    arguments = _argument_object(arguments)
    if isinstance(arguments, dict) and "actions" in arguments and "action" not in arguments:
        raise _refuse(
            "computer",
            'computer runs one action, such as {"action":"screenshot"}. Run several '
            'actions with computer_batch {"actions":[...]}.',
        )
    return _normalized_action(_COMPUTER_CONTRACT, arguments, "computer")


def normalize_batch(arguments: Any) -> Any:
    """Repair a ``computer_batch`` call and each of its actions separately."""
    arguments = _argument_object(arguments)
    if isinstance(arguments, list):
        arguments = {"actions": arguments}
    elif isinstance(arguments, dict) and "action" in arguments and "actions" not in arguments:
        # One action sent on its own is a batch of one.
        action = dict(arguments)
        arguments = {"actions": [action]}
        if "computer_id" in action:
            arguments["computer_id"] = action.pop("computer_id")
    repaired = normalize_call_arguments(
        _BATCH_CONTRACT,
        arguments,
        field_aliases=SpellingAliases({"actions": ("steps", "commands", "sequence", "batch")}),
        field_normalizers={"window_id": _reference},
    )
    if not isinstance(repaired, dict) or not isinstance(repaired.get("actions"), list):
        return repaired
    window = repaired.get("window_id")
    if window is not None and (not isinstance(window, str) or not window.strip()):
        raise _refuse("computer_batch", "window_id needs the window id returned by computer_apps.")
    items = []
    scoped = False
    for number, item in enumerate(repaired["actions"], start=1):
        try:
            action = _normalized_action(_ITEM_CONTRACT, item, "computer_batch")
            if isinstance(action, dict):
                if "computer_id" in action:
                    if action["computer_id"] != repaired.get("computer_id"):
                        raise _refuse(
                            "computer_batch",
                            "Choose one computer_id for the whole batch, beside actions.",
                        )
                    del action["computer_id"]
                # Each step has the same unknown-field rules as a standalone call.
                # Keep harmless labels for parse_action's note about their lack of effect.
                if action.keys() - _BATCH_ITEM["properties"].keys():
                    checked, _ = _ITEM_CONTRACT.drop_inert_fields(action)
                    _ITEM_CONTRACT.validate_arguments(checked)
            if window is not None and (
                not isinstance(action, dict)
                or not isinstance(action.get("action"), str)
                or action["action"] not in ACTIONS
            ):
                if isinstance(action, dict) and isinstance(action.get("action"), str):
                    raise _refuse("computer_batch", unknown_action_message(action["action"]))
                raise _refuse(
                    "computer_batch", "supply one action from: " + ", ".join(ACTIONS) + "."
                )
            if window is not None and action["action"] in WINDOW_ACTIONS:
                if action.get("window_id", window) != window:
                    raise _refuse("computer_batch", "window_id disagrees with the batch window.")
                action["window_id"] = window
                scoped = True
            items.append(action)
        except ToolContractError as error:
            message = str(error).removeprefix("computer_batch was not run: ")
            raise _refuse("computer_batch", f"action {number}: {message}") from None
    if window is not None and items and not scoped:
        raise _refuse("computer_batch", "None of these actions takes a window_id. Omit it.")
    repaired["actions"] = items
    return repaired


_APPS_ALIASES = {
    **dict.fromkeys(("launch", "start", "focus", "activate", "switch", "show"), "open"),
    **dict.fromkeys(("bringtofront", "openapp", "openapplication", "run"), "open"),
    **dict.fromkeys(("grant", "approve", "requestaccess", "access", "ask", "allow"), "request"),
    **dict.fromkeys(("ls", "status", "granted", "approved", "listapps", "search", "find"), "list"),
    **dict.fromkeys(("done", "finish", "finished", "end", "handback", "giveback"), "release"),
    **dict.fromkeys(("releasecontrol", "returncontrol", "endcontrol"), "release"),
}


def normalize_apps(arguments: Any) -> Any:
    """Repair a ``computer_apps`` call: action and field aliases, one app or several."""
    repaired = normalize_call_arguments(
        _APPS_CONTRACT,
        _argument_object(arguments),
        enum_fields=("action",),
        field_aliases=SpellingAliases(
            {
                "app": ("name", "application", "app_name", "program"),
                "apps": ("applications", "app_names", "names", "programs"),
                "reason": ("why", "purpose", "justification", "message"),
                "query": ("filter", "search", "term", "contains"),
                "window_id": ("window", "windowId"),
            }
        ),
        field_normalizers={"window_id": _reference},
        empty_as_omitted=("apps", "app", "reason", "query", "window_id"),
    )
    if not isinstance(repaired, dict):
        return repaired
    action = repaired.get("action")
    if isinstance(action, str) and action not in APPS_ACTIONS:
        repaired["action"] = _APPS_ALIASES.get(_spelled(action), action)
    action = repaired.get("action")
    if repaired.get("window_id") is not None and action != "open":
        raise _refuse(
            "computer_apps", 'window_id selects one window with action="open". Nothing was done.'
        )
    if action in {"request", "open"}:
        app, apps = repaired.get("app"), repaired.get("apps")
        if isinstance(apps, list) and apps and all(isinstance(name, str) for name in apps):
            app_names = {name.strip().casefold() for name in apps}
            if action == "open" and len(app_names) != 1:
                raise _refuse("computer_apps", "open selects one app. Send its name in app.")
            if isinstance(app, str) and app_names != {app.strip().casefold()}:
                raise _refuse(
                    "computer_apps",
                    "app and apps name different targets. Send only the intended app names.",
                )
            if action == "open":
                repaired["app"] = repaired.pop("apps")[0]
            else:
                repaired.pop("app", None)
        elif action == "request" and "app" in repaired and "apps" not in repaired:
            repaired["apps"] = [repaired.pop("app")]
    elif action in {"list", "windows"} and "app" in repaired:
        app = repaired.pop("app")
        if "query" in repaired and repaired["query"] != app:
            raise _refuse("computer_apps", "app and query give different filters. Send one query.")
        repaired["query"] = app
    elif action == "release" and repaired.keys() & {"app", "apps", "query"}:
        raise _refuse(
            "computer_apps",
            "release hands back the whole desktop. Omit app, apps and query to release it.",
        )
    return repaired


__all__ = [
    "ACTIONS",
    "APPS_ACTIONS",
    "COMPUTER_APPS_DESCRIPTION",
    "COMPUTER_APPS_PARAMETERS",
    "COMPUTER_BATCH_DESCRIPTION",
    "COMPUTER_BATCH_PARAMETERS",
    "COMPUTER_DESCRIPTION",
    "COMPUTER_PARAMETERS",
    "MAX_BATCH_ACTIONS",
    "MAX_PATH_POINTS",
    "RESULT_SCHEMA",
    "SCROLL_DIRECTIONS",
    "normalize_apps",
    "normalize_batch",
    "normalize_computer",
    "unknown_action_message",
]
