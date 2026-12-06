"""The access guard: the first ASGI middleware, for every HTTP request and WebSocket."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import TYPE_CHECKING, Any

from server.access._principal import PRINCIPAL_SCOPE_KEY
from server.access._rules import (
    AUTH_STATUS_PATH,
    RouteClass,
    classify_route,
    host_header_name,
    is_capability_route,
    is_task_input_route,
    is_webhook_route,
    request_host,
)
from server.access._service import (
    ACCESS_DENIED,
    AUTH_REQUIRED,
    DEVICE_COOKIE,
    DEVICES_UNAVAILABLE,
    RATE_LIMITED,
    AccessError,
    AccessService,
)
from server.access.tls import ABORT_HTTP_CONNECTION

if TYPE_CHECKING:
    from server.access._connections import LiveConnections
    from server.file_delivery import FileDelivery

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
AsgiApp = Callable[[Scope, Receive, Send], Awaitable[None]]

#: WebSocket close codes accessors act on: stop reconnecting, show pairing or refusal.
WEBSOCKET_AUTH_REQUIRED = 4401
WEBSOCKET_ACCESS_DENIED = 4403
#: The device store is unavailable: the credential could not be checked. Keep it
#: and try again later; never treat it as a sign-out.
WEBSOCKET_DEVICES_UNAVAILABLE = 4503
_WEBSOCKET_CLOSE_CODES = {403: WEBSOCKET_ACCESS_DENIED, 503: WEBSOCKET_DEVICES_UNAVAILABLE}

#: The WebUI shell's Content-Security-Policy. Styles stay inline-capable: Svelte
#: templates and xterm.js set style attributes. Images allow remote URLs because
#: Markdown shows remote images; everything active is same-origin. In
#: ``authenticated`` mode remote images must be https: a plain-http image would
#: tell everyone on the way which page of the WebUI the user is reading. Frames
#: may also show this host's other ports: the Portals, each an origin of its own.
_WEBUI_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:{http}; media-src 'self' data: blob:; "
    "font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; "
    "frame-src 'self'{frames}; manifest-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
)
WEBUI_CONTENT_SECURITY_POLICY = _WEBUI_CONTENT_SECURITY_POLICY.format(
    http=" http:", frames="{frames}"
)
AUTHENTICATED_WEBUI_CONTENT_SECURITY_POLICY = _WEBUI_CONTENT_SECURITY_POLICY.format(
    http="", frames="{frames}"
)
HSTS_VALUE = b"max-age=31536000"
CLEAR_DEVICE_COOKIE = (
    f"{DEVICE_COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict".encode("latin-1")
)


class AccessGuard:
    """Apply the access mode to every request before the Origin guard and routing.

    It resolves the effective client, refuses peers and transports the mode does
    not admit (403 ``access_denied``, WebSocket 4403), authenticates, refuses
    protected routes without a principal in ``authenticated`` mode (401
    ``auth_required``, WebSocket 4401, 429 ``rate_limited`` once a client keeps
    presenting bad credentials; 503 ``devices_unavailable``, WebSocket 4503, when
    a device token cannot be checked) and attaches the principal to the scope. A
    device's requests are tracked so that revoking the device ends its
    WebSockets and streams and refuses answers not yet started. Every HTTP
    response gets the security headers.
    """

    def __init__(
        self,
        app: Any,
        *,
        service: AccessService,
        file_delivery: FileDelivery | None = None,
        listener_ready: asyncio.Event | None = None,
    ) -> None:
        self._app = app
        self._service = service
        self._file_delivery = file_delivery
        self._listener_ready = listener_ready

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self._app(scope, receive, send)
            return
        if self._listener_ready is not None:
            await self._listener_ready.wait()
        service = self._service
        path = str(scope.get("path") or "")
        route = classify_route(str(scope_type), str(scope.get("method") or ""), path)
        facts = service.inspect(scope)
        if scope_type == "http":
            policy = (
                AUTHENTICATED_WEBUI_CONTENT_SECURITY_POLICY
                if service.config.mode == "authenticated"
                else WEBUI_CONTENT_SECURITY_POLICY
            )
            policy = policy.format(frames=_portal_frame_source(scope, secure=facts.secure))
            send = _with_security_headers(send, route=route, secure=facts.secure, policy=policy)
        if facts.refusal == "host_not_allowed":
            # Answering only to known names defeats DNS rebinding.
            service.refused(facts.refusal, facts, path, detail=f"host={request_host(scope)}")
            await _refuse(
                scope, receive, send, 403, ACCESS_DENIED, "Access denied: unknown host name"
            )
            return
        if facts.refusal is not None:
            service.refused(facts.refusal, facts, path)
            await _refuse(scope, receive, send, 403, ACCESS_DENIED, "Access denied")
            return
        if facts.proxied:
            # Only an admitted trusted proxy reaches here. URL builders and the
            # Origin guard need the scheme at the browser-facing end of the hop.
            scope = {**scope, "scheme": "wss" if scope_type == "websocket" else "https"}
        method = str(scope.get("method") or "")
        if scope_type == "http" and (
            is_webhook_route(method, path) or is_task_input_route(method, path)
        ):
            # Its Authorization header carries a webhook secret, never a vBot
            # credential: the route checks it and acts for no principal.
            scope[PRINCIPAL_SCOPE_KEY] = None
            await self._app(scope, receive, send)
            return
        authentication = service.authenticate(list(scope.get("headers") or ()), facts)
        if authentication.unavailable and (route == "protected" or path == AUTH_STATUS_PATH):
            # Neither signed in nor signed out: the accessor keeps its credential.
            # The status endpoint answers the same, so no accessor offers pairing.
            service.refused(DEVICES_UNAVAILABLE, facts, path)
            await _refuse(
                scope,
                receive,
                send,
                503,
                DEVICES_UNAVAILABLE,
                "The device store is unavailable; see the server log",
            )
            return
        wait = None
        if authentication.failure is not None:
            service.refused(authentication.failure, facts, path)
            wait = service.failed_authentication(facts)
        if authentication.clear_cookie:
            send = _with_cleared_cookie(send)
        principal = authentication.principal
        if (
            service.config.mode == "authenticated"
            and scope_type == "http"
            and is_capability_route(str(scope.get("method") or ""), path)
        ):
            # Opaque-origin documents cannot send a Device cookie. Their signed
            # capability carries its own issuer; a different request credential
            # must neither replace that issuer nor revive a dead capability.
            claims = (
                self._file_delivery.access_claims(path) if self._file_delivery is not None else None
            )
            try:
                principal = (
                    None if claims is None else service.principal_for_capability(claims["actor"])
                )
            except AccessError as exc:
                await _refuse(
                    scope,
                    receive,
                    send,
                    exc.status,
                    exc.code,
                    exc.message,
                    retry_after=exc.retry_after,
                )
                return
            if principal is None or claims is None:
                await _refuse(scope, receive, send, 404, "not_found", "Resource is not available")
                return
            scope["vbot.capability_expires_at"] = claims["expires_at"]
        if route == "protected" and principal is None:
            if wait is not None:
                await _refuse(
                    scope,
                    receive,
                    send,
                    429,
                    RATE_LIMITED,
                    "Too many failed sign-in attempts",
                    retry_after=wait,
                )
            else:
                await _refuse(scope, receive, send, 401, AUTH_REQUIRED, "Authentication required")
            return
        scope[PRINCIPAL_SCOPE_KEY] = principal
        if principal is not None and principal.device is not None:
            await track_device_request(
                scope,
                receive,
                send,
                connections=service.connections,
                device_id=principal.device.id,
                app=self._app,
            )
        else:
            await self._app(scope, receive, send)


async def track_device_request(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    connections: LiveConnections,
    device_id: str,
    app: AsgiApp,
) -> None:
    """Run a device's request so that revoking the device ends or refuses it.

    The request is registered from its first moment: revocation cancels
    body reads, mutation-admission waits and started responses alike. Owners
    settle admitted durable work; an answer not yet started becomes 401.
    """
    websocket = scope.get("type") == "websocket"
    state = {"accepted": False, "closed": False, "started": False, "finished": False}
    connection = connections.register(device_id)
    abort_http = scope.get("state", {}).get(ABORT_HTTP_CONNECTION)
    remaining_bytes: int | None = None

    async def tracked_send(message: Message) -> None:
        nonlocal remaining_bytes
        kind = message.get("type")
        if connection.revoked:
            raise asyncio.CancelledError
        if kind == "websocket.accept":
            state["accepted"] = True
        elif kind == "http.response.start":
            state["started"] = True
            if (
                abort_http is not None
                and scope.get("method") != "HEAD"
                and message["status"] not in {204, 304}
            ):
                remaining_bytes = _content_length(message)
        await send(message)
        if kind == "websocket.close":
            # Revocation may cancel a normal close before its frame reaches the client.
            state["closed"] = True
        elif kind == "http.response.body":
            state["finished"] = not message.get("more_body", False)
            if remaining_bytes is not None:
                remaining_bytes -= len(message.get("body", b""))

    async def tracked_receive() -> Message:
        if connection.revoked:
            raise asyncio.CancelledError
        message = await receive()
        # A body reader may complete concurrently with revocation, or may
        # settle its read despite cancellation. Never deliver that command.
        if connection.revoked:
            raise asyncio.CancelledError
        return message

    try:
        try:
            await app(scope, tracked_receive, tracked_send)
        finally:
            connections.unregister(connection)
    except asyncio.CancelledError:
        if not connection.revoked:
            raise
    if not connection.revoked:
        return
    connection.settle()
    try:
        if websocket:
            if not state["closed"]:
                if not state["accepted"]:
                    await send({"type": "websocket.accept"})
                await send(
                    {
                        "type": "websocket.close",
                        "code": WEBSOCKET_AUTH_REQUIRED,
                        "reason": "Device signed out",
                    }
                )
        elif not state["started"]:
            await _refuse(scope, receive, send, 401, AUTH_REQUIRED, "Device signed out")
        elif not state["finished"]:
            if abort_http is not None and remaining_bytes is not None and remaining_bytes > 0:
                # An empty final body cannot complete a partially sent fixed-length
                # response. Wait for the protocol to observe its own connection close.
                abort_http()
                while (await receive()).get("type") != "http.disconnect":
                    pass
            else:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
    except OSError, RuntimeError:
        # The client is already gone.
        pass


def _content_length(message: Message) -> int | None:
    for name, value in message.get("headers", ()):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                break
    return None


async def _refuse(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    code: str,
    message: str,
    *,
    retry_after: float | None = None,
) -> None:
    if scope.get("type") == "websocket":
        # A close before accept reaches the client only as HTTP 403 without a
        # code, so the guard accepts and closes at once: the route never runs.
        await receive()
        await send({"type": "websocket.accept"})
        await send(
            {
                "type": "websocket.close",
                "code": _WEBSOCKET_CLOSE_CODES.get(status, WEBSOCKET_AUTH_REQUIRED),
                "reason": message,
            }
        )
        return
    body = json.dumps({"ok": False, "error": {"code": code, "message": message}}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    if retry_after is not None:
        headers.append((b"retry-after", str(max(1, round(retry_after))).encode("ascii")))
    elif status == 503:
        headers.append((b"retry-after", b"30"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _portal_frame_source(scope: Scope, *, secure: bool) -> str:
    """The CSP source of this host's Portal ports, or nothing for an unusable Host."""
    values = [value for name, value in scope.get("headers") or () if name == b"host"]
    if len(values) != 1:
        return ""
    name = host_header_name(values[0].decode("latin-1"))
    # CSP host sources cannot name IPv6 literals.
    if name is None or ":" in name:
        return ""
    return f" {'https' if secure else 'http'}://{name}:*"


def _with_security_headers(send: Send, *, route: RouteClass, secure: bool, policy: str) -> Send:
    async def secured(message: Message) -> None:
        if message.get("type") == "http.response.start":
            headers = list(message.get("headers") or ())
            names = {name.lower() for name, _value in headers}
            additions: list[tuple[bytes, bytes]] = [(b"x-content-type-options", b"nosniff")]
            if secure:
                additions.append((b"strict-transport-security", HSTS_VALUE))
            if route == "shell":
                additions.append((b"referrer-policy", b"same-origin"))
                additions.append((b"content-security-policy", policy.encode("ascii")))
            headers.extend(item for item in additions if item[0] not in names)
            message = {**message, "headers": headers}
        await send(message)

    return secured


def _with_cleared_cookie(send: Send) -> Send:
    """Drop the request's dead device cookie, unless the response sets a new one.

    A ticket redemption or a browser's pairing claim answers a request that may
    still carry a dead cookie; clearing after it would delete the new device.
    """
    prefix = f"{DEVICE_COOKIE}=".encode("latin-1")

    async def clearing(message: Message) -> None:
        if message.get("type") == "http.response.start":
            headers = list(message.get("headers") or ())
            if not any(
                name.lower() == b"set-cookie" and value.startswith(prefix)
                for name, value in headers
            ):
                headers.append((b"set-cookie", CLEAR_DEVICE_COOKIE))
            message = {**message, "headers": headers}
        await send(message)

    return clearing
