# Archive startup recovery

Task-gated detail for `archive.md` -> Recovery: what `recover()` finds and does at startup, interrupted archive and restore states, and the provenance limits of restores. Source: `core/archive/_recovery.py`, `_restore_recovery.py` and the shared follow-up in `_restore.py`. Tests: `tests/core/archive/test_archive_recovery.py`, `test_archive_service.py`. Adoption of archived Sessions without an entry: `archive/legacy-adoption.md`.

## Order and failure handling

When `recover()` runs and its idempotent retry rule: `archive.md` -> Recovery. A folder under `archive/` that cannot be read is skipped with a WARNING. A payload, source or folder that cannot be checked counts as such a failure, never as missing, so recovery neither moves nor removes anything on that answer. Order: archived Sessions without membership, then the unsettled entries, then payloads without a row (after settling, because an undone archive may leave one). If the ledger is temporarily unavailable when listing unsettled entries, recovery defers settlement and orphan adoption until the next start. Recovery never moves files that are live again back into a payload: they may hold new data. It logs WARNING or INFO per settled entry.

Orphan adoption skips linked `archive/` and `entries/` roots and inspects only real directories for entries, Agent and Project trees and Private Agent members. A container holding only symbolic links or Windows junctions becomes a non-restorable `files` entry without reading their targets. For each readable Agent, including the owner, adoption records the Default Project and Workspace so `archive.show` can identify a Workspace outside the Agent's directory.

## Actions per state

Agent and Project archives start in `archiving` with live Sessions. Archive commits membership and Session state together as `archived`. Pre-commit rollback abandons the entry only after the payload has been accounted for. Session and owner-group archives commit directly to `archived`.

From `archived`, restore claims `restoring` with Sessions still archived. Successful commit makes them live in `restored`, then follow-up removes the entry. A complete rollback returns it to `archived`. Alternatively, a purge claims `purging` and removes the entry after deletion. Once claimed for purge, it cannot be restored (`core/sessions/_store_archive_purge.py`, `_store_archive_restore.py`).

Orphans are adopted without Session members. A real `agent/` child identifies an Agent payload, otherwise a real `project/` child identifies a Project. Other nonempty directories become `files` entries.

An orphan with an unreadable or out-of-range modification time stays on disk for a later attempt. Adoption continues with the remaining directories.

| Found | Action |
|---|---|
| archived Sessions without membership (an older vBot after a downgrade) | adopted as `session`/`owner_group` entries, WARNING |
| `archive/entries/arc_*` without a row | real directories are adopted as a `recovered` entry; an empty one is removed; symbolic links and Windows junctions are left alone; WARNING |
| `archiving` | a payload tree moves back to `source_path` when it is free; beside a source it is removed only if every payload entry also exists there unchanged (regular files compared byte for byte, no links followed). Matching configuration alone is insufficient after snapshot restore. Missing, different, unreadable or linked entries keep the payload, adopted as a `recovered` entry; recorded unroots are undone, the row is deleted |
| `archived` with `cleanup_pending` | Session Secret cleanup runs again if recorded, then Agent cleanup or Project/Session current-pointer repair. A live Session at the same address keeps its pointer, and an invalid or unreadable Agent document keeps cleanup pending |
| `restoring`, payload present or target gone | a moved legacy Workspace placed inside the archive returns to the payload (one already back in its own folder stays there), then `archived` again; with neither payload nor target its restore check names `payload_missing`, and it stays purgeable |
| `restoring`, files live at the target | the Agent or Project store verifies the persisted creation timestamp against the restore plan before replaying the configuration rewrite, accepting the archived or target id; once valid, the restore commits and finishes. Missing or different identity evidence leaves the files and Sessions unchanged. Otherwise the files stay live, the entry stays `restoring` with `restore_plan.live_path` and `problem`, its restore check shows both, and a later start settles it again |
| `restoring`, payload or target cannot be checked | state, member Sessions and `restore_plan` stay unchanged; purge remains blocked, and a later start retries the restore |
| `restored` | roster, grant and Default Project follow-up applies only to live targets matching the restore plan's creation timestamps, including each Private Agent. Missing, replaced or unidentified targets receive no changes. Before making Sessions live, the restore plan records the expected roster revision and affected Agent configuration fingerprints. Recovery preserves later operator changes even if the first follow-up operation failed. A historical committed restore with no revision evidence remains pending when its original targets are live. Completed follow-up is checkpointed before the entry is removed |
| `purging` | left; the retention sweep continues it after start, a manual purge at once (each first finishes any cleanup still pending) |

## Interrupted restores

For an Agent restored under a different id, the association follow-up calls `SkillPolicyService.restore_shares` with the original id, target id and restore plan's `source_created_at`. Only the matching confirmed endpoints move. Replay checks that the target still has that identity. Repeating the move is a no-op (`skills/policy.md`).

An Agent group's restore plan records every private member's id, creation timestamp, Workspace and default Project. With no tree live, recovery rolls back. Once any tree is live, recovery checks every member's id and persisted creation timestamp against the plan at its sole payload or live location before moving or rewriting any tree. Missing, duplicate, unavailable or unproven trees leave the entry pending and name the affected member. Recovery moves verified payloads forward, rewrites every configuration and commits all Sessions together. Live files never move back. Orphan payload adoption records each real directory under `private/` as a `private_agent` tree, including its payload facts, without following links.

Agent and Project restore plans persist `source_created_at` before any file move. Recovery requires a valid timestamp matching the destination's raw persisted `created_at` under the owning store's lock; a reused id cannot attach archived Sessions to a replacement or overwrite its configuration. A plan without that proof, or a document with no persisted timestamp, stays `restoring` for inspection rather than treating synthesized defaults as identity. Ordinary restores remain available for unstamped payloads.

A Project Anchor that moved live before its older configuration was rewritten takes the same conversion path as an ordinary restore. The identity check still uses the persisted creation timestamp.

Agent restore plans also persist the selected `workspace` and `root_project_id`. If the tree is already live, recovery replays that configuration through `AgentStore.complete_restore_files` before the Session commit, using the normal restore rewrite without repairing an archived current-Session pointer. This includes the default Workspace chosen when a moved legacy Workspace's original folder is occupied (`test_archive_recovery.py`).

A restore that fails and cannot return its moved legacy Workspace to the payload stays `restoring` with its Workspace destination recorded. If the Workspace already returned to its original path and the Agent remains archived, recovery releases the Workspace tree and its user-folder marker in the same transaction that reopens the entry. A later restore treats it as an external Workspace.

## Session Secret cleanup

Deleting a Session, Agent or Project commits `session_secrets_pending: true` with the exact archived membership. The ledger reserves those members' addresses against new or moved Sessions, restore and Identity Agent rename until the Secret Store removes the local Session Secrets and grant paths through those members. A Secret write that would bind to a reserved address is refused. An unrecorded live namesake blocks cleanup and is left untouched.

Restore retries cleanup before moving any payload and purge retries it before claiming the entry. The read-only restore check shows the pending cleanup as a warning when it can be retried and as a blocker if a live namesake makes ownership ambiguous. A failed retry reports `session_secrets_pending` and keeps the membership.

The Secret Store revokes the bindings and records the archive id plus a digest of the exact member generations in one write. Only then does Archive release the reservation. Data snapshots retain the current Secret Store. A pending-entry replay withdraws bindings only for the recorded member generations. Later bindings to an address's replacement generation stay intact. Legacy address-only bindings remain available to the operator and carry no Runtime authority (`secrets/agent-secrets.md` -> Records).

## Provenance limits

- Project archives record each unrooted Agent's immutable creation timestamp (`agent_created_at`) beside its id. Restoration and interrupted-archive compensation re-root only that incarnation. For records without the stamp, an Agent created after the Project archive is excluded; an unreadable timestamp cannot establish identity. A reused id therefore keeps its own default Project and Workspace (`test_archive_service.py`).
- Project archives also record the anchor's persisted creation timestamp before unrooting begins, or the Anchor document's file identity and content hash when the timestamp is missing or invalid. Interrupted-archive compensation checks the live Project against it. For older archives without this stamp, recovery records the file identity and content hash of the original Anchor document before moving it or dropping a proven partial copy. It retains this proof across retries even when the Anchor itself has no timestamp. Filesystem access errors leave the operation pending. An unavailable prior Workspace keeps a committed restore's follow-up pending for retry.
- Working Project associations cannot be reconstructed safely for already-existing archives: old Sessions can later enter a replacement Project, and forks inherit history timestamps. A restore under another id therefore leaves those unproven Identity Session associations unchanged and reports `working_project_association_unproven` in both the check and outcome, asking for an explicit move or fork into the restored Project. A same-id restore keeps its usual semantics.
- Legacy Parent links are backfilled only when exactly one Session generation has that address; ambiguous links stay unchanged and a restore-as warns `subagent_parent_unproven` with their count (they can still name a replacement; start fresh delegations instead of resuming them as restored children).
- Legacy delegation grants without a valid holder stamp are not re-added, and replaced holders keep their own policy; checks and outcomes warn `grant_holder_unproven` or `grant_holder_replaced`, asking for an explicit policy review (`grant_target_missing` still names missing holders).
- These are additive Generation 1 provenance fields, not a payload-format conversion. The Session migration fences older versions because their writes invalidate ownership provenance (`sessions/ownership.md` -> Compatibility). Returning to an older version requires the pre-update data snapshot, not a direct downgrade of the migrated store.
