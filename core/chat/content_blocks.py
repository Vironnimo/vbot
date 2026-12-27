"""Canonical content block primitives for attachment-aware user messages."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from core.attachments import AttachmentError, canonical_extension_for_media_type
from core.secrets.agent_secrets import SecretMasker
from core.utils.errors import VBotError
from core.utils.ids import is_safe_id
from core.utils.timestamps import canonical_timestamp


def direct_inputs_suffix(input_modalities: frozenset[str], wire_media_types: frozenset[str]) -> str:
    """Describe the inputs Chat can deliver directly on one resolved Model route."""
    kinds: set[str] = set()
    documents: set[str] = set()
    for mime in wire_media_types:
        family = mime.partition("/")[0]
        try:
            extension = canonical_extension_for_media_type(mime)
        except AttachmentError:
            # Chat cannot deliver this format as an attachment.
            continue
        if family in {"image", "audio", "video"} and family in input_modalities:
            kinds.add(family)
        elif mime == "application/pdf" and "pdf" in input_modalities:
            kinds.add("pdf")
        elif family == "application" and mime != "application/pdf" and "file" in input_modalities:
            documents.add(extension.removeprefix(".").upper())

    labels = ["text"]
    for kind, label in (
        ("image", "images"),
        ("audio", "audio"),
        ("video", "video"),
        ("pdf", "PDFs"),
    ):
        if kind in kinds:
            labels.append(label)
    return f" (direct inputs: {', '.join([*labels, *sorted(documents)])})"


class ContentBlockError(VBotError):
    """Raised when content blocks cannot be serialized or parsed."""


_WINDOW_LABEL_LIMITS = {"computer": 256, "app": 256, "title": 1024, "process": 256}


def quick_chat_labels(source: dict[str, str]) -> dict[str, str]:
    """Only capture-time observations belong in prose or historical quotes."""
    return {key: source[key] for key in (*_WINDOW_LABEL_LIMITS, "captured_at") if source.get(key)}


@dataclass(frozen=True)
class TextBlock:
    """Plain text content block."""

    type: Literal["text"]
    text: str


@dataclass(frozen=True)
class MediaBlock:
    """Attachment-backed media block (image/audio/video families)."""

    type: Literal["media"]
    attachment_id: str
    filename: str
    media_type: str
    # Assigned by Chat when an image enters a Session. This is a durable
    # conversation reference, not a filename or a storage address.
    image_reference: int | None = None
    # Speech-to-text of an audio block, written by Chat before the message is
    # persisted, so history, search and accessors carry what was said.
    transcription: str | None = None
    # One Desktop Quick Chat capture. Its labels are untrusted attachment data.
    # The opaque receipt is for verification by the native Computer Use target.
    quick_chat: dict[str, str] | None = field(default=None, hash=False, repr=False)


@dataclass(frozen=True)
class FileBlock:
    """Attachment-backed non-media file block."""

    type: Literal["file"]
    attachment_id: str
    filename: str
    media_type: str
    # Optional preview hint for declared text. The stored type remains byte-sniffed.
    text_encoding: str | None = None


def attachment_text_encoding(label: str) -> str:
    """Accept common, deterministic character sets, not arbitrary Python codecs."""
    if len(label) <= 64 and re.fullmatch(r"[\w.-]+", label, re.ASCII):
        try:
            name = codecs.lookup(label).name
        except LookupError, ValueError, OverflowError:
            return "unsupported"
        if re.fullmatch(
            r"ascii|utf-8(-sig)?|utf-(16|32)(-[bl]e)?|iso8859-\d+|cp\d+|koi8-[ru]|"
            r"shift_jis|euc_(jp|kr)|big5|gb(2312|k|18030)|iso2022_jp",
            name,
        ):
            return name
    return "unsupported"


# Snapshot outcomes for a file the user referenced with an ``@``-mention:
# ``inlined`` carries the file content, the others degrade to a reference note.
FILE_MENTION_STATUSES = ("inlined", "too_large", "not_text", "missing", "unreadable")


@dataclass(frozen=True)
class FileMentionBlock:
    """Send-time snapshot of a file the user referenced with an ``@``-mention.

    ``path`` is the path as mentioned (resolved against the session cwd),
    ``text`` is the file content snapshot and is present exactly when
    ``status == "inlined"``. The snapshot is durable: replaying history always
    shows the file as it was when the user sent the message.
    """

    type: Literal["file_mention"]
    path: str
    status: str
    text: str | None
    size_bytes: int | None


ContentBlock = TextBlock | MediaBlock | FileBlock | FileMentionBlock


def masked_content(
    content: str | list[ContentBlock], masker: SecretMasker
) -> str | list[ContentBlock]:
    """User input with every known Secret value replaced by its reference.

    Covers typed text, transcribed audio, Quick Chat window labels and
    ``@``-mention snapshots before they reach Session history or a Provider.
    """
    if isinstance(content, str):
        return masker.mask(content)
    if not masker and not any(isinstance(b, MediaBlock) and b.quick_chat for b in content):
        return content
    return [_masked_block(block, masker) for block in content]


def _masked_block(block: ContentBlock, masker: SecretMasker) -> ContentBlock:
    if isinstance(block, TextBlock):
        return replace(block, text=masker.mask(block.text))
    if isinstance(block, MediaBlock):
        capture = block.quick_chat
        if capture:
            # Window titles can contain credentials. Redact even newly recognized
            # keys without granting them to the Agent or modifying native proofs.
            capture = dict(capture)
            for name, limit in _WINDOW_LABEL_LIMITS.items():
                capture[name] = masker.mask_unbound(capture[name])[:limit]
        return replace(
            block,
            filename=masker.mask(block.filename),
            media_type=masker.mask(block.media_type),
            transcription=masker.mask(block.transcription) if block.transcription else None,
            quick_chat=capture,
        )
    if isinstance(block, FileBlock):
        return replace(
            block, filename=masker.mask(block.filename), media_type=masker.mask(block.media_type)
        )
    return replace(
        block,
        path=masker.mask(block.path),
        text=masker.mask(block.text) if block.text is not None else None,
    )


def content_block_to_dict(block: ContentBlock) -> dict[str, Any]:
    """Serialize one content block to a canonical JSON-compatible object."""
    if isinstance(block, TextBlock):
        return {
            "type": "text",
            "text": block.text,
        }

    if isinstance(block, MediaBlock):
        payload: dict[str, Any] = {
            "type": "media",
            "attachment_id": block.attachment_id,
            "filename": block.filename,
            "media_type": block.media_type,
        }
        if block.image_reference is not None:
            payload["image_reference"] = block.image_reference
        if block.transcription is not None:
            payload["transcription"] = block.transcription
        if block.quick_chat is not None:
            payload["quick_chat"] = dict(block.quick_chat)
        return payload

    if isinstance(block, FileBlock):
        payload = {
            "type": "file",
            "attachment_id": block.attachment_id,
            "filename": block.filename,
            "media_type": block.media_type,
        }
        if block.text_encoding is not None:
            payload["text_encoding"] = block.text_encoding
        return payload

    if isinstance(block, FileMentionBlock):
        return {
            "type": "file_mention",
            "path": block.path,
            "status": block.status,
            "text": block.text,
            "size_bytes": block.size_bytes,
        }

    raise ContentBlockError(f"unsupported content block type: {type(block).__name__}")


def content_block_from_dict(data: dict[str, Any]) -> ContentBlock:
    """Parse one canonical content block object."""
    block_type = _require_string(data, "type")

    if block_type == "text":
        return TextBlock(type="text", text=_require_string(data, "text"))

    if block_type == "media":
        media_type = _require_string(data, "media_type")
        return MediaBlock(
            type="media",
            attachment_id=_require_string(data, "attachment_id"),
            filename=_require_string(data, "filename"),
            media_type=media_type,
            image_reference=_optional_positive_integer(data, "image_reference"),
            transcription=_optional_non_empty_string(data, "transcription"),
            quick_chat=_quick_chat_from_dict(data["quick_chat"], media_type)
            if "quick_chat" in data
            else None,
        )

    if block_type == "file":
        return FileBlock(
            type="file",
            attachment_id=_require_string(data, "attachment_id"),
            filename=_require_string(data, "filename"),
            media_type=_require_string(data, "media_type"),
            text_encoding=attachment_text_encoding(_require_string(data, "text_encoding"))
            if "text_encoding" in data
            else None,
        )

    if block_type == "file_mention":
        return _file_mention_from_dict(data)

    raise ContentBlockError(f"unknown content block type: {block_type}")


def _quick_chat_from_dict(value: object, media_type: str) -> dict[str, str]:
    if media_type != "image/png" or not isinstance(value, dict):
        raise ContentBlockError("quick_chat requires a window description on a PNG image")
    capture = {}
    for name, limit in _WINDOW_LABEL_LIMITS.items():
        label = _require_string(value, name)
        if len(label) > limit or (name == "computer" and not label.strip()):
            raise ContentBlockError(f"invalid quick_chat.{name}")
        capture[name] = label
    captured_at = _require_string(value, "captured_at")
    if len(captured_at) > 40:
        raise ContentBlockError("invalid quick_chat.captured_at")
    try:
        capture["captured_at"] = canonical_timestamp(captured_at)
    except ValueError as exc:
        raise ContentBlockError("quick_chat.captured_at requires a timestamp with offset") from exc
    if "computer_id" in value:
        identifier = _require_string(value, "computer_id")
        if identifier != "server" and not (identifier.startswith("pc_") and is_safe_id(identifier)):
            raise ContentBlockError("invalid quick_chat.computer_id")
        capture["computer_id"] = identifier
    if "receipt" in value:
        receipt = _require_string(value, "receipt")
        if len(receipt) > 4096 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", receipt):
            raise ContentBlockError("invalid quick_chat.receipt")
        capture["receipt"] = receipt
    return capture


def _file_mention_from_dict(data: dict[str, Any]) -> FileMentionBlock:
    status = _require_string(data, "status")
    if status not in FILE_MENTION_STATUSES:
        raise ContentBlockError(f"unknown file_mention status: {status}")

    text = data.get("text")
    if text is not None and not isinstance(text, str):
        raise ContentBlockError("content block field 'text' must be a string or null")
    if (status == "inlined") != (text is not None):
        raise ContentBlockError("file_mention text must be present exactly for status 'inlined'")

    size_bytes = data.get("size_bytes")
    if size_bytes is not None and (not isinstance(size_bytes, int) or isinstance(size_bytes, bool)):
        raise ContentBlockError("content block field 'size_bytes' must be an integer or null")

    return FileMentionBlock(
        type="file_mention",
        path=_require_string(data, "path"),
        status=status,
        text=text,
        size_bytes=size_bytes,
    )


def _require_string(data: dict[str, Any], key: str) -> str:
    if key not in data:
        raise ContentBlockError(f"content block missing required field: {key}")

    value = data[key]
    if not isinstance(value, str):
        raise ContentBlockError(f"content block field '{key}' must be a string")

    return value


def _optional_positive_integer(data: dict[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ContentBlockError(f"content block field '{key}' must be a positive integer")
    return value


def _optional_non_empty_string(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContentBlockError(f"content block field '{key}' must be a non-empty string")
    return value
