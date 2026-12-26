# JSON document mechanics and doctor config

The shared contract is in `../json-documents.md`.

## Versions and conversion

Most kinds use `format_version` 1. Live Project Anchors use version 5 (`projects/configuration.md` -> Format conversion) and `cron/jobs.json` uses version 2 (`automation/cron.md` -> Modules and lifecycle). Their converters handle only recognized older formats. Normal reads refuse those older documents and direct the operator to `vbot data-store convert --yes` (`validate_format_version` with `older_hint`).

Calendar uses version 2. It warns about version 1, ignores its events and replaces them on the next calendar change. Duplicate keys still block that write (`core/calendar/_events.py`, `tests/core/calendar/test_service.py`). This is an existing exception, not a template for new format changes.

## Shapes and collection guards

Declare modeled object levels with `json_document` or `json_object`. A `json_map` describes data-keyed objects. With `drop_empty=True`, used for Project overrides, an entry containing only unknown fields loads as `{}` and keeps those fields on write. Only entries still empty after merging disappear. `json_list` matches by field or by an owner identity function returning `None` for invalid records. `OPAQUE` leaves the value to the owner.

Automations, Calendar events, Terminal groups and launch history and MCP connections retain invalid entries and guard the root (`validate_collection_root` or an owner check). The Device store uses full validation. An unreadable entry makes the whole store unavailable, so no Device can sign in until repair (`access.md`).

## Retired fields

- An object shape can explicitly mark an already-retired field with `retired`; loaders omit it and writes remove it instead of preserving it as an unknown field. This implements the existing retirement of `librarian.model`, including section and path writes, without discarding unknown siblings. It does not replace the version-bump rule for future schema changes. Coverage: `test_settings_writes_remove_only_the_retired_librarian_model`.

## Retained duplicate records

- Calendar, Automations, Terminal groups and Terminal launch history store effective records first and append every rejected raw record. For duplicate IDs, their `json_list(..., retains_rejected=True)` preserves unknown fields of the effective record only when matching all retained siblings verbatim leaves exactly one source. All four report duplicate IDs at their item paths in `doctor config`.
- Calendar, Automations and Terminal groups reserve retained IDs and refuse deletion that would expose a shadow record after restart. Terminal launch history keeps disputed pairs together on disk even when the effective entry leaves the visible history.
- Other lists require a unique match in both the previous and the new list before transferring unknown fields.

## Serialization

`write_json_document(..., operation="preview")` runs the same file guard, merge and serialization as the write, then returns the rendered text without publishing or entering `document_change`. Storage uses this to detect a refusal before binding Session access. The write always checks the current file again under the change gate.

The writer preserves escaped unpaired UTF-16 code units as JSON escapes. If a number overflows to infinity or the merged document exceeds the encoder's nesting limit, `JsonDocumentWriteError` leaves the original file in place. Unknown subtrees can be shared with the inputs to `preserve_unknown_fields`. Treat its result as read-only.

## Document change counter

- `documents_written()` counts the `document_change` scopes the process has left; a reader that caches a view of documents compares it to notice that one may have changed, without I/O (the Permission Boundary refresh, `chat/run-execution.md`).

## doctor config

`core/extensions/config_validation.py` runs Extension validators without importing the Extension's registration entry point or invoking `register`. A registered document without a validator is reported as `missing_validator`.

`settings.json` is always reported, every other document only when present. Diagnostic discovery uses `discover_json_documents` (`core/config_validation.py`): unreadable paths and wrong entry types become errors, links are reported without traversal, and healthy siblings continue. This differs from snapshot enumeration, which excludes non-files and stops on I/O errors. A failed owner validator becomes a finding without its exception values; repeated discovery failures are deduplicated. `JsonDiagnostic.code` classifies shared failures and unknown fields without parsing prose, so the CLI can supply recommendations; schemas remain with their owners. Report layout and paging: `cli/system-commands.md` -> Prompt, log, config, doctor and tool.
