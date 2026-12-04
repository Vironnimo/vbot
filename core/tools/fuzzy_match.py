"""Fuzzy text matching and replacement for file patches.

The exact text an edit targets is frequently *almost* right: the model sends
straight quotes where the file has curly ones, a bare ``\\n`` where the file uses
``\\r\\n``, or a different indentation than the file actually has. A literal match
then fails and the edit is rejected even though the intended target is
unambiguous. This module tries a short chain of increasingly tolerant — but never
*guessing* — strategies and always replaces the real original characters at the
matched span.

Strategies, in order; the first that finds any match wins (its own ambiguity is
terminal — it does not fall through to a looser strategy):

1. ``exact`` — literal substring match that does not split a CRLF pair.
2. ``normalized`` — match after collapsing CR/CRLF to LF, composing characters
   with their marks (text that differs only in NFC versus NFD), and mapping a few
   visually-equivalent Unicode characters (curly quotes, non-breaking space,
   en-dash) to ASCII, on both sides. Character-level, so it also matches a
   fragment within a line. In a CRLF file it first searches the old text with
   CRLF line breaks, which finds the same spans without mapping every
   character when the normalized text holds no further match.
3. ``line_trimmed`` — match whole lines after stripping each line's leading and
   trailing whitespace (plus the same Unicode mapping). The replacement is
   re-indented in the file's own style (tabs or its level width), so a
   whitespace-only match never corrupts indentation.
4. ``whitespace_normalized`` — collapse horizontal space/tab runs while preserving
   line boundaries. The replacement is re-indented like a line-trimmed match.

All non-exact strategies search a normalized copy of the content and map the
match back to the original characters through a per-character span map, so CRLF line
endings and the exact original characters are always preserved. When the matched
text is in one normalization form and the old text is not, the replacement is
written in the matched text's form (``_written_form``). Old text copied
with other errors is ``copy_match``'s concern.

Searching text a reader sees (``fold_for_search``, used by web_fetch ``find``) is
looser than locating an edit, because a wrong guess only shows another passage:
every run of whitespace reads as one space, invisible characters as nothing, and
quote, dash and ligature glyphs as their plain forms (every dash as one hyphen).
The caller names further presentation to drop, such as Markdown syntax.
"""

from __future__ import annotations

import re
from bisect import bisect_right

from core.tools._fuzzy_candidates import find_closest_candidates as find_closest_candidates
from core.tools._fuzzy_candidates import find_closest_passages as find_closest_passages
from core.tools._fuzzy_differences import line_differences as line_differences
from core.tools._fuzzy_text import (
    _HORIZONTAL_WHITESPACE_RE,
    _LINE_ENDINGS,
    _WORD_RE,
    _apply_replacements,
    _find_all,
    _folded,
    _found_with_crlf,
    _inside_crlf,
    _leftmost_non_overlapping,
    _line_number_at,
    _line_starts,
    _normalize_newlines,
    _normalize_replacement_newlines,
    _normalize_text,
    _normalize_with_spans,
    _on_line_boundaries,
)
from core.tools._fuzzy_text import SearchText as SearchText
from core.tools._fuzzy_text import dominant_line_ending as dominant_line_ending
from core.tools._fuzzy_text import fold_for_search as fold_for_search
from core.tools._fuzzy_text import preserve_typography as preserve_typography
from core.tools._fuzzy_types import AmbiguousFuzzyMatch as AmbiguousFuzzyMatch
from core.tools._fuzzy_types import ClosestFuzzyCandidate as ClosestFuzzyCandidate
from core.tools._fuzzy_types import FuzzyReplacement as FuzzyReplacement
from core.tools._fuzzy_types import LineDifferences as LineDifferences


class _MatchSource:
    """Keep the original file and lazily share each fold for one replacement."""

    def __init__(self, content: str) -> None:
        self.content = content
        self._folds: dict[bool, str] = {}
        self._spans: dict[bool, list[tuple[int, int]]] = {}

    def spans(self, *, typographic: bool = False) -> list[tuple[int, int]]:
        # ASCII cannot contain a glyph that distinguishes the folds.
        mode = typographic and not self.content.isascii()
        if mode not in self._spans:
            self._folds[mode], self._spans[mode] = _normalize_with_spans(
                self.content, typographic=mode
            )
        return self._spans[mode]

    def folded(self, *, typographic: bool = False) -> str:
        mode = typographic and not self.content.isascii()
        if mode not in self._folds:
            self._folds[mode] = (
                _normalize_newlines(self.content)
                if self.content.isascii()
                else _folded(self.content, typographic=mode)
            )
        return self._folds[mode]


def replace_fuzzy(
    content: str,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool,
    whole_lines: bool = False,
    at_eof: bool = False,
    typographic: bool = False,
    first: bool = False,
    rewrapped: bool = False,
    whitespace: bool = True,
    preserve_glyphs: bool = False,
) -> FuzzyReplacement | AmbiguousFuzzyMatch | None:
    """Find ``old_string`` in ``content`` via the strategy chain and replace it.

    Returns a :class:`FuzzyReplacement` on success, an :class:`AmbiguousFuzzyMatch`
    when the winning strategy matched more than once without ``replace_all`` or
    ``first``, or ``None`` when no strategy matched.

    Patch callers can require whole-line spans, anchor a hunk at EOF, or take the
    winning strategy's first match. ``rewrapped`` adds a last strategy for one
    target: ``old_string`` whose line breaks fall in other places than the file's,
    for an edit that changes more than whitespace.
    ``preserve_glyphs`` retains copied typography in corresponding unchanged
    portions of replacement lines, with bounded alignment work.
    ``whitespace=False`` keeps spacing and indentation significant, including
    in the typographic step, for callers checking an edit's post-state.
    """
    replacement_text = _normalize_replacement_newlines(new_string)
    old_lf = _normalize_newlines(old_string)
    file_ending = dominant_line_ending(content)
    source = _MatchSource(content)

    for name, matcher, reindent in _STRATEGIES:
        if not whitespace and name in {"line_trimmed", "whitespace_normalized"}:
            continue
        matches = (
            _match_normalized(
                source,
                old_string,
                typographic=True,
                whole_lines=whole_lines,
                trim_lines=whitespace,
            )
            if typographic and name == "normalized"
            else matcher(source, old_string)
        )
        # A span never starts or ends inside a CRLF pair: an old text starting
        # with LF would leave the CR behind. The normalized step takes the pair.
        matches = [
            (start, end)
            for start, end in matches
            if not _inside_crlf(content, start) and not _inside_crlf(content, end)
        ]
        if whole_lines:
            matches = [
                (start, end) for start, end in matches if _on_line_boundaries(content, start, end)
            ]
        if at_eof:
            matches = [
                (start, end) for start, end in matches if content[end:] in ("", *_LINE_ENDINGS)
            ]
        if not matches:
            continue
        # Matchers report overlapping occurrences too: a shadowed second
        # occurrence still makes a single-target request ambiguous.
        matches = sorted(set(matches))
        if len(matches) > 1 and not replace_all and not first:
            line_starts = _line_starts(content)
            return AmbiguousFuzzyMatch(
                len(matches),
                [bisect_right(line_starts, start) for start, _ in matches],
                tuple(matches),
            )

        selected = _leftmost_non_overlapping(matches) if replace_all else matches[:1]
        return _replaced(
            content,
            selected,
            replacement_text,
            name,
            reindent=reindent or (typographic and name == "normalized"),
            old_string_lf=old_lf,
            file_ending=file_ending,
            preserve_glyphs=preserve_glyphs,
        )

    # An edit of whitespace alone is about the line breaks that old_string
    # misstates: what the edit means is unclear.
    if (
        not rewrapped
        or not whitespace
        or first
        or whole_lines
        or at_eof
        or _unspaced(old_string) == _unspaced(new_string)
    ):
        return None
    matches = [
        (start, end)
        for start, end in _match_rewrapped(source, old_string)
        if not _inside_crlf(content, start) and not _inside_crlf(content, end)
    ]
    if len(matches) > 1 and not replace_all:
        line_starts = _line_starts(content)
        return AmbiguousFuzzyMatch(
            len(matches),
            [bisect_right(line_starts, start) for start, _ in matches],
            tuple(matches),
        )
    if not matches:
        return None
    return _replaced(
        content,
        _leftmost_non_overlapping(matches),
        replacement_text,
        "rewrapped",
        reindent=True,
        old_string_lf=old_lf,
        file_ending=file_ending,
        lines_correspond=False,
    )


def _replaced(
    content: str,
    selected: list[tuple[int, int]],
    replacement_text: str,
    strategy: str,
    *,
    reindent: bool,
    old_string_lf: str,
    file_ending: str | None,
    lines_correspond: bool = True,
    preserve_glyphs: bool = False,
) -> FuzzyReplacement:
    """Replace the ``selected`` spans and describe the result."""
    new_content, before_spans, after_spans = _apply_replacements(
        content,
        selected,
        replacement_text,
        reindent=reindent,
        old_string_lf=old_string_lf,
        file_ending=file_ending,
        lines_correspond=lines_correspond,
        preserve_glyphs=preserve_glyphs and strategy != "exact" and lines_correspond,
    )
    # The spans ascend without overlapping, so the last one reaches furthest.
    first_line = _line_number_at(content, selected[0][0])
    last_start, last_end = after_spans[-1]
    last_line = _line_number_at(new_content, max(last_start, last_end - 1))
    return FuzzyReplacement(
        new_content,
        first_line,
        last_line,
        len(selected),
        strategy,
        before_spans,
        after_spans,
    )


def _match_exact(source: _MatchSource, pattern: str) -> list[tuple[int, int]]:
    return _find_all(source.content, pattern)


def _match_normalized(
    source: _MatchSource,
    pattern: str,
    *,
    typographic: bool = False,
    whole_lines: bool = False,
    trim_lines: bool = True,
) -> list[tuple[int, int]]:
    normalized_pattern = _folded(pattern, typographic=typographic)
    if not normalized_pattern:
        return []
    normalized_content = source.folded(typographic=typographic)
    matches: list[tuple[int, int]] = [
        (start, end)
        for start, end in _found_with_crlf(
            source.content, pattern, normalized_content, normalized_pattern
        )
        if not whole_lines or _on_line_boundaries(source.content, start, end)
    ]
    if matches:
        return matches

    matches = []
    pattern_length = len(normalized_pattern)
    position = normalized_content.find(normalized_pattern)
    spans = source.spans(typographic=typographic) if position >= 0 else []
    while position >= 0:
        end = position + pattern_length
        # A substring of an expanded glyph must not authorize replacing it.
        if (position == 0 or spans[position - 1] != spans[position]) and (
            end == len(spans) or spans[end - 1] != spans[end]
        ):
            left, right = spans[position][0], spans[end - 1][1]
            if not whole_lines or (
                (position == 0 or normalized_content[position - 1] == "\n")
                and (end == len(normalized_content) or normalized_content[end] == "\n")
            ):
                matches.append((left, right))
        position = normalized_content.find(normalized_pattern, position + 1)
    if not matches and typographic and trim_lines:
        # ASCII after the first fold already has normalized newlines. Keep
        # the additional Unicode fold for other text, where it may change spans.
        trimmed = (
            _trimmed_line_spans(normalized_content, _normalize_text(normalized_pattern))
            if normalized_content.isascii()
            else _match_line_trimmed(_MatchSource(normalized_content), normalized_pattern)
        )
        if trimmed:
            spans = source.spans(typographic=True)
            matches = [
                (spans[start][0], spans[end - 1][1]) for start, end in trimmed if end > start
            ]
    return matches


def _match_line_trimmed(source: _MatchSource, pattern: str) -> list[tuple[int, int]]:
    # Work on the normalized content (LF, Unicode-folded) with its span map, so a
    # match maps back to the exact original characters and CRLF endings are preserved.
    trimmed = _trimmed_line_spans(source.folded(), _normalize_text(pattern))
    if not trimmed:
        return []
    spans = source.spans()
    return [(spans[start][0], spans[end - 1][1]) for start, end in trimmed]


def _trimmed_line_spans(content: str, pattern: str) -> list[tuple[int, int]]:
    content_lines = content.split("\n")
    pattern_lines = pattern.split("\n")
    trimmed_content = [line.strip() for line in content_lines]
    trimmed_pattern = [line.strip() for line in pattern_lines]
    window = len(trimmed_pattern)
    if window == 0:
        return []

    # Character offset (in the normalized string) where each line begins.
    line_offsets: list[int] = []
    cursor = 0
    for line in content_lines:
        line_offsets.append(cursor)
        cursor += len(line) + 1  # +1 for the splitting "\n"

    matches: list[tuple[int, int]] = []
    for index in range(len(trimmed_content) - window + 1):
        if trimmed_content[index : index + window] == trimmed_pattern:
            norm_start = line_offsets[index]
            last_line = index + window - 1
            norm_end = line_offsets[last_line] + len(content_lines[last_line])
            if norm_end > norm_start:
                matches.append((norm_start, norm_end))
    return matches


def _collapsed_whitespace_spans(
    normalized: str,
    source_spans: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Collapse each run in a normalized span map to one space."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    for run in _HORIZONTAL_WHITESPACE_RE.finditer(normalized):
        start, end = run.span()
        spans.extend(source_spans[cursor:start])
        spans.append((source_spans[start][0], source_spans[end - 1][1]))
        cursor = end
    spans.extend(source_spans[cursor:])
    return spans


def _match_whitespace_normalized(source: _MatchSource, pattern: str) -> list[tuple[int, int]]:
    normalized_pattern = _HORIZONTAL_WHITESPACE_RE.sub(" ", _normalize_text(pattern))
    if not normalized_pattern:
        return []
    normalized = source.folded()
    collapsed = _HORIZONTAL_WHITESPACE_RE.sub(" ", normalized)
    position = collapsed.find(normalized_pattern)
    if position < 0:
        return []
    spans = _collapsed_whitespace_spans(normalized, source.spans())
    matches = []
    while position >= 0:
        end = position + len(normalized_pattern)
        matches.append((spans[position][0], spans[end - 1][1]))
        position = collapsed.find(normalized_pattern, position + 1)
    return matches


# A copy whose line breaks fall in other places identifies its passage only
# with this many words: "return x" against "return\nx" is too short to tell.
_REWRAPPED_MIN_WORDS = 4
_SPACE_RUN_RE = re.compile(r"[ \t\n]+")
# Whitespace between words with at most one line break: any such run of the file.
_ONE_BREAK = r"(?:[ \t]+(?:\n[ \t]*)?|\n[ \t]*)"


def _space_pattern(run: str) -> str:
    """Match a whitespace run between two words of the copy in the file.

    A space, a line break or both stand for each other; a blank line, two or
    more line breaks, must be in the file as well.
    """
    breaks = run.count("\n")
    return _ONE_BREAK if breaks < 2 else r"[ \t]*" + r"\n[ \t]*" * breaks


def _unspaced(text: str) -> str:
    return "".join(text.split())


def _rewrapped_parts(old: str) -> tuple[str, str, str]:
    """Split ``old``, folded like the normalized strategy, into lead, words and trail."""
    text = _folded(old, typographic=True)
    core = text.strip(" \t\n")
    if not core:
        return text, "", ""
    start = text.index(core)
    return text[:start], core, text[start + len(core) :]


def _match_rewrapped(source: _MatchSource, old: str) -> list[tuple[int, int]]:
    """Match ``old`` with its line breaks in other places than the file's.

    Every word (non-whitespace run) must be the file's, in order; a space and a
    line break with any indentation stand for each other between words. Leading
    and trailing whitespace keeps its line breaks: a copy that starts with a
    line break starts a line of the file, one that ends with a line break ends
    one, and one that starts with indentation alone starts a line or follows a
    space or tab inside one. At least one line break must fall elsewhere, else a precise strategy
    decides, and the copy needs ``_REWRAPPED_MIN_WORDS`` words.
    """
    lead, core, trail = _rewrapped_parts(old)
    if len(_WORD_RE.findall(core)) < _REWRAPPED_MIN_WORDS:
        return []
    words = _SPACE_RUN_RE.split(core)
    runs = _SPACE_RUN_RE.findall(core)
    body = re.escape(words[0]) + "".join(
        _space_pattern(run) + re.escape(word) for run, word in zip(runs, words[1:], strict=True)
    )
    lead_breaks = lead.count("\n")
    if lead_breaks:
        # Trailing spaces of the line before stay; the indentation is replaced.
        head = r"\n" + r"[ \t]*\n" * (lead_breaks - 1) + r"[ \t]*"
    else:
        # Indentation alone: the start of a line, or a space or tab inside one,
        # as where a file written on one line holds the passage.
        head = r"(?:^[ \t]*|(?<=[ \t]))" if lead else ""
    trail_breaks = trail.count("\n")
    if trail_breaks:
        tail = r"[ \t]*\n" * trail_breaks + (r"[ \t]*" if trail[-1] != "\n" else "")
    else:
        tail = r"[ \t]*$" if trail else ""
    pattern = re.compile(f"(?=({head}({body}){tail}))", re.MULTILINE)
    wanted = [run.count("\n") for run in runs]
    folded = source.folded(typographic=True)
    found = [
        match.span(1)
        for match in pattern.finditer(folded)
        # A copy whose line breaks are all the file's is the precise strategies' concern.
        if [run.count("\n") for run in _SPACE_RUN_RE.findall(match[2])] != wanted
        # After indentation alone, the match from the start of the line holds the passage.
        and not (lead and not lead_breaks and _after_indentation(folded, match.start(1)))
        and _takes_words_at_edges(folded, *match.span(1))
    ]
    if not found:
        return []
    spans = source.spans(typographic=True)
    matches = []
    for start, end in found:
        # A part of an expanded glyph must not authorize replacing it.
        if (start and spans[start - 1] == spans[start]) or (
            end < len(spans) and spans[end - 1] == spans[end]
        ):
            continue
        matches.append((spans[start][0], spans[end - 1][1]))
    return matches


def _after_indentation(text: str, start: int) -> bool:
    """Whether only spaces and tabs, at least one, precede ``start`` on its line."""
    line_start = text.rfind("\n", 0, start) + 1
    return start > line_start and not text[line_start:start].strip(" \t")


def _takes_words_at_edges(text: str, start: int, end: int) -> bool:
    """Whether a passage across line breaks takes a word from a line it starts or ends inside.

    A copy whose first word is only a sign, such as ``|``, can match the sign
    that ends the line before its place, with the line break read as a space:
    a Markdown table row copied with an extra ``| `` matched the previous row's
    closing ``|`` and was written joined to it.
    """
    first_break = text.find("\n", start, end)
    if first_break < 0:
        return True
    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:start].strip(" \t") and not _WORD_RE.search(text, start, first_break):
        return False
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    last_break = text.rfind("\n", start, end)
    return not (text[end:line_end].strip(" \t") and not _WORD_RE.search(text, last_break + 1, end))


def rewrapped_place(content: str, old: str) -> tuple[int, int] | None:
    """Return the span that holds every word of ``old`` in order, if exactly one place does.

    Any whitespace stands for any other between the words; leading and trailing
    whitespace counts for nothing, so the span runs from the first word to the
    last. A failure report shows this place: there ``old`` differs from the
    file only in its whitespace.
    """
    _lead, core, _trail = _rewrapped_parts(old)
    if not core:
        return None
    words = _SPACE_RUN_RE.split(core)
    pattern = re.compile("(?=(" + r"[ \t\n]+".join(map(re.escape, words)) + "))")
    folded = _folded(content, typographic=True)
    found = [
        match.span(1)
        for match in pattern.finditer(folded)
        if _takes_words_at_edges(folded, *match.span(1))
    ]
    if len(found) != 1:
        return None
    start, end = found[0]
    spans = _normalize_with_spans(content, typographic=True)[1]
    return spans[start][0], spans[end - 1][1]


# (name, matcher, reindent-replacement) in increasing tolerance.
_STRATEGIES = (
    ("exact", _match_exact, False),
    ("normalized", _match_normalized, False),
    ("line_trimmed", _match_line_trimmed, True),
    ("whitespace_normalized", _match_whitespace_normalized, True),
)


__all__ = [
    "AmbiguousFuzzyMatch",
    "ClosestFuzzyCandidate",
    "FuzzyReplacement",
    "LineDifferences",
    "SearchText",
    "dominant_line_ending",
    "find_closest_candidates",
    "find_closest_passages",
    "fold_for_search",
    "line_differences",
    "replace_fuzzy",
    "preserve_typography",
]
