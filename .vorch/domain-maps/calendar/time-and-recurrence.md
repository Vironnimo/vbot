# Calendar: time and recurrence

How recurrence expansion resolves local times across DST, how exact endpoints are kept, and how windows, free slots and `when` ranges are computed. Conventions summary: `calendar.md` -> Conventions.

## Time input

`CalendarService(data_root, tz=...)` accepts the injected application zone. `_event_times.py` resolves event and occurrence edits with one captured zone per edit. `_time.py` uses `tzlocal` only to resolve the host default, never per operation. Tests pass an explicit zone such as `Europe/Berlin`.

Convert an offset time to the event zone. Core and RPC interpret naive input in the application zone unless `timezone` is supplied. On updates the Tool uses the event's stored zone by default, and the WebUI edits in that zone and sends exact instants. Reject invalid offsets such as `+05:75` for event times, window bounds and timestamps supplied as `when`, even alongside an explicit start.

## DST and recurrence

Only an empty or null rule clears repetition. Whitespace, a prefix or separators alone are not an empty field. New rules permit whitespace only around separators, reject underscores inside numbers and require another BY part alongside BYSETPOS (RFC 5545 section 3.3.10). Existing stored rules remain readable and can move without resubmitting a new rule.

Repeating timed events anchor wall-clock in their zone (09:00 stays 09:00 across DST): dateutil expands the rule on naive local times and the zone is attached afterwards. A start inside a DST gap shifts forward by that gap and keeps its wall-clock length; ambiguous starts use the first occurrence unless the anchor/override selects an exact endpoint (`recurrence.resolve_local_span`, `test_recurrence.py`). A timed UTC `UNTIL` bounds each resolved start inclusively in UTC, including shifted gap starts and explicitly selected overlap anchors; a local `UNTIL` or date keeps its local boundary. `_instant_rule.py::InstantRule` preserves naive occurrence keys and the dateutil query interface while applying exact instant bounds; COUNT counts admitted starts, excluding candidates before a shifted gap start or explicitly selected fold. Window and occurrence-key lookups skip complete recurrence intervals before their lower bound. COUNT rules keep the original start so earlier occurrences still consume their count. Lazy iteration uses bounded lookahead to keep resolved UTC starts ordered across gaps, including non-hour transitions and skipped dates; simultaneous occurrences retain their distinct original ids so event jobs run each once. A changed start re-normalizes the rule, whose meaning depends on the start (weekday, UNTIL, BYHOUR).

When a weekly rule overflows into year 10000, dateutil can stop before emitting the final week's BYSETPOS selections. Only on that failure, `iter_rule_keys` expands the last week one Gregorian cycle earlier and `InstantRule` restores the local dates before applying timezone bounds.

## Exact endpoints

Moving an occurrence without a new end uses the stored length of its override or series. A displayed end that shifted out of a spring gap would otherwise lengthen the appointment. Repeating an unchanged start without an end preserves both exact endpoints, including for a single occurrence. Selecting the other instant of the same ambiguous local time counts as a move.

Timed anchors and overrides may store `endpoints` (exact UTC start/end with their source local times and zone). Reloads and unrelated edits retain them. Readers ignore them if an older writer changed the source fields. The format version stays unchanged; legacy records use the first fold. Zone edits retain endpoints that still fit the local interval. Across a fall-back, a backward-looking interval stores elapsed time as its positive nominal length for older validators. Future rule instances resolve in their zone without inheriting the anchor's fold.

## Windows and free slots

For explicit `from` and `to` bounds, `calendar.window` returns occurrences, events, projected Cron times and `system_timezone`. The WebUI presents both layers with their completeness flags. For `calendar_incomplete` the `calendar_incomplete_reason` is `storage` if the catalog is unavailable or entries were skipped, otherwise `limit` if a series was capped. `cron_incomplete` independently reports omitted job times. Its `cron_incomplete_reason` is `storage` for unreadable jobs or bindings, then `pending` for held one-time fires, then `limit` for preview caps, in priority order (`automation/cron.md` -> Calendar preview).

Date bounds can interleave across a rollback over midnight. `parse_preview_window` uses `core.utils.timestamps.civil_date_edge` (shared with Session search) to return the outer UTC bounds and any half-open exclusions. Both layers apply them before counting rows. Timed spans intersecting either part appear once, while points and all-day labels retain their start day. Explicit instant bounds are not civil dates.

`occurrences_in_window` uses half-open UTC bounds and a positive cap per event. `iter_window_occurrences` streams all overlaps ordered by UTC start, event id and occurrence id. `iter_occurrences(event, after)` merges moved instances with the rule in start order, including ongoing spans and points at or after the lower bound.

`iter_free_slots` returns whole gaps of at least the requested duration. Starts round up to five-minute boundaries no earlier than now. `find_free_slots` limits the results to ten by default.

All-day overlap compares UTC local-midnight bounds with the half-open query window, even within a single day. Empty spans on skipped local days are excluded from both window and Cron occurrence streams. A moved override has to name an occurrence produced by the rule. Free-slot search streams overlaps, merges busy spans, and rounds up in UTC, including outside the platform timestamp range. There is no query-span cap. The iterator omits occurrences with UTC endpoints beyond the supported datetime range. The Agent Tool pages by output size (`tools/calendar.md`), and RPC uses the bounded occurrence API.

## When ranges

For read windows, `when` replaces explicit `time_min`/`time_max`. The Tool refuses both together (`tools/calendar.md`). `core/calendar/when.py` resolves today, tomorrow, this or next week, this or next month, a date, a year-month or `start..end` against the supplied current time and application zone. A date on the right includes its whole day. Unknown expressions raise `CalendarValidationError` with the accepted grammar.

`when` range parsing includes the final day even for compact ISO dates such as `20300110`. An explicit midnight remains exclusive. It preserves ISO timezone designators and checks bound order in UTC after local-time resolution so a spring-gap range cannot silently produce an inverted UTC window (`test_when.py`).
