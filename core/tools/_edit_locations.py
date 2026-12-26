"""Shared edit locations, poststate checks, and line geometry."""

from __future__ import annotations

import re
from dataclasses import replace
from os.path import commonprefix
from typing import NamedTuple

from core.tools._patch_syntax import _Hunk
from core.tools.arguments import (
    TEXT_LINE_BREAK,
    count_line_breaks,
    split_text_lines,
    strip_line_number_gutters,
)
from core.tools.fuzzy_match import (
    AmbiguousFuzzyMatch,
    FuzzyReplacement,
    dominant_line_ending,
    replace_fuzzy,
)
from core.tools.tools import JsonObject

type _Found = FuzzyReplacement | AmbiguousFuzzyMatch | None


class DeviationNote(str):
    """A note that the change landed on text other than the call's copy.

    It names lines that read differently, respelled words or the occurrence a
    repeated text chose. A result that carries one shows the changed region as
    it now reads, since the written text is not what the call sent.
    """


class AlreadyApplied(str):
    """Why a text replacement changed nothing: its new text already stands in the file."""


def _deviations(notes: list[str]) -> list[str]:
    return [DeviationNote(note) for note in notes]


_GUTTER_WARNING = "Removed read-output line-number prefixes before applying the change."
_BREAK = TEXT_LINE_BREAK
_GUTTER = re.compile(r"^\s*[1-9][0-9]*(?::[1-9][0-9]*)?\|")


def line_ending(content: str) -> str:
    """Return the line ending most lines of ``content`` use, else LF."""
    return dominant_line_ending(content) or "\n"


def file_excerpt(lines: list[str], first: int, last: int) -> JsonObject:
    """Return file lines ``first``-``last`` (1-based) as a report candidate.

    Each line is cut at 240 characters; a cut line names where ``read`` continues it.
    """
    shown = lines[first - 1 : last]
    return {
        "line": first,
        "text": "\n".join(line[:240] for line in shown),
        "truncated": any(len(line) > 240 for line in shown),
        "continuations": [
            {"offset": f"{number}:241", "limit": 1}
            for number, line in enumerate(shown, first)
            if len(line) > 240
        ],
    }


# --- Matching helpers ------------------------------------------------------------------


def _poststate(
    content: str, new: str, *, whole_lines: bool = False, eof: bool = False, first: bool = False
) -> _Found:
    """Recognize written text without treating requested whitespace as a copy error."""
    found = replace_fuzzy(
        content,
        new,
        new,
        replace_all=False,
        whole_lines=whole_lines,
        at_eof=eof,
        first=first,
        typographic=True,
        whitespace=False,
    )
    # A substring starting inside indentation does not prove the requested
    # indentation: dedenting a first line must not count as already applied.
    if isinstance(found, FuzzyReplacement):
        start = found.before_spans[0][0]
        lead = content[
            max(content.rfind("\n", 0, start), content.rfind("\r", 0, start)) + 1 : start
        ]
        if lead and not lead.strip():
            return None
    return found


def _covers_lines(content: str, new: str, start: int, end: int) -> bool:
    """Whether ``new``, standing at ``content[start:end]``, covers whole lines.

    Text beside it on its first or last line (trailing spaces aside) is text an
    edit that wrote ``new`` there would have replaced, so part of a line does
    not show that the edit was made: ``x;"`` stands in ``x;")`` whether or not
    ``(x;")`` became ``x;"`` (Swarm run 2026-10-20). A ``new`` that starts or
    ends with a line break covers its lines from or to that break.
    """
    if not (start == 0 or content[start - 1] in "\r\n" or new.startswith(("\n", "\r"))):
        return False
    if new.endswith(("\n", "\r")):
        return True
    after = _BREAK.search(content, end)
    return not content[end : after.start() if after else len(content)].strip()


def _new_text_line(content: str, new: str) -> int | None:
    """Return the line where ``new`` first stands as whole lines, else ``None``.

    Spacing and indentation must match, as for ``_poststate``.
    """
    found = replace_fuzzy(content, new, new, replace_all=True, typographic=True, whitespace=False)
    if not isinstance(found, FuzzyReplacement):
        return None
    for start, end in found.before_spans:
        if _covers_lines(content, new, start, end):
            return count_line_breaks(content, 0, start) + 1
    return None


def _match(
    content: str,
    old: str,
    new: str,
    *,
    eof: bool = False,
    first: bool = False,
) -> _Found:
    """Match ``old`` as whole lines precisely; an empty ``old`` is one blank line."""
    if old == "":
        positions = []
        offset = 0
        for line, (text, ending) in enumerate(_line_parts(content), 1):
            if text == "" and (not eof or offset + len(ending) == len(content)):
                positions.append((offset, line))
            offset += len(text) + len(ending)
        if not positions:
            return None
        if len(positions) > 1 and not first:
            return AmbiguousFuzzyMatch(
                len(positions),
                [line for _, line in positions],
                tuple((start, start) for start, _ in positions),
            )
        start, line = positions[0]
        return FuzzyReplacement(
            content[:start] + new + content[start:],
            line,
            line,
            1,
            "exact",
            ((start, start),),
            ((start, start + len(new)),),
        )
    return replace_fuzzy(
        content,
        old,
        new,
        replace_all=False,
        whole_lines=True,
        at_eof=eof,
        typographic=True,
        first=first,
    )


def _match_hunk(window: str, hunk: _Hunk, *, first: bool = False) -> _Found:
    return _match(window, _hunk_text(hunk, " -"), _hunk_text(hunk, " +"), eof=hunk.eof, first=first)


def _has_continuation_gutter(text: str) -> bool:
    """A copied fragment at N:C cannot identify a whole line elsewhere."""
    return any(
        re.match(r"^\s*\d+:\d+\|", line) and strip_line_number_gutters(line) is not None
        for line in split_text_lines(text)
    )


def _normalize_gutters(hunk: _Hunk) -> _Hunk | None:
    """Return the hunk with read gutters stripped, or ``None`` when they do not fit.

    Locators may mix raw lines with copied gutters. Only a unique whole-line
    match against the current file authorizes this recovery.
    """
    old = "\n".join(text for prefix, text in hunk.lines if prefix in " -")
    if strip_line_number_gutters(old) is None:
        return None
    lines = []
    for prefix, text in hunk.lines:
        stripped = strip_line_number_gutters(text)
        if stripped is not None and _has_continuation_gutter(text):
            return None
        lines.append((prefix, text if stripped is None else stripped))
    return replace(hunk, lines=lines)


def _located_by_gutters(hunk: _Hunk) -> bool:
    """Whether unchanged or removed lines carry read gutters; added lines never locate."""
    return any(_GUTTER.match(text) for prefix, text in hunk.lines if prefix in " -")


def _inline_context_identifies(content: str, old: str, new: str) -> bool:
    """Identify a single-line replacement by two retained, unique text anchors."""
    if "\n" in old or "\n" in new:
        return False
    prefix = commonprefix((old, new))
    suffix = commonprefix((old[len(prefix) :][::-1], new[len(prefix) :][::-1]))[::-1]
    # Syntax/indentation alone cannot identify a target. Both sides must retain
    # substantive text, and together they must select exactly one current line.
    if any(
        len(anchor.strip()) < 4 or not re.search(r"\w{3}", anchor) for anchor in (prefix, suffix)
    ):
        return False
    candidates = [
        line
        for line in split_text_lines(content)
        if line.startswith(prefix) and line.endswith(suffix)
    ]
    return candidates == [new]


def _beside_additions(lines: list[tuple[str, str]], index: int) -> bool:
    """Tell whether the unchanged line at ``index`` can be an added line missing its +.

    It can when it is between + lines, or when a + line is right next to it.
    """
    return _between_additions(lines, index) or any(
        0 <= i < len(lines) and lines[i][0] == "+" for i in (index - 1, index + 1)
    )


def _between_additions(lines: list[tuple[str, str]], index: int) -> bool:
    """Whether unchanged lines alone separate the line at ``index`` from + lines on both sides."""
    before = index - 1
    while before >= 0 and lines[before][0] == " ":
        before -= 1
    after = index + 1
    while after < len(lines) and lines[after][0] == " ":
        after += 1
    return before >= 0 and after < len(lines) and lines[before][0] == lines[after][0] == "+"


class EditSpan(NamedTuple):
    """The outer bounds of a splice, with character offsets in each file version."""

    start: int
    old_end: int
    new_end: int

    def changed_region(self, before: str, after: str) -> EditSpan | None:
        """Exclude unchanged context and preserve the cursor for repeated text.

        For an insertion or deletion of repeated bytes, the common prefix can
        extend past the matched region. Start comparing at the splice and keep
        as much prefix as possible before trimming the known equal suffix.
        """
        start, old_end, new_end = self
        limit = old_end if old_end == new_end else min(len(before), len(after))
        while start < limit and before[start] == after[start]:
            start += 1
        if start == old_end == new_end:
            return None
        suffix = min(len(before) - old_end, min(len(before), len(after)) - start)
        old_end, new_end = len(before) - suffix, len(after) - suffix
        while old_end > start and new_end > start and before[old_end - 1] == after[new_end - 1]:
            old_end -= 1
            new_end -= 1
        return EditSpan(start, old_end, new_end)


class PlacedEdit(NamedTuple):
    text: str
    notes: list[str]
    span: EditSpan | None = None


def _line_parts(content: str) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    start = 0
    for match in _BREAK.finditer(content):
        parts.append((content[start : match.start()], match.group()))
        start = match.end()
    if start < len(content):
        parts.append((content[start:], ""))
    return parts


def _hunk_text(hunk: _Hunk, prefixes: str) -> str:
    return "\n".join(text for prefix, text in hunk.lines if prefix in prefixes)


def _hint_text(hint: str) -> str:
    """Show a context hint in one line; a multi-line context block by its first line."""
    first, _, rest = hint.partition("\n")
    return first[:120] + (" ..." if rest or len(first) > 120 else "")


def _loose(text: str) -> str:
    return " ".join(text.split())
