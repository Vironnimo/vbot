"""Bounded image validation and preparation, independent of Providers and Sessions.

Callers supply accepted MIME types and known byte or dimension ceilings. Original
files are never rewritten; results explain changed copies and any loss of detail.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import struct
import threading
import warnings
from collections import OrderedDict
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any, Literal, Self, cast, override

from core.attachments._png import can_encode_exact_palette, can_encode_webp, recompress_png
from core.attachments.attachments import AttachmentError, sniff_media_type
from core.utils.screenshots import COMPUTER_USE, ScreenshotRules
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from PIL import Image, ImageFile

_WORKERS = BoundedWorkerPool(name="image-conversion", max_workers=1)
_CACHE_BYTES = 32 * 1024 * 1024
_VALIDATION_CACHE_SIZE = 256
_INLINE_CACHE_SIZE = 512
_HEADER_BYTES = 256 * 1024
_PIXEL_LIMIT = 32_000_000
_CHAT_MAX_DIMENSION = 2048
_CHAT_MAX_BYTES = 2 * 1024 * 1024
_READ_WEBP_THRESHOLD = 1024 * 1024
_PHOTO_TYPES = {"image/jpeg", "image/heic", "image/heif", "image/avif", "image/webp"}
_MIN_INLINE_PNG_BYTES = 4 * 1024
_REPACK_PNG_MAX_BYTES = 2 * 1024 * 1024
_REPACK_PNG_MAX_PIXELS = 4_000_000
_REPACK_PNG_MIN_SAVINGS = 1024
_FORMATS = {"image/png": "PNG", "image/webp": "WEBP", "image/jpeg": "JPEG"}
# Encoder bounds. A supported native image need not be re-encoded.
_ENCODER_MAX_EDGE = {"image/webp": 16_383, "image/jpeg": 65_500}
_SOURCE_FORMATS = {
    **_FORMATS,
    "image/gif": "GIF",
    "image/bmp": "BMP",
    "image/tiff": "TIFF",
    "image/avif": "AVIF",
    "image/heic": "HEIF",
    "image/heif": "HEIF",
}
# PNG accepts Pillow's I;16 mode. Other unsigned 16-bit modes differ in byte order.
_UINT16_RAW_MODES = {"I;16B": "I;16B", "I;16L": "I;16", "I;16N": "I;16N"}
_DECODE_ERRORS = (OSError, ValueError, SyntaxError, EOFError, struct.error)


@cache
def _register_heif() -> None:
    from pillow_heif import register_heif_opener

    # Never silently substitute an embedded thumbnail for the main image.
    register_heif_opener(thumbnails=False)


def open_raster(data: bytes) -> ImageFile.ImageFile:
    """Open image bytes or a header, loading HEIF support for its container only."""
    from PIL import Image

    if data[4:8] == b"ftyp" and sniff_media_type(data, "") in {"image/heic", "image/heif"}:
        _register_heif()
    image = Image.open(io.BytesIO(data))
    if image.format == "PNG" and image.mode == "L" and data[24] in (2, 4):
        # Pillow expands packed grayscale pixels to 8 bits but leaves the
        # transparent sample in the original IHDR bit depth.
        key = image.info.get("transparency")
        maximum = (1 << data[24]) - 1
        if isinstance(key, int) and 0 < key <= maximum:
            image.info["transparency"] = key * 255 // maximum
    return image


def raster_dimensions(data: bytes, *, reject_large_header: bool = False) -> tuple[int, int] | None:
    """Inspect an image header when its decoder is available, without loading pixels."""
    try:
        from PIL import Image
    except ImportError, OSError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter(
                "error" if reject_large_header else "ignore", Image.DecompressionBombWarning
            )
            with open_raster(data) as image:
                if image.width > 0 and image.height > 0:
                    return image.size
    except (
        ImportError,
        *_DECODE_ERRORS,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ):
        pass
    return None


class ImageConversionError(AttachmentError):
    """A classified preparation failure with actionable recovery."""

    def __init__(
        self,
        reason: str = "conversion_failed",
        *,
        max_bytes: int | None = None,
        pixels: int | None = None,
    ) -> None:
        self.reason = reason
        self.max_bytes = max_bytes
        self.pixels = pixels
        self.max_pixels = _PIXEL_LIMIT
        messages = {
            "decoder_unavailable": (
                "The server could not load the library needed to process this image."
            ),
            "invalid_image": (
                "The image data is damaged or unreadable. Obtain a fresh copy or open and "
                "export the original in an image editor before trying again."
            ),
            "image_too_large": (
                f"The image exceeds the decoding limit of {_PIXEL_LIMIT:,} pixels "
                "across its frames or pages. Export a smaller image or crop the relevant "
                "area before trying again; changing the file format alone will not help."
            ),
            "multiple_frames": (
                "The image contains multiple frames or pages and needs conversion or "
                "size reduction. Export the relevant frames or pages as separate PNG or "
                "JPEG files; no frame or page has been discarded automatically."
            ),
            "unsupported_target": (
                "This destination cannot receive the image in an available output format. "
                "Use a destination that accepts PNG, WebP, or JPEG images."
            ),
            "output_too_large": (
                f"The image could not be prepared within the {max_bytes} byte limit. "
                "Export a smaller image or crop the relevant area before trying again."
            ),
            "conversion_failed": (
                "The image could not be encoded in a supported format. Open the original "
                "in an image editor and export a standard PNG or JPEG copy."
            ),
        }
        super().__init__(messages[reason])


@dataclass(frozen=True)
class PreparedImage:
    """Encoded pixels and facts needed to explain a changed copy."""

    data: bytes
    media_type: str
    original_size: tuple[int, int]
    size: tuple[int, int]
    reencoded: bool = False
    lossy_compression: bool = False
    grayscale_depth_reduced: bool = False

    @property
    def lossy(self) -> bool:
        return self.lossy_compression or self.grayscale_depth_reduced

    @property
    def note(self) -> str | None:
        if not self.reencoded:
            return None
        details = [f"a converted copy was prepared as {self.media_type}"]
        if self.size != self.original_size:
            details.append(
                f"resized from {self.original_size[0]}x{self.original_size[1]} "
                f"to {self.size[0]}x{self.size[1]} pixels to fit the destination limits"
            )
        if self.grayscale_depth_reduced:
            details.append("16-bit grayscale was reduced to 8 bits")
        if self.lossy_compression:
            details.append("lossy compression was used, so fine details may be reduced")
        details.append("the original file is unchanged")
        return "; ".join(details)


@dataclass(frozen=True)
class ImageResolution:
    """Usable long edge and patch grid for a destination's image encoder."""

    max_dimension: int
    patch_size: int
    max_patches: int

    def __post_init__(self) -> None:
        if min(self.max_dimension, self.patch_size, self.max_patches) <= 0:
            raise ValueError("image resolution limits must be positive")

    def fits(self, size: tuple[int, int]) -> bool:
        edge = self.patch_size
        columns, rows = ((length + edge - 1) // edge for length in size)
        return max(size) <= self.max_dimension and columns * rows <= self.max_patches

    def fit(self, size: tuple[int, int]) -> tuple[int, int]:
        """Largest proportional copy accounting for partial patches on both axes."""
        if self.fits(size):
            return size
        long, short = max(size), min(size)

        def scaled(length: int) -> tuple[int, int]:
            other = max(1, round(length * short / long))
            return (length, other) if size[0] == long else (other, length)

        low, high = 1, min(self.max_dimension, long)
        while low < high:
            middle = (low + high + 1) // 2
            if self.fits(scaled(middle)):
                low = middle
            else:
                high = middle - 1
        return scaled(low)


@dataclass(frozen=True)
class ImageTarget:
    """The accepted formats and limits of one image destination."""

    supported_types: frozenset[str]
    max_output_bytes: int | None = None
    max_dimension: int | None = None
    _policy: Literal["standard", "chat", "exact"] = "standard"
    resolution: ImageResolution | ScreenshotRules | None = None

    @classmethod
    def for_screenshot(
        cls, media_types: frozenset[str], *, max_output_bytes: int | None = None
    ) -> ImageTarget:
        """Fit an original capture once, before Computer Use assigns coordinates."""
        return cls(media_types, max_output_bytes, _policy="exact", resolution=COMPUTER_USE)

    @classmethod
    def for_chat(
        cls,
        media_types: frozenset[str],
        *,
        max_output_bytes: int | None = None,
        preserve_pixels: bool = False,
        resolution: ImageResolution | None = None,
    ) -> ImageTarget:
        """Limit ordinary copies and keep fixed-coordinate screenshots pixel-exact."""
        if preserve_pixels:
            return cls(media_types, max_output_bytes, _policy="exact")
        limit = _CHAT_MAX_BYTES
        if max_output_bytes is not None:
            limit = min(limit, max_output_bytes)
        dimension = resolution.max_dimension if resolution else _CHAT_MAX_DIMENSION
        return cls(media_types, limit, dimension, _policy="chat", resolution=resolution)

    def __post_init__(self) -> None:
        if self.max_output_bytes is not None and self.max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")
        if self.max_dimension is not None and self.max_dimension <= 0:
            raise ValueError("max_dimension must be positive")

    def accepts(self, media_type: str, size_bytes: int, size: tuple[int, int]) -> bool:
        """Whether the validated native image already fits this destination."""
        return (
            media_type in self.supported_types
            and (self.max_output_bytes is None or size_bytes <= self.max_output_bytes)
            and self._fits_dimensions(size)
        )

    def fits_inline_dimensions(self, encoded: str) -> bool:
        """Check already validated in-flight images when a route changes."""
        size = _inline_dimensions(encoded)
        return size is None or self._fits_dimensions(size)

    def _fits_dimensions(self, size: tuple[int, int]) -> bool:
        return (self.max_dimension is None or max(size) <= self.max_dimension) and (
            self.resolution is None or self.resolution.fits(size)
        )

    @property
    def output_types(self) -> tuple[str, ...]:
        """Formats the converter can produce for this destination."""
        return tuple(
            kind
            for kind in _FORMATS
            if kind in self.supported_types
            and not (self._policy == "exact" and kind == "image/jpeg")
        )

    def _encodings(self, source: str, image: Image.Image) -> list[tuple[str, int | None]]:
        """In order of preference. A missing quality selects lossless compression."""
        from PIL import features

        formats = self.output_types
        if "image/webp" in formats and not features.check_module("webp"):
            formats = tuple(kind for kind in formats if kind != "image/webp")
            if not formats:
                raise ImageConversionError("decoder_unavailable")
        lossless: list[tuple[str, int | None]] = [
            (kind, None) for kind in formats if kind != "image/jpeg"
        ]
        if self._policy == "exact":
            if image.mode == "I;16":
                if "image/png" not in formats:
                    raise ImageConversionError("unsupported_target")
                return [("image/png", None)]
            return lossless
        if self._policy == "standard":
            if "image/jpeg" in formats:
                qualities = (95, 85, 75) if self.max_output_bytes else (95,)
                lossless.extend(("image/jpeg", quality) for quality in qualities)
            return lossless

        # A JPEG or WebP can contain a diagram. Sample actual colors without
        # interpolation so flat backgrounds and small palettes survive the probe.
        graphic = _looks_like_graphic(image)
        encodings = []
        if (
            graphic
            or source not in _PHOTO_TYPES
            or (source == "image/webp" and source not in formats)
            or not {"image/webp", "image/jpeg"}.intersection(formats)
        ):
            encodings.extend(lossless)
        if graphic and "image/jpeg" in formats and not image.has_transparency_data:
            # 4:4:4 keeps fine colored text sharper than lossy WebP's 4:2:0.
            encodings.append(("image/jpeg", 95))
        if "image/webp" in formats:
            webp_qualities = (90, 85, 75) if graphic else (85, 75)
            encodings.extend(("image/webp", quality) for quality in webp_qualities)
        if "image/jpeg" in formats and (
            "image/webp" not in formats or max(image.size) > _ENCODER_MAX_EDGE["image/webp"]
        ):
            encodings.extend([("image/jpeg", 90), ("image/jpeg", 80)])
        return encodings

    def cache_key(self, digest: bytes, media_type: str) -> tuple[Any, ...]:
        """Converted copies with the same destination policy share one cache entry."""
        return (
            digest,
            media_type,
            self.output_types,
            self.max_output_bytes,
            self.max_dimension,
            self._policy,
            (self.resolution.max_dimension, self.resolution.patch_size, self.resolution.max_patches)
            if isinstance(self.resolution, ImageResolution)
            else self.resolution,
        )


def _looks_like_graphic(image: Image.Image) -> bool:
    from PIL import Image

    if image.has_transparency_data or image.mode in {"1", "P", "I;16"}:
        return True
    size = min(96, image.width), min(96, image.height)
    sample = image.resize(size, Image.Resampling.NEAREST)
    return sample.getcolors(256) is not None


@dataclass
class _ImageInfo:
    size: tuple[int, int]
    frame_sizes: frozenset[tuple[int, int]]
    frames: int
    pixels: int
    png_incompressible: bool = False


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


class OriginalImageData(str):
    """Base64 with a request-local link to the original, even after conversion."""

    original_digest: bytes | None

    def __new__(cls, data: str, original_digest: bytes | None = None) -> Self:
        tagged = super().__new__(cls, data)
        tagged.original_digest = original_digest
        return tagged


class ReadImageData(OriginalImageData):
    """A large file read. Keep its prepared bytes intact for retries and replay."""

    payload_digest: str

    @classmethod
    def tag(cls, data: str, payload_digest: str) -> str:
        if (
            isinstance(data, PixelExactImageData)
            or len(data) < 4 * ((_READ_WEBP_THRESHOLD + 2) // 3)
            or not data.startswith(("iVBORw0KGgo", "UklGR"))
        ):
            return data
        if isinstance(data, cls) and data.payload_digest == payload_digest:
            return data
        tagged = cls(data, data.original_digest if isinstance(data, OriginalImageData) else None)
        tagged.payload_digest = payload_digest
        return tagged


class PixelExactImageData(OriginalImageData):
    """Base64 or data URL whose pixels must survive fallback and wire repairs.

    A string tag crosses in-memory block copies without adding a Provider field.
    Stored references carry the policy separately from these request-only bytes.
    """

    def __new__(
        cls,
        data: str,
        max_output_bytes: int | None = None,
        original_digest: bytes | None = None,
        screenshot_target: str | None = None,
        screenshot_id: str | None = None,
    ) -> Self:
        tagged = super().__new__(cls, data, original_digest)
        tagged.max_output_bytes = max_output_bytes
        tagged.screenshot_target = screenshot_target
        tagged.screenshot_id = screenshot_id
        return tagged

    max_output_bytes: int | None
    screenshot_target: str | None
    screenshot_id: str | None


def image_payload_digest(media_type: str, data: str) -> str:
    """Identify the same prepared pixels before and after wrapping in a data URL."""
    hasher = hashlib.sha256(media_type.encode())
    hasher.update(data.encode())
    return hasher.hexdigest()


def encode_image_data(
    data: bytes,
    preserve_pixels: bool,
    max_output_bytes: int | None = None,
    original_digest: bytes | None = None,
    screenshot_target: str | None = None,
    screenshot_id: str | None = None,
) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    if preserve_pixels:
        return PixelExactImageData(
            encoded, max_output_bytes, original_digest, screenshot_target, screenshot_id
        )
    return OriginalImageData(encoded, original_digest) if original_digest is not None else encoded


def image_data_url(media_type: str, data: str) -> str:
    """Wrap inline data without losing the per-image policy on URL-based wires."""
    url = f"data:{media_type};base64,{data}"
    if isinstance(data, ReadImageData):
        tagged = ReadImageData(url, data.original_digest)
        tagged.payload_digest = data.payload_digest
        return tagged
    return (
        PixelExactImageData(
            url,
            data.max_output_bytes,
            data.original_digest,
            data.screenshot_target,
            data.screenshot_id,
        )
        if isinstance(data, PixelExactImageData)
        else url
    )


@dataclass(frozen=True)
class EncodedImage:
    """Prepared wire data and the observable effects of fitting it."""

    data: str
    media_type: str
    note: str | None
    lossy: bool
    resized: bool


class ImageConverter:
    """Validate every image; losslessly repack PNGs or prepare a bounded copy.

    Validation caches retain only metadata. Converted-output caches
    are byte-bounded and include destination formats and limits in the key.
    Inspection, decoding, encoding and cache work runs in bounded workers.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[Any, ...], PreparedImage | str] = OrderedDict()
        self._cache_bytes = 0
        self._validated: OrderedDict[tuple[bytes, str], _ImageInfo] = OrderedDict()
        self._inline_png_misses: OrderedDict[bytes, None] = OrderedDict()
        self._inline_cache: OrderedDict[tuple[str, tuple[Any, ...]], EncodedImage | str | None] = (
            OrderedDict()
        )
        self._inline_bytes = 0

    async def convert(
        self,
        data: bytes,
        media_type: str,
        target: ImageTarget,
    ) -> PreparedImage:
        return await _WORKERS.run(self.prepare, data, media_type, target)

    def prepare(
        self,
        data: bytes,
        media_type: str,
        target: ImageTarget,
    ) -> PreparedImage:
        """Blocking conversion for callers already running in a bounded worker.

        Provider payload builders use this entrypoint after counting every image
        in the final request. The lock also protects caches shared with convert().
        """
        with self._lock:
            try:
                return self._prepare(data, media_type, target)
            except ImportError as exc:
                raise ImageConversionError("decoder_unavailable") from exc

    def _prepare(
        self,
        data: bytes,
        media_type: str,
        target: ImageTarget,
    ) -> PreparedImage:
        digest = hashlib.sha256(data).digest()
        info, decoded = self._validate(data, media_type, digest)
        native = PreparedImage(data, media_type, info.size, info.size)
        if (
            media_type == "image/png"
            and info.frames == 1
            and target.accepts(media_type, 0, info.size)
        ):
            # Repacking works on the compressed stream. Never keep a full
            # raster alive alongside its buffers, even if the byte limit fails.
            decoded = None
            native = self._compress_png(native, digest, info)
        # A document can mix portrait and landscape pages. Combining their
        # widest and tallest edges would charge for a page that doesn't exist.
        if all(target.accepts(media_type, len(native.data), size) for size in info.frame_sizes):
            return native
        targets = target.output_types
        if not targets:
            decoded = None
            raise ImageConversionError("unsupported_target")
        if info.frames != 1:
            raise ImageConversionError("multiple_frames")
        if target._policy == "exact" and media_type == "image/png" and data[24] == 16 and data[25]:
            # Pillow decodes 16-bit RGB, RGBA and grayscale with alpha to 8-bit
            # channels. Only native delivery or IDAT repacking above is exact.
            if target.accepts(media_type, 0, info.size):
                raise ImageConversionError("output_too_large", max_bytes=target.max_output_bytes)
            raise ImageConversionError("unsupported_target")
        key = target.cache_key(digest, media_type)
        if (cached := self._cached_result(key, PreparedImage)) is not None:
            return cached
        from PIL import Image, ImageOps

        try:
            with closing(decoded) if decoded is not None else open_raster(data) as original:
                converted = ImageOps.exif_transpose(original)
                profile = original.info.get("icc_profile")
            # exif_transpose returns a separate image even without rotation.
            # Release the decoder before color conversion, resize or encoding.
            del original, decoded
            if raw_mode := _UINT16_RAW_MODES.get(converted.mode):
                normalized = Image.frombytes(
                    "I;16", converted.size, converted.tobytes(), "raw", raw_mode
                )
                normalized.info.update(converted.info)
                converted = normalized
            if converted.mode == "CMYK" and profile:
                from PIL import ImageCms

                try:
                    profiled = ImageCms.profileToProfile(
                        converted,
                        io.BytesIO(profile),
                        ImageCms.createProfile("sRGB"),
                        outputMode="RGB",
                    )
                except ImageCms.PyCMSError as exc:
                    raise ImageConversionError() from exc
                assert profiled is not None
                converted = profiled
                profile = converted.info.get("icc_profile")
            result = self._fit(converted, media_type, target, profile)
        except _DECODE_ERRORS as exc:
            raise ImageConversionError() from exc
        self._remember(key, result)
        return result

    def _compress_png(
        self, native: PreparedImage, digest: bytes, info: _ImageInfo
    ) -> PreparedImage:
        key = (digest, "image/png")
        if (cached := self._cached_result(key, PreparedImage)) is not None:
            return cached
        if info.png_incompressible:
            return native
        # At most 8 bytes per pixel (16-bit RGBA), plus a filter byte per
        # scanline in each of the seven possible Adam7 interlace passes.
        data = recompress_png(native.data, max_decoded_bytes=info.pixels * 8 + info.size[1] * 7)
        if data is native.data:
            info.png_incompressible = True
            return native
        # Repacking preserves the encoded pixels, format and metadata exactly;
        # it needs no conversion note and must not trigger a lossy warning.
        result = PreparedImage(data, native.media_type, info.size, info.size)
        self._remember(key, result)
        return result

    def compact_png_for_webp(self, encoded: str, *, start: int = 0) -> str | None:
        """Try a smaller lossless wire copy of an already prepared Base64 PNG.

        Call from a request-body worker after applying the destination's size
        limits and only where both PNG and WebP are supported. Key the lookup by
        the inline text so repeated requests avoid decoding the PNG again.
        """
        if not _is_inline_png(encoded, start):
            return None

        def compact() -> str | None:
            prepared = _encode_compact_image(encoded[start:])
            if prepared is None:
                return None
            data = base64.b64encode(prepared.data).decode("ascii")
            return "data:image/webp;base64," + data if start else data

        result = self._cached_inline(encoded, ("webp", start), compact)
        assert result is None or isinstance(result, str)
        return result

    def compact_read_image(
        self, encoded: ReadImageData, *, start: int = 0, repack_png: bool = False
    ) -> EncodedImage | None:
        """Compare Q95 against the smaller lossless wire copy, without caching the input."""

        def compact() -> EncodedImage | None:
            source = encoded[start:]
            # Native Ollama can already shrink a PNG by indexing its palette.
            png = (
                _encode_smaller_png(source.encode("ascii"))
                if repack_png and _is_inline_png(source, 0) and source.isascii()
                else None
            )
            prepared = _encode_compact_image(png or source, read_image=True)
            if prepared is None:
                return EncodedImage(png, "image/png", None, False, False) if png else None
            data = base64.b64encode(prepared.data).decode("ascii")
            if start:
                data = "data:image/webp;base64," + data
            return EncodedImage(data, "image/webp", prepared.note, prepared.lossy, False)

        # Full input keys would evict all 32 MiB on each large history replay.
        result = self._cached_inline(encoded.payload_digest, ("read", start, repack_png), compact)
        assert result is None or isinstance(result, EncodedImage)
        return result

    def repack_inline_png(self, encoded: str) -> str | None:
        """Return a materially smaller base64 PNG, if one fits the work budget."""
        if len(encoded) > 4 * ((_REPACK_PNG_MAX_BYTES + 2) // 3):
            return None
        if not _is_inline_png(encoded, 0):
            return None
        try:
            encoded_bytes = encoded.encode("ascii")
        except UnicodeError:
            return None
        digest = hashlib.sha256(encoded_bytes).digest()
        key = (digest, "inline_png", "image/png")
        with self._lock:
            if (cached := self._cached_result(key, str)) is not None:
                return cached
            if digest in self._inline_png_misses:
                self._inline_png_misses.move_to_end(digest)
                return None
            result = _encode_smaller_png(encoded_bytes)
            if result is None:
                self._inline_png_misses[digest] = None
                if len(self._inline_png_misses) > _VALIDATION_CACHE_SIZE:
                    self._inline_png_misses.popitem(last=False)
            else:
                self._remember(key, result)
            return result

    def prepare_inline(
        self,
        encoded: str,
        media_type: str,
        target: ImageTarget,
        *,
        start: int = 0,
        only_oversized: bool = False,
    ) -> EncodedImage | None:
        """Prepare existing base64 content, caching unchanged inputs as well as conversions."""

        def prepare() -> EncodedImage | None:
            data = encoded[start:]
            if only_oversized and target.fits_inline_dimensions(data):
                return None
            try:
                image = self._prepare(base64.b64decode(data, validate=True), media_type, target)
            except ImportError as exc:
                raise ImageConversionError("decoder_unavailable") from exc
            prepared = base64.b64encode(image.data).decode("ascii")
            if start:
                prepared = f"data:{image.media_type};base64," + prepared
            return EncodedImage(
                prepared,
                image.media_type,
                image.note,
                image.lossy,
                image.original_size != image.size,
            )

        result = self._cached_inline(encoded, (media_type, target, start, only_oversized), prepare)
        assert result is None or isinstance(result, EncodedImage)
        return result

    def _cached_inline(
        self,
        encoded: str,
        policy: tuple[Any, ...],
        prepare: Callable[[], EncodedImage | str | None],
    ) -> EncodedImage | str | None:
        key = (encoded, policy)
        with self._lock:
            if key in self._inline_cache:
                self._inline_cache.move_to_end(key)
                return self._inline_cache[key]
            result = prepare()
            size = _inline_size(encoded, result)
            if size <= _CACHE_BYTES:
                while (
                    self._inline_bytes + size > _CACHE_BYTES
                    or len(self._inline_cache) >= _INLINE_CACHE_SIZE
                ):
                    (old_encoded, _), old_result = self._inline_cache.popitem(last=False)
                    self._inline_bytes -= _inline_size(old_encoded, old_result)
                self._inline_cache[key] = result
                self._inline_bytes += size
            return result

    def _cached_result[T: (PreparedImage, str)](
        self, key: tuple[Any, ...], result_type: type[T]
    ) -> T | None:
        result = self._cache.get(key)
        if isinstance(result, result_type):
            self._cache.move_to_end(key)
            return result
        return None

    def _remember(self, key: tuple[Any, ...], result: PreparedImage | str) -> None:
        size = len(result if isinstance(result, str) else result.data)
        if size <= _CACHE_BYTES:
            while self._cache_bytes + size > _CACHE_BYTES:
                _, evicted = self._cache.popitem(last=False)
                self._cache_bytes -= len(evicted if isinstance(evicted, str) else evicted.data)
            self._cache[key] = result
            self._cache_bytes += size

    def _validate(
        self, data: bytes, media_type: str, digest: bytes
    ) -> tuple[_ImageInfo, Image.Image | None]:
        """Cache metadata only. Hand freshly loaded single images to this call."""
        from PIL import Image

        key = (digest, media_type)
        if key in self._validated:
            self._validated.move_to_end(key)
            info = self._validated[key]
            if info.pixels > _PIXEL_LIMIT:
                raise ImageConversionError("image_too_large", pixels=info.pixels)
            return info, None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                _verify_raster(data, media_type)
                with open_raster(data) as image:
                    size = image.size
                    frame_sizes = {size}
                    frames = getattr(image, "n_frames", 1)
                    pixels = 0
                    for frame in range(frames):
                        image.seek(frame)
                        frame_sizes.add(image.size)
                        pixels += image.width * image.height
                        if pixels > _PIXEL_LIMIT:
                            raise ImageConversionError("image_too_large", pixels=pixels)
                        image.load()
                    info = _ImageInfo(size, frozenset(frame_sizes), frames, pixels)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ImageConversionError("image_too_large") from exc
        except _DECODE_ERRORS as exc:
            raise ImageConversionError("invalid_image") from exc
        self._validated[key] = info
        while len(self._validated) > _VALIDATION_CACHE_SIZE:
            self._validated.popitem(last=False)
        # Pillow's file context closes the stream, leaving loaded pixels usable.
        # Other codecs and multi-frame sources keep their existing handling.
        return info, image if frames == 1 and media_type in _FORMATS else None

    @staticmethod
    def _fit(
        original: Image.Image,
        source: str,
        target: ImageTarget,
        profile: bytes | None,
    ) -> PreparedImage:
        from PIL import Image

        max_bytes, max_dimension = target.max_output_bytes, target.max_dimension
        grayscale_16 = original.mode == "I;16"
        if isinstance(target.resolution, ScreenshotRules):
            if not target.resolution.fits(original.size):
                original = _resampling_source(original)
            image = target.resolution.prepare(original)
            if max_dimension is not None and max(image.size) > max_dimension:
                raise ImageConversionError("unsupported_target")
        else:
            image = original
            size = original.size
            if target.resolution is not None:
                size = target.resolution.fit(size)
            if max_dimension is not None and max(size) > max_dimension:
                factor = max_dimension / max(original.size)
                size = (max(1, int(original.width * factor)), max(1, int(original.height * factor)))
            if size != original.size:
                original = _resampling_source(original)
                image = original.resize(size, Image.Resampling.LANCZOS)
        encodings = target._encodings(source, image)
        # Exhaust the permitted formats and quality steps before losing resolution.
        for attempt in range(9):
            smallest_overflow: int | None = None
            for output_type, quality in encodings:
                edge = _ENCODER_MAX_EDGE.get(output_type)
                if edge is not None and max(image.size) > edge:
                    continue
                try:
                    data = _encode(image, output_type, quality, profile, max_bytes)
                except _EncodingTooLargeError as exc:
                    smallest_overflow = min(smallest_overflow or exc.size, exc.size)
                    continue
                return PreparedImage(
                    data,
                    output_type,
                    original.size,
                    image.size,
                    reencoded=True,
                    lossy_compression=quality is not None,
                    grayscale_depth_reduced=grayscale_16
                    and (image.mode != "I;16" or output_type != "image/png"),
                )
            if target._policy == "exact" and smallest_overflow is None:
                # All encoders rejected the dimensions before trying any bytes.
                raise ImageConversionError("unsupported_target")
            if target._policy == "exact" or image.size == (1, 1) or attempt == 8:
                break
            if smallest_overflow is None:
                # Only encoders with smaller fixed dimensions are available.
                factor = max(_ENCODER_MAX_EDGE[kind] for kind, _ in encodings) / max(image.size)
            else:
                assert max_bytes is not None
                factor = min(0.85, math.sqrt(max_bytes / smallest_overflow) * 0.9)
            size = (max(1, int(image.width * factor)), max(1, int(image.height * factor)))
            if image is original:
                original = _resampling_source(original)
            image = original.resize(size, Image.Resampling.LANCZOS)
        raise ImageConversionError("output_too_large", max_bytes=max_bytes)


def _verify_raster(data: bytes, media_type: str) -> tuple[int, int]:
    with open_raster(data) as image:
        if image.format != _SOURCE_FORMATS.get(media_type):
            raise ImageConversionError("invalid_image")
        if image.width * image.height > _PIXEL_LIMIT:
            raise ImageConversionError("image_too_large", pixels=image.width * image.height)
        image.verify()
        return image.size


def _is_inline_png(encoded: str, start: int) -> bool:
    return len(encoded) - start >= 4 * ((_MIN_INLINE_PNG_BYTES + 2) // 3) and encoded.startswith(
        "iVBORw0KGgo", start
    )


def _inline_size(encoded: str, result: EncodedImage | str | None) -> int:
    # Non-ASCII cannot be valid base64 but still counts against a cache entry.
    return len(encoded) * (1 if encoded.isascii() else 4) + len(
        (result.data if isinstance(result, EncodedImage) else result) or ""
    )


def _inline_dimensions(encoded: str) -> tuple[int, int] | None:
    """Inspect a bounded prefix first, extending it for large metadata."""
    for prefix_size in (4096, (_HEADER_BYTES // 3) * 4):
        if len(encoded) <= prefix_size:
            break
        try:
            if size := raster_dimensions(base64.b64decode(encoded[:prefix_size], validate=True)):
                return size
        except ValueError:
            pass
    try:
        return raster_dimensions(base64.b64decode(encoded, validate=True))
    except ValueError:
        return None


def _encode_compact_image(encoded: str, *, read_image: bool = False) -> PreparedImage | None:
    try:
        from PIL import Image, features
    except ImportError, OSError:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
        if len(data) < _MIN_INLINE_PNG_BYTES or not features.check_module("webp"):
            return None
        # A simple VP8L WebP has lossless samples and no extra metadata.
        lossless_webp = read_image and data[8:16] == b"WEBPVP8L"
        exact_png = not lossless_webp and can_encode_webp(data)
        if not (lossless_webp or exact_png) and not (
            read_image
            and len(data) > _READ_WEBP_THRESHOLD
            and can_encode_webp(data, lossy_read=True)
        ):
            return None
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            _verify_raster(data, "image/webp" if lossless_webp else "image/png")
            with open_raster(data) as image:
                profile = image.info.get("icc_profile")
                if "icc_profile" in image.info and (not isinstance(profile, bytes) or not profile):
                    return None
                lossless = None
                if exact_png:
                    with suppress(_EncodingTooLargeError):
                        lossless = _encode(
                            image, "image/webp", None, profile, len(data) * 9 // 10, fast_webp=True
                        )
                baseline = len(lossless or data)
                if read_image and baseline > _READ_WEBP_THRESHOLD:
                    try:
                        webp = _encode(image, "image/webp", 95, profile, baseline * 4 // 5)
                    except (_EncodingTooLargeError, *_DECODE_ERRORS):
                        pass
                    else:
                        return PreparedImage(
                            webp,
                            "image/webp",
                            image.size,
                            image.size,
                            reencoded=True,
                            lossy_compression=True,
                        )
                if lossless is not None:
                    return PreparedImage(lossless, "image/webp", image.size, image.size)
                return None
    except (
        ImageConversionError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        ImportError,
        *_DECODE_ERRORS,
    ):
        return None


def _encode_smaller_png(encoded: bytes) -> str | None:
    try:
        from PIL import Image
    except ImportError, OSError:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
        if len(data) > _REPACK_PNG_MAX_BYTES:
            return None
        max_bytes = min(len(data) * 95 // 100, len(data) - _REPACK_PNG_MIN_SAVINGS)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            width, height = _verify_raster(data, "image/png")
            if width * height > _REPACK_PNG_MAX_PIXELS:
                return None
            indexed = _indexed_png(data, max_bytes) if can_encode_exact_palette(data) else None
        compact = indexed or recompress_png(
            data,
            max_decoded_bytes=width * height * 8 + height * 7,
            level=9,
            max_output_bytes=max_bytes,
        )
        if len(compact) <= max_bytes:
            return base64.b64encode(compact).decode("ascii")
    except (
        ImageConversionError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        *_DECODE_ERRORS,
    ):
        pass
    return None


def _indexed_png(data: bytes, max_bytes: int) -> bytes | None:
    from PIL import Image, ImageChops

    with open_raster(data) as image:
        colors = image.getcolors(256)
        if colors is None:
            return None
        depth = next(bits for bits in (1, 2, 4, 8) if len(colors) <= 1 << bits)
        if image.mode == "RGB":
            rgb_colors = cast("list[tuple[int, tuple[int, ...]]]", colors)
            reference = Image.new("P", (1, 1))
            reference.putpalette(
                [channel for _, rgb in sorted(rgb_colors, reverse=True) for channel in rgb]
            )
            palette = image.quantize(palette=reference, dither=Image.Dither.NONE)
        else:
            palette = image.quantize(colors=len(colors), method=Image.Quantize.FASTOCTREE)
        with io.BytesIO() as output:
            palette.save(output, format="PNG", bits=depth)
            compact = output.getvalue()
        if len(compact) <= max_bytes:
            # The encoder may merge colors, including under transparent pixels.
            # Only replace the PNG after checking the actual decoded output.
            with open_raster(compact) as decoded:
                difference = ImageChops.difference(image, decoded.convert(image.mode))
                if difference.getbbox(alpha_only=False) is None:
                    return compact
    return None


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
