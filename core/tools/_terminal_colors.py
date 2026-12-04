"""Resolve terminal display colors from the same bundled theme xterm uses."""

from __future__ import annotations

import json
from functools import cache, lru_cache
from pathlib import Path

from ._terminal_vt_types import VisualColors

_ANSI_NAMES = ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")


@cache
def _theme() -> dict[str, str]:
    # First used on a visual worker. Source and signed releases contain the same asset.
    theme: dict[str, str] = json.loads(
        Path(__file__).with_name("terminal_colors.json").read_bytes()
    )
    return theme


@cache
def _palette() -> tuple[str, ...]:
    theme = _theme()
    return tuple(
        [theme[key] for key in _ANSI_NAMES]
        + [theme[f"bright{key.title()}"] for key in _ANSI_NAMES]
        + [
            f"#{r:02x}{g:02x}{b:02x}"
            for r in (0, 95, 135, 175, 215, 255)
            for g in (0, 95, 135, 175, 215, 255)
            for b in (0, 95, 135, 175, 215, 255)
        ]
        + [f"#{n:02x}{n:02x}{n:02x}" for n in range(8, 239, 10)]
    )


@lru_cache(maxsize=16)
def _palette_overrides(palette: tuple[tuple[int, str], ...]) -> dict[int, str]:
    return dict(palette)


def color_label(color: int | str, colors: VisualColors) -> str:
    """Keep the program's color choice and the RGB shown by the WebUI together."""
    if isinstance(color, str):
        return color
    if override := _palette_overrides(colors.palette).get(color):
        return f"{override}[ANSI {color}]"
    rgb = _palette()[color]
    if color < 16:
        name = _ANSI_NAMES[color % 8]
        return f"{'bright-' if color >= 8 else ''}{name}[{rgb}]"
    return f"{rgb}[ANSI {color}]"
