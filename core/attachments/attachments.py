"""Blob-backed attachment storage with sidecar metadata."""

from __future__ import annotations

import io
import stat
import sys
import zlib
from codecs import utf_8_decode
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cached_property, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    error_diagnostic,
    load_validated_json_file,
    validate_json_file,
    validate_non_empty_string,
    validate_optional_string,
    warn_unknown_keys,
)
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
    json_document,
    render_json_document,
    validate_format_version,
    write_json_document,
)
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_text, write_new_bytes
from core.utils.canonical_file import open_canonical_file
from core.utils.errors import VBotError
from core.utils.file_status import file_revision, is_link_status, stat_or_none
from core.utils.ids import is_safe_id, new_id
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates
from core.utils.workers import OwnerWorkerPools

JsonObject = dict[str, Any]

if TYPE_CHECKING:
    from collections.abc import Iterable
    from os import stat_result

    from core.attachments._prepared_images import PreparedImages
    from core.sessions import ChatSessionManager

# Storing sniffs the content and fsyncs a blob of up to the size limit: never on
# the Event Loop.
_STORE_WORKERS = OwnerWorkerPools[object](name="attachments", max_workers=1)

_OOXML_PREFIX = "application/vnd.openxmlformats-officedocument."
# Bound the OOXML manifest separately from the compressed upload size. Only
# stored/DEFLATE entries are admitted below, where ZipExtFile bounds decoded bytes.
_MAX_OOXML_CONTENT_TYPES_BYTES = 1_048_576
_OOXML_CONTENT_TYPES_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/content-types"
_ID3_RESERVED_FLAGS = {2: 0x3F, 3: 0x1F, 4: 0x0F}
_OOXML_MAIN_MEDIA_TYPES = {
    f"{_OOXML_PREFIX}{subtype}.main+xml": f"{_OOXML_PREFIX}{subtype}"
    for subtype in (
        "wordprocessingml.document",
        "spreadsheetml.sheet",
        "presentationml.presentation",
    )
}
_CANONICAL_EXTENSION_BY_MEDIA_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "text/plain": ".txt",
    "application/octet-stream": ".bin",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
}

ATTACHMENT_METADATA_FORMAT_VERSION = 1
# The blob path is not stored: it follows from the data directory, id and type.
ATTACHMENT_METADATA_SHAPE = json_document(
    {"id", "filename", "media_type", "size_bytes", "stored_at", "transcription"}
)

_LOGGER = get_logger("attachments")


class AttachmentError(VBotError):
    """Base class for expected attachment-storage errors."""


class AttachmentNotFoundError(AttachmentError):
    """Raised when attachment metadata is missing for a requested id."""


class AttachmentTooLargeError(AttachmentError):
    """Raised when an uploaded file exceeds the configured size limit."""


class AttachmentTypeNotAllowedError(AttachmentError):
    """Raised when a caller requires a recognized type for an opaque binary."""


def validate_attachment_metadata_data(
    data: Any, *, expected_id: str | None = None
) -> list[JsonDiagnostic]:
    """Validate one decoded attachment sidecar (``artifacts/attachments/<id>.json``)."""

    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    diagnostics: list[JsonDiagnostic] = []
    if not validate_format_version(diagnostics, data, ATTACHMENT_METADATA_FORMAT_VERSION):
        return diagnostics
    warn_unknown_keys(
        diagnostics, "$", data, ATTACHMENT_METADATA_SHAPE.fields, "attachment metadata field"
    )
    for name in ("id", "filename", "stored_at"):
        validate_non_empty_string(diagnostics, f"$.{name}", data.get(name), required=True)
    attachment_id = data.get("id")
    if isinstance(attachment_id, str) and attachment_id.strip():
        normalized = attachment_id.lower()
        if not is_safe_id(normalized):
            add_error(diagnostics, "$.id", "must be a valid attachment id")
        elif expected_id is not None and normalized != expected_id:
            add_error(diagnostics, "$.id", "must match the attachment metadata filename")
    media_type = data.get("media_type")
    if not isinstance(media_type, str) or media_type not in _CANONICAL_EXTENSION_BY_MEDIA_TYPE:
        add_error(diagnostics, "$.media_type", "must be a media type vBot stores attachments as")
    size_bytes = data.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
        add_error(diagnostics, "$.size_bytes", "must be a non-negative integer")
    validate_optional_string(diagnostics, "$.transcription", data.get("transcription"))
    return diagnostics


def validate_attachment_metadata_file(path: str | Path) -> JsonValidationReport:
    """Validate one attachment sidecar without reading its blob."""

    validator = partial(validate_attachment_metadata_data, expected_id=Path(path).stem.lower())
    return validate_json_file(path, validator, missing_ok=False)


# Written only to cache a transcription; a sidecar that fails to load is left unchanged.
ATTACHMENT_METADATA_FORMAT = JsonDocumentFormat(
    name="Attachment metadata",
    version=ATTACHMENT_METADATA_FORMAT_VERSION,
    shape=ATTACHMENT_METADATA_SHAPE,
    validate=validate_attachment_metadata_data,
    sort_keys=True,
)


@dataclass(frozen=True)
class AttachmentRecord:
    """Persisted metadata for one attachment blob."""

    id: str
    filename: str
    media_type: str
    size_bytes: int
    stored_at: str
    # The blob path, or its published Session copy. Neither is stored in the sidecar.
    file_path: str
    # Cached speech-to-text result for audio attachments; written once on first
    # transcription so later requests reuse it instead of re-calling STT.
    transcription: str | None = None

    def session_path(self, data_dir: Path, generation_id: str) -> Path:
        """The readable copy in a private generation or a shared full-access delivery folder."""
        from core.attachments._session_files import publish

        return publish(data_dir, generation_id, self)


class AttachmentStore:
    """Store and fetch attachment blobs under the canonical artifact path."""

    def __init__(self, data_dir: Path, *, max_size_bytes: int = 20_971_520) -> None:
        if max_size_bytes <= 0:
            raise AttachmentError("max_size_bytes must be greater than 0")

        layout = DataDirectoryLayout(data_dir)
        self._attachments_dir = layout.attachments
        self._data_dir = layout.root
        self._max_size_bytes = max_size_bytes

    @cached_property
    def prepared_images(self) -> PreparedImages:
        """Prepare request copies only after reading an authorized original."""
        from core.attachments._prepared_images import PreparedImages

        return PreparedImages(DataDirectoryLayout(self._data_dir))

    def collect_session_orphans(self, sessions: ChatSessionManager) -> int:
        """Collect orphaned blobs and ten-day-old unused uploads while quiescent.

        Before startup admission or after a successful asynchronous shutdown drain.
        Every retained canonical or snapshot reference protects its blob.
        """
        from core.attachments._collection import collect_session_orphans

        return collect_session_orphans(self, sessions)

    @property
    def max_size_bytes(self) -> int:
        """Configured maximum accepted attachment size in bytes."""

        return self._max_size_bytes

    def ensure_within_limit(self, reported_size_bytes: int | None) -> None:
        """Reject an oversized attachment from its reported size, before its bytes exist.

        Transport adapters (channels) learn a file's size from platform metadata before
        downloading it. Calling this first refuses an oversized file without ever
        materializing it in memory; ``store`` still re-checks once the bytes arrive, as a
        backstop. A ``None`` size means the platform reported none, so the pre-check is
        skipped and only the backstop applies.
        """

        if reported_size_bytes is not None and reported_size_bytes > self._max_size_bytes:
            raise AttachmentTooLargeError(
                f"Attachment size {reported_size_bytes} exceeds limit {self._max_size_bytes}"
            )

    def store(
        self, filename: str, data: bytes, *, require_known_type: bool = False
    ) -> AttachmentRecord:
        """Store any upload. Extension results can require a recognized content type."""

        self.ensure_within_limit(len(data))
        media_type = _sniff_mime(data, filename)
        if require_known_type and media_type == "application/octet-stream":
            raise AttachmentTypeNotAllowedError(f"Attachment type not allowed: {media_type}")
        canonical_extension = canonical_extension_for_media_type(media_type)
        stored_filename = _filename_with_extension(
            replace_lone_surrogates(filename), canonical_extension
        )
        return self._publish(stored_filename, data, media_type)

    def store_output(self, filename: str, data: bytes) -> AttachmentRecord:
        """Save an Assistant output verbatim, preserving its display basename."""

        self.ensure_within_limit(len(data))
        if (
            not filename.strip()
            or filename in {".", ".."}
            or any(ch in "/\\:" or ord(ch) < 32 or ord(ch) == 127 for ch in filename)
        ):
            raise AttachmentError("Output filename must be a basename")
        media_type = _sniff_mime(data, filename)
        return self._publish(replace_lone_surrogates(filename), data, media_type)

    def _publish(self, stored_filename: str, data: bytes, media_type: str) -> AttachmentRecord:
        size_bytes = len(data)
        stored_at = datetime.now(UTC).isoformat()
        self._require_canonical_directory()
        try:
            self._attachments_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AttachmentError("Cannot create the attachment folder") from exc
        self._require_canonical_directory()

        def claim(candidate: str) -> bool:
            # The exclusively created sidecar is the id's only uniqueness claim and
            # covers every blob extension. The blob is then created without replacing
            # anything: a blob an interrupted store left behind keeps its bytes, and
            # the store releases the reservation and draws a fresh id.
            sidecar_path = self._sidecar_path(candidate)
            try:
                with sidecar_path.open("x", encoding="utf-8"):
                    pass
            except FileExistsError:
                return False
            try:
                created = self._create_blob(self._blob_path(candidate, media_type), data)
            except BaseException:
                self._safe_remove_path(sidecar_path)
                raise
            if not created:
                sidecar_path.unlink()
            return created

        try:
            attachment_id = new_id("att", claim=claim)
        except OSError as exc:
            raise AttachmentError(str(exc)) from exc

        blob_path = self._blob_path(attachment_id, media_type)
        sidecar_path = self._sidecar_path(attachment_id)
        record = AttachmentRecord(
            id=attachment_id,
            filename=stored_filename,
            media_type=media_type,
            size_bytes=size_bytes,
            stored_at=stored_at,
            file_path=str(blob_path),
        )

        try:
            self._write_new_sidecar(sidecar_path, record)
        except BaseException:
            self._safe_remove_path(blob_path)
            self._safe_remove_path(sidecar_path)
            raise

        _LOGGER.debug("Stored attachment %s (%s, %d bytes)", attachment_id, media_type, size_bytes)
        return record

    async def store_async(self, filename: str, data: bytes) -> AttachmentRecord:
        """Event-Loop-safe :meth:`store`, run on the ``attachments`` worker pool."""

        # Each store exclusively allocates a fresh blob and sidecar.
        return await _STORE_WORKERS.for_owner(object()).run(self.store, filename, data)

    def get(self, attachment_id: str, *, canonical_path: bool = False) -> AttachmentRecord:
        """Load the canonical attachment record and verify its blob."""
        record, _ = self._get_record(
            attachment_id, require_blob=True, canonical_path=canonical_path
        )
        return record

    def get_for_session(self, attachment_id: str, generation_id: str) -> AttachmentRecord:
        """Return the record in its receiving generation or shared full-access delivery folder."""
        record = self.get(attachment_id)
        return replace(record, file_path=str(record.session_path(self._data_dir, generation_id)))

    async def get_async(self, attachment_id: str) -> AttachmentRecord:
        """Event-Loop-safe :meth:`get`, run on the ``attachments`` worker pool."""

        return await _STORE_WORKERS.for_owner((self._attachments_dir, attachment_id)).run(
            self.get, attachment_id
        )

    async def get_for_download(self, attachment_id: str) -> tuple[AttachmentRecord, stat_result]:
        """Return a canonical path and the blob status to verify against the opened file."""

        def lookup() -> tuple[AttachmentRecord, stat_result]:
            record, status = self._get_record(attachment_id, require_blob=True, canonical_path=True)
            assert status is not None
            if sys.platform == "win32":
                # Path stat can report creation time for ctime. Use the same
                # handle-based change time as delivery, even for cache hits.
                try:
                    with closing(open_canonical_file(Path(record.file_path))) as blob:
                        if file_revision(blob.status)[:4] != file_revision(status)[:4]:
                            raise AttachmentError("Attachment changed during lookup")
                        status = blob.status
                except (OSError, ValueError) as exc:
                    raise AttachmentError("Cannot verify the attachment for delivery") from exc
            return record, status

        return await _STORE_WORKERS.for_owner((self._attachments_dir, attachment_id)).run(lookup)

    def _get_record(
        self, attachment_id: str, *, require_blob: bool, canonical_path: bool = False
    ) -> tuple[AttachmentRecord, stat_result | None]:

        normalized_id = _normalize_attachment_id(attachment_id)
        directory = self._require_canonical_directory()
        sidecar_path = self._sidecar_path(normalized_id)
        if self._regular_file_status(sidecar_path) is None:
            raise AttachmentNotFoundError(f"Attachment not found: {normalized_id}")
        try:
            validator = partial(validate_attachment_metadata_data, expected_id=normalized_id)
            metadata = load_validated_json_file(sidecar_path, validator, missing_ok=True)
        except JsonConfigValidationError as exc:
            if isinstance(exc.__cause__, OSError):
                raise AttachmentError(
                    f"Cannot read attachment metadata {sidecar_path}: {exc.__cause__}"
                ) from exc.__cause__
            raise AttachmentError(f"Invalid attachment metadata: {exc}") from exc
        if metadata is None:
            raise AttachmentNotFoundError(f"Attachment not found: {normalized_id}")

        blob_path = self._blob_path(normalized_id, metadata["media_type"])
        if canonical_path:
            # Only the configured data directory may be an alias. Preserve the
            # verified relative name for a no-follow open, including its leaf.
            blob_path = directory / blob_path.name
        status = None
        if require_blob:
            status = self._regular_file_status(blob_path)
            if status is None:
                raise AttachmentNotFoundError(f"Attachment blob not found: {normalized_id}")
            if status.st_size != metadata["size_bytes"]:
                raise AttachmentError(f"Attachment blob size mismatch: {normalized_id}")

        record = AttachmentRecord(
            id=normalized_id,
            filename=metadata["filename"],
            media_type=metadata["media_type"],
            size_bytes=metadata["size_bytes"],
            stored_at=metadata["stored_at"],
            file_path=str(blob_path),
            transcription=metadata.get("transcription"),
        )
        return record, status

    def set_transcription(self, attachment_id: str, transcription: str) -> AttachmentRecord:
        """Persist a cached transcription for one attachment and return the record."""

        if not isinstance(transcription, str) or not transcription.strip():
            raise AttachmentError("transcription must be a non-empty string")

        record = self.get(attachment_id)
        updated_record = replace(record, transcription=replace_lone_surrogates(transcription))
        sidecar_path = self._sidecar_path(updated_record.id)
        try:
            write_json_document(
                sidecar_path, _metadata_body(updated_record), ATTACHMENT_METADATA_FORMAT
            )
        except (OSError, JsonDocumentWriteError) as exc:
            raise AttachmentError(
                f"Cannot write attachment metadata {sidecar_path}: {exc}"
            ) from exc
        return updated_record

    def delete(self, attachment_id: str) -> None:
        """Delete the files owned by one valid sidecar. Missing files are ignored."""

        from core.attachments._session_files import session_files_for_ids

        normalized_id = _normalize_attachment_id(attachment_id)
        try:
            record, _ = self._get_record(normalized_id, require_blob=False)
        except AttachmentNotFoundError:
            return
        try:
            copies, complete = session_files_for_ids(self._data_dir, {normalized_id})
            if not complete:
                raise AttachmentError("Cannot check all Session attachment copies")
            self._remove_record(record, copies.get(normalized_id, ()), all_generations_listed=True)
        except OSError as exc:
            raise AttachmentError(f"Cannot delete attachment {normalized_id}: {exc}") from exc

    def _remove_record(
        self, record: AttachmentRecord, copies: Iterable[Path], *, all_generations_listed: bool
    ) -> bool:
        from core.attachments._session_files import remove_session_files

        blob = self._blob_path(record.id, record.media_type)
        sidecar = self._sidecar_path(record.id)
        if self._regular_file_status(sidecar) is None:
            return False
        status = self._regular_file_status(blob)
        if status is not None and status.st_size != record.size_bytes:
            raise AttachmentError("Attachment blob does not match its recorded size")
        remove_session_files(copy for copy in copies if copy.name == blob.name)
        blob.unlink(missing_ok=True)
        if record.media_type.startswith("image/"):
            self.prepared_images.discard(record.id)
        if not all_generations_listed:
            # Another generation may still hold a copy. Its exact basename must
            # remain available until every copy is removed.
            return False
        sidecar.unlink()
        return True

    def _require_canonical_directory(self) -> Path:
        """A missing directory is fine; redirecting managed storage is not."""
        try:
            status = stat_or_none(self._attachments_dir, follow_symlinks=False)
            canonical = DataDirectoryLayout(self._data_dir.resolve()).attachments
            if self._attachments_dir.resolve() != canonical or (
                status is not None and (is_link_status(status) or not stat.S_ISDIR(status.st_mode))
            ):
                raise AttachmentError("Attachment storage is redirected or is not a directory")
            return canonical
        except OSError as exc:
            raise AttachmentError("Cannot check the attachment folder") from exc

    @staticmethod
    def _regular_file_status(path: Path) -> stat_result | None:
        try:
            status = stat_or_none(path, follow_symlinks=False)
        except OSError as exc:
            raise AttachmentError(f"Cannot check attachment file {path}: {exc}") from exc
        if status is not None and (is_link_status(status) or not stat.S_ISREG(status.st_mode)):
            raise AttachmentError(f"Attachment file is not a regular file: {path}")
        return status

    def _blob_path(self, attachment_id: str, media_type: str) -> Path:
        extension = canonical_extension_for_media_type(media_type)
        return self._attachments_dir / f"{attachment_id}{extension}"

    def _sidecar_path(self, attachment_id: str) -> Path:
        return self._attachments_dir / f"{attachment_id}.json"

    @staticmethod
    def _create_blob(path: Path, data: bytes) -> bool:
        """Write a new blob; False when an existing file occupies ``path`` (left untouched)."""

        try:
            write_new_bytes(path, data)
        except FileExistsError:
            return False
        except OSError as exc:
            raise AttachmentError(f"Cannot write attachment blob {path}: {exc}") from exc
        return True

    def _write_new_sidecar(self, path: Path, record: AttachmentRecord) -> None:
        # Replaces the empty reservation of a new attachment: there is nothing to keep.
        serialized = render_json_document(
            _metadata_body(record), version=ATTACHMENT_METADATA_FORMAT_VERSION, sort_keys=True
        )
        try:
            atomic_write_text(path, serialized)
        except OSError as exc:
            raise AttachmentError(f"Cannot write attachment metadata {path}: {exc}") from exc

    @staticmethod
    def _safe_remove_path(path: Path) -> None:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def sniff_media_type(data: bytes, filename: str) -> str:
    """Detect a file's MIME type from its bytes without storing it.

    Public wrapper over the internal magic-bytes sniffer so callers (notably the
    ``read`` tool) can classify a file as image/audio/video/text before deciding
    whether to promote it to an attachment. Does not touch disk.
    """

    return _sniff_mime(data, filename)


def _sniff_mime(data: bytes, filename: str) -> str:
    """Identify known formats by their bytes and keep unknown binaries opaque."""

    if data.startswith(b"BM") and len(data) >= 26 and data[6:10] == b"\x00" * 4:
        header_size = int.from_bytes(data[14:18], "little")
        pixel_offset = int.from_bytes(data[10:14], "little")
        if header_size in {12, 16, 40, 52, 56, 64, 108, 124} and (
            14 + header_size <= pixel_offset < len(data)
        ):
            return "image/bmp"
    if data.startswith((b"II\x2a\x00", b"MM\x00\x2a", b"II\x2b\x00", b"MM\x00\x2b")):
        return "image/tiff"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        # ISO-BMFF images must be recognized before the generic MP4 fallback.
        bmff_type = _sniff_bmff_media_type(data)
        if bmff_type is not None:
            return bmff_type
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a") and _has_gif_first_block(data):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF"):
        riff_format = data[8:12]
        # A large RIFF stream can have a printable size. Also look for binary
        # data before treating text such as "RIFF vs WAVE" as a recording.
        if _is_utf8_text(data):
            return "text/plain"
        if riff_format == b"WEBP":
            return "image/webp"
        if riff_format == b"WAVE":
            return "audio/wav"
        if riff_format == b"AVI ":
            return "video/x-msvideo"
    if data.startswith(b"%PDF-") and data[5:6].isdigit():
        return "application/pdf"

    audio_video_media_type = _sniff_audio_video_media_type(data)
    if audio_video_media_type is not None:
        return audio_video_media_type

    if data.startswith(b"PK\x03\x04"):
        ooxml_media_type = _sniff_ooxml_media_type(data)
        if ooxml_media_type is not None:
            return ooxml_media_type

    legacy_office_media_type = _sniff_legacy_office_media_type(data, filename)
    if legacy_office_media_type is not None:
        return legacy_office_media_type

    if _is_utf8_text(data):
        return "text/plain"

    return "application/octet-stream"


def _sniff_bmff_media_type(data: bytes) -> str | None:
    # "the ftype ..." also contains ftyp at offset four. Require room for
    # the major brand, minor version and whole compatible-brand words in
    # the declared box. A bounded probe may have only its leading bytes.
    size = int.from_bytes(data[:4], "big")
    offset = 8
    if size == 1:
        size = int.from_bytes(data[8:16], "big")
        offset = 16
    if size < offset + 8 or size % 4 or size > max(len(data), 4096) or len(data) < offset + 4:
        return None
    major = data[offset : offset + 4]
    box_end = min(size, len(data), 4096)
    brands = [major, *[data[i : i + 4] for i in range(offset + 8, box_end - 3, 4)]]
    if any(brand in {b"avif", b"avis"} for brand in brands):
        return "image/avif"
    if any(
        brand in {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs"}
        for brand in brands
    ):
        return "image/heic"
    if any(brand in {b"mif1", b"msf1"} for brand in brands):
        return "image/heif"
    if major in (b"M4A ", b"M4B "):
        return "audio/mp4"
    if major == b"qt  ":
        return "video/quicktime"
    return "video/mp4"


def _has_gif_first_block(data: bytes) -> bool:
    """Require the block that must follow a GIF's screen descriptor.

    Text such as ``GIF89a version notes`` carries the signature too. A real GIF
    continues after the 13-byte header and its optional global colour table with an
    extension (``0x21``), an image descriptor (``0x2C``) or the trailer (``0x3B``).
    The marker sits within the first 782 bytes, so bounded file probes and whole
    uploads classify the same bytes identically; shorter data is not a GIF.
    """

    if len(data) < 13:
        return False
    flags = data[10]
    offset = 13
    if flags & 0x80:
        offset += 3 * 2 ** ((flags & 0x07) + 1)
    return len(data) > offset and data[offset] in (0x21, 0x2C, 0x3B)


def _sniff_audio_video_media_type(data: bytes) -> str | None:
    # ASCII magic words alone also start ordinary text ("ID3 tags", "OggS notes"),
    # so each requires the binary header fields that must follow it.
    if data.startswith(b"OggS") and len(data) >= 6 and data[4] == 0 and data[5] <= 0x07:
        # Ogg can also carry video (Theora), but in practice — especially Telegram
        # voice messages — it is audio (Opus/Vorbis).
        return "audio/ogg"
    if (
        data.startswith(b"ID3")
        and len(data) >= 10
        and data[3] in _ID3_RESERVED_FLAGS
        and data[4] != 0xFF
        and (data[5] & _ID3_RESERVED_FLAGS[data[3]]) == 0
        and all(byte < 0x80 for byte in data[6:10])
    ):
        return "audio/mpeg"
    if (
        len(data) >= 4
        and data[0] == 0xFF
        # MPEG-1, MPEG-2 or MPEG-2.5 Layer III, with or without the CRC.
        and (data[1] & 0xFE) in (0xFA, 0xF2, 0xE2)
        and data[2] >> 4 != 0xF  # reserved bitrate
        and (data[2] & 0x0C) != 0x0C  # reserved sample rate
        and (data[3] & 0x03) != 2  # reserved emphasis
    ):
        return "audio/mpeg"
    if (
        data.startswith(b"fLaC")
        and data[4:5] in (b"\x00", b"\x80")
        and data[5:8] == b"\x00\x00\x22"
    ):
        # The first metadata block is always a 34-byte STREAMINFO block.
        return "audio/flac"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        # EBML container (Matroska/WebM). Audio-only WebM exists but is rare for
        # uploaded files; classify as video.
        return "video/webm"
    return None


def _normalize_attachment_id(attachment_id: str) -> str:
    if not isinstance(attachment_id, str) or not is_safe_id(attachment_id.lower()):
        raise AttachmentNotFoundError(f"Invalid attachment id: {attachment_id}")
    return attachment_id.lower()


def canonical_extension_for_media_type(media_type: str) -> str:
    """Return the stable storage extension for one sniffed attachment media type."""

    extension = _CANONICAL_EXTENSION_BY_MEDIA_TYPE.get(media_type)
    if extension is None:
        raise AttachmentError(f"No canonical filename extension for media type: {media_type}")
    return extension


def _filename_with_extension(filename: str, canonical_extension: str) -> str:
    # Python 3.14 counts a trailing dot as a suffix.
    name = filename.rstrip(". ")
    if not name.strip():
        return f"attachment{canonical_extension}"
    return name if Path(name).suffix else f"{name}{canonical_extension}"


def _sniff_ooxml_media_type(data: bytes) -> str | None:
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            manifest = archive.getinfo("[Content_Types].xml")
            # OPC permits only stored/DEFLATE entries. Other ZIP methods may
            # decompress unbounded output internally even for ZipExtFile.read(n).
            if manifest.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                return None
            if manifest.file_size > _MAX_OOXML_CONTENT_TYPES_BYTES:
                return None
            with archive.open(manifest) as handle:
                # Keep the read bounded even when the ZIP's declared size is false.
                content_types_bytes = handle.read(_MAX_OOXML_CONTENT_TYPES_BYTES + 1)
            if len(content_types_bytes) > _MAX_OOXML_CONTENT_TYPES_BYTES:
                return None
            return _ooxml_main_media_type(content_types_bytes, archive)
    except BadZipFile, KeyError, OSError, EOFError, RuntimeError, UnicodeDecodeError, zlib.error:
        # Invalid entry names, encryption, unsupported compression and invalid compressed data
        # are unrecognizable input, not failures of the attachment service.
        return None


def _ooxml_main_media_type(manifest: bytes, archive: ZipFile) -> str | None:
    """Recognize a document's main part, never an embedded Office package.

    SAX-style parsing retains no tree; the caller caps the bytes, and rejecting
    DOCTYPE declarations prevents entity expansion or external declarations.
    """
    media_types: set[str] = set()
    depth = 0

    def start_element(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth
        depth += 1
        if depth == 1 and name != f"{_OOXML_CONTENT_TYPES_NAMESPACE}}}Types":
            raise ValueError("Not an OPC content types manifest")
        if depth != 2 or name != f"{_OOXML_CONTENT_TYPES_NAMESPACE}}}Override":
            return
        media_type = _OOXML_MAIN_MEDIA_TYPES.get(attributes.get("ContentType", ""))
        part_name = attributes.get("PartName", "")
        if media_type is None or not part_name.startswith("/"):
            return
        try:
            part = archive.getinfo(unquote(part_name[1:]))
        except KeyError:
            return
        if not part.is_dir():
            media_types.add(media_type)

    def end_element(name: str) -> None:
        nonlocal depth
        depth -= 1

    def reject_doctype(*arguments: object) -> None:
        raise ValueError("OPC content types must not declare a DOCTYPE")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        parser.Parse(manifest, True)
    except expat.ExpatError, LookupError, ValueError:
        return None
    return next(iter(media_types)) if len(media_types) == 1 else None


def _sniff_legacy_office_media_type(data: bytes, filename: str) -> str | None:
    if not data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return None

    extension = Path(filename.rstrip(". ")).suffix.lower()
    if extension in {".doc", ".dot"}:
        return "application/msword"
    if extension in {".xls", ".xlt", ".xla"}:
        return "application/vnd.ms-excel"
    if extension in {".ppt", ".pps", ".pot"}:
        return "application/vnd.ms-powerpoint"
    return None


def _is_utf8_text(data: bytes) -> bool:
    # Even an empty ZIP is valid UTF-8. Keep NUL-bearing binaries out of inline text.
    if b"\x00" in data:
        return False
    if data.isascii():
        return True
    chunk_bytes = 64 * 1024
    try:
        if len(data) <= chunk_bytes:
            data.decode("utf-8")
            return True
        # MIME sniffing only needs to know if every byte decodes. Keep the
        # decoded text bounded, revisiting any partial codepoint in the next chunk.
        with memoryview(data) as source:
            offset = 0
            while offset < len(source):
                end = min(offset + chunk_bytes, len(source))
                _, consumed = utf_8_decode(source[offset:end], "strict", end == len(source))
                offset += consumed
    except UnicodeDecodeError:
        return False
    return True


def _metadata_body(record: AttachmentRecord) -> JsonObject:
    """The sidecar fields of one record; the blob path is derived, never stored."""
    body: JsonObject = {
        "id": record.id,
        "filename": record.filename,
        "media_type": record.media_type,
        "size_bytes": record.size_bytes,
        "stored_at": record.stored_at,
    }
    if record.transcription is not None:
        body["transcription"] = record.transcription
    return body


__all__ = [
    "AttachmentError",
    "AttachmentNotFoundError",
    "AttachmentRecord",
    "AttachmentStore",
    "AttachmentTooLargeError",
    "AttachmentTypeNotAllowedError",
    "canonical_extension_for_media_type",
    "sniff_media_type",
    "validate_attachment_metadata_file",
]
