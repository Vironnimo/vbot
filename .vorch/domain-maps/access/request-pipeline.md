# Access: request pipeline

The access guard's per-request rules in detail: peer and transport checks, forwarding headers, Host names, credentials, live connections, response headers, the exempt routes and the refusal reasons. Order and invariants: `access.md` -> Request pipeline. Client-visible refusal codes: `access/accessor-contracts.md` -> Errors and refusals.

## Route classes

`_rules.classify_route` sorts every request, failing closed: `exempt` (no Bearer/cookie required; Exempt routes below), `shell` (the public WebUI shell: any GET/HEAD outside the server namespaces `/api`, `/ws`, `/_vbot`, `/auth`, `/health`) or `protected` (everything else, every WebSocket).

## Peer and transport

Rate limits, refusal logs and a Device's last client use the effective client. A refusal by `_rules.inspect_request` answers 403 `access_denied` (WebSocket close 4403):

- `local`/`lan`: any proxy or CDN header (`_PROXY_HEADERS`: `Forwarded`, `Via`, `X-Real-IP`, `X-Client-IP`, `X-Cluster-Client-IP`, `X-Original-Forwarded-For`, `True-Client-IP`, `CF-Connecting-IP`, `Fastly-Client-IP`, and every `X-Forwarded-*`) refuses the request (`proxy_headers`): a proxy in front means the request may come from anywhere. A peer outside the admitted networks is refused (`peer_not_admitted`).
- `authenticated`: forwarding headers count only when the direct peer is a trusted proxy. The effective client is the rightmost `X-Forwarded-For` entry that is not a trusted proxy (entries with a port are accepted; a missing chain, a chain containing only trusted proxies, or any non-address entry refuses, `invalid_forwarded_for`); the rightmost `X-Forwarded-Proto` must be `https` (for a WebSocket also `wss`). A direct peer needs HTTPS unless it is loopback (`insecure`).
- uvicorn runs with `proxy_headers=False`. After validating a trusted proxy, the guard passes its secure scheme (`https` or `wss`) to downstream routes and Origin checks. Redirects and capability CSPs therefore use the browser-facing scheme.
- Portal listeners (`server/portals.py`, `tools/portal.md`) apply these peer, transport and Host rules through `AccessService.inspect`. They authenticate using the Portal capability and track Device requests through the shared `LiveConnections` owner.
- Host name, in every mode (`HostPolicy`, against DNS rebinding): the `Host` must be an IP address or one of the server's names: `localhost`, this computer's host name, fully qualified name, short name and `<short>.local` (`machine_host_names`), the bind host, the public URL's host and each `--allow-host`. Anything else, or several `Host` headers, answers 403 `access_denied` "Access denied: unknown host name" (`host_not_allowed`; the log shows the Host). A request without `Host` passes.

## Server hosts

`AccessService.server_hosts()` (blocking) returns what reaches this server besides loopback, for the Permission Rules (`BoundaryContext.own_hosts`, `permissions.md`): empty while it listens on loopback only, else the `HostPolicy` names plus every interface address (`psutil`, the host name's addresses), read again at most once a minute. The server lifecycle (`server/_app_lifecycle.py`) hands it to the Runtime with the port (`Runtime.set_server_port(port, own_hosts=...)`); only a restricted boundary build calls it. In `lan` a restricted Agent would otherwise reach the credential-free API through this computer's LAN address.

## Credential

`AccessService.authenticate`: `Authorization: Bearer` wins over the `__Host-vbot_device` cookie; a second `Authorization` header, another scheme, or more than one device cookie value is malformed (those cookies are not cleared: one of them may be valid). A `vbl_` token is checked against this start's local token, and only from a direct loopback peer; a `vbt_` token through the device store (in memory, constant-time hash comparison). In `local`/`lan` a refused credential still yields `open`; in `authenticated` it is logged, counted per effective client, and a dead cookie is cleared (`Max-Age=0`), unless the response sets a new device cookie itself (a ticket redemption or a browser's pairing claim). A well-formed `vbt_` token that an unavailable device store cannot check is neither accepted nor refused (`access.md` -> Invariants).

For capability routes in `authenticated` mode, `FileDelivery.access_claims` verifies the signed recipient and any capability-specific request-admission deadline, then `AccessService.principal_for_capability` resolves that issuer. The issuer becomes this request's principal regardless of any cookie or Bearer token. An internal unsigned-for-recipient reference, invalid/expired capability or revoked/expired issuer returns 404; an unavailable Device store returns 503. Another Device's credential cannot revive a capability. File and preview token projection belongs to `server/browser-capabilities.md`.

Android token admission requires `authenticated` mode, secure transport and a Bearer header. A WebView uses its own browser Device (`access/accessor-contracts.md`).

## Principal

The guard writes `scope["vbot.principal"]`. HTTP RPC binds it through `bound_principal` only for the dispatching task (`access.md` -> Interfaces).

`server/access/_principal.py`: `host` (the local access token), `device` (a paired Device) or `open` (a request admitted in `local`/`lan` without a valid credential). A capability request in `authenticated` mode acts for its signed issuer (above); there an exempt request without a valid credential, and every Cron webhook or Task input request, has no principal (`None`). Logs, a Device's `approved_by` and a ticket's issuer name a principal by its `actor`: the device id, `host` or `open`.

SSH target selection follows the access mode. A host token, a paired Device, or an admitted client in local or LAN mode can select a working directory. In-process service calls carry no operator authority. The CLI marks requests made on behalf of a Run with `X-VBot-Agent-CLI`; a marked request may not select an SSH target, including when the CLI carries the host credential. The marker only removes authority. Anyone admitted as an operator can make their own unmarked request under the same access mode. Restricted Tools block direct access to the server API through its own network addresses.

## Live connections

Every request of a Device registers in `LiveConnections` at entry, including requests admitted by its capability. Revoking or expiring the Device cancels all its other request tasks: body reads and mutation-admission waits stop before dispatch, WebSockets close with 4401 `Device signed out`, and SSE streams end, and both listeners abort the individual HTTP transport if a download still owes bytes from its declared content length. Owners settle already-admitted durable mutations before propagating cancellation; a response not yet started becomes 401 `auth_required` "Device signed out". The request that revokes still answers (`devices.logout`). An Extension Run capability's existing deadline limits new request admission; it does not interrupt an already-admitted stream, which remains subject to issuer revocation. Ordinary file, preview and page grants last for the process and their issuing Device; there is no additional wall-clock deadline.

A WebSocket close counts as sent once its ASGI send finishes. Revocation during an unfinished close still sends 4401 when the transport remains open.

## Response headers

Every HTTP response gets `X-Content-Type-Options: nosniff`, HSTS (`max-age=31536000`) when the request arrived over HTTPS, and on `shell` routes `Referrer-Policy: same-origin` plus the WebUI CSP (`WEBUI_CONTENT_SECURITY_POLICY`: same-origin scripts, connections, frames and workers; inline styles; remote `http(s)` images for Markdown; `frame-ancestors 'none'`, `object-src 'none'`, `base-uri 'none'`). In `authenticated` mode it is `AUTHENTICATED_WEBUI_CONTENT_SECURITY_POLICY`, which admits remote images over `https:` only: a plain-http image request would show everyone on the network path which WebUI page the user reads. A header the route set itself wins.

## Exempt routes

The exempt set today: `/health`, `GET /api/auth/status`, `POST /api/auth/pair/start|poll`, `GET /api/oauth/callback` (the `SameSite=Strict` cookie is not sent on the cross-site return; the pending sign-in's state protects it), `POST /_vbot/control/shutdown` (its control secret protects it), `GET /auth/ticket/<ticket>` (the guard also exempts HEAD there; no handler answers it), GET/HEAD of `/api/files/<cap>`, `/api/preview-assets/<cap>/<path>`, `/api/extension-assets/<cap>/<path>`, `/api/extension-runs/<cap>/events|timeline` and `/api/widgets/<cap>`, and `POST /api/hooks/<job id>` (`_rules.is_webhook_route`), `POST /api/inputs/<input id>` and `GET /api/inputs/<input id>/requests/<request id>`. Capability routes are exempt from Bearer/cookie requirements, not from the signed-issuer checks above. Any other method or shape under these prefixes is `protected`.

A Cron webhook request passes the peer, transport and Host rules like any request, then the guard hands it on with no principal and without `authenticate`: its `Authorization` header carries the job's secret, so it is never read, refused or counted as a vBot credential. The route then applies `AccessService.admit_webhook` (its own per-client and overall request windows and a refusal window), the 256 KB body limit and the job's secret (`automation/cron-webhooks.md` -> Route and authentication).

Task input submission and status routes also verify their own scoped Bearer secret without a Device principal; other shapes remain protected (`automation/triggers.md`). They share ingress request/refusal limits with Cron webhooks.

## Refusal reasons

The first refusal of a reason logs WARN `Access refused (reason=... client=... path=...)` (plus `host=...` for `host_not_allowed`), then one `Access refused repeatedly (reason=... count=... clients=... interval=60s)` per minute while it continues (at most 10 clients named, then `...`).

Refusal reasons (`reason=` of the refusal log lines): `unknown_peer`, `proxy_headers`, `peer_not_admitted`, `invalid_forwarded_for`, `insecure`, `host_not_allowed`, `malformed_credentials`, `invalid_local_token`, `local_token_not_local`, `invalid_token`, `expired_device`, `invalid_ticket`, `pairing_rate_limited`, `devices_unavailable` (a device token the unavailable store could not check), and for Cron webhook requests `webhook_refused` (an unknown, paused, finished or non-webhook job, or no proof of its secret; counted toward the client's refusal window), `webhook_rate_limited` and `webhook_too_large`.
