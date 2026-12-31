"""Page directory entries, retaining the name even when the size is unavailable."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Protocol

from core.tools._read_windows import (
    DEFAULT_LINE_LIMIT,
    MAX_FILE_BYTES,
    ReadPage,
    _start_line,
    read_position,
)
from core.tools.arguments import optional_int
from core.tools.tools import JsonObject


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
        line = _entry_line(name, entry)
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


def _listing_name(name: str) -> str:
    """Reserve leading quotes for JSON and size suffixes for actual metadata."""
    raw = name.removesuffix("/")
    if (
        not raw.isprintable()
        or raw.startswith('"')
        or re.search(r"  [0-9]+(?:\.[0-9])? [KMGT]?B\Z", raw)
    ):
        return json.dumps(raw) + ("/" if name.endswith("/") else "")
    return name


def _entry_line(name: str, entry: ListingEntry) -> str:
    name = _listing_name(name)
    if name.endswith("/"):
        return name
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
