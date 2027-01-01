"""Decode Responses events and frame SSE for the shared Responses codec."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable, Iterator, Mapping
from typing import Any

import httpx

from core.providers._responses_deltas import (
    ResponsesStreamState,
    _function_arguments_delta,
    _output_text_delta,
    _reasoning_delta,
)
from core.providers._responses_errors import _responses_error_payload, classify_responses_error
from core.providers._responses_output import _extract_responses_usage, _message_output_text_parts
from core.providers._responses_snapshots import (
    _completed_event_deltas,
    _failed_output_deltas,
    _output_item_event_deltas,
)
from core.providers._responses_values import (
    REASONING_SUMMARY_DELTA_EVENTS,
    RESPONSES_DONE_MARKER,
    RESPONSES_ERROR_EVENTS,
    RESPONSES_INCOMPLETE_EVENTS,
    _joined_or_none,
)
from core.providers._tool_calls import defer_tool_calls
from core.providers._wire_attempt_usage import FailureUsageDelta
from core.providers.errors import NetworkError, ProviderError
from core.providers.http import (
    iter_stream_lines,
    parse_sse_json_data,
    raise_stream_read_error,
    split_stream_lines,
    wrap_network_error,
)
from core.utils.retry import stream_response_started

# A runaway Model can emit Reasoning items without readable text or other output for
# as long as the response lasts: one response reached 5,594 of them in 14 minutes, and
# replaying them overflowed the Context for good (seen 2026-12-24). Ordinary responses had
# at most 17 Reasoning items in total.
_SILENT_REASONING_ITEMS_KEPT = 20
_SILENT_REASONING_ITEMS_LIMIT = 100


async def stream_responses_sse(
    response: httpx.Response,
    state: ResponsesStreamState,
) -> AsyncGenerator[dict[str, Any]]:
    """Decode an established Responses SSE stream and close it on every exit."""

    event_lines: list[str] = []
    try:
        if state.on_metadata_headers is not None:
            state.on_metadata_headers(response.headers.multi_items())
        async for line in iter_stream_lines(response):
            if line:
                event_lines.append(line)
                continue
            for delta in _responses_line_deltas(event_lines, state):
                yield delta
                if delta.get("type") == "finish":
                    return
            event_lines = []
        if event_lines:
            for delta in _responses_line_deltas(event_lines, state):
                yield delta
                if delta.get("type") == "finish":
                    return
        raise NetworkError("Stream ended without response completion event")
    except httpx.TimeoutException as exc:
        raise wrap_network_error(exc) from exc
    except httpx.TransportError as exc:
        raise_stream_read_error(exc)
    finally:
        await response.aclose()


def iter_responses_sse_deltas_with_state(
    lines: Iterable[str],
    state: ResponsesStreamState,
) -> Iterator[dict[str, Any]]:
    """Parse Responses SSE lines using caller-owned stream state."""

    return _responses_line_deltas(
        (line for chunk in lines for line in (split_stream_lines(chunk) if chunk else [""])), state
    )


def _responses_line_deltas(
    lines: Iterable[str], state: ResponsesStreamState
) -> Iterator[dict[str, Any]]:
    for event_name, data in iter_responses_sse_frames(lines):
        event_data = parse_sse_json_data(data, context="Responses provider")
        if not isinstance(event_data, Mapping):
            raise ProviderError(
                "Responses provider sent non-object JSON in stream",
                retryable=False,
            )
        yield from responses_error_deltas(event_name, event_data, state)
        yield from normalize_responses_stream_event(event_name, event_data, state)


def responses_error_deltas(
    event_name: str, event_data: Mapping[str, Any], state: ResponsesStreamState
) -> list[dict[str, Any]]:
    """Emit confirmed partial text and Usage before the original error propagates."""
    if responses_event_type(event_name, event_data) not in RESPONSES_ERROR_EVENTS:
        return []
    response = _responses_error_payload(event_data)
    state.completed_response = {**response, "status": "failed"}
    deltas = _failed_output_deltas(response, state)
    if state.tool_calls:
        defer_tool_calls(deltas)
    usage = _extract_responses_usage(response.get("usage"), state.usage_extras)
    if usage is not None:
        state.usage = dict(usage)
        deltas.append(FailureUsageDelta(type="usage", **usage))
    return deltas


def normalize_responses_stream_event(
    event_name: str,
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
) -> list[dict[str, Any]]:
    """Normalize one parsed Responses stream event.

    Unknown event names are ignored so Copilot can add new non-critical events
    without leaking raw provider chunks to the chat layer. A response that keeps
    emitting Reasoning items without text or other output ends with a retryable error.
    """

    event_type = responses_event_type(event_name, event_data)
    defer_calls = bool(state.incomplete_calls)
    deltas = _stream_event_deltas(event_type, event_data, state)
    # SSE and WebSocket can both send metadata or a repairable rejection
    # before accepting an upload. Neither starts the Model response.
    if deltas or event_type in {
        "response.created",
        "response.in_progress",
        "response.output_item.added",
    }:
        stream_response_started()
    if defer_calls or (state.tool_calls and state.completed_response is not None):
        # A later fragment cannot confirm an explicitly unfinished Call.
        # Fragments from a terminal snapshot must also wait for its outcome.
        defer_tool_calls(deltas)
    if any(delta["type"] != "reasoning_meta" for delta in deltas):
        held, state.held_reasoning_meta = state.held_reasoning_meta, []
        state.silent_reasoning_items = 0
        return [*held, *deltas]
    hold = state.silent_reasoning_items >= _SILENT_REASONING_ITEMS_KEPT
    if deltas and event_type == "response.output_item.done":
        state.silent_reasoning_items += 1
        if state.silent_reasoning_items >= _SILENT_REASONING_ITEMS_LIMIT:
            raise ProviderError(
                f"The Model produced {_SILENT_REASONING_ITEMS_LIMIT} Reasoning items in a row "
                "without any output.",
                retryable=True,
            )
    if deltas and hold:
        # Chat keeps the Reasoning it received when Tool Calls already ran.
        state.held_reasoning_meta.extend(deltas)
        return [{"type": "model_progress"}]
    return deltas


def _stream_event_deltas(
    event_type: str,
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
) -> list[dict[str, Any]]:
    if event_type in {"codex.response.metadata", "response.metadata"}:
        headers = event_data.get("headers")
        if state.on_metadata_headers is not None and isinstance(headers, Mapping):
            state.on_metadata_headers(headers.items())
        return []
    if event_type in RESPONSES_ERROR_EVENTS:
        raise classify_responses_error(
            event_data,
            on_error_status=state.on_error_status,
            classify_rejection=state.classify_rejection,
            lenient_unknown=state.lenient_unknown_errors,
            rejected_requests_fatal=state.rejected_requests_fatal,
            display_timezone=state.display_timezone,
        )
    if event_type in RESPONSES_INCOMPLETE_EVENTS:
        return _completed_event_deltas(event_data, state, implied_status="incomplete")
    if event_type in {"response.output_text.delta", "response.refusal.delta"}:
        return _output_text_delta(event_data, state, event_data.get("delta"))
    if event_type in {"response.output_text.done", "response.refusal.done"}:
        field_name = "refusal" if event_type == "response.refusal.done" else "text"
        return _output_text_delta(event_data, state, event_data.get(field_name), snapshot=True)
    if event_type == "response.content_part.done":
        text = _joined_or_none(_message_output_text_parts([event_data.get("part")]))
        return _output_text_delta(event_data, state, text, snapshot=True)
    if event_type in REASONING_SUMMARY_DELTA_EVENTS:
        return _reasoning_delta(event_data, state, summary="summary_text" in event_type)
    if event_type == "response.reasoning_summary_text.done":
        return _reasoning_delta(event_data, state, summary=True, snapshot=True)
    if event_type in {
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
    }:
        part = event_data.get("part")
        if isinstance(part, Mapping):
            return _reasoning_delta(
                {**event_data, "text": part.get("text")}, state, summary=True, snapshot=True
            )
        return []
    if event_type == "response.function_call_arguments.delta":
        return _function_arguments_delta(event_data, state)
    if event_type == "response.function_call_arguments.done":
        return _function_arguments_delta(event_data, state, snapshot=True)
    if event_type in {"response.output_item.added", "response.output_item.done"}:
        return _output_item_event_deltas(event_data, state, item_done=event_type.endswith(".done"))
    if event_type in {"response.completed", "response.done"}:
        return _completed_event_deltas(event_data, state, implied_status="completed")
    return []


def iter_responses_sse_frames(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Frame named Responses events before Chat or image-specific JSON handling."""
    event_name = ""
    data_parts: list[str] = []
    for line in lines:
        if not line:
            yield from _flush_sse_event(event_name, data_parts)
            event_name = ""
            data_parts = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
            continue
        if line.startswith("data:"):
            data_parts.append(line[len("data:") :].strip())
    yield from _flush_sse_event(event_name, data_parts)


def _flush_sse_event(
    event_name: str,
    data_parts: list[str],
) -> Iterator[tuple[str, str]]:
    if not data_parts:
        return
    data = "\n".join(data_parts).strip()
    if not data or data == RESPONSES_DONE_MARKER:
        return
    yield event_name, data


def responses_event_type(event_name: str, event_data: Mapping[str, Any]) -> str:
    event_type = event_data.get("type")
    if isinstance(event_type, str) and event_type:
        return event_type
    return event_name
