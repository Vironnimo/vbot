"""Render bounded line windows for text, attachments, transcripts and extracted documents."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import accumulate

from core.tools.arguments import (
    LINE_NUMBER_GUTTER_SEPARATOR,
    TEXT_LINE_BREAK,
    count_line_breaks,
    optional_int,
    split_text_lines,
)
from core.tools.tools import JsonObject
from core.utils.text_pages import TEXT_PAGE_MAX_BYTES, TEXT_PAGE_MAX_LINES

MAX_FILE_BYTES = TEXT_PAGE_MAX_BYTES
DEFAULT_LINE_LIMIT = TEXT_PAGE_MAX_LINES
_TEXT_STREAM_CHUNK_CHARACTERS = 64 * 1024
# UTF-8 BOM that some Windows editors prepend; stripped on read so the model sees
# clean content (apply_patch preserves it on the round-trip).
UTF8_BOM_BYTES = b"\xef\xbb\xbf"


def read_continuation(offset: int | str) -> str:
    shown = json.dumps(offset)
    return f"Use offset={shown} to continue."


@dataclass(frozen=True)
class ReadPage:
    """Rendered content and its exact continuation, without parsing display text."""

    content: str
    next_offset: int | str | None = None
    search_incomplete: bool = False
    note: str | None = None
    invalid_utf8: bool = False

    def prefixed(self, text: str) -> ReadPage:
        return replace(self, content=text + self.content)

    def data(self) -> JsonObject:
        data: JsonObject = {"content": self.content}
        if self.next_offset is not None:
            data["next_offset"] = self.next_offset
        if self.search_incomplete:
            data["search_complete"] = False
        if self.note:
            data["note"] = self.note
        if self.invalid_utf8:
            data["invalid_utf8"] = True
        return data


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


def _after_breaks(text: str, count: int) -> int:
    """Locate the start of a page without splitting the skipped lines."""
    if not count:
        return 0
    # Each step counts breaks in half the remaining range. A CRLF counts
    # in the half containing its LF, even when the midpoint splits the pair.
    low, high = 0, len(text)
    while low + 1 < high:
        mid = (low + high) // 2
        breaks = count_line_breaks(text, low, mid)
        if breaks < count:
            low = mid
            count -= breaks
        else:
            high = mid
    return high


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
    if not text:
        return ReadPage("")
    total_lines = count_line_breaks(text) + int(not text.endswith(("\n", "\r")))

    start_line = _start_line(start_line, total_lines)
    start_index = start_line - 1
    if start_index >= total_lines:
        return ReadPage(
            f"[Offset {start_line} is beyond end of file "
            f"({total_lines} {'line' if total_lines == 1 else 'lines'}). Nothing to show.]"
        )
    line_start = _after_breaks(text, start_index)
    start = line_start + start_character - 1
    if start >= len(text) or TEXT_LINE_BREAK.search(text, line_start, start):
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

    # At most two source characters (CRLF) can render as one byte. Keep
    # enough to detect overflow even on an unbroken line or a huge limit.
    end = start + 2 * max(1, max_bytes + 1)
    lines = split_text_lines(text[start:end], keepends=True)
    if end < len(text) and len(lines) <= max_lines and not text.isascii():
        # UTF-8 encoding used to reject lone surrogates anywhere in the
        # requested lines. On malformed input let the exact range decide.
        try:
            for offset in range(end, len(text), _TEXT_STREAM_CHUNK_CHARACTERS):
                text[offset : offset + _TEXT_STREAM_CHUNK_CHARACTERS].encode("utf-8")
        except UnicodeEncodeError:
            lines = split_text_lines(text[start:], keepends=True)
    selected_lines = [plain_line_end(line) for line in lines[:max_lines]]
    requested_lines = min(max_lines, total_lines - start_index)
    line_limited = start_index + requested_lines < total_lines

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
        requested_lines=requested_lines,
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
    requested_lines: int | None = None,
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
        # The first hint reserves digits for the entire requested range,
        # including lines outside the bounded prefix we materialized.
        provisional_count = requested_lines or shown_line_count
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
            retained = min(provisional_count, shown_line_count)
            fitted_count = max(1, bisect_right(byte_ends, available_bytes, hi=retained))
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
