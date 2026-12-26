# Model Usage

`core/usage/` owns durable per-request accounting in `<data-dir>/model-usage.db`.
Runtime injects one `UsageRecorder` into request producers and Statistics.
The recorder also learns input estimate calibration and prompt cache retention.
Model catalog pricing, Provider quota observations (`providers/usage.md`)
and the disposable Statistics index have separate owners.

## Ownership and lifetime

Task Models and background requests may have no Session. Archiving, deleting
or purging a Session never erases incurred consumption. An archive purge
imports first (`archive/purge-and-retention.md` -> Purge order).

Agent, Project, Session, Run and Extension/group references are optional
attribution snapshots without foreign keys to removable records. The optional
`session_generation_id` identifies the exact Session for Run diagnostics after moves.
A move leaves the accounting snapshots intact. Neither address nor Run-id
reuse proves ownership. An ordinary Session keeps its Agent even when an
Extension owns its Run.

Keep request and response content, Tool arguments, credentials and exception
messages out of the ledger.

## Interfaces

- Await `start(model=..., kind=..., ...)` before dispatch. Its `use_` id
  records durable intent, with no proof of Provider receipt or billing.
  Store the Model as `provider/model`. Chat records its serving Connection
  (GLOSSARY -> Connection) as `connection_id` (`provider:connection`, absent before
  2026-10-30) and supplies `chat_origin` for route ranking
  (`models/model-list.md`). Ranking filters never restrict Usage reporting.
- Always settle the attempt with `finish`, including on validation failure
  or cancellation. It returns Usage with `usage_call_id` and stores the
  outcome, known counters, per-field estimate provenance, cost snapshot and
  validated Chat output speed. Missing counters stay unknown and media
  quantities are never inferred. Provider billing evidence takes precedence
  over catalog valuation. `update` enriches that same call without changing
  its outcome. Completing without new Usage retains prior measurements.
- Preserve Usage already reported when a stream fails or is cancelled.
  A failed buffered attempt can carry `failure_usage` on `ProviderError`
  or `NetworkError`. Producer boundaries, retries and charge precedence
  are in `usage/recording.md`.
- `last_request_usage(usage)` selects the final physical request measurement
  when the snapshot exists, even if empty or partial. Only an absent snapshot
  admits ordinary Usage. Chat Context, Reasoning replay and Compaction share
  this distinction between a final request and aggregate consumption.
- `finish` and `update` can learn from measured input paired with the local
  estimate of that request in the same write. Decision Usage can count shared
  evidence per question and never calibrates Context (`model_tasks/decisions.md`).
  `finish` also accepts a cache probe. `input_estimate_factor(model)` and
  `prompt_cache_retention_seconds(provider)` need no database read.
  Without evidence they return `1.0` and `None` respectively. Run the
  synchronous `record_input_estimate` on a worker.
- `read_since(revision)` pages current versions of changed calls in revision
  order. Consume the entire iterator before advancing to the last watermark.
  Keep the revision with `ledger_id`, the database identity plus latest
  restore (`database.md`). Restarts preserve it. A changed identity requires
  a rebuild even if new calls have caught up to the old revision.
- `execution_totals` and `execution_changes` supply Extension owners with
  settled group totals and changed snapshots at recorded prices. The ledger
  stays authoritative. For retained Run diagnostics and retrospective
  pricing see `statistics/group-usage.md` and `statistics/cost-accounting.md`.

## Persistence and failures

`_schema.py` declares the canonical Generation 1 tables. Runtime and offline
tools register `model_usage` for snapshots, health checks and recovery.
Every changed call gets a monotonically increasing revision. There is no
retention pruning.

`import_session_history` imports retained Usage in resumable batches
from each Session (GLOSSARY -> Own audit). It includes superseded and
archived entries and excludes fork inheritance. Older Task Model requests
or deleted history without retained evidence cannot be reconstructed.
Runtime imports during synchronous bootstrap and Statistics catches up
before index reads.

If the ledger cannot open, a serving Runtime keeps Channels and operator
commands available. Model requests fail before dispatch. Accounting reads
and archive purges report the failure. The next start retries the open.
If only the startup import fails, new requests can still record Usage.
Even malformed Session or ledger Usage documents leave the failed batch's
cursor intact. In either case the Session writer protects history from
physical deletion until successful import or shutdown. Update verification
requires both the ledger and the import.

An admitted insert can complete after cancellation. `start` waits for it,
settles the call as `cancelled` and only then propagates cancellation.
Response persistence also settles before repeated cancellation propagates.
On restart, `started` becomes `interrupted` with only the counters already
reported.

## Failures

`duration_ms` runs on the recorder's monotonic clock from dispatch intent
to first capture or settlement. Chat can freeze it at the response boundary
before local preparation. Settlement retries keep that duration, including
after a failed write. Restart interruptions, imports and calls recorded
before 2026-10-20 lack a duration.

Only `failed` calls can retain `failure_class` and `http_status`. Pass the
exception as `failure=`, or a class when there is no exception. Add classes
to `core.utils.errors.FailureClass` instead of renaming values persisted
in Generation 1 and used by Statistics.

## References

- Changing a producer, dispatch scope, attempt boundaries, failure classification, settlement, enrichment, counter bounds, charge precedence, startup correction or revision paging -> `usage/recording.md`
- Changing input estimate calibration, sample recording, learning limits or estimator versions -> `usage/calibration.md`
- Changing prompt cache retention probes, buckets or storage -> `usage/cache-retention.md`
- Changing the Session-history import, its cursor and revisits, or retained-request attribution -> `usage/history-import.md`
- Changing owned-group totals or their change feed (`execution_totals`, `execution_changes`) -> `usage/group-totals.md`
