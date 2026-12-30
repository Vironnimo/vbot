# Calendar: records and storage

The `events.json` document, its recovery of staged bound events, load retries and the event limits. Data model and storage summary: `calendar.md` -> Data Model.

## Records

`CalendarEvent` (`_events.py`) stores local `start` and `end` in a timed event's `tz_name`. A date has `tz_name: null` and resolves at application-zone midnight. An appointment defaults to one hour or one day. Equal all-day dates mean one day. Missing `kind` means `event`. A standalone `reminder` has equal start and end in both local time and UTC (user decision 2026-12-01). Older readers retain these point records as unsupported entries.

Store RRULE uppercase with `FREQ` first and no prefix. Only repeating events have `exdates` and `overrides`, keyed by the original occurrence start. Timed anchors and overrides may also keep exact UTC `endpoints` (`calendar/time-and-recurrence.md` -> Exact endpoints).

## Occurrence identity

New `evt_` ids use the shared Object IDs convention. Claim against both the loaded catalog and retained invalid entries before publication. Updates preserve the id.

A single event's occurrence has the event id. A repeating event uses its original local date or date-time to the second as the key. `occurrence_id` appends `_YYYYMMDD` or `_YYYYMMDDTHHMM` to the event id, with `SS` appended only for nonzero seconds. `parse_occurrence_id` reverses this. The nominal `original_start` stays the key even if a DST gap shifts the resolved start. `EventOccurrence` exposes local `start` and `end` in `timezone` (dates for all-day) and the corresponding `start_utc` and `end_utc` instants.

An override can change title, description, location or the start and end. Omitted fields inherit the series value unless already overridden. Null clears description or location. Reverting a field to the series value removes the stored change. A text edit preserves a time override even when a later series edit made the two spans coincide. An occurrence always keeps the series' timed or all-day form.

## Document and recovery

Storage: `<data_dir>/calendar/events.json`, an atomic Generation 1 document with `format_version: 2` and committed `events` (see `json-documents.md`). `_document.py` reads the catalog and prepares the records to persist. The service coordinates writes and recovery with bound jobs. Unknown event fields survive saves. An optional `pending_event` stages a bound event. Recovery publishes a new event if a durable job binds it. For an edit, `pending_job_change` names the job ID and its expected presence. Recovery publishes the edit if that state matches. Otherwise it keeps the committed events. An unavailable job catalog defers recovery. A required conversion reports the pending event ID and command. A version 1 document (events of earlier vBot versions) is ignored with a load WARNING and a `doctor config` warning and replaced by the next change; there is no converter (user decision 2026-10-08: no relevant old data). Invalid entries survive saves and appear in `doctor config`. A parseable exception key that differs from the stored date or whole-second local time form (including a fractional second) cannot match a recurrence. `doctor config` warns about it while the series stays available. With duplicate IDs the first valid record stays effective, including when recovery applies a staged edit. A new event cannot claim a retained ID. Deletion requires repair (`json-documents.md`). An unreadable file or missing timezone or recurrence data needed by a stored event leaves the service and its snapshots degraded. Lists and the WebUI window can be empty. Availability queries and mutations raise. Only a missing file is seeded empty (`test_service.py`).

Series IDs need an underscore so their occurrence IDs round-trip through `parse_occurrence_id`. An event ID cannot itself be an occurrence ID, including one exposed by a stored series without an underscore. Loading and `doctor config` check the whole catalog, including staged records, independent of row order. Invalid committed records stay on disk but out of the active calendar. A valid series stays available. A stored record claiming one of its occurrences blocks edits and deletion of that occurrence until repair, including equivalent spellings with zero seconds.

After a final file replacement, a directory sync failure still publishes the new catalog, notifies subscribers and retires jobs of a deleted event. The caller gets `CalendarSyncError` because durability is unconfirmed. Writing a pending record alone never publishes the change. If a recovery write replaces the file but its directory sync fails, the next successful load announces the recovered entry even though the pending record is already gone.

## Load retries

Async catalog loads retry unreadable Calendar storage at most every 30 seconds. The last read error keeps mutations blocked until the entire document can be validated. Cron also preserves event bindings while Calendar cannot determine which event is pending. Once the pending ID is known, unrelated bindings can be removed.

## Limits

Limits (`_events.py`, `recurrence.py`): 2000 events; per event, 1000 removals, 1000 overrides and 500 occurrences by default in materialized reads (lazy Tool reads are uncapped). Title/description/location: 200/5000/500 chars. Timed/all-day durations: up to 30/365 days. Stored start years and explicit start and end inputs in the event zone: 1000-9000. RRULE allows DAILY, WEEKLY, MONTHLY and YEARLY with all RFC 5545 parts except BYSECOND. BYHOUR/BYMINUTE are timed-only, with at most 24 distinct starts per day. INTERVAL <= 1000, COUNT <= 10000, COUNT and UNTIL mutually exclusive, 500 chars maximum. Empty series are refused; distant first matches are valid. BYDAY unions plain and numbered weekdays before BYSETPOS and COUNT. New ordinals follow RFC 5545 section 3.3.10; stored weekly/daily ordinals remain plain weekdays.
