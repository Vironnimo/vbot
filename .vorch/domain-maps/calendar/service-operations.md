# Calendar: service operations

How series updates move exceptions and how event deletion interacts with bound event jobs. Interfaces summary: `calendar.md` -> Interfaces.

## Series updates

`CalendarService` in `core/calendar/service.py` manages events and occurrences. Updating a series preserves omitted fields. A new start keeps its length. An empty or null RRULE ends repetition. Exceptions follow a moved start when the new rule produces that key, stay at their old key if still valid, or drop. Distinct originals targeting one key refuse the entire change before persistence or callbacks and name both originals and their target (user decision 2026-10-23). Switching between timed and all-day maps exceptions by local date and gives moved instances the new length. Event deletion returns the bound jobs it removed.

## Event-job binding

Once deletion is admitted, cancellation waits through both Calendar persistence and bound-job deletion, including a wait for the Cron edit lock. When bound-job deletion fails, the event stays deleted and the error is raised; the jobs then wait without an event and no longer count as references. Event and occurrence changes and deletions run one at a time (`_edits` lock).
