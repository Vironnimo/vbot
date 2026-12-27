"""Terminal cell rendering and ANSI attribute serialization."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from ._terminal_vt_types import _ANSI_COLOR_CODES, _ANSI_PALETTE, TERMINAL_TITLE_MAX_CHARS


def _sgr_parameters(groups: list[list[int]]) -> Iterator[tuple[int, list[int]]]:
    """Yield each SGR with its operands. Extended colors accept colons or semicolons."""
    rest = iter(groups)
    for code, *operands in rest:
        if code in (38, 48, 58) and not operands:
            mode = next(rest, [0])[0]
            count = 1 if mode == 5 else 3 if mode == 2 else 0
            operands = [mode]
            for _ in range(count):
                group = next(rest, None)
                if group is None:
                    break
                operands.append(group[0])
        yield code, operands


def _sgr_color(operands: list[int]) -> str | None:
    if operands[0] == 5 and len(operands) >= 2:
        index = operands[1] & 255
        return _ANSI_PALETTE[index] if index < 16 else f"index:{index}"
    if operands[0] == 2 and len(operands) >= 4:
        # Colon form can include a colorspace slot before the three RGB components.
        return bytes(v & 255 for v in operands[-3:]).hex()
    return None


def _is_wide(data: str) -> bool:
    """Whether a cell's character takes two cells."""
    from wcwidth import wcwidth

    return bool(data) and not data.isascii() and wcwidth(data[0]) == 2


def _visible_cells(
    line: Any, columns: int, *, conceal: bool, strip: bool = False
) -> list[tuple[int, Any, str]]:
    """Each cell of a row a viewer sees, with its column and the text it shows.

    pyte keeps a wide character's second cell as an empty one, skipped here.
    Like a real terminal, a wide character a narrow one half overwrote is
    gone: both of its cells show a space instead of pyte's broken pair.
    With *conceal*, concealed cells (SGR 8) show blanks, as on a screen.
    With *strip*, omit trailing unstyled blanks while preserving painted spaces.
    """
    from wcwidth import wcwidth

    if strip:
        columns = min(columns, max(line.keys(), default=-1) + 1)
    cells: list[tuple[int, Any, str]] = []
    wide = False
    for column in range(columns):
        cell = line[column]
        data = cell.data
        if wide:
            wide = False
            if not data:
                continue
            previous_column, previous, _text = cells[-1]
            cells[-1] = (previous_column, previous, " ")
        if not data:
            cells.append((column, cell, " "))
            continue
        wide = not data.isascii() and wcwidth(data[0]) == 2
        if wide and column == columns - 1:
            # Resizing can cut the second cell of a wide glyph off the right edge.
            data = " "
        elif conceal and getattr(cell, "conceal", False):
            data = "  " if wide else " "
        cells.append((column, cell, data))
    if strip:
        while cells and cells[-1][2] == " " and not cells[-1][1].has_visible_style():
            cells.pop()
    return cells


def _render_buffer_line(line: Any, columns: int, *, strip: bool = True) -> str:
    if strip:
        # Cells never written are blank and would be stripped anyway.
        columns = min(columns, max(line.keys(), default=-1) + 1)
    text = "".join(text for _column, _cell, text in _visible_cells(line, columns, conceal=True))
    return text.rstrip() if strip else text


def _rewrap_line(rows: list[Any], columns: int) -> list[Any]:
    """Lay one completed logical line out again, retaining cell attributes."""
    if len(rows) == 1 and max(rows[0], default=-1) < columns:
        return rows
    line = type(rows[0])(rows[0].default)
    result = [line]
    for row in rows:
        extent = max(row, default=-1) + 1
        for _x, cell, text in _visible_cells(row, extent, conceal=False):
            if cell.wrap_padding:
                continue
            wide = _is_wide(text)
            if len(line) == columns or (wide and len(line) == columns - 1):
                if len(line) < columns:
                    line[len(line)] = cell._replace(data=" ", wrap_padding=True)
                line.wrapped = True
                line = type(row)(row.default)
                result.append(line)
            line[len(line)] = cell if cell.data == text else cell._replace(data=text)
            if wide:
                line[len(line)] = cell._replace(data="")
    return result


def _ansi_row(line: Any, columns: int, palette: dict[int, str], *, strip: bool = True) -> str:
    """Render visible glyphs and styled spaces. Every row starts and ends in default SGR."""
    cells = _visible_cells(line, columns, conceal=True, strip=strip)
    parts: list[str] = []
    previous: dict[int, str] = {}
    previous_style: tuple[Any, ...] | None = None
    for _column, cell, text in cells:
        if not previous and not cell.has_visible_style():
            parts.append(text)
            previous_style = None
            continue
        style = _cell_style(cell)
        if style != previous_style:
            current = _rendition(cell, palette)
            if current != previous:
                parts.append(_transition(previous, current))
            previous, previous_style = current, style
        parts.append(text)
    if previous:
        parts.append("\x1b[m")
    return "".join(parts)


def _normalize_terminal_title(value: object) -> str:
    printable = "".join(
        character if character.isprintable() else " " for character in str(value or "")
    )
    return " ".join(printable.split())[:TERMINAL_TITLE_MAX_CHARS]


def _cell_style(cell: Any) -> tuple[Any, ...]:
    return (
        cell.fg,
        cell.bg,
        cell.bold,
        cell.italics,
        cell.underscore,
        cell.strikethrough,
        cell.reverse,
        cell.blink,
        getattr(cell, "dim", False),
        getattr(cell, "conceal", False),
        cell.underline_style,
        cell.underline_color,
        cell.overline,
    )


def _visual_color(value: str) -> int | str | None:
    if value == "default":
        return None
    if value.startswith("index:"):
        return int(value[6:])
    named = _ANSI_COLOR_CODES.get(value)
    if named is not None:
        return named - 30 if named < 90 else named - 90 + 8
    return "#" + value


def _rgb_parameter(color: str, plane: int) -> str:
    red, green, blue = bytes.fromhex(color[1:])
    return f"{plane};2;{red};{green};{blue}"


def _indexed_parameter(color: int, plane: int) -> str:
    if color < 16 and plane != 58:
        return str((30 if color < 8 else 90) + (10 if plane == 48 else 0) + color % 8)
    return f"{plane};5;{color}"


def _color_parameter(value: str, plane: int, palette: dict[int, str] | None) -> str | None:
    color = _visual_color(value)
    if color is None:
        return None
    if isinstance(color, int) and palette and color in palette:
        color = palette[color]
    if isinstance(color, str):
        return _rgb_parameter(color, plane)
    return _indexed_parameter(color, plane)


# Stored rows contain only the SGR emitted by _ansi_row. Extended color parameters
# are one attribute: their RGB components can themselves be numbers such as 31.
_ROW_SGR = re.compile(r"\x1b\[([0-9:;]*)m")
_SGR_ATTRIBUTE = re.compile(r"(?:38|48|58);(?:2(?:;\d+){3}|5;\d+)|\d+(?::\d+)*")


def _without_sgr(row: str) -> str:
    return _ROW_SGR.sub("", row)


def _palette_replacements(palette: dict[int, str]) -> dict[str, str]:
    return {
        _indexed_parameter(index, plane): _rgb_parameter(color, plane)
        for index, color in palette.items()
        for plane in (38, 48, 58)
    }


def _recolor_row(row: str, replacements: dict[str, str]) -> str:
    if not replacements or "\x1b" not in row:
        return row

    def recolor(sgr: re.Match[str]) -> str:
        attributes = _SGR_ATTRIBUTE.sub(lambda item: replacements.get(item[0], item[0]), sgr[1])
        return f"\x1b[{attributes}m"

    return _ROW_SGR.sub(recolor, row)


def _rendition(cell: Any, palette: dict[int, str] | None = None) -> dict[int, str]:
    """Map each attribute's reset code to its active SGR parameters."""
    style: dict[int, str] = {}
    for reset, plane, color in ((39, 38, cell.fg), (49, 48, cell.bg)):
        if code := _color_parameter(color, plane, palette):
            style[reset] = code
    # A viewer must also restore an inactive underline color for future output.
    if (cell.underscore or palette is None) and (
        code := _color_parameter(cell.underline_color, 58, palette)
    ):
        style[59] = code
    if cell.bold:
        style[22] = "1;2" if cell.dim else "1"
    elif cell.dim:
        style[22] = "2"
    if cell.italics:
        style[23] = "3"
    if cell.underscore:
        style[24] = "4" if cell.underline_style <= 1 else f"4:{cell.underline_style}"
    if cell.blink:
        style[25] = "5"
    if cell.reverse:
        style[27] = "7"
    if cell.conceal:
        style[28] = "8"
    if cell.strikethrough:
        style[29] = "9"
    if cell.overline:
        style[55] = "53"
    return style


def _transition(previous: dict[int, str], current: dict[int, str]) -> str:
    if not current:
        return "\x1b[m"
    codes = ";".join(current.values())
    if previous:
        # Color changes replace their old value directly. Bold and faint share
        # a reset, so removing one of them must also reapply the other.
        changes = [str(off) for off in previous if off not in current]
        for off, on in current.items():
            old = previous.get(off)
            if old != on:
                if off == 22 and old and not set(old.split(";")) <= set(on.split(";")):
                    changes.append("22")
                changes.append(on)
        codes = min((";".join(changes), "0;" + codes), key=len)
    return f"\x1b[{codes}m"


def _style_sequence(cell: Any) -> str:
    """Recreate a complete rendition on an arbitrary prior WebUI pen."""
    style = _rendition(cell)
    return f"\x1b[0;{';'.join(style.values())}m" if style else "\x1b[m"
