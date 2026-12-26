# Access

Who can reach vBot and act on a request. The host chooses one Access Mode at startup. No RPC changes it. `vbot application access set` takes effect at the next start.

## Overview

- `local` requires a loopback bind and admits only loopback peers.
- `lan` admits loopback, RFC 1918, link-local and IPv6 ULA peers plus configured networks, without login.
- `authenticated` can admit any peer. Protected routes require a credential. Configure an HTTPS public origin with direct TLS or a trusted reverse proxy (`access/server-setup.md`).

`core/access/` owns `AccessConfig` (mode, bind, host names and TLS), the data directory's server record, `DeviceStore` and the local token's allowed destinations. `server/access/` owns `AccessGuard`, `AccessService`, sign-in, Device lifetime and direct TLS. `server/rpc/access_methods.py` exposes `auth.login_ticket` and `devices.*`. CLI installation and server configuration use the same rules (`cli/application.md`). Accessors handle credentials and sign-in (`access/accessor-contracts.md`, `cli/server-access.md`).

The server owns the browser-origin guard (`server.md`) and capability verification (`server/browser-capabilities.md`). Extensions own OAuth flows (`extensions/host.md` -> OAuth browser redirects).

## Terms

Access Mode, Device, Accessor, Local access token and Login ticket are in `.vorch/GLOSSARY.md`.

### Principal
Who a request acts for, including a host, a Device or a client admitted without a credential (`access/request-pipeline.md` -> Principal).

### Effective client
The address a request counts as coming from, either the direct peer or the client reported through a trusted proxy (`access/request-pipeline.md` -> Peer and transport).

### Pairing
A signed-in principal's approval of the code a new Device shows to obtain its own credential (`access/devices-and-pairing.md`).

### Ticket browser
A browser Device created through a login ticket and bound to its issuer. An independently paired browser stays outside that delegation (`access/devices-and-pairing.md` -> Revocation and ticket browsers).

### Route class
The guard's classification of whether a request requires a credential (`access/request-pipeline.md` -> Route classes).

## Request pipeline

`create_app` adds `AccessGuard` last so it runs first, before the browser-origin guard, the optional verification-only guard and routing. On every HTTP request and WebSocket:

1. Classify the route, then check peer, transport and Host, including on exempt routes. Reject unknown host names unless configured with `--allow-host`. In `local`/`lan`, reject requests carrying proxy headers. In `authenticated`, count forwarding information only from trusted proxies.
2. Authenticate the Bearer token or Device cookie. An absent or refused credential yields `open` in `local`/`lan`. In `authenticated`, a protected route requires a valid principal. Cron webhooks and Task inputs instead verify scoped secrets with no principal. Capability requests in `authenticated` act for the signed issuer, never another Device that sent a credential.
3. Bind the principal to the request. Track live Device requests, including capabilities, so revocation or expiry ends open connections. Already-admitted mutations still settle. See `access/request-pipeline.md` for headers, exemptions and refusal rules.

## Interfaces

- `create_app(access=AccessConfig, local_access_token=str)` exposes `app.state.access`. Without an explicit config, in-process apps infer `local` for a loopback bind, `lan` otherwise. Server starts follow record precedence (`access/server-setup.md`).
- `current_principal()` applies only in the HTTP RPC request's own task. Child tasks inherit context but get `None`, as do in-process dispatches such as Live calls. Access RPCs refuse those callers with `access_denied`. Device management needs a principal. Approving a pairing requires `host` or `device`, never `open`.
- `AccessService.server_hosts` supplies the server's other reachable addresses for Permission Rules (`BoundaryContext.own_hosts`, `permissions.md`, `access/request-pipeline.md` -> Server hosts).
- The `AccessService.start` listener runs on the Event Loop. `server/app.py` publishes Device and pairing changes as `resource_changed(kind="devices")` (`server/events-and-reconnect.md`).

## Invariants

- Never silently downgrade a recorded Access Mode. An unreadable installation record blocks the packaged server's start. That installation mirrors its own mode into the data directory. Otherwise an unreadable data-directory access record blocks startup.
- `access/server.json` and `access/devices.json` stay outside data snapshots and configuration backups (`DOCUMENTS_OUTSIDE_SNAPSHOTS`). Restore must never weaken access or revive revoked Devices. Removing the Device file while stopped leaves no paired Devices at the next start. A running server holds its own state.
- The Device document must load completely. On failure disable Device sign-in and management without overwriting it. In `authenticated` mode a well-formed Device token that cannot be checked gets 503 `devices_unavailable` on protected requests and `GET /api/auth/status` (WebSocket 4503). Never count that as a failed login, clear the cookie or discard the credential. Respect `Retry-After`. Only a 401 for that credential signals rejection. The status endpoint itself is public (`access/accessor-contracts.md`).
- The per-start local access token grants host access only from direct loopback. Keep it separate from the private shutdown credential. Send it only over plain `http://` to a loopback IP literal listed in the token file, on its port (`LocalAccess.admits`). Even `localhost` can reach someone else's listener, for example `::1` instead of `127.0.0.1`. CLI, TUI and tray share `cli/server_client.py`. Desktop independently enforces this in `desktop/access.py`.
- CLI, Desktop and Android pair over HTTPS and send Device tokens only to their issuing HTTPS origin. Android requires `authenticated` even on a private LAN. A plain HTTP tunnel to a remote server requiring login does not sign in. Use the public HTTPS address or run `vbot` on the server's computer (`USAGE.md` -> Server access).
- Only a signed-in principal can issue a login ticket. A browser redeems it once through top-level navigation. Ticket browsers follow their issuer on expiry and revocation (`access/devices-and-pairing.md`).
- Keep tokens, token hashes, tickets, poll secrets and pairing codes out of logs and unrelated responses. Issue credentials only through the designated flows. Limit refusal paths to two segments because deeper segments can contain capabilities or tickets. Pairing requests, login tickets and rate-limit windows are bounded in memory and lost on restart.
- The CLI Run guard (`cli.device_management.run_refusal`, `VBOT_RUN_AGENT_ID`) blocks `vbot devices approve`, tray login-ticket minting and `vbot application access set` inside a Run. It prevents accidental grants. Anyone with a same-user shell, including an Agent, can read the host credential or omit a Run marker. The server cannot reliably detect such Runs. Do not depend on a marker check in `devices.approve` or `devices.deny`.

## Constraints & Gotchas

- Every WebSocket and every unmatched request in a server namespace is protected. A GET/HEAD outside `/api`, `/ws`, `/_vbot`, `/auth` and `/health` is public WebUI shell even in `authenticated`. Keep new server routes inside these namespaces or extend `_SERVER_NAMESPACES` in `_rules.py`, shared with the SPA fallback through `is_server_path`. Generated FastAPI docs are disabled for the same reason.
- `lan` trusts the apparent source address. Forwarding with a private source can admit outside clients. A proxy on this host without forwarding headers looks local. Use `authenticated` behind any proxy or for external access (`access/server-setup.md`).

## References

Read these only when your task matches - not by default.

- Task input route exemptions, per-input secrets and request/result access -> `automation/triggers.md`
- Cron webhook authentication and ingress limits -> `automation/cron-webhooks.md`
- Building or changing an accessor's sign-in (pairing, login tickets, the device cookie, accepted Host names, handling 401/403/429/503 and WebSocket 4401/4403/4503, the local access token), or changing `/api/auth/*`, `/auth/ticket/*`, `auth.login_ticket` or the `devices.*` RPCs -> `access/accessor-contracts.md`
- Adding a server route, changing the guard's peer, forwarding-header, Host, credential, exempt-route or response-header rules, or the refusal reasons and their log lines, or the server hosts the Permission Rules get (`_rules.py`, `_guard.py`, `AccessService.authenticate`) -> `access/request-pipeline.md`
- Changing how a server resolves or records its Access Mode at start (`_resolve_access`, the access records, `vbot application access`), bind defaults, reverse-proxy setup, or direct TLS (`tls.py`, one listener for HTTPS and loopback plain HTTP) -> `access/server-setup.md`
- Changing Devices, pairing claims, login tickets, rate limits, revocation, ticket browsers, Device names or expiry (`DeviceStore`, `_pairing.py`, `_limits.py`) -> `access/devices-and-pairing.md`
- Changing Computer registration, its principal/key ownership or native connection admission -> `computers.md`
