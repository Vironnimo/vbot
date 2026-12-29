"""Shared inline images, usage, carrier replies and wire option selection."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from typing import Any

from core.model_tasks.image_types import (
    GeneratedImage,
    ImageGenerationFailure,
    ImageInput,
    JsonObject,
)
from core.providers._gemini_wire import _normalize_gemini_usage
from core.providers._opencode_usage import opencode_usage
from core.providers.task_client import is_omittable_option
from core.usage import request_token_count

_MAX_CARRIER_REPLY_CHARS = 500


def _image_usage(payload: Mapping[str, Any]) -> JsonObject | None:
    """Images can report billing beside, or inside, their native token usage."""
    raw = payload.get("usage")
    usage = {**raw, **opencode_usage(raw)} if isinstance(raw, Mapping) else {}
    # Native measurements win per field, even when the gateway reports zero
    # or another count for the same request. Never sum the two snapshots.
    # An omitted native cache count is only an inferred miss.
    gateway_cache = request_token_count(usage.get("cache_read_tokens"))
    usage.update(
        _normalize_gemini_usage(payload.get("usageMetadata"), prior_cache_read=gateway_cache or 0)
        or {}
    )
    # A gateway subset can exceed the total after a native replacement.
    # Keep the measured total and leave the incompatible subset unknown.
    for subset, total in (
        ("cache_read_tokens", "input_tokens"),
        ("cache_write_tokens", "input_tokens"),
        ("reasoning_tokens", "output_tokens"),
    ):
        count = request_token_count(usage.get(subset))
        limit = request_token_count(usage.get(total))
        if count is not None and limit is not None and count > limit:
            del usage[subset]
    usage.update(opencode_usage(payload))
    return usage or None


def _decode_image_entries(
    entries: list[Any], *, field: str, requested_output_format: Any
) -> tuple[tuple[GeneratedImage, ...], tuple[ImageGenerationFailure, ...]]:
    images: list[GeneratedImage] = []
    failures: list[ImageGenerationFailure] = []
    for index, entry in enumerate(entries):
        encoded = entry.get(field) if isinstance(entry, dict) else None
        if not isinstance(encoded, str) or not encoded:
            reason = "No image data was returned."
            if isinstance(entry, dict) and entry.get("url"):
                reason = "Only an image URL was returned; inline image data is required."
            elif isinstance(entry, dict) and entry.get("status") == "failed":
                reason = "Image generation failed; no image data was returned."
            failures.append(ImageGenerationFailure(index, reason))
            continue
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except binascii.Error, ValueError:
            failures.append(
                ImageGenerationFailure(index, "The returned image data could not be decoded.")
            )
            continue
        media_type = entry.get("media_type") or entry.get("mime_type")
        if not isinstance(media_type, str) or not media_type.strip():
            media_type = _media_type_from_output_format(
                entry.get("output_format") or requested_output_format
            )
        revised = entry.get("revised_prompt")
        images.append(
            GeneratedImage(
                data=decoded,
                media_type=media_type,
                index=index,
                revised_prompt=revised.strip()
                if isinstance(revised, str) and revised.strip()
                else None,
            )
        )
    return tuple(images), tuple(failures)


def _media_type_from_output_format(requested_output_format: Any) -> str:
    if requested_output_format == "svg":
        return "image/svg+xml"
    if isinstance(requested_output_format, str) and requested_output_format:
        return "image/" + requested_output_format
    return "image/png"


def _carrier_reply(texts: list[str]) -> str | None:
    """Return the carrier's reply as one bounded line, or None when it said nothing."""

    reply = " ".join(" ".join(texts).split())
    if not reply:
        return None
    if len(reply) <= _MAX_CARRIER_REPLY_CHARS:
        return reply
    return reply[: _MAX_CARRIER_REPLY_CHARS - 3].rstrip() + "..."


def image_data_url(image: ImageInput) -> str:
    return f"data:{image.media_type};base64,{base64.b64encode(image.data).decode('ascii')}"


def image_options(options: JsonObject, keys: tuple[str, ...]) -> JsonObject:
    """Preserve the wire's field order and omit empty Settings placeholders."""
    return {
        key: options[key]
        for key in keys
        if key in options and not is_omittable_option(options[key])
    }
