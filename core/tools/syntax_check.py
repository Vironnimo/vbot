"""In-process syntax checks for files just written by ``apply_patch``.

After a successful write or edit, a fast whole-file parse catches the corruption
class — mashed quotes, truncated content, broken brackets or indentation — at the
moment of the edit instead of much later when something else trips over it. The
check is syntax-only and dependency-free (stdlib parsers plus the already-present
PyYAML); it is **not** a linter or a type checker, and it never blocks the
write. Callers surface the returned message as a non-fatal
warning in the success envelope so the model can fix what it just broke.

Python is parsed with the Python 3 grammar. When its first error is syntax only
Python 2 has (a ``print`` or ``exec`` statement, backticks, ``<>``, ``0777``,
``10L``, ``ur''``, ``raise E, "message"``, tuple parameters), the file is taken
as Python 2 and not checked, since there is no Python 2 parser: without this, every
write to a valid GIMP Python-Fu script warned (Sessions, 2026-10).

Two entry points mirror the two tools:

- ``warning_for_written_file`` — Add replaces the whole file, so any parse
  error is attributable to this write; no baseline is needed.
- ``warning_for_edited_file`` — ``apply_patch`` is surgical, so the file is parsed both
  before and after and a pre-existing break is never blamed on the edit. The
  comparison is binary (parseable before / after), which sidesteps fragile
  error-message line-number diffing: if the file was already invalid it stays a
  warning, but worded so the model knows the edit did not necessarily cause it.

A warning for an error this write or edit caused is followed by the lines around
the error, numbered like ``read`` output, with a caret under the reported column:
without them, Agents read 30-45 lines to find the spot (Sessions, 2026-10).
"""

from __future__ import annotations

import json
import re
import tomllib
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath
from typing import override

from core.tools._change_preview import preview_window, render_preview_line
from core.tools.arguments import count_line_breaks, split_text_lines, text_line_start

# Lines shown above and below the line an error names.
_CONTEXT_LINES = 2

# Keep compiler advice about edited code out of the server's stderr. Limit
# the filter to our synthetic filename and install it once. A catch_warnings
# block around each compile would race other threads on default CPython.
_PYTHON_CHECK_FILE = "<vbot-syntax-check>"
warnings.filterwarnings(
    "ignore", category=SyntaxWarning, module=rf"\A{re.escape(_PYTHON_CHECK_FILE)}\Z"
)


@dataclass(frozen=True)
class _Problem:
    """A parse error: its one-line message and, where the parser names it, its place."""

    message: str
    line: int | None = None
    column: int | None = None


# Python 3's own messages for syntax only Python 2 has: print and exec
# statements, octal literals such as 0777, ur"" strings and tuple parameters.
_PYTHON2_MESSAGES = (
    "Missing parentheses in call to 'print'",
    "Missing parentheses in call to 'exec'",
    "leading zeros in decimal integer literals are not permitted",
    "'u' and 'r' prefixes are incompatible",
    "Function parameters cannot be parenthesized",
    "Lambda expression parameters cannot be parenthesized",
)
_LITERAL_ERRORS = frozenset(
    {
        "invalid decimal literal",
        "invalid hexadecimal literal",
        "invalid octal literal",
        "invalid binary literal",
    }
)
# A long literal such as 10L or 0xFFL.
_LONG_LITERAL = re.compile(r"\b(?:0[xX][0-9a-fA-F]+|0[oObB][0-7]+|\d+)[lL]\b")
# `x`, the repr shorthand: one pair of backticks, never a Markdown fence.
_BACKTICK_REPR = re.compile(r"(?<!`)`[^`\n]+`")
# A raise statement up to the comma of raise E, "message".
_RAISE_BEFORE_COMMA = re.compile(r"(?:^|[;:])\s*raise\s[^;]*$")


def _is_python2_syntax(error: SyntaxError) -> bool:
    """Whether a Python 3 parse error is syntax only Python 2 has.

    Python 3 names most of it in its messages; for the rest it reports a generic
    error, and the source at the error's column decides.
    """
    if error.msg.startswith(_PYTHON2_MESSAGES):
        return True
    if error.text is None or not error.offset:
        return False
    text, column = error.text, error.offset - 1
    # Python may append a suggestion to its message; the operator identifies Python 2.
    if text.startswith("<>", column):
        return True
    if error.msg == "invalid syntax":
        return _BACKTICK_REPR.match(text, column) is not None or (
            text.startswith(",", column) and _RAISE_BEFORE_COMMA.search(text, 0, column) is not None
        )
    if error.msg in _LITERAL_ERRORS:
        # The parser names the literal's last digit, just before the L.
        return any(match.start() <= column < match.end() for match in _LONG_LITERAL.finditer(text))
    return False


def _check_python(content: str) -> _Problem | None:
    # Compile without executing. Only the compiler catches e.g. a misplaced
    # return. Use the written bytes so coding cookies still apply.
    try:
        compile(content.encode("utf-8"), _PYTHON_CHECK_FILE, "exec", dont_inherit=True)
    except SyntaxError as error:
        if _is_python2_syntax(error):
            # A Python 2 file: there is no parser to check it with.
            return None
        location = f" (line {error.lineno}, column {error.offset})" if error.lineno else ""
        return _Problem(
            f"{type(error).__name__}: {error.msg}{location}", error.lineno, error.offset
        )
    return None


def _check_json(content: str) -> _Problem | None:
    def reject_constant(value: str) -> None:
        # The callback has no position. Locate the first such token outside
        # strings in the prefix the decoder already accepted.
        tokens = re.finditer(r'"(?:[^"\\]++|\\.)*+"|(NaN|-?Infinity)', content)
        position = next(token.start() for token in tokens if token[1] == value)
        raise json.JSONDecodeError(f"{value} is not a JSON number", content, position)

    try:
        json.loads(content, parse_constant=reject_constant, parse_int=str)
    except json.JSONDecodeError as error:
        line = count_line_breaks(content, end=error.pos) + 1
        column = error.pos - text_line_start(content, error.pos) + 1
        return _Problem(
            f"JSONDecodeError: {error.msg} (line {line}, column {column})", line, column
        )
    return None


def _check_yaml(content: str) -> _Problem | None:
    import yaml

    from core.utils.yaml_loader import YAML_PARSE_ERRORS

    class SyntaxLoader(yaml.SafeLoader):
        @override
        def compose_scalar_node(self, anchor: str | None) -> yaml.ScalarNode:
            node = super().compose_scalar_node(anchor)
            # Keep the calendar check for standard YAML dates. Never dispatch
            # to constructors registered for application-specific tags.
            if node.tag == "tag:yaml.org,2002:timestamp":
                self.construct_yaml_timestamp(node)
            return node

    # PyYAML's message already quotes the line and marks the column.
    try:
        for _ in yaml.compose_all(content, Loader=SyntaxLoader):
            pass
    except YAML_PARSE_ERRORS as error:
        return _Problem(f"YAMLError: {error}")
    return None


def _check_toml(content: str) -> _Problem | None:
    try:
        tomllib.loads(content)
    except tomllib.TOMLDecodeError as error:
        return _Problem(f"TOMLDecodeError: {error}", error.lineno, error.colno)
    return None


# Extension → whole-file syntax checker. Each returns None when the content
# parses, or the error with its line and column where available.
_CHECKERS_BY_SUFFIX: dict[str, Callable[[str], _Problem | None]] = {
    ".py": _check_python,
    ".json": _check_json,
    ".yaml": _check_yaml,
    ".yml": _check_yaml,
    ".toml": _check_toml,
}


def _checker_for(path: PurePath) -> Callable[[str], _Problem | None] | None:
    return _CHECKERS_BY_SUFFIX.get(path.suffix.lower())


def _with_excerpt(lead: str, problem: _Problem, content: str) -> str:
    """Return ``lead`` followed by the lines around the error and a caret under its column."""
    lines = split_text_lines(content)
    if problem.line is None or not lines or problem.line < 1:
        return lead
    # A parser names the line after the last one for an error at the very end.
    number = min(problem.line, len(lines))
    column = problem.column if number == problem.line else None
    shown = [lead]
    for current in range(
        max(1, number - _CONTEXT_LINES), min(len(lines), number + _CONTEXT_LINES) + 1
    ):
        text = lines[current - 1]
        focus = column if current == number else None
        rendered = render_preview_line(text, current, focus)
        shown.append(rendered)
        if focus is None or focus < 1:
            continue
        start, _ = preview_window(text, focus)
        gutter = rendered.index("|") + 2
        # Tabs stay tabs, so the caret lines up under the character it marks.
        before = "".join(
            "\t" if character == "\t" else " " for character in text[start : focus - 1]
        )
        shown.append(" " * gutter + before + "^")
    return "\n".join(shown)


def warning_for_written_file(path: PurePath, content: str) -> str | None:
    """Return a syntax warning for freshly written content, or None.

    The whole file is new, so any parse error belongs to this write. Files with
    no recognized extension are skipped (None). The warning's first line is the
    error; the lines around it follow.
    """
    checker = _checker_for(path)
    if checker is None:
        return None
    try:
        problem = checker(content)
    except (RecursionError, MemoryError) as error:
        return (
            "The change was applied, but the syntax check could not finish "
            f"({type(error).__name__})."
        )
    if problem is None:
        return None
    return _with_excerpt(
        f"Syntax check failed after this write: {problem.message}", problem, content
    )


def warning_for_edited_file(path: PurePath, before: str, after: str) -> str | None:
    """Return a syntax warning for an edit, never blaming pre-existing breakage.

    Returns None when the post-edit content parses (the edit kept or made the
    file valid) and when the file has no recognized extension. When the result is
    invalid, the message distinguishes an error this edit introduced, followed by
    the lines around it, from one the file already had.
    """
    checker = _checker_for(path)
    if checker is None:
        return None
    try:
        problem = checker(after)
        if problem is None:
            return None
        already_invalid = checker(before) is not None
    except (RecursionError, MemoryError) as error:
        return (
            "The change was applied, but the syntax check could not finish "
            f"({type(error).__name__})."
        )
    if not already_invalid:
        # The file parsed before this edit and does not now — the edit broke it.
        return _with_excerpt(
            f"Syntax check failed after this edit: {problem.message}", problem, after
        )
    # The file was already invalid before this edit; do not attribute it.
    return (
        "File was already syntactically invalid before this edit and still is "
        f"(this edit did not necessarily cause it): {problem.message}"
    )


__all__ = ["warning_for_edited_file", "warning_for_written_file"]
