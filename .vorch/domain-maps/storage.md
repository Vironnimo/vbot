# Storage

Data-directory bootstrap, temporary-file lifecycle, atomic settings and credential persistence, and raw prompt-fragment file access.

## Overview

`core/storage/` owns the process-local filesystem services and the canonical placement contract for the runtime data root. It resolves the data directory (an explicit value, else the `Config` chain: `VBOT_DATA_DIR` -> a `.vbot-worktree` marker in the current directory -> the checkout's own marker -> `~/.vbot`; a marker with `cwd_only` applies only from the current directory, letting a development checkout carry a dev data dir without redirecting installed CLIs; `core/utils/config.py`), initializes the complete canonical structure, manages categorized temporary files, and reads/writes `settings.json`, the data-directory credentials (through its Secret Store, `secrets.md`), prompt fragments, and System Prompt block persistence. Storage owns placement but not schemas (`core/settings/`), prompt assembly rules (`core/prompts/`), or domain records stored in those directories; generated images are caller-owned Workspace/Project files outside the layout.

## Canonical layout

`DataDirectoryLayout` (`layout.py`) is the immutable path contract and `DATA_DIRECTORY_RELATIVE_PATHS` the set initialization creates; layout changes belong there, format and retention changes stay with the owning domains. Placement an agent could misread: `statistics/` holds the Statistics-owned disposable SQLite and durable `period.json` measurement start; `recall/` holds only Recall's disposable Passage index `passage_index.sqlite` with SQLite sidecars, and Runtime start deletes every other file there (`recall/lifecycle.md` -> Startup cleanup); `archive/` holds archive entry payloads (`archive.md`); `bin/` a checkout server's `vbot` command (`tools/shell.md`). Canonical databases belong to their owning domains, as do the global Skill home's history `<data-dir>/skill-history.jsonl` and archive `<data-dir>/skill-archive/` (Skills, created on first need, `skills.md`); the kernel's files and roots (`database.md` -> Data Model; the marker path is `DataDirectoryLayout.data_store_marker_path`) belong to the database kernel, which creates them on demand.

Initialization creates the full set non-destructively, with empty Settings only when missing and credentials on first write (`secrets.md`). At runtime, preparation continues past an unavailable subdirectory so its owner can handle the failure locally. Explicit layout initialization requires every directory. A new root is published atomically with its bootstrap marker, and an existing directory without a marker is never adopted; `initialize_data_directory(require_new=True)` refuses any existing root (`storage/initialization.md`).

Directory creation does not transfer ownership: Agents own their trees, Channels theirs, Cron/Bootstrap their job stores, Attachments/Speech their artifacts, Performance its Recordings and History Windows (`performance.md`), Live voice its call records (`model_tasks/live-operator.md`), Models the Model DB, Statistics its read model, Terminal Manager launch history, the CLI its recovery reports `recovery-reports/` (created on demand, newest 10 kept; `cli/system-commands.md`), the logging pipeline its daily log files and their retention (`logging.md`), local speech and local embeddings their engine roots `speech-engines/` and `embedding-engines/` (durable installation data, created only by explicit setup; `model_tasks/speech.md`, `model_tasks/embeddings.md`). Caches outside the data directory, such as the PowerShell host cache, are their owners' (`tools/shell.md`).

Current code reads only the canonical paths; there is no dual-read of an older layout, and an existing data directory without `data-store.json` is refused (`database.md` -> Evolution contract, item 6). A data directory converted from vBot 0.4.4 or earlier can still hold `pre-generation-1/`: the old files the conversion replaced, old credential copies included; vBot never reads it.

Runtime creates `<data-dir>/extension-data/<owner>/` for a loaded Extension's persistent host state. It is separate from `extensions/`, which contains executable overrides, and is not temporary-file cleanup data. Databases an Extension opens through `host.open_database` live there as canonical kernel databases `<name>.db` (`database.md`, `extensions/databases.md`). The Extension owns its format; canonical temporary Session bindings, delivery receipts and Run ownership remain in `sessions.db` (`extensions/host.md`, `sessions.md`).

Skills owns the disposable composed documentation generations at `DataDirectoryLayout.skill_documentation` (`artifacts/skill-docs/`), created on demand outside the user Skill home and installation (`skills/loading.md` -> Extension documentation).

Attachments owns the disposable image preparations at `DataDirectoryLayout.prepared_images` (`artifacts/prepared-images/`), created on demand outside Session delivery folders (`attachments/store-internals.md` -> Prepared images).

## Temporary files

`TemporaryFileManager` owns the retained categories under `artifacts/temp/`: `commands` (shell command logs, owned by `CommandManager`, `tools/shell.md`), `computer_use`, `speech`, `subagents`, `terminals`, `web_fetch`, and internal `providers` files and work directories. Native Providers release their private leases after use. Claude Agent manages the separate `providers/claude/` subtree itself (`storage/temporary-files.md`). Nothing under `providers/` is a Session artifact. Other children are not categories: Conversation Scratch Areas `scratch/` and their bookkeeping `scratch-state/` belong to Tools (`tools/scratch.md`); `atomic/` is short-lived staging its producers remove; `browser/` is the web_fetch browser's throwaway profile, which its owner removes when the browser stops and at its next start (`tools/web_fetch.md` -> Local browser). This lifecycle is internal - Extensions get no temporary-file API.

- Owner folders: a file vBot hands to one Session lies in that Session's owner folder `<category>/<artifact_owner(project_id, agent_id, session_id)>/` (`create(..., owner=)`; a hash of the full address): command logs, Computer Use screenshots, the audio a restricted Session's `generate_speech` returns (a link or copy of the shared `artifacts/speech` file), and Sub-Agent activity files, which lie in the Parent's folder because the Parent reads them. A restricted Session may read its own artifact folders (`session_artifact_dirs`). Terminal logs follow the separate launch-scope contract (`tools/terminal.md` -> Permission Rules); files in a category folder itself, from older vBots and the unowned `web_fetch` snapshots (read through refs, never by path), stay readable only with full access. Session/Agent ownership and the saved-view format of Web Fetch snapshots and screenshots belong to Tools.
- Retention: leases protect active files and idempotent completion starts retention: 72 h for every category except `subagents` (24 h) and Storage-managed `providers` entries (5 minutes for crash leftovers). Computer Use writes without leases, so its retention runs from each file's modification time (`extensions/computer-use.md`). Cleanup runs at start and every 60 s, off the Event Loop, removing only expired inactive regular files, and an owner folder once it is empty and expired (filenames and sweep: `storage/temporary-files.md`).

## Settings & credentials

- `<data_dir>/settings.json`: raw I/O, validation-gated loading, normalized persistence helpers and locked transactions remain in `StorageManager`; schemas, normalization, section merges and `base` comparisons belong to Settings (`core/settings/updates.py`). `save_settings` writes through `write_json_document`: unknown keys survive and a file that fails to load is never overwritten (`json-documents.md`); external edits stay live without restarting (caching, unreadable files, `settings_revision`: `storage/settings-and-credentials.md`).
- Data-directory credentials live in the `credentials` section of the Secret Store, `StorageManager.secrets` (`secrets.md`), the one store instance per data directory and process. Process environment keeps higher precedence when callers merge; values never copy into `os.environ` and never log (load, set and remove helpers: `storage/settings-and-credentials.md` -> Credentials).
- Storage never reads `<data_dir>/.env`: a plaintext credential file is converted once and otherwise ignored with a warning (`secrets/plaintext-conversion.md`).

## Prompt files

Storage reads prompt fragments (bundled `resources/prompts/`, overridden per name by a hand-created data-dir copy) and persists System Prompt block layouts and overrides per scope; the prompts domain composes them (`prompts.md`). `PromptBlockStore` is the single block id-to-path writer and raises on unsafe ids rather than sanitizing; fragment names must be in `PROMPT_FRAGMENT_NAMES` and Agent ids valid before any path is built, so traversal and absolute fragment paths are invalid storage data, never sanitized inputs (`storage/prompt-files.md`).

## Conventions

- Settings writes are UTF-8 sorted indented JSON with trailing newline. Atomic writes go through `core/utils/atomic.py`, staging under `artifacts/temp/atomic/` with fsync + `os.replace`: `atomic_write_bytes` (or `replace_existing=False` to publish a new file exclusively), `write_new_bytes` (exclusive create, published by a later step), `read_replaced_text` (JSON reads that may meet a replace) and `preserve_windows_file_metadata` (edit Tools staging beside a user file). Windows retries and these helpers' contracts: `storage/atomic-files.md`.
- Runtime `StorageManager` instances share one in-process Settings transaction lock per file path. The installer uses its own cross-process sidecar lock and same-directory atomic replace for an explicit-port update of an existing `settings.json`. Credential locking is owned by the Secret Store (`secrets.md`).
- New code routing: section validation/normalization -> settings domain; fragment/block file access -> the two stores; categorized temp leases -> `TemporaryFileManager`; atomic staging -> `core/utils/atomic.py`. `StorageManager` composes and orchestrates - no new normalization or path logic there.

## Constraints & Gotchas

- Durable artifacts (attachments/speech/models/debug/performance) are not temporary-file cleanup candidates; caller-owned generated images sit outside both.

## References

Read these only when your task matches - not by default.

- Changing prompt fragment reads, Agent-scope prompt seeding, or block override and `layout.json` persistence -> `storage/prompt-files.md`
- Changing data-directory initialization, root publication or `require_new` -> `storage/initialization.md`
- Changing `TemporaryFileManager` filenames or its cleanup sweep -> `storage/temporary-files.md`
- Changing how Storage loads, caches or saves `settings.json` (`settings_revision`, unreadable files, snapshot admission) or the data-directory credential helpers -> `storage/settings-and-credentials.md`
- Changing or choosing an atomic file helper of `core/utils/atomic.py` (Windows replace retries, exclusive publication, metadata preservation) -> `storage/atomic-files.md`
