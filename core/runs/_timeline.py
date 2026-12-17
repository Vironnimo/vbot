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
from datetime import datetime
from typing import Any

from core.runs._timeline_tools import (
    HistoryToolRows,
    LiveToolRows,
    bounded_preview,
    merged_secrets_used,
    presented_display,
    tool_result_status,
)

_PROXY_TOOL = "call_tool"

JsonObject = dict[str, Any]
_TERMINAL = {"completed", "cancelled", "failed", "interrupted"}
# An answer row's metadata leaves out text and fields with their own rows.
_MESSAGE_KEYS_SHOWN_ELSEWHERE = frozenset(
    {
        "content",
        "tool_calls",
        "reasoning",
        "reasoning_summary",
        "reasoning_meta",
        "reasoning_timing",
    }
)
_TEXT_KINDS = ("reasoning", "assistant_output")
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
        self._counts: dict[str, int] = {}
        self._has_input = False
        self._snapshot: list[JsonObject] | None = None
        self._dirty_children: set[str] = set()
        self._child_snapshots: dict[str, JsonObject] = {}
        self._before_snapshot: list[JsonObject] | None = None
        self._after_snapshot: list[JsonObject] | None = None
        self._text_parts: dict[str, list[str]] = {}
        self._argument_parts: dict[str, list[str]] = {}
        # The complete arguments and result of each Tool row, which the row
        # itself only previews; read through `raw_tool_call`.
        self._raw_calls: dict[str, JsonObject] = {}
        # A script's calls stay ordinary Tool rows, grouped under the call
        # that dispatched them. History can supply them before their parent
        # Assistant declaration; unfinished parents disambiguate reused ids.
        self._programmatic_parents: dict[str, str] = {}
        self._pending_programmatic: dict[str, list[str]] = {}
        self._parent_tools: dict[str, JsonObject] = {}
        self._history_tools = HistoryToolRows() if history else None
        self._live_tools = None if history else LiveToolRows()
        # These sets skip live row lookups for values no row has ever held.
        self._streaming_text = False
        self._active_text: dict[str, JsonObject] = {}
        self._append_child: JsonObject | None = None
        self._append_start = 0
        self._tool_stream: tuple[JsonObject, str, int] | None = None
        self._message_deliveries: set[tuple[str, int | str | bytes]] = set()
        self._note_row_ids: set[str] = set()

    def _new_id(self, kind: str) -> str:
        count = self._counts.get(kind, 0)
        self._counts[kind] = count + 1
        return f"{self.run['id']}-{kind}-{count}"

    def snapshot(self, *, isolated: bool = True) -> list[JsonObject]:
        """Return an isolated snapshot; subsequent events cannot mutate it.

        ``isolated=False`` returns the projection's own elements instead of
        copies, for a caller that discards this projection, such as a fold of
        durable History.
        """
        if not isolated:
            for child in self.run["items"]:
                self._join_parts(child)
            row = {key: value for key, value in self.run.items() if key != "items"}
            row["items"] = self._ordered_children(
                [child for child in self.run["items"] if not _hidden(child)]
            )
            return [*self.before, row, *self.after]
        if self._snapshot is None:
            children = []
            for child in self.run["items"]:
                child_id = child["id"]
                self._join_parts(child)
                if child_id in self._dirty_children or child_id not in self._child_snapshots:
                    self._child_snapshots[child_id] = copy.deepcopy(child)
                children.append(self._child_snapshots[child_id])
            self._child_snapshots = {child["id"]: child for child in children}
            self._dirty_children.clear()
            row = copy.deepcopy({key: value for key, value in self.run.items() if key != "items"})
            row["items"] = self._ordered_children(
                [child for child in children if not _hidden(child)]
            )
            if self._before_snapshot is None:
                self._before_snapshot = copy.deepcopy(self.before)
            if self._after_snapshot is None:
                self._after_snapshot = copy.deepcopy(self.after)
            self._snapshot = [*self._before_snapshot, row, *self._after_snapshot]
        return self._snapshot

    def _ordered_children(self, children: list[JsonObject]) -> list[JsonObject]:
        """Keep linked calls together without changing event lookup order."""
        if not self._programmatic_parents:
            return list(children)
        by_parent: dict[str, list[JsonObject]] = {}
        present = {child["id"] for child in children}
        pending: list[JsonObject] = []
        for child in children:
            parent = self._programmatic_parents.get(child["id"])
            if parent is not None and parent in present:
                by_parent.setdefault(parent, []).append(child)
            else:
                pending.append(child)

        # Visit each call's children before its next sibling. Only the direct
        # target replaces a proxy, even when that target makes calls of its own.
        pending.reverse()
        ordered: list[JsonObject] = []
        while pending:
            child = pending.pop()
            calls = by_parent.get(child["id"], ())
            if calls and child.get("name") == _PROXY_TOOL:
                pending.extend({**call, "proxied": True} for call in reversed(calls))
            else:
                ordered.append(child)
                pending.extend(reversed(calls))
        return ordered

    def _join_parts(self, child: JsonObject) -> None:
        """Move a row's pending streamed text into it."""
        if parts := self._text_parts.pop(child["id"], None):
            child["content"] += "".join(parts)
        if parts := self._argument_parts.pop(child["id"], None):
            child["partialArgumentsText"] = (child.get("partialArgumentsText") or "") + "".join(
                parts
            )

    def raw_tool_call(self, child_id: str) -> JsonObject | None:
        """Return the Tool name, complete arguments and result of one row, or None.

        The result is None while the call runs; the arguments are None before
        its start supplied them.
        """
        raw = self._raw_calls.get(child_id)
        if raw is None:
            return None
        return {
            "name": raw.get("name"),
            "arguments": copy.deepcopy(raw.get("arguments")),
            "result": copy.deepcopy(raw.get("result")),
        }

    def tool_first_seen_at(self, call_id: str) -> str | None:
        """When the current Tool row first appeared, including streamed arguments."""
        if self._live_tools is None:
            return None
        key = f"id-{call_id}"
        row = self._live_tools.find(key, key, None, unfinished=True)
        return row.get("timestamp") if row else None

    def append_text_delta(
        self, kind: str, payload: JsonObject, sequence: int, timestamp: str
    ) -> bool:
        """Fold a known append to an established text row without rebuilding an event."""
        child = self._active_text.get(kind)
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
            self._update_reasoning_delta(child, payload, timestamp)
        self.sequence = sequence
        self._snapshot = None
        self._tool_stream = None
        self._dirty_children.add(child_id)
        self._text_parts.setdefault(child_id, []).append(text)
        return True

    def appended_text_since(self, sequence: int) -> tuple[str, str, str, int | None] | None:
        """Return the text suffix and its latest Reasoning duration, if any."""
        child = self._append_child
        count = self.sequence - sequence
        if child is None or sequence < self._append_start or count <= 0:
            return None
        parts = self._text_parts.get(child["id"])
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
        parts = self._argument_parts.get(child["id"])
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
            self._active_text.clear()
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
            self.run.update(providerHeartbeat=None, providerRequestStatus=None)

        if kind == "user_message_persisted" and message:
            if self._new_delivery("user", payload):
                self._user(message, event)
        elif kind == "error_message_persisted" and message:
            if self._new_delivery("error", payload):
                self._message(self.after, message)
        elif kind == "run_started":
            self.run["startTimestamp"] = timestamp
        elif kind in {"reasoning_delta", "assistant_output_delta"}:
            self._streaming_text = True
            child_type = "reasoning" if kind == "reasoning_delta" else "assistant_output"
            text = payload.get(
                "reasoning_delta" if child_type == "reasoning" else "content_delta", ""
            )
            self._text(child_type, text, event, streaming=True)
        elif kind in {"reasoning", "assistant_output"}:
            if (
                message
                and not message.get("programmatic")
                and self._new_delivery("assistant", payload)
            ):
                self._finalize_text(message, event)
            if kind == "assistant_output":
                if message.get("interrupted"):
                    self._drop_tool_drafts()
                if not message:
                    self._text(
                        "assistant_output", payload.get("content", ""), event, streaming=False
                    )
                self._declare_tools(message, event, preview=True)
        elif kind in {
            "tool_call_delta",
            "tool_call_started",
            "tool_call_output",
            "tool_call_result",
            "subagent_session_started",
            "speech_playback",
        }:
            tool_stream = self._tool(event, track_stream=can_stream_tool)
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
            self._reset_attempt_slots()
            self._streaming_text = False
        elif kind == "model_fallback_activated":
            self._fallback(event)
        elif kind == "provider_usage_limit_warning":
            self._usage_limit_warning(event)
        elif kind == "goal_event_recorded":
            self._goal_event(event)
        elif kind == "subagent_message_recorded":
            self._subagent_message(event)
        elif kind == "widget_state_recorded":
            self._widget_state(event)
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
                "id": self._new_id("message"),
                "type": "message",
                "runId": self.run_id,
                "run_id": self.run_id,
                "message": copy.deepcopy(message),
            }
        )

    def _user(self, message: JsonObject, event: JsonObject) -> None:
        # A goal or widget-state row of the Run's input precedes its message and
        # keeps it the Run's input.
        if (
            not self._has_input
            and all(item["type"] in {"goal_event", "widget_state"} for item in self.run["items"])
            and not (event.get("payload") or {}).get("queue_item_id")
        ):
            self._has_input = True
            self._message(self.before, message)
            return
        self.run["items"].append(
            {
                "id": self._new_id("steer"),
                "type": "user_message",
                "content": message.get("content"),
                "message": copy.deepcopy(message),
                "timestamp": message.get("timestamp"),
            }
        )

    def _finalize_text(self, message: JsonObject, event: JsonObject) -> None:
        """Replace this Model step's transient sections with its canonical text.

        Providers may interleave answer and Reasoning, or normalize streamed
        answer text into Reasoning only. Earlier, settled Model steps belong to
        different messages and must survive either kind of finalization.
        """
        items = self.run["items"]
        if not self._streaming_text:
            for kind, content in zip(
                _TEXT_KINDS, (message.get("reasoning"), message.get("content")), strict=True
            ):
                self._text(kind, content, event, streaming=False)
            return
        phase = [item for item in items if item["type"] in _TEXT_KINDS and item.get("streaming")]
        position = items.index(phase[0]) if phase else len(items)
        phase_ids = {item["id"] for item in phase}
        self.run["items"] = [item for item in items if item["id"] not in phase_ids]
        canonical = []
        for kind, content in (
            ("reasoning", message.get("reasoning")),
            ("assistant_output", message.get("content")),
        ):
            if not isinstance(content, str) or not content:
                continue
            child = next((item for item in phase if item["type"] == kind), None)
            if child is not None:
                self.run["items"].append(child)
            self._text(kind, content, event, streaming=False)
            canonical.append(self.run["items"].pop())
        self.run["items"][position:position] = canonical
        self._streaming_text = False
        retained_ids = {item["id"] for item in canonical}
        dropped = phase_ids - retained_ids
        if dropped:
            # A normalized-away draft has no History row. Its slot must be free
            # before the next step so a live paging cursor still works after settlement.
            self._recount_slots(_TEXT_KINDS)
        for child_id in dropped:
            self._text_parts.pop(child_id, None)
            self._dirty_children.discard(child_id)

    def _text(self, kind: str, content: Any, event: JsonObject, *, streaming: bool) -> None:
        if not isinstance(content, str) or not content:
            return
        message = (event.get("payload") or {}).get("message") or {}
        message_id = message.get("id")
        items = self.run["items"]
        child = self._active_text.get(event["type"]) if streaming else None
        if child is None and self._streaming_text:
            for item in reversed(items):
                if item["type"] == kind:
                    if item.get("streaming"):
                        child = item
                    break
                if item["type"] != "tool_call" and not (
                    item["type"] in _TEXT_KINDS and item.get("streaming")
                ):
                    break
        if child is None:
            child = {
                "id": self._new_id(kind),
                "type": kind,
                "content": "",
                "durationMs": None,
                "durationEstimateMs": None,
                "timestamp": event.get("timestamp"),
                "streaming": streaming,
                "interrupted": False,
            }
            position = len(items)
            if streaming and kind == "reasoning":
                # A late Reasoning delta belongs before this step's answer,
                # just as in canonical History. Keep one row per text kind
                # even when the Provider alternates their deltas.
                for row_index in range(len(items) - 1, -1, -1):
                    item = items[row_index]
                    if item["type"] == "tool_call":
                        continue
                    if item["type"] != "assistant_output" or not item.get("streaming"):
                        break
                    position = row_index
            items.insert(position, child)
        self._dirty_children.add(child["id"])
        if streaming:
            if message:
                self._active_text.pop(event["type"], None)
            else:
                self._active_text[event["type"]] = child
            self._text_parts.setdefault(child["id"], []).append(content)
        else:
            self._text_parts.pop(child["id"], None)
            child["content"] = content
        child["streaming"] = streaming
        child["interrupted"] = bool(message.get("interrupted"))
        if message:
            child["messageId"] = message_id
            if kind == "assistant_output":
                # A streamed prefix can still be followed by Tool calls. The
                # settled message is the first shared live/History boundary
                # which can identify a finished answer to the user.
                child["finalAnswer"] = (
                    not message.get("tool_calls")
                    and not child["interrupted"]
                    and message.get("phase") != "commentary"
                )
                metadata = {
                    key: copy.deepcopy(value)
                    for key, value in message.items()
                    if key not in _MESSAGE_KEYS_SHOWN_ELSEWHERE
                }
                # The public projector needs the original line offsets only
                # when this Message holds live or deferred file references.
                if message.get("output_files") or message.get("widget_reference"):
                    metadata["content"] = content
                child["messages"] = [metadata]
        if kind == "reasoning":
            if not streaming:
                child["reasoningSummary"] = copy.deepcopy(message.get("reasoning_summary"))
                child["timing"] = copy.deepcopy(message.get("reasoning_timing"))
                child["durationMs"] = (child["timing"] or {}).get("duration_ms")
                child["durationEstimateMs"] = None
            else:
                self._update_reasoning_delta(
                    child, event.get("payload") or {}, event.get("timestamp")
                )

    @staticmethod
    def _update_reasoning_delta(
        child: JsonObject, payload: JsonObject, timestamp: str | None
    ) -> None:
        # Match the canonical first-to-last-delta measurement. A Tool preview
        # or answer can arrive seconds later, and its wait is not Reasoning.
        if type(payload.get("duration_ms")) is int:
            child["durationEstimateMs"] = payload["duration_ms"]
        elif timestamp and child.get("timestamp"):
            try:
                elapsed = datetime.fromisoformat(timestamp) - datetime.fromisoformat(
                    child["timestamp"]
                )
            except ValueError, TypeError:
                child["durationEstimateMs"] = None
            else:
                child["durationEstimateMs"] = max(0, round(elapsed.total_seconds() * 1000))
        index, text = payload.get("summary_index"), payload.get("summary_text")
        sections = child.setdefault("reasoningSummary", [])
        if isinstance(index, int) and isinstance(text, str) and 0 <= index <= len(sections):
            if index == len(sections):
                sections.append("")
            sections[index] += text

    def apply_history_tools(self, event: JsonObject) -> None:
        """Track durable Tool occurrences for raw lookup without building previews."""
        if event["type"] == "assistant_output":
            self._declare_tools(event["payload"]["message"], event, preview=False)
        else:
            self._tool(event, preview=False)

    def _declare_tools(self, message: JsonObject, event: JsonObject, *, preview: bool) -> None:
        for index, call in enumerate(message.get("tool_calls") or []):
            self._tool(
                {
                    **event,
                    "type": "tool_call_started",
                    "payload": {
                        "assistant_message_id": message.get("id"),
                        "tool_call": {"index": index, **call},
                        **{
                            key: message[key]
                            for key in ("programmatic", "parent_tool_call_id")
                            if key in message
                        },
                    },
                },
                preview=preview,
            )

    def _tool(
        self, event: JsonObject, *, preview: bool = True, track_stream: bool = False
    ) -> tuple[JsonObject, str] | None:
        kind = event["type"]
        payload = event.get("payload") or {}
        call = payload.get("tool_call") or {}
        message = payload.get("message") or {}
        programmatic = payload.get("programmatic", message.get("programmatic", False))
        parent_call_id = payload.get("parent_tool_call_id", message.get("parent_tool_call_id"))
        call_id = call.get("id") or payload.get("tool_call_id") or payload.get("id")
        assistant_id = payload.get("assistant_message_id")
        key = f"id-{call_id}" if call_id else f"index-{call.get('index', 0)}"
        occurrence = None
        if self._history_tools is not None:
            occurrence = self._history_tools.find(key, assistant_id)
            child = occurrence.row if occurrence is not None else None
        else:
            assert self._live_tools is not None
            child = self._live_tools.find(
                key,
                f"id-{payload.get('previous_tool_call_id')}",
                assistant_id,
                unfinished=kind == "tool_call_delta",
            )
        if (
            kind == "tool_call_delta"
            and "display" in payload
            and (child is None or child["started"] or child["finished"])
        ):
            # A preview display only restyles a row still being written. One
            # that arrives after the call started, or after its stream attempt
            # was dropped, must not bring back a row.
            return None
        streamed_field = (
            self._streamed_tool_field(child, kind, key, call_id, payload) if track_stream else None
        )
        if child is None:
            child = {
                # Programmatic ids are generated per call, unlike Provider
                # ids. They must not consume the normal Tool ordinal: their
                # durable declaration can precede the parent's declaration.
                "id": (
                    f"{self.run['id']}-programmatic-tool-{call_id}"
                    if programmatic and call_id
                    else self._new_id("tool_call")
                ),
                "identityKey": key,
                "type": "tool_call",
                "key": key,
                "timestamp": event.get("timestamp"),
                "status": "running",
                "name": "",
                "display": None,
                "partialArgumentsText": None,
                "previewArguments": None,
                "arguments": None,
                "result": None,
                "rawTruncated": False,
                "started": False,
                "startedAt": None,
                "finished": False,
                "finishedAt": None,
                "timing": None,
                "durationMs": None,
                "output": "",
            }
            self.run["items"].append(child)
        if self._history_tools is not None:
            self._history_tools.record(child, occurrence, key, assistant_id)
        else:
            assert self._live_tools is not None
            self._live_tools.record(child, key)
        child["toolCallId"] = call_id or child.get("toolCallId")
        self._dirty_children.add(child["id"])
        child["key"] = key
        child["identityKey"] = key
        if assistant_id:
            child["assistantMessageId"] = assistant_id
        if programmatic:
            child["programmatic"] = True
            if parent_call_id:
                child["parentToolCallId"] = parent_call_id
                self._link_programmatic(child, str(parent_call_id))
        # A programmatic call (e.g. code_mode through call_tool) can itself be a parent.
        if call_id:
            self._parent_tools[str(call_id)] = child
            for child_id in self._pending_programmatic.pop(str(call_id), ()):
                self._programmatic_parents[child_id] = child["id"]
        if kind == "tool_call_delta":
            self._argument_parts.setdefault(child["id"], []).append(
                payload.get("arguments_delta", "")
            )
            child.update(
                streaming=True,
                status="preparing",
                name=child["name"] + payload.get("name_delta", ""),
            )
            # Chat sends the completed top-level fields, and the Tool's display
            # of them, each time a field completes (`chat/timeline.md`).
            if isinstance(payload.get("preview_arguments"), dict):
                child["previewArguments"] = copy.deepcopy(payload["preview_arguments"])
            if isinstance(payload.get("display"), dict):
                child["display"] = presented_display(payload["display"], None, None)
            return (child, streamed_field) if streamed_field is not None else None
        raw = self._raw_calls.setdefault(child["id"], {"arguments": None, "result": None})
        if call:
            child["name"] = call.get("name") or child["name"]
            raw["name"] = child["name"]
            child["index"] = call.get("index", child.get("index"))
            if "arguments" in call:
                raw["arguments"] = copy.deepcopy(call["arguments"])
        if kind == "tool_call_started":
            self._argument_parts.pop(child["id"], None)
            child.update(streaming=False, partialArgumentsText=None, previewArguments=None)
            # A final Assistant boundary may arrive after a Tool completed.
            # Never overwrite its richer dispatch/result presentation.
            if not child["started"] or "display" in payload:
                child.update(started=True, startedAt=event.get("timestamp"))
            if "display" in payload:
                raw["display"] = merged_secrets_used(raw.get("display"), payload["display"])
            if not child["finished"]:
                child["status"] = "running"
        elif kind == "tool_call_result":
            message = payload.get("message") or {}
            raw["result"] = copy.deepcopy(payload.get("result", message.get("content")))
            child.update(
                streaming=False, finished=True, finishedAt=event.get("timestamp"), output=""
            )
            if preview:
                raw["display"] = merged_secrets_used(
                    raw.get("display"),
                    payload.get("display", message.get("tool_display", raw.get("display"))),
                )
                child["timing"] = copy.deepcopy(payload.get("timing") or message.get("timing"))
                child["durationMs"] = (child["timing"] or {}).get("duration_ms")
                child["status"] = tool_result_status(
                    raw["result"], child["name"], raw["display"], payload.get("error")
                )
        elif kind == "tool_call_output" and not child["finished"]:
            child["output"] = payload.get("output", "")
        elif kind == "subagent_session_started":
            child["subAgentSession"] = copy.deepcopy(payload.get("data") or {})
        elif kind == "speech_playback":
            child["speechPlayback"] = payload.get("url")
        if preview and (kind in {"tool_call_started", "tool_call_result"} or call):
            self._present_tool(child, raw)
        return (child, streamed_field) if streamed_field is not None else None

    def _streamed_tool_field(
        self, child: JsonObject | None, kind: str, key: str, call_id: Any, payload: JsonObject
    ) -> str | None:
        """A narrow update is safe only while every other row fact stays the same."""
        if (
            child is None
            or not isinstance(call_id, str)
            or not call_id
            or child.get("toolCallId") != call_id
            or child["key"] != key
            or child["finished"]
            or child.get("programmatic")
            or call_id in self._pending_programmatic
        ):
            return None
        if (
            kind == "tool_call_delta"
            and payload.keys() - {"preview_arguments"} == {"tool_call_id", "arguments_delta"}
            and isinstance(payload["arguments_delta"], str)
            and child.get("streaming")
            and child["status"] == "preparing"
        ):
            return "partialArgumentsText"
        if (
            kind == "tool_call_output"
            and payload.keys() == {"tool_call_id", "command_id", "output"}
            and isinstance(payload["output"], str)
        ):
            return "output"
        return None

    def _link_programmatic(self, child: JsonObject, parent_call_id: str) -> None:
        if child["id"] in self._programmatic_parents:
            return
        parent = self._parent_tools.get(parent_call_id)
        if parent is not None and not parent.get("finished"):
            self._programmatic_parents[child["id"]] = parent["id"]
        else:
            pending = self._pending_programmatic.setdefault(parent_call_id, [])
            if child["id"] not in pending:
                pending.append(child["id"])

    def _present_tool(self, child: JsonObject, raw: JsonObject) -> None:
        """Rebuild what the row shows of its call from the complete values."""
        display = raw.get("display")
        has_summary = isinstance(display, dict) and bool(
            display.get("summary") or display.get("primary")
        )
        arguments, arguments_cut = bounded_preview(raw["arguments"])
        result, result_cut = bounded_preview(
            raw["result"],
            tool_result=True,
            compact_plain_text=has_summary and child["status"] == "success",
        )
        child.update(
            arguments=arguments,
            result=result,
            rawTruncated=arguments_cut or result_cut,
            display=presented_display(display, raw["arguments"], raw["result"]),
        )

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
                "id": self._new_id("model_fallback"),
                "type": "model_fallback",
                "content": payload.get("to_model", ""),
                "from_model": payload.get("from_model", ""),
                "to_model": payload.get("to_model", ""),
                **({"retry_at": payload["retry_at"]} if payload.get("retry_at") else {}),
                "timestamp": event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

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
                self._dirty_children.add(item["id"])
            return
        self.run["items"].append(
            {
                "id": self._new_id("usage_limit_warning"),
                "type": "usage_limit_warning",
                "provider": provider,
                "window": window,
                "resets_at": resets_at,
                "timestamp": event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _goal_event(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        note_id = payload.get("id")
        child_id = f"goal-{note_id}" if note_id else self._new_id("goal_event")
        if self._has_note_row(child_id):
            return
        self.run["items"].append(
            {
                "id": child_id,
                "type": "goal_event",
                **{
                    key: copy.deepcopy(payload[key])
                    for key in ("event", "reason", "objective", "turn", "max_turns")
                    if key in payload
                },
                "timestamp": payload.get("timestamp") or event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _subagent_message(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        note_id = payload.get("id")
        child_id = f"subagent-message-{note_id}" if note_id else self._new_id("subagent_message")
        if self._has_note_row(child_id):
            return
        self.run["items"].append(
            {
                "id": child_id,
                "type": "subagent_message",
                "messages": copy.deepcopy(payload.get("messages") or []),
                "timestamp": payload.get("timestamp") or event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _widget_state(self, event: JsonObject) -> None:
        payload = event.get("payload") or {}
        note_id = payload.get("id")
        child_id = f"widget-state-{note_id}" if note_id else self._new_id("widget_state")
        if self._has_note_row(child_id):
            return
        self.run["items"].append(
            {
                "id": child_id,
                "type": "widget_state",
                "widgets": copy.deepcopy(payload.get("widgets") or []),
                "timestamp": payload.get("timestamp") or event.get("timestamp"),
                "events": [copy.deepcopy(event)],
            }
        )

    def _has_note_row(self, child_id: str) -> bool:
        """Whether a note's row exists; if not, its id is recorded for the new row."""
        if child_id in self._note_row_ids and any(
            item["id"] == child_id for item in self.run["items"]
        ):
            return True
        self._note_row_ids.add(child_id)
        return False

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
            if child is not None:
                self._dirty_children.add(child["id"])
                if payload.get("reason") == "failed":
                    child.update(status="failed", events=[copy.deepcopy(event)])
                    # A failed attempt has no canonical checkpoint. Keep its
                    # warning addressable without consuming a successful
                    # checkpoint's durable ordinal.
                    child["id"] = f"{child['id']}-failed-{event.get('sequence', 0)}"
                else:
                    self.run["items"].remove(child)
                self._counts["compaction_separator"] = sum(
                    item["type"] == "compaction_separator" and item.get("status") != "failed"
                    for item in self.run["items"]
                )
            return
        if child is None:
            child = {
                "id": self._new_id("compaction_separator"),
                "type": "compaction_separator",
                "timestamp": event.get("timestamp"),
                "message": None,
                "contextTokensBefore": None,
                "contextTokensAfter": None,
            }
            self.run["items"].append(child)
        usage = message.get("usage") or {}
        self._dirty_children.add(child["id"])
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
            self._drop_tool_drafts()
        for child in self.run["items"]:
            self._dirty_children.add(child["id"])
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

    def _drop_tool_drafts(self) -> None:
        self.run["items"] = [
            item
            for item in self.run["items"]
            if item["type"] != "tool_call" or not item.get("streaming")
        ]
        self._forget_dropped_calls()

    def _forget_dropped_calls(self) -> None:
        if self._live_tools is not None:
            self._live_tools = LiveToolRows()
            for child in self.run["items"]:
                if child["type"] == "tool_call":
                    self._live_tools.record(child, child["key"])
        retained = {item["id"] for item in self.run["items"]}
        self._raw_calls = {key: value for key, value in self._raw_calls.items() if key in retained}
        self._parent_tools = {
            key: value for key, value in self._parent_tools.items() if value["id"] in retained
        }

    def _recount_slots(self, kinds: tuple[str, ...]) -> None:
        for kind in kinds:
            # A dropped interleaved draft can leave gaps. Counting rows would
            # reuse an id still held by a later settled step.
            self._counts[kind] = 1 + max(
                (
                    int(item["id"].rsplit("-", 1)[1])
                    for item in self.run["items"]
                    if item["type"] == kind and not item.get("programmatic")
                ),
                default=-1,
            )

    def _reset_attempt_slots(self) -> None:
        self._recount_slots((*_TEXT_KINDS, "tool_call"))
        retained = {item["id"] for item in self.run["items"]}
        self._text_parts = {
            key: value for key, value in self._text_parts.items() if key in retained
        }
        self._argument_parts = {
            key: value for key, value in self._argument_parts.items() if key in retained
        }
        self._forget_dropped_calls()
