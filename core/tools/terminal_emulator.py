"""VT terminal views, history, queries and ANSI snapshots."""

from __future__ import annotations

import copy
import hashlib
import itertools
from collections import deque
from typing import Any, NamedTuple, cast

import pyte

from ._terminal_cells import (
    _ansi_row,
    _cell_style,
    _normalize_terminal_title,
    _palette_replacements,
    _recolor_row,
    _render_buffer_line,
    _style_sequence,
    _visible_cells,
    _without_sgr,
)
from ._terminal_control import SignalScanner as SignalScanner
from ._terminal_control import _EmulatorStream, _GuardedScreen
from ._terminal_vt_screen import _EmulatorScreen
from ._terminal_vt_types import (
    _ALTERNATE_SCREEN_MODES,
    _APPLICATION_CURSOR_MODE,
    _BRACKETED_PASTE_MODE,
    _FOCUS_REPORTING_MODE,
    VisualColors,
    _Cell,
)
from ._terminal_vt_types import FOCUS_IN_REPORT as FOCUS_IN_REPORT
from ._terminal_vt_types import FOCUS_OUT_REPORT as FOCUS_OUT_REPORT
from ._terminal_vt_types import TERMINAL_TITLE_MAX_CHARS as TERMINAL_TITLE_MAX_CHARS
from ._terminal_vt_types import EmulatorUpdate as EmulatorUpdate
from ._terminal_vt_types import ScreenObservation as ScreenObservation
from ._terminal_vt_types import ViewChange as ViewChange


class _HistoryLine(NamedTuple):
    number: int
    # Canonical row-local SGR retains ANSI slots for later palette changes.
    content: str
    # A wrapped row keeps its trailing spaces: its text continues on the next row.
    wrapped: bool = False
    wrap_padding: bool = False

    @property
    def text(self) -> str:
        plain = _without_sgr(self.content) if "\x1b" in self.content else self.content
        if self.wrap_padding:
            return plain.removesuffix(" ")
        return plain if self.wrapped else plain.rstrip()


def _wrapped_extent(line: Any, columns: int) -> tuple[int, bool]:
    """Count painted columns before a wrap, excluding space added by a later resize."""
    end = min(columns, max(line.keys(), default=-1) + 1)
    return end, end > 0 and line[end - 1].wrap_padding


class TerminalEmulator:
    """Rendered screen plus bounded history addressed by stable line numbers.

    Line numbers start at 0 and keep naming the same lines as output arrives
    or resizing moves them between history and the screen. The current
    screen starts right after the newest history line; only the oldest
    lines beyond the retention bound disappear.
    """

    def __init__(
        self, columns: int, rows: int, *, scrollback_lines: int, max_rows: int | None = None
    ) -> None:
        if max_rows is not None and rows > max_rows:
            raise ValueError(f"rows must not exceed max_rows ({max_rows})")
        self.columns = columns
        self.rows = rows
        self._max_rows = max_rows
        self._next_line = 0
        self._history: deque[_HistoryLine] = deque(maxlen=scrollback_lines)
        # Only rows that can return to the screen need full cells. Keep the
        # maximum height, not the current one: shrinking must not evict the
        # rows that a later growth restores. Without a height bound every
        # retained row remains restorable.
        cell_rows = scrollback_lines if max_rows is None else min(scrollback_lines, max_rows)
        self._history_cells: deque[Any] = deque(maxlen=cell_rows)
        # Where a wait's pattern starts matching: a row number, and whether
        # the logical line on that row is skipped too. None: every retained line.
        self._match_start: tuple[int, bool] | None = None
        # Where the current chunk first erased the whole primary screen.
        self._cleared_line: int | None = None
        self._screen = _EmulatorScreen(
            columns,
            rows,
            self._remember_line,
            self._restore_history,
            self._remap_input,
            self._cleared,
            self._clear_history,
        )
        self._guarded = _GuardedScreen(self._screen)
        self._stream = _EmulatorStream(
            self._guarded, respond=self._respond_to_query, on_error=self._guarded.record
        )
        self._responses: list[str] = []
        self._signals = SignalScanner()
        self._row_keys = [0] * rows
        # Keys of the view shown now and of the one shown before it.
        self._shown_view: tuple[int | None, int | None] = (None, None)
        self._resized_view: int | None = None

    def feed(self, text: str) -> EmulatorUpdate:
        """Render program output and report what it changed.

        Output the screen cannot apply is skipped, never raised: the update
        counts it. A program that enables focus reporting is answered that
        the terminal does not have the focus, so it treats its user as away.
        """
        signals = tuple(self._signals.scan(text))
        focus_requests = self._screen.focus_requests
        self._cleared_line = None
        self._guarded.skipped, self._guarded.skipped_error = 0, ""
        alternate_exits = self._screen.alternate_exit_revision
        try:
            self._stream.feed(text)
        except Exception as error:
            # The stream skips what it cannot parse; this is a last resort.
            self._guarded.record("feed", error)
            self._stream.reset_parser()
        if self._screen.focus_requests != focus_requests:
            self._responses.append(FOCUS_OUT_REPORT)
        responses = "".join(self._responses)
        self._responses.clear()
        view = self._view_key()
        shown, before = self._shown_view
        view_change: ViewChange = "same"
        if view != shown:
            if view == self._resized_view:
                view_change = "resized"
            else:
                view_change = "returned" if view == before else "new"
            self._shown_view = (view, shown)
        self._resized_view = None
        return EmulatorUpdate(
            responses=responses,
            title=self.title,
            bracketed_paste=self._screen.bracketed_paste_enabled,
            alternate_screen=self._screen.alternate_active,
            alternate_exited=self._screen.alternate_exit_revision != alternate_exits,
            signals=signals,
            focus_reporting=_FOCUS_REPORTING_MODE in self._screen.private_modes,
            cleared_line=self._cleared_line,
            skipped=self._guarded.skipped,
            skipped_error=self._guarded.skipped_error,
            application_cursor=_APPLICATION_CURSOR_MODE in self._screen.private_modes,
            view_change=view_change,
        )

    def _view_key(self) -> int:
        """Identify what the terminal shows; cheaper than ``_signature``, as
        every chunk needs it. Equal views can differ in key (cells stored in
        another order), never the other way round."""
        screen = self._screen
        if len(self._row_keys) != self.rows:
            self._row_keys = [0] * self.rows
        if self._guarded.skipped:
            # A rejected control can fail after partially applying to its row.
            screen.dirty.update(range(self.rows))
        for row in screen.dirty:
            if 0 <= row < self.rows:
                self._row_keys[row] = hash(tuple(screen.buffer[row].items()))
        screen.dirty.clear()
        cursor = screen.cursor
        return hash(
            (
                tuple(self._row_keys),
                screen.colors,
                cursor.x,
                cursor.y,
                cursor.hidden,
                screen.cursor_style if not cursor.hidden else None,
                self._next_line,
                screen.alternate_active,
                pyte.modes.DECSCNM in screen.mode,
                self.title,
            )
        )

    def _content_key(self) -> int:
        """Ignore wrapping and padding, but keep a changed selection or prompt."""
        screen = self._screen
        glyphs = tuple(
            cell
            for row in range(self.rows)
            for _, cell in sorted(screen.buffer[row].items())
            if cell.data.strip()
        )
        return hash(
            (screen.alternate_active, screen.colors, pyte.modes.DECSCNM in screen.mode, glyphs)
        )

    def resize(self, columns: int, rows: int) -> tuple[int, int]:
        """Return the old content and what geometry alone leaves visible."""
        if self._max_rows is not None and rows > self._max_rows:
            raise ValueError(f"rows must not exceed max_rows ({self._max_rows})")
        before = self._content_key()
        self._screen.resize(lines=rows, columns=columns)
        self.columns = columns
        self.rows = rows
        # Compare the first redraw with what was visible at the new size
        # before the program wrote anything.
        self._resized_view = self._view_key()
        return before, self._content_key()

    @property
    def title(self) -> str:
        """One bounded single-line title announced through the VT stream."""
        return _normalize_terminal_title(self._screen.title or self._screen.icon_name)

    def screen_text(self) -> str:
        """The screen's plain text, through its last non-blank row."""
        return "\n".join(self._screen_lines())

    def observe(self) -> ScreenObservation:
        """Return the screen as the Agent is shown it, with its change signature."""
        screen = self._screen
        cursor = screen.cursor
        colors = screen.colors
        lines = self._screen_lines(ansi=True)
        position = None if cursor.hidden else (cursor.y + 1, min(cursor.x + 1, screen.columns))
        cursor_ansi = ""
        if position is not None:
            if colors.cursor:
                cursor_ansi = f"\x1b]12;{colors.cursor}\x1b\\"
            if screen.cursor_style:
                cursor_ansi += f"\x1b[{screen.cursor_style} q"
        signature, has_styles = self._signature()
        return ScreenObservation(
            signature,
            "\n".join(lines),
            position,
            self._next_line,
            self._history[0].number if self._history else self._next_line,
            self._next_line + screen.primary_cursor_row,
            has_styles,
            self._screen_prefix(),
            cursor_ansi,
            self._content_key(),
        )

    def _screen_prefix(self) -> str:
        screen = self._screen
        colors = screen.colors
        # Defaults and reverse-screen affect even the untouched space beyond the
        # text. One terminal-wide control expresses that without padding the frame.
        prefix = "".join(
            f"\x1b]{slot};{rgb}\x1b\\"
            for slot, rgb in ((10, colors.foreground), (11, colors.background))
            if rgb
        )
        if pyte.modes.DECSCNM in screen.mode:
            prefix += "\x1b[?5h"
        return prefix

    def _signature(self) -> tuple[str, bool]:
        """Compare visible cells, collecting whether any need a styled observation."""
        digest = hashlib.sha256()
        screen = self._screen
        colors = screen.colors
        has_styles = (
            colors.foreground is not None
            or colors.background is not None
            or (colors.cursor is not None and not screen.cursor.hidden)
        )
        if colors != VisualColors():
            digest.update(repr(screen.colors).encode("ascii"))
        if pyte.modes.DECSCNM in screen.mode:
            digest.update(b"DECSCNM")
            has_styles = True
        if screen.cursor_style and not screen.cursor.hidden:
            digest.update(f"DECSCUSR:{screen.cursor_style}".encode("ascii"))
            has_styles = True
        default = screen.default_char
        for row in range(self.rows):
            line = screen.buffer[row]
            cells: list[tuple[int, _Cell]] = []
            for column, char in sorted(line.items()):
                if column >= self.columns:
                    break
                cell = cast(_Cell, char)
                if cell.wrap_padding:
                    # A painted filler and a printed space look the same.
                    cell = cell._replace(wrap_padding=False)
                if cell != default:
                    cells.append((column, cell))
            if cells:
                digest.update(repr((row, cells)).encode("utf-8"))
                if not has_styles:
                    has_styles = any(cell.has_visible_style() for _, cell in cells)
        return digest.hexdigest(), has_styles

    def model_window(
        self, start: int, count: int, padding: int
    ) -> tuple[str, list[tuple[int, int]], bool]:
        """The original text and offsets for these displayed rows plus nearby retained text."""
        visible = self._screen_rows()
        first = self._history[0].number if self._history else self._next_line
        limit = self._next_line + len(visible)

        # The alternate screen has no history of its own. Its first row never
        # continues text on the primary screen.
        def row(number: int) -> tuple[str, bool]:
            if number < self._next_line:
                item = self._history[number - first]
                return item.text, item.wrapped and not (
                    self._screen.alternate_active and number + 1 == self._next_line
                )
            return visible[number - self._next_line]

        end = min(start + count, limit)
        if end <= start:
            return "", [], False
        left, right = start, end
        needed = padding
        while left > first and needed > 0:
            left -= 1
            needed -= len("".join(row(left)[0].split()))
        needed = padding
        while right < limit and needed > 0:
            needed -= len("".join(row(right)[0].split()))
            right += 1
        parts: list[str] = []
        spans: list[tuple[int, int]] = []
        offset = 0
        open_end = right == limit and self._screen.cursor.y == len(visible) - 1
        for number in range(left, right):
            plain, wraps = row(number)
            if start <= number < end:
                spans.append((offset, offset + len(plain)))
            parts.append(plain)
            offset += len(plain)
            if not wraps and not (open_end and number + 1 == right):
                parts.append("\n")
                offset += 1
        return "".join(parts), spans, open_end

    def page(self, *, start_line: int | None, limit: int, ansi: bool = False) -> dict[str, Any]:
        """Return a page of history and screen lines by stable line number.

        Without ``start_line`` the page is the history right above the screen.
        ``previous_start_line`` and ``next_start_line`` address the adjacent
        older and newer pages; the default page has no newer one because the
        screen follows it.
        """
        palette = dict(self._screen.colors.palette) if ansi else None
        # The usual history page ends before the viewport. Only its extent is
        # needed; serializing all its cells again can cost more than the page.
        visible = self.rows
        while visible and not self._screen_row(visible - 1, palette):
            visible -= 1
        first = self._history[0].number if self._history else self._next_line
        screen_start = self._next_line
        total = screen_start + visible
        if start_line is None:
            end = screen_start
            start = max(first, end - limit)
        else:
            start = min(max(start_line, first), total)
            end = min(start + limit, total)
        selected = []
        replacements = _palette_replacements(palette) if palette and start < screen_start else {}
        for number in range(start, min(end, screen_start)):
            saved = self._history[number - first]
            selected.append(_recolor_row(saved.content, replacements) if ansi else saved.text)
        selected.extend(
            self._screen_row(number - screen_start, palette)
            for number in range(max(start, screen_start), end)
        )
        page = {
            "text": "\n".join(selected),
            "first_line": first,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "screen_start_line": screen_start,
            "previous_start_line": max(first, start - limit) if start > first else None,
            "next_start_line": end if start_line is not None and end < total else None,
        }
        if ansi and selected and (prefix := self._screen_prefix()):
            page["ansi_prefix"] = prefix
        return page

    def mark_input(self) -> None:
        """The Agent types now: a wait's pattern matches only lines below the cursor's line.

        So neither earlier output nor the echo of the input matches. On the
        alternate screen the primary screen's cursor counts, where output
        continues once the full-screen view closes.
        """
        self._match_start = (self._next_line + self._screen.primary_cursor_row, True)

    def pattern_text(self, *, start_line: int | None, track_end: bool = False) -> dict[str, Any]:
        """The output a wait's pattern is matched against, and the line to check from next.

        The text is logical lines: rows a long line was auto-wrapped into are
        joined again. Without input every retained line counts; after
        ``mark_input`` only the lines below the input's line, or, once the
        screen was cleared since, the lines from the cleared screen on. A
        full-screen view counts only what it shows. *start_line* skips lines
        an earlier check already read; ``next_line`` is the start of the
        logical line just above the screen, the first that can still change.
        """
        screen_rows = self._screen_rows()
        first = self._history[0].number if self._history else self._next_line
        screen_start = self._next_line

        def wrapped(number: int) -> bool:
            if number < first:
                return False
            if number < screen_start:
                return self._history[number - first].wrapped
            index = number - screen_start
            return index < len(screen_rows) and screen_rows[index][1]

        begin = first
        if self._screen.alternate_active:
            begin = screen_start
        elif self._match_start is not None:
            row, skip_line = self._match_start
            if skip_line:
                while wrapped(row):
                    row += 1
                row += 1
            begin = max(begin, row)
        next_line = screen_start - 1
        while next_line > first and wrapped(next_line - 1):
            next_line -= 1
        if start_line is not None:
            begin = max(begin, min(start_line, next_line))
        rows: list[tuple[str, bool]] = [
            (line.text, line.wrapped)
            for line in itertools.islice(self._history, max(0, begin - first), None)
        ]
        rows.extend(screen_rows[max(0, begin - screen_start) :])
        lines: list[str] = []
        parts: list[str] = []
        for text, continues in rows:
            parts.append(text)
            if not continues:
                lines.append("".join(parts))
                parts.clear()
        if parts:
            lines.append("".join(parts))
        result: dict[str, Any] = {"text": "\n".join(lines), "next_line": max(first, next_line)}
        if track_end:
            result["open_end"] = self._screen.cursor.y == len(screen_rows) - 1
        return result

    def ansi_snapshot(self) -> str:
        """Serialize bounded history plus the current screen for a late viewer.

        The snapshot starts with a full reset (RIS), so output a viewer has
        not yet drawn cannot land on top of it, then re-emits the tracked
        terminal modes before the screen text so the viewer lands in the same
        state as the live terminal: alternate screen (TUI), application cursor
        keys, mouse reporting, and bracketed paste. Without these a late
        viewer renders the alternate screen as plain text on the primary
        screen, and mouse-dependent TUI controls are dead.
        """
        screen = self._screen
        parts = ["\x1bc", "\x1b[?25l", "\x1b[0m", "\x1b[2J", "\x1b[H"]
        # RIS does not restore xterm's theme. A recovering viewer can still
        # have overrides the program since reset while its stream was incomplete.
        parts.extend(f"\x1b]{code}\x1b\\" for code in (104, 110, 111, 112))
        colors = screen.colors
        if colors.palette:
            pairs = ";".join(f"{index};{color}" for index, color in colors.palette)
            parts.append(f"\x1b]4;{pairs}\x1b\\")
        for code, color in ((10, colors.foreground), (11, colors.background), (12, colors.cursor)):
            if color is not None:
                parts.append(f"\x1b]{code};{color}\x1b\\")
        # Returning to the primary buffer clears alternate cells but keeps
        # its savepoint. Set it before painting history, since the switch
        # moves the cursor and a later designation may override a saved set.
        alternate_saved = self._saved_cursor_snapshot(inactive=not screen.alternate_active)
        if alternate_saved:
            parts.extend(("\x1b[?47h", alternate_saved, "\x1b[?47l\x1b[m\x1b[H"))
        for saved in self._history:
            content = saved.content
            if saved.wrap_padding:
                # The following wide glyph supplies its own padding on replay.
                reset = "\x1b[m" if content.endswith("\x1b[m") else ""
                content = content.removesuffix(reset).removesuffix(" ") + reset
            parts.append(content)
            if not saved.wrapped or (screen.alternate_active and saved is self._history[-1]):
                parts.append("\r\n")
        inherited = screen.alternate_active and screen.inherited_charset
        if screen.alternate_active:
            if self._history:
                # Scroll history off the primary viewport before switching buffers.
                parts.append("\r\n" * (self.rows - 1))
            # 1049h saves the current cursor. Restore the primary savepoint
            # first so a later 1049l brings back its position and charset.
            parts.append(self._saved_cursor_snapshot(inactive=True))
            if inherited:
                parts.append(screen.charset_snapshot())
            parts.append("\x1b8\x1b[?1049h\x1b[m\x1b[2J\x1b[H")
            if not inherited:
                parts.append("\x1b(B")
        for mode in sorted(screen.private_modes):
            if mode in _ALTERNATE_SCREEN_MODES or mode == 6:
                continue
            parts.append(f"\x1b[?{mode}h")
        if screen.bracketed_paste_enabled and _BRACKETED_PASTE_MODE not in screen.private_modes:
            parts.append(f"\x1b[?{_BRACKETED_PASTE_MODE}h")
        continues = False
        for row_index in range(self.rows):
            if row_index and not continues:
                parts.append("\r\n")
            # Padding a row to the old width makes xterm wrap even blank
            # rows when the viewer narrows. Keep only the painted cells.
            line = screen.buffer[row_index]
            # Let the viewer wrap a full row itself. An explicit CRLF would
            # turn a soft break into a permanent paragraph boundary.
            continues = (
                not screen.alternate_active
                and getattr(line, "wrapped", False)
                and self.columns - 1 in line
                and row_index + 1 < self.rows
                and bool(screen.buffer[row_index + 1])
            )
            cells = _visible_cells(line, self.columns, conceal=False, strip=not continues)
            active_style: tuple[Any, ...] | None = None
            for _column, cell, text in cells:
                style = _cell_style(cell)
                if style != active_style:
                    parts.append(_style_sequence(cell))
                    active_style = style
                if not (continues and cell.wrap_padding):
                    parts.append(screen.encode_restored_glyph(text) if inherited else text)
            if cells and cells[-1][1].bg != "default":
                # With history, each CRLF can scroll a fresh line into view.
                # Its unwritten cells must start with the default background.
                parts.append("\x1b[m")
        parts.append(self._cursor_snapshot())
        parts.append(self._stream.pending_ansi)
        return "".join(parts)

    def _saved_cursor_snapshot(self, *, inactive: bool = False) -> str:
        screen = self._screen
        point = screen.saved_cursor(inactive=inactive)
        if point is None:
            return ""
        cursor = point.cursor
        code = screen.saved_charset(inactive=inactive)
        if not cursor.x and cursor.y <= 0 and cursor.attrs == screen.default_char and code == "B":
            return ""
        position = f"\x1b[{max(0, cursor.y) + 1};{cursor.x + 1}H"
        return f"{_style_sequence(cursor.attrs)}{position}\x1b({code}\x1b7\x1b(B"

    def _cursor_snapshot(self) -> str:
        """Restore the state needed to continue live output after painting the cells."""
        screen = self._screen
        cursor = screen.cursor
        parts: list[str] = []
        stops = {x for x in screen.tabstops if x < self.columns}
        if stops != set(range(8, self.columns, 8)):
            parts.append("\x1b[3g")
            parts.extend(f"\x1b[{x + 1}G\x1bH" for x in sorted(stops))
        if not screen.alternate_active:
            parts.append(self._saved_cursor_snapshot())
        # A cursor restore may have selected a saved table distinct from
        # the current level's designation. Replay it before positioning.
        if screen.charset_overridden:
            if not screen.inherited_charset:
                parts.extend((screen.charset_snapshot(), "\x1b8"))
            elif not screen.alternate_active:
                parts.extend(("\x1b[?47h", screen.charset_snapshot(), "\x1b8\x1b[?47l"))
        # Set the scroll region only after drawing all rows. With DECOM,
        # subsequent cursor positions are relative to its top.
        top = 0
        if screen.margins is not None:
            parts.append(f"\x1b[{screen.margins.top + 1};{screen.margins.bottom + 1}r")
        if pyte.modes.DECOM in screen.mode:
            parts.append("\x1b[?6h")
            if screen.margins is not None:
                top = screen.margins.top
        if pyte.modes.DECAWM not in screen.mode:
            parts.append("\x1b[?7l")
        if pyte.modes.LNM in screen.mode:
            parts.append("\x1b[20h")
        if screen.cursor_style:
            parts.append(f"\x1b[{screen.cursor_style} q")
        pen = _style_sequence(cursor.attrs) if cursor.attrs != screen.default_char else "\x1b[0m"
        row = cursor.y - top + 1
        if cursor.x >= self.columns and screen.charset_overridden and not screen.alternate_active:
            # The last cell may predate the restored charset, with no way
            # to print it under that table. Carry the pending wrap back
            # from a blank alternate buffer without touching the cell.
            parts.extend((pen, f"\x1b[{row};{self.columns}H\x1b[?47h \x1b[?47l"))
        elif cursor.x >= self.columns:
            # CUP clamps to the last column. Only writing the final glyph
            # puts xterm back in its pending-wrap position past that column.
            x, cell, text = _visible_cells(screen.buffer[cursor.y], self.columns, conceal=False)[-1]
            if screen.charset_overridden:
                text = screen.encode_restored_glyph(text)
            parts.extend((f"\x1b[{row};{x + 1}H", _style_sequence(cell), text, pen))
        else:
            parts.extend((pen, f"\x1b[{row};{cursor.x + 1}H"))
        if pyte.modes.IRM in screen.mode:
            parts.append("\x1b[4h")
        parts.append("\x1b[?25l" if cursor.hidden else "\x1b[?25h")
        # The cells hold their characters already translated, so the character
        # sets in use are designated only after them, for the output to come.
        if not screen.charset_overridden:
            parts.append(screen.charset_snapshot())
        return "".join(parts)

    def _screen_row(self, number: int, palette: dict[int, str] | None) -> str:
        screen = self._screen
        line = screen.buffer[number]
        if palette is not None:
            return _ansi_row(line, screen.columns, palette)
        return _render_buffer_line(line, screen.columns)

    def _screen_lines(self, *, ansi: bool = False) -> list[str]:
        palette = dict(self._screen.colors.palette) if ansi else None
        lines = [self._screen_row(y, palette) for y in range(self.rows)]
        while lines and not lines[-1]:
            lines.pop()
        return lines

    def _screen_rows(self) -> list[tuple[str, bool]]:
        """Each screen row's text and whether it is wrapped, through the last non-blank row."""
        screen = self._screen
        rows: list[tuple[str, bool]] = []
        for y in range(screen.lines):
            line = screen.buffer[y]
            continues = bool(getattr(line, "wrapped", False))
            columns = screen.columns
            if continues:
                columns, padding = _wrapped_extent(line, columns)
                columns -= padding
            rows.append((_render_buffer_line(line, columns, strip=not continues), continues))
        while rows and not rows[-1][0].strip():
            rows.pop()
        return rows

    def _remember_line(self, line: Any) -> None:
        continues = bool(getattr(line, "wrapped", False))
        columns = self._screen.columns
        padding = False
        if continues:
            columns, padding = _wrapped_extent(line, columns)
        if any(cell.has_visible_style() for cell in line.values()):
            content = _ansi_row(line, columns, {}, strip=not continues)
        else:
            content = _render_buffer_line(line, columns, strip=not continues)
        self._history.append(_HistoryLine(self._next_line, content, continues, padding))
        # Cells are immutable, but the screen can still mutate their row.
        self._history_cells.append(copy.copy(line))
        self._next_line += 1

    def _restore_history(self, count: int | None) -> list[Any]:
        """Restore rows, or just the wrapped prefix above the viewport for reflow."""
        if count is None:
            count = 0
            for row in reversed(self._history_cells):
                if not getattr(row, "wrapped", False):
                    break
                count += 1
        restored = [self._history.pop() for _ in range(min(count, len(self._history_cells)))]
        if not restored:
            return []
        restored.reverse()
        self._next_line = restored[0].number
        cells = [self._history_cells.pop() for _ in restored]
        cells.reverse()
        return cells

    def _remap_input(self, positions: list[int]) -> None:
        """Keep a wait anchored to its input paragraph when earlier text wraps."""
        if self._match_start is not None:
            row, skip = self._match_start
            index = row - self._next_line
            if 0 <= index < len(positions):
                self._match_start = (self._next_line + positions[index], skip)

    def _clear_history(self) -> None:
        self._history.clear()
        self._history_cells.clear()

    def _cleared(self) -> None:
        # The erased first row no longer continues a soft wrap from scrollback.
        # Otherwise a token drawn on the fresh screen can appear glued to old text.
        if self._history and self._history[-1].wrapped:
            last = self._history[-1]
            self._history[-1] = _HistoryLine(last.number, last.content.rstrip())
            if self._history_cells:
                self._history_cells[-1].wrapped = False
        # Everything drawn on a cleared screen is new: after input, the
        # pattern matches from the cleared screen on.
        if self._match_start is not None:
            self._match_start = (self._next_line, False)
        if self._cleared_line is None:
            self._cleared_line = self._next_line

    def _respond_to_query(
        self, prefix: str, params: tuple[int, ...], intermediate: str, final: str
    ) -> None:
        """Answer a device query (DSR, DA, window size, DECRQM) as xterm does."""
        # Invalid or unsupported reports are silent, as on the underlying VT.
        if len(params) != 1:
            return
        mode = params[0]
        response = None
        if final == "n" and not intermediate:
            if mode == 5 and not prefix:
                response = "\x1b[0n"
            elif mode == 6 and prefix in {"", "?"}:
                cursor = self._screen.cursor
                row = cursor.y + 1
                if pyte.modes.DECOM in self._screen.mode and self._screen.margins is not None:
                    row -= self._screen.margins.top
                column = min(cursor.x + 1, self.columns)
                response = f"\x1b[{prefix}{row};{column}R"
        elif final == "c" and not intermediate and mode == 0:
            if not prefix:
                response = "\x1b[?6c"
            elif prefix == ">":
                response = "\x1b[>0;0;0c"
        elif final == "t" and not prefix and not intermediate and mode == 18:
            response = f"\x1b[8;{self.rows};{self.columns}t"
        elif final == "p" and intermediate == "$" and prefix in {"", "?"}:
            tracked = mode << 5 if prefix else mode
            known = (
                mode in {1, 6, 7, 25, 47, 1000, 1002, 1003, 1006, 1047, 1049, 2004}
                if prefix
                else mode in {4, 20}
            )
            enabled = tracked in self._screen.mode
            status = (1 if enabled else 2) if known else 0
            response = f"\x1b[{prefix}{mode};{status}$y"
        if response is not None:
            self._responses.append(response)
