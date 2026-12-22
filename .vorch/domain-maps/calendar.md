# Calendar

Local appointments and personal reminders, with iCalendar recurrence, a WebUI and one Agent Tool.

## Overview

`core/calendar/` owns event storage, RRULE expansion, occurrence edits and free-slot search. User decision 2026-12-01: appointments and personal reminders belong in Calendar at every frequency. Requests for the Agent to perform work belong in Automations. An appointment and its requested notifications can be created or updated in one calendar Tool call. Event-bound Cron jobs deliver the reminders and follow event edits (`automation.md` -> Event jobs). These replaced Calendar actions (user decision 2026-10-08); stored `calendar` Runs and Skill-history references stay readable. Cron projects background jobs into windows on demand. The WebUI and Tool share CalendarService and all accessors receive calendar invalidations.

Automation owns all scheduling and Run admission; Settings owns application timezone configuration. External calendar sync is absent: CalDAV is a future Extension (user decision 2026-08-27); the store's standard iCalendar semantics exist so that extension becomes a thin adapter. `location` is a real free-text event field (user decision 2026-10-08). Timed events may select an IANA zone, defaulting to the application zone at creation (user decision 2026-10-30). A series keeps that zone across application-zone changes; changing its zone keeps local clock times.

## Terms

Core terms (Run, Session, Tool) live in `.vorch/GLOSSARY.md`.

### Occurrence
One instance of an event, produced on the fly by expansion with its changes applied and never persisted; a single event has exactly one (Data Model).

### Occurrence key, occurrence id
The key of a repeating event's occurrence is its original start, under which its removal or change is stored; the occurrence id names it through its event id and key (Data Model). Not the event id, which names the whole series.

### Changed occurrence (override)
Per-occurrence changes of a repeating event, like an iCalendar RECURRENCE-ID or a Google instance, while the rest of the series stays (Data Model).

### Removed occurrence (EXDATE)
RFC 5545 exception that removes one occurrence from a repeating event while keeping the series; its change goes with it.

### Agent job
The WebUI's name for a Cron job of schedule type `event`: an Agent instruction bound to an event and shown with it in the Calendar (`automation.md` -> Conventions -> Event jobs; WebUI: `webui/design.md` -> Calendar). RPC, CLI and Tool call it an event job.

### when expression
A window phrase such as "this week" that the calendar Tool accepts unadvertised next to its `time_min`/`time_max` window (grammar: Constraints & Gotchas). Not an ISO window.

## Data Model

- Storage: `<data_dir>/calendar/events.json`, an atomic Generation 1 document with `format_version: 2` (`json-documents.md`); unknown event fields and invalid entries survive saves. A version 1 document is ignored with a WARNING and replaced by the next change, without converter (user decision 2026-10-08: no relevant old data). An unreadable file or missing timezone or recurrence data leaves the service degraded: lists can be empty, availability queries and mutations raise (staged bound events, recovery, duplicate ids, load retries: `calendar/records-and-storage.md`).
- `CalendarEvent` (`_events.py`): timed entries keep local `start`/`end` in their creation zone `tz_name`. Date-only entries (`tz_name: null`) use local midnight in the application zone. An appointment defaults to one hour or one day, with exclusive end; an all-day end equal to the start means one day. `kind: reminder` selects a point (user decision 2026-12-01): equal local and UTC endpoints, no occupied time. Missing `kind` means `event`. Older readers retain point records as unsupported entries. RRULE is uppercase with `FREQ` first and no prefix; only series hold `exdates`/`overrides`, keyed by occurrence key. Timed anchors and overrides may store exact UTC `endpoints` (`calendar/time-and-recurrence.md` -> Exact endpoints).
- Occurrences (`EventOccurrence`): `start`/`end` are resolved local times in `timezone` (dates for all-day), `start_utc`/`end_utc` the instants; `original_start` remains the nominal rule key, including a shifted gap start. A single event's occurrence has the event id. A repeating event's occurrence key is its original start in the event's form: a date, or a local date-time to the second. Its id is the event id plus `_YYYYMMDD` (all-day) or `_YYYYMMDDTHHMM` (`SS` appended only when the seconds are not zero) (`occurrence_id`, `parse_occurrence_id`). A changed occurrence may change title, description, location, and start with end: a missing field keeps the series' value, a null description or location clears it, a change back to the series' value is dropped, and it keeps the event's kind (timed or all-day).
- Limits (`_events.py`, `recurrence.py`): 2000 events, field lengths, durations, supported RRULE parts and caps per series: `calendar/records-and-storage.md` -> Limits.
- Internal `_events.py` owns records, occurrence ids, JSON validation and caps; `_expansion.py` owns pure expansion (window, lazy iteration, one occurrence by key); `recurrence.py` owns RRULE parsing and DST resolution; `_time.py` owns timezone/instant helpers. `CalendarService` keeps catalog mutations, persistence and the binding to event jobs. `_projection.py` owns detached read projections: copied events and timezone, with no storage or callback authority. Calendar and Cron capture their projections on the Event Loop; RPC/Tool workers expand only those copies.

## Interfaces

- `CalendarService` in `core/calendar/service.py` manages events and occurrences. Updating a series preserves omitted fields, and exceptions stay where the new rule still produces them. Event deletion returns the bound jobs it removed (series update rules: `calendar/service-operations.md` -> Series updates).
- `occurrences_in_window` takes half-open UTC bounds with a positive cap per event. `iter_window_occurrences` streams complete, stable time/id order. `iter_occurrences(event, after)` merges moved instances, ongoing spans and points at or after the lower bound in start order. `iter_free_slots` streams whole gaps of the requested minimum length. `find_free_slots` returns at most ten, starting no earlier than now on five-minute boundaries. These reads live on the detached `CalendarProjection` that `CalendarService.projection()` captures, loading persisted events on first use. Appointments block their spans, all-day appointments their local days. Reminders never split a gap. Runtime Settings applies zone changes via `set_timezone` and wakes subscribed jobs.
- Event jobs: Runtime binds the Cron service with `bind_event_jobs` (`EventJobs` protocol in `core/calendar/event_jobs.py`). Before storing a changed event or occurrence, `_store_change` awaits `check_event_change(before, after)`, which may refuse with `EventJobTargetMissingError` (a `CalendarValidationError`) and change nothing; after deleting an event, `delete_event` awaits `event_deleted(event_id, actor=)`. The calendar never imports automation; automation reads events through its own narrow protocol (`automation.md` -> Interfaces). Event and occurrence changes and deletions run one at a time (`_edits` lock); live creation uses the same async admission; the synchronous create entry point is for offline setup. Cancellation and failed job deletion: `calendar/service-operations.md` -> Event-job binding.
- RPC (`server/rpc/calendar_methods.py`): `calendar.window` returns `occurrences`, `events`, `cron`, `system_timezone` and layer completeness for explicit `from`/`to` bounds. Updates and deletes take event or occurrence ids. Null or empty `description`, `location` or `rrule` clears the field. Timezone and `rrule` apply to series. Event deletion reports its deleted jobs. Updates and occurrence deletions hold the Agent reference lock because they can revive jobs. Live mutations write a detached catalog on Calendar workers and wait for persistence and loop-side publication on cancellation. The service callback is the sole source of `RESOURCE_KIND_CALENDAR` invalidations.
- Agent tool `calendar` (`core/tools/calendar.py`): one flat Tool over the same service, whose `update` and `delete` hold the Agent reference lock; contract in `tools/calendar.md`.
- The bounded window reports `calendar_incomplete` with `calendar_incomplete_reason` set to `storage` for an unavailable catalog or skipped events, otherwise `limit` for a capped series. A partial catalog still lists readable events but cannot confirm free time. The separate `cron_incomplete` flag covers omitted job times (`automation/cron.md` -> Calendar preview). Both flags appear with the rows in the WebUI. Scheduling uses the complete lazy iterator.

Logging (policy: `logging.md`): event and occurrence mutations log one INFO line at the service with changed field names (or the occurrence key) and `actor=` (`rpc`, `tool`, `internal` by default) - never titles, descriptions or locations (`test_service.py`).

New event ids use `evt_` plus 12 lowercase base32 characters, with collision checks against the loaded catalog before synchronous publication. Event updates keep the existing id.

## Conventions

- Event times and window bounds reject invalid offset fields such as `+05:75`. The same rule applies to a timestamp sent as `when`, even alongside an explicit start.

- Repeating timed events anchor wall-clock in their zone (09:00 stays 09:00 across DST). A start inside a DST gap shifts forward by that gap and keeps its wall-clock length; ambiguous starts use the first occurrence unless the anchor or override selects an exact endpoint. A changed start re-normalizes the rule, whose meaning depends on the start (weekday, UNTIL, BYHOUR). UNTIL, COUNT, ordering and lookahead rules: `calendar/time-and-recurrence.md` -> DST and recurrence.
- The application zone is injected at construction (`CalendarService(data_root, tz=...)`) from `server.timezone`, defaults to the host zone when the setting is absent, and changes live through `set_timezone`; tests pass `tz="Europe/Berlin"` explicitly for determinism. Never call `tzlocal` per operation. A time with an offset names its instant and is converted into the event's zone. Core/RPC naive inputs default to the application zone unless `timezone` is supplied; the Tool supplies the stored zone on updates. The WebUI edits in the event zone and sends exact instants.
- Window bounds are inclusive days: a date bound selects its whole local day (`to` includes that day). Overlap, free-slot and range rules: `calendar/time-and-recurrence.md` -> Windows and free slots.

## External Dependencies

- `python-dateutil` (rrule expansion) with `types-python-dateutil` for mypy.
- `tzlocal` for the default host zone only.

## Constraints & Gotchas

- The `when` grammar (`core/calendar/when.py`: `today`, `this week`, `next month`, a date, a year-month, `start..end`, read against the server zone and current time) is deliberately small; unknown expressions raise `CalendarValidationError` naming the grammar. A `start..end` range's end side is an inclusive day when given as a date.
- A repeating event's moved occurrence can start far from its original start: expansion merges moved occurrences into the rule's stream (`_expansion.py`), so callers must use the service's expansion instead of the rule.
- The WebUI's current day, Today navigation, default event date, and agenda window use `calendar.window.system_timezone`, never the browser zone or UTC; the event form, Agent jobs and navigation in the WebUI: `webui/design.md` -> Calendar.

## References

Read these only when your task matches - not by default.

- Changing the agent-facing `calendar` Tool -> `tools/calendar.md`
- Changing `events.json` (staged bound events, recovery, duplicates, load retries) or the event limits and supported RRULE parts -> `calendar/records-and-storage.md`
- Changing recurrence expansion, DST resolution (`recurrence.py`, `_instant_rule.py`, `_expansion.py`), exact endpoints, window or free-slot computation, or `when` range parsing -> `calendar/time-and-recurrence.md`
- Changing how series updates move exceptions, or how event deletion and cancellation interact with bound event jobs -> `calendar/service-operations.md`
