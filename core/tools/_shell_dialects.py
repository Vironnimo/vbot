"""Shell Tool argument dialects and the env object.

Agents trained on other harnesses call the shell Tool with their own shapes:
Codex argv arrays and ``timeout_ms``, OpenAI ``local_shell`` action objects,
vBot's earlier ``mode``, Gemini ``directory``, Cursor ``is_background``, Hermes
and OpenClaw ``background``/``env``/``pty``. The normalizer maps every shape
whose intent is exact onto the advertised fields and fails, before anything
runs, when the call asks for an effect the Tool cannot provide. Requests for a
terminal, for input or for a yield time cannot be met either, since a command
gets no input and has no terminal; the command runs, and the result notes that
the field had no effect (``NO_EFFECT_FIELDS``, ``no_effect_notes``).
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from functools import cache, partial
from typing import Any

from core.tools._argument_repair import coerce_boolean, load_json_value
from core.tools._powershell import powershell_literal
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.model_names import BASH_TOOL_NAME, SHELL_MODEL_NAME
from core.tools.tools import (
    JsonObject,
    ToolDisplayPart,
)

from ._shell_definition import SHELL_TOOL_PARAMETERS

TIMEOUT_MS_PARAMETER: JsonObject = {"type": "number", "minimum": 0}
ENV_PARAMETER: JsonObject = {"type": "object"}
# The fields of the call that cannot have an effect, by the key the call used:
# ``terminal`` (a terminal asked for), ``input`` (input text), ``wait`` (a yield
# time). Set by the normalizer only; the result notes each one.
NO_EFFECT_FIELDS = "no_effect_fields"
_NO_EFFECT_KINDS = ("terminal", "input", "wait")
# Accepted and validated, never advertised: other harnesses' spellings.
SHELL_UNADVERTISED_PARAMETERS: JsonObject = {
    "timeout_ms": TIMEOUT_MS_PARAMETER,
    "timeout_seconds": {"type": "number", "minimum": 0},
    "env": ENV_PARAMETER,
    "mode": {"type": "string"},
    NO_EFFECT_FIELDS: {
        "type": "object",
        "additionalProperties": {"type": "string", "enum": list(_NO_EFFECT_KINDS)},
    },
}
# Values at or above this size that are whole thousands are milliseconds.
MILLISECOND_TIMEOUT_THRESHOLD = 10_000


_FIELD_ALIASES = SpellingAliases(
    {
        "command": ("cmd", "cmdline", "command_line", "script", "shell_command", "argv"),
        "commands": ("commands",),
        "workdir": ("cwd", "dir", "directory", "working_directory", "working_dir"),
        "detached": ("detach",),
        "timeout_seconds": ("timeout_secs", "timeout_sec", "timeout_s"),
        "timeout_ms": ("timeout_millis", "timeout_milliseconds"),
    }
)
_MODE_VALUES = {
    **dict.fromkeys(
        ("foreground", "fg", "front", "fore", "auto", "sync", "blocking", "wait"), "foreground"
    ),
    # These legacy mode spellings have always requested a managed command.
    # Only the separate boolean opts out of vBot's process lifetime.
    **dict.fromkeys(("background", "bg", "back", "async", "detach", "detached"), "background"),
}
_BACKGROUND_FLAGS = frozenset({"background", "isbackground"})
# Seconds or milliseconds before a running command returns; zero asks for background now.
_YIELD_FIELDS = frozenset({"yieldms", "yieldtimems", "yieldafter", "backgroundafterseconds"})
# A terminal for the command, and input text for it: commands have neither.
_TERMINAL_FIELDS = frozenset({"pty", "tty", "interactive"})
_INPUT_FIELDS = frozenset({"stdin", "input"})
_DESCRIPTION_FIELDS = frozenset({"explanation", "justification", "title", "label", "summary"})
# Requests vBot always satisfies or that only shape output: nothing to do.
_SATISFIED_FIELDS = frozenset(
    {"notifyoncomplete", "login", "maxoutputtokens", "dangerouslydisablesandbox"}
)
_ELEVATION_FIELDS = frozenset({"elevated", "withescalatedpermissions"})
_POWERSHELL_WRAPPER_OPTIONS = frozenset(
    {"-noprofile", "-nop", "-nologo", "-noninteractive", "-noni"}
)
_POWERSHELL_COMMAND_OPTIONS = frozenset({"-command", "-c"})
_NUL_COMMAND = "command contains a NUL character. Remove it from command."
# PowerShell reads numeric-looking bare words as numbers (0x10 becomes 16), so
# only words that start like a name, path, or flag stay unquoted.
_PWSH_BARE_ARGUMENT = re.compile(r"(?:[^\W\d]|[/\\]|\.{1,2}[/\\]|--?[^\W\d])[\w./\\:=+-]*")
_DURATION = re.compile(
    r"\s*(?P<number>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>ms|s|secs?|seconds?|m|mins?|minutes?)\s*",
    re.IGNORECASE | re.ASCII,
)
# By the first two letters of the unit.
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "se": 1, "m": 60, "mi": 60}


@cache
def _repair_contract() -> ToolContract:
    properties = SHELL_TOOL_PARAMETERS["properties"]
    schema = {
        **SHELL_TOOL_PARAMETERS,
        # Keep even an empty commands value until it has been checked against command.
        "properties": {
            **properties,
            **SHELL_UNADVERTISED_PARAMETERS,
            "commands": properties["command"],
        },
    }
    return compile_tool_contract(
        name=BASH_TOOL_NAME, input_schema=schema, require_closed_input=False
    )


# Nested dialect and env validators also run directly in tools that use the host shell.
argument_shell_name = ContextVar("argument_shell_name", default=SHELL_MODEL_NAME)


def normalize_shell_arguments(arguments: Any, *, windows: bool | None = None) -> Any:
    name = SHELL_MODEL_NAME if windows is None else ("powershell" if windows else "bash")
    with argument_shell_name.set(name):
        normalized = _normalize_shell_arguments(arguments, windows=windows)
        # A wrapper can split the lifetime request across both levels. Check
        # it before dropping notify_on_complete or folding mode into a flag.
        if isinstance(normalized, dict):
            _translate_foreign_fields(normalized)
        return normalized


def _normalize_shell_arguments(arguments: Any, *, windows: bool | None) -> Any:
    """Normalize one shell call, including the requested process lifetime.

    Fields that cannot have an effect are collected under ``NO_EFFECT_FIELDS``.
    """
    explicit_unit = False

    def timeout(value: Any) -> Any:
        nonlocal explicit_unit
        seconds = _duration(value)
        if isinstance(value, str) and not isinstance(seconds, str):
            explicit_unit = True
        return seconds

    normalized = normalize_call_arguments(
        _repair_contract(),
        arguments,
        field_aliases=_FIELD_ALIASES,
        field_normalizers={
            "command": partial(_command_text, windows=windows),
            "commands": _single_command,
            "mode": _mode_value,
            "timeout": timeout,
            "timeout_seconds": _duration,
            "env_keys": _without_placeholders,
        },
        empty_as_omitted=(
            "command",
            "workdir",
            "description",
            "mode",
            "run_in_background",
            "detached",
            "timeout",
            "timeout_ms",
            "timeout_seconds",
            "env",
            "env_keys",
        ),
    )
    if not isinstance(normalized, dict):
        return normalized
    # Only an unlabelled timeout can be the milliseconds dialect. Preserve
    # both fields when present so resolve_timeout still checks agreement.
    if explicit_unit and "timeout_seconds" not in normalized:
        normalized["timeout_seconds"] = normalized.pop("timeout")
    if "commands" in normalized:
        command = normalized.pop("commands")
        if "command" in normalized and normalized["command"] != command:
            raise ValueError(_not_run("command and commands are both given; send one."))
        if command not in (None, "", []):
            normalized["command"] = command
    wrapped = normalized.pop("action", None)
    if isinstance(wrapped, dict):
        # OpenAI local_shell: {"action": {"type": "exec", "command": [...], ...}}.
        inner = dict(wrapped)
        for key, value in wrapped.items():
            if spelling(key) == "type":
                if not isinstance(value, str) or value.strip().casefold() != "exec":
                    raise ValueError(
                        _not_run(
                            f'Unsupported action type {value!r}. To run a command, use "exec".'
                        )
                    )
                del inner[key]
        for key, value in _normalize_shell_arguments(inner, windows=windows).items():
            if key in normalized and normalized[key] != value:
                raise ValueError(_not_run(f"{key} is given twice with different values."))
            normalized[key] = value
    elif wrapped is not None:
        normalized["action"] = wrapped
    if isinstance(normalized.get("env_keys"), str):
        normalized["env_keys"] = [normalized["env_keys"]]
    return normalized


def _single_command(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    if len(value) > 1:
        raise ValueError(
            _not_run(
                "commands contains multiple items. Pass the full command line as a string in "
                "command. For a sequence of commands, put one per line in that string."
            )
        )
    return value[0] if value and isinstance(value[0], str) else value


def _duration(value: Any) -> Any:
    """Seconds from a duration with its unit, such as ``"120s"`` or ``"2 min"``."""
    match = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return value
    seconds = float(match["number"]) * _UNIT_SECONDS[match["unit"][:2].lower()]
    return int(seconds) if seconds.is_integer() else seconds


def _without_placeholders(value: Any) -> Any:
    """An env_keys list of nothing but placeholders asks for no credential.

    A placeholder beside a real name stays, so the call is refused.
    """
    items = value if isinstance(value, list) else [value]
    return [] if all(is_placeholder(item) for item in items) else value


def _command_text(value: Any, *, windows: bool | None = None) -> Any:
    """Return an argv array as one command line for the host shell."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return value
    if not value:
        return None
    if windows is None:
        windows = sys.platform == "win32"
    script = _host_shell_script(value, windows=windows)
    if script is not None:
        return script
    # Native argv cannot carry NUL. PowerShell can silently truncate the
    # command line there, dropping even the arguments that follow.
    if any("\0" in item for item in value):
        raise ValueError(_not_run(_NUL_COMMAND))
    if windows:
        return _powershell_command_line(value)
    return shlex.join(value)


def _host_shell_script(argv: list[str], *, windows: bool) -> str | None:
    """Unwrap a shell invocation only when its options match the host shell."""
    # Only an unqualified host-shell wrapper is representation. An explicit
    # path names a particular executable, even when its basename is pwsh/bash.
    if "/" in argv[0] or "\\" in argv[0]:
        return None
    if windows:
        if argv[0].casefold() not in {"pwsh", "pwsh.exe"}:
            return None
        for index, argument in enumerate(argv[1:], start=1):
            option = argument.casefold()
            if option in _POWERSHELL_COMMAND_OPTIONS:
                if index + 1 == len(argv):
                    raise ValueError(
                        _not_run(f"{argument} needs a script. Pass the script as command.")
                    )
                return argv[-1] if index + 2 == len(argv) else None
            if option not in _POWERSHELL_WRAPPER_OPTIONS:
                break
        return None
    if argv[0] != "bash":
        return None
    if argv[1:] in (["-c"], ["-lc"], ["-cl"], ["-l", "-c"], ["--login", "-c"]):
        raise ValueError(_not_run(f"{argv[-1]} needs a script. Pass the script as command."))
    if argv[1:-1] == ["-c"]:
        return argv[-1]
    return None


def _powershell_command_line(argv: list[str]) -> str:
    """Quote argv for PowerShell 7, which passes each quoted token as one argument."""
    tokens = [
        item
        if _PWSH_BARE_ARGUMENT.fullmatch(item)
        # A single-dash token with a dot becomes two PowerShell arguments:
        # -Dkey.name=value is parsed as -Dkey and .name=value.
        and not (item.startswith("-") and not item.startswith("--") and "." in item)
        else powershell_literal(item)
        for item in argv
    ]
    if tokens[0].startswith("'"):
        tokens.insert(0, "&")
    return " ".join(tokens)


def _mode_value(value: Any) -> Any:
    if isinstance(value, str):
        return _MODE_VALUES.get(spelling(value), value)
    return value


def _flag(key: str, value: Any) -> bool:
    flag = coerce_boolean(value)
    if flag is None:
        raise ValueError(_not_run(f"{key} must be true or false."))
    return flag


def _translate_foreign_fields(arguments: dict[str, Any]) -> None:
    detached = _flag("detached", arguments.get("detached", False))
    if detached and arguments.get("mode") == "foreground":
        raise ValueError(
            _not_run("Omit detached to wait or omit mode to start an independent process.")
        )
    # Each field that asks for the background (True) or the foreground, as sent.
    requests: list[tuple[str, bool]] = []
    no_effect: dict[str, str] = {}
    for key in list(arguments):
        word = spelling(key)
        if key == "run_in_background":
            requests.append((key, _flag(key, arguments[key])))
        elif key == "mode":
            requests.append((key, _mode_request(arguments.pop(key))))
        elif word in _BACKGROUND_FLAGS:
            requests.append((key, _flag(key, arguments.pop(key))))
        elif word in _YIELD_FIELDS:
            value = arguments.pop(key)
            if _number(value) == 0:
                requests.append((key, True))
            elif value not in (None, "", False):
                no_effect[key] = "wait"
        elif word in _TERMINAL_FIELDS:
            if _flag(key, arguments.pop(key)):
                no_effect[key] = "terminal"
        elif word in _INPUT_FIELDS:
            if arguments.pop(key) not in (None, "", False, [], {}):
                no_effect[key] = "input"
        elif word in _DESCRIPTION_FIELDS:
            text = arguments.pop(key)
            if isinstance(text, str) and text.strip() and not arguments.get("description"):
                arguments["description"] = text
        elif detached and word == "notifyoncomplete" and _flag(key, arguments[key]):
            raise ValueError(
                _not_run(f"Detached commands have no exit notification. Omit {key} or detached.")
            )
        elif word in _SATISFIED_FIELDS:
            del arguments[key]
        elif word in _ELEVATION_FIELDS or word == "sandboxpermissions":
            value = arguments.pop(key)
            if word == "sandboxpermissions":
                elevated = value not in (None, "", "use_default")
            else:
                elevated = _flag(key, value)
            if elevated:
                raise ValueError(
                    _not_run(
                        "it cannot raise permissions. Call again without "
                        f"{key}; if the command needs elevated rights, ask the user to run it."
                    )
                )
        elif word == "requireuserapproval":
            if _flag(key, arguments.pop(key)):
                raise ValueError(
                    _not_run(
                        "it cannot ask the user for approval. Ask the user in your reply "
                        "first, then call again without require_user_approval."
                    )
                )
        elif word == "user" and arguments.pop(key) not in (None, ""):
            raise ValueError(_not_run(f"commands run as the vBot user; call again without {key}."))

    if requests:
        arguments["run_in_background"] = _background_request(requests)
        if detached and arguments["run_in_background"]:
            raise ValueError(
                _not_run(
                    "Choose detached for an independent process or run_in_background "
                    "for one vBot manages."
                )
            )
    if no_effect:
        # Nested calls can already carry these notes. Leave a malformed value
        # intact so the Tool contract can refuse it before the command starts.
        existing = arguments.setdefault(NO_EFFECT_FIELDS, {})
        if isinstance(existing, dict):
            existing.update(no_effect)


def _mode_request(mode: Any) -> bool:
    """Whether ``mode`` asks for the background; any other value is refused."""
    if mode not in ("foreground", "background"):
        raise ValueError(
            _not_run(
                f"mode {mode!r} is not a mode. Pass run_in_background: true to run the command "
                "in the background, or omit both to wait for it."
            )
        )
    return bool(mode == "background")


def _background_request(requests: list[tuple[str, bool]]) -> bool:
    """The one answer of every field that asks for the background or the foreground.

    ``run_in_background`` is the reference when it was sent, else the first
    such field; a field that asks for the other is refused.
    """
    reference = next(
        (request for request in requests if request[0] == "run_in_background"), requests[0]
    )
    for key, background in requests:
        if background == reference[1]:
            continue
        wanted = "background" if background else "foreground"
        if reference[0] == "run_in_background":
            sent = json.dumps(reference[1])
            raise ValueError(
                _not_run(
                    f"run_in_background is {sent} but {key} asks for {wanted}; send one of them."
                )
            )
        first = "background" if reference[1] else "foreground"
        raise ValueError(
            _not_run(
                f"{reference[0]} asks for {first} but {key} asks for {wanted}; send one of them."
            )
        )
    return reference[1]


def _number(value: Any) -> float | None:
    """*value* as a number: a JSON number or a numeric text; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def no_effect_notes(fields: Mapping[str, str], *, terminal: bool, shell_name: str) -> list[str]:
    """The notes for the fields of a call that cannot have an effect, in call order.

    *fields* maps each key as the call sent it to its kind (``NO_EFFECT_FIELDS``);
    *terminal* tells whether the Agent can call the terminal Tool.
    """
    notes: list[str] = []
    for key, kind in fields.items():
        if kind == "terminal":
            note = f"{key} has no effect: commands run without a terminal and get no input."
            if terminal:
                note += " Run a program that needs a terminal or input with terminal."
        elif kind == "input":
            example = "'y' | program" if shell_name == "powershell" else "printf 'y\\n' | program"
            note = (
                f"{key} has no effect: commands get no input. Pipe the text into the program "
                f"inside the command instead, such as {example}."
            )
        else:
            note = (
                f"{key} has no effect: set how long the call waits with timeout, or return at "
                "once with run_in_background."
            )
        notes.append(note)
    return notes


def resolve_timeout(
    timeout: float | None,
    timeout_ms: float | None,
    *,
    timeout_seconds: float | None = None,
    tool_name: str = SHELL_MODEL_NAME,
) -> tuple[float | None, str | None]:
    """Return the timeout in seconds and a note when a value was read as milliseconds.

    Raises ``ToolContractError`` when the two values disagree.
    """
    if timeout_seconds is not None:
        if timeout is not None and timeout != timeout_seconds:
            raise ToolContractError(
                f"{tool_name} was not run: timeout and timeout_seconds disagree. Send one duration."
            )
        timeout = timeout_seconds
    if timeout_ms is not None:
        seconds = timeout_ms / 1000
        if timeout is not None and timeout != seconds:
            raise ToolContractError(
                f"{tool_name} was not run: timeout ({timeout:g} s) and timeout_ms "
                f"({timeout_ms:g} ms) disagree; send one of them."
            )
        return seconds, None
    if (
        timeout_seconds is None
        and timeout is not None
        and timeout >= MILLISECOND_TIMEOUT_THRESHOLD
        and timeout % 1000 == 0
    ):
        seconds = timeout / 1000
        return seconds, (
            f"timeout {timeout:g} was read as milliseconds ({seconds:g} s); timeout takes seconds."
        )
    return timeout, None


def _display_field(obj: JsonObject, field: str, depth: int = 0) -> JsonObject:
    """Keep only this field's spellings and wrappers when displaying a rejected call."""
    selected: JsonObject = {}
    for key, value in obj.items():
        word = spelling(key)
        if word in {"arguments", "request", "action"} and depth < 8:
            if word != "action" and isinstance(value, str):
                try:
                    value = load_json_value(value)
                except ValueError:
                    continue
            if isinstance(value, dict):
                selected[key] = _display_field(value, field, depth + 1)
        elif (
            word == field
            or (field == "command" and (word == "commands" or _FIELD_ALIASES.get(key) == field))
            or (field == "description" and word in _DESCRIPTION_FIELDS)
        ):
            selected[key] = value
    return selected


def shell_display_values(arguments: JsonObject) -> tuple[str | None, str | None]:
    """Read the command and description, preserving unambiguous values in a rejected call."""
    try:
        values = normalize_shell_arguments(arguments)
    except TypeError, ValueError:
        values = {}
        for field in ("command", "description"):
            try:
                values[field] = normalize_shell_arguments(_display_field(arguments, field)).get(
                    field
                )
            except ValueError:
                # A contradictory field has no single value to show. Raw call keeps both.
                continue
    command = values.get("command")
    description = values.get("description")
    return (
        command if isinstance(command, str) and command.strip() else None,
        description.strip() if isinstance(description, str) and description.strip() else None,
    )


def shell_display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    """Show the description, else the command, whatever dialect the call used.

    The command stays copyable either way: in its own value card, or as the
    detail of the description that stands in for it.
    """
    command, description = shell_display_values(arguments)
    if description:
        return (
            ToolDisplayPart(
                description,
                kind="description",
                quote=True,
                tooltip="always" if command else "truncated",
                copyable=command is not None,
                detail=command,
                detail_kind="command",
            ),
        )
    if command:
        return (ToolDisplayPart(command, kind="command", copyable=True),)
    return ()


def _not_run(problem: str) -> str:
    return f"{argument_shell_name.get()} was not run: {problem}"


def _call_error(problem: str) -> ToolContractError:
    return ToolContractError(_not_run(problem))
