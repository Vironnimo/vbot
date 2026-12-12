"""Rich/Markdown row painting, independent of transcript virtualization and caches."""

from __future__ import annotations

from collections.abc import Iterator
from io import StringIO
from itertools import islice
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar, override

from rich.console import Console, ConsoleOptions, JustifyMethod, RenderableType, RenderResult
from rich.markdown import CodeBlock, Heading, Markdown
from rich.segment import Segment
from rich.style import Style
from rich.syntax import PygmentsSyntaxTheme, Syntax, TokenType
from rich.text import Text
from rich.theme import Theme as RichTheme
from textual.strip import Strip
from textual.widget import Widget

from cli.formatting import duration_text
from cli.tui.rendering import (
    item_heading,
    item_text,
    scalar_text,
    terminal_label,
    terminal_text,
    tool_detail_sections,
    tool_parts,
    tool_preview,
    tool_time,
)

if TYPE_CHECKING:
    from cli.tui.transcript import _Row

# A disclosure paints one header and, when expanded, its bounded detail body.
_DISCLOSURES = {"tool_call", "reasoning"}
_DETAIL_LINES = 400
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_FAILED = {"failed", "error"}
_MEMORY_MARKS = {"added": "+", "removed": "-", "replaced": "~"}


class _CodeTheme(PygmentsSyntaxTheme):
    """A Pygments token palette on the accessor's own code surface."""

    def __init__(self, name: str, surface: str) -> None:
        super().__init__(name)
        self._surface = Style(bgcolor=surface)

    @override
    def get_background_style(self) -> Style:
        return self._surface

    @override
    def get_style_for_token(self, token_type: TokenType) -> Style:
        # Tokens keep their colour, not the palette's own background.
        style = super().get_style_for_token(token_type)
        return Style(
            color=style.color, bold=style.bold, italic=style.italic, underline=style.underline
        )


class _CleanHeading(Heading):
    """Left-aligned Markdown headings without Rich's centered H1 box."""

    LEVEL_ALIGN: ClassVar[dict[str, JustifyMethod]] = {
        "h1": "left",
        "h2": "left",
        "h3": "left",
        "h4": "left",
        "h5": "left",
        "h6": "left",
    }


class _CleanCodeBlock(CodeBlock):
    """Code block with a quiet language header bar on the accessor's code surface."""

    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = str(self.text).rstrip()
        bg = self.theme.get_background_style() if isinstance(self.theme, _CodeTheme) else Style()
        width = max(12, options.max_width)
        lang = self.lexer_name if self.lexer_name not in {"", "text", "default"} else ""
        header = Text(style=bg)
        if lang:
            header.append(f"  {lang} ", style=console.get_style("markdown.hr") + bg)
            fill = max(0, width - len(lang) - 4)
            if fill:
                header.append("─" * fill, style=console.get_style("markdown.hr") + bg)
        else:
            header.append(
                "  " + "─" * max(0, width - 3), style=console.get_style("markdown.hr") + bg
            )
        yield header
        yield Syntax(
            code,
            self.lexer_name,
            theme=self.theme,
            word_wrap=True,
            padding=(0, 2, 1, 2),
        )


class _CleanMarkdown(Markdown):
    elements: ClassVar[dict[str, type[Any]]] = {
        **Markdown.elements,
        "heading_open": _CleanHeading,
        "fence": _CleanCodeBlock,
        "code_block": _CleanCodeBlock,
    }


class RowPainter:
    """Paint rows in the widget's palette without accessing viewport state."""

    def __init__(self, widget: Widget) -> None:
        self.widget = widget
        self._markdown_styles: tuple[str, RichTheme, PygmentsSyntaxTheme] | None = None

    def style(self, name: str) -> Style:
        # Combined with the transcript's own style, so translucent theme colours
        # such as $text-muted resolve against the background.
        style = self.widget.get_component_rich_style(f"transcript--{name}")
        if name == "hover":
            return Style(bgcolor=style.bgcolor)
        return style

    def _markdown(self, text: str, width: int, style: Style | None = None) -> list[Strip]:
        styles, code_theme = self._markdown_theme()
        renderable = _CleanMarkdown(
            text or " ",
            # Rich hands the theme object to its Syntax, which accepts one.
            code_theme=code_theme,  # type: ignore[arg-type]
            hyperlinks=True,
            inline_code_lexer=None,
        )
        with self.widget.app.console.use_theme(styles):
            return self._lines(renderable, width, style)

    def _markdown_theme(self) -> tuple[RichTheme, PygmentsSyntaxTheme]:
        """Rich's Markdown styles in the accessor's palette instead of its defaults."""
        if self._markdown_styles is None or self._markdown_styles[0] != self.widget.app.theme:
            variables = self.widget.app.get_css_variables()
            accent = self.style("accent").color
            muted = self.style("muted").color
            dim = self.style("dim").color
            rule = self.style("rail").color
            # Code reads on its own calm surface with warm syntax tokens; inline
            # code sits on a raised chip.
            code_theme = _CodeTheme(
                "gruvbox-dark" if self.widget.app.current_theme.dark else "gruvbox-light",
                variables["code-bg"],
            )
            styles = {
                "markdown.code": Style(bgcolor=variables["raised"]),
                "markdown.h1": Style(color=accent, bold=True),
                "markdown.h2": Style(bold=True),
                "markdown.h3": Style(bold=True),
                "markdown.h4": Style(color=muted, bold=True, italic=True),
                "markdown.link": Style(color=accent, underline=True),
                "markdown.link_url": Style(color=dim, underline=True),
                "markdown.block_quote": Style(color=muted, italic=True),
                "markdown.hr": Style(color=rule),
                "markdown.item.bullet": Style(color=accent),
                "markdown.item.number": Style(color=muted),
                "markdown.table.border": Style(color=rule),
            }
            self._markdown_styles = (
                self.widget.app.theme,
                RichTheme(styles, inherit=True),
                code_theme,
            )
        return self._markdown_styles[1], self._markdown_styles[2]

    def _lines(
        self, renderable: RenderableType, width: int, style: Style | None = None
    ) -> list[Strip]:
        console = self.widget.app.console
        options = console.options.update(width=max(1, width), highlight=False)
        rendered = console.render_lines(renderable, options, style=style or Style(), pad=False)
        lines = [Strip(line).simplify() for line in rendered]
        while lines and not lines[-1].text.strip():
            lines.pop()
        return lines or [Strip([])]

    @staticmethod
    def _prefixed(lines: list[Strip], first: Segment, rest: Segment) -> list[Strip]:
        return [
            Strip.join([Strip([first if index == 0 else rest]), line])
            for index, line in enumerate(lines)
        ]

    def paint(
        self, row: _Row, width: int, *, expanded: bool, highlighted: bool, cursor: bool
    ) -> list[Strip]:
        item, kind = row.item, row.kind
        muted = self.style("muted")
        dim = self.style("dim")
        if kind == "user" or kind == "user_message":
            background = self.style("user")
            bar = Segment("┃ ", self.style("bar"))
            inner_width = max(4, width - 4)
            body = self._markdown(item_text(item), inner_width, background)
            padded = [line.extend_cell_length(max(1, width - 2), background) for line in body]
            blank_line = Strip([bar, Segment(" " * max(0, width - 2), background)])
            lines = [blank_line, *self._prefixed(padded, bar, bar), blank_line]
            if kind == "user_message":
                heading = item_heading(item) or "Steer"
                lines.insert(0, Strip([Segment(f"  {heading}", muted + Style(italic=True))]))
            return lines
        if kind == "text":
            pad = Segment("  ")
            return self._prefixed(self._markdown(item_text(item), max(4, width - 3)), pad, pad)
        if kind in _DISCLOSURES:
            lines = [
                self.header(row, width, expanded=expanded, highlighted=highlighted, cursor=cursor)
            ]
            if expanded:
                lines.extend(self._disclosure_body(row, width))
            elif kind == "tool_call" and (preview := tool_preview(item)) is not None:
                lines.append(self._preview_line(preview[0], preview[1], width))
            return lines
        if kind == "history_gap":
            return [Strip([Segment("  ⋯ earlier steps load as they come into view", dim)])]
        if kind == "run_status":
            status = terminal_label(str(item.get("status") or ""))
            style = self.style("error") if status == "failed" else self.style("warning")
            mark = "✗" if status == "failed" else "■"
            return [Strip([Segment(f"  {mark} Run {status}", style)])]
        if kind == "run_footer":
            worked = duration_text(float(item["durationMs"]))
            return [Strip([Segment(f"  ─ Worked for {worked}", dim)])]
        if kind == "model_fallback":
            text = " ".join((item_text(item) or "Model fallback").split())
            return [Strip([Segment(f"  ⚠ {text}", self.style("warning"))])]
        if kind in {"usage_limit_warning", "provider_retry"}:
            return self._lines(Text(f"  ⚠ {item_text(item)}"), width, self.style("warning"))
        if kind == "goal_event":
            text = " ".join(item_text(item).split())
            return [Strip([Segment(f"  ◆ {text}", muted)]).crop(0, width)]
        if kind in {"compaction_separator", "takeover_separator"}:
            label = f" {item_heading(item) or ''} "
            side = max(2, (width - len(label) - 4) // 2)
            rail = self.style("rail")
            rule = Strip(
                [
                    Segment("  "),
                    Segment("─" * side, rail),
                    Segment(label, muted),
                    Segment("─" * side, rail),
                ]
            ).crop(0, width)
            details = item_text(item).splitlines()[1:]
            return [rule, *[Strip([Segment(f"  {line}", muted)]) for line in details]]
        title = item_heading(item)
        lines = self._markdown(item_text(item), max(4, width - 3))
        pad = Segment("  ")
        lines = self._prefixed(lines, pad, pad)
        style = self.style("error") if kind in {"notice", "error"} else muted
        if title:
            lines.insert(0, Strip([Segment(f"  {title}", style + Style(bold=True))]))
        return lines

    def _preview_line(self, preview: str, level: str, width: int) -> Strip:
        dim = self.style("dim")
        style = (
            self.style("error")
            if level == "error"
            else self.style("warning")
            if level == "warning"
            else self.style("muted")
        )
        text = Text.assemble(("    ⎿  ", dim), (preview, style))
        text.truncate(max(1, width - 2), overflow="ellipsis")
        return Strip(list(text.render(self.widget.app.console)), text.cell_len)

    def header(
        self,
        row: _Row,
        width: int,
        *,
        expanded: bool = False,
        highlighted: bool,
        cursor: bool,
    ) -> Strip:
        item = row.item
        muted = self.style("muted")
        dim = self.style("dim")
        chevron_style = self.style("accent") if highlighted else dim
        chevron = "▾" if expanded else "▸"

        if row.kind == "reasoning":
            if item.get("streaming"):
                label = "Thinking…"
            else:
                duration = item.get("durationMs", item.get("durationEstimateMs"))
                label = (
                    f"Thought for {duration_text(float(duration))}"
                    if isinstance(duration, (int, float)) and duration >= 1000
                    else "Thought"
                )
            glyph = _SPINNER[int(monotonic() * 10) % len(_SPINNER)] if row.live else "∴"
            glyph_style = self.style("accent") if row.live else dim
            left = Text.assemble(
                ("  ", ""), (glyph + " ", glyph_style), (label, muted + Style(italic=True))
            )
            right = Text.assemble((f" {chevron}", chevron_style))
        else:
            status = terminal_label(str(item.get("status") or ""))
            if row.live:
                mark = (_SPINNER[int(monotonic() * 10) % len(_SPINNER)], self.style("warning"))
            elif status in _FAILED:
                mark = ("●", self.style("error"))
            elif status in {"cancelled", "partial", "interrupted", "refused"}:
                mark = ("●", self.style("warning"))
            else:
                mark = ("●", self.style("success"))

            name, primary, facts, status_tag = tool_parts(item)
            left = Text.assemble(("  ", ""), mark, (" ", ""), (name, self.style("tool")))
            if primary:
                left.append("  ")
                for idx, part in enumerate(primary):
                    if idx:
                        left.append(" · ", dim)
                    left.append(part, muted)
            for fact_text, role in facts:
                left.append("  ")
                fact_style = (
                    self.style("success")
                    if role == "added"
                    else self.style("error")
                    if role == "removed"
                    else self.style("accent")
                    if role == "accent"
                    else dim
                )
                left.append(fact_text, fact_style)
            if status_tag:
                left.append("  ")
                tag_style = self.style("error") if status_tag in _FAILED else self.style("warning")
                left.append(status_tag, tag_style)

            elapsed = tool_time(item)
            right = Text()
            if elapsed:
                right.append(elapsed, dim)
                right.append(" ")
            right.append(chevron, chevron_style)

        right_width = right.cell_len
        usable = max(1, width - 1)
        max_left = max(1, usable - right_width - 2)
        if left.cell_len > max_left:
            left.truncate(max_left, overflow="ellipsis")
        gap = max(2, usable - left.cell_len - right_width)
        line = Text()
        line.append_text(left)
        line.append(" " * gap)
        line.append_text(right)
        line.truncate(width, overflow="ellipsis")

        if highlighted:
            line.stylize(self.style("hover"))
            if line.cell_len < width:
                line.pad_right(width - line.cell_len)
            if cursor:
                line.stylize(Style(bold=True), 0, 3)
        return Strip(list(line.render(self.widget.app.console)), line.cell_len)

    def _disclosure_body(self, row: _Row, width: int) -> list[Strip]:
        muted = self.style("muted")
        rail_seg = Segment("    │ ", self.style("rail"))
        body_width = max(8, width - 7)
        if row.kind == "reasoning":
            body = self._markdown(item_text(row.item), body_width, muted + Style(italic=True))
            return self._prefixed(body, rail_seg, rail_seg)

        sections = tool_detail_sections(row.item)
        if not sections:
            return [Strip([rail_seg, Segment("No details.", self.style("dim"))])]

        lines = self._detail_rows(sections, body_width, rail_seg)
        painted = list(islice(lines, _DETAIL_LINES))
        if next(lines, None) is not None:
            painted.append(
                Strip(
                    [
                        rail_seg,
                        Segment("… More lines · Ctrl+G copies everything", self.style("dim")),
                    ]
                )
            )
        return painted

    def _detail_rows(
        self, sections: list[tuple[str, Any]], body_width: int, rail_seg: Segment
    ) -> Iterator[Strip]:
        muted = self.style("muted")
        for idx, (kind, payload) in enumerate(sections):
            if idx:
                yield Strip([rail_seg])
            if kind == "file_changes":
                yield from self._paint_file_changes(payload, body_width, rail_seg)
            elif kind == "memory_changes":
                yield from self._paint_memory_changes(payload, body_width, rail_seg)
            elif kind == "notice":
                level, text = payload
                style = self.style("error") if level == "error" else self.style("warning")
                label = "Error" if level == "error" else "Warning"
                yield from self._paint_text_lines(f"{label}: {text}", body_width, style, rail_seg)
            elif kind == "text":
                label, text = payload
                yield from self._paint_labelled_block(label, text, body_width, rail_seg)
            elif kind == "results":
                yield from self._paint_results(payload, body_width, rail_seg)
            elif kind == "secrets":
                yield Strip([rail_seg, Segment("Secrets used", self.style("accent"))])
                for entry in payload:
                    yield from self._paint_text_lines(f"  {entry}", body_width, muted, rail_seg)
            elif kind == "live_output":
                yield from self._paint_labelled_block("Output", payload, body_width, rail_seg)
            elif kind in {"arguments", "result", "media"}:
                label = "Files (download through F8)" if kind == "media" else kind.title()
                yield from self._paint_labelled_block(
                    label, payload, body_width, rail_seg, dim_title=True
                )
            else:
                yield from self._paint_text_lines(str(payload), body_width, muted, rail_seg)

    def _paint_text_lines(
        self, text: str, width: int, style: Style, rail: Segment, *, indent: bool = False
    ) -> Iterator[Strip]:
        # Rich wraps its full input eagerly. Feed it one logical line at a time,
        # bounded even for a single multi-megabyte line of Tool output.
        for raw in StringIO(text):
            line = raw.removesuffix("\n")
            if indent and line:
                line = "  " + line
            limit = width * (_DETAIL_LINES + 1)
            if len(line) > limit:
                # Whitespace and zero-width characters can leave fewer than
                # 400 visible lines even when the character budget runs out.
                line = line[:limit] + "…"
            for strip in self._lines(Text(line, style=style), width, style):
                yield Strip.join([Strip([rail]), strip])

    def _paint_labelled_block(
        self,
        label: str,
        text: str,
        width: int,
        rail: Segment,
        *,
        dim_title: bool = False,
    ) -> Iterator[Strip]:
        title_style = self.style("dim") + Style(bold=True) if dim_title else self.style("tool")
        muted = self.style("muted")
        if "\n" not in text and len(label) + len(text) + 2 <= width:
            line = Text.assemble((f"{label}: ", title_style), (text, muted))
            yield Strip.join([Strip([rail]), Strip(list(line.render(self.widget.app.console)))])
            return
        yield Strip([rail, Segment(label, title_style)])
        yield from self._paint_text_lines(text, width, muted, rail, indent=True)

    def _paint_file_changes(
        self, files: list[dict[str, Any]], width: int, rail: Segment
    ) -> Iterator[Strip]:
        add_style = self.style("diff-add")
        del_style = self.style("diff-del")
        muted = self.style("muted")
        dim = self.style("dim")
        for f_idx, change in enumerate(files):
            if f_idx:
                yield Strip([rail])
            kind = terminal_text(str(change.get("change") or "")).strip()
            path = terminal_text(str(change.get("path") or "")).strip()
            head = Text()
            if kind:
                badge_style = (
                    self.style("success")
                    if kind in {"created", "added"}
                    else self.style("error")
                    if kind in {"deleted", "removed"}
                    else self.style("accent")
                )
                head.append(kind + " ", badge_style + Style(bold=True))
            head.append(path, self.style("tool"))
            yield Strip.join([Strip([rail]), Strip(list(head.render(self.widget.app.console)))])
            for hunk in change.get("hunks") or []:
                if not isinstance(hunk, dict):
                    continue
                hunk_head = f"@@ -{hunk.get('old_start')} +{hunk.get('new_start')} @@"
                yield Strip([rail, Segment(terminal_label(hunk_head), dim)])
                for raw_line in hunk.get("lines") or []:
                    line = terminal_text(str(raw_line))
                    if line.startswith("+"):
                        line_style = add_style
                    elif line.startswith("-"):
                        line_style = del_style
                    else:
                        line_style = muted
                    for strip in self._paint_text_lines(line or " ", width, line_style, rail):
                        if line_style in {add_style, del_style}:
                            strip = strip.extend_cell_length(width + len(rail.text), line_style)
                        yield strip
            if omitted := change.get("omitted_lines"):
                yield Strip(
                    [rail, Segment(terminal_label(f"… {omitted} more diff lines omitted"), dim)]
                )

    def _paint_memory_changes(
        self, block: dict[str, Any], width: int, rail: Segment
    ) -> Iterator[Strip]:
        scope = scalar_text(block.get("scope"))
        revision = block.get("revision")
        title = f"Memory ({scope})" + (
            f" · revision {revision}" if isinstance(revision, int) else ""
        )
        yield Strip([rail, Segment(title, self.style("tool"))])
        for change in block.get("changes") or []:
            if not isinstance(change, dict):
                continue
            op = str(change.get("op") or "")
            mark = _MEMORY_MARKS.get(op, "·")
            style = (
                self.style("success")
                if op == "added"
                else self.style("error")
                if op == "removed"
                else self.style("warning")
                if op == "replaced"
                else self.style("muted")
            )
            previous = change.get("previous")
            body = (
                f"{mark} {scalar_text(previous)} → {scalar_text(change.get('text'))}"
                if op == "replaced" and previous
                else f"{mark} {scalar_text(change.get('text'))}"
            )
            yield from self._paint_text_lines(body, width, style, rail)

    def _paint_results(
        self, items: list[dict[str, Any]], width: int, rail: Segment
    ) -> Iterator[Strip]:
        muted = self.style("muted")
        for entry in items:
            head = " · ".join(
                scalar_text(entry[field]) for field in ("title", "meta", "time") if entry.get(field)
            )
            if head:
                yield from self._paint_text_lines(head, width, self.style("tool"), rail)
            body = entry.get("text")
            if isinstance(body, str) and body.strip():
                yield from self._paint_text_lines(
                    terminal_text(body.strip()), width, muted, rail, indent=True
                )
