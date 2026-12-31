"""Responses output."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from io import StringIO
from typing import Any

from core.providers._chat_completions_wire import (
    _openai_cache_write_tokens,
    _openai_cached_prompt_tokens,
)
from core.providers._opencode_usage import apply_opencode_tokens, opencode_usage
from core.providers._responses_values import (
    RESPONSES_RESPONSE_OUTPUT_META_KEY,
    _function_call_arguments,
    _function_call_name,
    _joined_or_none,
    _response_output_items,
)
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_ERROR,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TerminalOutcome,
    normalize_tool_call_candidates,
)
from core.providers.reasoning import reasoning_token_count
from core.usage import discard_inconsistent_token_subsets, request_token_count


def normalize_responses_response(
    response: Mapping[str, Any], *, usage_extras: Callable[[Any], dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Normalize a non-streaming Responses result to canonical assistant fields."""

    output_items = _response_output_items(response.get("output"))
    reasoning, sections = _reasoning_text(enumerate(output_items))
    normalized: dict[str, Any] = {
        "role": "assistant",
        "terminal_outcome": responses_terminal_outcome(response),
        "content": _joined_or_none(_extract_output_text_parts(output_items)),
        "reasoning": reasoning,
        "reasoning_meta": _extract_reasoning_meta(response, output_items),
        "tool_calls": _extract_function_calls(output_items),
    }
    phase, answer = _assistant_projection(output_items, normalized["terminal_outcome"])
    if answer is not None:
        normalized["content"] = answer
    if sections:
        normalized["reasoning_summary"] = [text for _, text in sections.values()]
    if phase is not None:
        normalized["phase"] = phase
    usage = _extract_responses_usage(response.get("usage"), usage_extras)
    if usage is not None:
        normalized["usage"] = usage
    return normalized


def responses_returned_reasoning(response: Mapping[str, Any]) -> bool:
    """Whether a Responses result carries a reasoning output item."""

    return any(
        item.get("type") == "reasoning" for item in _response_output_items(response.get("output"))
    )


def _extract_output_text_parts(output_items: list[Mapping[str, Any]]) -> list[str]:
    parts: list[str] = []
    for item in output_items:
        if item.get("type") == "message":
            parts.extend(_message_output_text_parts(item.get("content")))
        elif item.get("type") in ("output_text", "text"):
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return parts


def _reasoning_text(
    items: Iterable[tuple[int, Mapping[str, Any]]],
) -> tuple[str | None, dict[tuple[int, int], tuple[int, str]]]:
    """Project readable text and each summary's start (before its separator) and text."""
    parts = StringIO()
    sections: dict[tuple[int, int], tuple[int, str]] = {}
    for index, item in items:
        if item.get("type") != "reasoning":
            continue
        summary, content = _reasoning_item_parts(item)
        for section, text in summary.items():
            if text:
                sections[index, section] = (parts.tell(), text)
                if parts.tell():
                    parts.write("\n\n")
                parts.write(text)
        # A translated Responses item can mirror the same text in both fields.
        # Keep the complete item for replay but present its text only once.
        if list(content.values()) != list(summary.values()):
            parts.writelines(
                text for section, text in content.items() if text != summary.get(section)
            )
        extra = item.get("text")
        if isinstance(extra, str):
            parts.write(extra)
    return parts.getvalue() or None, sections


def _reasoning_item_parts(item: Mapping[str, Any]) -> tuple[dict[int, str], dict[int, str]]:
    summary = _indexed_text_parts(item.get("summary"), {"summary_text", "text"})
    content = _indexed_text_parts(
        item.get("content"), {"summary_text", "reasoning_text", "output_text", "text"}
    )
    return dict(summary), dict(content)


def _message_output_text_parts(content: Any) -> list[str]:
    """Read both Assistant text and the Provider's refusal explanation."""
    if not isinstance(content, list):
        return _content_text_parts(content, {"output_text", "text"})
    parts: list[str] = []
    for block in content:
        if isinstance(block, Mapping) and block.get("type") == "refusal":
            refusal = block.get("refusal")
            if isinstance(refusal, str):
                parts.append(refusal)
        else:
            parts.extend(_content_text_parts([block], {"output_text", "text"}))
    return parts


def _content_text_parts(content: Any, allowed_types: set[str]) -> list[str]:
    return [text for _, text in _indexed_text_parts(content, allowed_types)]


def _indexed_text_parts(content: Any, allowed_types: set[str]) -> Iterator[tuple[int, str]]:
    # A summary delta names the original position even across unknown parts.
    if isinstance(content, str):
        yield 0, content
        return
    if not isinstance(content, list):
        return
    for index, block in enumerate(content):
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if not isinstance(block_type, str) or block_type not in allowed_types:
            continue
        text = block.get("text")
        if isinstance(text, str):
            yield index, text


def _extract_function_calls(output_items: list[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
    tool_calls: list[dict[str, Any]] = []
    for position, item in enumerate(output_items):
        if item.get("type") != "function_call":
            continue
        tool_calls.extend(
            normalize_tool_call_candidates(
                tool_call_id=item.get("call_id") or item.get("id"),
                name=_function_call_name(item),
                arguments=_function_call_arguments(item),
                fallback_id=f"tool_call_{position}",
            )
        )
    return tool_calls or None


def _extract_reasoning_meta(
    response: Mapping[str, Any],
    output_items: list[Mapping[str, Any]],
) -> dict[str, Any] | None:
    reasoning_items = [dict(item) for item in output_items if item.get("type") == "reasoning"]
    encrypted_items = [item for item in reasoning_items if "encrypted_content" in item]
    meta: dict[str, Any] = {}
    response_id = response.get("id")
    if isinstance(response_id, str) and response_id:
        meta["response_id"] = response_id
    response_reasoning = response.get("reasoning")
    if isinstance(response_reasoning, Mapping):
        reasoning_context = response_reasoning.get("context")
        if isinstance(reasoning_context, str) and reasoning_context:
            meta["reasoning_context"] = reasoning_context
    if output_items:
        meta[RESPONSES_RESPONSE_OUTPUT_META_KEY] = [dict(item) for item in output_items]
    if reasoning_items:
        meta["reasoning_items"] = reasoning_items
    if encrypted_items:
        meta["encrypted_content"] = [item["encrypted_content"] for item in encrypted_items]
    return meta or None


def _assistant_projection(
    output_items: list[Mapping[str, Any]], outcome: TerminalOutcome | None
) -> tuple[str | None, str | None]:
    """Select the semantic phase and, for mixed output, the answer alone.

    Only a completed answer can supersede commentary. Keep every original
    item for replay, even when a single Assistant turn has both phases.
    """
    first = None
    commentary = False
    finals = []
    for item in output_items:
        if item.get("type") != "message" or item.get("role", "assistant") != "assistant":
            continue
        phase = item.get("phase")
        if first is None and isinstance(phase, str) and phase:
            first = phase
        if phase == "commentary":
            commentary = True
        elif phase == "final_answer" and item.get("status", "completed") == "completed":
            finals.append(item)
    if commentary and finals and outcome == TERMINAL_OUTCOME_STOP:
        answer = "".join(_extract_output_text_parts(finals))
        if answer.strip():
            return "final_answer", answer
    return "commentary" if commentary else first, None


def _extract_responses_usage(
    usage: Any, extras: Callable[[Any], dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    if not isinstance(usage, Mapping):
        return None
    normalized = opencode_usage(usage)
    if extras is not None:
        normalized.update(extras(usage))
    for field, alias in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
        count = request_token_count(usage.get(field))
        if count is None:
            count = request_token_count(usage.get(alias))
        if count is not None:
            normalized[field] = count
    # Read each cache counter independently. A usable Responses value wins
    # over its Chat Completions alias when a compatible gateway reports both.
    if "prompt_tokens" in usage or "prompt_tokens_details" in usage or "completion_tokens" in usage:
        for field, count in (
            ("cache_read_tokens", _openai_cached_prompt_tokens(usage)),
            ("cache_write_tokens", _openai_cache_write_tokens(usage)),
        ):
            if count is not None:
                normalized[field] = count
    details = usage.get("input_tokens_details")
    if isinstance(details, Mapping):
        for source, field in (
            ("cached_tokens", "cache_read_tokens"),
            ("cache_write_tokens", "cache_write_tokens"),
        ):
            if (count := request_token_count(details.get(source))) is not None:
                normalized[field] = count
    if (reasoning := reasoning_token_count(usage)) is not None:
        normalized["reasoning_tokens"] = reasoning
    apply_opencode_tokens(normalized, usage)
    discard_inconsistent_token_subsets(normalized)
    return normalized or None


def responses_incomplete_outcome(response: Mapping[str, Any]) -> TerminalOutcome:
    """Classify the structured reason shared by Chat and the Codex image carrier."""
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if reason == "max_output_tokens":
        return TERMINAL_OUTCOME_OUTPUT_TRUNCATED
    if reason in ("content_filter", "content_policy_violation"):
        return TERMINAL_OUTCOME_CONTENT_FILTERED
    return TERMINAL_OUTCOME_UNKNOWN


def responses_terminal_outcome(
    response: Mapping[str, Any],
    *,
    has_tool_calls: bool = False,
    has_incomplete_calls: bool = False,
) -> TerminalOutcome:
    status = response.get("status")
    if status == "failed":
        return TERMINAL_OUTCOME_ERROR
    if status == "incomplete":
        return responses_incomplete_outcome(response)
    if status != "completed":
        return TERMINAL_OUTCOME_UNKNOWN

    # An outer completion cannot make an explicitly unfinished Call safe.
    if has_incomplete_calls:
        return TERMINAL_OUTCOME_UNKNOWN
    for item in _response_output_items(response.get("output")):
        if item.get("type") != "function_call":
            continue
        if item.get("status", "completed") != "completed":
            return TERMINAL_OUTCOME_UNKNOWN
        has_tool_calls = True
    if has_tool_calls:
        return TERMINAL_OUTCOME_TOOL_CALLS
    return TERMINAL_OUTCOME_STOP
