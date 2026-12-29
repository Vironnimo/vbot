"""Model-facing apply_patch results: what changed, what failed, and what to send next.

A result is plain text in ``data.content``. Each changed file reads as one
section; an Update names the lines it changed. It shows those regions as they
are now, numbered like ``read`` output, only where the Agent cannot know them
from its own call: when the written text deviates from the call's copy
(``DeviationNote``), when it removed lines, which leave nothing to name in the
file as it is now, and in a partial result, whose resent changes build on
them. Failures show the closest current text with line numbers. A call in which
nothing applied is a failure envelope with the same failure text.

The user reads the call through its display instead: the changed files' diffs
and one notice per note, warning and failed change, without the text the next
call needs. An ``error`` notice in a successful call's display marks it as
partial for the WebUI.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Literal

from core.tools._change_preview import _PREVIEW_CONTEXT_LINES, _change_preview
from core.tools._edit_engine import DeviationNote
from core.tools._line_diff import TextLineDiff, line_opcodes
from core.tools._patch_syntax import _EditRef, quoted
from core.tools.arguments import LINE_NUMBER_GUTTER_SEPARATOR
from core.tools.model_names import model_tool_name
from core.tools.syntax_check import warning_for_edited_file, warning_for_written_file
from core.tools.tools import JsonObject, ToolContext, tool_failure, tool_success

_FAILED = {"failed", "skipped", "partial"}
_NOT_FOUND_CODES = {"text_not_found", "context_not_found", "line_numbered_content"}
_AMBIGUOUS_CODES = {"ambiguous_match", "ambiguous_context"}
# An Update names at most this many changed places before counting the rest.
_NAMED_PLACES = 5
# A written line with this many escaped line breaks followed by indentation, the
# first outside a quoted string, holds code that was meant as lines of its own: one
# write put about 220 lines of Python behind a comment on one line (Sessions,
# 2026-10-13). Data files escape line breaks in strings as a rule.
_ESCAPED_BREAK = re.compile(r"(?<!\\n)((?:\\n)+)(?=[ \t]{2,}\S)")
_ESCAPED_BREAKS = 5
_ESCAPED_BREAK_SUFFIXES = frozenset({".json", ".jsonl", ".ipynb"})
_ESCAPED_BREAK_LINES = 3
# The leads of a partial result: apply_patch's change counts, edit's edit numbers.
_PARTIAL_LEAD = re.compile(
    r"\d+ of \d+ changes (?:fully )?applied|Edits? \d[-\d, and]* (?:was|were) "
    r"(?:applied; edits? \d|written but not confirmed)"
)
_FILE_HEADS = ("Created ", "Replaced the content of ", "Deleted ", "Moved ", "Updated ")

type EditOutcome = Literal["applied", "partial", "unchanged"]


@dataclass
class _StepResult:
    """One write and the replacement requests it covers, in input order.

    A write can succeed while some edits fail or do nothing. Its own error
    (for example a failed readback) is separate from those individual failures.
    """

    action: str
    path: str
    where: str
    edits: tuple[_EditRef, ...] = ()
    status: Literal["applied", "already_applied", "unchanged", "failed", "partial", "skipped"] = (
        "failed"
    )
    note: str = ""
    error: JsonObject = field(default_factory=dict)
    failures: dict[_EditRef, JsonObject] = field(default_factory=dict)
    unchanged: dict[_EditRef, str] = field(default_factory=dict)

    def fail(
        self, error: JsonObject, *, status: Literal["failed", "partial", "skipped"] = "failed"
    ) -> None:
        self.status = status
        # Path resolution can supply the same error to several steps. Each
        # step adds its own context without changing any other edit's report.
        self.error = error.copy()

    @property
    def failed(self) -> bool:
        return self.status in _FAILED

    @property
    def single_edit(self) -> _EditRef:
        (edit,) = self.edits
        return edit

    @property
    def written_edits(self) -> list[int]:
        if self.status not in {"applied", "partial"}:
            return []
        return [
            edit.number
            for edit in self.edits
            if edit not in self.failures and edit not in self.unchanged
        ]


@dataclass
class _FileReport:
    """One file's net effect in a call, as the Model reads it."""

    label: str
    kind: str  # created, replaced, updated, deleted or moved
    destination: str | None = None
    preview: list[str] = field(default_factory=list)
    places: str = ""
    # Removed lines leave nothing in the file to see, so their regions are shown.
    removed: bool = False
    line_count: int = 0
    notes: list[str] = field(default_factory=list)
    syntax_warning: str | None = None
    programmatic: bool = False


def _gutter(number: int | str, text: str) -> str:
    return f"{number}{LINE_NUMBER_GUTTER_SEPARATOR} {text}"


def _after_preview(change: TextLineDiff) -> list[str]:
    """Return the changed regions of ``after`` with line numbers."""
    before, after = change.before.text, change.after.text
    old_starts, new_starts = change.before.offsets, change.after.offsets
    changes: list[list[int]] = []
    for tag, i1, i2, j1, j2 in change.opcodes:
        if tag == "equal":
            continue
        # Changes whose shown surroundings would touch or overlap read as one region.
        if changes and j1 - changes[-1][3] <= 2 * _PREVIEW_CONTEXT_LINES:
            changes[-1][1], changes[-1][3] = i2, j2
        else:
            changes.append([i1, i2, j1, j2])
    before_spans, after_spans = [], []
    for i1, i2, j1, j2 in changes:
        a, b, c, d = old_starts[i1], old_starts[i2], new_starts[j1], new_starts[j2]
        # Locate the changed characters inside a long line, not its first 240 characters.
        while a < b and c < d and before[a] == after[c]:
            a += 1
            c += 1
        while b > a and d > c and before[b - 1] == after[d - 1]:
            b -= 1
            d -= 1
        before_spans.append((a, b))
        after_spans.append((c, d))
    regions, omitted_regions = _change_preview(
        change.before, change.after, tuple(before_spans), tuple(after_spans)
    )
    lines: list[str] = []
    places = "place" if omitted_regions == 1 else "places"
    for index, region in enumerate(regions):
        if index:
            lines.append(
                f"-- ({omitted_regions} more changed {places} not shown)"
                if omitted_regions
                else "--"
            )
        shown = list(region["after"])
        omitted = region.get("after_omitted_lines", 0)
        if omitted:
            middle = len(shown) // 2
            shown[middle:middle] = [f"[{omitted} lines not shown]"]
        lines.extend(shown)
    return lines


def _changed_places(change: TextLineDiff, *, programmatic: bool) -> tuple[str, bool]:
    """Name the changed lines, such as ``lines 4, 12-13; removed line 7``.

    Changed and added lines carry their numbers in ``after``. Removed lines carry
    their numbers in ``before``, as the Agent last read them, since no line of
    ``after`` shows a removal. Also return whether any line was removed.
    """
    if not change.after.lines:
        return "now empty", False

    def add(spans: list[list[int]], first: int, last: int) -> None:
        if spans and first <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], last)
        else:
            spans.append([first, last])

    changed: list[list[int]] = []
    removed: list[list[int]] = []
    shortened: list[list[int]] = []
    for tag, i1, i2, j1, j2 in change.opcodes:
        if tag == "equal":
            continue
        if tag == "delete":
            add(removed, i1 + 1, i2)
            continue
        add(changed, j1 + 1, j2)
        if i2 - i1 > j2 - j1:
            # A rewrite cannot tell us which of its old lines became the new ones.
            add(shortened, i1 + 1, i2)
    named = 0
    parts: list[str] = []
    for lead, spans in (("", changed), ("removed ", removed), ("replaced ", shortened)):
        shown = spans if programmatic else spans[: _NAMED_PLACES - named]
        if not shown:
            continue
        named += len(shown)
        single = len(spans) == 1 and spans[0][0] == spans[0][1]
        numbers = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in shown)
        parts.append(lead + ("line " if single else "lines ") + numbers)
    text = "; ".join(parts)
    omitted = len(changed) + len(removed) + len(shortened) - named
    if omitted:
        text += f" and {omitted} more places"
    return text, bool(removed or shortened)


def file_report(
    path: PurePath,
    label: str,
    kind: str,
    before: str | None,
    after: str | None,
    *,
    destination: str | None = None,
    mask: Callable[[str], str],
    change: TextLineDiff,
    programmatic: bool,
) -> _FileReport:
    """Describe one file's net effect; ``None`` text means absent or not text."""
    report = _FileReport(label, kind, destination, programmatic=programmatic)
    if kind == "deleted":
        return report
    if kind in {"created", "replaced"}:
        text = after or ""
        lines = change.after.lines
        report.line_count = len(lines)
        warning = warning_for_written_file(path, text) if after is not None else None
        report.syntax_warning = warning
        if _may_have_escaped_breaks(path, text):
            report.notes.extend(_escaped_breaks(enumerate(lines, 1), programmatic=programmatic))
        return report
    if before is None or after is None or before == after:
        return report
    if not programmatic:
        report.preview = _after_preview(change.for_text(mask(before), mask(after)))
    report.places, report.removed = _changed_places(change, programmatic=programmatic)
    report.syntax_warning = warning_for_edited_file(path, before, after)
    if _may_have_escaped_breaks(path, after):
        # Warnings concern changed text, not changes that only affected its ending.
        old_lines = [line.rstrip("\r\n") for line in change.before.lines]
        new_lines = [line.rstrip("\r\n") for line in change.after.lines]
        written = [
            (number + 1, new_lines[number])
            for tag, _, _, first, last in line_opcodes(old_lines, new_lines)
            if tag != "equal"
            for number in range(first, last)
        ]
        report.notes.extend(_escaped_breaks(written, programmatic=programmatic))
    return report


def _may_have_escaped_breaks(path: PurePath, text: str) -> bool:
    return "\\n" in text and path.suffix.casefold() not in _ESCAPED_BREAK_SUFFIXES


def _escaped_breaks(lines: Iterable[tuple[int, str]], *, programmatic: bool) -> list[str]:
    """Note written lines that hold many escaped line breaks outside a string.

    The text is written as sent; the note says that the text after the first
    escaped break stays on that line.
    """
    found: list[tuple[int, int]] = []
    for number, line in lines:
        breaks = _ESCAPED_BREAK.finditer(line)
        first = next(breaks, None)
        if first is None or _in_string(line[: first.start()]):
            continue
        # A run of blank lines counts once per literal \n, not once per match.
        count = (len(first[1]) + sum(len(match[1]) for match in breaks)) // 2
        if count >= _ESCAPED_BREAKS:
            found.append((number, count))
    if not found:
        return []
    shown = found if programmatic else found[:_ESCAPED_BREAK_LINES]
    numbers = [str(number) for number, _ in shown]
    if len(found) > len(shown):
        numbers.append(f"{len(found) - _ESCAPED_BREAK_LINES} more")
    where = (
        f"Line {numbers[0]} holds"
        if len(found) == 1
        else f"Lines {', '.join(numbers[:-1])} and {numbers[-1]} hold"
    )
    count = sum(breaks for _, breaks in found)
    return [
        f"{where} {count} \\n sequences followed by indentation, outside a string, so the "
        "text after them stays on that line. If they stand for line breaks, write real "
        "line breaks."
    ]


def _in_string(lead: str) -> bool:
    """Say whether the end of ``lead``, the start of a line, is inside a quoted string.

    A ``#`` or ``//`` outside a string starts a comment, whose quotes open nothing.
    """
    quote = None
    index = 0
    while index < len(lead):
        character = lead[index]
        if quote is not None:
            if character == "\\":
                index += 1
            elif character == quote:
                quote = None
        elif character in "\"'`":
            quote = character
        elif character == "#" or lead.startswith("//", index):
            return False
        index += 1
    return quote is not None


def _file_text(report: _FileReport, *, partial: bool) -> str:
    """Render one file's section; an Update shows its regions only where needed."""
    plural = "" if report.line_count == 1 else "s"
    size = f"{report.line_count} line{plural}" if report.line_count else "empty"
    shown = not report.programmatic and (
        partial or report.removed or any(isinstance(note, DeviationNote) for note in report.notes)
    )
    places = f" ({report.places})" if report.places else ""
    if report.kind == "created":
        lines = [f"Created {report.label} ({size})."]
    elif report.kind == "replaced":
        lines = [f"Replaced the content of {report.label} ({size})."]
    elif report.kind == "deleted":
        lines = [f"Deleted {report.label}."]
    elif report.kind == "moved" and (report.preview or report.programmatic and report.places):
        head = f"Updated {report.label}{places} and moved it to {report.destination}"
        lines = [f"{head}:", *report.preview] if shown else [f"{head}."]
    elif report.kind == "moved":
        lines = [f"Moved {report.label} to {report.destination}."]
    elif shown:
        lines = [f"Updated {report.label}{places}:", *report.preview]
    else:
        lines = [f"Updated {report.label}{places}."]
    lines.extend(f"Note: {note}" for note in dict.fromkeys(report.notes))
    if report.syntax_warning:
        lines.append(f"Warning: {report.syntax_warning}")
    return "\n".join(lines)


def _excerpts(candidates: list[JsonObject], path: str | None = None) -> list[str]:
    """Render file excerpts with line numbers; touching or overlapping ones merge.

    A candidate with a ``character`` past 1 is a window inside one long line:
    it stands alone, numbered ``line:character`` as ``read`` continues a line.
    Read continuations cover only text that no excerpt shows.
    """
    # Each group: the character its first line starts at, and its lines.
    groups: list[tuple[int, dict[int, str]]] = []
    complete: set[int] = set()
    ordered = sorted(
        candidates, key=lambda item: (int(item["line"]), int(item.get("character", 1)))
    )
    for candidate in ordered:
        start = int(candidate["line"])
        lines = dict(enumerate(candidate["text"].split("\n"), start))
        if int(candidate.get("character", 1)) > 1:
            groups.append((int(candidate["character"]), lines))
            continue
        cut = {line for line, character in _continuations(candidate) if character > 1}
        complete.update(set(lines) - cut)
        if groups and groups[-1][0] == 1 and start <= max(groups[-1][1]) + 1:
            # Every excerpt line starts at its line's start; the longest shows the most.
            for number, text in lines.items():
                groups[-1][1][number] = max(groups[-1][1].get(number, ""), text, key=len)
        else:
            groups.append((1, lines))
    rendered: list[str] = []
    for index, (character, group) in enumerate(groups):
        if index:
            rendered.append("--")
        for number in sorted(group):
            label = f"{number}:{character}" if character > 1 and number == min(group) else number
            rendered.append(_gutter(label, group[number]))
    # How much of each line the excerpts show from its start without a gap.
    shown: dict[int, int] = {}
    for character, group in sorted(groups, key=lambda item: item[0]):
        for number, text in group.items():
            first = character if number == min(group) else 1
            if first <= shown.get(number, 0) + 1:
                shown[number] = max(shown.get(number, 0), first - 1 + len(text))
    windows = []
    for candidate in candidates:
        for (line, character), item in zip(
            _continuations(candidate), candidate.get("continuations", []), strict=True
        ):
            end = line + int(item["limit"])
            while line < end and line in complete:
                line, character = line + 1, 1
            if line < end:
                windows.append((line, max(character, shown.get(line, 0) + 1), end))
    continuations: list[tuple[int, int, int]] = []
    for line, character, end in sorted(windows):
        if continuations and line < continuations[-1][2]:
            first, first_character, last_end = continuations[-1]
            continuations[-1] = (first, first_character, max(last_end, end))
        else:
            continuations.append((line, character, end))
    if path and continuations:
        read = model_tool_name("read")
        calls = [
            f"{read}(path={json.dumps(path, ensure_ascii=False)}, "
            f'offset="{line}:{character}", limit={end - line})'
            for line, character, end in continuations
        ]
        rendered.append("Excerpt truncated. Continue with " + "; ".join(calls) + ".")
    elif continuations or any(
        candidate.get("truncated") and not candidate.get("continuations")
        for candidate in candidates
    ):
        rendered.append("Excerpt truncated.")
    return rendered


def _continuations(candidate: JsonObject) -> list[tuple[int, int]]:
    """Return a candidate's read continuations as (line, character) positions."""
    positions = []
    for item in candidate.get("continuations", []):
        line, _, character = str(item["offset"]).partition(":")
        positions.append((int(line), int(character or 1)))
    return positions


def _difference_text(difference: JsonObject, after: str = "") -> list[str]:
    """Name the first differing line; ``after`` names the earlier edits its text has."""
    source = "old_string" if difference["source"] == "old_string" else "the patch"
    # A line between + lines without a + prefix reads as unchanged; the report
    # names that reading, since the copy is often an added line missing its +.
    unprefixed = (
        [
            "That patch line has no + prefix, so it must already be in the file there; "
            "if it is new, start it with +."
        ]
        if difference.get("unprefixed")
        else []
    )
    if difference.get("break"):
        return [_break_text(difference, source, after), *unprefixed]
    if side := difference.get("reminder_tag"):
        angle, escaped = "'<' (U+003C)", "the four characters '&lt;'"
        held, sent = (angle, escaped) if side == "file" else (escaped, angle)
        file = f"After {after}, the file" if after else "The file"
        return [
            f"First difference at line {difference['line']}, character {difference['character']}. "
            f"{file} has {held} where the patch has {sent}. "
            "Tool output shows both as '&lt;' at the start of a system-reminder tag. "
            "Match the file in context and - lines. In + lines, use the spelling you want.",
            *unprefixed,
        ]
    # A copy that starts or ends inside a line keeps the file's whitespace at its line breaks.
    spacing = (
        f"only the whitespace at the {difference['spacing']} of the line differs"
        if difference.get("spacing")
        else ""
    )
    # Both sides in the same quotes, so a ' for a " shows where it stands.
    quote = (
        '"'
        if any("'" in difference[key] for key in ("file", "copy"))
        and not any('"' in difference[key] for key in ("file", "copy"))
        else "'"
    )
    if not difference.get("truncated"):
        # The character shows where in the line to look, such as at a ' for a ".
        place = f"line {difference['line']}, character {difference['character']}"
        held = f": after {after}, {place}, reads" if after else f", {place}: the file has"
        return [
            f"First difference{held} {quoted(difference['file'], quote)} "
            f"where {source} has {quoted(difference['copy'], quote)}"
            + (f"; {spacing}." if spacing else "."),
            *unprefixed,
        ]
    if spacing:
        unprefixed = [f"{spacing[0].upper()}{spacing[1:]}.", *unprefixed]
    place = f"after {after}, line" if after else "file line"
    lines = [
        f"First difference, {place} {difference['line']}, "
        f"character {difference['character']}; copied line {difference['copy_line']}, "
        f"character {difference['copy_character']} (excerpts truncated):"
    ]
    copy_label = "old_string" if source == "old_string" else "The patch"
    marks = []
    for key, label in (("file", "Line" if after else "File"), ("copy", copy_label)):
        start = difference[f"{key}_start"]
        end = start + len(difference[key]) - 1
        index = difference["character" if key == "file" else "copy_character"] - start
        char = difference[key][index : index + 1]
        marks.append(quoted(char) if char else "end of line")
        lines.append(
            f"{label} characters {start}-{end}: {quoted(difference[key], quote)}"
            if difference[key]
            else f"{label} character {start}: end of line."
        )
    if not spacing and marks[0] != marks[1]:
        where = f"after {after}" if after else "in the file"
        lines.append(f"At the mismatch: {marks[0]} {where}, {marks[1]} in {source}.")
    return [*lines, *unprefixed]


def _break_text(difference: JsonObject, source: str, after: str) -> str:
    """Name a first difference that is a line break in another place."""
    line, before, then = difference["line"], difference["before"], difference["after"]
    kind = difference["break"]
    if kind == "file":
        if after:
            return (
                f"First difference: after {after}, line {line} breaks after {quoted(before)}; "
                f"{source} continues it with {quoted(then)}."
            )
        return (
            f"First difference, line {line}: the file breaks this line after {quoted(before)}; "
            f"{source} continues it with {quoted(then)}."
        )
    if kind == "copy":
        if after:
            return (
                f"First difference: {source} breaks the line after {quoted(before)}; "
                f"after {after}, line {line} continues it with {quoted(then)}."
            )
        return (
            f"First difference, line {line}: {source} breaks this line after {quoted(before)}; "
            f"the file continues it with {quoted(then)}."
        )
    held = f"after {after}, line {line} has" if after else f"line {line} of the file has"
    return (
        f"First difference: {source} starts a line with {quoted(then)}, which {held} "
        f"after {quoted(before)}."
    )


def _read_hint(error: JsonObject) -> str:
    """Name the read call that shows the file, after a space; empty without a path."""
    if not error.get("path_label") or not error.get("can_read", True):
        return ""
    path_arg = json.dumps(error["path_label"], ensure_ascii=False)
    return f" {model_tool_name('read')}(path={path_arg}) shows its current content."


def _written_text(error: JsonObject, shown: set[int]) -> list[str]:
    """Name the earlier edits of the call that wrote lines the failure shows.

    The edit that ``replaced_by`` names replaced the failed edit's old text.
    """
    parts: list[tuple[_EditRef, str]] = []
    for edit, first, last in error.get("written") or []:
        if shown.intersection(range(first, last + 1)):
            lines = f"line {first}" if first == last else f"lines {first}-{last}"
            parts.append((edit, lines))
    sentences = []
    replaced: _EditRef | None = error.get("replaced_by")
    if replaced is not None:
        wrote = "".join(f" and wrote {lines}" for edit, lines in parts if edit == replaced)
        parts = [part for part in parts if part[0] != replaced]
        # Written with the call's other changes, that edit stays; else they go together.
        fix = (
            f"to change that text again, use what {replaced.short} wrote as old_string"
            if error.get("replaced_kept")
            else "merge the two edits into one"
        )
        sentences.append(
            f"{replaced.short.capitalize()} of this call already replaced this "
            f"old_string{wrote}; {fix}."
        )
    if parts:
        (edit, lines), *rest = parts
        sentence = f"{edit.short.capitalize()} of this call wrote {lines}"
        sentences.append(
            sentence + "".join(f"; {other.short} wrote {more}" for other, more in rest) + "."
        )
    return sentences


def _span(first: int, last: int) -> str:
    return f"line {first}" if first == last else f"lines {first}-{last}"


def _split_text(parts: list[JsonObject], held: str) -> str:
    """Say which lines of old_string are which separate lines of the file."""
    places = [
        f"its {_span(int(part['copy_first']), int(part['copy_last']))} "
        f"{'is' if part['copy_first'] == part['copy_last'] else 'are'} "
        f"{_span(int(part['first']), int(part['last']))}"
        for part in parts
    ]
    joined = ", ".join(places[:-1]) + f" and {places[-1]}"
    return (
        f"old_string joins lines from different places {held}: {joined}. "
        "Give each place its own edit."
    )


def failure_text(error: JsonObject) -> str:
    """Render one failed change with the current text the next call needs.

    ``after`` names the earlier edits of the call whose text the failure shows in
    place of the file; ``written`` the lines they wrote (see ``apply_hunks``).
    """
    lines = [str(error["message"])]
    code = error.get("code")
    candidates = error.get("candidates") or []
    read_path = error.get("path_label") if error.get("can_read", True) else None
    after = str(error.get("after") or "")
    held = f"in the file after {after}" if after else "in the file"
    shown: set[int] = set()
    for candidate in candidates:
        first = int(candidate["line"])
        shown.update(range(first, first + candidate["text"].count("\n") + 1))
    if code in _NOT_FOUND_CODES or code == "eof_not_found":
        if error.get("split"):
            lines.append(_split_text(error["split"], held))
            lines.extend(_excerpts(candidates, read_path))
        elif candidates:
            if len(candidates) == 1:
                first = int(candidates[0]["line"])
                last = first + candidates[0]["text"].count("\n")
                where = f"line {first}" if first == last else f"lines {first}-{last}"
                lines.append(f"The closest text {held}, {where}:")
            else:
                lines.append(f"The closest texts {held}:")
            lines.extend(_excerpts(candidates, read_path))
            difference = error.get("difference")
            if difference:
                lines.extend(_difference_text(difference, after))
                shown.add(int(difference["line"]))
        elif error.get("part_of"):
            part = error["part_of"]
            text = part["text"] if len(part["text"]) <= 80 else part["text"][:77] + "..."
            single = part["lines"].startswith("line ")
            whole = f"all of {part['lines']}" if single else "all of the line you mean"
            lines.append(
                f"The patch line {quoted(text)} is only part of "
                f"{part['lines']}. Each patch line is a whole line, so copy {whole}:"
            )
            lines.extend(_excerpts(part["excerpts"], read_path))
        elif error.get("absent"):
            absent = error["absent"]
            text = absent["text"] if len(absent["text"]) <= 80 else absent["text"][:77] + "..."
            if absent["removed"]:
                cause = "A - line names a line to remove, so it must match a line of the file."
            elif absent.get("beside_additions"):
                cause = (
                    "That patch line has no + prefix, so it must already be in the file; "
                    "if it is new, start it with +."
                )
            else:
                cause = "A line without + or - is unchanged, so it must match a line of the file."
            lines.append(
                f"The patch line {quoted(text)} is not in the file. {cause}{_read_hint(error)}"
            )
        elif error.get("path_label"):
            lines.append(f"No similar text is {held}." + _read_hint(error))
        present = error.get("already_present")
        if present:
            lead = f"After {after}, the new text" if after else "The new text"
            lines.append(
                f"{lead} already occurs at line {present}; if this change was made "
                "earlier, nothing more is needed."
            )
            shown.add(int(present))
        lines.extend(_written_text(error, shown))
    elif code in _AMBIGUOUS_CODES and candidates:
        lines.append(f"Where it occurs after {after}:" if after else "Where it occurs:")
        lines.extend(_excerpts(candidates, read_path))
        lines.extend(_written_text(error, shown))
    if error.get("content"):
        lines.append(str(error["content"]))
    if error.get("completed_paths"):
        done = "Already done: " + ", ".join(error["completed_paths"]) + "."
        if error.get("pending_paths"):
            done += " Not done: " + ", ".join(error["pending_paths"]) + "."
        lines.append(done)
    if error.get("attempts_made"):
        lines.append(f"The write was attempted {error['attempts_made']} times.")
    return "\n".join(lines)


def _entry_text(entry: _StepResult) -> str:
    status = entry.status
    prefix = {"failed": "Failed", "skipped": "Skipped", "partial": "Incomplete"}[status]
    return f"{prefix}: {failure_text(entry.error)}"


# Why a text replacement whose new text equals the text it matched changed nothing.
EQUAL_TEXT = "the new text equals the current text; nothing to change."


def _no_op_text(entry: _StepResult) -> str:
    if entry.note:
        return entry.note
    if entry.status == "unchanged":
        return f"{entry.where}: {EQUAL_TEXT}"
    if entry.action == "add":
        return f"{entry.where} already has this content."
    if entry.action == "move":
        return f"{entry.where} already has that name."
    return f"{entry.where} already contains this change."


def _partial_lead(entries: list[_StepResult], failed: list[_StepResult]) -> str:
    total = len(entries)
    done = sum(entry.status == "applied" for entry in entries)
    unchanged = total - done - len(failed)
    incomplete = sum(entry.status == "partial" for entry in failed)
    missed = len(failed) - incomplete
    if incomplete:
        counts = f"{done} of {total} changes fully applied; {incomplete} only in part"
        if missed:
            counts += f"; {missed} not at all"
    else:
        counts = f"{done} of {total} changes applied; {missed} did not"
    if unchanged:
        counts += f"; {unchanged} already satisfied"
    return (
        f"{counts}. The applied changes stay in place. Resend only the changes listed "
        "below as not done."
    )


def _record_notices(
    context: ToolContext,
    files: list[_FileReport],
    notes: list[str],
    failed: list[_StepResult],
) -> None:
    """Record the user's notices: per-file notes and warnings, the call's notes, failures."""
    for report in files:
        for note in dict.fromkeys(report.notes):
            context.add_display_notice("info", note, subject=report.label)
        if report.syntax_warning:
            # The user sees the change itself; the error's first line names the spot.
            message = report.syntax_warning.partition("\n")[0]
            context.add_display_notice("warning", message, subject=report.label)
    for note in notes:
        context.add_display_notice("info", note)
    # A failure message names the file and change it is about.
    for entry in failed:
        context.add_display_notice("error", str(entry.error["message"]))


def interrupted_result(
    context: ToolContext, files: list[_FileReport], paths: list[str], prior: list[_StepResult]
) -> JsonObject:
    """Report confirmed effects before a lost mutation reply and stop the batch."""
    targets = ", ".join(paths)
    message = (
        f"The SSH connection was interrupted while changing {targets}. "
        "vBot could not confirm whether the host applied this change. "
        "Check the affected files before repeating it. "
        "No later changes were attempted."
    )
    failed = [entry for entry in prior if entry.failed]
    _record_notices(context, files, [], failed)
    context.add_display_notice("error", message)
    sections = [message]
    if files:
        sections.append("Changes confirmed before the interruption:")
        sections.extend(_file_text(report, partial=True) for report in files)
    sections.extend(_entry_text(entry) for entry in failed)
    return tool_failure("tool_execution_error", "\n".join(sections))


def patch_result(
    context: ToolContext,
    files: list[_FileReport],
    entries: list[_StepResult],
    cancelled: list[str],
    *,
    lead: str | None = None,
    statuses: Sequence[str] = (),
) -> JsonObject:
    """Return the Tool Result envelope for a completed file edit call.

    ``lead`` opens a partial result in place of the change counts. Multi-file
    edits list their individual statuses immediately after the lead.
    """
    failed = [entry for entry in entries if entry.failed]
    no_ops = [entry for entry in entries if entry.status in {"unchanged", "already_applied"}]
    if failed and not files and len(failed) == len(entries):
        _record_notices(context, [], [], failed)
        if len(failed) == 1:
            error = failed[0].error
            return tool_failure(
                error["code"],
                "\n".join(["No file was changed.", *statuses, failure_text(error)]),
                retryable=error.get("retryable"),
                attempts_made=error.get("attempts_made"),
            )
        # A failed write can block all later hunks. Skips are not independent
        # failures or write attempts. Do not infer a retry policy for mixed errors.
        cause = (
            failed[0].error
            if failed[0].status == "failed" and all(step.status == "skipped" for step in failed[1:])
            else {}
        )
        return tool_failure(
            "all_changes_failed",
            "\n".join(
                [
                    f"None of the {len(failed)} changes was applied; no file was changed.",
                    *statuses,
                    *(_entry_text(entry) for entry in failed),
                ]
            ),
            retryable=cause.get("retryable"),
            attempts_made=cause.get("attempts_made"),
        )
    sections: list[str] = []
    if failed:
        sections.append(lead or _partial_lead(entries, failed))
    sections.extend(statuses)
    sections.extend(_file_text(report, partial=bool(failed)) for report in files)
    notes: list[str] = []
    # Changes that leave no net effect, such as a line changed and changed back.
    notes.extend(
        f"The changes to {path} cancel each other out, so it is the same as before."
        for path in cancelled
    )
    if files or failed or context.programmatic:
        notes.extend(_no_op_text(entry) for entry in no_ops)
    else:
        # Say once per file why nothing was written.
        shown: dict[str, str] = {}
        for entry in no_ops:
            shown.setdefault(entry.path, _no_op_text(entry))
        if shown:
            notes.append(" ".join(shown.values()) + ("" if cancelled else " No file was changed."))
    _record_notices(context, files, notes, failed)
    sections.extend(notes)
    sections.extend(_entry_text(entry) for entry in failed)
    content = "\n".join(sections)
    # Multi-file edits trim the end of a partial result, including a final
    # failure excerpt. Preserve whitespace inside the result and in other calls.
    return tool_success({"content": content.rstrip() if statuses and failed else content})


def edit_outcome(content: str) -> EditOutcome:
    """Classify a successful file edit result's text, for tools that study results.

    ``partial`` when some changes did not apply, ``applied`` when a file changed,
    ``unchanged`` when the call found nothing to change.
    """
    if _PARTIAL_LEAD.match(content):
        return "partial"
    if any(line.startswith(_FILE_HEADS) for line in content.split("\n")):
        return "applied"
    return "unchanged"


__all__ = ["EditOutcome", "edit_outcome", "failure_text", "file_report", "patch_result"]
