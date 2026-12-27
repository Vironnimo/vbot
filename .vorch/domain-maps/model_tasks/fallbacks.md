# Task Model Fallbacks

Binding persistence and recovery for configured Task Model chains.

## Binding format

Bindings persist under `model_tasks` keyed by task type: non-empty `target` + options object, with an optional ordered `fallbacks` list of up to eight `{target, options}` entries. Each entry owns its options; duplicate targets (including equivalent Connection spellings) and nested chains are refused. `text_embedding` has no Model fallbacks: Recall degrades to keyword search. Omitting `fallbacks` inherits the chain; `[]` clears it. The Generation 1 shape preserves unknown fields on retained entries by parsed target identity, including any pinned Account, across equivalent Connection spellings and reordering. Public updates are sparse (options-only updates keep the existing target; empty target removes; Storage drops the section when empty); validation runs on each changed complete resulting binding before persistence; unchanged bindings are no-ops even if live catalog changes have made their options stale; editing any retained primary or fallback drops unchanged option names removed from its schema, while changed unknown names and invalid values still fail. A fallback-only edit leaves the primary options untouched so a missing primary can be repaired. A new target starts options at `{}` rather than inheriting incompatible ones. Settings' JSON equality distinguishes booleans from numbers, including stale options. All Settings surfaces persist the result of Task Model preparation. A changed fallback is validated independently of its unchanged siblings.

In sparse Task Model and Settings section updates, choosing an existing fallback as primary promotes that exact route, including its options unless replaced. The inherited chain keeps all other routes in order, without adding the former primary. An explicit fallback list must already exclude the new primary.

## Execution recovery

Preflight and execution validate each candidate's effective options against its current schema. Removed option names and fields hidden for the selected backend or engine are inert. An active option whose selected value disappeared (for example a TTS voice) makes that candidate unavailable before any request, so a valid fallback can run.

A Session Video attempt seals when the Provider accepts its job. A definitive terminal failure can free that attempt for a configured fallback. Retrieval failures keep the original job and never create another (`model_tasks/video.md`).

`TaskBindingResolver.execute` owns configured-chain recovery in `task_execution.py`. Each operation snapshots the chain, resolves each candidate with its own options on bounded workers, and keeps Provider wires and Usage in the task service. With no fallback configured, the existing single-target request/retry policy stays intact. Chain attempts suppress nested HTTP retries with `caller_owns_retries`. On a Provider failure, the reported attempt count includes failed Provider attempts across candidates. A fallback skipped during resolution or because it cannot honor per-call choices neither counts as another attempt nor replaces the last execution error. Speech and Live startup permit two attempts before another candidate, three on the last; other tasks permit three/four. Retry starts, including the wait and fresh binding resolution, must fit a 15-second speech/Live or 60-second other-task recovery window; this does not shorten a running request's timeout. Rate limits switch immediately while another candidate follows; a non-retryable 429 (an exhausted quota, such as Google's zero or daily quota) switches without retrying the same candidate. Cancellation, invalid inputs, unexpected failures, refusals and ambiguous outcomes never replay. A `TaskCandidateMismatchError` skips a target that cannot honor per-call choices before sending, without marking it unhealthy.

A failed route cools down for 15 minutes, doubling to one hour after further failures, with a two-attempt probe after expiry. Success clears it even when the route ran alone while fallbacks were disabled. Route identity includes task, target/Connection/Account and options. State is process-local and bounded. If all routes cool down, one probe uses the first suitable route due back among those whose explicit Provider wait has elapsed. A failed preflight or an incompatible per-call choice does not consume this probe. A Provider wait applies across requests, even while a retry sleeps. If every route is still blocked, execution reports the shortest remaining wait with zero attempts. Preflight can still describe the target. Selection never rewrites Settings. TTS seals an attempt before delivering its first non-empty audio chunk; a Live call seals after its wire opens. Video/Music/image ambiguous-outcome errors retain their existing no-resubmission boundary. Decision items fall back independently using the call's snapshotted native profiles/options, never replaying completed siblings.

Ready candidates that all fail local resolution or reject the requested choices do not rule out the single cooldown probe. A real execution failure on a ready route does. Image generation also checks source-image and option compatibility locally before reporting a blocked route's wait, without opening files or sending a request.

## Agent-facing text

| Text | Reason |
|---|---|
| `Nothing was sent.` | A request blocked by a wait on every route made no new attempt. This matters before retrying paid generation. |
| `Requests are limited for another ...` | Name the remaining wait without inviting an immediate repeat. Media Tools already supply their own guidance for rate limits. |

## Coverage

`tests/core/model_tasks/test_task_execution.py`, `test_model_tasks.py`, `test_speech.py`, and `test_live.py` cover recovery, validation, partial audio and startup. Settings round trips are covered by `tests/core/storage/test_storage_settings_sections.py`; the Settings editor by `webui/src/components/__tests__/SettingsSpecializedModelsPanel.test.js`.
