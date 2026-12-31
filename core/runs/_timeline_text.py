"""Live and canonical Assistant text, Reasoning sections and timing."""

import copy
from datetime import datetime
from typing import Any

from core.runs._timeline_rows import JsonObject, TimelineRows

# An answer row's metadata leaves out text and fields with their own rows.
_MESSAGE_KEYS_SHOWN_ELSEWHERE = frozenset(
    {
        "content",
        "commentary",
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
        drafts: list[JsonObject] = []
        if self.streaming:
            drafts = [
                item for item in items if item["type"] in _TEXT_KINDS and item.get("streaming")
            ]
            self.streaming = False
        # Match by occurrence, never by text. The answer can repeat a comment.
        outputs = (item for item in drafts if item["type"] == "assistant_output")
        settled = []
        for kind, content, comment in (
            ("reasoning", message.get("reasoning"), False),
            *(("assistant_output", text, True) for text in message.get("commentary", ())),
            ("assistant_output", message.get("content"), False),
        ):
            if not isinstance(content, str) or not content:
                continue
            draft = (
                next(outputs, None)
                if kind == "assistant_output"
                else next((item for item in drafts if item["type"] == kind), None)
            )
            child = draft or self._new_row(kind, event)
            self._rows.dirty.add(child["id"])
            self._rows.text_parts.pop(child["id"], None)
            child.update(
                content=content, streaming=False, interrupted=bool(message.get("interrupted"))
            )
            if comment:
                # Only the answer owns the Message identity, Usage and file spans.
                child["finalAnswer"] = False
            else:
                self._attach_message(child, message)
            settled.append(child)
        if not drafts:
            items.extend(settled)
            return
        position = items.index(drafts[0])
        draft_ids = {item["id"] for item in drafts}
        items[:] = [item for item in items if item["id"] not in draft_ids]
        items[position:position] = settled
        dropped = draft_ids.difference(item["id"] for item in settled)
        if dropped:
            # A normalized-away draft has no History row. Its slot must be free
            # before the next step so a live paging cursor still works after settlement.
            self._rows.recount_slots(_TEXT_KINDS)
        for child_id in dropped:
            self._rows.text_parts.pop(child_id, None)
            self._rows.dirty.discard(child_id)

    def _new_row(self, kind: str, event: JsonObject) -> JsonObject:
        return {
            "id": self._rows.new_id(kind),
            "type": kind,
            "content": "",
            "durationMs": None,
            "durationEstimateMs": None,
            "timestamp": event.get("timestamp"),
            "interrupted": False,
        }

    @staticmethod
    def _attach_message(child: JsonObject, message: JsonObject) -> None:
        child["messageId"] = message.get("id")
        if child["type"] == "reasoning":
            child["reasoningSummary"] = copy.deepcopy(message.get("reasoning_summary"))
            child["timing"] = copy.deepcopy(message.get("reasoning_timing"))
            child["durationMs"] = (child["timing"] or {}).get("duration_ms")
            child["durationEstimateMs"] = None
            return
        # Only a settled Message can identify a finished answer to the user.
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
            metadata["content"] = child["content"]
        child["messages"] = [metadata]

    def add(self, kind: str, content: Any, event: JsonObject, *, streaming: bool) -> None:
        if not isinstance(content, str) or not content:
            return
        payload = event.get("payload") or {}
        items = self._rows.run["items"]
        starts_message = payload.get("starts_message") is True
        child = self.active.get(event["type"]) if streaming and not starts_message else None
        if child is None and self.streaming and not starts_message:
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
            child = self._new_row(kind, event)
            position = len(items)
            if streaming and kind == "reasoning":
                # Late Reasoning belongs before all this step's output rows.
                for row_index in range(len(items) - 1, -1, -1):
                    item = items[row_index]
                    if item["type"] == "tool_call":
                        continue
                    if item["type"] != "assistant_output" or not item.get("streaming"):
                        break
                    position = row_index
            items.insert(position, child)
        self._rows.dirty.add(child["id"])
        child["streaming"] = streaming
        if streaming:
            self.active[event["type"]] = child
            self._rows.text_parts.setdefault(child["id"], []).append(content)
            if kind == "reasoning":
                self.update_reasoning_delta(child, payload, event.get("timestamp"))
        else:
            self._rows.text_parts.pop(child["id"], None)
            child["content"] = content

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
