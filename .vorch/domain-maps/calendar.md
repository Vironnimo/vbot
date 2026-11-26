# Calendar

Local-first calendar: a persisted event store with iCalendar (RFC 5545) semantics, read by Cron jobs bound to events, shown in a WebUI tab and changed through exactly one agent tool.

## Overview

`core/calendar/` owns calendar events end to end: storage, RRULE expansion, changed and removed occurrences of repeating events, and free-slot search. It runs nothing itself: an Agent instruction bound to an event is a Cron job of schedule type `event` (`automation.md` -> Event jobs). The former Calendar actions were removed for event jobs (user decision 2026-10-08); stored Runs of kind `calendar` and Skill-history references of kind `calendar` stay readable as history. `core/automation` projects Cron jobs into windows on the fly (nothing persisted). The WebUI and `calendar` Tool share the service; the server publishes invalidation events so every accessor refreshes when anything mutates the store.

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

- Storage: `<data_dir>/calendar/events.json`, a Generation 1 document `{"format_version": 2, "events": [...]}` written atomically (contract in `json-documents.md`; unknown event fields survive saves). A version 1 document (events of earlier vBot versions) is ignored with a load WARNING and a `doctor config` warning and replaced by the next change; there is no converter (user decision 2026-10-08: no relevant old data). Invalid entries survive saves, are skipped on load and appear in `doctor config` at their item path. A file that cannot be checked or read leaves the service and its snapshots degraded. Lists and the WebUI window can be empty. Availability queries and mutations raise. Only a missing file is seeded empty (`test_service.py`).
- `CalendarEvent` (`_events.py`): a timed event keeps `start`/`end` as naive local wall-clock times in `tz_name`, selected at creation. An all-day event has `tz_name: null` and keeps dates with an exclusive `end`; its days start at local midnight in the current server zone. An omitted end is one hour or one day after the start; an all-day end equal to the start means that one day. `rrule` is one RRULE text without the `RRULE:` prefix, stored upper-case with `FREQ` first (`recurrence.normalize_rrule`); `exdates` and `overrides` exist only on a repeating event, keyed by occurrence key.
- Timed events and time overrides optionally persist `endpoints`: exact UTC start/end plus their source local start/end and zone. Apply them only while that source witness matches; an older writer can preserve unknown metadata while editing known times, so stale metadata is ignored. No format bump: legacy records retain first-fold semantics. Both endpoints survive reload and unrelated edits. A backward-looking local interval across a fall-back keeps its exact endpoints and stores a positive nominal length equal to elapsed length, so older validators can still read it. Only the named anchor/override keeps an explicit fold; future rule instances use ordinary zone resolution.
- Occurrences (`EventOccurrence`): `start`/`end` are resolved local times in `timezone` (dates for all-day), `start_utc`/`end_utc` the instants; `original_start` remains the nominal rule key, including a shifted gap start. A single event's occurrence has the event id. A repeating event's occurrence key is its original start in the event's form: a date, or a local date-time to the second. Its id is the event id plus `_YYYYMMDD` (all-day) or `_YYYYMMDDTHHMM` (`SS` appended only when the seconds are not zero) (`occurrence_id`, `parse_occurrence_id`). A changed occurrence may change title, description, location, and start with end: a missing field keeps the series' value, a null description or location clears it, a change back to the series' value is dropped, and it keeps the event's kind (timed or all-day).
- Limits (`_events.py`, `recurrence.py`): 2000 events, 500 occurrences per event by default in the materialized API (not the lazy Tool reads), 1000 removed and 1000 changed occurrences per event, title 200 / description 5000 / location 500 chars, timed events up to 30 days and all-day events up to 365 days long, start years 1000-9000. RRULE: `FREQ` DAILY, WEEKLY, MONTHLY or YEARLY with every RFC 5545 part except BYSECOND (BYHOUR/BYMINUTE refused for all-day events, at most 24 starts a day), INTERVAL up to 1000, COUNT up to 10000, COUNT or UNTIL but not both, at most 500 chars; a rule without any occurrence is refused; large intervals remain valid when their first matching occurrence is centuries after the start (`test_recurrence.py`).
- Internal `_events.py` owns records, occurrence ids, JSON validation and caps; `_expansion.py` owns pure expansion (window, lazy iteration, one occurrence by key); `recurrence.py` owns RRULE parsing and DST resolution; `_time.py` owns timezone/instant helpers. `CalendarService` keeps catalog mutations, persistence and the binding to event jobs. `_projection.py` owns detached read projections: copied events and timezone, with no storage or callback authority. Calendar and Cron capture their projections on the Event Loop; RPC/Tool workers expand only those copies.

## Interfaces

- `CalendarService` (`core/calendar/service.py`): `create_event`, `get_event`, `list_events`, `update_event` (async; omitted fields keep, a new start alone keeps the length, an empty or null `rrule` stops the repetition, a changed series carries its removed and changed occurrences over: each moves with a moved start where the new rule produces the moved key, else keeps its key where the rule still produces that, else is dropped; if two distinct original keys select the same target, the entire update is refused before persistence or callbacks, naming both originals and the target, per user decision 2026-10-23; a change between timed and all-day maps them by their local date, and an occurrence changed to another start keeps that date with the series' new length), `delete_event` (async; returns the `BoundJob`s deleted with it), `get_occurrence`, `update_occurrence` and `delete_occurrence` (async, by occurrence id), `occurrences_in_window` (half-open UTC window; the positive `max_per_event` limit applies to each event, `test_occurrence_limit_applies_to_each_event`), `iter_window_occurrences(start, end)` (lazy, complete, stable time/id order), `iter_free_slots` (lazy whole gaps), `iter_occurrences(event, after)` (lazy, the occurrences ending after `after` in start order, moved ones merged in), `find_free_slots` (each slot is a whole free gap at least the requested duration long, not a duration-sized piece; timed events block their span, all-day events whole local days; slots start no earlier than now on 5-minute boundaries, max 10; it loads persisted events on its own first read, also right after a restart), `parse_window`, `add_changed_callback`, and the live `set_timezone` seam owned by Runtime Settings application (it announces a change, which wakes event jobs).
- Event jobs: Runtime binds the Cron service with `bind_event_jobs` (`EventJobs` protocol in `core/calendar/event_jobs.py`). Before storing a changed event or occurrence, `_store_change` awaits `check_event_change(before, after)`, which may refuse with `EventJobTargetMissingError` (a `CalendarValidationError`) and change nothing; after deleting an event, `delete_event` awaits `event_deleted(event_id, actor=)`. Once deletion is admitted, cancellation waits through both Calendar persistence and bound-job deletion, including a wait for the Cron edit lock. When bound-job deletion fails, the event stays deleted and the error is raised; the jobs then wait without an event and no longer count as references. The calendar never imports automation; automation reads events through its own narrow protocol (`automation.md` -> Interfaces). Event and occurrence changes and deletions run one at a time (`_edits` lock); live creation uses the same async admission; the synchronous create entry point is for offline setup.
- RPC (`server/rpc/calendar_methods.py`): `calendar.window` returns `occurrences`, `events`, `cron`, `system_timezone` and layer completeness for explicit `from`/`to` bounds. Updates and deletes take event or occurrence ids. Null or empty `description`, `location` or `rrule` clears the field. Timezone and `rrule` apply to series. Event deletion reports its deleted jobs. Updates and occurrence deletions hold the Agent reference lock because they can revive jobs. Live mutations write a detached catalog on Calendar workers and wait for persistence and loop-side publication on cancellation. The service callback is the sole source of `RESOURCE_KIND_CALENDAR` invalidations.
- Agent tool `calendar` (`core/tools/calendar.py`): one flat Tool over the same service, whose `update` and `delete` hold the Agent reference lock; contract in `tools/calendar.md`.
- The bounded window reports `calendar_incomplete` when a series has more occurrences than its preview cap, and `cron_incomplete` when the detached Cron projection may omit job times (`automation/cron.md` -> Calendar preview). Both flags describe the returned rows and appear with them in the WebUI. Scheduling uses the complete lazy iterator.

Logging (policy: `logging.md`): event and occurrence mutations log one INFO line at the service with changed field names (or the occurrence key) and `actor=` (`rpc`, `tool`, `internal` by default) - never titles, descriptions or locations (`test_service.py`).

New event ids use `evt_` plus 12 lowercase base32 characters, with collision checks against the loaded catalog before synchronous publication. Event updates keep the existing id. Coverage: `tests/core/calendar/test_service.py`, `test_recurrence.py`, `test_when.py`; event jobs in `tests/core/automation/test_cron_events.py`.

## Conventions

- Repeating timed events anchor wall-clock in their zone (09:00 stays 09:00 across DST): dateutil expands the rule on naive local times and the zone is attached afterwards. A start inside a DST gap shifts forward by that gap and keeps its wall-clock length; ambiguous starts use the first occurrence unless the anchor/override selects an exact endpoint (`recurrence.resolve_local_span`, `test_recurrence.py`). A timed UTC `UNTIL` bounds each resolved start inclusively in UTC, including shifted gap starts and explicitly selected overlap anchors; a local `UNTIL` or date keeps its local boundary. `recurrence._InstantRule` preserves naive occurrence keys and the dateutil query interface while applying exact instant bounds; COUNT counts admitted starts, excluding candidates before an explicitly selected DTSTART. Lazy iteration uses bounded lookahead to keep resolved UTC starts ordered across gaps, including non-hour transitions and skipped dates; simultaneous occurrences retain their distinct original ids so event jobs run each once. A changed start re-normalizes the rule, whose meaning depends on the start (weekday, UNTIL, BYHOUR).
- The application zone is injected at construction (`CalendarService(data_root, tz=...)`) from `server.timezone`, defaults to the host zone when the setting is absent, and changes live through `set_timezone`; tests pass `tz="Europe/Berlin"` explicitly for determinism. Never call `tzlocal` per operation. A time with an offset names its instant and is converted into the event's zone. Core/RPC naive inputs default to the application zone unless `timezone` is supplied; the Tool supplies the stored zone on updates. The WebUI edits in the event zone and sends exact instants.
- Window bounds are inclusive days: a date bound selects its whole local day (`to` includes that day).
- `when` range parsing preserves ISO timezone designators and checks bound order in UTC after local-time resolution; a spring-gap range cannot silently produce an inverted UTC window (`test_when.py`).
- All-day overlap compares UTC local-midnight bounds with the half-open query window, even within a single day. Empty spans on skipped local days are excluded from both window and Cron occurrence streams. A moved override has to name an occurrence produced by the rule. Free-slot search streams overlaps, merges busy spans, and rounds up after each busy interval. There is no query-span cap. The iterator omits occurrences with UTC endpoints beyond the supported datetime range. The Agent Tool pages by output size (`tools/calendar.md`), and RPC uses the bounded occurrence API.
- The WebUI shifts a newly entered gap start and its end forward together. An edited ambiguous end takes the second overlap instant when required for a positive span.

## External Dependencies

- `python-dateutil` (rrule expansion) with `types-python-dateutil` for mypy.
- `tzlocal` for the default host zone only.

## Constraints & Gotchas

- The `when` grammar (`core/calendar/when.py`: `today`, `this week`, `next month`, a date, a year-month, `start..end`, read against the server zone and current time) is deliberately small; unknown expressions raise `CalendarValidationError` naming the grammar. A `start..end` range's end side is an inclusive day when given as a date.
- A repeating event's moved occurrence can start far from its original start: expansion merges moved occurrences into the rule's stream (`_expansion.py`), so callers must use the service's expansion instead of the rule.
- The WebUI's current day, Today navigation, default event date, and agenda window use `calendar.window.system_timezone`, never the browser zone or UTC; the event form, Agent jobs and navigation in the WebUI: `webui/design.md` -> Calendar.
- Every WebUI view places an occurrence on all visible days it overlaps, with exclusive ends (all-day dates and timed midnight alike). Grouping clips to the visible window and follows calendar days across timezone transitions (`groupOccurrencesByDay`, `calendarView.test.js`).

## References

Read these only when your task matches - not by default.

- Changing the agent-facing `calendar` Tool -> `tools/calendar.md`
