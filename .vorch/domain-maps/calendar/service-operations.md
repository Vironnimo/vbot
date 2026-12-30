# Calendar: service operations

How series updates move exceptions and how event deletion interacts with bound event jobs. Interfaces summary: `calendar.md` -> Interfaces.

## Mutation paths

RPC (`server/rpc/calendar_methods.py`) accepts event or occurrence ids for update and deletion. Null or an empty string clears `description`, `location` or `rrule`. Use the event id to change its timezone or rule. An occurrence edit cannot change them. Deleting a whole event reports removed jobs as `cron_jobs`.

The RPC and `calendar` Tool (`core/tools/calendar.py`) hold `AutomationReferences.lock` over updates and deletions, including occurrence deletions that can reopen an earlier job's catch-up window. Creation with reminders also needs the lock. `CalendarService` serializes live edits with `_edits`, writes the detached catalog on Calendar workers and publishes it on the Event Loop.

The service logs a mutation at INFO with the event id, occurrence key where applicable, changed field names on update and `actor` (`rpc`, `tool` or default `internal`). Keep titles, descriptions and locations out of logs (`test_service.py`, `logging.md`).

## Series updates

`CalendarService` in `core/calendar/service.py` manages events and occurrences. `_series.py` applies patches and remaps exceptions before any job or storage changes. Updating a series preserves omitted fields. A new start keeps its length. An empty or null RRULE ends repetition. Exceptions follow a moved start when the new rule produces that key, stay at their old key if still valid, or drop. Distinct originals targeting one key refuse the entire change before persistence or callbacks and name both originals and their target (user decision 2026-10-23). Switching between timed and all-day maps exceptions by local date and gives moved instances the new length.

## Event-job binding

Runtime calls `bind_event_jobs` with Cron. Before storing an event or occurrence change, `_store_change` awaits `check_event_change(before, after)`. Cron needs a readable job catalog for changes to timing or recurrence (`automation/event-jobs.md` -> Calendar wiring). A missing target can raise `EventJobTargetMissingError` (a `CalendarValidationError`) and leave the catalog unchanged. After deleting the event, await `event_deleted(event_id, actor=)`.

Once deletion is admitted, cancellation waits through both Calendar persistence and bound-job deletion, including a wait for the Cron edit lock. Deletion can be the first Cron access after an outage, so Cron loads or retries its catalog before acquiring that lock. When bound-job deletion fails, the event stays deleted and the error is raised; the jobs then wait without an event and no longer count as references.
