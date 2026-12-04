"""Bounded browser previews from verified attachment blobs."""

from __future__ import annotations

import io
import logging
import struct
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from os import stat_result
    from typing import BinaryIO

from core.attachments.attachments import AttachmentError, AttachmentRecord
from core.utils.workers import BoundedWorkerPool
from server._capability_file import open_canonical_file
from server.file_delivery import CHAT_IMAGE_MEDIA_TYPES, _file_revision

_LOGGER = logging.getLogger("vbot.server.app")
_WORKERS = BoundedWorkerPool(name="attachment-previews", max_workers=1)
_MIN_SOURCE_BYTES = 4 * 1024
_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_MAX_SOURCE_PIXELS = 32_000_000
_MAX_PREVIEW_BYTES = 256 * 1024


async def attachment_preview(
    record: AttachmentRecord, status: stat_result, width: int
) -> bytes | None:
    """Return a smaller WebP or fall back to the original representation."""
    if record.media_type not in CHAT_IMAGE_MEDIA_TYPES or not (
        _MIN_SOURCE_BYTES <= record.size_bytes <= _MAX_SOURCE_BYTES
    ):
        return None
    return await _WORKERS.run(
        _preview, Path(record.file_path), _file_revision(status), record.media_type, width
    )


@lru_cache(maxsize=128)
def _preview(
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
        if _file_revision(handle.status)[:4] != revision[:4]:
            raise AttachmentError("Attachment changed before preview")
        encoded = _encode_preview(handle.stream, media_type, width)
        if encoded is not None and len(encoded) < handle.status.st_size:
            return encoded
        return None
    finally:
        handle.close()


def _encode_preview(stream: BinaryIO, media_type: str, width: int) -> bytes | None:
    try:
        from PIL import Image, ImageOps, features
    except ImportError:
        _LOGGER.warning("Pillow is unavailable for attachment previews")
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
                if output.tell() <= _MAX_PREVIEW_BYTES:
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
        _LOGGER.debug("Could not encode an attachment preview")
    return None
