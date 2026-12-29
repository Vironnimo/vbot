"""Signed original-file delivery and public chat projection tests."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import threading
from collections.abc import MutableMapping
from compression import zstd
from contextlib import closing
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI  # type: ignore[import-not-found]
from fastapi.testclient import TestClient  # type: ignore[import-not-found]

from core.access.config import access_config
from core.access.devices import DeviceStore, new_device
from core.attachments import AttachmentStore
from core.chat import ChatMessage
from core.chat.block_resolver import ContentBlockResolver
from core.chat.output_files import AssistantFileReference
from core.extensions import ExtensionRegistrationIdentity
from core.sessions import SessionAddress
from core.utils.canonical_file import VerifiedFile, open_canonical_file
from server._file_routes import register_file_routes
from server.app import create_app
from server.events import RUN_OUTPUT_SERVER_EVENT
from server.file_delivery import (
    EXTENSION_ASSET_URL_PREFIX,
    FILE_SNIFF_BYTES,
    FILE_URL_PREFIX,
    PREVIEW_URL_PREFIX,
    FileDelivery,
)
from server.rpc.payloads import _visible_message, project_window_files, windowed_history_message
from tests.core.chat.chat_loop_support import build_chat_loop
from tests.directory_links import link_directory
from tests.server.rpc_test_support import StubAdapter, StubRuntime, rpc_result

_FILE_URL_PATTERN = re.compile(r"\(/api/files/([^\s)]+)(?=[\s)])")


def test_capability_binding_is_recipient_specific_and_cannot_transfer_or_extend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1000)
    entry = tmp_path / "index.html"
    entry.write_text("<h1>Site</h1>")
    delivery = FileDelivery()
    file_url = _only_file_url(delivery.project_message(_assistant_payload(entry))["content"])
    preview = delivery.open_preview(str(entry))
    page = delivery.open_extension_page(
        extension="fixture", page="main", epoch="epoch", entry=entry
    )
    run = delivery.open_extension_run(
        extension="fixture", page="main", epoch="epoch", group_id="group", run_id="run"
    )
    payload: dict[str, Any] = {
        "file": file_url,
        "after_link": f"https://example.org\n[Download]({file_url}#L2)",
        "markdown": f'[a \\[label\\]]({file_url} "title &quot;")',
        "html": f'<img src="{file_url}?download=true&amp;other=1">',
        "preview": preview,
        "page": page,
        "run": run,
        "widget": delivery.widget_url("widget-id"),
        "portal": delivery.portal_token("portal-id"),
        "unrelated": "https://example.org/not.a-capability",
        "external": [
            f"https://example.org{file_url}",
            f"https://example.org/?next=({file_url})",
            f"//example.org{file_url}",
            f"[remote](https://example.org/?next=]({file_url}))",
            f"[remote](https://example.org/(nested)?next=]({file_url}))",
            f"[remote](https://example.org/escaped\\)?next=]({file_url}))",
            f"[remote](<https://example.org/unbalanced)?next=]({file_url})>)",
            f'<img src="https://example.org/with space?next={file_url}">',
            f"Other relative path: /prefix{file_url}",
        ],
    }
    first = delivery.bind_payload(
        payload, "device-one", expires_at=1100, encoded=json.dumps(payload).encode()
    )
    second = delivery.bind_payload(payload, "device-two", expires_at=1100)
    escaped = json.dumps(payload).encode().replace(b".", b"\\u002e")
    assert delivery.bind_payload(payload, "device-one", expires_at=1100, encoded=escaped) == first
    ordinary = delivery.bind_payload(payload, "device-one")
    ordinary_claims = delivery.access_claims(ordinary["file"])
    run_claims = delivery.access_claims(ordinary["run"]["url"])
    assert ordinary_claims is not None and ordinary_claims["expires_at"] is None
    assert run_claims is not None and run_claims["expires_at"] is None
    assert first["file"] != second["file"]
    assert first["after_link"] == payload["after_link"].replace(file_url, first["file"])
    assert payload["file"] == file_url
    assert delivery.bind_payload(first, "device-two", expires_at=2000) == first
    assert first["markdown"] == payload["markdown"].replace(file_url, first["file"])
    assert first["html"] == payload["html"].replace(file_url, first["file"])
    assert first["unrelated"] == payload["unrelated"]
    assert first["external"] == payload["external"]
    assert first["portal"] != payload["portal"]
    for url in (
        first["file"],
        first["preview"]["url"],
        first["page"]["url"],
        first["run"]["url"],
        first["widget"],
    ):
        claims = delivery.access_claims(url)
        assert claims is not None and claims["actor"] == "device-one"
        assert claims["expires_at"] == 1100
    assert first["preview"]["token"] in first["preview"]["url"]
    assert first["page"]["token"] in first["page"]["url"]
    assert delivery.resolve_token(first["file"].removeprefix(FILE_URL_PREFIX)) is not None
    with closing(
        delivery.open_preview_file(first["preview"]["token"], "index.html")
    ) as opened_preview:
        assert opened_preview.presentation.path == entry
    with closing(delivery.open_extension_asset(first["page"]["token"], "index.html")) as asset:
        assert asset.presentation.path == entry
    wrong_domain = first["preview"]["url"].replace("preview-assets", "files")
    assert delivery.access_claims(wrong_domain) is None
    assert delivery.access_claims(file_url) is None
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1100)
    assert delivery.access_claims(first["file"]) is None
    assert delivery.resolve_token(first["file"].removeprefix(FILE_URL_PREFIX)) is None
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 100_000)
    assert delivery.access_claims(ordinary["file"]) == ordinary_claims
    assert delivery.access_claims(ordinary["run"]["url"]) is None


def test_internal_links_stop_serving_on_issuer_revocation_even_with_another_credential(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    entry = site / "index.html"
    entry.write_text("<h1>Before</h1>")
    (site / "sub").mkdir()
    (site / "sub" / "index.html").write_text("<h1>Subpage</h1>")
    (site / "app.js").write_text("const before = 1;")
    data = tmp_path / "data"
    store = DeviceStore(data)
    store.load()
    issuer, issuer_token = new_device(
        name="Issuer", kind="cli", approved_by="host", client=None, now=datetime.now(UTC)
    )
    other, other_token = new_device(
        name="Other", kind="cli", approved_by="host", client=None, now=datetime.now(UTC)
    )
    store.add(issuer)
    store.add(other)
    app = create_app(
        runtime=cast(Any, StubRuntime(data, StubAdapter())),
        access=access_config(
            "authenticated", public_url="https://testserver", trusted_proxies=["127.0.0.1"]
        ),
    )
    bearer = {"Authorization": f"Bearer {issuer_token}"}
    other_bearer = {"Authorization": f"Bearer {other_token}"}
    with TestClient(app, base_url="https://testserver") as client:
        delivery = cast(Any, app).state.file_delivery
        shared = delivery.project_message(_assistant_payload(entry))
        internal = _only_file_url(shared["content"])
        assert client.get(internal, headers=bearer).status_code == 404
        with (
            client.websocket_connect("/ws", headers=bearer) as issuer_socket,
            client.websocket_connect("/ws", headers=other_bearer) as other_socket,
        ):
            assert issuer_socket.receive_json()["type"] == "connection_ready"
            assert other_socket.receive_json()["type"] == "connection_ready"
            cast(Any, app).state.event_bus.publish(RUN_OUTPUT_SERVER_EVENT, shared)
            received = []
            for socket in (issuer_socket, other_socket):
                while (event := socket.receive_json())["type"] != RUN_OUTPUT_SERVER_EVENT:
                    pass
                received.append(_only_file_url(event["payload"]["content"]))
            assert received[0] != received[1]
            assert delivery.access_claims(received[0])["actor"] == issuer.id
            assert delivery.access_claims(received[1])["actor"] == other.id
            assert _only_file_url(shared["content"]) == internal
        issued = delivery.bind_payload({"url": internal}, issuer.id)["url"]
        preview = client.post(
            "/api/rpc",
            json={"method": "file.preview_open", "params": {"source": str(entry)}},
            headers=bearer,
        ).json()["result"]
        other_preview = client.post(
            "/api/rpc",
            json={"method": "file.preview_open", "params": {"source": str(entry)}},
            headers=other_bearer,
        ).json()["result"]
        redirect = client.get(issued, headers=other_bearer, follow_redirects=False)
        assert redirect.status_code == 307
        child_claims = delivery.access_claims(redirect.headers["location"])
        parent_claims = delivery.access_claims(issued)
        assert child_claims["actor"] == issuer.id
        assert child_claims["expires_at"] == parent_claims["expires_at"]
        base = preview["url"].rsplit("/", 1)[0]
        proxy = {"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"}
        document = client.get(f"http://testserver{preview['url']}", headers=proxy)
        assert f"https://testserver{base}/" in document.headers["content-security-policy"]
        directory = client.get(
            f"http://testserver{base}/sub", headers=proxy, follow_redirects=False
        )
        assert directory.status_code == 307
        assert directory.headers["location"] == f"https://testserver{base}/sub/"
        urls = [issued + "?download=true", preview["url"], f"{base}/app.js", f"{base}/.revision"]
        for url in urls:
            assert client.get(url).status_code == 200
        assert client.get(f"{base}/app.js", headers={"Origin": "null"}).status_code == 200
        revoked = client.post(
            "/api/rpc",
            json={"method": "devices.revoke", "params": {"id": issuer.id}},
            headers=other_bearer,
        )
        assert revoked.json()["ok"], revoked.text
        entry.write_text("<h1>After revocation</h1>")
        for url in urls:
            assert client.get(url).status_code == 404
            assert client.get(url, headers=other_bearer).status_code == 404
        assert client.get(f"{base}/app.js", headers={"Origin": "null"}).status_code == 404
        still_allowed = client.get(other_preview["url"])
        assert still_allowed.status_code == 200
        assert "After revocation" in still_allowed.text


def test_website_preview_serves_the_site_under_an_opaque_origin_capability(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    entry = site / "index.html"
    original = (
        b'<!doctype html><link rel="stylesheet" href="style.css"><h1>Website</h1>'
        + b"<!-- Some preview content -->" * 100
    )
    entry.write_bytes(original)
    stylesheet = b"h1 { color: red; }\n" * 256
    (site / "style.css").write_bytes(stylesheet)
    (site / "main.mjs").write_text("export const value = 7;")
    (site / "sub").mkdir()
    subpage_path = site / "sub" / "index.html"
    subpage_path.write_text("<h1>Subpage</h1>")
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    null_origin = {"Origin": "null"}

    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        # A copied file can have distinct creation, modification and change times.
        os.utime(subpage_path, (1_700_000_000, 1_700_000_000))
        url = _only_file_url(delivery.project_message(_assistant_payload(entry))["content"])
        preview = client.post(
            "/api/rpc", json={"method": "file.preview_open", "params": {"source": url}}
        ).json()["result"]
        opened_by_path = client.post(
            "/api/rpc", json={"method": "file.preview_open", "params": {"source": str(entry)}}
        )
        base = preview["url"].rsplit("/", 1)[0]
        revision_url = f"{base}/.revision"
        redirect = client.get(url, follow_redirects=False)
        external = client.get(url, headers={"Accept-Encoding": "identity"})
        embedded = client.get(preview["url"], headers={"Accept-Encoding": "gzip"})
        css = client.get(f"{base}/style.css", headers={**null_origin, "Accept-Encoding": "gzip"})
        css_head = client.head(
            f"{base}/style.css",
            headers={**null_origin, "Range": "bytes=0-1", "Accept-Encoding": "gzip, zstd"},
        )
        module = client.get(f"{base}/main.mjs", headers=null_origin)
        subpage = client.get(f"{base}/sub/", headers=null_origin)
        subpage_redirect = client.get(f"{base}/sub", follow_redirects=False)
        site_root = client.get(f"{base}/", follow_redirects=False)
        unavailable = client.get(f"{base}/missing.html")
        revision = client.get(revision_url, headers=null_origin)
        (site / "style.css").write_text("h1 { color: blue; }")
        changed = client.get(revision_url, headers=null_origin)
        download = client.get(url + "?download=true")
        # The opaque origin reaches its own website capability and nothing else.
        refused = [
            client.get("/health", headers=null_origin),
            client.post("/api/rpc", headers=null_origin, json={"method": "agent.list"}),
            client.post(f"{base}/style.css", headers=null_origin),
            client.get(f"{base}/style.css", headers={"Origin": "https://attacker.example"}),
            client.get(revision_url, headers={"Origin": "https://other.example"}),
        ]
        invalid_capabilities = [
            client.get(f"/api/preview-assets/{token}/index.html")
            for token in ["invalid", preview["token"] + "x", url.removeprefix(FILE_URL_PREFIX)]
        ]
        invalid_revision = client.get("/api/preview-assets/invalid/.revision", headers=null_origin)

    assert opened_by_path.json()["ok"] is True
    # Opening the delivered HTML file redirects into the same website capability.
    assert redirect.status_code == 307
    assert redirect.headers["location"] == preview["url"]
    assert external.content == embedded.content
    assert external.text.startswith("<!doctype html>")
    assert "Website" in external.text and "vbot-preview-ready" in external.text
    assert revision_url in external.text
    assert preview["revision"] in external.text
    assert preview["revision"] in subpage.text
    assert changed.json()["revision"] not in external.text
    policy = external.headers["content-security-policy"]
    assert policy == embedded.headers["content-security-policy"]
    directives = dict(part.split(" ", 1) for part in policy.split("; "))
    for kind in ("script-src", "style-src", "img-src", "font-src", "media-src"):
        assert "https:" in directives[kind]
    assert "https:" not in directives["connect-src"]
    assert "allow-scripts" in directives["sandbox"].split()
    assert "allow-same-origin" not in directives["sandbox"].split()
    assert "default-src 'none'" in policy and "form-action 'none'" in policy
    assert f"http://testserver{base}/" in policy
    assert embedded.headers["cache-control"] == "no-store"
    assert embedded.headers["referrer-policy"] == "no-referrer"
    assert embedded.headers["content-encoding"] == "gzip"
    assert css.status_code == module.status_code == subpage.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert css.content == stylesheet
    assert css.headers["content-encoding"] == "gzip"
    assert css.headers["vary"] == css_head.headers["vary"] == "Accept-Encoding"
    assert css_head.status_code == 206
    assert css_head.headers["content-range"] == f"bytes 0-1/{len(css.content)}"
    assert css_head.headers["content-length"] == "2"
    assert "content-encoding" not in css_head.headers
    assert css_head.content == b""
    assert module.headers["content-type"].startswith("text/javascript")
    assert css.headers["access-control-allow-origin"] == "null"
    assert "Subpage" in subpage.text
    assert subpage_redirect.status_code == 307
    assert subpage_redirect.headers["location"].endswith("/sub/")
    assert site_root.status_code == 200
    assert unavailable.status_code == 404
    assert "vbot-preview-unavailable" in unavailable.text
    assert "sandbox allow-scripts" in unavailable.headers["content-security-policy"]
    assert revision.json() == {"revision": preview["revision"]}
    assert changed.json()["revision"] != preview["revision"]
    assert changed.headers["access-control-allow-origin"] == "null"
    assert changed.headers["cache-control"] == "no-store"
    assert download.content == original
    assert download.headers["content-disposition"] == 'attachment; filename="index.html"'
    assert [response.status_code for response in refused] == [403] * 5
    # Invalid capabilities grant no connection scope and reveal nothing of the site.
    for response in invalid_capabilities:
        assert response.status_code == 404
        assert "Website" not in response.text
        assert "access-control-allow-origin" not in response.headers
        assert "connect-src 'none'" in response.headers["content-security-policy"]
        assert "allow-same-origin" not in response.headers["content-security-policy"]
    assert invalid_revision.status_code == 404


@pytest.mark.parametrize("remove_directory", [False, True])
def test_unavailable_preview_can_probe_and_recover_within_its_signed_scope(
    tmp_path: Path, remove_directory: bool
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    entry = site / "index.html"
    entry.write_text("<h1>Before removal</h1>")
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        preview = client.post(
            "/api/rpc", json={"method": "file.preview_open", "params": {"source": str(entry)}}
        ).json()["result"]
        entry.unlink()
        if remove_directory:
            site.rmdir()
        unavailable = client.get(preview["url"])
        assert unavailable.status_code == 404
        assert '<main role="status">404</main>' in unavailable.text
        assert unavailable.headers["access-control-allow-origin"] == "null"
        assert unavailable.headers["cache-control"] == "no-store"
        policy = dict(
            part.split(" ", 1)
            for part in unavailable.headers["content-security-policy"].split("; ")
        )
        base = preview["url"].rsplit("/", 1)[0]
        assert policy["connect-src"] == f"http://testserver{base}/"
        assert "allow-same-origin" not in policy["sandbox"]
        assert policy["frame-ancestors"] == "'self'"
        probe = client.head(preview["url"], headers={"Origin": "null"})
        assert probe.status_code == 404
        assert probe.content == b""

        site.mkdir(exist_ok=True)
        entry.write_text("<h1>Restored page</h1>")
        probe = client.head(preview["url"], headers={"Origin": "null"})
        assert probe.status_code == 200
        assert probe.headers["access-control-allow-origin"] == "null"
        assert "Restored page" in client.get(preview["url"]).text
        assert client.get("/api/rpc", headers={"Origin": "null"}).status_code == 403


@pytest.mark.asyncio
async def test_independent_preview_directories_remain_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery = FileDelivery()
    state = SimpleNamespace(file_delivery=delivery)
    tokens = []
    for name in ("busy", "available"):
        directory = tmp_path / name
        directory.mkdir()
        entry = directory / "index.html"
        entry.write_text("test", encoding="utf-8")
        tokens.append(delivery.open_preview(str(entry))["token"])
    issued, available = tokens
    # Recipient envelopes for the same directory must share its capacity.
    wrapped = delivery.bind_payload({"token": issued}, "test-device")["token"]
    assert wrapped != issued
    assert delivery.workers_for(PREVIEW_URL_PREFIX + issued) is delivery.workers_for(
        PREVIEW_URL_PREFIX + wrapped
    )
    loop = asyncio.get_running_loop()
    starting: asyncio.Queue[None] = asyncio.Queue()
    release = threading.Event()
    revision = delivery.preview_revision

    def read(token: str) -> str:
        if token != available:
            loop.call_soon_threadsafe(starting.put_nowait, None)
            assert release.wait(3)
        return revision(token)

    monkeypatch.setattr(delivery, "preview_revision", read)

    async def inspect(token: str) -> dict[str, Any]:
        return await rpc_result(state, "file.preview_revision", token=token)

    first = asyncio.create_task(inspect(issued))
    second = asyncio.create_task(inspect(wrapped))
    try:
        async with asyncio.timeout(2):
            await starting.get()
            await starting.get()
            assert (await inspect(available))["revision"] == revision(available)
    finally:
        release.set()
        await asyncio.gather(first, second)


def test_preview_changes_track_assets_additions_and_removal(tmp_path: Path) -> None:
    entry = tmp_path / "index.html"
    entry.write_text("<h1>one</h1>")
    delivery = FileDelivery()
    preview = delivery.open_preview(str(entry))
    token = preview["token"]
    assert delivery.preview_revision(token) == preview["revision"]
    dependency = tmp_path / "NODE_MODULES"
    dependency.mkdir()
    (dependency / "index.js").write_text("private dependency sentinel")
    assert delivery.preview_revision(token) == preview["revision"]
    with pytest.raises(ValueError):
        delivery.open_preview_file(token, "NODE_MODULES/index.js").close()
    asset = tmp_path / "style.css"
    asset.write_text("body {}")
    added = delivery.preview_revision(token)
    assert added != preview["revision"]
    asset.write_text("body { color:red; }")
    changed = delivery.preview_revision(token)
    assert changed != added
    original = asset.stat()
    replacement = tmp_path / "replacement.tmp"
    replacement.write_text("body { color:tan; }")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(asset)
    assert asset.stat().st_size == original.st_size
    assert asset.stat().st_mtime_ns == original.st_mtime_ns
    replaced = delivery.preview_revision(token)
    assert replaced != changed
    asset.unlink()
    assert delivery.preview_revision(token) != replaced
    # Non-website private files are neither served nor part of the watch set.
    (tmp_path / ".env").write_text("SECRET=sentinel")
    assert delivery.preview_revision(token) == preview["revision"]


@pytest.mark.parametrize(
    "relative",
    [
        "../outside.html",
        "/outside.html",
        "..\\outside.html",
        "C:/outside.html",
        ".env",
        "secret.py",
        "sub/.private/data.json",
        "node_modules/test.js",
    ],
)
def test_preview_rejects_traversal_private_and_unsupported_paths(
    tmp_path: Path, relative: str
) -> None:
    entry = tmp_path / "index.html"
    entry.write_text("site")
    delivery = FileDelivery()
    preview = delivery.open_preview(str(entry))
    with pytest.raises(ValueError):
        delivery.open_preview_file(preview["token"], relative).close()


def test_preview_capabilities_cannot_be_replayed_as_file_tokens_or_after_restart(
    tmp_path: Path,
) -> None:
    entry = tmp_path / "index.html"
    entry.write_text("site")
    delivery = FileDelivery()
    file_url = _only_file_url(delivery.project_message(_assistant_payload(entry))["content"])
    preview = delivery.open_preview(file_url)
    assert delivery.resolve_token(preview["token"]) is None
    for token in [file_url.removeprefix(FILE_URL_PREFIX), preview["token"] + "x", "bad.\u00e4"]:
        with pytest.raises(ValueError):
            delivery.preview_revision(token)
    with pytest.raises(ValueError):
        FileDelivery().preview_revision(preview["token"])


def test_preview_rejects_symlink_escape_and_oversized_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    entry = site / "index.html"
    entry.write_text("site")
    outside = tmp_path / "private.html"
    outside.write_text("private sentinel")
    delivery = FileDelivery()
    preview = delivery.open_preview(str(entry))
    token = preview["token"]
    link = site / "escape.html"
    try:
        link.symlink_to(outside)
    except OSError:
        # Windows without symlink permission still tests the bounded scan.
        pass
    else:
        with pytest.raises(ValueError):
            delivery.open_preview_file(token, "escape.html").close()
    external_assets = tmp_path / "external"
    external_assets.mkdir()
    (external_assets / "style.css").write_text("external")
    link_directory(site / "linked", external_assets)
    assert delivery.preview_revision(token) == preview["revision"]
    monkeypatch.setattr("server.file_delivery.PREVIEW_MAX_ENTRIES", 0)
    with pytest.raises(ValueError):
        delivery.preview_revision(token)


def test_file_url_serves_the_current_original_and_rechecks_its_type(tmp_path: Path) -> None:
    image = tmp_path / "live image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfirst")
    report = tmp_path / "report.html"
    report.write_bytes(b"<h1>Report</h1>")
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))

    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        url = _only_file_url(delivery.project_message(_assistant_payload(image))["content"])
        report_url = _only_file_url(delivery.project_message(_assistant_payload(report))["content"])
        first = client.get(url)
        image.write_bytes(b"\x89PNG\r\n\x1a\nsecond")
        second = client.get(url)
        tampered = client.get(url[:-1] + ("A" if url[-1] != "A" else "B"))
        image.unlink()
        missing = client.get(url)
        report_before = client.get(report_url)
        report.write_bytes(b"\xff\x00")
        report_after = client.get(report_url)

    assert first.content == b"\x89PNG\r\n\x1a\nfirst"
    assert first.headers["content-type"].startswith("image/png")
    assert first.headers["content-disposition"].startswith("inline;")
    assert "live%20image.png" in first.headers["content-disposition"]
    assert first.headers["x-content-type-options"] == "nosniff"
    assert first.headers["cache-control"] == "no-store"
    assert "content-encoding" not in first.headers
    assert second.content == b"\x89PNG\r\n\x1a\nsecond"
    assert tampered.status_code == missing.status_code == 404
    assert report_before.headers["content-type"].startswith("text/html")
    assert report_after.headers["content-type"] == "application/octet-stream"
    assert report_after.headers["content-disposition"].startswith("attachment;")


def test_text_file_compression_preserves_the_original_and_its_byte_ranges(tmp_path: Path) -> None:
    report = tmp_path / "notes.txt"
    body = b"The file sends in more than one compression block.\n" * 12_000
    report.write_bytes(body)
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))

    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        url = _only_file_url(delivery.project_message(_assistant_payload(report))["content"])
        with client.stream("GET", url, headers={"Accept-Encoding": "zstd"}) as compressed:
            wire = b"".join(compressed.iter_raw())
        original = client.get(url, headers={"Accept-Encoding": "identity"})
        partial = client.get(
            url,
            headers={
                "Accept-Encoding": "gzip, zstd",
                "Range": "bytes=12-20",
                "If-Range": original.headers["etag"],
            },
        )
        refused = client.get(
            url,
            headers={"Accept-Encoding": "gzip, zstd, identity;q=0", "Range": "bytes=12-20"},
        )

    assert compressed.status_code == original.status_code == 200
    assert compressed.headers["content-encoding"] == "zstd"
    assert compressed.headers["content-disposition"] == original.headers["content-disposition"]
    assert compressed.headers["etag"] != original.headers["etag"]
    assert compressed.headers["cache-control"] == original.headers["cache-control"] == "no-store"
    assert compressed.headers["vary"] == original.headers["vary"] == "Accept-Encoding"
    assert len(wire) < len(body)
    assert zstd.decompress(wire) == original.content == body
    assert partial.status_code == 206 and partial.content == body[12:21]
    assert partial.headers["content-range"] == f"bytes 12-20/{len(body)}"
    assert "content-encoding" not in partial.headers
    assert refused.status_code == 406 and refused.content == b""


def _file_link_title(content: str) -> str:
    title = re.search(r' "([^"\n]*)"\)$', content)
    assert title is not None
    return unescape(title[1].replace("\\\\", "\\"))


@pytest.mark.parametrize(
    ("filename", "link_text"),
    [
        ("report [final].txt", r"[report \[final\].txt]"),
        ("Übersicht [final] &quot; (1).md", r"[Übersicht \[final\] \&quot; (1).md]"),
        ("__init__.py", r"[\_\_init\_\_.py]"),
    ],
)
def test_file_links_escape_the_name_and_carry_the_native_path_title(
    tmp_path: Path, filename: str, link_text: str
) -> None:
    report = tmp_path / filename
    report.write_text("# Report", encoding="utf-8")
    delivery = FileDelivery()

    content = delivery.project_message(_assistant_payload(report))["content"]
    delivered = delivery.resolve_token(_only_file_url(content).removeprefix(FILE_URL_PREFIX))

    assert content.startswith(link_text)
    assert _file_link_title(content) == str(report.resolve())
    assert delivered is not None
    assert delivered.path == report.resolve()


def test_file_types_choose_inline_delivery_or_download(tmp_path: Path) -> None:
    table: dict[str, tuple[bytes, str, bool, bool]] = {
        "report.HTML": (b"<!doctype html><h1>Report</h1>", "text/html", True, False),
        "report.htm": (b"<h1>Report</h1>", "text/html", True, False),
        "diagram.svg": (b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml", True, False),
        "report.pdf": (b"%PDF-1.7\nreport", "application/pdf", True, False),
        "notes.md": (b"# Notes", "text/plain", True, False),
        "data.json": (b'{"ok":true}', "text/plain", True, False),
        "sound.wav": (b"RIFF\x00\x00\x00\x00WAVE", "audio/wav", True, False),
        "movie.mp4": (b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00", "video/mp4", True, False),
        "photo.avif": (b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00", "image/avif", True, True),
        "photo.png": (b"\x89PNG\r\n\x1a\n", "image/png", True, True),
        "archive.zip": (b"PK\x03\x04\x00\x00", "application/octet-stream", False, False),
        "program.exe": (b"MZ\x00\x00", "application/octet-stream", False, False),
        "unknown.bin": (b"\xff\x00", "application/octet-stream", False, False),
        # Only sniffed text is refined by an HTML/SVG suffix.
        "fake.html": (b"\xff\x00", "application/octet-stream", False, False),
        "actually-image.html": (b"\x89PNG\r\n\x1a\n", "image/png", True, True),
    }
    # HTML originals open as websites, so keep their directory free of runtime data.
    originals = tmp_path / "originals"
    originals.mkdir()
    for filename, (body, *_expected) in table.items():
        (originals / filename).write_bytes(body)
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))

    observed: dict[str, tuple[bytes, str, bool, bool]] = {}
    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        for filename, (body, media_type, _inline, _image) in table.items():
            content = delivery.project_message(_assistant_payload(originals / filename))["content"]
            url = _only_file_url(content)
            response = client.get(url)
            download = client.get(url, params={"download": "true"})
            observed[filename] = (
                body,
                response.headers["content-type"].split(";")[0],
                response.headers["content-disposition"].split(";")[0] == "inline",
                content.startswith("!["),
            )
            assert response.status_code == download.status_code == 200, filename
            assert download.content == body, filename
            assert download.headers["content-disposition"].startswith("attachment;"), filename
            assert filename in download.headers["content-disposition"], filename
            assert response.headers["referrer-policy"] == "no-referrer", filename
            if media_type == "text/html":
                assert response.content.startswith(body), filename
                assert "vbot-preview-ready" in response.text, filename
            else:
                assert response.content == body, filename
            if media_type in {"text/html", "image/svg+xml"}:
                policy = response.headers["content-security-policy"]
                directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
                sandbox = directives["sandbox"].split()
                assert "allow-scripts" in sandbox and "allow-same-origin" not in sandbox, filename
                for directive in ("frame-src", "object-src", "form-action"):
                    assert directives[directive] == "'none'", filename
                if media_type == "text/html":
                    assert "/api/preview-assets/" in directives["connect-src"], filename
                    assert directives["base-uri"] == directives["connect-src"], filename
                else:
                    assert directives["connect-src"] == directives["base-uri"] == "'none'"
                    assert download.headers["content-security-policy"] == policy

    assert observed == table


def test_large_html_probe_can_end_inside_utf8_character(tmp_path: Path) -> None:
    report = tmp_path / "report.html"
    report.write_bytes(b" " * (FILE_SNIFF_BYTES - 1) + "\u20ac<h1>Report</h1>".encode())
    delivery = FileDelivery()
    projected = delivery.project_message(_assistant_payload(report))
    delivered = delivery.resolve_token(_only_file_url(projected["content"]).split("/")[-1])
    assert delivered is not None
    assert delivered.inline
    assert delivered.media_type == "text/html"


def test_public_projection_is_fail_closed_and_regenerates_urls(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    marker = f"file:{image}"
    message = ChatMessage.assistant(
        model="provider/model",
        content=f"Result:\n{marker}",
        output_files=[
            AssistantFileReference(
                line_index=1, path=str(image.resolve()), start_index=0, end_index=len(marker)
            )
        ],
    )

    without_delivery = _visible_message(message)
    first = _visible_message(message, file_delivery=FileDelivery(secret=b"first-secret"))
    second = _visible_message(message, file_delivery=FileDelivery(secret=b"second-secret"))

    assert without_delivery["content"] == message.content
    assert "output_files" not in without_delivery
    assert "output_files" not in first
    assert str(image) not in cast(str, first["content"])
    assert cast(str, first["content"]).startswith("Result:\n![image.png]")
    assert first["content"] != second["content"]

    # An older, failed copy is no authority to open the file even if the
    # recorded path is absolute and a readable file still exists there.
    failed = _assistant_payload(image)
    failed["content"] = f"attach:{image}"
    failed["output_files"][0].update(error="too_large", end_index=len(failed["content"]))
    projected = FileDelivery().project_message(failed)
    assert "file_links" not in projected and FILE_URL_PREFIX not in projected["content"]
    assert projected["file_markup"] == "[image.png](#vbot:file-too-large)"
    assert projected["copy_content"].startswith(str(image.resolve()))


def test_old_answer_marks_unrecorded_files_without_reopening_them(tmp_path: Path) -> None:
    report = tmp_path / "plan.md"
    report.write_text("# Plan")
    image = tmp_path / "track.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    content = (
        rf"See [Plan]\(file:{report}#plan) and ![Track](file:{image})."
        "\n[Notes](file:plan.md) or `![Example](file:track.png)`."
    )
    delivery = FileDelivery()
    message = ChatMessage.assistant(model="test/model", content=content)
    missing = _visible_message(message, file_delivery=delivery)
    assert missing["file_markup"] == (
        "See [Plan](#vbot:file-unavailable) and [Track](#vbot:image-unavailable)."
        "\n[Notes](#vbot:file-unavailable) or `![Example](file:track.png)`."
    )
    assert "file_links" not in missing and str(tmp_path) not in missing["copy_content"]
    # Old answers can have both unrecorded markers and verified files.
    message = ChatMessage.assistant(
        model="test/model",
        content=content,
        output_files=[
            AssistantFileReference(
                1, str(report.resolve()), 0, len("[Notes](file:plan.md)"), label="Notes"
            )
        ],
    )
    public = _visible_message(message, file_delivery=delivery)
    deferred = windowed_history_message(message, file_delivery=delivery)
    assert deferred is not None and project_window_files([deferred], delivery) == [public]
    assert public["file_markup"].splitlines()[0] == missing["file_markup"].splitlines()[0]
    assert public["content"].splitlines()[1].startswith("[Notes](/api/files/")
    assert len(public["file_links"]) == 1
    assert message.content == content and message.output_files and len(message.output_files) == 1

    # Previously an escaped opening parenthesis left the label outside
    # the verified span even though the bare destination was recognized.
    opener = "See [Plan]\\("
    marker = "file:plan.md"
    partial = ChatMessage.assistant(
        model="test/model",
        content=f"{opener}{marker}).",
        output_files=[
            AssistantFileReference(0, str(report.resolve()), len(opener), len(opener + marker))
        ],
    )
    assert _visible_message(partial, file_delivery=delivery)["content"].startswith(
        "See [Plan](/api/files/"
    )
    report.unlink()
    assert (
        _visible_message(partial, file_delivery=delivery)["file_markup"]
        == "See [Plan](#vbot:file-unavailable)."
    )


@pytest.mark.parametrize("authenticated", [False, True])
def test_rpc_final_message_and_history_share_signed_original_file_projection(
    tmp_path: Path,
    authenticated: bool,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    image = workspace / "chart.png"
    report = workspace / "report(.txt"
    image.write_bytes(b"\x89PNG\r\n\x1a\nchart-one")
    report.write_text("report-one", encoding="utf-8")
    ideas = workspace / "Racing-Ideas.md"
    ideas.write_text("## What happens on track\n## Kurvenübung", encoding="utf-8")
    archive = workspace / "saved files.zip"
    archive.write_bytes(b"PK\x03\x04\0\xff")
    clip = workspace / "render.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    content = (
        f"Files: **file:{image}** and _file:{report}_\n"
        '[Download:ZIP](attach:"saved files.zip") [Line](file:"report(.txt"#L2)\n'
        "[Movie](attach:render.mp4)\n"
        r"[Racing-Ideas.md]\(file:Racing-Ideas.md#what-happens-on-track) "
        "[Curve](file:Racing-Ideas.md#kurvenübung) ![Map](file:map.png)."
    )
    runtime = StubRuntime(
        tmp_path / "data",
        StubAdapter([{"content": content, "tool_calls": None}]),
    )
    attachments = AttachmentStore(tmp_path / "data", max_size_bytes=archive.stat().st_size)
    cast(Any, runtime).attachment_store = attachments
    runtime.chat_loop = build_chat_loop(
        runtime, attachment_resolver=ContentBlockResolver(attachments)
    )
    runtime.agents.update(
        "coder",
        model="openai/gpt-5.2::api-key",
        workspace=str(workspace),
    )
    actor = None
    token = None
    access = None
    if authenticated:
        store = DeviceStore(tmp_path / "data")
        store.load()
        device, token = new_device(
            name="Reader", kind="cli", approved_by="host", client=None, now=datetime.now(UTC)
        )
        store.add(device)
        actor = device.id
        access = access_config(
            "authenticated", public_url="https://testserver", trusted_proxies=["127.0.0.1"]
        )
    app = create_app(runtime=cast(Any, runtime), access=access)

    with TestClient(app, base_url="https://testserver") as client:
        if token is not None:
            client.headers["Authorization"] = f"Bearer {token}"
        created = client.post(
            "/api/rpc",
            json={
                "method": "session.create",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        )
        sent = client.post(
            "/api/rpc",
            json={
                "method": "chat.send",
                "params": {
                    "agent_id": "coder",
                    "session_id": "session-one",
                    "content": "Show files",
                },
            },
        )
        archive.unlink()
        history = client.post(
            "/api/rpc",
            json={
                "method": "chat.history",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        )

        sent_content = sent.json()["result"]["message"]["content"]
        history_content = next(
            message["content"]
            for message in reversed(history.json()["result"]["messages"])
            if message["role"] == "assistant"
        )
        urls = _file_urls(sent_content)
        public = sent.json()["result"]["message"]
        links = public["file_links"]
        assert links[2] == {
            "url": urls[2],
            "filename": archive.name,
            "kind": "file",
            "attachment": True,
            "label": "Download:ZIP",
        }
        assert links[3]["url"] == urls[3] == urls[1] + "#L2"
        assert links[3]["line"] == 2 and links[3]["kind"] == "text"
        assert links[4] == {
            "url": urls[4],
            "filename": clip.name,
            "path": str(clip.resolve()),
            "kind": "video",
            "attachment": False,
            "label": "Movie",
        }
        assert links[5]["heading"] == "what-happens-on-track" and links[5]["kind"] == "text"
        assert links[5]["url"] == urls[5] and urls[5].endswith("#what-happens-on-track")
        assert links[6]["heading"] == "kurvenübung"
        assert links[6]["url"] == urls[6] == urls[5].split("#")[0] + "#kurven%C3%BCbung"
        assert client.get(urls[5]).content == ideas.read_bytes()
        assert "#vbot:" not in sent_content and "file:map.png" not in sent_content
        assert public["file_markup"].endswith(" [Map](#vbot:image-unavailable).")
        assert _file_urls(public["file_markup"]) == urls
        assert public["copy_content"].startswith(
            "Files: chart.png and report(.txt\nDownload:ZIP Line\nMovie\nRacing-Ideas.md Curve Map"
        )
        assert client.get(urls[4], headers={"Range": "bytes=4-7"}).content == b"ftyp"
        saved = client.get(urls[2] + "?download=true")
        assert saved.content == b"PK\x03\x04\0\xff"
        assert "saved%20files.zip" in saved.headers["content-disposition"]
        assert client.get(urls[2], headers={"Range": "bytes=1-3"}).content == saved.content[1:4]
        image_response = client.get(urls[0])
        report_response = client.get(urls[1])
        timeline = client.get(sent.json()["result"]["timeline_url"])
        assert timeline.status_code == 200
        assert urls[0] in timeline.text and urls[1] in timeline.text
        assert '"file_links"' in timeline.text and '"copy_content"' in timeline.text
        page = client.post(
            "/api/rpc",
            json={
                "method": "chat.timeline",
                "params": {
                    "agent_id": "coder",
                    "session_id": "session-one",
                    "child_limit": 3 if authenticated else 0,
                },
            },
        ).json()["result"]
        output = next(
            child
            for item in page["items"]
            for child in item.get("items", [])
            if child["type"] == "assistant_output"
        )
        assert output["file_links"] == links and output["copy_content"] == public["copy_content"]
        assert output["file_markup"] == public["file_markup"]
        if authenticated:
            delivery = cast(Any, app).state.file_delivery
            assert all(delivery.access_claims(url)["actor"] == actor for url in urls)

    assert created.json()["ok"] is True
    assert sent.json()["ok"] is True
    assert "output_files" not in sent.text
    assert str(image) not in sent_content
    assert sent_content == history_content
    assert sent_content.startswith("Files: ![chart.png]")
    assert " and [report(.txt]" in sent_content
    assert image_response.content == b"\x89PNG\r\n\x1a\nchart-one"
    assert report_response.text == "report-one"
    canonical = runtime.chat_sessions.get(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
    ).load()[-2]
    assert canonical.content == content
    assert canonical.output_files is not None
    assert [reference.path for reference in canonical.output_files] == [
        str(image.resolve()),
        str(report.resolve()),
        str(archive.resolve()),
        str(report.resolve()),
        str(clip.resolve()),
        str(ideas.resolve()),
        str(ideas.resolve()),
        "map.png",
    ]


def test_saved_html_grants_only_its_own_document_and_never_reopens_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    (tmp_path / "data").mkdir(exist_ok=True)
    link_directory(tmp_path / "alias", tmp_path / "data")
    store = AttachmentStore(tmp_path / "alias")
    cast(Any, runtime).attachment_store = store
    app = create_app(runtime=cast(Any, runtime))
    source = tmp_path / "private" / "report.html"
    source.parent.mkdir()
    source.write_text("changed")
    record = store.store_output(source.name, b"<h1>Original</h1>")
    message = _assistant_payload(source)
    message["output_files"][0]["attachment_id"] = record.id
    with TestClient(app) as client:
        delivery = cast(Any, app).state.file_delivery
        projected = delivery.project_message(message)
        url = _only_file_url(projected["content"])
        assert projected["file_links"][0]["kind"] == "html"
        assert "private" not in json.dumps(projected)
        response = client.get(url, follow_redirects=False)
        assert response.content == b"<h1>Original</h1>"
        assert response.headers["content-type"].startswith("text/html")
        assert "sandbox" in response.headers["content-security-policy"]
        assert "https:" not in response.headers["content-security-policy"]
        with pytest.raises(ValueError):
            delivery.open_preview(url)

        def truncate_before_open(path: Path) -> VerifiedFile:
            path.write_bytes(b"short")
            return open_canonical_file(path)

        with monkeypatch.context() as changed:
            changed.setattr("server.file_delivery.open_canonical_file", truncate_before_open)
            assert client.get(url).status_code == 404
        Path(record.file_path).unlink()
        assert client.get(url).status_code == 404
        unavailable = delivery.project_message(message)
        assert unavailable["content"] == "report.html (file unavailable)"
        assert unavailable["file_markup"] == "[report.html](#vbot:file-unavailable)"
        assert "private" not in json.dumps(unavailable)
        assert "file_links" not in unavailable


def test_nested_tool_data_is_redacted_without_granting_files(tmp_path: Path) -> None:
    from server.rpc.payloads import remove_opaque_provider_metadata

    report = tmp_path / "report.txt"
    report.write_text("test")
    fields = {
        "message": _assistant_payload(report),
        "display": {"media_files": [{"kind": "image", "path": str(report)}]},
    }
    data = {"message": {"tool_calls": [{"arguments": fields}], "usage": fields}}
    public = remove_opaque_provider_metadata(data, file_delivery=FileDelivery())
    encoded = json.dumps(public)
    assert "output_files" not in encoded and "media_files" not in encoded
    assert FILE_URL_PREFIX not in encoded


def _assistant_payload(path: Path) -> dict[str, Any]:
    marker = f"file:{path}"
    return {
        "role": "assistant",
        "content": marker,
        "output_files": [
            {
                "line_index": 0,
                "path": str(path.resolve()),
                "start_index": 0,
                "end_index": len(marker),
            }
        ],
    }


def _only_file_url(content: str) -> str:
    urls = _file_urls(content)
    assert len(urls) == 1
    return urls[0]


def _file_urls(content: str) -> list[str]:
    return [f"{FILE_URL_PREFIX}{match.group(1)}" for match in _FILE_URL_PATTERN.finditer(content)]


@pytest.mark.parametrize("redirect", ["file", "parent"])
def test_tool_images_deliver_originals_and_remain_addressable_when_missing(
    tmp_path: Path, redirect: str
) -> None:
    from server.rpc.payloads import remove_opaque_provider_metadata

    originals = tmp_path / "originals"
    originals.mkdir()
    image = originals / "original image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfirst")
    # A downloaded image keeps the name of its address.
    display = {"media_files": [{"path": str(image), "kind": "image", "filename": "cat.png"}]}
    message = ChatMessage.tool(
        tool_call_id="call", name="analyze_image", content="{}", tool_display=display
    )
    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        public = _visible_message(message, file_delivery=delivery)
        preview = public["tool_display"]["media"][0]
        assert (preview["filename"], preview["kind"]) == ("cat.png", "image")
        assert "path" not in preview
        assert "media_files" not in public["tool_display"]
        url = preview["url"]
        assert client.get(url).content == image.read_bytes()
        assert _visible_message(message, file_delivery=delivery) == public
        image.write_bytes(b"\x89PNG\r\n\x1a\nchanged")
        updated = _visible_message(message, file_delivery=delivery)
        updated_url = updated["tool_display"]["media"][0]["url"]
        assert updated_url != url
        response = client.get(updated_url)
        assert response.content == image.read_bytes()
        assert response.headers["cache-control"] == "no-store"
        assert client.get(url).content == image.read_bytes()
        image.unlink()
        assert client.get(url).status_code == 404
        reloaded = _visible_message(message, file_delivery=delivery)
        missing_url = reloaded["tool_display"]["media"][0]["url"]
        assert client.get(missing_url).status_code == 404
        event = remove_opaque_provider_metadata(
            {"payload": {"display": display}}, file_delivery=delivery
        )
        assert event["payload"]["display"] == reloaded["tool_display"]
        image.write_bytes(b"\x89PNG\r\n\x1a\nrestored")
        restored = _visible_message(message, file_delivery=delivery)
        assert restored["tool_display"]["media"][0]["url"] != missing_url
        assert client.get(missing_url).content == image.read_bytes()
        assistant = _assistant_payload(image)
        assistant_url = _only_file_url(delivery.project_message(assistant)["content"])
        private = tmp_path / "private"
        private.mkdir()
        target = private / image.name
        target.write_bytes(b"private-sentinel")
        retired = tmp_path / "retired"
        if redirect == "file":
            image.rename(retired)
            link = image
        else:
            originals.rename(retired)
            link = originals
        try:
            link.symlink_to(
                target if redirect == "file" else private, target_is_directory=redirect == "parent"
            )
        except OSError:
            pytest.skip("symlink creation is unavailable")
        try:
            assert client.get(assistant_url).status_code == 404
            assert client.get(missing_url).status_code == 404
            # A fresh History projection cannot renew authority for the target.
            redirected = _visible_message(message, file_delivery=delivery)
            assert client.get(redirected["tool_display"]["media"][0]["url"]).status_code == 404
            unavailable = delivery.project_message(assistant)
            assert "file_links" not in unavailable and FILE_URL_PREFIX not in unavailable["content"]
            assert unavailable["copy_content"].startswith(str(image))
            assert str(target) not in unavailable["copy_content"]
            assert target.read_bytes() == b"private-sentinel"
        finally:
            link.unlink()
            retired.rename(image if redirect == "file" else originals)
    restarted = _visible_message(message, file_delivery=FileDelivery(secret=b"restart"))
    assert restarted["tool_display"]["media"][0]["url"] != url
    assert "media_files" not in _visible_message(message)["tool_display"]


def test_tool_media_play_from_signed_urls_that_keep_their_kind(tmp_path: Path) -> None:
    frame = tmp_path / "frame.png"
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64)
    references = [
        {"path": str(frame), "kind": "image", "filename": "frame.png", "role": "source"},
        {"path": str(video), "kind": "video", "filename": "clip.mp4"},
        # Recorded with a media type instead of a kind.
        {"path": str(tmp_path / "song.mp3"), "media_type": "audio/mpeg"},
        {"path": "relative.mp3", "kind": "audio"},
        {"path": str(video), "kind": "document"},
        None,
    ]
    # Tool displays recorded before any other media hold only images.
    legacy = [{"path": str(tmp_path / "old.png"), "filename": "old.png"}]
    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        media = delivery.project_message({"image_files": legacy, "media_files": references})[
            "media"
        ]
        assert [(item["filename"], item["kind"], item.get("role")) for item in media] == [
            ("old.png", "image", None),
            ("frame.png", "image", "source"),
            ("clip.mp4", "video", None),
            ("song.mp3", "audio", None),
        ]
        assert all("path" not in item for item in media)
        item = media[2]
        # A player seeks with range requests and plays the file in place.
        response = client.get(item["url"], headers={"Range": "bytes=0-3"})
        assert response.status_code == 206
        assert response.content == video.read_bytes()[:4]
        assert response.headers["content-disposition"].startswith("inline")
        full = client.get(item["url"])
        if_range = client.get(
            item["url"], headers={"Range": "bytes=0-3", "If-Range": full.headers["etag"]}
        )
        assert if_range.status_code == 206
        assert if_range.content == response.content
        stale = client.get(
            item["url"], headers={"Range": "bytes=0-3", "If-Range": '"older-version"'}
        )
        assert stale.status_code == 200
        assert stale.content == full.content
        multipart = client.get(item["url"], headers={"Range": "bytes=0-3,12-15"})
        assert multipart.status_code == 206
        assert multipart.headers["content-type"].startswith("multipart/byteranges; boundary=")
        assert int(multipart.headers["content-length"]) == len(multipart.content)
        size = len(full.content)
        for start in (0, 12):
            assert (
                f"Content-Range: bytes {start}-{start + 3}/{size}\r\n\r\n".encode()
                + full.content[start : start + 4]
                in multipart.content
            )
        beyond = client.get(item["url"], headers={"Range": f"bytes={size}-"})
        assert beyond.status_code == 416
        assert beyond.headers["content-range"] == f"bytes */{size}"
        suffix = client.get(item["url"], headers={"Range": f"bytes=-{size + 1}"})
        assert suffix.status_code == 206 and suffix.content == full.content
        assert suffix.headers["content-range"] == f"bytes 0-{size - 1}/{size}"
        mixed = client.get(item["url"], headers={"Range": f"bytes=0-3,{size}-"})
        assert mixed.status_code == 206 and mixed.content == response.content
        assert client.get(item["url"], headers={"Range": "bytes=4-3"}).status_code == 400

        # A replacement can preserve both size and mtime. A client resuming
        # the old file must start over instead of appending different bytes.
        stamp = video.stat().st_mtime_ns
        replacement = video.with_name("replacement.mp4")
        replacement.write_bytes(full.content[:-1] + b"X")
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(video)
        for validator in (full.headers["etag"], full.headers["last-modified"]):
            resumed = client.get(item["url"], headers={"Range": "bytes=4-", "If-Range": validator})
            assert resumed.status_code == 200 and resumed.content == video.read_bytes()
            assert resumed.headers["etag"] != full.headers["etag"]


@pytest.mark.parametrize(
    "surface",
    [
        "original",
        "preview_html",
        "preview_asset",
        "extension",
        "html_redirect",
        "retired_extension",
    ],
)
def test_capability_responses_follow_the_open_file_across_an_editor_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    entry = site / "index.html"
    entry.write_bytes(b"<h1>Current draft</h1>")
    filename = "notes.txt" if surface == "original" else "app.js"
    file = entry if surface in {"preview_html", "html_redirect"} else site / filename
    if file != entry:
        file.write_bytes(b"/* Current draft */")
    expected = file.read_bytes()
    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    inspected: list[VerifiedFile] = []
    live = True

    def open_with_save(path: Path) -> VerifiedFile:
        nonlocal live
        opened = open_canonical_file(path)
        if path == file:
            inspected.append(opened)
            # An ordinary editor save moves the old file aside and puts a new
            # version at its name while the older download is already open.
            file.rename(site / "previous")
            file.write_bytes(b"%PDF-1.7 New version")
            if surface == "retired_extension":
                live = False
        return opened

    with TestClient(app) as client:
        delivery: FileDelivery = cast(Any, client.app).state.file_delivery
        if surface in {"original", "html_redirect"}:
            url = _only_file_url(delivery.project_message(_assistant_payload(file))["content"])
        elif surface in {"extension", "retired_extension"}:
            identity = ExtensionRegistrationIdentity("fixture", "epoch")
            page = delivery.open_extension_page(
                extension="fixture", page="main", epoch="epoch", entry=entry
            )
            url = page["url"].removesuffix(entry.name) + file.name
            monkeypatch.setattr(
                runtime,
                "extensions",
                SimpleNamespace(
                    current_page=lambda candidate, page: (
                        (None, entry) if candidate == identity and page == "main" else None
                    ),
                    is_registration_current=lambda candidate: live and candidate == identity,
                ),
            )
        else:
            preview = delivery.open_preview(str(entry))
            url = preview["url"].removesuffix(entry.name) + file.name
        monkeypatch.setattr("server.file_delivery.open_canonical_file", open_with_save)
        response = client.get(url, follow_redirects=False)

    [opened] = inspected
    assert opened.stream.closed
    if surface == "retired_extension":
        assert response.status_code == 404 and response.content == b""
        return
    if surface == "html_redirect":
        assert response.status_code == 307
        return
    assert response.status_code == 200
    assert int(response.headers["content-length"]) == len(response.content)
    if surface == "preview_html":
        assert response.content.startswith(expected)
        assert b"vbot-preview-ready" in response.content
        assert delivery.preview_revision(preview["token"]) not in response.text
    else:
        assert response.content == expected
    if surface == "original":
        assert response.headers["content-type"].startswith("text/plain")
    assert file.read_bytes() == b"%PDF-1.7 New version"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["complete", "send_failure", "opening_cancelled", "disconnect"])
async def test_capability_response_owns_its_handle_across_asgi_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    app = FastAPI()
    register_file_routes(app)
    file = tmp_path / "notes.txt"
    file.write_bytes(b"draft" if end != "disconnect" else bytes(1024 * 1024))
    delivery = FileDelivery()
    app.state.file_delivery = delivery
    url = _only_file_url(delivery.project_message(_assistant_payload(file))["content"])
    scope = {
        "type": "http",
        "http_version": "1.1",
        "scheme": "http",
        "path": url,
        "method": "GET",
        "headers": [],
        "query_string": b"",
        "extensions": {"http.response.pathsend": {}},
    }
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    disconnected = asyncio.Event()
    release = threading.Event()
    handles: list[VerifiedFile] = []
    sent: list[MutableMapping[str, Any]] = []

    def delayed_open(path: Path) -> VerifiedFile:
        handle = open_canonical_file(path)
        handles.append(handle)
        if end == "opening_cancelled":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
        return handle

    async def receive() -> dict[str, Any]:
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        if end == "send_failure" and message["type"] == "http.response.body":
            raise OSError("Browser disconnected")
        sent.append(message)
        if end == "disconnect" and message["type"] == "http.response.body":
            disconnected.set()

    monkeypatch.setattr("server.file_delivery.open_canonical_file", delayed_open)
    if end == "opening_cancelled":
        request = asyncio.create_task(app(scope, receive, send))
        try:
            async with asyncio.timeout(2):
                await started.wait()
                request.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await request
        finally:
            release.set()
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        assert sent == []
    elif end == "send_failure":
        with pytest.raises(OSError):
            await app(scope, receive, send)
    elif end == "disconnect":
        await app(scope, receive, send)
        assert disconnected.is_set()
        assert sent[-1]["more_body"]
        assert sum(len(message.get("body", b"")) for message in sent) < file.stat().st_size
    else:
        await app(scope, receive, send)
        assert [message["type"] for message in sent] == [
            "http.response.start",
            "http.response.body",
        ]
        assert sent[1]["body"] == b"draft"
    [handle] = handles
    assert handle.stream.closed


@pytest.mark.parametrize("surface", ["tool", "assistant"])
def test_image_urls_change_for_same_size_overwrites_within_one_second(
    tmp_path: Path, surface: str
) -> None:
    image = tmp_path / "front.png"
    first = b"\x89PNG\r\n\x1a\nfirst"
    second = b"\x89PNG\r\n\x1a\nother"
    image.write_bytes(first)
    stamp = 1_780_000_000_000_000_000
    os.utime(image, ns=(stamp, stamp))
    delivery = FileDelivery()

    def url() -> str:
        if surface == "tool":
            return str(
                delivery.project_message({"media_files": [{"path": str(image), "kind": "image"}]})[
                    "media"
                ][0]["url"]
            )
        return _only_file_url(delivery.project_message(_assistant_payload(image))["content"])

    original_url = url()
    assert url() == original_url
    image.write_bytes(second)
    os.utime(image, ns=(stamp, stamp + 1_000_000))
    updated_url = url()
    assert updated_url != original_url
    for source in [original_url, updated_url]:
        delivered = delivery.resolve_token(source.removeprefix(FILE_URL_PREFIX))
        assert delivered is not None
        assert delivered.path.read_bytes() == second
    tampered = updated_url[:-1] + ("a" if updated_url[-1] != "a" else "b")
    assert delivery.resolve_token(tampered.removeprefix(FILE_URL_PREFIX)) is None


def test_tool_image_projection_rejects_non_absolute_paths(tmp_path: Path) -> None:
    delivery = FileDelivery()
    projected = delivery.project_message(
        {
            "media_files": [
                {"path": "relative.png", "kind": "image"},
                {"path": "https://example.com/image.png", "kind": "image"},
                {"path": str(tmp_path / "bad\0name"), "kind": "image"},
                None,
            ]
        }
    )
    assert projected == {"media": []}


def test_extension_page_capability_is_epoch_bound_and_scopes_assets(tmp_path: Path) -> None:
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("<script src='app.js'></script>", encoding="utf-8")
    (root / "app.js").write_text("export {};", encoding="utf-8")
    delivery = FileDelivery(secret=b"page-secret")

    page = delivery.open_extension_page(
        extension="fixture", page="main", epoch="epoch-1", entry=root / "index.html"
    )
    assert page["url"].startswith(EXTENSION_ASSET_URL_PREFIX)
    token = page["token"]
    claims = delivery.extension_page_claims(token)
    assert claims["extension"] == "fixture"
    assert claims["epoch"] == "epoch-1"
    with closing(delivery.open_extension_asset(token, "app.js")) as asset:
        assert asset.presentation.path == root / "app.js"
    with pytest.raises(ValueError):
        delivery.open_extension_asset(token, "../private.py").close()
    with pytest.raises(ValueError):
        delivery.open_extension_asset(token, "app.py").close()
    policy = delivery.extension_page_headers("http://localhost:8420/", token)[
        "Content-Security-Policy"
    ]
    assert "connect-src 'none'" in policy
    assert "https:" not in policy


def test_extension_build_assets_use_private_gzip_variants_under_the_same_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "web"
    assets = root / "assets"
    assets.mkdir(parents=True)
    entry = root / "page.html"
    script = assets / "page-a1b2c3d4.js"
    stylesheet = assets / "page-b1c2d3e4.css"
    entry.write_bytes(b"<!doctype html>")
    script.write_bytes(b"export const value = 'stable';\n" * 90)
    stylesheet.write_bytes(b"body { color: white; }")
    raw = script.read_bytes()
    wire = gzip.compress(raw)
    script.with_name(script.name + ".gz").write_bytes(wire)
    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    identity = ExtensionRegistrationIdentity("fixture", "epoch")
    live = True

    with TestClient(app) as client:
        delivery = cast(Any, client.app).state.file_delivery
        page = delivery.open_extension_page(
            extension=identity.name, page="main", epoch="epoch", entry=entry
        )
        base = page["url"].removesuffix(entry.name)
        url = base + f"assets/{script.name}"
        monkeypatch.setattr(
            runtime,
            "extensions",
            SimpleNamespace(
                current_page=lambda candidate, name: (None, entry) if name == "main" else None,
                is_registration_current=lambda candidate: live and candidate == identity,
            ),
        )
        accepts = {"Origin": "null", "Accept-Encoding": "gzip"}
        compressed = client.get(url, headers=accepts)
        unencoded = client.get(url, headers={"Origin": "null", "Accept-Encoding": "identity"})
        head = client.head(url, headers=accepts)
        partial = client.get(url, headers={**accepts, "Range": "bytes=0-5"})
        refused = client.head(
            url, headers={**accepts, "Range": "bytes=0-5", "Accept-Encoding": "gzip, identity;q=0"}
        )
        fallback = client.get(base + f"assets/{stylesheet.name}", headers=accepts)
        document = client.get(page["url"], headers=accepts)
        directly_requested = client.get(url + ".gz", headers=accepts)
        live = False
        retired = client.get(url, headers=accepts)

    assert compressed.status_code == unencoded.status_code == head.status_code == 200
    assert compressed.content == unencoded.content == raw
    assert compressed.headers["content-type"].startswith("text/javascript")
    assert compressed.headers["content-encoding"] == head.headers["content-encoding"] == "gzip"
    assert compressed.headers["content-length"] == head.headers["content-length"] == str(len(wire))
    assert "content-encoding" not in unencoded.headers and head.content == b""
    assert compressed.headers["etag"] != unencoded.headers["etag"]
    for variant in (compressed, unencoded, partial, fallback):
        assert variant.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert variant.headers["vary"] == "Accept-Encoding"
        assert variant.headers["access-control-allow-origin"] == "null"
        assert (
            variant.headers["content-security-policy"]
            == document.headers["content-security-policy"]
        )
        assert variant.headers["referrer-policy"] == "no-referrer"
    assert partial.status_code == 206 and partial.content == raw[:6]
    assert "content-encoding" not in partial.headers
    assert refused.status_code == 406 and refused.headers["vary"] == "Accept-Encoding"
    assert fallback.status_code == 200 and "content-encoding" not in fallback.headers
    assert document.headers["cache-control"] == "no-store"
    assert directly_requested.status_code == retired.status_code == 404


def test_bundled_page_font_aliases_only_serve_the_current_pages_declared_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.file_delivery._APP_ROOT", tmp_path)
    bundled = tmp_path / "resources/extensions/fixture/web"
    standalone = tmp_path / "data/extensions/fixture/web"
    shared = tmp_path / "webui/dist/assets"
    font = "geist-sans-variable-9A2zc_Nm.woff2"
    undeclared = "geist-mono-variable-kA3c2f_V.woff2"
    shared.mkdir(parents=True)
    (shared / font).write_bytes(b"wOF2 shared")
    (shared / undeclared).write_bytes(b"wOF2 other")
    marker = ".vbot-shared-fonts/" + font + ".ref"
    for root in (bundled, standalone):
        (root / "assets").mkdir(parents=True)
        (root / marker).parent.mkdir()
        (root / marker).touch()
        (root / "page.html").write_bytes(b"<!doctype html>")

    runtime = StubRuntime(tmp_path / "data", StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    identity = ExtensionRegistrationIdentity("fixture", "epoch")
    current = bundled / "page.html"
    origin = {"Origin": "null"}
    with TestClient(app) as client:
        delivery: FileDelivery = cast(Any, client.app).state.file_delivery
        monkeypatch.setattr(
            runtime,
            "extensions",
            SimpleNamespace(
                current_page=lambda candidate, name: (None, current) if name == "main" else None,
                is_registration_current=lambda candidate: candidate == identity,
            ),
        )
        page = delivery.open_extension_page(
            extension="fixture", page="main", epoch="epoch", entry=current
        )
        base = page["url"].removesuffix(current.name)
        url = base + "assets/" + font
        response = client.get(url, headers=origin)
        policy = client.get(page["url"]).headers["content-security-policy"]
        assert response.status_code == 200 and response.content == b"wOF2 shared"
        assert response.headers["content-type"] == "font/woff2"
        assert response.headers["access-control-allow-origin"] == "null"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-security-policy"] == policy
        assert "sandbox allow-scripts;" in policy
        assert f"font-src http://testserver{base} data:" in policy
        assert client.head(url, headers=origin).status_code == 200
        assert client.get(base + "assets/" + undeclared, headers=origin).status_code == 404
        assert client.get(base + marker, headers=origin).status_code == 404
        current = standalone / "page.html"
        assert client.get(url, headers=origin).status_code == 404
        page = delivery.open_extension_page(
            extension="fixture", page="main", epoch="epoch", entry=current
        )
        own_url = page["url"].removesuffix(current.name) + "assets/" + font
        assert client.get(own_url, headers=origin).status_code == 404
        (standalone / "assets" / font).write_bytes(b"wOF2 standalone")
        assert client.get(own_url, headers=origin).content == b"wOF2 standalone"


@pytest.mark.parametrize("timeline", [False, True])
def test_extension_run_capability_is_short_lived_and_identity_bound(monkeypatch, timeline) -> None:
    delivery = FileDelivery(secret=b"x" * 32)
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1000)

    capability = delivery.open_extension_run(
        extension="swarm",
        page="overview",
        epoch="epoch-a",
        group_id="group-a",
        run_id="run-a",
        after_sequence=4,
        timeline=timeline,
        child_limit=100 if timeline else 0,
    )
    token = capability["url"].split("/")[3]

    # A windowed timeline names its step window outside the signed token.
    assert capability["url"].endswith("/timeline?child_limit=100" if timeline else "/events")
    assert capability.get("timeline_version") == (1 if timeline else None)
    assert delivery.extension_run_claims(token) == {
        "extension": "swarm",
        "page": "overview",
        "epoch": "epoch-a",
        "group_id": "group-a",
        "run_id": "run-a",
        "after_sequence": 4,
        "expires_at": 1120,
    }
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1121)
    with pytest.raises(ValueError, match="unavailable"):
        delivery.extension_run_claims(token)
