# Debug: trace store

How `DebugTraceStore` writes, caches, prunes and clears Provider traces, and the Debug tree's file modes. See `debug/provider-traces.md` for the nested trace and metadata contract.

## Reading and saving

`<data_dir>/artifacts/debug/traces/` holds one JSON file per trace and a metadata-only `index.json`. Validate the canonical lowercase UUID4 hex id before any trace-path I/O. Use the async store methods from the Event Loop. Listings read the index newest first. Status and Settings use `count_traces_async()` on the same worker to avoid copying or sorting the index.

The Runtime supplies a callback for `debug.trace_limit` (default 50, maximum 500). Each save applies the current value even to a recorder created before a Settings change. `save_trace_in_background` returns false if it cannot admit another hand-off.

## Store mechanics

A listing refreshed after a terminal Run sees the traces submitted before it on the shared `OrderedWorker` (`debug.md` -> Overview). Saving a trace syncs two files to disk. At `MAX_PENDING_CAPTURES` (32) outstanding hand-offs across both stores, another automatic Provider capture is dropped with a WARNING. Runtime shutdown awaits `drain_debug_traces()`.

Trace files and the index use atomic replacement. A save replaces each lone UTF-16 surrogate with U+FFFD, since a Provider's JSON can decode to one that UTF-8 cannot write. Index publication precedes pruning. An unreadable or malformed index refuses saves before any cleanup; listings remain empty until it is readable and valid again, and explicit clear remains available. After a failed write, cleanup runs only when the index can still be read and validated: previously published captures stay protected, and an uncertain new capture stays until the next successful save can classify it.

The trace thread keeps the index in memory once read (one process-wide copy per index path) and reads the file again only when its stamp `(mtime_ns, size, inode)` changed, as when another writer replaced it, or after a failed save. The first save after each such read removes orphan captures and trace temporary files left by interrupted writes before adding another capture; a missing index starts a new catalog. Retention deletes exactly the pruned captures once the index is published. Trace files and the index are compact JSON; no reader depends on their layout. Clear removes the owned trace tree, including nested leftovers, without following directory links.

Listing and retention use the instant of each offset-aware timestamp, with later publications winning ties. The index requires complete, correctly typed metadata with unique fields and trace ids. Ambiguous entries, invalid timestamps and lone surrogates make it unusable for listing, publication and cleanup. A trace file must carry its own id. The store fills an omitted id on save and rejects a mismatch on save or retrieval.

A failed retention deletion invalidates the cached catalog, so the next save reconciles the leftover capture against the published index and retries its cleanup.

The orphan sweep and explicit clear also remove interrupted atomic writes of `index.json`. A directory check failure aborts clear before the index is removed. Trace reads and writes reject linked Debug or trace directories, including Windows junctions. Clear rejects a linked Debug root and removes a linked traces directory as a link only.

## Slow requests

When Chat's request turns out to be a Slow request, `ProviderAdapter.keep_slow_debug_traces` lets the recorder name the captures it made for that `DebugContext` (retries included) and hands their ids to the store. The mark runs on the trace thread after the captures it refers to and writes `slow_ms`, the wait for the first output, into their index entries; unknown ids are ignored and a failure is only logged. The next save applies the retention: the 20 slowest captures of each UTC day stay for 14 days and do not count toward `debug.trace_limit`; the other marked ones are pruned like any trace. Status counts them all, so the count can exceed the limit.

## File permissions

On POSIX the Debug tree uses owner-only directories. New traces, index files, audio and metadata are created with owner-only file modes before content is written. Runtime startup tightens retained ordinary files and directories even with capture disabled, without following links or changing shared hardlinks.
