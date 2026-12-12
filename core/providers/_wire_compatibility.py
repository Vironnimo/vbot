"""Render route adaptations and prepare compatible inline image copies."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Collection, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, Any

from core.providers._ollama_wire import _repack_ollama_pngs
from core.providers.errors import (
    ProviderError,
    ProviderInBandError,
    ProviderRequestTooLargeError,
    ProviderRouteStreamingUnsupportedError,
    ProviderStreamingUnsupportedError,
)
from core.providers.wire_profiles import WireBinding

if TYPE_CHECKING:
    from core.attachments.images import ImageConverter
    from core.providers.wire_profile import MediaRules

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
_GENERIC_IMAGE_REJECTION = re.compile(
    r"(?:invalid|unsupported) (?:input )?image(?: (?:format|type))?[.!]?"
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


def _error_message(error: ProviderError) -> str:
    detail = str(error)
    start = detail.find("{")
    if start >= 0:
        try:
            body = json.loads(detail[start:])
        except ValueError, RecursionError:
            body = None
        if isinstance(body, dict):
            item = body.get("error", body)
            if isinstance(item, dict):
                item = item.get("message")
            if isinstance(item, str):
                return item.strip().lower()
    return re.sub(
        r"^(?:(?:provider|authentication) error: )?(?:http )?\d{3}[: ]+", "", detail.lower().strip()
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
    protocol: str,
    *,
    plain_available: bool = True,
    repacked_png: bool = False,
    substituted_webp: bool = False,
) -> tuple[str, int] | None:
    if (
        repacked_png
        and protocol == "ollama_chat"
        and (error.status_code in {400, 422, 500} or isinstance(error, ProviderInBandError))
        and _error_message(error).rstrip(".") == "failed to load image or audio file"
    ):
        # A rebuild sends the original PNGs. The learner skips an unchanged
        # rebuild and remembers the rejection only after a successful retry.
        return _OLLAMA_PNG, 1
    if (
        error.status_code not in {400, 403, 415, 422}
        and not isinstance(error, ProviderInBandError)
        and not error._in_band_request_rejection
    ):
        return None
    detail = _error_message(error)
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
    for kind in _IMAGE_FORMATS:
        escaped = re.escape(kind)
        if re.search(
            rf"(?:unsupported|unrecognized) (?:image |media |mime )?(?:format|type)["
            rf" :='\"]+{escaped}\b"
            rf"|{escaped}[`'\"]? (?:is )?(?:not supported|unsupported)\b",
            detail,
        ) and any(source == kind for _, _, source, _, _ in _image_parts(payload, protocol)):
            return kind, 1
    if substituted_webp and _GENERIC_IMAGE_REJECTION.fullmatch(detail):
        # The request changed a PNG to WebP. A generic rejection proves
        # less than a rejection naming the format, so retry only that change.
        return _WEBP_SUBSTITUTION, 1
    return None


def _image_parts(
    payload: Mapping[str, Any],
    protocol: str,
    *,
    data: bool = False,
    selected: Collection[str] | None = None,
) -> Iterator[tuple[dict[str, Any], str, str, str, int]]:
    """Only inline input image carriers. Never visit Tool arguments or arbitrary JSON."""
    messages = payload.get({"responses": "input", "gemini": "contents"}.get(protocol, "messages"))
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or message.get("role") in ("assistant", "model"):
            continue
        parts = message.get("parts" if protocol == "gemini" else "content")
        if protocol == "responses" and message.get("type") == "function_call_output":
            parts = message.get("output")
        queue = list(parts) if isinstance(parts, list) else []
        while queue:
            part = queue.pop()
            if not isinstance(part, dict) or "thoughtSignature" in part:
                continue
            kind = part.get("type")
            if kind == "tool_result" and isinstance(part.get("content"), list):
                queue.extend(part["content"])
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
                            yield carrier, field, mime, url if data else "", end + 8
            elif kind == "image" or protocol == "gemini":
                source = part.get("source") if kind == "image" else part.get("inlineData")
                field = "media_type" if kind == "image" else "mimeType"
                if (
                    isinstance(source, dict)
                    and isinstance(source.get("data"), str)
                    and isinstance(source.get(field), str)
                    and (selected is None or source[field] in selected)
                ):
                    yield source, field, source[field], source["data"] if data else "", 0


@cache
def _converter() -> ImageConverter:
    from core.attachments.images import ImageConverter

    return ImageConverter()


def apply_shape(
    payload: dict[str, Any],
    protocol: str,
    changes: Mapping[str, int],
    media: MediaRules,
    *,
    repack_png: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Apply learned repairs and report any PNG-to-WebP substitution."""
    if changes.get("stream_options") and payload.get("stream_options") == {"include_usage": True}:
        payload.pop("stream_options")
    if changes.get("service_tier") and payload.get("service_tier") == "priority":
        payload.pop("service_tier")
    if changes.get("think") and protocol == "ollama_chat" and payload.get("think") is False:
        payload.pop("think", None)
    if (selected := changes.get("output_field")) in (1, 2) and protocol == "chat_completions":
        to = _OUTPUT_FIELDS[selected - 1]
        other = _OUTPUT_FIELDS[2 - selected]
        if type(payload.get(other)) is int and to not in payload:
            payload[to] = payload.pop(other)
    supported = media.types
    if "image/png" not in supported:
        return payload, False
    if protocol == "ollama_chat":
        # The local GGUF runner does not have a still-image WebP decoder.
        if repack_png and not changes.get(_OLLAMA_PNG):
            return _repack_ollama_pngs(payload, _converter()), False
        return payload, False
    compact_png = (
        "image/webp" in supported
        and "image/webp" not in changes
        and not changes.get(_WEBP_SUBSTITUTION)
    )
    transcode = {kind for kind in _IMAGE_FORMATS if kind in changes}
    if compact_png:
        transcode.add("image/png")
    if not transcode:
        return payload, False
    from core.attachments.images import (
        ImageConversionError,
        ImageTarget,
        PixelExactImageData,
        image_payload_digest,
    )

    substituted_webp = False
    replacements: dict[int, dict[str, Any]] = {}
    converter = _converter()
    # A rejected inline WebP may expand beyond the image budget as a PNG.
    replacement_target = ImageTarget.for_chat(
        supported & {"image/png", "image/jpeg"},
        max_output_bytes=media.image_max_bytes,
        resolution=media.image_resolution,
    )
    for carrier, field, mime, encoded, start in _image_parts(
        payload, protocol, data=True, selected=transcode
    ):
        if mime == "image/png":
            data = converter.compact_png_for_webp(encoded, start=start)
            if data is None:
                continue
            media_type = "image/webp"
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
                return payload, False
            except ValueError:
                return payload, False
            assert converted is not None
            data, media_type = converted.data, converted.media_type
        if field in {"url", "image_url"}:
            replacement = {**carrier, field: data}
        else:
            replacement = {**carrier, field: media_type, "data": data}
        replacements[id(carrier)] = replacement
        substituted_webp |= mime == "image/png"

    # Use the replacement carriers when copying. On a missed optimization the
    # original request can go straight to serialization without a deep copy.
    if replacements:
        return copy.deepcopy(payload, replacements), substituted_webp
    return payload, False


def cached_shapes(wire: WireBinding, model_id: str, protocol: str) -> dict[str, int]:
    image_shapes = (
        (_OLLAMA_PNG,) if protocol == "ollama_chat" else (*_IMAGE_FORMATS, _WEBP_SUBSTITUTION)
    )
    return {
        name: value
        for name in ("stream_options", "service_tier", "think", "output_field", *image_shapes)
        if (value := wire.route_fact(model_id, name, protocol=protocol)) is not None
    }
