# Attachments: orphan collection

When and how unreferenced blobs, expired uploads and their Session copies are deleted. Summary and the 10-day user decision: `attachments.md` -> Constraints & Gotchas.

## Collection pass

`collect_session_orphans(sessions)` reclaims previously Session-referenced blobs whose owners are gone and unused uploads at least 10 days old (user decision, 2026-10-25), measured from the validated sidecar's `stored_at` timestamp. Runtime calls it before startup admission and after a completely successful asynchronous shutdown drain, before Sessions close. It never overlaps Runs, pending admission or producer writes, and synchronous stop and failed drains skip it. Collection skips sidecars with a current canonical reference before checking upload ages. Sessions filter both known orphan ids and the Attachment Store's expired-upload candidates against canonical ownership and every retained data snapshot's references, even when an id has no prior-ownership ledger entry; archived Sessions, superseded own audit, fork lineage/materialized copies, structured user/Tool media, Tool display paths, inline attachment handles and accepted queued/started Accessor inputs all retain blobs. Collection deletes only a validated sidecar's regular blob/sidecar pair, refuses redirected directories or links, retries partial removal, and leaves every candidate unchanged if the snapshot inventory cannot be read. `tests/core/attachments/test_attachment_collection.py`, `tests/core/runtime/test_runtime_attachment_collection.py`.

An Assistant's saved output counts as a structured attachment through `output_files[].attachment_id`. The source path is independent of collection. A copy published before a failed Session append follows the unused-upload lifetime.

## Upload lifetime

An unsent draft does not retain an upload beyond its 10-day lifetime; opening or downloading it does not renew `stored_at`. Physical removal occurs at the next quiescent lifecycle pass after expiry (startup or a clean asynchronous shutdown), so a continuously running server can retain expired uploads until that boundary. Invalid/unreadable metadata or a timestamp without an explicit timezone gives no authority to expire a file. Collection does not change temporary-file retention, user Workspace files or the archive retention period.

## Deferral and partial failures

A pending raw update checkpoint defers the whole collection pass. The checkpoint may hold an attachment's only reference until the verified snapshot is published. Collection resumes at the next quiescent pass.

A blob whose size disagrees with its sidecar defers collection of the pair and its Session copies. Delivery also verifies the byte count before publishing a new copy. Explicit deletion and collection remove only the validated sidecar's regular blob and Session copies with its exact basename. An unreadable copy defers its own attachment. If a generation cannot be listed, collection reclaims verified unreferenced blobs and accessible copies and keeps the sidecars and ledger entries for the next pass. Pending Takeover task text protects its attachment handles before the task reaches the Accessor input index, including in retained snapshots.
