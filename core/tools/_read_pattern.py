"""Bounded line matching for read, shared by files and extracted document text."""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import time
from collections import deque
from collections.abc import Buffer, Generator, Iterable, Iterator
from contextlib import closing
from itertools import chain, islice
from typing import IO, override

from core.tools._read_programmatic import _Content
from core.tools._read_regex import RegexWorker
from core.tools._read_text import (
    _INVALID_UTF8,
    _TEXT_STREAM_CHUNK_CHARACTERS,
    _UTF8_ERRORS,
    DEFAULT_LINE_LIMIT,
    MAX_FILE_BYTES,
    ReadPage,
    _line_gutter,
    _LogDecoding,
    _needs_bom_strip,
    _split_stream_fragments,
    _truncate_utf8,
    _Utf8Notes,
    plain_line_end,
    read_position,
)
from core.tools._ssh_files import FileTarget
from core.tools.arguments import optional_int
from core.tools.tools import JsonObject

# Limits on raw input and decoded characters also cover encodings that consume
# many bytes per character or expand their input, and decoder diagnostic ranges.
_INPUT_LIMIT = 16 * 1024 * 1024
_LINE_LIMIT = 256 * 1024
_PATTERN_LIMIT = 1024
_CONTEXT_LIMIT = 256
_SEARCH_SECONDS = 3.0
_MATCH_SECONDS = 0.1
_MATCH_LINE_CHARACTERS = 2000
_REGEX_META = frozenset(r".^$*+?{}[]\|()")
# Python re.IGNORECASE matches four extra Unicode characters for [a-z].
# Folding one character to one character never introduces a match across an expansion.
_ASCII_RE_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZİıſK", "abcdefghijklmnopqrstuvwxyziisk")


class _SearchLimitError(Exception):
    """The next complete line could not be searched within this call's budget."""


class _SearchInput(io.RawIOBase):
    """Limit bytes before decoding, even when the decoder emits no text."""

    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.remaining = _INPUT_LIMIT
        self.exceeded = False
        self.deadline = time.monotonic() + _SEARCH_SECONDS

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Buffer) -> int:
        if self.exceeded:
            return 0
        if time.monotonic() >= self.deadline:
            raise _SearchLimitError("the search reached its time limit")
        view = memoryview(buffer).cast("B")
        data = self.raw.read(min(len(view), self.remaining or 1))
        if len(data) > self.remaining:
            # An exception here would discard the last short read still inside
            # TextIOWrapper. Let it drain, then reject the unfinished line.
            self.exceeded = True
            return 0
        self.remaining -= len(data)
        view[: len(data)] = data
        return len(data)


def render_matching_path(
    resolved: FileTarget,
    arguments: JsonObject,
    label: str,
    *,
    command_log: bool = False,
    programmatic: bool = False,
) -> ReadPage:
    encoding = arguments.get("encoding")
    log = _LogDecoding(track_lines=not programmatic) if command_log and encoding is None else None
    with (
        resolved.open("rb") as raw,
        _SearchInput(raw) as source_bytes,
        io.BufferedReader(source_bytes) as limited,
    ):
        source = io.BufferedReader(log.decode(limited)) if log else limited
        errors = _UTF8_ERRORS if not log and encoding in (None, "utf-8", "utf-8-sig") else "replace"
        with io.TextIOWrapper(
            source, encoding=encoding or "utf-8", errors=errors, newline=""
        ) as stream:
            chunks = iter(lambda: stream.read(_TEXT_STREAM_CHUNK_CHARACTERS), "")
            return _render_matches(
                _complete_lines(chunks, strip_bom=_needs_bom_strip(encoding), source=source_bytes),
                arguments,
                label,
                log=log,
                programmatic=programmatic,
            )


def render_matching_text(
    text: str, arguments: JsonObject, label: str, *, prefix: str, programmatic: bool = False
) -> ReadPage:
    chunks = (
        text[start : start + _TEXT_STREAM_CHUNK_CHARACTERS]
        for start in range(0, len(text), _TEXT_STREAM_CHUNK_CHARACTERS)
    )
    return _render_matches(
        _complete_lines(chunks, strip_bom=False),
        arguments,
        label,
        prefix=prefix,
        programmatic=programmatic,
    )


def _complete_lines(
    chunks: Iterable[str], *, strip_bom: bool, source: _SearchInput | None = None
) -> Iterator[str]:
    """Yield whole decoded lines without passing a truncated prefix to the regex."""
    parts: list[str] = []
    length = 0
    consumed = 0
    held_cr = ""
    stopped = ""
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
            stopped = "the text exceeds the search input limit"
            break
        consumed += len(chunk)
    if source is not None and source.exceeded:
        stopped = "the file exceeds the search input limit"
    # A trailing CR ends a line regardless of whether LF follows the boundary.
    if held_cr or (parts and not stopped):
        yield "".join(parts)
    if stopped:
        raise _SearchLimitError(stopped)


def _compile(pattern: str, ignore_case: bool) -> tuple[re.Pattern[str], str]:
    if len(pattern) > _PATTERN_LIMIT:
        raise ValueError(f"pattern exceeds {_PATTERN_LIMIT} characters. Use a shorter pattern.")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        try:
            return re.compile(pattern, flags), ""
        except re.error:
            return re.compile(
                re.escape(pattern), flags
            ), " (as plain text: it is not a valid regex)"
    except (OverflowError, RecursionError) as error:
        raise ValueError("This pattern cannot be searched. Use a simpler pattern.") from error


def _literal_pattern(pattern: str) -> str | None:
    """Extract a literal when the only regex syntax is escaped punctuation."""
    if _REGEX_META.isdisjoint(pattern):
        return pattern
    if "\\" not in pattern:
        return None
    literal: list[str] = []
    escaped = False
    for character in pattern:
        if escaped:
            if character not in _REGEX_META:
                return None
            escaped = False
        elif character == "\\":
            escaped = True
            continue
        elif character in _REGEX_META:
            return None
        literal.append(character)
    return None if escaped else "".join(literal)


def _searched_lines(
    compiled: re.Pattern[str],
    lines: Iterable[str],
    first: int,
    deadline: float,
    *,
    literal: str | None,
) -> Generator[tuple[int, str, bool]]:
    """Deliver confirmed matches and stop the matcher before returning on any exit."""
    numbered = enumerate(lines, start=1)
    # Skipped lines still consume the input and clock budgets, but never need a match.
    for number, text in numbered:
        if number >= first:
            break
        if time.monotonic() >= deadline:
            raise _SearchLimitError("the search reached its time limit")
        yield number, text, False
    else:
        return
    selected = chain(((number, text),), numbered)
    ignore_case = compiled.flags == (re.UNICODE | re.IGNORECASE)
    if literal is not None and (
        compiled.flags == re.UNICODE or (ignore_case and literal.isascii())
    ):
        needle = literal.lower() if ignore_case else literal
        use_match_deadline = literal != compiled.pattern
        for number, text in selected:
            started = time.monotonic()
            if started >= deadline:
                raise _SearchLimitError("the search reached its time limit")
            value = text.replace(_INVALID_UTF8, "\ufffd")
            if ignore_case:
                value = value.lower() if value.isascii() else value.translate(_ASCII_RE_FOLD)
            matched = needle in value
            if use_match_deadline:
                # Escaped patterns previously ran with both regex budgets. A
                # bounded literal scan need not start a child to uphold them.
                finished = time.monotonic()
                if finished >= deadline:
                    raise _SearchLimitError("the search reached its time limit")
                if finished - started >= _MATCH_SECONDS:
                    raise _SearchLimitError("the pattern reached its time limit")
            yield number, text, matched
        return

    # This renderer is synchronous on the admitted Tool worker. A private loop
    # gives its subprocess deadline-aware pipes on Windows as well as POSIX.
    with asyncio.Runner() as runner:
        worker = RegexWorker(compiled, deadline=deadline, match_seconds=_MATCH_SECONDS)

        def search(batch: list[tuple[int, str]]) -> Iterator[tuple[int, str, bool]]:
            values = [line.replace(_INVALID_UTF8, "\ufffd") for _, line in batch]
            results, stopped = runner.run(worker.search(values))
            for (number, line), matched in zip(batch, results, strict=False):
                yield number, line, bool(matched)
            if stopped:
                raise _SearchLimitError(stopped)

        try:
            try:
                runner.run(worker.start())
            except OSError as error:
                raise _SearchLimitError("the search worker could not start") from error
            batch: list[tuple[int, str]] = []
            characters = 0
            while True:
                try:
                    number, text = next(selected)
                except (StopIteration, _SearchLimitError) as end:
                    if batch:
                        yield from search(batch)
                    if isinstance(end, _SearchLimitError):
                        raise
                    return
                batch.append((number, text))
                characters += len(text)
                if len(batch) >= 512 or characters >= _TEXT_STREAM_CHUNK_CHARACTERS:
                    yield from search(batch)
                    batch.clear()
                    characters = 0
        except TimeoutError:
            raise _SearchLimitError("the search reached its time limit") from None
        finally:
            runner.run(worker.close())


def _render_matches(
    lines: Iterable[str],
    arguments: JsonObject,
    label: str,
    *,
    prefix: str = "",
    log: _LogDecoding | None = None,
    programmatic: bool = False,
) -> ReadPage:
    """Show numbered matching lines with their filter, context and decoding notes."""
    pattern = arguments["pattern"]
    compiled, note = _compile(pattern, arguments.get("ignore_case") is True)
    literal = pattern if note else _literal_pattern(pattern)
    context = optional_int(arguments.get("context"), field_name="context", minimum=0) or 0
    if context > _CONTEXT_LIMIT:
        raise ValueError(f"context exceeds {_CONTEXT_LIMIT} lines. Use a smaller context.")
    position = read_position(arguments)
    if position.line < 0:
        raise ValueError(
            "offset counts back from the end, which pattern cannot use; omit offset or "
            "give the line to start searching at"
        )
    limit = optional_int(arguments.get("limit"), field_name="limit", minimum=1)
    window = arguments.get("lines")
    end_hint = f", view_range={window}" if window is not None else ""
    if context:
        end_hint += f", context={context}"
    if arguments.get("ignore_case"):
        end_hint += ", ignore_case=true"
    max_lines = limit or DEFAULT_LINE_LIMIT
    plain = _Content() if programmatic else None
    plain_lines = 0

    shown: list[str] = []
    notes = _Utf8Notes()
    shown_numbers: list[int] = []
    shown_bytes = 0
    last_shown = 0
    resume_at: int | str | None = None
    matches = 0
    before: deque[tuple[int, str]] = deque(maxlen=context)
    after = 0

    def show(number: int, text: str) -> None:
        nonlocal last_shown, resume_at, shown_bytes
        nonlocal plain_lines
        if resume_at is not None:
            return
        character = position.character if number == position.line else 1
        text = text[character - 1 :]
        if plain is not None:
            if limit is not None and plain_lines >= limit:
                resume_at = number
                return
            plain.append(text + "\n")
            plain_lines += 1
            return
        continuation = None
        if len(text) > _MATCH_LINE_CHARACTERS:
            continuation = f"{number}:{character + _MATCH_LINE_CHARACTERS}"
            text = (
                f"{text[:_MATCH_LINE_CHARACTERS]} [line continues; repeat read with the same "
                f'pattern, offset="{continuation}"{end_hint}]'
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
        # Keep counting matches, but stop displaying them at the first missing
        # character so following next_offset cannot skip or repeat text.
        resume_at = continuation

    if window is not None:
        # Keep both matches and their context inside a closed source window.
        first_line, end_line = window
        lines = islice(lines, min(end_line, sys.maxsize))
        context_start = max(first_line, position.line - context)
        scope = f" in lines {position.line}-{end_line}"
    else:
        context_start = position.line - context
        scope = f" from line {position.line} on" if position.line > 1 else ""
    deadline = time.monotonic() + _SEARCH_SECONDS
    unsearched_line = 1
    incomplete = ""
    try:
        with closing(
            _searched_lines(compiled, lines, context_start, deadline, literal=literal)
        ) as searched:
            for number, text, matched in searched:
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
                    before.append(
                        (
                            number,
                            text if programmatic else text[: start + _MATCH_LINE_CHARACTERS + 1],
                        )
                    )

    except _SearchLimitError as error:
        incomplete = (
            f"[Search incomplete in {label} at line {unsearched_line}: {error}. "
            f"Read without pattern from offset={unsearched_line} to inspect the remaining text.]\n"
        )

    if plain is not None:
        return ReadPage(
            plain.buffer.getvalue(),
            resume_at,
            search_incomplete=bool(incomplete),
            note=(incomplete + note).strip() or None,
            invalid_utf8=plain.invalid_utf8,
        )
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
        if isinstance(resume_at, int):
            output += (
                f"[Output stopped before line {resume_at}. "
                f"Repeat read with the same pattern, offset={resume_at}{end_hint}.]"
            )
        if len(output.encode("utf-8")) <= MAX_FILE_BYTES or not shown:
            return ReadPage(output, resume_at, search_incomplete=bool(incomplete))
        shown.pop()
        resume_at = shown_numbers.pop()
