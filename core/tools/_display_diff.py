"""Bounded line diffs of changed files for Tool detail presentation.

A file change is presentation-only display metadata, like display facts: it
never enters the Model-facing result. Accessors render it as a diff with line
numbers. Every change in one call shares one line budget, so a large rewrite
cannot bloat the persisted Tool display.
"""

from __future__ import annotations

from collections.abc import Callable

from core.tools._line_diff import TextLineDiff, group_line_opcodes
from core.tools.contracts import JsonObject

MAX_DISPLAY_DIFF_LINES = 2000
MAX_DISPLAY_DIFF_LINE_LENGTH = 1000
DISPLAY_DIFF_CONTEXT_LINES = 3
DISPLAY_FILE_CHANGE_KINDS = frozenset({"created", "updated", "replaced", "deleted", "moved"})


def display_file_diff(
    path: str,
    change: str,
    before: str | None,
    after: str | None,
    *,
    destination: str | None = None,
    line_budget: int = MAX_DISPLAY_DIFF_LINES,
    mask: Callable[[str], str] | None = None,
    line_diff: TextLineDiff | None = None,
) -> JsonObject:
    """Return one file's diff as display metadata.

    ``None`` text means the file is absent on that side (``created`` or
    ``deleted``) or is not text; a non-text side yields ``binary`` without
    lines. ``added``/``removed`` count every changed line, while ``hunks``
    carry at most ``line_budget`` lines, each prefixed with ``+``, ``-`` or a
    space; ``omitted_lines`` counts the diff lines left out.
    """
    if change not in DISPLAY_FILE_CHANGE_KINDS:
        raise ValueError(f"Unsupported display file change: {change}")
    payload: JsonObject = {"path": path, "change": change}
    if destination:
        payload["destination"] = destination
    if change == "moved" and before == after:
        payload.update(added=0, removed=0, hunks=[])
        return payload
    absent_before = change == "created"
    absent_after = change == "deleted"
    if (before is None and not absent_before) or (after is None and not absent_after):
        payload.update(added=0, removed=0, hunks=[], binary=True)
        return payload

    before, after = before or "", after or ""
    raw = TextLineDiff(before, after) if line_diff is None else line_diff.for_text(before, after)
    visible = raw
    raw_counts = None
    if mask is not None:
        masked_before, masked_after = mask(before), mask(after)
        if (masked_before, masked_after) != (before, after):
            # Preserve actual edit counts even when one reference covers several lines.
            raw_counts = raw.counts
            visible = raw.for_text(masked_before, masked_after)
    old, new = visible.before.lines, visible.after.lines
    groups = group_line_opcodes(visible.opcodes, DISPLAY_DIFF_CONTEXT_LINES)
    added = removed = shown = omitted = 0
    hunks: list[JsonObject] = []
    for group in groups:
        lines: list[str] = []
        for tag, i1, i2, j1, j2 in group:
            removed += 0 if tag == "equal" else i2 - i1
            added += 0 if tag == "equal" else j2 - j1
            if tag == "equal":
                sides = [(" ", old, i1, i2, new, j1, j2)]
            else:
                sides = [("-", old, i1, i2, new, j1, j2), ("+", new, j1, j2, old, i1, i2)]
            for marker, source, start, stop, other, other_start, other_stop in sides:
                count = min(stop - start, max(0, line_budget - shown))
                for offset in range(count):
                    # Compare corresponding replacement lines. Where one side
                    # is longer, the shorter side's last ending is the baseline.
                    counterpart = (
                        other[min(other_start + offset, other_stop - 1)]
                        if tag == "replace"
                        else None
                    )
                    lines.append(marker + _display_line(source[start + offset], counterpart))
                shown += count
                omitted += stop - start - count
        if lines:
            first = group[0]
            hunks.append({"old_start": first[1] + 1, "new_start": first[3] + 1, "lines": lines})
    if raw_counts is not None:
        added, removed = raw_counts
    payload.update(added=added, removed=removed, hunks=hunks)
    if omitted:
        payload["omitted_lines"] = omitted
    return payload


def display_diff_line_count(change: JsonObject) -> int:
    """Return how many diff lines one display file change carries."""
    hunks = change.get("hunks")
    if not isinstance(hunks, list):
        return 0
    return sum(len(hunk.get("lines", ())) for hunk in hunks if isinstance(hunk, dict))


def _ending(line: str) -> str:
    if line.endswith("\n"):
        return "CRLF" if line.endswith("\r\n") else "LF"
    return "CR" if line.endswith("\r") else "no EOL"


def _display_line(line: str, counterpart: str | None) -> str:
    text = line.rstrip("\r\n")
    suffix = ""
    if counterpart is not None and (ending := _ending(line)) != _ending(counterpart):
        suffix = f" ⟨{ending}⟩"
    limit = MAX_DISPLAY_DIFF_LINE_LENGTH - len(suffix)
    if len(text) > limit:
        text = f"{text[: limit - 1]}…"
    return text + suffix
