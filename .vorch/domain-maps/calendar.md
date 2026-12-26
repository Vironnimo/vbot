# Calendar

Local appointments and personal reminders, with iCalendar recurrence, a WebUI and one Agent Tool.

## Overview

`core/calendar/` owns local event storage, recurrence, occurrence edits and free-slot search. User decision 2026-12-01: appointments and personal reminders at every frequency belong in Calendar. Requests for an Agent to do work belong in Automations. One `calendar` Tool call can create or update an appointment together with its notifications.

Automation owns scheduling, Run admission and delivery. Cron jobs bound to an event follow its edits (`automation/event-jobs.md`). Keep stored `calendar` Runs and Skill History references readable. External sync is absent. CalDAV is reserved for a future Extension using the store's iCalendar semantics (user decision 2026-08-27).

## Terms

### Occurrence
One instance of an event after expansion and individual changes. A single event has exactly one (Data Model).

### Occurrence key, occurrence id
A repeating event's occurrence key is its original start. The occurrence id identifies that instance across events, whereas the event id identifies the series (`calendar/records-and-storage.md` -> Occurrence identity).

### Changed occurrence (override)
One instance that differs from its series, as with an iCalendar RECURRENCE-ID (Data Model).

### Removed occurrence (EXDATE)
An RFC 5545 exception excluding one occurrence from a series (Data Model).

### Agent job
The WebUI name for an Agent instruction bound to a calendar event. RPC, CLI and Tool call it an event job (`automation/event-jobs.md`).

### when expression
A window phrase such as "this week" accepted by the `calendar` Tool (`calendar/time-and-recurrence.md` -> When ranges).

## Data Model

- `calendar/events.json` is an atomic Generation 1 document. Preserve unknown fields and invalid entries. Unreadable storage or unavailable timezone or recurrence data can leave lists empty and block mutations. Even a partially readable catalog cannot confirm free time (`calendar/records-and-storage.md`).
- An appointment occupies a span with an exclusive end. An all-day appointment occupies whole local days. A standalone reminder is a point and never splits free time. `location` is a free-text event field (user decision 2026-10-08).
- Events own the rule and exceptions. Occurrences are derived, never persisted. A moved occurrence keeps its original key, including across a DST gap. Removing an instance removes its override too. A series edit can move, retain or drop its exceptions (`calendar/service-operations.md` -> Series updates).
- `_events.py` owns records, ids and validation. `recurrence.py` resolves rules and DST. Use the service's expansion (`_expansion.py`) for reads. An override may place an occurrence far outside the window containing its original start, so scanning the rule alone misses events.

## Interfaces

- `CalendarService` (`core/calendar/service.py`) owns mutations, persistence and event-job binding. RPC and Tool share it. Its change callback is the sole source of `RESOURCE_KIND_CALENDAR` invalidations.
- Load off the Event Loop, then capture committed events and timezone on the loop via `projection()`. Expand only these detached copies in RPC and Tool workers. `CalendarProjection` (`_projection.py`) has no persistence or notification authority. Cron supplies its own detached job projection.
- `calendar.window` combines Calendar and Cron previews. Treat `calendar_incomplete` and `cron_incomplete` independently. A truncated window does not imply missing storage. Scheduling and availability checks need uncapped lazy expansion (`calendar/time-and-recurrence.md`).
- Runtime binds Cron through `EventJobs` (`core/calendar/event_jobs.py`). Calendar never imports automation. An event or occurrence edit can revive a job, so hold the Agent reference lock across target validation and the change. Cron can refuse before publication. Deleting an event also removes its bound jobs and reports them to the caller. A job deletion failure leaves the event deleted (`calendar/service-operations.md` -> Event-job binding).
- Serialize live mutations, including creation (`calendar/service-operations.md` -> Mutation paths). After admission wait for persistence and publication even on cancellation. Synchronous creation is for offline setup.

## Conventions

- Runtime injects the application zone from Settings (`server.timezone`). `set_timezone` changes it live and wakes subscribed jobs. All-day dates and date bounds use that zone. The WebUI takes Today, navigation, the default event date and agenda window from `calendar.window.system_timezone`.
- A timed event accepts an IANA zone and defaults to the application zone at creation (user decision 2026-10-30). The series keeps its zone across Settings changes. Recurrence follows local wall time across DST. Changing the event zone keeps local clock times. Preserve exact endpoints when they distinguish two instants at the same wall time.
- Windows are half-open in UTC. The `to` date of `calendar.window` and the end date of a `when` range include the whole local day. In the `calendar` Tool a date in `time_max` excludes that day (`tools/calendar.md`). A timestamp with an offset selects its instant.

## References

Read these only when your task matches - not by default.

- Changing the agent-facing `calendar` Tool -> `tools/calendar.md`
- Event fields, occurrence ids and overrides, `events.json` recovery, duplicates, load retries, event limits or supported RRULE parts -> `calendar/records-and-storage.md`
- Time input, recurrence and DST, exact endpoints, `calendar.window` completeness, free slots or `when` parsing -> `calendar/time-and-recurrence.md`
- RPC edits, series updates, exception moves, mutation logging, cancellation or deletion with bound jobs -> `calendar/service-operations.md`
- Changing how jobs follow events, deliver reminders or handle missed occurrences -> `automation/event-jobs.md`
- Editing the event form, Agent jobs or Calendar navigation -> `webui/design.md` (Calendar)
