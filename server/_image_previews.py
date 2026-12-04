"""Bounded browser previews from verified local images."""

from __future__ import annotations

import hashlib
import io
import logging
import struct
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from os import stat_result
    from typing import BinaryIO

from core.attachments.attachments import AttachmentError, AttachmentRecord
from core.utils.file_status import file_revision
from core.utils.workers import BoundedWorkerPool
from server._capability_file import open_canonical_file
from server._http_dependencies import HTTPException, Request
from server.file_delivery import CHAT_IMAGE_MEDIA_TYPES, OpenedFile

_LOGGER = logging.getLogger("vbot.server.app")
_WORKERS = BoundedWorkerPool(name="attachment-previews", max_workers=1)
_PREVIEW_WIDTHS = {"320": 320, "640": 640}
_CACHE_ENTRIES = 128
_MIN_SOURCE_BYTES = 4 * 1024
_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_MAX_SOURCE_PIXELS = 32_000_000
_MAX_PREVIEW_BYTES = 256 * 1024


@dataclass(frozen=True)
class FilePreview:
    data: bytes
    etag: str


_FILE_PREVIEWS: OrderedDict[tuple[str, str, int], FilePreview | None] = OrderedDict()
_FILE_PREVIEWS_LOCK = Lock()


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


def _can_preview(media_type: str, size: int) -> bool:
    return media_type in CHAT_IMAGE_MEDIA_TYPES and _MIN_SOURCE_BYTES <= size <= _MAX_SOURCE_BYTES


def signed_file_preview(opened: OpenedFile, width: int) -> FilePreview | None:
    """Derive a preview from the already authorized handle on its owning worker."""
    media_type = opened.presentation.media_type
    size = opened.handle.status.st_size
    if not _can_preview(media_type, size):
        return None
    try:
        source = opened.handle.read(0, size + 1)
    except OSError:
        return None
    if len(source) != size:
        return None

    # Mutable originals can be overwritten in place with their size and times
    # preserved. Hash the bytes this request's verified handle actually read.
    digest = hashlib.sha256(source).hexdigest()
    key = digest, media_type, width
    with _FILE_PREVIEWS_LOCK:
        if key in _FILE_PREVIEWS:
            _FILE_PREVIEWS.move_to_end(key)
            return _FILE_PREVIEWS[key]

    data = _encode_preview(io.BytesIO(source), media_type, width, size)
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
    record: AttachmentRecord, status: stat_result, width: int
) -> bytes | None:
    """Return a smaller WebP or fall back to the original representation."""
    if not _can_preview(record.media_type, record.size_bytes):
        return None
    return await _WORKERS.run(
        _attachment_preview,
        Path(record.file_path),
        file_revision(status),
        record.media_type,
        width,
    )


@lru_cache(maxsize=_CACHE_ENTRIES)
def _attachment_preview(
    path: Path, revision: tuple[int, int, int, int, int], media_type: str, width: int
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
        return _encode_preview(handle.stream, media_type, width, handle.status.st_size)
    finally:
        handle.close()


def _encode_preview(stream: BinaryIO, media_type: str, width: int, size: int) -> bytes | None:
    try:
        from PIL import Image, ImageOps, features
    except ImportError:
        _LOGGER.warning("Pillow is unavailable for browser image previews")
        return None
    if not features.check("webp"):
        return None
    image_format = media_type.split("/", 1)[1].upper()
    try:
        with Image.open(stream, formats=(image_format,)) as original:
            if (
                original.width * original.height > _MAX_SOURCE_PIXELS
                or getattr(original, "is_animated", False)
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
                if output.tell() <= _MAX_PREVIEW_BYTES and output.tell() < size:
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
