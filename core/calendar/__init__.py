"""Calendar domain public API."""

from core.calendar._events import occurrence_id, parse_occurrence_id
from core.calendar._projection import CalendarProjection
from core.calendar.errors import (
    CalendarEventNotFoundError,
    CalendarPendingRecoveryError,
    CalendarReadError,
    CalendarServiceError,
    CalendarStorageError,
    CalendarSyncError,
    CalendarValidationError,
    EventJobTargetMissingError,
)
from core.calendar.event_jobs import BoundJob, EventJobs
from core.calendar.service import (
    MAX_CALENDAR_EVENTS,
    CalendarEvent,
    CalendarService,
    EventOccurrence,
    FreeSlot,
    validate_calendar_events_data,
    validate_calendar_events_file,
)
from core.calendar.when import WHEN_GRAMMAR, parse_when

__all__ = [
    "MAX_CALENDAR_EVENTS",
    "WHEN_GRAMMAR",
    "BoundJob",
    "CalendarEvent",
    "CalendarEventNotFoundError",
    "CalendarPendingRecoveryError",
    "CalendarProjection",
    "CalendarReadError",
    "CalendarService",
    "CalendarServiceError",
    "CalendarStorageError",
    "CalendarSyncError",
    "CalendarValidationError",
    "EventJobTargetMissingError",
    "EventJobs",
    "EventOccurrence",
    "FreeSlot",
    "occurrence_id",
    "parse_occurrence_id",
    "parse_when",
    "validate_calendar_events_data",
    "validate_calendar_events_file",
]
