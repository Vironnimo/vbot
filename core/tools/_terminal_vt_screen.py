"""Terminal screen operations, alternate buffers and Unicode cells."""

from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Any, cast, override

import pyte
from pyte import charsets, graphics
from pyte import modes as screen_modes
from pyte.screens import Cursor, Savepoint, wcwidth

from ._terminal_cells import _is_wide, _rewrap_line, _sgr_color, _sgr_parameters
from ._terminal_vt_types import (
    _ALTERNATE_SCREEN_MODES,
    _BRACKETED_PASTE_MODE,
    _ERASE_SAVED_LINES,
    _FOCUS_REPORTING_MODE,
    _MAX_CELL_MARKS,
    _MAX_REPEAT_SCREENS,
    _REVERSE_SCREEN_MODE,
    _SCREEN_STATE_FIELDS,
    _SOFT_RESET_MODES,
    VisualColors,
    _Cell,
)

# The WebUI's xterm.js 6 national replacement sets use these twelve ASCII
# positions. The Dutch ligature in xterm's table renders as a single 'i'.
_NATIONAL_SETS = {
    "A": "£@[\\]^_`{|}~",  # British
    "4": "£¾i½|^_`¨f¼´",  # Dutch
    "C5": "#@ÄÖÅÜ_éäöåü",  # Finnish
    "R": "£à°ç§^_`éùè¨",  # French
    "Q": "#àâçêî_ôéùèû",  # French Canadian
    "K": "#§ÄÖÜ^_`äöüß",  # German
    "Y": "£§°çé^_ùàòèì",  # Italian
    "E6": "#ÄÆØÅÜ_äæøåü",  # Norwegian/Danish
    "Z": "£§¡Ñ¿^_`°ñç~",  # Spanish
    "H7": "#ÉÄÖÅÜ_éäöåü",  # Swedish
    "=": "ùàéçêîèôäöüû",  # Swiss
}
_CHARSETS = {
    code: charsets.LAT1_MAP.translate(str.maketrans("#@[\\]^_`{|}~", replacements))
    for codes, replacements in _NATIONAL_SETS.items()
    for code in codes
}
_CHARSETS["B"] = charsets.LAT1_MAP
# DEC Special Graphics in xterm replaces only ASCII 0x60..0x7e. pyte also
# replaces punctuation and digits, and maps 'h' to a different symbol.
_CHARSETS["0"] = (
    charsets.LAT1_MAP[:0x60] + "◆▒␉␌␍␊°±␤␋┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·" + charsets.LAT1_MAP[0x7F:]
)
_CHARSET_CODES = {table: code for code, table in _CHARSETS.items()}
_CHARSET_LEVELS = {"(": 0, ")": 1, "*": 2, "+": 3, "-": 1, ".": 2}


def _x_color(spec: str) -> str | None:
    """Parse xterm's two XParseColor forms into an 8-bit RGB color."""
    spec = spec.lower()
    if spec.startswith("rgb:"):
        parts = spec[4:].split("/")
        if len(parts) != 3 or len({len(part) for part in parts}) != 1:
            return None
        if not all(re.fullmatch("[0-9a-f]{1,4}", part) for part in parts):
            return None
        # rgb:r/g/b scales each component to its full range.
        maximum = 16 ** len(parts[0]) - 1
        channels = [round(int(part, 16) * 255 / maximum) for part in parts]
        return "#" + bytes(channels).hex()
    if spec.startswith("#") and len(spec) in (4, 7, 10, 13):
        digits = spec[1:]
        if re.fullmatch("[0-9a-f]+", digits):
            # #rgb puts four-bit components in the high bits; longer forms truncate.
            width = len(digits) // 3
            return "#" + "".join(
                digits[start : start + width][:2].ljust(2, "0")
                for start in range(0, len(digits), width)
            )
    return None


class _DrawingPen:
    """The cursor attributes pyte uses during a draw, local to one screen."""

    def __init__(self) -> None:
        @lru_cache(maxsize=512)
        def cell(style: _Cell, data: str) -> _Cell:
            return style._replace(data=data)

        self._cells = cell
        self.style: _Cell

    @property
    def bg(self) -> str:
        return self.style.bg

    def _replace(self, *, data: str) -> _Cell:
        # pyte draws each glyph via cursor.attrs._replace(data=...). Keep
        # real immutable _Cell values in the buffer and in screen signatures.
        return self._cells(self.style, data)


class _EmulatorScreen(pyte.Screen):
    """pyte's screen plus history, alternate screen, dim and soft-wrap tracking.

    A row the cursor left by auto-wrap carries ``wrapped = True``: its text
    continues on the next row. Explicit line feeds and erasing the row's end
    clear the mark, so it names exactly the rows a long line was folded into.
    ``on_clear`` runs when the whole primary screen is erased or reset;
    ``on_clear_history`` when the program erases the saved lines (ED 3).
    """

    def __init__(
        self,
        columns: int,
        lines: int,
        on_scroll: Callable[[Any], None],
        restore_history: Callable[[int | None], list[Any]],
        on_reflow: Callable[[list[int]], None],
        on_clear: Callable[[], None],
        on_clear_history: Callable[[], None],
    ) -> None:
        self._on_scroll = on_scroll
        self._restore_history = restore_history
        self._on_reflow = on_reflow
        self._on_clear = on_clear
        self._on_clear_history = on_clear_history
        self._primary_state: dict[str, Any] | None = None
        self._private_modes: set[int] = set()
        # xterm's palette is terminal-wide and survives a hard reset and buffer switches.
        self.colors = VisualColors()
        self._drawing = False
        self._pen = _DrawingPen()
        self.alternate_exit_revision = 0
        self.bracketed_paste_enabled = False
        # Times a program enabled focus reporting.
        self.focus_requests = 0
        super().__init__(columns, lines)

    # The screen-wide reverse mode (DECSCNM) only changes how the whole screen
    # is displayed: cells keep their own reverse attribute.
    default_char: Any = _Cell(data=" ")

    @override
    def reset(self) -> None:
        """RIS: a full reset, which also leaves the alternate screen and every mode."""
        super().reset()
        self.cursor_style = 0
        self.cursor.attrs = self.default_char
        self._designations = ["B"] * 4
        self.select_charset(0)
        self.savepoints = []
        self._alternate_savepoints: list[Savepoint] = []
        self._private_modes.clear()
        self.bracketed_paste_enabled = False
        if self._primary_state is not None:
            self._primary_state = None
            self.alternate_exit_revision += 1
        self._on_clear()

    def soft_reset(self) -> None:
        """DECSTR, as xterm does it: modes and attributes reset, the screen stays."""
        self.cursor.hidden = False
        self.cursor_style = 0
        self.margins = None
        self.cursor.attrs = self.default_char
        self.mode.difference_update({screen_modes.IRM, *(mode << 5 for mode in _SOFT_RESET_MODES)})
        self.mode.update({screen_modes.DECAWM, screen_modes.DECTCEM})
        self._private_modes.difference_update(_SOFT_RESET_MODES)
        self.bracketed_paste_enabled = False
        self._designations = ["B"] * 4
        self.select_charset(0)
        self.savepoints = [
            Savepoint(
                Cursor(0, 0, self.default_char),
                charsets.LAT1_MAP,
                charsets.LAT1_MAP,
                0,
                False,
                True,
            )
        ]

    def set_cursor_style(self, value: int) -> None:
        if 0 <= value <= 6:
            self.cursor_style = value

    def set_colors(self, code: str, data: str) -> None:
        """Track OSC palette/default changes exactly as the shared WebUI handles them."""
        parts = data.split(";")
        if code in {"4", "10", "11", "12"} and "?" in parts:
            # The passive WebUI consumes this whole query without changing colors or replying.
            return
        if code in {"4", "104"}:
            palette = dict(self.colors.palette)
            if code == "104" and not data:
                palette.clear()
            else:
                count = 2 if code == "4" else 1
                for i in range(0, len(parts) - count + 1, count):
                    index = parts[i]
                    if not index.isascii() or not index.isdecimal():
                        continue
                    index = index.lstrip("0") or "0"
                    if len(index) > 3 or int(index) > 255:
                        continue
                    if code == "104":
                        palette.pop(int(index), None)
                    elif (color := _x_color(parts[i + 1])) is not None:
                        palette[int(index)] = color
            self.colors = self.colors._replace(palette=tuple(sorted(palette.items())))
            return
        defaults = [self.colors.foreground, self.colors.background, self.colors.cursor]
        if code in {"110", "111", "112"}:
            defaults[int(code) - 110] = None
        else:
            offset = int(code) - 10
            for slot, spec in enumerate(parts[: 3 - offset], start=offset):
                if (color := _x_color(spec)) is not None:
                    defaults[slot] = color
        self.colors = VisualColors(self.colors.palette, defaults[0], defaults[1], defaults[2])

    def next_line(self) -> None:
        """NEL: the start of the next line."""
        self.carriage_return()
        self.linefeed()

    @override
    def define_charset(self, code: str, mode: str) -> None:
        # Unknown designations leave the previous mapping intact.
        level = _CHARSET_LEVELS.get(mode)
        if level is not None and code in _CHARSETS:
            self._designations[level] = code
            if self.charset == level:
                self.select_charset(level)

    def select_charset(self, level: int) -> None:
        # pyte draws from one of two tables depending on whether charset
        # is zero. Mirror the active table so all four levels work alike.
        self.charset = level
        self.g0_charset = self.g1_charset = _CHARSETS[self._designations[level]]

    def saved_cursor(self, *, inactive: bool = False) -> Savepoint | None:
        points = self.savepoints
        if inactive:
            points = (
                self._primary_state["savepoints"]
                if self._primary_state is not None
                else self._alternate_savepoints
            )
        return points[-1] if points else None

    def saved_charset(self, *, inactive: bool = False) -> str:
        saved = self.saved_cursor(inactive=inactive)
        return _CHARSET_CODES[saved.g0_charset] if saved is not None else "B"

    def charset_snapshot(self) -> str:
        """Designate each non-default set and make the current level active."""
        sets = "".join(
            f"\x1b{flag}{code}"
            for flag, code in zip("()*+", self._designations, strict=True)
            if code != "B"
        )
        return sets + ("", "\x0e", "\x1bn", "\x1bo")[self.charset]

    @property
    def charset_overridden(self) -> bool:
        return self.g0_charset != _CHARSETS[self._designations[self.charset]]

    @property
    def inherited_charset(self) -> bool:
        """Whether the active table came from the other buffer's saved cursor."""
        return self.charset_overridden and self.g0_charset != _CHARSETS[self.saved_charset()]

    def encode_restored_glyph(self, text: str) -> str:
        # Only Dutch maps to an ASCII character which would itself be
        # translated again on replay (']' -> '|' -> 'f').
        return text.replace("|", "]") if self.g0_charset == _CHARSETS["4"] else text

    @override
    def save_cursor(self) -> None:
        # Like xterm, one saved cursor: saving again replaces it.
        self.savepoints.clear()
        super().save_cursor()

    @override
    def restore_cursor(self) -> None:
        # xterm keeps the savepoint and the current origin, wrap and visibility
        # modes. pyte consumes the savepoint and re-enables saved modes.
        if self.savepoints:
            saved = self.savepoints[-1]
            self.cursor = copy.copy(saved.cursor)
        else:
            self.cursor = Cursor(0, 0, self.default_char)
        # DECRC restores just the active table. The next locking shift
        # selects from the current designations again, even at the same level.
        self.g0_charset = self.g1_charset = _CHARSETS[self.saved_charset()]
        self.cursor.hidden = screen_modes.DECTCEM not in self.mode
        self.ensure_hbounds()
        self.ensure_vbounds()

    def _shift_saved_cursor(self, rows: int) -> None:
        """Keep the saved cursor on its line as the screen moves over history."""
        for saved in self.savepoints:
            saved.cursor.y += rows

    def save_cursor_ansi(self, *_params: int, private: bool = False) -> None:
        """CSI s: save the cursor (CSI ? s saves modes, which is not supported)."""
        if not private:
            self.save_cursor()

    def restore_cursor_ansi(self, *_params: int, private: bool = False) -> None:
        """CSI u: restore the cursor."""
        if not private:
            self.restore_cursor()

    @override
    def set_margins(self, top: int | None = None, bottom: int | None = None) -> None:
        # DECSTBM defaults to the full viewport, even with margins already set.
        # Setting a valid region also homes the cursor, including a bare CSI r.
        super().set_margins(top or 1, bottom or self.lines)

    @override
    def cursor_position(self, line: int | None = None, column: int | None = None) -> None:
        # CUP in origin mode clamps to the region instead of ignoring a target
        # beyond its bottom. With no explicit margins the region is the screen.
        if self.margins is not None and screen_modes.DECOM in self.mode:
            line = min(line or 1, self.margins.bottom - self.margins.top + 1)
        super().cursor_position(line, column)

    @override
    def cursor_to_line(self, line: int | None = None) -> None:
        self.cursor_position(line, self.cursor.x + 1)

    @override
    def cursor_up(self, count: int | None = None) -> None:
        # A move starting outside the region must not jump back into it.
        self.ensure_hbounds()
        top = self.margins.top if self.margins is not None else 0
        self.cursor.y = max(self.cursor.y - (count or 1), top if self.cursor.y >= top else 0)

    @override
    def cursor_down(self, count: int | None = None) -> None:
        self.ensure_hbounds()
        bottom = self.margins.bottom if self.margins is not None else self.lines - 1
        self.cursor.y = min(
            self.cursor.y + (count or 1), bottom if self.cursor.y <= bottom else self.lines - 1
        )

    @override
    def tab(self) -> None:
        # A tab at the right edge preserves the pending wrap. After a resize,
        # stops to the right of the viewport must not move the cursor off it.
        if self.cursor.x < self.columns:
            super().tab()
            self.ensure_hbounds()

    def tab_forward(self, *params: int) -> None:
        """CHT: move forward to the next tab stop, *count* times."""
        for _ in range(min(params[0] if params and params[0] else 1, self.columns)):
            self.tab()

    def tab_backward(self, *params: int) -> None:
        """CBT: move back to the previous tab stop, *count* times."""
        if self.cursor.x >= self.columns:
            return
        for _ in range(min(params[0] if params and params[0] else 1, self.columns)):
            x = self.cursor.x
            self.cursor.x = max((stop for stop in self.tabstops if stop < x), default=0)

    @property
    def alternate_active(self) -> bool:
        """Whether the rendered screen is the alternate screen buffer."""
        return self._primary_state is not None

    @property
    def primary_cursor_row(self) -> int:
        """The cursor's row on the primary screen, also while the alternate one shows."""
        if self._primary_state is None:
            return int(self.cursor.y)
        return int(self._primary_state["cursor"].y)

    @property
    def private_modes(self) -> frozenset[int]:
        """Private modes currently enabled by the foreground program."""
        return frozenset(self._private_modes)

    @override
    def draw(self, data: str) -> None:
        # pyte auto-wraps inside draw by a carriage return and a line feed.
        self._drawing = True
        # Single-glyph writes include programs changing color on every cell.
        # Leave those on pyte's direct path instead of churning the cache.
        cached = len(data) > 1
        if cached:
            cursor: Any = self.cursor
            self._pen.style = cursor.attrs
            cursor.attrs = self._pen
        try:
            if data.isascii() and data.isprintable():
                super().draw(data)
            else:
                self._draw_text(data)
        finally:
            if cached:
                cursor.attrs = self._pen.style
            self._drawing = False

    def _draw_text(self, data: str) -> None:
        """Draw text that can hold wide characters and characters taking no cell.

        pyte stops drawing at the first character taking no cell that is no
        combining mark, such as a variation selector (U+FE0F), a zero-width
        joiner or a zero-width space, and drops the rest of the text. Like a
        terminal, a zero-width character joins the character before it and
        drawing goes on; a character that cannot be printed is skipped. A
        wide character that does not fit on the row is handled as xterm
        does (``_draw_wide_at_end``); pyte would cut it into the last cell.
        """
        columns = self.columns
        autowrap = screen_modes.DECAWM in self.mode
        x = self.cursor.x
        start = 0
        for index, character in enumerate(data):
            width = wcwidth(character)
            if width > 0:
                if width == 2 and (x == columns - 1 or (x >= columns and not autowrap)):
                    if start < index:
                        super().draw(data[start:index])
                    start = index + 1
                    self._draw_wide_at_end(character, autowrap=autowrap)
                    x = self.cursor.x
                    continue
                if x >= columns:
                    x = 0 if autowrap else columns - width
                x = min(x + width, columns)
                continue
            if start < index:
                super().draw(data[start:index])
            start = index + 1
            if width == 0:
                self._join_previous(character)
            x = self.cursor.x
        if start < len(data):
            super().draw(data[start:])

    def _draw_wide_at_end(self, character: str, *, autowrap: bool) -> None:
        """A wide character reaching the last column: like xterm, the last
        cell stays blank in the current attributes and the character starts
        the next row; without auto-wrap it is dropped."""
        if not autowrap:
            self.cursor.x = self.columns - 1
            return
        if self.cursor.x < self.columns:
            blank = cast(_Cell, self.cursor.attrs._replace(data=" "))
            line: Any = self.buffer[self.cursor.y]
            line[self.cursor.x] = blank._replace(wrap_padding=True)
            self.dirty.add(self.cursor.y)
            self.cursor.x = self.columns
        super().draw(character)

    def _join_previous(self, mark: str) -> None:
        """Add a zero-width character to the character drawn before the cursor.

        At the start of a row that character ends the row above only when
        that row wrapped into this one; otherwise there is none, and the mark
        is dropped. A cell keeps at most ``_MAX_CELL_MARKS`` such characters.
        """
        x, y = self.cursor.x, self.cursor.y
        if x == 0:
            if y == 0 or not getattr(self.buffer[y - 1], "wrapped", False):
                return
            x, y = self.columns, y - 1
        line = self.buffer[y]
        x = min(x, self.columns) - 1
        if not line[x].data and x > 0 and _is_wide(line[x - 1].data):
            # The second cell of a wide character: join the character itself.
            x -= 1
        cell = line[x]
        if not cell.data or len(cell.data) > _MAX_CELL_MARKS:
            return
        line[x] = cell._replace(data=unicodedata.normalize("NFC", cell.data + mark))
        self.dirty.add(y)

    @override
    def linefeed(self) -> None:
        line: Any = self.buffer[self.cursor.y]
        if self._drawing:
            line.wrapped = True
        elif getattr(line, "wrapped", False):
            line.wrapped = False
        super().linefeed()

    def _blank_cells(self, y: int, start: int, end: int) -> None:
        """Background-color erase: a blank retains only the pen's background."""
        if start >= end:
            return
        line = self.buffer[y]
        if self.cursor.attrs.bg != self.default_char.bg:
            blank = self.default_char._replace(bg=self.cursor.attrs.bg)
            line.update(dict.fromkeys(range(start, end), blank))
        elif start == 0 and end == self.columns:
            line.clear()
        else:
            for x in range(start, end):
                line.pop(x, None)
        self.dirty.add(y)

    def _erase_cells(self, y: int, start: int, end: int) -> None:
        line = self.buffer[y]
        if start < end:
            if start and _is_wide(line[start - 1].data):
                start -= 1
            if end < self.columns and _is_wide(line[end - 1].data):
                end += 1
            self._blank_cells(y, start, end)

    @override
    def erase_in_line(self, how: int = 0, private: bool = False) -> None:
        if how not in (0, 1, 2):
            raise ValueError(f"unsupported erase-in-line mode {how}")
        start = self.cursor.x if how == 0 else 0
        end = min(self.cursor.x + 1, self.columns) if how == 1 else self.columns
        self._erase_cells(self.cursor.y, start, end)
        if start < end and end == self.columns:
            line: Any = self.buffer[self.cursor.y]
            line.wrapped = False

    @override
    def erase_in_display(self, how: int = 0, *args: Any, **kwargs: Any) -> None:
        if how == _ERASE_SAVED_LINES:
            # Like xterm, ED 3 erases the saved lines and leaves the screen
            # as it is; pyte would erase the screen instead.
            self._on_clear_history()
            return
        if how not in (0, 1, 2):
            raise ValueError(f"unsupported erase-in-display mode {how}")
        if how != 2:
            self.erase_in_line(how)
        start = self.cursor.y + 1 if how == 0 else 0
        end = self.cursor.y if how == 1 else self.lines
        for y in range(start, end):
            self._blank_cells(y, 0, self.columns)
            line: Any = self.buffer[y]
            line.wrapped = False
        if how == 2 and self._primary_state is None:
            self._on_clear()

    @override
    def erase_characters(self, count: int | None = None) -> None:
        self.cursor.x = min(self.cursor.x, self.columns - 1)
        end = min(self.cursor.x + (count or 1), self.columns)
        self._erase_cells(self.cursor.y, self.cursor.x, end)

    @override
    def insert_characters(self, count: int | None = None) -> None:
        self.cursor.x = x = min(self.cursor.x, self.columns - 1)
        count = min(count or 1, self.columns - x)
        line = self.buffer[self.cursor.y]
        if x and _is_wide(line[x - 1].data):
            self._blank_cells(self.cursor.y, x - 1, x)
        for column in range(self.columns - 1, x + count - 1, -1):
            line[column] = line[column - count]
        self._blank_cells(self.cursor.y, x, x + count)
        if _is_wide(line[self.columns - 1].data):
            self._blank_cells(self.cursor.y, self.columns - 1, self.columns)

    @override
    def delete_characters(self, count: int | None = None) -> None:
        self.cursor.x = x = min(self.cursor.x, self.columns - 1)
        count = min(count or 1, self.columns - x)
        line = self.buffer[self.cursor.y]
        for column in range(x, self.columns - count):
            line[column] = line[column + count]
        self._blank_cells(self.cursor.y, self.columns - count, self.columns)
        if x and _is_wide(line[x - 1].data):
            self._blank_cells(self.cursor.y, x - 1, x)
        if not line[x].data:
            self._blank_cells(self.cursor.y, x, x + 1)

    def _shift_lines(self, first: int, last: int, offset: int) -> None:
        """Shift the region, filling newly exposed rows with the erase background."""
        rows = range(last, first - 1, -1) if offset > 0 else range(first, last + 1)
        for y in rows:
            source = y - offset
            if first <= source <= last:
                self.buffer[y] = self.buffer[source]
            else:
                self.buffer.pop(y, None)
                self._blank_cells(y, 0, self.columns)
        self.dirty.update(rows)

    @override
    def insert_lines(self, count: int | None = None) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if top <= self.cursor.y <= bottom:
            self._shift_lines(self.cursor.y, bottom, count or 1)
            self.carriage_return()

    @override
    def delete_lines(self, count: int | None = None) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if top <= self.cursor.y <= bottom:
            self._shift_lines(self.cursor.y, bottom, -(count or 1))
            self.carriage_return()

    @override
    def index(self) -> None:
        self.ensure_hbounds()
        top, bottom = self.margins or (0, self.lines - 1)
        # Like xterm, only a region that starts at the top row scrolls lines
        # into history; a region lower on the screen discards them.
        if self.cursor.y == bottom:
            if top == 0 and self._primary_state is None:
                self._on_scroll(self.buffer[top])
                self._shift_saved_cursor(-1)
            self._shift_lines(top, bottom, -1)
        else:
            self.cursor.y = min(self.cursor.y + 1, self.lines - 1)

    @override
    def reverse_index(self) -> None:
        self.ensure_hbounds()
        top, bottom = self.margins or (0, self.lines - 1)
        if self.cursor.y == top:
            self._shift_lines(top, bottom, 1)
        else:
            self.cursor.y = max(self.cursor.y - 1, 0)

    def scroll_up(self, *params: int) -> None:
        """SU: scroll the region up, as if the cursor indexed at its bottom."""
        if len(params) > 1:
            return
        count = min(params[0] if params and params[0] else 1, self.lines)
        _top, bottom = self.margins or (0, self.lines - 1)
        x, y = self.cursor.x, self.cursor.y
        self.cursor.y = bottom
        for _ in range(count):
            self.index()
        self.cursor.x, self.cursor.y = x, y

    def scroll_down(self, *params: int) -> None:
        """SD: scroll the region down; ``CSI T`` with several values is mouse tracking."""
        if len(params) > 1:
            return
        count = min(params[0] if params and params[0] else 1, self.lines)
        top, _bottom = self.margins or (0, self.lines - 1)
        x, y = self.cursor.x, self.cursor.y
        self.cursor.y = top
        for _ in range(count):
            # Unlike RI and SU, xterm's SD uses the default background.
            super().reverse_index()
        self.cursor.x, self.cursor.y = x, y

    def repeat_character(self, *params: int) -> None:
        """REP: repeat the preceding glyph, including its combining marks."""
        line = self.buffer[self.cursor.y]
        x = self.cursor.x - 1
        if x > 0 and not line[x].data and _is_wide(line[x - 1].data):
            x -= 1
        if x < 0 or not line[x].data:
            return
        count = min(
            params[0] if params and params[0] else 1,
            self.columns * self.lines * _MAX_REPEAT_SCREENS,
        )
        self.draw(line[x].data * count)

    def set_renditions(self, groups: list[list[int]]) -> None:
        """Apply SGR attributes in order, keeping palette indices and underline styles."""
        base = self.cursor.attrs
        changes: dict[str, Any] = {}
        for attr, operands in _sgr_parameters(groups):
            if attr == 0:
                base = self.default_char
                changes.clear()
            elif attr in (38, 48, 58):
                color = _sgr_color(operands)
                if color is not None:
                    changes[{38: "fg", 48: "bg", 58: "underline_color"}[attr]] = color
            elif attr == 59:
                changes["underline_color"] = "default"
            elif attr in (4, 21, 24):
                style = {4: 1, 21: 2, 24: 0}[attr]
                if attr == 4 and operands:
                    style = operands[0] if operands[0] <= 5 else 1
                changes.update(underscore=bool(style), underline_style=style)
            elif attr in graphics.FG_ANSI or attr in graphics.FG_AIXTERM:
                changes["fg"] = graphics.FG_ANSI.get(attr) or graphics.FG_AIXTERM[attr]
            elif attr in graphics.BG_ANSI or attr in graphics.BG_AIXTERM:
                # Use the matching foreground name: pyte misspells bright magenta for 105.
                changes["bg"] = graphics.FG_ANSI.get(attr - 10) or graphics.FG_AIXTERM[attr - 10]
            elif attr in graphics.TEXT:
                flag = graphics.TEXT[attr]
                changes[flag[1:]] = flag.startswith("+")
                if attr == 22:
                    changes["dim"] = False
            elif attr == 2:
                changes["dim"] = True
            elif attr in (8, 28):
                changes["conceal"] = attr == 8
            elif attr in (53, 55):
                changes["overline"] = attr == 53
        self.cursor.attrs = cast(Any, base)._replace(**changes)

    @override
    def set_mode(self, *modes: int, **kwargs: Any) -> None:
        private = kwargs.get("private")
        alternate = _ALTERNATE_SCREEN_MODES.intersection(modes) if private else set()
        if alternate and self._primary_state is None:
            self._primary_state = self._capture_state()
            self.buffer.clear()
            self.dirty.update(range(self.lines))
            # Position and pen follow the switch in both directions. Only
            # 1049 also saves or restores the cursor around the switch.
            self.savepoints = self._alternate_savepoints
            self.margins = None
        if private:
            if 2 in modes:
                self._designations = ["B"] * 4
                self.select_charset(self.charset)
                # DECANM is a one-time charset reset in xterm.js.
                modes = tuple(mode for mode in modes if mode != 2)
            self._private_modes.update(modes)
            if _BRACKETED_PASTE_MODE in modes:
                self.bracketed_paste_enabled = True
            if _FOCUS_REPORTING_MODE in modes:
                self.focus_requests += 1
            modes = self._without_reverse_screen(modes, enable=True)
        super().set_mode(*modes, **kwargs)

    def _without_reverse_screen(self, modes: tuple[int, ...], *, enable: bool) -> tuple[int, ...]:
        """Track DECSCNM as a flag; pyte would flip every cell's reverse attribute."""
        if _REVERSE_SCREEN_MODE not in modes:
            return modes
        if enable:
            self.mode.add(screen_modes.DECSCNM)
        else:
            self.mode.discard(screen_modes.DECSCNM)
        return tuple(mode for mode in modes if mode != _REVERSE_SCREEN_MODE)

    @override
    def reset_mode(self, *modes: int, **kwargs: Any) -> None:
        private = kwargs.get("private")
        alternate = _ALTERNATE_SCREEN_MODES.intersection(modes) if private else set()
        if private:
            self._private_modes.difference_update(modes)
            if _BRACKETED_PASTE_MODE in modes:
                self.bracketed_paste_enabled = False
            modes = self._without_reverse_screen(modes, enable=False)
        if alternate and self._primary_state is not None:
            # The modes are aliases, not nested switches. In xterm the
            # alternate buffer loses its cells but keeps its saved cursor.
            self._private_modes.difference_update(_ALTERNATE_SCREEN_MODES)
            self._alternate_savepoints = self.savepoints
            primary_state = self._primary_state
            self._primary_state = None
            cursor = self.cursor
            self._restore_state(primary_state)
            self.cursor = cursor
            self.alternate_exit_revision += 1
            super().reset_mode(*modes, **kwargs)
            self.cursor.hidden = screen_modes.DECTCEM not in self.mode
            return
        super().reset_mode(*modes, **kwargs)

    @override
    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        lines = lines or self.lines
        columns = columns or self.columns
        if self._primary_state is None:
            self._resize_buffer(lines, columns, keep_history=True)
            return
        alternate_state = self._capture_state()
        self._restore_state(self._primary_state)
        self._resize_buffer(lines, columns, keep_history=True)
        self._primary_state = self._capture_state()
        self._restore_state(alternate_state)
        self._resize_buffer(lines, columns, keep_history=False)

    def _resize_buffer(self, lines: int, columns: int, *, keep_history: bool) -> None:
        """Resize like xterm: fewer rows first drop blank rows below the cursor,
        then scroll top rows into history so the cursor row stays visible."""
        if lines == self.lines and columns == self.columns:
            return
        restored: list[Any] = []
        if lines < self.lines:
            dropped = max(0, self.cursor.y - (lines - 1))
            for y in range(dropped):
                if keep_history:
                    self._on_scroll(self.buffer[y])
            if dropped:
                rows = {y - dropped: self.buffer[y] for y in range(dropped, self.lines)}
                self.buffer.clear()
                self.buffer.update(rows)
                self.cursor.y -= dropped
                self._shift_saved_cursor(-dropped)
            for y in range(lines, self.lines):
                self.buffer.pop(y, None)
        elif lines > self.lines and keep_history and self.cursor.y == self.lines - 1:
            # Like xterm, grow above a cursor on the bottom row while older
            # lines remain; with rows below the cursor, grow below it instead.
            restored = self._restore_history(lines - self.lines)
            if restored:
                count = len(restored)
                rows = {y + count: line for y, line in self.buffer.items()}
                self.buffer.clear()
                self.buffer.update(rows)
                self.buffer.update(enumerate(restored))
                self.cursor.y += count
                self._shift_saved_cursor(count)
        old_columns = self.columns
        if keep_history and (
            columns != old_columns or any(max(row, default=-1) >= columns for row in restored)
        ):
            self.columns = columns
            self._reflow_primary(lines, columns)
        if columns < old_columns:
            for line in self.buffer.values():
                for x in range(columns, old_columns):
                    line.pop(x, None)
        elif columns > old_columns:
            # Continue the existing eight-column grid from its last stop.
            last = max((x for x in self.tabstops if x < columns), default=0)
            self.tabstops.update(range(last + 8, columns, 8))
        self.cursor.x = min(self.cursor.x, columns - 1)
        for saved in self.savepoints:
            saved.cursor.x = min(saved.cursor.x, columns - 1)
        self.dirty.update(range(lines))
        self.lines, self.columns = lines, columns
        self.margins = None

    def _reflow_primary(self, lines: int, columns: int) -> None:
        """Rewrap completed paragraphs. As in xterm, the program owns the cursor line."""
        start = self.cursor.y
        while start and getattr(self.buffer[start - 1], "wrapped", False):
            start -= 1
        if not start:
            return
        # Include the retained start of a paragraph that straddles the viewport.
        source = self._restore_history(None) + [self.buffer[y] for y in range(start)]
        rows: list[Any] = []
        positions: list[int] = []
        first = 0
        for index, line in enumerate(source):
            if getattr(line, "wrapped", False):
                continue
            paragraph = _rewrap_line(source[first : index + 1], columns)
            positions.extend([len(rows)] * (index + 1 - first))
            rows.extend(paragraph)
            first = index + 1
        cursor = len(rows) + self.cursor.y - start
        positions.extend(range(len(rows), len(rows) + lines - start))
        rows.extend(self.buffer[y] for y in range(start, lines))
        # Widening can make room for complete paragraphs from scrollback.
        # Restore whole ones so their former soft breaks can disappear too.
        while cursor < self.cursor.y:
            last = self._restore_history(1)
            if not last:
                break
            earlier = self._restore_history(None) + last
            paragraph = _rewrap_line(earlier, columns)
            positions = [0] * len(earlier) + [pos + len(paragraph) for pos in positions]
            cursor += len(paragraph)
            rows = paragraph + rows
        self._on_reflow(positions)
        # Take spare rows below the cursor first, then scroll the overflow.
        dropped = max(0, cursor + 1 - lines)
        for line in rows[:dropped]:
            self._on_scroll(line)
        # xterm shifts the saved cursor by the rows added or removed, unlike
        # an input marker which always refers to the start of its paragraph.
        self._shift_saved_cursor(cursor - self.cursor.y - dropped)
        self.cursor.y = cursor - dropped
        self.buffer.clear()
        self.buffer.update(enumerate(rows[dropped : dropped + lines]))

    def _capture_state(self) -> dict[str, Any]:
        return {
            field_name: copy.deepcopy(getattr(self, field_name))
            for field_name in _SCREEN_STATE_FIELDS
        }

    def _restore_state(self, state: Mapping[str, Any]) -> None:
        for field_name in _SCREEN_STATE_FIELDS:
            setattr(self, field_name, copy.deepcopy(state[field_name]))
        self.dirty.update(range(self.lines))
