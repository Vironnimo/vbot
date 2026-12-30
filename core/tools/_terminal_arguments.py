"""Terminal Tool argument dialects.

Agents call the terminal Tool with habits from other harnesses: Codex
``write_stdin`` ``chars`` and ``yield_time_ms``, ``session_id`` for the terminal
id, ``enter: true``, key names such as ``"Ctrl+C"``, ``close`` for kill, text
ending in a line break to submit it, and every optional field filled with a
placeholder. The normalizer maps each shape whose intent is exact onto the
advertised fields and drops values that request nothing. A value that asks for
an effect the chosen action cannot provide fails before anything runs, with the
call that provides it. A background shell's id under another harness's field
(``shell_id``, ``KillShell``) reaches the handler as ``terminal_id``, which
refuses it with the ``background_tasks`` call that serves it.
"""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any

from core.tools._background_tasks_arguments import COMMAND_ID_PREFIX, SUBAGENT_ID_PREFIX
from core.tools.call_syntax import (
    PLACEHOLDER_WORDS,
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, compile_tool_contract
from core.tools.terminal_backend import command_words as command_words
from core.tools.terminal_manager import TERMINAL_INPUT_KEY_SEQUENCES

TERMINAL_KEY_SUMMARY = (
    "enter, escape, space, tab, shift_tab, backspace, insert, delete, home, end, page_up, "
    "page_down, up, down, left, right, f1-f12, ctrl_a-ctrl_z"
)
_ENTER = TERMINAL_INPUT_KEY_SEQUENCES["enter"]

_FIELD_ALIASES = SpellingAliases(
    {
        "terminal_id": ("session_id", "terminal", "term_id", "terminal_session_id", "id"),
        "command": ("cmd", "program", "executable"),
        "args": ("arguments",),
        "computer_id": ("computer", "machine", "host"),
        "workdir": ("cwd", "dir", "directory", "working_directory", "working_dir"),
        "text": ("input",),
        "key": ("keys",),
        "data": ("chars", "raw"),
        "enter": ("submit", "press_enter", "send_enter", "append_enter"),
        "columns": ("cols", "width"),
        "rows": ("height",),
        "lines": ("limit", "max_lines"),
        "timeout_ms": (
            "timeout_millis",
            "timeout_milliseconds",
            "yield_time_ms",
            "yield_ms",
            "wait_ms",
        ),
        "timeout": ("timeout_seconds", "timeout_secs", "timeout_sec", "timeout_s", "seconds"),
        "expected_screen_revision": ("screen_revision", "expected_revision"),
        "after_revision": ("attention_revision", "since_revision"),
        "pattern": ("regex", "regexp", "until", "wait_for", "expect", "expected", "match"),
    }
)
_SUBMIT = "submit"
# Interrupting what the program does and stopping the program are different
# calls; these names fit both (user decision D3).
_AMBIGUOUS_STOPS = frozenset({"cancel", "abort", "interrupt"})
_ACTION_VALUES = {
    **dict.fromkeys(("start", "launch", "spawn", "create", "new"), "start"),
    **dict.fromkeys(("list", "ls", "listterminals", "terminals"), "list"),
    **dict.fromkeys(("attach", "connect", "bind"), "attach"),
    **dict.fromkeys(("detach", "disconnect", "release", "unbind"), "detach"),
    **dict.fromkeys(
        (
            "status",
            "read",
            "readscreen",
            "screen",
            "view",
            "show",
            "get",
            "poll",
            "check",
            "inspect",
            "info",
            "peek",
            "snapshot",
            "capture",
            "output",
            "log",
            "logs",
            "history",
        ),
        "status",
    ),
    **dict.fromkeys(("wait", "await", "waitfor", "waitforoutput", "join", "block"), "wait"),
    **dict.fromkeys(
        (
            "input",
            "type",
            "write",
            "send",
            "sendinput",
            "sendtext",
            "sendkeys",
            "key",
            "keys",
            "press",
            "presskey",
            "paste",
            "stdin",
            "writestdin",
        ),
        "input",
    ),
    **dict.fromkeys(("submit", "sendline", "writeline"), _SUBMIT),
    **dict.fromkeys(("resize", "setsize", "size", "resizeterminal", "setterminalsize"), "resize"),
    **dict.fromkeys(
        (
            "kill",
            "stop",
            "close",
            "terminate",
            "end",
            "destroy",
            "killsession",
        ),
        "kill",
    ),
}
# Background-shell id fields and the stop action of other harnesses (Claude Code
# KillShell, Codex). They name a terminal only when they hold the id of a
# background command or Sub-Agent: the handler then refuses it with the
# background_tasks call that serves it. Any other value names nothing here.
_BACKGROUND_ID_FIELDS = frozenset({"processid", "procid", "bashid", "shellid", "taskid"})
_BACKGROUND_ID_PREFIXES = (COMMAND_ID_PREFIX, SUBAGENT_ID_PREFIX)
_KILL_SHELL = "killshell"

_KEY_ALIASES = {
    **{re.sub(r"[\s_+-]+", "", name): name for name in TERMINAL_INPUT_KEY_SEQUENCES},
    **dict.fromkeys(("return", "ret", "cr", "newline", "\r", "\n", "\r\n"), "enter"),
    **dict.fromkeys(("esc", "\x1b"), "escape"),
    **dict.fromkeys(("\t",), "tab"),
    **dict.fromkeys(("backtab", "stab"), "shift_tab"),
    "spacebar": "space",
    " ": "space",
    **dict.fromkeys(("bs", "bksp", "\x7f", "\x08"), "backspace"),
    **dict.fromkeys(("ins",), "insert"),
    **dict.fromkeys(("del",), "delete"),
    **dict.fromkeys(("pgup", "pageup", "prior"), "page_up"),
    **dict.fromkeys(("pgdn", "pgdown", "pagedown", "next"), "page_down"),
    **{
        f"{prefix}{direction}{suffix}": direction
        for direction in ("up", "down", "left", "right")
        for prefix, suffix in (("arrow", ""), ("", "arrow"), ("cursor", ""), ("key", ""))
    },
}
_CTRL_KEY = re.compile(r"(?:ctrl|control|ctl|strg|\^)([a-z])")
_EMACS_CTRL_KEY = re.compile(r"c-([a-z])", re.IGNORECASE)

# Fields that only shape what a result shows, how long it waits, or guard input:
# where the action has no use for them they request nothing.
_OBSERVATION_FIELDS = (
    "lines",
    "start_line",
    "after_revision",
    "timeout_ms",
    "timeout",
    "pattern",
    "expected_screen_revision",
)
# Labels and start settings that change nothing on an existing terminal.
_START_LABELS = ("name", "group", "workdir")
_ACCEPTED_FIELDS = {
    # Input given to start is not sent; the result says how to send it.
    "start": frozenset(
        {
            "terminal_id",
            "command",
            "computer_id",
            "args",
            "text",
            "data",
            "key",
            "workdir",
            "name",
            "group",
            "columns",
            "rows",
        }
    ),
    "list": frozenset(),
    "attach": frozenset({"terminal_id"}),
    "detach": frozenset({"terminal_id"}),
    "status": frozenset({"terminal_id", "lines", "start_line"}),
    "wait": frozenset({"terminal_id", "after_revision", "timeout_ms", "timeout", "pattern"}),
    # A timeout makes input wait for the reply, as wait does.
    "input": frozenset(
        {
            "terminal_id",
            "text",
            "data",
            "key",
            "expected_screen_revision",
            "timeout_ms",
            "timeout",
            "pattern",
        }
    ),
    "resize": frozenset({"terminal_id", "columns", "rows"}),
    "kill": frozenset({"terminal_id"}),
}
# Zero requests nothing for these fields; elsewhere zero is a real value.
_ZERO_PLACEHOLDERS = frozenset({"columns", "rows", "lines"})


@cache
def _repair_contract() -> ToolContract:
    # Imported lazily: terminal.py imports this module for its registration.
    from core.tools.terminal import (
        TERMINAL_TOOL_NAME,
        TERMINAL_TOOL_PARAMETERS,
        TERMINAL_UNADVERTISED_PARAMETERS,
    )

    schema = {
        **TERMINAL_TOOL_PARAMETERS,
        "properties": {
            **TERMINAL_TOOL_PARAMETERS["properties"],
            **TERMINAL_UNADVERTISED_PARAMETERS,
            "enter": {"type": "boolean"},
        },
    }
    return compile_tool_contract(
        name=TERMINAL_TOOL_NAME, input_schema=schema, require_closed_input=False
    )


def normalize_terminal_arguments(arguments: Any) -> Any:
    """Map one terminal call onto its action and the fields that action uses."""
    normalized = normalize_call_arguments(
        _repair_contract(),
        arguments,
        field_aliases=_FIELD_ALIASES,
        enum_fields=("action",),
        field_normalizers={
            "action": _action_value,
            "key": terminal_key_name,
            # Only a scalar empty string stands for no arguments. [""] is one argument.
            "args": lambda value: [] if value == "" else value,
        },
    )
    if not isinstance(normalized, dict):
        return normalized
    _read_background_ids(normalized)
    enter_flag = normalized.pop("enter", None)
    if enter_flag == "":
        enter_flag = None
    elif enter_flag is not None and not isinstance(enter_flag, bool):
        raise ValueError(_not_run("enter must be true or false."))
    # Ctrl+M sends exactly the same carriage return as the Enter key.
    if (
        enter_flag is False
        and TERMINAL_INPUT_KEY_SEQUENCES.get(normalized.get("key", "")) == _ENTER
    ):
        raise ValueError(
            _not_run(
                "key asks for Enter and enter is false. Omit key to type without "
                "submitting, or omit enter to press the key."
            )
        )
    if normalized.get("action") == _SUBMIT:
        if enter_flag is False:
            raise ValueError(
                _not_run(
                    "submit asks for Enter and enter is false. Use input to type without "
                    "submitting, or omit enter to submit."
                )
            )
        normalized["action"] = "input"
        enter_flag = True
    _drop_placeholders(normalized)
    if "action" not in normalized:
        _infer_action(normalized, enter_flag is True)
    action = normalized.get("action")
    if isinstance(action, str) and spelling(action) in _AMBIGUOUS_STOPS:
        raise ValueError(_not_run(_ambiguous_stop_problem(action, normalized)))
    if not isinstance(action, str) or action not in _ACCEPTED_FIELDS:
        return normalized
    if action == "start":
        if _placeholder_word(normalized.get("terminal_id")):
            normalized.pop("terminal_id", None)
        _normalize_start(normalized)
    elif action == "input":
        _normalize_input(normalized, enter_flag)
        for key in ("timeout_ms", "timeout"):
            # Zero selects input's ordinary reply wait (the pattern wait when supplied).
            if normalized.get(key) == 0:
                del normalized[key]
    elif enter_flag:
        raise ValueError(_not_run(f"{action} sends no input; press Enter with the input action."))
    accepted = _ACCEPTED_FIELDS[action]
    for key in list(normalized):
        if key == "action" or key in accepted:
            continue
        if (
            key in _OBSERVATION_FIELDS
            or key in _START_LABELS
            or (key == "terminal_id" and not _is_background_id(normalized[key]))
            or (action == "list" and key in {"command", "args"})
        ):
            del normalized[key]
            continue
        if key in {"text", "data", "key"}:
            raise ValueError(_not_run(_input_elsewhere_problem(action, normalized)))
        if key in {"command", "args"}:
            raise ValueError(_not_run(_command_elsewhere_problem(action)))
        if key in {"columns", "rows"}:
            size = {
                field: normalized[field] for field in ("columns", "rows") if field in normalized
            }
            raise ValueError(
                _not_run(
                    f"{action} does not change the size; nothing was done. To change it, call "
                    f"terminal {_call('resize', normalized, **size)}, then repeat the call "
                    "without columns and rows."
                )
            )
    return normalized


def terminal_key_name(value: Any) -> Any:
    """Return the named key a spelling such as "Ctrl+C", "^C", or "Return" means."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(_not_run('Send one named key as text, such as "enter" or "escape".'))
    if value in TERMINAL_INPUT_KEY_SEQUENCES:
        return value
    if value in _KEY_ALIASES:
        return _KEY_ALIASES[value]
    if len(value) == 1 and 1 <= ord(value) <= 26:
        return f"ctrl_{chr(ord(value) + 96)}"
    raw = value.strip()
    emacs = _EMACS_CTRL_KEY.fullmatch(raw)
    if emacs is not None:
        return f"ctrl_{emacs.group(1).lower()}"
    spelling = re.sub(r"[\s_+-]+", "", raw.casefold())
    if spelling in _KEY_ALIASES:
        return _KEY_ALIASES[spelling]
    control = _CTRL_KEY.fullmatch(spelling)
    if control is not None:
        return f"ctrl_{control.group(1)}"
    return value


def _action_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _ACTION_VALUES.get(re.sub(r"[\s_-]+", "", value.casefold()), value)


def _read_background_ids(arguments: dict[str, Any]) -> None:
    """Read another harness's background-shell id as terminal_id, and KillShell as kill,
    when the id is a background command's or Sub-Agent's."""
    for key in list(arguments):
        value = arguments[key]
        if spelling(key) not in _BACKGROUND_ID_FIELDS or not _is_background_id(value):
            continue
        current = arguments.get("terminal_id")
        if not is_placeholder(current) and current != value:
            raise ValueError(
                _not_run(
                    f"terminal_id is {json.dumps(current)} and {key} is {json.dumps(value)}; "
                    "send only the intended one."
                )
            )
        del arguments[key]
        arguments["terminal_id"] = value
    action = arguments.get("action")
    if (
        isinstance(action, str)
        and spelling(action) == _KILL_SHELL
        and _is_background_id(arguments.get("terminal_id"))
    ):
        arguments["action"] = "kill"


def _is_background_id(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith(_BACKGROUND_ID_PREFIXES)


def _infer_action(arguments: dict[str, Any], press_enter: bool) -> None:
    """Name the only action a call without one can mean."""
    if "terminal_id" not in arguments:
        if "command" in arguments:
            # Only start takes a command, so a call that names a program starts it.
            arguments["action"] = "start"
    elif (
        "command" not in arguments
        and "args" not in arguments
        and (press_enter or any(key in arguments for key in ("text", "data", "key")))
    ):
        # Input into a named terminal: start refuses a live terminal's id with
        # this input call, and no other action types.
        arguments["action"] = "input"
    elif "command" not in arguments and ("columns" in arguments or "rows" in arguments):
        # Only start, which takes no terminal_id of a live terminal, and resize take a size.
        arguments["action"] = "resize"
    elif "command" not in arguments and "args" not in arguments:
        arguments["action"] = (
            "wait"
            if any(
                key in arguments for key in ("pattern", "timeout", "timeout_ms", "after_revision")
            )
            else "status"
        )


def _placeholder_word(value: object) -> bool:
    return isinstance(value, str) and spelling(value) in PLACEHOLDER_WORDS


def _drop_placeholders(arguments: dict[str, Any]) -> None:
    for key in list(arguments):
        if key == "action":
            continue
        value = arguments[key]
        if (
            value is None
            # Only args accepts an empty list. A malformed target or guard must not
            # silently turn into the default target or an unguarded write.
            or (value == [] and key == "args")
            or (key in {"text", "data"} and value == "")
            or (
                key in {"command", "terminal_id", "computer_id", "workdir", "name", "group"}
                and isinstance(value, str)
                and not value.strip()
            )
            or (
                key in {"key", "columns", "rows", "lines", "start_line", "timeout", "timeout_ms"}
                and isinstance(value, str)
                and (not value.strip() or _placeholder_word(value))
            )
            or (key in _ZERO_PLACEHOLDERS and value == 0 and not isinstance(value, bool))
        ):
            del arguments[key]


def _normalize_start(arguments: dict[str, Any]) -> None:
    command = arguments.get("command")
    if (
        isinstance(command, list)
        and command
        and all(isinstance(word, str) for word in command)
        and command[0].strip()
    ):
        # A Codex-style argv array: the program, then its arguments.
        if "args" in arguments:
            raise ValueError(
                _not_run(
                    "command is an argument list and args is set too; send the program in "
                    "command and every argument in args."
                )
            )
        arguments["command"], arguments["args"] = command[0], command[1:]
        if not arguments["args"]:
            del arguments["args"]
    # start sends no input: text, data and keys stay for the handler, whose
    # result says how to send them once the program is ready.


def _normalize_input(arguments: dict[str, Any], enter_flag: bool | None) -> None:
    # The advertised schema drops empty containers in unadvertised fields.
    # Validate a structured guard before it can become an unguarded write.
    revision = arguments.get("expected_screen_revision")
    if isinstance(revision, (list, dict)):
        _repair_contract().validate_arguments(
            {"action": "input", "expected_screen_revision": revision}
        )
    if enter_flag:
        key = arguments.get("key")
        if "data" in arguments and "text" not in arguments and key is None:
            # data is exact; Enter is the carriage return the enter key sends.
            if not isinstance(arguments["data"], str):
                raise ValueError(
                    _not_run("data must be a string containing the exact characters to send.")
                )
            arguments["data"] = f"{arguments['data']}{_ENTER}"
            return
        if key not in (None, "enter"):
            raise ValueError(
                _not_run(
                    f'enter asks for Enter and key asks for "{key}"; one input call sends one '
                    "key. Send them in two input calls, or send both sequences as data."
                )
            )
        arguments["key"] = "enter"
    # A following navigation key does not prevent the text's final CR from submitting it.
    if (enter_flag is False or arguments.get("key") in (None, "enter")) and _submit_line_break(
        arguments
    ):
        if enter_flag is False:
            raise ValueError(
                _not_run(
                    "text ends in a line break but enter is false. Remove the final line break "
                    "to type without submitting, or omit enter to submit."
                )
            )
        # Text that ends in a line break is meant to be submitted: that break
        # is the Enter key, also after a pasted block. Every other line break
        # is an Enter of its own.
        arguments["key"] = "enter"


def _submit_line_break(arguments: dict[str, Any]) -> bool:
    """Drop the one line break that ends text; True when there was one."""
    text = arguments.get("text")
    if not isinstance(text, str):
        return False
    for line_break in ("\r\n", "\n", "\r"):
        if text.endswith(line_break):
            stripped = text[: -len(line_break)]
            break
    else:
        return False
    if stripped:
        arguments["text"] = stripped
    else:
        del arguments["text"]
    return True


def _input_elsewhere_problem(action: str, arguments: dict[str, Any]) -> str:
    fields = {key: arguments[key] for key in ("text", "data", "key") if key in arguments}
    return f"{action} sends no input; type with {_call('input', arguments, **fields)}."


def _command_elsewhere_problem(action: str) -> str:
    if action == "input":
        return (
            "input takes text, not command and args. Send the complete command line as text, "
            'with arguments quoted for the shell shown in this terminal, and key "enter".'
        )
    return f"command and args start a new program only with start; {action} leaves them unused."


def _ambiguous_stop_problem(action: str, arguments: dict[str, Any]) -> str:
    """Interrupting the program's work and stopping the program are two calls."""
    interrupt = _call("input", arguments, key="ctrl_c")
    stop = _call("kill", arguments)
    named = "" if "terminal_id" in arguments else " with the terminal's terminal_id"
    return (
        f'"{action}" can mean two things; nothing was done. To interrupt what the program is '
        f"doing, as Ctrl+C does, call terminal {interrupt}{named}, or press the key its screen "
        "names, such as escape. To stop the program and everything it started, call terminal "
        f"{stop}{named}."
    )


def _call(action: str, arguments: dict[str, Any], **fields: Any) -> str:
    call: dict[str, Any] = {"action": action}
    if "terminal_id" in arguments:
        call["terminal_id"] = arguments["terminal_id"]
    call.update(fields)
    return json.dumps(call, ensure_ascii=False)


def _not_run(problem: str) -> str:
    return f"terminal was not run: {problem}"


__all__ = [
    "TERMINAL_KEY_SUMMARY",
    "command_words",
    "normalize_terminal_arguments",
    "terminal_key_name",
]
