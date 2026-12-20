"""OpenRouter request and response helpers: routing, prompt caching, errors, newline runs."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from core.providers._chat_completions_stream import new_reasoning_details
from core.providers._chat_completions_wire import _openai_choice, _openai_transport_failure
from core.providers._messages_wire import has_explicit_cache_control, mark_recent_cache_turns
from core.providers._openrouter_constants import (
    _REASONING_TRAILING_NEWLINES_STATE_KEY,
    MAX_REASONING_PARAGRAPH_NEWLINES,
    OPENROUTER_CACHE_BREAKPOINT_LIMIT,
    OPENROUTER_CACHE_CONTROL_EPHEMERAL,
    OPENROUTER_MAX_HISTORY_CACHE_BREAKPOINTS,
    REASONING_NEWLINE_RUN_PATTERN,
)
from core.providers._responses_stream import classify_responses_error
from core.providers.errors import (
    NetworkError,
    ProviderError,
    ProviderPartialResponseError,
    ProviderRateLimitError,
    ProviderRequestTooLargeError,
    ProviderUsageLimitError,
    classify_in_band_provider_error,
)
from core.utils.http_status import parse_retry_after
from core.utils.retry import MAX_RETRY_AFTER_SECONDS


def _openrouter_provider_preferences(
    routing: Mapping[str, Any],
    model_id: str,
) -> dict[str, Any]:
    """Render vBot's routing policy to OpenRouter's request ``provider`` object."""

    default_policy = routing["default"]
    model_policy = routing["models"].get(model_id)
    policy = model_policy or default_policy

    blocked: list[str] = list(default_policy["blocked"])
    if model_policy is not None:
        blocked.extend(slug for slug in model_policy["blocked"] if slug not in blocked)

    preferences: dict[str, Any] = {}
    mode = policy["mode"]
    if mode == "allowed":
        preferences["only"] = list(policy["providers"])
    elif mode == "ordered":
        preferences["order"] = list(policy["providers"])
    if blocked:
        preferences["ignore"] = blocked
    if policy["allow_fallbacks"] is False:
        preferences["allow_fallbacks"] = False
    return preferences


def openrouter_budget_error(
    status: int, error: Any, detail: str, headers: Mapping[str, str]
) -> ProviderError | None:
    """Classify OpenRouter's pre-inference spending rejections on every endpoint.

    Only the in-flight reservation can clear within a retry. Require a wait
    the retry policy can honor (https://openrouter.ai/docs/api_reference/limits).
    """
    metadata = error.get("metadata") if isinstance(error, Mapping) else None
    if not isinstance(metadata, Mapping):
        return None
    source = metadata.get("limit_source")
    if status == 403 and source in (
        "openrouter_guardrail_budget",
        "openrouter_workspace_budget",
        "openrouter_key_limit",
    ):
        # A paid-request budget can be raised by an admin. Keep the reported
        # window in the detail without blocking the whole Account until reset.
        limit = ProviderUsageLimitError(detail)
        limit.status_code = status
        return limit
    if (
        status == 402
        and source == "openrouter_in_flight_budget"
        and metadata.get("reason") != "weight_exceeds_budget"
        and (delay := parse_retry_after({"retry-after": headers.get("retry-after", "")}))
        is not None
        and 0 < delay <= MAX_RETRY_AFTER_SECONDS
    ):
        throttled = ProviderRateLimitError(
            f"Rate limited by the in-flight spending budget: {detail}"
        )
        throttled.status_code = status
        throttled.retry_after = delay
        return throttled
    return None


def _openrouter_rejection(
    classifier: str | None, code: int | None, detail: str
) -> ProviderError | None:
    """Reject deterministic errors even on a router with alternative upstreams."""
    if code == 413 or classifier == "payload_too_large":
        too_large = ProviderRequestTooLargeError(detail=detail)
        too_large.status_code = 413
        return too_large
    if classifier in {"invalid_image", "image_not_found", "not_found", "precondition_failed"}:
        rejected = ProviderError(detail, retryable=False)
        rejected.status_code = code
        return rejected
    return None


def _has_buffered_output(payload: Mapping[str, Any]) -> bool:
    """Retrying would repeat generation for every alternative, even an unselected one."""
    if payload.get("output"):
        return True
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        message = choice.get("message") if isinstance(choice, Mapping) else None
        if isinstance(message, Mapping) and any(
            value for key, value in message.items() if key != "role"
        ):
            return True
    return False


def _openrouter_error(payload: Mapping[str, Any]) -> ProviderError | NetworkError | None:
    """Classify errors without embedding partial output in the diagnostic."""
    choice = _openai_choice(payload)
    error = payload.get("error")
    if error is None:
        error = choice.get("error")
    if error is None and payload.get("status") != "failed":
        if not choice.get("finish_reason"):
            return None
        # A nominal stop can conceal an upstream network failure. Check
        # before accepting the response so its Usage survives the failure.
        classified = _openai_transport_failure(
            choice["finish_reason"], choice.get("native_finish_reason")
        )
        if classified is None:
            return None
    elif not isinstance(error, Mapping):
        classified = ProviderError(str(error or "OpenRouter response failed"), retryable=False)
    elif payload.get("error_type") or payload.get("status") == "failed":
        # Responses collapses many failures to server_error. Use the same
        # envelope precedence and error-only details as response.failed SSE.
        classified = classify_responses_error(
            {**payload, "error": error},
            lenient_unknown=True,
            classify_rejection=_openrouter_rejection,
        )
    else:
        classified = classify_in_band_provider_error(
            error, lenient_unknown=True, classify_rejection=_openrouter_rejection
        )
    if _has_buffered_output(payload):
        # A buffered response already contains partial output. Do not retry
        # generation or expose an incomplete Tool Call as successful.
        return ProviderPartialResponseError(str(classified))
    return classified


def _openrouter_partial_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
    """Keep the last text and Usage for Chat's interrupted-answer recovery.

    An error can share a frame with the first answer delta. Deliver it before
    raising the original error, without a successful finish or executable Tool.
    """
    delta = _openai_choice(chunk).get("delta")
    partial: dict[str, Any] = {"usage": chunk.get("usage")}
    if isinstance(delta, dict):
        partial["choices"] = [{"delta": {k: v for k, v in delta.items() if k != "tool_calls"}}]
    return partial


def _openrouter_accounting_chunk(
    chunk: dict[str, Any], state: dict[str, Any] | None
) -> dict[str, Any]:
    """Skip a repeated finish and repeated Reasoning on the final Chat usage frame."""
    choice = _openai_choice(chunk)
    if state is None or choice.get("finish_reason") is None:
        return chunk
    delta = choice.get("delta")
    finish = (choice["finish_reason"], choice.get("native_finish_reason"))
    previous = state.get("openrouter_last_finish")
    if (
        isinstance(chunk.get("usage"), Mapping)
        and previous is not None
        and previous[0] == finish[0]
        and (finish[1] is None or finish[1] == previous[1])
        and (
            delta is None
            or isinstance(delta, Mapping)
            and not any(
                value for key, value in delta.items() if key not in {"role", "reasoning_details"}
            )
        )
    ):
        # A fresh signature can follow repeated details. Keep it without
        # repeating the finish (which also re-emits typed content metadata).
        details = delta.get("reasoning_details") if delta else None
        if isinstance(details, list):
            details = new_reasoning_details(state, details)
        if details:
            return {**chunk, "choices": [{"delta": {"reasoning_details": details}}]}
        return {**chunk, "choices": []}
    state["openrouter_last_finish"] = finish
    return chunk


def _openrouter_status_error_payload(detail: str) -> dict[str, Any] | None:
    """Extract the structured error envelope from an HTTP error detail.

    The compatible base renders establishment failures as ``"<status> <body>"``
    and OpenRouter bodies are JSON with a documented ``error`` object. Returns
    ``None`` when the detail carries no parseable OpenRouter-shaped error, so
    the shared status policy applies unchanged.
    """

    start = detail.find("{")
    if start < 0:
        return None
    try:
        parsed = json.loads(detail[start:])
    except ValueError, RecursionError:
        return None
    if not isinstance(parsed, dict):
        return None
    error = parsed.get("error")
    return parsed if isinstance(error, dict) else None


def _openrouter_routing_options(
    payload: Mapping[str, Any],
    *,
    model_specific: bool,
) -> list[dict[str, str]]:
    """Normalize OpenRouter provider and endpoint catalogs for the Settings UI."""

    raw_data = payload.get("data")
    if model_specific:
        entries = raw_data.get("endpoints") if isinstance(raw_data, Mapping) else None
    else:
        entries = raw_data
    if not isinstance(entries, list):
        return []

    options: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_slug = entry.get("tag") if model_specific else entry.get("slug")
        raw_name = entry.get("provider_name") if model_specific else entry.get("name")
        if not isinstance(raw_slug, str) or not raw_slug.strip():
            continue
        slug = raw_slug.strip().lower()
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else slug
        options.setdefault(slug, name)
    return [
        {"slug": slug, "name": name}
        for slug, name in sorted(
            options.items(),
            key=lambda item: (item[1].casefold(), item[0]),
        )
    ]


def _collapse_reasoning_newline_runs(text: str, state: dict[str, Any] | None) -> str:
    """Collapse newline-run noise in reasoning text, across delta boundaries.

    Interior runs of three or more newlines collapse to one paragraph break.
    A run split across consecutive deltas is bounded through the per-stream
    ``state`` mapping: it tracks how many newlines the emitted stream ends
    with so the next fragment's leading run cannot push the joined total past
    a paragraph break. Without ``state`` each fragment collapses in isolation.
    An empty result means this fragment was pure separator noise; the caller
    drops it and the trailing-run tracking keeps its previous value.
    """

    trailing = 0
    if state is not None:
        stored = state.get(_REASONING_TRAILING_NEWLINES_STATE_KEY, 0)
        trailing = stored if isinstance(stored, int) else 0
    leading = len(text) - len(text.lstrip("\n"))
    if trailing + leading > MAX_REASONING_PARAGRAPH_NEWLINES:
        excess = trailing + leading - MAX_REASONING_PARAGRAPH_NEWLINES
        text = text[excess:]
    collapsed = REASONING_NEWLINE_RUN_PATTERN.sub(
        "\n" * MAX_REASONING_PARAGRAPH_NEWLINES,
        text,
    )
    if not collapsed:
        return ""
    if state is not None:
        state[_REASONING_TRAILING_NEWLINES_STATE_KEY] = min(
            MAX_REASONING_PARAGRAPH_NEWLINES,
            len(collapsed) - len(collapsed.rstrip("\n")),
        )
    return collapsed


def _collapse_reasoning_delta_texts(
    deltas: Iterable[dict[str, Any]],
    state: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Rewrite ``reasoning_delta`` texts with newline runs collapsed.

    Fragments that collapse to nothing are dropped entirely — Chat ignores
    empty reasoning text anyway, and dropping keeps the visible delta stream
    free of no-op events. Non-reasoning deltas pass through untouched.
    """

    result: list[dict[str, Any]] = []
    for delta in deltas:
        if delta.get("type") != "reasoning_delta":
            result.append(delta)
            continue
        collapsed = _collapse_reasoning_newline_runs(str(delta.get("text", "")), state)
        if collapsed:
            # Keep timing and Tool-dispatch flags. This projection stays
            # flat because dropping a whole noise-only summary leaves a gap
            # in the original sequence of section indices.
            normalized = {**delta, "text": collapsed}
            normalized.pop("summary_index", None)
            normalized.pop("summary_text", None)
            result.append(normalized)
    return result


def _apply_openrouter_prompt_caching(payload: dict[str, Any]) -> None:
    """Keep text block shape stable as the explicit history markers advance."""
    messages = payload.get("messages")
    if not isinstance(messages, list) or has_explicit_cache_control(payload):
        return
    last_system = None
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            message = {**message, "content": [{"type": "text", "text": content}]}
            messages[index] = message
        if message.get("role") == "system":
            marked = _marked_text_message(message)
            if marked is not None:
                last_system = index, marked
    limit = OPENROUTER_CACHE_BREAKPOINT_LIMIT
    if last_system is not None:
        index, marked = last_system
        messages[index] = marked
        limit -= 1
    mark_recent_cache_turns(
        messages, min(limit, OPENROUTER_MAX_HISTORY_CACHE_BREAKPOINTS), _marked_text_message
    )


def _marked_text_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """OpenRouter places a message-level marker on its last eligible text part."""
    content = message.get("content")
    if not isinstance(content, list):
        return None
    for index in range(len(content) - 1, -1, -1):
        part = content[index]
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                marked = list(content)
                marked[index] = {**part, "cache_control": dict(OPENROUTER_CACHE_CONTROL_EPHEMERAL)}
                return {**message, "content": marked}
    return None
