# Models: assembly merge rules

How `core/models/assembly.py` merges the layers of one Model at Load. Read before changing assembly or task derivation, or writing an Override that corrects nested facts (reasoning controls, metadata, pricing, task options). Join rule and layer overview: `models.md` -> At-load assembly.

## Merge

Neither canonical file can declare a root `provider_id`. Load ignores such a file so a misplaced Provider catalog cannot supply other Providers' Connection memberships or capabilities.

**The merge** (`merge_layers`, "fill, don't overwrite", highest layer wins per field): override > provider > canonical. `capabilities` merges **one level deep** (per sub-field). Inside `capabilities.reasoning` the control description (`supported`, `control`, `levels`, `budget_max`) is **one unit** from the highest layer defining any of those keys - a ladder never mixes layers, and a higher `{"supported": true}` does not inherit a lower ladder - while every other reasoning fact (`mandatory`) merges per field. `metadata` merges **per Provider key, then per field**, so an override states only the fields it corrects. Every other nested object/list (modality lists, `pricing`, `connections`, `task_options`, a metadata field's value) replaces wholesale. A `null` never counts as defining a field at any level, so it cannot un-fill lower layers. Records failing required fields (`name`, `capabilities` with `vision`, `tools`, `json_mode` and `reasoning.supported`) omit individually without hiding siblings or aborting startup; the warning names the missing field path (`missing required field 'capabilities'`). The offline validator (`scripts/validate_model_db.py`) reports dead pointers and redundant manual joins - not part of the read path.

Use nonempty strings for Model ids and names, JSON booleans for required capability flags (`reasoning.supported` also accepts `null` for unknown) and arrays of strings for lists, even for one Connection or modality. A missing or null `family` defaults to an empty string, `metadata` and `capabilities.task_options` to empty objects. Load omits a Model with malformed field types and validation reports the field. Connection refresh ignores malformed prior facts when enriching the same id.

## Task derivation

Capabilities describe one Model on one Provider. Modalities determine `task_types` for routing; sparse catalogs default to text input and output. `transcription` yields text and STT, `speech` yields TTS and audio generation, and generic `audio` yields only audio generation. Embedding Models use `text_embedding_capabilities()` and yield only `text_embedding` (`providers/catalog-discovery.md`). The `decisions` output yields only `decision` (`model_tasks/decisions.md`). Voice Models declare `live_voice` explicitly in Overrides. At Load, `_settle_task_types` in `core/models/_model_record.py` re-derives `INPUT_TASK_TYPES` from the assembled modalities. Other tasks designate Provider routes such as transcription or image generation and retain their catalog values. An Override's explicit `task_types` replaces the complete list.

A `pdf` input contributes the `file_input` task and, with text output, `file_understanding`. The input modality stays specific to PDF, so a modality filter for general `file` input still requires that separate declaration.
