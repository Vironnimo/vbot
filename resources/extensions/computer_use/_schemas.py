"""Computer Use Tool schemas, descriptions and shared action vocabulary."""

from __future__ import annotations

from typing import Any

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
READ_ACTIONS = frozenset({"screenshot", "inspect", "zoom", "cursor_position", "wait"})
CLICKS = {
    "left_click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}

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
