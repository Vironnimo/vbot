"""Bounded browser previews from verified local images."""

from __future__ import annotations

import asyncio
import hashlib
import io
import struct
from collections import OrderedDict
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary, WeakValueDictionary

if TYPE_CHECKING:
    from os import stat_result
    from typing import BinaryIO

from core.attachments.attachments import AttachmentError, AttachmentRecord
from core.attachments.images import open_raster
from core.utils.canonical_file import open_canonical_file
from core.utils.file_status import file_revision
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool
from server._http_dependencies import HTTPException, Request
from server.file_delivery import CHAT_IMAGE_MEDIA_TYPES, OpenedFile

_LOGGER = get_logger("server.image_previews")
_ATTACHMENT_WORKERS = BoundedWorkerPool(name="attachment-previews", max_workers=1)
_FILE_ENCODERS = BoundedWorkerPool(name="signed-image-encoders", max_workers=2)
_FILE_SNAPSHOT_LIMIT = 4
_PREVIEW_WIDTHS = {"320": 320, "640": 640}
_CACHE_ENTRIES = 128
_MIN_SOURCE_BYTES = 4 * 1024
_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_MAX_SOURCE_PIXELS = 32_000_000
_MAX_PREVIEW_BYTES = 256 * 1024

type _AttachmentPreviewKey = tuple[Path, tuple[int, int, int, int, int], str, int, bool]


@dataclass(frozen=True)
class FilePreview:
    data: bytes
    etag: str


_FILE_PREVIEWS: OrderedDict[tuple[str, str, int], FilePreview | None] = OrderedDict()
_FILE_PREVIEWS_LOCK = Lock()
_ATTACHMENT_PREVIEWS: OrderedDict[_AttachmentPreviewKey, bytes | None] = OrderedDict()
_ATTACHMENT_PREVIEWS_LOCK = Lock()
_READ_GATES: WeakKeyDictionary[BoundedWorkerPool, dict[asyncio.AbstractEventLoop, asyncio.Lock]] = (
    WeakKeyDictionary()
)
_SNAPSHOT_SLOTS: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakValueDictionary()
)
_ADMISSION_LOCK = Lock()


def preview_width(request: Request) -> int | None:
    widths = request.query_params.getlist("w")
    if not widths:
        return None
    if len(widths) != 1 or widths[0] not in _PREVIEW_WIDTHS:
        raise HTTPException(
            status_code=422,
            detail="Invalid image preview width",
            headers={"Cache-Control": "no-store"},
        )
    return _PREVIEW_WIDTHS[widths[0]]


def requested_etags(request: Request) -> set[str]:
    # If-None-Match compares validators weakly.
    return {
        tag.strip().removeprefix("W/")
        for tags in request.headers.getlist("if-none-match")
        for tag in tags.split(",")
    }


def _can_preview(media_type: str, size: int, *, bounded: bool) -> bool:
    return (
        media_type in CHAT_IMAGE_MEDIA_TYPES
        and 0 < size <= _MAX_SOURCE_BYTES
        and (bounded or size >= _MIN_SOURCE_BYTES)
    )


async def signed_file_preview(
    opened: OpenedFile, readers: BoundedWorkerPool, width: int
) -> FilePreview | None:
    """Admit a bounded read and encode from the already authorized handle."""
    media_type = opened.presentation.media_type
    size = opened.handle.status.st_size
    if not _can_preview(media_type, size, bounded=True):
        return None

    # A directory can have one read in progress. The snapshot slot lasts through
    # the encode, so the encoder queue cannot hold unbounded source buffers.
    loop = asyncio.get_running_loop()
    with _ADMISSION_LOCK:
        gates = _READ_GATES.setdefault(readers, {})
        read_gate = gates.setdefault(loop, asyncio.Lock())
        slots = _SNAPSHOT_SLOTS.get(loop)
        if slots is None:
            slots = asyncio.Semaphore(_FILE_SNAPSHOT_LIMIT)
            _SNAPSHOT_SLOTS[loop] = slots
    async with AsyncExitStack() as snapshot_capacity:
        async with read_gate:
            await snapshot_capacity.enter_async_context(slots)
            try:
                source = await readers.run(opened.handle.read, 0, size + 1)
            except OSError:
                return None
        if len(source) != size:
            return None
        return await _FILE_ENCODERS.run(_file_preview, source, media_type, width)


def _file_preview(source: bytes, media_type: str, width: int) -> FilePreview | None:
    # Mutable originals can be overwritten in place with their size and times
    # preserved. Hash the bytes this request's verified handle actually read.
    digest = hashlib.sha256(source).hexdigest()
    key = digest, media_type, width
    with _FILE_PREVIEWS_LOCK:
        if key in _FILE_PREVIEWS:
            _FILE_PREVIEWS.move_to_end(key)
            return _FILE_PREVIEWS[key]

    data = _encode_preview(io.BytesIO(source), media_type, width, len(source), bounded=True)
    preview = None
    if data is not None:
        tag = hashlib.sha256(data).hexdigest()
        preview = FilePreview(data, f'"webp-{width}-{tag}"')
    with _FILE_PREVIEWS_LOCK:
        _FILE_PREVIEWS[key] = preview
        _FILE_PREVIEWS.move_to_end(key)
        if len(_FILE_PREVIEWS) > _CACHE_ENTRIES:
            _FILE_PREVIEWS.popitem(last=False)
    return preview


async def attachment_preview(
    record: AttachmentRecord, status: stat_result, width: int, *, bounded: bool = False
) -> bytes | None:
    """Prepare a verified attachment's browser preview."""
    if not _can_preview(record.media_type, record.size_bytes, bounded=bounded):
        return None
    key = (
        Path(record.file_path),
        file_revision(status),
        record.media_type,
        width,
        bounded,
    )
    found, preview = _cached_attachment_preview(key)
    if found:
        return preview
    return await _ATTACHMENT_WORKERS.run(_prepare_attachment_preview, key)


def _cached_attachment_preview(key: _AttachmentPreviewKey) -> tuple[bool, bytes | None]:
    with _ATTACHMENT_PREVIEWS_LOCK:
        if key in _ATTACHMENT_PREVIEWS:
            _ATTACHMENT_PREVIEWS.move_to_end(key)
            return True, _ATTACHMENT_PREVIEWS[key]
    return False, None


def _prepare_attachment_preview(key: _AttachmentPreviewKey) -> bytes | None:
    # A preceding preview on this worker may have finished while we waited.
    found, preview = _cached_attachment_preview(key)
    if found:
        return preview
    preview = _attachment_preview(*key)
    with _ATTACHMENT_PREVIEWS_LOCK:
        _ATTACHMENT_PREVIEWS[key] = preview
        if len(_ATTACHMENT_PREVIEWS) > _CACHE_ENTRIES:
            _ATTACHMENT_PREVIEWS.popitem(last=False)
    return preview


def _attachment_preview(
    path: Path, revision: tuple[int, int, int, int, int], media_type: str, width: int, bounded: bool
) -> bytes | None:
    # The configured data directory may be an alias. Check the opened file
    # against the already validated blob before reading from that handle.
    try:
        handle = open_canonical_file(path.parent.resolve(strict=True) / path.name)
    except (OSError, ValueError) as exc:
        raise AttachmentError("Cannot open the attachment for preview") from exc
    try:
        # Windows fstat() may report mtime as ctime. The path's checked ctime
        # still distinguishes cache entries, while the handle has the same
        # device, inode, size and mtime.
        if file_revision(handle.status)[:4] != revision[:4]:
            raise AttachmentError("Attachment changed before preview")
        return _encode_preview(
            handle.stream, media_type, width, handle.status.st_size, bounded=bounded
        )
    finally:
        handle.close()


def _encode_preview(
    stream: BinaryIO, media_type: str, width: int, size: int, *, bounded: bool
) -> bytes | None:
    try:
        from PIL import Image, ImageOps, features
    except ImportError:
        _LOGGER.warning("Pillow is unavailable for browser image previews")
        return None
    if not features.check("webp"):
        return None
    image_format = media_type.split("/", 1)[1].upper()
    output_limit = min(
        _MAX_PREVIEW_BYTES, max(_MIN_SOURCE_BYTES, size - 1) if bounded else size - 1
    )
    try:
        with open_raster(stream, formats=(image_format,)) as original:
            if (
                original.width * original.height > _MAX_SOURCE_PIXELS
                or (not bounded and getattr(original, "is_animated", False))
                or original.mode not in {"1", "L", "LA", "P", "RGB", "RGBA"}
            ):
                return None

            profile = original.info.get("icc_profile")
            if profile and original.mode not in {"P", "RGB", "RGBA"}:
                # The profile describes a different color space from WebP.
                return None
            image: Image.Image = original
            if original.mode != "RGBA" and original.has_transparency_data:
                image = original.convert("RGBA")
            elif original.mode in {"1", "P"}:
                image = original.convert("RGB")

            # thumbnail() can ask the JPEG decoder for a reduced draft.
            # A square size bound also applies after EXIF rotation.
            image.thumbnail((width, width), Image.Resampling.LANCZOS)
            ImageOps.exif_transpose(image, in_place=True)
            with io.BytesIO() as output:
                image.save(output, "WEBP", quality=80, method=2, icc_profile=profile or b"")
                if output.tell() <= output_limit:
                    return output.getvalue()
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        struct.error,
        KeyError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        _LOGGER.debug("Could not encode a browser image preview")
    return None
