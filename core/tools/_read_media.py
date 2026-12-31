"""Prepare bounded media and document results for read."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from core.model_tasks import SpeechError
from core.tools import _programmatic_results as bridge
from core.tools import _read_programmatic as program
from core.tools._read_listing import _size_text
from core.tools._read_observations import _checked
from core.tools._read_pattern import render_matching_text
from core.tools._read_text import MAX_FILE_BYTES, read_position, render_text_page
from core.tools._ssh_files import FileStamp, FileTarget, SshFile
from core.tools._tool_results import with_call_note
from core.tools.arguments import optional_int
from core.tools.read_extract import (
    DocumentOpenError,
    ExtractedDocument,
    ExtractionError,
    ExtractionLimitExceededError,
    document_label,
    unreadable_document_problem,
)
from core.tools.tools import JsonObject, ToolContext, tool_failure, tool_success


@dataclass(frozen=True)
class _PreparedAudio:
    resolved: FileTarget
    label: str
    digest: bytes
    raw: bytes
    media_type: str
    # Read stamp captured before the bytes; recorded after a successful transcription.
    stamp: FileStamp | None = None


class _FileInputTooLargeError(Exception):
    """Raised when a bounded full-file consumer reaches its input ceiling."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(f"file exceeds input limit {max_bytes}")


def _read_file_bytes_with_limit(resolved: FileTarget, max_bytes: int) -> bytes:
    """Read at most one byte beyond a full-file consumer's input ceiling."""
    with resolved.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise _FileInputTooLargeError(max_bytes)
        return raw


def _attachment_input_limit(attachment_store: Any, file_size: int) -> int:
    """Run the AttachmentStore preflight and return a bounded read ceiling."""
    ensure_within_limit = getattr(attachment_store, "ensure_within_limit", None)
    if callable(ensure_within_limit):
        ensure_within_limit(file_size)
    configured_limit = getattr(attachment_store, "max_size_bytes", None)
    if (
        isinstance(configured_limit, int)
        and not isinstance(configured_limit, bool)
        and configured_limit > 0
    ):
        return configured_limit
    return max(file_size, 1)


def _media_size_problem(
    label: str, kind: str, size: int, limit: int, *, at_least: bool = False
) -> str:
    measured, maximum = _size_text(size), _size_text(limit)
    if measured == maximum:
        measured, maximum = f"{size:,} B", f"{limit:,} B"
    if at_least:
        measured = f"at least {measured}"
    alternative = {
        "image": "a resized or compressed image",
        "audio": "a shorter or compressed recording",
        "video": "a shorter or compressed video",
    }[kind]
    return (
        f"Could not read {label}: the {kind} ({measured}) exceeds the {maximum} limit. "
        f"Read {alternative} within that limit."
    )


def _read_extracted_document(
    raw: bytes,
    kind: str,
    arguments: JsonObject,
    label: str,
    *,
    extract: Callable[[bytes, str], ExtractedDocument],
    identified: bool,
    programmatic: bool,
) -> JsonObject | None:
    """Return rendered text for a PDF/Office/notebook file, or ``None`` to fall through.

    A document whose text cannot be extracted fails when its bytes are that
    document or binary (*identified*): a damaged PDF has no other readable form.
    Text that only carries a document's extension, such as invalid notebook JSON,
    returns ``None`` and reads as text. The rendered text is numbered-gutter-free
    (it is a rendering, not editable source) but still passes through the shared
    line/byte truncation. An empty extraction (e.g. a scanned PDF with no text
    layer) becomes an explicit note.
    """
    try:
        document = extract(raw, kind)
    except ExtractionLimitExceededError as error:
        return tool_failure(
            "document_too_large",
            f"Could not extract {label} ({_size_text(len(raw))} on disk): {error}. "
            "Split the document or provide a smaller copy.",
        )
    except ExtractionError as error:
        if not identified:
            return None
        recovery = (
            "Ask the user for an intact workbook."
            if kind == "xlsx" and not isinstance(error, DocumentOpenError)
            else "Report the file to the user instead of retrying."
        )
        return tool_failure(
            "document_unreadable",
            f"The text of {label} cannot be extracted. "
            f"{unreadable_document_problem(kind, error, len(raw))} {recovery}",
        )

    def success(data: JsonObject) -> JsonObject:
        result = tool_success(data)
        return with_call_note(result, document.warning) if document.warning else result

    header = f"[Extracted text from {label} ({document_label(kind)})]:"
    try:
        if arguments.get("pattern") is not None:
            page = render_matching_text(
                document.text,
                arguments,
                f"the readable part of {label}" if document.warning else label,
                prefix=f"{header}\n",
                programmatic=programmatic,
            )
            if document.warning:
                page = replace(page, search_incomplete=True)
            return success(page.data())
        if programmatic:
            return success(program.read_text(document.text, arguments))
        position = read_position(arguments)
        limit = optional_int(arguments.get("limit"), field_name="limit", minimum=1)
    except ValueError as error:
        return tool_failure("invalid_arguments", str(error))

    page = render_text_page(
        document.text,
        position.line,
        limit,
        number=False,
        start_character=position.character,
        max_bytes=MAX_FILE_BYTES - len((header + "\n").encode("utf-8")),
    )
    if not page.content.strip():
        page = replace(page, content="(no extractable text)")
    return success(page.prefixed(f"{header}\n").data())


def _read_visual_media(
    context: ToolContext,
    resolved: FileTarget,
    raw: bytes,
    media_type: str,
    media: list[JsonObject],
    label: str,
) -> JsonObject:
    """Pass the original image or video to Chat for storage and delivery."""
    if isinstance(resolved, Path):
        context.add_display_media(resolved, media_type)
    media.append(
        {
            "path": f"ssh://{resolved.files.directory.host}{resolved}"
            if isinstance(resolved, SshFile)
            else str(resolved),
            "filename": resolved.name,
            "media_type": media_type,
            "base64": base64.b64encode(raw).decode("ascii"),
        }
    )
    return tool_success(
        {"content": f"Loaded {media_type.partition('/')[0]} {label} ({media_type})."}
    )


@dataclass(frozen=True)
class _Transcript:
    text: str
    partial: bool = False


async def _read_audio(speech_service: Any, audio: _PreparedAudio) -> _Transcript | JsonObject:
    try:
        result = await speech_service.transcribe(
            audio.raw, filename=audio.resolved.name, media_type=audio.media_type
        )
    except SpeechError as error:
        return tool_failure(
            "transcription_failed",
            f"Could not transcribe {audio.label} ({_size_text(len(audio.raw))}): "
            f"{str(error).rstrip('.')}. "
            "Ask the user to check speech-to-text availability or provide a transcript.",
        )
    if not result.text.strip():
        for entries, key in ((result.segments, "text"), (result.words, "word")):
            parts = [
                text
                for entry in entries
                if isinstance(text := entry.get(key), str) and text.strip()
            ]
            if parts:
                return _Transcript("\n".join(parts), partial=True)
    return _Transcript(result.text)


def _transcription_page(
    audio: _PreparedAudio, transcript: _Transcript, arguments: JsonObject, context: ToolContext
) -> JsonObject:
    text = transcript.text
    if context.programmatic:
        try:
            data = program.read_text(text, arguments)
            if transcript.partial:
                data["partial"] = True
            return _checked(context, tool_success(data))
        except program.ReadTooLargeError:
            return bridge.result_too_large()
    if not text.strip():
        return tool_success(
            {"content": f"[No speech recognized in {audio.label} ({_size_text(len(audio.raw))}).]"}
        )
    position = read_position(arguments)
    header = f"[Transcription of {audio.label} ({audio.media_type})]:\n"
    if transcript.partial:
        header = (
            f"[Partial transcription of {audio.label} ({audio.media_type}). "
            "The provider returned fragments without a full transcript.]\n"
        )
    page = render_text_page(
        text,
        position.line,
        arguments.get("limit"),
        number=False,
        start_character=position.character,
        max_bytes=MAX_FILE_BYTES - len(header.encode("utf-8")),
    )
    return tool_success(page.prefixed(header).data())
