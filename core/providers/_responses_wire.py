"""Shared stateless ``/responses`` protocol helpers.

The helpers preserve the complete Responses item stream so every Responses
adapter can replay provider-owned reasoning, phase, and future item kinds
without reconstructing a lossy approximation."""

from __future__ import annotations

import base64
import io
import json
import struct
import wave
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from core.attachments.images import image_data_url
from core.providers._responses_output import (
    normalize_responses_response,
    responses_returned_reasoning,
)
from core.providers._responses_stream import (
    ResponsesStreamState,
    iter_responses_sse_deltas_with_state,
    normalize_responses_stream_event,
    responses_error_usage_delta,
    stream_responses_sse,
)
from core.providers._responses_values import (
    _REASONING_META_KEYS,
    REASONING_ENCRYPTED_CONTENT_INCLUDE,
    REASONING_SUMMARY_DELTA_EVENTS,
    RESPONSES_DONE_MARKER,
    RESPONSES_ERROR_EVENTS,
    RESPONSES_INCOMPLETE_EVENTS,
    RESPONSES_RESPONSE_OUTPUT_META_KEY,
    ResponsesRequestPolicy,
    _function_call_arguments,
    _function_call_name,
    _function_description,
    _function_parameters,
    _is_reasoning_item,
    _mapping_list,
    _non_empty_string_or_none,
    _response_output_from_meta,
    _serialize_tool_arguments,
    _string_or,
)
from core.providers.adapter import (
    RESPONSES_TOOL_CALL_ID_PROFILE,
    TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD,
    TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD,
    TOOL_CALL_REJECTION_FIELD,
    neutralize_system_reminder_tags,
    normalize_tool_call_ids,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.effort_updates import EFFORT_UPDATE_ROLE
from core.providers.errors import (
    ProviderError,
)
from core.providers.tool_schema import render_tool_definitions
from core.utils.tokens import estimate_structured_tokens, estimate_tokens

__all__ = [
    "REASONING_ENCRYPTED_CONTENT_INCLUDE",
    "REASONING_SUMMARY_DELTA_EVENTS",
    "RESPONSES_DONE_MARKER",
    "RESPONSES_ERROR_EVENTS",
    "RESPONSES_INCOMPLETE_EVENTS",
    "RESPONSES_RESPONSE_OUTPUT_META_KEY",
    "ResponsesRequestPolicy",
    "ResponsesStreamState",
    "build_responses_payload",
    "estimate_responses_input_tokens",
    "iter_responses_sse_deltas_with_state",
    "normalize_responses_response",
    "normalize_responses_stream_event",
    "responses_error_usage_delta",
    "responses_returned_reasoning",
    "stream_responses_sse",
]

# The inline limit includes the data URL prefix and the base64 encoding.
# https://developers.openai.com/api/docs/guides/audio-understanding
_MAX_AUDIO_URL_BYTES = 50 * 1024 * 1024
_MAX_DECODED_AUDIO_BYTES = 64 * 1024 * 1024
_MAX_AUDIO_SECONDS = 20 * 60


def build_responses_payload(
    messages: list[dict[str, Any]],
    *,
    model_id: str,
    policy: ResponsesRequestPolicy,
    reasoning_renderer: Callable[[dict[str, Any]], None],
    output_limit: Callable[[dict[str, Any]], None],
    stream: bool = False,
    default_instructions: str | None = None,
    document_media_types: frozenset[str] = frozenset(),
    **kwargs: Any,
) -> dict[str, Any]:
    """Build a stateless ``/responses`` request payload from canonical messages.

    ``output_limit`` resolves the request's output allowance in the caller's
    kwargs before anything is filtered: every Adapter passes its shared
    output-limit owner (``OpenAICompatibleAdapter._apply_model_output_limit``),
    so each Responses route resolves, clamps and refuses exactly like Chat
    Completions and Messages. ``policy`` then filters Tools, structured output
    and optional parameters, so a route that takes no output-limit field still
    sends none. ``reasoning_renderer`` writes the reasoning fields (the wire
    profile's reasoning plan in its dialect). The caller has already consumed
    the reasoning kwargs.
    """

    output_limit(kwargs)
    request_kwargs = policy.filter_request_kwargs(kwargs)
    payload: dict[str, Any] = {
        "model": model_id,
        **_responses_prompt(
            messages,
            document_media_types=document_media_types,
            policy=policy,
            default_instructions=default_instructions,
        ),
    }
    if stream:
        payload["stream"] = True

    _apply_responses_tools(
        payload,
        request_kwargs,
        policy,
    )
    reasoning_renderer(payload)
    _apply_responses_text_format(payload, request_kwargs, policy)
    _apply_remaining_kwargs(payload, request_kwargs, policy)
    return payload


def estimate_responses_input_tokens(
    messages: list[dict[str, Any]],
    *,
    model_id: str | None = None,
    document_media_types: frozenset[str] = frozenset(),
    tools: Sequence[Mapping[str, Any]] | None = None,
    policy: ResponsesRequestPolicy | None = None,
    default_instructions: str | None = None,
) -> int:
    """Estimate one stateless ``/responses`` request's input footprint.

    Counts the input items exactly as :func:`build_responses_payload` renders
    them — including provider-owned reasoning items with their encrypted
    continuity blobs, which the shared chat-message estimator would miss — plus
    the system instructions and the rendered Tool definitions. Native media is
    normalized like the chat estimator so transport encoding does not
    masquerade as prose tokens.
    """

    prompt = _responses_prompt(
        messages,
        document_media_types=document_media_types,
        policy=policy,
        default_instructions=default_instructions,
    )
    total_tokens, _ = estimate_structured_tokens(prompt["input"], model_id=model_id)
    instructions = prompt.get("instructions")
    if instructions:
        instruction_tokens, _ = estimate_tokens(instructions)
        total_tokens += instruction_tokens
    if tools and (policy is None or policy.supports_tools):
        tool_tokens, _ = estimate_structured_tokens(
            [
                _to_responses_function_tool(tool)
                for tool in render_tool_definitions(
                    [tool for tool in tools if isinstance(tool, Mapping)],
                    profile="explicit_non_strict",
                    copy_parameters=False,
                )
            ],
            model_id=model_id,
        )
        total_tokens += tool_tokens
    return total_tokens


def _responses_prompt(
    messages: list[dict[str, Any]],
    *,
    document_media_types: frozenset[str],
    policy: ResponsesRequestPolicy | None,
    default_instructions: str | None,
) -> dict[str, Any]:
    """Render the same instructions and history for sending and budgeting."""
    wire_messages = normalize_tool_call_ids(messages, RESPONSES_TOOL_CALL_ID_PROFILE)
    items = _messages_to_responses_input(
        wire_messages,
        document_media_types=document_media_types,
        policy=policy,
    )
    parts = (message.get("content") for message in messages if message.get("role") == "system")
    instructions = "\n\n".join(part for part in parts if isinstance(part, str) and part)
    prompt: dict[str, Any] = {"input": items}
    if policy is not None and policy.developer_prompt and instructions.strip():
        # GPT-6.2 and later cache an initial developer message, while top-level instructions
        # are appended after the cacheable history on every turn.
        items.insert(0, _text_message_to_input_item("developer", instructions))
        if default_instructions is not None:
            prompt["instructions"] = ""  # Codex requires the field even with a developer prompt.
    elif default_instructions is not None and not instructions.strip():
        prompt["instructions"] = default_instructions
    elif instructions:
        prompt["instructions"] = instructions
    return prompt


def _messages_to_responses_input(
    messages: list[dict[str, Any]],
    *,
    document_media_types: frozenset[str],
    policy: ResponsesRequestPolicy | None = None,
) -> list[dict[str, Any]]:
    input_items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "assistant":
            input_items.extend(_assistant_message_to_input_items(message, policy))
            continue
        if role == "tool":
            input_items.append(
                _tool_message_to_function_output(
                    message,
                    document_media_types=document_media_types,
                    policy=policy,
                )
            )
            continue
        if role == "user":
            input_items.append(
                _user_message_to_input_item(
                    message.get("content", ""),
                    document_media_types=document_media_types,
                    policy=policy,
                )
            )
            continue
        if role == EFFORT_UPDATE_ROLE:
            # A planned effort update: the Model reasons at this effort from here on.
            input_items.append(
                {"type": "configuration_update", "reasoning": {"effort": message["effort"]}}
            )
    if policy is not None and "audio/wav" in policy.audio_media_types:
        _check_pcm_limits(input_items)
    return input_items


def _check_pcm_limits(items: list[dict[str, Any]]) -> None:
    """Include earlier turns and Tool outputs, even on a WebSocket continuation.

    The aggregate limit is on decoded audio, not the size of the container.
    Inspect bounded PCM WAV headers only. Leave compressed or unrecognized
    recordings to the Provider rather than decoding entire clips locally.
    """
    prefix = "data:audio/wav;base64,"
    total = 0
    for item in items:
        parts = (
            item.get("output")
            if item.get("type") == "function_call_output"
            else item.get("content")
        )
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "input_audio":
                continue
            url = part.get("audio_url")
            if not isinstance(url, str) or not url.startswith(prefix):
                continue
            try:
                header = base64.b64decode(url[len(prefix) : len(prefix) + 16384], validate=True)
                with wave.open(io.BytesIO(header), "rb") as wav:
                    frames = wav.getnframes()
                    rate = wav.getframerate()
                    size = frames * wav.getnchannels() * wav.getsampwidth()
            except ValueError, EOFError, OSError, RuntimeError, struct.error, wave.Error:
                continue
            # Streaming WAV headers can declare an unknown (0xffffffff) size.
            if size > (len(url) - len(prefix)) * 3 // 4:
                continue
            if frames > _MAX_AUDIO_SECONDS * rate:
                raise ProviderError("Inline Responses audio exceeds 20 minutes", retryable=False)
            total += size
            if total > _MAX_DECODED_AUDIO_BYTES:
                raise ProviderError("Responses audio exceeds 64 MiB decoded", retryable=False)


def _assistant_message_to_input_items(
    message: dict[str, Any], policy: ResponsesRequestPolicy | None
) -> list[dict[str, Any]]:
    response_output = _response_output_from_meta(message.get("reasoning_meta"))
    if response_output:
        # Stateless Responses continuation is an item protocol, not a message
        # reconstruction protocol. Preserve every output item so opaque
        # reasoning, assistant phase, program items, and future item kinds keep
        # their original ordering and identifiers; only readable text is
        # neutralized (``_replay_item``).
        return _safe_response_output_items(response_output, message.get("tool_calls"))

    input_items = _reasoning_meta_input_items(message.get("reasoning_meta"))
    # A prior Chat Completions turn can have readable Reasoning but no Responses items.
    reasoning = message.get("reasoning")
    if (
        not input_items
        and policy is not None
        and policy.readable_replay
        and isinstance(reasoning, str)
        and reasoning
    ):
        input_items.append(
            {
                "type": "reasoning",
                "summary": [],
                "content": [
                    {"type": "reasoning_text", "text": neutralize_system_reminder_tags(reasoning)}
                ],
            }
        )
    content = message.get("content")
    if isinstance(content, str) and content:
        input_items.append(
            _text_message_to_input_item("assistant", content, phase=message.get("phase"))
        )
    for tool_call in _mapping_list(message.get("tool_calls")):
        input_items.append(_tool_call_to_function_call(tool_call))
    return input_items


def _safe_response_output_items(
    response_output: list[Mapping[str, Any]],
    raw_tool_calls: Any,
) -> list[dict[str, Any]]:
    """Replace raw function items when canonical calls cannot replay them verbatim."""

    tool_calls = _mapping_list(raw_tool_calls)
    # Streamed calls can start in a different order from the native output
    # slots. Only the call id ties an executed call to its Provider item id.
    # The wire id allocator has already made the canonical call ids unique.
    remaining: dict[str | int, list[Mapping[str, Any]]] = {}
    unkeyed_positions: list[int] = []
    position = 0
    while position < len(tool_calls):
        call = tool_calls[position]
        group = _argument_sequence_at(tool_calls, position) or [call]
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id:
            remaining[call_id] = group
        else:
            remaining[position] = group
            unkeyed_positions.append(position)
        position += len(group)

    safe_items: list[dict[str, Any]] = []
    for index, item in enumerate(response_output):
        if item.get("type") != "function_call":
            safe_items.append(_replay_item(item))
            continue
        explicit_id = _non_empty_string_or_none(item.get("call_id")) or _non_empty_string_or_none(
            item.get("id")
        )
        if explicit_id is not None:
            matched = remaining.pop(explicit_id, None)
        else:
            matched = remaining.pop(f"tool_call_{index}", None)
            if matched is None and unkeyed_positions:
                matched = remaining.pop(unkeyed_positions.pop(0), None)
        if matched is None:
            # The native snapshot can include a call that never started.
            continue
        if len(matched) == 1 and TOOL_CALL_REJECTION_FIELD not in matched[0]:
            safe_items.append(_replay_function_item(item, matched[0]))
        else:
            safe_items.extend(_tool_call_to_function_call(call) for call in matched)
    for group in remaining.values():
        safe_items.extend(_tool_call_to_function_call(call) for call in group)
    return safe_items


def _replay_function_item(item: Mapping[str, Any], tool_call: Mapping[str, Any]) -> dict[str, Any]:
    """Keep matching wire arguments verbatim; replay the Call that actually ran.

    Empty arguments and unambiguous bare values normalize without a rejection,
    but their original strings are not valid Responses input. Preserve the
    item's identity and other Provider fields while repairing that field. A
    later snapshot may contradict already dispatched deltas; the frozen
    canonical Call, not the snapshot, describes the Tool Result that follows.
    """

    canonical = _tool_call_to_function_call(tool_call)
    if (
        item.get("call_id") == canonical["call_id"]
        and _function_call_name(item) == canonical["name"]
        and _same_object_arguments(
            item.get("arguments"),
            canonical["arguments"],
            canonical_is_object=type(_function_call_arguments(tool_call)) is dict,
        )
    ):
        return dict(item)
    return {
        **item,
        **canonical,
    }


def _same_object_arguments(arguments: Any, canonical: str, *, canonical_is_object: bool) -> bool:
    if not isinstance(arguments, str):
        return False
    if canonical_is_object and arguments == canonical:
        return True
    try:
        parsed = json.loads(arguments)
    except ValueError, RecursionError:
        return False
    return isinstance(parsed, dict) and (
        arguments == canonical
        or json.dumps(parsed, sort_keys=True) == json.dumps(json.loads(canonical), sort_keys=True)
    )


# The readable text blocks of replayed output items, by item type and field.
_READABLE_REPLAY_BLOCKS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "message": (("content", "output_text", "text"), ("content", "refusal", "refusal")),
    "reasoning": (("summary", "summary_text", "text"), ("content", "reasoning_text", "text")),
}


def _replay_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a stored output item for replay with its readable text neutralized.

    Assistant ``output_text`` and ``refusal`` and readable Reasoning (``summary_text``,
    ``reasoning_text``) get look-alike System Reminder tags neutralized, as
    Chat does for the Assistant text it replays itself; encrypted content,
    identifiers and every other item kind replay verbatim. The rewrite is
    deterministic, so replayed history keeps its prompt-cache prefix.
    """

    replayed = dict(item)
    for field, block_type, text_field in _READABLE_REPLAY_BLOCKS.get(str(item.get("type")), ()):
        blocks = replayed.get(field)
        if not isinstance(blocks, list):
            continue
        neutralized = [_neutralized_block(block, block_type, text_field) for block in blocks]
        if any(new is not old for new, old in zip(neutralized, blocks, strict=True)):
            replayed[field] = neutralized
    return replayed


def _neutralized_block(block: Any, block_type: str, text_field: str) -> Any:
    if not isinstance(block, Mapping) or block.get("type") != block_type:
        return block
    text = block.get(text_field)
    if not isinstance(text, str):
        return block
    neutralized = neutralize_system_reminder_tags(text)
    return block if neutralized == text else {**block, text_field: neutralized}


def _argument_sequence_at(
    tool_calls: list[Mapping[str, Any]],
    start: int,
) -> list[Mapping[str, Any]]:
    first = tool_calls[start]
    sequence_index = first.get(TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD)
    sequence_length = first.get(TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD)
    if sequence_index != 0 or not isinstance(sequence_length, int) or sequence_length <= 1:
        return []
    sequence = tool_calls[start : start + sequence_length]
    if len(sequence) != sequence_length:
        return []
    if any(
        call.get(TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD) != index
        or call.get(TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD) != sequence_length
        for index, call in enumerate(sequence)
    ):
        return []
    return sequence


def _text_message_to_input_item(
    role: str,
    content: Any,
    *,
    phase: Any = None,
) -> dict[str, Any]:
    text = content if isinstance(content, str) else ""
    content_type = "output_text" if role == "assistant" else "input_text"
    item = {"role": role, "content": [{"type": content_type, "text": text}]}
    if role == "assistant" and isinstance(phase, str) and phase:
        item["phase"] = phase
    return item


def _user_message_to_input_item(
    content: Any,
    *,
    document_media_types: frozenset[str],
    policy: ResponsesRequestPolicy | None,
) -> dict[str, Any]:
    return {
        "role": "user",
        "content": _user_content_parts(
            content,
            document_media_types=document_media_types,
            policy=policy,
        ),
    }


def _user_content_parts(
    content: Any,
    *,
    document_media_types: frozenset[str],
    policy: ResponsesRequestPolicy | None,
) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        text = content if isinstance(content, str) else ""
        return [{"type": "input_text", "text": text}]

    parts: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if block_type == "text":
            block_text = block.get("text")
            if isinstance(block_text, str):
                parts.append({"type": "input_text", "text": block_text})
        elif block_type == "media":
            parts.append(_input_media_part(block, policy))
        elif block_type == "document":
            parts.append(
                _input_file_from_document(
                    block,
                    document_media_types=document_media_types,
                )
            )
    return parts


def _input_media_part(
    block: Mapping[str, Any], policy: ResponsesRequestPolicy | None
) -> dict[str, Any]:
    base64_data = block.get("base64")
    media_type = block.get("media_type")
    if not isinstance(base64_data, str) or not isinstance(media_type, str) or not media_type:
        raise ProviderError(
            "media content block requires string base64 and media_type fields",
            retryable=False,
        )
    if policy is not None and media_type in policy.audio_media_types:
        prefix = f"data:{media_type};base64,"
        if not base64_data or not base64_data.isascii():
            raise ProviderError("Inline Responses audio requires base64 data", retryable=False)
        if len(prefix) + len(base64_data) > _MAX_AUDIO_URL_BYTES:
            raise ProviderError("Inline Responses audio exceeds 50 MiB", retryable=False)
        return {"type": "input_audio", "audio_url": prefix + base64_data}
    if not media_type.startswith("image/"):
        raise ProviderError(
            f"Responses adapter does not support media type {media_type}",
            retryable=False,
        )
    image = {
        "type": "input_image",
        "image_url": image_data_url(media_type, base64_data),
    }
    if policy is not None and policy.image_detail is not None:
        image["detail"] = policy.image_detail
    return image


def _input_file_from_document(
    block: Mapping[str, Any],
    *,
    document_media_types: frozenset[str],
) -> dict[str, Any]:
    base64_data = block.get("base64")
    media_type = block.get("media_type")
    filename = block.get("filename")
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
    if media_type not in document_media_types:
        raise ProviderError(
            f"Responses adapter does not support document media type {media_type}",
            retryable=False,
        )
    return {
        "type": "input_file",
        "filename": filename,
        "file_data": f"data:{media_type};base64,{base64_data}",
    }


def _tool_call_to_function_call(tool_call: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "function_call",
        "call_id": _string_or(tool_call.get("id"), ""),
        "name": _function_call_name(tool_call),
        "arguments": _serialize_tool_arguments(_function_call_arguments(tool_call)),
    }


def _tool_message_to_function_output(
    message: Mapping[str, Any],
    *,
    document_media_types: frozenset[str],
    policy: ResponsesRequestPolicy | None,
) -> dict[str, Any]:
    output: str | list[dict[str, Any]] = _string_or(tool_result_text(message.get("content")), "")
    rich_content = tool_result_content_blocks(message)
    if rich_content:
        output = [
            {"type": "input_text", "text": output},
            *_user_content_parts(
                rich_content,
                document_media_types=document_media_types,
                policy=policy,
            ),
        ]
    return {
        "type": "function_call_output",
        "call_id": _string_or(message.get("tool_call_id"), ""),
        "output": output,
    }


def _reasoning_meta_input_items(reasoning_meta: Any) -> list[dict[str, Any]]:
    if not isinstance(reasoning_meta, Mapping):
        return []
    for key in _REASONING_META_KEYS:
        items = reasoning_meta.get(key)
        if isinstance(items, list):
            return [_replay_item(item) for item in items if _is_reasoning_item(item)]
    return []


def _apply_responses_tools(
    payload: dict[str, Any],
    request_kwargs: dict[str, Any],
    policy: ResponsesRequestPolicy,
) -> None:
    tools = request_kwargs.pop("tools", None)
    tool_choice = request_kwargs.pop("tool_choice", None)
    if not policy.supports_tools or not tools:
        return
    rendered = render_tool_definitions(
        [tool for tool in tools if isinstance(tool, Mapping)],
        profile="explicit_non_strict",
    )
    payload["tools"] = [_to_responses_function_tool(tool) for tool in rendered]
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice


def _to_responses_function_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    function = tool.get("function")
    if isinstance(function, Mapping):
        return {
            "type": "function",
            "name": _function_call_name(tool),
            "description": _function_description(tool),
            "parameters": _function_parameters(tool),
            **({"strict": tool["strict"]} if isinstance(tool.get("strict"), bool) else {}),
        }
    return {
        "type": "function",
        "name": _function_call_name(tool),
        "description": _function_description(tool),
        "parameters": _function_parameters(tool),
        **({"strict": tool["strict"]} if isinstance(tool.get("strict"), bool) else {}),
    }


def _apply_responses_text_format(
    payload: dict[str, Any],
    request_kwargs: dict[str, Any],
    policy: ResponsesRequestPolicy,
) -> None:
    response_format = request_kwargs.pop("response_format", None)
    text = request_kwargs.pop("text", None)
    request_kwargs.pop("structured_outputs", None)
    request_kwargs.pop("json_mode", None)
    if not policy.supports_structured_outputs:
        return
    if isinstance(text, Mapping):
        payload["text"] = dict(text)
    if response_format is not None:
        if isinstance(response_format, Mapping) and response_format.get("type") == "json_schema":
            descriptor = response_format.get("json_schema")
            if isinstance(descriptor, Mapping):
                response_format = {**descriptor, "type": "json_schema"}
        current_text = payload.get("text")
        existing_text = current_text if isinstance(current_text, dict) else {}
        payload["text"] = {**existing_text, "format": response_format}


def _apply_remaining_kwargs(
    payload: dict[str, Any],
    request_kwargs: dict[str, Any],
    policy: ResponsesRequestPolicy,
) -> None:
    request_kwargs.pop("include", None)
    request_kwargs.pop("cache_control", None)
    prompt_cache_key = request_kwargs.pop("prompt_cache_key", None)
    request_kwargs.pop("prompt_cache_retention", None)
    service_tier = request_kwargs.pop("service_tier", None)
    max_tokens = request_kwargs.pop("max_tokens", None)
    if max_tokens is not None and "max_output_tokens" not in request_kwargs:
        payload["max_output_tokens"] = max_tokens
    max_output_tokens = request_kwargs.pop("max_output_tokens", None)
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens
    temperature = request_kwargs.pop("temperature", None)
    if temperature is not None and _supports_responses_temperature(policy):
        payload["temperature"] = temperature
    top_p = request_kwargs.pop("top_p", None)
    if top_p is not None:
        payload["top_p"] = top_p
    if policy.supports_request_parameter("prompt_cache_key") and isinstance(prompt_cache_key, str):
        normalized_cache_key = prompt_cache_key.strip()
        if normalized_cache_key:
            payload["prompt_cache_key"] = normalized_cache_key
    if policy.supports_request_parameter("service_tier") and service_tier in {
        "default",
        "priority",
    }:
        payload["service_tier"] = service_tier
    parallel_tool_calls = request_kwargs.pop("parallel_tool_calls", None)
    if policy.supports_parallel_tool_calls and isinstance(parallel_tool_calls, bool):
        payload["parallel_tool_calls"] = parallel_tool_calls


def _supports_responses_temperature(policy: ResponsesRequestPolicy) -> bool:
    """Return whether this route's request policy allows ``temperature``."""

    return policy.supports_request_parameter("temperature")
