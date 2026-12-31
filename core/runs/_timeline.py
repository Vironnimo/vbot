"""The semantic, disposable projection of one Run's visible events.

The Run folds events here before its bounded replay window drops them. This is
not another event log: text is accumulated once, Tool rows retain their latest
facts, and only presentation-relevant boundary events survive. Sessions remain
the durable source after the Run releases this projection.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from core.runs._timeline_calls import ToolRows
from core.runs._timeline_rows import TimelineRows
from core.runs._timeline_text import TextRows

JsonObject = dict[str, Any]
_TERMINAL = {"completed", "cancelled", "failed", "interrupted"}
_DISPLAY_NOTES = {
    "goal_event_recorded": ("goal_event", "goal"),
    "subagent_message_recorded": ("subagent_message", "subagent-message"),
    "widget_state_recorded": ("widget_state", "widget-state"),
}
SILENT_ANSWER = "[SILENT]"


def is_silent_answer(text: object) -> bool:
    """Whether an Assistant answer is the silent ending, which no one is shown.

    The answer stays in the Session for the Model; only its presentation is
    dropped: the transcript, Channel replies, unread notices and forwarding.
    """
    return isinstance(text, str) and text.strip() == SILENT_ANSWER


def _hidden(child: JsonObject) -> bool:
    """A silent answer row, or a streaming one that can still become one."""
    if child["type"] != "assistant_output":
        return False
    content = child.get("content")
    if not isinstance(content, str):
        return False
    if child.get("streaming"):
        started = content.lstrip()
        return bool(started) and SILENT_ANSWER.startswith(started.rstrip())
    return is_silent_answer(content)


class RunTimeline:
    """Fold neutral Run events into keyed conversation elements, without I/O."""

    def __init__(self, run_id: str, *, timestamp: str | None = None, history: bool = False) -> None:
        self.run_id = run_id
        self.sequence = 0
        self.state: JsonObject = {}
        self.before: list[JsonObject] = []
        self.after: list[JsonObject] = []
        self.run: JsonObject = {
            "id": f"assistant-run-{run_id}",
            "type": "assistant_run",
            "runId": run_id,
            "run_id": run_id,
            "source": "history" if history else "live",
            "timestamp": timestamp,
            "startTimestamp": timestamp,
            "endTimestamp": None,
            "status": "running",
            "timing": None,
            "durationMs": None,
            "providerHeartbeat": None,
            "providerRequestStatus": None,
            "iterationCount": None if history else 0,
            "items": [],
        }
        self._rows = TimelineRows(self.run)
        self._text = TextRows(self._rows)
        self._calls = ToolRows(self._rows, history=history)
        self._step_start: int | None = None
        self._awaiting_commit = False
        self._pending_checkpoint: JsonObject | None = None
        self._has_input = False
        self._snapshot: list[JsonObject] | None = None
        self._child_snapshots: dict[str, JsonObject] = {}
        self._before_snapshot: list[JsonObject] | None = None
        self._after_snapshot: list[JsonObject] | None = None
        self._append_child: JsonObject | None = None
        self._append_start = 0
        self._tool_stream: tuple[JsonObject, str, int] | None = None
        self._message_deliveries: set[tuple[str, int | str | bytes]] = set()
        self._note_row_ids: set[str] = set()

    @property
    def has_entries(self) -> bool:
        """Whether the Run already has input, work or an error on its timeline."""
        return bool(self.before or self.run["items"] or self.after)

    def snapshot(self, *, isolated: bool = True) -> list[JsonObject]:
        """Return an isolated snapshot; subsequent events cannot mutate it.

        ``isolated=False`` returns the projection's own elements instead of
        copies, for a caller that discards this projection, such as a fold of
        durable History.
        """
        if not isolated:
            for child in self.run["items"]:
                self._rows.join_parts(child)
            row = {key: value for key, value in self.run.items() if key != "items"}
            row["items"] = self._calls.ordered_children(
                [child for child in self.run["items"] if not _hidden(child)]
            )
            return [*self.before, row, *self.after]
        if self._snapshot is None:
            children = []
            for child in self.run["items"]:
                child_id = child["id"]
                self._rows.join_parts(child)
                if child_id in self._rows.dirty or child_id not in self._child_snapshots:
                    self._child_snapshots[child_id] = copy.deepcopy(child)
                children.append(self._child_snapshots[child_id])
            self._child_snapshots = {child["id"]: child for child in children}
            self._rows.dirty.clear()
            row = copy.deepcopy({key: value for key, value in self.run.items() if key != "items"})
            row["items"] = self._calls.ordered_children(
                [child for child in children if not _hidden(child)]
            )
            if self._before_snapshot is None:
                self._before_snapshot = copy.deepcopy(self.before)
            if self._after_snapshot is None:
                self._after_snapshot = copy.deepcopy(self.after)
            self._snapshot = [*self._before_snapshot, row, *self._after_snapshot]
        return self._snapshot

    def raw_tool_call(self, child_id: str) -> JsonObject | None:
        """Return the Tool name, complete arguments and result of one row, or None.

        The result is None while the call runs; the arguments are None before
        its start supplied them.
        """
        raw = self._calls.raw_calls.get(child_id)
        if raw is None:
            return None
        return {
            "name": raw.get("name"),
            "arguments": copy.deepcopy(raw.get("arguments")),
            "result": copy.deepcopy(raw.get("result")),
        }

    def tool_first_seen_at(self, call_id: str) -> str | None:
        """When the current Tool row first appeared, including streamed arguments."""
        if self._calls.live_tools is None:
            return None
        key = f"id-{call_id}"
        row = self._calls.live_tools.find(key, key, None, unfinished=True)
        return row.get("timestamp") if row else None

    def append_text_delta(
        self, kind: str, payload: JsonObject, sequence: int, timestamp: str
    ) -> bool:
        """Fold a known append to an established text row without rebuilding an event."""
        child = self._text.active.get(kind)
        assistant_output = kind == "assistant_output_delta"
        if child is None:
            return False
        text = payload.get("content_delta" if assistant_output else "reasoning_delta")
        if not isinstance(text, str) or not text:
            return False
        child_id = child["id"]
        fields = (
            payload.keys() - {"duration_ms"}
            if not assistant_output and type(payload.get("duration_ms")) is int
            else payload.keys()
        )
        if len(fields) != 1:
            if assistant_output or fields != {
                "reasoning_delta",
                "summary_index",
                "summary_text",
            }:
                return False
            # Readers requesting a pure content suffix also need the updated sections.
            self._append_child = None
        elif self._append_child is not child:
            self._append_start = self.sequence
            self._append_child = child
        if not assistant_output:
            self._text.update_reasoning_delta(child, payload, timestamp)
        self.sequence = sequence
        self._snapshot = None
        self._tool_stream = None
        self._rows.dirty.add(child_id)
        self._rows.text_parts.setdefault(child_id, []).append(text)
        return True

    def appended_text_since(self, sequence: int) -> tuple[str, str, str, int | None] | None:
        """Return the text suffix and its latest Reasoning duration, if any."""
        child = self._append_child
        count = self.sequence - sequence
        if child is None or sequence < self._append_start or count <= 0:
            return None
        parts = self._rows.text_parts.get(child["id"])
        if parts is None or len(parts) < count:
            return None
        return child["id"], child["type"], "".join(parts[-count:]), child["durationEstimateMs"]

    def streamed_tool_since(self, sequence: int) -> tuple[str, str, str, JsonObject | None] | None:
        """Return one established Tool row's argument suffix or latest output."""
        interval = self._tool_stream
        if interval is None or not interval[2] <= sequence < self.sequence:
            return None
        child, field, _start = interval
        if field == "output":
            return child["id"], field, child[field], None
        parts = self._rows.argument_parts.get(child["id"])
        count = self.sequence - sequence
        if parts is None or len(parts) < count:
            return None
        return child["id"], field, "".join(parts[-count:]), child["previewArguments"]

    def apply(self, event: JsonObject) -> None:
        """Apply one event. The Run supplies it once, in sequence order."""
        previous_sequence = self.sequence
        previous_tool_stream, self._tool_stream = self._tool_stream, None
        self.sequence = max(self.sequence, int(event.get("sequence") or 0))
        self._snapshot = None
        kind = event.get("type", "")
        self._append_child = None
        if kind not in {"assistant_output_delta", "reasoning_delta"}:
            self._text.active.clear()
        payload = event.get("payload") or {}
        timestamp = event.get("timestamp")
        message = payload.get("message") or {}
        self.run["timestamp"] = self.run.get("timestamp") or timestamp
        self.run["startTimestamp"] = self.run.get("startTimestamp") or timestamp
        for key in (
            "context_usage",
            "session_usage",
            "run_usage",
            "usage",
            "iteration_count",
            "controls",
        ):
            if key in payload:
                self.state[key] = copy.deepcopy(payload[key])
        if kind == "model_step_usage" or (
            kind == "assistant_output" and not message.get("programmatic")
        ):
            from core.chat import output_measurements

            source = message if kind == "assistant_output" else payload
            measurements = output_measurements(
                source.get("usage"),
                model=source.get("model"),
                message_id=source.get("id" if message else "message_id"),
            )
            self.state.update(measurements)
        if "controls" in payload:
            self.state["controls_sequence"] = self.sequence
        if "iteration_count" in payload:
            self.run["iterationCount"] = payload["iteration_count"]
        if "change_stats" in payload:
            self.run["changeStats"] = copy.deepcopy(payload["change_stats"])
        if kind == "run_controls_changed":
            self.state.update(controls=copy.deepcopy(payload), controls_sequence=self.sequence)
        # Chat publishes its final Assistant event before persisting it.
        # Only model_step_usage marks the commit. Other emitters can
        # deliver an already stored Assistant without a Provider request.
        if kind == "provider_request_status" and payload.get("state") == "waiting":
            self._awaiting_commit = True
        elif kind in {"model_step_usage", "model_fallback_activated"}:
            self._step_start = None
            self._awaiting_commit = False
        can_stream_tool = kind == "tool_call_output" or (
            kind == "tool_call_delta"
            and not (self.run["providerHeartbeat"] or self.run["providerRequestStatus"])
        )
        if kind in {
            "reasoning_delta",
            "assistant_output_delta",
            "tool_call_delta",
            "reasoning",
            "assistant_output",
            "tool_call_started",
        }:
            if (
                self._step_start is None
                and (self._awaiting_commit or kind.endswith("_delta"))
                and not (kind == "tool_call_delta" and "display" in payload)
            ):
                self._step_start = len(self.run["items"])
            self.run.update(providerHeartbeat=None, providerRequestStatus=None)

        if kind == "user_message_persisted" and message:
            if self._new_delivery("user", payload):
                self._user(message, event)
        elif kind == "error_message_persisted" and message:
            if self._new_delivery("error", payload):
                self._message(self.after, message)
        elif kind == "run_started":
            self.run["startTimestamp"] = timestamp
            if queue_id := payload.get("queue_item_id"):
                self.run["queueItemId"] = queue_id
        elif kind in {"reasoning_delta", "assistant_output_delta"}:
            self._text.streaming = True
            child_type = "reasoning" if kind == "reasoning_delta" else "assistant_output"
            text = payload.get(
                "reasoning_delta" if child_type == "reasoning" else "content_delta", ""
            )
            self._text.add(child_type, text, event, streaming=True)
        elif kind in {"reasoning", "assistant_output"}:
            if (
                message
                and not message.get("programmatic")
                and self._new_delivery("assistant", payload)
            ):
                self._text.finalize(message, event)
            if kind == "assistant_output":
                if message.get("interrupted"):
                    self._calls.drop_drafts()
                if not message:
                    self._text.add(
                        "assistant_output", payload.get("content", ""), event, streaming=False
                    )
                self._calls.declare(message, event, preview=True)
                if not self._awaiting_commit and not message.get("programmatic"):
                    self._step_start = None
        elif kind in {
            "tool_call_delta",
            "tool_call_started",
            "tool_call_output",
            "tool_call_result",
            "subagent_session_started",
            "speech_playback",
        }:
            tool_stream = self._calls.apply(event, track_stream=can_stream_tool)
            if tool_stream is not None:
                child, field = tool_stream
                start = previous_sequence
                if (
                    previous_tool_stream is not None
                    and previous_tool_stream[0] is child
                    and previous_tool_stream[1] == field
                ):
                    start = previous_tool_stream[2]
                self._tool_stream = child, field, start
        elif kind == "stream_attempt_restarted":
            # An abandoned attempt has no durable output. Executed Tool rows
            # survive; the next attempt gets the same vacated text slots.
            self.run["items"] = [item for item in self.run["items"] if not item.get("streaming")]
            self._rows.reset_attempt_slots()
            self._calls.forget_dropped_calls()
            self._text.streaming = False
            self._step_start = None
        elif kind == "model_fallback_activated":
            self._fallback(event)
        elif kind == "provider_usage_limit_warning":
            self._usage_limit_warning(event)
        elif kind in _DISPLAY_NOTES:
            self._display_note(event)
        elif kind.startswith("compaction_"):
            self._compaction(event)
        elif kind == "provider_heartbeat":
            self.run.update(
                providerRequestStatus=None,
                providerHeartbeat={
                    "idleSeconds": payload.get("idle_seconds"),
                    "timestamp": timestamp,
                },
            )
        elif kind == "provider_request_status":
            self.run.update(
                providerHeartbeat=None,
                providerRequestStatus=None
                if payload.get("state") == "finished"
                else {**payload, "timestamp": timestamp},
            )
        elif kind.removeprefix("run_") in _TERMINAL and kind.startswith("run_"):
            self._finish(payload.get("status") or kind.removeprefix("run_"), event)

    def _new_delivery(self, role: str, payload: JsonObject) -> bool:
        if self.run["source"] == "history":
            return True
        # Reasoning and output can announce the same Message. Chat identifies
        # that delivery by its first event, and a Steer by its Queue item.
        identity = payload.get("message_sequence") or payload.get("queue_item_id")
        if identity is None:
            # Older emitters supply only the public Message. Deduplicate an
            # exact redelivery without retaining a second copy of its body.
            encoded = json.dumps(payload["message"], sort_keys=True, separators=(",", ":"))
            identity = hashlib.sha256(encoded.encode("ascii")).digest()
        key = (role, identity)
        if key in self._message_deliveries:
            return False
        self._message_deliveries.add(key)
        return True

    def _message(self, target: list[JsonObject], message: JsonObject) -> None:
        if target is self.before:
            self._before_snapshot = None
        else:
            self._after_snapshot = None
        target.append(
            {
                "id": self._rows.new_id("message"),
                "type": "message",
                "runId": self.run_id,
                "run_id": self.run_id,
                "message": copy.deepcopy(message),
            }
        )

    def _user(self, message: JsonObject, event: JsonObject) -> None:
        queue_id = (event.get("payload") or {}).get("queue_item_id")
        # A goal or widget-state row of the Run's input precedes its message and
        # keeps it the Run's input.
        if (
            not self._has_input
            and all(item["type"] in {"goal_event", "widget_state"} for item in self.run["items"])
            and not queue_id
        ):
            self._has_input = True
            self._message(self.before, message)
            return
        self.run["items"].append(
            {
                "id": self._rows.new_id("steer"),
                "type": "user_message",
                **({"queueItemId": queue_id} if queue_id else {}),
                "content": message.get("content"),
                "message": copy.deepcopy(message),
                "timestamp": message.get("timestamp"),
            }
        )

    def apply_history_record(self, event: JsonObject) -> frozenset[str]:
        """Identify the child rows this Assistant, Result or checkpoint contributes to.

        History folds have no outstanding live snapshot to invalidate. Each
        event can use the reducer's own changed rows, including updates to
        earlier slots when a Tool result arrives or a call id is reused.
        """
        if self.run["source"] != "history":
            raise ValueError("Only a history fold can track record positions")
        self._rows.dirty.clear()
        self.apply(event)
        return frozenset(self._rows.dirty)

    def apply_history_tools(self, event: JsonObject) -> None:
        """Track durable Tool occurrences for raw lookup without building previews."""
        if event["type"] == "assistant_output":
            self._calls.declare(event["payload"]["message"], event, preview=False)
        else:
            self._calls.apply(event, preview=False)

    def _fallback(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        if any(
            item["type"] == "model_fallback"
            and item.get("from_model") == payload.get("from_model")
            and item.get("to_model") == payload.get("to_model")
            for item in self.run["items"]
        ):
            return
        self.run["items"].append(
            {
                "id": self._rows.new_id("model_fallback"),
                "type": "model_fallback",
                "content": payload.get("to_model", ""),
                "from_model": payload.get("from_model", ""),
                "to_model": payload.get("to_model", ""),
                **({"retry_at": payload["retry_at"]} if payload.get("retry_at") else {}),
                "timestamp": event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _insert_notice(self, child: JsonObject) -> None:
        # A committed Note precedes the pending Assistant entry in History.
        # Keep that whole step together, including eager Tool calls. A live
        # warning must not split the text deltas of one answer either.
        items = self.run["items"]
        if self._step_start is not None:
            items.insert(self._step_start, child)
            self._step_start += 1
        elif items and items[-1] is self._pending_checkpoint:
            # Automatic Compaction can carry concurrent Notes into its checkpoint.
            items.insert(-1, child)
        else:
            items.append(child)

    def _usage_limit_warning(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        provider, window = payload.get("provider"), payload.get("window")
        resets_at = payload.get("resets_at")
        for item in self.run["items"]:
            if item["type"] != "usage_limit_warning" or item["provider"] != provider:
                continue
            previous_window, previous_reset = item.get("window"), item.get("resets_at")
            if previous_window and window and previous_window != window:
                continue
            if previous_reset and resets_at and previous_reset != resets_at:
                continue
            # A later observation may identify a window or reset omitted earlier.
            if (not previous_window and window) or (not previous_reset and resets_at):
                item.update(window=window or previous_window, resets_at=resets_at or previous_reset)
                self._rows.dirty.add(item["id"])
            return
        self._insert_notice(
            {
                "id": self._rows.new_id("usage_limit_warning"),
                "type": "usage_limit_warning",
                "provider": provider,
                "window": window,
                "resets_at": resets_at,
                "timestamp": event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _display_note(self, event: JsonObject) -> None:
        role, prefix = _DISPLAY_NOTES[event["type"]]
        payload = event.get("payload") or {}
        note_id = payload.get("id")
        row_id = f"{prefix}-{note_id}" if note_id else self._rows.new_id(role)
        if row_id in self._note_row_ids:
            return
        self._note_row_ids.add(row_id)
        row: JsonObject = {
            "id": row_id,
            "type": role,
            "timestamp": payload.get("timestamp") or event.get("timestamp"),
        }
        if self.after:
            # A terminal error is an outer row. A later Note must follow
            # that error and still be replaced with the rest of this Run.
            row.update(
                runId=self.run_id,
                run_id=self.run_id,
                message={**copy.deepcopy(payload), "role": role},
            )
            self.after.append(row)
            self._after_snapshot = None
            return
        if role == "goal_event":
            for key in ("event", "reason", "objective", "turn", "max_turns"):
                if key in payload:
                    row[key] = copy.deepcopy(payload[key])
        else:
            key = "messages" if role == "subagent_message" else "widgets"
            row[key] = copy.deepcopy(payload.get(key) or [])
        row["events"] = [copy.deepcopy(event)]
        self._insert_notice(row)

    def mark_checkpoint_committed(self) -> None:
        """Order new Notes after the checkpoint while its completion event is pending."""
        self._pending_checkpoint = None

    def _compaction(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        kind = event["type"]
        message = payload.get("message") or {}
        child = next(
            (
                item
                for item in reversed(self.run["items"])
                if item["type"] == "compaction_separator"
                and (
                    item.get("status") == "running"
                    or (
                        message.get("id") and (item.get("message") or {}).get("id") == message["id"]
                    )
                )
            ),
            None,
        )
        if kind == "compaction_aborted":
            self._pending_checkpoint = None
            if child is not None:
                self._rows.dirty.add(child["id"])
                if payload.get("reason") == "failed":
                    child.update(status="failed", events=[copy.deepcopy(event)])
                    # A failed attempt has no canonical checkpoint. Keep its
                    # warning addressable without consuming a successful
                    # checkpoint's durable ordinal.
                    child["id"] = f"{child['id']}-failed-{event.get('sequence', 0)}"
                else:
                    self.run["items"].remove(child)
                self._rows.counts["compaction_separator"] = sum(
                    item["type"] == "compaction_separator" and item.get("status") != "failed"
                    for item in self.run["items"]
                )
            return
        if child is None:
            child = {
                "id": self._rows.new_id("compaction_separator"),
                "type": "compaction_separator",
                "timestamp": event.get("timestamp"),
                "message": None,
                "contextTokensBefore": None,
                "contextTokensAfter": None,
            }
            self.run["items"].append(child)
        usage = message.get("usage") or {}
        self._pending_checkpoint = child if kind == "compaction_started" else None
        self._rows.dirty.add(child["id"])
        child.update(
            status="completed" if kind == "compaction_completed" else "running",
            events=[copy.deepcopy(event)],
        )
        child["contextTokensBefore"] = payload.get(
            "context_tokens_before",
            usage.get("context_tokens_before", child["contextTokensBefore"]),
        )
        child["contextTokensAfter"] = payload.get(
            "context_tokens_after", usage.get("context_tokens_after")
        )
        child["durationMs"] = payload.get("duration_ms", usage.get("compaction_duration_ms"))
        if message:
            child["message"] = copy.deepcopy(message)

    def finish_history(self, status: str | None) -> None:
        """Settle a historical projection even when its records end before the summary."""
        if self.run["status"] != "running" or status == "running":
            return
        if status is None:
            unfinished = any(
                child["type"] == "tool_call" and not child["finished"]
                for child in self.run["items"]
            )
            status = "interrupted" if unfinished else "completed"
        self._finish(status, {})

    def _finish(self, status: str, event: JsonObject) -> None:
        self._snapshot = None
        payload = event.get("payload") or {}
        timing = payload.get("timing")
        if not isinstance(timing, dict):
            timing = {}
        self.run.update(
            status=status,
            endTimestamp=timing.get("completed_at") or event.get("timestamp"),
            timing=copy.deepcopy(timing) or None,
            durationMs=timing.get("duration_ms"),
            providerHeartbeat=None,
            providerRequestStatus=None,
        )
        self.run["startTimestamp"] = timing.get("started_at") or self.run["startTimestamp"]
        if event:
            self.run["terminalEvent"] = copy.deepcopy(event)
        self.state["status"] = status
        self.run["items"] = [
            item
            for item in self.run["items"]
            if not (item["type"] == "compaction_separator" and item.get("status") == "running")
        ]
        if status == "interrupted":
            self._calls.drop_drafts()
        for child in self.run["items"]:
            self._rows.dirty.add(child["id"])
            child["streaming"] = False
            if child["type"] == "tool_call" and not child.get("finished"):
                child["status"] = "cancelled" if status == "cancelled" else "interrupted"
                child["endTimestamp"] = event.get("timestamp")
        if status == "failed" and not self.after and payload.get("error"):
            self._message(
                self.after,
                {
                    "id": f"run-failure-{self.run_id}",
                    "role": "error",
                    "content": payload["error"],
                    "timestamp": event.get("timestamp"),
                },
            )
