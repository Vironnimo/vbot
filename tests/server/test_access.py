"""The access guard at the server edge: modes, peers, credentials, pairing and devices."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import ssl
import threading
from collections.abc import AsyncIterator, Iterator, MutableMapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

import server.app as server_app
from core.access.config import AccessConfig, access_config
from core.access.devices import DeviceStore
from core.attachments import AttachmentStore
from core.computers import PHONE_CAPABILITIES
from server._bind import ServerBindState
from server.access import (
    AccessError,
    AccessGuard,
    AccessService,
    Principal,
    _pairing,
    current_principal,
)
from server.access import _rules as access_rules
from server.access._limits import RefusalLog, SlidingWindow
from server.access._rules import ServerHosts, host_policy, machine_host_names
from server.app import create_app
from server.rpc import methods
from server.rpc.methods import dispatch_rpc
from tests.server.app_test_support import ServerStubRuntime
from tests.server.rpc_test_support_runtime import StubJobService
from tests.server.test_tls import _write_certificate

_PUBLIC_URL = "https://vbot.example.org"
_PROXY = "10.0.0.2"
_LOCAL_TOKEN = "vbl_" + "L" * 43
_HOST = {"Authorization": f"Bearer {_LOCAL_TOKEN}"}
#: A browser on the internet as the trusted reverse proxy forwards it.
_INTERNET = {"x-test-peer": _PROXY, "X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"}
#: A route that needs a principal and answers 404 once admitted.
_PROTECTED = "/api/runs/missing/events"


class _Network:
    """Stands in for the network: a test-only header names each request's peer address."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in {"http", "websocket"}:
            headers = list(scope["headers"])
            peer = next((value for name, value in headers if name == b"x-test-peer"), None)
            if peer is not None:
                scope = {
                    **scope,
                    "client": (peer.decode(), 40000),
                    "headers": [(name, value) for name, value in headers if name != b"x-test-peer"],
                }
        await self.app(scope, receive, send)


def _authenticated(**options: Any) -> AccessConfig:
    return access_config(
        "authenticated", public_url=_PUBLIC_URL, trusted_proxies=[_PROXY], **options
    )


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Any]:
    """Serve an app in the given access mode; yields a factory of (app, client).

    Keyword arguments replace services of the stub Runtime.
    """
    clients: list[TestClient] = []

    def serve(
        access: AccessConfig | None = None,
        *,
        server_bind: ServerBindState | None = None,
        **services: Any,
    ) -> tuple[Any, TestClient]:
        app = create_app(
            runtime=ServerStubRuntime(tmp_path / f"data-{len(clients)}", **services),
            access=access,
            local_access_token=_LOCAL_TOKEN,
            server_bind=server_bind,
        )
        client = TestClient(_Network(app))
        client.__enter__()
        clients.append(client)
        return app, client

    yield serve
    for client in clients:
        client.__exit__(None, None, None)


def _rpc(
    client: TestClient, method: str, params: dict[str, Any] | None = None, /, **headers: str
) -> Any:
    response = client.post(
        "/api/rpc", json={"method": method, "params": params or {}}, headers=headers or _HOST
    )
    return response.json()


def _pair(
    client: TestClient, kind: str = "browser", name: str = "Phone", **headers: str
) -> dict[str, Any]:
    response = client.post(
        "/api/auth/pair/start", json={"kind": kind, "name": name}, headers=headers or _INTERNET
    )
    assert response.status_code == 200, response.text
    started: dict[str, Any] = response.json()
    return started


def _poll(client: TestClient, started: dict[str, Any], **headers: str):
    return client.post(
        "/api/auth/pair/poll",
        json={"request_id": started["request_id"], "poll_secret": started["poll_secret"]},
        headers=headers or _INTERNET,
    )


def _paired_token(client: TestClient, kind: str = "cli") -> tuple[str, str]:
    """Pair a native device approved by the host; returns its id and token."""
    started = _pair(client, kind=kind)
    assert _rpc(client, "devices.approve", {"code": started["code"]})["ok"]
    approved = _poll(client, started).json()
    return approved["device"]["id"], approved["token"]


@pytest.mark.parametrize(
    ("access", "requests"),
    [
        pytest.param(
            None,
            [
                ({"x-test-peer": "127.0.0.1"}, _PROTECTED, 404),
                ({"x-test-peer": "::1"}, _PROTECTED, 404),
                ({"x-test-peer": "192.168.1.5"}, _PROTECTED, 403),
                ({"x-test-peer": "127.0.0.1", "X-Forwarded-For": "192.168.1.5"}, _PROTECTED, 403),
            ],
            id="local",
        ),
        pytest.param(
            access_config("lan"),
            [
                ({"x-test-peer": "192.168.1.5"}, _PROTECTED, 404),
                ({"x-test-peer": "10.1.2.3"}, _PROTECTED, 404),
                ({"x-test-peer": "fd00::5"}, _PROTECTED, 404),
                ({"x-test-peer": "fe80::1"}, _PROTECTED, 404),
                ({"x-test-peer": "::ffff:192.168.1.5"}, _PROTECTED, 404),
                ({"x-test-peer": "203.0.113.7"}, _PROTECTED, 403),
                ({"x-test-peer": "::ffff:203.0.113.7"}, _PROTECTED, 403),
                ({"x-test-peer": "203.0.113.7"}, "/health", 403),
                ({"x-test-peer": "100.64.1.2"}, _PROTECTED, 403),
                ({"x-test-peer": "192.168.1.5", "Forwarded": "for=192.168.1.9"}, "/health", 403),
                ({"x-test-peer": "192.168.1.5", "Via": "1.1 proxy"}, "/health", 403),
                ({"x-test-peer": "192.168.1.5", "CF-Connecting-IP": "203.0.113.7"}, "/health", 403),
            ],
            id="lan",
        ),
        pytest.param(
            access_config("lan", allow_networks=["100.64.0.0/10"]),
            [
                ({"x-test-peer": "100.64.1.2"}, _PROTECTED, 404),
            ],
            id="extra-network",
        ),
        pytest.param(
            _authenticated(),
            [
                ({"x-test-peer": "127.0.0.1"}, _PROTECTED, 401),
                ({"x-test-peer": "127.0.0.1"}, "/health", 200),
                ({"x-test-peer": "203.0.113.7"}, "/health", 403),
                ({"x-test-peer": "203.0.113.7"}, f"https://testserver{_PROTECTED}", 401),
                (_INTERNET, _PROTECTED, 401),
                (_INTERNET, "/health", 200),
                ({**_INTERNET, "X-Forwarded-Proto": "http"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-Proto": "https, http"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-For": "not-an-address"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-For": "203.0.113.7:65536"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-For": "[2001:db8::7]:bad"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-For": "[2001:db8::7"}, "/health", 403),
                (
                    {**_INTERNET, "X-Forwarded-For": "203.0.113.7:51234, [2001:db8::7]:54321"},
                    "/health",
                    200,
                ),
                ({"x-test-peer": _PROXY, "X-Forwarded-Proto": "https"}, "/health", 403),
                ({**_INTERNET, "X-Forwarded-For": _PROXY}, "/health", 403),
                ({"x-test-peer": "10.0.0.3", "X-Forwarded-For": "203.0.113.7"}, "/health", 403),
            ],
            id="authenticated",
        ),
        pytest.param(
            access_config("authenticated", public_url=_PUBLIC_URL, trusted_proxies=["10.0.0.0/24"]),
            [
                ({**_INTERNET, "X-Forwarded-For": "10.0.0.8, 10.0.0.9"}, "/health", 403),
                (
                    {**_INTERNET, "X-Forwarded-For": "198.51.100.1, 203.0.113.7, 10.0.0.9"},
                    "/health",
                    200,
                ),
            ],
            id="proxy-subnet",
        ),
    ],
)
def test_each_mode_admits_only_its_peers_and_transports(
    served: Any,
    subtests: pytest.Subtests,
    access: AccessConfig | None,
    requests: list[tuple[dict[str, str], str, int]],
) -> None:
    _app, client = served(access)
    for headers, url, status in requests:
        with subtests.test(headers=headers, url=url):
            response = client.get(url, headers=headers)
            assert response.status_code == status
            if status in {401, 403}:
                code = "auth_required" if status == 401 else "access_denied"
                body = response.json()
                assert body == {
                    "ok": False,
                    "error": {"code": code, "message": body["error"]["message"]},
                }
                assert response.headers["cache-control"] == "no-store"


def test_every_route_but_the_exempt_ones_needs_a_principal_when_authenticated(
    served: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server_app, "WEBUI_DIST_DIR", _write_webui_build(tmp_path))
    app, client = served(_authenticated())
    exempt = {
        ("GET", "/health"),
        ("HEAD", "/health"),
        ("GET", "/api/auth/status"),
        ("POST", "/api/auth/pair/start"),
        ("POST", "/api/auth/pair/poll"),
        ("GET", "/api/oauth/callback"),
        ("POST", "/api/hooks/{job_id}"),
        ("POST", "/api/inputs/{input_id}"),
        ("GET", "/api/inputs/{input_id}/requests/{request_id}"),
        ("POST", "/_vbot/control/shutdown"),
        ("GET", "/auth/ticket/{ticket}"),
        ("HEAD", "/auth/ticket/{ticket}"),
    }
    capability_prefixes = (
        "/api/files/",
        "/api/preview-assets/",
        "/api/extension-assets/",
        "/api/extension-runs/",
        "/api/widgets/",
    )
    shell = {("GET", "/"), ("HEAD", "/"), ("GET", "/{path:path}"), ("HEAD", "/{path:path}")}

    answered: dict[tuple[str, str], int] = {}
    for route in app.routes:
        if isinstance(route, WebSocketRoute):
            with (
                pytest.raises(WebSocketDisconnect) as closed,
                client.websocket_connect(_concrete(route.path)) as websocket,
            ):
                websocket.receive_text()
            assert closed.value.code == 4401, route.path
            continue
        if isinstance(route, Mount):
            answered[("GET", route.path)] = client.get(f"{route.path}/app.js").status_code
            continue
        assert isinstance(route, Route)
        for method in sorted(route.methods or ()):
            response = client.request(method, _concrete(route.path))
            answered[(method, route.path)] = response.status_code
            capability = method in {"GET", "HEAD"} and route.path.startswith(capability_prefixes)
            if (method, route.path) in exempt or capability:
                assert response.status_code != 401, (method, route.path)
            elif (method, route.path) in shell:
                assert response.status_code == 200, (method, route.path)
                if method == "GET":
                    policy = response.headers["content-security-policy"]
                    assert "frame-ancestors 'none'" in policy
                    # Remote images only over https: plain http would expose the reader.
                    assert "img-src 'self' data: blob: https:;" in policy
                    assert response.headers["referrer-policy"] == "same-origin"
            else:
                assert response.status_code == 401, (method, route.path)
                assert response.headers["www-authenticate"] == "Bearer"

    assert answered[("GET", "/assets")] == 200
    assert answered[("POST", "/api/rpc")] == 401
    # A capability URL exempts only reads of its exact route shapes.
    assert client.post("/api/files/x").status_code == 401
    assert client.get("/api/files/x/y").status_code == 401
    assert client.get("/api/extension-runs/x/other").status_code == 401
    assert client.get("/health/x").status_code == 401
    # No generated API documentation reveals the route table.
    assert client.get("/openapi.json").headers["content-type"].startswith("text/html")
    assert client.get("/docs").headers["content-type"].startswith("text/html")


def test_security_headers_and_the_public_origin(served: Any) -> None:
    _app, client = served(_authenticated())

    https = client.get("https://testserver/health", headers={"x-test-peer": "203.0.113.7"})
    plain = client.get("/health")
    public = client.get("/health", headers={**_INTERNET, "Origin": _PUBLIC_URL})
    foreign = client.get("/health", headers={**_INTERNET, "Origin": "https://attacker.example"})

    assert https.headers["x-content-type-options"] == "nosniff"
    assert https.headers["strict-transport-security"] == "max-age=31536000"
    assert "strict-transport-security" not in plain.headers
    assert (public.status_code, foreign.status_code) == (200, 403)


def test_only_known_host_names_are_answered(served: Any, caplog: pytest.LogCaptureFixture) -> None:
    _app, lan = served(access_config("lan", allow_hosts=["vbot.home.arpa"]))
    _app, internet = served(_authenticated())
    peer = {"x-test-peer": "192.168.1.5"}

    def status(client: TestClient, host: str, headers: dict[str, str]) -> int:
        return client.get("/health", headers={**headers, "Host": host}).status_code

    known = [
        status(lan, host, peer)
        for host in (
            "testserver",
            "localhost:8765",
            "127.0.0.1:8765",
            "[::1]:8765",
            "192.168.1.20",
            "VBOT.home.arpa.:8765",
        )
    ]
    # DNS rebinding: an attacker's name that resolves to this server.
    rebound = lan.get("/health", headers={**peer, "Host": "rebind.attacker.example"})
    doubled = lan.get(
        "/health",
        headers=[("x-test-peer", "192.168.1.5"), ("Host", "testserver"), ("Host", "evil.example")],
    )
    public = status(internet, "vbot.example.org", _INTERNET)
    foreign = status(internet, "attacker.example", _INTERNET)

    assert known == [200] * 6
    assert rebound.status_code == 403
    assert rebound.json()["error"] == {
        "code": "access_denied",
        "message": "Access denied: unknown host name",
    }
    assert doubled.status_code == 403
    assert (public, foreign) == (200, 403)
    assert (
        "Access refused (reason=host_not_allowed client=192.168.1.5 path=/health "
        "host=rebind.attacker.example)"
    ) in caplog.text


def test_the_local_access_token_counts_only_from_direct_loopback(served: Any) -> None:
    _app, client = served(_authenticated())
    same_host_proxy = served(
        access_config("authenticated", public_url=_PUBLIC_URL, trusted_proxies=["127.0.0.1"])
    )[1]
    wrong = {"Authorization": "Bearer vbl_" + "W" * 43}

    direct = client.get(_PROTECTED, headers=_HOST)
    forwarded = client.get(_PROTECTED, headers={**_HOST, "X-Forwarded-For": "127.0.0.1"})
    proxied = client.get(_PROTECTED, headers={**_HOST, **_INTERNET})
    remote_tls = client.get(
        f"https://testserver{_PROTECTED}", headers={**_HOST, "x-test-peer": "192.168.1.5"}
    )
    through_same_host_proxy = same_host_proxy.get(
        _PROTECTED,
        headers={**_HOST, "X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"},
    )
    mistyped = client.get(_PROTECTED, headers=wrong)
    status = client.get("/api/auth/status", headers=_HOST).json()

    assert direct.status_code == 404
    assert [
        response.status_code
        for response in (forwarded, proxied, remote_tls, through_same_host_proxy, mistyped)
    ] == [401] * 5
    assert status == {
        "mode": "authenticated",
        "mode_label": "With login (internet)",
        "authenticated": True,
        "principal": "host",
        "device": None,
    }


def test_modes_without_login_ignore_credentials(served: Any) -> None:
    _app, client = served(access_config("lan"))
    lan = {"x-test-peer": "192.168.1.5"}

    bad_token = client.get(_PROTECTED, headers={**lan, "Authorization": "Bearer vbt_bad"})
    status = client.get("/api/auth/status", headers=lan).json()
    pairing = client.post("/api/auth/pair/start", json={"kind": "cli", "name": "x"}, headers=lan)
    ticket = _rpc(client, "auth.login_ticket", **lan)

    assert bad_token.status_code == 404
    assert status["mode"] == "lan" and status["principal"] == "open"
    assert pairing.status_code == 409 and pairing.json()["error"]["code"] == "auth_disabled"
    assert ticket["error"]["code"] == "auth_disabled"
    assert _rpc(client, "devices.android_setup")["error"]["code"] == "auth_disabled"
    # Devices of an earlier authenticated period stay manageable from the home network.
    assert _rpc(client, "devices.list", **lan) == {"ok": True, "result": {"devices": []}}


def test_android_setup_returns_only_the_https_origin_and_direct_leaf_fingerprint(
    served: Any, tmp_path: Path
) -> None:
    cert, _ = _write_certificate(tmp_path, 1)
    other = Path(cert).read_text()
    cert, key = _write_certificate(tmp_path, 2)
    leaf = Path(cert).read_text()
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf)).hexdigest()
    Path(cert).write_text(leaf + other)
    direct = access_config("authenticated", public_url=_PUBLIC_URL, tls_cert=cert, tls_key=key)
    _, client = served(direct)
    assert _rpc(client, "devices.android_setup")["result"] == {
        "url": _PUBLIC_URL,
        "certificate_sha256": fingerprint,
    }
    _, proxy = served(_authenticated())
    assert _rpc(proxy, "devices.android_setup")["result"] == {"url": _PUBLIC_URL}


def test_android_pairing_needs_https_and_revocation_closes_the_phone_link(
    served: Any, tmp_path: Path
) -> None:
    _, client = served(_authenticated())
    insecure = {"x-test-peer": "127.0.0.1"}
    refused = client.post(
        "/api/auth/pair/start", json={"kind": "android", "name": "Phone"}, headers=insecure
    )
    assert refused.status_code == 403
    started = _pair(client, kind="android")
    assert _rpc(client, "devices.approve", {"code": started["code"]})["ok"]
    assert _poll(client, started, **insecure).status_code == 403
    approved = _poll(client, started).json()
    token = approved["token"]
    device_id = approved["device"]["id"]
    assert approved["device"]["kind"] == "android"
    stored = DeviceStore(tmp_path / "data-0")
    stored.load()
    assert [device.kind for device in stored.devices()] == ["android"]
    record = json.loads(stored.path.read_text())["devices"][0]
    assert (record["kind"], record["native_platform"]) == ("desktop", "android")
    assert (
        client.get(_PROTECTED, headers={**insecure, "Authorization": f"Bearer {token}"}).status_code
        == 401
    )
    bearer = {**_INTERNET, "Authorization": f"Bearer {token}"}
    native_cookie = {**_INTERNET, "Cookie": f"__Host-vbot_device={token}"}
    assert client.get(_PROTECTED, headers=native_cookie).status_code == 401
    ticket = _rpc(client, "auth.login_ticket", {"name": "Phone WebView"}, **bearer)["result"]
    response = client.get(ticket["path"], headers=_INTERNET, follow_redirects=False)
    browser = {**_INTERNET, "Cookie": f"__Host-vbot_device={_cookie(response)}"}
    assert client.get(_PROTECTED, headers=browser).status_code == 404
    hello = {
        "type": "hello",
        "protocol": 1,
        "computer_id": "pc_phone",
        "name": "Phone",
        "instance_id": "inst_phone",
        "key": "x" * 43,
        "platform": "android",
        "capabilities": [],
    }
    for headers, platform in ((browser, "android"), (bearer, "linux")):
        with client.websocket_connect("/ws/computers", headers=headers) as websocket:
            websocket.send_json({**hello, "platform": platform})
            assert websocket.receive_json()["error"]["code"] == "computer_identity_conflict"
    with client.websocket_connect("/ws/computers", headers=bearer) as websocket:
        websocket.send_json(hello)
        welcome = websocket.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["phone_capabilities"] == sorted(PHONE_CAPABILITIES)
        revoked = _rpc(client, "devices.revoke", {"id": device_id})
        assert device_id in revoked["result"]["revoked"]
        with pytest.raises(WebSocketDisconnect) as ended:
            websocket.receive_text()
        assert ended.value.code == 4401
    assert client.get(_PROTECTED, headers=browser).status_code == 401


def test_a_browser_pairs_once_by_code_and_signs_in_with_its_cookie(
    served: Any, tmp_path: Path
) -> None:
    _app, client = served(_authenticated())

    started = _pair(client, name="  Anna's   phone ")
    pending = _poll(client, started).json()
    shown = _rpc(client, "devices.pending", {"code": started["code"].replace("-", "").lower()})
    approved = _rpc(client, "devices.approve", {"code": started["code"]})
    claimed = _poll(client, started)
    # A device whose approved answer got lost asks again and gets the same one.
    again = _poll(client, started)
    cookie = _cookie(claimed)
    signed_in = client.get(
        "/api/auth/status", headers={**_INTERNET, "Cookie": f"__Host-vbot_device={cookie}"}
    )
    listed = _rpc(client, "devices.list", **_INTERNET, Cookie=f"__Host-vbot_device={cookie}")
    # A second cookie of the same name may be planted; which one is meant is unknown.
    shadowed = client.get(
        "/api/auth/status",
        headers={**_INTERNET, "Cookie": f"__Host-vbot_device={cookie}; __Host-vbot_device=x"},
    )

    assert re.fullmatch(r"[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}", started["code"])
    assert (started["expires_in"], started["poll_interval"]) == (600, 2)
    assert pending["status"] == "pending"
    assert shown["result"] | {"requested_at": None, "expires_in": None} == {
        "code": started["code"],
        "name": "Anna's phone",
        "kind": "browser",
        "client": "203.0.113.7",
        "requested_at": None,
        "expires_in": None,
    }
    assert approved["result"] == {"status": "approved", "name": "Anna's phone"}
    body = claimed.json()
    assert body["status"] == "approved" and "token" not in body
    set_cookie = claimed.headers["set-cookie"]
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=34560000"):
        assert attribute.lower() in set_cookie.lower()
    assert again.json() == body and _cookie(again) == cookie
    assert signed_in.json()["device"] == body["device"]
    assert signed_in.json()["principal"] == "device"
    (device,) = listed["result"]["devices"]
    assert device["current"] is True and device["approved_by"] == "host"
    assert device["via"] == "pairing"
    assert device["last_client"] == "203.0.113.7"
    assert shadowed.json()["authenticated"] is False
    assert "set-cookie" not in shadowed.headers
    stored = json.loads((tmp_path / "data-0" / "access" / "devices.json").read_text("utf-8"))
    assert cookie not in json.dumps(stored)


def test_a_denied_or_unknown_pairing_ends_without_a_device(
    served: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, client = served(_authenticated())
    started = _pair(client, kind="desktop")

    unknown = _rpc(client, "devices.approve", {"code": "2222-2222"})
    denied = _rpc(client, "devices.deny", {"code": started["code"]})
    polled = _poll(client, started).json()
    forged = client.post(
        "/api/auth/pair/poll",
        json={"request_id": started["request_id"], "poll_secret": "guess"},
        headers=_INTERNET,
    ).json()
    malformed = client.post(
        "/api/auth/pair/poll",
        content=json.dumps({"request_id": started["request_id"], "poll_secret": "\ud800"}),
        headers={**_INTERNET, "Content-Type": "application/json"},
    )

    def decoder_limit_reached(_body: bytes, **_options: Any) -> object:
        raise RecursionError

    with monkeypatch.context() as decoder:
        decoder.setattr("server._request_bodies.loads", decoder_limit_reached)
        unreadable = _poll(client, started)

    assert unknown["error"]["code"] == "pairing_not_found"
    assert denied["result"]["status"] == "denied"
    assert polled == {"status": "denied"}
    assert forged == {"status": "expired"}
    for response in (malformed, unreadable):
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"
    assert _rpc(client, "devices.list")["result"]["devices"] == []


def test_native_devices_get_their_token_once_and_lose_it_with_their_approvals_when_revoked(
    served: Any,
) -> None:
    _app, client = served(_authenticated())
    device_id, token = _paired_token(client)
    bearer = {**_INTERNET, "Authorization": f"Bearer {token}"}
    other_id, _other = _paired_token(client, kind="desktop")
    waiting = _pair(client, kind="cli")

    admitted = client.get(_PROTECTED, headers=bearer)
    renamed = _rpc(client, "devices.rename", {"id": device_id, "name": "Laptop"}, **bearer)
    approved = _rpc(client, "devices.approve", {"code": waiting["code"]}, **bearer)
    ticket = _rpc(client, "auth.login_ticket", **bearer)["result"]
    others = _rpc(client, "devices.revoke_others", **bearer)
    logged_out = _rpc(client, "devices.logout", **bearer)
    refused = client.get(_PROTECTED, headers=bearer)
    host_logout = _rpc(client, "devices.logout")
    unclaimed = _poll(client, waiting).json()
    redeemed = client.get(ticket["path"], headers=_INTERNET, follow_redirects=False)

    assert admitted.status_code == 404
    assert renamed["result"]["device"]["name"] == "Laptop"
    assert approved["result"]["status"] == "approved"
    assert others["result"] == {"revoked": [other_id]}
    assert logged_out["result"] == {"revoked": [device_id]}
    assert refused.status_code == 401
    assert host_logout["error"]["code"] == "invalid_request"
    # What the revoked device approved but nobody claimed yet goes with it.
    assert unclaimed == {"status": "denied"}
    assert redeemed.status_code == 400
    assert _rpc(client, "devices.list")["result"]["devices"] == []


def test_attachment_cache_validators_cannot_bypass_device_revocation(
    served: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path / "data-0")
    record = store.store("sample.jpg", b"\xff\xd8\xff\xe0" + b"\0" * 32)
    _, client = served(_authenticated(), attachment_store=store)
    started = _pair(client)
    assert _rpc(client, "devices.approve", {"code": started["code"]})["ok"]
    claimed = _poll(client, started)
    signed_in = {**_INTERNET, "Cookie": f"__Host-vbot_device={_cookie(claimed)}"}
    original = f"/api/attachments/{record.id}"
    preview = f"{original}?w=320"
    fallback = client.get(preview, headers=signed_in, follow_redirects=False)
    assert fallback.status_code == 307 and fallback.headers["location"] == original
    first = client.get(original, headers=signed_in)
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-cache"
    validator = {"If-None-Match": first.headers["etag"]}
    assert client.get(original, headers={**signed_in, **validator}).status_code == 304

    read = AsyncMock(side_effect=AssertionError("An unauthorized request read the attachment"))
    monkeypatch.setattr(store, "get_for_download", read)
    for url in (original, preview):
        anonymous = client.get(url, headers={**_INTERNET, **validator})
        assert anonymous.status_code == 401 and anonymous.headers["cache-control"] == "no-store"
    device_id = claimed.json()["device"]["id"]
    assert _rpc(client, "devices.revoke", {"id": device_id})["ok"]
    for url in (original, preview):
        revoked = client.get(url, headers={**signed_in, **validator})
        assert revoked.status_code == 401 and revoked.headers["cache-control"] == "no-store"
    read.assert_not_awaited()


def test_a_login_ticket_signs_in_one_browser_once_and_lands_where_it_asked(served: Any) -> None:
    _app, client = served(_authenticated())
    landing = "/?accessor=desktop&open_agent=main&open_session=s_1%2Fx"
    dead = "__Host-vbot_device=vbt_dev_AAAAAAAAAAAAAAAA_" + "x" * 43

    issued = _rpc(client, "auth.login_ticket", {"name": "Desktop browser", "next": landing})
    # A browser that still sends a dead cookie gets a new device, not a cleared cookie.
    redeemed = client.get(
        issued["result"]["path"], headers={**_INTERNET, "Cookie": dead}, follow_redirects=False
    )
    reused = client.get(issued["result"]["path"], headers=_INTERNET, follow_redirects=False)
    signed_in = {**_INTERNET, "Cookie": f"__Host-vbot_device={_cookie(redeemed)}"}
    status = client.get("/api/auth/status", headers=signed_in)
    # A browser that is signed in already keeps its device.
    again = _rpc(client, "auth.login_ticket", {"name": "Another window"})["result"]
    kept = client.get(again["path"], headers=signed_in, follow_redirects=False)
    rejected = {
        value: _rpc(client, "auth.login_ticket", {"next": value})["error"]["code"]
        for value in (
            "https://attacker.example/",
            "//attacker.example",
            "/\\attacker.example",
            "/a//b",
            "/#fragment",
            "?a=b",
            "/a b",
            "/a\n",
            "/caf\u00e9",
            "/%zz",
            "/auth/ticket/other",
            "/" + "a" * 2048,
            5,
        )
    }

    issued_result = issued["result"]
    assert issued_result == {
        "ticket": issued_result["ticket"],
        "path": f"/auth/ticket/{issued_result['ticket']}",
        "expires_in": 60,
    }
    assert redeemed.status_code == 303 and redeemed.headers["location"] == landing
    assert redeemed.headers.get_list("set-cookie") == [redeemed.headers["set-cookie"]]
    assert redeemed.headers["cache-control"] == "no-store"
    assert redeemed.headers["referrer-policy"] == "no-referrer"
    assert reused.status_code == 400 and "not valid" in reused.text
    assert status.json()["device"]["name"] == "Desktop browser"
    assert kept.status_code == 303 and kept.headers["location"] == "/"
    assert "set-cookie" not in kept.headers
    (device,) = _rpc(client, "devices.list")["result"]["devices"]
    assert (device["via"], device["approved_by"]) == ("ticket", "host")
    assert set(rejected.values()) == {"invalid_request"}


def test_browsers_signed_in_by_ticket_go_with_the_device_that_issued_it(served: Any) -> None:
    app, client = served(_authenticated())

    def ticket_browser(**headers: str) -> tuple[str, dict[str, str]]:
        """Sign a browser in with a ticket of ``headers``' principal; returns id and headers."""
        issued = _rpc(client, "auth.login_ticket", **headers)["result"]
        redeemed = client.get(issued["path"], headers=_INTERNET, follow_redirects=False)
        browser = {**_INTERNET, "Cookie": f"__Host-vbot_device={_cookie(redeemed)}"}
        return client.get("/api/auth/status", headers=browser).json()["device"]["id"], browser

    def device_changes() -> int:
        return sum(
            event["type"] == "resource_changed" and event["payload"] == {"kind": "devices"}
            for event in app.state.event_bus.events
        )

    desktop_id, desktop_token = _paired_token(client, kind="desktop")
    desktop = {**_INTERNET, "Authorization": f"Bearer {desktop_token}"}
    window_id, window = ticket_browser(**desktop)
    nested_id, _nested = ticket_browser(**window)
    waiting = _pair(client, kind="cli")
    assert _rpc(client, "devices.approve", {"code": waiting["code"]}, **desktop)["ok"]
    approved_id = _poll(client, waiting).json()["device"]["id"]
    changes = device_changes()

    revoked = _rpc(client, "devices.revoke", {"id": desktop_id})
    announced = device_changes() - changes
    remaining = [device["id"] for device in _rpc(client, "devices.list")["result"]["devices"]]
    second_id, second_token = _paired_token(client, kind="desktop")
    second_window_id, second_window = ticket_browser(
        **_INTERNET, Authorization=f"Bearer {second_token}"
    )
    others = _rpc(client, "devices.revoke_others", **second_window)
    current = client.get("/api/auth/status", headers=second_window).json()["device"]

    # A pairing the revoked device approved and its device claimed stays.
    assert revoked["result"] == {"revoked": [desktop_id, window_id, nested_id]}
    assert announced == 1
    assert remaining == [approved_id]
    # Signing out every other device keeps the calling one, also when one of them signed it in.
    assert sorted(others["result"]["revoked"]) == sorted([approved_id, second_id])
    assert current["id"] == second_window_id


@pytest.mark.parametrize("action", ["revoke_issuer", "cancel_revoke_issuer", "revoke_others"])
def test_ticket_redemption_in_progress_is_included_in_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    cancel_revocation = action == "cancel_revoke_issuer"

    async def scenario() -> None:
        service = AccessService(_authenticated(), local_token=None)
        await service.start(tmp_path)
        issuer_id, issuer_token = await _service_device(service)
        facts = service.inspect(_internet_scope())
        principal = service.authenticate(
            [(b"authorization", f"Bearer {issuer_token}".encode())], facts
        ).principal
        assert principal is not None
        ticket = service.issue_ticket(principal, "Ticket browser")["ticket"]
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        revoking = asyncio.Event()
        release = threading.Event()
        write = DeviceStore._write

        def pause_ticket_write(store: DeviceStore, devices: Any) -> None:
            if any(device.via == "ticket" for device in devices.values()):
                loop.call_soon_threadsafe(writing.set)
                assert release.wait(2), "ticket write was not released"
            write(store, devices)

        monkeypatch.setattr(DeviceStore, "_write", pause_ticket_write)
        redemption = asyncio.create_task(service.redeem_ticket(ticket, facts))

        async def revoke() -> list[Any]:
            revoking.set()
            if action == "revoke_others":
                return await service.revoke_devices("others", principal)
            return await service.revoke_devices([issuer_id], Principal("host"))

        revocation = None
        try:
            await writing.wait()
            revocation = asyncio.create_task(revoke())
            await revoking.wait()
            if cancel_revocation:
                revocation.cancel()
            release.set()
            redeemed = await redemption
            assert redeemed is not None and redeemed.token is not None
            if cancel_revocation:
                with pytest.raises(asyncio.CancelledError):
                    await revocation
            elif action == "revoke_others":
                removed = await revocation
                assert len(removed) == 1 and removed[0].via == "ticket"
            else:
                removed = await revocation
                assert len(removed) == 2 and removed[0].id == issuer_id
            remaining = service.list_devices(Principal("host"))["devices"]
            assert [d["id"] for d in remaining] == (
                [issuer_id] if action == "revoke_others" else []
            )
            assert (
                service.authenticate(
                    [(b"authorization", f"Bearer {redeemed.token}".encode())], facts
                ).principal
                is None
            )
        finally:
            release.set()
            await asyncio.gather(
                redemption,
                *([revocation] if revocation is not None else []),
                return_exceptions=True,
            )
            await service.close()

    asyncio.run(scenario())


def test_an_unavailable_device_store_answers_503_and_keeps_credentials(
    served: Any, tmp_path: Path
) -> None:
    store = tmp_path / "data-0" / "access" / "devices.json"
    store.parent.mkdir(parents=True)
    store.write_text("{not json", encoding="utf-8")
    app, client = served(_authenticated())
    token = "vbt_dev_aaaaaaaaaaaaaaaa_" + "x" * 43
    bearer = {**_INTERNET, "Authorization": f"Bearer {token}"}
    cookie = {**_INTERNET, "Cookie": f"__Host-vbot_device={token}"}

    protected = client.get(_PROTECTED, headers=bearer)
    status = client.get("/api/auth/status", headers=cookie)
    ticket = client.get("/auth/ticket/" + "t" * 43, headers=cookie, follow_redirects=False)
    page = tmp_path / "preview.html"
    page.write_text("<h1>Preview</h1>", encoding="utf-8")
    delivery = app.state.file_delivery
    preview = delivery.open_preview(str(page))
    bound_preview = delivery.bind_payload({"url": preview["url"]}, "dev_aaaaaaaaaaaaaaaa")
    capability = client.get(bound_preview["url"], headers=_INTERNET)
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/ws", headers=bearer) as websocket,
    ):
        websocket.receive_text()
    # Credentials that cannot be checked are no failed sign-ins: nothing throttles them.
    for _attempt in range(25):
        client.get(_PROTECTED, headers=bearer)
    later = client.get(_PROTECTED, headers=bearer)
    malformed = client.get(_PROTECTED, headers={**_INTERNET, "Authorization": "Bearer vbt_bad"})
    host = client.get(_PROTECTED, headers=_HOST)

    assert protected.status_code == 503
    assert protected.json()["error"]["code"] == "devices_unavailable"
    assert status.status_code == 503 and "set-cookie" not in status.headers
    assert ticket.status_code == 503 and "set-cookie" not in ticket.headers
    assert capability.status_code == 503 and capability.headers.get_list("retry-after") == ["30"]
    assert closed.value.code == 4503
    assert later.status_code == 503
    assert malformed.status_code == 401
    assert host.status_code == 404


@pytest.mark.parametrize("credential", ["cookie", "ticket"])
def test_invalid_credentials_are_throttled_without_blocking_valid_sign_ins(
    served: Any, caplog: pytest.LogCaptureFixture, credential: str
) -> None:
    _app, client = served(_authenticated())
    ticket = credential == "ticket"
    path = "/auth/ticket/" + "t" * 43 if ticket else _PROTECTED
    dead = (
        _INTERNET
        if ticket
        else {**_INTERNET, "Cookie": "__Host-vbot_device=vbt_dev_AAAAAAAAAAAAAAAA_" + "x" * 43}
    )

    first = client.get(path, headers=dead)
    for _attempt in range(19):
        client.get(path, headers=dead)
    throttled = client.get(path, headers=dead)
    host = client.get(_PROTECTED, headers=_HOST)
    issued = _rpc(client, "auth.login_ticket")["result"]
    valid = client.get(issued["path"], headers=_INTERNET, follow_redirects=False)

    assert first.status_code == (400 if ticket else 401)
    if not ticket:
        assert first.headers["set-cookie"].startswith("__Host-vbot_device=;")
    assert throttled.status_code == 429 and int(throttled.headers["retry-after"]) > 0
    assert host.status_code == 404
    assert valid.status_code == 303
    refusals = [r.getMessage() for r in caplog.records if "Access refused" in r.getMessage()]
    reason = "invalid_ticket" if ticket else "invalid_token"
    redacted_path = "/auth/ticket/..." if ticket else "/api/runs/..."
    assert refusals == [f"Access refused (reason={reason} client=203.0.113.7 path={redacted_path})"]
    assert "x" * 43 not in caplog.text
    assert "t" * 43 not in caplog.text


def test_pairing_requests_are_rate_limited_per_client(tmp_path: Path) -> None:
    async def scenario() -> dict[str, list[int]]:
        service = AccessService(_authenticated(), local_token=None)
        await service.start(tmp_path)

        def starts(count: int, *clients: str) -> list[int]:
            answers: list[int] = []
            for attempt in range(count):
                client = clients[attempt % len(clients)]
                scope = _local_scope() if client == "local" else _internet_scope(client=client)
                try:
                    service.pair_start({"kind": "cli", "name": "x"}, service.inspect(scope))
                    answers.append(200)
                except AccessError as exc:
                    answers.append(exc.status)
            return answers

        answers = {
            "one_client": starts(11, "203.0.113.7"),
            # An IPv6 client counts by its /64: its addresses share one budget.
            "one_v6_network": starts(11, *(f"2001:db8:1:2::{n}" for n in range(1, 12))),
            "next_v6_network": starts(1, "2001:db8:1:3::1"),
            # The rest of the shared budget, then one more client.
            "everyone": starts(80, *(f"198.51.100.{n}" for n in range(8))),
            # This computer's own clients pair even when the shared budget is spent.
            "this_computer": starts(11, "local"),
        }
        # Choosing another loopback source cannot multiply the local budget.
        scope = {**_local_scope(), "client": ("127.0.0.2", 40000)}
        with pytest.raises(AccessError) as another_loopback:
            service.pair_start({"kind": "cli", "name": "x"}, service.inspect(scope))
        assert another_loopback.value.code == "rate_limited"
        await service.close()
        return answers

    answers = asyncio.run(scenario())

    assert answers["one_client"] == [200] * 10 + [429]
    assert answers["one_v6_network"] == [200] * 10 + [429]
    assert answers["next_v6_network"] == [200]
    assert answers["everyone"] == [200] * 79 + [429]
    assert answers["this_computer"] == [200] * 10 + [429]


def test_a_full_pairing_table_makes_room_at_the_expense_of_the_crowding_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_pairing, "MAX_PENDING_PAIRINGS", 3)
    monkeypatch.setattr(_pairing, "MAX_LOCAL_PENDING_PAIRINGS", 3)

    async def scenario() -> dict[str, Any]:
        service = AccessService(_authenticated(), local_token=None)
        await service.start(tmp_path)

        def start(client: str) -> dict[str, Any]:
            scope = _local_scope() if client == "local" else _internet_scope(client=client)
            return service.pair_start({"kind": "cli", "name": "x"}, service.inspect(scope))

        async def status(started: dict[str, Any]) -> str:
            payload, _cookie = await service.pair_poll(started, service.inspect(_local_scope()))
            return str(payload["status"])

        crowding = [start("203.0.113.7"), start("203.0.113.7")]
        other = start("198.51.100.4")
        newcomer = start("198.51.100.5")
        local = [start("local") for _attempt in range(3)]
        replacement = start("local")
        outcome: dict[str, Any] = {
            "crowding": [await status(started) for started in crowding],
            "other": await status(other),
            "newcomer": await status(newcomer),
            "local": [await status(started) for started in local],
            "local_replacement": await status(replacement),
        }
        for started in (other, newcomer):
            service.decide_pairing(started["code"], Principal("host"), approved=True)
        denied = crowding[1]
        service.decide_pairing(denied["code"], Principal("host"), approved=False)
        outcome["first_denial"] = await status(denied)
        with pytest.raises(AccessError) as exc:
            start("198.51.100.6")
        outcome["decided_table"] = exc.value.status
        outcome["retried_denial"] = await status(denied)
        await service.close()
        return outcome

    assert asyncio.run(scenario()) == {
        "crowding": ["expired", "pending"],
        "other": "pending",
        "newcomer": "pending",
        # This computer's requests are not counted and never make room.
        "local": ["expired", "pending", "pending"],
        "local_replacement": "pending",
        # Approved requests and outcomes within their retry grace stay available.
        "first_denial": "denied",
        "decided_table": 429,
        "retried_denial": "denied",
    }


def test_websockets_are_refused_with_close_codes_and_end_when_the_device_is_revoked(
    served: Any,
) -> None:
    _app, client = served(_authenticated())
    _lan_app, lan = served(access_config("lan"))
    device_id, token = _paired_token(client)

    with (
        pytest.raises(WebSocketDisconnect) as unauthenticated,
        client.websocket_connect("/ws", headers=_INTERNET) as websocket,
    ):
        websocket.receive_text()
    with (
        pytest.raises(WebSocketDisconnect) as foreign,
        lan.websocket_connect("/ws", headers={"x-test-peer": "203.0.113.7"}) as websocket,
    ):
        websocket.receive_text()
    # Some proxies forward a WebSocket upgrade as wss.
    with client.websocket_connect(
        "/ws", headers={**_INTERNET, "X-Forwarded-Proto": "wss", "Authorization": f"Bearer {token}"}
    ) as websocket:
        hello = websocket.receive_json()
        revoked = _rpc(client, "devices.revoke", {"id": device_id})
        with pytest.raises(WebSocketDisconnect) as ended:
            while True:
                websocket.receive_text()

    assert (unauthenticated.value.code, foreign.value.code) == (4401, 4403)
    assert hello["type"] == "connection_ready"
    assert revoked["result"] == {"revoked": [device_id]}
    assert ended.value.code == 4401


def test_only_the_rpc_request_itself_acts_for_its_principal(
    served: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = served(_authenticated())
    seen: dict[str, Principal | None] = {}

    async def later() -> Principal | None:
        return current_principal()

    async def probe(_state: Any, _params: Any) -> dict[str, Any]:
        seen["request"] = current_principal()
        # Runs and other work a request starts inherit its context, not its principal.
        seen["spawned"] = await asyncio.get_running_loop().create_task(later())
        return {}

    monkeypatch.setitem(methods.METHODS, "test.principal", probe)
    answered = _rpc(client, "test.principal")
    direct = asyncio.run(dispatch_rpc(app.state, {"method": "devices.list", "params": {}}))

    assert answered == {"ok": True, "result": {}}
    assert seen == {"request": Principal("host"), "spawned": None}
    assert direct["error"]["code"] == "access_denied"


def _cookie(response: Any) -> str:
    match = re.match(r"__Host-vbot_device=([^;]+)", response.headers["set-cookie"])
    assert match is not None
    return match.group(1)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _write_webui_build(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "webui" / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text('<div id="app"></div>', encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('webui');", encoding="utf-8")
    return dist_dir


def _internet_scope(
    path: str = "/api/auth/pair/start",
    *headers: tuple[bytes, bytes],
    spec: str = "2.3",
    client: str = "203.0.113.7",
) -> dict[str, Any]:
    """An HTTP scope as uvicorn builds it for a browser behind the trusted proxy."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"vbot.example.org"),
            (b"x-forwarded-for", client.encode()),
            (b"x-forwarded-proto", b"https"),
            *headers,
        ],
        "client": (_PROXY, 40000),
        "server": ("127.0.0.1", 8765),
    }


def _local_scope(path: str = "/api/auth/pair/start") -> dict[str, Any]:
    """An HTTP scope of a client on this computer, connected directly."""
    return {
        **_internet_scope(path),
        "headers": [(b"host", b"127.0.0.1:8765")],
        "client": ("127.0.0.1", 40000),
    }


def test_http_and_websocket_wait_for_listener_startup(tmp_path: Path) -> None:
    async def exercise() -> None:
        ready = asyncio.Event()
        app = create_app(runtime=ServerStubRuntime(tmp_path), listener_ready=ready)
        async with app.router.lifespan_context(app):
            http_send, ws_send = AsyncMock(), AsyncMock()
            http = _local_scope("/health")
            ws = {**_local_scope("/missing"), "type": "websocket", "scheme": "ws"}
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(app(http, AsyncMock(), http_send))
                tasks.create_task(app(ws, AsyncMock(), ws_send))
                await asyncio.sleep(0)
                assert not http_send.called and not ws_send.called
                ready.set()
            assert http_send.await_args_list[0].args[0]["status"] == 200
            assert ws_send.await_args_list[0].args[0]["type"] == "websocket.close"

    asyncio.run(exercise())


async def _service_device(service: AccessService, kind: str = "cli") -> tuple[str, str]:
    """Pair a device through the service as the host approves it; returns id and token."""
    facts = service.inspect(_internet_scope("/api/auth/pair/start"))
    started = service.pair_start({"kind": kind, "name": "Laptop"}, facts)
    service.decide_pairing(started["code"], Principal("host"), approved=True)
    approved, _cookie_token = await service.pair_poll(started, facts)
    return approved["device"]["id"], approved["token"]


@pytest.mark.parametrize("spec", ["2.3", "2.4"])
def test_a_device_event_stream_ends_when_the_device_is_revoked(tmp_path: Path, spec: str) -> None:
    from core.utils.workers import settle_before_cancelling

    async def events() -> AsyncIterator[str]:
        yield "data: ready\n\n"
        await asyncio.Event().wait()

    answering = asyncio.Event()
    admission = asyncio.Lock()
    body_waiting = asyncio.Event()
    admission_waiting = asyncio.Event()
    durable_started = asyncio.Event()
    effects: list[str] = []

    async def durable_change() -> None:
        durable_started.set()
        await answering.wait()
        effects.append("durable")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["path"].endswith("/events"):
            await StreamingResponse(events(), media_type="text/event-stream")(scope, receive, send)
            return
        if scope["path"].endswith("/body"):
            await receive()
            effects.append("body")
        elif scope["path"].endswith("/admission"):
            admission_waiting.set()
            async with admission:
                effects.append("admission")
        elif scope["path"].endswith("/durable"):
            await settle_before_cancelling(durable_change())
        # A slow answer: it starts only after the revocation.
        await answering.wait()
        await JSONResponse({"ok": True})(scope, receive, send)

    async def scenario() -> tuple[dict[str, list[dict[str, Any]]], list[asyncio.Task[None]], int]:
        service = AccessService(_authenticated(), local_token=None)
        await service.start(tmp_path)
        device_id, token = await _service_device(service)
        sent: dict[str, list[dict[str, Any]]] = {
            name: [] for name in ("stream", "answer", "body", "admission", "durable")
        }
        streaming = asyncio.Event()
        never = asyncio.Event()

        def sender(name: str) -> Any:
            async def send(message: MutableMapping[str, Any]) -> None:
                sent[name].append(dict(message))
                streaming.set()

            return send

        async def receive() -> dict[str, Any]:
            await never.wait()
            return {"type": "http.disconnect"}

        async def delayed_body() -> dict[str, Any]:
            body_waiting.set()
            try:
                await answering.wait()
            except asyncio.CancelledError:
                # A body arriving concurrently with revocation must not reach
                # dispatch, even if its reader settles before returning.
                await answering.wait()
            return {"type": "http.request", "body": b"{}", "more_body": False}

        def request(path: str, name: str) -> asyncio.Task[None]:
            bearer = (b"authorization", f"Bearer {token}".encode())
            scope = _internet_scope(path, bearer, spec=spec)
            guard = AccessGuard(app, service=service)
            return asyncio.create_task(
                guard(scope, delayed_body if name == "body" else receive, sender(name))
            )

        stream = request("/api/runs/run_1/events", "stream")
        answer = request("/api/runs/run_1", "answer")
        async with admission:
            body = request("/api/probe/body", "body")
            waiting = request("/api/probe/admission", "admission")
            durable = request("/api/probe/durable", "durable")
            await asyncio.gather(
                streaming.wait(),
                body_waiting.wait(),
                admission_waiting.wait(),
                durable_started.wait(),
            )
            open_requests = service.connections.count(device_id)
            await service.revoke_devices([device_id], Principal("host"))
        answering.set()
        tasks = [stream, answer, body, waiting, durable]
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        await service.close()
        return sent, tasks, open_requests

    sent, tasks, open_requests = asyncio.run(scenario())

    assert open_requests == 5
    # The stream ends cleanly; the request task carries no leftover cancellation.
    assert sent["stream"][0]["type"] == "http.response.start"
    assert sent["stream"][-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert all(not task.cancelled() and task.cancelling() == 0 for task in tasks)
    assert effects == ["durable"]
    # An answer that starts after the revocation is refused instead.
    for name in ("answer", "body", "admission", "durable"):
        start, body = sent[name]
        assert start["status"] == 401
        assert json.loads(body["body"])["error"]["code"] == "auth_required"


def test_pairing_requests_and_login_tickets_expire(tmp_path: Path) -> None:
    clock = [1_000.0]
    host = Principal("host")

    async def scenario() -> dict[str, Any]:
        service = AccessService(_authenticated(), local_token=None, clock=lambda: clock[0])
        await service.start(tmp_path)
        facts = service.inspect(_internet_scope("/api/auth/pair/start"))
        started = service.pair_start({"kind": "browser", "name": "Phone"}, facts)
        native = service.pair_start({"kind": "cli", "name": "Laptop"}, facts)
        service.decide_pairing(native["code"], host, approved=True)
        # Concurrent polls share one claim: one device, one token.
        claimed, concurrent = await asyncio.gather(
            service.pair_poll(native, facts), service.pair_poll(native, facts)
        )
        ticket = service.issue_ticket(host, "Desktop browser")["ticket"]
        kept = service.issue_ticket(host, None)["ticket"]
        clock[0] += 59
        outcomes: dict[str, Any] = {
            "ticket_in_time": await service.redeem_ticket(kept, facts) is not None,
            "ticket_reused": await service.redeem_ticket(kept, facts),
            "pending_in_time": (await service.pair_poll(started, facts))[0]["status"],
            "claim_shared": claimed == concurrent and "token" in claimed[0],
            "claim_repeated": await service.pair_poll(native, facts) == claimed,
        }
        clock[0] += 2
        outcomes["ticket_late"] = await service.redeem_ticket(ticket, facts)
        outcomes["claim_late"] = (await service.pair_poll(native, facts))[0]
        clock[0] += 540
        outcomes["pairing_late"] = (await service.pair_poll(started, facts))[0]
        with pytest.raises(AccessError) as late_code:
            service.pending_pairing(started["code"], host)
        outcomes["approve_late"] = late_code.value.code
        outcomes["devices"] = len(service.list_devices(host)["devices"])
        await service.close()
        return outcomes

    assert asyncio.run(scenario()) == {
        "ticket_in_time": True,
        "ticket_reused": None,
        "pending_in_time": "pending",
        "claim_shared": True,
        "claim_repeated": True,
        "ticket_late": None,
        # The claimed answer, with its token, is kept for the grace period only.
        "claim_late": {"status": "expired"},
        "pairing_late": {"status": "expired"},
        "approve_late": "pairing_not_found",
        "devices": 2,
    }


def test_devices_idle_for_ninety_days_are_removed_at_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="vbot.server.access")
    paired_at = datetime(2026, 1, 1, tzinfo=UTC)
    now = [paired_at]
    host = Principal("host")

    def service() -> AccessService:
        return AccessService(_authenticated(), local_token=None, utc_now=lambda: now[0])

    async def scenario() -> tuple[str | None, list[str], str, str]:
        first = service()
        await first.start(tmp_path)
        idle_id, _idle_token = await _service_device(first)
        used_id, used_token = await _service_device(first)
        await first.close()
        now[0] = paired_at + timedelta(days=89)
        second = service()
        await second.start(tmp_path)
        facts = second.inspect(_internet_scope("/api/runs"))
        signed_in = second.authenticate(
            [(b"authorization", f"Bearer {used_token}".encode())], facts
        )
        await second.close()
        now[0] = paired_at + timedelta(days=91)
        third = service()
        await third.start(tmp_path)
        remaining = [device["id"] for device in third.list_devices(host)["devices"]]
        await third.close()
        actor = signed_in.principal.actor if signed_in.principal else None
        return actor, remaining, idle_id, used_id

    signed_in, remaining, idle_id, used_id = asyncio.run(scenario())

    # Use moves the expiry on; the device left idle is gone after a restart.
    assert signed_in == used_id
    assert remaining == [used_id]
    assert f"Device expired (device={idle_id} idle_days=90)" in caplog.text


def test_rate_limits_and_the_refusal_log_stay_bounded_under_a_flood(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [0.0]
    window = SlidingWindow(3, 60, clock=lambda: clock[0], max_keys=2)
    flushes: list[Any] = []
    refusals = RefusalLog(
        logging.getLogger("vbot.test.refusals"),
        interval=60,
        schedule=lambda _delay, flush: flushes.append(flush),
    )

    for _attempt in range(1000):
        window.record("flood")
    kept = len(window._events["flood"])
    blocked = window.blocked("flood")
    window.record("second")
    window.record("third")
    for n in range(50):
        refusals.refused("invalid_token", client=f"203.0.113.{n}", detail="path=/api/rpc")
    flushes.pop()()

    # One key keeps only the events that decide its limit; the oldest key goes first.
    assert kept == 3
    assert blocked == 60 and window.blocked("flood") is None
    # A summary names a bounded number of clients, however many there were.
    summary = caplog.records[-1].getMessage()
    assert summary.startswith("Access refused repeatedly (reason=invalid_token count=49 clients=")
    assert summary.count("203.0.113.") == 10
    assert summary.endswith(",... interval=60s)")


_WEBHOOK = "/api/hooks/cron_hook"
_WEBHOOK_SECRET = "vbw_" + "S" * 43
_WEBHOOK_PROOF = {**_INTERNET, "Authorization": f"Bearer {_WEBHOOK_SECRET}"}


class _WebhookCron(StubJobService):
    """Cron as the webhook route sees it: job ``cron_hook`` takes ``_WEBHOOK_SECRET``."""

    def __init__(self) -> None:
        super().__init__()
        self.receipt = "accepted"
        self.bound: tuple[str, str] | None = None
        self.received: list[tuple[str, list[tuple[str, str]], bytes]] = []

    @override
    def bind_webhook_url(self, base_url: str, reach: str) -> None:
        self.bound = (base_url, reach)

    @override
    async def receive_webhook(self, job_id: str, headers: Any, body: bytes) -> str:
        self.received.append((job_id, list(headers), body))
        proof = ("authorization", f"Bearer {_WEBHOOK_SECRET}")
        return self.receipt if job_id == "cron_hook" and proof in headers else "refused"


def test_a_webhook_request_proves_its_job_secret_instead_of_a_vbot_credential(
    served: Any, caplog: pytest.LogCaptureFixture
) -> None:
    cron = _WebhookCron()
    _app, client = served(_authenticated(), cron_service=cron)
    _lan_app, lan = served(access_config("lan"), cron_service=cron)
    payload = b'{"action": "opened"}'

    accepted = client.post(
        _WEBHOOK, content=payload, headers={**_WEBHOOK_PROOF, "Content-Type": "application/json"}
    )
    unknown = client.post("/api/hooks/cron_other", content=b"{}", headers=_WEBHOOK_PROOF)
    wrong = client.post(
        _WEBHOOK, content=b"{}", headers={**_INTERNET, "Authorization": "Bearer vbw_guess"}
    )
    bare = client.post(_WEBHOOK, content=b"{}", headers=_INTERNET)
    read = client.get(_WEBHOOK, headers=_INTERNET)
    nested = client.post(f"{_WEBHOOK}/more", headers=_INTERNET)
    cron.receipt = "invalid_encoding"
    invalid = client.post(_WEBHOOK, content=b"\xff", headers=_WEBHOOK_PROOF)
    cron.receipt = "unavailable"
    unstored = client.post(_WEBHOOK, content=b"{}", headers=_WEBHOOK_PROOF)
    foreign = lan.post(
        _WEBHOOK,
        content=b"{}",
        headers={"x-test-peer": "203.0.113.7", "Authorization": f"Bearer {_WEBHOOK_SECRET}"},
    )

    assert (accepted.status_code, accepted.json()) == (202, {"ok": True})
    assert accepted.headers["cache-control"] == "no-store"
    job_id, headers, body = cron.received[0]
    assert (job_id, body) == ("cron_hook", payload)
    assert ("content-type", "application/json") in headers
    # An unknown job and a wrong or missing secret get the same answer: none reveals a job.
    not_found = {"ok": False, "error": {"code": "not_found", "message": "Not found"}}
    assert [(r.status_code, r.json()) for r in (unknown, wrong, bare)] == [(404, not_found)] * 3
    assert "www-authenticate" not in wrong.headers
    # Only a POST to the exact route shape goes without a vBot credential.
    assert (read.status_code, nested.status_code) == (401, 401)
    assert (invalid.status_code, invalid.json()["error"]["code"]) == (400, "invalid_encoding")
    assert "UTF-8" in invalid.json()["error"]["message"]
    assert (unstored.status_code, unstored.headers["retry-after"]) == (503, "30")
    # The access mode's peer rules hold: that request never reaches Cron.
    assert foreign.status_code == 403
    assert len(cron.received) == 6
    refusals = [r.getMessage() for r in caplog.records if "Access refused" in r.getMessage()]
    expected = "Access refused (reason=webhook_refused client=203.0.113.7 path=/api/hooks/...)"
    assert expected in refusals
    assert not any("invalid_token" in line for line in refusals)
    assert _WEBHOOK_SECRET not in caplog.text
    assert "opened" not in caplog.text


@pytest.mark.parametrize(
    "method,path",
    [("POST", "/api/inputs/in_test"), ("GET", "/api/inputs/in_test/requests/req_test")],
)
def test_task_input_secrets_are_not_counted_as_device_credentials(served, caplog, method, path):
    from types import SimpleNamespace

    receipt = {"status": "queued", "status_url": "/api/inputs/in_test/requests/req_test"}
    inputs = SimpleNamespace(
        authenticate=AsyncMock(return_value=True),
        submit=AsyncMock(return_value=receipt),
        result=AsyncMock(return_value=receipt),
    )
    cron = _WebhookCron()
    cron.tasks = inputs
    _app, client = served(_authenticated(), cron_service=cron)
    for _ in range(24):
        response = client.request(
            method,
            path,
            json={"prompt": "task"} if method == "POST" else None,
            headers={**_INTERNET, "Authorization": "Bearer vbi_test-secret"},
        )
        assert response.status_code == (202 if method == "POST" else 200)
    assert "invalid_token" not in caplog.text
    assert "vbi_test-secret" not in caplog.text


def test_webhook_requests_are_capped_in_size_and_rate_per_client(
    served: Any, caplog: pytest.LogCaptureFixture
) -> None:
    cron = _WebhookCron()
    _app, client = served(_authenticated(), cron_service=cron)
    limit = 256 * 1024
    too_large = {
        "ok": False,
        "error": {"code": "too_large", "message": f"The request body exceeds {limit} bytes"},
    }

    largest = client.post(_WEBHOOK, content=b"x" * limit, headers=_WEBHOOK_PROOF)
    declared = client.post(_WEBHOOK, content=b"x" * (limit + 1), headers=_WEBHOOK_PROOF)
    streamed = client.post(_WEBHOOK, content=iter([b"x" * limit, b"x"]), headers=_WEBHOOK_PROOF)
    guesses = [
        client.post(_WEBHOOK, headers={**_INTERNET, "Authorization": "Bearer vbw_guess"})
        for _attempt in range(20)
    ]
    after_guessing = client.post(_WEBHOOK, headers=_WEBHOOK_PROOF)
    flooding = {**_WEBHOOK_PROOF, "X-Forwarded-For": "198.51.100.9"}
    flood = [client.post(_WEBHOOK, headers=flooding).status_code for _attempt in range(61)]
    calm = client.post(_WEBHOOK, headers={**_WEBHOOK_PROOF, "X-Forwarded-For": "198.51.100.10"})

    assert largest.status_code == 202
    assert [(r.status_code, r.json()) for r in (declared, streamed)] == [(413, too_large)] * 2
    assert {r.status_code for r in guesses} == {404}
    # Refused secrets lock their client out for a while, even with the right secret.
    assert after_guessing.status_code == 429
    assert int(after_guessing.headers["retry-after"]) > 0
    assert flood == [202] * 60 + [429]
    assert calm.status_code == 202
    assert len(cron.received) == 1 + 20 + 60 + 1
    refusals = {r.getMessage() for r in caplog.records if "Access refused" in r.getMessage()}
    for reason in ("webhook_too_large", "webhook_rate_limited"):
        assert any(f"reason={reason} " in line for line in refusals), reason


@pytest.mark.parametrize(
    ("access", "listen_host", "url", "reach"),
    [
        (_authenticated(), "0.0.0.0", _PUBLIC_URL, "internet"),
        (None, "127.0.0.1", "http://127.0.0.1:8765", "computer"),
        (None, "::1", "http://[::1]:8765", "computer"),
        (access_config("lan"), "192.168.1.5", "http://192.168.1.5:8765", "network"),
        (access_config("lan"), "0.0.0.0", None, "network"),
    ],
)
def test_webhook_urls_start_with_an_address_their_callers_reach(
    served: Any, access: AccessConfig | None, listen_host: str, url: str | None, reach: str
) -> None:
    cron = _WebhookCron()
    bind: ServerBindState = {"listen_host": listen_host, "listen_port": 8765, "port_source": "cli"}

    served(access, server_bind=bind, cron_service=cron)

    assert cron.bound is not None
    bound_url, bound_reach = cron.bound
    assert bound_reach == reach
    if url is None:
        # Every interface: this computer's name, which the access guard answers to.
        host = urlsplit(bound_url).hostname
        assert host in machine_host_names() | {"127.0.0.1"}
        assert bound_url == f"http://{host}:8765"
    else:
        assert bound_url == url


@pytest.mark.parametrize(
    ("bind_host", "beyond"),
    [("127.0.0.1", False), ("localhost", False), ("0.0.0.0", True), ("::", True)],
)
def test_restricted_agents_learn_what_reaches_the_server_beyond_loopback(
    monkeypatch: pytest.MonkeyPatch, bind_host: str, beyond: bool
) -> None:
    addresses = ["192.168.1.20", "fe80::1"]
    monkeypatch.setattr(access_rules, "interface_addresses", lambda: tuple(addresses))
    clock = [0.0]
    config = access_config("lan", allow_hosts=["vbot.home.arpa"])
    policy = host_policy(config, bind_host=bind_host)
    hosts = ServerHosts(policy, bind_host=bind_host, clock=lambda: clock[0])

    first = hosts()
    addresses.append("192.168.1.21")
    cached = hosts()
    clock[0] += ServerHosts.REFRESH_SECONDS
    refreshed = hosts()

    if not beyond:
        assert first == cached == refreshed == ()
        return
    assert {"192.168.1.20", "fe80::1", "vbot.home.arpa", "localhost"} <= set(first)
    assert policy.names <= set(first)
    assert cached == first
    assert "192.168.1.21" in refreshed
