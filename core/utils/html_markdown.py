"""HTML structure shared by the email and web Markdown converters."""

from __future__ import annotations

import re
from collections.abc import Callable
from itertools import groupby
from textwrap import indent
from typing import Any, override

from bs4 import BeautifulSoup, NavigableString, Tag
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


def _list_marker(number: int, style: object) -> str:
    """HTML ordered-list labels fall back to decimal outside their range."""
    if style in ("A", "a") and number > 0:
        label = ""
        while number:
            number, digit = divmod(number - 1, 26)
            label = chr(ord("A") + digit) + label
    elif style in ("I", "i") and 1 <= number <= 3999:
        label = (
            "M" * (number // 1000)
            + ("", "C", "CC", "CCC", "CD", "D", "DC", "DCC", "DCCC", "CM")[number // 100 % 10]
            + ("", "X", "XX", "XXX", "XL", "L", "LX", "LXX", "LXXX", "XC")[number // 10 % 10]
            + ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX")[number % 10]
        )
    else:
        return str(number)
    return label.lower() if style in ("a", "i") else label


def selected_options(field: Tag) -> set[int]:
    """Identify selected options before removing hidden ones, including implicit defaults."""
    options = [option for option in field.find_all("option") if isinstance(option, Tag)]
    selected = [id(option) for option in options if option.has_attr("selected")]
    if field.has_attr("multiple"):
        return set(selected)
    if selected:
        return {selected[-1]}
    if _ordinal(field.get("size"), 1) <= 1:
        for option in options:
            group = option.parent
            if not option.has_attr("disabled") and not (
                group and group.name == "optgroup" and group.has_attr("disabled")
            ):
                return {id(option)}
    return set()


def select_text(
    field: Tag,
    hidden: Callable[[Tag], bool] | None = None,
    *,
    selected: set[int] | None = None,
) -> str:
    """Keep each visible option's label, selection and group together."""
    if selected is None:
        selected = selected_options(field)
    options = (
        option
        for option in field.find_all("option")
        if isinstance(option, Tag) and not (hidden and hidden(option))
    )
    labels: list[str] = []
    # Group by identity. BeautifulSoup compares tags by contents, even for
    # separate groups offering the same options.
    for _, choices in groupby(options, key=lambda option: id(option.parent)):
        entries: list[str] = []
        for option in choices:
            marker = "[x] " if id(option) in selected else "[ ] "
            label = option.get("label") or " ".join(
                text
                for node in option.strings
                if (text := node.strip())
                and not (
                    hidden and node.parent and node.parent is not option and hidden(node.parent)
                )
            )
            entries.append(marker + str(label))
        parent = option.parent
        group = parent.get("label") if parent and parent.name == "optgroup" else None
        text = "; ".join(entries)
        labels.append(f"{group} ({text})" if group else text)
    return "; ".join(labels)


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
    # Linked digits were translated before Markdown added the link destination.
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

    @override
    def process_tag(self, node: Tag, parent_tags: set[str] | None = None) -> str:  # type: ignore[misc]
        # Translate the entire linked number before Markdown adds URLs.
        # A link may wrap only part of an exponent or index.
        if (
            self.annotations
            and node.name in {"sup", "sub"}
            and "reference" not in node.get_attribute_list("class")
            and (links := node.find_all("a"))
            and _SCRIPT_CHARACTERS.issuperset(node.get_text().strip())
            and all(
                isinstance(link, Tag)
                and link.get("role") != "doc-noteref"
                and link.has_attr("href")
                and not str(link["href"]).startswith("#")
                for link in links
            )
        ):
            parent_tags = (parent_tags or set()) | {f"_linked_{node.name}"}
        return str(super().process_tag(node, parent_tags))  # type: ignore[misc]

    @override
    def process_text(  # type: ignore[misc]
        self, el: NavigableString, parent_tags: set[str] | None = None
    ) -> str:
        text = str(super().process_text(el, parent_tags))  # type: ignore[misc]
        if parent_tags and "_noformat" not in parent_tags:
            if "_linked_sup" in parent_tags:
                return text.translate(_SUPERSCRIPT)
            if "_linked_sub" in parent_tags:
                return text.translate(_SUBSCRIPT)
        return text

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
        style = el.get("type")
        if style not in ("1", "a", "A", "i", "I"):
            style = parent.get("type")
        label = _list_marker(number, style) if self.annotations else str(number)
        marker = f"{label}. "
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
