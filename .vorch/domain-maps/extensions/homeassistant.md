# Home Assistant Extension

The first shipped **bundled extension** (`resources/extensions/homeassistant/`): four LLM-callable tools that wrap the Home Assistant REST API. Loaded out of the box; its Tools remain unavailable until a token is set.

## Overview

Lives in the install tree at `resources/extensions/homeassistant/` (`extension.py` + `extension.json`), so it is scanned as the last extension root and is default-on (see `.vorch/domain-maps/extensions.md` -> Loading and identity invariants). It is a **normal extension** after loading - its `register(api)` declares a settings schema, declares the `home_assistant` Tool Family labeled `Home Assistant`, and registers the four Tools into that family through `api.register_tool`, which the runtime's `apply_tools` folds into the same `ToolRegistry` as the built-ins (`.vorch/domain-maps/tools.md`). There is no kernel built-in anymore; `core/tools/homeassistant.py` is gone.

The four tools are **always registered** regardless of configuration. A shared readiness predicate keeps them out of the prompt, the provider definitions, and every tool picker until `HASS_TOKEN` resolves to a non-empty string; the Extensions tab then shows the extension as loaded and `ready_state="waiting"` until it does.

The bundled `home-assistant` Skill under `resources/skills/home-assistant/` is the separate deep-configuration surface. It requires the same `HASS_TOKEN`, which activation grants to the server shell, and teaches the bundled WebSocket script for Lovelace dashboard export, validation, race-safe backup/apply, creation with rollback, and allowlisted read-only registry inspection. In an SSH Session or without a shell the Agent uses the available Extension Tools and reports which steps require the server shell. It assumes the Extension connection already exists and never teaches or mutates setup. Keep ordinary entity/state/service work in the four Extension Tools; do not widen the script to bypass their validation or blocked-domain policy.

Connection diagnostics and Tool guidance name the live WebUI path: Settings -> Integrations -> Extensions.

## Interfaces

Tool names: `ha_list_entities`, `ha_get_state`, `ha_list_services`, `ha_call_service`.

Internal files: `extension.py` owns definitions, handlers and registration; `_http.py` owns the per-call `HomeAssistantClient`, HTTP/retry decisions, failure records and state reads; `_arguments.py` is the pure `argument_normalizer` per Tool (harness dialects, identifier spelling, conflict refusals); `_listing.py` renders REST payloads as text lines and ranks candidate entities for failures. The extension has no `__init__.py`: the loader imports `extension.py` as `vbot_ext.homeassistant` with the folder as its package path, so relative imports work and tests patch `_http.sleep_for_retry`.

Argument repair runs before contract validation and before any request. Identifiers are lowercased and spaces or hyphens become underscores (`Light.Living Room` -> `light.living_room`); grammar is then checked (`^[a-z][a-z0-9_]*$` for domain/service, `^[a-z_][a-z0-9_]*\.[a-z0-9_]+$` for entity ids) instead of schema patterns, which keeps request paths free of traversal. Repair never chooses a similar existing entity or service; contradictory fields refuse and identify the choice. A refusal never suggests a new service target or combining conflicting targets. Optional listing filters and service `data` treat `null`, `""` and `[]` as omitted; nonempty values of unsupported types still refuse before any request. Nested service `data` keeps its supplied keys and values except the supported target lifts. An empty `target` is a placeholder only if a valid `entity_id` or selector in `data` still targets the request. JSON-encoded target objects accept repeated identical fields and refuse conflicting duplicates before a request. Refusals start with `<tool> was not run`.

Results are compact text: `count` or `service`/`changed` fields plus a `content` body of lines, rendered verbatim by the Provider text rendering. An entity line is `entity_id: state[ unit] (Friendly Name)`.

In `code_mode`, entity lists show every match after the requested cursor. Service lists for a domain include complete descriptions, field details, valid option lists and examples. The overview, page and hint limits below apply to direct Model calls. Service execution keeps the same target readback limit in both modes.

### `ha_list_entities`

- `GET /api/states`. Optional `domain` and `area`; empty values count as omitted. Aliases `room`, `name`, `query`, `search`, `text` -> `area`. An entity id given as `domain` refuses naming the `ha_get_state` call.
- `domain` filters by id prefix; `area` is text matched case-insensitively (separators `_ - .` and spaces equivalent) against `friendly_name`, `attributes.area` and the object id. It does not read the Home Assistant area registry.
- Returns `{count, note?, content}` sorted by id. More than 100 matches without filters return per-domain counts plus a narrowing note; with a filter, pages contain up to 100 lines and a complete continuation call carrying the same filters and an exclusive entity-id cursor (`after`). No match returns `count: 0` and a note naming the closest domain or similar name words.

### `ha_get_state`

- `GET /api/states/{entity_id}`. Required `entity_id` (aliases `entity`, `entities`, `entity_ids`; a one-item list is accepted, several ids refuse). Display summary field: `entity_id`.
- Returns `{entity_id, state, attributes, last_changed, last_updated?}`; `last_updated` only when it differs from `last_changed`. The response must name the requested entity and contain a string state. Malformed state lists and service catalogs also return a format error instead of presenting empty or partial data.
- A 404 is `entity_not_found`; a value that is not an entity id is `invalid_arguments`. Both name candidate entities (exact friendly-name match, close ids, name/id containment) and, for one candidate, the exact corrected call. Candidate lookup (`GET /api/states`) runs only for name-like values; values with `/` or other path characters fail without any request.

### `ha_list_services`

- `GET /api/services`. Without `domain`: one line per domain listing service names (blocked domains read `blocked in vBot`). With `domain`: one line per service with the description's first sentence and compact fields (`*` required, number `min-max unit`, up to 8 select options when supplied as a valid list, otherwise the example or selector kind); Home Assistant's collapsible field sections are flattened; services with a response are marked. The unadvertised `service` field (or `light.turn_on` as `domain`) shows one service with field descriptions.
- Unknown domain or service is `service_not_found` naming close names and the call.

### `ha_call_service`

- `POST /api/services/{domain}/{service}`. Required `domain`, `service`; optional `entity_id` (one id, a list, or comma-separated ids; the body sends a list for several) and `data` object. Display summary fields: `domain`, `service`, `entity_id`.
- Dialects: `action` -> `service`, `service_data` -> `data`; `target` lifts `entity_id` to the field and `area_id`/`device_id`/`floor_id`/`label_id` into `data`; `data.entity_id` lifts to `entity_id` (matching duplicates accepted, different entities refuse); `light.turn_on` in either field supplies both unless the other field disagrees. A service without domain takes its entities' single domain; entities of several domains refuse, pointing at `homeassistant`.
- Returns `{service, changed, note?, response?, content?}`: the last reported state of each changed entity, with attributes named by `data` keys. For a light's `brightness_pct`, it reports the returned `brightness` and its approximate percentage (0-255 maps to 0-100%), never the requested value; missing/null brightness reads `brightness not reported`, and unusual values remain raw without a percentage. Requested entities that did not change are read back (at most 10) and listed with `[unchanged]`, with the same brightness rendering; when every explicit entity is missing and no other target, response or changed state exists, the result is `entity_not_found` with a read-only candidate lookup. Other cases retain the reported changes and response alongside the missing ids.
- Observed `unavailable`/`unknown` states, failed or malformed state reads, and targets beyond the 10-read limit add `unconfirmed` entity ids. Each has its reason in `content`; a note distinguishes service acceptance from confirmed outcome and names the state-read call before reporting success or repeating a mutation. Known changed/unchanged states remain in the same result. A failed read never triggers another service call or a claim that no entity changed; an already `off` entity stays an ordinary unchanged success.
- Home Assistant can answer an accepted service with the values from before it, because many integrations read a device back only at their next poll. `_requested.py` compares the `data` values with the reported attributes, changed or read back, allowing for device rounding: brightness, colors by hue and saturation (`rgb_color`, `hs_color`, CSS `color_name`), `xy_color`, `color_temp_kelvin`, `effect`, `source`, `*_mode` and plain numbers. An entity that reports another value is listed in `unconfirmed` and marked in `content` instead of `[unchanged]`, with a note of its own. A field without a comparable attribute never counts as a difference.
- A 400/404 answer is diagnosed through `GET /api/services`: unknown domain/service -> `service_not_found` with close names and the corrected call; otherwise the message names `ha_list_services {"domain","service"}` for the fields.
- Service responses: the exact 400 response-required refusal from Home Assistant before running a data-only service is re-sent once with `?return_response`, and the result carries `response` (cut at 16000 characters). Explicit null is preserved. A successful response that omits requested service data retains any valid state changes plus an explicit response note. The unadvertised `return_response: true` requests optional responses; a service without responses refuses it with `invalid_arguments`. This REST behavior follows Home Assistant's API source and is covered by respx tests, not verified against a live instance.
- Blocked domains: `shell_command`, `command_line`, `python_script`, `pyscript`, `hassio`, `rest_command`; refused before any request with `blocked_domain`.

## Agent-facing text

| Text | Reason |
| --- | --- |
| `List Home Assistant entity ids, states and names.` / `Large unfiltered lists show counts by domain.` / `Continue with ha_list_entities ...` | Distinguishes a per-entity listing from the domain overview. The continuation keeps filters and reaches later matching ids without inventing a room. |
| `List Home Assistant services and their fields (* required).` / `A domain such as light, or domain.service ...` | A known service needs no preliminary discovery call. A qualified name requests its detailed fields directly. |
| `Call a Home Assistant service.` / `Returns reported entity state changes and any service response.` / `Service fields such as ... or target selectors such as area_id.` | Covers actions with externally visible effects and data-returning services. Keeps room targets separate from entity ids. |
| `"area" cannot select a target.` / `Pass entity_id or use area_id, device_id, floor_id or label_id in data.` | Top-level area, room, floor and device fields and misplaced selector ids can otherwise be ignored as labels, sending a service call without its intended target. Names cannot safely stand in for ids. |
| `target is empty` / `needs a target id` / `Choose the intended target` / `keeping the target and data` | Dropping an explicit empty target produced an untargeted POST. Conflicting inputs previously suggested a broader or differently targeted service call. Invalid domain/service names direct the Agent to the catalog. |
| `received a successful HTTP status` / `Home Assistant reported no entity state changes.` / `Could not find ... after the call.` / `Check the intended effect at its destination` | An unreadable service response, an empty state list, or a missing entity after acceptance cannot establish the final effect of a service. Ambiguous effects lead to an observation of the intended target before another action. |
| `invalid target ... one intended value per field` / `omitted the requested service response` | Conflicting repeated keys in JSON text cannot select a target. After response negotiation, an accepted service with missing data must not look like a complete answer or invite an automatic retry. |
| `The bundled script runs in a shell on the vBot server.` / `In an SSH Session or a Session without a shell ...` / `In the server shell, include HASS_TOKEN ...` | The bundled script and its credential grant live on the server. In a Session with a remote or unavailable shell, the Agent can use its available Home Assistant Tools and identify any unfinished script steps. |
| `brightness=<returned value> (~<percentage>%)` for a `brightness_pct` request | F4: service inputs and state attributes use different names. Three successful brightness calls on 2026-10-18/19 returned only `on`, after which Agents confirmed the requested percentage without returned brightness evidence. |
| `brightness not reported` | F4: a missing or null state attribute cannot confirm the requested brightness; name the missing evidence instead of silently omitting it. |
| `Home Assistant accepted ... but the requested outcome is not confirmed ...` / `Check with ... before reporting success or repeating the service.` | F4: an accepted service whose target remains unavailable is not evidence that the device reached the requested state. Keeps acceptance separate from outcome and avoids blind mutation retries; an unchanged known state such as off needs no warning. |
| `<entity>: [unconfirmed: <reason>]` with failed/malformed state read, unavailable/unknown state, or `state not checked: the 10-target readback limit was reached` | F4: the 2026-11-07 code-review probe produced a successful unchanged result after GET 503/timeout; omitted targets beyond the readback limit had the same ambiguity. Preserve each target's missing evidence and the actual read failure separately from the accepted mutation. |
| `[requested <fields> not reported yet]` / `Home Assistant accepted ... but ... still reports other values than requested for ...` / `Many devices report a new value only at their next poll, so this does not mean that the call failed.` / `Do not repeat it: tell the user what was sent ...` | On 2026-12-22 a light switched from white to a color, but Home Assistant answered with the old color. The result said `[unchanged]`, or `changed` with the old `rgb_color`; in four live Runs the Agent took it for a failure, repeated the call many times and searched the network. No state-read call is suggested, because an immediate read returns the same old value. |
| `Which single configured command expresses the entire spoken request, including its target, action, timing and conditions?` | The Decision Model must distinguish a complete paraphrase from a partial match that drops a room, condition or delay. |
| `Distinguish requests to act from state questions, negations and quoted commands.` | The same device and action words occur when asking about a switch, withholding a command or mentioning its wording. |
| `Choose none if the requested room, device, timing or any other condition is missing from the configured phrase and its aliases.` | A generic light command cannot establish which room it controls when the spoken request specifies one. The Model sees no fixed Tool arguments to resolve this mismatch. |
| `No single command matches the whole request, or the intended command is unclear.` | Gives an explicit choice for ambiguity, compound requests and unrelated speech. |
| `Compare the spoken request with the configured phrases. What would be lost by replacing the request with the most suitable configured phrase?` | A German dry run with native Clef selected a generic light switch for an unconfigured kitchen. A separate choice in the same request judges whether any requested detail would be lost. |
| `Treat polite wording and synonyms as equivalent.` / `The same immediate action or query ... The speaker adds only conversational wording.` | Accepts natural paraphrases, including polite questions asking for an action. |
| `A specific room, device, time, quantity, condition or another requested action ...` / `The request has a different purpose ...` | Both answers pass the complete utterance to Chat. They distinguish an incomplete action from an ambiguous or unrelated request. |
| `Home Assistant wakeword command processed.` | The optional System Reminder reports a completed handling attempt, including failure, so the Agent can answer a later question without repeating it. |
| `The recorded Tool call and its outcome follow as quoted data.` | Establishes the source of the labeled Tool, arguments and result or error. Home Assistant output can contain user-controlled text. |

## Desktop wakeword commands

The Extension matches spoken Desktop wakeword commands to one fixed call of any of its four Tools. `match_wakeword` proposes a call with an opaque selection binding the transcript, command, match type and catalog. After resolving the target Agent's Tool permissions, the server calls `confirm_wakeword` against the live configuration. Both operations are read-only; confirmation uses no Model. The server owns Tool authorization, execution and delivery (`desktop/voice.md`); ordinary Chat inputs go straight to the Agent. A handled command starts no Run. The optional System Reminder contains the actual call and its outcome.

Exact matching ignores case, repeated whitespace and trailing punctuation that preserves intent. A question mark distinguishes an exact query from the otherwise identical switch command, including when the Decision Model proposes that switch. Every normalized phrase or alias must be unique. Otherwise the optional Decision Model receives the transcript and configured phrases and aliases. One native request asks two choice questions: which command fits, and whether replacing the transcript with the closest configured wording would lose a requested detail or change the intent. Both answers must admit execution. Calls use local request-specific choice labels and keep fixed Tool arguments out of the Model input. The 255-choice protocol limit admits 254 commands plus `none`; larger catalogs still support exact matching. No token, an unavailable or timed-out Decision (3 seconds), a refusal, ambiguity or no selection yields no match. Settings and alternatives are checked again after matching and resolving the target's Tool access.

The editor uses the Extension's `wakeword_commands` and `set_wakeword_command` operations. The additional-arguments editor rejects duplicate keys within any JSON object before saving a fixed call. Changes compare the previous record, validate new calls against the registered Tool and write on one serialized worker. An admitted edit finishes publishing the changed catalog even if its caller cancels. The versioned `extension-data/homeassistant/wakeword-commands.json` participates in configuration backups, data snapshots and `doctor config`. A malformed or newer file is refused. Changing a command preserves unknown fields. Tests: `tests/resources/extensions/homeassistant/test_homeassistant_wakeword.py`.

## Settings Schema & live reads

Declared in `register(api)` via `api.register_settings` (see `.vorch/domain-maps/extensions/management.md` -> Settings schemas and live values):

- `url` - `text`, label "Server URL", default `http://homeassistant.local:8123`. Stored in extension config.
- `token` - `secret`, label "Access token", `env_key: HASS_TOKEN`. Stored among the data-directory credentials (Secret Store, `secrets.md`), written via `extensions.set_secret`, never in `settings.json`.
- `wakeword_use_decision` and `wakeword_notify_agent` are independent live toggles for semantic recognition (default true) and delivery of a System Reminder (default false).

Connection values are read **live on every call**:

- token = `api.resolve_credential("HASS_TOKEN").strip()`.
- url = `str(api.get_config().get("url") or "").strip()` or the default, with a trailing-slash strip (`rstrip("/")`) because the URL is user-typed in the form; endpoint paths are joined with a leading `/`.

So setting/changing the token or URL through Settings -> Integrations -> Extensions takes effect on the next call with **no restart** (design decisions 3-4).

## Readiness

All four tools share `ready=lambda: bool(api.resolve_credential("HASS_TOKEN").strip())` - cheap, I/O-free, re-evaluated on every prompt/tool-definition build (`.vorch/domain-maps/tools.md` -> Readiness). Not-ready -> hidden from prompt/provider definitions/`tool.list`; a direct dispatch returns the `tool_not_ready` envelope from the registry safety net. Token appears -> the tools appear on the next build; token removed -> they disappear again.

## External Dependencies

- Home Assistant REST API at `{url}/api/` via `httpx.AsyncClient` with `Authorization: Bearer {token}`.
- Home Assistant WebSocket API at `/api/websocket` via the bundled Skill's `websockets` script (the package is imported when the first command connects, so `--help` and the offline commands start on the standard library alone). The script accepts only allowlisted raw reads; dashboard mutation goes through purpose-built commands with local validation, expected-content hashing, backup-before-save, and post-save verification.
- Credential key `HASS_TOKEN` (Long-Lived Access Token). `HASS_URL` is **retired** - no env fallback of any kind (Generation 1: app code reads only the current format). An existing `HASS_TOKEN` entry of an earlier `.env` keeps working once converted into the Secret Store.
- HTTP success requires a 2xx response. Redirects, including JSON responses from an authentication proxy, return a request failure without redirecting, retrying or starting the service readback.
- Timeout: 15s connect, 30s read/write/pool waits; no whole-request deadline. Retry: max 2 with exponential backoff + jitter. GET reads retry transport errors and the shared idempotent statuses (`core/utils/http_status.py`). A POST service call repeats only when Home Assistant cannot have run it: connect/pool errors before sending, or 429. A 5xx or a transport error after sending is never repeated; the message says the call may have run and names the read that checks it. `HomeAssistantClient` holds one call's resolved URL, token and logger; its request method is the only request helper that logs. Backoff uses shared `core.utils.retry.sleep_for_retry`; the Extension keeps its two-retry limit and mutation-safe policy.

## Error Envelopes

| Condition | Code |
|---|---|
| Unrepairable, conflicting or malformed arguments, including a value that is not an entity id | `invalid_arguments` |
| Entity missing (`ha_get_state` 404, or every requested service target missing) | `entity_not_found` |
| Unknown domain or service | `service_not_found` |
| Blocked domain | `blocked_domain` |
| Other HA HTTP error, unreachable server, non-JSON answer | `home_assistant_error` |
| Empty token at call time (handler guard) | `home_assistant_error` ("Home Assistant is not connected: ...") |

Every message names the next call or tells the Agent what to tell the user (token rejected -> Settings -> Integrations -> Extensions). Retry signalling (inside `error`): an exhausted retryable status or transport error sets `retryable=True` with `attempts_made`; other failures set `retryable=False`. The registry's dispatch-time safety net returns `tool_not_ready` when the predicate is false at call time.

## Constraints & Gotchas

- `entity_id`, `domain`, and `service` are grammar-checked after spelling repair and before URL construction - prevents path traversal; the `ha_call_service` domain blocklist stops code-execution / SSRF domains.
- Dispatch contract validation rejects wrong types before the handler and handles unknown keys by the shared rule (`tools.md` -> Unknown fields): a switch such as `force` refuses the call, an inert label runs with a note. The handlers do not re-check unknown fields. The runtime does not assume the Provider enforced JSON Schema.
- Never pick an entity: name-like or missing references fail with candidates; one candidate is offered as a corrected call, not executed. Several candidates are listed for the Agent to choose.
- Request failures redact the bearer value before including server or transport details in logs and Tool errors.
- The handler guard (empty token -> `home_assistant_error`) is defense in depth behind the dispatch-time readiness check; it fires without attempting any request.
- Tests live in `tests/resources/extensions/homeassistant/`: `test_homeassistant_registration.py` (registration/live configuration), `test_homeassistant_entities.py`, `test_homeassistant_services.py` (dialects, conflicts, candidates, responses), and `test_homeassistant_retry.py` (repeat safety and failure messages), loaded through the real bundled root and dispatched through production contracts; `scripts/provider_probe/workflow_ha_tolerance.py` replays Provider-shaped calls against isolated HTTP.
- Bundled Skill and script tests live at `tests/resources/skills/test_home_assistant_skill.py`; they verify the requirement metadata, WebSocket URL derivation, dashboard validation, dry-run behavior, race rejection, backup/verification, and create rollback without touching a live Home Assistant instance.
