# Recall: lifecycle

How Recall reads canonical history and keeps derived rows fresh, what Runtime start removes from `<data_dir>/recall/`, and how backends close. Read before changing Recall's history reads, freshness checks, startup cleanup or backend shutdown. Removal on archive: `recall.md` -> Lifecycle & Removal.

## Reading canonical history

Canonical Messages always come from `ChatSessionManager`; Recall modules construct no Session paths and index/read only each Session's current view (`load_since(cursor).active_messages`, `recall_context`); canonical cursor validation forces a full reread after a history edit, so superseded entries cannot be rediscovered. Candidate and freshness enumeration uses version rows (`list_history_revisions` per scope, `list_all_history_revisions` for indexing passes; both carry each Session's Recall visibility) rather than Session summaries or open-ended metadata; ordinary appends project only the validated current-view delta; a new Session or invalid cursor requires its complete current view. Vector and Hybrid hits carry canonical Passage boundaries and do not hydrate a complete Session per hit. Freshness comparisons use `(generation_id, history_revision)`, never revision alone, so archive/recreate cannot reuse stale rows, and hold only for one Session history (`history_id`, `recall/passage-index.md` -> Passage Catalog).

## Startup cleanup

At startup, `RecallIntegration` removes stale files from its own `<data_dir>/recall/`, preserving `passage_index.sqlite`, its SQLite sidecars, open databases and subdirectories. Cleanup skips a linked root or an unavailable directory and never blocks the default Session search.

## Closing backends

Backends implement `SupportsClose`: `vector`/`hybrid` close only an index they own. `RecallIntegration` closes a backend replaced by `reload_recall_backend()` and the active one on shutdown, after stopping the indexer. A backend awaiting already-cancelled work still yields to shared index cleanup. Cancellation of the shutdown task propagates.
