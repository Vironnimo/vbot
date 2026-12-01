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
        self.loose_designs = 0

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        values = dict(attrs)
        line = self.getpos()[0]
        if tag == "vbot-compare":
            if self.active_comparison is not None:
                raise _invalid(
                    line, "Place comparisons next to each other instead of nesting them."
                )
            self.active_comparison = []
            self.comparisons.append(self.active_comparison)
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
        if (
            self.active_comparison is not None
            and tag not in {"vbot-compare", "vbot-tabs"}
            and self.groups[-1] == "vbot-compare"
            and "data-variant" in values
        ):
            label = (values["data-variant"] or "").strip()
            _check_label(line, label, self.active_comparison)
            self.active_comparison.append(label)
        if tag == "script" and "data-vega-lite" in values:
            if (values.get("type") or "").lower() != "application/json":
                raise _invalid(line, 'Use <script type="application/json" data-vega-lite>.')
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
        if tag in {"vbot-compare", "vbot-tabs"} and self.groups and self.groups[-1] == tag:
            self.groups.pop()
        if tag == "vbot-compare":
            self.active_comparison = None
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
        if not isinstance(spec, dict) or not any(
            key in spec
            for key in ("mark", "layer", "facet", "repeat", "hconcat", "vconcat", "concat")
        ):
            raise _invalid(
                self.block_line, "Supply a Vega-Lite object with a mark or a composition."
            )
        self.block = None


def _check_label(line: int, label: str, earlier: list[str]) -> None:
    if not label:
        raise _invalid(line, "A data-variant is empty; give each design a short name.")
    if label in earlier:
        raise _invalid(line, f'Two designs are named "{label}"; give each a distinct name.')


def _non_json_number(value: str) -> None:
    raise ValueError(f"{value} is not a JSON number")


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
