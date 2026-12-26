# Settings and credential persistence

Read when changing how Storage loads, caches or saves `settings.json`, or the data-directory credential helpers. Schemas and section rules belong to `../settings.md`; the Secret Store to `../secrets.md`.

## Settings

- `StorageManager.load_settings` caches by the file stamp `(mtime_ns, size, inode)` taken before reading. Always re-read files modified within the last 3 s to catch writes inside one timestamp tick. `save_settings` invalidates the cache. Each read returns an independent parsed copy. Section loaders use the same freshness check and normalize a detached copy of the requested section.
- An unreadable file gives no cacheable version. Serve the last loaded or published Settings and retry on the next read. Before the first load use `unusable_settings_fallback` with its Permission Rules safeguard (`settings/sections.md` -> Unusable settings file). Invalid content follows the tolerant Settings rules (`settings.md` -> File reads).
- Storage raises and logs conflicts before persistence. `save_settings` uses `write_json_document` to preserve unknown keys and refuse an unreadable or invalid file (`json-documents.md`). If a directory flush fails after publication, the save reports unconfirmed durability and the published Settings remain available.
- `settings_revision` advances in this process on every `save_settings` and whenever a read first observes changed Settings. An external edit counts only after a load observes it. Compaction uses this revision for its per-Run cache (`compaction.md` -> Policy Resolution).
- `patch_settings` patches and validates known Settings within the Settings lock before one write, preserving unknown fields (pruning rules: `settings/sections.md`); section updates continue through `update_settings_sections`.

`save_settings`, `update_settings` (including section writes) and `patch_settings` enter `document_change(settings_path)` before taking the Settings lock, for the whole transaction. Nested writes reuse admission, so a snapshot-waiting writer leaves loop-side Settings readers free (`database/snapshot-consistency.md`, `test_settings_reads_continue_while_a_write_waits_for_a_snapshot`).

## Credentials

- `compare_and_set_data_dir_credential` checks the expected value and writes inside one Secret Store transaction. An empty expectation requires absence under every platform spelling and in the process environment. A nonempty expectation must match every stored spelling. It reports whether the condition matched. An empty replacement removes the stored credential.

- Data-directory credentials live in the `credentials` section of the Secret Store, `StorageManager.secrets` (`secrets.md`), the one store instance per data directory and process; `TokenStore` shares it. `load_data_dir_credentials()` (also `load_environment()`) returns every entry that decrypts, an empty snapshot while the store is unavailable; process environment keeps higher precedence when callers merge. On Windows the snapshot holds one spelling per credential (`fold_credential_names`, `secrets.md` -> Interfaces).
- `set_data_dir_credential` validates shell-style keys, rejects empty or multiline values and reports whether the stored value changed. On Windows the same transaction removes other case variants of the name. `remove_data_dir_credential` removes the exact spelling, or all case variants on Windows. It reports whether a match existed and never creates a store. Both raise `StorageError` (`SecretStoreError`) without writing while the store is unavailable (`test_storage_credentials.py`). Removal touches only the store, so process-env credentials can outlive removal. Values never copy into `os.environ` and never log.
