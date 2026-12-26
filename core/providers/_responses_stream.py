"""Responses stream."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, tzinfo
from io import StringIO
from typing import Any

import httpx

from core.providers._responses_output import (
    _assistant_phase_from_output,
    _extract_output_text_parts,
    _extract_reasoning_meta,
    _extract_responses_usage,
    _message_output_text_parts,
    _reasoning_item_parts,
    _reasoning_text,
    responses_terminal_outcome,
)
from core.providers._responses_values import (
    REASONING_SUMMARY_DELTA_EVENTS,
    RESPONSES_DONE_MARKER,
    RESPONSES_ERROR_EVENTS,
    RESPONSES_INCOMPLETE_EVENTS,
    _function_call_arguments,
    _function_call_name,
    _joined_or_none,
    _non_empty_string_or_none,
    _response_output_from_meta,
    _response_output_items,
    _serialize_tool_arguments,
)
from core.providers._wire_learning import FailureUsageDelta
from core.providers.adapter import (
    TerminalOutcome,
    normalize_tool_call_candidates,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
    RejectionClassifier,
    classify_in_band_error_type,
    exhausted_quota_code,
    in_band_error_text,
    usage_limit_error,
)
from core.providers.http import (
    HttpErrorStatusHandler,
    classify_http_status,
    iter_stream_lines,
    parse_sse_json_data,
    raise_stream_read_error,
    split_stream_lines,
    wrap_network_error,
)
from core.providers.reasoning import merge_reasoning_meta
from core.utils.http_status import parse_rate_limit_retry_after, parse_retry_after

# A runaway Model can emit Reasoning items without readable text or other output for
# as long as the response lasts: one response reached 5,594 of them in 14 minutes, and
# replaying them overflowed the Context for good (seen 2026-12-24). Ordinary responses had
# at most 17 Reasoning items in total.
_SILENT_REASONING_ITEMS_KEPT = 20
_SILENT_REASONING_ITEMS_LIMIT = 100


@dataclass
class _ReasoningPart:
    """A gateway may stream the very same part as both summary and content."""

    summary_first: bool
    defer_content: bool = False
    first: StringIO = field(default_factory=StringIO)
    other: StringIO = field(default_factory=StringIO)
    separate: bool = False

    @property
    def mirrored(self) -> bool:
        return bool(self.first.tell()) and self.first.getvalue() == self.other.getvalue()

    def displayed(self, text: str) -> bool:
        return text == self.first.getvalue() or (self.separate and text == self.other.getvalue())

    def resolve_content(self, text: str) -> str:
        """Return the newly confirmed content when a snapshot rules out a mirror."""
        if not self.summary_first or not self.other.tell() or self.displayed(text):
            return ""
        if not text.startswith(self.other.getvalue()):
            return ""
        suffix = text[self.other.tell() :]
        self.other.write(suffix)
        unseen = suffix if self.separate else text
        self.separate = True
        return unseen

    def missing_text(self) -> str:
        """Recover text withheld as a potential mirror if the final item is partial."""
        first = self.first.getvalue()
        other = self.other.getvalue()
        if self.separate or first.startswith(other):
            return ""
        return other.removeprefix(first)

    def append(self, text: str, *, summary: bool, snapshot: bool) -> list[tuple[bool, str]]:
        first = summary == self.summary_first
        parts = self.first if first else self.other
        if snapshot:
            if not text.startswith(parts.getvalue()):
                return []
            text = text[parts.tell() :]
        if not text:
            return []
        parts.write(text)
        if self.defer_content:
            return [(summary, text)] if summary else []
        # Stream the first channel immediately. Chunk boundaries can differ,
        # so withhold the other only while their common prefix still matches.
        if self.separate or not self.other.tell():
            return [(summary, text)]
        visible = [(summary, text)] if first else []
        end = min(self.first.tell(), self.other.tell())
        start = parts.tell() - len(text)
        if start < end and self.first.getvalue()[start:end] != self.other.getvalue()[start:end]:
            self.separate = True
            visible.append((not self.summary_first, self.other.getvalue()))
        return visible


@dataclass(eq=False)
class _StreamCall:
    """One Tool Call, even when its call_id arrives after its first fragment."""

    call_id: str | None
    item_id: str | None
    fallback_id: str
    slot: int | None
    finished: bool = False
    name: str = ""
    arguments: StringIO = field(default_factory=StringIO)
    arguments_started: bool = False
    pending_replay: bool = False
    emitted_id: str | None = None

    @property
    def id(self) -> str:
        return self.call_id or self.item_id or self.fallback_id

    def identity(self) -> dict[str, Any]:
        # Chat tracks provisional Calls by slot and adopts the Provider id
        # while the Call is pending, even on a fragment with no new arguments.
        if self.slot is not None:
            return {"id": self.id, "slot": self.slot}
        return {"id": self.id}

    def record_snapshot(self, snapshot: str) -> str:
        """Only an extension can add bytes. Never append a restated JSON value."""
        if not snapshot.startswith(self.arguments.getvalue()):
            return ""
        suffix = snapshot[self.arguments.tell() :]
        self.arguments.write(suffix)
        return suffix

    def append_arguments(self, delta: str) -> str:
        # Only the first delta can restate an output_item.added snapshot.
        # Later fragments can repeat any bytes, even a complete JSON value.
        first = not self.arguments_started
        self.arguments_started = True
        if first and delta.startswith(self.arguments.getvalue()):
            return self.record_snapshot(delta)
        self.arguments.write(delta)
        return delta


@dataclass
class ResponsesStreamState:
    """State needed to normalize one Responses SSE stream."""

    lenient_unknown_errors: bool = False
    # With leniency, an unknown error whose frame carries a client-error
    # ``status`` other than 408 or 429 still stays fatal: the request itself was
    # rejected. Routers that can serve the identical request through another
    # upstream leave this off.
    rejected_requests_fatal: bool = False
    # The zone in which an error names a reported usage-limit reset.
    display_timezone: tzinfo = UTC
    usage_extras: Callable[[Any], dict[str, Any]] | None = None
    on_metadata_headers: Callable[[Iterable[tuple[str, object]]], None] | None = None
    on_error_status: HttpErrorStatusHandler | None = None
    classify_rejection: RejectionClassifier | None = None
    tool_calls: list[_StreamCall] = field(default_factory=list)
    calls_by_index: dict[int, _StreamCall] = field(default_factory=dict)
    calls_by_item: dict[str, _StreamCall] = field(default_factory=dict)
    calls_by_id: dict[str, _StreamCall] = field(default_factory=dict)
    incomplete_calls: set[_StreamCall] = field(default_factory=set)
    emitted_output_text: StringIO = field(default_factory=StringIO)
    output_sections: dict[tuple[int | None, int], StringIO] = field(default_factory=dict)
    open_output_section: tuple[int | None, int] | None = None
    unindexed_text_position: int = 0
    text_before_item: dict[int, list[str]] = field(default_factory=dict)
    emitted_reasoning_text: StringIO = field(default_factory=StringIO)
    reasoning_parts: dict[tuple[int, int], _ReasoningPart] = field(default_factory=dict)
    summary_sections: dict[tuple[int, int], tuple[int, StringIO]] = field(default_factory=dict)
    reasoning_meta: dict[str, Any] | None = None
    output_items_by_index: dict[int, dict[str, Any]] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    completed_response: dict[str, Any] | None = None
    output_missing_text: bool = False
    # Completed Reasoning items since the last readable text or other output, and
    # the metadata of those beyond the kept ones until such output follows.
    silent_reasoning_items: int = 0
    held_reasoning_meta: list[dict[str, Any]] = field(default_factory=list)

    def normalized_response(self) -> dict[str, Any]:
        """Return canonical assistant fields accumulated across the SSE stream."""
        tool_calls: list[dict[str, Any]] = []
        for position, call in enumerate(self.tool_calls):
            tool_calls.extend(
                normalize_tool_call_candidates(
                    tool_call_id=call.id,
                    name=call.name,
                    arguments=call.arguments.getvalue() or None,
                    fallback_id=f"tool_call_{position}",
                )
            )
        result: dict[str, Any] = {
            "role": "assistant",
            "content": self.emitted_output_text.getvalue() or None,
            "reasoning": self.emitted_reasoning_text.getvalue() or None,
            "reasoning_meta": (
                dict(self.reasoning_meta) if self.reasoning_meta is not None else None
            ),
            "tool_calls": tool_calls or None,
        }
        phase = _assistant_phase_from_output(_response_output_from_meta(self.reasoning_meta))
        if self.summary_sections:
            result["reasoning_summary"] = [
                text.getvalue() for _, text in self.summary_sections.values()
            ]
        if phase is not None:
            result["phase"] = phase
        if self.usage is not None:
            result["usage"] = dict(self.usage)
        if self.completed_response is not None:
            result["terminal_outcome"] = _responses_finish_reason(
                self.completed_response,
                self,
            )
        return result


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
    for event_name, event_data in _iter_sse_events(lines):
        usage = responses_error_usage_delta(event_name, event_data, state)
        if usage is not None:
            yield usage
        yield from normalize_responses_stream_event(event_name, event_data, state)


def responses_error_usage_delta(
    event_name: str, event_data: Mapping[str, Any], state: ResponsesStreamState
) -> dict[str, Any] | None:
    """Emit usage from a failure before the original error propagates."""
    if _event_type(event_name, event_data) not in RESPONSES_ERROR_EVENTS:
        return None
    response = event_data.get("response")
    if not isinstance(response, Mapping):
        return None
    usage = _extract_responses_usage(response.get("usage"), state.usage_extras)
    if usage is None:
        return None
    state.usage = dict(usage)
    state.completed_response = dict(response)
    return FailureUsageDelta(type="usage", **usage)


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

    event_type = _event_type(event_name, event_data)
    defer_calls = bool(state.incomplete_calls)
    deltas = _stream_event_deltas(event_type, event_data, state)
    if defer_calls or (state.tool_calls and state.completed_response is not None):
        # A later fragment cannot confirm an explicitly unfinished Call.
        # Fragments from a terminal snapshot must also wait for its outcome.
        for delta in deltas:
            if delta["type"] in {"tool_call_delta", "content_delta", "reasoning_delta"}:
                delta["defer_tool_calls"] = True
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


def _iter_sse_events(lines: Iterable[str]) -> Iterator[tuple[str, Mapping[str, Any]]]:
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
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    if not data_parts:
        return
    data = "\n".join(data_parts).strip()
    if not data or data == RESPONSES_DONE_MARKER:
        return
    parsed = parse_sse_json_data(data, context="Responses provider")
    if not isinstance(parsed, Mapping):
        raise ProviderError(
            "Responses provider sent non-object JSON in stream",
            retryable=False,
        )
    yield event_name, parsed


def _event_type(event_name: str, event_data: Mapping[str, Any]) -> str:
    event_type = event_data.get("type")
    if isinstance(event_type, str) and event_type:
        return event_type
    return event_name


def _output_text_delta(
    event_data: Mapping[str, Any], state: ResponsesStreamState, text: Any, *, snapshot: bool = False
) -> list[dict[str, Any]]:
    if not isinstance(text, str) or not text:
        return []
    output_index = _output_index(event_data, state)
    content_index = event_data.get("content_index", 0)
    if not _is_integer(content_index) or content_index < 0:
        content_index = 0
    key = (output_index, content_index)
    unknown = (None, content_index)
    if output_index is None:
        # A gateway can omit the output index on either side. An unindexed
        # delta can continue an open part, but never a finished one.
        if state.open_output_section and state.open_output_section[1] == content_index:
            key = state.open_output_section
        elif snapshot and unknown not in state.output_sections:
            candidates = [k for k in state.output_sections if k[1] == content_index]
            if len(candidates) > 1:
                return []
            if candidates:
                key = candidates[0]
    elif key not in state.output_sections and unknown in state.output_sections:
        prior = state.output_sections.pop(unknown)
        if snapshot and not text.startswith(prior.getvalue()):
            # A conflicting snapshot belongs to a different item. If the
            # estimated position is taken, replay the earlier text directly
            # before this item without claiming an actual Provider index.
            position = (state.unindexed_text_position, content_index)
            if position == key or position in state.output_sections:
                state.text_before_item.setdefault(output_index, []).append(prior.getvalue())
            else:
                state.output_sections[position] = prior
        else:
            state.output_sections[key] = prior
    state.open_output_section = None if snapshot else key
    parts = state.output_sections.get(key)
    if parts is None:
        parts = state.output_sections[key] = StringIO()
        if key[0] is None:
            # Keep the text's position even if a later Tool Call has no index either.
            last = max(state.output_items_by_index, default=-1)
            item = state.output_items_by_index.get(last, {})
            pending = item.get("type") == "message" and not any(
                _message_output_text_parts(item.get("content"))
            )
            state.unindexed_text_position = last if pending else last + 1
    if snapshot:
        if not text.startswith(parts.getvalue()):
            return []
        text = text[parts.tell() :]
    if not text:
        return []
    parts.write(text)
    state.emitted_output_text.write(text)
    delta: dict[str, Any] = {"type": "content_delta", "text": text}
    if snapshot:
        delta["streamed"] = False
    return [delta]


def _reasoning_delta(
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
    *,
    summary: bool,
    snapshot: bool = False,
) -> list[dict[str, Any]]:
    text = event_data.get("text" if snapshot else "delta")
    if not isinstance(text, str) or not text:
        return []
    index = event_data.get("summary_index" if summary else "content_index", 0)
    if not _is_integer(index) or index < 0:
        if summary:
            return []
        index = 0
    key = (_output_index(event_data, state) or 0, index)
    part = state.reasoning_parts.get(key)
    separator = ""
    if part is None:
        defer_content = False
        if state.reasoning_parts:
            previous = next(reversed(state.reasoning_parts))
            prior = state.reasoning_parts[previous]
            if previous[0] == key[0]:
                # Another content part can mirror a later summary or follow
                # an unresolved prefix. Keep it behind earlier content until
                # the snapshot establishes the order and paragraph breaks.
                defer_content = prior.summary_first or prior.mirrored
            elif prior.mirrored:
                separator = "\n\n"
        part = state.reasoning_parts[key] = _ReasoningPart(
            summary_first=summary or defer_content, defer_content=defer_content
        )
    deltas: list[dict[str, Any]] = []
    for is_summary, fragment in part.append(text, summary=summary, snapshot=snapshot):
        if is_summary:
            if snapshot and summary:
                deltas.extend(_summary_delta(key, text, state, snapshot=True))
            else:
                deltas.extend(_summary_delta(key, fragment, state))
        else:
            fragment = separator + fragment
            state.emitted_reasoning_text.write(fragment)
            deltas.append({"type": "reasoning_delta", "text": fragment})
    return deltas


def _output_index(event_data: Mapping[str, Any], state: ResponsesStreamState) -> int | None:
    index = event_data.get("output_index")
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return index
    item = event_data.get("item")
    item_id = event_data.get("item_id") or (item.get("id") if isinstance(item, Mapping) else None)
    if item_id:
        for index, retained in state.output_items_by_index.items():
            if retained.get("id") == item_id:
                return index
    return None


def _summary_delta(
    key: tuple[int, int],
    text: str,
    state: ResponsesStreamState,
    *,
    snapshot: bool = False,
) -> list[dict[str, Any]]:
    section = state.summary_sections.get(key)
    if section is None:
        section = (len(state.summary_sections), StringIO())
        state.summary_sections[key] = section
    position, parts = section
    if snapshot:
        if not text.startswith(parts.getvalue()):
            return []
        text = text[parts.tell() :]
        if not text:
            return []
    separator = "\n\n" if not parts.tell() and state.emitted_reasoning_text.tell() else ""
    parts.write(text)
    state.emitted_reasoning_text.write(separator + text)
    return [
        {
            "type": "reasoning_delta",
            "text": separator + text,
            "summary_index": position,
            "summary_text": text,
        }
    ]


def _reasoning_already_displayed(
    state: ResponsesStreamState, items: Mapping[int, Mapping[str, Any]]
) -> bool:
    """A snapshot can list summary first even when the content arrived first."""
    for index, item in items.items():
        if item.get("text"):
            return False
        for fields in _reasoning_item_parts(item):
            for position, text in fields.items():
                key = (index, position)
                section = state.summary_sections.get(key)
                if section and text == section[1].getvalue():
                    continue
                part = state.reasoning_parts.get(key)
                if not part or not part.displayed(text):
                    return False
    return True


def _snapshot_reasoning_deltas(
    state: ResponsesStreamState,
    *,
    before_completion: Mapping[int, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Complete both plain and summary text in the order of the output items."""
    items = {
        index: item
        for index, item in state.output_items_by_index.items()
        if item.get("type") == "reasoning"
    }
    # A gateway can compact the output or omit the index on one side.
    # Match the sole reasoning item without changing native replay indices.
    observed = {index for index, _ in state.reasoning_parts}
    if len(items) == len(observed) == 1 and observed != items.keys():
        index = next(iter(observed))
        item = next(iter(items.values()))
        prior = (before_completion or {}).get(index, {})
        if not prior.get("id") or not item.get("id") or item["id"] == prior["id"]:
            items = {index: item}
    full, sections = _reasoning_text(sorted(items.items()))
    emitted = state.emitted_reasoning_text
    deltas: list[dict[str, Any]] = []

    def append_plain(text: str) -> None:
        emitted.write(text)
        delta: dict[str, Any] = {"type": "reasoning_delta", "text": text}
        if before_completion is not None:
            delta["streamed"] = False
        deltas.append(delta)

    # An item snapshot can mirror already streamed plain text as a summary.
    # Match the visible prefix, independent of sparse or missing output indices.
    # If a snapshot omits earlier output, keep the per-section and overlap fallback.
    if (
        full
        and not emitted.getvalue().startswith(full)
        and not _reasoning_already_displayed(state, items)
    ):
        aligned = full.startswith(emitted.getvalue())
        for key, (start, text) in sections.items():
            if aligned:
                if start < emitted.tell() and key not in state.summary_sections:
                    continue
                if start > emitted.tell():
                    append_plain(full[emitted.tell() : start])
            elif (part := state.reasoning_parts.get(key)) and part.displayed(text):
                continue
            deltas.extend(_summary_delta(key, text, state, snapshot=True))
        # If earlier content streamed before a later summary, the snapshot
        # is no longer a prefix extension. Resolve held parts by identity:
        # in that order a flat text overlap cannot find the missing content.
        for index, item in items.items():
            summary, content = _reasoning_item_parts(item)
            for position, text in content.items():
                part = state.reasoning_parts.get((index, position))
                if part is None or text == summary.get(position):
                    continue
                unseen = part.resolve_content(text)
                if unseen and not aligned:
                    append_plain(unseen)
        # A shorter summary can be backfilled after already streamed content.
        # In that case the shared prefix does not indicate missing content.
        if (aligned or not _reasoning_already_displayed(state, items)) and (
            suffix := _text_backfill_delta(full, emitted.getvalue())
        ):
            append_plain(suffix)
    if before_completion is not None:
        # A partial terminal snapshot may omit content already shown by
        # output_item.done. Only recover text absent from both snapshots.
        channels: dict[int, list[dict[int, str]]] = {}
        for (index, position), part in state.reasoning_parts.items():
            if not (missing := part.missing_text()):
                continue
            if index not in channels:
                channels[index] = [
                    channel
                    for snapshot in (items, before_completion)
                    for channel in _reasoning_item_parts(snapshot.get(index, {}))
                ]
            held = part.other.getvalue()
            if any(channel.get(position, "").startswith(held) for channel in channels[index]):
                continue
            append_plain(missing)
    return deltas


def _stream_call(
    state: ResponsesStreamState,
    *,
    index: int | None,
    item_id: str | None,
    call_id: str | None,
) -> _StreamCall:
    """Match fragments and snapshots, including a late Provider call_id."""
    call = state.calls_by_id.get(call_id) if call_id else None
    if call is None and item_id:
        call = state.calls_by_item.get(item_id)
        if call is None and not call_id:
            call = state.calls_by_id.get(item_id)
    if call is None and index is not None:
        indexed = state.calls_by_index.get(index)
        if indexed is not None and (
            (not item_id or not indexed.item_id or item_id == indexed.item_id)
            and (not call_id or not indexed.call_id)
        ):
            call = indexed
    if call is None:
        position = index if index is not None else len(state.tool_calls)
        call = _StreamCall(
            call_id=call_id,
            item_id=item_id,
            fallback_id=f"tool_call_{position}",
            slot=None if call_id else len(state.tool_calls),
        )
        state.tool_calls.append(call)
    if item_id:
        call.item_id = item_id
        state.calls_by_item[item_id] = call
    if call_id and (not call.call_id or call.call_id == call_id):
        call.call_id = call_id
        state.calls_by_id[call_id] = call
    if index is not None:
        state.calls_by_index[index] = call
    return call


def _sole_pending_call_index(state: ResponsesStreamState) -> int | None:
    indices = [index for index, call in state.calls_by_index.items() if not call.finished]
    return indices[0] if len(indices) == 1 else None


def _function_arguments_delta(
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
    *,
    snapshot: bool = False,
) -> list[dict[str, Any]]:
    delta = event_data.get("arguments" if snapshot else "delta")
    if not isinstance(delta, str) or not delta:
        return []
    index = _output_index(event_data, state)
    item_id = _non_empty_string_or_none(event_data.get("item_id"))
    call_id = _non_empty_string_or_none(event_data.get("call_id"))
    if index is None and not item_id and not call_id:
        index = _sole_pending_call_index(state)
    if snapshot:
        # A completed argument string can fill a gap on an existing item.
        # It neither declares a new Call nor authorizes dispatch on its own.
        item = state.output_items_by_index.get(index) if index is not None else None
        if not item or item.get("type") != "function_call":
            return []
        if "item_id" in event_data and event_data["item_id"] != item.get("id"):
            return []
        if "call_id" in event_data and item.get("call_id") and call_id != item["call_id"]:
            return []
    if index is None and not item_id and not call_id:
        index = 0
    call = _stream_call(state, index=index, item_id=item_id, call_id=call_id)
    arguments_delta = call.record_snapshot(delta) if snapshot else call.append_arguments(delta)
    # If no newer item snapshot arrives, replay uses these streamed arguments.
    call.pending_replay = True
    if not arguments_delta and call.emitted_id == call.id:
        return []
    call.emitted_id = call.id
    result: dict[str, Any] = {
        "type": "tool_call_delta",
        **call.identity(),
        "name_delta": "",
        "arguments_delta": arguments_delta,
    }
    if snapshot:
        result["streamed"] = False
    return [result]


def _output_item_event_deltas(
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
    *,
    item_done: bool = False,
    backfill: bool = False,
) -> list[dict[str, Any]]:
    item = event_data.get("item")
    if not isinstance(item, Mapping):
        return []
    item_index = _record_stream_output_item(event_data, item, state, item_done=item_done)
    if item_done and item.get("type") == "message":
        event_data = {**event_data, "output_index": item_index}
        # A later item can start streaming before the response's final
        # snapshot. Fill this item's missing text while it is still in order.
        content = item.get("content")
        if not isinstance(content, list):
            return _output_text_delta(event_data, state, content, snapshot=True)
        text_deltas: list[dict[str, Any]] = []
        for index, part in enumerate(content):
            text = _joined_or_none(_message_output_text_parts([part]))
            text_deltas.extend(
                _output_text_delta(
                    {**event_data, "content_index": index}, state, text, snapshot=True
                )
            )
        return text_deltas
    if item.get("type") == "reasoning":
        reasoning_deltas = _snapshot_reasoning_deltas(state)
        reasoning_deltas.append(
            {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [dict(item)]}}
        )
        _record_reasoning_meta({"reasoning_items": [dict(item)]}, state)
        return reasoning_deltas
    if item.get("type") != "function_call":
        return []
    call = _stream_call(
        state,
        index=item_index,
        item_id=_non_empty_string_or_none(item.get("id")),
        call_id=_non_empty_string_or_none(item.get("call_id")),
    )
    call.finished |= item_done
    call.pending_replay = False
    deltas: list[dict[str, Any]] = []
    name = _function_call_name(item)
    arguments = _function_call_arguments(item)
    name_delta = ""
    arguments_delta = ""
    if name and not call.name:
        name_delta = call.name = name
    # A structured value is a whole snapshot. An initial {} can be a
    # placeholder for text still to come, so wait for the final item.
    if arguments is not None and not isinstance(arguments, str) and (item_done or backfill):
        arguments = _serialize_tool_arguments(arguments)
    if isinstance(arguments, str) and arguments:
        arguments_delta = call.record_snapshot(arguments)
    # Even a completed empty attempt needs a correlated rejection in Chat.
    if name_delta or arguments_delta or ((item_done or backfill) and call.emitted_id != call.id):
        call.emitted_id = call.id
        tool_delta: dict[str, Any] = {
            "type": "tool_call_delta",
            **call.identity(),
            "name_delta": name_delta,
            "arguments_delta": arguments_delta,
        }
        if (item_done or backfill) and arguments_delta:
            tool_delta["streamed"] = False
        deltas.append(tool_delta)
    if (item_done or backfill) and item.get("status") == "completed":
        state.incomplete_calls.discard(call)
        if item_done:
            deltas.append({"type": "tool_call_done", **call.identity()})
    elif item_done and "status" in item:
        # Advancing past an explicitly unfinished Call cannot release it.
        state.incomplete_calls.add(call)
    return deltas


def _completed_event_deltas(
    event_data: Mapping[str, Any],
    state: ResponsesStreamState,
    *,
    implied_status: str | None = None,
) -> list[dict[str, Any]]:
    response = event_data.get("response")
    if not isinstance(response, Mapping):
        response = event_data
    # A completion event may supply an omitted status, but never upgrade an
    # invalid one. An incomplete event cannot authorize even a valid Tool Call.
    if implied_status is not None and (
        "status" not in response
        or (implied_status == "incomplete" and response.get("status") == "completed")
    ):
        response = {**response, "status": implied_status}
    state.completed_response = dict(response)
    deltas: list[dict[str, Any]] = []
    completed_output_items = _response_output_items(response.get("output"))
    # Retained snapshots keep their real output indices, including gaps.
    # Replaying a compacted list must not create additional id-less Calls.
    retained_items = {} if completed_output_items else _ordered_stream_output_items(state)
    output_items = completed_output_items or list(retained_items.values())
    content = _joined_or_none(_extract_output_text_parts(output_items))
    emitted = state.emitted_output_text.getvalue()
    # A nonempty response_output supersedes canonical Assistant text on replay.
    # Repair missing messages before terminal items overwrite the stream slots.
    if output_items and len(emitted) > len(content or ""):
        state.output_missing_text = True
        candidate = _with_streamed_messages(
            output_items, state, terminal=bool(completed_output_items)
        )
        candidate_text = _joined_or_none(_extract_output_text_parts(candidate))
        if not completed_output_items or candidate_text == emitted:
            output_items = candidate
            content = candidate_text
    before_completion = state.output_items_by_index
    if completed_output_items:
        state.output_items_by_index = {
            output_index: dict(item) for output_index, item in enumerate(output_items)
        }
    deltas.extend(_snapshot_reasoning_deltas(state, before_completion=before_completion))
    # With empty terminal output, retained items can cover just a prefix
    # followed by delta-only text. A repeated prefix is already accounted for.
    if (
        content
        and not emitted.startswith(content)
        and (content_backfill := _text_backfill_delta(content, emitted))
    ):
        state.emitted_output_text.write(content_backfill)
        deltas.append({"type": "content_delta", "text": content_backfill, "streamed": False})
    reasoning_meta = _extract_reasoning_meta(response, output_items)
    if reasoning_meta is not None:
        _record_reasoning_meta(reasoning_meta, state)
        deltas.append({"type": "reasoning_meta", "reasoning_meta": reasoning_meta})
    usage = _extract_responses_usage(response.get("usage"), state.usage_extras)
    if usage is not None:
        state.usage = dict(usage)
        deltas.append({"type": "usage", **usage})
    tool_items = enumerate(output_items) if completed_output_items else retained_items.items()
    for output_index, item in tool_items:
        if item.get("type") == "function_call":
            deltas.extend(
                _output_item_event_deltas(
                    {"item": item, "output_index": output_index},
                    state,
                    backfill=True,
                )
            )
    deltas.append({"type": "finish", "reason": _responses_finish_reason(response, state)})
    return deltas


def _with_streamed_messages(
    items: list[Mapping[str, Any]], state: ResponsesStreamState, *, terminal: bool
) -> list[Mapping[str, Any]]:
    """Fill unfinished Assistant messages in place among Reasoning and Tool Calls."""
    parts: dict[int, dict[int, str]] = {}
    for (index, part), section in state.output_sections.items():
        if terminal and index is None and not state.output_items_by_index:
            return items  # No observed position relative to the terminal items.
        position = index if index is not None else state.unindexed_text_position
        parts.setdefault(position, {})[part] = section.getvalue()
    sections = {
        position: "".join(texts[i] for i in sorted(texts)) for position, texts in parts.items()
    }

    if terminal:
        # Keep the terminal slots aligned with every observed snapshot.
        slots: list[Mapping[str, Any] | None] = list(items)
        anchors: dict[int, Mapping[str, Any]] = dict(state.output_items_by_index)
        for position in sorted(sections):
            # The terminal message can add metadata or finish an empty
            # placeholder. Match the text and identity before inserting a gap.
            slot = slots[position] if position < len(slots) else None
            if slot is not None:
                matched = _match_text_slot(slot, sections[position], position, state)
                if matched is not None:
                    slots[position] = anchors[position] = matched
                    del sections[position]
                    continue
            observed = anchors.get(position)
            if observed is not None:
                if observed.get("type") != "message":
                    return items
                if observed in items:
                    del sections[position]
                    continue
                if observed.get("id") and any(item.get("id") == observed["id"] for item in items):
                    return items
            if position > len(slots):
                return items
            slots.insert(position, observed)
        indexed = {pos: item for pos, item in enumerate(slots) if item is not None}
        if any(indexed.get(pos) != item for pos, item in anchors.items()):
            return items
    else:
        indexed = dict(zip(sorted(state.output_items_by_index), items, strict=True))

    replay: list[Mapping[str, Any]] = []
    for position in sorted(indexed.keys() | sections.keys()):
        if prior := state.text_before_item.get(position):
            replay.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "".join(prior)}],
                }
            )
        item = indexed.get(position)
        if position in sections:
            message = item is not None and item.get("type") == "message"
            base = item if message and item is not None else {}
            existing = "".join(_message_output_text_parts(base.get("content")))
            text = sections[position]
            if text and text != existing and text.startswith(existing):
                restored = {
                    "type": "message",
                    "role": "assistant",
                    **base,
                    "content": [{"type": "output_text", "text": text}],
                }
                if restored.get("status") == "in_progress":
                    del restored["status"]
                replay.append(restored)
                if message:
                    continue
        if item is not None:
            replay.append(item)
    return replay


def _match_text_slot(
    slot: Mapping[str, Any],
    text: str,
    position: int,
    state: ResponsesStreamState,
) -> Mapping[str, Any] | None:
    if slot.get("type") != "message":
        return None
    slot_id = slot.get("id")
    # A sibling can have exactly the same text and its own known index.
    if any(
        index != position and (item == slot or (slot_id and item.get("id") == slot_id))
        for index, item in state.output_items_by_index.items()
    ):
        return None
    observed = state.output_items_by_index.get(position)
    observed_text = ""
    if observed is not None:
        if observed.get("type") != "message":
            return None
        observed_text = "".join(_message_output_text_parts(observed.get("content")))
        if not text.startswith(observed_text):
            return None
        if observed.get("id") and observed["id"] != slot_id:
            return None
    content = slot.get("content")
    terminal_text = "".join(_message_output_text_parts(content))
    if terminal_text == text:
        return slot
    # A partial terminal snapshot can shorten even the same message. Require
    # its identity and a prefix before restoring the missing text in place.
    if not (
        slot_id and observed and observed.get("id") == slot_id and text.startswith(terminal_text)
    ):
        return None
    if observed_text == text:
        return {**slot, "content": observed["content"]}
    if not content:
        return {**slot, "content": [{"type": "output_text", "text": text}]}
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], Mapping):
        block = content[0]
        if block.get("type") in ("output_text", "text", "refusal"):
            field_name = "refusal" if block["type"] == "refusal" else "text"
            return {**slot, "content": [{**block, field_name: text}]}
    return None


def _record_stream_output_item(
    event_data: Mapping[str, Any],
    item: Mapping[str, Any],
    state: ResponsesStreamState,
    *,
    item_done: bool,
) -> int:
    output_index = event_data.get("output_index")
    if isinstance(output_index, int) and not isinstance(output_index, bool) and output_index >= 0:
        state.output_items_by_index[output_index] = dict(item)
        return output_index
    stable_id = item.get("id") or item.get("call_id")
    if isinstance(stable_id, str) and stable_id:
        for existing_index, existing_item in state.output_items_by_index.items():
            existing_id = existing_item.get("id") or existing_item.get("call_id")
            if existing_id == stable_id:
                state.output_items_by_index[existing_index] = dict(item)
                return existing_index
    next_index = max(state.output_items_by_index, default=-1) + 1
    if item_done and item.get("type") == "function_call":
        # A gateway may omit both the index and ids on the opening item.
        pending = _sole_pending_call_index(state)
        if pending is not None:
            call = state.calls_by_index[pending]
            name = _function_call_name(item)
            if (
                not call.item_id
                and not call.call_id
                and (not call.name or not name or call.name == name)
            ):
                next_index = pending
    if item.get("type") == "message":
        # Match a final snapshot to a delta-only slot even when preceding
        # indices are missing. Never collapse two completed sibling messages.
        text = "".join(_message_output_text_parts(item.get("content")))
        for (index, part), prior in state.output_sections.items():
            if part:
                continue
            position = index if index is not None else state.unindexed_text_position
            previous = state.output_items_by_index.get(position)
            if previous is not None and (
                previous.get("type") != "message"
                or previous.get("content")
                or (stable_id and previous.get("id") not in (None, stable_id))
            ):
                continue
            if text.startswith(prior.getvalue()):
                next_index = position
                break
            next_index = max(next_index, position + 1)
    state.output_items_by_index[next_index] = dict(item)
    return next_index


def _ordered_stream_output_items(state: ResponsesStreamState) -> dict[int, Mapping[str, Any]]:
    items: dict[int, Mapping[str, Any]] = {}
    for index in sorted(state.output_items_by_index):
        item = state.output_items_by_index[index]
        if item.get("type") == "function_call":
            call = state.calls_by_index[index]
            if call.pending_replay:
                arguments = call.arguments.getvalue()
                item = {**item, "arguments": arguments}
                function = item.get("function")
                if isinstance(function, Mapping):
                    item["function"] = {**function, "arguments": arguments}
        items[index] = item
    return items


def _record_reasoning_meta(meta: Mapping[str, Any], state: ResponsesStreamState) -> None:
    state.reasoning_meta = merge_reasoning_meta(state.reasoning_meta, meta)


def _text_backfill_delta(text: str | None, emitted_text: str) -> str | None:
    if text is None or text == emitted_text or emitted_text.endswith(text):
        return None
    if not emitted_text:
        return text
    if text.startswith(emitted_text):
        return text[len(emitted_text) :] or None
    overlap = _suffix_prefix_overlap(emitted_text, text)
    if overlap <= 0:
        return None
    return text[overlap:] or None


def _suffix_prefix_overlap(left: str, right: str) -> int:
    max_overlap = min(len(left), len(right))
    for overlap in range(max_overlap, 0, -1):
        if left.endswith(right[:overlap]):
            return overlap
    return 0


def _responses_finish_reason(
    response: Mapping[str, Any],
    state: ResponsesStreamState | None = None,
) -> TerminalOutcome:
    return responses_terminal_outcome(
        response,
        has_tool_calls=state is not None and bool(state.tool_calls),
        has_incomplete_calls=state is not None and bool(state.incomplete_calls),
    )


def _responses_error_message(event_data: Mapping[str, Any]) -> str:
    payload = _responses_error_payload(event_data)
    error = payload.get("error")
    if isinstance(error, Mapping):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    message = payload.get("message")
    if isinstance(message, str) and message:
        return message
    return "Responses request failed"


def classify_responses_error(
    event_data: Mapping[str, Any],
    *,
    on_error_status: HttpErrorStatusHandler | None = None,
    classify_rejection: RejectionClassifier | None = None,
    lenient_unknown: bool = False,
    rejected_requests_fatal: bool = False,
    display_timezone: tzinfo = UTC,
) -> ProviderError:
    """Map exact Responses error facts into vBot's shared recovery taxonomy.

    A WebSocket error frame carries the HTTP ``status`` and ``headers`` its
    request would have received; the status classifies like a numeric code and
    the headers report the wait like HTTP response headers. A reached usage
    limit classifies by its reported reset (:func:`usage_limit_error`); an
    exhausted quota stays fatal whatever its status. The raised message embeds
    the error facts as trailing JSON, so code and status survive into persisted
    Run failures.
    """

    payload = _responses_error_payload(event_data)
    error = payload.get("error")
    error_mapping = error if isinstance(error, Mapping) else {}
    facts = _responses_error_facts(payload, error_mapping)
    status = _error_status(payload)
    detail = in_band_error_text(None, facts)
    if status is not None and on_error_status is not None:
        headers = _frame_headers(event_data.get("headers"))
        headers.update(_frame_headers(error_mapping.get("headers")))
        on_error_status(status, detail, httpx.Headers(headers, encoding="utf-8"))
    if status == 413:
        # A gateway can deliver the request-size rejection after the upgrade.
        classify_http_status(status, idempotent=False, detail=detail)
    reported_wait = _reported_wait(event_data, error_mapping, status)
    usage_limit = usage_limit_error(
        error_mapping,
        detail,
        reported_wait=reported_wait,
        display_timezone=display_timezone,
    )
    if usage_limit is not None:
        if status is not None:
            usage_limit.status_code = status
        return usage_limit
    error_type = _first_non_empty_string(
        payload.get("error_type"),
        error_mapping.get("error_type"),
        _metadata_error_type(error_mapping),
        _metadata_error_type(payload),
    )
    code: Any = error_mapping.get("code")
    if code is None:
        code = payload.get("code")
    classifier = (
        exhausted_quota_code(error_mapping)
        or error_type
        or (_non_empty_string_or_none(code) if isinstance(code, str) else None)
    )
    numeric_code = code if _is_integer(code) else status
    availability = error_mapping.get("availability", payload.get("availability"))
    rejected_request = (
        rejected_requests_fatal
        and status is not None
        and 400 <= status < 500
        and status not in _WAIT_CLIENT_STATUSES
    )
    classified = classify_in_band_error_type(
        in_band_error_text(_responses_error_message(event_data), facts),
        classifier=classifier,
        numeric_code=numeric_code,
        availability=availability if isinstance(availability, Mapping) else None,
        lenient_unknown=lenient_unknown and not rejected_request,
        classify_rejection=classify_rejection,
    )
    if classified.retryable and classified.retry_after is None:
        classified.retry_after = reported_wait
    if status is not None and 400 <= status <= 599:
        classified.status_code = status
    return classified


def _reported_wait(
    event_data: Mapping[str, Any], error_mapping: Mapping[str, Any], status: int | None
) -> float | None:
    """The wait an error frame's headers report, read like HTTP response headers.

    OpenAI's Codex client reads ``error.headers`` before the frame's top-level
    ``headers`` (``codex-api/src/endpoint/responses_websocket.rs``, read
    2026-10-19).
    """

    for container in (error_mapping, event_data):
        headers = _frame_headers(container.get("headers"))
        if not headers:
            continue
        wait = (
            parse_rate_limit_retry_after(headers) if status == 429 else parse_retry_after(headers)
        )
        if wait is not None:
            return wait
    return None


def _frame_headers(raw: Any) -> dict[str, str]:
    """Lowercase-keyed header strings from a frame's JSON ``headers`` object."""

    if not isinstance(raw, Mapping):
        return {}
    headers: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str):
            continue
        if isinstance(value, bool):
            headers[name.lower()] = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            headers[name.lower()] = str(value)
    return headers


# Client-error statuses that ask the caller to wait rather than reject the request.
_WAIT_CLIENT_STATUSES = frozenset({408, 429})

# Envelope fields that describe the error itself. A failed response's
# instructions, output and Usage, or a WebSocket frame's headers (top-level or
# under ``error``), stay out of the persisted error text.
_ERROR_FACT_FIELDS = (
    "type",
    "status",
    "status_code",
    "code",
    "message",
    "param",
    "error_type",
    "metadata",
    "availability",
)


def _responses_error_facts(
    payload: Mapping[str, Any], error_mapping: Mapping[str, Any]
) -> dict[str, Any]:
    facts = {name: payload[name] for name in _ERROR_FACT_FIELDS if name in payload}
    if error_mapping:
        facts["error"] = {name: value for name, value in error_mapping.items() if name != "headers"}
    return facts


def _error_status(payload: Mapping[str, Any]) -> int | None:
    # A failed response's lifecycle status ("failed") is not its HTTP status.
    status = payload.get("status")
    if not _is_integer(status):
        status = payload.get("status_code")
    return status if _is_integer(status) else None


def _metadata_error_type(container: Mapping[str, Any]) -> Any:
    metadata = container.get("metadata")
    return metadata.get("error_type") if isinstance(metadata, Mapping) else None


def _first_non_empty_string(*values: Any) -> str | None:
    for value in values:
        text = _non_empty_string_or_none(value)
        if text is not None:
            return text
    return None


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _responses_error_payload(event_data: Mapping[str, Any]) -> Mapping[str, Any]:
    response = event_data.get("response")
    return response if isinstance(response, Mapping) else event_data
