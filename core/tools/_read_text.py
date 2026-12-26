"""Stream and count decoded file lines for read and command log windows.

Local files read as UTF-8 with replacement characters. A command's log holds
the bytes its programs wrote, and on Windows some write UTF-16 between the
UTF-8 of the others, so a log decodes run by run (``CommandOutputDecoder``), and its
lines say which of them held UTF-16 text.
"""

from __future__ import annotations

import codecs
import io
from bisect import bisect_right
from collections.abc import Iterable
from itertools import chain, repeat
from typing import IO, Any, override

from core.tools._command_decoding import CommandOutputDecoder, add_line_range
from core.tools._read_listing import ListingEntry as ListingEntry
from core.tools._read_listing import ListingStat as ListingStat
from core.tools._read_listing import render_directory_listing as render_directory_listing
from core.tools._read_windows import (
    _TEXT_STREAM_CHUNK_CHARACTERS,
    DEFAULT_LINE_LIMIT,
    MAX_FILE_BYTES,
    UTF8_BOM_BYTES,
    ReadPage,
    ReadPosition,
    _line_gutter,
    _past_line_end,
    _start_line,
    finalize_limited_text,
    plain_line_end,
    read_position,
)
from core.tools._read_windows import _truncate_utf8 as _truncate_utf8
from core.tools._read_windows import add_line_numbers as add_line_numbers
from core.tools._read_windows import parse_read_position as parse_read_position
from core.tools._read_windows import read_continuation as read_continuation
from core.tools._read_windows import render_text as render_text
from core.tools._read_windows import render_text_file as render_text_file
from core.tools._read_windows import render_text_page as render_text_page
from core.tools._read_windows import render_text_window as render_text_window
from core.tools._ssh_files import FileTarget
from core.tools.arguments import optional_int, split_text_lines
from core.tools.tools import JsonObject

# A cut-off read reports the file's line count when counting stays this cheap.
_LINE_COUNT_MAX_BYTES = 256 * 1024 * 1024
_COUNT_CHUNK_BYTES = 1024 * 1024

# A command's log (``CommandOutputDecoder``): the bytes one raw read takes.
_DECODING_CHUNK_BYTES = 64 * 1024
# A note names at most this many ranges of shown lines; more are summarized.
_NOTE_RANGES = 6


def _needs_bom_strip(encoding: str | None) -> bool:
    # These codecs already consume the signature. A second U+FEFF is content.
    return encoding not in ("utf-8-sig", "utf-16", "utf-32")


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

    def __init__(self, *, track_lines: bool = True) -> None:
        self._decoders: list[CommandOutputDecoder] = []
        self._track_lines = track_lines

    def open(self, resolved: FileTarget) -> _LogBytes:
        return self.decode(resolved.open("rb", buffering=0))

    def decode(self, raw: IO[bytes]) -> _LogBytes:
        decoder = CommandOutputDecoder(track_lines=self._track_lines, ansi_fallback=True)
        self._decoders.append(decoder)
        return _LogBytes(raw, decoder)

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


def _split_stream_fragments(
    text: str, *, final: bool = False
) -> tuple[Iterable[tuple[str, bool]], str]:
    """Split a bounded decoded chunk into line fragments without retaining a long line."""
    held_carriage_return = ""
    if not final and text.endswith("\r"):
        text = text[:-1]
        held_carriage_return = "\r"

    # Only the last fragment can be incomplete. Pair flags as the reader
    # consumes lines so a short page does not allocate a tuple per input line.
    lines = split_text_lines(text, keepends=True)
    if lines and not lines[-1].endswith(("\r", "\n")):
        tail = lines.pop()
        return chain(zip(lines, repeat(True)), ((tail, False),)), held_carriage_return
    return zip(lines, repeat(True)), held_carriage_return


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
    strip_bom = _needs_bom_strip(encoding)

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
            if ends_line:
                fragment = plain_line_end(fragment)
            required_character = position.character if source_line == position.line else 1
            skip_characters = max(required_character - source_character, 0)
            if skip_characters < len(fragment):
                selected_fragment = fragment[skip_characters:]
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
            if strip_bom:
                strip_bom = False
                if chunk.startswith("\ufeff"):
                    chunk = chunk[1:]
                    if not chunk:
                        continue
            chunk = held_carriage_return + chunk
            if source_line < position.line:
                # Count complete breaks in an entirely skipped chunk without
                # materializing its line fragments. Carry a trailing CR so
                # the next chunk can still complete a CRLF break.
                ends_in_cr = chunk.endswith("\r")
                complete = chunk[:-1] if ends_in_cr else chunk
                breaks = complete.count("\n") + complete.count("\r") - complete.count("\r\n")
                if source_line + breaks < position.line:
                    completed_source_lines += breaks
                    source_line += breaks
                    if breaks:
                        last_break = max(complete.rfind("\n"), complete.rfind("\r"))
                        source_character = len(complete) - last_break
                        current_source_line_has_content = source_character > 1
                    elif complete:
                        source_character += len(complete)
                        current_source_line_has_content = True
                    held_carriage_return = "\r" if ends_in_cr else ""
                    continue
            fragments, held_carriage_return = _split_stream_fragments(chunk)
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
            lf = chunk.count(b"\n")
            cr = chunk.count(b"\r")
            count += lf + cr
            if lf and cr:
                count -= chunk.count(b"\r\n")
            if last == b"\r" and chunk.startswith(b"\n"):
                count -= 1
            last = chunk[-1:]
    if size == len(UTF8_BOM_BYTES) and first == UTF8_BOM_BYTES and _needs_bom_strip(encoding):
        return 0
    if size and last not in (b"\n", b"\r"):
        count += 1
    return count
