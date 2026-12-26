# Models: assembly merge rules

How `core/models/assembly.py` merges the layers of one Model at Load. Read before changing assembly or task derivation, or writing an Override that corrects nested facts (reasoning controls, metadata, pricing, task options). Layer overview in `models.md` -> At-load assembly.

## Join

The optional `models.json` and bundled `models.overrides.json` supply the Provider-independent base keyed by canonical id (`lab/model`). The Provider catalog and bundled `<provider>.overrides.json` use the wire id. Provider facts can give a different Reasoning ladder or Context limit for the same canonical Model.

`resolve_canonical_id` prefers a manual `canonical` pointer over a generated one. Without a pointer, only an exact wire id among the canonical keys joins. Assembly strips the pointer before constructing the Model. Neither a missing join nor a missing canonical layer prevents a complete Provider record from loading.

## Merge

Neither canonical file can declare a root `provider_id`. Load ignores such a file so a misplaced Provider catalog cannot supply other Providers' Connection memberships or capabilities.

**The merge** (`merge_layers`, "fill, don't overwrite", highest layer wins per field): override > provider > canonical. `capabilities` merges **one level deep** (per sub-field). Inside `capabilities.reasoning` the control description (`supported`, `control`, `levels`, `budget_max`) is **one unit** from the highest layer supplying a non-null value for any of those keys - a ladder never mixes layers, and a higher `{"supported": true}` does not inherit a lower ladder - while every other reasoning fact (`mandatory`) merges per field. `metadata` merges **per Provider key, then per field**, so an override states only the fields it corrects. Every other nested object/list (modality lists, `pricing`, `connections`, `task_options`, a metadata field's value) replaces wholesale. A `null` can record an unknown value but cannot erase a lower-layer fact. Records failing required fields (`name`, `capabilities` with `vision`, `tools`, `json_mode` and `reasoning.supported`) omit individually without hiding siblings or aborting startup; the warning names the missing field path (`missing required field 'capabilities'`). The offline validator (`scripts/validate_model_db.py`) reports dead pointers and redundant manual joins - not part of the read path.

Use nonempty strings for Model ids and names, JSON booleans for required capability flags (`reasoning.supported` also accepts `null` for unknown) and arrays of strings for lists, even for one Connection or modality. A missing or null `family` defaults to an empty string, `metadata` and `capabilities.task_options` to empty objects. Load omits a Model with malformed field types and validation reports the field. Connection refresh ignores malformed prior facts when enriching the same id.

Override-only Models must supply the same required fields, directly or through a canonical join. An `Ignoring invalid Model DB model` warning identifying an Override-only entry distinguishes a missing Provider catalog from a catalog that dropped this id. Remove stale corrections. Load logs each distinct issue once per process. Keep Overrides minimal.

`reasoning.control` describes levels, on/off or budget control. `mandatory` defaults to false. Load reports and ignores a non-boolean value or a true value without `supported: true`. See `models/refresh.md` -> Typed reasoning derivation for source precedence.

Store reported metadata under the underscored Provider id. For example, `metadata.github_copilot.supported_endpoints` records a catalog fact. Route selection from such facts is covered in `providers/wire-profiles.md` -> Profile layers.

## Task derivation

Capabilities describe one Model on one Provider. Modalities determine `task_types` for routing; absent modalities default to text input and output, with image input as well when `vision` is true. `transcription` yields text and STT, `speech` yields TTS and audio generation, and generic `audio` yields only audio generation. Embedding Models use `text_embedding_capabilities()` and yield only `text_embedding` (`providers/catalog-discovery.md`). The `decisions` output yields only `decision` (`model_tasks/decisions.md`). Voice Models declare `live_voice` explicitly in Overrides. At Load, `_settle_task_types` in `core/models/_model_record.py` re-derives `INPUT_TASK_TYPES` from the assembled modalities. Other tasks designate Provider routes such as transcription or image generation and retain their catalog values. An Override's nonempty `task_types` replaces the complete list. An empty list triggers derivation from the modalities, so it cannot disable all tasks.

A `pdf` input contributes the `file_input` task and, with text output, `file_understanding`. The input modality stays specific to PDF, so a modality filter for general `file` input still requires that separate declaration.
