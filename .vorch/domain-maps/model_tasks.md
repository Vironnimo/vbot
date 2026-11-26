# Task Models

Specialized Task Model bindings, target discovery and execution.

## Overview

`core/model_tasks/` owns both layers of specialized task models:

1. **Bindings & discovery** (`model_tasks.py` main file plus constants/local targets/options) - normalized settings, target ID parsing, credential-gated discovery, local target descriptors, backend-owned option schemas for the Settings UI.
2. **Execution** - per-task services and their wire clients for speech, image, embeddings, video, music, decisions, and Live voice calls. Bindings and execution change together when a task type is added - one module on purpose. Shared internals: `TaskBindingResolver` (binding lookup + options merge + target parse) and central artifact handling (the bounded `task-artifacts` pool owns preflight and admitted writes, which settle before cancellation); image/video/music write to caller-owned directories selected by their Tools.

Every local engine shares `LocalSetup` (`local_setup.py`) for installation in uv-managed environments and `core/utils/model_files.py` for verified pinned files. Desktop wakewords reuse the latter. Ready targets run offline (`model_tasks/local-engines.md`).

The package `__init__.py` resolves public exports on demand, so the standalone managed STT worker imports `speech_local.py` without unrelated task implementations and their dependencies. Settings modules import Task Model constants from `constants.py` at module load; `paths.py` resolves target equality when preparing a patch, after package initialization.

The shared wire base class is `ProviderTaskClient` in `core/providers/task_client.py` (`providers/request-policy.md` -> Provider-backed task clients). Runtime wires `TaskModelService` after providers/models/credentials/storage, then constructs the per-task execution services. Provider-backed target visibility delegates to `ModelRegistry.query()` plus usable credentials; local targets bypass catalogs/credentials but must register explicitly with `LocalTaskTargetRegistry`.

## Data Model

Supported task types (`constants.SUPPORTED_TASK_TYPES`): `speech_to_text`, `text_to_speech`, `image_understanding` (the text-output-from-image task behind route-gated `analyze_image`), `image_generation`, `video_generation`, `music_generation`, `text_embedding`, `decision`, `live_voice` (realtime voice calls).

Live voice (`live_voice`) keeps the provider call, the handed-on requests and app operations on the server; each call is recorded as Sessions of the built-in Live Agents, whose backend Agent answers requests in Chat Runs; an accessor holds at most the call media and answers UI requests (`model_tasks/live.md`).

`model_tasks` stores a primary target/options and up to eight ordered `fallbacks` per task, each with its own target/options. Embeddings have no alternate Model chain; Recall degrades to keyword search. Update, validation and recovery contracts: `model_tasks/fallbacks.md`.

`TaskBindingResolver.execute` owns retry/cooldown state and replay safety; task services retain wires and Usage (`model_tasks/fallbacks.md`).

Provider target IDs use `<provider>/<model>::<connection-local-id>[:<account-id>]` (parser also accepts a provider-prefixed connection suffix; a trailing account pins credential selection while listing stays connection-level). Catalog IDs use the local connection id; persistence preserves accepted spelling. `task_model_targets_equal` compares parsed identity for Task Model, section and path updates, so an equivalent Connection spelling preserves options and unchanged stale bindings remain no-ops. Local IDs are `local/<id>` without `/` or `::`; descriptors reject unknown task types.

## Contracts

- `binding_for(task_type)` returns the configured primary binding with its fallback entries or raises on unsupported/unconfigured. Save validation checks changed entries; an unchanged unavailable primary never blocks adding or repairing its fallback chain.
- `TaskBindingResolver.resolve` calls `validate_execution_target(binding)` before building options or clients. It resolves the current Connection and Account for that binding. An unpinned OpenCode binding can select a named Account with access to the Model. Local executors own engine availability and errors.
- Async task execution uses `TaskBindingResolver.resolve_async` to resolve and validate the complete binding snapshot on bounded workers, including Settings and credential reads. Provider client construction uses the shared `ProviderTaskClient.from_runtime_async` boundary; network requests and live callbacks remain on the Event Loop.
- `binding_is_usable(task_type)` is the live preflight: succeeds when at least one chain entry is usable, rejecting missing/stale bindings, incompatible capabilities, forbidden connections, unusable credentials, and unrunnable local targets. Most tasks check explicit `task_types`; `image_understanding` checks its actual modality contract (`text`+`image` input, text output) because a hand-written `task_types` list may advertise modalities but omit the derived tag. Execution services may deepen it with wire facts (e.g. ImageService gates Chat's `analyze_image`).
- Target listing sorts by kind/label/id and expands task-capable Models only over usable, Model-allowed Connections; Decisions also need a native wire route (`model_tasks/decisions.md`; media filters: `model_tasks/media-profiles.md`). A Provider with several Connections names each Connection in its labels. Visible namesakes use wire ids as labels, keeping versions and aliases distinct; hidden Models do not change those labels. Accessors use descriptor ids, never parse labels for Connection identity. Selection `facts` are defined for `text_embedding` (`model_tasks/embeddings.md`) and `decision` (`model_tasks/decisions.md`); other tasks carry `{}`.
- Option schemas resolve against the selected Model and Connection wire, falling back to conservative Provider defaults without catalog facts; local targets surface descriptor-declared fields. `options_with_defaults` merges backend schema defaults under stored options before provider routing. A select option without available choices (for example no backend Model on the Connection) rejects every value.
- `patch_options` can unset a stored option even after it disappears from the live schema; the resulting binding must still validate. Unknown unset names that were never stored still fail validation.
- The binding RPCs read and persist on Settings RPC workers. Validation errors, including unknown local targets and overflowing numeric options, map to `invalid_request`. `task_model.update` and `task_model.patch_options` run under the Settings mutation lock and pass the before/after Settings to `Runtime.apply_settings_change`, like `settings.update`, so live consumers such as the local STT preload follow binding changes. `task_model.update` takes the same optional `base` as `settings.update` (`settings.md` -> `base`). Local target lookup errors also enter the task configuration-error boundary during execution. `task_model.status` is the Desktop Voice preflight; for a binding with a `local/...` target it also asks the owning setup for its status with unavailability logging (speech or embeddings).
- Generic local engine RPCs (`task_model.local_setup_status`, `local_setup_install`, `local_setup_cancel`, `local_memory_status`, `local_unload` in `server/rpc/task_model_methods.py`) serve every local target, whichever service runs it. They accept only the listed params, never commands, packages or paths; a missing, non-`local/` or unknown target is `invalid_request` (payloads: `model_tasks/local-engines.md` -> Generic local engine RPCs).

Artifact identity is owned by `artifacts.py` and the image writer: `img_`, `aud_`, `vid_`, and `mus_` plus 12 lowercase base32 characters. Workspace files are claimed exclusively through `core/utils/ids.py`; sidecar-backed artifacts reserve the id by creating the shared metadata basename exclusively (the only uniqueness claim across extensions; the directory is never listed), then create the blob without replacing any file (`write_new_bytes`, `storage.md`): a blob left by an interrupted write keeps its bytes and the store draws a fresh id. Readers accept bounded safe opaque ids, preserving stored references. Collision and round-trip coverage: `tests/core/model_tasks/test_artifacts.py`, `test_image.py`.

An ordinary failure of an exclusive Workspace media write attempts to remove the partial output by its opened file identity. Completed earlier outputs and an observed replacement keep their bytes.

Runtime injects the canonical `UsageRecorder` into every task execution service. `TaskUsage` in `task_execution.py` owns task identity and projection of existing response Usage: each task-client POST attempt, local speech execution, image-understanding Adapter request, and Live voice call records consumption (the vBot backend of a Live call answers in Chat Runs of the Live backend Agent, whose Usage Chat records) independently of retained artifacts or Sessions. Reported counters and costs survive unusable results and subsequent artifact failures; missing telemetry remains unknown. `TaskUsageContext` carries available Agent, Project, Session, Run, Extension and group identity from Tool callers without entering Model inputs. Standalone work, including Recall embedding batches, remains globally attributable to its Model without an invented Session. The durable store and Statistics projection are owned by `usage.md` and `statistics.md`.

## Conventions

- Option schemas are backend-owned render hints over Model-DB facts, never a hardcoded capability matrix. Accessors render field types generically (`text`, `textarea`, `select`, `number`, `boolean`, `json`) without provider-specific rules. A field's optional `placeholder` is shown in an empty text or number field, for example what leaving it empty means. A text field's optional `server_path` (`directory`, `file` or `any`) marks a path on the vBot server, which the WebUI enters with its server path field (`webui.md` -> Ownership); other types and unknown kinds are rejected at declaration. The local speech `model_path` is one (`_option_types.py`, `test_options.py`).
- A select may carry `options_by: {"field": <other field>, "values": {<other value>: [<choice>, ...]}}` (`TaskModelOptionsBy`; construction rejects a non-select, a self-reference, or unknown choices). Accessors show only the choices listed for the referenced field's current value (stored, else default), or all choices when that value has no entry; an entry with an empty list hides the whole field (that value makes it irrelevant; the stored value is kept and the runtime ignores it); when the referenced field changes and hides the current value, they switch to the field default if shown, else `""` if shown, else the first shown choice. It narrows display only: validation accepts every choice. First user: Live voice backend reasoning (`model_tasks/live.md`).
- Changed binding options validate against the resolved target schema before persistence - including generic Settings surfaces; required fields may satisfy via schema defaults.
- Per-model option **facts** live in `capabilities.task_options` (see `models.md`); this domain owns presentation only: enum -> select with leading Provider-default choice (forced-default exceptions get real values), range -> bounded number (collapsed/single-value enums skipped), boolean -> toggle or free-value number, string -> text, Live voice backend choices -> the declared enum values (`_live_options.py`, `model_tasks/live.md`). A spec `default` among the offered choices becomes the schema default. Runtime parameters and redundant shorthand fields never render. Models without facts fall back to conservative provider-level schemas.
- `provider_options` is advertised Provider passthrough whose task owns the nesting (media: `provider.options`; Decisions: native `provider`). Media tasks alone offer `extra_options`: non-empty extra fields, with collisions rejected before send as non-retryable Provider errors. Decision controls follow the resolved wire declaration (`model_tasks/decisions.md`), with no generation-parameter escape hatch.
- Wire shaping belongs to per-task wire clients; add a new workflow in order: confirm the task type constant, ensure discovery produces matching capability tags, add option fields only if the UI needs them, implement service + wire client pair, add a child map.

## Constraints & Gotchas

- Task request accounting observes the execution boundaries above; Adapter-internal HTTP/OAuth/protocol repairs are not separately exposed as task attempts. Unknown media units are not converted into token counts or guessed costs, and past Task Model consumption without retained evidence cannot be reconstructed. Coverage: `tests/core/model_tasks/test_task_usage.py`, `test_live.py`, `test_image_analysis.py`, `test_image_codex_provider.py`.
- The binding/discovery layer never calls media APIs or shapes wires; execution modules resolve bindings only through `TaskModelService`, never reading `settings.json`.
- Missing targets usually mean missing credentials or stale catalogs: refresh the Model DB after configuring keys.
- Video and Music run on OpenRouter or Google (details in their child maps). Runtime registers the local STT and TTS targets from the optional speech executor's catalog and the local `text_embedding` targets from the local embedding executor's catalog. The former ids `local/qwen3-asr` and `local/qwen3-tts` are retired without conversion: a stored binding naming one is an unknown local target (not usable) until the user chooses a target again. Descriptors require a live availability callback for `usable`; registration alone does not imply an executable target. Imports and preflight never load ML runtimes or weights. Covered by `test_model_tasks.py` and `test_speech_local.py`.
- In packaged releases, optional local speech and embedding dependencies belong to managed data-directory environments and child processes, never the immutable release runtime. The development-checkout setup path remains a legacy separate behavior; see `model_tasks/speech.md`.
- `audio_generation` is a capability, not a configurable binding - generic audio output must not route as TTS or Music.
- Loaded `task_options` freeze into read-only views/tuples; schema builders accept both sequence forms.

## References

Read these only when your task matches - not by default.

- Fallback chain persistence, validation, retries, cooldowns or replay boundaries -> `model_tasks/fallbacks.md`
- STT or TTS execution, local speech engines, managed STT, or the speech endpoints -> `model_tasks/speech.md`
- Image understanding or generation execution, image wire clients, or image artifacts -> `model_tasks/image.md`
- Image or video per-call choices, image wires and size translation, image Settings fields, or which Models count as media targets -> `model_tasks/media-profiles.md`
- Text embedding execution, Provider embedding wires, local embedding Models, or `text_embedding` target facts -> `model_tasks/embeddings.md`
- Video generation -> `model_tasks/video.md`; music generation -> `model_tasks/music.md`
- Local engine installation (`LocalSetup`), managed environments, pinned Model files and downloads, or the generic local engine RPCs -> `model_tasks/local-engines.md`
- Live voice calls: the `live_voice` binding, call lifecycle, the call registry and owner socket, the Live Agents and their Sessions, handed-on requests and their trust rules, or the WebUI Live control -> `model_tasks/live.md`
- Live voice operator: the Live Tools (spoken app operations on Sessions, Terminals and views) or Run announcements -> `model_tasks/live-operator.md`
- Live voice provider wires: the OpenAI or xAI realtime wire, adding a Live provider, or the backend model probe -> `model_tasks/live-wires.md`
- Decision Model judgments, the stateless DecisionService and its per-item fan-out, the retired `decisions` database -> `model_tasks/decisions.md`
