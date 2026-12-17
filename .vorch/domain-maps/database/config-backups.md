# Configuration backups

The format, API, capture, retention and restore of configuration backups (`core/database/config_backups.py`; restore and its reservation in `core/database/_config_restore.py`); the Term is `../database.md` -> Configuration backup, and Coverage below is what they cover.

## Coverage

The JSON document set (`secrets.json` included) plus `CONFIGURATION_FILE_PATTERNS`: `SOUL.md`/`USER.md`/`MEMORY.md` of Workspaces in their default location `agents/<id>/workspace/`, shared Project Memory at `projects/<id>/MEMORY.md`, and the global and per-Agent prompt overrides under `prompts/`. Workspaces at a custom path, other Workspace files, Agent and Project Memory history JSONL files, and Skills (own history) are outside it.

## Format

`<data-dir>/config-backups/` (`manifest_version` 1): `objects/<sha[:2]>/<sha256>` holds each distinct file content once (mode 0o600), and `backups/<YYYYmmddTHHMMSSZ-hex8>.json` names every file with `{file_size, sha256, mode}` plus `damaged: true` for a JSON document that did not parse as a JSON object. A manifest is written once, unknown fields are ignored, a path outside the current file set (a newer vBot's file) is neither shown nor restored but its object stays referenced (`ConfigBackup.other_objects`), and an unreadable manifest is skipped with one WARNING and stops object garbage collection. `reservations/<token>.json` (`{backup_id, expires_at}`, one per holder) keeps a backup from retention while a restore is prepared (Capture, retention and restore).

If the clock stalls or moves back, the new manifest carries an optional `ordered_at` one microsecond beyond the last ordering time. Listing, deduplication and retention use this capture order, with `created_at` as the default. The reported capture time and calendar buckets always use the actual `created_at`.

## Interfaces

- `capture_config_backup(data_dir, *, reason, barrier=None, now=None) -> ConfigBackup | None` (`None` when the files equal the newest backup; raises `OperationLockBusyError` when the operation lock stays busy for `CONFIG_BACKUP_LOCK_SECONDS`, 5 s: expected contention the Runtime's schedule retries quietly).
- `list_config_backups` (newest first), `read_config_backup`, `describe_config_backup` (per file `same`/`differs`/`missing` against the current file, `damaged`, `created_after`), `config_backup_summary`.
- `restore_config_backup(data_dir, backup_id, *, paths=None, check_only=False) -> ConfigRestore(backup_id, restored, unchanged, skipped, created_after, before_restore, interrupted, replaced)`.
- `reserve_config_backup(data_dir, backup_id) -> ConfigBackupReservation` (`release()`, or use it as a context manager): taken under the operation lock after reading the manifest like a restore does (`ValueError` without one, `DatabaseCorruptError` for an unreadable one, `DatabaseFormatError` when that backup's restore is unfinished), also during maintenance so an interrupted restore can be repeated; it expires after `CONFIG_BACKUP_RESERVATION_TIME` (1 h) when its holder dies.
- `configuration_fingerprint` uses paths, file identities, sizes, modification times and modes. It detects permission changes and replacements that preserve the earlier size and modification time.
- `purge_config_backup_files(data_dir, patterns) -> ConfigBackupPurge(removed_entries, rewritten_backups, complete)` removes retired files (such as the plaintext `.env` and `oauth/*.json`) from validated manifests and deletes unreferenced objects. A broader pattern cannot remove paths in the current configuration set. This is the one rewrite of an existing manifest, and it preserves unknown fields. `complete` is false while a manifest is unreadable, malformed or uses an unsupported version, and the Secret Store retries at a later start (`secrets.md`).
- The Runtime's schedule is `core/runtime/_config_backups.ConfigBackupSchedule` (`runtime.md`); the CLI is `vbot data-store config-backup list|show|restore` (`cli/data-store.md`); `data_store_status` reports `config_backups` (`snapshots-and-recovery.md` -> Status).

## Capture, retention and restore

A capture refuses during maintenance, takes the operation lock (so it never overlaps a data snapshot or restore) and reads the files through `capture_members` with no database, so with the Runtime's barrier its JSON documents agree like a snapshot's (`snapshot-consistency.md`); it stores objects before the manifest, replaces an existing object whose content no longer matches its hash (also when nothing changed), and writes a manifest only when the files differ from the newest backup. An unchanged retry still finishes retention if the previous capture was interrupted after publishing its manifest. Retention after each capture keeps the newest `CONFIG_BACKUP_KEEP_LATEST` (10) plus the newest backup of every hour for 48 hours, every day for 30 days and every ISO week for 52 weeks, so a burst of bad states cannot push good ones out, and keeps every backup an unexpired reservation names; it then removes objects no manifest references, without following links or junctions at the backup root, object root or bucket. Retention removes expired reservations, ignores a malformed one (one WARNING) and removes no backup while a reservation cannot be read, since it may name any backup. A restore prepared while the server runs needs the reservation: the server backs up once more when it stops, and that backup's retention could otherwise remove the checked backup before the restore runs. A damaged JSON document is backed up and marked, never restored.

A restore is offline (the CLI stops and restarts the server) and holds the operation lock from planning through guard removal. A simultaneous restore cannot resume a live guard. Captures recheck maintenance after acquiring the lock. The restore verifies every needed object first (`DatabaseCorruptError` for a missing or altered copy), backs up the current state and holds the maintenance guard (`config restore <backup-id>`) while writing each selected file atomically. Retention protects the selected backup.

An interruption keeps the guard. Repeating the restore (`ConfigRestore.interrupted`) takes no new backup. It reports the original backup id recorded in the guard's optional `before_restore` field, falling back to the newest backup when absent, and ends the guard even if every file already matches.

Restoring every file of another backup (no `paths`, `ConfigRestore.replaced`) backs up the partial state before replacing the guard atomically (`maintenance_locked(replaces=...)`). Retention protects both the previous selection and its recorded undo point in case that handover fails. A successful replacement clears the guard even if every file already matches. This also allows recovery if the original selection was lost or became unreadable, in which case retrying it raises `DatabaseFormatError` naming that option. All other restores are refused during maintenance.

It never removes a file: files created after the backup stay, and a file whose folder no longer exists (a deleted or renamed Agent, Project or Channel), that is damaged, or that is a link or lies below a linked folder (symbolic link or junction) is refused when named and skipped by a full restore; a full restore (no `paths`) also skips a differing `secrets.json` (`DOCUMENTS_KEPT_BY_RESTORES`), which is restored only when named; the link rule mirrors capture, which reads only regular files reached through real directories, so a restore never writes where its before-restore backup could not look (`tests/core/database/test_config_backups.py`).

A named destination occupied by a directory or another non-regular entry refuses the restore during planning. A full restore reports that destination as skipped. An explicit restore of `secrets.json` applies the Secret Store's owner-only permissions to its staging file before writing.

The guard records the normalized selected file set and whether the request restored all files or named files. A retry of the same backup requires that same selection, in both check-only planning and mutation; a smaller selection cannot clear an unfinished restore. A guard without that scope evidence cannot resume, but a full restore of another backup can still replace it as above.

File comparison includes POSIX permission bits or the Windows read-only attribute. A restore can replace a read-only file and reapplies the saved permissions. An explicitly restored Secret Store keeps its owner-only protection. On a case-insensitive volume, restore planning checks the on-disk spelling of each path component, including fixed names such as `cron/jobs.json`. A spelling change skips the file on a full restore and refuses a named restore.

JSON decoder limits are handled like malformed JSON: configuration bytes are preserved and marked damaged, unreadable manifests block object collection and make purging incomplete, and malformed reservations are ignored.

## Logging

A configuration backup logs one INFO line (backup, files, changed, reason) and a WARNING naming damaged documents; a configuration restore one INFO line with the before-restore backup; a reservation that cannot be read or is malformed logs one WARNING per condition, and one that cannot be released a WARNING with its expiry (`vbot.database`, policy in `logging.md`).
