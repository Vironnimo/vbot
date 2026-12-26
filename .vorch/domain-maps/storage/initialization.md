# Data-directory initialization

## Resolution and placement

An explicit directory wins. Otherwise `Config` (`core/utils/config.py`) checks `VBOT_DATA_DIR`, a `.vbot-worktree` marker in the current directory, the checkout marker and finally `~/.vbot`. A marker with `cwd_only` only applies in the current directory, so the checkout's dev data does not redirect installed CLIs elsewhere.

Keep these boundaries when choosing a location (`../storage.md` -> Canonical layout):

- `statistics/` mixes a disposable database with the durable measurement start (`period.json`). Reserve `recall/` for `passage_index.sqlite` and its sidecars. Runtime attempts to remove other files at startup (`recall/lifecycle.md` -> Startup cleanup).
- `extensions/` contains executable overrides. Persistent Extension state lives in `extension-data/<owner>/`, including canonical `<name>.db` files (`extensions/databases.md`). Keep Session bindings, delivery receipts and Run ownership with Sessions (`extensions/host.md`).
- The kernel owns the data-store marker (`DataDirectoryLayout.data_store_marker_path`) and creates its own roots on demand (`database.md`). `archive/` holds Archive Entry payloads (`archive.md`). A directory converted from vBot 0.4.4 or earlier can contain unread `pre-generation-1/` originals including old credentials. Never fall back to them.
- The global Skill history and archive live beside the writable Skill home (`skill-history.jsonl` and `skill-archive/`), created on demand (`skills.md`). Disposable composed Skill documentation (`artifacts/skill-docs/`) and prepared attachment images (`artifacts/prepared-images/`) are also on demand, separate from the installation, Skill home and Session deliveries (`skills/loading.md`, `attachments/store-internals.md`).
- Local speech and embedding engines use durable `speech-engines/` and `embedding-engines/` roots created by explicit setup (`model_tasks/speech.md`, `model_tasks/embeddings.md`). The checkout server's `vbot` goes under `bin/`. The PowerShell host cache lives outside the data directory (`tools/shell.md`).
- The CLI creates `recovery-reports/` on demand and keeps the newest ten reports (`cli/system-commands.md`).

## Root publication

A new root is prepared with its initial Settings and bootstrap marker listing no databases (`core.database.marker.write_bootstrap_marker`) in a private sibling. It is published atomically without replacing any existing entry (Windows rename, Linux `renameat2(RENAME_NOREPLACE)`). Losing publication never authorizes an unrelated existing directory. A failed Settings or marker write leaves the target absent and retryable. Handled failures clean up their staging, while a killed process can leave its private `.<root-name>.initializing-*` sibling. During installation, canonical subdirectories created concurrently count as existing, while a non-directory at a canonical path raises `NotADirectoryError` (`test_layout.py`).

The configured root may be linked. Within it, initialization prepares directories in parent-first order and refuses to create children through a symbolic link or junction. Runtime preparation reports the affected subtree as unavailable and continues with independent directories.

Seeding missing Settings into an existing root also stages the document privately and publishes without replacing an existing entry. A failed write leaves the name available for retry. A concurrent creator's settings remain intact.

## Fresh roots

Callers that require a fresh root use `initialize_data_directory(require_new=True)`: an existing root, including one created concurrently, raises `FileExistsError` before any seeding. Worktree creation uses this mode; its separate ownership records govern cleanup (`scripts/README-worktree.md`).

An installer can pass its complete initial Settings document as `new_root_settings`. That document is published with the root and marker, so a stop between root publication and installer completion keeps the install defaults. An existing root is untouched by this override.
