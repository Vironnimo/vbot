"""Calendar event catalog, occurrence changes, expansion and free-time search."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import tzinfo
from pathlib import Path
from time import monotonic
from typing import Any, override

from core.calendar._document import EventDocument
from core.calendar._event_times import EventTimeResolver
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
    _check_event,
    _clone_event,
    _load_events_document,
    _optional_text,
    _required_text,
    validate_calendar_events_data,
    validate_calendar_events_file,
)
from core.calendar._projection import CalendarProjection
from core.calendar._series import (
    changed_fields,
    event_rule,
    text_changes,
    updated_event,
    without_series_values,
)
from core.calendar._time import (
    _default_timezone,
    _resolve_zone,
    _utc_now_iso,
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
from core.json_documents import (
    JsonDocumentWriteError,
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


class CalendarService(CalendarProjection, EventTimeResolver):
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
        self._document = EventDocument(self._calendar_dir / "events.json")
        self._timezone = _resolve_zone(tz) if isinstance(tz, str) else (tz or _default_timezone())
        self._events: dict[str, CalendarEvent] = {}
        self._skipped_events = False
        self._storage_load_error: CalendarStorageError | None = None
        self._events_loaded = False
        self._retry_load_after = 0.0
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
        self._store_new(event)
        return _created_event(event, actor)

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
                    and not has_retained_id(self._document.invalid_entries, candidate)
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
            rrule=event_rule(rrule, start_text, tz_name, start_utc),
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
        return _created_event(event, fields.get("actor", _DEFAULT_ACTOR))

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
                    self._document.payload(self._events),
                    self._document.replace_legacy,
                    pending_event=event.to_dict(),
                )
                self._document.replace_legacy = False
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
                    await self._commit_bound_event(event, staged=True)
                    return result
                finally:
                    self._binding = None

            bound = await settle_before_cancelling(commit())
        return _created_event(event, fields.get("actor", _DEFAULT_ACTOR)), bound

    async def _commit_bound_event(self, event: CalendarEvent, *, staged: bool) -> None:
        """Publish the event after its jobs, recovering an interrupted promotion once."""
        try:
            await self._commit_events({**self._events, event.id: event})
        except CalendarSyncError:
            raise
        except CalendarStorageError:
            if not staged or not await self._recover_bound_event(event):
                raise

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

    def has_pending_binding(self) -> bool:
        """Check the stored draft without loading the live calendar or invoking Cron."""
        document = _load_events_document(self._document.path)
        return document is not None and "pending_event" in document

    async def check_binding_removal(self, event_id: str) -> None:
        """Keep durable binding evidence until a prepared Calendar write settles."""
        await self.load(allow_degraded=True)
        if self._pending_binding_id is None:
            # An unreadable document can hide a draft after restart. Only a
            # known pending id lets us safely release other events' bindings.
            self._ensure_events_loaded()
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
            candidate = await _CALENDAR_WORKERS.run(updated_event, self, event, fields)
            changed = changed_fields(event, candidate)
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
                    self._document.payload(self._events),
                    self._document.replace_legacy,
                    pending_event=candidate.to_dict(),
                    pending_job_change={"id": job_id, "present": present},
                )

        self._binding = candidate
        try:
            try:
                await change_reminders(_clone_event(candidate), prepare)
            except Exception:
                # A job write can take effect and still report a failed directory
                # sync. Resolve the staged event but preserve the owner's warning.
                if staged:
                    await self._recover_bound_event(candidate)
                raise
            if previous != candidate:
                await self._commit_bound_event(candidate, staged=staged)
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
            if has_retained_id(self._document.invalid_entries, event_id):
                raise CalendarStorageError(
                    f"Calendar event {event_id} has a duplicate ID in {self._document.path}. "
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
        if (event.id, key) in self._document.claimed_occurrences.values():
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
        changes = text_changes(fields)
        if "start" in fields or "end" in fields:
            times = self._occurrence_times(
                event, current, fields, times_in_event_zone=times_in_event_zone
            )
            if times is not None:
                start, end, start_utc, end_utc = times
                changes.update(start=start, end=end)
                if start_utc is not None:
                    changes.update(start_utc=start_utc, end_utc=end_utc)
        # An earlier move can now match a changed series. A text patch must
        # not remove that move or make the edit depend on the job catalog.
        override = {k: v for k, v in event.overrides.get(key, {}).items() if k not in changes}
        override.update(without_series_values(event, key, changes))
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

    # -- storage --------------------------------------------------------------------------

    async def _store_change(self, candidate: CalendarEvent, previous: CalendarEvent) -> None:
        """Persist a changed event once the owner of its jobs accepts the change."""
        _check_event(candidate)
        if self._event_jobs is not None:
            await self._event_jobs.check_event_change(
                _clone_event(previous), _clone_event(candidate)
            )
        await settle_before_cancelling(
            self._commit_events({**self._events, candidate.id: candidate})
        )

    def _store_new(self, candidate: CalendarEvent) -> None:
        """Validate ``candidate``, persist the new event and announce the change."""
        _check_event(candidate)
        self._events[candidate.id] = candidate
        try:
            self._save_events()
        except CalendarSyncError:
            self._document.replace_legacy = False
            self._notify_changed()
            raise
        except Exception:
            self._events.pop(candidate.id, None)
            raise
        self._notify_changed()

    async def _commit_events(self, events: dict[str, CalendarEvent]) -> None:
        """Persist a detached catalog before exposing it or notifying loop-owned consumers."""
        # A queued edit can have passed its initial load before another edit's
        # recovery found an unavailable catalog.
        self._ensure_events_loaded()
        payload = self._document.payload(events)
        sync_error = None
        try:
            await _CALENDAR_WORKERS.run(self._write_events, payload, self._document.replace_legacy)
        except CalendarSyncError as error:
            sync_error = error
        self._document.replace_legacy = False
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
        try:
            if replace_legacy:
                self._document.check_legacy()
            write_json_document(
                self._document.path,
                {
                    "events": events,
                    **({"pending_event": pending_event} if pending_event is not None else {}),
                    **({"pending_job_change": pending_job_change} if pending_job_change else {}),
                },
                CALENDAR_EVENTS_FORMAT,
                reset=replace_legacy,
                replace_existing=exists_strict(self._document.path, follow_symlinks=False),
            )
        except JsonDocumentWriteError as error:
            raise CalendarStorageError(str(error)) from error
        except AtomicWriteSyncError as error:
            if pending_event is not None:
                # Only a preparation was written. No binding was attempted.
                raise CalendarStorageError(
                    f"Cannot stage {self._document.path}: {error}"
                ) from error
            raise CalendarSyncError(
                "The calendar change was applied, but vBot could not confirm it will survive "
                "a system crash."
            ) from error
        except OSError as error:
            raise CalendarStorageError(f"Cannot write {self._document.path}: {error}") from error

    def _save_events(self) -> None:
        """Write the events, invalid entries verbatim, and unknown fields back.

        A file that no longer loads is never overwritten; one of an earlier vBot
        version is replaced.
        """
        self._write_events(self._document.payload(self._events), self._document.replace_legacy)
        self._document.replace_legacy = False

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
            self._ensure_storage_exists()
            events, pending, witness = self._document.read()
            # A final write can replace the file before reporting a failed flush,
            # including during recovery. A later retry then sees no draft.
            recovered = (
                self._binding is not None and self._binding == events.get(self._binding.id)
            ) or (
                pending is None
                and self._pending_binding_id is not None
                and self._pending_binding_id in events
            )
            if pending is not None:
                retained = events
                event = self._document.pending_event(events, pending, witness)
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
                    payload = self._document.payload(unchanged)
                    payload.insert(len(unchanged), pending)
                else:
                    payload = self._document.payload(events)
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
            self._skipped_events = bool(self._document.invalid_entries)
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
        self._document.invalid_entries = []
        if self._storage_load_error is None or str(self._storage_load_error) != str(error):
            _LOGGER.error("Calendar storage is invalid; mutations are disabled: %s", error)
        self._storage_load_error = type(error)(str(error))
        self._events_loaded = True
        self._retry_load_after = monotonic() + 30

    def _ensure_storage_exists(self) -> None:
        try:
            self._calendar_dir.mkdir(parents=True, exist_ok=True)
            if not exists_strict(self._document.path, follow_symlinks=False):
                # A concurrent first publication wins. Read its catalog below.
                with suppress(FileExistsError):
                    write_json_document(
                        self._document.path,
                        {"events": []},
                        CALENDAR_EVENTS_FORMAT,
                        replace_existing=False,
                    )
        except (JsonDocumentWriteError, OSError) as error:
            raise CalendarReadError(
                f"Cannot initialize calendar storage at {self._calendar_dir}: {error}"
            ) from error


def _created_event(event: CalendarEvent, actor: str) -> CalendarEvent:
    _LOGGER.info(
        "Calendar event created (event=%s recurring=%s actor=%s)",
        event.id,
        event.recurring,
        actor,
    )
    return _clone_event(event)
