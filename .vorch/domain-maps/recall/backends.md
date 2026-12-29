# Recall backends

The shared search contract is in `recall.md`. See `recall/passage-index.md`
for the index behind semantic and Hybrid retrieval.

An inclusive `since`/`until` selection can contain half-open UTC exclusions
when dates interleave across midnight. Include these exclusions in the source
snapshot. Filter Messages and literal Passages before ranking and paging;
for KNN, exclude ineligible row ids inside the query and use the same time
selection when counting pending Passages.

## Message search

`CanonicalSessionRecallBackend` (`canonical.py`) implements the internal
`canonical_scan` through `ChatSessionManager.search_messages(use_fts=False)`.
`sqlite_fts` reuses this path with FTS enabled. See `sessions/search.md` -> `search_messages`.
Sessions rechecks literal matches before paging. Standard
FTS can over-match, for example on the token `c` in `C#`.

Request one extra hit beyond the page to establish `has_more`. A search
cut short by the 10,000-candidate budget is explicitly partial. A scan due
to FTS catch-up or failure is degraded even if the scan completes.
The continuation includes the search method and any ranking revision in
addition to the generation-aware selection. A switch between FTS and a
scan requires a fresh search.

## Passage coverage

Vector, Hybrid and keyword fallback rankings check each candidate's generation and history revision in the same read as the hits. If any candidate is missing or stale, return the usable hits with the Tool's general reduced-coverage warning. Include the missing Session ids as a digest in the continuation. Repair can change attribution for an already indexed fork without changing the canonical revisions, FTS corpus or vector queue.

## `vector`

Semantic top-K Passages by cosine distance over the Passage index, without literal revalidation, per-session collapsing or universal cutoffs. When preparation or ranking returns `semantic_unavailable`, public `search_page` instead refreshes and searches the literal Passage catalog, retaining the existing vector space. The page is degraded with `LITERAL_ONLY_REASON`; `literal:`-prefixed snapshots bind keyword continuations to their source snapshot and keep them on keyword ranking after recovery. Switching from a semantic cursor to keyword ranking is refused as stale. `prepare_search` itself remains semantic-only so Hybrid never fuses keyword results twice. Both use `PreparedLiteralSearch` in `_literal_search.py`. The scope partition, the candidate filter (`rowid IN` the Passages the request's candidates show) and time filters execute inside the vec0 KNN before top-K, so ineligible Passages cannot starve eligible ones; each hit is then attributed to one Session (`recall/passage-index.md` -> Passage Catalog). A ranking cut at `KNN_MAX_K` still reports `has_more` on a page that reaches its end.

Search flow: the shared scope read (`CanonicalSessionRecallBackend._read_scope`: one `list_history_revisions` query on the Session database's worker pool) yields every live Session version and Recall visibility of the scope, the request's candidates with their creation order, and the source snapshot. With a pinned header of the binding's space, a continuation from another source selection fails before any embedding. The query embeds (purpose `query`) and fixes the dimension. During a confirmed remote transport outage of the same binding, the embedding service immediately signals unavailability for both search backends (see `../model_tasks/embeddings.md` -> Interfaces). A different space is pinned at once (dropping every vector). The catalog then refreshes for the candidates; the search embeds no documents. The ranking read also captures the current vector generation and the number of the candidates' Passages in the period still waiting (skipped texts do not count). Both bind the continuation, so indexing progress in that selection or a rebuild cannot mix rankings across pages. While Passages wait, the page is `degraded` with `SEMANTIC_PARTIAL_REASON` and the search nudges the indexer. One normalized Usage summary logs at DEBUG per search (`typed_search`). A damaged index is discarded and rebuilt once while a search prepares; damage found by KNN discards it for the next search.

A query pins a different space only while the observed pin generation still matches. If the indexer or another query pinned a different space during embedding, the semantic arm uses its existing unavailable path and preserves the newer vectors.

## `hybrid`

Reads the scope once, refreshes the catalog for its candidates once, and prepares the literal arm (Passage FTS) and the semantic arm (query embedding) over the same Passage index, then fuses ranks via Reciprocal Rank Fusion (`k=60`) - never raw score mixing. Fusion uses the complete catalog identity and counts each arm at most once per Passage; repeated public Message ids do not merge distinct hits. Its Tool capability defaults literal matching to `any_term`: a multiword topic keeps evidence for individual words instead of disabling the literal arm when one word is absent. Explicit lower-layer match modes remain honored. No universal cosine cutoff is introduced; Tool results distinguish keyword evidence from semantic candidates. Candidate depth grows until every selected hit's arm contributions are resolved and the requested prefix cannot be displaced under the unseen-score bound, preserving exact ordering and source labels as well as membership; each deeper pass reruns only the two ranked queries. Depth stops at `_RRF_MAX_DEPTH` (2048, below `KNN_MAX_K`), where the fused prefix is accepted as it stands and a page reaching the end of the fused ranking still reports `has_more` while an arm has more. An arm that fails to prepare or rank stays out for the rest of the search with explicit degradation; both failing returns `hybrid_unavailable`. A semantic arm that answered before indexing finished also degrades the fused page (`hybrid._degradation_reason`: keyword matches complete, or, when the literal arm failed, results incomplete). Cursors snapshot both arms - source or backend changes invalidate continuation rather than mixing rankings.

## Source and tests

- `core/recall/vector.py`, `core/recall/hybrid.py`; shared scope read in `CanonicalSessionRecallBackend` (`core/recall/canonical.py`)
- `tests/core/recall/test_vector*.py`, `test_hybrid.py`; contracts every backend shares (continuation binding, project-scope isolation) live in `test_backend_contract.py`.
