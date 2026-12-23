"""Resolve attachment-backed content blocks into provider-ready payloads."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from core.attachments import AttachmentError, AttachmentRecord, AttachmentStore
from core.attachments.images import (
    ImageConversionError,
    ImageConverter,
    ImageResolution,
    ImageTarget,
    PixelExactImageData,
    encode_image_data,
)
from core.chat._quick_chat import FrameBinder, QuickChatNote, capture_note
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.chat.errors import ChatError
from core.chat.file_mentions import file_mention_request_text
from core.model_tasks import SpeechError
from core.tools.read import render_text_file
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import BoundedWorkerPool, cancel_and_wait

JsonObject = dict[str, Any]

_LOGGER = get_logger("chat.block_resolver")
_IMAGE_WORKERS = BoundedWorkerPool(name="chat-images", max_workers=1)
# Attachment metadata, blob reads, and text renders for request building.
_ATTACHMENT_WORKERS = BoundedWorkerPool(name="chat-attachments", max_workers=2)
_PREPARED_ATTACHMENT_BYTES = 64 * 1024 * 1024
_PREPARED_ATTACHMENT_ENTRIES = 512

_VISION_UNAVAILABLE_REASON = (
    "this model has no vision capability, so the image itself cannot be shown"
)
_AUDIO_NO_STT_REASON = "this model cannot accept audio and no speech-to-text service is available"
_AUDIO_STT_FAILED_REASON = "speech-to-text could not transcribe this audio"
_UNSUPPORTED_MEDIA_REASON = "this media type cannot be shown to the model directly"
# In a local Run the Agent can still use the stored file when native delivery fails.
_LOCAL_FALLBACK = {
    _VISION_UNAVAILABLE_REASON: "; only the stored file path is provided",
    _AUDIO_NO_STT_REASON: ", so only the stored file path is provided",
    _AUDIO_STT_FAILED_REASON: ", so only the stored file path is provided",
    _UNSUPPORTED_MEDIA_REASON: ", so only the stored file path is provided",
}


class SpeechTranscriber(Protocol):
    """Attachment transcription hook; `has_transcription_capacity` opts into overlap."""

    async def transcribe(self, audio: bytes, *, filename: str, media_type: str) -> Any:
        """Return an object with a ``text`` attribute for the given audio bytes."""
        ...


class AttachmentResolveError(ChatError):
    """Raised when an attachment blob cannot be loaded for content resolution."""


@dataclass(frozen=True)
class _ResolvedBlocks:
    """Content blocks already resolved while expanding text attachments."""

    blocks: list[JsonObject]


@dataclass(frozen=True)
class _PreparedAttachment:
    data: str
    media_type: str
    note: str | None = None
    original_size: tuple[int, int] | None = None


# A screenshot without correlation fields still requires exact pixels.
type _Screenshot = tuple[str | None, str | None] | None
type _PreparedAttachmentKey = tuple[bytes, str, ImageTarget | None, _Screenshot]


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


class ContentBlockResolver:
    """Resolve canonical content blocks into provider-facing request parts.

    Attachment metadata and blob reads never run on the Event Loop: native media
    reads its files on the ``chat-attachments`` worker pool before image
    conversion or speech-to-text continue on the loop.
    """

    def __init__(
        self,
        attachment_store: AttachmentStore,
        *,
        transcriber: SpeechTranscriber | None = None,
    ) -> None:
        self._attachment_store = attachment_store
        self._transcriber = transcriber
        self._prepared_attachments = _PreparedAttachments()
        self._server_files = True
        self._quick_chat: FrameBinder | None = None

    @property
    def attachment_store(self) -> AttachmentStore:
        """The Session's original-file store for both input and output attachments."""
        return self._attachment_store

    @property
    def max_image_bytes(self) -> int:
        """Keep prepared copies within the configured attachment byte ceiling."""
        return self._attachment_store.max_size_bytes

    async def store_tool_media(self, media: list[JsonObject]) -> list[JsonObject]:
        """Keep loaded Tool images and videos as attachments for later requests.

        Replace the in-memory data with a compact reference, keeping its correlation
        fields. If storage fails the original is available only for the active Run.
        """
        stored: list[JsonObject] = []
        for item in media:
            if "base64" not in item:
                stored.append(item)
                continue
            try:
                raw = await _ATTACHMENT_WORKERS.run(base64.b64decode, item["base64"])
                record = await self._attachment_store.store_async(item["filename"], raw)
            except Exception as exc:
                _LOGGER.warning(
                    "Tool media kept for the current Run only: cannot store it (error_type=%s)",
                    type(exc).__name__,
                )
                stored.append(item)
                continue
            reference = {
                key: value
                for key, value in item.items()
                if key not in {"base64", "path", "filename", "media_type"}
            }
            reference.update(
                attachment_id=record.id,
                filename=record.filename,
                media_type=record.media_type,
            )
            stored.append(reference)
        return stored

    async def resolve_messages(
        self,
        messages: list[JsonObject],
        *,
        generation_id: str | None,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
        server_files: bool = True,
        quick_chat: FrameBinder | None = None,
    ) -> list[JsonObject]:
        """Return a new message list with user content blocks resolved.

        ``generation_id`` is the receiving delivery folder: a restricted Session
        generation or a shared full-access scope.

        ``input_modalities`` is what the *model* can consume; ``wire_media_types``
        is what the chosen *adapter*'s wire can carry. An attachment goes native
        on their intersection and otherwise degrades by per-modality policy. Every
        turn resolves the same way, so a turn renders byte-identically in every
        later request and the prompt cache survives new Runs; audio uses the
        transcription its block carries (:meth:`transcribe_audio`). The resolver
        holds no provider format knowledge - it only intersects the two sets it
        is handed.
        """
        # The same resolver serves concurrent Sessions. Path presentation and
        # window references are request-local, the store and image cache shared.
        renderer = self
        if not server_files or quick_chat is not None:
            renderer = copy(self)
            renderer._server_files = server_files
            renderer._quick_chat = quick_chat
        resolved_messages: list[JsonObject] = []
        for message in messages:
            content = message.get("content")
            if message.get("role") != "user" or not isinstance(content, list):
                resolved_messages.append(dict(message))
                continue
            if generation_id is None:
                raise AttachmentResolveError("Attachment delivery requires a bound Session")
            resolved_messages.append(
                {
                    **message,
                    "content": await renderer._resolve_content(
                        content,
                        generation_id=generation_id,
                        input_modalities=input_modalities,
                        wire_media_types=wire_media_types,
                        max_image_bytes=max_image_bytes,
                        image_resolution=image_resolution,
                    ),
                }
            )
        return resolved_messages

    async def _resolve_content(
        self,
        content: list[Any],
        *,
        generation_id: str,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        max_image_bytes: int | None,
        image_resolution: ImageResolution | None,
    ) -> list[JsonObject]:
        parts = await _ATTACHMENT_WORKERS.run(self._expand_text_attachments, content, generation_id)
        resolved_content: list[JsonObject] = []
        for part in parts:
            if isinstance(part, _ResolvedBlocks):
                resolved_content.extend(part.blocks)
                continue
            resolved_content.extend(
                await self._resolve_block(
                    part,
                    generation_id=generation_id,
                    input_modalities=input_modalities,
                    wire_media_types=wire_media_types,
                    max_image_bytes=max_image_bytes,
                    image_resolution=image_resolution,
                )
            )
        return resolved_content

    def _expand_text_attachments(
        self, content: list[Any], generation_id: str
    ) -> list[_ResolvedBlocks | Any]:
        """Resolve text attachments in turn order; keep every other block as is. Blocking.

        A text attachment renders the same on every turn. Its full text, which
        older conversations persisted right after it, is dropped.
        """
        parts: list[_ResolvedBlocks | Any] = []
        block_index = 0
        while block_index < len(content):
            block = content[block_index]
            if self._is_text_attachment_block(block):
                attachment_blocks, raw = self._resolve_text_attachment_block(block, generation_id)
                parts.append(_ResolvedBlocks(attachment_blocks))
                if raw is not None and block_index + 1 < len(content):
                    following_block = content[block_index + 1]
                    if self._is_duplicate_attachment_text(following_block, raw):
                        block_index += 2
                        continue
                block_index += 1
                continue
            parts.append(block)
            block_index += 1
        return parts

    async def _resolve_block(
        self,
        block: Any,
        *,
        generation_id: str,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
    ) -> list[JsonObject]:
        if not isinstance(block, dict):
            raise ChatError("content blocks must be objects")

        block_type = block.get("type")
        if block_type in {"text", "file_mention"}:
            return self._resolve_text_block(block)
        if block_type == "media":
            return await self._resolve_media_block(
                block,
                generation_id=generation_id,
                input_modalities=input_modalities,
                wire_media_types=wire_media_types,
                max_image_bytes=max_image_bytes,
                image_resolution=image_resolution,
            )
        if block_type == "file":
            return await _ATTACHMENT_WORKERS.run(
                self._resolve_file_block, block, input_modalities, wire_media_types, generation_id
            )
        raise ChatError(f"unsupported content block type: {block_type}")

    def _resolve_text_block(self, block: JsonObject) -> list[JsonObject]:
        if block.get("type") == "file_mention":
            # A durable send-time snapshot: rendered the same on every turn, so
            # replayed history stays byte-identical (prompt-cache friendly).
            return [{"type": "text", "text": file_mention_request_text(block)}]
        return [{"type": "text", "text": self._require_string(block, "text")}]

    async def _resolve_media_block(
        self,
        block: JsonObject,
        *,
        generation_id: str,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
    ) -> list[JsonObject]:
        attachment_id = self._require_string(block, "attachment_id")
        filename = self._require_string(block, "filename")
        media_type = self._require_string(block, "media_type")

        record = await _ATTACHMENT_WORKERS.run(
            self._load_record_or_none, attachment_id, generation_id
        )
        if media_type.startswith("image/"):
            source = block.get("quick_chat")
            reference = self._optional_positive_integer(block, "image_reference")
            if (
                source
                and reference
                and self._quick_chat
                and source.get("receipt")
                and source.get("computer_id")
                and record
                and record.media_type == media_type == "image/png"
                and "image" in input_modalities
                and {"image/png", "image/webp"}.intersection(wire_media_types)
            ):
                bound = await self._quick_chat_image(
                    self._quick_chat,
                    source,
                    reference,
                    record,
                    filename,
                    wire_media_types,
                    max_image_bytes,
                )
                if bound is not None:
                    return bound
            blocks = await self._resolve_image_block(
                record,
                filename,
                media_type,
                reference,
                screenshot=self._screenshot(block),
                input_modalities=input_modalities,
                wire_media_types=wire_media_types,
                max_image_bytes=max_image_bytes,
                image_resolution=image_resolution,
            )
            if source:
                blocks[-1]["text"] += "\n" + capture_note(source)
            return blocks
        if media_type.startswith("audio/"):
            return await self._resolve_audio_block(
                record,
                filename,
                media_type,
                self._optional_string(block, "transcription"),
                input_modalities=input_modalities,
                wire_media_types=wire_media_types,
            )
        if media_type.startswith("video/"):
            if record is None:
                return [self._record_path_note("Video", None, filename, media_type)]
            return await _ATTACHMENT_WORKERS.run(
                self._resolve_video,
                filename,
                media_type,
                record.file_path if self._server_files else None,
                input_modalities,
                wire_media_types,
                lambda: self._read_attachment_base64(record.id),
            )

        # An unexpected media prefix cannot be shown natively — hand over the file
        # path rather than aborting the run.
        return [
            self._record_path_note(
                "Media", record, filename, media_type, reason=_UNSUPPORTED_MEDIA_REASON
            )
        ]

    async def _quick_chat_image(
        self,
        binder: FrameBinder,
        source: dict[str, str],
        reference: int,
        record: AttachmentRecord,
        filename: str,
        wire_media_types: frozenset[str],
        max_image_bytes: int | None,
    ) -> list[JsonObject] | None:
        """Publish only a usable, exact copy. Otherwise send an ordinary user image."""
        target = ImageTarget.for_screenshot(
            wire_media_types,
            max_output_bytes=min(self.max_image_bytes, max_image_bytes)
            if max_image_bytes is not None
            else self.max_image_bytes,
        )
        try:
            prepared = await _IMAGE_WORKERS.run(
                self._read_prepared_image, record.id, record.media_type, target, (None, None)
            )
        except ImageConversionError:
            return None
        data = prepared.data
        assert (
            isinstance(data, PixelExactImageData)
            and data.original_digest
            and prepared.original_size
        )
        frame = await binder.bind(source, reference, data.original_digest, prepared.original_size)
        if frame is None:
            return None
        # The prepared bytes can be shared across Sessions, their references cannot.
        pixels = PixelExactImageData(
            data,
            data.max_output_bytes,
            data.original_digest,
            frame.get("screenshot_target"),
            frame.get("screenshot_id"),
        )
        note = self._record_path_note(_image_label(reference), record, filename, record.media_type)
        note["text"] += "\n" + capture_note(source, frame)
        if pixels.screenshot_id:
            tagged = QuickChatNote(note["text"])
            tagged.screenshot_id = pixels.screenshot_id
            note["text"] = tagged
        return [{"type": "media", "base64": pixels, "media_type": prepared.media_type}, note]

    @staticmethod
    async def resolve_tool_media(
        media: JsonObject,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        converter: ImageConverter,
        *,
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
        server_files: bool = True,
    ) -> list[JsonObject]:
        """Render unstored Tool media without attachment or file I/O."""
        media_type = media["media_type"]
        path = media["path"] if server_files else None
        if media_type.startswith("video/"):
            return ContentBlockResolver._resolve_video(
                media["filename"],
                media_type,
                path,
                input_modalities,
                wire_media_types,
                lambda: media["base64"],
            )
        encoded = media["base64"]
        reason = _VISION_UNAVAILABLE_REASON if "image" not in input_modalities else None
        prepared = None
        if "image" in input_modalities:
            screenshot = ContentBlockResolver._screenshot(media)
            preserve_pixels = screenshot is not None
            try:
                raw = await _IMAGE_WORKERS.run(base64.b64decode, encoded)
                prepared = await converter.convert(
                    raw,
                    media_type,
                    ImageTarget.for_chat(
                        wire_media_types,
                        max_output_bytes=max_image_bytes,
                        resolution=image_resolution,
                        preserve_pixels=preserve_pixels,
                    ),
                )
                if prepared.data is not raw or preserve_pixels:
                    encoded = await _IMAGE_WORKERS.run(
                        encode_image_data,
                        prepared.data,
                        preserve_pixels,
                        max_image_bytes,
                        screenshot_target=screenshot[0] if screenshot else None,
                        screenshot_id=screenshot[1] if screenshot else None,
                    )
                reason = prepared.note
            except ImageConversionError as exc:
                reason = str(exc)
        note = ContentBlockResolver._file_path_note(
            "Image",
            media["filename"],
            media["media_type"],
            path,
            reason=reason,
        )
        if prepared is None:
            return [note]
        return [{"type": "media", "base64": encoded, "media_type": prepared.media_type}, note]

    async def _resolve_image_block(
        self,
        record: AttachmentRecord | None,
        filename: str,
        media_type: str,
        image_reference: int | None,
        *,
        screenshot: _Screenshot,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
    ) -> list[JsonObject]:
        image_label = _image_label(image_reference)
        # A current-turn image to a model that cannot see degrades to a path note
        # explaining why, instead of aborting the run — a channel run would
        # otherwise fail on any inbound image.
        if "image" not in input_modalities:
            return [
                self._record_path_note(
                    image_label,
                    record,
                    filename,
                    media_type,
                    reason=_VISION_UNAVAILABLE_REASON,
                )
            ]

        if not any(kind.startswith("image/") for kind in wire_media_types):
            return [
                self._record_path_note(
                    image_label,
                    record,
                    filename,
                    media_type,
                    reason=_UNSUPPORTED_MEDIA_REASON,
                )
            ]

        if record is None:
            # A turn stays in every later request, so a removed blob must degrade
            # to a note there instead of failing each later Run.
            return [self._record_path_note(image_label, record, filename, media_type)]
        target = ImageTarget.for_chat(
            wire_media_types,
            resolution=image_resolution,
            preserve_pixels=screenshot is not None,
            max_output_bytes=min(self.max_image_bytes, max_image_bytes)
            if max_image_bytes is not None
            else self.max_image_bytes,
        )
        try:
            prepared = await _IMAGE_WORKERS.run(
                self._read_prepared_image, record.id, media_type, target, screenshot
            )
        except ImageConversionError as exc:
            return [
                self._record_path_note(image_label, record, filename, media_type, reason=str(exc))
            ]
        native_block = {
            "type": "media",
            "base64": prepared.data,
            "media_type": prepared.media_type,
        }
        # The native image rides with a path note so the agent also holds a handle to
        # the original file (e.g. to forward it), not only the pixels.
        return [
            native_block,
            self._record_path_note(image_label, record, filename, media_type, reason=prepared.note),
        ]

    @staticmethod
    def _resolve_video(
        filename: str,
        media_type: str,
        path: str | None,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        load: Callable[[], str],
    ) -> list[JsonObject]:
        """Only load an original video for a route that accepts its exact type."""
        supported = "video" in input_modalities and media_type in wire_media_types
        note = ContentBlockResolver._file_path_note(
            "Video",
            filename,
            media_type,
            path,
            reason=None if supported else _UNSUPPORTED_MEDIA_REASON,
        )
        if not supported:
            return [note]
        return [{"type": "media", "base64": load(), "media_type": media_type}, note]

    async def _resolve_audio_block(
        self,
        record: AttachmentRecord | None,
        filename: str,
        media_type: str,
        transcription: str | None,
        *,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
    ) -> list[JsonObject]:
        if transcription is not None:
            # The Session stores the transcript independently of the recording.
            return [
                self._transcription_block(filename, media_type, transcription),
                self._record_path_note("Audio", record, filename, media_type),
            ]

        if record is None:
            return [self._record_path_note("Audio", record, filename, media_type)]

        if "audio" in input_modalities and media_type in wire_media_types:
            native_block = {
                "type": "media",
                "base64": await _ATTACHMENT_WORKERS.run(self._read_attachment_base64, record.id),
                "media_type": media_type,
            }
            return [
                native_block,
                self._record_path_note("Audio", record, filename, media_type),
            ]

        # Speech-to-text ran before the message was persisted; without its
        # result the Model keeps the path to route the audio elsewhere.
        reason = _AUDIO_NO_STT_REASON if self._transcriber is None else _AUDIO_STT_FAILED_REASON
        return [self._record_path_note("Audio", record, filename, media_type, reason=reason)]

    async def transcribe_audio(self, content: str | list[ContentBlock]) -> str | list[ContentBlock]:
        """Return *content* with every audio block carrying its speech-to-text.

        Chat calls this before it persists a user message, so the transcription
        becomes part of Session history: accessors show it, search finds it and
        every request renders it. A block that already carries a transcription
        keeps it, and an attachment transcribed before reuses its cached text.
        No speech-to-text service, an unreadable attachment, a speech-to-text
        error or an empty result leaves the block without one; the input is
        never refused.
        """
        if isinstance(content, str):
            return content
        copies: dict[str, list[tuple[int, MediaBlock]]] = {}
        for index, block in enumerate(content):
            if (
                isinstance(block, MediaBlock)
                and block.media_type.startswith("audio/")
                and block.transcription is None
            ):
                copies.setdefault(block.attachment_id, []).append((index, block))
        if not copies:
            return content

        transcribed = list(content)
        pending = iter(copies.values())
        in_flight: set[asyncio.Event] = set()

        async def transcribe_pending() -> None:
            for occurrences in pending:
                text = await self._audio_transcription(occurrences[0][1], in_flight)
                if text is not None:
                    for index, original in occurrences:
                        transcribed[index] = replace(original, transcription=text)

        if len(copies) == 1:
            await transcribe_pending()
        else:
            # Two workers claim distinct attachments before reading their blobs.
            # Speech admission and per-engine serialization still apply to each.
            workers = [asyncio.create_task(transcribe_pending()) for _ in range(2)]
            try:
                async for completed in asyncio.as_completed(workers):
                    completed.result()
            except BaseException:
                await cancel_and_wait(*workers)
                raise
        return transcribed

    async def _audio_transcription(
        self, block: MediaBlock, in_flight: set[asyncio.Event]
    ) -> str | None:
        try:
            record = await _ATTACHMENT_WORKERS.run(self._load_record_or_none, block.attachment_id)
        except AttachmentResolveError as exc:
            _LOGGER.warning("Cannot read audio %s for speech-to-text: %s", block.filename, exc)
            return None
        if record is None:
            return None
        if isinstance(record.transcription, str):
            return record.transcription
        if self._transcriber is None:
            return None
        try:
            blob_data = await _ATTACHMENT_WORKERS.run(self._read_attachment_bytes, record.id)
        except AttachmentResolveError as exc:
            _LOGGER.warning("Cannot read audio %s for speech-to-text: %s", block.filename, exc)
            return None

        # With two workers there is at most one sibling in speech admission.
        # Wait only for this input's own slot; unrelated overload keeps its usual fallback.
        if in_flight and not getattr(self._transcriber, "has_transcription_capacity", False):
            await next(iter(in_flight)).wait()
        done = asyncio.Event()
        in_flight.add(done)
        try:
            result = await self._transcriber.transcribe(
                blob_data, filename=block.filename, media_type=block.media_type
            )
        except SpeechError as exc:
            _LOGGER.warning(
                "Speech-to-text failed for audio %s (%s): %s",
                block.filename,
                block.media_type,
                exc,
            )
            return None
        finally:
            in_flight.remove(done)
            done.set()

        text = getattr(result, "text", None)
        if not isinstance(text, str) or not text.strip():
            _LOGGER.warning(
                "Speech-to-text produced no text for audio %s (%s)",
                block.filename,
                block.media_type,
            )
            return None
        await _ATTACHMENT_WORKERS.run(self._cache_transcription, record.id, text)
        return text

    def _cache_transcription(self, attachment_id: str, text: str) -> None:
        try:
            self._attachment_store.set_transcription(attachment_id, text)
        except Exception as exc:
            _LOGGER.warning(
                "Could not cache transcription for attachment %s: %s", attachment_id, exc
            )

    @staticmethod
    def _transcription_block(filename: str, media_type: str, transcription: str) -> JsonObject:
        return {
            "type": "text",
            "text": (
                f"[Audio attachment {filename} ({media_type}) — automatic transcription, "
                f"may contain recognition errors]:\n{transcription}"
            ),
        }

    def _record_path_note(
        self,
        label: str,
        record: AttachmentRecord | None,
        filename: str,
        media_type: str,
        *,
        reason: str | None = None,
    ) -> JsonObject:
        if record is None:
            return {
                "type": "text",
                "text": f"[{label}: {filename} ({media_type}) — file no longer available]",
            }
        return self._file_path_note(
            label,
            filename,
            media_type,
            record.file_path if self._server_files else None,
            reason=reason,
        )

    @staticmethod
    def _file_path_note(
        label: str, filename: str, media_type: str, path: str | None, *, reason: str | None = None
    ) -> JsonObject:
        if path is None:
            suffix = f" — {reason}" if reason else ""
            return {"type": "text", "text": f"[{label}: {filename} ({media_type}){suffix}]"}
        reason_prefix = f"{reason}{_LOCAL_FALLBACK.get(reason, '')} — " if reason else ""
        note_text = (
            f"[{label}: {filename} ({media_type}) — {reason_prefix}Path: {model_path(path)}]"
        )
        return {"type": "text", "text": note_text}

    def _resolve_file_block(
        self,
        block: JsonObject,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        generation_id: str,
    ) -> list[JsonObject]:
        """Resolve a file block, natively when Model and wire accept it. Blocking."""
        attachment_id = self._require_string(block, "attachment_id")
        filename = self._require_string(block, "filename")
        media_type = self._require_string(block, "media_type")

        modality = "pdf" if media_type == "application/pdf" else "file"
        native = (
            not media_type.startswith("text/")
            and modality in input_modalities
            and media_type in wire_media_types
        )
        record = self._load_record_or_none(attachment_id, generation_id)
        note = self._record_path_note("File", record, filename, media_type)
        if native and record is not None:
            document_block = {
                "type": "document",
                "base64": self._read_prepared_document(attachment_id, media_type).data,
                "media_type": media_type,
                "filename": filename,
            }
            # The native document rides with a path note so the agent also holds a
            # handle to the original file, not only the parsed document.
            return [
                document_block,
                note,
            ]

        # Not native (text or an unsupported model/wire): the path note keeps the
        # blob openable with the read tool and forwardable as a file.
        return [note]

    def _resolve_text_attachment_block(
        self, block: JsonObject, generation_id: str
    ) -> tuple[list[JsonObject], bytes | None]:
        """Render a text attachment through the read tool's shared text renderer.

        The file block remains the sole persisted representation. This keeps a
        complete source file out of session history while preserving the exact
        bounded initial read that an agent gets from the ``read`` tool.
        """
        attachment_id = self._require_string(block, "attachment_id")
        filename = self._require_string(block, "filename")
        media_type = self._require_string(block, "media_type")
        record = self._load_record_or_none(attachment_id, generation_id)
        path_note = self._record_path_note("File", record, filename, media_type)
        if record is None:
            return [path_note], None
        raw = self._read_attachment_bytes(attachment_id)

        content = render_text_file(raw)
        rendered = [path_note]
        if content:
            rendered.append({"type": "text", "text": content})
        return rendered, raw

    @staticmethod
    def _is_text_attachment_block(block: Any) -> bool:
        return (
            isinstance(block, dict)
            and block.get("type") == "file"
            and isinstance(block.get("media_type"), str)
            and block["media_type"].startswith("text/")
        )

    @staticmethod
    def _is_duplicate_attachment_text(block: Any, raw: bytes) -> bool:
        """Recognize the former file-reference-plus-full-text representation.

        Exact duplicate content is never meaningful as a second block. Omitting it
        on request assembly immediately bounds already-persisted conversations,
        while text that merely follows a file attachment remains intact.
        """
        if not isinstance(block, dict) or block.get("type") != "text":
            return False
        text = block.get("text")
        return isinstance(text, str) and text.encode("utf-8") == raw

    def _load_record_or_none(
        self, attachment_id: str, generation_id: str | None = None
    ) -> AttachmentRecord | None:
        try:
            if generation_id is None:
                return self._attachment_store.get(attachment_id)
            return self._attachment_store.get_for_session(attachment_id, generation_id)
        except (AttachmentError, OSError) as exc:
            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
                raise AttachmentResolveError(
                    f"Failed to load attachment metadata for id '{attachment_id}'"
                ) from exc
            return None

    def _read_attachment_record(self, attachment_id: str) -> AttachmentRecord:
        try:
            return self._attachment_store.get(attachment_id)
        except Exception as exc:  # pragma: no cover - exact exception depends on store state
            raise AttachmentResolveError(
                f"Failed to load attachment metadata for id '{attachment_id}'"
            ) from exc

    def _read_attachment_bytes(self, attachment_id: str) -> bytes:
        return self._read_record_bytes(self._read_attachment_record(attachment_id))

    @staticmethod
    def _read_record_bytes(record: AttachmentRecord) -> bytes:
        try:
            return Path(record.file_path).read_bytes()
        except OSError as exc:
            raise AttachmentResolveError(
                f"Failed to read attachment blob for id '{record.id}'"
            ) from exc

    def _read_attachment_base64(self, attachment_id: str) -> str:
        return base64.b64encode(self._read_attachment_bytes(attachment_id)).decode("ascii")

    def _read_attachment_for_preparation(
        self,
        attachment_id: str,
        media_type: str,
        target: ImageTarget | None,
        screenshot: _Screenshot = None,
    ) -> tuple[AttachmentRecord, bytes, _PreparedAttachmentKey]:
        # Metadata checks alone cannot detect read failures. Read the original
        # on every replay, including when a Windows byte-range lock is held.
        record = self._read_attachment_record(attachment_id)
        data = self._read_record_bytes(record)
        return record, data, (hashlib.sha256(data).digest(), media_type, target, screenshot)

    def _read_prepared_image(
        self, attachment_id: str, media_type: str, target: ImageTarget, screenshot: _Screenshot
    ) -> _PreparedAttachment:
        record, data, key = self._read_attachment_for_preparation(
            attachment_id, media_type, target, screenshot
        )
        prepared = self._prepared_attachments.get(key)
        if prepared is None:
            digest = key[0]
            image = self._attachment_store.prepared_images.prepare(
                record, data, digest, media_type, target
            )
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

    def _read_prepared_document(self, attachment_id: str, media_type: str) -> _PreparedAttachment:
        _, data, key = self._read_attachment_for_preparation(attachment_id, media_type, None)
        prepared = self._prepared_attachments.get(key)
        if prepared is None:
            prepared = _PreparedAttachment(base64.b64encode(data).decode("ascii"), media_type)
            self._prepared_attachments.remember(key, prepared)
        return prepared

    @staticmethod
    def _screenshot(block: JsonObject) -> _Screenshot:
        if block.get("preserve_pixels") is not True:
            return None
        return (
            ContentBlockResolver._optional_string(block, "screenshot_target"),
            ContentBlockResolver._optional_string(block, "screenshot_id"),
        )

    @staticmethod
    def _require_string(data: JsonObject, key: str) -> str:
        value = data.get(key)
        if not isinstance(value, str):
            raise ChatError(f"content block field '{key}' must be a string")
        return value

    @staticmethod
    def _optional_string(data: JsonObject, key: str) -> str | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ChatError(f"content block field '{key}' must be a string")
        return value

    @staticmethod
    def _optional_positive_integer(data: JsonObject, key: str) -> int | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ChatError(f"content block field '{key}' must be a positive integer")
        return value


def _image_label(image_reference: int | None) -> str:
    return f"Image {image_reference}" if image_reference is not None else "Image"
