"""Chat Completions message serialization and response normalization."""

from __future__ import annotations

import json
import marshal
import math
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Any

from core.attachments.images import image_data_url
from core.providers._chat_completions_constants import (
    _OPENAI_INPUT_AUDIO_FORMATS,
    OPENAI_CONTENT_FILTER_FINISH_REASONS,
    OPENAI_ERROR_FINISH_REASONS,
    OPENAI_NATIVE_TRANSPORT_FINISH_REASONS,
    OPENAI_REASONING_KEYS,
    OPENAI_REASONING_META_KEYS,
    OPENAI_TOOL_FINISH_REASONS,
    OPENAI_TRUNCATED_FINISH_REASONS,
)
from core.providers._opencode_usage import apply_opencode_tokens, opencode_usage
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_ERROR,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TerminalOutcome,
    neutralize_system_reminder_tags,
    normalize_tool_call_candidates,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
)
from core.providers.reasoning import (
    REASONING_REPLAY_FIDELITY_META_ONLY,
    REASONING_REPLAY_FIDELITY_READABLE_ONLY,
    ReasoningReplayFidelity,
    normalize_thinking_effort,
    reasoning_token_count,
)
from core.providers.tool_schema import ToolSchemaProfile, render_tool_definitions
from core.providers.wire_profile import WireProfile
from core.usage import discard_inconsistent_token_subsets, request_token_count


def _openai_transport_failure(
    finish_reason: Any,
    native_finish_reason: Any,
) -> NetworkError | ProviderError | None:
    """Return a retryable error when a finish reports a failed inference or transport.

    GLM (Z.ai) ends a turn whose inference failed with
    ``finish_reason=network_error`` ("model inference exception", Zhipu's Chat
    Completion reference, read 2026-10-22, not live-probed); like a dropped
    transport, Chat restarts the stream.

    A ``stop`` can also conceal an upstream transport drop. Observed 2026-08-24
    on OpenRouter ``stealth/ox-alpha``: HTTP 200 SSE with empty
    ``delta.content``, ``finish_reason=stop``, and
    ``native_finish_reason=network_error``. Treating that as a completed stop
    makes Chat try to persist an empty Assistant turn and die on validation,
    with no stream restart.
    """

    if finish_reason == "network_error":
        return NetworkError("Provider stream ended with finish_reason=network_error")
    if (
        finish_reason != "stop"
        or not isinstance(native_finish_reason, str)
        or native_finish_reason not in OPENAI_NATIVE_TRANSPORT_FINISH_REASONS
    ):
        return None
    if native_finish_reason == "network_error":
        return NetworkError("Provider stream ended with native_finish_reason=network_error")
    return ProviderError(
        "Provider stream ended with native_finish_reason=server_error",
        retryable=True,
    )


def _normalize_openai_finish_reason(
    finish_reason: Any,
    *,
    has_tool_calls: bool,
) -> TerminalOutcome:
    if not isinstance(finish_reason, str):
        # A malformed reason (an array, an object) names no outcome.
        return TERMINAL_OUTCOME_UNKNOWN
    if finish_reason in OPENAI_TOOL_FINISH_REASONS:
        return TERMINAL_OUTCOME_TOOL_CALLS
    if finish_reason == "stop":
        return TERMINAL_OUTCOME_TOOL_CALLS if has_tool_calls else TERMINAL_OUTCOME_STOP
    if finish_reason in OPENAI_TRUNCATED_FINISH_REASONS:
        return TERMINAL_OUTCOME_OUTPUT_TRUNCATED
    if finish_reason in OPENAI_CONTENT_FILTER_FINISH_REASONS:
        return TERMINAL_OUTCOME_CONTENT_FILTERED
    if finish_reason in OPENAI_ERROR_FINISH_REASONS:
        return TERMINAL_OUTCOME_ERROR
    return TERMINAL_OUTCOME_UNKNOWN


def _openai_choice(response: Mapping[str, Any]) -> dict[str, Any]:
    """Use choice zero throughout the response, even if another choice arrives first."""
    choices = response.get("choices")
    if not isinstance(choices, list):
        return {}
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        index = choice.get("index")
        if not isinstance(index, bool) and index in (0, "0"):
            return choice
    # Compatible servers may omit indexes. Keep just the first such choice.
    if choices and isinstance(choices[0], dict) and choices[0].get("index") is None:
        return choices[0]
    return {}


def _extract_openai_terminal_outcome(
    response: dict[str, Any],
    *,
    has_tool_calls: bool,
) -> TerminalOutcome:
    choice = _openai_choice(response)
    transport_failure = _openai_transport_failure(
        choice.get("finish_reason"),
        choice.get("native_finish_reason"),
    )
    if transport_failure is not None:
        raise transport_failure
    return _normalize_openai_finish_reason(
        choice.get("finish_reason"),
        has_tool_calls=has_tool_calls,
    )


def _to_openai_input_message(
    message: dict[str, Any],
    format_user_part: Callable[[Any], dict[str, Any]],
) -> dict[str, Any]:
    """Encode a non-Assistant message with the selected Adapter's media codec."""
    role = message.get("role")
    if role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message["tool_call_id"],
            "content": tool_result_text(
                message["content"], content_blocks=tool_result_content_blocks(message)
            ),
        }
    content = message.get("content", "")
    if role == "user" and isinstance(content, list):
        content = [format_user_part(part) for part in content]
    return {"role": role, "content": content}


def _to_openai_user_content_part(part: Any) -> dict[str, Any]:
    if not isinstance(part, dict):
        return {"type": "text", "text": "" if part is None else str(part)}

    part_type = part.get("type")
    if part_type == "media":
        base64_data = part.get("base64")
        media_type = part.get("media_type")
        if not isinstance(base64_data, str) or not isinstance(media_type, str) or not media_type:
            raise ProviderError(
                "media content block requires string base64 and media_type fields",
                retryable=False,
            )
        if media_type.startswith("image/"):
            return {
                "type": "image_url",
                "image_url": {"url": image_data_url(media_type, base64_data)},
            }
        audio_format = _OPENAI_INPUT_AUDIO_FORMATS.get(media_type)
        if audio_format is not None:
            return {
                "type": "input_audio",
                "input_audio": {"data": base64_data, "format": audio_format},
            }
        raise ProviderError(
            f"unsupported media type for OpenAI-compatible wire: {media_type}",
            retryable=False,
        )

    if part_type == "document":
        return _to_openai_file_part(part)

    if part_type == "text":
        text = part.get("text")
        return {"type": "text", "text": "" if text is None else str(text)}

    return dict(part)


def _to_openai_file_part(part: dict[str, Any]) -> dict[str, Any]:
    """Translate a canonical document block into an OpenAI Chat Completions ``file`` part.

    Wire shape verified against the OpenAI Chat Completions file-input API: the
    bytes ride as a ``data:<mime>;base64,...`` URL under ``file_data`` with the
    original ``filename``. Declaring which adapters' wires actually carry
    documents stays in ``wire_media_support`` — this is encoding only.
    """
    base64_data = part.get("base64")
    media_type = part.get("media_type")
    filename = part.get("filename")
    if (
        not isinstance(base64_data, str)
        or not isinstance(media_type, str)
        or not media_type
        or not isinstance(filename, str)
        or not filename
    ):
        raise ProviderError(
            "document content block requires string base64, media_type, and filename fields",
            retryable=False,
        )
    return {
        "type": "file",
        "file": {
            "filename": filename,
            "file_data": f"data:{media_type};base64,{base64_data}",
        },
    }


class _ArgumentEncodings:
    """Bounded JSON renderings shared by the wire workers of one Run."""

    def __init__(self) -> None:
        self.items: OrderedDict[tuple[bool, bytes], str] = OrderedDict()
        self.size = 0
        self.lock = Lock()


_ARGUMENT_ENCODINGS: ContextVar[_ArgumentEncodings | None] = ContextVar(
    "argument_encodings", default=None
)


@contextmanager
def cache_tool_argument_encodings() -> Iterator[None]:
    """Reuse only equal outgoing arguments after history masking and route selection."""
    cache = _ArgumentEncodings()
    try:
        with _ARGUMENT_ENCODINGS.set(cache):
            yield
    finally:
        with cache.lock:
            cache.items.clear()
            cache.size = 0


def _arguments_json(arguments: Any, escape: bool) -> str:
    cache = _ARGUMENT_ENCODINGS.get()
    key: tuple[bool, bytes] | None = None
    if cache is not None:
        try:
            # This in-process value snapshot preserves JSON member order, numeric
            # types and negative zero, even after a caller mutates a nested value.
            # This key never crosses a trust or process boundary.
            snapshot = marshal.dumps(arguments, 2, allow_code=False)
        except ValueError, TypeError, RecursionError:
            pass  # The ordinary JSON encoder decides unsupported inputs.
        else:
            if len(snapshot) <= 256 * 1024:
                key = (escape, snapshot)
                with cache.lock:
                    if (existing := cache.items.get(key)) is not None:
                        cache.items.move_to_end(key)
                        return existing
                # Encode the exact snapshot even if a different task now edits
                # the original argument object. Only locally produced keys enter here.
                arguments = marshal.loads(snapshot, allow_code=False)
    encoded = json.dumps(
        _escape_rfl_parameter_end(arguments) if escape else arguments, separators=(",", ":")
    )
    if cache is not None and key is not None and len(encoded) <= 256 * 1024:
        with cache.lock:
            if key not in cache.items:
                cache.items[key] = encoded
                cache.size += len(key[1]) + len(encoded)
                while cache.size > 4 * 1024 * 1024 or len(cache.items) > 1024:
                    (_, data), value = cache.items.popitem(last=False)
                    cache.size -= len(data) + len(value)
    return encoded


def _to_openai_assistant_message(
    message: dict[str, Any], *, escape_rfl_parameter_end: bool = False
) -> dict[str, Any]:
    openai_message: dict[str, Any] = {
        "role": "assistant",
        "content": message.get("content"),
    }
    if message.get("tool_calls") is not None:
        openai_message["tool_calls"] = [
            {
                "id": tool_call["id"],
                "type": "function",
                "function": {
                    "name": tool_call["name"],
                    "arguments": _arguments_json(
                        tool_call.get("arguments", {}), escape_rfl_parameter_end
                    ),
                },
            }
            for tool_call in message["tool_calls"]
        ]
    if openai_message.get("content") is None and "tool_calls" not in openai_message:
        openai_message["content"] = ""
    _apply_openai_reasoning_meta(openai_message, message.get("reasoning_meta"))
    return openai_message


def apply_assistant_replay(
    wire: dict[str, Any],
    message: Mapping[str, Any],
    *,
    profile: WireProfile,
    fidelity: ReasoningReplayFidelity,
) -> dict[str, Any]:
    """Convert an internal assistant message to its wire representation.

    Serialization carries exactly one reasoning class per the adapter's
    declared :meth:`reasoning_replay_fidelity`: opaque meta when the turn
    captured it and the declaration allows meta, otherwise the readable
    text — never both. The readable text rides in the wire profile's
    ``replay.history_field``; a wire without one never receives readable
    reasoning. With ``replay.echo_empty_on_tool_calls`` a Tool-call turn
    that carries no readable reasoning gets an empty carrier.
    """
    reasoning_meta = message.get("reasoning_meta")
    if fidelity != REASONING_REPLAY_FIDELITY_READABLE_ONLY and isinstance(reasoning_meta, Mapping):
        chunks = reasoning_meta.get("content_chunks")
        if isinstance(chunks, list) and all(isinstance(item, Mapping) for item in chunks):
            wire["content"] = [
                {
                    **item,
                    "refusal": neutralize_system_reminder_tags(item["refusal"]),
                }
                if item.get("type") == "refusal" and isinstance(item.get("refusal"), str)
                else dict(item)
                for item in chunks
            ]
            return wire
    replay = profile.replay
    carrier = replay.history_field
    if fidelity == REASONING_REPLAY_FIDELITY_META_ONLY or carrier is None:
        # Strict/block-shaped wires never take a top-level readable field.
        return wire

    reasoning = message.get("reasoning")
    readable = isinstance(reasoning, str) and bool(reasoning)
    if fidelity == REASONING_REPLAY_FIDELITY_READABLE_ONLY:
        # Wires with no meta class; stray meta keys are stripped defensively.
        for key in OPENAI_REASONING_META_KEYS:
            wire.pop(key, None)
        if readable:
            wire[carrier] = reasoning
    elif readable and not any(key in wire for key in OPENAI_REASONING_META_KEYS):
        # ``meta_preferred``: meta supersedes duplicated plaintext
        # (OpenRouter's documented contract); readable text stays the
        # lossless fallback only when no meta was captured.
        wire[carrier] = reasoning
    if replay.echo_empty_on_tool_calls and wire.get("tool_calls"):
        # Some backends reject a historical Tool Call without the carrier,
        # also when the Model produced no reasoning for it.
        wire.setdefault(carrier, "")
    return wire


def _escape_rfl_parameter_end(value: Any) -> Any:
    """Escape a reserved delimiter in historical argument values, without mutation.

    Cat Jam's prompt renderer rejects this closing marker inside a Tool argument
    even when JSON-escaped. Only the profiled outgoing history uses this visible
    spelling; canonical arguments, property names and Tool execution stay exact.
    """

    if isinstance(value, str):
        return value.replace("</rfl:parameter>", "&lt;/rfl:parameter&gt;")
    if isinstance(value, dict):
        return {key: _escape_rfl_parameter_end(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_escape_rfl_parameter_end(item) for item in value]
    return value


def _apply_openai_tools(
    payload: dict[str, Any],
    kwargs: dict[str, Any],
    *,
    profile: ToolSchemaProfile,
) -> None:
    tools = kwargs.pop("tools", None)
    if not tools:
        return
    rendered = render_tool_definitions(
        tools,
        profile=profile,
    )
    payload["tools"] = [{"type": "function", "function": tool} for tool in rendered]


def _selected_thinking_effort(kwargs: Mapping[str, Any]) -> str:
    """Return the agent-selected reasoning effort from request kwargs.

    Mirrors ``_apply_openai_reasoning``'s precedence (``thinking_effort`` wins
    over a raw ``reasoning_effort``) but does not mutate kwargs, so it can read
    the selection before the payload builder consumes it for the observability
    signals. Returns the canonical effort, or an empty string when none was set.
    """
    thinking_effort = kwargs.get("thinking_effort") or ""
    reasoning_effort = kwargs.get("reasoning_effort") or ""
    return normalize_thinking_effort(thinking_effort or reasoning_effort)


def _merge_stream_usage_options(payload: dict[str, Any]) -> None:
    stream_options = payload.get("stream_options")
    if isinstance(stream_options, dict):
        payload["stream_options"] = {**stream_options, "include_usage": True}
        return
    payload["stream_options"] = {"include_usage": True}


def _extract_openai_tool_calls(message: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    raw_tool_calls = message.get("tool_calls")
    if not raw_tool_calls:
        return None
    raw_call_values = raw_tool_calls if isinstance(raw_tool_calls, list) else [raw_tool_calls]
    tool_calls: list[dict[str, Any]] = []
    for position, raw_call_value in enumerate(raw_call_values):
        raw_call = raw_call_value if isinstance(raw_call_value, Mapping) else {}
        function_value = raw_call.get("function")
        function = function_value if isinstance(function_value, Mapping) else {}
        tool_calls.extend(
            normalize_tool_call_candidates(
                tool_call_id=raw_call.get("id"),
                name=function.get("name"),
                arguments=function.get("arguments"),
                fallback_id=f"tool_call_{position}",
            )
        )
    return tool_calls or None


def _find_openai_reasoning(
    message: Mapping[str, Any], fields: Sequence[str] = OPENAI_REASONING_KEYS
) -> tuple[str, str] | None:
    """Return ``(field, text)`` of the first readable reasoning on a message.

    ``fields`` is the wire profile's ``response.reasoning_fields`` in priority
    order; only non-empty string values count, and an opaque reasoning carrier
    named there (``OPENAI_REASONING_META_KEYS``) never yields readable text.
    """

    for field in fields:
        if field in OPENAI_REASONING_META_KEYS:
            continue
        value = message.get(field)
        if isinstance(value, str) and value:
            return field, value
    return None


def _extract_openai_reasoning(
    message: Mapping[str, Any], *, fields: Sequence[str] = OPENAI_REASONING_KEYS
) -> str | None:
    """Return the readable reasoning text from an assistant message or delta."""

    content = message.get("content")
    if isinstance(content, list):
        thinking = "".join(
            _chat_content_chunk_text(item)
            for item in content
            if isinstance(item, dict) and item.get("type") == "thinking"
        )
        if thinking:
            return thinking
    found = _find_openai_reasoning(message, fields)
    return found[1] if found is not None else None


def _chat_content_chunk_text(chunk: Mapping[str, Any]) -> str:
    """Read text and Mistral ThinkChunks, including nested thinking text."""
    if chunk.get("type") == "refusal":
        value = chunk.get("refusal")
        return value if isinstance(value, str) else ""
    value = chunk.get("thinking") if chunk.get("type") == "thinking" else chunk.get("text")
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            item["text"]
            for item in value
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )
    return ""


def _extract_openai_reasoning_meta(
    message: Mapping[str, Any], *, include_content_chunks: bool = True
) -> dict[str, Any] | None:
    """Return the opaque reasoning-meta fields (``OPENAI_REASONING_META_KEYS``)."""

    meta: dict[str, Any] = {}
    for key in OPENAI_REASONING_META_KEYS:
        if key in message:
            meta[key] = message[key]
    if include_content_chunks:
        content = message.get("content")
        if isinstance(content, list):
            meta["content_chunks"] = [dict(item) for item in content if isinstance(item, Mapping)]
    return meta or None


def _openai_response_message(response: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The selected choice's message, or ``None`` for a malformed shape."""

    message = _openai_choice(response).get("message")
    return message if isinstance(message, Mapping) else None


def _openai_response_carries_reasoning(
    response: Mapping[str, Any], *, fields: Sequence[str] = OPENAI_REASONING_KEYS
) -> bool:
    """Return whether a completed response returned any Reasoning state.

    Non-empty visible reasoning text or non-empty opaque reasoning meta (for
    example ``reasoning_details``) counts. Diagnostic-only: a malformed
    response shape is reported as carrying nothing instead of raising, so
    normalization keeps owning shape errors.
    """

    message = _openai_response_message(response)
    if message is None:
        return False
    if _extract_openai_reasoning(message, fields=fields) is not None:
        return True
    meta = _extract_openai_reasoning_meta(message)
    if meta is None:
        return False
    chunks = meta.pop("content_chunks", [])
    return any(meta.values()) or any(item.get("type") == "thinking" for item in chunks)


def _apply_openai_reasoning_meta(
    message: dict[str, Any],
    reasoning_meta: Any,
) -> None:
    if not isinstance(reasoning_meta, dict):
        return
    for key in OPENAI_REASONING_META_KEYS:
        if key in reasoning_meta:
            message[key] = reasoning_meta[key]


def _extract_openai_usage(response: dict[str, Any]) -> dict[str, Any] | None:
    """Extract token usage and Provider timings from an OpenAI-compatible response.

    Maps ``prompt_tokens`` → ``input_tokens`` and
    ``completion_tokens`` → ``output_tokens``, and reads llama.cpp's sibling
    ``timings`` prompt and decode measurements even when ``usage`` is absent.
    """
    raw_usage = response.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else None
    normalized = opencode_usage(usage) if usage is not None else {}
    if usage is not None:
        for field, count in (
            ("input_tokens", request_token_count(usage.get("prompt_tokens"))),
            ("output_tokens", request_token_count(usage.get("completion_tokens"))),
            ("cache_read_tokens", _openai_cached_prompt_tokens(usage)),
            ("cache_write_tokens", _openai_cache_write_tokens(usage)),
            ("reasoning_tokens", reasoning_token_count(usage)),
        ):
            if count is not None:
                normalized[field] = count
    timings = response.get("timings")
    if isinstance(timings, dict):
        # llama.cpp times only newly processed prompt tokens. The cache adds
        # to that count, whereas usage.prompt_tokens already includes it.
        cached = request_token_count(timings.get("cache_n"))
        processed = request_token_count(timings.get("prompt_n"))
        if cached is not None:
            normalized.setdefault("cache_read_tokens", cached)
            if (
                processed is not None
                and (total := request_token_count(cached + processed)) is not None
            ):
                normalized.setdefault("input_tokens", total)
        speed = _optional_positive_finite_number(timings.get("predicted_per_second"))
        if speed is not None:
            normalized["reported_output_tokens_per_second"] = speed
            duration_ms = _optional_positive_finite_number(timings.get("predicted_ms"))
            if duration_ms is not None:
                normalized["reported_output_duration_ms"] = duration_ms
    if usage is not None:
        apply_opencode_tokens(normalized, usage, prompt_style="chat")
    discard_inconsistent_token_subsets(normalized)
    return normalized or None


def _extract_stream_usage(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """Extract token usage or Provider timings from an OpenAI-compatible streaming chunk.

    Yields a usage delta when the chunk contains usable token counters,
    OpenCode billing metadata, or valid llama.cpp ``timings``. Maps
    ``prompt_tokens`` → ``input_tokens`` and ``completion_tokens`` →
    ``output_tokens``; an absent counter remains absent for Chat to estimate
    independently.

    Returns ``None`` when the chunk has no usable usage or timing data, so that
    callers can skip yielding anything.
    """
    usage = _extract_openai_usage(chunk)
    return {"type": "usage", **usage} if usage is not None else None


def _openai_cached_prompt_tokens(usage: Mapping[str, Any]) -> int | None:
    """Read cache-hit tokens from common OpenAI-compatible response shapes.

    Cached tokens are a subset of ``prompt_tokens`` on the OpenAI wire,
    so no input-token adjustment is needed.
    """
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        cached_tokens = request_token_count(details.get("cached_tokens"))
        if cached_tokens is not None:
            return cached_tokens
    for key in ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cached_tokens"):
        cached_tokens = request_token_count(usage.get(key))
        if cached_tokens is not None:
            return cached_tokens
    return None


def _openai_cache_write_tokens(usage: Mapping[str, Any]) -> int | None:
    """Read cache-creation tokens from common compatible response shapes."""
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        for key in ("cache_write_tokens", "cache_creation_tokens"):
            cache_write_tokens = request_token_count(details.get(key))
            if cache_write_tokens is not None:
                return cache_write_tokens
    cache_write_tokens = request_token_count(usage.get("cache_creation_input_tokens"))
    if cache_write_tokens is not None:
        return cache_write_tokens
    return None


def _optional_positive_finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None
