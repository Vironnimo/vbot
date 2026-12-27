"""HTML list numbering shared by the mail and web Markdown converters."""

from __future__ import annotations

import re
from textwrap import indent
from typing import Any, override

from bs4 import BeautifulSoup, Tag
from markdownify import MarkdownConverter


class ListSoup(BeautifulSoup):
    """Handle optional list end tags while building the html.parser tree."""

    @override
    def handle_starttag(self, name: str, *args: Any, **kwargs: Any) -> Tag | None:
        # html.parser treats consecutive items as nested. Close them before
        # visibility checks and depth limits see an artificial chain of parents.
        if name == "li":
            for tag in reversed(self.tagStack):
                if tag.name in {"ol", "ul", "menu", "template"}:
                    break
                if tag.name == "li":
                    self.handle_endtag("li")
                    break
        elif name in {"option", "optgroup", "hr"}:
            if self.tagStack[-1].name == "option":
                self.handle_endtag("option")
            if name != "option" and self.tagStack[-1].name == "optgroup":
                self.handle_endtag("optgroup")
        return super().handle_starttag(name, *args, **kwargs)


def _ordinal(value: object, default: int) -> int:
    # Parse a signed HTML integer. Don't let a huge attribute inflate every marker.
    match = re.match(r"[ \t\n\r\f]*([+-]?)([0-9]+)", str(value))
    if not match:
        return default
    digits = match[2].lstrip("0") or "0"
    return int(match[1] + digits) if len(digits) <= 10 else default


class OrderedListConverter(MarkdownConverter):
    """Keep the actual item numbers, not just start + sibling count."""

    @override
    def convert_soup(self, soup: Tag) -> str:
        # Each rendering starts fresh, including a second view of the same tree.
        self._next_number: dict[int, int] = {}
        return super().convert_soup(soup)

    # markdownify's stubs omit the tag-specific hooks.
    @override
    def convert_li(self, el: Tag, text: str, parent_tags: set[str]) -> str:  # type: ignore[misc]
        parent = el.parent
        if parent is None or parent.name != "ol":
            return str(super().convert_li(el, text, parent_tags))  # type: ignore[misc]

        step = -1 if parent.has_attr("reversed") else 1
        number = self._next_number.get(id(parent))
        if number is None:
            default = len(parent.find_all("li", recursive=False)) if step < 0 else 1
            number = _ordinal(parent.get("start"), default)
        number = _ordinal(el.get("value"), number)
        self._next_number[id(parent)] = number + step
        if not (body := text.strip()):
            return "\n"
        marker = f"{number}. "
        return marker + indent(body, " " * len(marker)).lstrip() + "\n"
