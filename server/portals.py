"""Portal listeners: one port of the server per Portal, forwarding to an app on localhost.

Each Portal gets a listener of its own on the server's bind host (port chosen
by the system), so the app runs in an origin of its own and never in the
WebUI's. The listener serves uvicorn's HTTP protocol directly (the TLS-sniffing
one under direct TLS), without a ``uvicorn.Server``: no lifespan, signals or log
lines. Every request passes the access guard's peer, transport and Host rules,
then needs the Portal's credential: the signed Portal capability the WebUI card
received, from the ``vbot_portal`` query parameter (answered by a redirect that
moves it into a cookie of this port) or from that cookie. Without it the
Portal answers "private".

Forwarding keeps the app unaware of vBot: Host and same-origin Origin/Referer
name ``localhost:<target>``, vBot's and other Portals' cookies never reach the
app, and the app's cookies carry a per-Portal prefix in the browser, because
cookies ignore ports. Responses stream through as they arrive; WebSockets are
bridged message by message. While nothing listens on the target, page loads get
a page that reloads itself (``.vorch/domain-maps/tools/portal.md``).
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, MutableMapping
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote_plus

import httpx

from core.tools.portal_registry import PortalRegistry
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.tls import ssl_context_for
from server._origins import _parse_origin
from server.access import AccessError, AccessService, Principal, track_device_request
from server.access._principal import OPEN
from server.access.tls import TlsContextHolder, http_protocol_class

if TYPE_CHECKING:
    from server.file_delivery import FileDelivery

_LOGGER = get_logger("server.portals")

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

PORTAL_QUERY = "vbot_portal"
PORTAL_COOKIE_PREFIX = "vbot_portal_"
#: WebSocket close code for a Portal request without its credential.
WEBSOCKET_PRIVATE = 4401
# Every forwarded request goes to an app on this computer over plain HTTP.
_UPSTREAM_ORIGIN = "http://localhost"
_ORIGIN_PREFIX = re.compile(rb"https?://[^/?#]+", re.IGNORECASE)
_CONNECT_TIMEOUT_SECONDS = 5.0
_POOL_TIMEOUT_SECONDS = 10.0
# Keep the pool wait bounded while reads and writes may legitimately stream.
_UPSTREAM_TIMEOUT = httpx.Timeout(
    None, connect=_CONNECT_TIMEOUT_SECONDS, pool=_POOL_TIMEOUT_SECONDS
)
# How long closing all Portals waits for their requests to end before cancelling.
_CLOSE_TIMEOUT_SECONDS = 5.0
_WAITING_REFRESH_SECONDS = 2
_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)
# Headers the forwarder sets itself, and the client's own forwarding claims.
_REPLACED_REQUEST_HEADERS = frozenset({b"host", b"cookie", b"origin", b"referer", b"forwarded"})
# Response headers the app may not send through: cookies ignore ports, so the
# app's Clear-Site-Data would clear vBot's Device cookie and other Portals' cookies.
_DROPPED_RESPONSE_HEADERS = _HOP_BY_HOP | {b"clear-site-data"}


def app_cookie_prefix(portal_id: str) -> str:
    """The prefix the app's cookies carry in the browser."""
    return f"vp_{portal_id}_"


class PortalServer:
    """The server's ``PortalListeners``: bind, serve and close one listener per Portal."""

    def __init__(
        self,
        *,
        registry: PortalRegistry,
        access: AccessService,
        file_delivery: FileDelivery,
        listen_host: str,
        own_port: int,
        tls: TlsContextHolder | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """``transport`` carries the forwarded HTTP requests; the default connects to the app."""
        self._registry = registry
        self._access = access
        self._file_delivery = file_delivery
        self._listen_host = listen_host
        self._tls = tls
        self.own_ports = frozenset({own_port})
        self._listeners: dict[str, _Listener] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._transport = transport
        # Per Portal, the kind of failure its requests last logged: a failing app
        # logs once, not once per request, and once more when it answers again.
        self._request_failures = LoggedConditions()

    @property
    def transport(self) -> httpx.AsyncBaseTransport:
        # The first forwarded request opens the shared pool. Keep browser cookies
        # scoped to their Portal rather than collecting them in an HTTP client.
        if self._transport is None:
            self._transport = httpx.AsyncHTTPTransport(
                trust_env=False, verify=ssl_context_for(_UPSTREAM_ORIGIN)
            )
        return self._transport

    async def open(self, portal_id: str, target_port: int) -> int:
        app = _PortalApp(self, portal_id, target_port)
        listener = await _Listener.start(app, self._listen_host, tls=self._tls)
        app.listen_port = listener.port
        self._listeners[portal_id] = listener
        return listener.port

    def close(self, portal_id: str) -> None:
        self._request_failures.ended(portal_id)
        listener = self._listeners.pop(portal_id, None)
        if listener is not None:
            # Registry detach closes the listeners before server shutdown.
            # Keep their requests until disconnect handling has finished.
            for task in listener.tasks:
                self._closing.add(task)
                task.add_done_callback(self._closing.discard)
            listener.close()

    async def aclose(self) -> None:
        for portal_id in list(self._listeners):
            self.close(portal_id)
        # Requests in flight end as they see their connections close.
        if self._closing:
            _done, stuck = await asyncio.wait(self._closing, timeout=_CLOSE_TIMEOUT_SECONDS)
            for task in stuck:
                task.cancel()
        if self._transport is not None:
            await self._transport.aclose()


class _Listener:
    """One bound port served by uvicorn's protocol classes."""

    def __init__(self, servers: list[asyncio.Server], state: Any, port: int) -> None:
        self._servers = servers
        self._state = state
        self.port = port

    @classmethod
    async def start(cls, app: Any, host: str, *, tls: TlsContextHolder | None) -> _Listener:
        import uvicorn
        from uvicorn.server import ServerState

        # log_config=None: building a Config must not reconfigure the process's logging.
        config = uvicorn.Config(
            app,
            host=host,
            port=0,
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            date_header=False,
            ws_per_message_deflate=False,
            access_log=False,
            log_config=None,
            http=http_protocol_class(tls),
        )
        config.load()
        state = ServerState()

        def create_protocol(_loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Protocol:
            return config.http_protocol_class(  # type: ignore[call-arg]
                config=config, server_state=state, app_state={}, _loop=_loop
            )

        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(
            host, 0, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        servers: list[asyncio.Server] = []
        port = 0
        try:
            for _family, _type, _proto, _canonical, sockaddr in dict.fromkeys(addresses):
                try:
                    server = await loop.create_server(
                        create_protocol, host=str(sockaddr[0]), port=port
                    )
                except OSError:
                    if not servers:
                        raise
                    # A second address of the name (IPv6 beside IPv4) is a convenience.
                    continue
                servers.append(server)
                if not port:
                    port = server.sockets[0].getsockname()[1]
        except BaseException:
            for server in servers:
                server.close()
            raise
        return cls(servers, state, port)

    @property
    def tasks(self) -> list[asyncio.Task[None]]:
        """The requests and WebSockets in flight."""
        return list(self._state.tasks)

    def close(self) -> None:
        for server in self._servers:
            server.close()
        # Every connection ends now. A request in flight sees its browser leave
        # and stops; cancelling its task instead would make uvicorn log a failed
        # application. A TLS or unclassified connection closes in its shutdown.
        for connection in list(self._state.connections):
            connection.shutdown()
            transport = getattr(connection, "transport", None)
            if transport is not None:
                transport.close()


class _PortalApp:
    """The ASGI application of one Portal's listener."""

    def __init__(self, server: PortalServer, portal_id: str, target_port: int) -> None:
        self._server = server
        self._portal_id = portal_id
        self._target_port = target_port
        self._cookie_prefix = app_cookie_prefix(portal_id)
        self.listen_port = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope.get("type")
        if kind not in {"http", "websocket"}:
            return
        access = self._server._access
        facts = access.inspect(scope)
        path = str(scope.get("path") or "/")
        if facts.refusal is not None:
            access.refused(facts.refusal, facts, f"portal:{self._portal_id}{path}")
            await _deny(scope, receive, send, 403, "Access denied.")
            return
        if facts.proxied:
            scope = {**scope, "scheme": "wss" if kind == "websocket" else "https"}
        if kind == "websocket" or scope.get("method") not in {"GET", "HEAD", "OPTIONS"}:
            origins = _header_values(scope, b"origin")
            if origins and (
                len(origins) != 1
                or (origin := _parse_origin(origins[0].decode("latin-1"))) is None
                or origin != self._own_origin(scope)
            ):
                if kind == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await _deny(scope, receive, send, 403, "Cross-origin request forbidden.")
                return
        query_token, query = _split_query(scope)
        cookie_token = _cookie(scope, self._auth_cookie)
        token = query_token or cookie_token
        try:
            principal = self._principal(token) if token is not None else None
        except AccessError as exc:
            await _deny(scope, receive, send, exc.status, exc.message)
            return
        if principal is None:
            await _deny(
                scope,
                receive,
                send,
                401,
                "This portal is private. Open it from its card in the vBot chat.",
            )
            return
        serve = partial(self._serve, query_token=query_token, query=query)
        if principal.device is not None:
            await track_device_request(
                scope,
                receive,
                send,
                connections=access.connections,
                device_id=principal.device.id,
                app=serve,
            )
        else:
            await serve(scope, receive, send)

    async def _serve(
        self, scope: Scope, receive: Receive, send: Send, *, query_token: str | None, query: str
    ) -> None:
        kind = scope.get("type")
        if query_token is not None and kind == "http" and scope.get("method") in {"GET", "HEAD"}:
            await self._redirect_into_cookie(scope, send, query_token, query)
            return
        if kind == "websocket":
            await self._forward_websocket(scope, receive, send, query)
        else:
            await self._forward_http(scope, receive, send, query)

    # Credential ----------------------------------------------------------------

    @property
    def _auth_cookie(self) -> str:
        return f"{PORTAL_COOKIE_PREFIX}{self.listen_port}"

    def _principal(self, token: str) -> Principal | None:
        claims = self._server._file_delivery.portal_claims(token)
        if claims is None or claims[0] != self._portal_id:
            return None
        access = self._server._access
        if access.config.mode != "authenticated":
            return OPEN
        actor = claims[1]
        return None if actor is None else access.principal_for_capability(actor)

    async def _redirect_into_cookie(self, scope: Scope, send: Send, token: str, query: str) -> None:
        secure = scope.get("scheme") == "https"
        cookie = f"{self._auth_cookie}={token}; Path=/; HttpOnly; SameSite=Lax" + (
            "; Secure" if secure else ""
        )
        # The path as the browser sent it, still percent-encoded. A leading ``//``
        # would make the Location protocol-relative, another host's address;
        # ``/.//x`` names the same path on this origin.
        location = _raw_path(scope)
        if location.startswith(("//", "/\\")):
            location = "/." + location
        location += f"?{query}" if query else ""
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [
                    (b"location", location.encode("latin-1")),
                    (b"set-cookie", cookie.encode("latin-1")),
                    (b"cache-control", b"no-store"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-length", b"0"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    # Forwarding ----------------------------------------------------------------

    def _upstream_headers(self, scope: Scope) -> list[tuple[bytes, bytes]]:
        own_origin = self._own_origin(scope)
        target_origin = f"http://localhost:{self._target_port}".encode("latin-1")
        headers: list[tuple[bytes, bytes]] = []
        for name, value in scope.get("headers") or ():
            if (
                name in _HOP_BY_HOP
                or name in _REPLACED_REQUEST_HEADERS
                or name.startswith(b"x-forwarded-")
                or name.startswith(b"sec-websocket-")
            ):
                continue
            headers.append((name, value))
        for name in (b"origin", b"referer"):
            for value in _header_values(scope, name):
                # Only the Portal's own pages speak for the app's origin.
                prefix = _ORIGIN_PREFIX.match(value)
                if (
                    own_origin is not None
                    and prefix is not None
                    and (name == b"referer" or prefix.end() == len(value))
                    and _parse_origin(prefix[0].decode("latin-1")) == own_origin
                ):
                    value = target_origin + value[prefix.end() :]
                headers.append((name, value))
        cookies = self._app_cookies(scope)
        if cookies:
            headers.append((b"cookie", cookies.encode("latin-1")))
        host = _header_values(scope, b"host")
        if host:
            headers.append((b"x-forwarded-host", host[0]))
        headers.append((b"x-forwarded-proto", str(scope.get("scheme") or "http").encode()))
        client = scope.get("client")
        if client:
            headers.append((b"x-forwarded-for", str(client[0]).encode("latin-1")))
        return headers

    def _own_origin(self, scope: Scope) -> tuple[str, str, int] | None:
        scheme = "https" if scope.get("scheme") in {"https", "wss"} else "http"
        host = _header_values(scope, b"host")
        return _parse_origin(f"{scheme}://{host[0].decode('latin-1')}") if len(host) == 1 else None

    def _app_cookies(self, scope: Scope) -> str:
        pairs = []
        for name, value in _cookie_pairs(scope):
            if name.startswith(self._cookie_prefix):
                pairs.append(f"{name[len(self._cookie_prefix) :]}={value}")
        return "; ".join(pairs)

    def _response_headers(self, headers: httpx.Headers) -> list[tuple[bytes, bytes]]:
        result: list[tuple[bytes, bytes]] = []
        target_origins = (
            f"http://localhost:{self._target_port}",
            f"http://127.0.0.1:{self._target_port}",
            f"http://[::1]:{self._target_port}",
        )
        for raw_name, raw_value in headers.raw:
            name = raw_name.lower()
            if name in _DROPPED_RESPONSE_HEADERS:
                continue
            value = raw_value
            if name == b"set-cookie":
                value = self._renamed_cookie(raw_value.decode("latin-1")).encode("latin-1")
            elif name == b"location":
                text = raw_value.decode("latin-1")
                for origin in target_origins:
                    if text == origin or text.startswith(origin + "/"):
                        text = text[len(origin) :] or "/"
                        break
                value = text.encode("latin-1")
            result.append((name, value))
        return result

    def _renamed_cookie(self, header: str) -> str:
        cookie, _separator, attributes = header.partition(";")
        name, equals, value = cookie.partition("=")
        kept = [
            attribute
            for attribute in attributes.split(";")
            if attribute.strip() and attribute.strip().split("=", 1)[0].casefold() != "domain"
        ]
        renamed = f"{self._cookie_prefix}{name.strip()}{equals}{value}"
        return ";".join([renamed, *kept])

    def _upstream_url(self, scope: Scope, query: str, *, scheme: str = "http") -> str:
        path = _raw_path(scope)
        return f"{scheme}://localhost:{self._target_port}{path}" + (f"?{query}" if query else "")

    async def _forward_http(self, scope: Scope, receive: Receive, send: Send, query: str) -> None:
        transport = self._server.transport
        has_body = bool(_header_values(scope, b"transfer-encoding")) or any(
            value.strip() not in {b"", b"0"} for value in _header_values(scope, b"content-length")
        )
        browser = _BrowserChannel(receive)
        request = httpx.Request(
            str(scope.get("method") or "GET"),
            self._upstream_url(scope, query),
            headers=self._upstream_headers(scope),
            content=browser.body() if has_body else None,
            extensions={"timeout": _UPSTREAM_TIMEOUT.as_dict()},
        )
        # uvicorn ignores what is sent after the browser left, so without this
        # watch an endless answer (an event stream) would hold its app connection
        # and this task for good.
        left = asyncio.ensure_future(browser.left(after_body=has_body))
        response: httpx.Response | None = None

        async def acquire_response() -> None:
            nonlocal response
            # The enclosing request owns the response as soon as it exists,
            # even when it is cancelled while the connection is being made.
            response = await transport.handle_async_request(request)
            response.request = request

        try:
            try:
                await _unless_left(left, acquire_response())
            except httpx.ConnectError, httpx.ConnectTimeout:
                self._server._registry.report_listening(self._portal_id, False)
                await self._waiting(scope, send)
                return
            except httpx.HTTPError as exc:
                failure = type(exc).__name__
                if self._server._request_failures.started(self._portal_id, failure):
                    _LOGGER.warning(
                        "Portal request failed (id=%s error=%s)", self._portal_id, failure
                    )
                await _plain(send, 502, "The app did not answer this request.")
                return
            if response is None or left.done():
                return
            self._server._registry.report_listening(self._portal_id, True)
            if self._server._request_failures.ended(self._portal_id):
                _LOGGER.info("Portal requests answered again (id=%s)", self._portal_id)
            await _unless_left(left, self._relay(response, send))
        finally:
            left.cancel()
            try:
                if response is not None:
                    await response.aclose()
            finally:
                await asyncio.gather(left, return_exceptions=True)

    async def _relay(self, response: httpx.Response, send: Send) -> None:
        """Send the app's answer to the browser as it arrives."""
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": response.status_code,
                    "headers": self._response_headers(response.headers),
                }
            )
            async for chunk in response.aiter_raw():
                if chunk:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        except httpx.HTTPError:
            # The app broke off its answer; the browser sees a cut-off response.
            await send({"type": "http.response.body", "body": b""})

    async def _waiting(self, scope: Scope, send: Send) -> None:
        if not _wants_page(scope):
            await _plain(send, 502, f"Nothing answers on port {self._target_port} yet.")
            return
        body = _WAITING_PAGE.format(
            port=self._target_port, seconds=_WAITING_REFRESH_SECONDS
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 502,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _forward_websocket(
        self, scope: Scope, receive: Receive, send: Send, query: str
    ) -> None:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidHandshake

        message = await receive()
        if message.get("type") != "websocket.connect":
            return
        upstream_headers = self._upstream_headers(scope)
        headers = [
            (name.decode("latin-1"), value.decode("latin-1"))
            for name, value in upstream_headers
            if name not in {b"origin", b"content-length"}
        ]
        origins = [value.decode("latin-1") for name, value in upstream_headers if name == b"origin"]
        try:
            upstream = await connect(
                self._upstream_url(scope, query, scheme="ws"),
                origin=origins[0] if origins else None,  # type: ignore[arg-type]
                subprotocols=list(scope.get("subprotocols") or ()) or None,  # type: ignore[arg-type]
                additional_headers=headers,
                user_agent_header=None,
                compression=None,
                proxy=None,
                # The app listens on this computer: plain ws:// without TLS.
                ssl=None,
                open_timeout=_CONNECT_TIMEOUT_SECONDS,
                ping_interval=None,
                max_size=None,
                happy_eyeballs_delay=0.25,
            )
        except (OSError, TimeoutError, InvalidHandshake) as exc:
            if isinstance(exc, (OSError, TimeoutError)):
                self._server._registry.report_listening(self._portal_id, False)
            await send({"type": "websocket.close", "code": 1011})
            return

        async def browser_to_app() -> None:
            while True:
                incoming = await receive()
                if incoming["type"] == "websocket.disconnect":
                    await upstream.close(_closable(incoming.get("code", 1000)))
                    return
                text = incoming.get("text")
                await upstream.send(text if text is not None else incoming.get("bytes") or b"")

        async def app_to_browser() -> None:
            try:
                async for data in upstream:
                    if isinstance(data, str):
                        await send({"type": "websocket.send", "text": data})
                    else:
                        await send({"type": "websocket.send", "bytes": data})
            except ConnectionClosed:
                pass
            code = upstream.close_code or 1000
            with contextlib.suppress(Exception):
                await send(
                    {
                        "type": "websocket.close",
                        "code": _closable(code),
                        "reason": upstream.close_reason or "",
                    }
                )

        tasks: list[asyncio.Task[None]] = []
        try:
            self._server._registry.report_listening(self._portal_id, True)
            await send({"type": "websocket.accept", "subprotocol": upstream.subprotocol})
            tasks = [asyncio.create_task(browser_to_app()), asyncio.create_task(app_to_browser())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await upstream.close()


_PAGE_HEAD = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<style>body{{font:15px system-ui,sans-serif;background:#111;color:#bbb;display:flex;"
    "align-items:center;justify-content:center;height:100vh;margin:0}}</style>"
)
_WAITING_PAGE = (
    _PAGE_HEAD + '<meta http-equiv="refresh" content="{seconds}">'
    "<title>Waiting for the app</title></head>"
    "<body><p>Waiting for the app on port {port}&hellip;</p></body></html>"
)
_PRIVATE_PAGE = (
    _PAGE_HEAD + "<title>Private portal</title></head><body><p>{message}</p></body></html>"
)


_SENDABLE_CLOSE_CODES = frozenset({1000, 1001, 1002, 1003, 1007, 1008, 1009, 1011, 1012, 1013})


def _closable(code: Any) -> int:
    """A close code an endpoint may send; reserved ones such as 1005 become 1000."""
    if isinstance(code, int) and (code in _SENDABLE_CLOSE_CODES or 3000 <= code <= 4999):
        return code
    return 1000


async def _deny(scope: Scope, receive: Receive, send: Send, status: int, message: str) -> None:
    if scope.get("type") == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        await send(
            {
                "type": "websocket.close",
                "code": WEBSOCKET_PRIVATE if status == 401 else 4403,
                "reason": message,
            }
        )
        return
    if _wants_page(scope):
        body = _PRIVATE_PAGE.format(message=html.escape(message)).encode("utf-8")
        content_type = b"text/html; charset=utf-8"
    else:
        body = message.encode("utf-8")
        content_type = b"text/plain; charset=utf-8"
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", content_type),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
                (b"referrer-policy", b"no-referrer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _plain(send: Send, status: int, message: str) -> None:
    body = message.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class _BrowserChannel:
    """What one HTTP request receives from the browser: its body, then its leaving."""

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self._body_read = asyncio.Event()

    async def body(self) -> AsyncIterator[bytes]:
        try:
            while True:
                message = await self._receive()
                if message["type"] == "http.disconnect":
                    return
                body = message.get("body") or b""
                if body:
                    yield body
                if not message.get("more_body", False):
                    return
        finally:
            self._body_read.set()

    async def left(self, *, after_body: bool) -> None:
        """Return once the browser is gone; with *after_body*, listen only once it is read.

        uvicorn also answers ``http.disconnect`` once the response is complete;
        by then the forwarding has finished.
        """
        if after_body:
            await self._body_read.wait()
        while (await self._receive())["type"] != "http.disconnect":
            pass


async def _unless_left(left: asyncio.Future[None], work: Coroutine[Any, Any, None]) -> None:
    """Run work until it finishes, the browser leaves or the request is cancelled."""
    task = asyncio.create_task(work)
    waiting: set[asyncio.Future[Any]] = {task, left}
    try:
        await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if not task.cancelled():
        task.result()


def _wants_page(scope: Scope) -> bool:
    """Whether the browser loads a page here (a document or frame), not a resource."""
    destination = _header_values(scope, b"sec-fetch-dest")
    if destination:
        return destination[0] in {b"document", b"iframe", b"frame"}
    accept = b",".join(_header_values(scope, b"accept"))
    return b"text/html" in accept


def _raw_path(scope: Scope) -> str:
    """The request path as the browser sent it, percent-encoding intact."""
    raw_path = scope.get("raw_path")
    if raw_path:
        path = raw_path.decode("latin-1").split("?", 1)[0]
    else:
        path = quote(str(scope.get("path") or "/"), safe="/:@!$&'()*+,;=~")
    return path or "/"


def _split_query(scope: Scope) -> tuple[str | None, str]:
    """The Portal credential from the query, and the query without it.

    The rest keeps the other parameters byte for byte: decoding and encoding
    them again would change what the app receives (``?flag`` would become ``flag=``).
    """
    text = (scope.get("query_string") or b"").decode("latin-1")
    if PORTAL_QUERY not in text:
        return None, text
    tokens: list[str] = []
    rest: list[str] = []
    for part in text.split("&"):
        name, _equals, value = part.partition("=")
        if unquote_plus(name) == PORTAL_QUERY:
            tokens.append(unquote_plus(value))
        else:
            rest.append(part)
    return (tokens[0] if len(tokens) == 1 and tokens[0] else None), "&".join(rest)


def _header_values(scope: Scope, name: bytes) -> list[bytes]:
    return [value for key, value in scope.get("headers") or () if key == name]


def _cookie_pairs(scope: Scope) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for header in _header_values(scope, b"cookie"):
        for item in header.decode("latin-1").split(";"):
            name, equals, value = item.strip().partition("=")
            if equals and name:
                pairs.append((name, value))
    return pairs


def _cookie(scope: Scope, name: str) -> str | None:
    values = [value for key, value in _cookie_pairs(scope) if key == name]
    return values[0] if len(values) == 1 and values[0] else None
