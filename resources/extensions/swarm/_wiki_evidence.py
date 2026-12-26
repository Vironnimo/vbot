"""Bounded excerpts and line coordinates for evidence in saved Wiki receipts."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Sequence
from difflib import SequenceMatcher

from ._store_values import Json

# A passage edit's evidence shows where its text meets the page and this many lines
# after it, within this many characters; a longer line keeps this many characters on
# each side of the change.
_SEAM_AFTER_LINES = 2
_SEAM_CHARS = 4000
_SEAM_LINE_CHARS = 400
_SEAM_CUT_CHARS = 150
# A restore's evidence shows its changed passage and the lines after it, within this
# many characters; a restore that changed nothing shows the page's start.
_EXCERPT_CHARS = 4000
_EXCERPT_AFTER_LINES = 2
_EXCERPT_AFTER_CHARS = 600
_EXCERPT_START_CHARS = 2000
_EXCERPT_START_LINES = 8
_LINE_BREAK = re.compile(r"\r\n|\n|\r")
# A line with its line break, if any.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+\Z")


def _shared_start(first: Sequence[str], second: Sequence[str]) -> int:
    """Return how many leading items, such as characters or lines, two sequences share."""

    return next(
        (
            index
            for index, (one, other) in enumerate(zip(first, second, strict=False))
            if one != other
        ),
        min(len(first), len(second)),
    )


def _changed_span(before: str, after: str) -> tuple[int, int]:
    """Return where ``after`` differs from ``before``: its start and its end in ``after``.

    Text both share at the start and at the end lies outside; a pure deletion
    yields an empty span at the place of the deleted text.
    """

    start = _shared_start(before, after)
    shared = 0
    room = min(len(before), len(after)) - start
    while shared < room and before[-1 - shared] == after[-1 - shared]:
        shared += 1
    return start, len(after) - shared


def _content_excerpt(content: str, changed: tuple[int, int] | None) -> Json:
    """Bounded evidence from the exact saved revision, retained in its replay receipt.

    For a change, it holds the whole changed passage and the lines after it, so a
    seam with text the change left in place shows: one update replaced eight table
    rows with ten, and the two old rows it left below went unnoticed while the
    excerpt ended after eight lines (Swarm run 2026-10-13).
    """

    starts = _line_starts(content)
    if changed is None:
        end = min(len(content), _EXCERPT_START_CHARS)
        if len(starts) > _EXCERPT_START_LINES:
            end = min(end, starts[_EXCERPT_START_LINES])
        return _excerpt(content, 0, 0, end)
    anchor = min(changed[0], len(content))
    line_start = starts[bisect_right(starts, anchor) - 1]
    # A long line must show the change, not just its unchanged start. Keep a little
    # preceding context and exact page coordinates.
    offset = max(line_start, anchor - 400)
    if offset == len(content) and content:
        offset = max(0, offset - 400)
    index = bisect_right(starts, offset) - 1
    changed_end = max(anchor, min(changed[1], len(content)))
    last = bisect_right(starts, max(anchor, changed_end - 1)) - 1
    after = last + 1 + _EXCERPT_AFTER_LINES
    end = starts[after] if after < len(starts) else len(content)
    end = min(end, changed_end + _EXCERPT_AFTER_CHARS, offset + _EXCERPT_CHARS)
    return _excerpt(content, index, offset, end)


def _line_starts(content: str) -> list[int]:
    """Return where each line of ``content`` starts; after a final line break, its end."""

    return [0, *(match.end() for match in _LINE_BREAK.finditer(content))]


def _line_count(content: str) -> int:
    """Return how many lines ``content`` holds; a final line break ends the last one."""

    starts = _line_starts(content)
    return len(starts) - (starts[-1] == len(content))


def _line_range(content: str, span: tuple[int, int], *, ends_line: bool = False) -> tuple[int, int]:
    """Return the first and last line of ``content`` that ``span`` touches.

    An empty span left by removing whole lines (the removed text ended a line, and
    the span starts one) touches none: its last line comes before its first.
    """

    starts = _line_starts(content)
    start, end = span
    first = bisect_right(starts, start)
    if end > start:
        return first, bisect_right(starts, end - 1)
    if ends_line and start in starts:
        return first, first - 1
    return first, first


def _seam(content: str, passages: list[Json]) -> Json | None:
    """Show where each passage edit's text meets the saved page.

    For each edit: the line before its first changed line, its first and last
    changed lines, and the lines after it, where text the edit left in place
    would meet it (Swarm run 2026-10-13). Lines between that hold the edit's
    new_text as sent appear only as their range: echoing them cost every
    passage edit its own text again (Swarm run 2026-10-20). Lines the page
    holds other than as sent appear in full. Long lines keep the text around
    the change; the whole seam keeps at most ``_SEAM_CHARS`` characters and
    then names the character offset to read on from.
    """

    starts = _line_starts(content)
    lines = [line.rstrip("\r\n") for line in _LINE.findall(content)]
    total = len(lines)
    # Each shown line with the columns its excerpt must keep, and the lines as sent.
    shown: dict[int, set[int]] = {}
    sent: set[int] = set()

    def show(line: int, column: int) -> None:
        if 1 <= line <= total:
            shown.setdefault(line, set()).add(column)

    for passage in passages:
        start, end = passage["changed"]
        first = bisect_right(starts, start)
        if end > start:
            last = bisect_right(starts, end - 1)
        else:
            last = first - 1 if passage["between"] else first
        show(first - 1, len(lines[first - 2]) if first >= 2 else 0)
        if last >= first:
            show(first, start - starts[first - 1])
            show(last, end - starts[last - 1])
        held, differs = _held_lines(content, passage, starts)
        for line in range(first + 1, last):
            if line in held:
                sent.add(line)
            else:
                show(line, differs.get(line, 0))
        for line in range(last + 1, last + 1 + _SEAM_AFTER_LINES):
            show(line, 0)
    if not shown:
        return None
    sent -= shown.keys()
    low, high = min(shown.keys() | sent), max(shown.keys() | sent)
    parts: list[Json] = []
    seam: Json = {"first": low, "last": high, "lines": total, "parts": parts}
    size = 0
    line = low
    while line <= high:
        if line not in shown:
            # A run of lines as sent, or of lines no edit touched.
            kind = "sent" if line in sent else "unchanged"
            end = line
            while end < high and end + 1 not in shown and (end + 1 in sent) == (kind == "sent"):
                end += 1
            parts.append({"lines": [line, end], "kind": kind})
            line = end + 1
            continue
        part = {"line": line, **_clip(lines[line - 1], shown[line])}
        cost = len(part.get("text", "")) + sum(len(piece) for _, piece in part.get("pieces", ()))
        if parts and size + cost > _SEAM_CHARS:
            parts.append({"lines": [line, high], "kind": "cut"})
            seam["offset"] = starts[line - 1]
            break
        parts.append(part)
        size += cost + 1
        line += 1
    return seam


def _held_lines(content: str, passage: Json, starts: list[int]) -> tuple[set[int], dict[int, int]]:
    """Return the page lines of a passage's text that hold its new_text as sent.

    Also return, for each line that differs from the line of new_text it
    replaced, the column where it first differs.
    """

    new_text = passage["new_text"]
    if new_text is None:
        return set(), {}
    start, end = passage["after"]
    first = bisect_right(starts, start)
    written = _LINE_BREAK.split(content[start:end])
    sent = _LINE_BREAK.split(new_text)
    if written == sent:
        return {first + index for index in range(len(written))}, {}
    held: set[int] = set()
    differs: dict[int, int] = {}
    matcher = SequenceMatcher(None, sent, written, autojunk=False)
    for tag, sent_start, sent_end, written_start, written_end in matcher.get_opcodes():
        for index in range(written_start, written_end):
            other = sent_start + index - written_start
            if tag == "equal":
                held.add(first + index)
            elif tag == "replace" and other < sent_end:
                differs[first + index] = _shared_start(written[index], sent[other])
    return held, differs


def _clip(text: str, columns: set[int]) -> Json:
    """Return a page line, or for a long one the text around each column it must keep."""

    if len(text) <= _SEAM_LINE_CHARS:
        return {"text": text}
    width = 2 * _SEAM_CUT_CHARS
    windows: list[list[int]] = []
    for column in sorted(columns):
        start = max(0, min(column - _SEAM_CUT_CHARS, len(text) - width))
        if windows and start <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], start + width)
        else:
            windows.append([start, start + width])
    return {"pieces": [[start, text[start:end]] for start, end in windows], "chars": len(text)}


def _excerpt(content: str, index: int, offset: int, end: int) -> Json:
    snippet = content[offset:end]
    return {
        "line": index + 1,
        "offset": offset,
        "content": snippet,
        "total_chars": len(content),
    }
