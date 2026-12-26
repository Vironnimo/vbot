# Providers

`core/providers/` owns Provider configuration, credential resolution, wire policy and translation between vBot and external services or native Model harnesses.

## Overview

`ProviderRegistry` (`providers.py`) assembles immutable definitions from `resources/providers/*.json`, secret-free Custom Providers in `settings.json` under `providers.custom`, and owner-bound Extension registrations. Extension Adapters import the same contracts through `vbot_extension_sdk.providers` (authoring and compatibility in `sdk/python/README.md`).

`ProviderRuntime` (`runtime.py`) owns live Adapters, tokens, Context policy and catalog refresh coordination. It builds the configured outer Adapter for an exact Connection, supplying credentials, Model lookup, Connection mode and optional debug capture. A Provider can serve several Connections or route different Models to different wire implementations inside that Adapter. Keep protocol selection out of Runtime and Chat.

The Models domain owns catalog files, discovery and assembled Model facts (`models.md`). Providers supply discovery endpoints, normalizers and admission policy, including exact `catalog_exclusions`. Chat consumes normalized messages and outcomes. Native Task Model clients own their task-specific wires (`model_tasks.md`).

## Terms

See GLOSSARY -> Provider, Connection, Account, Model and Reasoning.

### Provider Adapter
The translator between vBot's normalized requests and responses and a Provider's wire protocols (`adapter.py`, called Adapter here). Distinct from a Provider definition and from Project Source or Channel adapters.

### Usable
A Connection enabled and credentialed for execution (`providers/connections.md` -> Enablement, credentials, and usability). Reachability alone says nothing about usability.

### Reasoning Replay
Returning a Model's earlier reasoning state in later requests of the same conversation (`providers/request-policy.md` -> Chain of Thought). Distinct from the Reasoning capability or the Chain of Thought itself.

## Defaults and concrete exceptions

Newly listed Chat Models are selectable with inferred defaults from the newest established generation of their family. Exact catalog facts and explicit corrections outrank family defaults (`providers/wire-profiles.md` -> Family defaults). Keep older behavior as concrete exceptions. Restrict admission only for known access or lifecycle problems, scoped to the affected Connection where appropriate. Unknown protocol details, a promotion or a name suffix alone establish no restriction.

## Boundaries and invariants

- `ProviderCredentialResolver` (`credentials.py`) owns enablement, Account selection and usability. Adapter creation never falls back to another Connection. An omitted Account defaults to the first usable slot on that Connection (`accounts.py` for identity). A Model may require a particular eligible Account. Catalogs and Task Model listings remain Connection-scoped. Public catalog discovery may proceed without credentials (`providers/catalog-discovery.md`).
- A wire profile resolves policy per Provider, Connection and Model from `resources/wire/<provider>.json` or a Custom Provider's Settings `wire` block over protocol defaults in `_wire_protocol_defaults.py`. Put declarative differences there, including protocol, admission, Reasoning and replay, media and parameter rules. Do not hide policy in Model metadata, Adapter fallback sets or per-Model code branches.
- Adapter code owns transport, Connection routing, catalog normalization, encoders, status classification and dynamic behavior such as per-conversation cache routing (`request_context_kwargs()`).
- Never enable Provider strict mode or rewrite the canonical Tool schema to satisfy a wire. Runtime argument validation stays authoritative. Preserve canonical Session Tool-call ids and Call/Result pairing across wire rewrites (`providers/request-policy.md` -> Tool-call terminal safety and correlation).
- Access credentials through resolvers and token getters. Rebuild authorization headers on each retry. Use shared `OAuthRequestRecovery` for token rejection (`providers/connections.md`). Keep credentials, raw auth headers, OAuth codes and Provider Account ids out of logs (`logging.md`).

## Interfaces

- For text generation, Chat streams through `core/chat/request_runner.py`. Compaction drives its own stream through Chat's accumulator (`compaction/strategies-and-checkpoints.md` -> Model call). Other text-generation callers use `core/chat/streaming.py::stream_model_response`. A completed `ProviderAdapter.send()` fallback requires a streaming refusal before any Model output (`ProviderStreamingUnsupportedError`), including a refusal already learned for that route. Adapters still implement `send()`. A new caller needs a written reason in `tests/core/chat/test_streaming.py::test_model_requests_stream_outside_the_documented_fallbacks`.
- `ProviderAdapter.normalize_response()` and `stream()` supply one canonical terminal outcome. Preserve every recognizable Tool attempt in order, including malformed attempts as correlated rejections (`normalize_tool_call_candidates()`). Never leak raw SSE events, response chunks, auth state or wire payloads to callers.
- Chat passes its live request view. Treat messages and all nested values as read-only. Make copies for wire-only changes such as id rewrites, cache markers or dropped fields. Chat renders persisted notes as System Reminders before translation (`model-communication.md`).
- `ProviderAdapter.estimate_request_input_tokens()` supplies the selected wire's footprint for output-limit clamps, Chat's pre-send guard and automatic Compaction (`providers/request-policy.md` -> Request limits and context).
- `core/providers/http.py` owns request preparation, isolated clients borrowing Runtime-owned pools, retries, errors and stream framing. A retryable `NetworkError` stays Provider-neutral. Chat owns same-Model recovery and any subsequent configured fallback (`chat/run-execution.md` -> Model and Connection resolution).

## Conventions and gotchas

Before changing or judging wire behavior, read `providers/compatibility-verification.md` and the Provider-specific reference. Label inferred defaults honestly. Claims of verified transport behavior, restrictive exceptions and narrower Reasoning Replay need controlled live evidence.

## Agent-facing text

For native history framing see `providers/claude-agent.md` -> Canonical reconstruction. The Provider adds no continuation text of its own.

## References

- Verifying a Provider/Connection/Model's live compatibility, endpoint choice, Reasoning control/replay, Tool interaction, Usage, media, sampling, Context, output limit, or error behavior -> `providers/compatibility-verification.md`
- Changing a wire profile file or a Custom Provider's `wire` block, protocol or layer resolution, family defaults, rules and admission, learned wire facts, or reported wire statuses -> `providers/wire-profiles.md`
- Changing Provider/Connection config, Custom Provider Settings, Extension Provider registration, Accounts, credentials, enablement, OAuth/device flow, tokens, Connection RPCs, or local reachability -> `providers/connections.md`
- Changing Account-specific Model access, endpoint discovery, catalog normalization, `catalog_exclusions`, connection-scoped merge, supplementary/task feeds, refresh retry behavior, or local auto-refresh -> `providers/catalog-discovery.md`
- Changing Tool schemas, id pairing, argument normalization, Adapter request/response/SSE behavior, error/retry policy, reasoning, CoT replay, media support, output/context limits, token estimation, shared task HTTP plumbing, or `core/providers/` module layout -> `providers/request-policy.md`
- Changing live subscription limits, usage fetchers/parsers, caching, timeout/fail-open behavior, usage history in `provider-usage.db`, or the `provider.usage*` RPCs -> `providers/usage.md`
- Adding a Provider, Connection variant, Adapter selector or composed inner Adapter, discovery normalizer, or Provider-specific map -> `providers/add-a-provider.md`
- Changing Claude Agent SDK auth, sessions, Tool bridging or history framing -> `providers/claude-agent.md`
- Restoring the archived Antigravity subscription Provider or interpreting old Session routes -> `providers/antigravity.md`
- Changing native Anthropic Messages -> `providers/anthropic.md`
- Changing GitHub Copilot auth, routing, policy, or catalog metadata -> `providers/github-copilot.md`
- Changing Google AI Studio discovery, errors, wire profile or Task Model wires -> `providers/google.md`
- Changing Kimi Coding Plan/Platform Connections, reasoning replay, media, or catalog behavior -> `providers/kimi.md`
- Changing MiniMax wire, reasoning, catalog, or usage parsing -> `providers/minimax.md`
- Changing Mistral request policy or catalog normalization -> `providers/mistral.md`
- Changing NVIDIA API Catalog auth, catalog filter, per-Model reasoning controls, or the `chat_template_kwargs` dialect -> `providers/nvidia.md`
- Changing Nous API-key/Portal OAuth Connections, single-use refresh, catalog policy, or request limits -> `providers/nous.md`
- Changing StepFun Direct API/Step Plan Connections, routing, request limits, or catalog policy -> `providers/stepfun.md`
- Changing Ollama native chat, local/cloud Connections, enrichment, or context enforcement -> `providers/ollama.md`
- Changing LM Studio native discovery, lazy loading, or OpenAI-compatible Chat behavior -> `providers/lmstudio.md`
- Changing OpenAI Platform or ChatGPT subscription behavior -> `providers/openai.md`
- Changing OpenCode Go's per-Model Chat/Messages/Responses/Gemini routing, WebSocket continuations or Reasoning controls -> `providers/opencode-go.md`
- Changing OpenCode Zen Connections, four-wire routing, Gemini replay/media, catalog policy, or errors -> `providers/opencode-zen.md`
- Changing OpenRouter runtime, routing, prompt caching, catalog, reasoning, or task discovery -> `providers/openrouter.md`
- Changing xAI API-key/SuperGrok auth, Responses policy, reasoning replay, media, or catalog behavior -> `providers/xai.md`
- Adding a kernel-to-Model notification channel or authoring reminder content -> `model-communication.md`
