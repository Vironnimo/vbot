"""Pillow encoders, byte limits and pixel preparation for resizing and conversion."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any, override

if TYPE_CHECKING:
    from PIL import Image

_FORMATS = {"image/png": "PNG", "image/webp": "WEBP", "image/jpeg": "JPEG"}
# Encoder bounds. A supported native image need not be re-encoded.
_ENCODER_MAX_EDGE = {"image/webp": 16_383, "image/jpeg": 65_500}


class _EncodingTooLargeError(Exception):
    def __init__(self, size: int) -> None:
        self.size = size


class _OutputBuffer(io.BytesIO):
    """Bound retained bytes while counting sequential PNG/WebP/JPEG output."""

    def __init__(self, max_bytes: int | None) -> None:
        super().__init__()
        self.max_bytes = max_bytes
        self.encoded_size = 0

    @override
    def write(self, data: Any) -> int:
        self.encoded_size += len(data)
        if self.max_bytes is not None and self.encoded_size > self.max_bytes:
            return len(data)
        return super().write(data)


def _resampling_source(image: Image.Image) -> Image.Image:
    """Expand images whose palette or color key cannot be filtered as stored."""
    if image.mode == "I;16" and isinstance(image.info.get("transparency"), int):
        return _reduce_grayscale_depth(image)
    if image.mode == "P":
        return image.convert("RGBA" if image.has_transparency_data else "RGB")
    if image.mode in {"1", "L"}:
        if image.has_transparency_data:
            return image.convert("LA")
        if image.mode == "1":
            return image.convert("L")
    if image.mode == "RGB" and image.has_transparency_data:
        return image.convert("RGBA")
    return image


def _encode(
    image: Image.Image,
    media_type: str,
    quality: int | None,
    profile: bytes | None,
    max_bytes: int | None,
    *,
    fast_webp: bool = False,
) -> bytes:
    options: dict[str, Any] = {}
    if profile:
        options["icc_profile"] = profile
    if image.mode == "I;16" and media_type != "image/png":
        image = _reduce_grayscale_depth(image)
    if media_type == "image/jpeg":
        from PIL import Image

        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
        options.update(quality=quality, subsampling=0, optimize=True)
    elif image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA", "I;16"}:
        image = image.convert("RGB")
    if media_type == "image/webp":
        # Pillow's WebP writer leaves RGB mode as-is, so expand its color key explicitly.
        if image.mode == "RGB" and image.has_transparency_data:
            image = image.convert("RGBA")
        options.update(lossless=quality is None, exact=True)
        if quality is not None:
            options.update(quality=quality)
        if fast_webp:
            options.update(method=1, quality=40)

    def save() -> bytes:
        with _OutputBuffer(max_bytes) as output:
            image.save(output, format=_FORMATS[media_type], **options)
            if max_bytes is not None and output.encoded_size > max_bytes:
                raise _EncodingTooLargeError(output.encoded_size)
            return output.getvalue()

    try:
        return save()
    except OSError:
        # For high-entropy 4:4:4 JPEGs, Pillow can underestimate the single
        # buffer needed for optimized coding. Stream at the same quality.
        if not options.pop("optimize", False):
            raise
        return save()


def _reduce_grayscale_depth(image: Image.Image) -> Image.Image:
    """Scale unsigned samples to 8 bits for formats that cannot encode them."""
    samples = image.convert("I")
    gray = samples.point(lambda value: (value + 128) / 257).convert("L")
    transparent = image.info.get("transparency")
    if isinstance(transparent, int):
        # Build alpha from the original samples so quantization cannot make
        # opaque neighbors of the transparent value disappear too.
        from PIL import ImageMath

        alpha = ImageMath.lambda_eval(
            lambda values: (values["samples"] != transparent) * 255, samples=samples
        ).convert("L")
        gray.putalpha(alpha)
    return gray
