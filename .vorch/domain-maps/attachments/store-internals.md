# Attachments: store internals

How the Attachment Store reserves ids, writes and reads blobs, publishes Session copies and refuses redirected paths. Domain contracts: `attachments.md` -> Contracts.

## Store

`store(filename, data)` checks size, sniffs MIME, enforces the allowlist, appends the canonical extension when the display filename lacks one, reserves the id by creating its sidecar exclusively, creates the extension-bearing blob exclusively (`write_new_bytes`: fsync plus POSIX directory fsync, never replacing a file), then publishes the valid sidecar atomically. The sidecar reservation is the id's only uniqueness claim, across every blob extension; allocation never lists the attachment directory. A blob already at the target, left by an interrupted store, keeps its bytes: the store releases its reservation and draws a fresh id. A failed write removes the new blob and reservation. Failure to create the attachment folder also raises `AttachmentError`, retaining the underlying `OSError` as its cause so callers can classify storage failures. The sidecar is the publication point: an in-progress or interrupted reservation is invalid metadata, never a readable attachment, even beside a partial blob (`test_attachments.py`).

## Reads

`get(id)` accepts bounded lowercase alphanumeric/underscore/hyphen basenames (normalizing case) (anything else is `AttachmentNotFoundError`/404, not a validation error), validates the sidecar (a missing, older or newer `format_version` or an invalid field is an `AttachmentError`; unknown fields are ignored), matches the sidecar id to the request and its recorded size to the blob, and derives `file_path` from current data-dir + id + stored type - moving the data directory cannot break resolution. A missing sidecar or blob is `AttachmentNotFoundError`; a size mismatch is `AttachmentError`, as is an unreadable sidecar or a failed blob status check retaining its underlying `OSError` as cause.

## Session copies

`get_for_session(id, generation_id)` (`_session_files.py`): the delivery folder is the receiving Session's immutable generation for restricted Runs and `full-<scope>` for full-access Runs. Sessions in the same Project and Agent scope share that full-access folder through forks; an independent generation gets its own. Each attachment is copied atomically under `artifacts/session-attachments/<folder>/<blob name>` into real directories. Rebuilding structured history recreates missing copies. Restricted Runs receive only the read grant for their own generation. Attachment deletion and orphan collection also remove published copies.

## Redirects and links

Store, read, transcription updates, delete and collection refuse a redirected attachment directory or artifact parent. Reads require regular, non-link sidecars and blobs, so replacing a stored file with a symlink cannot supply foreign bytes to HTTP delivery or Model request content. A configured data-directory alias, including a tilde-expanded home path, remains supported; the managed children must stay canonical beneath its resolved root.
