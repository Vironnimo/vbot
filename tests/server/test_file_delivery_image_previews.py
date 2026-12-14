"""Browser image previews keep the authority and originals of signed file delivery."""

from __future__ import annotations

import asyncio
import io
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from core.access.config import access_config
from core.access.devices import DeviceStore, new_device
from core.attachments import AttachmentStore
from core.utils.canonical_file import VerifiedFile
from core.utils.workers import BoundedWorkerPool
from server import _file_routes, _image_previews
from server._file_routes import register_file_routes
from server._upload_routes import register_upload_routes
from server.app import create_app
from server.file_delivery import FileDelivery, OpenedFile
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


def test_animated_preview_serves_the_first_frame_and_keeps_the_animated_original(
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
            preview = client.get(f"{url}?w={width}", follow_redirects=False)
            assert preview.status_code == 200 and preview.headers["content-type"] == "image/webp"
            assert len(preview.content) < len(original)
            with Image.open(io.BytesIO(preview.content)) as decoded:
                assert decoded.size == frame.size
                assert not getattr(decoded, "is_animated", False)
                assert max(decoded.convert("L").tobytes()) > 200
        response = client.get(url)
        assert response.headers["content-type"] == "image/gif"
        assert response.content == original


@pytest.mark.parametrize("kind", ["oversized", "cmyk", "would_grow"])
def test_bounded_signed_previews_do_not_fetch_the_original_on_failure(
    tmp_path: Path, kind: str
) -> None:
    if kind == "oversized":
        image = tmp_path / "large.png"
        Image.new("RGB", (40, 20), "red").save(image)
        with image.open("r+b") as blob:
            blob.truncate(20 * 1024 * 1024 + 1)
    elif kind == "cmyk":
        image = tmp_path / "color.jpg"
        Image.new("CMYK", (640, 640), "red").save(image)
    else:
        image = tmp_path / "noise.jpg"
        noise = Random(42).randbytes(640 * 640 * 3)
        Image.frombytes("RGB", (640, 640), noise).save(image, quality=12)

    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        url = _file_url(app.state.file_delivery, image)
        unavailable = client.get(f"{url}?w=640", headers={"If-None-Match": "*"})
        assert unavailable.status_code == 204 and not unavailable.content
        assert unavailable.headers["cache-control"] == "no-store"
        assert "location" not in unavailable.headers and not unavailable.history
        with image.open("rb") as blob:
            part = client.get(url, headers={"Range": "bytes=0-63"})
            assert part.status_code == 206 and part.content == blob.read(64)


def test_bounded_signed_preview_renders_a_tiny_source(tmp_path: Path) -> None:
    image = tmp_path / "tiny.png"
    Image.new("RGBA", (660, 20), (40, 133, 220, 150)).save(image)
    assert image.stat().st_size < 4096
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path / "data", StubAdapter())))
    with TestClient(app) as client:
        response = client.get(f"{_file_url(app.state.file_delivery, image)}?w=320")
        assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
        assert len(response.content) <= 4096 and not response.history
        with Image.open(io.BytesIO(response.content)) as decoded:
            assert decoded.size == (320, 10)
            assert decoded.getchannel("A").getextrema() == (150, 150)


@pytest.mark.asyncio
async def test_image_preview_limits_snapshots_and_encodes_across_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    delivery = app.state.file_delivery = FileDelivery()
    register_file_routes(app)
    urls: list[str] = []
    for index in range(8):
        directory = tmp_path / str(index)
        directory.mkdir()
        image = directory / "frame.bmp"
        Image.new("RGB", (660, 200), (index, 40, 60)).save(image)
        urls.append(f"{_file_url(delivery, image)}?w=320")

    loop = asyncio.get_running_loop()
    requests_queued = asyncio.Event()
    encoded: asyncio.Queue[None] = asyncio.Queue()
    snapshots: asyncio.Queue[None] = asyncio.Queue()
    released = threading.Event()
    queued = 0
    active_encodes = peak_encodes = 0
    active_snapshots = peak_snapshots = 0
    observed = threading.Lock()
    preview = _file_routes.signed_file_preview
    read = VerifiedFile.read
    encode = _image_previews._encode_preview

    async def record_admission(
        opened: OpenedFile, workers: BoundedWorkerPool, width: int
    ) -> _image_previews.FilePreview | None:
        nonlocal queued
        queued += 1
        if queued == len(urls):
            requests_queued.set()
        return await preview(opened, workers, width)

    def observe_read(handle: VerifiedFile, offset: int, length: int) -> bytes:
        nonlocal active_snapshots, peak_snapshots
        if length == handle.status.st_size + 1:
            with observed:
                active_snapshots += 1
                peak_snapshots = max(peak_snapshots, active_snapshots)
            loop.call_soon_threadsafe(snapshots.put_nowait, None)
        return read(handle, offset, length)

    def hold_encoder(*args: Any, **kwargs: Any) -> bytes | None:
        nonlocal active_encodes, peak_encodes, active_snapshots
        with observed:
            active_encodes += 1
            peak_encodes = max(peak_encodes, active_encodes)
        loop.call_soon_threadsafe(encoded.put_nowait, None)
        try:
            assert released.wait(5)
            return encode(*args, **kwargs)
        finally:
            with observed:
                active_encodes -= 1
                active_snapshots -= 1

    monkeypatch.setattr(_file_routes, "signed_file_preview", record_admission)
    monkeypatch.setattr(VerifiedFile, "read", observe_read)
    monkeypatch.setattr(_image_previews, "_encode_preview", hold_encoder)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        tasks = [asyncio.create_task(client.get(url)) for url in urls]
        try:
            async with asyncio.timeout(3):
                await requests_queued.wait()
                await encoded.get()
                await encoded.get()
                for _ in range(4):
                    await snapshots.get()
        finally:
            released.set()
            responses = await asyncio.gather(*tasks)
    assert all(response.status_code == 200 for response in responses)
    assert peak_encodes == 2
    assert peak_snapshots == 4


@pytest.mark.asyncio
async def test_slow_signed_reads_leave_capacity_for_independent_preview_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    delivery = app.state.file_delivery = FileDelivery()
    register_file_routes(app)
    attachments = AttachmentStore(tmp_path / "data")
    app.state.runtime = SimpleNamespace(attachment_store=attachments)
    register_upload_routes(app)
    stalled_paths = []
    for index in range(4):
        directory = tmp_path / f"stalled_{index}"
        directory.mkdir()
        image = directory / "frame.bmp"
        Image.new("RGB", (542, 150), (index, 0, 100)).save(image)
        stalled_paths.append(image)
    stalled_urls = [_file_url(delivery, image) for image in stalled_paths]
    ready = tmp_path / "available.bmp"
    Image.new("RGB", (542, 150), "olive").save(ready)
    available_url = _file_url(delivery, ready)
    record = attachments.store(ready.name, ready.read_bytes())

    loop = asyncio.get_running_loop()
    read_started: asyncio.Queue[Path] = asyncio.Queue()
    released = threading.Event()
    read = VerifiedFile.read

    def stall_read(handle: VerifiedFile, offset: int, length: int) -> bytes:
        if handle.path in stalled_paths and length == handle.status.st_size + 1:
            loop.call_soon_threadsafe(read_started.put_nowait, handle.path)
            assert released.wait(5)
        return read(handle, offset, length)

    monkeypatch.setattr(VerifiedFile, "read", stall_read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        tasks = [asyncio.create_task(client.get(f"{url}?w=320")) for url in stalled_urls[:2]]
        try:
            async with asyncio.timeout(3):
                assert {await read_started.get(), await read_started.get()} == set(
                    stalled_paths[:2]
                )
                available = await client.get(f"{available_url}?w=320")
                assert available.status_code == 200
                tasks.extend(
                    asyncio.create_task(client.get(f"{url}?w=320")) for url in stalled_urls[2:]
                )
                tasks.append(asyncio.create_task(client.get(f"{stalled_urls[0]}?w=640")))
                assert {await read_started.get(), await read_started.get()} == set(
                    stalled_paths[2:]
                )
                attachment = await client.get(f"/api/attachments/{record.id}?w=320")
                assert attachment.status_code == 200
                assert all(not task.done() for task in tasks)
        finally:
            released.set()
            responses = await asyncio.gather(*tasks)
    assert all(response.status_code == 200 for response in responses)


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
