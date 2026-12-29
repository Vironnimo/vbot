"""Attachment upload and download endpoints."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading
from collections.abc import Callable
from os import stat_result
from pathlib import Path
from random import Random
from typing import Any, override

import anyio.to_thread
import httpx
import pytest
import starlette.formparsers as formparsers
from fastapi import HTTPException, Request  # type: ignore[import-not-found]
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from PIL import Image
from starlette.requests import ClientDisconnect

from core.attachments import AttachmentRecord, AttachmentStore
from server import _image_previews, _upload_routes
from server._request_bodies import (
    MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES,
    UPLOAD_READ_CHUNK_SIZE_BYTES,
    _parse_upload_file_with_limit,
)
from server.app import create_app
from tests.server.app_test_support import ServerStubRuntime

_JPEG = b"\xff\xd8\xff\xe0" + (b"\x00" * 32)


class _RecordingAttachmentStore(AttachmentStore):
    def __init__(self, data_dir: Path, *, max_size_bytes: int) -> None:
        super().__init__(data_dir, max_size_bytes=max_size_bytes)
        self.stored: list[str] = []
        self.reads_on_event_loop: list[bool] = []

    @override
    def store(
        self, filename: str, data: bytes, *, require_known_type: bool = False
    ) -> AttachmentRecord:
        self.stored.append(filename)
        return super().store(filename, data, require_known_type=require_known_type)

    @override
    def _get_record(
        self, attachment_id: str, *, require_blob: bool, canonical_path: bool = False
    ) -> tuple[AttachmentRecord, stat_result | None]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.reads_on_event_loop.append(False)
        else:
            self.reads_on_event_loop.append(True)
        return super()._get_record(
            attachment_id, require_blob=require_blob, canonical_path=canonical_path
        )


def test_upload_returns_sniffed_metadata_and_serves_original_bytes(
    tmp_path: Path,
) -> None:
    text = b"hello from text file\nsecond line"
    executable = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00"
    store = _RecordingAttachmentStore(tmp_path / "data", max_size_bytes=20_971_520)

    with _client(tmp_path, store) as client:
        photo = client.post("/api/upload", files={"file": ("photo.jpg", _JPEG, "image/jpeg")})
        note = client.post("/api/upload", files={"file": ("note.txt", text, "text/plain")})
        binary = client.post(
            "/api/upload", files={"file": ("payload.exe", executable, "image/jpeg")}
        )
        downloaded = client.get(f"/api/attachments/{binary.json()['attachment_id']}")
        served = client.get(f"/api/attachments/{photo.json()['attachment_id']}")
        unknown = client.get("/api/attachments/missing")

    photo_body, note_body = photo.json(), note.json()
    assert photo_body["attachment_id"] and note_body["attachment_id"]
    assert {key: photo_body[key] for key in ("filename", "media_type", "size_bytes")} == {
        "filename": "photo.jpg",
        "media_type": "image/jpeg",
        "size_bytes": len(_JPEG),
    }
    assert (note_body["filename"], note_body["size_bytes"]) == ("note.txt", len(text))
    assert note_body["media_type"].startswith("text/")
    # Uploads return metadata only, never extracted text.
    assert "text_content" not in photo_body and "text_content" not in note_body
    assert served.headers["content-type"].startswith("image/jpeg")
    assert served.headers["content-disposition"] == 'inline; filename="photo.jpg"'
    assert served.content == _JPEG
    assert unknown.status_code == 404
    assert binary.json()["media_type"] == "application/octet-stream"
    assert downloaded.headers["content-type"] == "application/octet-stream"
    assert downloaded.headers["content-disposition"] == 'attachment; filename="payload.exe"'
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    assert downloaded.content == executable
    assert store.reads_on_event_loop == [False, False, False]


def test_attachment_ranges_are_served_from_the_validated_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path / "data")
    record = store.store("sample.txt", b"abcdefgh")
    url = f"/api/attachments/{record.id}"
    with _client(tmp_path, store) as client:
        full = client.get(url)
        suffix = client.get(url, headers={"Range": "bytes=-10"})
        assert suffix.status_code == 206 and suffix.content == full.content
        assert suffix.headers["content-range"] == "bytes 0-7/8"
        mixed = client.get(url, headers={"Range": "bytes=0-1,8-"})
        assert mixed.status_code == 206 and mixed.content == b"ab"
        for unsatisfiable in ("8-", "-0"):
            refusal = client.get(url, headers={"Range": f"bytes={unsatisfiable}"})
            assert refusal.status_code == 416 and refusal.headers["content-range"] == "bytes */8"
        for invalid in ("4-3", "8-2,2-4", "+1-2", "0_1-"):
            assert client.get(url, headers={"Range": f"bytes={invalid}"}).status_code == 400
        long_suffix = client.get(url, headers={"Range": "bytes=-" + "9" * 4400})
        assert long_suffix.status_code == 206 and long_suffix.content == full.content
        parts = client.get(url, headers={"Range": "bytes=0-1,4-5"})
        assert parts.status_code == 206
        assert int(parts.headers["content-length"]) == len(parts.content)
        assert b"Content-Range: bytes 0-1/8\r\n\r\nab\r\n" in parts.content
        assert b"Content-Range: bytes 4-5/8\r\n\r\nef\r\n" in parts.content
        resume = {"Range": "bytes=4-", "If-Range": full.headers["etag"]}
        assert client.get(url, headers=resume).content == b"efgh"

        # An in-place restore can preserve file id, size and modification time.
        path = Path(record.file_path)
        status = path.stat()
        path.write_bytes(b"ABCDEFGH")
        os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns))
        restored = client.get(url, headers=resume)
        assert restored.status_code == 200 and restored.content == b"ABCDEFGH"
        assert restored.headers["etag"] != full.headers["etag"]

        # Replace the blob after lookup, before the response opens it.
        lookup = store.get_for_download

        async def replaced(attachment_id: str) -> tuple[AttachmentRecord, stat_result]:
            result = await lookup(attachment_id)
            replacement = tmp_path / "replacement.txt"
            replacement.write_bytes(b"12345678")
            replacement.replace(record.file_path)
            return result

        monkeypatch.setattr(store, "get_for_download", replaced)
        stale = client.get(url, headers=resume)
        assert stale.status_code == 404 and stale.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("media_type", ["image/png", "image/jpeg"])
def test_attachment_previews_preserve_shape_orientation_and_original(
    tmp_path: Path, media_type: str
) -> None:
    image = Image.frombytes("L", (960, 480), Random(1337).randbytes(960 * 480)).convert("RGB")
    if media_type == "image/png":
        image.putalpha(160)
        original = _encode(image, "PNG")
    else:
        orientation = Image.Exif()
        orientation[274] = 6  # Rotate 90 degrees clockwise.
        original = _encode(image, "JPEG", quality=95, exif=orientation)

    store = AttachmentStore(tmp_path / "data")
    with _client(tmp_path, store) as client:
        upload = client.post("/api/upload", files={"file": ("sample", original, media_type)})
        record = store.get(upload.json()["attachment_id"])
        path = Path(record.file_path)
        # A restored blob can have different change and modification times.
        status = path.stat()
        os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns - 1_000_000_000))
        url = f"/api/attachments/{record.id}"
        full = client.get(url)
        assert full.content == original
        assert full.headers["content-type"] == media_type
        assert full.headers["content-disposition"].startswith("inline;")
        bounded_range = client.get(f"{url}?w=320&fallback=false", headers={"Range": "bytes=0-15"})
        assert bounded_range.status_code == 206 and bounded_range.content == original[:16]
        assert bounded_range.history[0].headers["location"] == url
        validators = {full.headers["etag"]}
        for width in (320, 640):
            preview = client.get(url, params={"w": width})
            assert preview.status_code == 200 and preview.headers["content-type"] == "image/webp"
            assert preview.headers["content-disposition"] == "inline"
            assert len(preview.content) < len(original) / 2
            with Image.open(io.BytesIO(preview.content)) as decoded:
                if media_type == "image/png":
                    assert decoded.size == (width, width // 2)
                    pixel = decoded.getpixel((0, 0))
                    assert isinstance(pixel, tuple) and pixel[3] == 160
                else:
                    assert decoded.size == (width // 2, width)
            validators.add(preview.headers["etag"])
        assert len(validators) == 3


def test_attachment_revalidates_current_blob_before_preparing_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path / "data")
    image = Image.frombytes("L", (640, 320), Random(17).randbytes(640 * 320))
    record = store.store("sample.png", _encode(image, "PNG"))
    url = f"/api/attachments/{record.id}?w=320"
    with _client(tmp_path, store) as client:
        first = client.get(url)
        assert first.headers["content-type"] == "image/webp"
        assert first.headers["cache-control"] == "private, no-cache"
        tag = first.headers["etag"]

        async def unexpected_preview(*args: object) -> bytes:
            pytest.fail("A matching validator should skip the preview worker")

        monkeypatch.setattr(_upload_routes, "attachment_preview", unexpected_preview)
        cached = client.get(url, headers={"If-None-Match": f'"stale", W/{tag}'})
        assert cached.status_code == 304 and not cached.content
        assert cached.headers["etag"] == tag
        assert cached.headers["cache-control"] == "private, no-cache"

        store.delete(record.id)
        missing = client.get(url, headers={"If-None-Match": tag})
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_cached_attachment_preview_can_serve_while_another_encodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path / "data")
    image = Image.frombytes("L", (640, 320), Random(47).randbytes(640 * 320))
    data = _encode(image, "PNG")
    warm = await store.store_async("warm.png", data)
    cold = await store.store_async("cold.png", data)
    app = create_app(runtime=ServerStubRuntime(tmp_path / "data", attachment_store=store))
    loop = asyncio.get_running_loop()
    encoding, release = asyncio.Event(), threading.Event()
    encode = _image_previews._encode_preview

    def held_encode(*args: Any, **kwargs: Any) -> bytes | None:
        loop.call_soon_threadsafe(encoding.set)
        assert release.wait(5)
        return encode(*args, **kwargs)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        warm_url = f"/api/attachments/{warm.id}?w=320"
        initial = await client.get(warm_url)
        assert initial.status_code == 200 and initial.headers["content-type"] == "image/webp"
        monkeypatch.setattr(_image_previews, "_encode_preview", held_encode)
        pending = asyncio.create_task(client.get(f"/api/attachments/{cold.id}?w=320"))
        try:
            async with asyncio.timeout(2):
                await encoding.wait()
                served = await client.get(warm_url)
                assert served.status_code == 200 and served.content == initial.content
                assert not pending.done()
        finally:
            release.set()
            generated = await pending
        assert generated.status_code == 200 and generated.content == initial.content


def test_attachment_preview_rejects_unsupported_or_repeated_widths(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    store = AttachmentStore(tmp_path / "data")
    record = store.store("photo.jpg", _JPEG)
    widths: tuple[str | list[str], ...] = ("1", "320.0", "999999999", "", ["320", "640"])
    with _client(tmp_path, store) as client:
        for width in widths:
            with subtests.test(width=width):
                response = client.get(f"/api/attachments/{record.id}", params={"w": width})
                assert response.status_code == 422


@pytest.mark.parametrize(
    "variant",
    ["text", "animated", "tiny_grayscale", "malformed", "too_many_pixels", "too_many_bytes"],
)
def test_unconvertible_attachment_previews_share_one_original_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    if variant == "text":
        filename, data = "note.txt", b"sample text " * 400
    elif variant == "tiny_grayscale":
        # Two packed 2-bit samples, a transparent gray (1) and opaque white (3).
        filename, data = (
            "tiny.png",
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAIAAAABAgAAAACb+Tj3AAAAAnRSTlMAAQGU/a4A"
                "AAAKSURBVHicYygAAAByAHE7v4YDAAAAAElFTkSuQmCC"
            ),
        )
    elif variant == "malformed":
        filename, data = "bad.jpg", _JPEG * 160
    else:
        image = Image.frombytes("L", (128, 128), Random(17).randbytes(128 * 128))
        if variant == "animated":
            filename = "sample.gif"
            data = _encode(image, "GIF", save_all=True, append_images=[Image.new("L", image.size)])
        else:
            if variant == "too_many_pixels":
                monkeypatch.setattr(_image_previews, "_MAX_SOURCE_PIXELS", 100)
            else:
                monkeypatch.setattr(_image_previews, "_MAX_SOURCE_BYTES", 4096)
            filename, data = "oversized.png", _encode(image, "PNG")
        assert len(data) >= 4096

    store = AttachmentStore(tmp_path / "data")
    record = store.store(filename, data)
    original = f"/api/attachments/{record.id}"
    with _client(tmp_path, store) as client:
        for width in (320, 640):
            fallback = client.get(
                f"{original}?w={width}",
                # The redirect takes precedence over cache preconditions.
                headers={"If-None-Match": "*"},
                follow_redirects=False,
            )
            assert fallback.status_code == 307 and not fallback.content
            assert fallback.headers["location"] == original
            assert fallback.headers["cache-control"] == "no-store"
            bounded = client.get(f"{original}?w={width}&fallback=false", follow_redirects=False)
            assert "location" not in bounded.headers
            if variant in {"animated", "tiny_grayscale"}:
                assert (
                    bounded.status_code == 200 and bounded.headers["content-type"] == "image/webp"
                )
                with Image.open(io.BytesIO(bounded.content)) as preview:
                    assert not getattr(preview, "is_animated", False)
                    if variant == "tiny_grayscale":
                        assert preview.convert("RGBA").getchannel("A").tobytes() == b"\x00\xff"
            else:
                assert bounded.status_code == 204 and not bounded.content
                assert bounded.headers["cache-control"] == "no-store"
        response = client.get(original)
        cached = client.get(original, headers={"If-None-Match": response.headers["etag"]})
    assert response.status_code == 200
    assert response.headers["content-type"].split(";", 1)[0] == record.media_type
    assert response.content == data
    assert cached.status_code == 304 and not cached.content


def _encode(image: Image.Image, format_name: str, **options: Any) -> bytes:
    with io.BytesIO() as output:
        image.save(output, format_name, **options)
        return output.getvalue()


def test_upload_limit_rejects_before_storing(tmp_path: Path) -> None:
    store = _RecordingAttachmentStore(tmp_path / "data", max_size_bytes=3)

    with _client(tmp_path, store) as client:
        exact = client.post("/api/upload", files={"file": ("exact.txt", b"abc", "text/plain")})
        too_large = client.post("/api/upload", files={"file": ("large.txt", b"abcd", "text/plain")})
        # A declared length beyond limit plus multipart overhead is refused unread.
        declared_too_large = client.post(
            "/api/upload",
            content=b"",
            headers={
                "content-type": "multipart/form-data; boundary=vbot",
                "content-length": str(3 + MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES + 1),
            },
        )

    assert (exact.status_code, exact.json()["size_bytes"]) == (200, 3)
    assert too_large.status_code == declared_too_large.status_code == 413
    assert store.stored == ["exact.txt"]


@pytest.mark.asyncio
async def test_blocked_rolled_upload_leaves_other_transfers_and_http_workers_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    large = b"a" * UPLOAD_READ_CHUNK_SIZE_BYTES + b"last"
    store = AttachmentStore(tmp_path / "data", max_size_bytes=len(large))
    app = create_app(runtime=ServerStubRuntime(tmp_path / "data", attachment_store=store))
    loop = asyncio.get_running_loop()
    reading, release = asyncio.Event(), threading.Event()
    spool = formparsers.SpooledTemporaryFile

    def hold_first_spool(*args: Any, **kwargs: Any) -> Any:
        file = spool(*args, **kwargs)
        if reading.is_set():
            return file
        original: Callable[[int], bytes] = file.read

        def read(size: int) -> bytes:
            loop.call_soon_threadsafe(reading.set)
            assert release.wait(5)
            return original(size)

        monkeypatch.setattr(file, "read", read)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", hold_first_spool)
    monkeypatch.setattr(formparsers.MultiPartParser, "spool_max_size", 1)
    # One real framework slot makes cross-transfer starvation deterministic.
    limiter = anyio.to_thread.current_default_thread_limiter()
    monkeypatch.setattr(limiter, "total_tokens", 1)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        slow = asyncio.create_task(client.post("/api/upload", files={"file": ("a.txt", large)}))
        try:
            async with asyncio.timeout(2):
                await reading.wait()
                other = await client.post("/api/upload", files={"file": ("b.txt", b"other")})
                assert other.status_code == 200
                served = await client.get(f"/api/attachments/{other.json()['attachment_id']}")
                assert served.status_code == 200 and served.content == b"other"
                assert not slow.done()
        finally:
            release.set()
            result = await slow
        assert result.status_code == 200 and result.json()["size_bytes"] == len(large)
        served = await client.get(f"/api/attachments/{result.json()['attachment_id']}")
        assert served.content == large


def test_attachment_ticket_can_only_publish_once_and_recovers_the_original_result(
    tmp_path: Path,
) -> None:
    store = _RecordingAttachmentStore(tmp_path / "data", max_size_bytes=1024)
    url = "/api/media/transfers/attachment"
    with _client(tmp_path, store) as client:
        headers = {"X-Vbot-Media-Transfer": client.post(url).json()["ticket"]}
        assert client.get(url, headers=headers).status_code == 204
        files = {"file": ("note.txt", b"one upload", "text/plain")}
        original = client.post("/api/upload", headers=headers, files=files)
        duplicate = client.post("/api/upload", headers=headers, files=files)
        replay = client.get(url, headers=headers)
        assert client.get("/api/media/transfers/transcription", headers=headers).status_code == 410
        assert client.delete(url, headers=headers).status_code == 204
        expired = client.get(url, headers=headers)
        assert client.post("/api/upload", headers=headers, files=files).status_code == 410
    assert store.stored == ["note.txt"]
    assert duplicate.status_code == 409
    assert replay.json() == original.json()
    assert expired.status_code == 410
    assert replay.headers["cache-control"] == expired.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_upload_stops_consuming_chunked_body_after_file_limit() -> None:
    # TestClient buffers request bodies, so consumption is observed on the parser.
    closing_boundary_consumed = False
    chunks = [
        (
            b"--vbot\r\n"
            b'Content-Disposition: form-data; name="file"; filename="large.bin"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n"
        ),
        b"a" * 128,
        b"\r\n--vbot--\r\n",
    ]

    async def receive() -> dict[str, Any]:
        nonlocal closing_boundary_consumed
        body = chunks.pop(0)
        if not chunks:
            closing_boundary_consumed = True
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/upload",
            "headers": [(b"content-type", b"multipart/form-data; boundary=vbot")],
        },
        receive,
    )
    with pytest.raises(HTTPException) as exc_info:
        await _parse_upload_file_with_limit(request, max_size_bytes=3, upload_kind="Attachment")

    assert exc_info.value.status_code == 413
    assert closing_boundary_consumed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["disconnect", "cancel", "incomplete", "unfinished-field", "malformed", "complete"]
)
async def test_upload_parser_releases_every_unclaimed_spool(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    opened: list[Any] = []
    original = formparsers.SpooledTemporaryFile

    def track_spool(*args: Any, **kwargs: Any) -> Any:
        file = original(*args, **kwargs)
        opened.append(file)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track_spool)
    monkeypatch.setattr(formparsers.MultiPartParser, "spool_max_size", 2)
    initial = (
        b'--vbot\r\nContent-Disposition: form-data; name="file"; filename="note.txt"\r\n\r\nhello'
    )
    first = True

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": initial, "more_body": True}
        if ending == "disconnect":
            return {"type": "http.disconnect"}
        if ending == "cancel":
            raise asyncio.CancelledError
        tail = {
            "incomplete": b"",
            "unfinished-field": (
                b'\r\n--vbot\r\nContent-Disposition: form-data; name="description"\r\n\r\n'
                b"partial description"
            ),
            "malformed": b"\r\n--vbot\r\ninvalid header\r\n\r\n",
            "complete": b"\r\n--vbot--\r\n",
        }[ending]
        return {"type": "http.request", "body": tail, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/upload",
            "headers": [(b"content-type", b"multipart/form-data; boundary=vbot")],
        },
        receive,
    )
    try:
        if ending == "complete":
            file = await _parse_upload_file_with_limit(
                request, max_size_bytes=1024, upload_kind="Attachment"
            )
            assert not file.file.closed
            assert await file.read() == b"hello"
            await file.close()
        else:
            error = {
                "disconnect": ClientDisconnect,
                "cancel": asyncio.CancelledError,
                "incomplete": HTTPException,
                "unfinished-field": HTTPException,
                "malformed": HTTPException,
            }[ending]
            with pytest.raises(error) as caught:
                await _parse_upload_file_with_limit(
                    request, max_size_bytes=1024, upload_kind="Attachment"
                )
            if isinstance(caught.value, HTTPException):
                assert caught.value.status_code == (422 if ending == "incomplete" else 400)
        assert len(opened) == 1 and opened[0].closed
    finally:
        for spool in opened:
            spool.close()


@pytest.mark.parametrize(
    "metadata_change",
    [None, {"media_type": []}, {"media_type": {}}],
    ids=["invalid-json", "array-media-type", "object-media-type"],
)
def test_get_attachment_with_corrupt_metadata_is_unavailable_not_internal_error(
    tmp_path: Path, metadata_change: dict[str, object] | None
) -> None:
    store = AttachmentStore(tmp_path / "data", max_size_bytes=1024)

    with _client(tmp_path, store) as client:
        upload = client.post("/api/upload", files={"file": ("photo.jpg", _JPEG, "image/jpeg")})
        attachment_id = upload.json()["attachment_id"]
        path = store._sidecar_path(attachment_id)  # noqa: SLF001
        text = (
            "{not json"
            if metadata_change is None
            else json.dumps({**json.loads(path.read_text(encoding="utf-8")), **metadata_change})
        )
        path.write_text(text, encoding="utf-8")
        response = client.get(f"/api/attachments/{attachment_id}")

    assert response.status_code == 404
    assert "sidecar" not in response.text.lower()


def _client(tmp_path: Path, store: AttachmentStore | None = None) -> TestClient:
    data_dir = tmp_path / "data"
    attachment_store = store or AttachmentStore(data_dir, max_size_bytes=20_971_520)
    runtime = ServerStubRuntime(data_dir, attachment_store=attachment_store)
    return TestClient(create_app(runtime=runtime))
