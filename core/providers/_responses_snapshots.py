"""Reconcile Responses item and terminal snapshots with output already emitted."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.providers._responses_deltas import (
    ResponsesStreamState,
    _output_text_delta,
    _responses_finish_reason,
    _sole_pending_call_index,
    _stream_call,
    _summary_delta,
)
from core.providers._responses_output import (
    _assistant_projection,
    _extract_output_text_parts,
    _extract_reasoning_meta,
    _extract_responses_usage,
    _message_output_text_parts,
    _reasoning_item_parts,
    _reasoning_text,
)
from core.providers._responses_values import (
    _function_call_arguments,
    _function_call_name,
    _joined_or_none,
    _non_empty_string_or_none,
    _response_output_items,
    _serialize_tool_arguments,
)
from core.providers.adapter import TERMINAL_OUTCOME_STOP
from core.providers.reasoning import merge_reasoning_meta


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
    # A missing earlier part cannot be appended to later text. Only a
    # successful terminal snapshot covering every streamed part can replace
    # the provisional text at finish.
    correction = (
        content
        if content
        and completed_output_items
        and not content.startswith(emitted)
        and len(content) >= len(emitted)
        and _responses_finish_reason(response, state) == TERMINAL_OUTCOME_STOP
        and _covers_streamed_text(completed_output_items, state)
        else None
    )
    before_completion = state.output_items_by_index
    if completed_output_items:
        state.output_items_by_index = {
            output_index: dict(item) for output_index, item in enumerate(output_items)
        }
    deltas.extend(_snapshot_reasoning_deltas(state, before_completion=before_completion))
    # With empty terminal output, retained items can cover just a prefix
    # followed by delta-only text. A repeated prefix is already accounted for.
    if correction is not None:
        state.emitted_output_text.seek(0)
        state.emitted_output_text.write(correction)
    elif (
        content
        and not emitted.startswith(content)
        and (content_backfill := _text_backfill_delta(content, emitted))
    ):
        state.emitted_output_text.write(content_backfill)
        deltas.extend(_missing_output_deltas(output_items, content, content_backfill))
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
    outcome = _responses_finish_reason(response, state)
    finish: dict[str, Any] = {"type": "finish", "reason": outcome}
    phase, answer = _assistant_projection(output_items, outcome)
    if phase == "commentary" or answer is not None:
        # An earlier empty or unfinished final item cannot promote a draft.
        finish["phase"] = phase
    if answer is not None:
        finish["final_answer"] = answer
    elif correction is not None:
        finish["final_answer"] = correction
    deltas.append(finish)
    return deltas


def _covers_streamed_text(items: list[Mapping[str, Any]], state: ResponsesStreamState) -> bool:
    """Prove that each emitted section belongs to this complete, ordered answer."""
    if state.text_before_item:
        return False
    for item in items:
        if item.get("type") == "message" and (
            item.get("status", "completed") != "completed"
            or item.get("role", "assistant") != "assistant"
            or item.get("phase") == "commentary"
        ):
            return False
    for (index, part), section in state.output_sections.items():
        if index is None or index >= len(items):
            return False
        item = items[index]
        prior_id = state.output_items_by_index.get(index, {}).get("id")
        if item.get("type") != "message" or (prior_id and prior_id != item.get("id")):
            return False
        content = item.get("content")
        if isinstance(content, list):
            content = content[part : part + 1]
        elif part:
            return False
        if not "".join(_message_output_text_parts(content)).startswith(section.getvalue()):
            return False
    return True


def _failed_output_deltas(
    response: Mapping[str, Any], state: ResponsesStreamState
) -> list[dict[str, Any]]:
    """Extend a partial answer only with confirmed text, never Tool Calls or a finish."""
    items = [
        item
        for item in _response_output_items(response.get("output"))
        if item.get("type") == "message"
        and item.get("role", "assistant") == "assistant"
        and item.get("status") == "completed"
    ]
    text = "".join(_extract_output_text_parts(items))
    emitted = state.emitted_output_text.getvalue()
    if not text.startswith(emitted) or len(text) == len(emitted):
        return []
    suffix = text[len(emitted) :]
    state.emitted_output_text.write(suffix)
    return _missing_output_deltas(items, text, suffix)


def _missing_output_deltas(
    items: list[Mapping[str, Any]], content: str, suffix: str
) -> list[dict[str, Any]]:
    """A terminal snapshot can supply the end of a comment and the answer together."""
    deltas: list[dict[str, Any]] = []
    start = len(content) - len(suffix)
    boundaries = []
    if any(item.get("phase") == "commentary" for item in items):
        offset = 0
        for item in items:
            offset += sum(map(len, _extract_output_text_parts([item])))
            if item.get("phase") == "commentary" and start <= offset < len(content):
                boundaries.append(offset)
    starts_message = False
    for end in [*boundaries, len(content)]:
        if end > start:
            delta: dict[str, Any] = {
                "type": "content_delta",
                "text": content[start:end],
                "streamed": False,
            }
            if starts_message:
                delta["starts_message"] = True
            deltas.append(delta)
        starts_message = end > 0
        start = end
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
