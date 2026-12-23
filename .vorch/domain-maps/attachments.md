# Attachments

Blob-backed original-file storage, attachment-specific message shaping, and shared image format conversion. Owns persisted blobs under the data directory plus the metadata resolving them into chat content.

## Overview

`core/attachments/` is storage-focused: blobs under `<data_dir>/artifacts/attachments/`, one JSON sidecar per attachment, server-side MIME sniffing/validation, configured size limits. It knows nothing about Provider identities or wire serialization; Chat and channels decide how records become `TextBlock`/`MediaBlock`/`FileBlock`.

## Data Model

- `AttachmentRecord`: `id` (opaque blob basename; newly generated `att_` plus 12 lowercase base32 characters), `filename` (display name), `media_type` (server-sniffed), `size_bytes`, `stored_at`, `file_path` (the path to the original or its Session copy, derived on load), optional cached `transcription`: Chat's speech-to-text of the audio, written the first time a user message carries it and reused when the same attachment arrives again. The user message's audio block carries the transcription the Session shows (`chat/request-building.md` -> Content Blocks).
- Blob at `<id><canonical-extension>` (extension from sniffed type, never client metadata); sidecar `<id>.json`. Sessions index their durable references and retain previously referenced ids for lifecycle collection (below).
- The sidecar is a durable JSON document under the Generation 1 contract (`json-documents.md`; registry kind `attachment_metadata`): `format_version` 1 plus `id`, `filename`, `media_type`, `size_bytes`, `stored_at` and an optional `transcription` (`null` also reads as none). `validate_attachment_metadata_file` backs `doctor config`. Sidecars are not data-snapshot members: a snapshot holds no blobs.

## Contracts

- Store rejects non-positive limits and exposes `max_size_bytes` so transports reject oversized payloads before materializing bodies. `ensure_within_limit(reported_size)` pre-checks platform-reported sizes before download (`None` skips, leaving the post-download check as backstop).
- `store(filename, data)` accepts any file type within the size limit for Channels and HTTP uploads. The server detects the type from the bytes and appends the canonical extension when the display name lacks one. The Extension host alone passes `require_known_type=True` for its result attachments. The sidecar is the publication point: an in-progress or interrupted store is invalid metadata, never a readable attachment, even beside a partial blob (id reservation and write order: `attachments/store-internals.md` -> Store).
- `store_output(filename, data)` saves an Assistant's copy under a fresh id using the same size limit and publication protocol. It preserves the display basename even without a suffix. Sessions retain the id with the Assistant entry.
- `store_async(filename, data)` and `get_async(id)` run the same `store` and `get` on `attachments` workers. Each new blob owns its write and reads share capacity only for the same store and id. Event-Loop callers use them (WebUI upload/download endpoints, Telegram/Discord downloads, network channel adapter); `web_fetch` already stores from its Tool worker.
- `get(id)` validates the id, the sidecar and the blob size and derives `file_path` from the current data directory, so moving the data directory cannot break resolution. A malformed id or a missing sidecar or blob is `AttachmentNotFoundError` (404); an invalid sidecar or a size mismatch is `AttachmentError` (`attachments/store-internals.md` -> Reads).
- Chat renders attachment paths through `get_for_session(id, generation_id)`, which publishes a copy under `artifacts/session-attachments/<folder>/` that the Run may read; a restricted Run gets only its own generation's folder (`_session_files.py`; `attachments/store-internals.md` -> Session copies). The Channel SDK's `get(id)`, HTTP delivery and transcription use the canonical blob.
- Every operation refuses a redirected attachment directory and reads only regular, non-link files, so a symlink cannot supply foreign bytes to HTTP delivery or Model request content (`attachments/store-internals.md` -> Redirects and links).
- `sniff_media_type(data, filename)` is the side-effect-free classifier Tools use before storing; `set_transcription` caches STT results rejecting empty text, rewrites the sidecar through `write_json_document` (unknown fields kept) and never rewrites one that fails to load. New display names and transcriptions replace lone surrogates with U+FFFD before persistence. Expected errors are `AttachmentError`/`NotFound`/`TooLarge`/`TypeNotAllowed`.
- MIME comes from bounded magic bytes only - never client-supplied content types, no libmagic. Legacy OLE Office files disambiguate Word/Excel/PowerPoint via filename extension on top of container magic - the sanctioned client-metadata exception. Unknown binary content uses the existing `application/octet-stream` type and `.bin` blob extension. Signatures and storage extensions: `attachments/sniffing.md`.

## Image conversion

`core/attachments/images.py::ImageConverter` prepares an image for an `ImageTarget` carrying accepted MIME types and destination limits. Chat passes the target Adapter's declaration. Every new image is checked and decoded. Accepted native PNGs can be repacked without changing pixels or metadata, and original files stay untouched (`attachments/image-conversion.md`). Chat can reuse a validated preparation across restarts only after reading the authorized original again (`attachments/store-internals.md` -> Prepared images).

## Constraints & Gotchas

- Suffixless blobs from the layout before typed blobs are invalid; vBot has no converter for them.
- `GET /api/attachments/{id}` serves the original or a bounded browser preview. Both revalidate through the access guard and the canonical store (`attachments/image-conversion.md` -> Browser delivery).
- Orphan collection (`collect_session_orphans`) reclaims blobs nothing references any more and unused uploads at least 10 days old (user decision, 2026-10-25), only at quiescent lifecycle points (startup, a clean asynchronous shutdown). It keeps what canonical Session ownership or a retained data snapshot references, so new code that keeps an attachment id must hold it in a reference the Sessions domain counts, or the blob is reclaimed (what retains blobs and when collection defers: `attachments/collection.md`).
- Chat decides how records become request content: media routing, per-modality degradation, Tool-produced media and text-attachment rendering live in `chat/request-building.md` -> Content Blocks, mentions, and media. Text attachments persist as one `FileBlock`; file mentions are not attachment-backed.

## Agent-facing text

This domain owns the decoder availability error and image-conversion note `PreparedImage.note` (`core/attachments/images.py`). Before you change, add or delete a sentence of it, read `attachments/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing MIME sniffing, signatures, the binary fallback, canonical extensions or OOXML detection -> `attachments/sniffing.md`
- Changing how `store` reserves ids and writes, how `get` validates, Session attachment copies, prepared image caching or the redirect and link refusals -> `attachments/store-internals.md`
- Changing orphan collection (`collect_session_orphans`, `_collection.py`), the upload lifetime or what retains a blob -> `attachments/collection.md`
- Changing `ImageConverter` or browser attachment delivery, including previews and download caching -> `attachments/image-conversion.md`
