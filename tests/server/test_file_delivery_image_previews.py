"""Browser image previews keep the authority and originals of signed file delivery."""

from __future__ import annotations

import io
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.access.config import access_config
from core.access.devices import DeviceStore, new_device
from server.app import create_app
from server.file_delivery import FileDelivery
from tests.server.rpc_test_support import StubAdapter, StubRuntime


def _file_url(delivery: FileDelivery, path: Path) -> str:
    projected = delivery.project_message({"media_files": [{"kind": "image", "path": str(path)}]})
    return cast(str, projected["media"][0]["url"])


def test_preview_validators_are_independent_of_other_widths_and_originals(
    tmp_path: Path,
) -> None:
    image = tmp_path / "frame.bmp"
    Image.new("RGB", (800, 400), "red").save(image)
    original = image.read_bytes()
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        url = _file_url(app.state.file_delivery, image)
        full = client.get(url)
        assert full.content == original
        assert full.headers["cache-control"] == "no-store"
        validators = {full.headers["etag"]}
        for width in (320, 640):
            preview_url = f"{url}?w={width}"
            preview = client.get(preview_url)
            assert preview.status_code == 200 and preview.headers["content-type"] == "image/webp"
            assert preview.headers["content-disposition"] == "inline"
            assert preview.headers["cache-control"] == "private, no-cache"
            assert len(preview.content) < len(original) / 2
            with Image.open(io.BytesIO(preview.content)) as decoded:
                assert decoded.size == (width, width // 2)

            tag = preview.headers["etag"]
            assert tag not in validators
            cached = client.get(preview_url, headers={"If-None-Match": f'"stale", W/{tag}'})
            assert cached.status_code == 304 and not cached.content
            assert cached.headers["etag"] == tag
            assert cached.headers["cache-control"] == "private, no-cache"
            assert (
                client.get(
                    preview_url, headers={"If-None-Match": ", ".join(sorted(validators))}
                ).status_code
                == 200
            )
            validators.add(tag)

        ranged = client.get(f"{url}?w=320", headers={"Range": "bytes=0-63"})
        (redirect,) = ranged.history
        assert redirect.status_code == 307 and redirect.headers["location"] == url
        assert redirect.headers["cache-control"] == "no-store"
        assert ranged.status_code == 206 and ranged.content == original[:64]
        assert ranged.headers["content-range"] == f"bytes 0-63/{len(original)}"
        downloaded = client.get(f"{url}?w=640&download=true")
        assert downloaded.content == original
        assert downloaded.headers["content-disposition"] == 'attachment; filename="frame.bmp"'
        for query in ("w=321", "w=320&w=640"):
            refused = client.get(f"{url}?{query}")
            assert refused.status_code == 422 and refused.headers["cache-control"] == "no-store"


def test_preview_revalidates_current_bytes_even_with_a_reused_size_and_mtime(
    tmp_path: Path,
) -> None:
    image = tmp_path / "frame.bmp"
    Image.new("RGB", (700, 500), "red").save(image)
    status = image.stat()
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        url = f"{_file_url(app.state.file_delivery, image)}?w=320"
        first = client.get(url)
        old_validator = {"If-None-Match": first.headers["etag"]}
        Image.new("RGB", (700, 500), "blue").save(image)
        os.utime(image, ns=(status.st_atime_ns, status.st_mtime_ns))
        assert image.stat().st_size == status.st_size
        assert image.stat().st_mtime_ns == status.st_mtime_ns
        second = client.get(url, headers=old_validator)
        assert second.status_code == 200 and second.content != first.content
        assert second.headers["etag"] != first.headers["etag"]
        second_validator = {"If-None-Match": second.headers["etag"]}

        replacement = tmp_path / "other.bmp"
        image.rename(replacement)
        assert client.get(url, headers=second_validator).status_code == 404
        try:
            image.symlink_to(replacement)
        except OSError:
            # A directory is also outside the regular-file authority.
            image.mkdir()
        refused = client.get(url, headers=second_validator)
        assert refused.status_code == 404 and refused.headers["cache-control"] == "no-store"


def test_animated_preview_falls_back_to_the_same_original_for_both_widths(
    tmp_path: Path,
) -> None:
    gif = tmp_path / "clip.gif"
    frame = Image.frombytes("L", (128, 128), Random(17).randbytes(128 * 128))
    frame.save(gif, save_all=True, append_images=[Image.new("L", frame.size)])
    original = gif.read_bytes()
    assert len(original) >= 4096
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        url = _file_url(app.state.file_delivery, gif)
        for width in (320, 640):
            fallback = client.get(
                f"{url}?w={width}&download=false",
                headers={"If-None-Match": "*"},
                follow_redirects=False,
            )
            assert fallback.status_code == 307 and not fallback.content
            assert fallback.headers["location"] == f"{url}?download=false"
            assert fallback.headers["cache-control"] == "no-store"
        response = client.get(f"{url}?w=320")
        assert response.headers["content-type"] == "image/gif"
        assert response.content == original


def test_signed_preview_cache_hits_still_require_the_issuing_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "frame.bmp"
    Image.new("RGB", (720, 480), "green").save(image)
    data = tmp_path / "data"
    store = DeviceStore(data)
    store.load()
    issuer, _ = new_device(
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
    with TestClient(app, base_url="https://testserver") as client:
        delivery = app.state.file_delivery
        internal = f"{_file_url(delivery, image)}?w=320"
        issued = delivery.bind_payload(internal, issuer.id)
        expires_at = int(time.time()) + 600
        expires = delivery.bind_payload(internal, issuer.id, expires_at=expires_at)
        still_allowed = delivery.bind_payload(internal, other.id)
        first = client.get(issued)
        assert first.status_code == 200 and first.headers["content-type"] == "image/webp"
        bearer = {"Authorization": f"Bearer {other_token}"}
        conditional = {**bearer, "If-None-Match": first.headers["etag"]}
        assert client.get(expires, headers=conditional).status_code == 304
        assert client.get(internal, headers=conditional).status_code == 404
        assert client.get(issued, headers={**conditional, "Origin": "null"}).status_code == 403
        monkeypatch.setattr("server.file_delivery.time.time", lambda: expires_at)
        assert client.get(expires, headers=conditional).status_code == 404
        revoked = client.post(
            "/api/rpc",
            json={"method": "devices.revoke", "params": {"id": issuer.id}},
            headers=bearer,
        )
        assert revoked.json()["ok"], revoked.text
        assert client.get(issued, headers=conditional).status_code == 404
        assert client.get(still_allowed, headers=conditional).status_code == 304
