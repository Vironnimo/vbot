"""Prepare image dimensions against the complete Messages request."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from core.attachments.images import (
    ImageConversionError,
    ImageConverter,
    ImageTarget,
    PixelExactImageData,
    image_payload_digest,
)
from core.providers.errors import (
    ProviderError,
    ProviderImageLimitError,
    ProviderRequestTooLargeError,
)
from core.providers.wire_profile import MediaRules


def prepare_message_images(messages: Any, converter: ImageConverter, rules: MediaRules) -> Any:
    """Return request-only copies; callers run this in the request-body worker."""
    # Body overrides are free-form wire values, not canonical messages. Prepare
    # recognizable content only; leave other shapes for the Provider to handle.
    if not isinstance(messages, list):
        return messages
    dimension = rules.image_max_dimension
    if (
        rules.many_images_threshold is not None
        and rules.many_images_max_dimension is not None
        and sum(1 for _ in _image_blocks(messages)) > rules.many_images_threshold
    ):
        dimension = (
            min(dimension, rules.many_images_max_dimension)
            if dimension
            else rules.many_images_max_dimension
        )
    if dimension is None:
        return list(messages)
    target = ImageTarget(
        rules.types, max_output_bytes=rules.image_max_bytes, max_dimension=dimension
    )
    single_target = replace(target, max_dimension=rules.image_max_dimension)
    large_exact: list[str] = []
    resized_before_trigger = False

    def prepare_blocks(blocks: Any) -> Any:
        nonlocal resized_before_trigger
        if not isinstance(blocks, list):
            return blocks
        prepared_blocks = []
        for block in blocks:
            if not isinstance(block, dict):
                prepared_blocks.append(block)
                continue
            if block.get("type") == "tool_result" and "content" in block:
                inner = block["content"]
                fitted = prepare_blocks(inner)
                prepared_blocks.append(block if fitted is inner else {**block, "content": fitted})
                continue
            source = block.get("source")
            if (
                block.get("type") != "image"
                or not isinstance(source, dict)
                or source.get("type") != "base64"
            ):
                prepared_blocks.append(block)
                continue
            encoded = source.get("data")
            media_type = source.get("media_type", "")
            if not isinstance(encoded, str):
                prepared_blocks.append(block)
                continue
            if isinstance(encoded, PixelExactImageData):
                if not target.fits_inline_dimensions(encoded):
                    # Check all hard limits before retiring any other images.
                    if not single_target.fits_inline_dimensions(encoded):
                        raise ProviderRequestTooLargeError(
                            image_digest=image_payload_digest(media_type, encoded)
                        )
                    large_exact.append(image_payload_digest(media_type, encoded))
                prepared_blocks.append(block)
                continue
            try:
                prepared = converter.prepare_inline(
                    encoded,
                    media_type if isinstance(media_type, str) else "",
                    target,
                    only_oversized=True,
                )
            except (ImageConversionError, ValueError) as exc:
                raise ProviderError(
                    f"Image cannot fit this request's limits: {exc}", retryable=False
                ) from exc
            if prepared is None:
                prepared_blocks.append(block)
                continue
            if not large_exact:
                # Keeping a larger batch would rewrite this earlier image too.
                resized_before_trigger = True
            prepared_blocks.append(
                {
                    **block,
                    "source": {
                        **source,
                        "media_type": prepared.media_type,
                        "data": prepared.data,
                    },
                }
            )
            if prepared.note:
                prepared_blocks.append(
                    {"type": "text", "text": f"[For the current Model, {prepared.note}.]"}
                )
        return (
            blocks
            if len(prepared_blocks) == len(blocks)
            and all(
                prepared is block for prepared, block in zip(prepared_blocks, blocks, strict=True)
            )
            else prepared_blocks
        )

    updated = list(messages)
    for index, message in enumerate(messages):
        if isinstance(message, dict) and "content" in message:
            content = message["content"]
            prepared = prepare_blocks(content)
            if prepared is not content:
                updated[index] = {**message, "content": prepared}
    if large_exact and rules.many_images_threshold is not None:
        raise ProviderImageLimitError(
            rules.many_images_threshold,
            f"With images over {dimension} px, send at most {rules.many_images_threshold} images.",
            request_only=True,
            trigger_digests=() if resized_before_trigger else tuple(large_exact),
        )
    return updated


def _image_blocks(messages: list[Any]) -> Iterator[dict[str, Any]]:
    def blocks_in(content: Any) -> Iterator[dict[str, Any]]:
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "image":
                    yield block
                elif block.get("type") == "tool_result":
                    yield from blocks_in(block.get("content"))

    for message in messages:
        if isinstance(message, dict):
            yield from blocks_in(message.get("content"))
