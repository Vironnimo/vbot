"""Bounded line matching for read, shared by files and extracted document text."""

from __future__ import annotations

import io
import json
import re
import time
from collections import deque
from collections.abc import Buffer, Iterable, Iterator
from typing import IO, TYPE_CHECKING, override

from core.tools._read_text import (
    _INVALID_UTF8,
    _TEXT_STREAM_CHUNK_CHARACTERS,
    _UTF8_ERRORS,
    DEFAULT_LINE_LIMIT,
    MAX_FILE_BYTES,
    ReadPage,
    _line_gutter,
    _LogDecoding,
    _split_stream_fragments,
    _truncate_utf8,
    _Utf8Notes,
    plain_line_end,
    read_position,
)
from core.tools._ssh_files import FileTarget
from core.tools.arguments import optional_int
from core.tools.tools import JsonObject

if TYPE_CHECKING:
    from regex import Pattern

# Limits on raw input and decoded characters also cover encodings that consume
# many bytes per character or expand their input, and decoder diagnostic ranges.
_INPUT_LIMIT = 16 * 1024 * 1024
_LINE_LIMIT = 256 * 1024
_PATTERN_LIMIT = 1024
_CONTEXT_LIMIT = 256
_SEARCH_SECONDS = 3.0
_MATCH_SECONDS = 0.1
_MATCH_LINE_CHARACTERS = 2000


class _SearchLimitError(Exception):
    """The next complete line could not be searched within this call's budget."""


class _SearchInput(io.RawIOBase):
    """Limit bytes before decoding, even when the decoder emits no text."""

    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.remaining = _INPUT_LIMIT
        self.deadline = time.monotonic() + _SEARCH_SECONDS

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Buffer) -> int:
        if time.monotonic() >= self.deadline:
            raise _SearchLimitError("the search reached its time limit")
        view = memoryview(buffer).cast("B")
        data = self.raw.read(min(len(view), self.remaining or 1))
        if len(data) > self.remaining:
            raise _SearchLimitError("the file exceeds the search input limit")
        self.remaining -= len(data)
        view[: len(data)] = data
        return len(data)


def render_matching_path(
    resolved: FileTarget, arguments: JsonObject, label: str, *, command_log: bool = False
) -> ReadPage:
    encoding = arguments.get("encoding")
    log = _LogDecoding() if command_log and encoding is None else None
    with resolved.open("rb") as raw, io.BufferedReader(_SearchInput(raw)) as limited:
        source = io.BufferedReader(log.decode(limited)) if log else limited
        errors = _UTF8_ERRORS if not log and encoding in (None, "utf-8", "utf-8-sig") else "replace"
        with io.TextIOWrapper(
            source, encoding=encoding or "utf-8", errors=errors, newline=""
        ) as stream:
            chunks = iter(lambda: stream.read(_TEXT_STREAM_CHUNK_CHARACTERS), "")
            return _render_matches(
                _complete_lines(chunks, strip_bom=True), arguments, label, log=log
            )


def render_matching_text(text: str, arguments: JsonObject, label: str, *, prefix: str) -> ReadPage:
    chunks = (
        text[start : start + _TEXT_STREAM_CHUNK_CHARACTERS]
        for start in range(0, len(text), _TEXT_STREAM_CHUNK_CHARACTERS)
    )
    return _render_matches(
        _complete_lines(chunks, strip_bom=False), arguments, label, prefix=prefix
    )


def _complete_lines(chunks: Iterable[str], *, strip_bom: bool) -> Iterator[str]:
    """Yield whole decoded lines without passing a truncated prefix to the regex."""
    parts: list[str] = []
    length = 0
    consumed = 0
    held_cr = ""
    for chunk in chunks:
        if strip_bom:
            chunk = chunk.removeprefix("\ufeff")
            strip_bom = False
        available = _INPUT_LIMIT - consumed
        fragments, held_cr = _split_stream_fragments(held_cr + chunk[:available])
        for fragment, ends_line in fragments:
            body = plain_line_end(fragment).removesuffix("\n") if ends_line else fragment
            length += len(body)
            if length > _LINE_LIMIT:
                raise _SearchLimitError("the line exceeds the search length limit")
            parts.append(body)
            if ends_line:
                yield "".join(parts)
                parts.clear()
                length = 0
        if len(chunk) > available:
            raise _SearchLimitError("the text exceeds the search input limit")
        consumed += len(chunk)
    if parts or held_cr:
        yield "".join(parts)


def _compile(pattern: str, ignore_case: bool) -> tuple[Pattern[str], str]:
    # Validate with the Tool's Python syntax before using the timeout-capable
    # engine, which would accept additional syntax that used to match literally.
    import regex

    if len(pattern) > _PATTERN_LIMIT:
        raise ValueError(f"pattern exceeds {_PATTERN_LIMIT} characters. Use a shorter pattern.")
    note = ""
    try:
        try:
            re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error:
            pattern = re.escape(pattern)
            note = " (as plain text: it is not a valid regex)"
        flags = regex.VERSION0 | regex.IGNORECASE if ignore_case else regex.VERSION0
        return regex.compile(pattern, flags), note
    except (regex.error, OverflowError, RecursionError) as error:
        raise ValueError("This pattern cannot be searched. Use a simpler pattern.") from error


def _render_matches(
    lines: Iterable[str],
    arguments: JsonObject,
    label: str,
    *,
    prefix: str = "",
    log: _LogDecoding | None = None,
) -> ReadPage:
    """Show numbered matching lines with their filter, context and decoding notes."""
    pattern = arguments["pattern"]
    compiled, note = _compile(pattern, arguments.get("ignore_case") is True)
    context = optional_int(arguments.get("context"), field_name="context", minimum=0) or 0
    if context > _CONTEXT_LIMIT:
        raise ValueError(f"context exceeds {_CONTEXT_LIMIT} lines. Use a smaller context.")
    position = read_position(arguments)
    if position.line < 0:
        raise ValueError(
            "offset counts back from the end, which pattern cannot use; omit offset or "
            "give the line to start searching at"
        )
    max_lines = (
        optional_int(arguments.get("limit"), field_name="limit", minimum=1) or DEFAULT_LINE_LIMIT
    )

    shown: list[str] = []
    notes = _Utf8Notes()
    shown_numbers: list[int] = []
    shown_bytes = 0
    last_shown = 0
    resume_at: int | None = None
    matches = 0
    before: deque[tuple[int, str]] = deque(maxlen=context)
    after = 0

    def show(number: int, text: str) -> None:
        nonlocal last_shown, resume_at, shown_bytes
        if resume_at is not None:
            return
        character = position.character if number == position.line else 1
        text = text[character - 1 :]
        if len(text) > _MATCH_LINE_CHARACTERS:
            continuation = f"{number}:{character + _MATCH_LINE_CHARACTERS}"
            text = (
                f"{text[:_MATCH_LINE_CHARACTERS]} [line continues; read "
                f'offset="{continuation}" for the rest]'
            )
        invalid_at = text.find(_INVALID_UTF8)
        text = text.replace(_INVALID_UTF8, "\ufffd")
        rendered = f"{_line_gutter(number, character)}{text}\n"
        if last_shown and number > last_shown + 1:
            rendered = "--\n" + rendered
        size = len(rendered.encode("utf-8"))
        if len(shown_numbers) >= max_lines or shown_bytes + size > MAX_FILE_BYTES:
            resume_at = number
            return
        if invalid_at >= 0:
            notes.record(number, character + invalid_at)
        shown.append(rendered)
        shown_numbers.append(number)
        shown_bytes += size
        last_shown = number

    context_start = position.line - context
    deadline = time.monotonic() + _SEARCH_SECONDS
    unsearched_line = 1
    incomplete = ""
    try:
        for number, text in enumerate(lines, start=1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SearchLimitError("the search reached its time limit")
            if number < context_start:
                unsearched_line = number + 1
                continue
            try:
                matched = compiled.search(
                    text.replace(_INVALID_UTF8, "\ufffd"), timeout=min(_MATCH_SECONDS, remaining)
                )
            except TimeoutError:
                raise _SearchLimitError("the pattern reached its time limit") from None
            unsearched_line = number + 1
            if number < position.line:
                # A previous page can end in a match's trailing context. Recover the
                # remaining window without counting the match or showing earlier lines.
                if matched:
                    after = number + context - position.line + 1
                continue
            if matched:
                matches += 1
                if resume_at is None:
                    for previous_number, previous in before:
                        show(previous_number, previous)
                before.clear()
                show(number, text)
                after = context
            elif after:
                show(number, text)
                after -= 1
            elif context and resume_at is None:
                start = position.character - 1 if number == position.line else 0
                before.append((number, text[: start + _MATCH_LINE_CHARACTERS + 1]))

    except _SearchLimitError as error:
        incomplete = (
            f"[Search incomplete in {label} at line {unsearched_line}: {error}. "
            f"Read without pattern from offset={unsearched_line} to inspect the remaining text.]\n"
        )

    scope = f" from line {position.line} on" if position.line > 1 else ""
    quoted = json.dumps(pattern, ensure_ascii=False)
    if len(quoted.encode("utf-8")) > 4096:
        quoted = _truncate_utf8(quoted, 4096) + '..."'
    if matches:
        noun = "line" if matches == 1 else "lines"
        verb = "matches" if matches == 1 else "match"
        header = f"{matches} {noun} of {label}{scope} {verb} {quoted}{note}:\n"
    elif shown:
        header = f"Showing context in {label}{scope} for earlier matches of {quoted}{note}.\n"
    elif incomplete:
        header = ""
    else:
        return ReadPage(f"{prefix}No line of {label}{scope} matches {quoted}{note}.")
    while True:
        decoding_note = log.note(shown_numbers) if log else notes.note(shown_numbers)
        output = (
            prefix
            + incomplete
            + (decoding_note + "\n" if decoding_note else "")
            + header
            + "".join(shown)
        )
        if resume_at is not None:
            output += (
                f"[Output stopped before line {resume_at}. Use offset={resume_at} to continue.]"
            )
        if len(output.encode("utf-8")) <= MAX_FILE_BYTES or not shown:
            return ReadPage(output, resume_at, search_incomplete=bool(incomplete))
        shown.pop()
        resume_at = shown_numbers.pop()
