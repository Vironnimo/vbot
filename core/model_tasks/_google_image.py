"""Gemini generateContent request and final image decoding."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

from core.model_tasks._image_codec import _carrier_reply, _decode_image_entries, _image_usage
from core.model_tasks.image_types import ImageGenerationResult, ImageInput, JsonObject
from core.providers._gemini_wire import _gemini_finish_reason, _gemini_inline_media_type
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_UNKNOWN,
)
from core.providers.errors import ProviderContentRefusedError, ProviderError
from core.providers.task_client import is_omittable_option, merge_extra_options

# Text beside the image carries the Model's reason when it renders nothing.
_GOOGLE_RESPONSE_MODALITIES = ("TEXT", "IMAGE")
# Settings option -> ``generationConfig.imageConfig`` field.
_GOOGLE_IMAGE_CONFIG_KEYS: tuple[tuple[str, str], ...] = (
    ("aspect_ratio", "aspectRatio"),
    ("resolution", "imageSize"),
)
# Finish reasons with which Google renders nothing on purpose: an image
# blocked for an unnamed reason, or no image although one was expected.
_GOOGLE_DECLINED_FINISH_REASONS = frozenset({"IMAGE_OTHER", "NO_IMAGE"})


def _build_google_image_payload(
    prompt: str,
    options: JsonObject,
    *,
    input_images: tuple[ImageInput, ...] = (),
) -> JsonObject:
    """Build the Gemini ``generateContent`` image request.

    The prompt comes first, then each source image as an ``inlineData`` part
    in order. ``aspect_ratio`` and ``resolution`` become
    ``generationConfig.imageConfig``, ``thinking_level`` its ``thinkingConfig``;
    unset options are left to Google's defaults. ``extra_options`` adds
    top-level request fields such as ``safetySettings`` or ``tools``.
    """

    parts: list[JsonObject] = [{"text": prompt}]
    parts.extend(
        {
            "inlineData": {
                "mimeType": image.media_type,
                "data": base64.b64encode(image.data).decode("ascii"),
            }
        }
        for image in input_images
    )
    generation_config: JsonObject = {"responseModalities": list(_GOOGLE_RESPONSE_MODALITIES)}
    image_config = {
        wire_key: options[key]
        for key, wire_key in _GOOGLE_IMAGE_CONFIG_KEYS
        if key in options and not is_omittable_option(options[key])
    }
    if image_config:
        generation_config["imageConfig"] = image_config
    thinking_level = options.get("thinking_level")
    if not is_omittable_option(thinking_level):
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    payload: JsonObject = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": generation_config,
    }
    merge_extra_options(payload, options)
    return payload


def _parse_google_image_response(payload: Any, *, model: str) -> ImageGenerationResult:
    """Extract the rendered images of a Gemini ``generateContent`` answer.

    Final images are the ``inlineData`` image parts outside the thoughts (the
    interim thought images are drafts). When nothing was rendered, a blocked
    prompt, a safety or prohibited-content finish, ``IMAGE_OTHER``,
    ``NO_IMAGE`` or a text-only answer is a refusal whose reason is the
    Model's own text when it wrote one; anything else is unconfirmed.
    """

    if not isinstance(payload, Mapping):
        raise ProviderError("Google image response must be a JSON object", retryable=True)
    candidates = payload.get("candidates")
    candidate = (
        candidates[0]
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], Mapping)
        else {}
    )
    content = candidate.get("content")
    raw_parts = content.get("parts") if isinstance(content, Mapping) else None
    parts = [
        part
        for part in (raw_parts if isinstance(raw_parts, list) else ())
        if isinstance(part, Mapping) and part.get("thought") is not True
    ]
    entries: list[JsonObject] = []
    texts: list[str] = []
    for part in parts:
        inline = part.get("inlineData")
        if isinstance(inline, Mapping) and (
            mime_type := _gemini_inline_media_type(inline)
        ).startswith("image/"):
            entries.append({"b64_json": inline.get("data"), "media_type": mime_type})
        elif isinstance(part.get("text"), str):
            texts.append(part["text"])
    finish = candidate.get("finishReason")
    if not isinstance(finish, str):
        finish = None
    usage = _image_usage(payload)
    raw: JsonObject = {
        key: payload[key]
        for key in ("modelVersion", "responseId", "usageMetadata")
        if key in payload
    }
    raw["finishReason"] = finish
    raw["text"] = "".join(texts)

    images, failures = _decode_image_entries(
        entries, field="b64_json", requested_output_format=None
    )
    outcome = _gemini_finish_reason(finish, has_tool_calls=False)
    if images:
        # Only forward known status codes into the Agent-facing result.
        ended_early = outcome not in (TERMINAL_OUTCOME_STOP, TERMINAL_OUTCOME_UNKNOWN)
        issue = finish if ended_early or finish in _GOOGLE_DECLINED_FINISH_REASONS else None
        return ImageGenerationResult(
            images=images, model=model, usage=usage, raw=raw, failures=failures, carrier_issue=issue
        )
    if entries:
        raise ProviderError("Google image response images could not be decoded", retryable=True)

    feedback = payload.get("promptFeedback")
    block_reason = feedback.get("blockReason") if isinstance(feedback, Mapping) else None
    if isinstance(block_reason, str) and block_reason.strip():
        raise ProviderContentRefusedError(f"Google blocked the prompt ({block_reason})")
    filtered = outcome == TERMINAL_OUTCOME_CONTENT_FILTERED
    reply = _carrier_reply(texts)
    if filtered or finish in _GOOGLE_DECLINED_FINISH_REASONS or (finish == "STOP" and reply):
        message = candidate.get("finishMessage")
        if reply is None and isinstance(message, str) and message.strip():
            reply = _carrier_reply([message])
        raise ProviderContentRefusedError(reply or f"Google returned no image ({finish})")
    raise ProviderError(
        f"Google image response contains no image (finish reason {finish or 'missing'})",
        retryable=True,
    )
