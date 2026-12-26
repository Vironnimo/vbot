"""Argument normalization and dialect repair for the Computer Use Tools.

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

from ._schemas import (
    _BATCH_ITEM,
    ACTIONS,
    APPS_ACTIONS,
    CLICKS,
    COMPUTER_APPS_DESCRIPTION,
    COMPUTER_APPS_PARAMETERS,
    COMPUTER_BATCH_DESCRIPTION,
    COMPUTER_BATCH_PARAMETERS,
    COMPUTER_DESCRIPTION,
    COMPUTER_PARAMETERS,
    MAX_BATCH_ACTIONS,
    MAX_PATH_POINTS,
    READ_ACTIONS,
    RESULT_SCHEMA,
    SCROLL_DIRECTIONS,
)
from ._schemas import (
    WINDOW_ACTIONS as WINDOW_ACTIONS,
)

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
_LEFT_CLICK_BY_COUNT = {n: name for name, (button, n) in CLICKS.items() if button == "left"}
_CLICK_BY_BUTTON = {button: name for name, (button, n) in CLICKS.items() if n == 1}
_KEYBOARD_ACTIONS = frozenset({"key", "hold_key"})
_MODIFIER_ACTIONS = frozenset({*CLICKS, "scroll", "left_click_drag"})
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
    elif action not in CLICKS or count != CLICKS[action][1]:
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
    elif action not in READ_ACTIONS:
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
