"""Return the requested source window to Python, without rendering a Model page."""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator, Sequence
from itertools import chain

from core.tools import _programmatic_results as bridge
from core.tools._read_listing import ListingEntry, _entry_name, _listing_order, _with_size
from core.tools._read_text import (
    _INVALID_UTF8,
    _TEXT_STREAM_CHUNK_CHARACTERS,
    ReadPosition,
    _LogDecoding,
    _needs_bom_strip,
    _open_text,
    _past_line_end,
    _split_stream_fragments,
    _start_line,
    count_lines,
    read_position,
)
from core.tools._ssh_files import FileTarget
from core.tools.arguments import optional_int
from core.tools.tools import JsonObject


class ReadTooLargeError(Exception):
    """The selected text alone already exceeds the bridge's envelope limit."""


class _Content:
    """Bound accumulation by encoded size, even for one unterminated line."""

    def __init__(self) -> None:
        self.buffer = io.StringIO()
        self.remaining = bridge.MAX_RESPONSE_BYTES
        self.invalid_utf8 = False

    def append(self, text: str) -> None:
        if _INVALID_UTF8 in text:
            self.invalid_utf8 = True
            text = text.replace(_INVALID_UTF8, "\ufffd")
        self.remaining -= len(text.encode("utf-8"))
        if self.remaining < 0:
            raise ReadTooLargeError
        self.buffer.write(text)


def read_path(resolved: FileTarget, arguments: JsonObject, *, command_log: bool) -> JsonObject:
    encoding = arguments.get("encoding")
    log = _LogDecoding(track_lines=False) if command_log and encoding is None else None
    position = read_position(arguments)
    if position.line < 0:
        total = count_lines(resolved, log=log, encoding=encoding) or 0
        position = ReadPosition(_start_line(position.line, total), position.character)

    def chunks() -> Iterator[str]:
        with _open_text(resolved, log, encoding) as handle:
            strip_bom = _needs_bom_strip(encoding)
            while chunk := handle.read(_TEXT_STREAM_CHUNK_CHARACTERS):
                if strip_bom:
                    chunk = chunk.removeprefix("\ufeff")
                    strip_bom = False
                yield chunk

    return window(chunks, position, arguments.get("limit"))


def read_text(text: str, arguments: JsonObject) -> JsonObject:
    """Apply the same selection to already extracted or transcribed text."""
    position = read_position(arguments)
    if position.line < 0:
        total = text.count("\n") + text.count("\r") - text.count("\r\n")
        if text and not text.endswith(("\r", "\n")):
            total += 1
        position = ReadPosition(_start_line(position.line, total), position.character)

    def chunks() -> Iterator[str]:
        size = _TEXT_STREAM_CHUNK_CHARACTERS
        for start in range(0, len(text), size):
            yield text[start : start + size]

    return window(chunks, position, arguments.get("limit"))


def window(
    chunks: Callable[[], Iterator[str]], position: ReadPosition, limit: int | None
) -> JsonObject:
    """Keep the original line endings, starting at an absolute source position."""
    output = _Content()
    data: JsonObject = {}
    number = 1
    skip = position.character - 1
    end = position.line + limit if limit is not None else None
    held = ""
    at_line = False
    for chunk in chain(chunks(), [None]):
        if number >= position.line and not skip and end is None:
            output.append(held + (chunk or ""))
            held = ""
            continue
        fragments, held = _split_stream_fragments(held + (chunk or ""), final=chunk is None)
        for text, complete in fragments:
            if end is not None and number >= end:
                data["next_offset"] = number
                break
            if number >= position.line:
                at_line = True
                if skip:
                    if complete and skip >= len(text) - int(text.endswith("\r\n")):
                        return _character_fallback(chunks, position, limit)
                    text, skip = text[skip:], max(0, skip - len(text))
                output.append(text)
            number += complete
        if "next_offset" in data:
            break
    if at_line and not output.buffer.tell():
        return _character_fallback(chunks, position, limit)
    if output.invalid_utf8:
        data["invalid_utf8"] = True
    data["content"] = output.buffer.getvalue()
    return data


def _character_fallback(
    chunks: Callable[[], Iterator[str]], position: ReadPosition, limit: int | None
) -> JsonObject:
    fallback = _past_line_end(position, limit)
    if isinstance(fallback, str):
        return {"content": "", "note": fallback}
    note, line, count = fallback
    return {**window(chunks, ReadPosition(line), count), "note": note.strip()}


def directory_data(
    entries: Sequence[ListingEntry],
    arguments: JsonObject,
    label: str,
    hidden: list[str] | None = None,
) -> JsonObject:
    position = read_position(arguments)
    if position.character != 1:
        raise ValueError(
            f"{label} is a directory: offset counts its entries, so send "
            f"offset={position.line} without a character."
        )
    listed = sorted(((_entry_name(entry), entry) for entry in entries), key=_listing_order)
    start = _start_line(position.line, len(listed)) - 1
    limit = optional_int(arguments.get("limit"), field_name="limit", minimum=1)
    end = min(start + limit, len(listed)) if limit else len(listed)
    output = _Content()
    for i in range(start, end):
        name, entry = listed[i]
        if i > start:
            output.append("\n")
        output.append(name if name.endswith("/") else _with_size(name, entry))
    data: JsonObject = {"content": output.buffer.getvalue()}
    if hidden:
        data["permission_denied"] = hidden
    if end < len(listed):
        data["next_offset"] = end + 1
    return data
