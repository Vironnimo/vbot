# Outbound TLS

Cross-cutting home of `core/utils/tls.py`: the TLS contexts outbound server connections share, why it is shared, and the variant for clients that only talk plain HTTP.

## Shared context

- Every server `httpx` or `httpx2` (the MCP SDK's HTTP client) client or transport, bundled Extensions included, passes `verify=shared_ssl_context()`. HTTP/2 clients pass `http2=True` to both the client and the context getter. Every `websockets` `wss://` connection passes the default context as `ssl`. Each context uses httpx's default verification plus the operating system's trusted CAs. Reusing the context saves the blocking 150-250 ms CA bundle parse on Windows. The contexts are separate because httpcore and httpcore2 set ALPN on their SSL context before each handshake. All clients sharing a context advertise the same list.
- `prewarm_outbound_http()` builds both contexts off the Event Loop from `Runtime.start_background()`, after the server ready hook. The same startup thread imports the transport modules httpx loads lazily (httpcore, anyio's asyncio backend, h2's connection module), which otherwise cost the first client up to 0.4 s on the Event Loop.
- `tests/core/utils/test_tls.py` guards every call site: each constructor passes `verify`, unless it builds its transport in the same call. A `transport=` variable does not count: it may be `None` at runtime, and the client then builds its default transport from `verify`, parsing the CA bundle on the Event Loop (the Portal client did at lifespan startup, 0.3-0.5 s). Libraries that build httpx clients themselves get the context through their own options, such as python-telegram-bot's `HTTPXRequest(httpx_kwargs=...)` (`channels/telegram.md`); the guard cannot see those.

## Plain-HTTP clients

Clients that only ever talk plain HTTP pass `verify=ssl_context_for(url)` instead: a context without trust anchors for `http://`, which parses no CA bundle and fails closed, and the shared context otherwise. These are short-lived clients outside the server (the CLI to its server, `cli.md`) and, inside it, the Portal forwarder (`server/portals.py`), whose upstream is always an app on this computer (`tools/portal.md`).
