# Debug

Debug Mode captures Provider exchanges and original speech uploads with their outcomes for inspection. It also lets an operator probe a Connection's Model catalog endpoint. Capture is off by default.

## Overview

`core/debug/` owns the two capture formats, redaction, storage, privacy and retention. Storage owns the local paths on the server under `<data_dir>/artifacts/debug/`. Settings owns `debug.enabled` and logging a toggle at INFO. Runtime protects retained artifacts on startup even when capture is disabled. Keep the Debug tree private to its owner on POSIX.

Both stores use one process-wide `debug-traces` ordered worker. Automatic Provider and speech captures queue their writes without waiting for publication. Reads and clears queued later observe earlier submissions across store instances. Runtime drains the worker at shutdown. Keep disk I/O, Settings reads for the Debug RPCs and body decoding off the Event Loop.

## Trace contract (hard)

- Capture is best-effort. Diagnostic failures and a full backlog must leave the original Provider or speech outcome intact. Warn when a capture is dropped. Never change bytes or read ahead for inspection.
- Runtime reads Debug Mode when constructing an Adapter or a participating Task client. Enabling or disabling capture affects the next construction. Active transports keep their recorder. The store checks the current retention limit at publication.
- Use `core/providers/http.py`'s `build_async_client` for all Adapter HTTP traffic. It installs capture at the transport with a recorder. A bare HTTP client silently escapes tracing. Other transports such as Responses WebSocket must feed the same recorder at the exchange boundary. Model Probe uses a separate raw client and stores its own redacted trace without changing the Model catalog.
- Each attempt has its own capture. A trace represents one request and one response, including aggregate streaming text. Keep the nested shape in `debug/provider-traces.md` for both readers and writers. The store indexes metadata only.
- `debug.trace_limit` caps the number of traces. Traces of Slow requests (`performance.md` -> Terms) stay in addition to it (`debug/trace-store.md` -> Slow requests). Chat bodies are retained in full. Task clients trace requests made with Run context and cap each body separately.

## Privacy and access

`core/debug/redaction.py` protects structured credentials and identifiers in headers and URLs. The recorder removes private Account suffixes from Connection ids. Protocol diagnostics can quote credentials, so Provider traces and speech recordings preserve the exception type and redact those messages. **Body text is unredacted** and may contain user content or secrets. Keep debug context out of Provider-bound arguments and bodies.

`server/rpc/debug_methods.py` gates trace and speech listings, trace detail and Model Probe on Debug Mode. Status and explicit clearing remain available while disabled, even when the index cannot be read. Only `debug.*` RPCs expose Provider trace data. Keep diagnostics out of Chat, SSE and WebSocket payloads. The event bus signals invalidation with `resource_changed(kind: "debug_traces")`.

## Speech recognition recordings

Runtime injects `SpeechDebugStore` into `SpeechService`. Speech has independent retention and checks Debug Mode both before transcription and before publication. A queued capture can therefore be dropped after a toggle. Retained audio uses a separately guarded HTTP route with live authorization.

## References

- Changing Provider capture, trace shape, body limits, redaction rules, Model Probe or a transport that supplies traces -> `debug/provider-traces.md`
- Changing how traces are written, counted, cached, pruned or cleared, or the Debug tree's file modes (`store.py`, `_privacy.py`) -> `debug/trace-store.md`
- Changing speech capture (`speech.py`), `debug.speech_recording_limit`, speech RPCs or the audio route -> `debug/speech-recordings.md`
- Changing Settings -> Debug, inspection, invalidations or export -> `debug/webui-inspection.md`
- Using or changing worker pools or the shared `debug-traces` ordered worker -> `runtime/workers.md`
