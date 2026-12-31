"""Accumulate one Responses stream by output position, reasoning section and Tool Call."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, tzinfo
from io import StringIO
from typing import Any

from core.providers._responses_output import (
    _assistant_projection,
    _message_output_text_parts,
    responses_terminal_outcome,
)
from core.providers._responses_values import (
    _is_integer,
    _non_empty_string_or_none,
    _response_output_from_meta,
)
from core.providers.adapter import TerminalOutcome, normalize_tool_call_candidates
from core.providers.errors import RejectionClassifier
from core.providers.http import HttpErrorStatusHandler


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
    last_text_item: int | None = None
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
        if self.summary_sections:
            result["reasoning_summary"] = [
                text.getvalue() for _, text in self.summary_sections.values()
            ]
        if self.usage is not None:
            result["usage"] = dict(self.usage)
        if self.completed_response is not None:
            result["terminal_outcome"] = _responses_finish_reason(
                self.completed_response,
                self,
            )
        phase, answer = _assistant_projection(
            _response_output_from_meta(self.reasoning_meta), result.get("terminal_outcome")
        )
        if phase is not None:
            result["phase"] = phase
        if answer is not None:
            result["content"] = answer
        return result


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
    index = key[0] if key[0] is not None else state.unindexed_text_position
    previous = state.last_text_item
    if (
        previous is not None
        and index != previous
        and state.output_items_by_index.get(previous, {}).get("phase") == "commentary"
    ):
        delta["starts_message"] = True
    state.last_text_item = index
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


def _responses_finish_reason(
    response: Mapping[str, Any],
    state: ResponsesStreamState | None = None,
) -> TerminalOutcome:
    return responses_terminal_outcome(
        response,
        has_tool_calls=state is not None and bool(state.tool_calls),
        has_incomplete_calls=state is not None and bool(state.incomplete_calls),
    )
