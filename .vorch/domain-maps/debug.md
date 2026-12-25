# Debug

Captures Provider wire exchanges and original speech uploads with their outcomes for local inspection, and probes Provider model endpoints. Off by default.

## Overview

`core/debug/` owns trace storage (`store.py`), structured secret redaction (`redaction.py`), the recorder capturing provider wire traffic exactly as it crosses the socket (`recorder.py`), speech recordings (`speech.py`) and the owner-only file modes of the Debug tree (`_privacy.py`). Enabled via `settings.json` (`debug.enabled`, read when an Adapter or Task client obtains its recorder; the INFO line a toggle logs is owned by `settings.md`). All Provider traffic feeds one canonical recorder contract: HTTP capture happens inside a debug-aware client built by the shared Provider HTTP factory, and OpenAI and OpenCode Go also support Responses WebSocket streaming - each `response.create` exchange opens its own capture because those frames never pass through httpx.

Traces are local-only JSON files under `<data_dir>/artifacts/debug/traces/` plus a metadata-only `index.json` for listing without reading bodies (placement owned by Storage; schema/redaction/retention/authorization owned here). Retention caps file count at `debug.trace_limit` (default 50, max 500), pruning oldest after each write. The domain does **not** normalize or interpret captured bodies - it only undoes HTTP `Content-Encoding` for supported request and response encodings; redaction applies to structured metadata and HTTP protocol diagnostics.

A capture retains decoded header text, including non-ASCII values. It uses only Content-Encoding to select a body decoder. Limited captures also apply their byte limit after decoding a complete compressed body.

The trace worker reads the current retention limit before each publication, including a capture from an Adapter that predates a Settings update. Standalone wire verification owns an isolated trace directory per invocation (`providers/compatibility-verification.md` -> Existing local probes).

## Trace contract (hard)

Every store operation runs on one dedicated trace thread (the `debug-traces` `OrderedWorker`, `runtime/workers.md`) in submission order, never on the Event Loop. A capture is handed off without waiting, and a read or clear queued later observes it, so a listing refreshed after a terminal Run includes that Run's traces. At most `MAX_PENDING_CAPTURES` (32) captures wait; a further one is dropped with a WARNING. Runtime shutdown awaits `drain_debug_traces()`. An unreadable or malformed index refuses saves and empties listings; explicit clear remains available (atomic writes, index cache, orphan cleanup and retention order: `debug/trace-store.md`).


```jsonc
{
  "trace_id": "uuid4-hex",
  "type": "provider_request",      // or "model_probe"
  "timestamp": "ISO-8601 UTC",
  "duration_ms": 1234,             // null until completion
  "context": {                     // provider_request only
    "run_id", "agent_id", "session_id",
    "connection_id", "iteration_number", "streaming"
  },
  "provider_id": "...",
  "model_id": "...",               // provider_request only
  "request":  { "method", "url", "headers", "body" },
  "response": { "status_code", "headers", "body" },
  "error":    { "type", "message" }   // present only on failure
}
```

- Bodies are the **raw** wire payloads as text - no parsing, re-serialization, or normalized view. The one transformation: a body is recorded with its `Content-Encoding` undone - a response body as httpx decodes it for the Adapter (gzip, deflate, and whatever else the installed httpx decodes), a request body when vBot sent it with gzip or zstd (`providers/request-policy.md` -> HTTP, retry, and streaming); the `content-encoding` header stays in the trace, and an unsupported encoding or undecodable bytes keep the body as received. The transport still tees the undecoded bytes, and the decoding runs on the trace thread. Streaming HTTP aggregates the complete transport body including SSE framing; WebSocket calls record method `WEBSOCKET`, upgrade status and headers (a repeated name, such as chatgpt.com's several `Set-Cookie` headers, joins its values with `, `; a capture must never fail the exchange), the sent `response.create` text (before permessage-deflate), and newline-joined received frames. A socket kept open between Runs repeats its upgrade status and headers in each exchange's trace. Successful streams are **not** split into per-event records. `model_probe` traces omit context and carry empty model id. The index entry holds only `{trace_id, type, timestamp, provider_id, model_id, method, url, status_code, duration_ms}`.

### Redaction

URL userinfo (the username/password or token before `@` in the authority) is replaced as a whole with a URL-encoded `[REDACTED]`, retaining the host and port. This applies even when the URL has no query. Query parameter names are decoded for matching only. Redaction preserves the order of repeated parameters and the original encoding of unrelated values.

Before writing, `ProviderDebugRecorder` omits any Account suffix from `context.connection_id`. Provider traces and speech recordings keep the error type but replace HTTP protocol diagnostics with `[REDACTED]` because they can quote whole headers. The same placeholder covers errors whose message cannot be formatted. For the same reason, the `model_probe` RPC reports only the exception type for HTTP protocol errors. The Provider capture path and `model_probe` share structured redaction of request and response headers and URL query parameters. Names are split on dashes, underscores and dots, case-insensitively. Any whole word in `{authorization, apikey, token, secret, key, password, credential, account, organization, cookie}` replaces the value with `[REDACTED]`. This covers `proxy-authorization`, `x-api-key`, `chatgpt-account-id`, `set-cookie` and `account_id`, while `donkey` and `accounting` stay intact. Unparseable URLs are redacted in full. HTTP header names record as httpx lower-cases them. Bodies stay verbatim (the UI warns they persist locally in full).

## Interfaces

- `DebugTraceStore(data_dir, trace_limit)`: save (writes file, updates index, prunes - index reads method/url/status from inside the request/response objects, so flattening writers break the index), list newest-first, full get validating canonical lowercase uuid4 hex **before any filesystem access**, clear-all. Each exists as a blocking method (`save_trace`, `get_traces`, `get_trace`, `clear_all`) and as an Event-Loop-safe `*_async` twin the `debug.*` and `settings.get` RPCs use; `save_trace_in_background(trace_id, build_trace)` hands a capture off and returns `False` when the backlog is full. Status and Settings use `count_traces_async()` on the same ordered worker to count the index without sorting or copying its entries. The Debug RPCs also offload Settings reads, response decoding and Model Probe preview parsing.
- `ProviderDebugRecorder(store)` holds one shared `DebugContext`; transports drive it via `begin_capture(method/url/headers/body)` which redacts request URL+headers, retains immutable raw request bytes, and returns a **fresh per-request capture** teeing the response until `finalize()` - concurrent/retried calls never share buffers. `finalize()` fixes duration, timestamp and received body, then hands request/response body decoding, trace building and writing to the trace thread: the Provider call never decodes the captured request body or waits for the durable write.
- `build_async_client(...)` is the single HTTP client factory: with a recorder its transport wraps capture (teeing streaming bytes into the aggregate body). Multipart and other streamed uploads are captured as the transport consumes them, without reading ahead or changing sent bytes; bounded task traces retain only their request prefix. Without a recorder it returns a plain client. There is no per-client headers argument. Coverage: `tests/core/providers/test_http.py`.
- Adapter contract: `set_debug_context` is base-class only (subclasses never override); HTTP-only adapters add no capture code, while stateful non-HTTP transports must feed the same recorder explicitly. Isolated `analyze_image` subrequests set the complete context immediately before send, reusing the parent Iteration without advancing it.
- Lifecycle: Runtime builds a fresh recorder + store **per adapter construction**, reading settings live - toggling Debug Mode takes effect on the next adapter construction rather than mutating an active Run's transport.
- Task requests: `ProviderTaskClient.from_runtime(..., debug_context=...)` asks `Runtime.provider_debug_recorder(body_limit=TASK_TRACE_BODY_LIMIT)` for a fresh recorder per client. Image, video and music services pass a context only for Tool calls made in a Run (`task_debug_context`: Run/Agent/Session, Iteration `0`; music `streaming=true`), so standalone work such as indexing never crowds Run traces out of the store. `ProviderDebugRecorder(store, body_limit=None)` keeps whole bodies; with a limit (64 KiB for task clients) it keeps the first bytes of each request and response body and appends `[N more bytes not recorded]`; a cut response body is stored as received, without undoing its `Content-Encoding`.
- RPCs: `debug.status` and `debug.trace_clear` are always available (so users can clean up after disabling); listing/getting gate on enabled. `model_probe` sends the same discovery request as `model.refresh_db` (Connection, credential and `build_discovery_request`: `providers/catalog-discovery.md`) over a deliberately raw client, stores its own trace, and never mutates the catalog. A failed save returns a null trace id alongside the preview. Google preview ids and display names come from its Adapter before task filtering. A Connection without an effective `models_endpoint` is a domain error. Trace-list freshness rides the event bus via `resource_changed(kind: "debug_traces")` on terminal Runs, probes, and clears - DebugView has no manual refresh.


## Speech recognition recordings

`core/debug/speech.py` owns `SpeechDebugStore`, separate from the Provider trace format and its retention. Runtime injects it into `SpeechService`; admission checks Debug Mode off the Event Loop before transcription, and completion hands original upload bytes plus timestamp, duration and transcript or error to the same ordered Debug worker. Capture is best-effort, with at most four pending hand-offs, and cannot change transcription results. A queued save rechecks Debug Mode: disabling capture also drops unfinished captures that have not been published.

Storage, limits, inspection and cleanup: `debug/speech-recordings.md`.

## Conventions & Gotchas

- Capture is best-effort and must never affect results: redaction/persistence/transport failures log warn and swallow so the Provider call still returns.
- The trace shape above is a hard contract: writers and readers use exactly these field names, nested as shown.
- HTTP capture lives only in the client factory/transport - never reintroduce per-adapter capture blocks; non-HTTP transports capture at their wire-exchange boundary under the same contract.
- Streaming capture tees bytes without buffering the whole stream first (latency/back-pressure); aggregation happens from already-tee-captured bytes, never inside adapter `stream()` implementations.
- Chat traces are not size-truncated - `trace_limit` caps count, not bytes; only task-client traces cut bodies (above). Trace data never crosses chat/SSE/WebSocket boundaries; only `debug.*` RPCs reach it. Debug context stays out of `**kwargs` and provider-bound bodies.
- Multi-endpoint providers (e.g. GitHub Copilot) trace for free through factory-built clients; a provider constructing a raw client silently escapes tracing - the sanctioned exception is `model_probe` writing its own trace with the same redaction helpers.

## References

Read these only when your task matches - not by default.

- Changing Settings -> Debug (`DebugView.svelte`, `components/debug/`, `lib/debugView.js`) -> `debug/webui-inspection.md`
- Changing how traces are written, cached, pruned or cleared, or the Debug tree's file modes (`store.py`, `_privacy.py`) -> `debug/trace-store.md`
- Changing speech recording storage, `debug.speech_recording_limit`, the speech RPCs or the audio route -> `debug/speech-recordings.md`
- Using or changing the worker pools and the `debug-traces` `OrderedWorker` -> `runtime/workers.md`
