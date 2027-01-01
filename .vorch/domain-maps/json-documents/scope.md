# JSON document scope

Use `../json-documents.md` for the registration and write contract. `snapshot_document_paths` enumerates snapshot members and `is_snapshot_document_path` checks a path against that set.

## Capture and restore exceptions

For each new kind, consider what replacing or deleting its live copy would do. The following kinds stay in `DURABLE_DOCUMENTS` but out of data snapshots and configuration backups (`DOCUMENTS_OUTSIDE_SNAPSHOTS`):

- Attachment and speech blob sidecars. A snapshot holds no blobs. Restoring its document set would remove newer sidecars while leaving the corresponding blobs.
- Device records and the recorded server access configuration. Restoring an old copy could revive revoked Devices or a weaker Access Mode (`access.md`).
- Computer registrations (`access/computers.json`). Restoring old actor or key ownership could let another installation reclaim an execution target (`computers.md`).
- First setup (`setup.json`). A restore must not reopen a completed or skipped guide (`settings/setup.md`).

The Secret Store is copied but protected from whole-set restores (`DOCUMENTS_KEPT_BY_RESTORES`). Only a named configuration restore can replace it from a configuration backup (`secrets.md` -> Data Model).

`SNAPSHOT_DOCUMENTS` also includes `automation/inputs.json` and `bootstrap/jobs.json` for earlier snapshots and pre-conversion captures. These sources are not live owner registrations (`core/automation/conversion.py`). See `database/snapshots-and-recovery.md` -> JSON document set restore and `database/config-backups.md` -> Coverage.

## Other lifecycles

The following files stay outside the shared document registry:

- SQLite databases and the kernel's own marker, maintenance guard, snapshot and configuration backup manifests and ordering records, health records, retention claims and incidents use `database.md`. Canonical databases are separate snapshot members.
- The refreshed Model DB catalog under `artifacts/models/` has its own `manifest.json` and bundled fallback (`models.md`). Skill installation receipts and `verified.json` markers for local speech and embedding environments and Models belong to the installers.
- Archive payloads under `archive/` are outside data snapshots (`archive.md` -> Payload layout and data snapshots). Skills owns archived packages in `skill-archive/` and JSON Lines history next to each writable home (`skill-history.jsonl`). Memory owns `memory-history.jsonl` (for example `agents/<id>/memory-history.jsonl`).
- Skill restore and revert intents (`skill-restore.json`, `skill-revert.json` and `skill-revert-progress.json`) travel with the Skill archive. Unreadable intents block dependent writes (`skills/history.md`). A pending `memory-revert.json` beside an Agent's or Project's Memory history follows its owner's archive. Its file witnesses fence recovery after a Memory file replacement (`memory/history.md`). Neither kind of operation record enters configuration backups or data snapshots.
- Debug and Performance diagnostics belong under `artifacts/debug/` and `artifacts/performance/`.
- Transient Cron once-fire claims must fail safe when unreadable (`automation/cron.md`). Cron watch baselines (`automation/cron-watch.md`) and learned Provider wire facts (`artifacts/wire-observations.json`, `providers/wire-profiles.md`) are disposable and can be recorded anew. Hold unreadable requests waiting for a Cron webhook job's next Run without replacement (`cron/webhook-events/`, `automation/cron-webhooks.md`).
