"""Render route adaptations and prepare compatible inline image copies."""

from __future__ import annotations

import copy
import re
from collections.abc import Collection, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, Any, NamedTuple

from core.providers._ollama_wire import _repack_ollama_pngs
from core.providers.errors import (
    ProviderError,
    ProviderInBandError,
    ProviderRequestTooLargeError,
    ProviderRouteStreamingUnsupportedError,
    ProviderStreamingUnsupportedError,
    provider_rejection_message,
    rejected_image_media_types,
)
from core.providers.wire_profiles import WireBinding

if TYPE_CHECKING:
    from core.attachments.images import EncodedImage, ImageConverter
    from core.providers.wire_profile import MediaRules, WireProfile

_OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")
_REJECTION = (
    r"(?:is not supported|not supported|unsupported|unrecognized|unknown|"
    r"not available|not allowed|does not support|not permitted|not enabled)"
)
_STREAM_REFUSAL = re.compile(
    r"\b(?:streaming (?:is (?:not supported|disabled|not enabled|not available)|not supported)"
    r"|(?:does not support|doesn't support) streaming|stream(?:ing)? must be (?:set to )?false)\b"
)
_IMAGE_FORMATS = ("image/webp", "image/gif")
_OLLAMA_PNG = "ollama_png"
_WEBP_SUBSTITUTION = "webp_substitution"
THINKING_PREFIX_MISMATCH = "thinking_prefix_mismatch"
_GENERIC_IMAGE_REJECTION = re.compile(
    r"(?:(?:invalid|unsupported) (?:input )?image(?: (?:format|type))?|invalid image input)"
    r"[.!]?(?: \(ref: [0-9a-f-]+\))?"
)


def _field_rejected(detail: str, field: str) -> bool:
    token = rf"(?<![\w])[`'\"]?{re.escape(field)}[`'\"]?(?![\w])"
    return bool(
        re.search(
            rf"{_REJECTION} (?:request )?(?:parameter|argument|field)[ :='\"]+{token}"
            rf"|{token} (?:parameter )?{_REJECTION}",
            detail,
        )
    )


_ROUTE_STREAM_REFUSAL = re.compile(
    r"(?:streaming is (?:not supported|disabled|not enabled|not available)"
    r"(?: (?:for|on) this (?:model|account|endpoint))?|"
    r"(?:this|the) (?:model|account|endpoint) (?:does not|doesn't) support streaming|"
    r"your organization must be verified to stream this model)[.!]?"
)


def rejected_shape(
    error: ProviderError,
    payload: Mapping[str, Any],
    profile: WireProfile,
    *,
    plain_available: bool = True,
    repacked_png: bool = False,
    substituted_webp: bool = False,
) -> tuple[str, int] | None:
    protocol = profile.protocol
    if (
        repacked_png
        and protocol == "ollama_chat"
        and (error.status_code in {400, 415, 422, 500} or isinstance(error, ProviderInBandError))
    ):
        detail = provider_rejection_message(str(error))
        if detail.rstrip(".") == "failed to load image or audio file" or (
            substituted_webp
            and (
                _GENERIC_IMAGE_REJECTION.fullmatch(detail)
                or "image/webp" in rejected_image_media_types(detail)
            )
        ):
            # Retry with the prepared originals. Learn only after success.
            return _OLLAMA_PNG, 1
    if (
        error.status_code not in {400, 403, 415, 422}
        and not isinstance(error, ProviderInBandError)
        and not error._in_band_request_rejection
    ):
        return None
    detail = provider_rejection_message(str(error))
    if (
        plain_available
        and payload.get("stream") is True
        and (_STREAM_REFUSAL.search(detail) or "must be verified to stream" in detail)
    ):
        cls = (
            ProviderRouteStreamingUnsupportedError
            if _ROUTE_STREAM_REFUSAL.fullmatch(detail)
            else ProviderStreamingUnsupportedError
        )
        raise cls(str(error)) from error
    if error.status_code == 403:
        return None
    if (
        protocol == "messages"
        and error.status_code == 400
        and "the block is bound to a different conversation" in detail
        and "thinking-binding-controls-2026-08-01"
        in profile.request.extra_headers.get("anthropic-beta", "").split(",")
    ):
        # The Provider identifies the invalid signed blocks. Never strip the
        # entire history or override a caller's explicit binding policy.
        thinking = payload.get("thinking", {"type": "adaptive"})
        if (
            isinstance(thinking, Mapping)
            and thinking.get("type") == "adaptive"
            and "block_binding" not in thinking
        ):
            return THINKING_PREFIX_MISMATCH, 1
    if protocol == "chat_completions":
        if payload.get("stream_options") == {"include_usage": True} and _field_rejected(
            detail, "stream_options"
        ):
            return "stream_options", 1
        for i, field in enumerate(_OUTPUT_FIELDS):
            alternate = _OUTPUT_FIELDS[1 - i]
            if (
                type(payload.get(field)) is int
                and alternate not in payload
                and _field_rejected(detail, field)
                and re.search(rf"\b(?:use|replace (?:it )?with) [`'\"]?{alternate}\b", detail)
            ):
                return "output_field", 2 - i
    if (
        protocol in {"chat_completions", "responses"}
        and payload.get("service_tier") == "priority"
        and (
            _field_rejected(detail, "service_tier")
            or re.search(
                r"priority (?:service )?tier (?:is )?(?:not (?:supported|available|enabled)"
                r"|unsupported)",
                detail,
            )
        )
    ):
        return "service_tier", 1
    if (
        protocol == "ollama_chat"
        and payload.get("think") is False
        and re.fullmatch(
            r"(?:(?:this|the) model|(?:model )?[`'\"]?(?:registry\.ollama\.ai/library/)?"
            + re.escape(str(payload.get("model", "")).lower())
            + r"(?::latest)?[`'\"]?) (?:does not|doesn't) support thinking[.!]?",
            detail,
        )
    ):
        # A Model without thinking already satisfies Off without a switch.
        return "think", 1
    rejected_formats = rejected_image_media_types(detail)
    for kind in _IMAGE_FORMATS:
        if kind in rejected_formats and any(
            image.mime == kind for image in _image_parts(payload, protocol)
        ):
            return kind, 1
    if substituted_webp and _GENERIC_IMAGE_REJECTION.fullmatch(detail):
        # A generic rejection proves less than a rejection naming the
        # format. Restore originals only for the WebP substitutions.
        return _WEBP_SUBSTITUTION, 1
    return None


class _ImagePart(NamedTuple):
    parts: list[Any]
    position: int
    carrier: dict[str, Any]
    field: str
    mime: str
    encoded: str
    start: int


def _image_parts(
    payload: Mapping[str, Any],
    protocol: str,
    *,
    selected: Collection[str] | None = None,
    forward: bool = False,
) -> Iterator[_ImagePart]:
    """Only inline input image carriers. Never visit Tool arguments or arbitrary JSON."""

    def indices(parts: list[Any]) -> range:
        # Mutations insert notes from the end. Size accounting follows prompt order.
        return range(len(parts) - 1, -1, -1) if forward else range(len(parts))

    messages = payload.get({"responses": "input", "gemini": "contents"}.get(protocol, "messages"))
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or message.get("role") in ("assistant", "model"):
            continue
        parts = message.get("parts" if protocol == "gemini" else "content")
        if protocol == "responses" and message.get("type") == "function_call_output":
            parts = message.get("output")
        if not isinstance(parts, list):
            continue
        queue = [(parts, index) for index in indices(parts)]
        while queue:
            siblings, index = queue.pop()
            part = siblings[index]
            if not isinstance(part, dict) or "thoughtSignature" in part:
                continue
            kind = part.get("type")
            if kind == "tool_result" and isinstance(part.get("content"), list):
                children = part["content"]
                queue.extend((children, i) for i in indices(children))
            elif kind in ("image_url", "input_image"):
                source = part.get("image_url")
                carrier = source if isinstance(source, dict) else part
                field = "url" if isinstance(source, dict) else "image_url"
                url = carrier.get(field)
                if isinstance(url, str) and url.startswith("data:image/"):
                    end = url.find(";base64,", 5, 128)
                    if end != -1:
                        mime = url[5:end]
                        if selected is None or mime in selected:
                            yield _ImagePart(siblings, index, carrier, field, mime, url, end + 8)
            elif kind == "image" or protocol == "gemini":
                source = part.get("source") if kind == "image" else part.get("inlineData")
                field = "media_type" if kind == "image" else "mimeType"
                if (
                    isinstance(source, dict)
                    and isinstance(source.get("data"), str)
                    and isinstance(source.get(field), str)
                    and source[field].startswith("image/")
                    and (selected is None or source[field] in selected)
                ):
                    yield _ImagePart(
                        siblings, index, source, field, source[field], source["data"], 0
                    )


def inline_image_sizes(payload: Mapping[str, Any], protocol: str) -> tuple[int, ...]:
    """Base64 lengths in wire order, excluding data URL prefixes."""
    if protocol == "ollama_chat":
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return ()
        return tuple(
            len(image)
            for message in messages
            if isinstance(message, Mapping) and isinstance(images := message.get("images"), list)
            for image in images
            if isinstance(image, str)
        )
    return tuple(
        len(part.encoded) - part.start for part in _image_parts(payload, protocol, forward=True)
    )


@cache
def _converter() -> ImageConverter:
    from core.attachments.images import ImageConverter

    return ImageConverter()


def compact_wire_image(
    mime: str, encoded: str, *, compact_reads: bool, start: int = 0
) -> EncodedImage | None:
    """Prepare a smaller copy for a wire that accepts both PNG and WebP."""
    from core.attachments.images import EncodedImage, ReadImageData

    if compact_reads and mime in {"image/png", "image/webp"} and isinstance(encoded, ReadImageData):
        return _converter().compact_read_image(encoded, start=start)
    if mime == "image/png":
        lossless = _converter().compact_png_for_webp(encoded, start=start)
        if lossless is not None:
            return EncodedImage(lossless, "image/webp", None, False, False)
    return None


def image_conversion_text(note: str) -> str:
    return f"[For the current Model, {note}.]"


def apply_shape(
    payload: dict[str, Any],
    protocol: str,
    changes: Mapping[str, int],
    media: MediaRules,
    *,
    repack_png: bool = False,
    compact_reads: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Apply learned repairs and report any WebP substitution."""
    if changes.get("stream_options") and payload.get("stream_options") == {"include_usage": True}:
        payload.pop("stream_options")
    if changes.get("service_tier") and payload.get("service_tier") == "priority":
        payload.pop("service_tier")
    if changes.get("think") and protocol == "ollama_chat" and payload.get("think") is False:
        payload.pop("think", None)
    if changes.get(THINKING_PREFIX_MISMATCH) and protocol == "messages":
        payload["thinking"] = {
            **payload.get("thinking", {"type": "adaptive"}),
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        }
    if (selected := changes.get("output_field")) in (1, 2) and protocol == "chat_completions":
        to = _OUTPUT_FIELDS[selected - 1]
        other = _OUTPUT_FIELDS[2 - selected]
        if type(payload.get(other)) is int and to not in payload:
            payload[to] = payload.pop(other)
    supported = media.types
    if "image/png" not in supported:
        return payload, False
    if protocol == "ollama_chat":
        if repack_png and not changes.get(_OLLAMA_PNG):
            return _repack_ollama_pngs(
                payload, _converter(), allow_webp=compact_reads and "image/webp" in supported
            )
        return payload, False
    compact_png = (
        "image/webp" in supported
        and "image/webp" not in changes
        and not changes.get(_WEBP_SUBSTITUTION)
    )
    transcode = {kind for kind in _IMAGE_FORMATS if kind in changes}
    if compact_png:
        transcode.add("image/png")
        if compact_reads:
            transcode.add("image/webp")
    if not transcode:
        return payload, False
    from core.attachments.images import (
        ImageConversionError,
        ImageTarget,
        PixelExactImageData,
        image_payload_digest,
    )

    substituted_webp = False
    replacements: dict[int, Any] = {}
    notes: dict[tuple[int, int], str] = {}
    converter = _converter()
    # A rejected inline WebP may expand beyond the image budget as a PNG.
    replacement_target = ImageTarget.for_chat(
        supported & {"image/png", "image/jpeg"},
        max_output_bytes=media.image_max_bytes,
        resolution=media.image_resolution,
    )
    for parts, index, carrier, field, mime, encoded, start in _image_parts(
        payload, protocol, selected=transcode
    ):
        if compact_png and mime in {"image/png", "image/webp"}:
            converted = compact_wire_image(mime, encoded, start=start, compact_reads=compact_reads)
            if converted is None:
                continue
            data, media_type = converted.data, converted.media_type
            if converted.note:
                notes[id(parts), index] = converted.note
            substituted_webp = True
        elif mime not in changes:
            continue
        else:
            try:
                target = replacement_target
                if isinstance(encoded, PixelExactImageData):
                    target = ImageTarget.for_chat(
                        frozenset({"image/png"}),
                        preserve_pixels=True,
                        max_output_bytes=encoded.max_output_bytes,
                    )
                converted = converter.prepare_inline(encoded, mime, target, start=start)
            except ImageConversionError as exc:
                if exc.reason == "output_too_large" and isinstance(encoded, PixelExactImageData):
                    # Removing other images cannot make this particular copy fit.
                    raise ProviderRequestTooLargeError(
                        image_digest=image_payload_digest(mime, encoded[start:])
                    ) from exc
                # An animation can stay native without undoing earlier repairs.
                continue
            except ValueError:
                continue
            assert converted is not None
            data, media_type = converted.data, converted.media_type
            if (converted.lossy or converted.resized) and converted.note:
                notes[id(parts), index] = converted.note
        if field in {"url", "image_url"}:
            replacement = {**carrier, field: data}
        else:
            replacement = {**carrier, field: media_type, "data": data}
        replacements[id(carrier)] = replacement

    # Use the replacement carriers when copying. On a missed optimization the
    # original request can go straight to serialization without a deep copy.
    if replacements:
        repaired = copy.deepcopy(payload, replacements)
        # deepcopy also remembers the copied lists. The walk visits each list
        # backwards, so inserting after an image keeps earlier indices valid.
        for (parent, index), note in notes.items():
            text = {"text": image_conversion_text(note)}
            if protocol != "gemini":
                text["type"] = "input_text" if protocol == "responses" else "text"
            replacements[parent].insert(index + 1, text)
        return repaired, substituted_webp
    return payload, False


def repaired_shape(
    name: str, protocol: str, previous: dict[str, Any], revised: dict[str, Any]
) -> bool:
    """Retry a format rejection only if every image of that format was replaced."""
    if name in _IMAGE_FORMATS:
        return not any(_image_parts(revised, protocol, selected=(name,)))
    return previous != revised


def cached_shapes(wire: WireBinding, model_id: str, protocol: str) -> dict[str, int]:
    image_shapes = (
        (_OLLAMA_PNG,) if protocol == "ollama_chat" else (*_IMAGE_FORMATS, _WEBP_SUBSTITUTION)
    )
    return {
        name: value
        for name in ("stream_options", "service_tier", "think", "output_field", *image_shapes)
        if (value := wire.route_fact(model_id, name, protocol=protocol)) is not None
    }
