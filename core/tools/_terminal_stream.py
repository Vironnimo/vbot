"""Sequenced output, screen snapshots and state changes for Terminal subscribers."""

from __future__ import annotations

from collections.abc import Callable

from core.event_stream import ReplayEventStream, retained_event_size
from core.utils.logging import get_logger

from . import _terminal_state as state
from ._terminal_state import TerminalInfo, TerminalSessionServices, TerminalStreamEvent

_LOGGER = get_logger("tools.terminal_manager")


class TerminalStream(ReplayEventStream[TerminalStreamEvent]):
    """Publish every Terminal event in the sequence of its initial snapshot."""

    def __init__(
        self, terminal_id: str, services: TerminalSessionServices, info: Callable[[], TerminalInfo]
    ) -> None:
        self.terminal_id = terminal_id
        self._services = services
        self._info = info
        self.sequence = 0
        super().__init__(
            event_retention_limit=state.TERMINAL_STREAM_RETENTION_EVENTS,
            subscriber_queue_limit=state.TERMINAL_STREAM_SUBSCRIBER_QUEUE_EVENTS,
            byte_limit=state.TERMINAL_STREAM_BYTE_LIMIT,
            size_of=retained_event_size,
            sequence_of=lambda event: int(event.get("sequence", 0)),
            terminal_when=lambda event: (
                event.get("type") == "terminal_state"
                and event.get("terminal", {}).get("state") in {"exited", "error"}
            ),
            on_lagged=lambda: _LOGGER.warning("Evicted lagging Terminal stream subscriber"),
        )

    def publish_output(self, text: str) -> None:
        self.sequence += 1
        self.publish({"type": "terminal_output", "sequence": self.sequence, "data": text})

    def publish_snapshot(self, ansi: str) -> None:
        self.sequence += 1
        self.publish(
            {
                "type": "terminal_snapshot",
                "sequence": self.sequence,
                "terminal": self._services.operator_summary(self._info()),
                "ansi": ansi,
            }
        )

    def publish_state(self) -> None:
        self.sequence += 1
        self.publish(
            {
                "type": "terminal_state",
                "sequence": self.sequence,
                "terminal": self._services.operator_summary(self._info()),
            }
        )
        self._services.changed(self.terminal_id)
