"""Live and canonical Assistant text, Reasoning sections and timing."""

import copy
from datetime import datetime
from typing import Any

from core.runs._timeline_rows import JsonObject, TimelineRows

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


class TextRows:
    def __init__(self, rows: TimelineRows) -> None:
        self._rows = rows
        self.streaming = False
        self.active: dict[str, JsonObject] = {}

    def finalize(self, message: JsonObject, event: JsonObject) -> None:
        """Replace this Model step's transient sections with its canonical text.

        Providers may interleave answer and Reasoning, or normalize streamed
        answer text into Reasoning only. Earlier, settled Model steps belong to
        different messages and must survive either kind of finalization.
        """
        items = self._rows.run["items"]
        if not self.streaming:
            for kind, content in zip(
                _TEXT_KINDS, (message.get("reasoning"), message.get("content")), strict=True
            ):
                self.add(kind, content, event, streaming=False)
            return
        phase = [item for item in items if item["type"] in _TEXT_KINDS and item.get("streaming")]
        position = items.index(phase[0]) if phase else len(items)
        phase_ids = {item["id"] for item in phase}
        self._rows.run["items"] = [item for item in items if item["id"] not in phase_ids]
        canonical = []
        for kind, content in (
            ("reasoning", message.get("reasoning")),
            ("assistant_output", message.get("content")),
        ):
            if not isinstance(content, str) or not content:
                continue
            child = next((item for item in phase if item["type"] == kind), None)
            if child is not None:
                self._rows.run["items"].append(child)
            self.add(kind, content, event, streaming=False)
            canonical.append(self._rows.run["items"].pop())
        self._rows.run["items"][position:position] = canonical
        self.streaming = False
        retained_ids = {item["id"] for item in canonical}
        dropped = phase_ids - retained_ids
        if dropped:
            # A normalized-away draft has no History row. Its slot must be free
            # before the next step so a live paging cursor still works after settlement.
            self._rows.recount_slots(_TEXT_KINDS)
        for child_id in dropped:
            self._rows.text_parts.pop(child_id, None)
            self._rows.dirty.discard(child_id)

    def add(self, kind: str, content: Any, event: JsonObject, *, streaming: bool) -> None:
        if not isinstance(content, str) or not content:
            return
        message = (event.get("payload") or {}).get("message") or {}
        message_id = message.get("id")
        items = self._rows.run["items"]
        child = self.active.get(event["type"]) if streaming else None
        if child is None and self.streaming:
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
                "id": self._rows.new_id(kind),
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
        self._rows.dirty.add(child["id"])
        if streaming:
            if message:
                self.active.pop(event["type"], None)
            else:
                self.active[event["type"]] = child
            self._rows.text_parts.setdefault(child["id"], []).append(content)
        else:
            self._rows.text_parts.pop(child["id"], None)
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
                self.update_reasoning_delta(
                    child, event.get("payload") or {}, event.get("timestamp")
                )

    @staticmethod
    def update_reasoning_delta(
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
