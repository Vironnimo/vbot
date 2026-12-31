"""Ollama wire."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from core.providers._ollama_constants import (
    _OLLAMA_OPENAI_PATH,
    _OLLAMA_TOOL_DONE_REASONS,
)
from core.providers._tool_calls import claim_tool_call_id
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TerminalOutcome,
    normalize_tool_call_candidates,
    project_tool_result_content_fallbacks,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.errors import ProviderError
from core.usage import bounded_usage_count, discard_inconsistent_token_subsets, request_token_count

if TYPE_CHECKING:
    from core.attachments.images import ImageConverter


def _ollama_openai_base_url(native_base_url: str) -> str:
    """Return the OpenAI-compatible base for a native Ollama base URL."""

    normalized = native_base_url.rstrip("/")
    return (
        normalized
        if normalized.endswith(_OLLAMA_OPENAI_PATH)
        else f"{normalized}{_OLLAMA_OPENAI_PATH}"
    )


def _repack_ollama_pngs(
    payload: dict[str, Any], converter: ImageConverter, *, allow_webp: bool
) -> tuple[dict[str, Any], bool]:
    """Compact native images, keeping local GGUF requests in PNG."""
    from core.attachments.images import ReadImageData

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload, False
    updated = None
    substituted_webp = False
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        images = message.get("images")
        if not isinstance(images, list):
            continue
        repacked = None
        notes = []
        for image_index, image in enumerate(images):
            if not isinstance(image, str):
                continue
            smaller: str | None
            if allow_webp and isinstance(image, ReadImageData):
                compact = converter.compact_read_image(image, repack_png=True)
                if compact is None:
                    continue
                substituted_webp |= compact.media_type == "image/webp"
                if compact.note:
                    notes.append(f"[For the current Model, {compact.note}.]")
                smaller = compact.data
            else:
                smaller = converter.repack_inline_png(image)
            if smaller:
                if repacked is None:
                    repacked = list(images)
                repacked[image_index] = smaller
        if repacked is not None:
            if updated is None:
                updated = list(messages)
            changed = {**message, "images": repacked}
            if notes:
                changed["content"] = "\n".join([message.get("content", ""), *notes])
            updated[index] = changed
    return ({**payload, "messages": updated} if updated is not None else payload), substituted_webp


def _to_ollama_messages(
    messages: list[dict[str, Any]], *, history_field: str | None
) -> list[dict[str, Any]]:
    """Convert canonical messages; readable reasoning replays under ``history_field``."""

    result = []
    for message in project_tool_result_content_fallbacks(messages):
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, list):
            # Native Ollama keeps one flat text and one image list per message.
            # Partition at each return to text to retain the image positions.
            start = 0
            after_image = False
            for index, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "media":
                    after_image = True
                elif after_image:
                    result.append(
                        _to_ollama_message(
                            {**message, "content": content[start:index]},
                            history_field=history_field,
                        )
                    )
                    start = index
                    after_image = False
            if start:
                message = {**message, "content": content[start:]}
        result.append(_to_ollama_message(message, history_field=history_field))
    return result


def _to_ollama_message(message: dict[str, Any], *, history_field: str | None) -> dict[str, Any]:
    role = message.get("role")
    if role == "tool":
        tool_message = {
            "role": "tool",
            "content": _flatten_text_content(
                tool_result_text(
                    message.get("content", ""), content_blocks=tool_result_content_blocks(message)
                )
            ),
            "tool_call_id": message.get("tool_call_id", ""),
        }
        tool_name = message.get("name")
        if isinstance(tool_name, str) and tool_name:
            # Native Ollama supports both fields. ``tool_name`` is the
            # documented template-facing identity; ``tool_call_id`` preserves
            # exact pairing when a Model returns ids.
            tool_message["tool_name"] = tool_name
        return tool_message
    if role == "assistant":
        return _to_ollama_assistant_message(message, history_field=history_field)

    content, images = _split_content_blocks(message.get("content", ""))
    wire_message: dict[str, Any] = {"role": role, "content": content}
    if images:
        wire_message["images"] = images
    return wire_message


def _to_ollama_assistant_message(
    message: dict[str, Any], *, history_field: str | None
) -> dict[str, Any]:
    wire_message: dict[str, Any] = {
        "role": "assistant",
        "content": _flatten_text_content(message.get("content") or ""),
    }
    reasoning = message.get("reasoning")
    if history_field is not None and isinstance(reasoning, str) and reasoning:
        wire_message[history_field] = reasoning
    tool_calls = message.get("tool_calls")
    if tool_calls:
        wire_message["tool_calls"] = [
            {
                "id": tool_call["id"],
                "function": {
                    "name": tool_call["name"],
                    # Ollama's wire takes arguments as a JSON object, matching
                    # the canonical dict — no string encoding (unlike OpenAI).
                    "arguments": tool_call.get("arguments", {}),
                },
            }
            for tool_call in tool_calls
        ]
    return wire_message


def _find_ollama_reasoning(
    message: Mapping[str, Any], fields: Sequence[str]
) -> tuple[str, str] | None:
    """Return ``(field, text)`` of the first non-empty readable reasoning field.

    ``fields`` is the wire profile's ``response.reasoning_fields`` in priority
    order; stream deltas and complete messages are read alike.
    """

    for field in fields:
        value = message.get(field)
        if isinstance(value, str) and value:
            return field, value
    return None


def _split_content_blocks(content: Any) -> tuple[str, list[str]]:
    """Split canonical content into flat text plus a base64 image list.

    Ollama carries images as a per-message ``images`` array of bare base64
    strings, separate from the text content.
    """

    if not isinstance(content, list):
        return ("" if content is None else str(content), [])

    text_parts: list[str] = []
    images: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            text_parts.append(str(block))
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if text:
                text_parts.append(str(text))
        elif block_type == "media":
            base64_data = block.get("base64")
            media_type = block.get("media_type")
            if not isinstance(base64_data, str) or not isinstance(media_type, str):
                raise ProviderError(
                    "media content block requires string base64 and media_type fields",
                    retryable=False,
                )
            if not media_type.startswith("image/"):
                raise ProviderError(
                    f"Ollama adapter supports only image media blocks; received {media_type}",
                    retryable=False,
                )
            images.append(base64_data)
        else:
            raise ProviderError(
                f"Ollama adapter does not support '{block_type}' content blocks",
                retryable=False,
            )
    return ("\n\n".join(text_parts), images)


def _flatten_text_content(content: Any) -> str:
    text, _images = _split_content_blocks(content)
    return text


def _extract_ollama_tool_calls(raw_tool_calls: Any) -> list[dict[str, Any]] | None:
    tool_calls: list[dict[str, Any]] = []
    for position, (call_id, function) in enumerate(_ollama_tool_calls(raw_tool_calls, set())):
        tool_calls.extend(
            normalize_tool_call_candidates(
                tool_call_id=call_id,
                name=function.get("name"),
                arguments=function.get("arguments"),
                fallback_id=f"tool_call_{position}",
            )
        )
    return tool_calls or None


def _ollama_tool_calls(
    raw_tool_calls: Any, used_ids: set[str]
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Every native Call is whole. Never reuse an id already emitted in this response."""

    if not raw_tool_calls:
        return
    raw_call_values = raw_tool_calls if isinstance(raw_tool_calls, list) else [raw_tool_calls]
    for raw_call_value in raw_call_values:
        raw_call = raw_call_value if isinstance(raw_call_value, Mapping) else {}
        function_value = raw_call.get("function")
        function = function_value if isinstance(function_value, Mapping) else {}
        tool_call_id = claim_tool_call_id(
            used_ids, raw_call.get("id"), f"tool_call_{len(used_ids)}"
        )
        yield tool_call_id, function


def _extract_ollama_usage(response: Mapping[str, Any]) -> dict[str, Any] | None:
    input_tokens = request_token_count(response.get("prompt_eval_count"))
    cached_tokens = request_token_count(response.get("prompt_eval_cached_count"))
    output_tokens = request_token_count(response.get("eval_count"))
    usage: dict[str, Any] = {}
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    if cached_tokens is not None:
        # Ollama includes cache reads in prompt_eval_count.
        usage["cache_read_tokens"] = cached_tokens
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
        # Ollama measures generation itself: eval_duration in nanoseconds.
        eval_duration = bounded_usage_count(response.get("eval_duration"))
        if output_tokens > 0 and eval_duration:
            usage["reported_output_tokens_per_second"] = output_tokens * 1e9 / eval_duration
            usage["reported_output_duration_ms"] = eval_duration / 1e6
    discard_inconsistent_token_subsets(usage)
    return usage or None


def _normalize_ollama_done_reason(done_reason: Any, *, has_tool_calls: bool) -> TerminalOutcome:
    if not isinstance(done_reason, str):
        return TERMINAL_OUTCOME_UNKNOWN
    if done_reason in _OLLAMA_TOOL_DONE_REASONS:
        return TERMINAL_OUTCOME_TOOL_CALLS
    if done_reason == "stop":
        return TERMINAL_OUTCOME_TOOL_CALLS if has_tool_calls else TERMINAL_OUTCOME_STOP
    if done_reason == "length":
        # Ollama's value when ``num_predict`` or the loaded context window ends
        # the turn; it never authorizes dispatch of a Tool Call cut off with it.
        return TERMINAL_OUTCOME_OUTPUT_TRUNCATED
    return TERMINAL_OUTCOME_UNKNOWN


def _build_error_detail(status_code: int, response_body: str = "") -> str:
    """Build an error detail from Ollama's ``{"error": "..."}`` response shape."""

    detail = str(status_code)
    try:
        error_data = json.loads(response_body) if response_body else {}
        error_message = error_data.get("error", "") if isinstance(error_data, dict) else ""
        if error_message:
            detail = f"{status_code}: {error_message}"
    except ValueError, RecursionError:
        if response_body:
            detail = f"{status_code}: {response_body}"
    return detail
