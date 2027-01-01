"""PDF navigation data. Links are annotations, never actions to follow."""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pypdf import PageObject, PdfReader, Transformation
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
    from pypdf.generic import ArrayObject, DictionaryObject, NumberObject, TextStringObject

    from core.tools.read_extract import ExtractionError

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
    except ExtractionError:
        raise
    except Exception:
        # A broken indirect reference can raise even AttributeError inside
        # pypdf. Keep metadata failure local, but never hide our size limits.
        return None


def bookmarks(reader: PdfReader, output: _ExtractionBudget) -> tuple[str, bool]:
    """Keep the title path and physical target together on isolated search hits."""
    from pypdf.generic import Destination, DictionaryObject, IndirectObject

    from core.tools.read_extract import ExtractionError

    if "/Outlines" not in reader.root_object:
        return "", False
    lines: list[str] = []
    incomplete = False

    def render(items: Sequence[object], prefix: str) -> None:
        nonlocal incomplete
        path = prefix
        for item in items:
            if isinstance(item, list):
                # pypdf places each group of children after its parent.
                render(item, path + " > ")
                continue
            if not isinstance(item, Destination):
                incomplete = True
                continue
            path = prefix + json.dumps(item.title, ensure_ascii=False)
            page = pages.get(item.page) if isinstance(item.page, IndirectObject) else None
            # A heading can legitimately group children without a destination.
            if page is None and item.node and ("/A" in item.node or "/Dest" in item.node):
                incomplete = True
            target = f", page {page}" if page is not None else ""
            line = f"[PDF bookmark{target}] {path}"
            output.consume(len(line.encode()) + 1)
            lines.append(line)

    strict = reader.strict
    try:
        tree = reader.root_object["/Outlines"]
        if not isinstance(tree, DictionaryObject):
            return "", True
        if "/First" not in tree:
            return "", "/Last" in tree or bool(tree.get("/Count"))
        pages = {page.indirect_reference: i for i, page in enumerate(reader.pages, 1)}
        # Otherwise pypdf silently substitutes page one for a broken destination.
        reader.strict = True
        render(reader.outline, "")
    except ExtractionError:
        raise
    except Exception:
        # Like page labels, a damaged outline does not invalidate the page text.
        incomplete = True
    finally:
        reader.strict = strict
    return "\n".join(lines), incomplete


def _matrix(values: object) -> Transformation:
    from pypdf import Transformation

    if (
        not isinstance(values, list)
        or len(values) != 6
        or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values)
    ):
        raise ValueError("invalid PDF transformation matrix")
    a, b, c, d, x, y = values
    return Transformation((a, b, c, d, x, y))


class LinkText:
    """Locate a URI by the single text run starting inside its rectangle.

    Visitor coordinates identify run origins, not individual glyph bounds.
    Never infer a link label from annotation order, proximity or a whole page.
    """

    def __init__(self, page: PageObject) -> None:
        from pypdf import Transformation

        self._runs: list[tuple[float, float, str]] = []
        self._sorted = False
        self._frames: list[tuple[DictionaryObject, Transformation]] = [(page, Transformation())]
        self._in_do = False

    def before(self, op: bytes, operands: list[str], cm: list[float], tm: list[float]) -> None:
        """A Do invocation starts a nested stream with its own coordinate system."""
        self._in_do = op == b"Do"
        if not self._in_do or not self._frames:
            return
        from core.tools.read_extract import ExtractionError

        owner, parent = self._frames[-1]
        try:
            form = owner.get_inherited("/Resources")["/XObject"][operands[0]]
            transform = _matrix(cm).transform(parent)
            if "/Matrix" in form:
                transform = _matrix(form["/Matrix"]).transform(transform)
            self._frames.append((form, transform))
        except ExtractionError:
            raise
        except Exception:
            # Without a reliable transform only the rectangles are known.
            self._frames.clear()

    def after(self, op: bytes, operands: list[str], cm: list[float], tm: list[float]) -> None:
        if op == b"Do" and self._frames:
            self._frames.pop()
        # Between nested operations pypdf also reports the combined form
        # text at its caller's origin. It is not an additional text run.
        self._in_do = len(self._frames) > 1

    def visit(self, text: str, cm: list[float], tm: list[float], font: object, size: float) -> None:
        if self._in_do or not self._frames or not (text := text.strip()):
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if len(self._frames) > 1:
            x, y = self._frames[-1][1].apply_on((x, y))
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
        if len(self._frames) != 1 or "/QuadPoints" in annotation or left >= right or bottom >= top:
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
