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
import stat
import sys
from collections.abc import Container, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import cache, partial
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from core.permissions import PermissionBoundary
from core.projects import ProjectStore
from core.secrets.agent_secrets import (
    REFERENCE_PATTERN,
    SecretEnvironmentTargets,
    find_references,
    has_reference,
    unescape_references,
)
from core.tools._argument_repair import coerce_boolean, load_json_value
from core.tools._path_suggestions import similar_entries
from core.tools._powershell import (
    powershell_literal,
)
from core.tools._tool_context import _path_argument, _windows_name_problem
from core.tools._workdir import (
    ProjectWorkdirError,
    is_project_workdir,
    project_workdir,
    validate_project_workdir,
)
from core.tools.arguments import invalid_unicode_arguments, optional_number, optional_string
from core.tools.availability import bash_allowed_env_keys, normalize_env_keys
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.model_names import BASH_TOOL_NAME, SHELL_MODEL_NAME
from core.tools.scratch_areas import ScratchFolder
from core.tools.shell_environment import (
    inherited_value,
    scratch_environment,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplayPart,
)
from core.utils.file_status import stat_or_none
from core.utils.paths import model_path
from core.utils.surrogates import without_lone_surrogates

from ._shell_definition import (
    SHELL_DEFAULT_WAIT_SECONDS,
    SHELL_MAX_WAIT_SECONDS,
    SHELL_TOOL_PARAMETERS,
)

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
# A count, such as MAX_TOKENS=4096: these parts also name quantities.
_COUNTED_NAME_PARTS = frozenset({"TOKENS", "KEYS"})
_COUNT_MARKERS = frozenset({"MAX", "MIN", "COUNT", "LIMIT", "NUM"})
_COUNT = re.compile(r"\d{1,9}", re.ASCII)
_CREDENTIAL_NAME_PARTS = frozenset(
    {
        "KEY",
        "KEYS",
        "APIKEY",
        "TOKEN",
        "TOKENS",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWORDS",
        "PASSWD",
        "CREDENTIAL",
        "CREDENTIALS",
    }
)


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


def split_env_object(
    env: Mapping[str, Any] | None, granted: frozenset[str]
) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """Split env into literals, names requested from the environment and Secret references.

    A granted credential named with an empty value or a reference to itself
    becomes a credential request; a value that is exactly a Secret reference
    (``{{secret:DB.password}}``) becomes that Secret's value; any credential
    value written in the call is refused, so a secret never travels through
    Tool arguments into a process.
    """
    variables: dict[str, str] = {}
    requested_names: list[str] = []
    secret_references: dict[str, str] = {}
    granted_slots: dict[str, str] = {}
    for key in sorted(granted):
        granted_slots.setdefault(environment_name(key), key)
    for name, raw in (env or {}).items():
        if not isinstance(name, str) or not name or "=" in name or "\x00" in name:
            raise ValueError(_not_run(f"env has an invalid variable name: {name!r}."))
        if name.upper().startswith("VBOT_"):
            raise ValueError(_not_run(f"env cannot set {name}; vBot sets VBOT_ variables itself."))
        if isinstance(raw, bool):
            value = json.dumps(raw)
        elif isinstance(raw, (str, int, float)):
            value = str(raw)
        else:
            raise ValueError(_not_run(f"env value for {name} must be a string."))
        if "\x00" in value:
            raise ValueError(
                _not_run(
                    f"env value for {name} contains a NUL character, which an environment "
                    "variable cannot hold. Pass the value without NUL characters; for binary "
                    "data, write it to a file in the command and pass the file's path in env "
                    "instead."
                )
            )
        if REFERENCE_PATTERN.fullmatch(value.strip()):
            secret_references[name] = value.strip()
            continue
        if has_reference(value):
            raise ValueError(_secret_in_text_message(f"env value for {name}"))
        granted_name = name if name in granted else granted_slots.get(environment_name(name))
        if _references(value, name) or (value == "" and granted_name is not None):
            requested_names.append(granted_name or name)
            continue
        if granted_name is not None or _holds_credential(name, value):
            raise ValueError(_literal_credential_message(granted_name or name, granted))
        if environment_name(name) == "PATH" and _PATH_REFERENCE.search(environment_name(value)):
            raise ValueError(
                _not_run(
                    "env takes a literal PATH. To extend the existing PATH, set it inside command."
                )
            )
        variables[name] = unescape_references(value)
    return variables, requested_names, secret_references


def _secret_in_text_message(place: str) -> str:
    return _not_run(
        f"{place} contains a Secret reference, and vBot puts Secret values only into a "
        'command environment. Pass the Secret name in env_keys (env_keys: ["NAME"]) and use '
        "its variable in the command, or set an env variable to the reference alone "
        '(env: {"VARIABLE": "{{secret:NAME.field}}"}).'
    )


def environment_name(name: str) -> str:
    """Names identify the same environment slot regardless of case only on Windows."""
    return name.upper() if sys.platform == "win32" else name


_PATH_REFERENCE = re.compile(
    r"(?:^|[:;])(?:\$PATH|\$\{PATH\}|\$(?i:env):PATH|\$\{(?i:env):PATH\}|%PATH%)(?=$|[:;/\\])"
)


def _references(value: str, name: str) -> bool:
    forms = {f"${name}", f"${{{name}}}", f"$env:{name}", f"${{env:{name}}}", f"%{name}%"}
    return environment_name(value.strip()) in {environment_name(form) for form in forms}


def _holds_credential(name: str, value: str) -> bool:
    """Whether env names a credential; ``MAX_TOKENS`` with a plain number is a setting."""
    words = set(re.split(r"[_\-.]+", name.upper()))
    parts = _CREDENTIAL_NAME_PARTS & words
    return bool(parts) and not (
        parts <= _COUNTED_NAME_PARTS and words & _COUNT_MARKERS and _COUNT.fullmatch(value)
    )


def _literal_credential_message(name: str, granted: frozenset[str]) -> str:
    message = (
        f"env sets {name} to a value written in the call, and vBot does not pass credential "
        "values written in Tool calls."
    )
    if name in granted:
        return _not_run(
            f'{message} {name} is a granted credential: pass env_keys: ["{name}"] and leave '
            "it out of env."
        )
    available = (
        f"Granted credentials for env_keys: {', '.join(sorted(granted))}."
        if granted
        else "No credentials are granted to this Agent; ask the user if the command needs one."
    )
    return _not_run(
        f"{message} {available} If {name} is not a secret, set it inside the command instead."
    )


def unknown_env_keys_message(names: list[str], granted: frozenset[str]) -> str:
    """Name the env_keys that are neither granted nor set in the command environment."""
    listed = ", ".join(names)
    subject = f"env_keys names {listed}, which {'is' if len(names) == 1 else 'are'}"
    if granted:
        return _not_run(
            f"{subject} not granted to this Agent. Granted credentials: "
            f"{', '.join(sorted(granted))}. Call again with only those names, or omit env_keys."
        )
    return _not_run(
        f"{subject} not granted to this Agent, and no credentials are granted. Omit env_keys; "
        "if the command needs a credential, ask the user to grant it."
    )


def inherited_env_keys_note(names: list[str]) -> str:
    listed = ", ".join(names)
    verb = "is" if len(names) == 1 else "are"
    return (
        f"{listed} {verb} not a granted credential, so the command sees the value it "
        "inherits; env_keys is only for granted credentials."
    )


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


@dataclass(frozen=True)
class _ShellCall:
    command: str
    description: str | None
    workdir: Path | PurePosixPath
    # How long the call waits; *timeout_given* when the Agent chose it.
    wait_seconds: float
    timeout_given: bool
    background: bool
    detached: bool
    variables: dict[str, str]
    credential_names: tuple[str, ...]
    notes: tuple[str, ...]
    # Agent Secrets: names from env_keys, and env variables set to a reference.
    secret_keys: tuple[str, ...] = ()
    secret_variables: tuple[tuple[str, str], ...] = ()
    inherited_variables: tuple[str, ...] = ()

    @property
    def local_workdir(self) -> Path:
        if not isinstance(self.workdir, Path):
            raise ValueError("This command runs on the SSH host.")
        return self.workdir

    def with_scratch(self, scratch: ScratchFolder, opaque_names: set[str]) -> _ShellCall:
        reserved = scratch_environment(scratch)
        for name in sorted(opaque_names):
            if environment_name(name) in reserved:
                raise _call_error(
                    f"the Session's Scratch folder sets {name}. "
                    "Use a different variable name for the credential or Secret."
                )
        overrides = {
            name: reserved[key]
            for name, value in self.variables.items()
            if (key := environment_name(name)) in reserved and value != reserved[key]
        }
        if not overrides:
            return self
        note = f"The Session's Scratch folder overrides env for {', '.join(overrides)}."
        return replace(self, variables=self.variables | overrides, notes=(*self.notes, note))


def _call_error(problem: str) -> ToolContractError:
    return ToolContractError(_not_run(problem))


def _check_env_sources(
    variables: Mapping[str, str],
    environment_keys: list[str],
    references: Mapping[str, str],
    secret_keys: list[str],
    targets: SecretEnvironmentTargets,
) -> None:
    """Overlapping assignments must identify the same source without reading Secret values."""
    seen: dict[str, tuple[str, str]] = {}

    def claim(name: str, kind: str, label: str) -> None:
        key = environment_name(name)
        source = (kind, label)
        if seen.setdefault(key, source) != source:
            raise _call_error(
                f"more than one source sets {name}. Choose one source for this variable "
                "in env and env_keys."
            )

    for name, literal in variables.items():
        claim(name, "literal", literal)
    for name in environment_keys:
        claim(name, "environment", name)
    for name, reference in references.items():
        ref = find_references(reference)[0]
        fields = targets.get(ref.name, {})
        label = next(
            (labels[0] for labels in fields.values() if ref.text_name in labels), ref.text_name
        )
        claim(name, "secret", label)
    for key in secret_keys:
        for name, labels in targets[key.upper()].items():
            claim(name, "secret", labels[0])


def _parse_call(
    context: ToolContext,
    arguments: JsonObject,
    projects: ProjectStore | None,
    *,
    terminal_available: bool,
    secret_targets: SecretEnvironmentTargets,
    withheld: Container[str] = frozenset(),
) -> _ShellCall:
    """*secret_targets* maps each accepted Agent Secret name to its environment slots;
    *withheld* are the credentials a confined command does not inherit."""
    if without_lone_surrogates(arguments) is not arguments:
        raise ToolContractError(invalid_unicode_arguments(context.model_tool_name(BASH_TOOL_NAME)))
    notes: list[str] = []
    command = arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        raise _call_error("command is required; pass the command line to run as a string.")
    # SSH and Bash reject NUL in the script. Local PowerShell receives
    # source on stdin and can use NUL inside its own strings.
    if "\0" in command and (context.ssh_directory is not None or sys.platform != "win32"):
        raise _call_error(_NUL_COMMAND)
    if has_reference(command):
        # Command lines reach process listings and shell history.
        raise ToolContractError(_secret_in_text_message("command"))
    # An escaped reference ({{!secret:NAME}}) runs as the reference text itself.
    command = unescape_references(command)
    description = optional_string(arguments.get("description"), field_name="description")
    background = arguments.get("run_in_background") is True
    detached = arguments.get("detached") is True
    if detached and context.ssh_directory is not None:
        raise _call_error(
            "vBot cannot detach a command on an SSH host. Use the remote host's service manager "
            "for an independent process."
        )
    timeout, note = resolve_timeout(
        optional_number(arguments.get("timeout"), field_name="timeout"),
        optional_number(arguments.get("timeout_ms"), field_name="timeout_ms"),
        tool_name=context.model_tool_name(BASH_TOOL_NAME),
        timeout_seconds=optional_number(
            arguments.get("timeout_seconds"), field_name="timeout_seconds"
        ),
    )
    if timeout is not None and timeout < 0:
        raise _call_error("timeout must be 0 or more seconds.")
    wait_seconds, timeout_given = SHELL_DEFAULT_WAIT_SECONDS, False
    # A call in the background does not wait: its timeout has nothing to bound.
    if timeout is not None and not background and not detached:
        if note is not None:
            notes.append(f"{note} Set timeout to {SHELL_MAX_WAIT_SECONDS:g} for the maximum wait.")
        if timeout == 0:
            notes.append(
                f"timeout 0 was read as omitted, so the call waits up to "
                f"{SHELL_DEFAULT_WAIT_SECONDS:g} seconds."
            )
        elif timeout > SHELL_MAX_WAIT_SECONDS:
            notes.append(
                f"timeout {timeout:g} is more than {SHELL_MAX_WAIT_SECONDS:g} seconds, the "
                f"longest a call waits, so it was read as {SHELL_MAX_WAIT_SECONDS:g}."
            )
            wait_seconds, timeout_given = SHELL_MAX_WAIT_SECONDS, True
        else:
            wait_seconds, timeout_given = timeout, True
    no_effect = arguments.get(NO_EFFECT_FIELDS)
    if isinstance(no_effect, dict):
        notes.extend(
            no_effect_notes(
                no_effect,
                terminal=terminal_available,
                shell_name=context.model_tool_name(BASH_TOOL_NAME),
            )
        )

    # The path owners interpret quoting and padding. Stripping the string
    # first can select a different local or remote directory.
    raw = arguments.get("workdir")
    workdir: Path | PurePosixPath
    if context.ssh_directory is None:
        workdir = _workdir(context, raw, projects)
        context.record_worked_paths(workdir)
    else:
        if raw and is_project_workdir(raw):
            raise _call_error("pass a directory on the selected SSH host as workdir.")
        if raw and context.ssh_directory.platform == "windows":
            raw = str(_path_argument(raw, windows=True))
        try:
            workdir = PurePosixPath(context.ssh_directory.resolve_workdir(raw or "."))
        except OSError as error:
            from core.tools._shell_start_errors import _ssh_preparation_failure

            raise _ssh_preparation_failure(
                context.ssh_directory, error, resolving_home=True
            ) from error
        except ValueError as error:
            raise _call_error(str(error)) from error
        if raw and context.ssh_directory.platform == "windows":
            native = context.ssh_directory.native_path(workdir.as_posix())
            problem = _windows_name_problem(native, PureWindowsPath(native), "write")
            if problem is not None:
                raise _call_error(f'cannot use path "{raw}": {problem}.')
        context.record_worked_paths(workdir)

    granted = frozenset(bash_allowed_env_keys(context.tool_settings)) | frozenset(
        context.skill_env_keys
    )
    env = arguments.get("env")
    if env is not None and not isinstance(env, dict):
        raise _call_error("env must be an object of variable names and values.")
    try:
        variables, env_names, secret_references = split_env_object(env, granted)
    except ValueError as error:
        raise ToolContractError(str(error)) from error
    raw_keys = arguments.get("env_keys")
    try:
        requested = normalize_env_keys(raw_keys, field_name="env_keys") if raw_keys else []
    except ValueError as error:
        raise _call_error(f"env_keys is invalid: {error}") from error
    # A granted credential keeps its name; Secret names never collide with one.
    secret_keys = [
        name for name in requested if name not in granted and name.upper() in secret_targets
    ]
    credential_names = [name for name in requested if name not in secret_keys]
    # Multiple spellings of a granted Windows variable resolve the same credential.
    # Keep the first requested spelling and resolve it only once, even during a reload.
    granted_requests: dict[str, str] = {}
    inherited_requests: list[str] = []
    for name in (*credential_names, *env_names):
        if name in granted:
            granted_requests.setdefault(environment_name(name), name)
        else:
            inherited_requests.append(name)
    _check_env_sources(
        variables,
        [*granted_requests.values(), *inherited_requests],
        secret_references,
        secret_keys,
        secret_targets,
    )
    ungranted = [name for name in credential_names if name not in granted]
    if ungranted:
        unknown = [name for name in ungranted if name in withheld or inherited_value(name) is None]
        if unknown:
            raise ToolContractError(unknown_env_keys_message(unknown, granted))
        notes.append(inherited_env_keys_note(ungranted))
    inherited_variables = tuple(name for name in env_names if name not in granted)
    for name in inherited_variables:
        notes.append(f"env uses the command's inherited value for {name}.")
    return _ShellCall(
        command=command,
        description=description.strip() if description and description.strip() else None,
        workdir=workdir,
        wait_seconds=wait_seconds,
        timeout_given=timeout_given,
        background=background,
        detached=detached,
        variables=variables,
        credential_names=tuple(granted_requests.values()),
        notes=tuple(notes),
        secret_keys=tuple(secret_keys),
        secret_variables=tuple(secret_references.items()),
        inherited_variables=inherited_variables,
    )


def _workdir(context: ToolContext, raw: str | None, projects: ProjectStore | None) -> Path:
    if not raw:
        workdir = context.path_target(context.effective_cwd, access="start_dir")
    elif is_project_workdir(raw):
        # Not advertised; the Projects block names each Project's directory path.
        try:
            return project_workdir(
                projects, raw, permissions=context.permissions, prepare_only=True
            )
        except ProjectWorkdirError as error:
            raise _call_error(str(error)) from error
    else:
        # A command can mutate this directory. Use the same literal path
        # grammar as a write, then authorize the command with start_dir.
        workdir = context.path_target(raw, access="write")
    return workdir


def validate_workdir(context: ToolContext, arguments: JsonObject, workdir: Path) -> None:
    raw = arguments.get("workdir")
    if raw and is_project_workdir(raw):
        try:
            validate_project_workdir(raw, workdir)
        except ProjectWorkdirError as error:
            raise _call_error(str(error)) from error
        return
    problem = _workdir_problem(
        workdir, given=bool(raw), cwd=context.effective_cwd, permissions=context.permissions
    )
    if problem:
        raise ToolContractError(f"{context.model_tool_name(BASH_TOOL_NAME)} was not run: {problem}")


def _workdir_problem(
    workdir: Path, *, given: bool, cwd: Path, permissions: PermissionBoundary
) -> str | None:
    """Explain a confirmed invalid workdir. Launch owns access and I/O failures."""
    try:
        status = stat_or_none(workdir)
    except OSError:
        return None
    if status is not None and stat.S_ISDIR(status.st_mode):
        return None
    if not given:
        return (
            f"the working directory {model_path(workdir)} is not an existing directory. Pass an "
            "existing directory as workdir."
        )
    fallback = f"omit workdir to use the working directory {model_path(cwd)}."
    if status is not None:
        return (
            f"workdir {model_path(workdir)} is a file, not a directory. Pass the directory it "
            f"is in, or {fallback}"
        )
    message = f"workdir {model_path(workdir)} is not an existing directory."
    nearby = similar_entries(workdir, permissions=permissions, kind="dirs")
    if nearby:
        message += f" Similar directories: {', '.join(model_path(path) for path in nearby)}."
    return f"{message} Pass an existing directory, or {fallback}"
