# MiniMax Provider

MiniMax owns three Connections behind one Adapter: global and China API/Token Plan keys use OpenAI-compatible Chat Completions, while browser login uses MiniMax's Anthropic-compatible Messages endpoint.

## Interfaces

- Provider config: `resources/providers/minimax.json`
- Adapter selector: `minimax`
- Adapter class: `MiniMaxAdapter`
- Global key Connection: `minimax:api-key`, `https://api.minimax.io/v1`, `MINIMAX_API_KEY`
- China key Connection: `minimax:api-key-cn`, `https://api.minimaxi.com/v1`, `MINIMAX_CN_API_KEY`
- Subscription Connection: `minimax:subscription`, `https://api.minimax.io/anthropic/v1`, MiniMax OAuth tokens
- Key Connections call `POST /chat/completions` and discover through `GET /models`; the subscription Connection calls `POST /messages` and discovers through `GET /models` on its Messages base.
- Durable shipped model facts and Connection restrictions live in `resources/models/minimax.overrides.json`; a credentialed refresh may additionally publish `resources/models/minimax.json`.

## Wire Contract

- Global/China Chat requests use MiniMax's OpenAI-compatible `/v1/chat/completions` API with `Authorization: Bearer <key>`. Pay-as-you-go and Token Plan keys use the matching key Connection.
- Browser-login requests use `/anthropic/v1/messages` with `Authorization: Bearer <OAuth access token>`. An inner `AnthropicCompatibleAdapter` that shares the outer Adapter's HTTP client and wire-profile binding reuses Messages Tool, streaming, signed-thinking replay, Usage, and prompt-cache mechanics. `resources/wire/minimax.json` selects the `messages` protocol for the `subscription` Connection and there drops Claude-specific thinking/effort controls (dialect `none`), sets prompt-cache breakpoints, and declares no media.
- The Messages wire and explicit older M2/M3 profiles retain `temperature` in `(0, 1]`. New Chat Models infer the current documented `[0, 2]` range. Parameter rules reject non-finite and out-of-range values locally before network I/O.

## Models And Discovery

- MiniMax's model listings are sparse and require credentials, so `minimax.overrides.json` makes the documented roster selectable before the first refresh and wins over whatever a refresh discovers, so bundled and refreshed records agree.
- The override records describe M2.x as text-input chat models with 204,800 token context windows, tools, and `reasoning_split`.
- `MiniMax-M3` has a 1,000,000 token context window, text/image/video input metadata, tools, `stream_options`, `reasoning_split`, MiniMax `thinking`, and an `on_off` reasoning control.
- `MiniMax-M3.1-Flash` is bundled for the direct-key Connections (2026-10-19). Its canonical join supplies Context 1,000,000, text/image/video inputs, Tools, the `low/medium/high/xhigh/max` ladder, and USD-per-million prices (input 0.15, output 0.60, Cache Read 0.015). The hand layer adds mandatory Reasoning, documented request parameters and the recommended 131,072 output allowance. These are documented facts, not live direct-key or browser-login verification: [Chat reference](https://platform.minimax.io/docs/api-reference/text-chat-openai) and [pricing](https://platform.minimax.io/docs/pricing/overview), read 2026-10-19.
- Unknown MiniMax model ids fall back to generic OpenAI-compatible normalization instead of being dropped.
- The bundled subscription Connection exposes only `MiniMax-M2.7` and `MiniMax-M2.7-highspeed`; M3, M3.1 Flash and older M2.x releases remain direct-key only in vBot. MiniMax's current Anthropic-compatible API documentation lists M3 and M3.1-Flash-Preview too (read 2026-10-15), but API support does not establish this browser-login subscription's entitlement.
- Known MiniMax entries carry an output ceiling (`max_output_tokens`) set to MiniMax's **recommended** allowance, not its hard max: M2.x = 65,536, M3/M3.1 Flash = 131,072 (override records; the file's `_comment` keeps the rationale). MiniMax publishes both a recommended and a hard-max value per model (M2.x hard max 204,800 - which equals the context window; M3/M3.1 Flash hard max 524,288); vBot pins the recommended value because the M2.x hard max equals the context window, so defaulting the output allowance to it would collide with any non-trivial prompt and 400. A caller can still request more explicitly (up to the hard max). Source: https://platform.minimax.io/docs/api-reference/text-chat-openai.
- Runtime effect: the shared OpenAI-compatible base defaults the output allowance to this ceiling when the caller sends no explicit output limit (see `providers/request-policy.md` -> Request limits and context), so a MiniMax turn is no longer capped at the flat 8,192 `minimax.json` config default - reasoning models truncated there because the split thinking trace counts toward the same allowance.

## Reasoning

- New direct Chat Models infer the latest documented generation, `MiniMax-M3.1-Flash-Preview`: `reasoning_effort: low|medium|high|xhigh|max`, off degrades to the lowest effort, and no selected effort leaves the Provider default alone. Exact catalog ladders win over this fallback floor. The [official Chat reference](https://platform.minimax.io/docs/api-reference/text-chat-openai), read 2026-10-15, documents mandatory thinking and a separate `reasoning_content` response by default. This is an inferred default, not a live verification or a claim of account access; no Model entry, sibling limits, price, or verification is copied.
- The Chat Completions protocol removes caller-supplied generic reasoning keys before its resolved dialect renders the controls. Explicit older-generation rules retain the established M2/M3 behavior; the subscription Messages dialect remains `none`.
- For `MiniMax-M3` on the key Connections, `ReasoningWire.plan()` (see `providers/request-policy.md` -> Reasoning intent) classifies the selection and the `minimax_thinking` dialect maps it onto MiniMax's binary toggle: an active effort (incl. `budget`/`on` - M3 has no native token budget) -> `thinking: {type: adaptive}`, `none`/off -> `thinking: {type: disabled}`, no effort selected -> reason-by-default (no `thinking` key).
- Known M2.x Models use the `minimax_split` dialect: `thinking` is dropped (those models reason by default).
- For the explicit M2/M3 profiles, the adapter defaults `reasoning_split: true` whenever reasoning is active (M2.x always; M3 unless thinking is disabled), retaining their established `reasoning_details` capture and replay. A caller-set `reasoning_split` is left alone; catalog reasoning-unsupported strips it. New Models use the current separately returned trace by default; the shared codec captures readable `reasoning_content` as well as opaque `reasoning_details` when present.
- Non-streaming responses with `reasoning_details` expose their text as visible `reasoning` while preserving the original details in `reasoning_meta`.
- Reasoning replay inherits the shared `full_history` default for known and unknown Models unless an explicit top-level override narrows it, on key Connections with the inherited `meta_preferred` fidelity, so the OpenAI wire replays captured `reasoning_details` without duplicating the visible plaintext; on the subscription Connection with the Messages default `meta_only`, so the Messages wire round-trips complete signed `thinking` blocks. `MiniMaxAdapter.estimate_request_input_tokens()` estimates the rendering of the wire the profile selects, so the subscription's output allowance and Context budget count exactly the Messages request (since 2026-10-03; before, the Chat Completions rendering was counted, which over-counted readable reasoning). **Neither path has been probed against the live MiniMax API in this environment**; wire behavior is pinned by unit tests and live verification remains deferred in `.vorch/FLAGGED.md`.

## Subscription OAuth

- MiniMax's browser login is a provider-specific Device Flow selected by `oauth.device_flow: "minimax_oauth"`: authorization posts PKCE S256 plus state to `/oauth/code`, validates the echoed state, then polls `/oauth/token` with the `user_code` grant and verifier.
- MiniMax's `expired_in` is ambiguous in practice: it may be TTL seconds or an absolute Unix-millisecond timestamp. `resolve_minimax_oauth_expiry()` handles both for initial exchange and refresh.
- Access tokens are refreshed through the standard `refresh_token` grant on every request when expiring; the refresh POST is never replayed automatically. A terminal refresh failure deletes the dead MiniMax token so subsequent requests require reconnect instead of replaying a rotated/revoked refresh token; transient Provider failures retain it.
- PKCE verifiers stay in `DeviceFlowEngine` memory, keyed by Provider/Connection/Account/user code, and are removed on completion, cancellation, supersession, or engine close.

## Usage Probe (`token_plan/remains`)

The MiniMax usage fetcher in `core/providers/usage.py` (see `providers/usage.md`). **Blind, best-effort** - implemented from openclaw's verified field names, not yet live-verified (no credentials in this environment):

- `GET <connection.base_url>/token_plan/remains` on `minimax:api-key`, with `Authorization: Bearer <api key>`.
- Expected body: `model_remains[]`. The fetcher picks the first chat entry with a positive total and a remaining count whose `model_name` starts `minimax-m` case-insensitively, derives `used_percent = (total - remaining) / total`, then projects the interval label and reset time from known candidate fields.
- A body that is not a usable `model_remains` list, or has no qualifying chat model, produces snapshot error "Unsupported response shape", never a crash.
- **Caveat:** MiniMax misnames "usage" vs "remaining"; the remaining-count key is an
  assumption pinned only by unit tests until live-verified - flagged in `.vorch/FLAGGED.md`.

## Constraints & Gotchas

- The wire profile selects the wire: `resources/wire/minimax.json` sets the `messages` protocol for the `subscription` Connection, and `MiniMaxAdapter` routes a request to its inner Messages Adapter when the resolved profile's protocol is `messages`. Do not route the subscription through OpenAI Chat or direct keys through the subscription's bearer-Messages profile without live evidence.
- New direct Chat Models send one output allowance as the current `max_completion_tokens` field, collapsing aliases to the smallest requested limit. Explicit older M2/M3 profiles and the Messages subscription retain their established `max_tokens` behavior. These field choices do not invent an output ceiling for a new Model.
- vBot declares its Messages route text-only (`media.types: []` on the Messages protocol) and degrades media before the wire. That is a local profile restriction, not the endpoint's documented capability: MiniMax documents image and video blocks for M3 and M3.1-Flash-Preview on its [Anthropic-compatible API](https://platform.minimax.io/docs/api-reference/text-anthropic-api) (read 2026-10-15); M2.x accepts text and Tool blocks only. Changing the subscription profile still requires evidence for that exact Connection (`compatibility-verification.md`).
- Durable MiniMax catalog facts belong in `minimax.overrides.json`, never in hand edits to generated `resources/models/minimax.json`.
