# Statistics

`core/statistics/` reports Model consumption and retained Session activity.
It owns a disposable projection and the instance-wide measurement period.

## Overview

`UsageRecorder` supplies durable requests from `model-usage.db` (`usage.md`).
Session history (GLOSSARY -> Own audit), Run records and Tool invocations
supply diagnostics (`sessions.md`). Statistics reads these sources locally. Chat writes never
depend on a successful projection. Providers own the separate limit
observations in `provider-usage.db` (`providers/usage.md`). Statistics
neither fetches nor caches them.

Runtime shares one `StatisticsIndex` and recorder across RPC and Extension
readers. The kernel-managed index at `statistics/session-statistics.sqlite`
must be fully rebuildable. No raw text, Reasoning, arguments, Result payloads
or Skill content belong in it. A restore of either canonical database
invalidates its projection even when the new revision matches the old one.

The optional measurement start in `statistics/period.json` is durable
operator state. `StatisticsService` owns it separately from the index
(`_period.py`). It participates in `doctor config` and data snapshots.
Starting or clearing a period changes no Session or Usage record.

## Report sections

`StatisticsService.report` and `report_async` reconcile once and build only
requested sections in `core/statistics/_sections/` order. The WebUI and CLI
consume the same response fields. Keep the public imports under
`core.statistics`. The response carries `generated_at`, the effective
`window` (bounds, timezone and bucket), the selected sections and, for a
period request, the shared measurement start.

All sections use the same half-open window, aligned to UTC hours except for
the exact measurement start. Report and Run activity RPC bounds require
explicit offsets. The IANA timezone controls presentation and local dates,
never a missing offset. Series use UTC hours up to 48 hours and local dates
otherwise. Run activity uses exact overlap instead of report buckets.
For section fields and selection rules see `statistics/report-sections.md`.

## Interfaces

`server/rpc/statistics_methods.py` validates report, period and Run activity
requests and exposes Session tree Usage. All async index reads, including
their canonical Session reads, use the index database's bounded worker pool.
Startup warmup reconciles without a report outside safe startup mode
(`server/_app_lifecycle.py`).

- `statistics.report` supports selected sections and narrower Usage
  responses. `statistics.run_activity` lists overlapping Runs for time
  correlation with Provider limits. It attributes no cause.
- `statistics.session_usage` covers one or several live Session trees.
  `group_usage` (`temporary_agents.usage`) covers owned Runs of an Extension
  group. Both use retained diagnostics. For canonical settled consumption
  at recorded prices use `usage/group-totals.md`.
- The Librarian and Skill manager read `skill_package_usage` without a
  window. `model_route_usage` counts completed Chat requests of the user's
  own conversations by Model and Connection for `model.list`
  (`models/model-list.md`, GLOSSARY -> Connection).

Before index reads, the recorder catches up retained Session Usage
(`usage/history-import.md`). Only the recorder writes accounting facts.
An index busy beyond its wait limit returns a retryable `domain_error`.

## Cost accounting

`core/models/pricing.py` accepts Provider charges and estimates, including
zero. Statistics separates reported charges, estimates, list prices and plan
allowance. Catalog rates value eligible calls without billing evidence.
All `StatisticsIndex.read` callers must share the service's offline
`pricing_lookup`. A read reprices retrospective calls in the shared index
before aggregate maintenance.

Sum integer nano-USD rounded per call. Unknown cost is `null`, distinct
from a known zero (`statistics/cost-accounting.md`).

## Aggregate tier

`_rollups.py` updates aggregates in the same transaction as their facts.
Unchanged sources and pricing write nothing to the index. No report is
retained between reads.

- **Incremental maintenance must equal a full rebuild** after appends,
  corrections, edits, deletions, Usage revisions and repricing. Identify
  old and new contributions or the affected unit for every new mutation.
  Extend this equality contract in `test_statistics_rollups.py`.
- **Bump `_PROJECTION_VERSION`** in `_index_schema.py` for new fact or aggregate
  tables and changes in row meaning. Kernel schema reconciliation can
  create a table empty but cannot populate its history. Adding only a
  database index needs no bump.
- Aggregate in SQL over `agg_*` and fold small grouped results in Python.
  Put new per-row walks into aggregate maintenance. Small indexed detail
  queries and the Compaction interval walk are described in
  `statistics/reconcile-and-aggregates.md`.

## Conventions

- **Attribution.** Keep Identity and Project Sessions (`agent@project`)
  distinct. Extension participants display as `extension:<owner>`.
  Current titles override saved ones only for the same proven generation,
  including after a move. Reused addresses cannot supply labels or combine
  generations. Durable calls can lack or outlive a Session. Their Agent and
  Project accounting stays where consumption occurred.
- **Run identity.** Join Messages and requests by explicit Run id within
  the Session generation. Footer order never establishes membership.
  Canonical Run records supply status and timing. Runs count from admission.
  In-progress change statistics can advance without a new Message.
- **Forks.** Inherited and materialized prefixes never duplicate activity.
  Deleting an origin can invalidate fork cursors when history materializes.
  The origin's activity leaves but incurred consumption remains. Store search
  and Recall instead attribute inherited content to surviving descendants.
- **Token provenance.** Preserve per-field estimate flags and separate
  totals for the estimated share. Cached tokens are already in input and
  reasoning tokens are a subset of output.
- **Cache and reasoning totals** include every call, estimated calls too
  (user decision 2026-10-06). Count an unreported counter as zero. Divide
  cache reads by all input, without Provider exceptions. Keep presence
  evidence for pricing and cache-break diagnostics.

## Constraints & Gotchas

A canonical read failure propagates and leaves the index intact. Busy or
locked raises `StatisticsUnavailableError` without discarding. Damage
permits one rebuild per failure. A closed index raises
`DatabaseUnavailableError`. Each attempt needs fresh result state, even
when retrying against a transient index.

Temporary tables must have names distinct from all index tables because
SQLite resolves unqualified names in `temp` first. Drop them before and
after each read. Scoped reads must not prune unrelated Sessions.

## References

- Changing report fields, RPC validation, measurement periods, windows, Run activity, Usage detail or sparse series, diagnostics heuristics, WebUI tab queries or CLI output -> `statistics/report-sections.md`
- Changing source cursors, restores, index failures, locking, scoped reads, facts, aggregate maintenance, origin classification, Run totals or query performance -> `statistics/reconcile-and-aggregates.md`
- Changing reported and estimated costs, rounding, repricing, legacy pricing or archive/purge effects -> `statistics/cost-accounting.md`
- Changing Extension activity, participant slices, group usage, takeover attribution, Session tree usage or batch selection -> `statistics/group-usage.md`
- Changing Librarian or Skill manager usage reads, Skill offers or activations -> `statistics/skill-usage.md`
