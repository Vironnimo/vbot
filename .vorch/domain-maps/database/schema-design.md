# Schema design rules

Design rules for every Generation 1 table and later addition in a kernel database, core or Extension. They complement the additive rules of `../database.md` -> Evolution contract, which decide whether a change may ship at all.

## Identity and evolution

Both kernel tables are STRICT. `PRAGMA application_id` comes from `APPLICATION_IDS`, one per owner family with a shared id for Extensions. `canonical_database_path` maps core names to hyphenated filenames (`provider_usage` -> `provider-usage.db`) and `ext.<owner>.<name>` to `extension-data/<owner>/<name>.db`.

- `PRAGMA user_version` and `kernel_meta.format_generation` record the format generation (currently 1). Registered canonical databases also record it in the data-store marker.
- `kernel_meta` holds `database_id`, `database_name`, `format_generation`, `created_at`, `created_by_version`, and `projection_version` for disposable databases.
- Applied data migrations are recorded only in the Migration ledger `kernel_migrations` (one row per migration: `name`, `applied_at`, `applied_by_version`, `breaks_older`), never in ad-hoc version keys in owner tables.

New tables, views, indexes and triggers are additive. Give a changed index, view or trigger a fresh name. Reconciliation refuses a different live object, an addition existing rows reject (such as a unique index over duplicates), or an unreadable declared table or view with `DatabaseSchemaMismatchError` (`database/connections.md` -> Open sequence).

A `Migration` name matches `[a-z0-9][a-z0-9_.-]*`, for example `sessions.0003_backfill_x`. Its optional `apply` runs after reconciliation in the same transaction. A marker without `apply` suffices for a new role or enum value older binaries would misread. A release with any `breaks_older=True` migration, core or bundled Extension, must name the affected database and downgrade cost under Before you update (`.vorch/workflows/release-workflow.md`).

The named-column guard recognizes private write targets by `temp.` qualification or `CREATE TEMP TABLE` in the same file. It has no allowlist.

## Table design

- No enum CHECK constraints on extensible vocabularies (roles, kinds, statuses, causes); CHECK stays for permanent invariants such as `>= 0`, `json_valid`, paired nullability.
- Hot tables stay narrow, with large payloads in 1:1 side tables.
- Integer surrogate keys for internal relations.
- JSON only for genuinely open payloads.
- Content-addressed storage for large repeated values.
- Timestamps follow the canonical-text rule in `../database.md` -> Evolution contract through their one owner `core/utils/timestamps.py` (`format_canonical_timestamp`, `parse_timestamp`, `canonical_timestamp`, `utc_now_timestamp`; aware values only, a value without an offset raises; readers of stored values use `parse_canonical_timestamp`, which raises on any non-canonical form because that can only be bad data, or `is_canonical_timestamp` when validating a whole record; `parse_timestamp` stays for incoming values such as CLI or RPC arguments). The kernel, Stores and Extensions use it instead of private copies.
- `AUTOINCREMENT` where a key feeds a derived index or projection.
- Every index has a named reader.
- Growing values are appended as chunk rows, never rewritten.

Tests of the evolution contract: `tests/core/database/test_database_evolution.py` (incl. an older-binary simulation); Session integration in `tests/core/sessions/test_store_database.py`.
