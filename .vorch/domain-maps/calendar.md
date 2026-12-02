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
The WebUI's name for a Cron job of schedule type `event`: an Agent instruction bound to an event and shown with it in the Calendar (`automation.md` -> Conventions -> Event jobs; WebUI: `webui/design.md` -> Calendar). RPC, CLI and Tool call it an event job; it replaces the removed Calendar actions.

### when expression
A window phrase such as "this week" that the calendar Tool accepts unadvertised next to its `time_min`/`time_max` window (grammar: Constraints & Gotchas). Not an ISO window.

## Data Model

- Async catalog loads retry unreadable Calendar storage at most every 30 seconds. The last read error keeps mutations blocked until the entire document can be validated.
- Storage: `<data_dir>/calendar/events.json`, an atomic Generation 1 document with `format_version: 2` and committed `events` (see `json-documents.md`). Unknown event fields survive saves. An optional `pending_event` stages a bound event. Recovery publishes a new event if a durable job binds it. For an edit, `pending_job_change` names the job ID and its expected presence. Recovery publishes the edit if that state matches. Otherwise it keeps the committed events. An unavailable job catalog defers recovery. A required conversion reports the pending event ID and command. A version 1 document (events of earlier vBot versions) is ignored with a load WARNING and a `doctor config` warning and replaced by the next change; there is no converter (user decision 2026-10-08: no relevant old data). Invalid entries survive saves and appear in `doctor config`. With duplicate IDs the first valid record stays effective and deletion requires repair (`json-documents.md`). An unreadable file or missing timezone or recurrence data needed by a stored event leaves the service and its snapshots degraded. Lists and the WebUI window can be empty. Availability queries and mutations raise. Only a missing file is seeded empty (`test_service.py`).
- `CalendarEvent` (`_events.py`): timed entries keep local `start`/`end` in their creation zone `tz_name`. Date-only entries (`tz_name: null`) use local midnight in the application zone. An appointment defaults to one hour or one day, with exclusive end; an all-day end equal to the start means one day. `kind: reminder` selects a point (user decision 2026-12-01): equal local and UTC endpoints, no occupied time. Missing `kind` means `event`. Older readers retain point records as unsupported entries. RRULE is uppercase with `FREQ` first and no prefix; only series hold `exdates`/`overrides`, keyed by occurrence key.
- Timed events and time overrides optionally persist `endpoints`: exact UTC start/end plus their source local start/end and zone. Apply them only while that source witness matches; an older writer can preserve unknown metadata while editing known times, so stale metadata is ignored. No format bump: legacy records retain first-fold semantics. Both endpoints survive reload and unrelated edits. A zone edit keeps exact endpoints of the anchor and time overrides when they still realize the stored local interval in the new zone. A backward-looking local interval across a fall-back keeps its exact endpoints and stores a positive nominal length equal to elapsed length, so older validators can still read it. Only the named anchor/override keeps an explicit fold; future rule instances use ordinary zone resolution.
- Occurrences (`EventOccurrence`): `start`/`end` are resolved local times in `timezone` (dates for all-day), `start_utc`/`end_utc` the instants; `original_start` remains the nominal rule key, including a shifted gap start. A single event's occurrence has the event id. A repeating event's occurrence key is its original start in the event's form: a date, or a local date-time to the second. Its id is the event id plus `_YYYYMMDD` (all-day) or `_YYYYMMDDTHHMM` (`SS` appended only when the seconds are not zero) (`occurrence_id`, `parse_occurrence_id`). A changed occurrence may change title, description, location, and start with end: a missing field keeps the series' value, a null description or location clears it, a change back to the series' value is dropped, and it keeps the event's kind (timed or all-day).
- Limits (`_events.py`, `recurrence.py`): 2000 events, 500 occurrences per event by default in the materialized API (not the lazy Tool reads), 1000 removed and 1000 changed occurrences per event, title 200 / description 5000 / location 500 chars, timed events up to 30 days and all-day events up to 365 days long, start years 1000-9000. RRULE: `FREQ` DAILY, WEEKLY, MONTHLY or YEARLY with every RFC 5545 part except BYSECOND (BYHOUR/BYMINUTE refused for all-day events, at most 24 distinct starts a day), INTERVAL up to 1000, COUNT up to 10000, COUNT or UNTIL but not both, at most 500 chars; rules yielding no dates are refused and distant first matches remain valid. Plain and numbered weekdays in one BYDAY form a union before BYSETPOS and COUNT. New numbered weekdays follow RFC 5545 section 3.3.10; stored weekly/daily ordinals keep their former plain-weekday meaning.
- Internal `_events.py` owns records, occurrence ids, JSON validation and caps; `_expansion.py` owns pure expansion (window, lazy iteration, one occurrence by key); `recurrence.py` owns RRULE parsing and DST resolution; `_time.py` owns timezone/instant helpers. `CalendarService` keeps catalog mutations, persistence and the binding to event jobs. `_projection.py` owns detached read projections: copied events and timezone, with no storage or callback authority. Calendar and Cron capture their projections on the Event Loop; RPC/Tool workers expand only those copies.

## Interfaces

- `CalendarService` in `core/calendar/service.py` manages events and occurrences. Updating a series preserves omitted fields. A new start keeps its length. An empty or null RRULE ends repetition. Exceptions follow a moved start when the new rule produces that key, stay at their old key if still valid, or drop. Distinct originals targeting one key refuse the entire change before persistence or callbacks and name both originals and their target (user decision 2026-10-23). Switching between timed and all-day maps exceptions by local date and gives moved instances the new length. Event deletion returns the bound jobs it removed.
- `occurrences_in_window` takes half-open UTC bounds with a positive cap per event. `iter_window_occurrences` streams complete, stable time/id order. `iter_occurrences(event, after)` merges moved instances, ongoing spans and points at or after the lower bound in start order. `iter_free_slots` streams whole gaps of the requested minimum length. `find_free_slots` returns at most ten, starting no earlier than now on five-minute boundaries. It loads persisted events on first use. Appointments block their spans, all-day appointments their local days. Reminders never split a gap. Runtime Settings applies zone changes via `set_timezone` and wakes subscribed jobs.
- Event jobs: Runtime binds the Cron service with `bind_event_jobs` (`EventJobs` protocol in `core/calendar/event_jobs.py`). Before storing a changed event or occurrence, `_store_change` awaits `check_event_change(before, after)`, which may refuse with `EventJobTargetMissingError` (a `CalendarValidationError`) and change nothing; after deleting an event, `delete_event` awaits `event_deleted(event_id, actor=)`. Once deletion is admitted, cancellation waits through both Calendar persistence and bound-job deletion, including a wait for the Cron edit lock. When bound-job deletion fails, the event stays deleted and the error is raised; the jobs then wait without an event and no longer count as references. The calendar never imports automation; automation reads events through its own narrow protocol (`automation.md` -> Interfaces). Event and occurrence changes and deletions run one at a time (`_edits` lock); live creation uses the same async admission; the synchronous create entry point is for offline setup.
- RPC (`server/rpc/calendar_methods.py`): `calendar.window` returns `occurrences`, `events`, `cron`, `system_timezone` and layer completeness for explicit `from`/`to` bounds. Updates and deletes take event or occurrence ids. Null or empty `description`, `location` or `rrule` clears the field. Timezone and `rrule` apply to series. Event deletion reports its deleted jobs. Updates and occurrence deletions hold the Agent reference lock because they can revive jobs. Live mutations write a detached catalog on Calendar workers and wait for persistence and loop-side publication on cancellation. The service callback is the sole source of `RESOURCE_KIND_CALENDAR` invalidations.
- Agent tool `calendar` (`core/tools/calendar.py`): one flat Tool over the same service, whose `update` and `delete` hold the Agent reference lock; contract in `tools/calendar.md`.
- The bounded window reports `calendar_incomplete` for unreadable storage or a capped series, and `cron_incomplete` when the detached Cron projection may omit job times (`automation/cron.md` -> Calendar preview). Both flags describe the returned rows and appear with them in the WebUI. Scheduling uses the complete lazy iterator.

Logging (policy: `logging.md`): event and occurrence mutations log one INFO line at the service with changed field names (or the occurrence key) and `actor=` (`rpc`, `tool`, `internal` by default) - never titles, descriptions or locations (`test_service.py`).

New event ids use `evt_` plus 12 lowercase base32 characters, with collision checks against the loaded catalog before synchronous publication. Event updates keep the existing id. Coverage: `tests/core/calendar/test_service.py`, `test_recurrence.py`, `test_when.py`; event jobs in `tests/core/automation/test_cron_events.py`.

## Conventions

- Repeating timed events anchor wall-clock in their zone (09:00 stays 09:00 across DST): dateutil expands the rule on naive local times and the zone is attached afterwards. A start inside a DST gap shifts forward by that gap and keeps its wall-clock length; ambiguous starts use the first occurrence unless the anchor/override selects an exact endpoint (`recurrence.resolve_local_span`, `test_recurrence.py`). A timed UTC `UNTIL` bounds each resolved start inclusively in UTC, including shifted gap starts and explicitly selected overlap anchors; a local `UNTIL` or date keeps its local boundary. `recurrence._InstantRule` preserves naive occurrence keys and the dateutil query interface while applying exact instant bounds; COUNT counts admitted starts, excluding candidates before a shifted gap start or explicitly selected fold. Lazy iteration uses bounded lookahead to keep resolved UTC starts ordered across gaps, including non-hour transitions and skipped dates; simultaneous occurrences retain their distinct original ids so event jobs run each once. A changed start re-normalizes the rule, whose meaning depends on the start (weekday, UNTIL, BYHOUR).
- The application zone is injected at construction (`CalendarService(data_root, tz=...)`) from `server.timezone`, defaults to the host zone when the setting is absent, and changes live through `set_timezone`; tests pass `tz="Europe/Berlin"` explicitly for determinism. Never call `tzlocal` per operation. A time with an offset names its instant and is converted into the event's zone. Core/RPC naive inputs default to the application zone unless `timezone` is supplied; the Tool supplies the stored zone on updates. The WebUI edits in the event zone and sends exact instants.
- Window bounds are inclusive days: a date bound selects its whole local day (`to` includes that day).
- `when` range parsing preserves ISO timezone designators and checks bound order in UTC after local-time resolution; a spring-gap range cannot silently produce an inverted UTC window (`test_when.py`).
- All-day overlap compares UTC local-midnight bounds with the half-open query window, even within a single day. Empty spans on skipped local days are excluded from both window and Cron occurrence streams. A moved override has to name an occurrence produced by the rule. Free-slot search streams overlaps, merges busy spans, and rounds up in UTC, including outside the platform timestamp range. There is no query-span cap. The iterator omits occurrences with UTC endpoints beyond the supported datetime range. The Agent Tool pages by output size (`tools/calendar.md`), and RPC uses the bounded occurrence API.
- The WebUI shifts a newly entered gap start and its end forward together. An edited ambiguous end takes the second overlap instant when required for a positive span.

## External Dependencies

- `python-dateutil` (rrule expansion) with `types-python-dateutil` for mypy.
- `tzlocal` for the default host zone only.

## Constraints & Gotchas

- The `when` grammar (`core/calendar/when.py`: `today`, `this week`, `next month`, a date, a year-month, `start..end`, read against the server zone and current time) is deliberately small; unknown expressions raise `CalendarValidationError` naming the grammar. A `start..end` range's end side is an inclusive day when given as a date.
- A repeating event's moved occurrence can start far from its original start: expansion merges moved occurrences into the rule's stream (`_expansion.py`), so callers must use the service's expansion instead of the rule.
- The WebUI's current day, Today navigation, default event date, and agenda window use `calendar.window.system_timezone`, never the browser zone or UTC; the event form, Agent jobs and navigation in the WebUI: `webui/design.md` -> Calendar.
- Every WebUI view places points on their start day and spans on all overlapping visible days with exclusive ends. Grouping clips to the visible window and follows calendar days across timezone transitions (`groupOccurrencesByDay`, `calendarView.test.js`).

## References

Read these only when your task matches - not by default.

- Changing the agent-facing `calendar` Tool -> `tools/calendar.md`
