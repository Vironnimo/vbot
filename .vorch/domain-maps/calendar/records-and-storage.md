# Calendar: records and storage

The `events.json` document, its recovery of staged bound events, load retries and the event limits. Data model and storage summary: `calendar.md` -> Data Model.

## Document and recovery

Storage: `<data_dir>/calendar/events.json`, an atomic Generation 1 document with `format_version: 2` and committed `events` (see `json-documents.md`). Unknown event fields survive saves. An optional `pending_event` stages a bound event. Recovery publishes a new event if a durable job binds it. For an edit, `pending_job_change` names the job ID and its expected presence. Recovery publishes the edit if that state matches. Otherwise it keeps the committed events. An unavailable job catalog defers recovery. A required conversion reports the pending event ID and command. A version 1 document (events of earlier vBot versions) is ignored with a load WARNING and a `doctor config` warning and replaced by the next change; there is no converter (user decision 2026-10-08: no relevant old data). Invalid entries survive saves and appear in `doctor config`. A parseable exception key that differs from the stored date or whole-second local time form (including a fractional second) cannot match a recurrence. `doctor config` warns about it while the series stays available. With duplicate IDs the first valid record stays effective, including when recovery applies a staged edit. A new event cannot claim a retained ID. Deletion requires repair (`json-documents.md`). An unreadable file or missing timezone or recurrence data needed by a stored event leaves the service and its snapshots degraded. Lists and the WebUI window can be empty. Availability queries and mutations raise. Only a missing file is seeded empty (`test_service.py`).

Series IDs need an underscore so their occurrence IDs round-trip through `parse_occurrence_id`. An event ID cannot itself be an occurrence ID, including one exposed by a stored series without an underscore. Loading and `doctor config` check the whole catalog, including staged records, independent of row order. Invalid committed records stay on disk but out of the active calendar. A valid series stays available. A stored record claiming one of its occurrences blocks edits and deletion of that occurrence until repair, including equivalent spellings with zero seconds.

After a final file replacement, a directory sync failure still publishes the new catalog, notifies subscribers and retires jobs of a deleted event. The caller gets `CalendarSyncError` because durability is unconfirmed. Writing a pending record alone never publishes the change.

## Load retries

Async catalog loads retry unreadable Calendar storage at most every 30 seconds. The last read error keeps mutations blocked until the entire document can be validated.

## Limits

Limits (`_events.py`, `recurrence.py`): 2000 events; per event, 1000 removals, 1000 overrides and 500 occurrences by default in materialized reads (lazy Tool reads are uncapped). Title/description/location: 200/5000/500 chars. Timed/all-day durations: up to 30/365 days. Stored start years and explicit start and end inputs in the event zone: 1000-9000. RRULE allows DAILY, WEEKLY, MONTHLY and YEARLY with all RFC 5545 parts except BYSECOND. BYHOUR/BYMINUTE are timed-only, with at most 24 distinct starts per day. INTERVAL <= 1000, COUNT <= 10000, COUNT and UNTIL mutually exclusive, 500 chars maximum. Empty series are refused; distant first matches are valid. BYDAY unions plain and numbered weekdays before BYSETPOS and COUNT. New ordinals follow RFC 5545 section 3.3.10; stored weekly/daily ordinals remain plain weekdays.
