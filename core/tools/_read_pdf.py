"""PDF navigation data. Links are annotations, never actions to follow."""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pypdf import PdfReader
    from pypdf.generic import DictionaryObject

    from core.tools.read_extract import _ExtractionBudget


def _number(style: str, value: int) -> str:
    if not style:
        return ""
    if style == "/D":
        return str(value)
    # Reject extreme expansions (a tiny /St can request millions of glyphs).
    if value > 100_000:
        raise ValueError("page label too long")
    if style in ("/R", "/r"):
        result = ""
        for divisor, glyph in (
            (1000, "M"),
            (900, "CM"),
            (500, "D"),
            (400, "CD"),
            (100, "C"),
            (90, "XC"),
            (50, "L"),
            (40, "XL"),
            (10, "X"),
            (9, "IX"),
            (5, "V"),
            (4, "IV"),
            (1, "I"),
        ):
            count, value = divmod(value, divisor)
            result += glyph * count
    elif style in ("/A", "/a"):
        repeat, letter = divmod(value - 1, 26)
        result = chr(ord("A") + letter) * (repeat + 1)
    else:
        raise ValueError("unknown label style")
    return result.lower() if style.islower() else result


def page_labels(reader: PdfReader, output: _ExtractionBudget) -> dict[int, str] | None:
    """Resolve each range once, charging repeated prefixes before joining pages.

    The library's page_labels silently substitutes physical positions on malformed
    trees and can expand unbounded /St values before we can check their size.
    """
    from pypdf.errors import PdfReadError
    from pypdf.generic import ArrayObject, DictionaryObject, NumberObject, TextStringObject

    if "/PageLabels" not in reader.root_object:
        return {}
    try:
        pending = [reader.root_object["/PageLabels"]]
        seen: set[int] = set()
        ranges: list[tuple[int, DictionaryObject]] = []
        stop = len(reader.pages)
        while pending:
            node = pending.pop().get_object()
            if not isinstance(node, DictionaryObject) or id(node) in seen:
                return None
            seen.add(id(node))
            if "/Kids" in node:
                children = node["/Kids"]
                if not isinstance(children, ArrayObject) or not children or "/Nums" in node:
                    return None
                pending.extend(reversed(children))
                continue
            pairs = node["/Nums"]
            if not isinstance(pairs, ArrayObject) or not pairs or len(pairs) % 2:
                return None
            for i in range(0, len(pairs), 2):
                index = pairs[i].get_object()
                spec = pairs[i + 1].get_object()
                if not isinstance(index, int) or not isinstance(spec, DictionaryObject):
                    return None
                if not (ranges[-1][0] if ranges else -1) < index < stop:
                    return None
                ranges.append((index, spec))
        if not ranges or ranges[0][0] != 0:
            return None
        labels: dict[int, str] = {}
        for first, spec in reversed(ranges):
            style = spec.get("/S", TextStringObject("")).get_object()
            prefix = spec.get("/P", TextStringObject("")).get_object()
            start = spec.get("/St", NumberObject(1)).get_object()
            if not isinstance(style, str) or not isinstance(prefix, str):
                return None
            if not isinstance(start, int) or start < 1:
                return None
            for index in range(first, stop):
                label = prefix + _number(style, start + index - first)
                if label and label != str(index + 1):
                    suffix = f" [label: {json.dumps(label, ensure_ascii=False)}]"
                    output.consume(len(suffix.encode()))
                    labels[index + 1] = suffix
            stop = first
        return labels
    except KeyError, ValueError, OverflowError, PdfReadError:
        return None


class LinkText:
    """Locate a URI by the single text run starting inside its rectangle.

    Visitor coordinates identify run origins, not individual glyph bounds.
    Never infer a link label from annotation order, proximity or a whole page.
    """

    def __init__(self) -> None:
        self._runs: list[tuple[float, float, str]] = []
        self._sorted = False

    def visit(self, text: str, cm: list[float], tm: list[float], font: object, size: float) -> None:
        if not (text := text.strip()):
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        self._runs.append((y, x, text))

    def location(self, annotation: DictionaryObject) -> tuple[str, bool]:
        if "/Rect" not in annotation:
            return "", False
        rect = annotation["/Rect"]
        if not isinstance(rect, list) or len(rect) != 4:
            return "", False
        if not all(isinstance(n, (float, int)) and math.isfinite(n) for n in rect):
            return "", False
        left, bottom, right, top = rect
        location = " at [" + ", ".join(str(n) for n in rect) + "]"
        if "/QuadPoints" in annotation or left >= right or bottom >= top:
            return location, False
        if not self._sorted:
            self._runs.sort()
            self._sorted = True
        start = bisect_left(self._runs, bottom, key=lambda r: r[0])
        stop = bisect_right(self._runs, top, key=lambda r: r[0])
        # A page full of overlapping rectangles cannot force a quadratic scan.
        if stop - start > 128:
            return location, False
        matches = [text for _, x, text in self._runs[start:stop] if left <= x <= right]
        if len(matches) != 1 or "\n" in matches[0] or "\r" in matches[0]:
            return location, False
        return matches[0], True
