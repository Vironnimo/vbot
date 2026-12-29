# Model Usage: Session-history import

How retained Usage from Session history enters the ledger and how retained requests regain their attribution. Read before changing the import, its cursor version or attribution recovery.

## Import

A retained call id must bind to SQLite as UTF-8. Existing ledger fields must survive enrichment, including fields this version does not recognize. If that is impossible, the batch and cursor roll back together. The startup protection described in `usage.md` also applies to these failures. `_history_import.py` advances both cursors under the recorder's import lock.

- `import_session_history(source)` imports own audit, including superseded and archived entries. Each batch commits its `session-history-v5` cursor and source database/restore identities. An identity change restarts even an empty source because keys may recur. Ledger restore rewinds calls and cursor together. Fork inheritance and materialized inherited prefixes are excluded.
  Entries without counters, cost or a call id only advance the cursor. An embedded `usage_call_id` deduplicates and recovers missing counters and speed. Measured evidence replaces estimates, including estimated Provider charges (v2 replay). Prior measurements, actual charges, attribution and failed/cancelled outcomes prevail.
  Edited history can carry a copied call id. Only a receipt with the same request kind and no conflicting Model, Run or generation can settle a pending or interrupted request, fill its Session generation or supply Chat provenance. Compare known Models without the Connection pin.
  Timed Chat and native decode windows revisit v3 for a measured count and duration from one request (`historical_output_window`, `chat/usage.md` -> Output speed). Missing, interrupted, estimated and multi-request evidence cannot establish that pair.
  V5 revisits v4 calls missing group attribution. A retained Run owner establishes the group, even across Sessions, when a compatible receipt also matches the recorded Run id. The same entry can supply the missing generation. Group recovery retains the Session binding separately for historical Agent attribution. Legacy ids include the source database, generation, entry key and Message id to distinguish key and id reuse.
  Runtime imports during synchronous bootstrap before lifecycle actions or accessors can delete history. Statistics catches up before reads.

  `retained-request-attribution` pages by ledger revision independently of the history cursor. Even without an Assistant receipt it fills missing Chat provenance and the actual Session binding for grouped requests from their exact retained generation, live or archived. Archive purge imports first. Missing generations keep their original snapshots. An empty indexed attribution page for a known source needs no cursor write.
