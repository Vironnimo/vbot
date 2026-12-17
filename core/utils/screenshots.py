"""Published pixel geometry shared by Computer Use and Quick Chat."""

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenshotResolution:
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


SCREENSHOT_RESOLUTION = ScreenshotResolution()
