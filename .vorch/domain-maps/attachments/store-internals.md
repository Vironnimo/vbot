# Attachments: store internals

How the Attachment Store reserves ids, writes and reads blobs, publishes Session copies and refuses redirected paths. Domain contracts: `attachments.md` -> Contracts.

## Store

`store(filename, data)` reserves a new `att_` id by creating its sidecar exclusively, creates the extension-bearing blob exclusively (`write_new_bytes`: fsync plus POSIX directory fsync, never replacing a file), then publishes the valid sidecar atomically. The sidecar reservation is the id's only uniqueness claim, across every blob extension; allocation never lists the attachment directory. A blob already at the target, left by an interrupted store, keeps its bytes: the store releases its reservation and draws a fresh id. A failed write removes the new blob and reservation. Failure to create the attachment folder also raises `AttachmentError`, retaining the underlying `OSError` as its cause so callers can classify storage failures. The sidecar is the publication point: an in-progress or interrupted reservation is invalid metadata, never a readable attachment, even beside a partial blob (`test_attachments.py`).

`store_async` gives each new blob independent write capacity. `get_async`
and `get_for_download` share a worker only for the same attachment directory
and id. A blocked attachment must not stall unrelated operations.

New display names and transcriptions replace lone surrogates with U+FFFD
before persistence.

## Reads

`doctor config` and the Attachment Store both require the sidecar's id to match its filename after case normalization. `validate_attachment_metadata_file` reads only the metadata for diagnostics. `ATTACHMENT_METADATA_SHAPE` in `core/attachments/attachments.py` defines the durable fields (`format_version` 1).

`get(id)` accepts bounded lowercase alphanumeric/underscore/hyphen basenames (normalizing case) (anything else is `AttachmentNotFoundError`/404, not a validation error), validates the sidecar (a missing, older or newer `format_version` or an invalid field is an `AttachmentError`; unknown fields are ignored), matches the sidecar id to the request and its recorded size to the blob, and derives `file_path` from current data-dir + id + stored type - moving the data directory cannot break resolution. A missing sidecar or blob is `AttachmentNotFoundError`; a size mismatch is `AttachmentError`, as is an unreadable sidecar or a failed blob status check retaining its underlying `OSError` as cause.

## Transcription

A missing or null `transcription` means no cached speech-to-text result.
Chat reuses a cached transcription when the attachment arrives again.
The Session shows the transcription carried on the User message's audio
block (`chat/request-building.md` -> Content Blocks, mentions, and media).

`set_transcription` requires nonblank text. It loads the validated record
before rewriting its sidecar through `write_json_document`. Preserve unknown
fields and never rewrite a sidecar that failed to load.

## Session copies

`get_for_session(id, generation_id)` (`_session_files.py`): the delivery folder is the receiving Session's immutable generation for restricted Runs and `full-<scope>` for full-access Runs. Sessions in the same Project and Agent scope share that full-access folder through forks; an independent generation gets its own. Each attachment is copied atomically under `artifacts/session-attachments/<folder>/<blob name>` into real directories. Rebuilding structured history repairs missing or changed copies, including same-size changes to either file. A bounded process cache remembers the byte comparison by both file paths and revisions. On Windows the comparison uses the change time from each open file handle so restoring a modification time cannot hide edits. Restricted Runs receive only the read grant for their own generation. Attachment deletion and orphan collection also remove published copies.

## Prepared images

Chat uses `AttachmentStore.prepared_images` (`_prepared_images.py`) on its image workers after Session delivery and reading the canonical blob. On a resolver memory miss, the disposable binary entry in `artifacts/prepared-images/` is owned by its publishing attachment id and keyed by the original SHA-256, source MIME, target formats and limits, exact-pixel policy, codec versions and a preparation revision. A second Attachment with verified identical content and policy can reuse the same entry after restart. Bump `_REVISION` for changes to validation, encoding or the binary layout that the key would otherwise miss. A checksum binds that key to the prepared bytes, dimensions, format and conversion flags. An unchanged image stores just the successful validation result. Session paths, screenshot identities, rendered notes and Base64 stay out of these files.

Missing, corrupt or inaccessible entries fall back to normal preparation. Only successful results are published atomically. Writes clean up abandoned staging files and evict oldest entries first to keep at most 512 entries and 256 MiB, skipping individual converted copies over 20 MiB. Explicit deletion and orphan collection discard that attachment's variants best effort. A cache entry cannot retain, replace or grant access to an attachment. Coverage: `tests/core/chat/test_block_resolver.py`.

## Redirects and links

Store, read, transcription updates, delete and collection refuse a redirected attachment directory or artifact parent. Reads require regular, non-link sidecars and blobs, so replacing a stored file with a symlink cannot supply foreign bytes to HTTP delivery or Model request content. A configured data-directory alias, including a tilde-expanded home path, remains supported; the managed children must stay canonical beneath its resolved root.
