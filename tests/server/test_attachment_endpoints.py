"""Attachment upload and download endpoints."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import anyio.to_thread
import httpx
import pytest
import starlette.formparsers as formparsers
from fastapi import HTTPException, Request  # type: ignore[import-not-found]
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.requests import ClientDisconnect

from core.attachments import AttachmentRecord, AttachmentStore
from server._request_bodies import (
    MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES,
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
    def store(self, filename: str, data: bytes) -> Any:
        self.stored.append(filename)
        return super().store(filename, data)

    @override
    def get(self, attachment_id: str) -> AttachmentRecord:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.reads_on_event_loop.append(False)
        else:
            self.reads_on_event_loop.append(True)
        return super().get(attachment_id)


def test_upload_returns_metadata_serves_the_original_and_blocks_executables(
    tmp_path: Path,
) -> None:
    text = b"hello from text file\nsecond line"
    executable = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00"
    store = _RecordingAttachmentStore(tmp_path / "data", max_size_bytes=20_971_520)

    with _client(tmp_path, store) as client:
        photo = client.post("/api/upload", files={"file": ("photo.jpg", _JPEG, "image/jpeg")})
        note = client.post("/api/upload", files={"file": ("note.txt", text, "text/plain")})
        blocked = client.post(
            "/api/upload", files={"file": ("payload.exe", executable, "application/octet-stream")}
        )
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
    assert blocked.status_code == 415
    assert store.reads_on_event_loop == [False, False]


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
    store = AttachmentStore(tmp_path / "data", max_size_bytes=1024)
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
        slow = asyncio.create_task(client.post("/api/upload", files={"file": ("a.txt", b"held")}))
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
        assert result.status_code == 200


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
