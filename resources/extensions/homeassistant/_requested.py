"""Compare requested service values with the attributes an entity reports.

Home Assistant can answer an accepted service call with the values from before
it, because many integrations read a device back only at their next poll. The
comparison names the requested fields an entity does not report yet. It covers
only fields whose attribute carries the same meaning and leaves room for the
rounding devices apply; everything else counts as not comparable, never as a
difference.
"""

from __future__ import annotations

import colorsys
import math
from collections.abc import Callable
from typing import Any

from PIL import ImageColor

_BRIGHTNESS_TOLERANCE = 5
_HUE_TOLERANCE = 12
_SATURATION_TOLERANCE = 12
_XY_TOLERANCE = 0.03
_KELVIN_TOLERANCE = 0.05
_NUMBER_TOLERANCE = 0.02
_NO_EFFECT = frozenset({"", "none", "off", "effect_off"})


def unreported_fields(entry: dict[str, Any], data: dict[str, Any]) -> list[str]:
    """Return the requested fields for which *entry* reports a different value."""
    attributes = entry.get("attributes")
    if not isinstance(attributes, dict):
        return []
    return [
        field
        for field, wanted in data.items()
        if isinstance(field, str) and _differs(field, wanted, attributes)
    ]


def _differs(field: str, wanted: Any, attributes: dict[str, Any]) -> bool:
    if field == "effect":
        return field in attributes and _effect(wanted) != _effect(attributes[field])
    if field == "color_temp_kelvin":
        # A light in a color mode reports null here until it switched to white.
        return field in attributes and not _close(
            wanted, attributes[field], relative=_KELVIN_TOLERANCE, absent=False
        )
    if field == "brightness_pct":
        scaled = wanted * 255 / 100 if _is_number(wanted) else wanted
        return not _close(scaled, attributes.get("brightness"), absolute=_BRIGHTNESS_TOLERANCE)
    if field == "brightness":
        return not _close(wanted, attributes.get(field), absolute=_BRIGHTNESS_TOLERANCE)
    if field in ("rgb_color", "color_name"):
        return _colors_differ(wanted, attributes.get("rgb_color"), _hue_saturation_of_rgb)
    if field == "hs_color":
        return _colors_differ(wanted, attributes.get(field), _hue_saturation)
    if field == "xy_color":
        pair, reported = _numbers(wanted, 2), _numbers(attributes.get(field), 2)
        return (
            pair is not None
            and reported is not None
            and any(abs(a - b) > _XY_TOLERANCE for a, b in zip(pair, reported, strict=True))
        )
    if field == "source" or field.endswith("_mode"):
        reported_text = attributes.get(field)
        return (
            isinstance(wanted, str)
            and isinstance(reported_text, str)
            and wanted.strip().casefold() != reported_text.strip().casefold()
        )
    return not _close(wanted, attributes.get(field), relative=_NUMBER_TOLERANCE)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _close(
    wanted: Any,
    reported: Any,
    *,
    relative: float = 0.0,
    absolute: float = 0.0,
    absent: bool = True,
) -> bool:
    """Return whether two numbers agree; *absent* is the answer for a null reported value."""
    if not _is_number(wanted):
        return True
    if reported is None:
        return absent
    if not _is_number(reported):
        return True
    return math.isclose(wanted, reported, rel_tol=relative, abs_tol=absolute)


def _effect(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return "" if text in _NO_EFFECT else text


def _numbers(value: Any, length: int) -> list[float] | None:
    if not isinstance(value, list | tuple) or len(value) != length:
        return None
    return [float(item) for item in value] if all(_is_number(item) for item in value) else None


def _hue_saturation(value: Any) -> tuple[float, float] | None:
    pair = _numbers(value, 2)
    return None if pair is None else (pair[0], pair[1])


def _hue_saturation_of_rgb(value: Any) -> tuple[float, float] | None:
    if isinstance(value, str):
        # Home Assistant takes CSS color names, with or without spaces.
        try:
            value = ImageColor.getrgb(value.replace(" ", ""))[:3]
        except ValueError:
            return None
    channels = _numbers(value, 3)
    if channels is None or any(not 0 <= channel <= 255 for channel in channels):
        return None
    hue, saturation, _ = colorsys.rgb_to_hsv(*(channel / 255 for channel in channels))
    return hue * 360, saturation * 100


def _colors_differ(
    wanted: Any, reported: Any, convert: Callable[[Any], tuple[float, float] | None]
) -> bool:
    """Compare hue and saturation: lights report a color without its brightness."""
    first, second = convert(wanted), convert(reported)
    if first is None or second is None:
        return False
    if abs(first[1] - second[1]) > _SATURATION_TOLERANCE:
        return True
    if min(first[1], second[1]) <= _SATURATION_TOLERANCE:
        return False
    distance = abs(first[0] - second[0]) % 360
    return min(distance, 360 - distance) > _HUE_TOLERANCE
