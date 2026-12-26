# Storage

`core/storage/` owns the data-directory layout, initialization, temporary file lifecycle and filesystem access for Settings, credentials and prompt files.

## Overview

`StorageManager` composes these services. Route path changes to `DataDirectoryLayout`, Settings logic to `core/settings/`, prompt files to their stores and retained temporary files to `TemporaryFileManager`. Creating a directory does not give Storage ownership of its format, contents, retention or recovery.

## Canonical layout

Use `Config` (`core/utils/config.py`) to resolve the data directory and `DataDirectoryLayout` (`layout.py`) for immutable paths within it. `DATA_DIRECTORY_RELATIVE_PATHS` lists directories to prepare. Some owners create additional directories on demand. Before adding files beneath an existing path check that owner's cleanup policy (`storage/initialization.md`).

A new root is published atomically with initial Settings (empty unless the caller provides a seed) and a bootstrap marker. `initialize_data_directory(require_new=True)` refuses an existing root. Otherwise initialization can prepare directories and seed missing Settings without replacing files. It never gives an existing root a missing marker. The database kernel refuses canonical opens without that `data-store.json` marker (`database.md` -> Evolution contract, item 6). No credentials are seeded.

Explicit layout initialization requires every directory. Runtime preparation continues past unavailable subtrees so each affected owner can handle its failure locally.

## Temporary files

`TemporaryFileManager` (`temp_files.py`) manages retained categories below `artifacts/temp/`. Completion is idempotent. Retention starts when the last lease finishes. Cleanup only sweeps managed categories. Tools own Scratch Areas and the web_fetch browser profile, producers clean up their atomic staging files, and Extensions have no temporary-file API.

For an artifact handed to a Session, pass `owner=artifact_owner(project_id, agent_id, session_id)` to `create`. This hashes the full address. Restricted Sessions may read their own folders (`session_artifact_dirs`), never other Sessions' folders or loose files at the category root. Terminal logs require separate launch-scope checks (`tools/terminal.md` -> Permission Rules). Private Provider files never count as Session artifacts.

## Settings & credentials

- `StorageManager` owns raw `settings.json` I/O and shares a process-local transaction lock per path. Enter `document_change` before the lock. `core/settings/updates.py` performs section merges and compares effective `base` values inside the transaction (`settings.md`).
- External edits stay live. Tolerant reads can serve the last usable Settings during a storage failure. Mutations require a strict read and use `write_json_document` to preserve unknown fields (`json-documents.md`).
- Use the data-directory credential helpers over `StorageManager.secrets`. The Secret Store owns locking, key protection and plaintext conversion (`secrets.md`). Storage never loads `.env`. Removing a stored credential leaves the process environment intact.

## Prompt files

Storage reads prompt fragments (bundled `resources/prompts/`, overridden per name by a hand-created data-dir copy) and persists System Prompt block layouts and overrides per scope; the prompts domain composes them (`prompts.md`). `PromptBlockStore` is the single block id-to-path writer and raises on unsafe ids rather than sanitizing; fragment names must be in `PROMPT_FRAGMENT_NAMES` and Agent ids valid before any path is built, so traversal and absolute fragment paths are invalid storage data, never sanitized inputs (`storage/prompt-files.md`).

## Conventions

Use `core/utils/atomic.py` for atomic publication. Choose deliberately between replacement, exclusive publication of a complete file and exclusive creation for later publication (`storage/atomic-files.md`). If a directory flush raises `AtomicWriteSyncError` after replacement, the new file is visible and its durability unconfirmed. Keep cached state consistent with it and avoid replaying the mutation.

## Constraints & Gotchas

Do not sweep durable artifacts (attachments, speech, models, debug, performance) as temporary files. Generated images belong to callers in the Workspace or Project outside the layout.

## References

- Resolving the data directory, choosing a path, changing initialization, root publication, installer seeding or `require_new` -> `storage/initialization.md`
- Changing a temporary category, Session access, retention, leases, filenames or cleanup -> `storage/temporary-files.md`
- Changing Settings transactions, caching, `settings_revision`, unreadable files or credential helpers -> `storage/settings-and-credentials.md`
- Changing prompt fragment reads, Agent-scope prompt seeding, or block override and `layout.json` persistence -> `storage/prompt-files.md`
- Choosing or changing an atomic helper (Windows replace retries, exclusive publication, metadata preservation) -> `storage/atomic-files.md`
- Loading or writing durable JSON, including snapshot admission -> `json-documents.md`
