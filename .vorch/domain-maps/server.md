# Server

`server/` owns transport, process startup and optional WebUI hosting. `app.py` assembles the FastAPI app and its lifespan. Business rules and domain validation stay with the core owners. Coordinate across domains only where a public operation requires it.

## Transport contracts

- `POST /api/rpc` accepts `application/json` with `{method, params?}`. An RPC answer is `{ok:true,result}` or `{ok:false,error:{code,message,data?}}`. Clients branch on stable codes, never message text. Optional `data` supplies structured facts for an Accessor's own wording. HTTP refusals before dispatch can lack an RPC envelope. Unexpected dispatch failures reach HTTP as a generic 500 `internal_error` envelope, without exception details (`server/http.md`).
- `GET /api/runs/{id}/events` streams one Run over SSE, including deltas. The shared `/ws` socket carries only server push (lifecycle summaries, reconnect state, presence, `resource_changed`). Never accept commands there or bridge SSE-only deltas. Replay is process-local and bounded. A finished Run retains only its settled ending. Earlier content comes from live delivery or durable Session history (`server/events-and-reconnect.md`).
- Logs (`/ws/logs`), Terminals (`/ws/terminals/{id}`) and native execution have dedicated sockets (`logs.md`, `server/events-and-reconnect.md`, `computers.md`). Attachments, images, speech and Skill archives travel by dedicated HTTP routes. `_media_transfers.py` binds media recovery tickets to the caller and retains results. Browser retries follow `webui/chat.md` -> Browser media transfers. Signed file URLs, previews and Extension pages use `server/browser-capabilities.md`.
- `GET /health` returning HTTP 200 with body exactly `{"status":"ok"}` identifies a vBot listener to CLI and Desktop. Never expose the private, per-process shutdown credential there, in RPC, logs or other responses. `server/main.py` owns the single INFO start and stop lines and the failure statuses on which supervisors must suppress restart (`server/process-lifecycle.md`).

## Source routing

Register handlers through the tables in `server/rpc/methods.py`. `server/rpc/_contracts/` owns parameter contracts and Service exposure. RPC and Service calls share the field gate (`extensions/host.md`), while owners validate domain semantics. Map typed domain errors in `rpc/error_mapping.py`. A bare `KeyError` is unexpected.

`rpc/dispatcher.py::dispatch_method` measures registered methods as `rpc.<method>` (`performance.md`) and rejects unknown names before measurement. `dispatch_rpc` logs refusals at WARNING with registered names or fixed unknown/invalid categories. For `domain_error` with an explicit `VBotError` cause, it records the exception type and keeps the message and data out of the log. Suppress owner-logged errors via `_OWNER_LOGGED_ERROR_CODES` (`settings_conflict`). A `routine` refusal logs at DEBUG, as for path pickers. Unexpected failures log a traceback and propagate internally.

Feature contracts outside this map include `archive/rpcs.md`, `automation/librarian.md`, `secrets.md` (credentials and Agent Secrets) and `tools/portal.md`. For Models and routing see `model_methods.py`, for Task Models and local speech `task_model_methods.py`. `connection_methods.py` handles Connection and Provider credential mutations. ProviderRuntime owns refresh policy and tasks (`providers/catalog-discovery.md`).

## Invariants & conventions

- The access guard (`access.md`) checks admission and Host before the server's browser-origin guard (`_origins.py`), both before HTTP and WebSocket routing. Origin-less clients are valid. Reject foreign, malformed and duplicate origins before routing. CORS headers cannot stop simple requests. Opaque origins require a narrow read-only exception (`server/browser-capabilities.md`). Reserve every new server route under a server namespace or the public WebUI shell can claim it (`access.md` -> Constraints & Gotchas).
- Project public Run and history payloads through `rpc/payloads.py`. Recursively strip private fields including `reasoning_meta` and raw `output_files`. File delivery rewrites references in content as signed URLs. Keep credentials and opaque metadata out of public projections and logs. Ordinary history filters internal notes but retains visible errors, checkpoints, summaries and dividers per the Chat contract.
- Session creation is explicit. A busy send uses the shared Queue. Sessions owns ordinary input receipts and persistent history. Preserve parsed addresses through invalidation (`server/chat-rpcs.md`).
- Use `rpc/_mutations.py` to serialize writes through persistence, refresh and publication. Cancellation while waiting starts nothing. An admitted mutation settles before cancellation propagates. Agent lifecycle and Agent-referencing Skill mutations must also serialize with core reference changes. Check lock order and scope in `server/mutation-locks.md`. Runtime decides live Settings effects. Publish invalidations from the owner's result.
- Keep slow work on named bounded pools so projections cannot stall live streams or occupy the default executor. Publish live registries on the Event Loop. `ServerEventBus.publish` accepts calls from any thread and marshals them to its loop. Bridges need no thread hop of their own.

## Constraints & Gotchas

The HTTP stack is optional. App construction reports missing dependencies (`_http_dependencies.py`). Runtime stubs must supply the services the server reads directly. Never construct fallback services.

## References

Read when the task matches.

- HTTP ingress limits, upload spools, speech streaming, Task inputs, Cron webhooks and their base URL, JSON negotiation, compression, typed RPC errors or worker projections including the Prompt editor and Skills -> `server/http.md`
- Changing Settings, Connection, Task Model, Extension, Skill or Agent RPC serialization, lock order or cancellation settlement -> `server/mutation-locks.md`
- Shared `/ws` events, reconnect/epoch replay, presence, `resource_changed`, serialized publication and callback read leases, Run bridging, SSE replay, WebSocket send/receive pumps, log-socket handoff -> `server/events-and-reconnect.md`
- Native `/ws/computers` command connection -> `computers.md`
- App-state wiring, `server/main.py` startup or shutdown, uvicorn options, the `create_app` hooks, the start or stop line, exit statuses, the control route, record or claim, the restart callback, or `application.update_*` -> `server/process-lifecycle.md`
- Origin checks, WebUI hosting and static file safety, `/api/files/`, Tool media projection, Agent widgets, website previews, Extension page routes and streams, the opaque-origin exceptions, or `/api/oauth/callback` -> `server/browser-capabilities.md`
- Chat submission, editing, retry, history, timeline, search, Queue, work state and Working Project resolution -> `server/chat-rpcs.md`
- `session.*`, `agent.*`, `tool.list` or `learning.*` RPCs -> `server/session-agent-rpcs.md`
- `filesystem.*`, `files.list` or `core/utils/directory_listing.py` -> `server/path-pickers.md`
- background activity (`activity.*`, `server/activity.py`), `data_store.*`, `recall.*`, statistics RPCs or the update check (`application.update_status`, `server/update_availability.py`) -> `server/operator-surfaces.md`
- Live RPCs, socket and call registry -> `model_tasks/live.md`; Live Tools, Run feed and `chat.run_result` -> `model_tasks/live-operator.md`; Desktop wakeword RPC -> `desktop/voice.md`
- External history reads, imports and continuation -> `external-history.md`
- Admission, route classes or Host rules -> `access.md`
- Accessor sign-in, Devices or pairing -> `access/accessor-contracts.md`
- Adding blocking work or settling cancellation across workers -> `runtime/workers.md`
