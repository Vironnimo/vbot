"""Screenshot preparation shared by the native Desktop, Computer Use and Chat."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image


@dataclass(frozen=True)
class ScreenshotRules:
    """Fit an original capture once, before publishing its coordinate space."""

    max_dimension: int = 1568
    max_area: int = 1_150_000

    def fits(self, size: tuple[int, int]) -> bool:
        return max(size) <= self.max_dimension and size[0] * size[1] <= self.max_area

    def fit(self, size: tuple[int, int]) -> tuple[int, int]:
        """Round both axes down so neither bound is exceeded."""
        width, height = size
        factor = min(self.max_dimension / max(size), math.sqrt(self.max_area / (width * height)))
        if factor >= 1.0:
            return size
        return max(1, math.floor(width * factor)), max(1, math.floor(height * factor))

    def prepare(self, image: Image.Image) -> Image.Image:
        """Fit visible pixels. The caller must mask private areas before resampling."""
        size = self.fit(image.size)
        if size == image.size:
            return image
        from PIL import Image

        return image.resize(size, Image.Resampling.LANCZOS)

    @staticmethod
    def png(image: Image.Image) -> bytes:
        """Lossless native encoding. Never resize an original receipt or a published Frame."""
        stream = io.BytesIO()
        image.save(stream, format="PNG", compress_level=4)
        return stream.getvalue()


COMPUTER_USE = ScreenshotRules()
