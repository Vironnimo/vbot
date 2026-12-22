"""The conversation transcript as one Line API view over server-owned rows.

The whole transcript is one widget that paints only the lines on screen. Each
display row (a message, a Tool call, a reasoning block, a Run's children one by
one) renders once per width into cached strips; rows the operator has not seen
yet carry an estimated height until they are first painted, and a reading
anchor (row id and line offset) keeps the view still while estimates turn into
exact heights, rows expand or collapse, or earlier rows arrive above. Nothing
mounts or unmounts while scrolling, so scrolling, expanding and streaming cost
only the rows they touch.

Disclosure state, measured heights and the reading position belong to the
Conversation, so a reopened Session paints at once where the operator left it.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any, ClassVar, override

from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.binding import Binding, BindingType
from textual.geometry import Offset, Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.selection import Selection
from textual.strip import Strip

from cli.tui._timers import call_after
from cli.tui.rendering import (
    item_text,
    tool_detail,
    tool_preview,
    truncated,
)
from cli.tui.row_painter import _DISCLOSURES, RowPainter
from cli.tui.state import Conversation, JsonObject

# Rows within this many screens of the viewport are painted before they show,
# and the cached strips of rows further away are dropped (their heights stay).
_OVERSCAN_SCREENS = 1
_KEEP_SCREENS = 4
# Rows measured per idle tick while the transcript converges on exact heights.
_MEASURE_BATCH = 24
_LIVE = {"running", "pending", "queued", "streaming"}
# A double click selects up to these, as terminals and editors do; paths and
# dotted names stay whole, trailing sentence punctuation does not.
_WORD_BREAKS = frozenset(" 	()[]{}<>\"'`|,;│┃⎿▌●▸▾")
_WORD_TRAIL = ".:!?"
# Floats over the bottom-right corner while the newest lines are out of view.
_JUMP = " ↓ Jump to latest "


def display_rows(items: list[JsonObject]) -> list[JsonObject]:
    """Flatten Runs into the rows the transcript paints, one per child."""
    rows: list[JsonObject] = []
    for item in items:
        if item.get("type") != "assistant_run":
            rows.append(item)
            continue
        rows.extend(item.get("items", []))
        status = str(item.get("status") or "")
        if status in {"failed", "cancelled", "interrupted"}:
            rows.append({**item, "id": f"{item['id']}:status", "type": "run_status", "items": []})
        elif status == "completed" and isinstance(item.get("durationMs"), (int, float)):
            rows.append({**item, "id": f"{item['id']}:footer", "type": "run_footer", "items": []})
        elif (
            status == "running"
            and isinstance(request := item.get("providerRequestStatus"), dict)
            and request.get("state") == "retrying"
            and request.get("source") == "provider"
        ):
            rows.append({**request, "id": f"{item['id']}:retry", "type": "provider_retry"})
    return rows


@dataclass(eq=False)
class _Row:
    key: str
    item: JsonObject
    gap: int = 0
    # Painted lines at `width`, without the gap; None until painted or after
    # they were dropped far from the viewport.
    lines: list[Strip] | None = None
    width: int = 0
    # Height without the gap: exact once measured at the current width.
    height: int = 1
    exact: bool = False
    # Plain text of the painted lines, for selection and copying.
    text: list[str] | None = None

    @property
    def kind(self) -> str:
        kind = str(self.item.get("type") or "")
        if kind == "message":
            role = (self.item.get("message") or {}).get("role")
            return "user" if role == "user" else "text" if role == "assistant" else "notice"
        if kind == "assistant_output":
            return "text"
        return kind

    @property
    def live(self) -> bool:
        """A row whose header animates: a running Tool or streaming reasoning."""
        if self.kind == "tool_call":
            return str(self.item.get("status") or "") in _LIVE
        return self.kind == "reasoning" and bool(self.item.get("streaming"))


class Transcript(ScrollView, can_focus=True):
    """Paint the visible lines of the displayed conversation."""

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "transcript--muted",
        "transcript--dim",
        "transcript--accent",
        "transcript--rail",
        "transcript--user",
        "transcript--bar",
        "transcript--tool",
        "transcript--success",
        "transcript--warning",
        "transcript--error",
        "transcript--diff-add",
        "transcript--diff-del",
        "transcript--hover",
        "transcript--placeholder",
        "transcript--welcome-frame",
        "transcript--jump",
        "transcript--jump-new",
    }

    DEFAULT_CSS = """
    Transcript { overflow-x: hidden; background: $background; }
    Transcript > .transcript--muted { color: $text-muted; }
    Transcript > .transcript--dim { color: $text-dim; }
    Transcript > .transcript--accent { color: $accent; }
    Transcript > .transcript--rail { color: $rule-strong; }
    Transcript > .transcript--user { background: $user-bg; color: $foreground; }
    Transcript > .transcript--bar { color: $accent; background: $user-bg; }
    Transcript > .transcript--tool { color: $foreground; text-style: bold; }
    Transcript > .transcript--success { color: $success; }
    Transcript > .transcript--warning { color: $warning; }
    Transcript > .transcript--error { color: $error; }
    Transcript > .transcript--diff-add { color: $success; background: $diff-add-bg; }
    Transcript > .transcript--diff-del { color: $error; background: $diff-del-bg; }
    Transcript > .transcript--hover { background: $panel; }
    Transcript > .transcript--placeholder { color: $text-muted; }
    Transcript > .transcript--welcome-frame { color: $rule-strong; }
    Transcript > .transcript--jump { background: $panel; color: $foreground; }
    Transcript > .transcript--jump-new { background: $accent; color: $on-accent; text-style: bold; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "cursor(-1)", "Previous step", show=False),
        Binding("down", "cursor(1)", "Next step", show=False),
        Binding("enter,space", "open_close", "Open / close", show=False),
        Binding("escape", "leave", "Back to the composer", show=False),
    ]

    class LoadOlder(Message):
        """The operator reached the loaded history's leading edge."""

    class LoadHistory(Message):
        """A Run's omitted earlier steps came near the viewport."""

        def __init__(self, item: JsonObject) -> None:
            super().__init__()
            self.item = item

    class LoadToolCall(Message):
        """An expanded Tool row carries only previews of its call."""

        def __init__(self, item: JsonObject) -> None:
            super().__init__()
            self.item = item

    class Leave(Message):
        """The operator left the transcript for the composer."""

    class LinkClicked(Message):
        """A link in a message was clicked."""

        def __init__(self, href: str) -> None:
            super().__init__()
            self.href = href

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.view: Conversation | None = None
        self.source: list[JsonObject] | None = None
        self._rows: list[_Row] = []
        self._index: dict[str, int] = {}
        self._offsets: list[int] = [0]
        self._placeholder = ""
        self._welcome_subtitle = ""
        self._welcome_location = ""
        self._adjusting = False
        self._hover: str | None = None
        self._jump_hover = False
        self._cursor: str | None = None
        self._requested_gaps: set[tuple[str, str]] = set()
        self._measure_scheduled = False
        self._painted: list[JsonObject] | None = None
        self._painter = RowPainter(self)

    # --- Public interface -------------------------------------------------

    @override
    def on_mount(self) -> None:
        super().on_mount()
        # Repaint after the new theme's styles apply.
        self.watch(self.app, "theme", self._theme_switched, init=False)
        self.set_interval(0.1, self._tick_live)

    @property
    def rows(self) -> dict[str, JsonObject]:
        """The displayed rows by id."""
        return {row.key: row.item for row in self._rows}

    def displays(self, key: str) -> bool:
        """Whether the row was painted in the latest frame of the current data."""
        return key in self._index and self._painted is self.source

    def placeholder(self, text: str) -> None:
        """Show `text` instead of rows, such as while a conversation loads."""
        self._placeholder = text
        self.refresh()

    def set_welcome(self, *, subtitle: str, location: str) -> None:
        """Supply Agent/Model and Project context for the centered empty-session view."""
        if self._welcome_subtitle != subtitle or self._welcome_location != location:
            self._welcome_subtitle = subtitle
            self._welcome_location = location
            if not self._rows:
                self.refresh()

    async def clear(self) -> None:
        self.view = None
        self.source = None
        self._rows = []
        self._index = {}
        self._offsets = [0]
        self._placeholder = ""
        self._hover = self._cursor = None
        self._requested_gaps.clear()
        self._painted = None
        self._set_virtual_height(0)
        self.refresh()

    async def show(self, view: Conversation) -> None:
        """Display `view`'s current rows, keeping its reading position."""
        changed = self.view is not view
        if changed:
            self.remember_position()
            self.view = view
            self.source = None
            self._rows = []
            self._index = {}
            self._hover = self._cursor = None
            self._requested_gaps.clear()
        width = self._width()
        if view.measured_width != width:
            view.measured_width = width
            view.row_heights.clear()
        if self.source is not view.items:
            self.source = view.items
            self._rebuild(display_rows(view.items))
        self._placeholder = ""
        if changed:
            self._restore(view)
        self._settle()

    def remember_position(self) -> None:
        view = self.view
        if view is None:
            return
        view.follow_tail = self._at_end()
        view.scroll_y = self.scroll_y
        view.reading_anchor = self.reading_anchor()

    def reading_anchor(self) -> tuple[str, float] | None:
        if not self._rows:
            return None
        index = self._row_at(round(self.scroll_y))
        return self._rows[index].key, self.scroll_y - self._offsets[index]

    def reveal(self, key: str) -> None:
        """Scroll `key` to the top and keep reading there."""
        index = self._index.get(key)
        if index is None or self.view is None:
            return
        self.view.follow_tail = False
        self._cursor = key if self._rows[index].kind in _DISCLOSURES else None
        self._place(index, 0)
        self.refresh()

    def scroll_to_latest(self) -> None:
        if self.view is not None:
            self.view.follow_tail = True
            self.view.unread_output = False
        self._settle()

    @property
    @override
    def is_vertical_scroll_end(self) -> bool:
        return self._at_end()

    # --- Rows and heights -------------------------------------------------

    def _width(self) -> int:
        return max(20, self.scrollable_content_region.width or self.size.width or 80)

    def _rebuild(self, items: list[JsonObject]) -> None:
        assert self.view is not None
        known = {row.key: row for row in self._rows}
        heights = self.view.row_heights
        rows: list[_Row] = []
        gaps: set[tuple[str, str]] = set()
        for item in items:
            key = str(item["id"])
            row = known.get(key)
            if item.get("type") == "history_gap":
                gaps.add((str(item.get("run_id")), str(item.get("before"))))
            if (
                key in self.view.expanded_rows
                and item.get("type") == "tool_call"
                and item.get("rawTruncated")
                and (row is None or row.item is not item)
            ):
                self.post_message(self.LoadToolCall(item))
            if row is None:
                row = _Row(key, item)
                cached = heights.get(key)
                row.height, row.exact = (cached, True) if cached else (self._estimate(row), False)
            elif row.item is not item:
                # The previous height stays as the estimate, so a growing row
                # does not jump before it is painted again.
                row.item, row.lines, row.text, row.exact = item, None, None, False
            rows.append(row)
        # A later snapshot can reintroduce a gap we already paged through.
        self._requested_gaps.intersection_update(gaps)
        for index, row in enumerate(rows):
            row.gap = self._gap(rows[index - 1] if index else None, row)
        self._rows = rows
        self._index = {row.key: index for index, row in enumerate(rows)}
        heights_known = {row.key for row in rows}
        for key in [key for key in heights if key not in heights_known]:
            del heights[key]
        self._offsets_changed()

    @staticmethod
    def _gap(previous: _Row | None, row: _Row) -> int:
        if previous is None:
            return 0
        # Consecutive steps of one Run read as one list; prose gets air.
        compact = {"tool_call", "reasoning", "run_footer", "history_gap"}
        if row.kind in compact and previous.kind in compact - {"run_footer"}:
            return 0
        return 1

    def _estimate(self, row: _Row) -> int:
        kind = row.kind
        if kind in _DISCLOSURES:
            if self.view is None or row.key not in self.view.expanded_rows:
                if kind == "tool_call" and tool_preview(row.item) is not None:
                    return 2
                return 1
        elif kind in {"run_footer", "run_status", "history_gap", "model_fallback", "goal_event"}:
            return 1
        width = max(10, self._width() - 4)
        text = (tool_detail(row.item) if kind == "tool_call" else item_text(row.item)) or " "
        lines = sum(max(1, math.ceil(len(line) / width)) for line in text.splitlines())
        return lines + (1 if kind in _DISCLOSURES else 0)

    def _offsets_changed(self) -> None:
        offsets = [0]
        for row in self._rows:
            offsets.append(offsets[-1] + row.gap + row.height)
        self._offsets = offsets
        self._set_virtual_height(offsets[-1])

    def _set_virtual_height(self, height: int) -> None:
        self._adjusting = True
        try:
            self.virtual_size = Size(self._width(), height)
        finally:
            self._adjusting = False

    def _row_at(self, y: int) -> int:
        return min(len(self._rows) - 1, max(0, bisect_right(self._offsets, y) - 1))

    def _row_lines(self, row: _Row, width: int) -> list[Strip]:
        return self._painter.paint(
            row,
            width,
            expanded=self.view is not None and row.key in self.view.expanded_rows,
            highlighted=row.key in {self._hover, self._cursor},
            cursor=row.key == self._cursor and self.has_focus,
        )

    def _paint_row(self, row: _Row, width: int) -> None:
        lines = self._row_lines(row, width)
        row.lines, row.width = lines, width
        # Without the padding Rich adds, so copied lines carry no trailing blanks.
        row.text = [line.text.rstrip() for line in lines]
        row.height, row.exact = len(lines), True
        if self.view is not None:
            self.view.row_heights[row.key] = row.height

    def _ensure_painted(self, start: int, end: int) -> bool:
        """Paint the rows overlapping lines `start..end`; report height changes."""
        if not self._rows:
            return False
        width = self._width()
        changed = False
        for index in range(self._row_at(max(0, start)), self._row_at(max(0, end)) + 1):
            row = self._rows[index]
            if row.lines is None or row.width != width:
                before = row.height
                self._paint_row(row, width)
                changed = changed or row.height != before
        return changed

    # --- Position ---------------------------------------------------------

    def _at_end(self) -> bool:
        return self.scroll_y >= self.max_scroll_y - 1

    def _restore(self, view: Conversation) -> None:
        if view.follow_tail or not view.reading_anchor:
            return
        key, delta = view.reading_anchor
        index = self._index.get(key)
        if index is not None:
            self._place(index, delta)

    def _place(self, index: int, delta: float) -> None:
        """Put line `delta` of row `index` at the top, painting what shows."""
        for _ in range(4):
            y = self._offsets[index] + delta
            height = self.scrollable_content_region.height or self.size.height
            if not self._ensure_painted(round(y), round(y) + height):
                break
            self._offsets_changed()
        self._scroll_quietly(self._offsets[index] + delta)

    def _scroll_quietly(self, y: float) -> None:
        self._adjusting = True
        try:
            y = max(0, min(round(y), self.max_scroll_y))
            self.scroll_target_y = y
            self.set_scroll(None, y)
        finally:
            self._adjusting = False
        self.refresh()

    def _settle(self) -> None:
        """Paint what shows and hold the reading position or the tail."""
        view = self.view
        if view is None or not self._rows:
            self.refresh()
            return
        height = self.scrollable_content_region.height or self.size.height or 24
        if view.follow_tail:
            for _ in range(4):
                bottom = self._offsets[-1]
                if not self._ensure_painted(bottom - height * (1 + _OVERSCAN_SCREENS), bottom):
                    break
                self._offsets_changed()
            self._scroll_quietly(self.max_scroll_y)
        else:
            anchor = view.reading_anchor or self.reading_anchor()
            index = self._index.get(anchor[0]) if anchor else None
            if anchor is not None and index is not None:
                for _ in range(4):
                    y = self._offsets[index] + anchor[1]
                    if not self._ensure_painted(
                        round(y - height * _OVERSCAN_SCREENS),
                        round(y + height * (1 + _OVERSCAN_SCREENS)),
                    ):
                        break
                    self._offsets_changed()
                self._scroll_quietly(self._offsets[index] + anchor[1])
        self._painted = self.source
        self._after_move()
        self._schedule_measure()
        self.refresh()

    @override
    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self._adjusting or self.view is None or not self._rows:
            return
        # Motion the transcript did not make itself: the operator's (wheel,
        # keys, scrollbar) or an explicit jump. Paint what comes into view and
        # keep the row that was at the top where it is.
        anchor_key, delta = self.reading_anchor() or ("", 0.0)
        height = self.scrollable_content_region.height or self.size.height
        if self._ensure_painted(
            round(new_value - height * _OVERSCAN_SCREENS),
            round(new_value + height * (1 + _OVERSCAN_SCREENS)),
        ):
            self._offsets_changed()
            index = self._index.get(anchor_key)
            if index is not None and not self._at_end():
                self._scroll_quietly(self._offsets[index] + delta)
        self.view.follow_tail = self._at_end()
        if self.view.follow_tail:
            self.view.unread_output = False
        self.view.reading_anchor = self.reading_anchor()
        self._after_move()

    def _after_move(self) -> None:
        """Ask for history that came within reach, and drop far-away strips."""
        view = self.view
        if view is None or not self._rows:
            return
        height = self.scrollable_content_region.height or self.size.height or 24
        top, bottom = self.scroll_y - height, self.scroll_y + height * 2
        if not view.follow_tail and self.scroll_y < height and view.next_before:
            self.post_message(self.LoadOlder())
        for index in range(self._row_at(max(0, round(top))), self._row_at(round(bottom)) + 1):
            row = self._rows[index]
            if row.kind == "history_gap":
                request = (str(row.item.get("run_id")), str(row.item.get("before")))
                if request not in self._requested_gaps:
                    self._requested_gaps.add(request)
                    self.post_message(self.LoadHistory(row.item))
        keep_top, keep_bottom = (
            self.scroll_y - height * _KEEP_SCREENS,
            self.scroll_y + height * (_KEEP_SCREENS + 1),
        )
        for index, row in enumerate(self._rows):
            if row.lines is not None and (
                self._offsets[index + 1] < keep_top or self._offsets[index] > keep_bottom
            ):
                row.lines = row.text = None

    def history_failed(self, item: JsonObject) -> None:
        """Let a gap whose page did not load ask again when it next shows."""
        self._requested_gaps.discard((str(item.get("run_id")), str(item.get("before"))))

    def _schedule_measure(self) -> None:
        if not self._measure_scheduled and any(not row.exact for row in self._rows):
            self._measure_scheduled = True
            call_after(self, 0.05, self._measure_some)

    def _measure_some(self) -> None:
        """Turn estimates into exact heights near the viewport first, off-screen."""
        self._measure_scheduled = False
        if self.view is None or not self._rows:
            return
        width = self._width()
        center = self._row_at(round(self.scroll_y))
        pending = sorted(
            (index for index, row in enumerate(self._rows) if not row.exact),
            key=lambda index: abs(index - center),
        )[:_MEASURE_BATCH]
        if not pending:
            return
        anchor = None if self.view.follow_tail else self.reading_anchor()
        for index in pending:
            row = self._rows[index]
            self._paint_row(row, width)
            row.lines = row.text = None
        self._offsets_changed()
        if self.view.follow_tail:
            self._scroll_quietly(self.max_scroll_y)
        elif anchor is not None and (anchored := self._index.get(anchor[0])) is not None:
            self._scroll_quietly(self._offsets[anchored] + anchor[1])
        self._schedule_measure()

    # --- Rendering --------------------------------------------------------

    def _welcome_lines(self, width: int) -> list[Strip]:
        """Centered empty-state card: brand mark, active context, and quiet entry hints."""
        if self._placeholder and self._placeholder.startswith("Loading"):
            text = truncated(self._placeholder, max(8, width - 4))
            pad = max(0, (width - len(text)) // 2)
            return [Strip([Segment(" " * pad), Segment(text, self._painter.style("placeholder"))])]

        frame = self._painter.style("welcome-frame")
        accent = self._painter.style("accent") + Style(bold=True)
        tool = self._painter.style("tool")
        muted = self._painter.style("muted")
        dim = self._painter.style("dim")

        def centered(segments: list[Segment]) -> Strip:
            cell_len = sum(len(seg.text) for seg in segments)
            pad = max(0, (width - cell_len) // 2)
            return Strip([Segment(" " * pad), *segments]).crop(0, width)

        rows: list[Strip] = [
            centered([Segment("╭──────────────╮", frame)]),
            centered([Segment("│", frame), Segment("     vBot     ", accent), Segment("│", frame)]),
            centered([Segment("╰──────────────╯", frame)]),
        ]
        if self._welcome_subtitle:
            rows.append(
                centered([Segment(truncated(self._welcome_subtitle, max(12, width - 4)), tool)])
            )
        if self._welcome_location:
            rows.append(
                centered([Segment(truncated(self._welcome_location, max(12, width - 4)), muted)])
            )
        elif self._placeholder:
            rows.append(
                centered([Segment(truncated(self._placeholder, max(12, width - 4)), muted)])
            )
        rows.append(Strip([]))
        hints = (
            "/ commands · @ files · F2 sessions · F4 model"
            if width >= 52
            else "/ commands · @ files · Ctrl+K"
        )
        rows.append(centered([Segment(truncated(hints, max(12, width - 4)), dim)]))
        return rows

    @override
    def render_line(self, y: int) -> Strip:
        width = self._width()
        style = self.rich_style
        if not self._rows:
            block = self._welcome_lines(width)
            height = self.scrollable_content_region.height or self.size.height or len(block)
            top = max(1, (height - len(block)) // 2)
            offset = y - top
            if 0 <= offset < len(block):
                return block[offset].extend_cell_length(width, style).apply_style(style)
            return Strip.blank(width, style)
        line = round(self.scroll_y) + y
        strip = self._line(line, width).extend_cell_length(width, style).crop(0, width)
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(line)) is not None:
            start, end = span
            end = width if end == -1 else end
            # Only the selection's background, over the row's own: its
            # foreground is "transparent" (keep the text's colour), which a
            # resolved style would turn into the background colour.
            selected = Style(
                bgcolor=self.screen.get_component_rich_style("screen--selection").bgcolor
            )
            strip = Strip.join(
                [
                    strip.crop(0, start),
                    Strip(Segment.apply_style(strip.crop(start, end), post_style=selected)),
                    strip.crop(end, width),
                ]
            )
        strip = strip.apply_style(style).apply_offsets(0, line)
        if y == self._jump_line():
            strip = Strip.join(
                [strip.crop(0, width - len(_JUMP) - 1), self._jump(), strip.crop(width - 1, width)]
            )
        return strip

    def _line(self, line: int, width: int) -> Strip:
        """Transcript line `line` as painted, without selection or overlays."""
        if line >= self._offsets[-1]:
            return Strip([])
        index = self._row_at(line)
        row = self._rows[index]
        within = line - self._offsets[index] - row.gap
        if within < 0:
            return Strip([])
        if row.lines is None or row.width != width:
            # Painted on demand when a jump outran the settle step; the next
            # settle fixes the height around it.
            self._paint_row(row, width)
            assert row.lines is not None
        if within >= len(row.lines):
            return Strip([])
        if within == 0 and (row.live or row.key in {self._hover, self._cursor}):
            return self._painter.header(
                row,
                width,
                expanded=self.view is not None and row.key in self.view.expanded_rows,
                highlighted=row.key in {self._hover, self._cursor},
                cursor=row.key == self._cursor and self.has_focus,
            )
        return row.lines[within]

    # --- Jump to latest ---------------------------------------------------

    def _jump_line(self) -> int | None:
        """The viewport line the jump control covers, while it shows."""
        if self.view is None or not self._rows or self._at_end():
            return None
        return (self.scrollable_content_region.height or self.size.height) - 1

    def _jump(self) -> Strip:
        style = self._painter.style("jump-new" if self.view and self.view.unread_output else "jump")
        if self._jump_hover:
            style += Style(bold=True, underline=True)
        return Strip([Segment(_JUMP, style)])

    def _on_jump(self, event: events.MouseEvent) -> bool:
        offset = event.get_content_offset(self)
        width = self._width()
        return (
            offset is not None
            and offset.y == self._jump_line()
            and width - len(_JUMP) - 1 <= offset.x < width - 1
        )

    def _theme_switched(self) -> None:
        self.call_after_refresh(self._theme_changed)

    def _theme_changed(self) -> None:
        for row in self._rows:
            row.lines = row.text = None
        self._settle()

    def _tick_live(self) -> None:
        if not self._rows:
            return
        height = self.scrollable_content_region.height or self.size.height
        top = round(self.scroll_y)
        for index in range(self._row_at(top), self._row_at(top + height) + 1):
            if self._rows[index].live:
                self.refresh_line(self._offsets[index] + self._rows[index].gap)

    def on_resize(self, event: events.Resize) -> None:
        if self.view is not None:
            width = self._width()
            if self.view.measured_width != width:
                anchor = self.reading_anchor()
                self.view.measured_width = width
                self.view.row_heights.clear()
                for row in self._rows:
                    row.lines = row.text = None
                    row.exact = False
                self._offsets_changed()
                if not self.view.follow_tail:
                    self.view.reading_anchor = anchor
            self._settle()

    # --- Selection --------------------------------------------------------

    @override
    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        if not self._rows:
            return "", "\n"
        start, end = selection
        first = self._row_at(start.y) if start else 0
        last = self._row_at(end.y) if end else len(self._rows) - 1
        width = self._width()
        selected: list[str] = []
        for index in range(first, last + 1):
            row = self._rows[index]
            text = row.text if row.width == width else None
            if text is None:
                # Copying a large selection must not fill the viewport's strip cache.
                text = [line.text.rstrip() for line in self._row_lines(row, width)]
            lines = [""] * row.gap + text
            top = self._offsets[index]
            begin = max(0, start.y - top) if start and index == first else 0
            stop = end.y - top + 1 if end and index == last else len(lines)
            for line_index in range(begin, min(stop, len(lines))):
                left = start.x if start and line_index + top == start.y and index == first else 0
                right = end.x if end and line_index + top == end.y and index == last else None
                selected.append(lines[line_index][left:right])
        return "\n".join(selected), "\n"

    @override
    def selection_updated(self, selection: Selection | None) -> None:
        self.refresh()

    def _text_line(self, line: int) -> str:
        """Plain text of transcript line `line`, as selection extracts it."""
        if not self._rows or not 0 <= line < self._offsets[-1]:
            return ""
        index = self._row_at(line)
        row = self._rows[index]
        within = line - self._offsets[index] - row.gap
        if within < 0:
            return ""
        if row.text is None or row.width != self._width():
            self._paint_row(row, self._width())
        assert row.text is not None
        return row.text[within] if within < len(row.text) else ""

    def _word_at(self, line: int, x: int) -> Selection | None:
        text = self._text_line(line)
        if not 0 <= x < len(text) or text[x] in _WORD_BREAKS:
            return None
        start = x
        while start > 0 and text[start - 1] not in _WORD_BREAKS:
            start -= 1
        end = x + 1
        while end < len(text) and text[end] not in _WORD_BREAKS:
            end += 1
        while end - 1 > x and text[end - 1] in _WORD_TRAIL:
            end -= 1
        return Selection(Offset(start, line), Offset(end, line))

    def _paragraph_at(self, line: int) -> Selection | None:
        """The run of non-blank lines around `line` within its row."""
        if not self._text_line(line).strip():
            return None
        index = self._row_at(line)
        first = self._offsets[index] + self._rows[index].gap
        last = self._offsets[index + 1] - 1
        top = line
        while top > first and self._text_line(top - 1).strip():
            top -= 1
        bottom = line
        while bottom < last and self._text_line(bottom + 1).strip():
            bottom += 1
        head = self._text_line(top)
        indent = len(head) - len(head.lstrip())
        return Selection(Offset(indent, top), Offset(len(self._text_line(bottom)), bottom))

    def _select_clicked(self, event: events.Click) -> None:
        """Select the word, or on a triple click the paragraph, and copy it.

        Textual would select the whole widget, which here is the whole
        conversation.
        """
        event.prevent_default()
        offset = event.get_content_offset(self)
        if offset is None or self._on_jump(event):
            return
        line = round(self.scroll_y) + offset.y
        selection = self._word_at(line, offset.x) if event.chain == 2 else self._paragraph_at(line)
        if selection is not None:
            self.screen.selections = {self: selection}
            # Copied as a drag selection is.
            self.screen.post_message(events.TextSelected())

    # --- Mouse and keyboard -----------------------------------------------

    def _disclosure_at(self, event: events.MouseEvent) -> _Row | None:
        offset = event.get_content_offset(self)
        if offset is None or not self._rows:
            return None
        line = round(self.scroll_y) + offset.y
        if line >= self._offsets[-1]:
            return None
        index = self._row_at(line)
        row = self._rows[index]
        if row.kind in _DISCLOSURES and line == self._offsets[index] + row.gap:
            return row
        return None

    def on_mouse_move(self, event: events.MouseMove) -> None:
        jump = self._on_jump(event)
        if jump != self._jump_hover:
            self._jump_hover = jump
            if (line := self._jump_line()) is not None:
                self.refresh_line(round(self.scroll_y) + line)
        row = None if jump else self._disclosure_at(event)
        key = row.key if row else None
        if key != self._hover:
            previous, self._hover = self._hover, key
            self._refresh_header(previous)
            self._refresh_header(key)

    def on_leave(self, event: events.Leave) -> None:
        self._jump_hover = False
        previous, self._hover = self._hover, None
        self._refresh_header(previous)

    def on_click(self, event: events.Click) -> None:
        if event.chain in (2, 3):
            self._select_clicked(event)
            return
        selection = self.text_selection
        if event.chain > 1 or (selection is not None and selection.start != selection.end):
            return
        if self._on_jump(event):
            event.stop()
            self.scroll_to_latest()
            return
        link = event.style.link
        if link:
            event.stop()
            self.post_message(self.LinkClicked(link))
            return
        row = self._disclosure_at(event)
        if row is not None:
            event.stop()
            self._cursor = row.key
            self.toggle(row.key)

    def _refresh_header(self, key: str | None) -> None:
        index = self._index.get(key) if key else None
        if index is not None:
            self.refresh_line(self._offsets[index] + self._rows[index].gap)

    def toggle(self, key: str) -> None:
        """Open or close one Tool or reasoning row, keeping its header still."""
        view = self.view
        index = self._index.get(key)
        if view is None or index is None:
            return
        header_top = self._offsets[index] + self._rows[index].gap
        screen_line = header_top - self.scroll_y
        row = self._rows[index]
        if key in view.expanded_rows:
            view.expanded_rows.discard(key)
        else:
            view.expanded_rows.add(key)
            if row.kind == "tool_call" and row.item.get("rawTruncated"):
                self.post_message(self.LoadToolCall(row.item))
        self._paint_row(row, self._width())
        self._offsets_changed()
        visible = 0 <= screen_line < (self.scrollable_content_region.height or self.size.height)
        if visible:
            # The clicked header stays under the pointer; the body opens below.
            self._scroll_quietly(header_top - screen_line)
            view.follow_tail = self._at_end() and view.follow_tail
        else:
            self._place(index, 0)
        view.reading_anchor = self.reading_anchor()
        self.refresh()

    def _disclosure_keys(self) -> list[str]:
        return [row.key for row in self._rows if row.kind in _DISCLOSURES]

    def action_cursor(self, step: int) -> None:
        keys = self._disclosure_keys()
        if not keys:
            self.scroll_relative(y=step, animate=False)
            return

        def header_top(key: str) -> int:
            index = self._index[key]
            return self._offsets[index] + self._rows[index].gap

        height = self.scrollable_content_region.height or self.size.height
        if self._cursor not in keys:
            # Start with a visible step or the nearest one in the requested direction.
            if step < 0:
                bottom = self.scroll_y + height
                target = next((key for key in reversed(keys) if header_top(key) < bottom), keys[0])
            else:
                target = next((key for key in keys if header_top(key) >= self.scroll_y), keys[-1])
        else:
            position = keys.index(self._cursor) + step
            target = keys[max(0, min(len(keys) - 1, position))]
        previous, self._cursor = self._cursor, target
        self._refresh_header(previous)
        top = header_top(target)
        if not self.scroll_y <= top < self.scroll_y + height - 1:
            self._place(self._index[target], -max(0, height // 3))
            if self.view is not None:
                self.view.follow_tail = self._at_end()
                self.view.reading_anchor = self.reading_anchor()
        self._refresh_header(target)

    def action_open_close(self) -> None:
        if self._cursor is None:
            self.action_cursor(-1)
        if self._cursor is not None:
            self.toggle(self._cursor)

    def action_leave(self) -> None:
        self.post_message(self.Leave())

    def on_focus(self) -> None:
        self._refresh_header(self._cursor)

    def on_blur(self) -> None:
        self._refresh_header(self._cursor)
