# JSON Documents

The Generation 1 contract for durable JSON documents in the data directory, whichever domain owns them.

## Overview

`core/json_documents.py` owns the shared rules (`tests/core/test_json_documents.py`). `core/config_validation.py` owns the loader and transport-neutral reports. Owners define schemas, records, validators and normalizers.

Register each new durable document in `DURABLE_DOCUMENTS` by kind and data-directory-relative pattern (`*` within a segment). Supply a `doctor config` validator and decide whether an older copy should be restorable. For files with a separate lifecycle see Outside the contract.

## Document rules

- Persist a JSON object with exactly one top-level `format_version`. Collections use named arrays. `decode_json_document` rejects repeated root versions, even escaped spellings, before one can hide a newer version.
- `validate_format_version` requires the supported version. Missing versions use the kernel's `older_format_hint` (`database.md` -> Evolution contract, item 6). A positive older version produces `older_format`. Do not overwrite a newer format.
- For other repeated keys, reads use the last value. `doctor config` reports a `duplicate_key` warning at the field path. Saving and conversion require repair first, even within arrays or unknown or opaque fields. This is distinct from duplicate record IDs. Explicit resets and authoritative replacements can still replace a whole document.
- Declare modeled levels with `JsonShape`. During validation, report unknown fields at each modeled level as warnings (`warn_unknown_fields`). Unknown parts of stored Permission Rules may restrict access and are errors (`permissions.md`). Then use `strip_unknown_fields` so consumers see only modeled fields. Tolerance on disk does not authorize extra RPC or management input keys.
- Adding an optional field with a compatible default needs no version bump. Removal, renaming and type or meaning changes, including defaults that reinterpret stored data, require a new document version and an explicit offline converter. Keep old-field branches out of normal application reads.

An update's verification start (`--verification-only`) runs converters on live documents under the update snapshot. `vbot data-store convert --yes` also covers archived Projects. Restoring an archived Project can convert its supported older version as the Anchor moves live. See `json-documents/doctor-and-mechanics.md` for converter coverage and the Calendar exception.

## Writing

- Use `write_json_document`. A normal write re-reads the existing file, checks the owner's guard and rejects errors or duplicate keys with `JsonDocumentWriteError`. It merges unknown fields back at each modeled level, puts `format_version` first, replaces atomically and returns the committed text. Owner-written values win. Never merge a removed or ambiguously matched list entry.
- Use `replace_existing=False` for first publication. An entry created even during staging wins the name and the writer raises `FileExistsError`. Only an explicit reset (`reset=True`, for example a prompt layout reset) skips guard and merge to replace an existing file.
- An unreadable directory entry, including a dangling file link, is a failed load. It permits neither seeding defaults nor ordinary replacement. Decoder limits become diagnostics. Read and write guards retain structured errors. `load_validated_json_file` keeps the underlying `OSError` as the cause of `JsonConfigValidationError`.
- A single-record document uses its full validator. A collection may guard only its root if it skips invalid entries in its effective view, retains them verbatim on write and reports them in `doctor config`. Collections that cannot safely tolerate partial data require full validation.
- `write_json_document` enters `document_change(path)`. Wrap moves and removals of snapshot documents or their directories outside compound mutations in that same gate (including Channel deletion and failed Project creation cleanup). Enter before taking any lock Event Loop code may need (`database.md` -> Snapshot consistency).

## Snapshots and doctor

Data snapshots and configuration backups use `SNAPSHOT_DOCUMENTS`. It includes registered kinds except `DOCUMENTS_OUTSIDE_SNAPSHOTS` and also covers source files needed by the Automation converter. Excluded kinds still follow this validation and write contract. A copied kind whose live state must survive whole-set restore goes into `DOCUMENTS_KEPT_BY_RESTORES` instead (`json-documents/scope.md`).

`validate_data_dir_config` in `core/settings/validation.py` requires exactly one owner validator per core kind. For registered documents under `extension-data/`, declare `config_documents` in the Extension manifest. Missing validator coverage is an error (`json-documents/doctor-and-mechanics.md` -> doctor config).

## Outside the contract

Database kernel files, operation journals, append-only histories, disposable runtime state, diagnostics, installation receipts and archive payloads can have separate format and recovery rules. Record new exceptions and their owners in `json-documents/scope.md`. A `.json` suffix alone does not decide coverage.

## References

- Classifying a file, deciding snapshot or restore scope, or changing an exception -> `json-documents/scope.md`
- Changing version conversion, shapes, retired fields, collection guards, retained duplicates, serialization, `documents_written()` or `doctor config` discovery and diagnostics -> `json-documents/doctor-and-mechanics.md`
- Changing freeze admission or lock ordering -> `database/snapshot-consistency.md`
