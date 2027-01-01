# Provider traces

`core/debug/recorder.py` owns Provider capture. The shared shape below also applies to traces that Model Probe writes directly. Store, retention and permissions are in `debug/trace-store.md`.

## Trace shape

A published trace records UTC completion time and duration. Readers must tolerate unavailable durations and status codes. Keep the request and response nested because the index extracts their fields.

```jsonc
{
  "trace_id": "uuid4-hex",
  "type": "provider_request",      // or "model_probe"
  "timestamp": "ISO-8601 UTC",
  "duration_ms": 1234,
  "context": {                     // nullable for provider_request, omitted by model_probe
    "run_id": "...", "agent_id": "...", "session_id": "...",
    "connection_id": "...", "iteration_number": 1, "streaming": true
  },
  "provider_id": "...",
  "model_id": "...",               // empty for model_probe
  "request":  { "method": "POST", "url": "...", "headers": {}, "body": "..." },
  "response": { "status_code": 200, "headers": {}, "body": "..." },  // null without a response head
  "error":    { "type": "...", "message": "..." }   // only for a recorded failure
}
```

The metadata index contains only `trace_id`, `type`, `timestamp`, `provider_id`, `model_id`, `method`, `url`, `status_code` and `duration_ms`. A successful status alone cannot tell whether a stream completed.

## Capture lifecycle

- With Debug Mode enabled, each Adapter gets a fresh `ProviderDebugRecorder` and store. Only the Adapter base class implements `set_debug_context`. Isolated `analyze_image` requests set complete context before sending and reuse the parent Iteration without advancing it.
- The recorder holds the current `DebugContext`. `begin_capture` snapshots it for one exchange, redacts URL and headers, and retains immutable request bytes. Retries and overlapping requests use separate buffers. `finalize()` fixes timestamp, duration and received body once and sends decoding, assembly and writing to the trace worker.
- `build_async_client` adds its capture transport only when supplied a recorder. Apply headers per request. Capture streamed uploads, including multipart, as the transport consumes them. Tee response bytes as they arrive to preserve back-pressure. Keep SSE framing and partial responses together in `response.body`. The Adapter's stream implementation needs no capture code. `tests/core/providers/test_http.py` guards upload timing, intact bytes and separate retry traces.
- OpenAI and OpenCode Go Responses WebSockets bypass HTTP capture. Each `response.create` exchange records `WEBSOCKET`, the sent text before permessage-deflate, upgrade status and headers even on reused sockets, and each received frame followed by LF. Join repeated response header values with `, ` so multiple `Set-Cookie` headers cannot break an exchange. See `core/providers/_responses_websocket.py` and the exchange assertion in `tests/core/providers/test_openai_websocket.py`.
- Standalone wire verification isolates its trace directory per invocation (`providers/compatibility-verification.md` -> Existing local probes).

## Encoding and limits

Retain decoded header text including non-ASCII values. Only `Content-Encoding` selects a decoder. Keep that header while undoing gzip or zstd on requests (`providers/request-policy.md` -> HTTP, retry, and streaming) and using httpx response decoding, including gzip and deflate. Unsupported encodings or failed decompression leave bytes as received. Decode body bytes as UTF-8 with replacement. Empty recorder bodies become null. Preserve the text without parsing or re-serializing it.

`ProviderTaskClient.from_runtime` obtains a fresh recorder from `Runtime.provider_debug_recorder` only with debug context. Image generation, video and music pass `task_debug_context` for Tool requests in a Run, with Run, Agent, Session, Iteration 0 and `streaming=true` for music. Standalone work such as indexing cannot displace those traces.

A recorder without a limit retains complete bodies. Task clients use `TASK_TRACE_BODY_LIMIT` (64 KiB) per request and response. For a complete compressed body, apply the limit after decoding. Streamed uploads and responses keep at most the wire prefix as chunks arrive. If cut there, skip decompression. Append `[N more bytes not recorded]` with the omitted byte count.

## Redaction

URL userinfo (the username/password or token before `@` in the authority) is replaced as a whole with a URL-encoded `[REDACTED]`, retaining the host and port. This applies even when the URL has no query. Query parameter names are decoded for matching only. Redaction preserves the order of repeated parameters and the original encoding of unrelated values.

Before writing, `ProviderDebugRecorder` omits any Account suffix from `context.connection_id`. Provider traces and speech recordings keep the error type but replace HTTP protocol diagnostics with `[REDACTED]` because they can quote whole headers. The same placeholder covers errors whose message cannot be formatted. For the same reason, the `model_probe` RPC reports only the exception type for HTTP protocol errors. The Provider capture path and `model_probe` share structured redaction of request and response headers and URL query parameters. Names are split on dashes, underscores and dots, case-insensitively. Any whole word in `{authorization, apikey, token, secret, key, password, credential, account, organization, cookie}` replaces the value with `[REDACTED]`. This covers `proxy-authorization`, `x-api-key`, `chatgpt-account-id`, `set-cookie` and `account_id`, while `donkey` and `accounting` stay intact. Unparseable URLs are redacted in full. The HTTP transport records the lower-cased names from httpx. Redaction leaves body text untouched, subject to the capture limits above. The UI warns that bodies persist locally.

## Model Probe

A preview counts Models only for a successful HTTP 200 response containing a bare array or a list in `data` or `models`. A missing list, an unreadable body or a rejected request yields a preview error. The raw response remains available.

`debug.model_probe` in `server/rpc/debug_methods.py` uses the same primary discovery request as `model.refresh_db` (Connection, credential and `build_discovery_request`, see `providers/catalog-discovery.md`). A missing effective `models_endpoint` is a domain error. The probe uses a raw HTTP client, decodes the response and builds its preview off the Event Loop. Google preview ids and display names come from its Adapter before task filtering. Local and Cloud Ollama previews use their shared tags identity (`model` then `name`) without enrichment. Entries lacking an identity contribute to the raw total but take no Ollama preview slot. Model Probe waits for the save before returning the preview. A failed save returns a null trace id. Only successful publication signals a trace invalidation.
