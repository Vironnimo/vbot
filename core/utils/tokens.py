"""Token estimation utilities.

Estimates selected-wire requests with one shared tiktoken encoding and local
image headers. Counts remain approximate: private tokenizers, wire framing, opaque
reasoning, and non-image media cannot be reproduced locally.

Usage::

    count, is_estimate = estimate_tokens("Hello, world!")
"""

import base64
import hashlib
import json
import logging
import math
import re
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from functools import lru_cache
from json.encoder import encode_basestring
from threading import Lock, RLock, Thread
from typing import Any, Protocol, cast

_LOGGER = logging.getLogger("vbot.utils.tokens")

TOKEN_ESTIMATE_ENCODING = "o200k_base"
FALLBACK_CHARS_PER_TOKEN = 4
MESSAGE_TOKEN_ESTIMATE_FIELDS = (
    "role",
    "content",
    "reasoning",
    "reasoning_meta",
    "tool_calls",
    "tool_call_id",
    "name",
    "error_kind",
    "tool_result_content",
)

# Fallback for images of unreadable size and audio/documents. Readable images use
# their Model profile, or a size-based estimate capped at this reserve, instead
# of counting base64 as text.
# One payload must still leave usable output capacity under the conservative
# 8192-token unknown-Model context floor; the separate 25% request reserve then
# absorbs Provider-specific media accounting variance.
NATIVE_MEDIA_TOKEN_RESERVE = 4096

# Cache only digests and scalar results, never transcripts, base64 or pixels.
# A Run start counts every item of its request again; a long Session's request
# has ~2,800 items, so 4096 entries thrashed as soon as two such Sessions took
# turns. 65536 entries hold about twenty of them at ~185 bytes each (12 MB).
_COUNT_CACHE_SIZE = 65536
_IMAGE_CACHE_SIZE = 256
_IMAGE_HEADER_BYTES = 256 * 1024
_COUNT_CACHE: OrderedDict[bytes, int] = OrderedDict()
_IMAGE_CACHE: OrderedDict[bytes, tuple[int, int] | None] = OrderedDict()
_CACHE_LOCK = RLock()
_ENCODING_LOCK = Lock()

# Replayable reasoning metadata mixes compact identifiers with large opaque
# continuity blobs (signatures, encrypted thinking state). Providers bill such
# blobs by their decoded content rather than by encoded character count — live
# evidence 2026-08-25: a session whose replayed details serialized to ~3.4 MB of
# JSON reported only ~220k real prompt tokens. Request budgeting therefore
# replaces each oversized non-text blob string with a fixed reservation instead
# of letting transport encoding masquerade as prose tokens. Visible ``text``
# fields keep counting as prose.
OPAQUE_REASONING_BLOB_MIN_CHARS = 128
OPAQUE_REASONING_BLOB_TOKEN_RESERVE = 512
# A replayed Assistant turn's reasoning costs the reasoning tokens its Provider
# reported for that turn, readable and opaque parts together, whatever the
# visible text or blob size (measured 2026-10-19 on OpenAI Responses, Anthropic
# Messages, native Gemini and OpenRouter, within Tool loops and across finished
# turns: +2, +3, 0 and -1% respectively). Chat carries that count on the request
# message in this field, which no wire renders; the blob reserve above is only
# for reasoning without a reported count.
REPORTED_REASONING_TOKENS_FIELD = "reported_reasoning_tokens"
REPLAYED_REASONING_FRAMING_TOKENS = 3
# Changes whenever the estimate of the same request changes, so measured
# anchors and learned calibration of an older estimator are not mixed with it.
ESTIMATOR_VERSION = 4
REASONING_TEXT_FIELD = "text"
# Gateways such as OpenRouter stream ``reasoning.text`` details as one tiny
# fragment per delta (observed 2026-08-25 on stealth/ox-alpha: ~4-character
# texts, no stable id, identical index). Merging is limited to delta-sized
# texts so a gateway repeating a complete snapshot per sibling Tool Call keeps
# its copies as separate items.
REASONING_TEXT_DELTA_MERGE_MAX_CHARS = 256
# Well-known opaque continuity keys outside ``reasoning_details`` containers —
# stateless Responses reasoning items carry ``encrypted_content`` directly, and
# Anthropic-family thinking blocks and Gemini thought parts carry signatures.
OPAQUE_REASONING_BLOB_KEYS = frozenset(
    {
        "encrypted_content",
        "signature",
        "redacted_thinking",
        "thoughtSignature",
        "thought_signature",
    }
)
REASONING_META_RESPONSE_OUTPUT_KEY = "response_output"
REASONING_META_REASONING_ITEMS_KEY = "reasoning_items"
REASONING_META_ENCRYPTED_CONTENT_KEY = "encrypted_content"
# Compact JSON of a value that media or opaque-reasoning normalization would
# change always contains one of these string starts: data URLs and ``data`` /
# ``base64`` payload keys, image contexts, and opaque reasoning carriers. JSON
# never escapes these characters, and a quote escaped inside string content is
# preceded by a backslash rather than by structural ``{[,:``. The pattern starts
# with the quote so the scan uses the regex engine's literal prefix search.
_CANONICAL_JSON = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), sort_keys=True)
_NORMALIZATION_MARKERS = re.compile(
    r'"(?<=[{\[,:]")(?:data|base64"|image|input_image"|reasoning_details"|'
    + "|".join(f'{key}"' for key in sorted(OPAQUE_REASONING_BLOB_KEYS))
    + ")"
)


def estimate_tokens(text: str, *, byte_fallback: bool = False) -> tuple[int, bool]:
    """Count text with the shared encoding; always mark it estimated.

    Every Model shares ``o200k_base``: older OpenAI encodings count nearly the
    same, and private tokenizers cannot be reproduced locally at all. Chat
    corrects the remaining per-Model difference with measured Provider input
    (``core/usage`` input estimate calibration). For hard input limits,
    ``byte_fallback`` counts UTF-8 bytes while the encoding is unavailable.
    """
    if not text:
        return 0, True
    return _count_text(text, _content_digest(text), byte_fallback=byte_fallback), True


def _count_text(text: str, key: bytes, *, byte_fallback: bool = False) -> int:
    with _CACHE_LOCK:
        cached = _COUNT_CACHE.get(key)
        if cached is not None:
            _COUNT_CACHE.move_to_end(key)
            return cached
    encoding = _load_estimation_encoding()
    # A cold encoding may still be downloading. Never cache either fallback.
    if encoding is None:
        if byte_fallback:
            return len(text.encode("utf-8", errors="surrogatepass"))
        return math.ceil(len(text) / FALLBACK_CHARS_PER_TOKEN)
    try:
        count = len(encoding.encode_ordinary(text))
    except UnicodeEncodeError:
        # Match tiktoken.Encoding for surrogate pairs and unpaired code units.
        repaired = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        count = len(encoding.encode_ordinary(repaired))
    with _CACHE_LOCK:
        _COUNT_CACHE[key] = count
        _COUNT_CACHE.move_to_end(key)
        if len(_COUNT_CACHE) > _COUNT_CACHE_SIZE:
            _COUNT_CACHE.popitem(last=False)
    return count


def _content_digest(text: str) -> bytes:
    """Hash large media/text without another full-size UTF-8 allocation."""
    if len(text) <= 65536:
        return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).digest()
    digest = hashlib.sha256()
    for start in range(0, len(text), 65536):
        digest.update(text[start : start + 65536].encode("utf-8", errors="surrogatepass"))
    return digest.digest()


def _model_name(model_id: str | None) -> str:
    # Gateways use vendor/model IDs; dated snapshots and route suffixes retain
    # their identity. Do not fuzzy-match arbitrary custom model names.
    return (model_id or "").lower().rsplit("/", 1)[-1].split(":", 1)[0]


def estimation_encoding_ready() -> bool:
    """Whether counts are stable across separate estimates during a cold start."""
    return bool(_estimation_encoding.cache_info().currsize)


def prewarm_estimation_encoding() -> None:
    """Load the estimation encoding on a daemon thread, at Runtime start.

    Loading parses o200k_base in about 200-270 ms. Warming at startup
    keeps the first Run's request count, and any count on the Event Loop, from
    paying it. Counts use the character estimate while it loads: tiktoken may
    download missing data without a network timeout, which must never block a
    caller or the Event Loop.
    """
    if estimation_encoding_ready():
        return
    if not _ENCODING_LOCK.acquire(blocking=False):
        return

    def load() -> None:
        try:
            _estimation_encoding()
        finally:
            _ENCODING_LOCK.release()

    try:
        Thread(target=load, name="vbot-tokenizer-prewarm", daemon=True).start()
    except BaseException:
        _ENCODING_LOCK.release()
        raise


class _EstimationEncoding(Protocol):
    def encode_ordinary(self, text: str, /) -> list[int]: ...


def _load_estimation_encoding() -> _EstimationEncoding | None:
    """One instance per process, shared across Agents and Sessions.

    Never wait for a cold load. It can include an unbounded download performed
    by tiktoken; only the daemon may wait for that, while callers estimate.
    """
    if estimation_encoding_ready():
        return _estimation_encoding()
    prewarm_estimation_encoding()
    return None


def _build_estimation_encoding(name: str) -> _EstimationEncoding:
    """Keep only the ordinary encoder, without changing tiktoken's global registry."""
    import tiktoken

    try:
        from tiktoken_ext.openai_public import ENCODING_CONSTRUCTORS  # type: ignore[import-untyped]
    except ImportError:
        return tiktoken.get_encoding(name)
    constructor = ENCODING_CONSTRUCTORS.get(name)
    if constructor is None:
        return tiktoken.get_encoding(name)

    # get_encoding caches the entire Encoding, including a second, Python
    # copy of 200k ranks (~24 MiB). Build a private instance instead. If a
    # future tiktoken hides the native encoder, keep the public wrapper.
    encoding = tiktoken.Encoding(**constructor())
    native = getattr(encoding, "_core_bpe", None)
    if callable(getattr(native, "encode_ordinary", None)):
        return cast(_EstimationEncoding, native)
    return encoding


@lru_cache(maxsize=1)
def _estimation_encoding() -> _EstimationEncoding | None:
    try:
        return _build_estimation_encoding(TOKEN_ESTIMATE_ENCODING)
    except (OSError, ValueError) as exc:
        _LOGGER.warning(
            "Token estimation encoding unavailable; using character fallback (encoding=%s): %s",
            TOKEN_ESTIMATE_ENCODING,
            exc,
        )
        return None


def estimate_message_tokens(
    message: Mapping[str, Any], *, model_id: str | None = None
) -> tuple[int, bool]:
    """Estimate tokens for provider-relevant message fields.

    Storage-only metadata such as message ids, timestamps, usage, and timing is
    intentionally ignored. Structured content, tool calls, and reasoning fields
    are serialized as compact JSON so they are counted by their payload size
    instead of by Python's object representation. Opaque reasoning blobs inside
    ``reasoning_details`` are replaced by fixed reservations (see
    :func:`_normalize_opaque_reasoning_blobs`).
    """
    chunks: list[str] = []
    blob_count = 0
    for field_name in MESSAGE_TOKEN_ESTIMATE_FIELDS:
        if field_name not in message:
            continue
        field_value = message[field_name]
        if field_name == "reasoning_meta":
            field_value = _deduplicate_reasoning_meta_carriers(field_value)
        normalized_value, field_blob_count = _normalize_opaque_reasoning_blobs(field_value)
        blob_count += field_blob_count
        rendered = _render_token_estimate_value(normalized_value)
        if rendered:
            chunks.append(rendered)
    estimated_tokens, _ = estimate_tokens("\n".join(chunks))
    return estimated_tokens + blob_count * OPAQUE_REASONING_BLOB_TOKEN_RESERVE, True


def estimate_output_tokens(
    message: Mapping[str, Any], *, reasoning_tokens: int | None = None
) -> int:
    """Estimate the output tokens one Assistant message took to generate.

    Counts the answer and Tool Calls once. Reasoning costs the reported
    *reasoning_tokens* when given; otherwise its readable text plus one fixed
    reservation per opaque blob in ``reasoning_meta``. Copies of the answer,
    Tool Calls or reasoning text that ``reasoning_meta`` carries for replay are
    never counted again.
    """
    visible = {key: message[key] for key in ("content", "tool_calls") if key in message}
    estimated, _ = estimate_message_tokens(visible)
    if reasoning_tokens is not None:
        return estimated + reasoning_tokens
    reasoning = message.get("reasoning")
    if isinstance(reasoning, str):
        estimated += estimate_tokens(reasoning)[0]
    _, blob_count = _normalize_opaque_reasoning_blobs(
        _deduplicate_reasoning_meta_carriers(message.get("reasoning_meta"))
    )
    return estimated + blob_count * OPAQUE_REASONING_BLOB_TOKEN_RESERVE


def estimate_json_tokens(value: Any, *, model_id: str | None = None) -> tuple[int, bool]:
    """Estimate tokens for a JSON-serializable value via its compact JSON size.

    Used for payloads that reach the provider as structured data rather than
    prose — e.g. the tool-definition array sent alongside the system prompt.
    Providers render such payloads into model context in provider-specific
    formats, so the compact JSON size is the provider-neutral approximation.
    """
    return estimate_tokens(_render_token_estimate_value(value))


def estimate_structured_tokens(value: Any, *, model_id: str | None = None) -> tuple[int, bool]:
    """Estimate tokens for a structured value, normalizing native media.

    Images use known Model rules and header dimensions; unavailable dimensions,
    unknown Models and other media use a fixed reserve. Top-level arrays count
    items separately so growing requests reuse cached counts for unchanged
    messages/Tools. Items without media or opaque reasoning are counted from
    their rendering directly. JSON framing remains an approximation of Provider
    framing.
    """

    if isinstance(value, (list, tuple)):
        return _estimate_array(value, model_id=model_id), True
    rendered = _render_without_normalization(value)
    if rendered is not None:
        return estimate_tokens(rendered)[0], True
    return _estimate_normalized(value, model_id=model_id), True


def _estimate_array(values: Sequence[Any], *, model_id: str | None) -> int:
    total = 2 + max(0, len(values) - 1)
    pending: list[tuple[bytes, str]] = []
    pending_chars = 0
    for value in values:
        if isinstance(value, (list, tuple)):
            total += _estimate_array(value, model_id=model_id)
            continue
        text = _render_without_normalization(value)
        if text is None:
            total += _estimate_normalized(value, model_id=model_id)
        elif text:
            pending.append((_content_digest(text), text))
            pending_chars += len(text)
            # Limit transient serialized text as well as lock hold time.
            if len(pending) >= 64 or pending_chars >= 131072:
                total += _count_batch(pending)
                pending.clear()
                pending_chars = 0
    if pending:
        total += _count_batch(pending)
    return total


def _count_batch(items: list[tuple[bytes, str]]) -> int:
    total = 0
    misses = []
    with _CACHE_LOCK:
        for key, text in items:
            cached = _COUNT_CACHE.get(key)
            if cached is None:
                misses.append((key, text))
            else:
                _COUNT_CACHE.move_to_end(key)
                total += cached
    # Encode misses outside the lock. Counts may already exist by now (including
    # repeated messages in this batch), so use the normal lookup before encoding.
    for key, text in misses:
        total += _count_text(text, key)
    return total


def _estimate_normalized(value: Any, *, model_id: str | None) -> int:
    """Count one item after replacing native media and opaque reasoning blobs."""
    normalized, media_tokens = _normalize_native_media(value, model_id=model_id)
    normalized, blob_count = _normalize_opaque_reasoning_blobs(normalized)
    estimated, _ = estimate_json_tokens(normalized, model_id=model_id)
    return estimated + media_tokens + blob_count * OPAQUE_REASONING_BLOB_TOKEN_RESERVE


def split_reported_reasoning(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], int]:
    """Separate replayed reasoning whose cost the Provider reported.

    Returns the messages without that reasoning and without the internal count
    field, plus the reported cost. A message whose reasoning is not replayed
    only loses the field; one without a count keeps its reasoning for the
    local estimate. Copies only the messages it changes.
    """
    result: list[Mapping[str, Any]] = []
    reported = 0
    for message in messages:
        if REPORTED_REASONING_TOKENS_FIELD not in message:
            result.append(message)
            continue
        count = message[REPORTED_REASONING_TOKENS_FIELD]
        dropped: tuple[str, ...] = (REPORTED_REASONING_TOKENS_FIELD,)
        if (
            (message.get("reasoning") or message.get("reasoning_meta"))
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count >= 0
        ):
            reported += count + REPLAYED_REASONING_FRAMING_TOKENS
            dropped = (REPORTED_REASONING_TOKENS_FIELD, "reasoning", "reasoning_meta")
        result.append({key: value for key, value in message.items() if key not in dropped})
    return result, reported


def estimate_request_input_tokens(
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    model_id: str | None = None,
) -> tuple[int, bool]:
    """Estimate one Provider request's input footprint, including Tools.

    This is the request-limit estimator, not the persisted Usage estimator. It
    counts the same Provider-visible message fields as
    :func:`estimate_message_tokens`, adds the structured Tool-definition array,
    and normalizes native base64/data-URL media so transport encoding does not
    masquerade as prose tokens. Images use Model-specific estimates where known;
    other media and unsupported image inputs retain the fixed reserve.
    """

    messages, total_tokens = split_reported_reasoning(messages)
    media_tokens = 0
    for message in messages:
        normalized, message_media_tokens = _normalize_native_media(message, model_id=model_id)
        estimated_tokens, _ = estimate_message_tokens(normalized, model_id=model_id)
        total_tokens += estimated_tokens
        media_tokens += message_media_tokens
    if tools:
        tool_tokens, _ = estimate_json_tokens(tools, model_id=model_id)
        total_tokens += tool_tokens
    total_tokens += media_tokens
    return total_tokens, True


def _render_without_normalization(value: Any) -> str | None:
    """Render *value* when normalization could not change it, else ``None``."""
    if value is None or isinstance(value, str):
        return _render_token_estimate_value(value)
    if type(value) is dict and len(value) == 2:
        content = value.get("content")
        role = value.get("role")
        if (
            type(content) is str
            and type(role) is str
            and not content.startswith("data:")
            and not role.startswith("data:")
        ):
            # Identical to sorted compact JSON. Only a data URL can normalize
            # inside this exact pair of string fields.
            return (
                '{"content":'
                + encode_basestring(content)
                + ',"role":'
                + encode_basestring(role)
                + "}"
            )
    try:
        rendered = _CANONICAL_JSON.encode(value)
    except TypeError, ValueError:
        return None
    return None if _NORMALIZATION_MARKERS.search(rendered) else rendered


def _render_token_estimate_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return _CANONICAL_JSON.encode(value)
    except TypeError, ValueError:
        return str(value)


def _normalize_native_media(
    value: Any, *, model_id: str | None = None, image: bool = False, detail: str = "auto"
) -> tuple[Any, int]:
    """Return a copy with native payloads replaced, plus their semantic tokens.

    Carry image/detail context through Chat, Responses, Messages and canonical
    Content Block wrappers. External images are reserved without fetching them.
    """

    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        media_tokens = 0
        mapping_type = value.get("type")
        image = (
            image
            or mapping_type in ("image", "image_url", "input_image")
            or str(value.get("media_type", "")).startswith("image/")
            or str(value.get("mimeType", "")).startswith("image/")
        )
        if isinstance(value.get("detail"), str):
            detail = value["detail"]
        for key, item in value.items():
            if _is_native_media_payload(value, key, item, mapping_type) or (
                image and key in {"url", "image_url", "file_id"} and isinstance(item, str)
            ):
                normalized[str(key)] = "<native-media>"
                is_image = image or (isinstance(item, str) and item.startswith("data:image/"))
                media_tokens += (
                    _image_tokens(item, model_id=model_id, detail=detail)
                    if is_image
                    else NATIVE_MEDIA_TOKEN_RESERVE
                )
                continue
            normalized_item, nested_media_tokens = _normalize_native_media(
                item, model_id=model_id, image=image, detail=detail
            )
            normalized[str(key)] = normalized_item
            media_tokens += nested_media_tokens
        return normalized, media_tokens
    if isinstance(value, (list, tuple)):
        normalized_items: list[Any] = []
        media_tokens = 0
        for item in value:
            normalized_item, nested_media_tokens = _normalize_native_media(
                item, model_id=model_id, image=image, detail=detail
            )
            normalized_items.append(normalized_item)
            media_tokens += nested_media_tokens
        return normalized_items, media_tokens
    return value, 0


def _image_dimensions(payload: str) -> tuple[int, int] | None:
    """Inspect at most 256 KiB of decoded header; never load pixels or URLs."""
    key = _content_digest(payload)
    with _CACHE_LOCK:
        if key in _IMAGE_CACHE:
            _IMAGE_CACHE.move_to_end(key)
            return _IMAGE_CACHE[key]
    from core.attachments.images import raster_dimensions

    dimensions = None
    start = 0
    if payload.startswith("data:"):
        marker = payload.find(";base64,", 0, 128)
        start = marker + len(";base64,") if marker >= 0 else len(payload)
    try:
        header = base64.b64decode(
            payload[start : start + (_IMAGE_HEADER_BYTES // 3) * 4], validate=True
        )
    except ValueError:
        pass
    else:
        dimensions = raster_dimensions(header, reject_large_header=True)
    with _CACHE_LOCK:
        _IMAGE_CACHE[key] = dimensions
        _IMAGE_CACHE.move_to_end(key)
        if len(_IMAGE_CACHE) > _IMAGE_CACHE_SIZE:
            _IMAGE_CACHE.popitem(last=False)
    return dimensions


# Model ids sharing the same image sizing, detail defaults and multiplier.
# GPT-6 Subscription measurements are recorded in providers/request-policy.md.
_OPENAI_PATCH_PROFILES = {
    "gpt-6.3-astra": "gpt-6-astra",
    "gpt-6.2-astra": "gpt-6-astra",
    "gpt-6.2-sol": "gpt-6-astra",
    "gpt-6.1-sol": "gpt-6-astra",
    "gpt-6.1-terra": "gpt-6-astra",
    "gpt-6-luna": "gpt-6-astra",
    "gpt-6-astra": "gpt-6-astra",
    "gpt-5.6-sol": "gpt-5.6",
    "gpt-5.6-terra": "gpt-5.6",
    "gpt-5.6-luna": "gpt-5.6",
    "gpt-5.5": "gpt-5.5",
    "gpt-5.4": "gpt-5.4",
    "gpt-5.4-mini": "gpt-5.4",
    "gpt-5.4-nano": "gpt-5.4",
    "gpt-5.2": "gpt-5.2",
    "gpt-4.1-mini": "gpt-4.1-mini",
}


def _image_tokens(payload: str, *, model_id: str | None, detail: str) -> int:
    """Apply documented image rules; other Models estimate from the image size.

    A Model without a documented rule counts one token per 28px patch, the
    common grid of current vision encoders, capped at the fixed reserve; only
    images whose size cannot be read keep the reserve.

    Sources (2026-09-11): developers.openai.com/api/docs/guides/images-vision,
    platform.claude.com/docs/en/build-with-claude/{vision,vision-coordinates},
    api-docs.deepseek.com/{guides/vision,quick_start/token_usage}.
    """
    model = _model_name(model_id)
    if detail not in {"low", "high", "original", "auto"}:
        return NATIVE_MEDIA_TOKEN_RESERVE
    tile = re.fullmatch(
        r"(gpt-4o-mini|gpt-4o|gpt-4\.1|gpt-5\.1|gpt-5|o1-pro|o1|o3)(?:-\d{4}-\d{2}-\d{2})?",
        model,
    )
    patch = _OPENAI_PATCH_PROFILES.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model))
    claude = re.fullmatch(
        r"claude-(?:(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:[.-](\d+))?|(\d+)[.-](\d+)-(?:opus|sonnet|haiku))(?:-\d{8}|-latest)?",
        model,
    )
    deepseek = model in {"deepseek-flash", "deepseek-v4.1-flash", "deepseek-v4-flash-vision-exp"}
    if tile:
        family = tile[1]
        base, per_tile = (
            (2833, 5667)
            if family == "gpt-4o-mini"
            else (70, 140)
            if family.startswith("gpt-5")
            else (75, 150)
            if family.startswith("o")
            else (85, 170)
        )
        if detail == "low":
            return base
        if detail == "original":
            return NATIVE_MEDIA_TOKEN_RESERVE
    dimensions = _image_dimensions(payload)
    if dimensions is None:
        return NATIVE_MEDIA_TOKEN_RESERVE
    width, height = dimensions
    if not (tile or patch or claude or deepseek):
        return min(NATIVE_MEDIA_TOKEN_RESERVE, math.ceil(width / 28) * math.ceil(height / 28))
    if tile:
        scale = min(1, 2048 / max(width, height), 768 / min(width, height))
        width, height = max(1, math.floor(width * scale)), max(1, math.floor(height * scale))
        return base + per_tile * math.ceil(width / 512) * math.ceil(height / 512)
    if patch:
        multiplier = 1.62 if patch == "gpt-4.1-mini" else 1.2
        budget: int | None
        if patch in {"gpt-5.2", "gpt-4.1-mini"}:
            if detail == "original":
                return NATIVE_MEDIA_TOKEN_RESERVE
            edge, budget = 2048, 6144
        else:
            modern = patch in {"gpt-6-astra", "gpt-5.6", "gpt-5.5"}
            if detail == "auto":
                detail = "original" if modern else "high"
            if detail == "low":
                edge, budget = (512, None) if modern else (2048, 6144)
            elif detail == "original":
                edge, budget = (65535, None) if patch != "gpt-5.5" and modern else (6000, 10000)
            else:
                edge, budget = (65535 if patch == "gpt-6-astra" else 2048), 2500
        return math.ceil(_patch_count(width, height, edge=edge, budget=budget) * multiplier)
    if claude:
        version = (int(claude[1] or claude[3]), int(claude[2] or claude[4] or 0))
        return _claude_image_tokens(width, height, high_resolution=version >= (4, 7))
    if detail == "low":
        scale = min(1, 512 / max(width, height))
        width, height = max(1, int(width * scale)), max(1, int(height * scale))
    return _deepseek_image_tokens(width, height)


def _patch_count(width: int, height: int, *, edge: int, budget: int | None) -> int:
    scale = min(1, edge / max(width, height))
    width, height = max(1, round(width * scale)), max(1, round(height * scale))
    if budget is not None and math.ceil(width / 32) * math.ceil(height / 32) > budget:
        scale = math.sqrt(32 * 32 * budget / (width * height))
        scaled_w, scaled_h = width * scale / 32, height * scale / 32
        # Extreme aspect ratios need at least one patch on the short edge.
        if min(scaled_w, scaled_h) < 1:
            return budget
        scale *= min(math.floor(scaled_w) / scaled_w, math.floor(scaled_h) / scaled_h)
        width, height = max(1, math.floor(width * scale)), max(1, math.floor(height * scale))
    return math.ceil(width / 32) * math.ceil(height / 32)


def _claude_image_tokens(width: int, height: int, *, high_resolution: bool) -> int:
    edge, budget = (2576, 4784) if high_resolution else (1568, 1568)
    width, height = max(width, height), min(width, height)

    def fits(w: int, h: int) -> bool:
        columns, rows = math.ceil(w / 28), math.ceil(h / 28)
        return columns * 28 <= edge and rows * 28 <= edge and columns * rows <= budget

    if not fits(width, height):
        aspect = width / height
        low, high = 1, width
        while low + 1 < high:
            middle = (low + high) // 2
            if fits(middle, max(round(middle / aspect), 1)):
                low = middle
            else:
                high = middle
        width, height = low, max(round(low / aspect), 1)
    return math.ceil(width / 28) * math.ceil(height / 28)


def _deepseek_image_tokens(width: int, height: int) -> int:
    """V4.1/Flash calculator: 14px patches, 3x downsampling, row separators.

    Repeat preprocessing until dimensions stabilize, as in the official local
    calculator. An unexpected non-convergence keeps the documented 1024 ceiling.
    """
    previous = None
    for _ in range(10):
        if width * height < 544 * 544:
            scale = math.sqrt(544 * 544 / (width * height))
            width, height = max(1, int(width * scale)), max(1, int(height * scale))
        width, height = math.ceil(width / 14) * 14, math.ceil(height / 14) * 14
        rows, columns = math.ceil(height / 42), math.ceil(width / 42)
        count = rows * (columns + 1) + 2
        if count > 1024:
            aspect = height / width
            columns_f = math.sqrt(1022 / aspect + 0.25) - 0.5
            rows_f = columns_f * aspect
            if columns_f < 1:
                width, height = 42, 511 * 42
            elif rows_f < 1:
                width, height = 1021 * 42, 42
            else:
                scale = min(int(columns_f) * 42 / width, int(rows_f) * 42 / height)
                width, height = (
                    max(14, int(width * scale / 14) * 14),
                    max(14, int(height * scale / 14) * 14),
                )
            rows, columns = math.ceil(height / 42), math.ceil(width / 42)
            count = rows * (columns + 1) + 2
        current = (width, height, count)
        if current == previous:
            return min(1024, count)
        previous = current
    return 1024


def _normalize_opaque_reasoning_blobs(value: Any) -> tuple[Any, int]:
    """Return a token-estimation copy with oversized opaque reasoning blobs replaced.

    Replayable reasoning metadata mixes compact identifiers with large opaque
    continuity blobs — signatures, encrypted thinking state. Inside
    ``reasoning_details`` items any oversized non-``text`` string counts as a
    blob; outside them only the well-known :data:`OPAQUE_REASONING_BLOB_KEYS`
    continuity keys do. Providers bill such blobs by their decoded content
    rather than by encoded character count, so budgeting replaces each one with
    a fixed reservation per blob. Returns the normalized copy and the number of
    replaced blobs.
    """

    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        blob_count = 0
        for key, item in value.items():
            if key == "reasoning_details" and isinstance(item, list):
                compacted_items, detail_blob_count = _compact_reasoning_details(item)
                normalized[str(key)] = compacted_items
                blob_count += detail_blob_count
            elif (
                key in OPAQUE_REASONING_BLOB_KEYS
                and isinstance(item, str)
                and len(item) >= OPAQUE_REASONING_BLOB_MIN_CHARS
            ):
                normalized[str(key)] = "<opaque-reasoning>"
                blob_count += 1
            elif key in OPAQUE_REASONING_BLOB_KEYS and isinstance(item, (list, tuple)):
                normalized_items: list[Any] = []
                for nested_item in item:
                    if (
                        isinstance(nested_item, str)
                        and len(nested_item) >= OPAQUE_REASONING_BLOB_MIN_CHARS
                    ):
                        normalized_items.append("<opaque-reasoning>")
                        blob_count += 1
                    else:
                        normalized_item, nested_blob_count = _normalize_opaque_reasoning_blobs(
                            nested_item
                        )
                        normalized_items.append(normalized_item)
                        blob_count += nested_blob_count
                normalized[str(key)] = normalized_items
            else:
                normalized_item, nested_blob_count = _normalize_opaque_reasoning_blobs(item)
                normalized[str(key)] = normalized_item
                blob_count += nested_blob_count
        return normalized, blob_count
    if isinstance(value, list):
        normalized_list: list[Any] = []
        blob_count = 0
        for item in value:
            normalized_item, nested_blob_count = _normalize_opaque_reasoning_blobs(item)
            normalized_list.append(normalized_item)
            blob_count += nested_blob_count
        return normalized_list, blob_count
    if isinstance(value, tuple):
        normalized_tuple, blob_count = _normalize_opaque_reasoning_blobs(list(value))
        return tuple(normalized_tuple), blob_count
    return value, 0


def _deduplicate_reasoning_meta_carriers(value: Any) -> Any:
    """Keep only the strongest copy of redundant Responses reasoning state.

    Responses normalization retains the complete ordered ``response_output``
    alongside two derived compatibility views: its reasoning-only item subset
    and the encrypted-content scalar list. No Provider sends all three views as
    separate Context, so the generic fallback estimator must not count them as
    independent prompt material.
    """

    if not isinstance(value, Mapping):
        return value
    normalized = dict(value)
    if isinstance(normalized.get(REASONING_META_RESPONSE_OUTPUT_KEY), list):
        normalized.pop(REASONING_META_REASONING_ITEMS_KEY, None)
        normalized.pop(REASONING_META_ENCRYPTED_CONTENT_KEY, None)
    elif isinstance(normalized.get(REASONING_META_REASONING_ITEMS_KEY), list):
        normalized.pop(REASONING_META_ENCRYPTED_CONTENT_KEY, None)
    return normalized


def _normalize_reasoning_detail(detail: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Replace oversized non-text strings inside one reasoning-details item."""

    normalized: dict[str, Any] = {}
    blob_count = 0
    for key, item in detail.items():
        if (
            key != REASONING_TEXT_FIELD
            and isinstance(item, str)
            and len(item) >= OPAQUE_REASONING_BLOB_MIN_CHARS
        ):
            normalized[str(key)] = "<opaque-reasoning>"
            blob_count += 1
        else:
            normalized[str(key)] = item
    return normalized, blob_count


def _compact_reasoning_details(details: list[Any]) -> tuple[list[Any], int]:
    """Normalize one ``reasoning_details`` list for estimation.

    Replaces oversized non-text blob strings with fixed reservations and merges
    consecutive id-less same-shape text fragments into single items — mirroring
    the adapter's stream accumulation, so sessions persisted before that fix
    (one item per streamed delta) are budgeted by their real content size.
    """

    compacted: list[Any] = []
    blob_count = 0
    for detail in details:
        if not isinstance(detail, Mapping):
            compacted.append(detail)
            continue
        normalized_detail, detail_blob_count = _normalize_reasoning_detail(detail)
        blob_count += detail_blob_count
        previous = compacted[-1] if compacted else None
        previous_text = previous.get("text") if isinstance(previous, Mapping) else None
        if (
            isinstance(previous, Mapping)
            and isinstance(previous_text, str)
            and continues_reasoning_text_block(previous, normalized_detail)
        ):
            compacted[len(compacted) - 1] = {
                **previous,
                "text": previous_text + normalized_detail["text"],
            }
            continue
        compacted.append(normalized_detail)
    return compacted, blob_count


_REASONING_TEXT_FIELDS = frozenset({"id", "type", "format", "index", "text"})


def continues_reasoning_text_block(previous: Any, incoming: Any) -> bool:
    """Whether a reasoning-details fragment continues the previous block.

    Both must be id-less mappings sharing ``type``, ``format``, and ``index``
    with string ``text`` on each side, and the incoming text must be delta-sized
    so a provider repeating a complete snapshot per sibling Tool Call keeps its
    copies as separate items. Shared by the adapter's stream accumulator and the
    estimator's list compaction so both see the same logical blocks.
    """

    if not isinstance(previous, Mapping) or not isinstance(incoming, Mapping):
        return False
    incoming_text = incoming.get("text")
    if (
        not isinstance(incoming_text, str)
        or not 0 < len(incoming_text) <= REASONING_TEXT_DELTA_MERGE_MAX_CHARS
    ):
        return False
    if not isinstance(previous.get("text"), str):
        return False
    return (
        previous.get("id") is None
        and incoming.get("id") is None
        and previous.get("type") == incoming.get("type")
        and previous.get("format") == incoming.get("format")
        and previous.get("index") == incoming.get("index")
        # A signature or another opaque Provider field starts a different
        # replay record, even when the readable text looks like a continuation.
        and (
            (
                _REASONING_TEXT_FIELDS.issuperset(previous)
                and _REASONING_TEXT_FIELDS.issuperset(incoming)
            )
            or {k: v for k, v in previous.items() if k not in _REASONING_TEXT_FIELDS}
            == {k: v for k, v in incoming.items() if k not in _REASONING_TEXT_FIELDS}
        )
    )


def _is_native_media_payload(
    container: Mapping[str, Any],
    key: Any,
    value: Any,
    container_type: Any,
) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("data:") and ";base64," in value[:128]:
        return True
    if key == "base64" and isinstance(container.get("media_type"), str):
        return True
    if key == "data" and container_type == "base64":
        return True
    if key == "data" and isinstance(container.get("mimeType"), str):
        return True
    return key == "data" and isinstance(container.get("format"), str)
