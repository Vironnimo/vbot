"""Prepare voice input for Session history and select its request representation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Protocol

from core.attachments import AttachmentRecord
from core.chat._attachment_content import (
    ATTACHMENT_WORKERS,
    AttachmentContent,
    AttachmentResolveError,
)
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.model_tasks import SpeechError
from core.utils.logging import get_logger
from core.utils.workers import cancel_and_wait

JsonObject = dict[str, Any]

_LOGGER = get_logger("chat.block_resolver")
AUDIO_NO_STT_REASON = "this model cannot accept audio and no speech-to-text service is available"
AUDIO_STT_FAILED_REASON = "speech-to-text could not transcribe this audio"


class SpeechTranscriber(Protocol):
    """Attachment transcription hook; `has_transcription_capacity` opts into overlap."""

    async def transcribe(self, audio: bytes, *, filename: str, media_type: str) -> Any:
        """Return an object with a ``text`` attribute for the given audio bytes."""
        ...


class AudioBlocks:
    """Use the speech service only at admission. Replay uses the stored transcription."""

    def __init__(self, content: AttachmentContent, transcriber: SpeechTranscriber | None) -> None:
        self._content = content
        self._transcriber = transcriber

    async def resolve(
        self,
        record: AttachmentRecord | None,
        filename: str,
        media_type: str,
        transcription: str | None,
        *,
        native: bool,
    ) -> tuple[JsonObject | None, str | None]:
        """Choose the payload accompanying the path note, or a fallback reason."""
        if transcription is not None:
            # The Session stores the transcript independently of the recording.
            return self._transcription_block(filename, media_type, transcription), None
        if record is None:
            return None, None
        if native:
            return {
                "type": "media",
                "base64": await ATTACHMENT_WORKERS.run(self._content.read_base64, record.id),
                "media_type": media_type,
            }, None
        reason = AUDIO_NO_STT_REASON if self._transcriber is None else AUDIO_STT_FAILED_REASON
        return None, reason

    async def transcribe(self, content: list[ContentBlock]) -> list[ContentBlock]:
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
            record = await ATTACHMENT_WORKERS.run(
                self._content.load_record_or_none, block.attachment_id
            )
            if record is None:
                return None
            if isinstance(record.transcription, str):
                return record.transcription
            if self._transcriber is None:
                return None
            blob_data = await ATTACHMENT_WORKERS.run(self._content.read_bytes, record.id)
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
        await ATTACHMENT_WORKERS.run(self._cache_transcription, record.id, text)
        return text

    def _cache_transcription(self, attachment_id: str, text: str) -> None:
        try:
            self._content.store.set_transcription(attachment_id, text)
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
