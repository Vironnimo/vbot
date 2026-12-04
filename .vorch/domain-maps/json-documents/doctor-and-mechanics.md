# JSON document mechanics and doctor config

Read when changing retired fields, retained duplicate records, the `documents_written()` counter, or how `doctor config` discovers and reports documents. The contract itself is in `../json-documents.md`.

## Retired fields

- An object shape can explicitly mark an already-retired field with `retired`; loaders omit it and writes remove it instead of preserving it as an unknown field. This implements the existing retirement of `librarian.model`, including section and path writes, without discarding unknown siblings. It does not replace the version-bump rule for future schema changes. Coverage: `test_settings_writes_remove_only_the_retired_librarian_model`.

## Retained duplicate records

- Calendar and Automations explicitly store effective records first and append every rejected raw record. For duplicate IDs, their `json_list(..., retains_rejected=True)` preserves unknown fields of the effective record only when matching all retained siblings verbatim leaves exactly one source. The catalogs reserve retained IDs, refuse deletion that would expose a shadow record after restart, and report duplicate IDs at their item paths in `doctor config`.

## Document change counter

- `documents_written()` counts the `document_change` scopes the process has left; a reader that caches a view of documents compares it to notice that one may have changed, without I/O (the Permission Boundary refresh, `chat/run-execution.md`).

## doctor config

`settings.json` is always reported, every other document only when present. Diagnostic discovery uses `discover_json_documents` (`core/config_validation.py`): unreadable paths and wrong entry types become errors, links are reported without traversal, and healthy siblings continue. This differs from snapshot enumeration, which excludes non-files and stops on I/O errors. A failed owner validator becomes a finding without its exception values; repeated discovery failures are deduplicated. `JsonDiagnostic.code` classifies shared failures and unknown fields without parsing prose, so the CLI can supply recommendations; schemas remain with their owners. Report layout and paging: `cli/system-commands.md` -> Prompt, log, config, doctor and tool.
