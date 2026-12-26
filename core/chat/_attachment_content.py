"""Chat-side attachment reads and bounded reuse of prepared image and document data."""

from __future__ import annotations

import base64
import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from core.attachments import AttachmentError, AttachmentRecord, AttachmentStore
from core.attachments.images import ImageTarget, encode_image_data
from core.chat.errors import ChatError
from core.utils.workers import BoundedWorkerPool

# Attachment metadata, blob reads, and text renders for request building.
ATTACHMENT_WORKERS = BoundedWorkerPool(name="chat-attachments", max_workers=2)
_PREPARED_ATTACHMENT_BYTES = 64 * 1024 * 1024
_PREPARED_ATTACHMENT_ENTRIES = 512


class AttachmentResolveError(ChatError):
    """Raised when an attachment blob cannot be loaded for content resolution."""


@dataclass(frozen=True)
class _PreparedAttachment:
    data: str
    media_type: str
    note: str | None = None
    original_size: tuple[int, int] | None = None


# A screenshot without correlation fields still requires exact pixels.
type Screenshot = tuple[str | None, str | None] | None
type _PreparedAttachmentKey = tuple[bytes, str, ImageTarget | None, Screenshot]


class _PreparedAttachments:
    """Prepared bytes only. Attachment lookup and delivery paths stay per request."""

    def __init__(self) -> None:
        self._entries: OrderedDict[_PreparedAttachmentKey, _PreparedAttachment] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key: _PreparedAttachmentKey) -> _PreparedAttachment | None:
        with self._lock:
            if (value := self._entries.get(key)) is not None:
                self._entries.move_to_end(key)
            return value

    def remember(self, key: _PreparedAttachmentKey, value: _PreparedAttachment) -> None:
        size = len(value.data)
        if size > _PREPARED_ATTACHMENT_BYTES:
            return
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return
            while (
                self._bytes + size > _PREPARED_ATTACHMENT_BYTES
                or len(self._entries) >= _PREPARED_ATTACHMENT_ENTRIES
            ):
                _, removed = self._entries.popitem(last=False)
                self._bytes -= len(removed.data)
            self._entries[key] = value
            self._bytes += size


class AttachmentContent:
    """Read delivery metadata and canonical bytes on the appropriate Chat worker."""

    def __init__(self, store: AttachmentStore) -> None:
        self.store = store
        self._prepared_attachments = _PreparedAttachments()

    def load_record_or_none(
        self, attachment_id: str, generation_id: str | None = None
    ) -> AttachmentRecord | None:
        try:
            if generation_id is None:
                return self.store.get(attachment_id)
            return self.store.get_for_session(attachment_id, generation_id)
        except (AttachmentError, OSError) as exc:
            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
                raise AttachmentResolveError(
                    f"Failed to load attachment metadata for id '{attachment_id}'"
                ) from exc
            return None

    def _read_attachment_record(self, attachment_id: str) -> AttachmentRecord:
        try:
            return self.store.get(attachment_id)
        except Exception as exc:  # pragma: no cover - exact exception depends on store state
            raise AttachmentResolveError(
                f"Failed to load attachment metadata for id '{attachment_id}'"
            ) from exc

    def read_bytes(self, attachment_id: str) -> bytes:
        return self._read_record_bytes(self._read_attachment_record(attachment_id))

    @staticmethod
    def _read_record_bytes(record: AttachmentRecord) -> bytes:
        try:
            return Path(record.file_path).read_bytes()
        except OSError as exc:
            raise AttachmentResolveError(
                f"Failed to read attachment blob for id '{record.id}'"
            ) from exc

    def read_base64(self, attachment_id: str) -> str:
        return base64.b64encode(self.read_bytes(attachment_id)).decode("ascii")

    def _read_attachment_for_preparation(
        self,
        attachment_id: str,
        media_type: str,
        target: ImageTarget | None,
        screenshot: Screenshot = None,
    ) -> tuple[AttachmentRecord, bytes, _PreparedAttachmentKey]:
        # Metadata checks alone cannot detect read failures. Read the original
        # on every replay, including when a Windows byte-range lock is held.
        record = self._read_attachment_record(attachment_id)
        data = self._read_record_bytes(record)
        return record, data, (hashlib.sha256(data).digest(), media_type, target, screenshot)

    def read_prepared_image(
        self, attachment_id: str, media_type: str, target: ImageTarget, screenshot: Screenshot
    ) -> _PreparedAttachment:
        record, data, key = self._read_attachment_for_preparation(
            attachment_id, media_type, target, screenshot
        )
        prepared = self._prepared_attachments.get(key)
        if prepared is None:
            digest = key[0]
            image = self.store.prepared_images.prepare(record, data, digest, media_type, target)
            prepared = _PreparedAttachment(
                encode_image_data(
                    image.data,
                    screenshot is not None,
                    target.max_output_bytes,
                    original_digest=digest,
                    screenshot_target=screenshot[0] if screenshot else None,
                    screenshot_id=screenshot[1] if screenshot else None,
                ),
                image.media_type,
                image.note,
                image.original_size,
            )
            self._prepared_attachments.remember(key, prepared)
        return prepared

    def read_prepared_document(self, attachment_id: str, media_type: str) -> _PreparedAttachment:
        _, data, key = self._read_attachment_for_preparation(attachment_id, media_type, None)
        prepared = self._prepared_attachments.get(key)
        if prepared is None:
            prepared = _PreparedAttachment(base64.b64encode(data).decode("ascii"), media_type)
            self._prepared_attachments.remember(key, prepared)
        return prepared
