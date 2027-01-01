"""Inline image wire encoding, header checks and bounded preparation cache."""

from __future__ import annotations

import base64
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .images import PreparedImage

# Every Model request looks up all its images again. With room for fewer results
# than the active Sessions send, each request would encode its images anew.
_INLINE_CACHE_BYTES = 64 * 1024 * 1024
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


@dataclass
class _KeyedLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


class KeyedLocks:
    """Serialize work on equal keys only, so an image is converted once at a time."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[Hashable, _KeyedLock] = {}

    @contextmanager
    def holding(self, key: Hashable) -> Iterator[None]:
        with self._guard:
            entry = self._locks.setdefault(key, _KeyedLock())
            entry.users += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._guard:
                entry.users -= 1
                if not entry.users:
                    del self._locks[key]


class InlineCache:
    """Keep inline results by input digest, never the much larger inputs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._preparing = KeyedLocks()
        self._results: OrderedDict[tuple[str, tuple[Any, ...]], EncodedImage | str | None] = (
            OrderedDict()
        )
        self._bytes = 0

    def prepare(
        self,
        digest: str,
        policy: tuple[Any, ...],
        prepare: Callable[[], EncodedImage | str | None],
    ) -> EncodedImage | str | None:
        key = (digest, policy)
        with self._preparing.holding(key):
            with self._lock:
                if key in self._results:
                    self._results.move_to_end(key)
                    return self._results[key]
            # Encode outside the cache lock. Other images must not wait for this one.
            result = prepare()
            size = _result_size(result)
            if size <= _INLINE_CACHE_BYTES:
                with self._lock:
                    while (
                        self._bytes + size > _INLINE_CACHE_BYTES
                        or len(self._results) >= _INLINE_CACHE_SIZE
                    ):
                        _, evicted = self._results.popitem(last=False)
                        self._bytes -= _result_size(evicted)
                    self._results[key] = result
                    self._bytes += size
            return result


def inline_digest(encoded: str) -> str:
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


def _is_inline_png(encoded: str, start: int) -> bool:
    return len(encoded) - start >= 4 * ((_MIN_INLINE_PNG_BYTES + 2) // 3) and encoded.startswith(
        "iVBORw0KGgo", start
    )


def _result_size(result: EncodedImage | str | None) -> int:
    return len((result.data if isinstance(result, EncodedImage) else result) or "")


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
