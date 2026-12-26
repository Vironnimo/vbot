"""Keep a Markdown document's link definitions local to the posts that use them."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from markdown_it.rules_inline import StateInline
    from markdown_it.token import Token

type _Rule = Callable[[StateInline, bool], bool]


def _track(rule: _Rule) -> _Rule:
    """Let CommonMark resolve the link; retain its source range before token merging."""

    def tracked(state: StateInline, silent: bool) -> bool:
        start, first = state.pos, len(state.tokens)
        if not rule(state, silent):
            return False
        if not silent:
            for token in state.tokens[first:]:
                if token.type in ("link_open", "image", "code_inline"):
                    token.meta["span"] = (start, state.pos)
                    break
        return True

    return tracked


@dataclass(frozen=True, slots=True)
class InlineSpan:
    # Offsets from the end of the document survive list marker edits in earlier posts.
    start: int
    end: int
    definitions: tuple[str, ...] = ()
    in_place: str | None = None


def fit_references(
    refs: list[InlineSpan], rest: str, budget: int, measure: Callable[[str], int]
) -> tuple[int, list[InlineSpan], int]:
    """Return the body budget, reserved spans and any leading separator to skip."""
    selected: list[InlineSpan] = []
    seen: set[str] = set()
    in_place: set[str] = set()
    first = bisect_left(refs, -len(rest), key=lambda ref: ref.start)
    if first < len(refs) and (indent := re.match(r"(?: {4}| {0,3}\t)[ \t]*", rest)):
        # A continuation of an oversized list item can start its own post.
        # Four columns there create a code block. Only drop them on a line
        # the original parser identified as containing inline Markdown.
        ref = refs[first]
        if ref.in_place is None and not re.search(r"[\r\n]", rest[: len(rest) + ref.start]):
            return budget, [], indent.end()
    for index in range(first, len(refs)):
        ref = refs[index]
        start, end = len(rest) + ref.start, len(rest) + ref.end
        if start >= budget:
            break
        needed = [d for d in ref.definitions if d not in seen and d not in in_place]
        extra = sum(map(measure, needed))
        if needed and not seen:
            extra += measure("\n")
        if end + extra > budget or measure(rest[:end]) + extra > budget:
            if not start:
                if ref.in_place:
                    # The lists are already in separate posts. Never hard-split
                    # this invisible definition into visible fragments.
                    return budget, [], end
                # This link cannot fit even on a fresh post. Its definitions
                # are not reserved, including any shared with a later link.
                continue
            budget = min(budget, measure(rest[:start]))
            break
        seen.update(needed)
        budget -= extra
        selected.append(ref)
        if ref.in_place:
            # Later uses cannot be kept without this separator. Earlier uses
            # still need their reservation if a preferred cut precedes it.
            in_place.add(ref.in_place)
    return budget, selected, 0


def _definition(token: Token) -> str:
    # Lift nested definitions out of their original list or quote context.
    meta = token.meta
    destination = escape(meta["url"], quote=False)
    title = escape(meta["title"]).replace("\\", "\\\\").replace("\n", "&#10;")
    suffix = f' "{title}"' if title else ""
    return f"[{meta['label']}]: <{destination}>{suffix}\n"


def parse_markdown(message: str, *, references: bool) -> list[Token]:
    """Parse the original block structure once, resolving inline uses only if needed."""
    from markdown_it import MarkdownIt
    from markdown_it.rules_inline import backtick, image, link

    if not references:
        return MarkdownIt("commonmark").disable("inline").parse(message)
    parser = MarkdownIt("commonmark", {"store_labels": True, "inline_definitions": True})
    parser.inline.ruler.at("link", _track(link))
    parser.inline.ruler.at("image", _track(image))
    # Splitting an inline code example could activate a literal [label] next
    # to a real link with that name in the next post.
    parser.inline.ruler.at("backticks", _track(backtick))
    return parser.parse(message)


def _separates_lists(tokens: list[Token], index: int) -> bool:
    """Blank lines alone cannot keep adjacent lists with the same delimiter apart."""
    if index == 0 or tokens[index - 1].type != "ordered_list_close":
        return False
    previous = tokens[index - 1]
    while index < len(tokens) and tokens[index].type == "definition":
        index += 1
    return (
        index < len(tokens)
        and tokens[index].type == "ordered_list_open"
        and tokens[index].markup == previous.markup
    )


def _labels(token: Token) -> Iterator[str]:
    if "label" in token.meta:
        yield token.meta["label"]
    # Image descriptions have their own inline tree, with local offsets.
    for child in token.children or []:
        yield from _labels(child)


def _inline_spans(hits: list[Token], definitions: dict[str, str]) -> Iterator[InlineSpan]:
    """A link and the images inside its label must fit as one unit."""
    start, end = hits[0].meta["span"]
    needed: dict[str, None] = {}
    for hit in hits:
        left, right = hit.meta["span"]
        if left >= end:
            yield InlineSpan(start, end, tuple(needed))
            start = left
            needed.clear()
        end = max(end, right)
        for label in _labels(hit):
            needed[definitions[label]] = None
    yield InlineSpan(start, end, tuple(needed))


def resolve_references(message: str, tokens: list[Token]) -> tuple[str, list[InlineSpan]]:
    """Relocate standalone definitions without changing the original line numbers."""
    definitions: dict[str, str] = {}
    lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", message)
    separators: set[int] = set()
    for position, token in enumerate(tokens):
        if token.type == "definition" and token.map:
            definitions.setdefault(token.meta["id"], _definition(token))
            if token.level == 0 and _separates_lists(tokens, position):
                separators.add(position)
            elif token.level == 0:
                for index in range(*token.map):
                    lines[index] = "\n"
    if not definitions:
        return message, []

    text = "".join(lines)
    starts: list[int] = []
    offset = -len(text)
    for line in lines:
        starts.append(offset)
        offset += len(line)
    refs: list[InlineSpan] = []
    for position, token in enumerate(tokens):
        if position in separators and token.map:
            start, end = token.map
            refs.append(
                InlineSpan(
                    starts[start],
                    starts[end - 1] + len(lines[end - 1].rstrip("\r\n")),
                    in_place=_definition(token),
                )
            )
            continue
        if token.type != "inline" or not token.map or not token.children:
            continue
        hits = [child for child in token.children if "span" in child.meta]
        if not hits:
            continue
        # Inline offsets exclude list/quote prefixes and use normalized line breaks.
        inline_starts: list[int] = []
        origins: list[int] = []
        offset = 0
        for index, line in enumerate(token.content.split("\n"), token.map[0]):
            inline_starts.append(offset)
            origins.append(starts[index] + max(0, lines[index].find(line)) - offset)
            offset += len(line) + 1
        for span in _inline_spans(hits, definitions):
            start = span.start + origins[bisect_right(inline_starts, span.start) - 1]
            end = span.end + origins[bisect_right(inline_starts, span.end - 1) - 1]
            refs.append(InlineSpan(start, end, span.definitions))
    return (text, refs) if separators or any(ref.definitions for ref in refs) else (message, [])
