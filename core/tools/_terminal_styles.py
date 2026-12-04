"""Compact cell styles for the Agent's screen, paged on whole viewport rows."""

from __future__ import annotations

from core.tools._terminal_colors import color_label
from core.tools._terminal_vt_types import VisualColors, VisualRun, VisualScreen
from core.tools.contracts import ToolContractError
from core.tools.tools import JsonObject


def _label(run: VisualRun, colors: VisualColors) -> str:
    parts: list[str] = []
    for name, color in (("fg", run.foreground), ("bg", run.background)):
        if color is not None:
            parts.append(f"{name}={color_label(color, colors)}")
    parts.extend(run.attributes)
    if "underline" in run.attributes:
        if run.underline_style:
            parts.append(f"underline-style={run.underline_style}")
        if run.underline_color is not None:
            parts.append(f"underline-color={color_label(run.underline_color, colors)}")
    return " ".join(parts)


def viewport_styles(screen: VisualScreen, first_row: int, terminal_id: str) -> JsonObject:
    if not 1 <= first_row <= screen.rows:
        raise ToolContractError(f"row must be between 1 and {screen.rows} for this viewport.")

    result: JsonObject = {}
    cells: dict[str, list[str]] = {}
    span_count = 0
    for row, runs in enumerate(screen.lines[first_row - 1 :], start=first_row):
        # Keep the coordinates of colored spaces as well as ink. One terminal row
        # fits even if all 240 cells have different colors.
        ranges: dict[str, list[str]] = {}
        row_spans = 0
        for run in runs:
            label = _label(run, screen.colors)
            if not label:
                continue
            last = run.column + run.width - 1
            columns = str(run.column) if run.width == 1 else f"{run.column}-{last}"
            ranges.setdefault(label, []).append(columns)
            row_spans += 1
        if row > first_row and span_count + row_spans > 240:
            result["next_request"] = {"action": "status", "terminal_id": terminal_id, "row": row}
            break
        for label, columns_in_row in ranges.items():
            cells.setdefault(label, []).append(f"r{row} c{','.join(columns_in_row)}")
        span_count += row_spans
    if cells:
        result["cells"] = cells
    if screen.colors.foreground or screen.colors.background:
        result["defaults"] = {
            key: value
            for key, value in (("fg", screen.colors.foreground), ("bg", screen.colors.background))
            if value is not None
        }
    if screen.reverse_screen:
        result["reverse_screen"] = True
    if screen.cursor:
        cursor: JsonObject = {}
        if screen.cursor_shape != "block":
            cursor["shape"] = screen.cursor_shape
        if screen.cursor_blink is not None:
            cursor["blink"] = screen.cursor_blink
        if screen.colors.cursor is not None:
            cursor["color"] = screen.colors.cursor
        if cursor:
            result["cursor"] = {"row": screen.cursor[0], "column": screen.cursor[1], **cursor}
    return result
