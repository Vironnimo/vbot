"""Conversation read projection shared by every interactive Accessor.

History and a live Run use the same semantic reducer. The adapter here gives
persisted records their canonical Run identity; rendering is left to clients.
"""

from __future__ import annotations

import copy
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from core.runs import RunTimeline

JsonObject = dict[str, Any]


def _record_key(message: JsonObject) -> str:
    sequence = message.get("history_sequence")
    return f"record-{sequence}" if isinstance(sequence, int) else str(message["id"])


# Display records that form their own row outside a Run, by role: their id prefix.
_DISPLAY_ROWS = {
    "goal_event": "goal",
    "subagent_message": "subagent-message",
    "widget_state": "widget-state",
}


def history_timeline(
    messages: Sequence[JsonObject],
    *,
    run_statuses: Mapping[str, str] | None = None,
    fork_point: int = 0,
) -> list[JsonObject]:
    """Project complete Run segments from public Session History records."""
    if not fork_point:
        return _history_segment(messages, run_statuses)
    # A fork never continues an inherited Run. Fold the two sides separately
    # so even rows held until the Run ends stay on the correct side.
    boundary = bisect_left(
        messages, fork_point, key=lambda message: message.get("history_sequence", fork_point)
    )
    inherited = _history_segment(messages[:boundary], run_statuses)
    for item in inherited:
        item["inherited"] = True
    inherited.extend(_history_segment(messages[boundary:], run_statuses))
    return inherited


def _history_segment(
    messages: Sequence[JsonObject], run_statuses: Mapping[str, str] | None
) -> list[JsonObject]:
    items: list[JsonObject] = []
    run: RunTimeline | None = None
    # Goal changes and Sub-Agent messages outside a Run that land between its
    # records, such as a `/goal pause` while it works, follow that Run instead
    # of splitting it.
    held: list[JsonObject] = []

    def flush() -> None:
        nonlocal run
        if run is not None:
            run.finish_history(run_statuses.get(run.run_id) if run_statuses else None)
            # This fold is discarded: its elements need no isolating copies.
            items.extend(
                item
                for item in run.snapshot(isolated=False)
                if item["type"] != "assistant_run"
                or item.get("items")
                or item.get("status") in {"cancelled", "interrupted", "failed"}
            )
            run = None
        items.extend(held)
        held.clear()

    for index, message in enumerate(messages):
        role = message.get("role")
        record_key = _record_key(message)
        if message.get("external_history") is not None:
            flush()
            imported_message = copy.deepcopy(message)
            imported_message["external_history"].pop("raw", None)
            items.append(
                {
                    "id": f"external-{record_key}",
                    "type": "external_history",
                    "timestamp": message.get("timestamp"),
                    "message": imported_message,
                }
            )
            continue
        run_id = message.get("history_run_id") or message.get("run_id")
        if not run_id and run is not None and role in {"assistant", "tool", "run_summary"}:
            run_id = run.run_id
        # History can contain a standalone clear between records of the
        # same Run. Place it there even if it predates live delivery.
        if (
            role == "goal_event"
            and not run_id
            and message.get("event") == "cleared"
            and run is not None
            and "runSummaryMessage" not in run.run
            and index + 1 < len(messages)
        ):
            following = messages[index + 1]
            if (following.get("history_run_id") or following.get("run_id")) == run.run_id:
                run_id = run.run_id
        if role in _DISPLAY_ROWS and not run_id:
            row = {
                "id": f"{_DISPLAY_ROWS[role]}-{message['id']}",
                "type": role,
                "timestamp": message.get("timestamp"),
                "message": copy.deepcopy(message),
            }
            if run is None:
                items.append(row)
            else:
                held.append(row)
            continue
        if run is not None and run.run_id != run_id:
            flush()
        if role in {"note", "history_edit", "system"}:
            continue
        if role == "agent_takeover":
            flush()
            items.append(
                {
                    "id": f"takeover-{record_key}",
                    "type": "takeover_separator",
                    "timestamp": message.get("timestamp"),
                    "message": copy.deepcopy(message),
                }
            )
            continue
        if not run_id:
            if role == "compaction_checkpoint":
                items.append(
                    {
                        "id": f"compaction-{record_key}",
                        "type": "compaction_separator",
                        "timestamp": message.get("timestamp"),
                        "message": copy.deepcopy(message),
                        "durationMs": (message.get("usage") or {}).get("compaction_duration_ms"),
                    }
                )
                continue
            previous_role = (items[-1].get("message") or {}).get("role") if items else None
            if role == "assistant" and (
                message.get("tool_calls") or previous_role in {"user", "assistant"}
            ):
                run_id = f"message-{record_key}"
            else:
                items.append(
                    {
                        "id": f"message-{record_key}",
                        "type": "message",
                        "message": copy.deepcopy(message),
                    }
                )
                continue
        if run is None:
            run = RunTimeline(str(run_id), timestamp=message.get("timestamp"), history=True)
        event: JsonObject = {
            "run_id": run.run_id,
            "sequence": 0,
            "timestamp": message.get("timestamp"),
            "payload": {"message": message},
        }
        if role == "user":
            event["type"] = "user_message_persisted"
        elif role == "assistant":
            event["type"] = "assistant_output"
        elif role == "tool":
            event.update(type="tool_call_result", payload=_tool_result_payload(message))
        elif role == "error":
            event["type"] = "error_message_persisted"
        elif role == "model_fallback":
            event.update(type="model_fallback_activated", payload=message)
        elif role == "goal_event":
            event.update(type="goal_event_recorded", payload=message)
        elif role == "subagent_message":
            event.update(type="subagent_message_recorded", payload=message)
        elif role == "widget_state":
            event.update(type="widget_state_recorded", payload=message)
        elif role == "compaction_checkpoint":
            event["type"] = "compaction_completed"
        elif role == "run_summary":
            event.update(type=f"run_{message.get('status', 'completed')}", payload=message)
            run.run["runSummaryMessage"] = copy.deepcopy(message)
        else:
            flush()
            items.append(
                {
                    "id": f"message-{record_key}",
                    "type": "message",
                    "runId": run_id,
                    "run_id": run_id,
                    "message": copy.deepcopy(message),
                }
            )
            continue
        run.apply(event)
    flush()
    return items


def history_tool_call(
    messages: Iterable[JsonObject], run_id: str, tool_id: str
) -> JsonObject | None:
    """Resolve a row of one exact Run from its ordered Tool records.

    Arguments and content may be storage keys. The same occurrence logic
    identifies the row before Sessions reads the selected values.
    """
    run = RunTimeline(run_id, history=True)
    for message in messages:
        role = message["role"]
        if message.get("external_history") is not None or role == "agent_takeover":
            if (raw := run.raw_tool_call(tool_id)) is not None:
                return raw
            run = RunTimeline(run_id, history=True)
        elif role == "assistant":
            run.apply_history_tools({"type": "assistant_output", "payload": {"message": message}})
        elif role == "tool":
            run.apply_history_tools(
                {"type": "tool_call_result", "payload": _tool_result_payload(message)}
            )
    return run.raw_tool_call(tool_id)


def _tool_result_payload(message: JsonObject) -> JsonObject:
    return {
        "message": message,
        "result": message.get("content"),
        "tool_call": {"id": message.get("tool_call_id"), "name": message.get("name")},
        "display": message.get("tool_display"),
        "timing": message.get("timing"),
    }
