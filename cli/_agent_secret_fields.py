"""Read Agent Secret fields from hidden prompts or explicit piped input."""

from __future__ import annotations

import getpass
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from cli._input import _read_stdin_utf8
from cli._output import json_requested


class _InputError(Exception):
    """A value could not be read; the message never contains one."""


@dataclass(frozen=True)
class _Field:
    name: str
    label: str
    concealed: bool = True
    optional: bool = False


def _kind_fields(kind: str, *, new: bool) -> list[_Field]:
    """The fields a value input fills, in the order of the prompts and stdin lines."""
    if kind != "login":
        return [_Field("value", "Value" if new else "New value")]
    if new:
        return [
            _Field("password", "Password"),
            _Field("totp", "TOTP seed", optional=True),
        ]
    return [
        _Field("password", "New password", optional=True),
        _Field("totp", "New TOTP seed", optional=True),
    ]


def _read_fields(
    fields: Sequence[_Field],
    *,
    subject: str,
    value_stdin: bool,
    multiline: bool,
    keep_empty: bool = False,
) -> dict[str, str]:
    """Read ``fields`` from hidden prompts in a terminal, else from piped stdin.

    An empty optional field is left out; with ``keep_empty`` an empty field of
    any kind is (an update keeps it). Raises :class:`_InputError`.
    """
    stdin = sys.stdin
    if stdin is not None and stdin.isatty():
        if json_requested():
            raise _InputError("Pipe the Secret input to this command with --value-stdin.")
        if multiline:
            raise _InputError(
                "A text Secret holds several lines, which a hidden prompt cannot take. Pipe "
                "the value into the same command and add --value-stdin."
            )
        return _prompted(fields, subject=subject, keep_empty=keep_empty)
    if not value_stdin:
        raise _InputError(
            "The value comes from a hidden prompt or from stdin, but stdin is not a terminal "
            "and --value-stdin was not given. Pipe the value into the same command with "
            "--value-stdin, or let the user run the command in their terminal."
        )
    if stdin is None:
        raise _InputError("--value-stdin was given, but this process has no stdin.")
    try:
        text = _read_stdin_utf8(preserve_newlines=multiline)
    except OSError, UnicodeError:
        raise _InputError("stdin is not readable UTF-8 text.") from None
    if multiline:
        if not text.strip():
            raise _InputError("stdin was empty.")
        return {fields[0].name: text}
    lines = [line.removesuffix("\r") for line in text.split("\n")] if text else []
    if len(lines) > len(fields):
        raise _InputError(f"stdin has {len(lines)} lines; {_line_layout(fields)}.")
    values: dict[str, str] = {}
    for field, line in zip(fields, lines, strict=False):
        if line:
            values[field.name] = line
    missing = [
        field.label.lower()
        for field in fields
        if field.name not in values and not field.optional and not keep_empty
    ]
    if missing:
        raise _InputError(f"stdin has no {' or '.join(missing)}.")
    return values


def _line_layout(fields: Sequence[_Field]) -> str:
    names = [field.name for field in fields]
    if names == ["value"]:
        return "a token is one line; for several lines use --kind text"
    if names == ["password", "totp"]:
        return (
            "a login takes the password on the first line and an optional TOTP seed on the second"
        )
    labels = ", ".join(field.label for field in fields)
    return f"it takes one line per field, in this order: {labels}"


def _prompted(fields: Sequence[_Field], *, subject: str, keep_empty: bool) -> dict[str, str]:
    values: dict[str, str] = {}
    for field in fields:
        if field.optional or keep_empty:
            hint = "; press Enter to keep it" if keep_empty else "; press Enter if there is none"
        else:
            hint = ""
        shown = "not shown" if field.concealed else "shown"
        prompt = f"{field.label} of {subject} ({shown}{hint}): "
        try:
            value = getpass.getpass(prompt) if field.concealed else input(prompt)
        except EOFError, OSError:
            raise _InputError(
                f"The {field.label.lower()} could not be read from the terminal."
            ) from None
        if value:
            values[field.name] = value
        elif not (field.optional or keep_empty):
            raise _InputError(f"No {field.label.lower()} was entered.")
    return values


def _default_field(names: Sequence[str]) -> str:
    if len(names) == 1:
        return names[0]
    fallback = names[0] if names else ""
    return next((name for name in ("password", "value") if name in names), fallback)
