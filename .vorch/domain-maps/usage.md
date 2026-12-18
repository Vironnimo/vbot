# Model Usage

`core/usage/` owns durable per-request accounting in `<data-dir>/model-usage.db`.
Statistics consumes it as a source; the Statistics index remains disposable.
The same owner keeps the input estimate calibration, which Chat, Compaction
(`compaction/strategies-and-checkpoints.md` -> Model call) and the Decision
Model (`model_tasks/decisions.md`) learn from measured requests (Interfaces).

## Ownership and lifetime

The request lifetime differs from the Session lifetime: Task Models and background
requests may have no Session, and archiving, deleting or purging a Session must not
erase already incurred consumption (an archive purge imports first,
`archive/purge-and-retention.md` -> Purge order).
`UsageRecorder` therefore owns its canonical database independently of Sessions,
Model catalog pricing, and Provider quota observations (`providers/usage.md`).
Runtime constructs one recorder and injects it into the request owners and
Statistics.

No request/response payloads, Tool arguments or credentials are stored.
Optional Agent, Project, Session, Run and Extension/group references are
attribution snapshots without foreign keys to removable domain records.
The optional `session_generation_id` identifies the exact canonical Session for
Run diagnostics after moves; it never rewrites those accounting snapshots.
At dispatch, Chat passes its admitted generation and actual Session binding directly.
Otherwise the recorder reads the current generation at the supplied address and any missing
binding for a grouped request by exact generation, off the Event Loop. An ordinary Session
keeps its Agent even when an Extension owns its Run.
Without a proven generation the saved attribution stands; address or Run-id reuse cannot supply it.

## Interfaces

- `last_request_usage(usage)` selects the final physical request measurement when the optional snapshot is present, including an empty or partial snapshot; otherwise it returns the ordinary Usage. Chat Context, Reasoning replay, Compaction and Decision calibration use this shared Usage boundary.
- A failed buffered Provider request can supply normalized counters and charges through `failure_usage` on `ProviderError` or `NetworkError`. Chat records them on the failed attempt. Streamed failures continue to report Usage deltas.

- `start(model, kind, ...scope)` durably allocates a `use_` id before dispatch. Chat overlaps it with message and Tool projection. Both must finish before Adapter dispatch. A failed or cancelled projection settles the intent. When Chat locally shrinks an unsent image upload, the rebuilt request reuses the intent. Abandoning it before the next admission settles it as cancelled.
  Model identity is `provider/model`. Chat records the serving Connection (`connection_id`, `provider:connection`); calls before 2026-10-30 lack it. `model list` ranks routes by Connection and `chat_origin`, derived from the Run kind, Sub-Agent Session and execution owner (`_chat_origin.py`, `models/model-list.md`). Usage reporting is independent of this ranking.
- `finish(id, usage, status=..., failure=..., input_estimate=None)` stores known
  canonical counters with per-field estimate provenance and a cost snapshot,
  returning Usage with `usage_call_id`. Missing counters remain absent, media
  quantities are never inferred, and Provider-reported cost takes precedence over
  catalog valuation. Besides counters, flags and cost it keeps only Chat's
  validated output `speed` (`chat/usage.md` -> Output speed) and the request
  outcome (Failures); other producer metadata such as `context_usage` returns to
  the caller unpersisted. Chat settles outcome, counters, speed, cost and input
  calibration in a single write. Counter bounds and `request_token_parts`:
  `usage/recording.md`.
- `update(id, usage, *, input_estimate=None)` enriches the same call without
  changing its outcome; completion without new Usage retains earlier
  measurements. With `input_estimate=(model, estimate)` either operation also
  teaches the input calibration in the same write transaction. Charge precedence,
  cumulative Live Voice reports and Decision prices on enrichment:
  `usage/recording.md`.
- `input_estimate_factor(model)` and `record_input_estimate(model, *, measured,
  estimated)` are the input estimate calibration (`_calibration.py`): a per-Model
  ratio between Provider-measured input and vBot's local estimate, learned from
  measured requests and read without touching the database.
  `record_input_estimate` writes synchronously, so callers run it on their
  workers. Learning rule, limits, storage and estimator versions:
  `usage/calibration.md`.
- `finish(..., cache_probe=CacheProbe(...))` also teaches the prompt cache retention in the same write; `prompt_cache_retention_seconds(provider)` returns the learned retention or None, read without touching the database. Learning rule and storage: `usage/cache-retention.md`.
- `read_since(revision, *, page_size=1000)` streams the current versions of
  changed calls as `UsagePage(revision, records)` pages in revision order, each
  from its own short read transaction (never one read held open while the
  consumer works, nor the whole ledger in memory). The first page always
  arrives and carries the watermark of its read; a call that changes between
  pages reappears later with its newer revision, so the last page's watermark
  covers everything delivered.
- `ledger_id` is the continuity token projections key their revision on:
  database identity plus its latest restore (`Database.restore_id`,
  `database.md`). It is stable across restarts, so Statistics continues
  incrementally; a restore changes it, so a projection rebuilds even when newly
  recorded calls have already caught up to its previous revision.
- `import_session_history(source)` imports retained Usage from Session own audit
  (superseded and archived entries included, fork inheritance excluded) in
  resumable batches; Runtime runs it during synchronous bootstrap and
  Statistics catches up before reads. It never fabricates missing requests.
  Cursor, revisits and retained-request attribution: `usage/history-import.md`.

`execution_totals(owner_name, group_id, run_ids=None)` returns settled request totals of one Extension owner group, and `execution_changes(owner_name, after=0, *, ledger_id=None, limit=1000)` pages its changed group snapshots; both read a transactionally maintained projection (`_execution_totals.py`), and the canonical call ledger stays authoritative. Fields, triggers and paging: `usage/group-totals.md`.

## Persistence and failures

`_schema.py` declares canonical Generation 1 tables through `core/database/`.
Runtime and offline tools register `model_usage`, so snapshots, health and recovery
include it. Every changed call receives a monotonically increasing revision;
there is no Session-triggered deletion or retention pruning.

If the ledger cannot open, a serving Runtime keeps the Channels and operator
commands available. Model requests fail before dispatch, accounting reads and
archive purges report the failure, and the next start retries the canonical open.
If only the startup history import fails, new requests can still record Usage.
This includes Session or ledger Usage documents that cannot be decoded as objects. The failed batch retains its import cursor.
In either case the Session writer protects history from physical deletion
until a successful import or shutdown; the next startup repeats the check.
Update verification requires both the ledger and the import.

Request producers must finish in cleanup even on validation errors and
cancellation. Response persistence settles before repeated cancellation
propagates, and so does `start`: a cancel cannot stop an insert the worker
already admitted, so `start` waits for it, settles that call as `cancelled`
and then raises the cancellation. A Model request that fails or is cancelled
mid-stream keeps the Usage its stream reported before: Chat and Compaction read
it from their accumulator, and Session titles, image understanding
(`TaskUsage.attempt(reported)`) and Extension sampling collect it through
`stream_model_response(..., on_usage=)`. Only a request that reported nothing
stays without counters. After a restart, a request still marked `started` becomes
`interrupted`; its counters remain unknown unless previously reported. This
records dispatch intent, not proof that the Provider received or billed it.
Inner Adapter transport retries that return no separate Usage are not separate
observable accounting records; the shared Task client can observe individual
POST attempts. GET polling/downloads do not create Model requests.

Historical Task Model requests and deleted history with no retained Usage cannot
be reconstructed. The import never fabricates them. Current request kinds cover
Chat, Compaction, Session/group titles, Agent description drafts
(`agent_description`), Extension sampling, all Task Model types and the
delegated Live Voice backend; producer details remain in their maps.

## Failures

Every settled call records `duration_ms`, from `start` to its first settlement
on the recorder's monotonic clock; a repeated settlement keeps it, including
after a failed settlement write is retried. Only a call
this process started has one: calls interrupted by a restart, imported from
Session history or recorded before 2026-10-20 keep it NULL. A `failed` call
also records why: `failure_class` and `http_status`, NULL for every other
outcome. Producers pass the exception that ended the attempt as `failure=`, or
a class name where no exception exists (a Chat step that ended without a
complete answer is `incomplete`; a Compaction time budget is `limit`).

`classify_failure` (`_failures.py`) walks the exception's cause chain (up to 8
errors): the first declared `VBotError.failure_class` wins, else the first HTTP
status 400-599 maps it (401/403 `auth`, 408/504 `timeout`, 429 `rate_limit`,
>= 500 `server`, other 4xx `rejected`), else a `TimeoutError` is `timeout`, a
`ProviderError` without status `provider`, anything else `internal`. The status
of the first error in the chain that carries one is kept either way. The
vocabulary is `core.utils.errors.FailureClass`, stable within Generation 1:
add a class rather than rename one, because stored rows and the Statistics
cube keep the value. The error message is never stored: it can quote request
content.

## References

Read these only when your task matches - not by default.

- Changing what `finish` and `update` store: counter bounds, `request_token_parts`, charge precedence, Live Voice reports, Decision prices, or the startup correction of oversized measurements -> `usage/recording.md`
- Changing the input estimate calibration: learning rule, limits, storage, estimator versions -> `usage/calibration.md`
- Changing the learned prompt cache retention: probes, buckets, storage -> `usage/cache-retention.md`
- Changing the Session-history import, its cursor and revisits, or retained-request attribution -> `usage/history-import.md`
- Changing owned-group totals or their change feed (`execution_totals`, `execution_changes`) -> `usage/group-totals.md`
