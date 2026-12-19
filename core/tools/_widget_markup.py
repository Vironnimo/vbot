"""Inspect authored widget markup before publishing its immutable Session snapshot."""

from __future__ import annotations

import json
from html.parser import HTMLParser
from typing import NamedTuple, override

from core.tools.contracts import ToolContractError

# The custom properties the frame host and theme set on the document root
# (`resources/widgets/theme.css`, `ChatWidget.svelte::frameTheme`). A vbot-range
# publishes its value as `--<name>` there, so these names would replace them.
_THEME_NAMES = frozenset(
    {"accent", "amber", "bg", "blue", "border", "font-ui", "green", "muted", "red", "text"}
    | {"r-lg", "r-md", "surface", "surface-2"}
)
_THEME_PREFIXES = ("fs-", "series-")
# Elements that hold a whole design. Several of them with data-variant outside a
# comparison look like alternatives the host will not turn into tabs.
_DESIGN_CONTAINERS = frozenset({"article", "div", "section"})
_CLOSES_PARAGRAPH = frozenset(
    [
        "address",
        "article",
        "aside",
        "blockquote",
        "details",
        "div",
        "dl",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hgroup",
        "hr",
        "main",
        "menu",
        "nav",
        "ol",
        "p",
        "pre",
        "search",
        "section",
        "table",
        "ul",
    ]
)
# A new sibling can also close optional descendants, e.g. a new row
# ends the previous cell and then the row. Nested containers stop this.
_TABLE_SECTIONS = frozenset({"thead", "tbody", "tfoot"})
_ROWS = _TABLE_SECTIONS | {"tr"}
_IMPLIED_END = {
    "p": _CLOSES_PARAGRAPH | _ROWS | {"li", "dt", "dd", "th", "td"},
    "li": {"li"},
    "dt": {"dt", "dd"},
    "dd": {"dt", "dd"},
    "rt": {"rt", "rp"},
    "rp": {"rt", "rp"},
    "option": {"option", "optgroup", "hr"},
    "optgroup": {"optgroup", "hr"},
    "colgroup": _ROWS | {"colgroup", "caption"},
    "thead": _TABLE_SECTIONS,
    "tbody": _TABLE_SECTIONS,
    "tfoot": _TABLE_SECTIONS,
    "tr": _ROWS,
    "td": _ROWS | {"td", "th"},
    "th": _ROWS | {"td", "th"},
}
_VOID_ELEMENTS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)
_CHART_KEYS = ("mark", "layer", "facet", "repeat", "hconcat", "vconcat", "concat")


def _invalid(line: int, detail: str) -> ToolContractError:
    return ToolContractError(f"Widget HTML, line {line}: {detail}")


class _WidgetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False, scripting=True)
        self.comparisons: list[list[str]] = []
        self.ungrouped: list[tuple[tuple[int, int], str]] = []
        self.active_comparison: list[str] | None = None
        self.block: str | None = None
        self.block_line = 0
        self.content: list[str] = []
        self.template_depth = 0
        self.groups: list[str] = []
        self.compare_line = 0
        # Track the current comparison's ancestors. Index matching end tags
        # so even unmatched closes never scan the whole nesting depth.
        self.elements: list[str] = []
        self.positions: dict[str, list[int]] = {}
        self.panel_depth: int | None = None
        self.loose_designs = 0

    def _close_to(self, depth: int) -> None:
        while len(self.elements) > depth:
            self.positions[self.elements.pop()].pop()
        if self.panel_depth is not None and self.panel_depth >= depth:
            self.panel_depth = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        # HTML keeps the first occurrence of a repeated attribute, as does the frame.
        values = dict(reversed(attrs))
        line = self.getpos()[0]
        if tag == "vbot-compare":
            if self.active_comparison is not None:
                raise _invalid(
                    line, "Place comparisons next to each other instead of nesting them."
                )
            self.active_comparison = []
            self.comparisons.append(self.active_comparison)
            self.compare_line = line
        if tag in {"vbot-compare", "vbot-tabs"}:
            self.groups.append(tag)
        if "data-variant" in values and "vbot-compare" not in self.groups:
            # Outside a comparison the attribute is ordinary markup, such as a
            # button style; only sibling sections can form a comparison.
            if tag in _DESIGN_CONTAINERS:
                self.loose_designs += 1
            if tag == "section" and not self.groups:
                self.ungrouped.append((self.getpos(), (values["data-variant"] or "").strip()))
        if tag == "vbot-range":
            name = (values.get("name") or "").strip()
            if name in _THEME_NAMES or name.startswith(_THEME_PREFIXES):
                raise _invalid(
                    line,
                    f'vbot-range name "{name}" would replace the theme value --{name}; '
                    "choose another name.",
                )
        if self.active_comparison is not None:
            while self.elements and tag in _IMPLIED_END.get(self.elements[-1], ()):
                self._close_to(len(self.elements) - 1)
            if (
                self.panel_depth is None
                and tag not in {"vbot-compare", "vbot-tabs"}
                and self.groups[-1] == "vbot-compare"
                and "data-variant" in values
            ):
                label = (values["data-variant"] or "").strip()
                _check_label(line, label, self.active_comparison)
                self.active_comparison.append(label)
                if tag not in _VOID_ELEMENTS:
                    self.panel_depth = len(self.elements)
            if tag not in _VOID_ELEMENTS:
                self.positions.setdefault(tag, []).append(len(self.elements))
                self.elements.append(tag)
        if tag == "script" and "data-vega-lite" in values:
            kind = (values.get("type") or "").split(";")[0].strip().lower()
            if kind != "application/json":
                raise _invalid(
                    line,
                    f'A chart script has type="{values.get("type") or ""}"; use '
                    '<script type="application/json" data-vega-lite>.',
                )
            self.block, self.block_line, self.content = "Vega-Lite", line, []

    @override
    def handle_data(self, data: str) -> None:
        if self.block:
            self.content.append(data)

    @override
    def handle_endtag(self, tag: str) -> None:
        if self.template_depth:
            if tag == "template":
                self.template_depth -= 1
            return
        # A parent end tag also ends its still-open optional children.
        if positions := self.positions.get(tag):
            self._close_to(positions[-1])
        if tag in self.groups:
            # Like the browser, a closing tag also closes the groups opened inside it.
            while self.groups.pop() != tag:
                pass
            if self.active_comparison is not None and "vbot-compare" not in self.groups:
                if not self.active_comparison:
                    raise _invalid(
                        self.compare_line,
                        "<vbot-compare> holds no design with a data-variant name; give each "
                        'design one, such as <section data-variant="Timeline">, or leave out '
                        "<vbot-compare> for a single design.",
                    )
                self.active_comparison = None
                self._close_to(0)
        if tag != "script" or self.block is None:
            return
        try:
            spec = json.loads("".join(self.content), parse_constant=_non_json_number)
        except json.JSONDecodeError as error:
            raise _invalid(
                self.block_line + error.lineno - 1,
                f"Invalid chart JSON: {error.msg}. Fix that line and call again.",
            ) from error
        except (ValueError, RecursionError) as error:
            raise _invalid(self.block_line, f"Invalid chart JSON: {error}.") from error
        if not isinstance(spec, dict) or not any(key in spec for key in _CHART_KEYS):
            if isinstance(spec, dict):
                found = f"it has {', '.join(list(spec)[:6]) or 'no fields'}"
            else:
                found = f"it is a JSON {'array' if isinstance(spec, list) else 'value'}"
            raise _invalid(
                self.block_line,
                'The chart JSON needs "mark", or a composition such as "layer", "hconcat" '
                f'or "facet"; {found}.',
            )
        self.block = None


def _check_label(line: int, label: str, earlier: list[str]) -> None:
    if not label:
        raise _invalid(line, "A data-variant is empty; give each design a short name.")
    if label in earlier:
        raise _invalid(line, f'Two designs are named "{label}"; give each a distinct name.')


def _non_json_number(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON; write null instead")


class WidgetMarkup(NamedTuple):
    """What the host will build from authored markup."""

    comparisons: list[list[str]]
    """The labels of each comparison with two or more designs, in document order."""
    loose_variants: bool
    """Whether several containers carry data-variant outside every comparison."""


def inspect_widget(code: str) -> WidgetMarkup:
    parser = _WidgetParser()
    try:
        parser.feed(code)
        if parser.rawdata.lstrip().startswith("<"):
            raise _invalid(parser.getpos()[0], "Unfinished HTML tag.")
        # A raw-text element the parser is still inside; a chart has its own message.
        unclosed = getattr(parser, "cdata_elem", None)
        if unclosed and not parser.block:
            raise _invalid(parser.getpos()[0], f"Close the <{unclosed}> with </{unclosed}>.")
        parser.close()
    except AssertionError as error:
        raise _invalid(parser.getpos()[0], "Invalid HTML declaration.") from error
    if parser.block:
        raise _invalid(parser.block_line, "Close the chart JSON with </script>.")
    if parser.active_comparison is not None:
        raise _invalid(parser.getpos()[0], "Close the comparison with </vbot-compare>.")
    if len(parser.ungrouped) >= 2:
        # Resolve parents only for the shorthand. Source positions exclude
        # sections in templates, raw text and explicitly owned groups.
        from bs4 import BeautifulSoup

        names = dict(parser.ungrouped)
        sections = [
            section
            for section in BeautifulSoup(code, "html.parser").find_all("section")
            if (section.sourceline, section.sourcepos) in names
        ]
        if len(sections) == len(names) and len({id(section.parent) for section in sections}) == 1:
            labels: list[str] = []
            for (line, _column), label in parser.ungrouped:
                _check_label(line, label, labels)
                labels.append(label)
            parser.comparisons.append(labels)
    comparisons = [labels for labels in parser.comparisons if len(labels) > 1]
    return WidgetMarkup(comparisons, parser.loose_designs > 1)
