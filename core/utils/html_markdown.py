"""HTML structure shared by the email and web Markdown converters."""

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


# Superscript and subscript forms of the characters Unicode has them for.
_SUPERSCRIPT = str.maketrans("0123456789+-−–=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁻⁼⁽⁾")
_SUBSCRIPT = str.maketrans("0123456789+-−–=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₋₌₍₎")
_SCRIPT_CHARACTERS = frozenset("0123456789+-−–=()")
# Raised ordinal suffixes, which read as plain text after their number (1st, 2ème).
# A single raised letter after a number stays marked: it is often a footnote.
_ORDINAL_SUFFIXES = frozenset({"st", "nd", "rd", "th", "er", "re", "ème", "eme"})


def _script(node: Tag, text: str, translation: dict[int, int], mark: str) -> str:
    """Render a superscript or subscript so ``10<sup>5</sup>`` does not read as 105.

    Digits and signs take their Unicode forms (``10⁵``, ``²⁸⁹Fl``, ``H₂O``). Other
    content is marked (``10^n``, ``T_c``), except references and footnote links,
    footnote symbols, and an ordinal suffix after a number (``1<sup>st</sup>``).
    """
    plain = node.get_text()
    stripped = plain.strip()
    if not stripped or node.find("a") is not None:
        return text
    if all(character in _SCRIPT_CHARACTERS for character in stripped):
        return plain.translate(translation)
    if not any(character.isalnum() for character in stripped):
        return text
    before = node.previous_sibling
    if (
        mark == "^"
        and stripped.lower() in _ORDINAL_SUFFIXES
        and isinstance(before, str)
        and before[-1:].isdigit()
    ):
        return text
    body = text.strip()
    return f"{mark}{body}" if len(body) == 1 else f"{mark}({body})"


class StructuredMarkdown(MarkdownConverter):
    """Preserve list numbering, superscripts, subscripts and ruby readings."""

    annotations = True

    @override
    def convert_soup(self, soup: Tag) -> str:
        # Each rendering starts fresh, including a second view of the same tree.
        self._next_number: dict[int, int] = {}
        self._readings: dict[int, list[str]] = {}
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

    @override
    def convert_sup(self, el: Tag, text: str, parent_tags: set[str]) -> str:  # type: ignore[misc]
        if not self.annotations:
            return str(super().convert_sup(el, text, parent_tags))  # type: ignore[misc]
        if "_noformat" in parent_tags:
            return text
        return _script(el, text, _SUPERSCRIPT, "^")

    @override
    def convert_sub(self, el: Tag, text: str, parent_tags: set[str]) -> str:  # type: ignore[misc]
        if not self.annotations:
            return str(super().convert_sub(el, text, parent_tags))  # type: ignore[misc]
        if "_noformat" in parent_tags:
            return text
        return _script(el, text, _SUBSCRIPT, "_")

    def convert_rp(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        # Fallback parentheses for clients without ruby layout.
        return "" if self.annotations and el.parent and el.parent.name == "ruby" else text

    def convert_rt(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        if not self.annotations or not el.parent or el.parent.name != "ruby":
            return text
        self._readings.setdefault(id(el.parent), []).append(text.strip())
        return ""

    def convert_ruby(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        if not self.annotations:
            return text
        # Keep the base word intact, even when each character has its own
        # adjacent ruby element. Show the readings once after the word.
        readings = self._readings.pop(id(el), [])
        sibling = el.next_sibling
        if isinstance(sibling, Tag) and sibling.name == "ruby":
            self._readings[id(sibling)] = readings
            return text
        reading = "".join(readings)
        return f"{text}（{reading}）" if reading else text
