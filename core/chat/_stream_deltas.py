"""Validate normalized stream deltas, collect Tool fragments and batch visible events."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from io import StringIO
from typing import Any

from core.chat._stream_recovery import StreamingDeltaError
from core.chat._tool_argument_preview import ToolArgumentPreview
from core.providers.adapter import (
    normalize_tool_call_candidates,
)
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    REASONING_DELTA_EVENT,
    TOOL_CALL_DELTA_EVENT,
)

JsonObject = dict[str, Any]

STREAM_EVENT_EMIT_INTERVAL_SECONDS = 0.04


@dataclass(frozen=True)
class StreamingVisibleDelta:
    """A public Run/SSE delta event ready for ChatLoop emission."""

    event_type: str
    payload: JsonObject


class StreamingDeltaBatcher:
    """Bound the Run-event rate while preserving visible delta order.

    Provider streams may yield hundreds of tiny fragments per second. Keeping
    every fragment as its own replayable Run event needlessly pressures the
    browser transport and its sequence reducer. The first fragment remains
    immediate; later adjacent fragments are merged and released at the bounded
    cadence or at the next stable stream boundary.
    """

    def __init__(self, interval_seconds: float = STREAM_EVENT_EMIT_INTERVAL_SECONDS) -> None:
        if interval_seconds <= 0:
            raise ValueError("stream event emit interval must be positive")
        self._interval_seconds = interval_seconds
        self._next_emit_at = 0.0
        self._pending: list[StreamingVisibleDelta] = []

    def add(
        self,
        delta: StreamingVisibleDelta,
        *,
        now: float | None = None,
    ) -> list[StreamingVisibleDelta]:
        """Accept one delta and return a batch when the cadence is due."""
        current_time = time.monotonic() if now is None else now
        if self._next_emit_at == 0.0:
            self._next_emit_at = current_time + self._interval_seconds
            return [delta]

        self._append_pending(delta)
        if current_time < self._next_emit_at:
            return []

        self._next_emit_at = current_time + self._interval_seconds
        return self.flush()

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def seconds_until_flush(self, *, now: float | None = None) -> float | None:
        if not self._pending:
            return None
        current_time = time.monotonic() if now is None else now
        return max(0.0, self._next_emit_at - current_time)

    def flush(self, *, now: float | None = None) -> list[StreamingVisibleDelta]:
        """Return and clear every pending delta in its original order."""
        pending = self._pending
        self._pending = []
        if pending and now is not None:
            self._next_emit_at = now + self._interval_seconds
        return pending

    def _append_pending(self, delta: StreamingVisibleDelta) -> None:
        if self._pending:
            merged = _merge_adjacent_visible_deltas(self._pending[-1], delta)
            if merged is not None:
                self._pending[-1] = merged
                return
        self._pending.append(delta)


def _merge_adjacent_visible_deltas(
    existing: StreamingVisibleDelta,
    incoming: StreamingVisibleDelta,
) -> StreamingVisibleDelta | None:
    if existing.event_type != incoming.event_type:
        return None

    if existing.event_type == ASSISTANT_OUTPUT_DELTA_EVENT:
        if incoming.payload.get("starts_message"):
            return None
        return _merge_text_visible_delta(existing, incoming, "content_delta")
    if existing.event_type == REASONING_DELTA_EVENT:
        if existing.payload.get("summary_index") != incoming.payload.get("summary_index"):
            return None
        merged = _merge_text_visible_delta(existing, incoming, "reasoning_delta")
        if "duration_ms" in incoming.payload:
            merged.payload["duration_ms"] = incoming.payload["duration_ms"]
        if "summary_index" in existing.payload:
            merged.payload["summary_index"] = existing.payload["summary_index"]
            merged.payload["summary_text"] = (
                existing.payload["summary_text"] + incoming.payload["summary_text"]
            )
        return merged
    if existing.event_type != TOOL_CALL_DELTA_EVENT:
        return None

    existing_id = existing.payload.get("tool_call_id")
    if (
        not isinstance(existing_id, str)
        or incoming.payload.get("tool_call_id") != existing_id
        or "previous_tool_call_id" in incoming.payload
    ):
        return None
    payload = dict(existing.payload)
    for key in ("name_delta", "arguments_delta"):
        combined = f"{existing.payload.get(key, '')}{incoming.payload.get(key, '')}"
        if combined:
            payload[key] = combined
    if "preview_arguments" in incoming.payload:
        payload["preview_arguments"] = incoming.payload["preview_arguments"]
    return StreamingVisibleDelta(event_type=existing.event_type, payload=payload)


def _merge_text_visible_delta(
    existing: StreamingVisibleDelta,
    incoming: StreamingVisibleDelta,
    payload_key: str,
) -> StreamingVisibleDelta:
    return StreamingVisibleDelta(
        event_type=existing.event_type,
        payload={
            **existing.payload,
            payload_key: f"{existing.payload.get(payload_key, '')}"
            f"{incoming.payload.get(payload_key, '')}",
        },
    )


@dataclass
class _ToolCallFragments:
    synthetic_id_suffix: str
    provider_id: str | None = None
    name_text: str = ""
    arguments: StringIO = field(default_factory=StringIO)
    rejection: object = None
    preview: ToolArgumentPreview = field(default_factory=ToolArgumentPreview)

    @property
    def tool_call_id(self) -> str:
        """Return the Provider id, or a finalization-safe deterministic fallback."""
        return self.provider_id or f"tool_call_{self.synthetic_id_suffix}"

    def accept_provider_id(self, provider_id: str | None) -> None:
        """Adopt a real id whenever its stable stream slot supplies one."""
        if provider_id is not None:
            self.provider_id = provider_id

    def append(self, *, name_delta: str, arguments_delta: str) -> None:
        """Append true deltas verbatim.

        Adapters own wire snapshots and emit only unseen suffixes. Repeated or
        prefix-overlapping bytes are therefore meaningful content, including
        a second identical top-level argument value that finalization expands
        into a sibling Call.
        """
        self.name_text += name_delta
        self.arguments.write(arguments_delta)

    def arguments_closed(self) -> bool:
        """Whether the call has a name and its arguments form one complete JSON value."""
        text = self.arguments.getvalue().strip()
        if not self.name_text or not text:
            return False
        try:
            json.loads(text)
        except ValueError:
            return False
        return True

    def to_tool_calls(self) -> list[JsonObject]:
        return normalize_tool_call_candidates(
            tool_call_id=self.provider_id,
            name=self.name_text,
            arguments=self.arguments.getvalue(),
            fallback_id=f"tool_call_{self.synthetic_id_suffix}",
            rejection=self.rejection,
        )


def _stream_delta(delta: JsonObject) -> JsonObject:
    """Check the event before the read timer or a consumer inspects its fields."""
    if _require_delta_type(delta) == "provider_retry":
        delay = delta.get("delay_seconds", 0)
        if type(delay) not in (int, float) or not 0 <= delay <= sys.float_info.max:
            # This hint is optional. Keep the retry event without letting
            # an unusable delay break the stream or disable the stall timer.
            delta = dict(delta)
            del delta["delay_seconds"]
    return delta


def _require_delta_type(delta: JsonObject) -> str:
    return _require_delta_string(delta if isinstance(delta, dict) else {}, "type")


def _require_delta_string(delta: JsonObject, key: str) -> str:
    value = delta.get(key)
    if not isinstance(value, str) or not value:
        raise StreamingDeltaError(f"streaming delta {key} must be a non-empty string")
    return value


def _optional_delta_string(delta: JsonObject, key: str) -> str:
    value = delta.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StreamingDeltaError(f"streaming delta {key} must be a string")
    return value


def _tool_call_stream_slot(delta: JsonObject) -> tuple[str, str]:
    slot = delta.get("slot")
    if isinstance(slot, int) and not isinstance(slot, bool):
        return f"index:{slot}", str(slot)
    if isinstance(slot, str) and slot:
        return f"slot:{slot}", slot

    provider_id = _require_delta_string(delta, "id")
    return f"id:{provider_id}", provider_id


def _optional_tool_call_provider_id(delta: JsonObject) -> str | None:
    provider_id = delta.get("id")
    if provider_id is None:
        return None
    return _require_delta_string(delta, "id")
