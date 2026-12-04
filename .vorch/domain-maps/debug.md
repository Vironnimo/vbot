# Debug

Captures Provider wire exchanges and original speech uploads with their outcomes for local inspection, and probes Provider model endpoints. Off by default.

## Overview

`core/debug/` owns trace storage, structured secret redaction, and the recorder capturing provider wire traffic exactly as it crosses the socket. Enabled via `settings.json` (`debug.enabled`, read when an Adapter or Task client obtains its recorder; the INFO line a toggle logs is owned by `settings.md`). All Provider traffic feeds one canonical recorder contract: HTTP capture happens inside a debug-aware client built by the shared Provider HTTP factory, and the sanctioned non-HTTP exception is OpenAI Subscription WebSocket streaming - each `response.create` exchange opens its own capture because those frames never pass through httpx.

Traces are local-only JSON files under `<data_dir>/artifacts/debug/traces/` plus a metadata-only `index.json` for listing without reading bodies (placement owned by Storage; schema/redaction/retention/authorization owned here). Retention caps file count at `debug.trace_limit` (default 50, max 500), pruning oldest after each write. The domain does **not** normalize or interpret captured bodies - it only undoes a response's HTTP `Content-Encoding`; secret redaction applies to headers, URL userinfo, and query parameters only.

A capture retains decoded header text, including non-ASCII values. It uses only Content-Encoding to select a body decoder.

The trace worker reads the current retention limit before each publication, including a capture from an Adapter that predates a Settings update. Standalone wire verification owns an isolated trace directory per invocation (`providers/compatibility-verification.md` -> Existing local probes).

## Trace contract (hard)

Trace files and the index use atomic replacement; a save replaces each lone UTF-16 surrogate with U+FFFD, since a Provider's JSON can decode to one that UTF-8 cannot write. Every store operation in the process, across adapter instances, runs on one dedicated trace thread (the `debug-traces` `OrderedWorker`, `runtime/workers.md`) in submission order, never on the Event Loop (a save fsyncs two files: seconds on a busy disk). A capture is handed off without waiting; a read or clear queued later observes it, so a listing refreshed after a terminal Run includes that Run's traces. At most `MAX_PENDING_CAPTURES` (32) handed-off captures wait at once; a further capture is dropped with a WARNING. Runtime shutdown awaits `drain_debug_traces()`. Index publication precedes pruning. An unreadable or malformed index refuses saves before any cleanup; listings remain empty until it is readable and valid again, and explicit clear remains available. After a failed write, cleanup runs only when the index can still be read and validated: previously published captures stay protected, and an uncertain new capture stays until the next successful save can classify it. The trace thread keeps the index in memory once read (one process-wide copy per index path) and reads the file again only when its stamp `(mtime_ns, size, inode)` changed, as when another writer replaced it, or after a failed save. The first save after each such read removes orphan captures and trace temporary files left by interrupted writes before adding another capture; a missing index starts a new catalog. Retention deletes exactly the pruned captures once the index is published. Trace files and the index are compact JSON; no reader depends on their layout. Clear removes the owned trace tree, including nested leftovers, without following directory links.

A failed retention deletion invalidates the cached catalog, so the next save reconciles the leftover capture against the published index and retries its cleanup.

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

- Bodies are the **raw** wire payloads as text - no parsing, re-serialization, or normalized view. The one transformation: a body is recorded with its `Content-Encoding` undone - a response body as httpx decodes it for the Adapter (gzip, deflate, and whatever else the installed httpx decodes), a request body when vBot sent it zstd-compressed (Codex SSE, `providers/openai.md`); the `content-encoding` header stays in the trace, and an unsupported encoding or undecodable bytes keep the body as received. The transport still tees the undecoded bytes, and the decoding runs on the trace thread. Streaming HTTP aggregates the complete transport body including SSE framing; WebSocket calls record method `WEBSOCKET`, upgrade status and headers (a repeated name, such as chatgpt.com's several `Set-Cookie` headers, joins its values with `, `; a capture must never fail the exchange), the sent `response.create` text (before permessage-deflate), and newline-joined received frames. A socket kept open between Runs repeats its upgrade status and headers in each exchange's trace. Successful streams are **not** split into per-event records. `model_probe` traces omit context and carry empty model id. The index entry holds only `{trace_id, type, timestamp, provider_id, model_id, method, url, status_code, duration_ms}`.

### Redaction

URL userinfo (the username/password or token before `@` in the authority) is replaced as a whole with a URL-encoded `[REDACTED]`, retaining the host and port. This applies even when the URL has no query.

Applied before disk, **structured only** - on request and response header and query-parameter *names*, never body content: names matching exactly `authorization`/`x-api-key` (lower-cased) or containing a whole split-on-dash/underscore/dot word from the credential words `{token, secret, key, password, credential}` or the identifying words `{account, organization, cookie}` redact to `[REDACTED]` (`x-api-key`, `x_token_header`, `api-secret`, `auth.token`, `chatgpt-account-id`, `openai-organization`, `cookie`, `set-cookie`, and an `account_id` query parameter match; `donkey` and `accounting` do not). The identifying words keep Provider Account ids and session cookies out of traces. Unparseable URLs are redacted in full because their query cannot be checked safely. The Provider capture path and `model_probe` share these helpers. Bodies stay verbatim (the UI warns they persist locally in full). Header keys record as httpx lower-cases them.

## Interfaces

- `DebugTraceStore(data_dir, trace_limit)`: save (writes file, updates index, prunes - index reads method/url/status from inside the request/response objects, so flattening writers break the index), list newest-first, full get validating canonical lowercase uuid4 hex **before any filesystem access**, clear-all. Each exists as a blocking method (`save_trace`, `get_traces`, `get_trace`, `clear_all`) and as an Event-Loop-safe `*_async` twin the `debug.*` and `settings.get` RPCs use; `save_trace_in_background(trace_id, build_trace)` hands a capture off and returns `False` when the backlog is full. Status and Settings use `count_traces_async()` on the same ordered worker to count the index without sorting or copying its entries. The Debug RPCs also offload Settings reads, response decoding and Model Probe preview parsing.
- `ProviderDebugRecorder(store)` holds one shared `DebugContext`; transports drive it via `begin_capture(method/url/headers/body)` which redacts request URL+headers, retains immutable raw request bytes, and returns a **fresh per-request capture** teeing the response until `finalize()` - concurrent/retried calls never share buffers. `finalize()` fixes duration, timestamp and received body, then hands request/response body decoding, trace building and writing to the trace thread: the Provider call never decodes the captured request body or waits for the durable write.
- `build_async_client(...)` is the single HTTP client factory: with a recorder its transport wraps capture (teeing streaming bytes into the aggregate body). Multipart and other streamed uploads are captured as the transport consumes them, without reading ahead or changing sent bytes; bounded task traces retain only their request prefix. Without a recorder it returns a plain client. There is no per-client headers argument. Coverage: `tests/core/providers/test_http.py`.
- Adapter contract: `set_debug_context` is base-class only (subclasses never override); HTTP-only adapters add no capture code, while stateful non-HTTP transports must feed the same recorder explicitly. Isolated `analyze_image` subrequests set the complete context immediately before send, reusing the parent Iteration without advancing it.
- Lifecycle: Runtime builds a fresh recorder + store **per adapter construction**, reading settings live - toggling Debug Mode takes effect on the next adapter construction rather than mutating an active Run's transport.
- Task requests: `ProviderTaskClient.from_runtime(..., debug_context=...)` asks `Runtime.provider_debug_recorder(body_limit=TASK_TRACE_BODY_LIMIT)` for a fresh recorder per client. Image, video and music services pass a context only for Tool calls made in a Run (`task_debug_context`: Run/Agent/Session, Iteration `0`; music `streaming=true`), so standalone work such as indexing never crowds Run traces out of the store. `ProviderDebugRecorder(store, body_limit=None)` keeps whole bodies; with a limit (64 KiB for task clients) it keeps the first bytes of each request and response body and appends `[N more bytes not recorded]`; a cut response body is stored as received, without undoing its `Content-Encoding`.
- RPCs: `debug.status` and `debug.trace_clear` are always available (so users can clean up after disabling); listing/getting gate on enabled. `model_probe` sends the same discovery request as `model.refresh_db` (Connection, credential and `build_discovery_request`: `providers/catalog-discovery.md`) over a deliberately raw client, stores its own trace, and never mutates the catalog. A Connection without an effective `models_endpoint` is a domain error. Trace-list freshness rides the event bus via `resource_changed(kind: "debug_traces")` on terminal Runs, probes, and clears - DebugView has no manual refresh.

On POSIX the Debug tree uses owner-only directories. New traces, index files, audio and metadata are created with owner-only file modes before content is written. Runtime startup tightens retained ordinary files and directories even with capture disabled, without following links or changing shared hardlinks.

## Speech recognition recordings

`core/debug/speech.py` owns `SpeechDebugStore`, separate from the Provider trace format and its retention. Runtime injects it into `SpeechService`; admission checks Debug Mode off the Event Loop before transcription, and completion hands original upload bytes plus timestamp, duration and transcript or error to the same ordered Debug worker. Capture is best-effort, with at most four pending hand-offs, and cannot change transcription results. A queued save rechecks Debug Mode: disabling capture also drops unfinished captures that have not been published.

Recordings persist under `<data_dir>/artifacts/debug/speech/` as exclusively claimed audio/metadata pairs. The retained audio is the exact input to `SpeechService`, before any Provider-specific conversion; it covers Desktop Voice, Dictation, Chat microphone and other STT callers, including local engines. `debug.speech_recording_limit` is independent of `debug.trace_limit`: 10 by default, editable from 1 to 500. Saves prune oldest-first; reducing the limit applies immediately through the shared Runtime Settings coordinator. Disabling Debug leaves published recordings intact. Clear remains allowed while disabled; list and audio reads require Debug Mode. Like the existing traces, this diagnostic data stays outside data snapshots and configuration backups (`json-documents.md` -> Outside the contract).

The store serializes reads, writes, pruning and clears with Provider traces, so a listing triggered after a transcription observes its queued capture. Inspection lists the readable metadata and logs the number of skipped recordings. Publication and pruning require every sidecar to be readable. Explicit clear removes owned files without following links. Empty reserved sidecars and orphan audio from interrupted publication are removed by the next successful sweep. Binary audio travels only through `GET /api/debug/speech/{recording_id}/audio`, with access guarding, live Debug authorization and `Cache-Control: no-store`; listing and clearing use `debug.speech_list` / `debug.speech_clear`. Neither Debug content nor audio enters app-wide events.

An error writing speech metadata retires an empty reservation and its audio. If the metadata reached publication or cannot be checked, cleanup leaves the pair for the ordered store to reconcile.

## Conventions & Gotchas

- Capture is best-effort and must never affect results: redaction/persistence/transport failures log warn and swallow so the Provider call still returns.
- The trace shape above is a hard contract - a previous drift (nested write vs flat read) produced empty detail panes; both sides use exactly these field names.
- HTTP capture lives only in the client factory/transport - never reintroduce per-adapter capture blocks; non-HTTP transports capture at their wire-exchange boundary under the same contract.
- Streaming capture tees bytes without buffering the whole stream first (latency/back-pressure); aggregation happens from already-tee-captured bytes, never inside adapter `stream()` implementations.
- Chat traces are not size-truncated - `trace_limit` caps count, not bytes; only task-client traces cut bodies (above). Trace data never crosses chat/SSE/WebSocket boundaries; only `debug.*` RPCs reach it. Debug context stays out of `**kwargs` and provider-bound bodies.
- Multi-endpoint providers (e.g. GitHub Copilot) trace for free through factory-built clients; a provider constructing a raw client silently escapes tracing - the sanctioned exception is `model_probe` writing its own trace with the same redaction helpers.

## References

Read these only when your task matches - not by default.

- Changing Settings -> Debug (`DebugView.svelte`, `components/debug/`, `lib/debugView.js`) -> `debug/webui-inspection.md`
- Using or changing the worker pools and the `debug-traces` `OrderedWorker` -> `runtime/workers.md`
