"""Where web_fetch ``find`` text occurs in a saved page, as a reader sees the page.

Saved pages are Markdown renderings, so text a reader sees in one piece can be
split by syntax: ``**Iron** is a [chemical element](https://...)``, a table row
``| **Discovery date** | approx 3500BC |``, or a no-break space in ``968 kg``.
``find`` therefore matches the readable text of the page and maps each match back
to the Markdown passage the result shows. Presentation never counts: link and
image targets and brackets, emphasis and code markers, table separators and
rule rows, heading, quote and list markers, the Image placeholder syntax, kinds
and runs of whitespace, invisible characters, and typographic quotes, dashes and
ligatures (``core.tools.fuzzy_match.fold_for_search``). Every other character must
match, ignoring case.

A literal match in the Markdown also counts, so a query copied from a result
with its syntax finds that place exactly. Only when neither finds anything is
the query's own Markdown read as presentation too. Every path checks explicit
link targets separately, since paths, queries and fragments can be case-sensitive.

A match may start or end inside a longer word, so a stem such as ``magnet``
finds ``magnetic`` and ``Eisen`` finds the compound ``Gusseisen``. When every
match starts inside a longer word (``used by`` only in ``caused by``), the
result names such words, so the text is not taken for the one searched.

A ``|`` directly between two characters separates alternatives, as in the
regular expressions of search Tools, when the query as written is not found:
each alternative is searched, and the result names them.
"""

from __future__ import annotations

import heapq
import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urljoin

from core.tools.fuzzy_match import SearchText, fold_for_search

MAX_FIND_TERMS = 12
MAX_FIND_CHARS = 200

_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")
_HORIZONTAL_RULE = re.compile(r"[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*")
_TABLE_RULE = re.compile(r"[ \t]*\|?(?:[ \t]*:?-+:?[ \t]*\|)+(?:[ \t]*:?-+:?[ \t]*)?")
_LINE_PREFIX = re.compile(
    r"[ \t]*(?P<quotes>(?:>[ \t]?)*)"
    r"(?:(?P<heading>#{1,6})(?=[ \t]|$)[ \t]*|(?P<bullet>[-+*])[ \t]+)?"
)
_NUMBERED_ITEM = re.compile(r"[0-9]{1,9}[.)][ \t]+")
_INLINE = re.compile(
    r"(?P<escape>\\[*_|`])"
    r"|(?P<target>\]\((?P<address>(?:[^()\s]|\([^()\s]*\))+)(?:[ \t]+\"[^\"\n]*\")?\))"
    r"|<(?P<autolink>(?i:https?|mailto|tel):[^<>\s]+)>"
    r"|(?P<image>\[Image: )(?P<alt>[^\n]*?)(?P<omitted>; embedded image omitted\])"
    r"|(?P<spans>[ \t]\[(?:rowspan|colspan)=\d+(?:, (?:rowspan|colspan)=\d+)?\])"
    r"|(?P<marker>\*+|_+|~~|`+)"
    r"|(?P<pipe>\|)"
)
# Superscript and subscript digits and signs read as the plain characters, so
# "289Fl", "²⁸⁹Fl" and "^289Fl" find one another; "^" counts only before a digit
# or sign, where it marks an exponent.
_SCRIPTS = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎", "0123456789+-=()" * 2, strict=True))
_SCRIPT_RUN = re.compile(r"[" + "".join(_SCRIPTS) + r"]|\^(?=[0-9+\-−(⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻])")
_LINK_TEXT_LIMIT = 2_000
# Scripts written without spaces between words (Thai, Lao, Myanmar, Khmer, and
# CJK with kana; Hangul uses spaces), where a match never starts "inside a word".
_UNSPACED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u2e80-\u9fff\uf900-\ufaff]")
# How far a longer word named in a result reaches on each side of its match.
_WORD_REACH = 40
_NAMED_WORDS = 3
# Alternation as Agents write it for regex search Tools ("approval|deny", 2026-10-21);
# a "|" between spaces separates table cells.
_ALTERNATION = re.compile(r"\S\|\S")
# Regular expression syntax that page text hardly holds: ".*", ".+", "\b", "\d",
# "\s", "\w" (not LaTeX commands such as "\sum").
_PATTERN_SYNTAX = re.compile(r"\.[*+]|\\[bdsw](?![A-Za-z])")
type _Replacement = tuple[int, int, str]
# Unconsumed opening spans grouped by marker, original length modulo three,
# and whether the run could also close. This bounds the search for a compatible
# opener even in a long paragraph full of ambiguous punctuation.
type _Openings = dict[tuple[str, int, bool], list[tuple[int, int]]]


@dataclass(frozen=True, slots=True)
class MarkdownPage:
    """The saved page address and whether HTML extraction rewrote link targets."""

    url: str
    from_html: bool


@dataclass(frozen=True, slots=True)
class _Link:
    """A destination bound to the source range of its label."""

    start: int
    end: int
    address: str
    image: bool = False


@dataclass(frozen=True, slots=True)
class FoundText:
    """Where ``find`` text occurs, as ``find_spans`` returns it.

    ``spans`` are the ranges to show, in order. When every match starts inside
    a longer word, ``inside_words`` names up to three such words. When the
    query was searched as alternatives, ``alternatives`` names them.
    """

    spans: list[tuple[int, int]]
    inside_words: tuple[str, ...] = ()
    alternatives: tuple[str, ...] = ()


def looks_like_pattern(find: str) -> bool:
    """Whether ``find`` holds regular expression syntax that ``find`` takes literally."""
    return _PATTERN_SYNTAX.search(find) is not None


def pipe_alternatives(find: str) -> tuple[str, ...]:
    """Return the alternatives a ``|`` between two characters separates; none without one."""
    if not _ALTERNATION.search(find):
        return ()
    parts: dict[str, str] = {}
    for part in find.split("|"):
        if part.strip():
            parts.setdefault(part.strip().casefold(), part.strip())
    return tuple(parts.values()) if len(parts) > 1 else ()


@dataclass(frozen=True, slots=True)
class _Match:
    """One match in the saved text, and where it was found for naming its word.

    ``inside`` holds the searched text and the match's range in it when the match
    starts inside a longer word.
    """

    start: int
    end: int
    inside: tuple[str, int, int] | None


def _word_character(character: str) -> bool:
    return character.isalnum() and not _UNSPACED.match(character)


def _match(
    text: str, span: tuple[int, int], searched: str, found: tuple[int, int], query: str
) -> _Match:
    """Record a match at ``span`` of ``text``, found at ``found`` in ``searched``.

    It starts inside a word only where both texts continue a word before it, so
    a link or image whose syntax the readable text drops still ends a word.
    """
    start, end = span
    inside = (
        bool(query)
        and _word_character(query[0])
        and found[0] > 0
        and _word_character(searched[found[0] - 1])
        and start > 0
        and _word_character(text[start - 1])
    )
    return _Match(start, end, (searched, *found) if inside else None)


def _longer_word(searched: str, start: int, end: int) -> str:
    """Return the longer word around a match, such as ``caused by`` for ``used by``."""
    first, last = start, end
    while first > start - _WORD_REACH and first > 0 and _word_character(searched[first - 1]):
        first -= 1
    while last < end + _WORD_REACH and last < len(searched) and _word_character(searched[last]):
        last += 1
    return searched[first:last]


def _opening_bracket(text: str, close: int) -> int | None:
    """Return the ``[`` that the ``]`` at ``close`` ends, within its paragraph.

    Link text can span lines (an image and a label inside one link), but not a
    blank line, and a search stops after ``_LINK_TEXT_LIMIT`` characters.
    """
    depth = 0
    newline_seen = blank = False
    index = close - 1
    floor = max(0, close - _LINK_TEXT_LIMIT)
    while index >= floor:
        character = text[index]
        if character == "\n":
            if newline_seen and blank:
                return None
            newline_seen = blank = True
        elif not character.isspace():
            blank = False
            escaped = index > 0 and text[index - 1] == "\\"
            if character == "]" and not escaped:
                depth += 1
            elif character == "[" and not escaped:
                if depth == 0:
                    return index
                depth -= 1
        index -= 1
    return None


def _code_closers(text: str, start: int, end: int) -> dict[int, int]:
    """Index the next equal backtick run once, even for many unmatched runs."""
    closers: dict[int, int] = {}
    previous: dict[str, int] = {}
    if text.find("`", start, end) >= 0:
        for found in _INLINE.finditer(text, start, end):
            if (marker := found["marker"]) and marker.startswith("`"):
                if marker in previous:
                    closers[previous[marker]] = found.start()
                previous[marker] = found.start()
    return closers


def _emphasis(
    found: re.Match[str],
    before: str,
    after: str,
    openings: _Openings,
    replacements: list[_Replacement],
) -> None:
    """Pair runs from the inside out, leaving unmatched characters literal."""
    marker = found[0][0]
    size = len(found[0])
    # CommonMark permits intraword stars, but not intraword underscores.
    left_punctuation = unicodedata.category(before)[0] in "PS"
    right_punctuation = unicodedata.category(after)[0] in "PS"
    can_open = not after.isspace() and (
        before.isspace() or left_punctuation or (marker == "*" and not right_punctuation)
    )
    can_close = not before.isspace() and (
        after.isspace() or right_punctuation or (marker == "*" and not left_punctuation)
    )
    pos = found.start()
    while can_close and pos < found.end():
        # If either delimiter can serve both roles, their original lengths
        # cannot sum to a multiple of three unless both are multiples of three.
        choices = [
            stack
            for (char, remainder, dual), stack in openings.items()
            if stack
            and char == marker
            and not (remainder and (can_open or dual) and (size + remainder) % 3 == 0)
        ]
        if not choices:
            break
        stack = max(choices, key=lambda spans: spans[-1])
        left, right = stack.pop()
        width = min(right - left, found.end() - pos)
        replacements.append((right - width, right, ""))
        replacements.append((pos, pos + width, ""))
        pos += width
        if right - width > left:
            stack.append((left, right - width))
        # A later delimiter cannot close across this pair.
        for pending in openings.values():
            while pending and pending[-1][0] > left:
                pending.pop()
    if can_open and pos < found.end():
        openings.setdefault((marker, size % 3, can_close), []).append((pos, found.end()))


def _line_presentation(
    text: str,
    body: int,
    end: int,
    replacements: list[_Replacement],
    links: list[_Link],
    openings: _Openings,
) -> None:
    closers = _code_closers(text, body, end)
    code_end = body
    for found in _INLINE.finditer(text, body, end):
        if found.start() < code_end:
            continue
        if found["escape"]:
            replacements.append((found.start(), found.start() + 1, ""))
        elif found["target"]:
            opening = _opening_bracket(text, found.start())
            if opening is None:
                continue
            # An image's ``![`` goes with its brackets; its alt text stays readable.
            image = opening > 0 and text[opening - 1] == "!"
            replacements.append((opening - image, opening + 1, ""))
            replacements.append((found.start(), found.end(), ""))
            links.append(_Link(opening + 1, found.start(), found["address"], image=image))
        elif found["autolink"]:
            replacements.append((found.start(), found.start() + 1, ""))
            replacements.append((found.end() - 1, found.end(), ""))
            links.append(_Link(*found.span("autolink"), found["autolink"]))
        elif found["image"]:
            replacements.append((found.start("image"), found.end("image"), ""))
            replacements.append((found.start("omitted"), found.end("omitted"), " "))
        elif found["spans"]:
            replacements.append((found.start(), found.end(), " "))
        elif marker := found["marker"]:
            if marker.startswith("`"):
                if (close := closers.get(found.start())) is not None:
                    code_end = close + len(marker)
                    replacements.append((found.start(), found.end(), ""))
                    replacements.append((close, code_end, ""))
                continue
            # A footnote star can flank a word just like the end of emphasis.
            # Remove neither delimiter until both ends of the span are known.
            before = text[found.start() - 1] if found.start() > body else " "
            after = text[found.end()] if found.end() < end else " "
            _emphasis(found, before, after, openings, replacements)
        elif found["pipe"]:
            before = text[found.start() - 1] if found.start() > body else " "
            after = text[found.end()] if found.end() < end else " "
            if before.isspace() and after.isspace():
                openings.clear()
                replacements.append((found.start(), found.end(), " "))


def _presentation(text: str) -> tuple[list[_Replacement], list[_Link]]:
    """Return the Markdown syntax to read differently and links in closing order."""
    replacements: list[_Replacement] = []
    links: list[_Link] = []
    openings: _Openings = {}
    quote_depth = 0
    fence: str | None = None
    start = 0
    while start <= len(text):
        end = text.find("\n", start)
        end = len(text) if end == -1 else end
        opened = _FENCE.match(text, start, end)
        if opened:
            openings.clear()
        if fence is not None:
            if opened and opened[1][0] == fence[0] and len(opened[1]) >= len(fence):
                replacements.append((start, end, " "))
                fence = None
        elif opened:
            fence = opened[1]
            replacements.append((start, end, " "))
        elif end > start and (
            _HORIZONTAL_RULE.fullmatch(text, start, end) or _TABLE_RULE.fullmatch(text, start, end)
        ):
            openings.clear()
            replacements.append((start, end, " "))
        else:
            prefix = _LINE_PREFIX.match(text, start, end)
            assert prefix is not None  # An ordinary line has an empty prefix.
            body = prefix.end()
            if body > start:
                replacements.append((start, body, " "))
            # Emphasis can span soft breaks, but not separate blocks. A
            # heading ends on this line; a list item can continue below it.
            depth = prefix["quotes"].count(">")
            if (
                body == end
                or text[body] == "\r"
                or depth > quote_depth
                or prefix["heading"]
                or prefix["bullet"]
                or _NUMBERED_ITEM.match(text, body, end)
            ):
                openings.clear()
            quote_depth = depth
            _line_presentation(text, body, end, replacements, links, openings)
            if prefix["heading"]:
                openings.clear()
        start = end + 1
    replacements.sort()
    kept: list[_Replacement] = []
    for replacement in replacements:
        if replacement[0] < replacement[1] and (not kept or replacement[0] >= kept[-1][1]):
            kept.append(replacement)
    return kept, links


@lru_cache(maxsize=4)
def _readable(text: str, markdown: bool) -> tuple[SearchText, tuple[_Link, ...]]:
    """The page as a reader sees it; repeated searches of one page share it."""
    replacements, links = _presentation(text) if markdown else ([], [])
    return _fold(text, replacements), tuple(links)


def _fold(text: str, replacements: list[_Replacement]) -> SearchText:
    """Fold ``text`` for search, with superscripts and subscripts read as plain."""
    scripts = [
        (found.start(), found.end(), _SCRIPTS.get(found[0], ""))
        for found in _SCRIPT_RUN.finditer(text)
    ]
    if not scripts:
        return fold_for_search(text, replacements)
    merged: list[_Replacement] = []
    for replacement in sorted([*replacements, *scripts]):
        if not merged or replacement[0] >= merged[-1][1]:
            merged.append(replacement)
    return fold_for_search(text, merged)


def _search(readable: SearchText, query: str) -> Iterator[tuple[int, int]]:
    """Return the matches of ``query`` in the readable text, as readable positions."""
    if query:
        for found in re.finditer(re.escape(query), readable.text, re.IGNORECASE):
            yield found.span()


def _target_key(address: str) -> str:
    """Fold only the scheme and host, leaving even empty query/fragment delimiters intact."""
    authority = re.match(r"([a-zA-Z][a-zA-Z0-9+.-]*:)?//([^/?#]*)", address)
    if not authority:
        return re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", lambda m: m[0].lower(), address)
    scheme = authority[1] or ""
    userinfo, separator, host = authority[2].rpartition("@")
    return f"{scheme.lower()}//{userinfo}{separator}{host.lower()}{address[authority.end() :]}"


def _target_matches(address: str, actual: str, page: MarkdownPage) -> bool:
    """Compare one complete target, allowing the extractor's own-site shortening."""
    target = _target_key(actual)
    if _target_key(address) == target:
        return True
    try:
        from core.tools._web_fetch_html import link_url, site_path

        if address.startswith("#") and len(address) > 1:
            address = urljoin(page.url, address)
        if page.from_html and "utm_" in address:
            address = link_url(address, page.url)
        return _target_key(address) == target or site_path(address, page.url) == target
    except ValueError:
        # A malformed address can still match literally, but has no site-relative form.
        return False


def _literal_links_match(passage: str, requested: list[_Link], page: MarkdownPage) -> bool:
    # The literal query includes the brackets, so links correspond in order.
    _, actual = _presentation(passage)
    return len(actual) == len(requested) and all(
        want.image == got.image and _target_matches(want.address, got.address, page)
        for want, got in zip(requested, actual, strict=True)
    )


def _label_matches(
    readable: SearchText,
    links: tuple[_Link, ...],
    start: int,
    end: int,
    requested: _Link,
    page: MarkdownPage,
) -> bool:
    # A label's brackets can lie anywhere in the dropped syntax on either
    # side of its readable range. Other links in the passage do not count.
    left = readable.original(start - 1, start)[1] if start else 0
    first = readable.resume(start)
    last = readable.original(end - 1, end)[1] if end else 0
    right = readable.resume(end)
    index = bisect_left(links, last, key=lambda link: link.end)
    while index < len(links) and links[index].end <= right:
        link = links[index]
        # A linked image can share the exact visible label with its wrapper.
        if (
            link.image == requested.image
            and left <= link.start <= first
            and _target_matches(requested.address, link.address, page)
        ):
            return True
        index += 1
    return False


def _matches(
    text: str, find: str, *, markdown: MarkdownPage | None, offset: int
) -> Iterator[_Match]:
    """Yield literal and readable-text matches together in page order."""
    readable, links = _readable(text, markdown is not None)
    replacements, requested = _presentation(find) if markdown is not None else ([], [])
    literal = (
        _match(text, found.span(), text, found.span(), find)
        for found in re.finditer(re.escape(find), text, re.IGNORECASE)
    )
    plain = _fold(find, []).text.strip()
    folded = (
        _match(text, readable.original(*found), readable.text, found, plain)
        for found in _search(readable, plain)
    )
    matched = False
    for match in heapq.merge(literal, folded, key=lambda match: match.start):
        if match.start >= offset and (
            not requested
            or markdown is None
            or _literal_links_match(text[match.start : match.end], requested, markdown)
        ):
            matched = True
            yield match
    if markdown is not None and not matched:
        projected = _fold(find, replacements)
        query = projected.text.strip()
        if query != plain:
            # Translate each requested label into offsets within the search
            # phrase once. Ignore leading and trailing presentation whitespace.
            prefix = len(projected.text) - len(projected.text.lstrip())
            indices = range(prefix, prefix + len(query))
            labels = [
                (
                    bisect_left(indices, link.start, key=projected.resume),
                    bisect_left(indices, link.end, key=projected.resume),
                    link,
                )
                for link in requested
            ]
            for found in _search(readable, query):
                start, end = readable.original(*found)
                if start >= offset and all(
                    _label_matches(readable, links, found[0] + a, found[0] + b, link, markdown)
                    for a, b, link in labels
                ):
                    yield _match(text, (start, end), readable.text, found, query)


def literal_spans(
    text: str, find: str, *, markdown: MarkdownPage | None, offset: int
) -> Iterator[tuple[int, int]]:
    """Yield distinct source occurrences without retaining a large page's matches."""
    matches = _matches(text, find, markdown=markdown, offset=offset)
    pending: tuple[int, int] | None = None
    for match in matches:
        if pending and match.start < pending[1]:
            pending = (pending[0], max(pending[1], match.end))
        else:
            if pending:
                yield pending
            pending = (match.start, match.end)
    if pending:
        yield pending


def find_spans(
    text: str, find: str, *, markdown: MarkdownPage | None, offset: int = 0
) -> FoundText:
    """Return where ``find`` matches ``text`` from ``offset`` on.

    ``markdown`` describes a Markdown rendering, or None for plain text.
    A query not found as written that holds ``|`` between two characters is
    searched as the alternatives it separates. Overlapping matches merge into one
    range.
    """
    matches = list(_matches(text, find, markdown=markdown, offset=offset))
    alternatives = () if matches else pipe_alternatives(find)
    for alternative in alternatives:
        matches.extend(_matches(text, alternative, markdown=markdown, offset=offset))
    matches.sort(key=lambda match: (match.start, match.end))
    merged: list[tuple[int, int]] = []
    for match in matches:
        if merged and match.start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], match.end))
        else:
            merged.append((match.start, match.end))
    words: dict[str, str] = {}
    if all(match.inside is not None for match in matches):
        for match in matches:
            if match.inside is not None and len(words) < _NAMED_WORDS:
                word = _longer_word(*match.inside)
                words.setdefault(word.casefold(), word)
    return FoundText(merged, tuple(words.values()), alternatives)
