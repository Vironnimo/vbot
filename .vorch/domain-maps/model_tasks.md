# Task Models

`core/model_tasks/` owns specialized Task Model bindings, target discovery and execution.

## Overview

- `TaskModelService` (`model_tasks.py`) owns target identity, discovery, Settings validation and backend option schemas. It never calls media APIs or shapes requests.
- Per-task services own execution, results and wire clients. They resolve bindings through `TaskModelService`, never by reading `settings.json`. `TaskBindingResolver` in `task_execution.py` owns shared option resolution, retries, cooldowns and replay safety. Task services retain control of their wires and Usage.
- Runtime wires the service after Providers, Models, credentials and Storage, then injects it into execution services. Provider-backed clients share `ProviderTaskClient` (`providers/request-policy.md` -> Provider-backed task clients). Local targets bypass Provider catalogs and credentials and require explicit registration with `LocalTaskTargetRegistry`.

## Data Model

Settings store a primary target with options per task under `model_tasks`, plus an ordered fallback chain with independent options. Embeddings use no alternate Model chain. Recall can degrade to keyword search. `_binding_config.py` defines the stored fallback entries shared by all Settings surfaces (`model_tasks/fallbacks.md`).

Provider targets use `<provider>/<model>::<connection-local-id>[:<account-id>]`. A trailing Account pins credentials. Listings stay at Connection level and use the local Connection id. The parser also accepts a Provider-prefixed Connection suffix. Preserve accepted spellings on disk. Compare parsed identity with `task_model_targets_equal` in Task Model, section and path updates so equivalent spellings retain options. Local targets use `local/<id>` without `/` or `::` in the id.

## Contracts

- `binding_for(task_type)` returns the primary binding with its fallback entries or raises on an unsupported or unconfigured task. Validate changed entries against the resolved target schema on every Settings surface. An unchanged stale primary must not block repairing its fallback chain.
- Target discovery expands matching Models from `ModelRegistry.query()` only over usable, Model-allowed Connections. `model_supports_task` interprets capabilities, including media exceptions. Decisions additionally require a native wire route. Accessors select descriptor ids, never labels. They render backend option schemas based on `capabilities.task_options` (`models.md`) or local descriptors.
- `binding_is_usable` accepts a task type or a binding snapshot. It succeeds if any entry passes live target and option checks, including availability for local execution. Task services may require stronger wire checks before exposing a feature (`model_tasks/image.md` -> Image Understanding).
- Saving or listing a target cannot authorize a later request. The resolver calls `validate_execution_target` on the exact binding snapshot before building options or clients. Recheck the Model capability, Connection allowlist and current credentials, including Account access. Local executors own their availability and errors.
- Use `TaskBindingResolver.resolve_async` and `ProviderTaskClient.from_runtime_async` to keep Settings and credential reads on bounded workers. Network calls and live callbacks stay on the Event Loop.
- Binding mutations through `task_model.*` follow `settings.update` under the Settings mutation lock and invoke `Runtime.apply_settings_change` so live consumers follow the change (`model_tasks/options.md` -> Binding RPCs).
- Shared artifact handling lives in `artifacts.py`. Image, video and music write into caller-owned directories chosen by their Tools. Admitted writes settle before cancellation (`model_tasks/image.md` -> Generated Files).

Runtime injects the canonical `UsageRecorder` into every task service. `TaskUsage` (`task_execution.py`) tracks each task-client POST attempt, local inference, image-understanding Adapter request and Live voice call. Polling can enrich an attempt. Adapter-internal HTTP, OAuth and protocol repairs do not count separately. Chat accounts for Runs of the Live backend Agent.

Reported counters and costs survive unusable results, artifact failures and Session deletion. Leave missing telemetry unknown. For a single request, reconcile cache and Reasoning subsets against input and output after resolving prompt/completion aliases and combining wire and result telemetry. Do not infer contradictions across Live turns or repaired attempts with partial measurements. `TaskUsageContext` carries available Agent, Project, Session, Run, Extension and group identity without entering Model inputs. Standalone work such as Recall embedding batches remains attributable to its Model without inventing a Session. Persistence belongs to `usage.md`, reporting to `statistics.md`.

## Conventions

Register new tasks in `constants.SUPPORTED_TASK_TYPES` and link their task references here. Keep result types independent of service imports and public exports lazy so the standalone speech worker can import its engine in isolation.

## Constraints & Gotchas

- A missing Provider target can mean missing credentials or a stale catalog. Refresh the Model DB after configuring keys.
- Registration does not make a local target executable. Its descriptor needs a live availability check. Imports and preflight must not load ML runtimes or weights. Ready local targets run offline.
- Generic `audio_generation` is a capability only. Do not route it as TTS or Music.

## References

Read these only when your task matches - not by default.

- Binding persistence, target equality, fallback validation, retries, cooldowns or replay boundaries -> `model_tasks/fallbacks.md`
- Option schemas and their fields (`options_by`, `server_path`, Provider passthrough, `extra_options`), target eligibility, Account selection, labels and selection facts, or the `task_model.*` binding RPCs -> `model_tasks/options.md`
- STT or TTS execution, local speech engines, managed STT, or the speech endpoints -> `model_tasks/speech.md`
- Image understanding eligibility or execution, image generation, image wire clients, or the shared media artifact ids and files -> `model_tasks/image.md`
- Image or video per-call choices, image wires and size translation, image Settings fields, or which Models count as media targets -> `model_tasks/media-profiles.md`
- Text embedding execution, Provider embedding wires, local embedding Models, or `text_embedding` target facts -> `model_tasks/embeddings.md`
- Video generation -> `model_tasks/video.md`; music generation -> `model_tasks/music.md`
- Local target registration, package isolation, engine installation (`LocalSetup`), managed environments, pinned Model files and downloads, or the generic local engine RPCs -> `model_tasks/local-engines.md`
- Live voice calls: the `live_voice` binding, call lifecycle, the call registry and owner socket, the Live Agents and their Sessions, handed-on requests and their trust rules, or the WebUI Live control -> `model_tasks/live.md`
- Live voice operator: the Live Tools (spoken app operations on Sessions, Terminals and views) or Run announcements -> `model_tasks/live-operator.md`
- Live voice provider wires: the OpenAI, xAI or Google realtime wire, adding a Live provider, or the backend model probe -> `model_tasks/live-wires.md`
- Decision Model judgments, the stateless DecisionService and its per-item fan-out, the retired `decisions` database -> `model_tasks/decisions.md`
- Choosing how a Task result reaches the Agent in Chat -> `model-communication.md`
