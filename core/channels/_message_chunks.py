"""Split outbound Channel text into platform-size chunks without breaking structure."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.channels._message_references import (
    InlineSpan,
    fit_references,
    parse_markdown,
    resolve_references,
)

if TYPE_CHECKING:
    from markdown_it.token import Token

# CommonMark fences: up to three spaces of indentation, then three or more backticks
# or tildes. A backtick fence's info string cannot itself contain a backtick.
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$")
_BREAK_SPACE = re.compile(r"[^\S\u00a0\u2007\u202f]")
_ORDERED_ITEM = re.compile(r"^((?: {0,3}>[ \t]?)*+)([ \t]*)([0-9]{1,9})([.)])(?=[ \t\r\n]|$)")
# A quote can start inside a list item, including nested bullet/number pairs.
_QUOTE_MARKER = re.compile(r" {0,3}(?:(?:[0-9]{1,9}[.)]|[-+*])[ \t]{1,4}+)*>[ \t]?")
_SLACK_MARKUP = re.compile(r"<(?:[a-zA-Z][a-zA-Z0-9+.-]*:|[!@#])[^<>\r\n]+>")


@dataclass(frozen=True)
class _Fence:
    opener: str
    marker: str
    start: int

    def closes(self, line: str) -> bool:
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            return False
        run = len(stripped) - len(stripped.lstrip(self.marker[0]))
        return run >= len(self.marker) and not stripped[run:].strip()


@dataclass(frozen=True)
class _ListItem:
    remaining: int
    item_end: int
    list_end: int
    quote: str
    indent: str
    number: str
    delimiter: str
    ordinal: int
    parent: _ListItem | None

    @property
    def dedent(self) -> bool:
        # Without its enclosing list, four columns start a code block.
        return len(self.indent.expandtabs(4)) >= 4

    @property
    def label(self) -> str:
        return self.number if int(self.number) == self.ordinal else str(self.ordinal)

    @property
    def marker(self) -> str:
        indent = "" if self.dedent else self.indent
        return f"{self.quote}{indent}{self.label}{self.delimiter}"

    def align_content(self, chunk: str, remaining: int) -> str:
        """Remove the parent indent while preserving code inside the renumbered item."""
        # Include the newline before the first sibling in the sibling slice.
        boundary = remaining - self.item_end - 1
        end = remaining - self.list_end
        start = "\n" + self.quote
        width_change = len(self.label) - len(self.number)
        # A wider marker needs extra space on this item's continuation lines.
        # Only reuse space from the removed indent within the post budget.
        original = start + self.indent + " " * max(0, -width_change)
        aligned = start + " " * min(len(self.indent), max(0, width_change))
        content = chunk[:boundary].replace(original, aligned)
        siblings = chunk[boundary:end].replace(start + self.indent, start)
        return content + siblings + chunk[end:]

    def starts_inside(self, rest: str) -> bool:
        # A wider ordinal on the first line can also make rest longer than
        # remaining. Only a real line boundary permits moving this item.
        start = len(rest) - self.remaining
        return start > 1 and rest[start - 1] == "\n"


def _list_lines(message: str, tokens: list[Token]) -> dict[int, _ListItem]:
    """Associate each list line, including lazy continuations, with its item.

    Key by the length of the remaining source. Earlier replacements can
    change the number of digits but leave the next suffix unchanged.
    """
    # Use the original block boundaries but measure the actual lines after
    # relocating definitions. Their line numbers, not their offsets, are stable.
    source = re.split(r"\r\n?|\n", message)
    suffixes = [len(message), *(len(message) - m.end() for m in re.finditer(r"\r\n?|\n", message))]
    lines: dict[int, _ListItem] = {}
    ordinals: dict[int, tuple[int, int]] = {}
    for token in tokens:
        if token.type == "ordered_list_open" and token.map:
            end = token.map[1]
            list_end = suffixes[end] if end < len(suffixes) else 0
            ordinals[token.level + 1] = int(token.attrs.get("start", 1)), list_end
        elif token.type == "list_item_open" and token.info and token.map:
            start, end = token.map
            ordinal, list_end = ordinals[token.level]
            ordinals[token.level] = ordinal + 1, list_end
            marker = _ORDERED_ITEM.match(source[start])
            if marker is None:
                continue
            remaining = suffixes[start]
            item_end = suffixes[end] if end < len(suffixes) else 0
            quote, indent, number, delimiter = marker.groups()
            item = _ListItem(
                remaining,
                item_end,
                list_end,
                quote,
                indent,
                number,
                delimiter,
                ordinal,
                lines.get(remaining),
            )
            for line in range(start, end):
                if source[line].strip():
                    lines[suffixes[line]] = item
    return lines


def _quote_lines(message: str, tokens: list[Token]) -> list[tuple[int, int]]:
    """Index quote depth at each source line, including lazy continuation lines."""
    starts = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", message))]
    changes = [0] * (len(starts) + 1)
    for token in tokens:
        if token.type == "blockquote_open" and token.map:
            start, end = token.map
            changes[start] += 1
            changes[end] -= 1
    depth = 0
    lines = []
    for i, start in enumerate(starts):
        depth += changes[i]
        lines.append((start - len(message), depth))
    return lines


def _quote_prefix(lines: list[tuple[int, int]], rest: str, position: int) -> tuple[str, int]:
    index = bisect_right(lines, position, key=lambda line: line[0]) - 1
    if index < 0:
        return "", 0
    start, depth = lines[index]
    offset = 0
    if position == start:
        while depth and (match := _QUOTE_MARKER.match(rest, offset)):
            offset = match.end()
            depth -= 1
    elif depth and rest.startswith(">"):
        # A comparison in the middle of a line is not another quote marker.
        return "> " * depth + "\\", 0
    return "> " * depth, offset


def _setext_headings(message: str, tokens: list[Token]) -> list[InlineSpan]:
    """Keep a heading and its underline together, ignoring rules and code samples."""
    starts = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", message)), len(message)]
    spans: list[InlineSpan] = []
    for token in tokens:
        if token.type == "heading_open" and token.markup in ("-", "=") and token.map:
            first, after = token.map
            end = starts[after]
            while end and message[end - 1] in "\r\n":
                end -= 1
            spans.append(InlineSpan(starts[first] - len(message), end - len(message)))
    return spans


def _keep_span(
    spans: list[InlineSpan],
    rest: str,
    tail: str,
    budget: int,
    limit: int,
    measure: Callable[[str], int],
) -> int | None:
    """Finish a short heading or Slack expression, or move it to the next post."""
    index = bisect_right(spans, -len(tail), key=lambda span: span.start) - 1
    if index < 0:
        return None
    span = spans[index]
    start, end = len(rest) + span.start, len(rest) + span.end
    if start < 0 or not span.start < -len(tail) < span.end:
        return None
    if measure(rest[:end]) <= budget:
        return end
    if start > 0 and measure(rest[start:end]) <= limit:
        return start
    return None


def utf16_length(text: str) -> int:
    """Count code units, including one for each unpaired surrogate."""
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def split_message(
    message: str,
    limit: int,
    *,
    measure: Callable[[str], int] = len,
    code_fences: bool = True,
    ordered_lists: bool = False,
    reference_links: bool = False,
    block_quotes: bool = False,
    slack_markup: bool = False,
) -> list[str]:
    """Split ``message`` into chunks whose ``measure`` never exceeds ``limit``.

    Cuts prefer a paragraph break, then a line break, then whitespace; only a single
    token longer than a whole chunk is cut hard, and then between graphemes where
    possible. With ``code_fences`` (for platforms rendering Markdown), a chunk that
    ends inside a fenced code block closes the fence and the next chunk reopens it
    with the same opener line; the added markers count toward ``limit``. ``measure``
    must be additive over concatenation (code points by default).
    """
    if limit <= 0:
        raise ValueError("max_chars must be positive")
    chunks: list[str] = []
    refs: list[InlineSpan] = []
    lines: dict[int, _ListItem] = {}
    quotes: list[tuple[int, int]] = []
    spans: list[InlineSpan] = []
    if slack_markup and measure(message) > limit:
        spans = [
            InlineSpan(m.start() - len(message), m.end() - len(message))
            for m in _SLACK_MARKUP.finditer(message)
        ]
    references = reference_links and "]:" in message
    if (ordered_lists or references or block_quotes) and measure(message) > limit:
        tokens = parse_markdown(message, references=references)
        if references:
            message, refs = resolve_references(message, tokens)
        if ordered_lists:
            lines = _list_lines(message, tokens)
            spans = _setext_headings(message, tokens)
        if block_quotes and ">" in message:
            quotes = _quote_lines(message, tokens)
    rest = message
    source_position = -len(message)
    fence: _Fence | None = None
    while rest:
        prefix = f"{fence.opener}\n" if fence is not None else ""
        quote_end = 0
        if quotes and fence is None:
            quote, quote_end = _quote_prefix(quotes, rest, source_position)
            # A cut at trailing whitespace can leave just the line ending.
            # An empty quote marker there would end the quoted paragraph
            # before its unmarked continuation on the next line.
            if quote and (newline := re.match(r"[ \t]*(?:\r\n?|\n)", rest)):
                rest = rest[newline.end() :]
                source_position = -len(rest)
                continue
            if measure(quote) + measure(rest[0]) <= limit:
                prefix = quote
        if (
            ordered_lists
            and fence is None
            and (sign := re.match(r"( {0,3})[-+](?=[ \t])", rest))
            and source_position > -len(message)
            and message[source_position - 1] not in "\r\n"
            and measure(prefix + "\\" + sign[0]) <= limit
        ):
            # A sign in the middle of a sentence becomes a bullet on a fresh post.
            prefix += sign[1] + "\\"
            rest = rest[len(sign[1]) :]
        budget = limit - measure(prefix)
        selected: list[InlineSpan] = []
        if refs:
            budget, selected, skip = fit_references(refs, rest, budget, measure)
            if skip:
                rest = rest[skip:].lstrip("\r\n")
                source_position = -len(rest)
                continue
        # A longer suffix cannot fit in UTF-16. Avoid encoding it on every cut.
        if (measure is not utf16_length or len(rest) <= budget) and measure(rest) <= budget:
            chunk, tail, fence = prefix + rest, "", None
        else:
            chunk, tail, fence = _next_chunk(
                rest, prefix, budget + measure(prefix), measure, code_fences, quote_end
            )
        for ref in selected:
            if ref.start < -len(tail) < ref.end:
                # A whitespace break inside the link label would lose the link.
                end = len(rest) + ref.end
                chunk, tail = prefix + rest[:end], rest[end:]
                break
        if spans and tail and fence is None:
            cut = _keep_span(spans, rest, tail, budget, limit, measure)
            if cut is not None:
                chunk, tail = prefix + rest[:cut].rstrip(" \t\r\n"), rest[cut:]
        marker = None
        if fence is None and (item := lines.get(len(tail))):
            # A multiline item fits better at the start of the next post.
            # If it already starts this post, retain the ordinary hard split.
            while item.parent and item.parent.starts_inside(rest):
                item = item.parent
            if len(tail) < item.remaining and item.starts_inside(rest):
                start = len(rest) - item.remaining
                chunk, tail = prefix + rest[: start - 1], rest[start:]
            if len(tail) == item.remaining and measure(item.marker) < limit:
                marker = item.marker
        definitions = dict.fromkeys(
            definition
            for ref in selected
            if ref.end <= -len(tail)
            for definition in ref.definitions
        )
        for ref in selected:
            if ref.in_place and ref.end <= -len(tail):
                definitions.pop(ref.in_place, None)
                # Moving a multiline item may leave only the invisible list
                # separator. The next post budgets its own definitions afresh.
                if chunk.strip() == rest[len(rest) + ref.start : len(rest) + ref.end].strip():
                    chunk = ""
        first = lines.get(-source_position)
        if first and first.remaining == -source_position and first.dedent:
            chunk = first.align_content(chunk, len(rest))
        if definitions:
            chunk = "".join(definitions) + "\n" + chunk
        # The regenerated ordinal may be wider than the source (9 -> 10).
        # Locate the new line in the original quote map before replacing it.
        source_position = -len(tail)
        rest = _ORDERED_ITEM.sub(marker, tail, count=1) if marker else tail
        _append(chunks, chunk)
    return chunks


def _next_chunk(
    rest: str,
    prefix: str,
    limit: int,
    measure: Callable[[str], int],
    code_fences: bool,
    quote_end: int,
) -> tuple[str, str, _Fence | None]:
    reserve = 0  # Room kept for a closing fence marker.
    while True:
        budget = limit - measure(prefix) - reserve
        if (prefix or reserve) and _fitting_length(rest, budget, measure) == 0:
            # The fence markers alone exhaust the chunk: continue as plain text.
            cut, resume = _choose_cut(rest, limit, measure)
            return rest[:cut], rest[resume:], None
        cut, resume = _choose_cut(
            rest, budget, measure, keep_opener=code_fences and not prefix, earliest=quote_end + 1
        )
        body = prefix + rest[:cut]
        fence = _open_fence(body) if code_fences else None
        if (
            fence is not None
            and fence.start > len(prefix)
            and fence.start + len(fence.opener) == len(body)
        ):
            # A cut on the opener itself would post an empty block and
            # repeat the opener's newline as the first line of code.
            return body[: fence.start].rstrip("\r\n"), rest[fence.start - len(prefix) :], None
        closing = "\n" + fence.marker if fence is not None else ""
        if measure(closing) <= reserve:
            if fence is not None:
                # The boundary can be a literal field or line separator in code.
                resume = cut
            return body + closing, rest[resume:], fence
        reserve = measure(closing)


def _choose_cut(
    text: str,
    budget: int,
    measure: Callable[[str], int],
    *,
    keep_opener: bool = False,
    earliest: int = 1,
) -> tuple[int, int]:
    """Return (chunk end, next start) within ``budget`` using the preferred boundary."""
    end = _fitting_length(text, budget, measure)
    if end == 0:
        # Not even one character fits. Send one grapheme to guarantee progress.
        step = _grapheme_cut(text, end)
        return step, step
    if keep_opener:
        newline = text.find("\n", 0, end + 1)
        if newline >= 0 and _FENCE_OPEN.fullmatch(text[:newline]):
            # Keep some code with its opening line. Otherwise a long first
            # token can put an entirely empty code block in its own message.
            content = re.search(r"\S", text[newline + 1 : end])
            earliest = newline + 2 + content.start() if content else end
    # A separator starting right after the window is as good as one inside it.
    for separator in ("\n\n", "\n"):
        index = text.rfind(separator, 0, end + len(separator))
        if index >= max(end // 2, earliest):
            return index, index + len(separator)
    spaces = [match.start() for match in _BREAK_SPACE.finditer(text, 0, end + 1)]
    if spaces and spaces[-1] >= earliest:
        return spaces[-1], spaces[-1] + 1
    cut = _grapheme_cut(text, end)
    return cut, cut


def _fitting_length(text: str, budget: int, measure: Callable[[str], int]) -> int:
    if measure is utf16_length:
        # Each code point takes one or two units. Probe only within this chunk.
        high = max(0, min(len(text), budget))
        if utf16_length(text[:high]) <= budget:
            return high
        low = max(0, budget // 2)
        while high - low > 1:
            middle = (low + high) // 2
            if utf16_length(text[:middle]) <= budget:
                low = middle
            else:
                high = middle
        return low
    used = 0
    for index, character in enumerate(text):
        used += measure(character)
        if used > budget:
            return index
    return len(text)


def _grapheme_cut(text: str, end: int) -> int:
    """Keep complete extended graphemes when one fits. Never normalize the text."""
    import regex

    for cluster in regex.finditer(r"\X", text):
        if cluster.end() > end:
            # A single cluster can exceed the whole budget.
            return cluster.start() or end or cluster.end()
    return end


def _open_fence(text: str) -> _Fence | None:
    fence: _Fence | None = None
    offset = 0
    for line in text.split("\n"):
        if fence is not None:
            if fence.closes(line):
                fence = None
        elif match := _FENCE_OPEN.match(line):
            fence = _Fence(opener=line, marker=match.group(1), start=offset)
        offset += len(line) + 1
    return fence


def _append(chunks: list[str], chunk: str) -> None:
    if chunk.strip():
        chunks.append(chunk)
