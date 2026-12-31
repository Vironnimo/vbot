# Semantic Indexing

Read this reference when you change semantic indexing: triggers, passes, batching, failures, backoff and skips, Embedding space changes, `IndexStatus`, or indexer logging. The ownership summary (only `SemanticIndexer` embeds documents, when it runs, the status RPCs) stays in `recall.md` -> Semantic Indexing.

## Lifecycle and triggers

`SemanticIndexer` runs while the selected backend is in `SEMANTIC_RECALL_BACKENDS` (`vector`, `hybrid`; `RecallIntegration` calls `set_enabled` at construction and on every reload) and a `text_embedding` binding is set. Runtime starts its loop task (`recall-semantic-indexer`) through `start_event_loop_service`, so only inside a serving Event Loop and never in safe-startup mode, and closes it before the index.

- Triggers: start (`START_DELAY_S` 5 s), every terminal Run (`RecallIntegration.observe_runs` adds a completion observer to each started Run; coalesced within `RUN_DEBOUNCE_S` 20 s), a periodic sweep (`SWEEP_INTERVAL_S` 600 s) that also catches edits, imports and Channel traffic, a `text_embedding` binding change (`Runtime.apply_settings_change` -> `embedding_binding_changed`), `rebuild`, enabling, and a search that finds waiting Passages (`on_waiting`). Settings changes, rebuild and enabling clear a pending backoff; the others respect it.
- A binding change or rebuild invalidates the in-flight pass, so a late provider response cannot restore cleared skips or delay the replacement pass. A successful first pass after rebuild or recovery records completion even when there are no eligible Passages. An unreadable Session defers completion even if it has no prior stamp or queued text.

## Passes and batching

- Before embedding pending windows, the index projects known Secret values and stored references anonymously against the complete source Message. A Secret crossing a Passage boundary is replaced in every intersecting window. Vector keys and character offsets still refer to the original text.
- Each selected text and its masking context use a single Session view matching the pass's canonical selection. A concurrent search can queue a different version after the stamp read. Restart the pass before embedding that batch.
- A pass refreshes the catalog over every live scope's conversation and Sub-Agent Sessions (`PassageIndex.refresh_scopes`, `recall/passage-index.md` -> Passage Catalog): one Session read lists them all (`ChatSessionManager.list_all_history_revisions`) and one stamp read compares them with the catalog, so a pass over unchanged Sessions costs those two reads whatever the number of scopes, and only scopes with a changed, new or departed Session are reread and written; indexed scopes without a Recall-visible Session are evicted. It then drains `pending_texts` newest first in batches of `BATCH_SIZE` (64 distinct texts, or the smaller `EmbeddingService.document_batch_size()` of a local Model, 8), one embedding call at a time, each followed by one short write. Usage of each stored batch adds to `indexer_state`, with the length of its texts.
- When every text in a rejected remote batch succeeds in smaller requests, the indexer uses the largest successful request size for the remaining batches and later passes for up to 24 hours. Reuse the hint only for the same effective endpoint, Model, authenticated Account (GLOSSARY -> Account) and configured binding. A skipped Passage supplies no batch-size evidence. A binding settings change clears the hint.
- Queue selection and waiting-text estimates start from `pending_vectors`, not the complete Passage catalog. Selection groups narrow hash/ref/timestamp rows before loading the limited batch's text; estimates group precomputed lengths. Keep full text out of these sorts: forcing a queue-first join alone makes a full rebuild more expensive.

## Failures and backoff

- Transient failures (network, timeout, retryable status, 429) back off 30 s doubling to 30 min and honor a longer `Retry-After` up to that 30-min ceiling, so an unbounded hint cannot stop the indexer (state `retrying`); a permanent rejection (another 400/413/422, a context overflow, or a local Model's `EmbeddingInputTooLongError`) bisects the batch, stores the accepted halves and records each single text that still fails in `skipped_texts` until the space changes or a rebuild; if every singleton of a multi-text batch is rejected and a reason is ambiguous, the pass stops as `error` because the request shape may be unusable. When every singleton exceeds a confirmed input limit, the indexer skips the batch and continues. An isolated zero vector in an otherwise usable response is skipped. An all-zero response leaves its texts queued as an unusable response. Configuration failures (unusable binding, 401/403, 404 model, unusable response) stop as `error` with the same backoff.
- A local Model (`EmbeddingSpaceIdentity.local`) has no provider to retry: not installed or not ready stops as `local_model_missing`, any other engine failure as `local_engine_failed`; a finished local installation re-triggers the indexer (`add_local_ready_listener`).
- An index failure discards a damaged index (`discard_if_damaged`) and backs off as `index_unavailable`. A failure to read the canonical store also backs off and preserves the Passage catalog and vectors. When a changed Session is unreadable or no longer matches the selection, keep its previous stamp for retry. Exclude that view from document embedding and masking for this pass. A current fork can still supply a shared Passage. The pass processes other Sessions and Agents without marking a deferred queue complete. Search requires the selected source revision, so stale rows cannot become hits.

## Embedding space changes

A pass whose binding names another space than the pinned header drops every vector first (logged with `reason=binding`), so a change of embedding identity re-embeds everything even when nothing was waiting. Equivalent target spellings keep their space (`model_tasks/embeddings.md` -> Interfaces). A dimension that differs from the pinned header re-pins and requeues everything. Both operations check the observed pin generation in the write transaction (`use_observed_space`). If a concurrent search changes the pin before a reset, re-pin, vector or skip can be saved, the indexer reloads the header before retrying. A pass that moves space more than `_MAX_SPACE_MOVES` (3) times stops as `space_unstable`. A response or competing pin from another binding restarts the pass.

## Status and logs

Failure to assemble a status notification skips that publication. Scheduled passes and later status notifications continue.

- `_index_status.py::IndexStatus.to_dict` defines the public status.
  Counts cover distinct stored Passages. Passages sharing text use one
  embedding, so `rate` counts texts embedded or skipped per second and
  `eta_seconds` estimates time for the waiting texts. Both are null outside
  indexing and until a pass finishes a batch and runs at least five seconds.
  Listeners receive every state change and progress at most every two seconds.
- `status()` and `rebuild()` never create the index file. If its presence
  cannot be checked, both report `DatabaseUnavailableError` so a skipped
  reset cannot look successful.
- Rates come from what the space's requests reported (`SpentMeasure`, `recall/passage-index.md`): tokens per character from those that reported tokens, else 1 per `CHARS_PER_TOKEN` 4; USD per token from those that reported tokens and cost, else the Model DB input price, 0 for a local Model. `estimate` applies both to the waiting characters. `spent.cost` is the reported cost plus, at that price, the tokens of requests that reported no cost, or their characters at that rate; `null` without a price. While the index holds unclassified usage (`recall/passage-index.md`), `spent.cost` is the reported cost only when every request reported one, the reported tokens at that price when every request reported tokens and none a cost, else `null`.
- Historical remote token sums that exceed the maximum possible across their reporting requests appear as `null` in `spent`. The token/character and price estimates fall back independently when their measurements are unusable. A directly reported charge remains available. The WebUI shows unknown spend when neither a cost nor a usable token count is available. Pinned vectors survive the check (storage and limits in `recall/passage-index.md`).
- Log a pass outcome with counts, duration, usage, Provider and Model at INFO. Count only texts visible to this pass in the start log, excluding texts with only deferred Session views. Announce its start at INFO only when that count exceeds one batch. Smaller starts and individual batches use DEBUG. Space pinning, rebuild and recovery use INFO. Warn once per failure condition (`Paused Recall indexing (code=...)`). Never log text content.

## Source and tests

- `core/recall/semantic_indexer.py` schedules passes. `_embedding_batches.py` stores and bisects batches under the active generation. `_index_failures.py` classifies failures and bounds retry delays. Runtime wiring `core/runtime/_recall.py` (`RecallIntegration`)
- `tests/core/recall/test_semantic_indexer.py` covers the indexer (order, status, visibility, rereading only changed Sessions, bisection, backoff, configuration errors, space thrash, scheduling with injected clocks and zero delays); Runtime wiring (stale files, deletion under any backend, Run nudge) is in `tests/core/runtime/test_runtime_recall.py`.
