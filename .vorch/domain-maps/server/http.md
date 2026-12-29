# Server HTTP requests and responses

`server/app.py` owns HTTP RPC. `_speech_routes.py` owns speech progress and playback streams and disconnect cancellation. `_upload_routes.py` serves attachment and Skill archive transfers. Both use `_request_bodies.py` for bounded ingress. Task input submission and status (`_direct_inputs.py`, `automation/triggers.md`) and Cron webhooks (`POST /api/hooks/<job id>` and its base URL in `_cron_webhooks.py`, `automation/cron-webhooks.md`) have their own secrets and limits.

## Ingress

- Check the route's media type before dispatch. RPC accepts only `application/json` (415 otherwise). Shared JSON readers enforce the limit on both declared length and actual bytes as they arrive, including when the length is absent. Invalid or negative lengths fail with 400, overflow with 413. Malformed JSON, undecodable bytes, non-finite numbers (including overflowing exponents) and excessive nesting are invalid input. RPC reports a decode failure as `invalid_request`.
- Enforce multipart body and per-file limits while parsing, before spooling excess bytes, even without `Content-Length`. A missing file fails with 422. An invalid closing boundary after a file fails with 400 even if the parser returned completed parts. Each transfer owns its spool worker for disk I/O and multi-chunk assembly. Close unclaimed spools on every exit including truncation and cancellation (`tests/server/test_attachment_endpoints.py`).

## RPC answers

- `rpc/error_mapping.py` converts typed missing resources to `<resource>_not_found`. A missing Agent or Project from resolution has the same code as a direct lookup. Other `AgentResolutionError` failures, such as no usable Model or an unavailable temporary Session, remain `domain_error`. Skill handlers use `agent_not_found` for unknown owner, receiver or scope Agents and `skill_not_found` for an unknown or unowned Skill (`tests/server/rpc/test_address_resolution_errors.py`, `test_skill_methods.py`).
- Supply `RpcError(..., data=...)` only for a refusal with structured facts an Accessor can present, such as `session_in_use`, archive conflicts (`archive/rpcs.md`) or a picker failure's `data.reason` (`server/path-pickers.md`).
- Negotiate gzip or zstd before dispatch. When every representation is refused, return an empty 406 without running the method. Use `Vary: Accept-Encoding`. Compression starts at 2 KiB unless the caller excludes identity. `app.py::_rpc_response` binds capabilities to the caller, encodes JSON as FastAPI would and applies compression in one bounded `rpc-response` worker hop. Lone surrogates become U+FFFD instead of losing the response. Other buffered responses through `_response_encoding.py::encoded_response` offload compression from 16 KiB (`tests/server/test_app_http.py`).

## File responses

Use `_file_routes.py::RangedFileResponse` for path-based file responses. It shares byte-range handling with verified file transfers. Positions are ASCII decimals. Malformed or descending ranges invalidate the request (400). A valid list keeps only satisfiable members and returns 416 if none remain. An overlong suffix returns the entire nonempty file as 206, even beyond Python's integer digit limit. WebUI assets apply cache preconditions before range selection.

## Projection and publication

Use bounded workers for history, prompts, catalogs and statistics. Prompt editor reads, writes and projections share a single worker (`rpc/operations_methods.py`) to preserve serialization. Skill scans and persistence run off the Event Loop, with registry invalidation and publication back on the loop. For management reads that race writes, see `server/mutation-locks.md`.
