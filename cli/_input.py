"""CLI text and secret input decoding shared by command dispatchers."""

from __future__ import annotations

import argparse
import codecs
import sys
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

# A restricted CLI invocation reviews all file operands discovered in a live Extension schema
# together and supplies the authorized file for each operand before the CLI opens it.
document_file_review: ContextVar[Callable[[dict[str, str]], dict[str, str]] | None] = ContextVar(
    "document_file_review", default=None
)


def _read_text_file(path: str, *, preserve_newlines: bool = False) -> str:
    """Read shell-authored content without leaking a BOM into the saved text."""

    raw = Path(path).read_bytes()
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise ValueError("UTF-32 content is unsupported; save the file as UTF-8 or UTF-16 with BOM")
    encoding = (
        "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    )
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        label = "UTF-16" if encoding == "utf-16" else "UTF-8"
        raise ValueError(
            f"Cannot decode the content file as {label}; save it as UTF-8 or UTF-16 with BOM"
        ) from None
    # Match text-mode universal newlines on every supported platform.
    return text if preserve_newlines else text.replace("\r\n", "\n").replace("\r", "\n")


def _prompt_content_from_args(args: argparse.Namespace) -> str:
    content = args.content
    if isinstance(content, str):
        return content
    content_file = args.content_file
    if not isinstance(content_file, str):
        raise ValueError("missing prompt content file")
    return _read_text_file(content_file)


def _optional_content_from_args(args: argparse.Namespace) -> str | None:
    content = getattr(args, "content", None)
    if isinstance(content, str):
        return content
    content_file = getattr(args, "content_file", None)
    if isinstance(content_file, str):
        return _read_text_file(content_file)
    return None


def stdin_is_terminal() -> bool:
    stdin = sys.stdin
    isatty = getattr(stdin, "isatty", None)
    return not getattr(stdin, "closed", False) and callable(isatty) and bool(isatty())


def _read_secret(prompt: str) -> str:
    """Read a secret from a hidden terminal prompt, or from stdin when it is piped.

    Never from the command line, where shell history and process lists keep it.
    """

    if stdin_is_terminal():
        from cli._output import json_requested

        if json_requested():
            raise ValueError("Pipe the secret on stdin when using --json.")
        import getpass

        try:
            return getpass.getpass(prompt)
        except EOFError:
            raise OSError("The prompt closed before a value was entered.") from None
    return _read_stdin_utf8()


def _read_stdin_utf8(*, preserve_newlines: bool = False) -> str:
    """Read UTF-8 stdin, preserving line endings when they belong to message content."""

    stdin = sys.stdin
    if stdin is None or getattr(stdin, "closed", False):
        raise OSError("Standard input is unavailable. Pipe the input into this command.")
    if stdin_is_terminal():
        from cli._output import json_requested

        if json_requested():
            raise ValueError("Pipe the input into this command when using --json.")
    buffer = getattr(stdin, "buffer", None)
    raw_value = stdin.read() if buffer is None else buffer.read()
    if not isinstance(raw_value, str | bytes):
        raise OSError("Standard input is unavailable. Pipe the input into this command.")
    text = raw_value.decode("utf-8") if isinstance(raw_value, bytes) else raw_value
    text = text.removeprefix("\ufeff")
    return text if preserve_newlines else text.rstrip("\r\n")
