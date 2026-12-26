# Sessions

Canonical Session history, accepted Accessor input, metadata, prompt state, activity, Stream drafts and SQLite persistence.

## Overview

`core/sessions/` owns the canonical database `<data-dir>/sessions.db`. Other domains use `ChatSessionManager` at runtime. Offline CLI conversion opens `SessionStore` directly. Read-only operator inspection can also use SQLite directly (`sessions/storage.md` -> Operator inspection). The database kernel owns data snapshots, the data-store marker, quarantine and recovery (`database.md`).

Forks share settled history through lineage. A side conversation also freezes the saved tail of a running Run. A history edit supersedes its replaced tail in place. Choose the current view or own audit for each read (`.vorch/GLOSSARY.md`). Filtering `entries` by `session_key` alone misses inherited entries and includes superseded ones (`sessions/lineage.md` -> Views).

## Terms

### Entry
One item of Session history, including Tool results, Run summaries and history-edit markers (`sessions/storage.md` -> Tables). Distinct from an Archive Entry (GLOSSARY), despite the shared field name `entry_id`.

### Lineage and fork point
A fork's lineage identifies the ancestor storing each inherited range and the extent of that history at fork time. The fork point is where the fork's own entries start (`sessions/lineage.md` -> Fork). The direct fork parent only names the Session the fork was made from.

### Superseded entry
An entry a history edit replaced: it leaves its owner's current view but stays stored for the own audit and for forks made before the edit (`sessions/lineage.md` -> History edit).

### Materialized copy
An ancestor entry stored in a descendant before its fork point, to preserve a running Run's snapshot or detach the history from a deleted ancestor (`sessions/lineage.md` -> Fork, Delete).

### Review fork
A Reflection's fork that follows the lifecycle of its source (`sessions/lineage.md` -> Delete, `automation.md` -> Reflection). User forks and forks into another Agent or Project survive deletion of their source.

### Stream draft
Streamed Model output awaiting an Assistant entry, retained for restart recovery (`sessions/runs.md` -> Stream drafts). A draft is neither a history entry, a journal nor request input.

### Prompt state
The Session's prompt pins, seen Skills and prompt-cache affinity id, kept outside metadata (`sessions/lists-and-metadata.md` -> Prompt state APIs).

### Prompt-cache affinity id
An opaque routing hint for Provider prompt caching (`sessions/lists-and-metadata.md` -> Prompt state APIs). Correctness must never depend on it. It is distinct from a Session id or generation.

## Extension-owned execution

Sessions keeps bindings and receipts separate from open metadata. Extensions own their domain state. The registered owner, exact address and Session generation establish authority. Forks and materialized copies carry no binding. Owner-managed Sessions reject ordinary archive, move and delete. Keep synthetic `tmp_...` participant Agents out of ordinary Agent and Project discovery (`sessions/owned-execution.md`).

## Storage Contract

- `sessions` stores one row per generation, with at most one live row per public address and any number of archived generations. Entries, Runs, lineage, prompt state and owned relations reference the immutable surrogate `session_key`, so changing the address preserves history ownership.
- Required reads such as `get` and `get_metadata` raise `SessionNotFoundError` (a `ChatSessionError` subtype) for a missing live address, distinguishing a concurrent delete/archive from storage failure. For the same absent Session, `exists` returns `False` and `summary` returns `None`.
- Channel conversation pointers, conversation kinds and group participants are Channel state in `channels.db`, not Session metadata (`channels.md`).

## Interfaces

- Use `ChatSessionManager.run_async(function, ...)` for direct blocking Session database work. Keep other work on its own pool. The kernel allows exceptions to database worker routing only where the owner documents them (`database.md` -> Interfaces, `statistics.md` -> Interfaces, `archive/purge-and-retention.md` -> Purge order).
- `ChatSession` is a path-free handle. `load` reads the own audit and `load_active` the current view. `load_since(cursor)` returns both deltas or `None` when a rebuild is needed (`sessions/history-api.md`). `get`/`get_async` capture the live `generation_id` during the presence check. Chat passes it to Run admission. Address-only handles have no generation expectation.
- `write_lock(address)` protects ordered Chat boundaries and whole move, fork and archive operations. Keep Provider latency and other unbounded work outside this context-reentrant lock (`sessions/history-api.md` -> Write lock).
- Use `list_summaries_page` for bounded Accessor reads. There is no full-metadata listing. Rely on SQL for Recall visibility, never classify metadata in Python (`sessions/lists-and-metadata.md`).

## Cross-Domain Rules

- Chat owns `ChatMessage`, request assembly, Run execution, Compaction behavior and when Stream drafts are written. Sessions owns persistence, ordering, views, validation and transaction boundaries.
- Agents and Projects share Runtime's Session manager. Standalone stores close any manager they create. Pair Session and file changes under the snapshot barrier and compensate a failed half (`sessions/ownership.md` -> Paired changes).
- Recall reads the current view with canonical positions for exact attribution (`sessions/search.md`). Statistics reads only the own audit through `load_since`. Ordinary appends must stay incremental (`statistics.md`). A derived-index failure never blocks a canonical write.

## Constraints & Gotchas

- Use generation plus `seq` for pagination and frozen snapshots. Public Message ids can repeat even within one generation, and forks and materialized copies share ids across Sessions. Accept public ids where compatibility requires it. Adding uniqueness would require changing the Compaction contract and auditing imported data.
- Delete a Session through `_store_mutations.delete_session`. It materializes descendants' copies before deleting their ancestor. A direct delete while descendants still inherit from it violates `session_lineage.ancestor_key` (`ON DELETE RESTRICT`).
- For partial metadata updates use `mutate_metadata` or `mutate_metadata_with_previous`. Splitting read and replacement across transactions loses concurrent fields. Keep mutation callbacks deterministic and free of side effects. Store only JSON-serializable values. `ensure_metadata` may call its mutation twice. Prompt state requires its dedicated APIs (`sessions/lists-and-metadata.md`).
- Key derived freshness on generation and revision. Recreating an archived address can repeat its revision. Reread when `history_id` changes after a restore (`sessions/lists-and-metadata.md` -> Lists and batched reads).

## Agent-facing text

This domain owns the title System Prompt (`TITLE_SYSTEM_PROMPT` in `core/sessions/titles.py`). Before you change, add or delete a sentence of it, read `sessions/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Forks, moves, history edits, deletion, review-fork lifecycle, which entries a view holds -> `sessions/lineage.md`
- Message search, the FTS indexes, their upkeep, rebuild or status health, canonical searchable text (`search_content.py`) -> `sessions/search.md`
- Accessor input acceptance, Queue recovery, temporary bindings, owned Runs, group titles, discovery, delivery, Note, Extension Tool or command receipts -> `sessions/owned-execution.md`
- Store modules, tables, indexes, named migrations, space reclamation, payload compression, protected Tool data, write budgets, snapshot facts, bootstrap, offline inspection or the `vbot-docs` script -> `sessions/storage.md`
- Run admission, settlement (`finish_run`) or restart recovery, stored Run membership, Tool call storage, Stream drafts, change statistics, completion activity, read marks or notification policy -> `sessions/runs.md`
- History appends and reads, operator inspection, cursors, Chat History snapshot, Compaction commit, reply targets, deferred Notes, Skill cache, write lock -> `sessions/history-api.md`
- Session creation and lookup, lists, summaries, batched reads, metadata keys (including Task input provenance), prompt-state APIs, Recall visibility or Ephemeral Sessions -> `sessions/lists-and-metadata.md`
- Working Project binding, standalone SSH working directories, rename retargeting, Sub-Agent links, Session archive and the archive ledger, archive scope membership, restore provenance or paired Agent/Project changes -> `sessions/ownership.md`
- Session or group title generation, the title parser or title callbacks -> `sessions/titles.md`
- Reading or importing another coding agent's conversation, imported-message provenance, and atomic initial history -> `external-history.md`
- Selecting a channel for a Model notification, including a persisted Note or System Reminder -> `model-communication.md`
