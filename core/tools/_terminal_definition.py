"""Interactive Terminal Tool definition and action contracts."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from core.storage.temp_files import TEMPORARY_FILE_RETENTION
from core.tools._terminal_arguments import (
    TERMINAL_KEY_SUMMARY,
)
from core.tools.model_names import BASH_TOOL_NAME, model_tool_name
from core.tools.terminal_manager import (
    TERMINAL_DEFAULT_COLUMNS,
    TERMINAL_DEFAULT_ROWS,
    TERMINAL_FINISHED_TTL,
    TERMINAL_INPUT_KEY_SEQUENCES,
    TERMINAL_INPUT_MAX_CHARS,
    TERMINAL_START_WAIT_SECONDS,
    TERMINAL_STATUS_DEFAULT_LINES,
    TERMINAL_TEMPORARY_CATEGORY,
)
from core.tools.tools import (
    JsonObject,
)

if TYPE_CHECKING:
    pass


TERMINAL_TOOL_NAME = "terminal"
TERMINAL_ACTIONS = (
    "start",
    "list",
    "status",
    "wait",
    "input",
    "resize",
    "kill",
    "attach",
    "detach",
)
TERMINAL_WAIT_DEFAULT_SECONDS = 60
TERMINAL_WAIT_MAX_SECONDS = 600
# input waits this long for the reply to settle, as start does for the first screen.
TERMINAL_REPLY_SECONDS = TERMINAL_START_WAIT_SECONDS
# Case-insensitive, with ^ and $ at every line of the output.
_PATTERN_FLAGS = re.IGNORECASE | re.MULTILINE
TERMINAL_KEYS = tuple(TERMINAL_INPUT_KEY_SEQUENCES)
# Terminals named in errors, and the label length for each.
_LISTED_TERMINALS = 3
# A matched line longer than this is cut.
_MATCHED_LINE_CHARS = 500
# An argument an error names is cut to this many characters.
_ARGUMENT_CHARS = 80
_TERMINAL_LABEL_CHARS = 40
# A list row shows this much of the program's first line.
_PROGRAM_CHARS = 80
_FINISHED_MINUTES = int(TERMINAL_FINISHED_TTL.total_seconds() // 60)
_LOG_RETENTION_HOURS = int(
    TEMPORARY_FILE_RETENTION[TERMINAL_TEMPORARY_CATEGORY].total_seconds() // 3600
)
_SHELL_NAME = model_tool_name(BASH_TOOL_NAME)


def _terminal_description(*, shell: str | None, ssh: bool = False) -> str:
    """The description for one request: the shell Tool's name when offered."""
    sentences = [
        "Start and operate interactive programs on the selected computer, such as REPLs, TUIs and "
        "coding-agent CLIs."
    ]
    if shell:
        computer = "SSH host" if ssh else "server"
        sentences.append(
            f"On the {computer}, run all other commands, servers included, with {shell}."
        )
    sentences.append("Programs keep running across turns until they exit or are stopped.")
    sentences.append(
        "Screens group 1-based cells by color and attributes. r2 c4-6 means row 2, "
        "columns 4 through 6. Screen markers occupy no cells."
    )
    sentences.append(
        "In screens, ⟦ and ⟧ mark reverse-video text, such as a selection or a drawn cursor, "
        "and ⟪ and ⟫ mark faint suggestion text after the cursor, which Enter does not submit."
    )
    return " ".join(sentences)


TERMINAL_TOOL_DESCRIPTION = _terminal_description(shell=_SHELL_NAME)

TERMINAL_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(TERMINAL_ACTIONS),
            "description": (
                "start attaches a new program and returns its first screen. "
                "input sends text or keys and returns the screen. "
                "wait ends on exit, timeout, or matching output (without pattern, on a new idle "
                "screen). resize changes either or both dimensions and returns the screen. "
                "kill stops the program tree. attach claims an unattached terminal. "
                "detach releases it without stopping it."
            ),
        },
        "terminal_id": {
            "type": "string",
            "description": ("From start or list; required except for start and list."),
        },
        "computer_id": {
            "type": "string",
            "description": (
                "For start, a computer id or exact name. Omit for the selected computer. "
                "When alternatives are enabled, list shows them."
            ),
        },
        "command": {
            "type": "string",
            "description": (
                "Program to start, without shell expansion. Omit to start the user's default shell."
            ),
        },
        "args": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Arguments for command. Omit for none.",
        },
        "workdir": {
            "type": "string",
            "description": (
                "For start, directory on the selected computer. Omitted or relative paths use "
                "the server working directory or the Desktop user's home."
            ),
        },
        "text": {
            "type": "string",
            "maxLength": TERMINAL_INPUT_MAX_CHARS,
            "description": (
                'For input, text to type. Add key "enter" to submit. Each line break presses '
                "Enter. With bracketed paste, multiline text is pasted as one block and only "
                "a final line break presses Enter."
            ),
        },
        "key": {
            "type": "string",
            "description": (f"Named key for input, pressed after text: {TERMINAL_KEY_SUMMARY}."),
        },
        "data": {
            "type": "string",
            "maxLength": TERMINAL_INPUT_MAX_CHARS,
            "description": (
                "For input, exact characters including control sequences. Omit when text and key "
                "can express them."
            ),
        },
        # The bounds are checked, not advertised: refusals name them.
        "columns": {
            "type": "integer",
            "description": (
                f"For start, omit for {TERMINAL_DEFAULT_COLUMNS}. "
                "For resize, omit to keep the current width."
            ),
        },
        "rows": {
            "type": "integer",
            "description": (
                f"For start, omit for {TERMINAL_DEFAULT_ROWS}. "
                "For resize, omit to keep the current height."
            ),
        },
        "row": {
            "type": "integer",
            "minimum": 1,
            "description": "For status, first viewport row of a style page (default 1).",
        },
        "lines": {
            "type": "integer",
            "minimum": 1,
            "default": TERMINAL_STATUS_DEFAULT_LINES,
            "description": "For status, history lines above the screen.",
        },
        "pattern": {
            "type": "string",
            "description": (
                "For wait, case-insensitive Python regex. ^ and $ match line boundaries. "
                "Earlier output counts, excluding your last input's echo and anything before it. "
                "Omit to wait for exit or a new idle screen."
            ),
        },
        "timeout": {
            "type": "number",
            "minimum": 0,
            "default": TERMINAL_WAIT_DEFAULT_SECONDS,
            "description": (
                f"For wait, seconds up to {TERMINAL_WAIT_MAX_SECONDS} "
                f"(0 for {TERMINAL_WAIT_MAX_SECONDS}). Omit for {TERMINAL_WAIT_DEFAULT_SECONDS}. "
                "Timeout leaves the program running."
            ),
        },
    },
    "required": ["action"],
}
# Accepted and validated, never advertised: milliseconds from other harnesses,
# history paging the results address themselves, and the screen guard and wait
# baseline the terminal tracks itself.
TERMINAL_UNADVERTISED_PARAMETERS: JsonObject = {
    "timeout_ms": {"type": "number", "minimum": 0},
    "start_line": {"type": "integer", "minimum": 0},
    "expected_screen_revision": {"type": "integer", "minimum": 0},
    "after_revision": {"type": "integer", "minimum": 0},
    "group": {"type": "string"},
    "name": {"type": "string"},
}
