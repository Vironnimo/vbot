"""Keep a Markdown document's link definitions local to the posts that use them."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable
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
    definition: str | None
    in_place: str | None = None


def fit_references(
    refs: list[InlineSpan], rest: str, budget: int, measure: Callable[[str], int]
) -> tuple[int, list[InlineSpan]]:
    """Reserve each needed definition once. Stop before the first link that won't fit."""
    selected: list[InlineSpan] = []
    seen: set[str] = set()
    first = bisect_left(refs, -len(rest), key=lambda ref: ref.start)
    for index in range(first, len(refs)):
        ref = refs[index]
        start, end = len(rest) + ref.start, len(rest) + ref.end
        if start >= budget:
            break
        extra = 0
        if ref.definition and ref.definition not in seen:
            extra = measure(ref.definition) + (0 if seen else measure("\n"))
            seen.add(ref.definition)
        if end + extra > budget or measure(rest[:end]) + extra > budget:
            # A single reference larger than a whole post must still make progress.
            if start:
                budget = min(budget, measure(rest[:start]))
            break
        budget -= extra
        selected.append(ref)
    return budget, selected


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
                    None,
                    in_place=_definition(token),
                )
            )
            continue
        if token.type != "inline" or not token.map or not token.children:
            continue
        hits = [child.meta for child in token.children if "span" in child.meta]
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
        for hit in hits:
            start, end = hit["span"]
            start += origins[bisect_right(inline_starts, start) - 1]
            end += origins[bisect_right(inline_starts, end - 1) - 1]
            definition = definitions[hit["label"]] if "label" in hit else None
            refs.append(InlineSpan(start, end, definition))
    return (text, refs) if any(ref.definition for ref in refs) else (message, [])
