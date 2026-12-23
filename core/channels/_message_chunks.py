"""Split outbound Channel text into platform-size chunks without breaking structure."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

# CommonMark fences: up to three spaces of indentation, then three or more backticks
# or tildes. A backtick fence's info string cannot itself contain a backtick.
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$")
_BREAK_SPACE = re.compile(r"[^\S\u00a0\u2007\u202f]")
_ORDERED_ITEM = re.compile(r"^( {0,3})([0-9]{1,9})([.)])(?=[ \t]|$)")
_BLOCK_START = re.compile(
    r"^ {0,3}(?:>|#{1,6}(?:\s|$)|[-+*](?:\s|$)|(?:- *){3,}$|(?:\* *){3,}$|(?:_ *){3,}$|=+\s*$)"
)


@dataclass(frozen=True)
class _Fence:
    opener: str
    marker: str

    def closes(self, line: str) -> bool:
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            return False
        run = len(stripped) - len(stripped.lstrip(self.marker[0]))
        return run >= len(self.marker) and not stripped[run:].strip()


@dataclass(frozen=True)
class _ListItem:
    remaining: int
    indent: str
    number: str
    delimiter: str
    ordinal: int
    parent: _ListItem | None

    @property
    def marker(self) -> str:
        label = self.number if int(self.number) == self.ordinal else str(self.ordinal)
        return f"{self.indent}{label}{self.delimiter}"

    def contains(self, line: str) -> bool:
        content_indent = len(self.indent) + len(self.number) + 2
        return line.startswith((" " * content_indent, "\t"))

    def starts_inside(self, rest: str) -> bool:
        # A wider ordinal on the first line can also make rest longer than
        # remaining. Only a real line boundary permits moving this item.
        start = len(rest) - self.remaining
        return start > 1 and rest[start - 1] == "\n"


def _list_lines(message: str) -> dict[int, _ListItem]:
    """Associate each list line, including lazy continuations, with its item.

    Key by the length of the remaining source. Earlier replacements can
    change the number of digits but leave the next suffix unchanged.
    """
    lines: dict[int, _ListItem] = {}
    remaining = len(message)
    fence: _Fence | None = None
    current: _ListItem | None = None
    blank = False
    for line in message.split("\n"):
        if fence:
            if fence.closes(line):
                fence = None
        elif opener := _FENCE_OPEN.match(line):
            fence = _Fence(line, opener.group(1))
            while current and not current.contains(line):
                current = current.parent
        elif item := _ORDERED_ITEM.match(line):
            indent, number, delimiter = item.groups()
            # A nested list has its own counter. Resume its parent when
            # the next marker returns to the outer indentation.
            ordinal = int(number)
            while current and not current.contains(line):
                if current.indent == indent and current.delimiter == delimiter:
                    ordinal = current.ordinal + 1
                current = current.parent
            current = _ListItem(remaining, indent, number, delimiter, ordinal, current)
            lines[remaining] = current
        elif current and line.strip():
            # CommonMark lets ordinary paragraph text continue without
            # indentation. A new block after a blank line must be indented.
            if blank or _BLOCK_START.match(line):
                while current and not current.contains(line):
                    current = current.parent
            if current:
                lines[remaining] = current
        blank = not line.strip()
        remaining -= len(line) + 1
    return lines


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
    lines = _list_lines(message) if ordered_lists and measure(message) > limit else {}
    rest = message
    fence: _Fence | None = None
    while rest:
        prefix = f"{fence.opener}\n" if fence is not None else ""
        # A longer suffix cannot fit in UTF-16. Avoid encoding it on every cut.
        if (measure is not utf16_length or len(rest) <= limit) and measure(prefix) + measure(
            rest
        ) <= limit:
            _append(chunks, prefix + rest)
            break
        chunk, tail, fence = _next_chunk(rest, prefix, limit, measure, code_fences)
        if fence is None and (item := lines.get(len(tail))):
            # A multiline item fits better at the start of the next post.
            # If it already starts this post, retain the ordinary hard split.
            while item.parent and item.parent.starts_inside(rest):
                item = item.parent
            if len(tail) < item.remaining and item.starts_inside(rest):
                start = len(rest) - item.remaining
                chunk, tail = prefix + rest[: start - 1], rest[start:]
            if len(tail) == item.remaining and measure(item.marker) < limit:
                tail = _ORDERED_ITEM.sub(item.marker, tail, count=1)
        rest = tail
        _append(chunks, chunk)
    return chunks


def _next_chunk(
    rest: str,
    prefix: str,
    limit: int,
    measure: Callable[[str], int],
    code_fences: bool,
) -> tuple[str, str, _Fence | None]:
    reserve = 0  # Room kept for a closing fence marker.
    while True:
        budget = limit - measure(prefix) - reserve
        if (prefix or reserve) and _fitting_length(rest, budget, measure) == 0:
            # The fence markers alone exhaust the chunk: continue as plain text.
            cut, resume = _choose_cut(rest, limit, measure)
            return rest[:cut], rest[resume:], None
        cut, resume = _choose_cut(rest, budget, measure, keep_opener=code_fences and not prefix)
        body = prefix + rest[:cut]
        fence = _open_fence(body) if code_fences else None
        closing = "\n" + fence.marker if fence is not None else ""
        if measure(closing) <= reserve:
            if fence is not None:
                # The boundary can be a literal field or line separator in code.
                resume = cut
            return body + closing, rest[resume:], fence
        reserve = measure(closing)


def _choose_cut(
    text: str, budget: int, measure: Callable[[str], int], *, keep_opener: bool = False
) -> tuple[int, int]:
    """Return (chunk end, next start) within ``budget`` using the preferred boundary."""
    end = _fitting_length(text, budget, measure)
    if end == 0:
        # Not even one character fits. Send one grapheme to guarantee progress.
        step = _grapheme_cut(text, end)
        return step, step
    earliest = 1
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
    for line in text.split("\n"):
        if fence is not None:
            if fence.closes(line):
                fence = None
            continue
        match = _FENCE_OPEN.match(line)
        if match is not None:
            fence = _Fence(opener=line, marker=match.group(1))
    return fence


def _append(chunks: list[str], chunk: str) -> None:
    if chunk.strip():
        chunks.append(chunk)
