# Models

`core/models/` owns the Model DB, the registry and the typed Model facts that Runtime and Accessors consume. A loaded Model belongs to exactly one Provider.

## Overview

- **Refresh** (`discovery.py`, `models_dev.py`) records fetched catalogs per file. The Provider side decides admission, refresh scheduling and credentials. Public catalogs can be fetched without a key and local catalogs can refresh automatically (`providers/catalog-discovery.md`).
- **Load** (`ModelRegistry.load`) selects each generated file independently from the system root (`resources/models/`) or the installation's runtime root (`<data_dir>/artifacts/models/`). The later recorded fetch wins, system wins ties. Load assembles effective Models in memory, without network or credentials. Never move the join or the application of hand corrections into Refresh.

## Terms

See GLOSSARY -> Provider, Connection, Account, Model and Reasoning.

### Canonical id
A Provider-independent identifier for joining Model facts at Load (`models/assembly.md` -> Join). Distinct from a wire Model id.

### Refresh
Fetching Model catalogs and publishing the results on disk (`models/refresh.md`).

### Load
Assembling the registry from local catalogs and current corrections (At-load assembly).

### Reasoning control
How a Provider can steer a Model's Reasoning, for example with an effort ladder or token budget (Typed reasoning). The Agent's thinking effort expresses the preference to apply with that control.

## At-load assembly

`ModelRegistry.load` is the public read path over `assembly.py`. The selected Provider catalog overrides the optional canonical base. Bundled `resources/models/*.overrides.json` files are the durable hand-edit surface for both layers, discovered by filename without registration. Never hand-edit generated catalogs.

Join only by an explicit canonical pointer or an exact id match. No match is fine. A higher-layer `null` never erases a lower fact. A bad record is reported and omitted independently of its siblings. A manual Custom Provider Model wins a collision with a discovered Model of the same id. See `models/assembly.md` for nested merges and validation.

## Typed reasoning

`capabilities.reasoning.supported` distinguishes unknown (`null`) from denied (`false`). A generic listing with no Reasoning signal must leave room for inherited facts or wire defaults. `mandatory` means the Provider rejects disabling Reasoning. The Provider wire profile turns control and effort into request intent (`providers/request-policy.md` -> Reasoning intent).

## Wire selectors and context windows

Store only reported facts in frozen, Provider-scoped `metadata`, never secrets, request payloads or policy. Overrides correct facts. Wire decisions, including protocol and admission, belong to Providers. Model facts enter that policy only through the profile's catalog layer (`providers/wire-profiles.md` -> Profile layers).

- A missing `context_window` or `max_output_tokens` is unknown. Model-wide limits accept non-negative integers including zero. Invalid limits are reported and left unknown.
- Use `Model.context_window_for(connection_id)` on the resolved Connection. It reads `connection_context_windows` with the Model-wide value as fallback. Chat and Adapter budgeting must also apply the Provider fallback chain and local limits (`providers/request-policy.md` -> Request limits and context). Keep the effective route window separate from the catalog fact in `model.list` and `model.get` (`models/model-list.md`).
- Sampling recommendations are for display only. An unset Agent value leaves sampling to the Provider's own default.

## Interfaces

- `models.py` exposes `ModelRegistry` and the frozen `Model`, `Capabilities` and `ReasoningCapabilities` records. `_model_record.py` owns validation and task derivation.
- A Model reference is `<provider>/<model-id>`. Split on the first slash only. `Model.model_id` is the exact wire id and may contain further slashes. Never remap it or send the internal canonical id.
- `Model.connections` restricts a Model to the listed local Connection ids. Empty permits all. Use `allows_connection(id)` for target expansion, catalog filtering (including the Extension host) and save guards. WebUI filtering must honor the same allowlist. Chat reads the allowlist for unpinned selection and resolves explicit pins separately (`chat/run-execution.md` -> Model and Connection resolution).
- `query(model_query)` returns matches in Provider and Model order. An exact Provider reads only its group. `list_for_provider` gives a fresh list in Model order. `get(provider, model)` raises `KeyError` on an unknown pair. Callers handle credential gating.
- `pricing_for(reference)` returns the effective exact `TokenPricing` or `None`, ignoring Connection and Account suffixes. Chat and Compaction retain cost snapshots in Usage (`models/pricing.md`).

## Capabilities & Tasks

Input task tags follow the assembled modalities. Other tags can designate dedicated Provider routes. An Override's explicit `task_types` replaces the whole list (`models/assembly.md` -> Task derivation). Task Models consume `capabilities.task_options` to build option schemas (`model_tasks/options.md`).

## Constraints & Gotchas

- Reload the existing registry in place after a change. Rebinding `runtime._models` leaves services holding stale Models. Use `reload_async` on the Event Loop. Loads cache by database locations unless `custom_providers` is supplied, which always creates an isolated registry.
- A missing or incompatible runtime manifest selects the system root for all catalogs. Account for startup restoration when changing the Model DB schema (`models/refresh.md`).
- Provider Overrides can define Models even without a catalog entry. Use `discovered_only: true` on an Override file to limit corrections to discovered ids when availability depends on the Account.

## References

Read these only when your task matches - not by default.

- Changing Model DB roots, schema version, the manifest, root selection, refresh staging/publication, `model.refresh_db`, carry-forward enrichment, refresh-time reasoning derivation or per-Connection Context windows, or registry reload concurrency -> `models/refresh.md`
- Changing canonical joins, merge rules, required fields, Reasoning validation, modality/task derivation or writing Overrides -> `models/assembly.md`
- Changing token pricing, repricing, tiers or cost computation -> `models/pricing.md`
- Changing list/detail RPC projections, sampling recommendations, usage ranking, preferred Connections or favorites -> `models/model-list.md`
