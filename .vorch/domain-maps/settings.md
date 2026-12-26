# Settings

`core/settings/` owns public Settings paths, section updates, normalization, raw `settings.json` validation and data-directory diagnostic orchestration.

## Overview

Keep Settings independent of both the transport and the live registry. The server (`server/rpc/settings_methods.py`) expands the catalog from loaded Providers and Extensions, checks live schemas, maps errors and publishes invalidations. Storage owns file I/O and locked read-modify-write transactions (`storage.md`). Runtime applies live effects (`core/runtime/_settings.py`).

`validate_data_dir_config` discovers durable JSON documents and delegates to their owners. Keep other domains' schemas with their owners. Shared diagnostics and parsing live in `core/config_validation.py`, versioning and preservation in `core/json_documents.py` (`json-documents.md`).

## Where Settings Code Lives

- Public paths (`paths.py`, declarations in `_path_definitions.py`) and section input (`settings.py`) are distinct from raw-file validation (`validation.py`, `_raw_schema.py`, `_raw_sections.py`). Keep public input strict even when `normalizers.py` or the section merges in `updates.py` allow defaults and coercion.
- Use the shared `validate_temperature`, `validate_top_p`, `validate_thinking_effort` and Agent id rules (`_rules.py`) in Agents, Projects and their RPC boundaries. Check numeric bounds before converting to float so oversized integers fail validation. Storage-facing temperature normalization shares the validator and translates its error.
- `agent_defaults.py` alone declares `defaults.agent` fields, parsing, diagnostics, normalization, catalog entries and typed defaults. Do not duplicate its field set. Invalid default Permission Rules must prevent Agents inheriting from them from running (`settings/sections.md` -> `defaults.agent`).
- Public schema errors and storage-level failures have distinct RPC mappings. CLI doctor commands own user-facing diagnostic formatting. Import `StorageError` from `core.utils.errors`. Avoid cycles by keeping Settings free of eager Storage imports, including the Storage-owned prompt-layout validator used by data-directory diagnostics.

## Public surface

Accessors use cataloged paths (dotted segments with JSON-quoted dynamic keys) even when raw keys remain flat. `config raw` is diagnostic only. `settings.values` provides the normalized view. `settings.catalog` includes known dynamic keys. Dynamic Extension secret fields are excluded and requests for one direct callers to a credential-safe CLI route.

A concrete path has the same effective value, source, default, type and lifecycle across the catalog, `settings.get_path` and patch responses. For restart-applied paths distinguish active and pending values and expose whether restart is required. Resolve live schema or variant defaults before deciding a value is missing. Only `allow_missing: true` permits a metadata-only read without a value.

`settings.patch` validates a list of `set` or `unset` operations and rejects overlaps. Unset restores inheritance, distinct from setting JSON `null`. Preserve containers with unknown fields when pruning. `settings.update` takes sections whose contracts determine sparse merge or full replacement (`settings/sections.md` -> Update sections). Custom Providers and Permission Profiles use their owners' mutation RPCs. `settings.set_service_key` stores a web service key in the Secret Store, never in Settings.

### `base`

`settings.update` and `task_model.update` accept the caller's view of edited sections in the update's shape. `base` can name only sections in the update. Inside the transaction apply the same section rules to the update and `base`. Reject the entire write with `settings_conflict` naming the paths where the update would change an effective value that differs from the caller's view. Omitted keys in sparse sections of `base` are unguarded. For replacement sections, send the complete section in `base` too. Without `base`, including `settings.patch` and `task_model.patch_options`, writes are last-writer-wins within the paths they change (`settings/sections.md` -> `base` plumbing).

### File reads

- `settings.json` requires the supported `format_version`. All actual Settings keys are optional (`KNOWN_RAW_SETTINGS_KEYS` in `_raw_schema.py`). Unknown keys warn and survive writes. `load_validated_settings_json` is the strict gate for mutations. `vbot doctor settings` and `doctor config` provide strict diagnostics.
- `load_runtime_settings_json` isolates invalid top-level keys and independent siblings within Providers, Connection overrides, Task Model bindings, Extension configs, disabled entries and Permission Profiles. Preserve default Permission Rules even if another default fails. Storage logs unchanged degradation once and leaves the file intact.
- Malformed or incompatible documents trigger fallback. If unreadable, Storage can keep the last loaded Settings. When fallback might discard default Permission Rules, retain an invalid marker (`settings/sections.md` -> Unusable settings file). Archive retention requires a strict read even though `settings.get` is tolerant (`archive.md` -> Retention).

## Constraints & Gotchas

Both `settings.patch` and `settings.update` validate before publication and commit the full change in one locked transaction. Before changing shared Agent permission defaults, preserve inherited access in older Sessions (`projects/resolution.md`). After a successful save both call `Runtime.apply_settings_change`, including for path updates. A failed live effect does not undo the save.

Keep `_settings_mutation_lock` through live refresh and finish the sequence even when a caller cancels. The next operation validates against the rebuilt Extension schemas, Recall backends, Task Model catalogs and Model connections. Interleaved rebuilds would invalidate those checks. Bound the individual lifecycle waits instead (`extensions/management.md` -> Startup and shutdown).

## References

- Changing a section or path, opaque JSON, logging, live effects, Task Model bindings, patch pruning, `base`, Permission Profiles, unusable-file fallback, Sub-Agent limits or Agent defaults and installer seed -> `settings/sections.md`
- Changing how durable JSON is versioned, loaded, written, guarded or validated by `doctor config` -> `json-documents.md`
- Shared first setup, its durable completion or progress, or the `setup.*` RPCs -> `settings/setup.md`
