"""Inline image wire encoding, header checks and bounded preparation cache."""

from __future__ import annotations

import base64
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .images import PreparedImage

_INLINE_CACHE_SIZE = 512
_HEADER_BYTES = 256 * 1024
_MIN_INLINE_PNG_BYTES = 4 * 1024


@dataclass(frozen=True)
class EncodedImage:
    """Prepared wire data and the observable effects of fitting it."""

    data: str
    media_type: str
    note: str | None
    lossy: bool
    resized: bool

    @classmethod
    def _from_prepared(cls, image: PreparedImage, *, url: bool) -> EncodedImage:
        data = encode_inline(image, url=url)
        return cls(
            data, image.media_type, image.note, image.lossy, image.original_size != image.size
        )


def encode_inline(image: PreparedImage, *, url: bool) -> str:
    data = base64.b64encode(image.data).decode("ascii")
    return f"data:{image.media_type};base64," + data if url else data


class InlineCache:
    """Serialize inline preparation with ordinary conversions on the same converter."""

    def __init__(self, lock: threading.Lock, max_bytes: int) -> None:
        self._lock = lock
        self._max_bytes = max_bytes
        self._inline_cache: OrderedDict[tuple[str, tuple[Any, ...]], EncodedImage | str | None] = (
            OrderedDict()
        )
        self._inline_bytes = 0

    def prepare(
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
            if size <= self._max_bytes:
                while (
                    self._inline_bytes + size > self._max_bytes
                    or len(self._inline_cache) >= _INLINE_CACHE_SIZE
                ):
                    (old_encoded, _), old_result = self._inline_cache.popitem(last=False)
                    self._inline_bytes -= _inline_size(old_encoded, old_result)
                self._inline_cache[key] = result
                self._inline_bytes += size
            return result


def _is_inline_png(encoded: str, start: int) -> bool:
    return len(encoded) - start >= 4 * ((_MIN_INLINE_PNG_BYTES + 2) // 3) and encoded.startswith(
        "iVBORw0KGgo", start
    )


def _inline_size(encoded: str, result: EncodedImage | str | None) -> int:
    # Non-ASCII cannot be valid base64 but still counts against a cache entry.
    return len(encoded) * (1 if encoded.isascii() else 4) + len(
        (result.data if isinstance(result, EncodedImage) else result) or ""
    )


def inline_dimensions(
    encoded: str, raster_dimensions: Callable[[bytes], tuple[int, int] | None]
) -> tuple[int, int] | None:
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
