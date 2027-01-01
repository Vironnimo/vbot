"""Word paragraph content, list labels and the supported subset of Office Math."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

_TRANSITIONAL = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_STRICT = "{http://purl.oclc.org/ooxml/wordprocessingml/main}"
_MATH = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/math}",
    "{http://purl.oclc.org/ooxml/officeDocument/math}",
)
_DRAWING_PROPERTIES = {
    "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr",
    "{http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing}docPr",
}

# Adobe Symbol encoding. Word stores the byte in the F000 private-use range.
# Leave font-specific pieces of large delimiters and unknown slots unmapped.
_SYMBOL = {
    start + index: char
    for start, chars in (
        (0x20, " !∀#∃%&∋()∗+,−./"),
        (0x30, "0123456789:;<=>?"),
        (0x40, "≅ΑΒΧ∆ΕΦΓΗΙϑΚΛΜΝΟ"),
        (0x50, "ΠΘΡΣΤΥςΩΞΨΖ[∴]⊥_"),
        (0x61, "αβχδεφγηιϕκλµνο"),
        (0x70, "πθρστυϖωξψζ{|}∼"),
        (0xA0, "€ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓"),
        (0xB0, "°±″≥×∝∂•÷≠≡≈…"),
        (0xBF, "↵ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉"),
        (0xD0, "∠∇"),
        (0xD5, "∏√⋅¬∧∨⇔⇐⇑⇒⇓◊〈"),
        (0xE5, "∑"),
        (0xF1, "〉∫⌠"),
        (0xF5, "⌡"),
    )
    for index, char in enumerate(chars)
}


def _symbol(node: Element, w: str) -> str | None:
    code = node.get(w + "char", "")
    if node.get(w + "font", "").casefold() != "symbol" or not re.fullmatch(
        r"(?:[fF]0|00)?[0-9a-fA-F]{2}", code
    ):
        return None
    return _SYMBOL.get(int(code[-2:], 16))


def _operand(text: str) -> str:
    """Make grouping explicit when a fraction loses its two-dimensional layout."""
    return text if re.fullmatch(r"\w+(?:[.,]\d+)?", text) else f"({text})"


@dataclass(frozen=True, slots=True)
class _Fraction:
    text: str


class _Struck(str):
    """Adjacent runs can be fragments of the same struck word."""


def _render(pieces: list[str | _Fraction], offsets: list[int] | None = None) -> str:
    """Keep a fraction distinct from adjacent operands without splitting text runs."""
    result = []
    for index, piece in enumerate(pieces):
        if isinstance(piece, _Struck):
            text = re.sub(r"\r\n?|\n", "]\n[struck out: ", piece)
            if not index or not isinstance(pieces[index - 1], _Struck):
                text = "[struck out: " + text
            if index + 1 == len(pieces) or not isinstance(pieces[index + 1], _Struck):
                text += "]"
        elif isinstance(piece, str):
            text = piece
        else:
            before = pieces[index - 1] if index else ""
            after = pieces[index + 1] if index + 1 < len(pieces) else ""
            left = (
                isinstance(before, _Fraction)
                or before[-1:].isalnum()
                or before.endswith((")", "]", "}"))
            )
            right = (
                isinstance(after, _Fraction)
                or after[:1].isalnum()
                or after.startswith(("(", "[", "{"))
            )
            text = f"({piece.text})" if left or right else piece.text
            if left:
                text = " " + text
            if right and isinstance(after, str):
                text += " "
        result.append(text)
        if offsets is not None:
            offsets.append(offsets[-1] + len(text))
    return "".join(result)


def _math(node: Element, depth: int = 0) -> list[str | _Fraction] | None:
    """Never read an unknown math structure as its concatenated operands."""
    if depth >= 64:
        return None
    ns, _, name = node.tag.rpartition("}")
    ns += "}"
    if name in {"rPr", "ctrlPr", "oMathParaPr"}:
        return []
    if name == "t":
        return [node.text] if node.text else []
    if ns in _MATH and name == "f":
        kind = node.find(f"{ns}fPr/{ns}type")
        if kind is not None and kind.get(ns + "val") not in ("bar", "skw", "lin"):
            return None
        parts = []
        for part in ("num", "den"):
            child = node.find(ns + part)
            if child is None or not (value := _math(child, depth + 1)):
                return None
            text = _render(value).strip()
            if not text:
                return None
            parts.append(_operand(text))
        return [_Fraction("/".join(parts))]
    if name not in {"oMath", "oMathPara", "r", "num", "den"}:
        return None
    pieces: list[str | _Fraction] = []
    for child in node:
        piece = _math(child, depth + 1)
        if piece is None:
            return None
        pieces.extend(piece)
    return pieces


@dataclass(frozen=True, slots=True)
class _DecimalList:
    template: str
    start: int


def _value(parent: Element, w: str, name: str, default: str = "") -> str:
    child = parent.find(w + name)
    return child.get(w + "val", default) if child is not None else default


def _dropdown_selection(dropdown: Element, w: str) -> str | None:
    """The saved result is a zero-based index. A default is not a selection."""
    results = dropdown.findall(w + "result")
    if len(results) != 1:
        return None
    value = results[0].get(w + "val", "").strip().removeprefix("+")
    if not value.isascii() or not value.isdecimal():
        return None
    entries = dropdown.findall(w + "listEntry")
    try:
        index = int(value.lstrip("0") or "0")
    except ValueError:
        return None
    return entries[index].get(w + "val") if index < len(entries) else None


def _switch(parent: Element, w: str, name: str) -> bool | None:
    values = parent.findall(w + name)
    if len(values) != 1:
        return None
    match values[0].get(w + "val", "true").lower():
        case "true" | "1" | "on":
            return True
        case "false" | "0" | "off":
            return False
        case _:
            return None


def _selection(control: Element, w: str) -> str | None:
    if control.tag == w + "ddList":
        return _dropdown_selection(control, w)
    checked = _switch(control, w, "checked")
    if checked is None:
        return None
    return "[x]" if checked else "[ ]"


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


def _style_numbers(styles: Element, w: str) -> dict[str, Element]:
    """The first numPr in a basedOn chain wins, including an explicit numId 0."""
    numbers = {}
    parents = {}
    for style in styles.findall(w + "style"):
        if not (key := style.get(w + "styleId")):
            continue
        number = style.find(f"{w}pPr/{w}numPr")
        if number is not None:
            numbers[key] = number
        elif parent := _value(style, w, "basedOn"):
            parents[key] = parent

    # Consume each link once. A cycle ends at an already consumed link.
    while parents:
        child, parent = parents.popitem()
        chain = [child]
        while parent in parents:
            chain.append(parent)
            parent = parents.pop(parent)
        if parent in numbers:
            for child in chain:
                numbers[child] = numbers[parent]
    return numbers


def _current_paragraphs(root: Element, w: str) -> Iterator[Element]:
    """Skip superseded content, including nested paragraphs and deleted rows."""
    pending = [root]
    removed = {w + "del", w + "moveFrom"}
    while pending:
        node = pending.pop()
        if node.tag in removed:
            continue
        if node.tag == w + "tr" and node.find(f"{w}trPr/{w}del") is not None:
            continue
        if node.tag == w + "p":
            yield node
        pending.extend(reversed(node))


@dataclass(frozen=True, slots=True)
class PageReference:
    kind: str
    variant: str
    section: int
    node: Element
    conditional: bool


def document_body(root: Element) -> Element | None:
    """Select the body in the same Word namespace the paragraph reader uses."""
    for namespace in (_STRICT, _TRANSITIONAL):
        if root.tag == namespace + "document":
            return root.find(namespace + "body")
    return None


def page_references(body: Element, settings: Element | None) -> Iterator[PageReference]:
    """Resolve section inheritance before deciding which variants are enabled."""
    w = _STRICT if body.tag.startswith(_STRICT) else _TRANSITIONAL

    def enabled(owner: Element | None, name: str) -> bool:
        flag = owner.find(w + name) if owner is not None else None
        return flag is not None and flag.get(w + "val", "true").lower() not in {"0", "false", "off"}

    even = enabled(settings, "evenAndOddHeaders")
    inherited: dict[tuple[str, str], Element] = {}
    kinds = {w + "headerReference": "header", w + "footerReference": "footer"}
    # Current sections end at a paragraph's properties or at the end of the body.
    # Do not follow the old properties under sectPrChange or pPrChange.
    sections = [
        section
        for p in _current_paragraphs(body, w)
        if (section := p.find(f"{w}pPr/{w}sectPr")) is not None
    ]
    sections.extend(body.findall(w + "sectPr"))
    for index, section in enumerate(sections, 1):
        first = enabled(section, "titlePg")
        for node in section:
            if kind := kinds.get(node.tag):
                variant = node.get(w + "type", "")
                if variant not in {"default", "first", "even"}:
                    variant = "unknown"
                inherited[kind, variant] = node
        for (kind, variant), node in inherited.items():
            if (variant == "first" and not first) or (variant == "even" and not even):
                continue
            conditional = len(sections) > 1 or even or (first and variant != "first")
            yield PageReference(kind, variant, index, node, conditional)


@dataclass
class _NoteAnchors:
    """Pair range markers by id across paragraphs. A reference alone is a point."""

    starts: dict[str, tuple[int, str, int]] = field(default_factory=dict)
    ranges: dict[str, str] = field(default_factory=dict)

    def references(
        self,
        w: str,
        number: int,
        text: str,
        marks: list[tuple[Element, int]],
        offsets: list[int],
    ) -> Iterator[tuple[str, str, str]]:
        for node, position in marks:
            key = node.get(w + "id", "")
            offset = offsets[position]
            if node.tag == w + "commentRangeStart":
                self.starts[key] = (number, text, offset)
            elif node.tag == w + "commentRangeEnd":
                start = self.starts.pop(key, None)
                if start is not None:
                    first, source, left = start
                    right = offset if first == number else len(source)
                    # Bound quoted context even for many overlapping ranges.
                    quote = source[left : min(right, left + 120)]
                    if first != number or right - left > 120:
                        quote += "..."
                    span = (
                        f"paragraph {first}" if first == number else f"paragraphs {first}-{number}"
                    )
                    self.ranges[key] = f"on {json.dumps(quote, ensure_ascii=False)} ({span})"
            else:
                comment = node.tag == w + "commentReference"
                where = self.ranges.pop(key, "") if comment else ""
                if not where:
                    quote = text[max(0, offset - 120) : offset]
                    where = f"at paragraph {number}"
                    if quote:
                        where += " after " + json.dumps(quote, ensure_ascii=False)
                yield "comment" if comment else "footnote", key, where


def paragraphs(
    stories: list[tuple[str, Element]],
    numbering: Element | None,
    styles: Element | None,
    links: dict[Element, str],
    note_parts: dict[str, Element],
) -> Iterator[tuple[str, str, bool]]:
    """Parse shared definitions once; headers cannot advance the body's lists."""
    w = _STRICT if stories[0][1].tag.startswith(_STRICT) else _TRANSITIONAL
    lists = _lists(numbering, w) if numbering is not None else {}
    style_numbers = _style_numbers(styles, w) if styles is not None else {}
    notes: dict[tuple[str, str], Element | None] = {}
    for kind, root in note_parts.items():
        if root.tag != w + kind + "s":
            continue
        for entry in root.iterfind(w + kind):
            key = entry.get(w + "id")
            if key and entry.get(w + "type", "normal") == "normal":
                # Ambiguous ids cannot establish an attribution.
                notes[kind, key] = None if (kind, key) in notes else entry

    for prefix, story in stories:
        for text, partial, refs in _paragraphs(story, w, lists, style_numbers, links):
            if not prefix and "[" in text:
                # Literal examples in the body cannot stand in for a review or footnote.
                text = re.sub(r"(?m)(^|\r)(?=\\*\[(?:Word comment|Footnote) )", r"\1\\", text)
            yield prefix, text, partial
            for kind, key, where in refs:
                label = "Word comment" if kind == "comment" else "Footnote"
                # A note belongs to one reference. Repeated ids cannot expand it again.
                note = notes.pop((kind, key), None)
                if note is None:
                    yield prefix, f"[{label} omitted]", True
                    continue
                if author := note.get(w + "author"):
                    where += ", author: " + json.dumps(author, ensure_ascii=False)
                heading = f"{prefix}[{label} {where}] "
                shown = False
                for line, incomplete, nested in _paragraphs(note, w, lists, style_numbers, links):
                    if line.strip():
                        yield heading, line, incomplete or next(nested, None) is not None
                        shown = True
                if not shown:
                    yield prefix, f"[{label} omitted]", True


@dataclass(frozen=True, slots=True)
class _LinkEnd:
    start: int
    target: str


def _paragraphs(
    root: Element,
    w: str,
    lists: dict[str, _DecimalList],
    style_numbers: dict[str, Element],
    links: dict[Element, str],
) -> Iterator[tuple[str, bool, Iterator[tuple[str, str, str]]]]:
    """Yield each paragraph once, flagging omissions for the search result."""
    counters: dict[str, int] = {}
    skip = {w + "p", w + "pPr", w + "rPr", w + "del", w + "moveFrom"}
    controls = {
        w + "tab": "\t",
        w + "ptab": "\t",
        w + "noBreakHyphen": "\u2011",
        w + "br": "\n",
        w + "cr": "\n",
    }
    anchors = _NoteAnchors()
    markers = {
        w + kind
        for kind in (
            "commentRangeStart",
            "commentRangeEnd",
            "commentReference",
            "footnoteReference",
        )
    }
    for index, paragraph in enumerate(_current_paragraphs(root, w), 1):
        pieces: list[str | _Fraction] = []
        marks: list[tuple[Element, int]] = []
        readings: list[str] = []
        partial = False
        props = paragraph.find(w + "pPr")
        if props is not None:
            number = props.find(w + "numPr")
            if number is None:
                number = style_numbers.get(_value(props, w, "pStyle"))
            if number is not None and (key := _value(number, w, "numId")) != "0":
                if key in lists and _value(number, w, "ilvl", "0") == "0":
                    spec = lists[key]
                    counter = counters.get(key, spec.start)
                    pieces.append(spec.template.replace("%1", str(counter)))
                    counters[key] = counter + 1
                else:
                    partial = True
                    pieces.append("[list marker omitted] ")

        # Property tabs are stops, and nested text boxes have their own turn.
        # A form field's result can also be cached in later runs. Replace that
        # span only once its matching end is known, accounting for nested fields.
        fields: list[tuple[int, int, Element] | None] = []
        pending: list[tuple[Element, bool] | _LinkEnd] = [
            (child, False) for child in reversed(paragraph)
        ]
        while pending:
            item = pending.pop()
            if isinstance(item, _LinkEnd):
                # A URL used as its own label need only appear once.
                if not item.target:
                    pieces.append(" → target omitted")
                    partial = True
                elif len(pieces) != item.start + 1 or pieces[-1] != item.target:
                    pieces.append(" → " + json.dumps(item.target, ensure_ascii=False))
                pieces.append("]")
                continue
            node, struck = item
            if node.tag in markers:
                marks.append((node, len(pieces)))
            elif node.tag == w + "hyperlink":
                target = links.get(node)
                if target is None:
                    anchor = node.get(w + "anchor")
                    target = f"#{anchor}" if anchor else ""
                pieces.append("[Link: ")
                pending.append(_LinkEnd(len(pieces), target))
                pending.extend((child, struck) for child in reversed(node))
            elif node.tag == w + "fldChar":
                kind = node.get(w + "fldCharType")
                if kind == "begin":
                    control = node.find(f"{w}ffData/{w}ddList")
                    if control is None:
                        control = node.find(f"{w}ffData/{w}checkBox")
                    if control is None:
                        fields.append(None)
                    else:
                        fields.append((len(pieces), len(readings), control))
                        pieces.append(
                            "[dropdown selection omitted]"
                            if control.tag == w + "ddList"
                            else "[checkbox state unknown]"
                        )
                elif kind == "end" and fields:
                    field = fields.pop()
                    if field is not None:
                        start, count, control = field
                        del pieces[start + 1 :]
                        del readings[count:]
                        while marks and marks[-1][1] > start:
                            marks.pop()
                        selected = _selection(control, w)
                        if selected is None:
                            partial = True
                        else:
                            pieces[start] = selected
            elif node.tag == w + "r":
                props = node.find(w + "rPr")
                struck = props is not None and any(
                    _switch(props, w, name) for name in ("strike", "dstrike")
                )
                pending.extend((child, struck) for child in reversed(node))
            elif node.tag.startswith(_MATH):
                formula = _math(node)
                if formula is None:
                    partial = True
                    pieces.append("[formula omitted]")
                else:
                    pieces.extend(formula)
            elif node.tag.rsplit("}", 1)[-1] == "t":
                if node.text:
                    pieces.append(_Struck(node.text) if struck else node.text)
            elif node.tag in _DRAWING_PROPERTIES:
                if (description := node.get("descr", "")).strip():
                    alt = json.dumps(description, ensure_ascii=False)
                    pieces.append(f"[Author's alt text: {alt}]")
            elif node.tag == w + "ruby":
                # The reading comes first in XML. Keep the base in the sentence,
                # even when adjacent characters each have their own reading.
                base = node.find(w + "rubyBase")
                guide = node.find(w + "rt")
                if base is not None:
                    pending.append((base, struck))
                if guide is not None:
                    reading = "".join(t.text or "" for t in guide.iter(w + "t"))
                    word = (
                        "".join(t.text or "" for t in base.iterfind(f"{w}r/{w}t"))
                        if base is not None
                        else ""
                    )
                    if reading:
                        label = f"Reading of {word}" if word else "Reading"
                        readings.append(f" [{label}: {reading}]")
            elif node.tag == w + "sym":
                symbol = _symbol(node, w)
                if symbol is None:
                    partial = True
                    symbol = "[symbol omitted]"
                pieces.append(symbol)
            elif node.tag in controls:
                pieces.append(controls[node.tag])
            elif node.tag not in skip:
                pending.extend((child, struck) for child in reversed(node))
        partial |= any(field is not None for field in fields)
        offsets = [0] if marks else None
        text = _render(pieces, offsets)
        refs = anchors.references(w, index, text, marks, offsets) if offsets else iter(())
        yield text + "".join(readings), partial, refs
