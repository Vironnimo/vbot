"""Calendar event catalog, occurrence changes, expansion and free-time search."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path
from time import monotonic
from typing import Any, override

from core.calendar._events import (
    CALENDAR_EVENTS_FORMAT,
    DEFAULT_ALL_DAY_DURATION_DAYS,
    DEFAULT_EVENT_DURATION_MINUTES,
    FIND_FREE_MAX_RESULTS,
    FIND_FREE_ROUNDING_MINUTES,
    MAX_CALENDAR_EVENTS,
    MAX_DESCRIPTION_LENGTH,
    MAX_DURATION_DAYS,
    MAX_DURATION_MINUTES,
    MAX_EXDATES_PER_EVENT,
    MAX_LOCATION_LENGTH,
    MAX_OCCURRENCES_PER_EVENT,
    MAX_OVERRIDES_PER_EVENT,
    MAX_TITLE_LENGTH,
    OVERRIDE_FIELDS,
    CalendarEvent,
    EventOccurrence,
    FreeSlot,
    _can_name_occurrences,
    _check_event,
    _check_stored_span,
    _check_year,
    _claimed_occurrences,
    _clone_event,
    _load_events_document,
    _optional_text,
    _read_event,
    _required_text,
    is_legacy_events_document,
    occurrence_key,
    validate_calendar_events_data,
    validate_calendar_events_file,
)
from core.calendar._expansion import (
    local_time,
    occurrence_keys,
)
from core.calendar._projection import CalendarProjection
from core.calendar._time import (
    _default_timezone,
    _parse_iso_datetime,
    _resolve_zone,
    _utc_now_iso,
    input_span,
    span_in_new_zone,
    span_length,
)
from core.calendar.errors import (
    CalendarEventNotFoundError,
    CalendarPendingRecoveryError,
    CalendarReadError,
    CalendarServiceError,
    CalendarStorageError,
    CalendarSyncError,
    CalendarValidationError,
)
from core.calendar.event_jobs import BoundJob, EventJobs
from core.calendar.recurrence import (
    FIRST_EVENT_YEAR,
    LAST_EVENT_YEAR,
    normalize_rrule,
    parse_date_string,
)
from core.calendar.when import looks_like_date
from core.config_validation import JsonDiagnostic
from core.json_documents import (
    JsonDocumentWriteError,
    check_json_document_writable,
    has_retained_id,
    write_json_document,
)
from core.utils.atomic import AtomicWriteSyncError
from core.utils.file_status import exists_strict
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

_LOGGER = get_logger("calendar.service")
_CALENDAR_WORKERS = BoundedWorkerPool(name="calendar", max_workers=2)
# Who caused a mutation when the caller does not say (direct in-process callers).
_DEFAULT_ACTOR = "internal"
_EVENT_INPUT_FIELDS = frozenset(
    ("title", "description", "location", "start", "end", "rrule", "timezone")
)
_DEFAULT_LENGTH = timedelta(minutes=DEFAULT_EVENT_DURATION_MINUTES)
_DEFAULT_DAYS = timedelta(days=DEFAULT_ALL_DAY_DURATION_DAYS)
_ONE_DAY = timedelta(days=1)
type PrepareJobChange = Callable[[str, bool], Awaitable[None]]
type ReminderChange = Callable[[CalendarEvent, PrepareJobChange], Awaitable[None]]

__all__ = [
    "MAX_CALENDAR_EVENTS",
    "MAX_EXDATES_PER_EVENT",
    "MAX_OCCURRENCES_PER_EVENT",
    "MAX_TITLE_LENGTH",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_LOCATION_LENGTH",
    "MAX_DURATION_MINUTES",
    "MAX_DURATION_DAYS",
    "DEFAULT_EVENT_DURATION_MINUTES",
    "DEFAULT_ALL_DAY_DURATION_DAYS",
    "FIND_FREE_MAX_RESULTS",
    "FIND_FREE_ROUNDING_MINUTES",
    "EventOccurrence",
    "FreeSlot",
    "CalendarEvent",
    "validate_calendar_events_file",
    "validate_calendar_events_data",
    "CalendarService",
]


class CalendarService(CalendarProjection):
    """Manage persisted calendar events, their occurrences, expansion and free-slot search.

    Input times without an offset are local times of the server zone; times with
    an offset name their instant. A new timed event keeps its times in the
    server zone of its creation; an all-day event keeps dates and follows the
    server zone.

    Jobs that run at an event's occurrences belong to the owner bound with
    :meth:`bind_event_jobs`: it may refuse an event change and deletes an
    event's jobs with the event. Changes and deletions run one at a time.
    """

    def __init__(self, data_root: str | Path, *, tz: str | tzinfo | None = None) -> None:
        self._data_root = Path(data_root).expanduser()
        self._calendar_dir = self._data_root / "calendar"
        self._events_path = self._calendar_dir / "events.json"
        self._timezone = _resolve_zone(tz) if isinstance(tz, str) else (tz or _default_timezone())
        self._events: dict[str, CalendarEvent] = {}
        self._invalid_event_entries: list[Any] = []
        self._skipped_events = False
        self._claimed_occurrences: dict[str, tuple[str, str]] = {}
        self._storage_load_error: CalendarStorageError | None = None
        self._events_loaded = False
        self._retry_load_after = 0.0
        # The file holds the events of an earlier vBot version: the next save replaces it.
        self._replace_legacy_document = False
        self._changed_callbacks: set[Callable[[], None]] = set()
        self._event_jobs: EventJobs | None = None
        self._binding: CalendarEvent | None = None
        self._pending_binding_id: str | None = None
        self._recovery_to_announce = False
        self._edits = asyncio.Lock()
        self._load_lock = asyncio.Lock()

    def bind_event_jobs(self, event_jobs: EventJobs) -> None:
        """Ask ``event_jobs`` before event changes and tell it about deleted events."""
        self._event_jobs = event_jobs

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to persisted calendar changes and return an unsubscribe function."""
        self._changed_callbacks.add(callback)

        def unsubscribe() -> None:
            self._changed_callbacks.discard(callback)

        return unsubscribe

    def set_timezone(self, timezone_name: str) -> None:
        """Apply a new application timezone to future local-time operations."""
        timezone = _resolve_zone(timezone_name)
        if timezone == self._timezone:
            return
        self._timezone = timezone
        self._notify_changed()

    # -- events ---------------------------------------------------------------------------

    def create_event(
        self,
        *,
        title: str,
        start: str,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        rrule: str | None = None,
        timezone: str | None = None,
        kind: str = "event",
        actor: str = _DEFAULT_ACTOR,
    ) -> CalendarEvent:
        """Create and persist a new event.

        ``start`` is a date (an all-day event) or a time; ``end`` has the same
        form and is exclusive, one hour or one day after the start when omitted.
        An all-day end on the start day means that one day. A reminder instead
        uses its start as a single point and occupies no time. ``rrule`` is an RFC 5545 RRULE.
        """
        if self._edits.locked():
            raise RuntimeError("Use create_event_async while Calendar mutations are active")
        event = self._new_event(
            title=title,
            start=start,
            end=end,
            description=description,
            location=location,
            rrule=rrule,
            timezone=timezone,
            kind=kind,
            actor=actor,
        )
        self._store(event, None)
        _LOGGER.info(
            "Calendar event created (event=%s recurring=%s actor=%s)",
            event.id,
            event.recurring,
            actor,
        )
        return _clone_event(event)

    def _new_event(
        self,
        *,
        title: str,
        start: str,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        rrule: str | None = None,
        timezone: str | None = None,
        kind: str = "event",
        actor: str = _DEFAULT_ACTOR,
    ) -> CalendarEvent:
        """Build and validate an event against the current committed catalog."""
        self._ensure_events_loaded()
        if kind not in ("event", "reminder"):
            raise CalendarValidationError("kind must be event or reminder")
        if len(self._events) >= MAX_CALENDAR_EVENTS:
            raise CalendarValidationError(
                f"The calendar stores at most {MAX_CALENDAR_EVENTS} events; delete old ones first"
            )
        fields: dict[str, Any] = {"start": start}
        if end is not None:
            fields["end"] = end
        if timezone is not None:
            fields["timezone"] = timezone
        start_text, end_text, tz_name, start_utc, end_utc = self._event_times(
            fields, None, point=kind == "reminder"
        )
        now = _utc_now_iso()
        event = CalendarEvent(
            id=new_id(
                "evt",
                claim=lambda candidate: (
                    candidate not in self._events
                    and not has_retained_id(self._invalid_event_entries, candidate)
                ),
            ),
            title=_required_text(title, "title", MAX_TITLE_LENGTH),
            kind=kind,
            description=_optional_text(description, "description", MAX_DESCRIPTION_LENGTH),
            location=_optional_text(location, "location", MAX_LOCATION_LENGTH),
            start=start_text,
            end=end_text,
            tz_name=tz_name,
            start_utc=start_utc,
            end_utc=end_utc,
            rrule=_event_rule(rrule, start_text, tz_name, start_utc),
            created_at=now,
            updated_at=now,
        )
        return event

    async def load(self, *, allow_degraded: bool = False) -> None:
        """Load off the Event Loop, retrying an unavailable catalog at a bounded rate."""
        async with self._load_lock:
            retry = self._storage_load_error is not None and monotonic() >= self._retry_load_after
            if not self._events_loaded or retry:
                await _CALENDAR_WORKERS.run(self._load_catalog, allow_degraded=allow_degraded)
                self._announce_recovery()
            else:
                self._ensure_events_loaded(allow_degraded=allow_degraded)

    def projection(self) -> CalendarProjection:
        """Capture committed events and timezone without sharing mutable records."""
        self._ensure_events_loaded(allow_degraded=True)
        return CalendarProjection(
            self._events.values(),
            self._timezone,
            load_error=self._storage_load_error,
            skipped_events=self._skipped_events,
        )

    async def create_event_async(self, **fields: Any) -> CalendarEvent:
        """Create durably without blocking; publish only after persistence succeeds."""
        await self.load()
        async with self._edits:
            event = await _CALENDAR_WORKERS.run(self._new_event, **fields)
            await settle_before_cancelling(self._commit_events({**self._events, event.id: event}))
        _LOGGER.info(
            "Calendar event created (event=%s recurring=%s actor=%s)",
            event.id,
            event.recurring,
            fields.get("actor", _DEFAULT_ACTOR),
        )
        return _clone_event(event)

    async def create_bound_event[T](
        self, bind: Callable[[CalendarEvent], Awaitable[T]], **fields: Any
    ) -> tuple[CalendarEvent, T]:
        """Publish an event only after its new jobs or converted job are durable.

        The pending record reserves the complete event across process loss. The
        binding operation can validate its target while ordinary reads and the
        scheduler still see only committed events.
        """
        await self.load()
        async with self._edits:
            event = await _CALENDAR_WORKERS.run(self._new_event, **fields)

            async def commit() -> T:
                await _CALENDAR_WORKERS.run(
                    self._write_events,
                    self._events_payload(self._events),
                    self._replace_legacy_document,
                    pending_event=event.to_dict(),
                )
                self._replace_legacy_document = False
                self._binding = event
                try:
                    try:
                        result = await bind(_clone_event(event))
                    except Exception as error:
                        if await self._recover_bound_event(event):
                            raise CalendarServiceError(
                                f"Calendar entry {event.id} and its jobs were saved. "
                                "Check the entry before retrying."
                            ) from error
                        raise
                    try:
                        await self._commit_events({**self._events, event.id: event})
                    except CalendarSyncError:
                        raise
                    except CalendarStorageError:
                        if not await self._recover_bound_event(event):
                            raise
                    return result
                finally:
                    self._binding = None

            bound = await settle_before_cancelling(commit())
        _LOGGER.info(
            "Calendar event created (event=%s recurring=%s actor=%s)",
            event.id,
            event.recurring,
            fields.get("actor", _DEFAULT_ACTOR),
        )
        return _clone_event(event), bound

    async def _recover_bound_event(self, event: CalendarEvent) -> bool:
        try:
            await _CALENDAR_WORKERS.run(self._load_catalog, allow_degraded=False)
        except CalendarStorageError as error:
            # A new job may already have exhausted its task while its event was hidden.
            # Wake it into the scheduler's bounded retry path for unavailable calendars.
            self._notify_changed()
            if isinstance(error, CalendarPendingRecoveryError):
                raise
            raise CalendarServiceError(
                f"Cannot confirm whether calendar entry {event.id} and its jobs were saved. "
                "Check that entry after storage recovers before retrying."
            ) from error
        self._announce_recovery()
        return event == self._events.get(event.id)

    async def check_binding_removal(self, event_id: str) -> None:
        """Keep durable binding evidence until a prepared Calendar write settles."""
        await self.load(allow_degraded=True)
        if self._pending_binding_id == event_id or (
            self._binding is not None and self._binding.id == event_id
        ):
            raise CalendarStorageError(
                f"Calendar entry {event_id} has a pending notification change. "
                "Wait for Calendar storage to recover before removing its job binding."
            )

    def get_binding_event(self, event_id: str) -> CalendarEvent:
        """The target Cron validates or counts towards capacity, including the pending binding."""
        if self._binding is not None and self._binding.id == event_id:
            return _clone_event(self._binding)
        return self.get_event(event_id)

    async def update_event(
        self, event_id: str, *, actor: str = _DEFAULT_ACTOR, **fields: Any
    ) -> CalendarEvent:
        """Change a whole event: title, description, location, start, end or rrule.

        Omitted fields keep their value. A new start alone keeps the event's
        length; an empty or null rrule stops the repetition. A repeating
        event's removed and changed occurrences move with a moved start where
        the new rule produces them there, else stay where it still produces
        them; the others lose their changes. A change between timed and
        all-day carries them over by their local date. Colliding exceptions
        refuse the entire update.
        """
        return await self.update_event_fields(event_id, fields, actor=actor)

    async def update_event_fields(
        self,
        event_id: str,
        fields: dict[str, Any],
        *,
        actor: str,
        change_reminders: ReminderChange | None = None,
    ) -> CalendarEvent:
        """Apply one event patch and an optional coordinated change to its notifications."""
        await self.load()
        self._event(event_id)
        unknown_fields = sorted(set(fields) - _EVENT_INPUT_FIELDS)
        if unknown_fields:
            raise CalendarValidationError(
                f"Unsupported calendar event fields: {', '.join(unknown_fields)}"
            )
        async with self._edits:
            event = self._event(event_id)
            candidate = await _CALENDAR_WORKERS.run(self._updated_event, event, fields)
            changed = _changed_fields(event, candidate)
            if changed:
                candidate.updated_at = _utc_now_iso()
            if change_reminders is not None:
                await settle_before_cancelling(
                    self._update_with_reminders(candidate, event, change_reminders)
                )
            elif changed:
                await self._store_change(candidate, event)
            if not changed:
                return _clone_event(event)
        _LOGGER.info(
            "Calendar event updated (event=%s fields=%s actor=%s)",
            event_id,
            ",".join(changed),
            actor,
        )
        return _clone_event(candidate)

    async def _update_with_reminders(
        self, candidate: CalendarEvent, previous: CalendarEvent, change_reminders: ReminderChange
    ) -> None:
        """Prepare a two-catalog update only when both the event and its jobs change."""
        _check_event(candidate)
        staged = False

        async def prepare(job_id: str, present: bool) -> None:
            nonlocal staged
            if previous != candidate:
                staged = True
                await _CALENDAR_WORKERS.run(
                    self._write_events,
                    self._events_payload(self._events),
                    self._replace_legacy_document,
                    pending_event=candidate.to_dict(),
                    pending_job_change={"id": job_id, "present": present},
                )

        self._binding = candidate
        try:
            try:
                await change_reminders(_clone_event(candidate), prepare)
                if previous != candidate:
                    await self._commit_events({**self._events, candidate.id: candidate})
            except CalendarSyncError:
                raise
            except Exception:
                if not staged or not await self._recover_bound_event(candidate):
                    raise
        finally:
            self._binding = None

    async def delete_event(
        self, event_id: str, *, actor: str = _DEFAULT_ACTOR
    ) -> tuple[BoundJob, ...]:
        """Delete one event with all its occurrences and the jobs bound to it.

        Returns the deleted jobs. When they cannot be deleted, the event stays
        deleted and their owner's error is raised; such jobs no longer run.
        """
        await self.load()
        async with self._edits:
            self._event(event_id)
            if has_retained_id(self._invalid_event_entries, event_id):
                raise CalendarStorageError(
                    f"Calendar event {event_id} has a duplicate ID in {self._events_path}. "
                    "Repair the duplicate before deleting the event."
                )
            return await settle_before_cancelling(self._delete_event(event_id, actor=actor))

    async def _delete_event(self, event_id: str, *, actor: str) -> tuple[BoundJob, ...]:
        """Finish the admitted deletion through its bound jobs before honoring cancellation."""
        remaining = {key: event for key, event in self._events.items() if key != event_id}
        try:
            await self._commit_events(remaining)
        except CalendarSyncError:
            # The deletion is already visible. Retire its jobs even when the
            # directory flush failed, as for any other published deletion.
            if self._event_jobs is not None:
                await self._event_jobs.event_deleted(event_id, actor=actor)
            raise
        _LOGGER.info("Calendar event deleted (event=%s actor=%s)", event_id, actor)
        if self._event_jobs is None:
            return ()
        return await self._event_jobs.event_deleted(event_id, actor=actor)

    # -- occurrences ------------------------------------------------------------------------

    def _editable_occurrence(self, occurrence_id: str) -> tuple[CalendarEvent, str]:
        event, key = self._occurrence_target(occurrence_id)
        if key is None:
            raise CalendarEventNotFoundError(f"Calendar occurrence not found: {occurrence_id}")
        # Compare parsed keys so spelling out zero seconds cannot bypass a conflict.
        if (event.id, key) in self._claimed_occurrences.values():
            raise CalendarStorageError(
                f"Calendar occurrence {occurrence_id} conflicts with a stored event ID. "
                "Run vbot doctor config and repair the ID before changing this occurrence."
            )
        return event, key

    async def update_occurrence(
        self,
        occurrence_id: str,
        *,
        times_in_event_zone: bool = False,
        actor: str = _DEFAULT_ACTOR,
        **fields: Any,
    ) -> EventOccurrence:
        """Change one occurrence of a repeating event: title, description, location, start, end.

        The rest of the series stays as it is. A new start alone keeps the
        occurrence's length; the occurrence keeps the event's kind (timed or
        all-day). Local inputs use the application zone unless times_in_event_zone
        selects the series zone. Explicit offsets always name instants.
        A change back to the series' own value drops that change.
        """
        await self.load()
        unknown_fields = sorted(set(fields) - (OVERRIDE_FIELDS - {"start_utc", "end_utc"}))
        if unknown_fields:
            raise CalendarValidationError(
                f"Unsupported calendar occurrence fields: {', '.join(unknown_fields)}"
            )
        async with self._edits:
            return await self._update_occurrence(occurrence_id, fields, actor, times_in_event_zone)

    async def _update_occurrence(
        self, occurrence_id: str, fields: dict[str, Any], actor: str, times_in_event_zone: bool
    ) -> EventOccurrence:
        event, key = self._editable_occurrence(occurrence_id)
        current = await _CALENDAR_WORKERS.run(self._occurrence, event, key)
        override = dict(event.overrides.get(key, {}))
        if "title" in fields:
            override["title"] = _required_text(fields["title"], "title", MAX_TITLE_LENGTH)
        if "description" in fields:
            override["description"] = _optional_text(
                fields["description"], "description", MAX_DESCRIPTION_LENGTH
            )
        if "location" in fields:
            override["location"] = _optional_text(
                fields["location"], "location", MAX_LOCATION_LENGTH
            )
        if "start" in fields or "end" in fields:
            times = self._occurrence_times(
                event, current, fields, times_in_event_zone=times_in_event_zone
            )
            if times is not None:
                start, end, start_utc, end_utc = times
                override.update(start=start, end=end)
                if start_utc is not None:
                    override.update(start_utc=start_utc, end_utc=end_utc)
        override = _without_series_values(event, key, override)
        candidate = _clone_event(event)
        if override:
            candidate.overrides[key] = override
        else:
            candidate.overrides.pop(key, None)
        if candidate.overrides == event.overrides:
            return current
        if len(candidate.overrides) > MAX_OVERRIDES_PER_EVENT:
            raise CalendarValidationError(
                f"events allow at most {MAX_OVERRIDES_PER_EVENT} changed occurrences"
            )
        candidate.updated_at = _utc_now_iso()
        await self._store_change(candidate, event)
        _LOGGER.info(
            "Calendar occurrence updated (event=%s occurrence=%s fields=%s actor=%s)",
            event.id,
            key,
            ",".join(sorted(fields)),
            actor,
        )
        return await _CALENDAR_WORKERS.run(self._occurrence, candidate, key)

    async def delete_occurrence(
        self, occurrence_id: str, *, actor: str = _DEFAULT_ACTOR
    ) -> EventOccurrence:
        """Remove one occurrence of a repeating event (an RFC 5545 EXDATE); return it.

        The rest of the series stays; the occurrence's changes go with it.
        """
        await self.load()
        async with self._edits:
            event, key = self._editable_occurrence(occurrence_id)
            removed = await _CALENDAR_WORKERS.run(self._occurrence, event, key)
            if len(event.exdates) >= MAX_EXDATES_PER_EVENT:
                raise CalendarValidationError(
                    f"events allow at most {MAX_EXDATES_PER_EVENT} removed occurrences"
                )
            candidate = _clone_event(event)
            candidate.exdates = sorted([*event.exdates, key])
            candidate.overrides.pop(key, None)
            candidate.updated_at = _utc_now_iso()
            await self._store_change(candidate, event)
        _LOGGER.info(
            "Calendar occurrence removed (event=%s occurrence=%s actor=%s)", event.id, key, actor
        )
        return removed

    # -- event times ----------------------------------------------------------------------

    def _updated_event(self, event: CalendarEvent, fields: dict[str, Any]) -> CalendarEvent:
        """The event with ``fields`` applied, validated; occurrence keys follow its start."""
        candidate = _clone_event(event)
        if "title" in fields:
            candidate.title = _required_text(fields["title"], "title", MAX_TITLE_LENGTH)
        if "description" in fields:
            candidate.description = _optional_text(
                fields["description"], "description", MAX_DESCRIPTION_LENGTH
            )
        if "location" in fields:
            candidate.location = _optional_text(fields["location"], "location", MAX_LOCATION_LENGTH)
        if any(name in fields for name in ("start", "end", "timezone")):
            (
                candidate.start,
                candidate.end,
                candidate.tz_name,
                candidate.start_utc,
                candidate.end_utc,
            ) = self._event_times(fields, event, point=event.kind == "reminder")
        if "rrule" in fields:
            candidate.rrule = _event_rule(
                fields["rrule"],
                candidate.start,
                candidate.tz_name,
                candidate.start_utc,
                new_rule=fields["rrule"] != event.rrule,
            )
        elif candidate.rrule is not None and (
            candidate.start != event.start
            or candidate.tz_name != event.tz_name
            or candidate.start_utc != event.start_utc
        ):
            # The rule's meaning depends on the start (its weekday, UNTIL, BYHOUR).
            candidate.rrule = _event_rule(
                candidate.rrule,
                candidate.start,
                candidate.tz_name,
                candidate.start_utc,
                new_rule=False,
            )
        if candidate.rrule is None:
            candidate.exdates, candidate.overrides = [], {}
        elif not _can_name_occurrences(candidate.id):
            raise CalendarStorageError(
                f"Calendar event {candidate.id} cannot repeat because its ID lacks an underscore."
            )
        elif (candidate.start, candidate.rrule, candidate.tz_name, candidate.start_utc) != (
            event.start,
            event.rrule,
            event.tz_name,
            event.start_utc,
        ):
            _carry_occurrence_changes(candidate, event)
        return candidate

    def _event_times(
        self, fields: dict[str, Any], event: CalendarEvent | None, *, point: bool
    ) -> tuple[str, str, str | None, str | None, str | None]:
        """Read an event's local anchor, named zone and exact anchor endpoints."""
        system_zone = self._timezone
        requested = _resolve_zone(fields["timezone"]) if "timezone" in fields else None
        zone = requested or (
            _resolve_zone(event.tz_name) if event and event.tz_name else system_zone
        )
        input_zone = requested or system_zone
        existing_span = None
        if "start" in fields:
            start, own_zone = self._input_time(fields["start"], "start", zone, input_zone)
        else:
            assert event is not None
            start = local_time(event.start)
            own_zone = None if event.all_day else zone
        if (
            event is not None
            and own_zone is not None
            and event.start_utc is not None
            and event.end_utc is not None
            and start == local_time(event.start)
        ):
            existing_span = (event.start_utc, event.end_utc)
            if requested is not None and str(requested) != event.tz_name:
                existing_span = span_in_new_zone(
                    start, local_time(event.end), *existing_span, own_zone
                )
            # Echoing the start keeps an exact end across a fold. Choosing
            # the other instant of that same wall clock is still a move.
            if "start" in fields:
                requested_start = start.replace(tzinfo=own_zone).astimezone(UTC)
                if requested_start != datetime.fromisoformat(existing_span[0]):
                    existing_span = None
        all_day = own_zone is None
        if all_day and requested is not None:
            raise CalendarValidationError(
                "timezone applies to timed events; an all-day event uses dates"
            )
        if fields.get("end") is not None:
            end, end_zone = self._input_time(fields["end"], "end", zone, input_zone)
            if (end_zone is None) != all_day:
                raise CalendarValidationError(
                    "end must have the same date or date-time form as start"
                )
        elif point:
            end = start
        elif event is not None and event.all_day == all_day:
            if "start" not in fields or existing_span is not None:
                end = local_time(event.end)
            else:
                end = (
                    start + span_length(event.start, event.end, event.start_utc, event.end_utc)
                ).replace(fold=start.fold)
        else:
            end = (start + (_DEFAULT_DAYS if all_day else _DEFAULT_LENGTH)).replace(fold=start.fold)
        if all_day and end == start and not point:
            end = start + _ONE_DAY
        first, last = self._span_instants(start, end, own_zone, fields)
        if existing_span is not None:
            first = existing_span[0]
            if fields.get("end") is None:
                last = existing_span[1]
        if first is not None and last is not None and end <= start:
            end = start + (datetime.fromisoformat(last) - datetime.fromisoformat(first))
        _check_stored_span(start, end, first, last, all_day=all_day, point=point)
        return (
            occurrence_key(start, all_day=all_day),
            occurrence_key(end, all_day=all_day),
            None if all_day else str(zone),
            first,
            last,
        )

    def _occurrence_times(
        self,
        event: CalendarEvent,
        current: EventOccurrence,
        fields: dict[str, Any],
        *,
        times_in_event_zone: bool,
    ) -> tuple[str, str, str | None, str | None] | None:
        system_zone = self._timezone
        event_zone = _resolve_zone(event.tz_name) if event.tz_name else system_zone
        zone = None if event.all_day else event_zone
        input_zone = event_zone if times_in_event_zone else system_zone
        if zone is None:
            start = local_time(current.start)
        else:
            start = current.start_utc.astimezone(zone).replace(tzinfo=None)
        if fields.get("start") is not None:
            start, _ = self._input_time(
                fields["start"], "start", event_zone, input_zone, kind_of=event
            )
            if (
                zone is not None
                and fields.get("end") is None
                and start.replace(tzinfo=zone).astimezone(UTC) == current.start_utc
            ):
                # Keep the original span, including any exact end selection.
                return None
        if fields.get("end") is not None:
            end, _ = self._input_time(fields["end"], "end", event_zone, input_zone, kind_of=event)
        elif "start" not in fields:
            end = (
                local_time(current.end)
                if zone is None
                else current.end_utc.astimezone(zone).replace(tzinfo=None)
            )
        else:
            # A displayed end inside a spring gap has already shifted forward.
            # Move the stored wall-clock length of the override or the series.
            assert current.original_start is not None
            changes = event.overrides.get(current.original_start, {})
            if "start" in changes:
                length = span_length(
                    changes["start"],
                    changes["end"],
                    changes.get("start_utc"),
                    changes.get("end_utc"),
                )
            else:
                length = span_length(event.start, event.end, event.start_utc, event.end_utc)
            end = (start + length).replace(fold=start.fold)
        point = event.kind == "reminder"
        if event.all_day and end == start and not point:
            end = start + _ONE_DAY
        first, last = self._span_instants(start, end, zone, fields)
        if first is not None and last is not None and end <= start:
            end = start + (datetime.fromisoformat(last) - datetime.fromisoformat(first))
        _check_stored_span(start, end, first, last, all_day=event.all_day, point=point)
        return (
            occurrence_key(start, all_day=event.all_day),
            occurrence_key(end, all_day=event.all_day),
            first,
            last,
        )

    def _span_instants(
        self, start: datetime, end: datetime, zone: tzinfo | None, fields: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        if zone is None:
            return None, None
        end_text = fields.get("end")
        explicit_end = (
            end_text is not None and datetime.fromisoformat(end_text.strip()).tzinfo is not None
        )
        return input_span(start, end, zone, explicit_end=explicit_end)

    @staticmethod
    def _input_time(
        value: object,
        field_name: str,
        event_zone: tzinfo,
        input_zone: tzinfo,
        *,
        kind_of: CalendarEvent | None = None,
    ) -> tuple[datetime, tzinfo | None]:
        """Read local clock values in the event's zone; an offset names an exact instant."""
        if not isinstance(value, str) or not value.strip():
            raise CalendarValidationError(
                f"{field_name} must be a date (YYYY-MM-DD) or an ISO 8601 datetime"
            )
        text = value.strip()
        if looks_like_date(text):
            day = parse_date_string(text, field_name=field_name)
            if kind_of is not None and not kind_of.all_day:
                raise CalendarValidationError(
                    f"{field_name} must be a date-time: an occurrence keeps the event's kind"
                )
            _check_year(day.year, field_name)
            return datetime.combine(day, time.min), None
        if kind_of is not None and kind_of.all_day:
            raise CalendarValidationError(
                f"{field_name} must be a date: an occurrence keeps the event's kind"
            )
        parsed = _parse_iso_datetime(text, field_name=field_name)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=input_zone)
        try:
            local = parsed.astimezone(event_zone).replace(tzinfo=None)
        except OverflowError as error:
            raise CalendarValidationError(
                f"{field_name} must be between the years {FIRST_EVENT_YEAR} and {LAST_EVENT_YEAR}"
            ) from error
        local = local.replace(microsecond=0)
        _check_year(local.year, field_name)
        return local, event_zone

    # -- storage --------------------------------------------------------------------------

    async def _store_change(self, candidate: CalendarEvent, previous: CalendarEvent) -> None:
        """:meth:`_store` a changed event once the owner of its jobs accepts the change."""
        _check_event(candidate)
        if self._event_jobs is not None:
            await self._event_jobs.check_event_change(
                _clone_event(previous), _clone_event(candidate)
            )
        await settle_before_cancelling(
            self._commit_events({**self._events, candidate.id: candidate})
        )

    def _store(self, candidate: CalendarEvent, previous: CalendarEvent | None) -> None:
        """Validate ``candidate``, persist it in place of ``previous`` and announce the change."""
        _check_event(candidate)
        self._events[candidate.id] = candidate
        try:
            self._save_events()
        except CalendarSyncError:
            self._replace_legacy_document = False
            self._notify_changed()
            raise
        except Exception:
            if previous is None:
                self._events.pop(candidate.id, None)
            else:
                self._events[candidate.id] = previous
            raise
        self._notify_changed()

    def _load_events(
        self,
    ) -> tuple[dict[str, CalendarEvent], dict[str, Any] | None, dict[str, Any] | None]:
        self._ensure_storage_exists()
        document = _load_events_document(self._events_path) or {"events": []}
        self._invalid_event_entries = []
        self._claimed_occurrences = {}
        if is_legacy_events_document(document):
            ignored = document.get("events")
            _LOGGER.warning(
                "Ignoring the calendar events of an earlier vBot version; the next change "
                "replaces them (events=%s)",
                len(ignored) if isinstance(ignored, list) else 0,
            )
            self._replace_legacy_document = True
            return {}, None, None
        events: dict[str, CalendarEvent] = {}
        self._claimed_occurrences = _claimed_occurrences(
            [*document["events"], document.get("pending_event")]
        )
        for index, item in enumerate(document["events"]):
            diagnostics: list[JsonDiagnostic] = []
            event = _read_event(diagnostics, f"$.events[{index}]", item, self._claimed_occurrences)
            if event is None:
                details = "; ".join(
                    f"{diagnostic.path}: {diagnostic.message}"
                    for diagnostic in diagnostics
                    if diagnostic.severity == "error"
                )
                _LOGGER.warning("Skipping invalid calendar event: %s", details)
                self._invalid_event_entries.append(item)
                continue
            if event.id in events:
                _LOGGER.warning(
                    "Skipping duplicate calendar event id at $.events[%d]: %s", index, event.id
                )
                self._invalid_event_entries.append(item)
                continue
            events[event.id] = event
        pending = document.get("pending_event")
        if "pending_event" in document and not isinstance(pending, dict):
            raise CalendarStorageError(
                "Invalid pending Calendar event; repair the Calendar catalog"
            )
        return events, pending, document.get("pending_job_change")

    def _events_payload(self, events: dict[str, CalendarEvent]) -> list[Any]:
        return [
            event.to_dict()
            for event in sorted(events.values(), key=lambda item: (item.created_at, item.id))
        ] + self._invalid_event_entries

    async def _commit_events(self, events: dict[str, CalendarEvent]) -> None:
        """Persist a detached catalog before exposing it or notifying loop-owned consumers."""
        # A queued edit can have passed its initial load before another edit's
        # recovery found an unavailable catalog.
        self._ensure_events_loaded()
        payload = self._events_payload(events)
        sync_error = None
        try:
            await _CALENDAR_WORKERS.run(self._write_events, payload, self._replace_legacy_document)
        except CalendarSyncError as error:
            sync_error = error
        self._replace_legacy_document = False
        self._events = events
        self._notify_changed()
        if sync_error is not None:
            raise sync_error

    def _write_events(
        self,
        events: list[Any],
        replace_legacy: bool,
        *,
        pending_event: dict[str, Any] | None = None,
        pending_job_change: dict[str, Any] | None = None,
    ) -> None:
        self._ensure_storage_exists()
        try:
            if replace_legacy:
                previous = check_json_document_writable(self._events_path, CALENDAR_EVENTS_FORMAT)
                if previous is not None and not is_legacy_events_document(previous):
                    raise CalendarStorageError(
                        "The legacy Calendar file changed. Reload it before saving."
                    )
            write_json_document(
                self._events_path,
                {
                    "events": events,
                    **({"pending_event": pending_event} if pending_event is not None else {}),
                    **({"pending_job_change": pending_job_change} if pending_job_change else {}),
                },
                CALENDAR_EVENTS_FORMAT,
                reset=replace_legacy,
            )
        except JsonDocumentWriteError as error:
            raise CalendarStorageError(str(error)) from error
        except AtomicWriteSyncError as error:
            if pending_event is not None:
                # Only a preparation was written. No binding was attempted.
                raise CalendarStorageError(f"Cannot stage {self._events_path}: {error}") from error
            raise CalendarSyncError(
                "The calendar change was applied, but vBot could not confirm it will survive "
                "a system crash."
            ) from error
        except OSError as error:
            raise CalendarStorageError(f"Cannot write {self._events_path}: {error}") from error

    def _save_events(self) -> None:
        """Write the events, invalid entries verbatim, and unknown fields back.

        A file that no longer loads is never overwritten; one of an earlier vBot
        version is replaced.
        """
        self._write_events(self._events_payload(self._events), self._replace_legacy_document)
        self._replace_legacy_document = False

    def _notify_changed(self) -> None:
        for callback in tuple(self._changed_callbacks):
            try:
                callback()
            except Exception as error:
                _LOGGER.error(
                    "Calendar change callback failed: %s",
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )

    @override
    def _ensure_events_loaded(self, *, allow_degraded: bool = False) -> None:
        if self._events_loaded:
            super()._ensure_events_loaded(allow_degraded=allow_degraded)
        else:
            self._load_catalog(allow_degraded=allow_degraded)
        self._announce_recovery()

    def _announce_recovery(self) -> None:
        if self._recovery_to_announce:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # A synchronous worker read leaves the notification for its loop consumer.
                return
            self._recovery_to_announce = False
            self._notify_changed()

    def _load_catalog(self, *, allow_degraded: bool) -> None:
        retained: dict[str, CalendarEvent] | None = None
        try:
            events, pending, witness = self._load_events()
            # The final atomic write may already have replaced the file before reporting failure.
            recovered = self._binding is not None and self._binding == events.get(self._binding.id)
            if pending is not None:
                retained = events
                event = _read_event([], "$.pending_event", pending, self._claimed_occurrences)
                if (
                    event is None
                    or (event.id in events) != (witness is not None)
                    or (witness is None and has_retained_id(self._invalid_event_entries, event.id))
                ):
                    raise CalendarStorageError(
                        "Invalid pending Calendar event; repair the Calendar catalog"
                    )
                self._pending_binding_id = event.id
                if self._event_jobs is None:
                    raise CalendarStorageError(
                        "Cannot recover the pending Calendar event until Automations are available"
                    )
                if witness is None:
                    bound = self._event_jobs.has_persisted_event_binding(event.id)
                else:
                    bound = (
                        self._event_jobs.has_persisted_event_binding(event.id, witness["id"])
                        == witness["present"]
                    )
                if bound:
                    # Replace only the effective event. Keep the raw pending record
                    # (including unknown fields) ahead of any rejected duplicates.
                    unchanged = {key: item for key, item in events.items() if key != event.id}
                    payload = self._events_payload(unchanged)
                    payload.insert(len(unchanged), pending)
                else:
                    payload = self._events_payload(events)
                try:
                    self._write_events(payload, False)
                except CalendarSyncError as error:
                    # This write reconciles a previous operation. The request
                    # that triggered recovery has not applied any change.
                    raise CalendarStorageError("Cannot finish calendar recovery") from error
                if bound:
                    events[event.id] = event
                    recovered = True
            self._pending_binding_id = None
            self._events = events
            self._skipped_events = bool(self._invalid_event_entries)
            self._storage_load_error = None
            self._events_loaded = True
            if recovered:
                self._recovery_to_announce = True
        except CalendarStorageError as error:
            self._degrade_invalid_storage(error)
            if retained is not None:
                self._events = retained
            if not allow_degraded:
                raise

    def _degrade_invalid_storage(self, error: CalendarStorageError) -> None:
        """Keep the runtime available while preventing writes over unreadable data."""
        self._events = {}
        self._invalid_event_entries = []
        if self._storage_load_error is None or str(self._storage_load_error) != str(error):
            _LOGGER.error("Calendar storage is invalid; mutations are disabled: %s", error)
        self._storage_load_error = type(error)(str(error))
        self._events_loaded = True
        self._retry_load_after = monotonic() + 30

    def _ensure_storage_exists(self) -> None:
        try:
            self._calendar_dir.mkdir(parents=True, exist_ok=True)
            if not exists_strict(self._events_path):
                write_json_document(self._events_path, {"events": []}, CALENDAR_EVENTS_FORMAT)
        except OSError as error:
            raise CalendarReadError(
                f"Cannot initialize calendar storage at {self._calendar_dir}: {error}"
            ) from error


def _event_rule(
    value: object,
    start: str,
    tz_name: str | None,
    anchor_utc: str | None = None,
    *,
    new_rule: bool = True,
) -> str | None:
    zone = None if tz_name is None else _resolve_zone(tz_name)
    return normalize_rrule(
        value, start=local_time(start), zone=zone, anchor_utc=anchor_utc, new_rule=new_rule
    )


def _carry_occurrence_changes(candidate: CalendarEvent, event: CalendarEvent) -> None:
    """Carry the removed and changed occurrences of ``event`` over to its changed series.

    An occurrence follows the start's move when the new rule produces the
    moved key, else keeps its own key when the new rule still produces that,
    and is dropped otherwise. Where two meet on one key, refuse the update
    before storing any changes. A change between timed and all-day
    maps each key by its local date: to that date, or to that date at the new
    start time; a changed occurrence's own start goes the same way and takes
    the series' new length.
    """
    previous_keys = {*event.exdates, *event.overrides}
    if not previous_keys:
        return
    keys = sorted(occurrence_keys(event, previous_keys))
    all_day = candidate.all_day
    new_start = local_time(candidate.start)

    def own_slot(text: str) -> datetime:
        """A stored time of ``event`` in the form of ``candidate``, on its local date."""
        moment = local_time(text)
        if all_day == event.all_day:
            return moment
        return datetime.combine(moment.date(), time.min if all_day else new_start.time())

    shift = new_start - own_slot(event.start)
    moved = {}
    for key in keys:
        try:
            moved[key] = occurrence_key(own_slot(key) + shift, all_day=all_day)
        except OverflowError:
            # This shifted key cannot occur. Its original slot may still exist.
            continue
    kept = {key: occurrence_key(own_slot(key), all_day=all_day) for key in keys}
    produced = occurrence_keys(candidate, [*moved.values(), *kept.values()])
    targets: dict[str, str] = {}
    sources: dict[str, str] = {}
    for key in keys:
        if key in moved and moved[key] in produced:
            target = moved[key]
        elif kept[key] in produced:
            target = kept[key]
        else:
            continue
        if target in sources:
            raise CalendarValidationError(
                f"Nothing was changed. Exceptions for {sources[target]} and {key} "
                f"would both apply to {target}. "
                "Choose a start or rrule that keeps these occurrences distinct."
            )
        targets[key] = target
        sources[target] = key
    candidate.exdates = sorted(targets[key] for key in event.exdates if key in targets)
    length = span_length(candidate.start, candidate.end, candidate.start_utc, candidate.end_utc)
    overrides: dict[str, dict[str, Any]] = {}
    for key, changes in event.overrides.items():
        if key not in targets:
            continue
        value = dict(changes)
        if all_day != event.all_day and "start" in value:
            start = own_slot(value.pop("start"))
            del value["end"]
            value |= _without_series_values(
                candidate,
                targets[key],
                {
                    "start": occurrence_key(start, all_day=all_day),
                    "end": occurrence_key(start + length, all_day=all_day),
                },
            )
        if all_day:
            value.pop("start_utc", None)
            value.pop("end_utc", None)
        elif candidate.tz_name != event.tz_name and "start" in value:
            first, last = span_in_new_zone(
                local_time(value["start"]),
                local_time(value["end"]),
                value.get("start_utc"),
                value.get("end_utc"),
                _resolve_zone(candidate.tz_name or "UTC"),
            )
            value.update(start_utc=first, end_utc=last)
        if value:
            overrides[targets[key]] = value
    candidate.overrides = overrides


def _without_series_values(
    event: CalendarEvent, key: str, override: dict[str, Any]
) -> dict[str, Any]:
    """Drop the changes of one occurrence that equal what the series gives it."""
    result = dict(override)
    for name in ("title", "description", "location"):
        if name in result and result[name] == getattr(event, name):
            del result[name]
    if "start" in result:
        own_start = local_time(key)
        own_end = own_start + span_length(event.start, event.end, event.start_utc, event.end_utc)
        if event.tz_name is not None and "start_utc" in result:
            # Resolved wall times can differ from the key inside a gap, and
            # equal wall times can denote distinct instants during an overlap.
            first, last = event.start_utc, event.end_utc
            if key != event.start or first is None or last is None:
                first, last = input_span(own_start, own_end, _resolve_zone(event.tz_name))
            same_span = datetime.fromisoformat(result["start_utc"]) == datetime.fromisoformat(
                first
            ) and datetime.fromisoformat(result["end_utc"]) == datetime.fromisoformat(last)
        else:
            same_span = (result["start"], result["end"]) == (
                occurrence_key(own_start, all_day=event.all_day),
                occurrence_key(own_end, all_day=event.all_day),
            )
        if same_span:
            del result["start"], result["end"]
            result.pop("start_utc", None)
            result.pop("end_utc", None)
    return result


def _changed_fields(before: CalendarEvent, after: CalendarEvent) -> list[str]:
    old, new = before.to_dict(), after.to_dict()
    return sorted(
        name
        for name in new.keys() | old.keys()
        if name != "updated_at" and new.get(name) != old.get(name)
    )
