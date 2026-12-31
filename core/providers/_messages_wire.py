"""Messages serialization, response normalization and cache framing."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from core.providers._messages_constants import (
    CACHE_BREAKPOINT_LIMIT,
    CACHE_CONTROL_EPHEMERAL,
    MAX_HISTORY_CACHE_BREAKPOINTS,
    REASONING_META_CONTENT_BLOCKS,
    REDACTED_THINKING_BLOCK_TYPE,
    TEXT_BLOCK_TYPE,
    THINKING_BLOCK_TYPE,
)
from core.providers._opencode_usage import apply_opencode_tokens, opencode_usage
from core.providers._tool_calls import claim_tool_call_id
from core.providers.adapter import (
    canonical_tool_result_is_error,
    normalize_tool_call_candidates,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.effort_updates import EFFORT_UPDATE_ROLE
from core.providers.errors import ProviderError
from core.providers.reasoning import (
    reasoning_token_count,
)
from core.providers.tool_schema import render_tool_definitions
from core.providers.wire_profile import RequestRules, ToolSchemaProfile
from core.usage import (
    discard_inconsistent_token_subsets,
    normalize_request_usage,
    request_token_count,
)


def _to_anthropic_messages(
    messages: list[dict[str, Any]],
    *,
    include_thinking_blocks: bool = True,
) -> list[dict[str, Any]]:
    anthropic_messages: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    for message in messages:
        if message.get("role") == "tool":
            pending_tool_results.append(_to_anthropic_tool_result_block(message))
            continue

        if pending_tool_results:
            anthropic_messages.append(_to_anthropic_tool_result_message(pending_tool_results))
            pending_tool_results = []
        anthropic_message = _to_anthropic_message(
            message,
            include_thinking_blocks=include_thinking_blocks,
        )
        if anthropic_message is not None:
            anthropic_messages.append(anthropic_message)

    if pending_tool_results:
        anthropic_messages.append(_to_anthropic_tool_result_message(pending_tool_results))

    return anthropic_messages


def _merge_anthropic_system_parts(
    parts: list[str | list[dict[str, Any]]],
) -> str | list[dict[str, Any]] | None:
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    if all(isinstance(part, str) for part in parts):
        return "\n\n".join(part for part in parts if isinstance(part, str))

    blocks: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
            continue
        blocks.extend(
            dict(block) if isinstance(block, dict) else _text_block(block) for block in part
        )
    return blocks


def _to_anthropic_message(
    message: dict[str, Any],
    *,
    include_thinking_blocks: bool = True,
) -> dict[str, Any] | None:
    role = message.get("role")
    if role == "tool":
        return _to_anthropic_tool_result_message([_to_anthropic_tool_result_block(message)])
    if role == "assistant":
        content_blocks = _to_anthropic_assistant_content(
            message,
            include_thinking_blocks=include_thinking_blocks,
        )
        # The wire rejects empty content arrays — a replayed reasoning-only
        # turn whose thinking blocks were stripped has nothing left to send.
        if not content_blocks:
            return None
        return {
            "role": "assistant",
            "content": content_blocks,
        }
    if role == "user":
        return {
            "role": "user",
            "content": _to_anthropic_user_content(message.get("content", "")),
        }
    if role == EFFORT_UPDATE_ROLE:
        # A planned effort update: the Model answers at this effort from here on.
        return {"role": "system", "content": [], "output_config": {"effort": message["effort"]}}
    return {
        "role": role,
        "content": _to_anthropic_text_content(message.get("content", "")),
    }


def _to_anthropic_tool_result_message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"role": "user", "content": blocks}


def _to_anthropic_tool_result_block(message: dict[str, Any]) -> dict[str, Any]:
    rich_content = tool_result_content_blocks(message)
    text = tool_result_text(message["content"])
    content: str | list[dict[str, Any]] = text
    if rich_content:
        content = [
            {"type": "text", "text": text},
            *[_to_anthropic_user_content_block(block) for block in rich_content],
        ]
    block: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": message["tool_call_id"],
        "content": content,
    }
    if canonical_tool_result_is_error(message):
        block["is_error"] = True
    return block


def _to_anthropic_user_content(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return _to_anthropic_text_content(content)

    return [_to_anthropic_user_content_block(block) for block in content]


def _to_anthropic_user_content_block(block: Any) -> dict[str, Any]:
    if not isinstance(block, dict):
        return {"type": "text", "text": str(block)}

    block_type = block.get("type")
    if block_type == "media":
        base64_data = block.get("base64")
        media_type = block.get("media_type")
        if not isinstance(base64_data, str) or not isinstance(media_type, str) or not media_type:
            raise ProviderError(
                "media content block requires string base64 and media_type fields",
                retryable=False,
            )
        if not media_type.startswith("image/"):
            raise ProviderError(
                f"Messages adapter supports only image media blocks; received {media_type}",
                retryable=False,
            )
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64_data,
            },
        }
    if block_type == "document":
        return _to_anthropic_document_block(block)
    if block_type == "text":
        text = block.get("text")
        return {"type": "text", "text": "" if text is None else str(text)}

    return dict(block)


def _to_anthropic_document_block(block: dict[str, Any]) -> dict[str, Any]:
    """Translate a canonical document block into an Anthropic ``document`` block.

    Wire shape verified against the Anthropic Messages API (base64 source).
    """
    base64_data = block.get("base64")
    media_type = block.get("media_type")
    if not isinstance(base64_data, str) or not isinstance(media_type, str) or not media_type:
        raise ProviderError(
            "document content block requires string base64 and media_type fields",
            retryable=False,
        )
    return {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64_data,
        },
    }


def _to_anthropic_text_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        return content
    return [_text_block(content)]


def _text_block(content: Any) -> dict[str, Any]:
    return {"type": "text", "text": "" if content is None else str(content)}


def _to_anthropic_assistant_content(
    message: dict[str, Any],
    *,
    include_thinking_blocks: bool = True,
) -> list[dict[str, Any]]:
    content_blocks: list[dict[str, Any]] = []
    if include_thinking_blocks:
        content_blocks.extend(_reasoning_blocks_from_meta(message.get("reasoning_meta")))

    content = message.get("content")
    if isinstance(content, str) and content:
        content_blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        content_blocks.extend(content)

    for tool_call in message.get("tool_calls") or []:
        content_blocks.append(
            {
                "type": "tool_use",
                "id": tool_call["id"],
                "name": tool_call["name"],
                "input": tool_call.get("arguments", {}),
            }
        )
    return content_blocks


def _reasoning_blocks_from_meta(reasoning_meta: Any) -> list[dict[str, Any]]:
    if not isinstance(reasoning_meta, dict):
        return []
    blocks = reasoning_meta.get(REASONING_META_CONTENT_BLOCKS)
    if not isinstance(blocks, list):
        return []
    return [dict(block) for block in blocks if _is_supported_reasoning_block(block)]


def messages_returned_reasoning(response: Mapping[str, Any]) -> bool:
    """Whether a Messages reply carries a thinking or redacted-thinking block."""

    return any(
        _is_supported_reasoning_block(block) for block in _content_blocks(response.get("content"))
    )


def _is_supported_reasoning_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    return block.get("type") in (THINKING_BLOCK_TYPE, REDACTED_THINKING_BLOCK_TYPE)


def apply_messages_response_format(payload: dict[str, Any]) -> None:
    """Move a requested JSON schema into the native Messages output configuration."""
    value = payload.pop("response_format", None)
    if value is None or (isinstance(value, Mapping) and value.get("type") == "text"):
        return
    if not isinstance(value, Mapping) or value.get("type") != "json_schema":
        raise ProviderError("Messages structured output requires a JSON schema", retryable=False)
    descriptor = value.get("json_schema", value)
    schema = descriptor.get("schema") if isinstance(descriptor, Mapping) else None
    if not isinstance(schema, Mapping):
        raise ProviderError("Messages json_schema requires an object schema", retryable=False)
    output_config = payload.setdefault("output_config", {})
    if not isinstance(output_config, dict):
        raise ProviderError("Messages output_config must be an object", retryable=False)
    payload["output_config"] = {
        **output_config,
        "format": {"type": "json_schema", "schema": dict(schema)},
    }


def _apply_anthropic_tools(
    payload: dict[str, Any],
    kwargs: dict[str, Any],
    *,
    profile: ToolSchemaProfile = "omit_strict",
    copy_parameters: bool = True,
) -> None:
    tools = kwargs.pop("tools", None)
    if not tools:
        return
    rendered = render_tool_definitions(tools, profile=profile, copy_parameters=copy_parameters)
    payload["tools"] = [
        {
            "name": tool["name"],
            "description": tool["description"],
            "input_schema": tool["parameters"],
        }
        for tool in rendered
    ]


def has_explicit_cache_control(payload: dict[str, Any]) -> bool:
    """Honor a caller-supplied cache plan, including its marker limit and TTLs."""

    if (
        "cache_control" in payload
        or _has_cache_control_block(payload.get("tools"))
        or _has_cache_control_block(payload.get("system"))
    ):
        return True
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and _has_cache_control_block(message.get("content")):
                return True
    return False


def _has_cache_control_block(blocks: Any) -> bool:
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict) and block.get("cache_control") is not None:
                return True
    return False


def mark_recent_cache_turns(
    messages: list[Any],
    limit: int,
    mark: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> int:
    """Mark at most one boundary per turn. A block of Tool Results is one user turn."""
    if limit <= 0:
        return 0
    marked = 0
    previous_role = None
    marked_turn = False
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        # A per-message effort update can fall between Tool Results and a
        # System Reminder. Both still belong to the same user turn.
        if role == "system" and "output_config" in message and not message.get("content"):
            continue
        if role == "tool":
            role = "user"
        if role != previous_role:
            previous_role, marked_turn = role, False
        if marked_turn or role not in ("user", "assistant"):
            continue
        updated = mark(message)
        if updated is not None:
            messages[index] = updated
            marked_turn = True
            marked += 1
            if marked == limit:
                break
    return marked


def apply_messages_prompt_caching(payload: dict[str, Any], rules: RequestRules) -> None:
    """Mark the system prefix and newest distinct turns; spare capacity can cache Tools alone."""
    if rules.prompt_cache != "anthropic_breakpoints" or has_explicit_cache_control(payload):
        return
    remaining = CACHE_BREAKPOINT_LIMIT
    cached_system = _system_with_cache_control(payload.get("system"))
    if cached_system is not None:
        payload["system"] = cached_system
        remaining -= 1
    messages = payload.get("messages")
    if isinstance(messages, list):
        remaining -= mark_recent_cache_turns(
            messages, min(remaining, MAX_HISTORY_CACHE_BREAKPOINTS), _message_with_cache_control
        )
    tools = payload.get("tools")
    if rules.options.get("cache_tools") is True and remaining and isinstance(tools, list):
        for index in range(len(tools) - 1, -1, -1):
            tool = tools[index]
            if (
                isinstance(tool, dict)
                and isinstance(tool.get("input_schema"), dict)
                and not tool.get("defer_loading")
            ):
                payload["tools"] = list(tools)
                payload["tools"][index] = {**tool, "cache_control": dict(CACHE_CONTROL_EPHEMERAL)}
                break


def _system_with_cache_control(system: Any) -> list[dict[str, Any]] | None:
    """Return the system field in block form with ``cache_control`` on its last
    cacheable block, or ``None`` when there is nothing to cache."""

    if isinstance(system, str):
        if not system.strip():
            return None
        return [_cached_text_block(system)]
    if isinstance(system, list) and system:
        return _blocks_with_cache_control(system)
    return None


def _message_with_cache_control(message: dict[str, Any]) -> dict[str, Any] | None:
    """Return a copy of ``message`` with ``cache_control`` on its last cacheable
    content block, or ``None`` when the message has nothing to cache."""

    content = message.get("content")
    if isinstance(content, str):
        if not content.strip():
            return None
        marked = dict(message)
        marked["content"] = [_cached_text_block(content)]
        return marked
    if isinstance(content, list) and content:
        blocks = _blocks_with_cache_control(content)
        if blocks is None:
            return None
        marked = dict(message)
        marked["content"] = blocks
        return marked
    return None


def _blocks_with_cache_control(blocks: list[Any]) -> list[dict[str, Any]] | None:
    """Copy only the last cacheable top-level block. Empty text and thinking cannot be marked."""
    for index in range(len(blocks) - 1, -1, -1):
        block = blocks[index]
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        text = block.get("text")
        if kind in ("image", "document", "tool_use", "tool_result") or (
            kind == "text" and isinstance(text, str) and text.strip()
        ):
            copied = list(blocks)
            copied[index] = {**block, "cache_control": dict(CACHE_CONTROL_EPHEMERAL)}
            return copied
    return None


def _cached_text_block(text: str) -> dict[str, Any]:
    return {
        "type": TEXT_BLOCK_TYPE,
        "text": text,
        "cache_control": dict(CACHE_CONTROL_EPHEMERAL),
    }


def _extract_anthropic_text(content_blocks: Any) -> str | None:
    text_parts = [
        block["text"]
        for block in _content_blocks(content_blocks)
        if block.get("type") == TEXT_BLOCK_TYPE and isinstance(block.get("text"), str)
    ]
    return "".join(text_parts) if text_parts else None


def _extract_anthropic_reasoning(content_blocks: Any) -> str | None:
    reasoning_parts = [
        block["thinking"]
        for block in _content_blocks(content_blocks)
        if block.get("type") == THINKING_BLOCK_TYPE and isinstance(block.get("thinking"), str)
    ]
    return "".join(reasoning_parts) if reasoning_parts else None


def _extract_anthropic_reasoning_meta(content_blocks: Any) -> dict[str, Any] | None:
    reasoning_blocks = [
        dict(block)
        for block in _content_blocks(content_blocks)
        if _is_supported_reasoning_block(block)
    ]
    if not reasoning_blocks:
        return None
    return {REASONING_META_CONTENT_BLOCKS: reasoning_blocks}


def _extract_anthropic_tool_calls(content_blocks: Any) -> list[dict[str, Any]] | None:
    blocks = (
        content_blocks
        if isinstance(content_blocks, list)
        else [content_blocks]
        if isinstance(content_blocks, Mapping)
        else []
    )
    tool_calls: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for position, block in enumerate(blocks):
        if not isinstance(block, Mapping) or block.get("type") != "tool_use":
            continue
        tool_calls.extend(
            normalize_tool_call_candidates(
                tool_call_id=claim_tool_call_id(used_ids, block.get("id"), f"tool_call_{position}"),
                name=block.get("name"),
                arguments=block.get("input"),
                fallback_id=f"tool_call_{position}",
            )
        )
    return tool_calls or None


def extract_anthropic_usage(response: dict[str, Any]) -> dict[str, Any] | None:
    """Preserve each usable Messages counter without inventing missing values."""
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    normalized = opencode_usage(usage)
    for key in ("input_tokens", "output_tokens"):
        if (count := request_token_count(usage.get(key))) is not None:
            normalized[key] = count
    apply_anthropic_cache_usage(normalized, usage)
    apply_anthropic_reasoning_usage(normalized, usage)
    apply_opencode_tokens(normalized, usage, prompt_style="messages")
    discard_inconsistent_token_subsets(normalized)
    return normalize_request_usage(normalized) or None


def apply_anthropic_reasoning_usage(normalized: dict[str, Any], usage: dict[str, Any]) -> None:
    """Preserve Anthropic's optional Thinking-token output subset."""
    reasoning_tokens = reasoning_token_count(usage)
    if reasoning_tokens is not None:
        normalized["reasoning_tokens"] = reasoning_tokens


def apply_anthropic_cache_usage(normalized: dict[str, Any], usage: dict[str, Any]) -> None:
    """Fold Anthropic cache token counts into canonical usage fields.

    Anthropic reports ``cache_read_input_tokens`` and
    ``cache_creation_input_tokens`` separately from ``input_tokens``;
    canonical ``input_tokens`` means the total prompt including cached
    tokens, so both counts are added on top.
    """
    input_tokens = request_token_count(normalized.get("input_tokens"))
    for raw_key, field in (
        ("cache_read_input_tokens", "cache_read_tokens"),
        ("cache_creation_input_tokens", "cache_write_tokens"),
    ):
        count = request_token_count(usage.get(raw_key))
        if count is None:
            continue
        normalized[field] = count
        if input_tokens is not None:
            input_tokens += count
    if input_tokens is not None:
        normalized["input_tokens"] = input_tokens


def _content_blocks(content_blocks: Any) -> list[dict[str, Any]]:
    if not isinstance(content_blocks, list):
        return []
    return [block for block in content_blocks if isinstance(block, dict)]
