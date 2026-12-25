# Calendar: time and recurrence

How recurrence expansion resolves local times across DST, how exact endpoints are kept, and how windows, free slots and `when` ranges are computed. Conventions summary: `calendar.md` -> Conventions.

## DST and recurrence

Only an empty or null rule clears repetition. Whitespace, a prefix or separators alone are not an empty field. New rules permit whitespace only around separators, reject underscores inside numbers and require another BY part alongside BYSETPOS (RFC 5545 section 3.3.10). Existing stored rules remain readable and can move without resubmitting a new rule.

Repeating timed events anchor wall-clock in their zone (09:00 stays 09:00 across DST): dateutil expands the rule on naive local times and the zone is attached afterwards. A start inside a DST gap shifts forward by that gap and keeps its wall-clock length; ambiguous starts use the first occurrence unless the anchor/override selects an exact endpoint (`recurrence.resolve_local_span`, `test_recurrence.py`). A timed UTC `UNTIL` bounds each resolved start inclusively in UTC, including shifted gap starts and explicitly selected overlap anchors; a local `UNTIL` or date keeps its local boundary. `_instant_rule.py::InstantRule` preserves naive occurrence keys and the dateutil query interface while applying exact instant bounds; COUNT counts admitted starts, excluding candidates before a shifted gap start or explicitly selected fold. Window and occurrence-key lookups skip complete recurrence intervals before their lower bound. COUNT rules keep the original start so earlier occurrences still consume their count. Lazy iteration uses bounded lookahead to keep resolved UTC starts ordered across gaps, including non-hour transitions and skipped dates; simultaneous occurrences retain their distinct original ids so event jobs run each once. A changed start re-normalizes the rule, whose meaning depends on the start (weekday, UNTIL, BYHOUR).

When a weekly rule overflows into year 10000, dateutil can stop before emitting the final week's BYSETPOS selections. Only on that failure, `iter_rule_keys` expands the last week one Gregorian cycle earlier and `InstantRule` restores the local dates before applying timezone bounds.

## Exact endpoints

Moving an occurrence without a new end uses the stored length of its override or series. A displayed end that shifted out of a spring gap would otherwise lengthen the appointment. Repeating an unchanged start without an end preserves both exact endpoints, including for a single occurrence. Selecting the other instant of the same ambiguous local time counts as a move.

Timed anchors and overrides may store `endpoints` (exact UTC start/end with their source local times and zone). Reloads and unrelated edits retain them. Readers ignore them if an older writer changed the source fields. The format version stays unchanged; legacy records use the first fold. Zone edits retain endpoints that still fit the local interval. Across a fall-back, a backward-looking interval stores elapsed time as its positive nominal length for older validators. Future rule instances resolve in their zone without inheriting the anchor's fold.

## Windows and free slots

All-day overlap compares UTC local-midnight bounds with the half-open query window, even within a single day. Empty spans on skipped local days are excluded from both window and Cron occurrence streams. A moved override has to name an occurrence produced by the rule. Free-slot search streams overlaps, merges busy spans, and rounds up in UTC, including outside the platform timestamp range. There is no query-span cap. The iterator omits occurrences with UTC endpoints beyond the supported datetime range. The Agent Tool pages by output size (`tools/calendar.md`), and RPC uses the bounded occurrence API.

## When ranges

`when` range parsing preserves ISO timezone designators and checks bound order in UTC after local-time resolution; a spring-gap range cannot silently produce an inverted UTC window (`test_when.py`).
