# Model Usage: recording rules

Producer accounting and ledger reads. For shared recorder contracts see `usage.md` -> Interfaces.

## Dispatch and attempt boundaries

Chat passes the admitted Session generation and actual Session binding to
`start`. The Run kind, Sub-Agent status and execution owner establish
`chat_origin` (`_chat_origin.py`). For producers without a generation, the
recorder reads the current generation at the supplied Session address. A
grouped request missing its binding uses retained evidence for that exact
generation and Run. These reads run off the Event Loop.

Chat overlaps registering intent with projecting Messages and Tools
(`core/chat/request_runner.py`). Both must finish before Adapter dispatch.
A failed or cancelled projection settles the intent. Shrinking an unsent
image upload locally reuses it. Abandoning that rebuild before the next
admission settles it as cancelled.

An inner Adapter transport retry with no separate Usage has no separate
accounting record. The shared Task client observes individual POST attempts.
GET polling and downloads create no Model request. Task accounting covers
the Task Model types and the delegated Live Voice backend.

Chat and Compaction retain their stream accumulator's Usage on failure or
cancellation. Chat also records buffered `failure_usage`. For Session/group
titles, Agent description drafts (`agent_description`), image understanding
(`TaskUsage.attempt(reported)`) and Extension sampling,
`stream_model_response(..., on_usage=...)` preserves partial reports.
A failed stream with no reported evidence leaves counters unknown.

## Settlement and enrichment

- `finish(id, usage, status=..., failure=..., input_estimate=None)` stores known canonical counters,
  their per-field estimate provenance and a cost snapshot, returning Usage with
  `usage_call_id`. Missing counters remain absent. Provider-reported cost takes
  precedence over catalog valuation. Recording does not infer token quantities
  for media. A physical request can report 0 through 1,000,000,000 tokens per
  counter. A missing or invalid counter leaves the previous value and its
  estimate flag together. Valid siblings and Provider charges
  survive. Local costs are revalued with the saved rates. The same bound applies
  to the speed token count; timing fields retain their signed SQLite integer range.
  A verified sum across physical requests can exceed the bound: only that field
  carries `request_token_parts`, whose bounded integers must sum to its exact
  value. A final-attempt snapshot alone cannot establish the earlier parts.
  Group and report totals sum the known counters without applying the request limit.
  Besides counters, flags and cost it keeps only Chat's validated
  output `speed` (`chat/usage.md` -> Output speed) and the request outcome
  (`usage.md` -> Failures). Other producer metadata such as `context_usage` returns to the
  caller unpersisted. Chat captures the duration at the response boundary, then settles
  the outcome, completed counters, speed, cost and input calibration in a single write.
  Small plain Usage payloads normalize immediately. Larger or nonstandard payloads
  normalize on a database worker before the write.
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
  When one report includes a scalar charge and a structured Provider estimate,
  the estimate flag applies to the scalar only if the amounts match. A later
  catalog estimate cannot turn that Provider estimate into an actual charge.
  Catalog-valued enrichment uses the first rates observed for that call, even
  when a producer supplies an unknown amount because the counters are incomplete.
  Enrichment and history import preserve additional stored cost fields and
  keep the full rate snapshot when reusing it.
  Completion without new Usage retains earlier measurements.
  A Decision request uses its endpoint price or a Provider charge; Chat catalog
  prices never fill an unknown Decision price during enrichment.

## Failure classification

A Chat step without a complete answer can report `incomplete` and an expired
Compaction budget `limit`. For exceptions, `_failures.py::classify_failure`
examines up to eight linked errors. It keeps the first HTTP status in
400-599 independently of the class. The first valid declared class wins.
Otherwise 401/403 mean `auth`, 408/504 `timeout`, 429 `rate_limit`, other
5xx `server` and remaining 4xx `rejected`. Without a status, a `TimeoutError`
takes priority over the `provider` fallback for errors with a boolean
`retryable` flag. Remaining errors are `internal`.

## Revision paging

`read_since(revision, page_size=1000)` yields `UsagePage(revision, records)`
from separate short read transactions, without holding a transaction open
while the consumer works. Even an empty read returns the first page with
its observed high watermark. A call changed between pages reappears with a
later revision. Replace earlier contributions and checkpoint only the final
watermark after exhausting the stream.

## Oversized measurements

On open (`_repair.py`), an indexed check finds previously recorded oversized token measurements,
including those written after a downgrade. Corrected rows receive new Usage
revisions, and the same transaction publishes corrected owned-group totals.
A store predating group totals defers its first backfill when old measurements
would enter it, then seeds it from the corrected ledger. Reopening clean data
keeps the existing revisions.

Measurement normalization and `MAX_REQUEST_TOKENS`: `core/usage/_request_usage.py`.
