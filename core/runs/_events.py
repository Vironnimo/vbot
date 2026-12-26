"""Run events, live fold, subscriptions and terminal replay retention."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime

from core.event_stream import ReplayEventStream
from core.runs._admission import RUN_KIND_FIELD, JsonObject, RunKind, RunStatus
from core.runs._timeline import RunTimeline

_LOGGER = logging.getLogger("vbot.runs")
DEFAULT_RUN_EVENT_RETENTION_LIMIT = 4096
DEFAULT_RUN_SUBSCRIBER_QUEUE_LIMIT = 4096
RUN_STARTED_EVENT = "run_started"
USER_MESSAGE_EVENT = "user_message_persisted"
COMPACTION_STARTED_EVENT = "compaction_started"
COMPACTION_ABORTED_EVENT = "compaction_aborted"
COMPACTION_COMPLETED_EVENT = "compaction_completed"
REASONING_EVENT = "reasoning"
ASSISTANT_OUTPUT_DELTA_EVENT = "assistant_output_delta"
REASONING_DELTA_EVENT = "reasoning_delta"
TOOL_CALL_DELTA_EVENT = "tool_call_delta"
STREAM_ATTEMPT_RESTARTED_EVENT = "stream_attempt_restarted"
TOOL_CALL_OUTPUT_EVENT = "tool_call_output"
TOOL_CALL_STARTED_EVENT = "tool_call_started"
TOOL_CALL_RESULT_EVENT = "tool_call_result"
ASSISTANT_OUTPUT_EVENT = "assistant_output"
ERROR_MESSAGE_PERSISTED_EVENT = "error_message_persisted"
MODEL_FALLBACK_ACTIVATED_EVENT = "model_fallback_activated"
GOAL_EVENT_RECORDED_EVENT = "goal_event_recorded"
SUBAGENT_MESSAGE_RECORDED_EVENT = "subagent_message_recorded"
WIDGET_STATE_RECORDED_EVENT = "widget_state_recorded"
MODEL_STEP_USAGE_EVENT = "model_step_usage"
RUN_CHANGE_STATS_EVENT = "run_change_stats"
PROVIDER_HEARTBEAT_EVENT = "provider_heartbeat"
PROVIDER_REQUEST_STATUS_EVENT = "provider_request_status"
PROVIDER_USAGE_LIMIT_WARNING_EVENT = "provider_usage_limit_warning"
RUN_COMPLETED_EVENT = "run_completed"
RUN_FAILED_EVENT = "run_failed"
RUN_CANCELLED_EVENT = "run_cancelled"
RUN_INTERRUPTED_EVENT = "run_interrupted"
TERMINAL_EVENT_TYPES = {
    RUN_COMPLETED_EVENT,
    RUN_FAILED_EVENT,
    RUN_CANCELLED_EVENT,
    RUN_INTERRUPTED_EVENT,
}
# High-rate fragments that only matter to a consumer following the Run live:
# streamed text and Tool argument chunks, Tool output chunks, attempt resets
# and Provider liveness. The authoritative events they build up to follow them
# (``reasoning``, ``assistant_output``, ``tool_call_result``), and none of them
# is Session history.
TRANSIENT_EVENT_TYPES = frozenset(
    {
        ASSISTANT_OUTPUT_DELTA_EVENT,
        REASONING_DELTA_EVENT,
        TOOL_CALL_DELTA_EVENT,
        TOOL_CALL_OUTPUT_EVENT,
        STREAM_ATTEMPT_RESTARTED_EVENT,
        PROVIDER_HEARTBEAT_EVENT,
        "speech_playback",
    }
)
# Replay bound for a terminal Run: the terminal event plus the unbroken run of
# non-transient events right before it. The final Model step ends with at most
# its reasoning, Assistant output, request status, usage and change totals, so
# the settled ending, including the final answer, fits with headroom while
# every retained terminal Run costs O(1) events instead of the live window.
FINISHED_RUN_REPLAY_LIMIT = 16
RUN_AGENT_ACTIVITY_FIELD = "contributes_to_agent_activity"


@dataclass(frozen=True)
class RunEvent:
    """Provider-agnostic visible event in a run timeline."""

    sequence: int
    run_id: str
    agent_id: str
    session_id: str
    type: str
    # The project anchor the emitting run executes under (``None`` for an
    # identity run). ``agent_id`` stays bare; the project rides as a sibling
    # field so a consumer can rebuild the outside ``agent@project`` address.
    project_id: str | None = None
    run_kind: RunKind = RunKind.USER
    contributes_to_agent_activity: bool = True
    payload: JsonObject = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> JsonObject:
        """Return a JSON-compatible event dictionary."""
        data: JsonObject = {
            "sequence": self.sequence,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            RUN_KIND_FIELD: self.run_kind.value,
            "type": self.type,
            "payload": dict(self.payload),
            "timestamp": self.timestamp,
        }
        if not self.contributes_to_agent_activity:
            data[RUN_AGENT_ACTIVITY_FIELD] = False
        return data


class RunEvents:
    """Keep the live projection and bounded replay on the same event sequence."""

    def __init__(
        self, run_id: str, timestamp: str, event_retention_limit: int, subscriber_queue_limit: int
    ) -> None:
        self.status = RunStatus.RUNNING
        # The current semantic output must survive bounded raw-event replay.
        # Attached readers may retain this object through settlement; late
        # readers reconstruct the finished Run from canonical Session history.
        self.timeline: RunTimeline | None = RunTimeline(run_id, timestamp=timestamp)
        self._timeline_changed: asyncio.Event | None = None
        self._next_sequence = 1
        self._event_stream = ReplayEventStream[RunEvent](
            event_retention_limit=event_retention_limit,
            subscriber_queue_limit=subscriber_queue_limit,
            sequence_of=lambda event: event.sequence,
            terminal_when=lambda event: event.type in TERMINAL_EVENT_TYPES,
            # Capturing self would keep every pruned Run and its result until cyclic GC.
            on_lagged=lambda: _LOGGER.warning("Evicted lagging run subscriber for run %s", run_id),
        )

    @property
    def events(self) -> list[RunEvent]:
        """Return a new list holding the retained replay window.

        Each access copies the window; read :attr:`last_sequence` when only
        the newest sequence is needed.
        """
        return self._event_stream.events

    @property
    def last_sequence(self) -> int:
        """Return the newest emitted event sequence, or 0 before the first event."""
        return self._next_sequence - 1

    @property
    def subscriber_count(self) -> int:
        """Return the number of active live event subscribers."""

        return self._event_stream.subscriber_count

    def _publish(self, event: RunEvent) -> None:
        event_type = event.type
        self._next_sequence += 1
        if self.timeline is not None:
            try:
                if event_type not in {
                    ASSISTANT_OUTPUT_DELTA_EVENT,
                    REASONING_DELTA_EVENT,
                } or not self.timeline.append_text_delta(
                    event_type, event.payload, event.sequence, event.timestamp
                ):
                    self.timeline.apply(event.to_dict())
            except Exception, asyncio.CancelledError:
                if event_type not in TERMINAL_EVENT_TYPES:
                    raise
                # The outcome is already committed. A broken live projection
                # must still wake subscribers and release the Session Queue.
                _LOGGER.exception("Terminal timeline update failed for Run %s", event.run_id)
        if self._timeline_changed is not None:
            self._timeline_changed.set()
            self._timeline_changed = None
        self._event_stream.publish(event)

    async def wait_timeline_change(self, after_sequence: int) -> None:
        """Wait for newer semantic output without retaining a queue of deltas."""
        while self.last_sequence <= after_sequence:
            if self._timeline_changed is None:
                self._timeline_changed = asyncio.Event()
            await self._timeline_changed.wait()

    async def subscribe(
        self, *, after_sequence: int = 0, exclude_types: frozenset[str] = frozenset()
    ) -> AsyncGenerator[RunEvent]:
        """Replay retained events, then stream live events until a terminal event.

        A subscription opened after the Run finished replays only the settled
        ending that terminal retention keeps, always including the terminal event.
        """
        async with aclosing(
            self._event_stream.subscribe(
                after_sequence=after_sequence,
                live=self.status == RunStatus.RUNNING,
                include=(lambda event: event.type not in exclude_types) if exclude_types else None,
            )
        ) as events:
            async for event in events:
                yield event

    async def subscribe_with_heartbeats(
        self,
        *,
        after_sequence: int = 0,
        idle_interval_seconds: float,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[RunEvent | None]:
        """Follow Run events, yielding None when the live subscription is idle."""
        async with aclosing(
            self._event_stream.subscribe(
                after_sequence=after_sequence,
                live=self.status == RunStatus.RUNNING,
                idle_interval_seconds=idle_interval_seconds,
                stop_event=stop_event,
            )
        ) as events:
            async for event in events:
                yield event

    def _finish_events(self) -> None:
        self._event_stream.compact(
            limit=FINISHED_RUN_REPLAY_LIMIT,
            keep=lambda event: event.type not in TRANSIENT_EVENT_TYPES,
        )
        self.timeline = None
