"""Word paragraph content, list labels and the supported subset of Office Math."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from xml.etree.ElementTree import Element

_TRANSITIONAL = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_STRICT = "{http://purl.oclc.org/ooxml/wordprocessingml/main}"
_MATH = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/math}",
    "{http://purl.oclc.org/ooxml/officeDocument/math}",
)


def _operand(text: str) -> str:
    """Make grouping explicit when a fraction loses its two-dimensional layout."""
    return text if re.fullmatch(r"\w+(?:[.,]\d+)?", text) else f"({text})"


def _math(node: Element, depth: int = 0) -> str | None:
    """Never read an unknown math structure as its concatenated operands."""
    if depth >= 64:
        return None
    ns, _, name = node.tag.rpartition("}")
    ns += "}"
    if name in {"rPr", "ctrlPr", "oMathParaPr"}:
        return ""
    if name == "t":
        return node.text or ""
    if ns in _MATH and name == "f":
        kind = node.find(f"{ns}fPr/{ns}type")
        if kind is not None and kind.get(ns + "val") not in ("bar", "skw", "lin"):
            return None
        parts = []
        for part in ("num", "den"):
            child = node.find(ns + part)
            if child is None or not (value := _math(child, depth + 1)) or not value.strip():
                return None
            parts.append(_operand(value.strip()))
        return "/".join(parts)
    if name not in {"oMath", "oMathPara", "r", "num", "den"}:
        return None
    pieces = []
    for child in node:
        piece = _math(child, depth + 1)
        if piece is None:
            return None
        pieces.append(piece)
    return "".join(pieces)


@dataclass
class _DecimalList:
    template: str
    counter: int

    def advance(self) -> str:
        label = self.template.replace("%1", str(self.counter))
        self.counter += 1
        return label


def _value(parent: Element, w: str, name: str, default: str = "") -> str:
    child = parent.find(w + name)
    return child.get(w + "val", default) if child is not None else default


def _lists(numbering: Element, w: str) -> dict[str, _DecimalList]:
    """Each numId starts its own sequence, even when definitions are shared."""
    levels: dict[str, Element] = {}
    for abstract in numbering.findall(w + "abstractNum"):
        level = abstract.find(f"{w}lvl[@{w}ilvl='0']")
        if level is not None:
            levels[abstract.get(w + "abstractNumId", "")] = level
    lists = {}
    for instance in numbering.findall(w + "num"):
        level = levels.get(_value(instance, w, "abstractNumId"))
        override = instance.find(f"{w}lvlOverride[@{w}ilvl='0']")
        if override is not None and (replacement := override.find(w + "lvl")) is not None:
            level = replacement
        if level is None or _value(level, w, "numFmt") != "decimal":
            continue
        start = _value(level, w, "start", "0")
        if override is not None:
            start = _value(override, w, "startOverride", start)
        template = _value(level, w, "lvlText")
        if (
            len(template) > 256
            or not re.fullmatch(r"-?[0-9]{1,10}", start)
            or not re.fullmatch(r"[^%]*%1[^%]*", template)
        ):
            continue
        suffix = "" if _value(level, w, "suff") == "nothing" else " "
        lists[instance.get(w + "numId", "")] = _DecimalList(template + suffix, int(start))
    return lists


def paragraphs(
    root: Element, numbering: Element | None, styles: Element | None
) -> Iterator[tuple[str, bool]]:
    """Yield each paragraph once, flagging omissions for the search result."""
    w = _STRICT if root.tag == _STRICT + "document" else _TRANSITIONAL
    lists = _lists(numbering, w) if numbering is not None else {}
    style_numbers: dict[str, Element] = {}
    if styles is not None:
        for style in styles.findall(w + "style"):
            number = style.find(f"{w}pPr/{w}numPr")
            if number is not None:
                style_numbers[style.get(w + "styleId", "")] = number
    skip = {w + "p", w + "pPr", w + "rPr"}
    controls = {
        w + "tab": "\t",
        w + "ptab": "\t",
        w + "noBreakHyphen": "\u2011",
        w + "br": "\n",
        w + "cr": "\n",
    }
    for paragraph in root.iter(w + "p"):
        pieces = []
        partial = False
        props = paragraph.find(w + "pPr")
        if props is not None:
            number = props.find(w + "numPr")
            if number is None:
                number = style_numbers.get(_value(props, w, "pStyle"))
            if number is not None and (key := _value(number, w, "numId")) != "0":
                if key in lists and _value(number, w, "ilvl", "0") == "0":
                    pieces.append(lists[key].advance())
                else:
                    partial = True
                    pieces.append("[list marker omitted] ")

        # Property tabs are stops, and nested text boxes have their own turn.
        pending = list(reversed(paragraph))
        while pending:
            node = pending.pop()
            if node.tag.startswith(_MATH):
                formula = _math(node)
                if formula is None:
                    partial = True
                    pieces.append("[formula omitted]")
                else:
                    pieces.append(formula)
            elif node.tag.rsplit("}", 1)[-1] == "t":
                pieces.append(node.text or "")
            elif node.tag in controls:
                pieces.append(controls[node.tag])
            elif node.tag not in skip:
                pending.extend(reversed(node))
        yield "".join(pieces), partial
