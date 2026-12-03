"""Numbered text windows for read: line offsets, truncation, and line counts.

Text attachments use the same renderer as the ``read`` Tool, so a file accepted
through a channel has exactly the same limits and continuation hints.

Local files read as UTF-8 with replacement characters. A command's log holds
the bytes its programs wrote, and on Windows some write UTF-16 between the
UTF-8 of the others, so a log decodes run by run (``CommandOutputDecoder``), and its
lines say which of them held UTF-16 text.
"""

from __future__ import annotations

import codecs
import io
import json
import re
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import IO, Any, Protocol, override

from core.tools._command_decoding import CommandOutputDecoder, add_line_range
from core.tools._ssh_files import FileTarget
from core.tools.arguments import (
    LINE_NUMBER_GUTTER_SEPARATOR,
    TEXT_LINE_BREAK,
    optional_int,
    split_text_lines,
)
from core.tools.tools import JsonObject
from core.utils.text_pages import TEXT_PAGE_MAX_BYTES, TEXT_PAGE_MAX_LINES

MAX_FILE_BYTES = TEXT_PAGE_MAX_BYTES
DEFAULT_LINE_LIMIT = TEXT_PAGE_MAX_LINES
# UTF-8 BOM that some Windows editors prepend; stripped on read so the model sees
# clean content (apply_patch preserves it on the round-trip).
UTF8_BOM_BYTES = b"\xef\xbb\xbf"
_TEXT_STREAM_CHUNK_CHARACTERS = 64 * 1024
# A cut-off read reports the file's line count when counting stays this cheap.
_LINE_COUNT_MAX_BYTES = 256 * 1024 * 1024
_COUNT_CHUNK_BYTES = 1024 * 1024
# A matching line longer than this is cut, with the offset that continues it.
_MATCH_LINE_CHARACTERS = 2000


def read_continuation(offset: int | str) -> str:
    shown = json.dumps(offset)
    return f"Use offset={shown} to continue."


@dataclass(frozen=True)
class ReadPage:
    """Rendered content and its exact continuation, without parsing display text."""

    content: str
    next_offset: int | str | None = None

    def prefixed(self, text: str) -> ReadPage:
        return replace(self, content=text + self.content)

    def data(self) -> JsonObject:
        data: JsonObject = {"content": self.content}
        if self.next_offset is not None:
            data["next_offset"] = self.next_offset
        return data


# A command's log (``CommandOutputDecoder``): the bytes one raw read takes.
_DECODING_CHUNK_BYTES = 64 * 1024
# A note names at most this many ranges of shown lines; more are summarized.
_NOTE_RANGES = 6


def _open_text(
    resolved: FileTarget, log: _LogDecoding | None = None, encoding: str | None = None
) -> IO[str]:
    """Open *resolved* as text: invalid bytes read as U+FFFD, line ends stay.

    A command's log (*log*) decodes run by run, as ``CommandOutputDecoder`` describes.
    """
    if log is None:
        return resolved.open(
            "r",
            encoding=encoding or "utf-8",
            errors=_UTF8_ERRORS if encoding in (None, "utf-8", "utf-8-sig") else "replace",
            newline="",
        )
    raw = io.BufferedReader(log.open(resolved), _DECODING_CHUNK_BYTES)
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")


class _LogBytes(io.RawIOBase):
    """A file read through an incremental decoder that records line interpretations."""

    def __init__(self, raw: IO[bytes], decoder: CommandOutputDecoder) -> None:
        super().__init__()
        self._raw = raw
        self._decoder = decoder
        self._pending = b""
        self._ended = False

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Any) -> int:
        while not self._pending and not self._ended:
            data = self._raw.read(_DECODING_CHUNK_BYTES)
            self._ended = not data
            self._pending = self._decoder.decode(data, final=self._ended)
        view = memoryview(buffer).cast("B")
        count = min(len(view), len(self._pending))
        view[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count

    @override
    def close(self) -> None:
        self._raw.close()
        super().close()


# A valid UTF-8 stream cannot contain a surrogate. Keep replacements distinct
# from literal U+FFFD until the renderer knows which characters it actually shows.
_INVALID_UTF8 = "\udc00"
_UTF8_ERRORS = "vbot_read_utf8"


def _mark_invalid_utf8(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return _INVALID_UTF8, error.end


codecs.register_error(_UTF8_ERRORS, _mark_invalid_utf8)


class _Utf8Notes:
    """First replacement positions in the bounded candidate output, never skipped text."""

    def __init__(self) -> None:
        self.positions: dict[int, int] = {}

    def record(self, line: int, character: int) -> None:
        self.positions.setdefault(line, character)

    def note(self, shown: Iterable[int], next_offset: int | str | None = None) -> str | None:
        end_line, end_character = (
            map(int, next_offset.split(":")) if isinstance(next_offset, str) else (0, 0)
        )
        affected = [
            line
            for line in shown
            if line in self.positions and (line != end_line or self.positions[line] < end_character)
        ]
        if not affected:
            return None
        subject, plural = _name_lines(affected, "Line")
        verb = "contain" if plural else "contains"
        return (
            f"[{subject} {verb} bytes that are not valid UTF-8, shown as \ufffd. "
            'If the file uses another encoding, pass encoding, such as "cp1252".]'
        )


class _LogDecoding:
    """How one read decodes a command's log, and the note on what it shows.

    Every open decodes the file from its start; the one that got furthest knows
    the most lines.
    """

    def __init__(self) -> None:
        self._decoders: list[CommandOutputDecoder] = []

    def open(self, resolved: FileTarget) -> _LogBytes:
        decoder = CommandOutputDecoder(ansi_fallback=True)
        self._decoders.append(decoder)
        return _LogBytes(resolved.open("rb", buffering=0), decoder)

    def note(self, shown: Iterable[int]) -> str | None:
        """Name the *shown* lines that held text decoded as UTF-16 or NUL bytes left out."""
        decoder = max(self._decoders, key=lambda each: each.line, default=None)
        if decoder is None:
            return None
        shown = list(shown)
        utf16 = _lines_in(decoder.utf16_lines, shown)
        nul = _lines_in(decoder.nul_lines, shown)
        inferred = _lines_in(decoder.inferred_utf8_lines, shown)
        ansi = _lines_in(decoder.ansi_lines, shown)
        sentences = []
        if utf16:
            subject, plural = _name_lines(utf16, "Line")
            verb = "contain" if plural else "contains"
            sentences.append(f"{subject} {verb} text decoded as UTF-16.")
        if nul:
            subject, _ = _name_lines(nul, "line")
            sentences.append(f"NUL bytes in {subject} are left out.")
        if inferred:
            subject, plural = _name_lines(inferred, "Line")
            verb = "were" if plural else "was"
            sentences.append(
                f"{subject} {verb} read as UTF-8 after UTF-16; this encoding change is inferred. "
                'For a single UTF-16 stream, pass encoding="utf-16".'
            )
        if ansi:
            subject, plural = _name_lines(ansi, "Line")
            verb = "contain" if plural else "contains"
            sentences.append(
                f"{subject} {verb} bytes read as {decoder.inferred_encoding} because they "
                "were not valid UTF-8; this encoding is inferred."
            )
        return f"[{' '.join(sentences)}]" if sentences else None


def _lines_in(ranges: list[list[int]], lines: list[int]) -> list[int]:
    """Return the *lines* that lie in ascending *ranges*."""
    starts = [first for first, _ in ranges]
    found = []
    for number in lines:
        index = bisect_right(starts, number) - 1
        if index >= 0 and ranges[index][1] >= number:
            found.append(number)
    return found


def _name_lines(lines: list[int], word: str) -> tuple[str, bool]:
    """Name ascending line numbers as "Lines 3-7, 12 and 20", and whether they are several."""
    ranges: list[list[int]] = []
    for number in lines:
        add_line_range(ranges, number, number)
    if len(ranges) > _NOTE_RANGES:
        return f"{len(lines)} of the lines shown, from {lines[0]} to {lines[-1]},", True
    names = [f"{first}-{last}" if last > first else str(first) for first, last in ranges]
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    plural = len(lines) > 1
    return f"{word}{'s' if plural else ''} {listed}", plural


@dataclass(frozen=True)
class ReadPosition:
    """A 1-indexed source position, optionally inside one physical line.

    A negative line counts back from the end of the file: -1 is the last line.
    """

    line: int
    character: int = 1


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def _build_read_hint(
    shown_start: int,
    shown_end: int,
    total_lines: int | None,
    *,
    byte_limited: bool,
    continuation_offset: str | None = None,
    continuation: Callable[[int | str], str] = read_continuation,
) -> str:
    message = f"[Showing lines {shown_start}-{shown_end}"
    if total_lines is not None:
        message += f" of {total_lines}"
    message += "."
    if byte_limited:
        message += " Output truncated at 50 KB."
    if continuation_offset is not None:
        message += " " + continuation(continuation_offset)
    elif total_lines is None or shown_end < total_lines:
        message += " " + continuation(shown_end + 1)
    return message + "]"


def _line_gutter(line: int, character: int = 1) -> str:
    """Return a display gutter for a full line or an in-line continuation."""
    if character == 1:
        return f"{line}{LINE_NUMBER_GUTTER_SEPARATOR} "
    return f"{line}:{character}{LINE_NUMBER_GUTTER_SEPARATOR} "


def add_line_numbers(lines: list[str], start_line: int, start_character: int = 1) -> list[str]:
    """Prefix each line with an unpadded ``N| `` reference gutter.

    The gutter is deliberately unpadded: padding to a fixed width is pure token
    overhead on dense source, while dropping the numbers entirely makes the model
    hand-count lines and miss by one. One separator space keeps the gutter visually
    distinct from source that begins with ``|`` or another punctuation character.
    Each input line keeps its trailing newline (``keepends``); the number and
    separator go in front, file-absolute from ``start_line``.
    """
    return [
        f"{_line_gutter(start_line + index, start_character if index == 0 else 1)}{line}"
        for index, line in enumerate(lines)
    ]


def render_text_file(raw: bytes, offset: object = None, limit: object = None) -> str:
    """Render file bytes as numbered text with offset/limit controls and truncation.

    Text attachments call this same renderer before entering a provider request, so
    accepting a file through a channel has exactly the same 50 KiB, 2,000-line,
    and continuation behavior as an explicit ``read`` call.
    """
    position = parse_read_position(offset)
    max_lines = optional_int(limit, field_name="limit", minimum=1)

    if raw.startswith(UTF8_BOM_BYTES):
        raw = raw[len(UTF8_BOM_BYTES) :]
    decoded = raw.decode("utf-8", errors="replace")
    return render_text(
        decoded,
        position.line,
        max_lines,
        number=True,
        start_character=position.character,
    )


def read_position(arguments: JsonObject) -> ReadPosition:
    """Return where a read call starts: its ``offset`` line and optional ``character``."""
    position = parse_read_position(arguments.get("offset"))
    character = optional_int(arguments.get("character"), field_name="character", minimum=1)
    return ReadPosition(position.line, character) if character else position


def _past_line_end(position: ReadPosition, limit: int | None) -> tuple[str, int, int] | str:
    """Read "A:B" as lines A-B when line A has no character B, or say why nothing shows.

    Models write ``offset: "100:120"`` for a line range, where a continued long
    line would have a character 120. An explicit ``limit`` keeps its line count.
    """
    line, character = position.line, position.character
    missing = f'Line {line} has no character {character}, so offset "{line}:{character}"'
    if limit is None and character < line:
        return (
            f"[{missing} showed nothing. offset takes a line number: offset={line} reads "
            f"from line {line}.]"
        )
    count = limit if limit is not None else character - line + 1
    read_as = f"offset={line}" if limit is not None else f"offset={line}, limit={count}"
    return f"[{missing} was read as {read_as}.]\n", line, count


def parse_read_position(offset: object) -> ReadPosition:
    """Parse a line offset; a negative line counts back from the end.

    The read argument normalizer turns a ``line:character`` string into ``offset``
    and ``character`` before a call reaches this parser.
    """
    number = optional_int(offset, field_name="offset")
    if number == 0:
        raise ValueError("offset 0 is not a line; lines count from 1")
    return ReadPosition(number or 1)


def plain_line_end(text: str) -> str:
    """Show a line break as a newline: the carriage return of CRLF is not content."""
    if text.endswith("\r\n"):
        return text[:-2] + "\n"
    if text.endswith("\r"):
        return text[:-1] + "\n"
    return text


def _start_line(line: int, total_lines: int) -> int:
    """Turn a line counted back from the end into a line counted from 1."""
    return max(1, total_lines + line + 1) if line < 0 else line


def render_text(
    text: str,
    start_line: int,
    limit: int | None,
    *,
    number: bool,
    start_character: int = 1,
) -> str:
    """Apply offset/limit, optional line numbering, and truncation safeguards.

    Shared by the literal-file path (``number=True`` adds the ``N| `` gutter) and
    the extracted-document path (``number=False`` — a rendering of an Office or
    notebook file is not editable source, so the gutter would only mislead).
    ``limit`` is the caller's line count; without one, the default bound applies.
    """
    output, _ = render_text_window(
        text, start_line, limit, number=number, start_character=start_character
    )
    return output


def render_text_window(
    text: str,
    start_line: int,
    limit: int | None,
    *,
    number: bool,
    max_page_lines: int | None = None,
    start_character: int = 1,
    continuation: Callable[[int | str], str] = read_continuation,
) -> tuple[str, bool]:
    """Render like ``render_text`` and say whether the window stopped before the end.

    ``continuation`` names the next call in the hint of a cut-off window, so a
    Tool other than ``read`` can page text with its own call form.
    """
    page = render_text_page(
        text,
        start_line,
        limit,
        number=number,
        max_page_lines=max_page_lines,
        start_character=start_character,
        continuation=continuation,
    )
    return page.content, page.next_offset is not None


def render_text_page(
    text: str,
    start_line: int,
    limit: int | None,
    *,
    number: bool,
    max_page_lines: int | None = None,
    start_character: int = 1,
    continuation: Callable[[int | str], str] = read_continuation,
    max_bytes: int = MAX_FILE_BYTES,
) -> ReadPage:
    """Render a bounded text page, keeping the continuation as data."""
    max_lines = limit or DEFAULT_LINE_LIMIT
    if max_page_lines is not None:
        max_lines = min(max_lines, max_page_lines)
    all_lines = split_text_lines(text, keepends=True)
    total_lines = len(all_lines)

    if total_lines == 0:
        return ReadPage("")

    start_line = _start_line(start_line, total_lines)
    start_index = start_line - 1
    if start_index >= total_lines:
        return ReadPage(
            f"[Offset {start_line} is beyond end of file "
            f"({total_lines} {'line' if total_lines == 1 else 'lines'}). Nothing to show.]"
        )
    source_line = all_lines[start_index]
    if start_character > len(source_line):
        fallback = _past_line_end(ReadPosition(start_line, start_character), limit)
        if isinstance(fallback, str):
            return ReadPage(fallback)
        note, line, count = fallback
        page = render_text_page(
            text,
            line,
            count,
            number=number,
            continuation=continuation,
            max_page_lines=max_page_lines,
            max_bytes=max_bytes - len(note.encode("utf-8")),
        )
        return page.prefixed(note)

    selected_lines = [
        plain_line_end(line) for line in all_lines[start_index : start_index + max_lines]
    ]
    selected_lines[0] = selected_lines[0][start_character - 1 :]
    line_limited = start_index + len(selected_lines) < total_lines

    # Number before any byte fitting so the gutter counts against the 50 KB
    # budget and the model can cite/patch lines without hand-counting.
    rendered_lines = (
        add_line_numbers(selected_lines, start_line, start_character) if number else selected_lines
    )
    output = "".join(rendered_lines)
    byte_limited = len(output.encode("utf-8")) > max_bytes

    if not (line_limited or byte_limited):
        return ReadPage(output)

    page, _ = finalize_limited_text(
        rendered_lines,
        start_line=start_line,
        start_character=start_character,
        total_lines=total_lines,
        byte_limited=byte_limited,
        number=number,
        continuation=continuation,
        max_bytes=max_bytes,
    )
    return page


def finalize_limited_text(
    rendered_lines: list[str],
    *,
    start_line: int,
    start_character: int,
    total_lines: int | None,
    byte_limited: bool,
    number: bool,
    continuation: Callable[[int | str], str] = read_continuation,
    max_bytes: int = MAX_FILE_BYTES,
    byte_ends: list[int] | None = None,
) -> tuple[ReadPage, int]:
    """Fit rendered lines, append a continuation hint, and return the last line shown."""
    if not rendered_lines:
        return ReadPage(""), start_line - 1
    if byte_ends is None:
        byte_ends = list(accumulate(len(line.encode("utf-8")) for line in rendered_lines))
    output = ""
    shown_line_count = len(rendered_lines)
    continuation_offset: str | None = None
    if not byte_limited:
        hint = _build_read_hint(
            start_line,
            start_line + shown_line_count - 1,
            total_lines,
            byte_limited=False,
            continuation=continuation,
        )
        byte_limited = byte_ends[-1] + 2 + len(hint.encode("utf-8")) > max_bytes
        if not byte_limited:
            output = "".join(rendered_lines)
    if byte_limited:
        provisional_count = shown_line_count
        while True:
            provisional_end = start_line + provisional_count - 1
            if total_lines is not None:
                provisional_end = min(total_lines, provisional_end)
            possible_continuation = (
                f"{start_line}:{start_character + max_bytes}" if provisional_count == 1 else None
            )
            hint = _build_read_hint(
                start_line,
                provisional_end,
                total_lines,
                byte_limited=True,
                continuation_offset=possible_continuation,
                continuation=continuation,
            )
            reserved_bytes = len(hint.encode("utf-8")) + 2
            available_bytes = max(max_bytes - reserved_bytes, 0)
            # Only shrink: a shorter hint must not re-admit a line and oscillate
            # forever when the last line crosses a decimal boundary (999/1000).
            fitted_count = max(1, bisect_right(byte_ends, available_bytes, hi=provisional_count))
            if fitted_count == provisional_count:
                shown_line_count = fitted_count
                first_line_was_cut = fitted_count == 1 and byte_ends[0] > available_bytes
                if first_line_was_cut:
                    output = _truncate_utf8(rendered_lines[0], available_bytes)
                    gutter = _line_gutter(start_line, start_character) if number else ""
                    shown_source = output[len(gutter) :]
                    continuation_offset = f"{start_line}:{start_character + len(shown_source)}"
                else:
                    output = "".join(rendered_lines[:fitted_count])
                break
            provisional_count = fitted_count

    if shown_line_count == 0 and output:
        shown_line_count = 1
    shown_start = start_line
    shown_end = shown_start + max(shown_line_count, 0) - 1
    if total_lines is not None:
        shown_end = min(total_lines, shown_end)
    hint = _build_read_hint(
        shown_start,
        shown_end,
        total_lines,
        byte_limited=byte_limited,
        continuation_offset=continuation_offset,
        continuation=continuation,
    )

    content = output + ("\n\n" if output and not output.endswith("\n") else "") + hint
    return ReadPage(content, continuation_offset or shown_end + 1), shown_end


def _split_stream_fragments(
    text: str, *, final: bool = False
) -> tuple[list[tuple[str, bool]], str]:
    """Split a bounded decoded chunk into line fragments without retaining a long line."""
    held_carriage_return = ""
    if not final and text.endswith("\r"):
        text = text[:-1]
        held_carriage_return = "\r"

    fragments: list[tuple[str, bool]] = []
    start = 0
    for match in TEXT_LINE_BREAK.finditer(text):
        fragments.append((text[start : match.end()], True))
        start = match.end()
    if start < len(text):
        fragments.append((text[start:], False))
    return fragments, held_carriage_return


def render_text_path(
    resolved: FileTarget, arguments: JsonObject, *, command_log: bool = False
) -> ReadPage:
    """Render a local text file with bounded memory and early truncation.

    A command's log (*command_log*) decodes run by run (``CommandOutputDecoder``), and a note
    before its lines names the lines shown that held UTF-16 text or NUL bytes.
    """
    encoding = arguments.get("encoding")
    log = _LogDecoding() if command_log and encoding is None else None
    return _render_path(resolved, arguments, log, encoding)


def _render_path(
    resolved: FileTarget,
    arguments: JsonObject,
    log: _LogDecoding | None,
    encoding: str | None,
    max_bytes: int = MAX_FILE_BYTES,
) -> ReadPage:
    """Render a page including its decoding notes inside the byte budget."""
    position = read_position(arguments)
    limit = optional_int(arguments.get("limit"), field_name="limit", minimum=1)
    max_lines = limit or DEFAULT_LINE_LIMIT
    known_total: int | None = None
    if position.line < 0:
        known_total = count_lines(resolved, log=log, encoding=encoding)
        if not known_total:
            return ReadPage("")
        position = ReadPosition(_start_line(position.line, known_total), position.character)
    rendered_lines: list[str] = []
    byte_ends: list[int] = []
    notes = _Utf8Notes()
    rendered_bytes = 0
    source_line = 1
    source_character = 1
    completed_source_lines = 0
    current_source_line_has_content = False
    target_line_seen = False
    target_character_reached = False
    character_offset_beyond_end = False
    current_selected_line_started = False
    selected_lines_completed = 0
    selected_window_complete = False
    line_limited = False
    byte_limited = False
    held_carriage_return = ""
    first_chunk = True

    def append_bounded(text: str, character: int) -> bool:
        nonlocal rendered_bytes
        if not text:
            return True
        remaining_bytes = max_bytes + 1 - rendered_bytes
        if remaining_bytes <= 0:
            return False
        invalid_at = text.find(_INVALID_UTF8)
        if invalid_at >= 0:
            text = text.replace(_INVALID_UTF8, "\ufffd")
        if text.isascii():
            kept = text[:remaining_bytes]
            size = len(kept)
        else:
            encoded = text.encode("utf-8")
            size = len(encoded)
            kept = text
            if size > remaining_bytes:
                kept, size = codecs.utf_8_decode(encoded[:remaining_bytes], "strict", False)
        if 0 <= invalid_at < len(kept):
            notes.record(source_line, character + invalid_at)
        rendered_lines[-1] += kept
        rendered_bytes += size
        byte_ends[-1] = rendered_bytes
        return kept == text

    def process_fragment(fragment: str, *, ends_line: bool) -> bool:
        nonlocal byte_limited
        nonlocal character_offset_beyond_end
        nonlocal completed_source_lines
        nonlocal current_source_line_has_content
        nonlocal current_selected_line_started
        nonlocal line_limited
        nonlocal rendered_bytes
        nonlocal selected_lines_completed
        nonlocal selected_window_complete
        nonlocal source_character
        nonlocal source_line
        nonlocal target_character_reached
        nonlocal target_line_seen

        if not fragment:
            return True
        if selected_window_complete:
            line_limited = True
            return False

        current_source_line_has_content = True
        if source_line == position.line:
            target_line_seen = True

        selected_fragment = ""
        if source_line >= position.line:
            required_character = position.character if source_line == position.line else 1
            skip_characters = max(required_character - source_character, 0)
            if skip_characters < len(fragment):
                selected_fragment = fragment[skip_characters:]
                if ends_line:
                    selected_fragment = plain_line_end(selected_fragment)
                if source_line == position.line:
                    target_character_reached = True
                if not current_selected_line_started:
                    current_selected_line_started = True
                    gutter = _line_gutter(source_line, required_character)
                    rendered_lines.append(gutter)
                    rendered_bytes += len(gutter)  # The line-number gutter is ASCII.
                    byte_ends.append(rendered_bytes)
                if (
                    not append_bounded(selected_fragment, source_character + skip_characters)
                    or rendered_bytes > max_bytes
                ):
                    byte_limited = True
                    return False

        source_character += len(fragment)
        if not ends_line:
            return True

        if source_line == position.line and not target_character_reached:
            character_offset_beyond_end = True
            return False
        if source_line >= position.line and current_selected_line_started:
            selected_lines_completed += 1
            if selected_lines_completed >= max_lines:
                selected_window_complete = True
        completed_source_lines += 1
        source_line += 1
        source_character = 1
        current_source_line_has_content = False
        current_selected_line_started = False
        return True

    with _open_text(resolved, log, encoding) as handle:
        while not (line_limited or byte_limited or character_offset_beyond_end):
            chunk = handle.read(_TEXT_STREAM_CHUNK_CHARACTERS)
            if not chunk:
                break
            if first_chunk:
                first_chunk = False
                if chunk.startswith("\ufeff"):
                    chunk = chunk[1:]
                    if not chunk:
                        continue
            fragments, held_carriage_return = _split_stream_fragments(held_carriage_return + chunk)
            for fragment, ends_line in fragments:
                if not process_fragment(fragment, ends_line=ends_line):
                    break

        if (
            not (line_limited or byte_limited or character_offset_beyond_end)
            and held_carriage_return
        ):
            process_fragment(held_carriage_return, ends_line=True)

    if character_offset_beyond_end or (target_line_seen and not target_character_reached):
        fallback = _past_line_end(position, limit)
        if isinstance(fallback, str):
            return ReadPage(fallback)
        note, line, count = fallback
        page = _render_path(
            resolved,
            {"offset": line, "limit": count},
            log,
            encoding,
            max_bytes - len(note.encode("utf-8")),
        )
        return page.prefixed(note)

    reached_eof = not (line_limited or byte_limited or character_offset_beyond_end)
    total_lines = (
        completed_source_lines + (1 if current_source_line_has_content else 0)
        if reached_eof
        else None
    )
    if total_lines == 0:
        return ReadPage("")
    if not target_line_seen:
        return ReadPage(
            f"[Offset {position.line} is beyond end of file "
            f"({total_lines or 0} {'line' if total_lines == 1 else 'lines'}). "
            "Nothing to show.]"
        )

    if not (line_limited or byte_limited):
        page = ReadPage("".join(rendered_lines))
        shown_end = position.line + len(rendered_lines) - 1
        known_total = total_lines
    else:
        if known_total is None:
            known_total = count_lines(
                resolved, max_bytes=_LINE_COUNT_MAX_BYTES, log=log, encoding=encoding
            )
        page, shown_end = finalize_limited_text(
            rendered_lines,
            start_line=position.line,
            start_character=position.character,
            total_lines=known_total,
            byte_limited=byte_limited,
            number=True,
            max_bytes=max_bytes,
            byte_ends=byte_ends,
        )
    budget = max_bytes
    while True:
        shown = range(position.line, shown_end + 1)
        decoding_note = log.note(shown) if log else notes.note(shown, page.next_offset)
        if not decoding_note:
            break
        prefix = decoding_note + "\n"
        if len((prefix + page.content).encode("utf-8")) <= max_bytes:
            page = page.prefixed(prefix)
            break
        # Fit again in memory, only shrinking the budget. A changed range note
        # cannot re-admit text or repeat the pagination oscillation.
        budget = min(budget - 1, max_bytes - len(prefix.encode("utf-8")))
        page, shown_end = finalize_limited_text(
            rendered_lines,
            start_line=position.line,
            start_character=position.character,
            total_lines=known_total,
            byte_limited=True,
            number=True,
            max_bytes=budget,
            byte_ends=byte_ends,
        )
    return page


def count_lines(
    resolved: FileTarget,
    *,
    max_bytes: int | None = None,
    log: _LogDecoding | None = None,
    encoding: str | None = None,
) -> int | None:
    """Count lines the way the renderer splits them, or None past ``max_bytes``.

    Breaks are LF, CRLF and a lone CR. A final line without a break still counts.
    A command's log (*log*) counts in the text it decodes to.
    """
    count = 0
    size = 0
    first = b""
    last = b""
    handle: io.RawIOBase | IO[bytes] | IO[str]
    if encoding is not None:
        handle = _open_text(resolved, encoding=encoding)
    else:
        handle = log.open(resolved) if log else resolved.open("rb")
    with handle:
        while decoded := handle.read(_COUNT_CHUNK_BYTES):
            chunk = (
                decoded.replace(_INVALID_UTF8, "\ufffd").encode("utf-8")
                if isinstance(decoded, str)
                else decoded
            )
            if not size:
                first = chunk[: len(UTF8_BOM_BYTES)]
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                return None
            count += chunk.count(b"\n") + chunk.count(b"\r") - chunk.count(b"\r\n")
            if last == b"\r" and chunk.startswith(b"\n"):
                count -= 1
            last = chunk[-1:]
    if size == len(UTF8_BOM_BYTES) and first == UTF8_BOM_BYTES:
        return 0
    if size and last not in (b"\n", b"\r"):
        count += 1
    return count


def _without_bom(lines: Iterable[str]) -> Iterator[str]:
    """Yield text lines with a leading byte order mark removed."""
    iterator = iter(lines)
    first = next(iterator, None)
    if first is None:
        return
    yield first.removeprefix("\ufeff")
    yield from iterator


def render_matching_path(
    resolved: FileTarget, arguments: JsonObject, label: str, *, command_log: bool = False
) -> ReadPage:
    """Show the lines of a local text file that match ``pattern``, as ``render_matching_lines``.

    A command's log (*command_log*) is searched in the text a read shows of it,
    with the note on the lines shown (``render_text_path``).
    """
    encoding = arguments.get("encoding")
    log = _LogDecoding() if command_log and encoding is None else None
    with _open_text(resolved, log, encoding) as text:
        return render_matching_lines(_without_bom(text), arguments, label, log=log)


def render_matching_lines(
    lines: Iterable[str],
    arguments: JsonObject,
    label: str,
    *,
    prefix: str = "",
    log: _LogDecoding | None = None,
) -> ReadPage:
    """Show numbered matching lines with their filter, context and decoding notes."""
    pattern = arguments["pattern"]
    flags = re.IGNORECASE if arguments.get("ignore_case") is True else 0
    note = ""
    try:
        regex = re.compile(pattern, flags)
    except re.error:
        regex = re.compile(re.escape(pattern), flags)
        note = " (as plain text: it is not a valid regex)"
    context = optional_int(arguments.get("context"), field_name="context", minimum=0) or 0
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
    for number, line in enumerate(lines, start=1):
        if number < context_start:
            continue
        text = plain_line_end(line).removesuffix("\n")
        matched = regex.search(text.replace(_INVALID_UTF8, "\ufffd"))
        if number < position.line:
            # A previous page can end in a match's trailing context. Recover the
            # remaining window without counting the match or showing earlier lines.
            if matched:
                after = number + context - position.line + 1
            continue
        if matched:
            matches += 1
            for previous_number, previous in before:
                show(previous_number, previous)
            before.clear()
            show(number, text)
            after = context
        elif after:
            show(number, text)
            after -= 1
        else:
            before.append((number, text))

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
    else:
        return ReadPage(f"{prefix}No line of {label}{scope} matches {quoted}{note}.")
    while True:
        decoding_note = log.note(shown_numbers) if log else notes.note(shown_numbers)
        output = prefix + (decoding_note + "\n" if decoding_note else "") + header + "".join(shown)
        if resume_at is not None:
            output += (
                f"[Output stopped before line {resume_at}. Use offset={resume_at} to continue.]"
            )
        if len(output.encode("utf-8")) <= MAX_FILE_BYTES or not shown:
            return ReadPage(output, resume_at)
        shown.pop()
        resume_at = shown_numbers.pop()


class ListingStat(Protocol):
    @property
    def st_size(self) -> int | None: ...


class ListingEntry(Protocol):
    @property
    def name(self) -> str: ...

    def is_dir(self) -> bool: ...
    def stat(self) -> ListingStat: ...


def render_directory_listing(
    entries: Sequence[ListingEntry], arguments: JsonObject, label: str, *, note: str = ""
) -> ReadPage:
    """List directory entries one per line, paged like the lines of a file.

    Entries are sorted by name in any letter case, directories end with ``/``, and
    each shown file carries its size, so choosing what to read needs no shell listing.
    """
    directory = label if label.endswith("/") else f"{label}/"
    listed = sorted(((_entry_name(entry), entry) for entry in entries), key=_listing_order)
    total = len(listed)
    if not total:
        return ReadPage(note or f"{directory} is an empty directory.")
    position = read_position(arguments)
    if position.character != 1:
        raise ValueError(
            f"{directory} is a directory: offset counts its entries, so send "
            f"offset={position.line} without a character."
        )
    start = _start_line(position.line, total)
    suffix = "\n" + note if note else ""
    if start > total:
        return ReadPage(
            f"[Offset {start} is beyond the {total} entries of {directory}. "
            f"Nothing to show.]{suffix}"
        )
    max_entries = (
        optional_int(arguments.get("limit"), field_name="limit", minimum=1) or DEFAULT_LINE_LIMIT
    )
    shown: list[str] = []
    noun = "entry" if total == 1 else "entries"
    header = f"Directory {directory} ({total} {noun}):"
    used = len((header + suffix).encode("utf-8"))
    for name, entry in listed[start - 1 : start - 1 + max_entries]:
        line = name if name.endswith("/") else _with_size(name, entry)
        size = len(line.encode("utf-8")) + 1
        last = start + len(shown)
        hint = (
            f"\n[Showing entries {start}-{last} of {total}. Use offset={last + 1} to continue.]"
            if last < total
            else ""
        )
        if shown and used + size + len(hint.encode("utf-8")) > MAX_FILE_BYTES:
            break
        shown.append(line)
        used += size
    end = start + len(shown) - 1
    output = "\n".join([header, *shown])
    if end < total:
        output += f"\n[Showing entries {start}-{end} of {total}. Use offset={end + 1} to continue.]"
    return ReadPage(output + suffix, end + 1 if end < total else None)


def _entry_name(entry: ListingEntry) -> str:
    try:
        is_directory = entry.is_dir()
    except OSError:
        is_directory = False
    return entry.name + ("/" if is_directory else "")


def _listing_order(item: tuple[str, ListingEntry]) -> tuple[str, str]:
    return item[0].casefold(), item[0]


def _with_size(name: str, entry: ListingEntry) -> str:
    """Return ``name`` with the entry's size, or alone when it cannot be read."""
    try:
        size = entry.stat().st_size
    except OSError:
        return name
    return name if size is None else f"{name}  {_size_text(size)}"


def _size_text(size: int) -> str:
    """Render a byte count: one decimal below 10 units, whole units from 10 up."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if round(value) < 1024 or unit == "TB":
            break
    return f"{value:.1f} {unit}" if round(value, 1) < 10 else f"{round(value)} {unit}"
