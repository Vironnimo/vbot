# Archive

Archive, restore, permanent deletion (purge), retention and startup recovery for Identity Agents, Projects and Sessions.

## Overview

`core/archive/` (`ArchiveService`, available as `runtime.archive`) owns policy, payload layout, operation guards, recovery and logging. Runtime supplies the collaborating services in `core/runtime/_bootstrap_services.py::_archive_services`.

- Sessions owns the ledger (`ChatSessionManager.archive_ledger`) and commits membership with Session state. Agent and Project stores move and validate their own files (`sessions/ownership.md`, `agent.md`, `projects.md`).
- `agent.delete`, `project.rm` and `session.delete` archive first, even for a permanent delete. The RPC layer handles the last Chat Agent check, landing after deletion, error mapping and publication (`archive/rpcs.md`).
- Extension groups have a separate lifecycle. An owner's `archive_group` and cleanup after Extension removal use `ChatSessionManager.archive_temporary_group`. An explicit `delete_group` can remove the Sessions outright (`sessions/owned-execution.md` -> Authority).

## Terms

Archive Entry and Run Admission Guard are shared terms in `.vorch/GLOSSARY.md`.

### Payload
The files held by one Archive Entry (Payload layout and data snapshots).

### Purge
Permanent deletion of the entry and its remaining contents (`archive/purge-and-retention.md`). The Agent, Project and Session delete RPCs archive the live resource first.

### Retention period
How long an entry can rest before becoming eligible for automatic purge (Retention). The period may be unlimited.

## Data Model

`SessionArchiveLedger` (`core/sessions/archive_ledger.py`) records entries in `sessions.db`. Every archived Session generation belongs to exactly one entry, even when the same address is archived again. Use the public `entry_id` across Accessors. New ids use the `arc_` prefix (PROJECT.md -> Conventions -> Object IDs). The integer `entry_key` stays internal.

Each kind determines the unit of restore or purge.

- `agent` includes the Agent's directory and live global Sessions. Verified Private Agents join the same entry, guards and restore. Changing the owner's id on restore leaves the members' own ids and Session addresses intact.
- `project` includes the Project Anchor and its live Project-scoped Sessions. The repository is untouched. Identity Sessions using that Working Project stay live (`sessions/ownership.md`).
- `session` includes one Session with its live review forks (`sessions.md` -> Review fork). A legacy batch can contain several Sessions of one scope (`archive/legacy-adoption.md`).
- `owner_group` holds one Extension group's Sessions. Only the owner can resume the work. Like `files` entries for legacy or unrecognized payloads, these entries are listed and purgeable but cannot be restored.

Kinds and states are open vocabularies. Ledger transitions compare and set the expected state in one transaction. A mismatch can raise `ArchiveEntryBusyError`. Preserve unknown entry facts when merging updates (`archive/operations.md` -> Entry facts).

## Payload layout and data snapshots

Each new payload has its own `archive/entries/<entry_id>/` directory. Use recorded paths, including for legacy entries. Never overwrite another entry's files. An external Workspace stays in place across archive and purge and reattaches on restore (`archive/operations.md` -> Workspace handling).

The ledger is in data snapshots. The `archive/` directory is outside both snapshots and the JSON Document Contract (`json-documents.md`). After a snapshot restore a missing payload blocks restore of that entry (`payload_missing`) but purge can still delete its Sessions. Startup recovery can adopt an orphan payload without Sessions (`archive/recovery.md`).

## Interfaces

- `archive_agent`, `archive_project` and `archive_session` return an outcome naming the entry. A Channel targeting the Agent or a live Automation targeting the subject blocks archive with `ArchiveSubjectInUseError`. Active or queued Runs, including a guarded review fork's Run, block it with `RunAdmissionBlockedError`.
- A permanent delete releases the reference lock before purging exactly the entry it created. A failed purge leaves the delete successful. Check the separate purge result (`archive/purge-and-retention.md` -> Permanent delete).
- `list` pages newest first using inexpensive restore eligibility checks. `show` adds members, payload state and the full read-only `restore_check`. Only an id or address conflict reported by `ArchiveRestoreConflictError` calls for another target id. A busy entry and other blockers require different actions (`archive/operations.md` -> Restore checks and outcomes).
- `purge` validates explicit targets before deleting anything. Bulk purges protect possible user folders. `preview_purge` binds a confirmation to exact entries and `purge_confirmed` revalidates them before deletion (`archive/purge-and-retention.md`).
- `add_changed_callback` subscribes to ledger changes, including Session or group changes outside the service. The server bridges them to `resource_changed(kind="archive")` (`server/_app_lifecycle.py`).

## Conventions

- Callers hold the non-reentrant Agent reference lock (`AutomationReferences.lock`) across each archive or restore so references cannot change between check and mutation. The service takes the Run Admission Guards (`runs.md`). Purge relies on the entry state and needs no reference lock (`archive/operations.md` -> Locking helpers).
- Guard review forks with their source even if it moved. Reviews keep their original owner on restore. A missing member scope blocks the whole restore (`archive/operations.md` -> Review members).
- Hold the snapshot barrier across Agent and Project archive and restore, and across Session archive and current-pointer repair. Pending Session Secret cleanup also takes it before a purge claim. Keep resumable purge and large tree removal outside the barrier. Each Session delete is its own transaction (`database/snapshot-consistency.md`).
- Use the Session database's worker pool for blocking Session operations. Purges serialize on the single-worker `archive` pool. Record one INFO owner line per entry created, restored or purged, with ids, never names or titles.

## Retention

Changes to `archive.retention_days` apply to existing entries immediately. An unreadable period must never fall back to the default. Both listing and detail report `retention_unknown` and no new retention purge starts. Resuming unfinished purges and expiring idle Ephemeral Sessions are independent of the period. Protected user folders and recovered entries never expire through retention (`archive/purge-and-retention.md`).

## Recovery

Runtime calls blocking `recover()` after pending Agent renames and before Channels, Cron and Runs start. Update verification defers recovery. Failures are logged and retried idempotently on the next start without blocking startup. Never move live files back into a payload during recovery. A partly live Agent group must finish forward or remain pending (`archive/recovery.md`).

## Constraints & Gotchas

- Purge only recorded trees within `archive/` without following links. Outside legacy migration, recovery may claim unrecorded payloads only under `archive/entries/arc_*`. Leave unrelated folders alone.
- An inaccessible payload stays visible as `payload_unavailable` and blocks restore until access returns. A failed restore whose payload cannot be checked remains pending for recovery.
- Restore validates an archived `agent.json` or `project.json` through its owner before moving it back into a contract location.

## References

Read these only when your task matches - not by default.

- Archive or restore order, locks, Scratch Area and transport cleanup, Permission Profile references, payload paths, entry facts, blockers, Workspaces, review members, list or detail reads -> `archive/operations.md`
- Purge, user-folder protection, confirmation, permanent delete, due computation, retention setting, sweep or Ephemeral Session expiry -> `archive/purge-and-retention.md`
- Startup recovery, orphan payloads, state transitions, Session Secret cleanup or restore provenance warnings -> `archive/recovery.md`
- Migration `sessions.0001_archive_entries`, startup adoption of archived Sessions, backfill or legacy layouts -> `archive/legacy-adoption.md`
- Archive RPCs, error mapping, delete outcomes or Accessor behavior -> `archive/rpcs.md`
