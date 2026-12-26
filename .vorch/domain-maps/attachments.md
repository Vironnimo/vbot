# Attachments

`core/attachments/` stores original files, publishes Session copies and
prepares images for delivery. Chat and Channels choose message content.
Adapters own wire serialization.

## Overview

`AttachmentStore` owns blobs under `<data_dir>/artifacts/attachments/`,
server-side type detection, metadata validation and upload size limits.
Chat decides media routing and fallback, including Tool-produced media.
Text attachments persist as a single `FileBlock`. File mentions instead
use snapshots independent of the Attachment Store.

## Data Model

The opaque attachment id names a blob (`<id><canonical-extension>`)
and its JSON sidecar (`<id>.json`). The sniffed type determines the blob
extension independently of the display name. `AttachmentRecord.file_path`
is derived on load from the current data directory and can name the
original or a Session copy. Moving the data directory preserves resolution.

Sidecars are durable Generation 1 documents (`attachment_metadata`,
`json-documents/scope.md`), validated by `doctor config`. Data snapshots include
neither blobs nor sidecars. Retained snapshots' Session references still
protect their blobs during collection.

## Contracts

- Set a positive `max_size_bytes`. Transports can reject large bodies before
  materializing them and call `ensure_within_limit` before download. An
  unknown size (`None`) skips this check. The store checks actual bytes
  regardless and raises `AttachmentTooLargeError` on overflow.
- `store` accepts any file type for Channel and HTTP uploads and adds
  the canonical extension to a suffixless display name. Only the
  Extension host sets `require_known_type=True` for Result attachments.
  Under that policy opaque binaries raise `AttachmentTypeNotAllowedError`.
- `store_output` saves an Assistant's copy under a fresh id with the same
  size check. It preserves a valid display basename even without a suffix.
  Sessions retain the id with the Assistant entry.
- A valid sidecar publishes the blob. An interrupted write cannot publish
  partial bytes. `get` raises `AttachmentNotFoundError` for malformed ids or
  missing metadata or blobs. Invalid metadata and blob size mismatches
  raise `AttachmentError`. HTTP delivery maps both cases to 404.
- Use `store_async` and `get_async` from the Event Loop. For HTTP delivery
  `get_for_download` also returns the verified file status.
- `get_for_session` publishes a Run-readable copy under
  `artifacts/session-attachments/<folder>/` for Chat paths. Restricted
  Runs get read access only to their own Session generation's folder.
  The Channel SDK, HTTP delivery and transcription use the canonical blob.
- Refuse redirected managed directories and read only regular, non-link
  sidecars and blobs. A link must never supply foreign bytes to HTTP
  delivery or Model requests.
- `sniff_media_type(data, filename)` classifies supplied bytes without I/O.
  Use content checks, including bounded signature and container inspection
  and UTF-8 validation, never client MIME or libmagic. Only legacy Office
  uses the filename extension to distinguish Word, Excel and PowerPoint
  after OLE magic matches. Unknown binaries use `application/octet-stream`
  and `.bin`.

## Image conversion

`core/attachments/images.py::ImageConverter` prepares an image for an
`ImageTarget` with accepted MIME types and destination limits. Chat
supplies the Adapter's policy. Validate and decode new inputs even in
accepted formats. Keep originals untouched. Reusing a prepared image
across restarts requires rereading the authorized original.

## Constraints & Gotchas

- Suffixless blobs from the layout before typed blobs are invalid.
  There is no converter for them.
- `GET /api/attachments/{id}` serves an original or bounded browser preview.
  Both revalidate through the access guard and canonical store.
- `collect_session_orphans` reclaims previously referenced blobs after
  their last owner disappears and unused uploads after at least 10 days
  (user decision, 2026-10-25). It runs only at startup or clean async
  shutdown. Store every id that must survive in a reference Sessions
  counts. Sessions also tracks previously referenced ids for collection.

## Agent-facing text

This domain owns the decoder availability error and image-conversion note `PreparedImage.note` (`core/attachments/images.py`). Before you change, add or delete a sentence of it, read `attachments/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing MIME sniffing, signatures, the binary fallback, canonical extensions or OOXML detection -> `attachments/sniffing.md`
- Changing publication, worker isolation, metadata validation, transcription caching, Session copies, prepared images or link refusals -> `attachments/store-internals.md`
- Changing orphan collection (`collect_session_orphans`, `_collection.py`), the upload lifetime or what retains a blob -> `attachments/collection.md`
- Changing `ImageConverter` or browser attachment delivery, including previews and download caching -> `attachments/image-conversion.md`
- Changing Chat content blocks, text rendering, transcription, Tool media or modality fallback -> `chat/request-building.md`
- Changing how attachment notices reach the Model -> `model-communication.md`
