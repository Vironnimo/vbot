# Recall

`core/recall/` searches persisted conversations. Sessions owns canonical
history and visibility, Memory owns curated facts and Tools owns the
`session_search` surface. Recall supplies ranked excerpts with bounded
canonical context. A result is partial evidence, never a transcript.

## Overview

`core/runtime/_recall.py::RecallIntegration` owns the selected backend,
one Passage index and one `SemanticIndexer` per Runtime. The index and
indexer outlive backend reloads. `Runtime.reload_recall_backend()` rebuilds
the registry from Settings and Extension contributions, then registers
`session_search` with the resolved backend. Registration fixes both
behavior and description.

The default is `sqlite_fts`. An unknown backend or failure constructing a
non-default backend falls back to it. Failure to construct the default
is fatal. A running `sqlite_fts` backend can still degrade to a bounded
literal scan when its derived index is unavailable.

## Terms

See GLOSSARY -> Current view for the Session history visible to Recall.

### Semantic Recall
Search by meaning using vector embeddings (see Semantic Indexing).
Distinct from literal matching, curated Memory and Session browsing.

### Passage
An overlapping span of eligible canonical Message text anchored by its
source boundaries and offsets. The retrieval and fusion unit for semantic
and Hybrid search (see Passage Policy).

### Embedding space
The identity shared by comparable embeddings. A Provider's reported Model
name alone does not identify the space (`recall/passage-index.md` -> Index storage).

## Search Contract

- Every built-in or Extension backend implements `search_capabilities` and
  `search_page` (`core/recall/recall.py`). Registry creation checks both
  methods and requires a `RecallSearchCapabilities` result. Synchronous
  page calls run off the Event Loop.
- Capabilities describe actual result units, match modes, ordering and
  role support. They supply Tool guidance and defaults. Keep the public
  parameter set stable across backends. Role, match and order controls
  and pagination belong to the backend interface. The Tool owns query
  interpretation, scope restrictions and excerpt fitting
  (`tools/session_search.md`).
- `RecallSearchRequest` carries the normalized query, scope, filters,
  order and pagination. The Tool supplies `ToolContext.project_id`.
  Never accept a Project scope from Model input. Partition derived indexes
  by scope because Session ids can repeat. Admit `conversation` Sessions
  and, with `include_subagents`, `subagent` Sessions. Never admit `hidden`
  Sessions (`sessions/lists-and-metadata.md` -> Recall visibility).
  Apply explicit exclusions to the named Sessions only, including when
  a request selects one exact Session. Apply time bounds and any half-open
  `excluded_times` intervals before limiting candidates (`recall/backends.md`).
- A page is a deterministic slice of ranked Messages or Passages with
  canonical identifiers, continuation state, candidate Session count and
  explicit degradation when applicable. Keep scores internal. Built-in
  hits preserve the reported Session's generation from the ranking snapshot
  and the canonical Message sequence. Extensions can omit `generation_id`.
  Passage hits also retain character offset and full source length.
  Literal match spans must refer
  to original text even when case folding or whitespace normalization
  changes length.
- Continuations bind the backend, scope, query, filters, order and
  candidate histories including generation and restore identity. Only
  offset and page size can vary within a selection. Reject stale cursors
  instead of mixing rankings.

## Passage Policy

Sessions defines searchable content and shared literal query rules
(`core/sessions/search_content.py`, `sessions/search.md` -> Indexes).
Passages cover default conversation roles, including separately labeled
Compaction summaries, and never cross an entry boundary. Change
`PASSAGE_POLICY_VERSION` when changing window policy to force a rebuild.

## Passage index

`vector` and `hybrid` share the disposable kernel projection
`<data_dir>/recall/passage_index.sqlite`. It holds one Passage catalog,
literal Passage FTS and vectors of one pinned Embedding space. Changing
space drops all vectors. Keep SQLite work off the Event Loop and use
the async index API.

Store a shared Passage once per scope. Attribute it to one eligible
Session still showing it, preferring the owner and then the newest
eligible viewer, as in store search. Multiple distinct Passages from
the same Session remain separate hits.

## Semantic Indexing

Only `SemanticIndexer` embeds documents. It runs outside safe startup
with `vector` or `hybrid` selected and `text_embedding` bound. Searches
embed only their query and can wake the indexer when Passages are waiting.
A pass catalogs Recall-visible Sessions across live scopes. Skipped texts
do not count as waiting, so a complete page can miss semantic matches
until an Embedding space change or rebuild.

The server bridges `IndexStatus` to `recall_index_status` and exposes
`recall.status` and `recall.rebuild_index` (`server/rpc/recall_methods.py`).

## Backends

- `canonical_scan` is an internal Message scan, unavailable for selection.
  `sqlite_fts` uses Sessions' `session-search.db` and the same Message
  page shaping. Missing FTS and incomplete candidate searches report
  degradation.
- `vector` ranks Passages by cosine distance. Unavailable embeddings allow
  explicit keyword-only degradation without dropping the pinned vectors.
- `hybrid` combines literal and semantic Passage ranks. One failed arm
  degrades results. Both failing yields `hybrid_unavailable`.

## Lifecycle & Removal

Read each Session's Current view through `ChatSessionManager`. Recall
constructs no Session paths. Validate freshness with generation and history
revision within one canonical history. A restore invalidates the old proof
even if the revision matches. Additive catalog metadata can refresh from
source while preserving vectors.

Archive eviction (`archive.md`) is best effort regardless of the active backend. Index
failures must never block deletion. A stale hit cannot authorize a read
or fail an entire search when the source Session disappears.

## Constraints & Gotchas

- Apply structural filters inside vec0 KNN. Filtering global top-K
  afterwards can return false empty pages. Keep `k` within `KNN_MAX_K`.
  A rejected `k` is a query error, never grounds for discarding vectors.
- Fuse ranks, never raw FTS scores and vector distances.
- For extended read-only SQLite inspection follow the `vbot-docs` Skill
  route in `tools/session_search.md`. Runtime callers use the Session API.

## Agent-facing text

This domain owns the backends' Agent-facing search texts in `core/recall/`: the `search_capabilities()` Tool summaries and query guidance (`canonical.py`, `sqlite_fts.py`, `vector.py`, `hybrid.py`) and the degradation reasons (`SEMANTIC_PARTIAL_REASON` in `vector.py`, the `_*_REASON` texts in `hybrid.py`, `CANONICAL_FALLBACK_PARTIAL_REASON` and `_fts_fallback_reason` in `canonical.py`). Before you change, add or delete a sentence of them, read `recall/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing Passage windows, refresh, restore, attribution, literal FTS, Embedding space pinning, KNN limits or damage recovery -> `recall/passage-index.md`
- Changing semantic indexing triggers, batching, failures, backoff, skips, Embedding space changes, status events, rebuilds or logs -> `recall/semantic-indexing.md`
- Changing backend selection, reload or shutdown, canonical history reads, freshness, archive eviction or startup cleanup -> `recall/lifecycle.md`
- Changing Message or Passage ranking, candidate limits, KNN filtering, fusion, degradation or continuations -> `recall/backends.md`
- Changing `session_search` arguments, permissions, result shaping or excerpt caps -> `tools/session_search.md`
- Changing Session FTS, `search_messages` or the scan used by `sqlite_fts` and `canonical_scan` -> `sessions/search.md`
