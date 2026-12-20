# Task Models

Specialized Task Model bindings, target discovery and execution.

## Overview

`core/model_tasks/` owns both layers of specialized task models:

1. **Bindings & discovery** (`model_tasks.py` main file plus `constants.py`, `local_targets.py` (`LocalTaskTargetRegistry`), `options.py` and `_option_types.py`; persisted fallback entries in `_binding_config.py`) - normalized settings, target ID parsing, credential-gated discovery, local target descriptors, backend-owned option schemas for the Settings UI.
2. **Execution** - per-task services and their wire clients for speech, image, embeddings, video, music, decisions, and Live voice calls. Bindings and execution change together when a task type is added - one module on purpose. Shared internals: `TaskBindingResolver` (binding lookup + options merge + target parse) and central artifact handling (`task-artifacts` workers own each destination's preflight and publication, with admitted writes settling before cancellation); image/video/music write to caller-owned directories selected by their Tools (artifact ids: `model_tasks/image.md` -> Generated Files). Result dataclasses live in service-free modules (`speech_types.py`, `image_types.py`, `video_types.py`, `music_types.py`, `decision_types.py`).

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
- `binding_is_usable` accepts a task type or an already loaded binding snapshot for live preflight. It succeeds when at least one chain entry is usable, rejecting missing/stale bindings, incompatible capabilities, forbidden connections, unusable credentials, and unrunnable local targets. Most tasks check explicit `task_types`; `image_understanding` checks its actual modality contract (`text`+`image` input, text output) because a hand-written `task_types` list may advertise modalities but omit the derived tag. Execution services may deepen it with wire facts (e.g. ImageService gates Chat's `analyze_image`).
- Target listing expands task-capable Models only over usable, Model-allowed Connections; Decisions also need a native wire route (`model_tasks/decisions.md`). Accessors use descriptor ids, never parse labels for Connection identity (labels and selection `facts`: `model_tasks/options.md` -> Target listing).
- Option schemas are backend-owned render hints over Model-DB facts (`capabilities.task_options`, `models.md`), never a hardcoded capability matrix. Changed binding options validate against the resolved target schema before persistence, including generic Settings surfaces (`model_tasks/options.md`).
- The binding RPCs (`task_model.*`, `server/rpc/task_model_methods.py`) persist under the Settings mutation lock and apply through `Runtime.apply_settings_change`, like `settings.update`, so live consumers follow binding changes (`model_tasks/options.md` -> Binding RPCs).
- Generic local engine RPCs serve every local target, whichever service runs it, and accept only the listed params, never commands, packages or paths (`model_tasks/local-engines.md` -> Generic local engine RPCs).

Runtime injects the canonical `UsageRecorder` into every task execution service. `TaskUsage` in `task_execution.py` owns task identity and projection of existing response Usage: each task-client POST attempt, local speech execution, image-understanding Adapter request, and Live voice call records consumption (the vBot backend of a Live call answers in Chat Runs of the Live backend Agent, whose Usage Chat records) independently of retained artifacts or Sessions. Reported counters and costs survive unusable results and subsequent artifact failures; missing telemetry remains unknown. `TaskUsageContext` carries available Agent, Project, Session, Run, Extension and group identity from Tool callers without entering Model inputs. Standalone work, including Recall embedding batches, remains globally attributable to its Model without an invented Session. The durable store and Statistics projection are owned by `usage.md` and `statistics.md`.

## Conventions

- Wire shaping belongs to per-task wire clients; add a new workflow in order: confirm the task type constant, ensure discovery produces matching capability tags, add option fields only if the UI needs them, implement service + wire client pair, add a child map.

## Constraints & Gotchas

- Task request accounting observes the execution boundaries above; Adapter-internal HTTP/OAuth/protocol repairs are not separately exposed as task attempts. Unknown media units are not converted into token counts or guessed costs, and past Task Model consumption without retained evidence cannot be reconstructed. Coverage: `tests/core/model_tasks/test_task_usage.py`, `test_live.py`, `test_image_analysis.py`, `test_image_codex_provider.py`.
- The binding/discovery layer never calls media APIs or shapes wires; execution modules resolve bindings only through `TaskModelService`, never reading `settings.json`.
- Missing targets usually mean missing credentials or stale catalogs: refresh the Model DB after configuring keys.
- Video and Music run on OpenRouter or Google (details in their child maps). Runtime registers the local STT and TTS targets from the optional speech executor's catalog and the local `text_embedding` targets from the local embedding executor's catalog. Descriptors require a live availability callback for `usable`; registration alone does not imply an executable target. Imports and preflight never load ML runtimes or weights. Covered by `test_model_tasks.py` and `test_speech_local.py`.
- In packaged releases, optional local speech and embedding dependencies belong to managed data-directory environments and child processes, never the immutable release runtime. The development-checkout setup path remains a legacy separate behavior; see `model_tasks/speech.md`.
- `audio_generation` is a capability, not a configurable binding - generic audio output must not route as TTS or Music.

## References

Read these only when your task matches - not by default.

- Fallback chain persistence, validation, retries, cooldowns or replay boundaries -> `model_tasks/fallbacks.md`
- Option schemas and their fields (`options_by`, `server_path`, Provider passthrough, `extra_options`), target listing labels and selection facts, or the `task_model.*` binding RPCs -> `model_tasks/options.md`
- STT or TTS execution, local speech engines, managed STT, or the speech endpoints -> `model_tasks/speech.md`
- Image understanding or generation execution, image wire clients, or the shared media artifact ids and files -> `model_tasks/image.md`
- Image or video per-call choices, image wires and size translation, image Settings fields, or which Models count as media targets -> `model_tasks/media-profiles.md`
- Text embedding execution, Provider embedding wires, local embedding Models, or `text_embedding` target facts -> `model_tasks/embeddings.md`
- Video generation -> `model_tasks/video.md`; music generation -> `model_tasks/music.md`
- Local engine installation (`LocalSetup`), managed environments, pinned Model files and downloads, or the generic local engine RPCs -> `model_tasks/local-engines.md`
- Live voice calls: the `live_voice` binding, call lifecycle, the call registry and owner socket, the Live Agents and their Sessions, handed-on requests and their trust rules, or the WebUI Live control -> `model_tasks/live.md`
- Live voice operator: the Live Tools (spoken app operations on Sessions, Terminals and views) or Run announcements -> `model_tasks/live-operator.md`
- Live voice provider wires: the OpenAI or xAI realtime wire, adding a Live provider, or the backend model probe -> `model_tasks/live-wires.md`
- Decision Model judgments, the stateless DecisionService and its per-item fan-out, the retired `decisions` database -> `model_tasks/decisions.md`
