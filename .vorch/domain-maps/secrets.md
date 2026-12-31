# Secrets

`core/secrets/` owns the encrypted Secret Store, data key protection, credential name matching, conversion of plaintext credentials, store health and Agent Secrets.

## Overview

Use `StorageManager` for data-directory credentials, including Skill environment requirements, Extension and MCP writes and credential RPCs (`storage.md`). Consumers choose their environment-variable names. Runtime resolves process environment first (`runtime/service-properties.md`). Provider `TokenStore`, doctor validation and offline CLI commands can use the Secret Store directly.

`store.py` coordinates reads and writes through the public store API (`secrets/store-internals.md`). `_document.py` owns the schema and structural checks. `AgentSecrets` exposes records, grants and masking through separate modules listed in `secrets/agent-secrets.md` -> Source. Tools declare sinks and dispatch substitutes values (`tools.md` -> Contracts). Chat and Compaction apply the masker. Extensions contribute Secret Sources. The `secrets` Tool, `/secret` and RPCs live with their callers.

## Terms

Secret Store and Agent Secret are shared terms in `.vorch/GLOSSARY.md`.

### Data key
The random AES key that encrypts the entries of one store (Keys).

### Damaged entry
An entry whose sealed value is malformed or fails authentication under its store key, section and name (States).

### Import record
The record of an unfinished plaintext conversion that identifies which imported values may still be replaced or removed (`secrets/plaintext-conversion.md` -> Import record).

### Secret reference
The placeholder an Agent writes for a concealed value and sees when that value is masked (`secrets/agent-secrets.md` -> References and sinks).

### Sink
A class of Tool arguments eligible for substitution of an allowed Agent Secret (`secrets/agent-secrets.md` -> References and sinks).

### Secret Source
An Extension-provided password manager that supplies values for bound Agent Secrets, never grants (`secrets/agent-secrets.md` -> Secret Sources). Not a credential the Extension stores for itself.

### Secret request
A request for a Secret made by an Agent through the `secrets` Tool for the user to answer or decline (`secrets/agent-secrets.md` -> Secret requests and generate).

## Data Model

`<data-dir>/secrets.json` is an owner-only Generation 1 document. Runtime consumers share `StorageManager.secrets`. Keep the namespaces separate:

- Storage manages `credentials`. `core/providers/token_store.py` owns the ids and format of the sealed OAuth token documents in `oauth_tokens` (`providers/connections.md` -> Identity and Accounts).
- Automation owns `webhook_secrets` keys for both URL triggers. They are scoped to protocol and, for program tasks, SSH binding (`automation/triggers.md`, `automation/cron-webhooks.md`). A restored job without its live secret needs rotation.
- `agent_secrets` holds metadata and values sealed together per Secret id. `archive_revocations` holds cleanup receipts (`archive/recovery.md`).

`doctor config` checks the document, key and damaged entries. Data snapshots and configuration backups copy the encrypted values. A copy needs its original key to be useful. Whole-set restores keep the live store so they cannot undo later changes or lose converted credentials whose plaintext files are gone. A configuration backup replaces it only on explicit selection (`--file secrets.json`, `database/snapshots-and-recovery.md` -> JSON document set restore).

## Keys

The store creates its data key on first write and never rotates it in place. Windows defaults to DPAPI for the current account on this computer. Other systems use a key file. Key lookup depends on the account, home directory and `VBOT_SECRET_KEY_FILE`. Never overwrite an existing key file (`secrets/store-internals.md` -> Keys).

## Interfaces

- Use `credential_name_key` and `fold_credential_names` for the Windows case-insensitive rule shared by Storage, the Runtime fallback and plaintext conversion. Elsewhere distinct spellings identify distinct credentials.
- `seal_data` and `open_data` protect caller-owned bytes bound to purpose and identity. Opening never creates a key (`sessions/storage.md` -> Protected Tool data).
- `status()` reports state and key locations without values. The database kernel receives only the `secret_store_health` projection. Its `degraded_reason` degrades `data-store.status`, which includes the projection as `secrets` (`database/snapshots-and-recovery.md` -> Status).
- Runtime calls `settle_plaintext_credentials` before loading credentials. Only conversion consumes `.env` and `oauth/*.json` (`secrets/plaintext-conversion.md` -> Settle per start mode). Ignored plaintext credential files produce warnings.

### Credential RPCs

`secrets.list|set|unset` manage credentials by name (`server/rpc/secret_methods.py`). A value enters only through `secrets.set` and never appears in a result, error or log. The `vbot data-store secrets` commands use the RPCs or the store directly for a stopped loopback target (`cli/data-store.md`).

### Agent Secrets

`Runtime.agent_secrets` and `Runtime.secret_requests` serve in-memory reads. Run blocking writes and Secret Source calls off the Event Loop. Session grants require the full `SessionAddress`. Sub-Agents use only Secrets bound or passed to their Session (`passed_only`).

Only sink substitution, the shell environment and explicit `agent_secrets.reveal` can expose concealed values for use. Masked text shows a reference the recipient can use or `[redacted]`. See `secrets/agent-secrets.md` -> Masking for the limits on short values and image pixels. `agent_secrets.*` is distinct from `secrets.*`. Changes publish `resource_changed` with kind `agent_secrets`.

## States

- `absent` means no document. A missing entry returns `None`.
- `available` means the key opens the store. Bulk reads omit damaged entries, `entry` raises `SecretEntryUnavailableError` for them, and they stay reported and untouched until replaced or removed.
- `unavailable` means the envelope, encryption library, key protection or key failed. Default bulk reads return empty, while `entry` and ordinary writes raise `SecretStoreUnavailableError`. Stored credentials become unavailable and status degrades. The server can still start, and `entry_names` works without a key if the document loads.

## Conventions

Use one `SecretStore` per data directory and process. `update(change)` commits a `SecretTransaction` with at most one write. It enters `document_change` before the store lock and holds the inter-process `secrets.lock` from re-read through publication. `SecretStoreError` is a `StorageError`. Check the visible state after a failed write because a directory flush can fail after publication (`storage/atomic-files.md`).

Never log or print values. Operator reports can identify exact entries and files. Omit Provider Account suffixes from logs and exceptions, including OAuth paths (`logging.md`).

## Constraints & Gotchas

A CLI in another account or environment can fail to open a store the server opens. `vbot data-store secrets reset --yes` defers to the running server. Reset refuses a readable store or a transient read failure and saves a private copy before replacing an unavailable store.

Whole-set restores leave the live store in place, so a format change needs its own rollback path. A named pre-reset copy may refer to a key that is gone.

## Agent-facing text

This domain owns the `secrets` Tool definition, results and errors and the `## Secrets` System Prompt block with its Secret lines (`core/tools/secrets.py`), the note `/secret` and its form add to a Session (`core/chat/secret_giving.py`), the substitution refusals (`SecretUseError` in `core/secrets/agent_secrets.py` and `_agent_secret_grants.py`) and the capture-failure result (`core/chat/_tool_registry.py`). Before editing these texts, read their reasons in `secrets/agent-facing-text.md` and update its rows with every changed or added sentence. Shell and Sub-Agent Secret texts: `tools/shell/agent-facing-text.md`, `subagents/agent-facing-text.md`.

## References

Read these only when your task matches - not by default.

- Changing the `.env`/`oauth` conversion (import, retire, `settle_plaintext_credentials`), the Import record, or the plaintext and quarantined-store findings of `doctor` and the data-store status -> `secrets/plaintext-conversion.md`
- Changing credential names, case folding, the `secrets.*` RPCs or their clients -> `secrets/credential-rpcs.md`
- Changing the store document, key protection or lookup, encryption, read states, status, caching, `reset()`, locking or platform-specific tests -> `secrets/store-internals.md`
- Changing Agent Secrets: capture, grants, sinks, masking, Secret Sources, requests, `/secret`, Channels or `agent_secrets.*` RPCs -> `secrets/agent-secrets.md`
- Changing the bundled KeePassXC or 1Password Secret Source -> `extensions/keepassxc.md`, `extensions/onepassword.md`
- Changing how Secret references or requests reach a Model -> `model-communication.md`
- Changing the durable store format or snapshot coverage -> `json-documents.md`
