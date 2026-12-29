"""Calendar catalog decoding and lossless serialization of retained and pending entries."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.calendar._events import (
    CALENDAR_EVENTS_FORMAT,
    CalendarEvent,
    _claimed_occurrences,
    _load_events_document,
    _read_event,
    is_legacy_events_document,
)
from core.calendar.errors import CalendarReadError, CalendarStorageError
from core.config_validation import JsonDiagnostic
from core.json_documents import (
    check_json_document_writable,
    has_retained_id,
)
from core.utils.logging import get_logger

_LOGGER = get_logger("calendar.service")


@dataclass(slots=True)
class EventDocument:
    path: Path
    invalid_entries: list[Any] = field(default_factory=list)
    claimed_occurrences: dict[str, tuple[str, str]] = field(default_factory=dict)
    replace_legacy: bool = False

    def read(
        self,
    ) -> tuple[dict[str, CalendarEvent], dict[str, Any] | None, dict[str, Any] | None]:
        document = _load_events_document(self.path)
        if document is None:
            raise CalendarReadError(f"Calendar storage disappeared while loading {self.path}")
        self.invalid_entries = []
        self.claimed_occurrences = {}
        if is_legacy_events_document(document):
            ignored = document.get("events")
            _LOGGER.warning(
                "Ignoring the calendar events of an earlier vBot version; the next change "
                "replaces them (events=%s)",
                len(ignored) if isinstance(ignored, list) else 0,
            )
            self.replace_legacy = True
            return {}, None, None
        events: dict[str, CalendarEvent] = {}
        self.claimed_occurrences = _claimed_occurrences(
            [*document["events"], document.get("pending_event")]
        )
        for index, item in enumerate(document["events"]):
            diagnostics: list[JsonDiagnostic] = []
            event = _read_event(diagnostics, f"$.events[{index}]", item, self.claimed_occurrences)
            if event is None:
                details = "; ".join(
                    f"{diagnostic.path}: {diagnostic.message}"
                    for diagnostic in diagnostics
                    if diagnostic.severity == "error"
                )
                _LOGGER.warning("Skipping invalid calendar event: %s", details)
                self.invalid_entries.append(item)
                continue
            if event.id in events:
                _LOGGER.warning(
                    "Skipping duplicate calendar event id at $.events[%d]: %s", index, event.id
                )
                self.invalid_entries.append(item)
                continue
            events[event.id] = event
        pending = document.get("pending_event")
        if "pending_event" in document and not isinstance(pending, dict):
            raise CalendarStorageError(
                "Invalid pending Calendar event; repair the Calendar catalog"
            )
        return events, pending, document.get("pending_job_change")

    def payload(self, events: dict[str, CalendarEvent]) -> list[Any]:
        return [
            event.to_dict()
            for event in sorted(events.values(), key=lambda item: (item.created_at, item.id))
        ] + self.invalid_entries

    def pending_event(
        self,
        events: dict[str, CalendarEvent],
        pending: dict[str, Any],
        witness: dict[str, Any] | None,
    ) -> CalendarEvent:
        """A creation reserves a fresh ID, an edit requires a job witness."""
        event = _read_event([], "$.pending_event", pending, self.claimed_occurrences)
        if (
            event is None
            or (event.id in events) != (witness is not None)
            or (witness is None and has_retained_id(self.invalid_entries, event.id))
        ):
            raise CalendarStorageError(
                "Invalid pending Calendar event; repair the Calendar catalog"
            )
        return event

    def check_legacy(self) -> None:
        previous = check_json_document_writable(self.path, CALENDAR_EVENTS_FORMAT)
        if previous is not None and not is_legacy_events_document(previous):
            raise CalendarStorageError("The legacy Calendar file changed. Reload it before saving.")
