"""Pure image sizing and masking, also used by the native Desktop."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Sequence

from PIL import Image, ImageDraw

from .target import WindowInfo

MAX_LONG_EDGE = 1568
MAX_AREA = 1_150_000
MASK_FILL = (128, 128, 128)
type Area = tuple[int, int, int, int]


def fit(width: int, height: int) -> tuple[int, int]:
    """Return *width* x *height* scaled down to the image limits, never up."""
    factor = min(1.0, MAX_LONG_EDGE / max(width, height), math.sqrt(MAX_AREA / (width * height)))
    if factor >= 1.0:
        return width, height
    return max(1, math.floor(width * factor)), max(1, math.floor(height * factor))


def mask(
    image: Image.Image,
    area: Area,
    windows: Sequence[WindowInfo],
    visible: Callable[[WindowInfo], bool],
) -> Image.Image:
    """Reveal only pixels whose topmost window is visible.

    *image* shows the physical *area* at any size. Pixels no window covers stay hidden.
    """
    shown = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(shown)
    for _, box, reveal in _window_rectangles(area, image.size, windows, visible):
        draw.rectangle(box, fill=255 if reveal else 0)
    if image.mode != "RGB":
        image = image.convert("RGB")
    covered = Image.new("RGB", image.size, MASK_FILL)
    covered.paste(image, mask=shown)
    return covered


def hidden_apps(
    size: tuple[int, int],
    area: Area,
    windows: Sequence[WindowInfo],
    visible: Callable[[WindowInfo], bool],
) -> list[str]:
    """Name the apps with hidden pixels at the image size, topmost first."""
    rectangles = list(_window_rectangles(area, size, windows, visible))
    if all(reveal for _, _, reveal in rectangles):
        return []
    owners = Image.new("I", size, 0)
    draw = ImageDraw.Draw(owners)
    for index, box, _ in rectangles:
        draw.rectangle(box, fill=index + 1)
    present = {value for _, value in owners.getcolors(len(windows) + 1) or []}
    names = (
        windows[index].app.name
        for index, _, reveal in reversed(rectangles)
        if not reveal and index + 1 in present
    )
    return list(dict.fromkeys(names))


def _window_rectangles(
    area: Area,
    size: tuple[int, int],
    windows: Sequence[WindowInfo],
    visible: Callable[[WindowInfo], bool],
) -> Iterator[tuple[int, Area, bool]]:
    """Yield inclusive rectangles bottom to top, rounding edges toward hiding."""
    left, top, right, bottom = area
    scale_x = size[0] / (right - left)
    scale_y = size[1] / (bottom - top)
    for index in range(len(windows) - 1, -1, -1):
        window = windows[index]
        x0, y0 = max(window.left, left), max(window.top, top)
        x1, y1 = min(window.right, right), min(window.bottom, bottom)
        if x1 <= x0 or y1 <= y0:
            continue
        reveal = visible(window)
        inward, outward = (math.ceil, math.floor) if reveal else (math.floor, math.ceil)
        box = (
            inward((x0 - left) * scale_x),
            inward((y0 - top) * scale_y),
            outward((x1 - left) * scale_x),
            outward((y1 - top) * scale_y),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            continue
        yield index, (box[0], box[1], box[2] - 1, box[3] - 1), reveal


def resized(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    if image.size == size:
        return image
    return image.resize(size, Image.Resampling.LANCZOS)
