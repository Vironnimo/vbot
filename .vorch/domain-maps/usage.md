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
Runtime injects Sessions into the recorder so `start` captures that generation
off the Event Loop before dispatch. A caller that already knows it passes
`session_generation_id` and `start` reads no Session: Chat passes its Run's
admitted generation, which Run Admission Guards keep current while the Run is
active (`runs.md`). Requests without a resolvable Session keep it absent;
public address or Run-id reuse never proves historical ownership.

## Interfaces

- `last_request_usage(usage)` selects the final physical request measurement when the optional snapshot is present, including an empty or partial snapshot; otherwise it returns the ordinary Usage. Chat Context, Reasoning replay, output speed, Compaction and Decision calibration use this shared Usage boundary.

- `start(model, kind, ...scope)` durably allocates a `use_` id immediately before
  request dispatch. Model identity is `provider/model`; Connection is separate
  (`connection_id`, `provider:connection`). Chat passes the Connection serving each
  attempt since 2026-10-30; its earlier requests have none, and `model list`
  ranks routes by it (`models/model-list.md`). Each new Chat attempt records
  `chat_origin` from its admitted Run kind, Sub-Agent Session and execution
  owner. This origin serves Model ranking without changing Usage reporting.
- `finish(id, usage, status=..., failure=..., input_estimate=None)` stores known canonical counters,
  their per-field estimate provenance and a cost snapshot, returning Usage with
  `usage_call_id`. Missing counters remain absent. Provider-reported cost takes
  precedence over catalog valuation. Recording does not infer token quantities
  for media. A physical request can report 0 through 1,000,000,000 tokens per
  counter. A larger value is unreported; valid siblings and Provider charges
  survive. Local costs are revalued with the saved rates. The same bound applies
  to the speed token count; timing fields retain their signed SQLite integer range.
  A verified sum across physical requests can exceed the bound: only that field
  carries `request_token_parts`, whose bounded integers must sum to its exact
  value. A final-attempt snapshot alone cannot establish the earlier parts.
  Group and report totals sum the known counters without applying the request limit.
  Besides counters, flags and cost it keeps only Chat's validated
  output `speed` (`chat/usage.md` -> Output speed) and the request outcome
  (Failures); other producer metadata such as `context_usage` returns to the
  caller unpersisted. Chat captures the duration at the response boundary, then settles
  the outcome, completed counters, speed, cost and input calibration in a single write.
- `update(id, usage, *, input_estimate=None)` enriches the same call without
  changing its outcome. On either operation, with `input_estimate=(model, estimate)` a measured
  input in the merged Usage also teaches the calibration in the same write
  transaction. A physical request teaches at most one accepted sample, even if
  its settlement or enrichment is retried after restart. When Usage carries `last_request_usage`,
  only that final physical attempt's measured input teaches calibration; an
  empty or partial snapshot never falls back to aggregate attempt counters.
  Cumulative Live Voice reports replace counters instead of adding repeated
  snapshots. Token-only or estimated-cost updates keep an existing
  Provider-reported charge. A newer actual charge replaces it across scalar
  and structured reports, including an estimate with the same amount.
  Catalog-valued enrichment uses the first rates observed for that call, even
  when its initial or intermediate counters leave the amount temporarily unknown.
  Completion without new Usage retains earlier measurements.
  A Decision request uses its endpoint price or a Provider charge; Chat catalog
  prices never fill an unknown Decision price during enrichment.
- `input_estimate_factor(model)` and `record_input_estimate(model, *, measured,
  estimated)` are the input estimate calibration (`_calibration.py`). vBot counts
  every Model with one local encoding (`providers/request-policy.md`), while
  Providers tokenize privately, so local estimates miss by a stable per-Model
  ratio. Chat's Context accounting records each step whose Provider measured its
  input together with the uncorrected local estimate of exactly that request
  (`chat/usage.md` -> One Context rule), through that step's `update`;
  `record_input_estimate` writes
  synchronously, so its callers run it on their workers (Chat on its transform
  workers, Compaction on the Compaction workers); the
  factor is the ratio of their exponentially decayed sums (decay 0.98 per
  sample) with a 20,000-token prior at 1.0, clamped to 0.5-2.0. Samples below
  1,000 estimated tokens or with a ratio beyond 4x either way are ignored. The
  key is `provider/model`; a `::` Connection scope is ignored. One row per
  Model in `input_estimate_calibration`, loaded once when the recorder opens;
  reading the factor touches no database. It is an average over recent
  requests: it also absorbs Provider framing and fixed estimator reserves, and
  varies with the content mix (code, prose, languages). Each row records the
  `ESTIMATOR_VERSION` it was learned against (`estimator_version`, NULL before
  2026-10-19); rows of another version are ignored and the next sample starts
  that Model afresh, because a factor learned against a different estimate
  would distort the new one. The `web_fetch` view
  bound applies it too (`tools/web_fetch.md`).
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
- `import_session_history(source)` incrementally ingests retained own audit, including archives and superseded entries. The `session-history-v5` cursor and its Session database and restore identities commit with each batch. A changed source or restore replays from zero, including an empty source, because entry keys may recur. Restoring the ledger rewinds rows and cursor together.
  Entries without counters, costs or a call id advance the cursor without creating a request. Embedded `usage_call_id` deduplicates and recovers missing counters and speed, and measured Session evidence can replace estimates after restore. Earlier measurements, actual charges, attribution and failed/cancelled outcomes retain precedence. A recorded Provider estimate yields to an actual Session charge. Ledgers with Provider estimates revisit the v2 import.
  Ledgers with timed Chat or native decode windows revisit v3 history to pair a measured output count with the same request's duration (`historical_output_window`, `chat/usage.md` -> Output speed). Missing Session evidence, interrupted entries, estimated counts and known multi-request snapshots cannot establish that pair.
  A retained Run execution owner supplies group attribution across Session boundaries. The v5 import revisits eligible v4 records with missing group attribution. The retained entry must match the call identity, Run, request kind and any recorded Session generation. The same entry can establish a missing generation and group together.
  Legacy ids combine source database, Session generation, entry key and Message id, distinguishing restored key reuse and duplicate Message ids. Fork inheritance and materialized inherited prefixes stay outside the export.
  Runtime imports synchronously in bootstrap before any Agent lifecycle work or
  accessor can delete history (`Runtime.start()` is synchronous, so a
  background import would race Session deletion); Statistics catches up before
  reads.

  A second import, `retained-chat-origins`, advances by Usage revision in
  bounded batches and records the source database identity and restore. It
  fills missing Chat provenance from the exact retained Session generation
  and its own Run. It also recognizes a proven Sub-Agent Session or Extension
  owner, even when the Run is absent. Archive purge runs this import before
  deleting the remaining evidence. Unproven requests keep a null origin and
  continue to contribute to accounting.

`execution_totals(owner_name, group_id, run_ids=None)` reads settled requests for one owner/group, optionally exact Run ids, through an owner/group/Run index. It returns `calls`, `input_tokens`, `output_tokens`, `cost_usd`, `unreported_calls` and `unpriced_calls`; partial known costs remain visible, all-unpriced nonempty selections return null cost. It excludes in-flight requests, keeps failed/cancelled consumption, and sums stored USD snapshots in integer nano-USD without repricing. Whole-group reads use `usage_execution_totals`, maintained in the source mutation's transaction by additive triggers; exact Run selections retain the indexed call query. The named `owned_execution_totals` migration seeds existing groups once. Enrichment can decrease a sum; the projection subtracts the old settled contribution before adding the new one and preserves integer nano-USD. Triggers also cover history imports, restart interruption and older application writers. The canonical call ledger remains authoritative.

`execution_changes(owner_name, after=0, *, ledger_id=None, limit=1000)` pages only changed group snapshots through the owner/revision index. Each group retains one current revision, so repeated calls do not add another journal. A different continuity token resets to zero; a final page returns its transactional high watermark. The registration-bound Extension host exposes only its caller's groups (`extensions/host.md` -> API 34).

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

On open, an indexed check finds previously recorded oversized token measurements,
including those written after a downgrade. Corrected rows receive new Usage
revisions, and the same transaction publishes corrected owned-group totals.
A store predating group totals defers its first backfill when old measurements
would enter it, then seeds it from the corrected ledger. Reopening clean data
keeps the existing revisions.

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

Calibration rows are derived state, independent of call records. A loss or restore changes how quickly estimates correct themselves. A Model with unusable retained sums or an exhausted sample counter starts at the default factor. Its next valid sample reseeds calibration during Usage settlement.

Evidence: `tests/core/usage/test_usage.py`, producer accounting tests in Chat,
Compaction and Model Tasks, and `tests/core/statistics/test_statistics_accounting.py`.
