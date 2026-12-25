"""Disposable, content-checked Chat image preparations across server restarts."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import threading
import zlib
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from core.attachments.images import ImageConverter, ImageTarget, PreparedImage
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_stream
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import is_safe_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from typing import BinaryIO

    from core.attachments.attachments import AttachmentRecord

_LOGGER = get_logger("attachments")
_MAX_BYTES = 256 * 1024 * 1024
_MAX_ENTRIES = 512
_MAX_COPY_BYTES = 20 * 1024 * 1024
_WRITE_LOCK = threading.Lock()
# Bump when validation, encoder choices or the binary layout change independently
# of ImageTarget.cache_key or the codec packages.
_REVISION = 3
_ENTRY = re.compile(r"([a-z0-9][a-z0-9_-]{0,127})\.[0-9a-f]{64}\.vbi")
_STAGING = re.compile(rf"\.{_ENTRY.pattern}\.[0-9a-f]{{32}}\.tmp")
# A SHA-256 checksum covers the signature, output MIME, original and sent
# dimensions, PreparedImage flags and optional converted bytes.
_METADATA = struct.Struct(">16s4I???")
_CHECKSUM_BYTES = hashlib.sha256().digest_size
_HEADER_BYTES = _CHECKSUM_BYTES + _METADATA.size


@cache
def _codec_versions(heif: bool) -> tuple[str, str, str]:
    from PIL import __version__ as pillow

    heif_version = ""
    if heif:
        from pillow_heif import __version__ as heif_version

    return pillow, heif_version, zlib.ZLIB_RUNTIME_VERSION


def _signature(digest: bytes, media_type: str, target: ImageTarget) -> bytes:
    # Native acceptance also depends on formats the converter cannot *produce*.
    policy = (
        _REVISION,
        _codec_versions(media_type in {"image/heic", "image/heif"}),
        target.cache_key(digest, media_type),
        sorted(target.supported_types),
    )
    return hashlib.sha256(ascii(policy).encode("ascii")).digest()


def _regular(status: os.stat_result) -> bool:
    # Windows DirEntry.stat reports zero links. Reads and mutations use lstat.
    return stat.S_ISREG(status.st_mode) and not is_link_status(status) and status.st_nlink <= 1


def _remove(path: Path) -> bool:
    try:
        if not _regular(path.lstat()):
            return False
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        _LOGGER.debug("Cannot remove prepared image (reason=%s)", type(exc).__name__)
        return False
    return True


def _read(path: Path, signature: bytes, data: bytes, target: ImageTarget) -> PreparedImage | None:
    status = path.lstat()
    limit = min(target.max_output_bytes or _MAX_COPY_BYTES, _MAX_COPY_BYTES)
    if not _regular(status) or not _HEADER_BYTES <= status.st_size <= _HEADER_BYTES + limit:
        return None
    # Read the payload directly into its final bytes object. Slicing a full
    # entry would temporarily retain a second copy of the converted image.
    payload_size = status.st_size - _HEADER_BYTES
    with path.open("rb") as stream:
        header = stream.read(_HEADER_BYTES)
        payload = stream.read(payload_size + 1)
    if len(header) != _HEADER_BYTES or len(payload) != payload_size:
        return None
    expected = hashlib.sha256(signature)
    expected.update(header[_CHECKSUM_BYTES:])
    expected.update(payload)
    if header[:_CHECKSUM_BYTES] != expected.digest():
        return None
    mime, w, h, width, height, reencoded, lossy, reduced = _METADATA.unpack_from(
        header, _CHECKSUM_BYTES
    )
    if min(w, h, width, height) == 0:
        return None
    media_type = mime.rstrip(b"\0").decode("ascii")
    # Empty payload means validated original bytes, never a second copy.
    payload = payload or data
    if not target.accepts(media_type, len(payload), (width, height)):
        return None
    return PreparedImage(payload, media_type, (w, h), (width, height), reencoded, lossy, reduced)


class PreparedImages:
    """Only for authorized, freshly read original bytes and their SHA-256 digest."""

    def __init__(self, layout: DataDirectoryLayout) -> None:
        self._directory = layout.prepared_images
        self._converter = ImageConverter()

    def prepare(
        self,
        record: AttachmentRecord,
        data: bytes,
        digest: bytes,
        media_type: str,
        target: ImageTarget,
    ) -> PreparedImage:
        """Blocking. Never turn a disposable cache failure into a lost image."""
        if not is_safe_id(record.id):
            raise ValueError("Invalid attachment id")
        try:
            signature = _signature(digest, media_type, target)
        except ImportError, OSError:
            return self._converter.prepare(data, media_type, target)
        suffix = f".{signature.hex()}.vbi"
        path = self._directory / f"{record.id}{suffix}"
        try:
            self._check_directory()
            try:
                cached = _read(path, signature, data, target)
            except FileNotFoundError:
                # Another read of the same original gets a fresh attachment id.
                # Its verified bytes can reuse the same bounded preparation,
                # while deletion still belongs to the id that published it.
                with os.scandir(self._directory) as entries:
                    other = next(
                        (
                            entry
                            for entry in entries
                            if entry.name.endswith(suffix) and _ENTRY.fullmatch(entry.name)
                        ),
                        None,
                    )
                cached = _read(Path(other.path), signature, data, target) if other else None
            if cached is not None:
                return cached
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError) as exc:
            _LOGGER.debug("Prepared image cache unavailable (reason=%s)", type(exc).__name__)

        image = self._converter.prepare(data, media_type, target)
        try:
            self._write(record, path, signature, data, image)
        except OSError as exc:
            _LOGGER.debug("Cannot cache prepared image (reason=%s)", type(exc).__name__)
        return image

    def _check_directory(self, *, create: bool = False) -> None:
        for folder in (self._directory.parent, self._directory):
            if create and folder == self._directory:
                folder.mkdir(mode=0o700, exist_ok=True)
            status = folder.lstat()
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                raise OSError("Prepared image storage requires real directories")

    def _write(
        self,
        record: AttachmentRecord,
        path: Path,
        signature: bytes,
        data: bytes,
        image: PreparedImage,
    ) -> None:
        payload = b"" if image.data == data else image.data
        size = len(payload) + _HEADER_BYTES
        if len(payload) > _MAX_COPY_BYTES or size > _MAX_BYTES:
            return
        metadata = _METADATA.pack(
            image.media_type.encode("ascii"),
            *image.original_size,
            *image.size,
            image.reencoded,
            image.lossy_compression,
            image.grayscale_depth_reduced,
        )
        checksum = hashlib.sha256(signature)
        checksum.update(metadata)
        checksum.update(payload)

        def write_entry(stream: BinaryIO) -> None:
            stream.write(checksum.digest())
            stream.write(metadata)
            stream.write(payload)

        with _WRITE_LOCK:
            # Deletion unlinks the blob before taking this same lock to discard
            # its variants. A conversion that finishes later cannot revive one.
            if not _regular(Path(record.file_path).lstat()):
                return
            self._check_directory(create=True)
            status = stat_or_none(path, follow_symlinks=False)
            if status is not None and not _regular(status):
                return
            # Reserve space before publishing. Failed eviction skips this write.
            entries = []
            with os.scandir(self._directory) as files:
                for entry in files:
                    # All writers hold this lock while staging. A leftover
                    # atomic-write temp is from an interrupted publication.
                    if _STAGING.fullmatch(entry.name):
                        _remove(Path(entry.path))
                        continue
                    if entry.name == path.name or not _ENTRY.fullmatch(entry.name):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if _regular(info):
                        entries.append((info.st_mtime_ns, entry.name, info.st_size))
                        size += info.st_size
            entries.sort(reverse=True)
            while len(entries) >= _MAX_ENTRIES or size > _MAX_BYTES:
                _, name, removed_size = entries.pop()
                if not _remove(self._directory / name):
                    return
                size -= removed_size
            atomic_write_stream(path, write_entry, mode=0o600)

    def discard(self, attachment_id: str) -> None:
        """Forget every destination policy for a deleted attachment."""
        with _WRITE_LOCK:
            try:
                self._check_directory()
                with os.scandir(self._directory) as files:
                    for entry in files:
                        match = _ENTRY.fullmatch(entry.name) or _STAGING.fullmatch(entry.name)
                        if match and match[1] == attachment_id:
                            _remove(Path(entry.path))
            except FileNotFoundError:
                pass
            except OSError as exc:
                _LOGGER.debug("Cannot remove prepared image (reason=%s)", type(exc).__name__)
