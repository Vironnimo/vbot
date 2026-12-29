"""HTTP edge of the server app: origin guard, RPC body guard, OAuth callback and WebUI serving."""

from __future__ import annotations

import gzip
import json
import logging
import os
from collections.abc import Callable
from compression import zstd
from pathlib import Path
from threading import get_ident
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]

import server.app as server_app
from core.access.config import AccessConfig, access_config
from core.utils.config import DEFAULT_PORT
from server._request_bodies import JSON_REQUEST_BODY_MAX_BYTES
from server.app import WEBUI_DOCUMENT_CACHE_HEADERS, create_app
from server.rpc.dispatcher import dispatch_rpc
from tests.server.app_test_support import ServerStubRuntime

_SAME_ORIGIN = f"http://127.0.0.1:{DEFAULT_PORT}"


@pytest.mark.parametrize(
    ("public_url", "same_origin", "other_origin"),
    [
        (None, _SAME_ORIGIN, _SAME_ORIGIN.replace("http:", "https:")),
        ("https://vbot.example.org.", "https://vbot.example.org.", "https://vbot.example.org"),
        (
            "https://[2001:0db8:0:0:0:0:0:1]",
            "https://[2001:db8::1]",
            "https://[2001:db8::2]",
        ),
        (
            "https://[::ffff:192.0.2.1]",
            "https://[::ffff:c000:201]",
            "https://192.0.2.1",
        ),
    ],
)
def test_browser_origin_guard_admits_only_the_served_origin(
    tmp_path: Path, public_url: str | None, same_origin: str, other_origin: str
) -> None:
    access = (
        None
        if public_url is None
        else access_config("authenticated", public_url=public_url, trusted_proxies=["127.0.0.1"])
    )
    app = create_app(runtime=ServerStubRuntime(tmp_path), access=access)
    headers = {"Host": urlsplit(same_origin).netloc}
    if public_url is not None:
        headers.update({"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"})
    foreign_origins = [
        "https://attacker.example",
        f"http://testserver:{DEFAULT_PORT}",
        "https://testserver",
        "null",
        other_origin,
    ]

    with TestClient(app, headers=headers) as client:
        foreign = [client.get("/health", headers={"origin": origin}) for origin in foreign_origins]
        # A rebinding page cannot pass by making Host match its own Origin.
        rebinding = client.get(
            "/health", headers={"origin": "http://attacker.example", "host": "attacker.example"}
        )
        same = client.get("/health", headers={"origin": same_origin})
        without_origin = client.get("/health")

    assert [response.status_code for response in [*foreign, rebinding]] == [403] * 6
    assert same.json() == without_origin.json() == {"status": "ok"}


@pytest.mark.parametrize(
    ("listen_host", "requests"),
    [
        (
            "0.0.0.0",
            [
                ("192.168.10.25:8420", "http://192.168.10.25:8420", 200),
                ("attacker.example:8420", "http://attacker.example:8420", 403),
                ("192.168.10.25:8420", "http://192.168.10.99:8420", 403),
                ("vbot.home.arpa:8420", "http://vbot.home.arpa:8420", 200),
                ("localhost:8420", "http://localhost:8420", 200),
                ("testserver:8420", "http://testserver:8420", 200),
                ("VBOT.home.arpa.:8420", "http://vbot.home.arpa.:8420", 200),
                ("vbot.home.arpa:8420", "http://testserver:8420", 403),
                ("vbot.home.arpa:8420", "http://vbot.home.arpa:8421", 403),
                ("vbot.home.arpa:8420", "https://vbot.home.arpa:8420", 403),
            ],
        ),
        ("::", [("[fd00::25]:8420", "http://[fd00::25]:8420", 200)]),
        ("127.0.0.1", [("localhost:8420", "http://localhost:8420", 200)]),
    ],
)
def test_bind_admits_same_origin_ip_and_known_host_requests_only(
    tmp_path: Path, listen_host: str, requests: list[tuple[str, str, int]]
) -> None:
    app = create_app(
        runtime=ServerStubRuntime(tmp_path),
        server_bind={"listen_host": listen_host, "listen_port": 8420, "port_source": "cli"},
        access=access_config("lan", allow_hosts=["vbot.home.arpa"]),
    )

    with TestClient(app) as client:
        observed = [
            (host, origin, client.get("/health", headers={"host": host, "origin": origin}))
            for host, origin, _status in requests
        ]

    assert [(host, origin, response.status_code) for host, origin, response in observed] == (
        requests
    )


class _Redirects:
    """Records what the server binds and delivers; only ``pending`` is awaited."""

    def __init__(self) -> None:
        self.callback_url: str | None = "unbound"
        self.delivered: list[dict[str, str]] = []

    def bind(self, callback_url: str | None) -> None:
        self.callback_url = callback_url

    def deliver(self, params: dict[str, str]) -> bool:
        self.delivered.append(params)
        return params.get("state") == "pending"


@pytest.mark.parametrize(
    ("listen_host", "access", "callback_url"),
    [
        ("0.0.0.0", None, "http://127.0.0.1:8421/api/oauth/callback"),
        ("::", None, "http://[::1]:8421/api/oauth/callback"),
        ("192.168.1.5", None, None),
        # With login, every browser comes back through the public URL.
        (
            "127.0.0.1",
            access_config(
                "authenticated",
                public_url="https://vbot.example.org",
                trusted_proxies=["10.0.0.2"],
            ),
            "https://vbot.example.org/api/oauth/callback",
        ),
    ],
)
def test_oauth_callback_completes_only_the_awaited_sign_in(
    tmp_path: Path, listen_host: str, access: AccessConfig | None, callback_url: str | None
) -> None:
    redirects = _Redirects()
    app = create_app(
        runtime=ServerStubRuntime(tmp_path, oauth_redirects=redirects),
        server_bind={"listen_host": listen_host, "listen_port": 8421, "port_source": "cli"},
        access=access,
    )

    with TestClient(app) as client:
        received = client.get("/api/oauth/callback?code=abc&state=pending")
        unknown = client.get("/api/oauth/callback?code=abc&state=other")
        # A repeated parameter is ambiguous and never reaches a sign-in.
        repeated = client.get("/api/oauth/callback?code=abc&state=pending&state=other")

    assert redirects.callback_url == callback_url
    assert received.status_code == 200
    assert "You can close this tab" in received.text
    assert [unknown.status_code, repeated.status_code] == [400, 400]
    assert "Start the sign-in again" in unknown.text
    assert redirects.delivered == [
        {"code": "abc", "state": "pending"},
        {"code": "abc", "state": "other"},
    ]
    # The page's address carries the code: it is never cached, framed or referred onward.
    assert received.headers["cache-control"] == "no-store"
    assert received.headers["referrer-policy"] == "no-referrer"
    assert received.headers["content-security-policy"].startswith("default-src 'none'")


def test_rpc_endpoint_rejects_unsafe_bodies_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dispatched: list[object] = []

    async def record_dispatch(_state: Any, payload: object) -> dict[str, object]:
        dispatched.append(payload)
        return {"ok": True, "result": {}}

    monkeypatch.setattr(server_app, "dispatch_rpc", record_dispatch)
    app = create_app(runtime=ServerStubRuntime(tmp_path))
    json_type = {"content-type": "application/json"}
    body = '{"method":"terminal.start"}'

    with TestClient(app) as client:
        oversized = client.post(
            "/api/rpc", content=b"x" * (JSON_REQUEST_BODY_MAX_BYTES + 1), headers=json_type
        )
        # A cross-origin simple request is refused before its media type matters.
        cross_origin = client.post(
            "/api/rpc",
            content=body,
            headers={"content-type": "text/plain", "origin": "https://attacker.example"},
        )
        wrong_media_type = client.post(
            "/api/rpc", content=body, headers={"content-type": "text/plain", "origin": _SAME_ORIGIN}
        )
        malformed = [
            client.post("/api/rpc", content=content, headers=json_type)
            for content in (
                "{",
                b"\xff",
                '{"method":"agent.list","params":{"n":NaN}}',
                '{"method":"agent.list","params":{"n":1e999}}',
            )
        ]
        accepted = client.post("/api/rpc", json={"method": "agent.list"})

    assert [oversized.status_code, cross_origin.status_code, wrong_media_type.status_code] == [
        413,
        403,
        415,
    ]
    for response in malformed:
        assert response.status_code == 200
        assert response.json() == {
            "ok": False,
            "error": {"code": "invalid_request", "message": "RPC request body must be valid JSON"},
        }
    assert accepted.json() == {"ok": True, "result": {}}
    assert dispatched == [{"method": "agent.list"}]


def test_rpc_unexpected_failure_preserves_json_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(_state: Any, _params: Any) -> Any:
        raise KeyError("test-owned-private-detail")

    async def dispatch(state: Any, request: Any) -> Any:
        return await dispatch_rpc(state, request, {"test.fail": fail})

    monkeypatch.setattr(server_app, "dispatch_rpc", dispatch)
    app = create_app(runtime=ServerStubRuntime(tmp_path))

    with TestClient(app) as client, caplog.at_level(logging.ERROR):
        response = client.post("/api/rpc", json={"method": "test.fail"})

    assert response.status_code == 500
    assert response.json() == {
        "ok": False,
        "error": {"code": "internal_error", "message": "Internal server error"},
    }
    assert "test-owned-private-detail" not in response.text
    assert any(
        record.exc_info and record.name.endswith("rpc.dispatcher") for record in caplog.records
    )


def test_rpc_answers_replace_lone_surrogates_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lone = chr(0xDC00)

    def answer(_state: Any, _params: Any) -> Any:
        # A Model's or file name's unpaired half of a character, also as a key.
        return {"title": f"draft{lone}", lone: [lone, 1]}

    async def dispatch(state: Any, request: Any) -> Any:
        return await dispatch_rpc(state, request, {"test.answer": answer})

    monkeypatch.setattr(server_app, "dispatch_rpc", dispatch)
    app = create_app(runtime=ServerStubRuntime(tmp_path))

    with TestClient(app) as client:
        response = client.post("/api/rpc", json={"method": "test.answer"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "ok": True,
        "result": {"title": "draft\ufffd", "\ufffd": ["\ufffd", 1]},
    }


def test_rpc_negotiates_response_encoding_and_respects_refusal_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    dispatch_threads: list[int] = []
    render_threads: list[int] = []
    encode = server_app._rpc_json

    async def dispatch(_state: Any, request: Any) -> Any:
        nonlocal calls
        calls += 1
        dispatch_threads.append(get_ident())
        return {
            "ok": True,
            "result": {"message": "大小" * request["params"]["size"], "widget": widget},
        }

    def render(answer: dict[str, Any]) -> bytes:
        render_threads.append(get_ident())
        return encode(answer)

    monkeypatch.setattr(server_app, "dispatch_rpc", dispatch)
    monkeypatch.setattr(server_app, "_rpc_json", render)
    monkeypatch.setattr(server_app, "_file_actor", lambda scope: "test-device")
    app = create_app(runtime=ServerStubRuntime(tmp_path))
    with TestClient(app) as client:
        delivery = app.state.file_delivery
        widget = delivery.widget_url("payload")
        bound_widget = delivery.bind_payload(widget, "test-device")
        assert delivery.access_claims(bound_widget)["actor"] == "test-device"
        for size in (1, 500, 20_000):
            request = {"method": "test.answer", "params": {"size": size}}
            for header, offered in (
                ("gzip", "gzip"),
                ("zstd", "zstd"),
                ("gzip, deflate, br, zstd", "zstd"),
                ("gzip, zstd;q=0.5", "gzip"),
                ("*;q=0.5", "gzip"),
                ("gzip;q=0, *", "zstd"),
                ("gzip;q=0, zstd;q=0, *", None),
                ("identity, gzip;q=0.5, zstd;q=0.5", None),
                ("deflate", None),
                ("identity;q=0, gzip", "gzip"),
                ("identity;q=0, zstd", "zstd"),
            ):
                with client.stream(
                    "POST", "/api/rpc", json=request, headers={"Accept-Encoding": header}
                ) as response:
                    raw = b"".join(response.iter_raw())
                coding = offered if size > 1 or "identity;q=0" in header else None
                assert response.status_code == 200
                assert response.headers["content-type"] == "application/json"
                assert response.headers["vary"] == "Accept-Encoding"
                assert response.headers.get("content-encoding") == coding
                assert int(response.headers["content-length"]) == len(raw)
                decoded = (
                    {"gzip": gzip.decompress, "zstd": zstd.decompress}[coding](raw)
                    if coding
                    else raw
                )
                assert decoded == json.dumps(
                    {"ok": True, "result": {"message": "大小" * size, "widget": bound_widget}},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                if coding and size > 1:
                    assert len(raw) < len(decoded)
        before = calls
        for header in ("*;q=0", "identity;q=0, gzip;q=0, zstd;q=0.1234"):
            refused = client.post("/api/rpc", json=request, headers={"Accept-Encoding": header})
            assert (refused.status_code, refused.content, calls) == (406, b"", before)
            assert refused.headers["vary"] == "Accept-Encoding"
        assert len(render_threads) == calls
        assert set(render_threads).isdisjoint(dispatch_threads)


def test_webui_build_serves_the_app_shell_without_shadowing_server_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout_dist = _write_webui_build(tmp_path)
    build_record = '{"build_id":"build-123"}'
    (checkout_dist / "build.json").write_text(build_record, encoding="utf-8")
    monkeypatch.setenv("VBOT_INSTALL_ROOT", str(tmp_path))
    monkeypatch.setattr(server_app, "WEBUI_DIST_DIR", checkout_dist)
    app = create_app(runtime=ServerStubRuntime(tmp_path / "data"))
    assert app.state.webui_build_id is None

    with TestClient(app) as client:
        index, asset, fallback = [
            client.get(path) for path in ("/", "/assets/app.js", "/agents/main")
        ]
        hashed = "/assets/app-a1b2c3d4.js"
        compressed = client.get(hashed, headers={"Accept-Encoding": "gzip"})
        identity = client.get(hashed, headers={"Accept-Encoding": "gzip;q=0"})
        cached = client.get(
            hashed, headers={"Accept-Encoding": "gzip", "If-None-Match": compressed.headers["etag"]}
        )
        refused_range = client.get(
            hashed, headers={"Accept-Encoding": "gzip, identity;q=0", "Range": "bytes=0-1"}
        )
        suffix = client.get(hashed, headers={"Accept-Encoding": "gzip", "Range": "bytes=-100"})
        cached_range = client.get(
            hashed, headers={"Range": "bytes=2-", "If-None-Match": identity.headers["etag"]}
        )
        shell_range = client.get("/agents/main", headers={"Range": "bytes=0-3,1024-"})
        # An Agent widget's opaque origin loads the chat typeface in CORS mode.
        widget_font = client.get("/assets/widgets/font-a1b2c3d4.woff2", headers={"Origin": "null"})
        health = client.get("/health")
        missing_run = client.get("/api/runs/missing/events")
        unknown_method = client.post("/api/rpc", json={"method": "unknown.method"})
        # Unmatched server paths are never answered with the WebUI document.
        reserved = [
            client.get(path)
            for path in (
                "/api/unknown",
                "/ws",
                "/ws/logs",
                "/ws/terminals/term-1",
                "/auth/unknown",
                "/_vbot/unknown",
                "/health/x",
            )
        ]

    document_cache = WEBUI_DOCUMENT_CACHE_HEADERS["Cache-Control"]
    assert '<div id="app"></div>' in index.text
    assert index.headers["cache-control"] == fallback.headers["cache-control"] == document_cache
    assert asset.text == "console.log('webui');"
    assert compressed.content == identity.content == asset.content
    assert compressed.headers["content-encoding"] == "gzip"
    assert "content-encoding" not in identity.headers
    assert identity.headers["etag"] != compressed.headers["etag"]
    assert cached.status_code == 304
    assert refused_range.status_code == 406
    assert refused_range.headers["vary"] == "Accept-Encoding"
    assert suffix.status_code == 206 and suffix.content == identity.content
    assert "content-encoding" not in suffix.headers
    assert cached_range.status_code == 304
    assert shell_range.status_code == 206 and shell_range.content == index.content[:4]
    for response in (identity, compressed, cached):
        assert "immutable" in response.headers["cache-control"]
        assert "Accept-Encoding" in response.headers["vary"]
    assert '<script type="module" src="/assets/app.js"></script>' in fallback.text
    assert widget_font.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-origin" not in compressed.headers
    assert health.json() == {"status": "ok"}
    assert missing_run.status_code == 404
    assert unknown_method.json()["error"]["code"] == "method_not_found"
    assert [(response.status_code, response.json()) for response in reserved] == [
        (404, {"detail": "Not Found"})
    ] * 7

    packaged = tmp_path / "versions" / "v1" / "app"
    packaged_dist = _write_webui_build(packaged)
    (packaged.parent / "release.json").write_text("{}", encoding="utf-8")
    (packaged_dist / "build.json").write_text(build_record, encoding="utf-8")
    monkeypatch.setattr(server_app, "WEBUI_DIST_DIR", packaged_dist)
    assert (
        create_app(runtime=ServerStubRuntime(tmp_path / "data")).state.webui_build_id == "build-123"
    )

    monkeypatch.setattr(server_app, "WEBUI_DIST_DIR", tmp_path / "missing-dist")
    with TestClient(create_app(runtime=ServerStubRuntime(tmp_path / "data"))) as client:
        assert client.get("/").status_code == 404


def test_webui_paths_that_could_leave_the_build_touch_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subtests: pytest.Subtests
) -> None:
    paths = [
        # Decoded, these name a UNC path, which Windows would contact while resolving it.
        ("/%5C%5Cattacker.invalid%5Cshare%5Cx", 200),
        ("/%2F%2Fattacker.invalid/share/x", 200),
        ("/%5C%5C%3F%5CUNC%5Cattacker.invalid%5Cshare%5Cx", 200),
        ("/C:%5CWindows%5Cwin.ini", 200),
        ("/%2E%2E/%2E%2E/outside.txt", 200),
        ("/assets/%5C%5Cattacker.invalid%5Cshare%5Capp.js", 404),
        ("/assets/%2F%2Fattacker.invalid%2Fshare%2Fapp.js", 404),
        ("/assets/C:app.js", 404),
        ("/assets/..%2F..%2Foutside.txt", 404),
    ]
    monkeypatch.setattr(server_app, "WEBUI_DIST_DIR", _write_webui_build(tmp_path))
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    touched: list[str] = []
    realpath, stat = os.path.realpath, os.stat

    def unless_foreign(call: Callable[..., Any]) -> Callable[..., Any]:
        def checked(target: Any, *args: Any, **kwargs: Any) -> Any:
            text = os.fspath(target)
            if text.startswith(("\\\\", "//")) or "outside" in text:
                touched.append(text)
                raise OSError("a foreign path was touched")
            return call(target, *args, **kwargs)

        return checked

    with (
        TestClient(create_app(runtime=ServerStubRuntime(tmp_path / "data"))) as client,
        monkeypatch.context() as guard,
    ):
        guard.setattr(os.path, "realpath", unless_foreign(realpath))
        guard.setattr(os, "stat", unless_foreign(stat))
        for path, status in paths:
            with subtests.test(path=path):
                touched.clear()
                response = client.get(path)
                assert touched == []
                assert response.status_code == status
                if status == 200:
                    # Unknown client routes should still get the app shell.
                    assert '<div id="app"></div>' in response.text


def _write_webui_build(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "webui" / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        '<div id="app"></div><script type="module" src="/assets/app.js"></script>',
        encoding="utf-8",
    )
    (assets_dir / "app.js").write_text("console.log('webui');", encoding="utf-8")
    hashed = assets_dir / "app-a1b2c3d4.js"
    hashed.write_bytes((assets_dir / "app.js").read_bytes())
    (assets_dir / (hashed.name + ".gz")).write_bytes(gzip.compress(hashed.read_bytes()))
    (assets_dir / "widgets").mkdir()
    (assets_dir / "widgets" / "font-a1b2c3d4.woff2").write_bytes(b"wOF2")
    return dist_dir
