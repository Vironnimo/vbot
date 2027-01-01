# Database

The SQLite kernel (`core/database/`) owns connection policy, additive schema evolution, the data-store marker and maintenance guard, snapshots, recovery, configuration backups and data-store status. Owners declare a `DatabaseSpec` and keep their DDL, queries, domain errors and decisions.

## Overview

Canonical owners: the Session store (`sessions.md`), the Provider usage history (`providers/usage.md`), the Channel state (`channels.md`), the Model Usage recorder (`usage.md`) and Extension databases opened through `host.open_database` (`extensions/databases.md`; the bundled Swarm Extension is one). The Session message index (`sessions/search.md`), Statistics index (`statistics.md`) and Recall Passage index (`recall.md`) are disposable databases.

Storage places and creates the data directory, calling `write_bootstrap_marker` for a new root (`storage.md`). Extensions own when to open, restore or release their databases (`extensions/databases.md`). Operator surfaces live in `cli/data-store.md`, `server.md` and `webui.md`.

## Terms

For Data snapshot and Configuration backup see `.vorch/GLOSSARY.md`. Capture and restore rules live in `database/snapshots-and-recovery.md` and `database/config-backups.md`.

### Format generation
The counter identifying one database's compatible format family (Evolution contract).

### Migration ledger
The database's record of applied data migrations (`database/schema-design.md`).

### Retired index
A derived index explicitly withdrawn from a spec (Evolution contract).

### Canonical / disposable profile
A canonical database holds authoritative data covered by snapshots and recovery. A disposable database holds a projection the kernel can discard and rebuild empty (`database/disposable.md`).

### JSON document set
The JSON files captured together as one snapshot member (`json-documents.md` -> Snapshots and doctor).

### Compound mutation
A change that spans a canonical database and snapshot documents as a unit, such as an Agent rename (Snapshot consistency).

### Capture role
The relationship of a database's copy to the instant an online snapshot represents (`database/snapshot-consistency.md` -> Capture roles).

### Update snapshot
The pre-update state captured offline for rollback, which may still be private pending verification (`database/snapshots-and-recovery.md` -> Update rollback).

## Evolution contract (Generation 1)

1. Additive schema changes and pending data migrations apply automatically on open, in one transaction. New columns must be nullable or have a default and cannot be generated or part of the primary key (`database/schema-design.md`).
2. Reconciliation tolerates extra objects and columns. Never rename, remove or retype tables or columns, change constraints on existing tables or redefine an index, view or trigger in place. Only explicitly retired indexes are dropped.
3. Data migrations have stable append-only names. They must be idempotent and may fill only new structures or NULLs. A fresh database records migrations without running them.
4. Declare `breaks_older=True` when older code would misread the result. Older versions refuse an unknown breaking migration without quarantine. Going back requires restoring the pre-update data snapshot.
5. Name SQL columns so additive changes cannot break older binaries. No wildcard reads under `core/`, `server/` or `resources/extensions/`. List columns for every `INSERT` or `REPLACE` there and in `cli/` except into private temporary tables (`tests/core/database/test_named_columns.py`).
6. Only the updater or CLI performs destructive generation conversion, offline under a data snapshot and maintenance guard. An older canonical generation or missing data-store marker raises `DatabaseConversionRequiredError`, a newer generation `DatabaseFormatError`. Pre-Generation-1 data (vBot 0.4.4 and earlier) has no converter. Refusals, marker-less status and missing JSON `format_version` diagnostics share `older_format_hint()` (`database/agent-facing-text.md`).

Compare canonical UTC timestamps as text in SQL, never through `julianday()` (`database/schema-design.md`).

## Data Model

The kernel reserves `kernel_meta` for identity and generation and `kernel_migrations` for the Migration ledger. Canonical names determine paths through `canonical_database_path` (`spec.py`). Use `lower_snake` for core owners, `ext.<owner>.<name>` for Extensions (`database/schema-design.md`).

## Interfaces

- `open_database(spec)` refuses canonical opens during maintenance or without a marker. It registers new owners and attempts automatic restore of a missing, corrupt or foreign registered database from a verified snapshot. Missing with no suitable copy means unavailable, never a new empty database. Disposable owners use `DisposableDatabase` with a `projection_version`. Keep `open_offline_database` for conversions, staging and tests. It reconciles a canonical file anywhere without checking the marker or guard, registering it or restoring it.
- `Database.read()` opens one read transaction and fails immediately on contention by default. Workers may opt into bounded connection admission. `write(op)` passes the member freeze and uses a `BEGIN IMMEDIATE` transaction with bounded busy retry. `read_async` may repeat the entire callback, so keep it side-effect-free.
- A hot read that can return hundreds of short rows uses `read_rows_at_once`. Stepping through rows releases the GIL once per row, so beside a busy Event Loop and parallel readers such a read took 2-4 times as long. Keep row-by-row reads for message bodies, BLOBs and small results.
- Route blocking work through that database's `run_async`, one hop per database. Do not use `asyncio.to_thread` or private pools unless the owner documents the exception. `read_async` shares those workers. `write_async` and `run_writer_async` use a separate serial writer (`database/connections.md`, metrics in `performance/metric-catalog.md`). Measurements name the function that opened each transaction; a module that only forwards transactions marks itself (`performance/metric-catalog.md` -> Sources).
- Add each core canonical owner both to `Runtime.canonical_databases()` (open handles) and `core/runtime/databases.canonical_database_specs` (offline tools). Extension databases have no offline spec (`extensions/databases.md`).

### Failure policy

Kernel failures derive from `DatabaseError`. Owners may subclass them to add domain context. Preserve the database and failure kind for callers (`errors.py`, RPC mapping in `server/operator-surfaces.md`).

- `DatabaseUnavailableError` covers contention, permissions, disk full and transient I/O. Retry a busy operation lock (`OperationLockBusyError`) later. On `MemberFrozenError` release the owner lock before retrying with waiting enabled. An inaccessible path is not evidence of a missing file.
- `DatabaseCorruptError` covers classified SQLite corruption, failed integrity or foreign-key checks, missing or mismatched identity and untrusted evidence. Only corruption or identity failure of the database itself can justify quarantining it. Malformed incident evidence cannot.
- `DatabaseFormatError` covers an unreadable marker, incompatible formats, maintenance and ordinary migration or `after_open` failures. `DatabaseSchemaMismatchError` covers incompatible live declarations or rejected additions. Neither triggers quarantine or automatic restore.

## Process-wide state

The connection registry keys on the resolved database path. Quarantine, discard and restore refuse a file with a live connection (`database/connections.md`). The member freeze keys on the resolved data directory so independent stores in one process share admission. The separate compound-mutation barrier belongs to a Runtime and is injected into its stores (`database/snapshot-consistency.md` -> Barrier holders).

## Conventions

- Restore identity: a restore keeps `database_id` but brings back older content, so a projection or cursor keys on both `database_id` and `Database.restore_id` and rebuilds when the latter changes (`usage.md`, Statistics and Recall through `ChatSessionManager.history_id`).
- Transaction control: `read` and `write` own their transactions. Never commit in a helper receiving their connection or open a private connection. `connection_setup` runs first on each connection and must not write. `after_open` runs after reconciliation outside a transaction, so a multi-statement repair must start its own `BEGIN IMMEDIATE` and roll back on failure. Keep owner checks here and in `health` (`database/connections.md` -> Transaction control).

## Snapshot consistency

An online snapshot captures held members and the anchor as of the start of the anchor copy. Only data that stays correct ahead of that instant may trail. A compound mutation must appear whole. Ordinary restores select individual databases or the JSON document set as a unit. Only a failed candidate verification start can trigger automatic whole-snapshot rollback (`database/snapshots-and-recovery.md` -> Update rollback).

- `Database.write` and canonical open gate every registered database (offline and disposable handles never), and `write_json_document` every document write; owners wrap removals and moves of snapshot documents outside compound mutations in `document_change` (`json-documents.md` -> Writing).
- Compound mutations enter `compound_mutation()` (worker threads) or `compound_mutation_async()` (Event Loop) before any store lock and outside database transactions, never take the operation lock and stay short; nesting is allowed.
- Freeze admission: a waiting change keeps its thread's locks, so an owner whose lock Event Loop code takes admits before taking it (`database/snapshot-consistency.md` -> Freeze admission).
- Crash equivalence: a multi-step change outside a compound mutation must leave only states that repair themselves or strand no data, since every crash window is capturable.

## Agent-facing text

This domain owns the data-format and data-store marker refusals Agents read through startup failures, `vbot data-store status` and `vbot doctor config`. Before you change, add or delete a sentence of them, read `database/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing the kernel files, snapshots, the marker, manifest or incident format, the operation lock, canonical open and automatic restore, incidents, quarantine, staging, unregister or retire, `remove_retired_document_copies`, `read_retained_snapshot_members`, the update rollback, status or the kernel's log lines -> `database/snapshots-and-recovery.md`
- Adding a compound mutation or a snapshot-member write under an owner lock or on the Event Loop, or changing the barrier, freeze or capture order -> `database/snapshot-consistency.md`
- Changing configuration backups or `purge_config_backup_files` -> `database/config-backups.md`
- Changing owner hooks, the open sequence, connections and their process-wide tracking, the reader pool, retry, closure, transaction control, the journal mode or `backup()` -> `database/connections.md`
- Adding a database, planning a migration or changing schema objects or timestamps -> `database/schema-design.md`
- Registering, writing or moving durable JSON documents -> `json-documents.md`
- Writing or changing a disposable owner or `DisposableDatabase` -> `database/disposable.md`
