"""OpenRouter request and response helpers: routing, prompt caching, errors, newline runs."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from core.providers._messages_wire import has_explicit_cache_control, mark_recent_cache_turns
from core.providers._openrouter_constants import (
    _REASONING_TRAILING_NEWLINES_STATE_KEY,
    MAX_REASONING_PARAGRAPH_NEWLINES,
    OPENROUTER_CACHE_BREAKPOINT_LIMIT,
    OPENROUTER_CACHE_CONTROL_EPHEMERAL,
    OPENROUTER_MAX_HISTORY_CACHE_BREAKPOINTS,
    REASONING_NEWLINE_RUN_PATTERN,
)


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


def openrouter_in_flight_budget_exhausted(error: Mapping[str, Any]) -> bool:
    """Whether a 402 error object is OpenRouter's in-flight budget, which a later attempt can pass.

    OpenRouter holds each paid request's estimated cost against the balance and
    rejects one that does not fit with 402 "before it reaches a provider", with
    ``Retry-After``; ``weight_exceeds_budget`` never fits, and other
    ``limit_source`` values (credits, key limit) need the user
    (https://openrouter.ai/docs/api_reference/limits, read 2026-10-19).
    """

    metadata = error.get("metadata")
    return (
        isinstance(metadata, Mapping)
        and metadata.get("limit_source") == "openrouter_in_flight_budget"
        and metadata.get("reason") != "weight_exceeds_budget"
    )


def _openrouter_status_error_payload(detail: str) -> dict[str, Any] | None:
    """Extract the structured ``error`` object from an HTTP error detail.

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
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    error = parsed.get("error")
    return error if isinstance(error, dict) else None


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
