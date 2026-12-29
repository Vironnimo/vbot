"""Chat Completions streaming deltas and stable Tool Call slots."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import StringIO
from typing import Any

from core.providers._chat_completions_constants import (
    _OPENAI_STREAM_REASONING_DETAILS_STATE_KEY,
    _OPENAI_STREAM_REASONING_FIELD_SEEN_STATE_KEY,
    _OPENAI_STREAM_REASONING_FIELDS_STATE_KEY,
    _OPENAI_TOOL_CALL_INDEX_IDS_STATE_KEY,
    _OPENAI_TOOL_CALL_NAMES_STATE_KEY,
    OPENAI_REASONING_KEYS,
)
from core.providers._chat_completions_wire import (
    _chat_content_chunk_text,
    _extract_openai_reasoning_meta,
    _extract_stream_usage,
    _find_openai_reasoning,
    _normalize_openai_finish_reason,
    _openai_choice,
    _openai_transport_failure,
)
from core.providers._tool_calls import defer_tool_calls
from core.providers.adapter import TOOL_CALL_REJECTION_FIELD, build_tool_call_rejection
from core.providers.errors import (
    NetworkError,
    ProviderError,
    classify_in_band_provider_error,
)
from core.utils.tokens import (
    continues_reasoning_text_block,
)

_PLAIN_TEXT_KEYS = frozenset({"type", "text"})
_PLAIN_THINKING_KEYS = frozenset({"type", "thinking"})
_CLOSED_THINKING_KEYS = frozenset({"type", "thinking", "closed"})


def _openai_stream_error(chunk: dict[str, Any]) -> ProviderError | NetworkError | None:
    error = chunk.get("error")
    if isinstance(error, dict):
        return classify_in_band_provider_error(error)
    if error is not None:
        return ProviderError(f"Provider stream error: {error}", retryable=False)
    choice = _openai_choice(chunk)
    return _openai_transport_failure(
        choice.get("finish_reason"), choice.get("native_finish_reason")
    )


def _partial_stream_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
    """Keep the last text and Usage for Chat's interrupted-answer recovery.

    An error can share a frame with the first answer delta. Deliver it before
    raising the original error, without a successful finish or executable Tool.
    """
    delta = _openai_choice(chunk).get("delta")
    partial: dict[str, Any] = {"usage": chunk.get("usage"), "timings": chunk.get("timings")}
    if isinstance(delta, dict):
        partial["choices"] = [{"delta": {k: v for k, v in delta.items() if k != "tool_calls"}}]
    return partial


def _normalize_openai_stream_chunk(
    chunk: dict[str, Any],
    tool_call_slots: set[int],
    *,
    normalization_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    normalized_deltas: list[dict[str, Any]] = []
    state = normalization_state if normalization_state is not None else {}
    if choice := _openai_choice(chunk):
        delta = choice.get("delta", {})
        if isinstance(delta, dict):
            normalized_deltas = _normalize_openai_message_delta(
                delta,
                tool_call_slots,
                normalization_state=state,
            )

        finish_reason = choice.get("finish_reason")
        if finish_reason is not None:
            normalized_deltas.extend(flush_reasoning_details(state))
            # A structured argument is a whole value, never a fragment to
            # append to streamed JSON. Only use it when this slot received
            # no argument text. Wait for the terminal outcome before dispatch.
            for slot, arguments in state.pop("argument_snapshots", {}).items():
                if arguments is not None:
                    normalized_deltas.append(
                        {
                            "type": "tool_call_delta",
                            "slot": slot,
                            "name_delta": "",
                            "arguments_delta": arguments,
                            "streamed": False,
                        }
                    )
            if tool_call_slots:
                defer_tool_calls(normalized_deltas)
            if state.get("has_typed_content") and state.get("content_chunks"):
                normalized_deltas.append(
                    {
                        "type": "reasoning_meta",
                        "reasoning_meta": {
                            "content_chunks": _replay_content_chunks(state["content_chunks"])
                        },
                    }
                )
            normalized_deltas.append(
                {
                    "type": "finish",
                    "reason": _normalize_openai_finish_reason(
                        finish_reason,
                        has_tool_calls=bool(tool_call_slots),
                    ),
                }
            )

    # OpenAI streaming includes usage only in the final chunk when
    # stream_options.include_usage is set. Extract token usage when present.
    usage_delta = _extract_stream_usage(chunk)
    if usage_delta is not None:
        normalized_deltas.append(usage_delta)

    return normalized_deltas


def _normalize_openai_message_delta(
    delta: dict[str, Any],
    tool_call_slots: set[int],
    *,
    normalization_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    normalized_deltas: list[dict[str, Any]] = []
    state = normalization_state if normalization_state is not None else {}
    content = delta.get("content")
    if isinstance(content, str) and content:
        normalized_deltas.append({"type": "content_delta", "text": content})
        # A later typed block may need to replay this prefix exactly.
        _append_fragment(state.setdefault("content_chunks", []), "text", content)
    elif isinstance(content, list):
        state["has_typed_content"] = True
        chunks = state.setdefault("content_chunks", [])
        for item in content:
            if not isinstance(item, dict):
                continue
            if fragment := _plain_content_fragment(item):
                fragment_kind, text = fragment
                _append_fragment(chunks, fragment_kind, text)
            else:
                chunks.append(dict(item))
                text = _chat_content_chunk_text(item)
            if text:
                match item.get("type"):
                    case "text" | "refusal":
                        normalized_deltas.append({"type": "content_delta", "text": text})
                    case "thinking":
                        normalized_deltas.append({"type": "reasoning_delta", "text": text})

    fields = state.get(_OPENAI_STREAM_REASONING_FIELDS_STATE_KEY, OPENAI_REASONING_KEYS)
    # Most packets carry only content. A custom profile can read that field as Reasoning.
    if content is not None and len(delta) == 1 and "content" not in fields:
        return normalized_deltas

    refusal = delta.get("refusal")
    if isinstance(refusal, str) and refusal:
        normalized_deltas.append({"type": "content_delta", "text": refusal})
        state.setdefault("content_chunks", []).append({"type": "refusal", "refusal": refusal})

    found = _find_openai_reasoning(delta, fields)
    if found is not None:
        state.setdefault(_OPENAI_STREAM_REASONING_FIELD_SEEN_STATE_KEY, found[0])
        reasoning = {"type": "reasoning_delta", "text": found[1]}
        if found[0] == "reasoning_content" and isinstance(content, str) and content:
            # DeepSeek defines reasoning_content as preceding the answer. Reversing
            # them in a shared delta makes Chat recover an already complete answer.
            normalized_deltas.insert(0, reasoning)
        else:
            normalized_deltas.append(reasoning)

    # Typed content is emitted as one complete replay payload at finish.
    reasoning_meta = _extract_openai_reasoning_meta(delta, include_content_chunks=False)
    if reasoning_meta:
        normalized_deltas.append(_reasoning_meta_delta(reasoning_meta, normalization_state))

    if delta.get("tool_calls"):
        chunks = state.get("content_chunks")
        if chunks and chunks[-1] is not None:
            chunks.append(None)
        normalized_deltas.extend(flush_reasoning_details(state))
        normalized_deltas.extend(
            _normalize_openai_tool_call_deltas(
                delta,
                tool_call_slots,
                normalization_state=normalization_state,
            )
        )
    return normalized_deltas


def _plain_text_fragment(chunk: Any) -> str | None:
    if isinstance(chunk, dict) and chunk.get("type") == "text" and chunk.keys() == _PLAIN_TEXT_KEYS:
        text = chunk["text"]
        if isinstance(text, str):
            return text
    return None


def _plain_content_fragment(chunk: dict[str, Any]) -> tuple[str, str] | None:
    if chunk.get("type") == "thinking":
        if chunk.keys() == _PLAIN_THINKING_KEYS:
            kind = "thinking"
        elif chunk.keys() == _CLOSED_THINKING_KEYS and chunk["closed"] is True:
            # Mistral documents this as a prefix flag. Replay uses complete
            # Assistant turns, and Zen also sends the flag on text fragments.
            kind = "closed_thinking"
        else:
            return None
        thinking = chunk["thinking"]
        if isinstance(thinking, list) and len(thinking) == 1:
            text = _plain_text_fragment(thinking[0])
            if text is not None:
                return kind, text
        return None
    text = _plain_text_fragment(chunk)
    return ("text", text) if text is not None else None


@dataclass(slots=True)
class _TextBuffer:
    kind: str
    text: StringIO = field(default_factory=StringIO)


type _ContentChunk = dict[str, Any] | _TextBuffer | None


def _append_fragment(chunks: list[_ContentChunk], kind: str, text: str) -> None:
    """Join adjacent plain fragments without retaining a wire object per token."""
    last = chunks[-1] if chunks else None
    if not isinstance(last, _TextBuffer) or last.kind != kind:
        last = _TextBuffer(kind)
        chunks.append(last)
    last.text.write(text)


def _replay_content_chunks(chunks: list[_ContentChunk]) -> list[dict[str, Any]]:
    """Snapshot the stream for replay. ``None`` marks a separate Tool-call delta."""
    replay: list[dict[str, Any]] = []
    for chunk in chunks:
        if isinstance(chunk, _TextBuffer):
            text = {"type": "text", "text": chunk.text.getvalue()}
            if chunk.kind == "text":
                replay.append(text)
            else:
                thinking: dict[str, Any] = {"type": "thinking", "thinking": [text]}
                if chunk.kind == "closed_thinking":
                    thinking["closed"] = True
                replay.append(thinking)
        elif isinstance(chunk, dict):
            replay.append(dict(chunk))
    return replay


def _normalize_openai_tool_call_deltas(
    delta: dict[str, Any],
    tool_call_slots: set[int],
    *,
    normalization_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    raw_tool_calls = delta.get("tool_calls")
    if not isinstance(raw_tool_calls, list):
        return []

    normalized_deltas: list[dict[str, Any]] = []
    for position, raw_tool_call in enumerate(raw_tool_calls):
        if not isinstance(raw_tool_call, dict):
            continue
        tool_call_index = _openai_tool_call_index(raw_tool_call, position)
        provider_id = raw_tool_call.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            provider_id = None
        tool_call_index = _redirect_reused_tool_call_index(
            tool_call_index,
            provider_id,
            tool_call_slots,
            normalization_state,
        )
        tool_call_slots.add(tool_call_index)
        function = raw_tool_call.get("function", {})
        if not isinstance(function, dict):
            function = {}
        name_delta = function.get("name")
        arguments_delta = function.get("arguments")
        if not isinstance(name_delta, str):
            name_delta = ""
        name_delta = _unseen_tool_name_suffix(tool_call_index, name_delta, normalization_state)
        normalized_delta: dict[str, Any] = {
            "type": "tool_call_delta",
            "slot": tool_call_index,
            "name_delta": name_delta,
            "arguments_delta": arguments_delta if isinstance(arguments_delta, str) else "",
        }
        if normalization_state is not None and arguments_delta is not None:
            _track_argument_snapshot(
                tool_call_index, arguments_delta, normalization_state, normalized_delta
            )
        if provider_id is not None:
            normalized_delta["id"] = provider_id
        normalized_deltas.append(normalized_delta)
    return normalized_deltas


def _track_argument_snapshot(
    slot: int, arguments: Any, state: dict[str, Any], delta: dict[str, Any]
) -> None:
    """Keep one unambiguous structured value per slot without duplicating JSON text."""
    snapshots = state.setdefault("argument_snapshots", {})
    if isinstance(arguments, str):
        if arguments:
            snapshots[slot] = None
        return
    if arguments == {}:
        return  # An initial empty object can precede the actual arguments.
    encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    previous = snapshots.setdefault(slot, encoded)
    if previous is None or previous == encoded:
        return
    snapshots[slot] = None
    delta[TOOL_CALL_REJECTION_FIELD] = build_tool_call_rejection(
        code="malformed_tool_arguments",
        message=(
            "This Tool call did not run. It arrived with conflicting arguments. "
            "Send it again with one JSON object."
        ),
        name=state.get(_OPENAI_TOOL_CALL_NAMES_STATE_KEY, {}).get(slot),
        arguments=[previous, encoded],
    )


def _unseen_tool_name_suffix(
    slot: int,
    name_delta: str,
    normalization_state: dict[str, Any] | None,
) -> str:
    """Return only the unseen part of a streamed Tool name for one slot.

    OpenAI sends ``function.name`` once per Call, but a compatible server may
    repeat the whole name on later fragments of the same Call. A name fragment
    that starts with everything already emitted for the slot is such a
    snapshot. Arguments get no such treatment: they are true deltas whose
    repeated bytes are meaningful, and Chat appends every emitted delta
    verbatim. Requires per-stream ``normalization_state``.
    """

    if not name_delta or normalization_state is None:
        return name_delta
    names = normalization_state.setdefault(_OPENAI_TOOL_CALL_NAMES_STATE_KEY, {})
    emitted = names.get(slot, "")
    if emitted and name_delta.startswith(emitted):
        names[slot] = name_delta
        return name_delta[len(emitted) :]
    names[slot] = emitted + name_delta
    return name_delta


def _openai_tool_call_index(raw_tool_call: dict[str, Any], position: int) -> int:
    index = raw_tool_call.get("index")
    return index if type(index) is int and index >= 0 else position


@dataclass
class _ToolCallIndexState:
    active_slot: int
    active_id: str | None = None
    slots_by_id: dict[str, int] = field(default_factory=dict)


def _redirect_reused_tool_call_index(
    raw_index: int,
    provider_id: str | None,
    tool_call_slots: set[int],
    normalization_state: dict[str, Any] | None,
) -> int:
    """Return the accumulator slot for a raw wire Tool-call index.

    Ollama-compatible endpoints may reuse one index (typically ``0``) for every
    Tool Call in a parallel batch, distinguishing the calls only by ``id``. A
    same-index delta carrying a new id therefore starts a new call; a returning
    id resumes its original slot. Every allocation checks occupied slots so a
    later native index cannot collide with an earlier virtual one. An id-less
    fragment keeps its raw index's active slot, including before a late id.
    Requires per-stream ``normalization_state``; without it the raw index wins.
    """

    if normalization_state is None:
        return raw_index
    tracked = normalization_state.get(_OPENAI_TOOL_CALL_INDEX_IDS_STATE_KEY)
    if not isinstance(tracked, dict):
        tracked = {}
        normalization_state[_OPENAI_TOOL_CALL_INDEX_IDS_STATE_KEY] = tracked
    entry = tracked.get(raw_index)
    if not isinstance(entry, _ToolCallIndexState):
        slot = raw_index if raw_index not in tool_call_slots else max(tool_call_slots) + 1
        entry = _ToolCallIndexState(active_slot=slot)
        tracked[raw_index] = entry
    if provider_id is not None:
        if provider_id in entry.slots_by_id:
            entry.active_slot = entry.slots_by_id[provider_id]
        elif entry.active_id is not None:
            entry.active_slot = max(tool_call_slots, default=raw_index) + 1
        entry.active_id = provider_id
        entry.slots_by_id[provider_id] = entry.active_slot
    return entry.active_slot


@dataclass
class _StreamReasoningDetails:
    items: list[Any] = field(default_factory=list)
    last_batch: list[Any] | None = None
    slots: dict[str, int] = field(default_factory=dict)
    suffix: list[str] = field(default_factory=list)
    needs_snapshot: bool = False

    def finish_text(self) -> None:
        if self.suffix:
            last = self.items[-1]
            self.items[-1] = {**last, "text": last["text"] + "".join(self.suffix)}
            self.suffix.clear()

    def add(self, detail: Any) -> bool:
        if self.items and continues_reasoning_text_block(self.items[-1], detail):
            self.suffix.append(detail["text"])
            return True
        self.finish_text()
        detail_id = detail.get("id") if isinstance(detail, Mapping) else None
        if isinstance(detail_id, str) and detail_id:
            index = self.slots.setdefault(detail_id, len(self.items))
            if index < len(self.items):
                self.items[index] = detail
                return False
        self.items.append(detail)
        return False

    def snapshot(self) -> list[Any]:
        self.needs_snapshot = False
        self.finish_text()
        # Rows are replaced, never mutated, when a later fragment arrives.
        return [dict(detail) if isinstance(detail, Mapping) else detail for detail in self.items]


def _reasoning_meta_delta(
    meta: dict[str, Any],
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    details = meta.get("reasoning_details")
    tracked = state.get(_OPENAI_STREAM_REASONING_DETAILS_STATE_KEY) if state is not None else None
    if state is not None and isinstance(details, list):
        if tracked is None:
            tracked = _StreamReasoningDetails()
            state[_OPENAI_STREAM_REASONING_DETAILS_STATE_KEY] = tracked
        if details:
            tracked.last_batch = details
        only_appends = bool(details)
        for detail in details:
            if not tracked.add(detail):
                only_appends = False
        if only_appends and len(meta) == 1 and not tracked.needs_snapshot:
            return {
                "type": "reasoning_meta",
                "reasoning_meta": {},
                "append_text_to": "reasoning_details",
                "text": details[0]["text"]
                if len(details) == 1
                else "".join(detail["text"] for detail in details),
            }
        meta = {**meta, "reasoning_details": tracked.snapshot()}
    elif tracked is not None:
        if "reasoning_details" in meta:
            # A non-list temporarily replaces the consumer's replay field.
            # A later valid continuation must send the complete list again.
            tracked.needs_snapshot = True
        elif tracked.suffix and not tracked.needs_snapshot:
            meta = {**meta, "reasoning_details": tracked.snapshot()}
    return {"type": "reasoning_meta", "reasoning_meta": meta}


def new_reasoning_details(state: dict[str, Any], details: list[Any]) -> list[Any]:
    """Skip a repeated terminal frame's exact echo of the last batch or snapshot."""
    tracked: _StreamReasoningDetails | None = state.get(_OPENAI_STREAM_REASONING_DETAILS_STATE_KEY)
    if tracked is None or tracked.needs_snapshot:
        return details
    echoed = 0
    for previous in (tracked.last_batch, None if tracked.suffix else tracked.items):
        if previous and len(previous) > echoed and details[: len(previous)] == previous:
            echoed = len(previous)
    return details[echoed:] if echoed else details


def flush_reasoning_details(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Expose a complete replay snapshot at a Tool, finish or EOF boundary."""
    tracked = state.get(_OPENAI_STREAM_REASONING_DETAILS_STATE_KEY)
    if tracked is None or not tracked.suffix or tracked.needs_snapshot:
        return []
    return [{"type": "reasoning_meta", "reasoning_meta": {"reasoning_details": tracked.snapshot()}}]
