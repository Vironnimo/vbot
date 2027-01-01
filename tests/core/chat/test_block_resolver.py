"""ContentBlockResolver: native delivery with path notes on every turn, text and Tool images."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image, ImageColor

import core.attachments.images as image_module
from core.attachments import AttachmentRecord, AttachmentStore, _prepared_images
from core.attachments.images import ImageConverter, ImageResolution, PixelExactImageData
from core.chat._request_media import RequestMedia
from core.chat.block_resolver import AttachmentResolveError, ContentBlockResolver
from core.chat.file_mentions import file_mention_request_text
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.storage.layout import DataDirectoryLayout
from core.tools.read import render_text_file
from tests.core.chat.block_resolver_test_support import (
    CURRENT,
    EARLIER,
    GENERATION,
    IMAGE_WIRE,
    TEXT_IMAGE,
    TEXT_IMAGE_AUDIO,
    TEXT_ONLY,
    attachment_message,
    path_note,
    resolve,
)


def _png_bytes(color: str = "blue") -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (12, 8), color).save(stream, format="PNG")
    return stream.getvalue()


PNG_BYTES = _png_bytes()
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n"
MP4_BYTES = b"\x00\x00\x00\x18ftypisomvideo-payload"
TEXT_IMAGE_PDF = frozenset({"text", "image", "pdf"})
TEXT_VIDEO = frozenset({"text", "video"})
IMAGE_PDF_WIRE = IMAGE_WIRE | frozenset({"application/pdf"})
IMAGE_NOTE = "[Image: photo.png (image/png) — Path: {path}]"
VIDEO_NOTE = "[Video: clip.mp4 (video/mp4) — Path: {path}]"
PDF_NOTE = "[File: report.pdf (application/pdf) — Path: {path}]"


@pytest.mark.parametrize(
    ("filename", "payload", "block_type", "modalities", "wire", "native", "note"),
    [
        ("photo.png", PNG_BYTES, "media", TEXT_IMAGE, IMAGE_WIRE, True, IMAGE_NOTE),
        # A model without vision must not abort the Run: the image degrades to its path.
        (
            "photo.png",
            PNG_BYTES,
            "media",
            TEXT_ONLY,
            IMAGE_WIRE,
            False,
            "[Image: photo.png (image/png) — this model has no vision capability, so the "
            "image itself cannot be shown; only the stored file path is provided — Path: {path}]",
        ),
        ("clip.mp4", MP4_BYTES, "media", TEXT_VIDEO, {"video/mp4"}, True, VIDEO_NOTE),
        ("clip.mp4", MP4_BYTES, "media", TEXT_IMAGE_AUDIO, {"video/mp4"}, False, None),
        ("clip.mp4", MP4_BYTES, "media", TEXT_VIDEO, {"video/webm"}, False, None),
        ("report.pdf", PDF_BYTES, "file", TEXT_IMAGE_PDF, IMAGE_PDF_WIRE, True, PDF_NOTE),
        ("report.pdf", PDF_BYTES, "file", TEXT_IMAGE, IMAGE_PDF_WIRE, False, PDF_NOTE),
        # An unverified OpenAI-compatible wire cannot carry the PDF the model accepts.
        ("report.pdf", PDF_BYTES, "file", TEXT_IMAGE_PDF, IMAGE_WIRE, False, PDF_NOTE),
        (
            "bundle.zip",
            b"PK\x05\x06" + bytes(18),
            "file",
            TEXT_IMAGE_PDF,
            IMAGE_PDF_WIRE,
            False,
            "[File: bundle.zip (application/octet-stream) — Path: {path}]",
        ),
    ],
    ids=[
        "image",
        "image-without-vision",
        "video",
        "video-without-video-modality",
        "video-without-wire-format",
        "pdf",
        "pdf-without-pdf-modality",
        "pdf-on-a-wire-without-pdf",
        "binary-path-only",
    ],
)
def test_attachment_goes_native_on_model_and_wire_support(
    tmp_path: Path,
    filename: str,
    payload: bytes,
    block_type: str,
    modalities: frozenset[str],
    wire: frozenset[str],
    native: bool,
    note: str | None,
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store(filename, payload)
    messages = [attachment_message(record, block_type=block_type)]
    persisted = deepcopy(messages)

    resolved = resolve(
        ContentBlockResolver(store),
        messages,
        input_modalities=modalities,
        wire_media_types=frozenset(wire),
    )

    encoded = base64.b64encode(payload).decode("ascii")
    native_block = (
        {"type": "media", "base64": encoded, "media_type": record.media_type}
        if block_type == "media"
        else {
            "type": "document",
            "base64": encoded,
            "media_type": record.media_type,
            "filename": filename,
        }
    )
    # A native block always rides with its path note, so the Agent keeps a file handle.
    [local] = resolved
    *media, file_note = local["content"]
    assert media == ([native_block] if native else [])
    if note is not None:
        assert file_note == path_note(record, note)
    else:
        assert file_note["type"] == "text" and filename in file_note["text"]
        assert path_note(record, "{path}")["text"] in file_note["text"]
        assert file_note != path_note(record, VIDEO_NOTE)
    [remote] = asyncio.run(
        ContentBlockResolver(store).resolve_messages(
            messages,
            generation_id=GENERATION,
            input_modalities=modalities,
            wire_media_types=frozenset(wire),
            server_files=False,
        )
    )
    remote_blocks = remote["content"]
    assert remote_blocks[:-1] == media
    assert filename in remote_blocks[-1]["text"] and "Path:" not in remote_blocks[-1]["text"]
    assert "stored file path" not in remote_blocks[-1]["text"]
    assert messages == persisted


def test_native_attachment_cache_reuses_bytes_and_checks_the_current_blob(
    tmp_path: Path, deny_access, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("report.pdf", PDF_BYTES)
    blob = Path(record.file_path)
    resolver = ContentBlockResolver(store)
    messages = [attachment_message(record, block_type="file")]

    def replay() -> list[dict]:
        blocks = resolve(
            resolver,
            messages,
            input_modalities=TEXT_IMAGE_PDF,
            wire_media_types=IMAGE_PDF_WIRE,
        )[0]["content"]
        assert isinstance(blocks, list)
        return blocks

    initial = replay()
    warm = replay()
    assert warm == initial
    assert warm[0]["base64"] is initial[0]["base64"]
    assert warm[0] is not initial[0]

    changed = PDF_BYTES.replace(b"1.7", b"1.6")
    blob.write_bytes(changed)
    updated = replay()
    assert base64.b64decode(updated[0]["base64"]) == changed
    assert updated[1] == initial[1]

    read_bytes = Path.read_bytes

    def deny_blob_read(path: Path) -> bytes:
        if path == blob:
            with path.open("rb"):
                raise PermissionError("test-owned read violation after a successful open")
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_blob_read)
        with pytest.raises(AttachmentResolveError):
            replay()

    deny_access(blob)
    with pytest.raises(AttachmentResolveError):
        replay()


@pytest.mark.asyncio
async def test_image_replay_after_restart_uses_only_verified_copies_for_the_current_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bitmap(color: str) -> bytes:
        stream = io.BytesIO()
        Image.new("RGB", (12, 8), color).save(stream, format="BMP")
        return stream.getvalue()

    original = bitmap("blue")
    store = AttachmentStore(tmp_path)
    record = store.store("photo.bmp", original)
    cache = DataDirectoryLayout(tmp_path).prepared_images
    preparations = 0
    prepare = ImageConverter.prepare

    def counted(self: ImageConverter, *args: Any, **kwargs: Any) -> Any:
        nonlocal preparations
        preparations += 1
        return prepare(self, *args, **kwargs)

    monkeypatch.setattr(ImageConverter, "prepare", counted)

    async def restart(generation: str = GENERATION, *, source=record, **options: Any) -> list[dict]:
        [resolved] = await ContentBlockResolver(AttachmentStore(tmp_path)).resolve_messages(
            [attachment_message(source)],
            generation_id=generation,
            input_modalities=TEXT_IMAGE,
            wire_media_types=frozenset({"image/png"}),
            **options,
        )
        blocks = resolved["content"]
        assert isinstance(blocks, list)
        return blocks

    first = await restart()
    assert first[0]["media_type"] == "image/png"
    assert first[0]["base64"].original_digest == hashlib.sha256(original).digest()
    assert await restart() == first
    other = await restart("second-generation")
    assert other[0] == first[0] and "second-generation" in other[1]["text"]
    duplicate = store.store("copy.bmp", original)
    assert duplicate.id != record.id
    assert (await restart(source=duplicate))[0] == first[0]
    assert preparations == 1

    [copy] = cache.iterdir()
    damaged = bytearray(copy.read_bytes())
    damaged[-1] ^= 1
    copy.write_bytes(damaged)
    assert await restart() == first
    assert preparations == 2
    limited = await restart(image_resolution=ImageResolution(6, 1, 36))
    with Image.open(io.BytesIO(base64.b64decode(limited[0]["base64"]))) as image:
        assert image.size == (6, 4)
    assert await restart() == first
    assert preparations == 3

    monkeypatch.setattr(_prepared_images, "_REVISION", _prepared_images._REVISION + 1)
    assert await restart() == first
    assert preparations == 4
    changed = bitmap("red")
    assert len(changed) == len(original)
    Path(record.file_path).write_bytes(changed)
    updated = await restart()
    assert updated[0]["base64"].original_digest == hashlib.sha256(changed).digest()
    assert updated[0] != first[0] and preparations == 5

    def delete_during_conversion(self: ImageConverter, *args: Any, **kwargs: Any) -> Any:
        result = prepare(self, *args, **kwargs)
        store.delete(record.id)
        return result

    monkeypatch.setattr(ImageConverter, "prepare", delete_during_conversion)
    await restart(image_resolution=ImageResolution(3, 1, 6))
    assert not list(cache.iterdir())
    assert [part["type"] for part in await restart()] == ["text"]


@pytest.mark.asyncio
async def test_identical_screenshots_keep_current_capture_metadata_on_every_cache_hit(
    tmp_path: Path,
) -> None:
    store = AttachmentStore(tmp_path)
    resolver = ContentBlockResolver(store)
    capture = {
        "filename": "screen.png",
        "path": str(tmp_path / "screen.png"),
        "media_type": "image/png",
        "base64": base64.b64encode(PNG_BYTES).decode(),
        "preserve_pixels": True,
        "screenshot_target": "window",
        "screenshot_id": "first",
    }
    [reference] = await resolver.store_tool_media([capture])
    assert reference["screenshot_target"] == "window" and reference["screenshot_id"] == "first"
    messages = [
        {"role": "user", "content": [{"type": "media", **reference, "screenshot_id": number}]}
        for number in ("first", "second")
    ]
    for current in (resolver, ContentBlockResolver(AttachmentStore(tmp_path))):
        rendered = await current.resolve_messages(
            messages,
            generation_id=GENERATION,
            input_modalities=TEXT_IMAGE,
            wire_media_types=IMAGE_WIRE,
        )
        for message, number in zip(rendered, ("first", "second"), strict=True):
            data = message["content"][0]["base64"]
            assert isinstance(data, PixelExactImageData)
            assert data.original_digest == hashlib.sha256(PNG_BYTES).digest()
            assert (data.screenshot_target, data.screenshot_id) == ("window", number)
    media, _ = await resolver.resolve_tool_media(capture, TEXT_IMAGE, IMAGE_WIRE, ImageConverter())
    assert (media["base64"].screenshot_target, media["base64"].screenshot_id) == ("window", "first")


@pytest.mark.parametrize("bound", ["count", "bytes"])
def test_prepared_images_evict_only_owned_entries_and_ignore_unavailable_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("picture.png", PNG_BYTES)
    cache = DataDirectoryLayout(tmp_path).prepared_images

    def replay(wire: frozenset[str]) -> str:
        [message] = resolve(
            ContentBlockResolver(AttachmentStore(tmp_path)),
            [attachment_message(record)],
            input_modalities=TEXT_IMAGE,
            wire_media_types=wire,
        )
        payload = message["content"][0]["base64"]
        assert isinstance(payload, str)
        return payload

    original = replay(IMAGE_WIRE)
    [entry] = cache.iterdir()
    assert entry.stat().st_size < len(PNG_BYTES)
    if bound == "count":
        monkeypatch.setattr(_prepared_images, "_MAX_ENTRIES", 1)
    else:
        monkeypatch.setattr(_prepared_images, "_MAX_BYTES", entry.stat().st_size)
    foreign = cache / "unrelated"
    foreign.write_bytes(b"untouched")
    interrupted = cache / f".{entry.name}.{'0' * 32}.tmp"
    interrupted.write_bytes(b"partial")
    assert replay(frozenset({"image/png"})) == original
    assert not entry.exists() and not interrupted.exists()
    [replacement] = cache.glob("*.vbi")
    replacement.unlink()
    replacement.hardlink_to(foreign)
    assert replay(frozenset({"image/png"})) == original
    store.delete(record.id)
    assert replacement.samefile(foreign) and foreign.read_bytes() == b"untouched"


def test_image_reference_numbers_the_image_label(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("photo.png", PNG_BYTES)
    message = attachment_message(record, image_reference=2)

    resolved = resolve(ContentBlockResolver(store), [message], input_modalities=TEXT_IMAGE)

    assert resolved[0]["content"][-1] == path_note(
        record, "[Image 2: photo.png (image/png) — Path: {path}]"
    )


@pytest.mark.parametrize(
    ("filename", "payload", "block_type", "modalities", "note"),
    [
        (
            "gone.png",
            PNG_BYTES,
            "media",
            TEXT_IMAGE,
            "[Image: gone.png (image/png) — file no longer available]",
        ),
        (
            "gone.mp4",
            MP4_BYTES,
            "media",
            TEXT_VIDEO,
            "[Video: gone.mp4 (video/mp4) — file no longer available]",
        ),
        (
            "gone.pdf",
            PDF_BYTES,
            "file",
            TEXT_IMAGE_PDF,
            "[File: gone.pdf (application/pdf) — file no longer available]",
        ),
        (
            "gone.txt",
            b"critical user context",
            "file",
            TEXT_ONLY,
            "[File: gone.txt (text/plain) — file no longer available]",
        ),
    ],
    ids=["image", "video", "pdf", "text"],
)
@pytest.mark.parametrize("failure", ["missing", "blob-stat", "blob-read", "metadata"])
def test_attachment_missing_degrades_but_io_failure_aborts(
    tmp_path: Path,
    filename: str,
    payload: bytes,
    block_type: str,
    modalities: frozenset[str],
    note: str,
    failure: str,
    deny_access,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Turns stay in every later request, so a removed blob must not fail the Run.
    store = AttachmentStore(tmp_path)
    record = store.store(filename, payload)
    if failure == "missing":
        store.delete(record.id)
    elif failure == "blob-stat":
        deny_access(Path(record.file_path))
    elif failure == "metadata":
        deny_access(Path(record.file_path).with_suffix(".json"))
    else:
        read_bytes = Path.read_bytes

        def failing_read(path: Path) -> bytes:
            if path == Path(record.file_path):
                raise OSError("temporary blob read failure")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", failing_read)

    if failure != "missing":
        with pytest.raises(AttachmentResolveError):
            resolve(
                ContentBlockResolver(store),
                [attachment_message(record, block_type=block_type)],
                input_modalities=modalities,
                wire_media_types=IMAGE_PDF_WIRE | {"video/mp4"},
            )
        return

    resolved = resolve(
        ContentBlockResolver(store),
        [attachment_message(record, block_type=block_type)],
        input_modalities=modalities,
        wire_media_types=IMAGE_PDF_WIRE | {"video/mp4"},
    )

    assert resolved[0]["content"] == [{"type": "text", "text": note}]


def test_text_blocks_keep_their_order_and_string_content_passes_through(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("photo.png", PNG_BYTES)
    image = attachment_message(record)["content"][0]
    mention = {
        "type": "file_mention",
        "path": "src/app.py",
        "status": "inlined",
        "text": "value = 1\n",
        "size_bytes": 10,
    }
    messages: list[dict] = [
        {"id": "system", "role": "system", "content": "System prompt"},
        {"id": "plain", "role": "user", "content": "Simple text"},
        {"id": EARLIER, "role": "user", "content": [{"type": "text", "text": "hello"}, mention]},
        {"id": CURRENT, "role": "user", "content": [{"type": "text", "text": "Look:"}, image]},
    ]

    resolved = resolve(ContentBlockResolver(store), messages, input_modalities=TEXT_IMAGE)

    assert resolved[:2] == messages[:2]
    # A mention is a durable snapshot: it renders identically on every turn.
    mention_text = {"type": "text", "text": file_mention_request_text(mention)}
    assert resolved[2]["content"] == [{"type": "text", "text": "hello"}, mention_text]
    assert resolve(
        ContentBlockResolver(store),
        [{"id": CURRENT, "role": "user", "content": [mention]}],
        input_modalities=TEXT_ONLY,
    )[0]["content"] == [mention_text]
    assert resolved[3]["content"] == [
        {"type": "text", "text": "Look:"},
        {
            "type": "media",
            "base64": base64.b64encode(PNG_BYTES).decode("ascii"),
            "media_type": "image/png",
        },
        path_note(record, IMAGE_NOTE),
    ]


def test_text_attachment_renders_like_the_read_tool_and_drops_a_persisted_full_copy(
    tmp_path: Path,
) -> None:
    # Older Sessions stored the complete text right after the file block; every request
    # replaces it with the read Tool's bounded rendering. Other following text stays.
    store = AttachmentStore(tmp_path)
    source = b"".join(f"line {index}\n".encode() for index in range(1, 2_500))
    record = store.store("notes.txt", source)
    message = attachment_message(record, block_type="file")
    message["content"] += [
        {"type": "text", "text": source.decode("utf-8")},
        {"type": "text", "text": "Please review."},
    ]

    resolved = resolve(
        ContentBlockResolver(store),
        [message],
        input_modalities=frozenset({"text", "image", "file"}),
        wire_media_types=frozenset({"text/plain"}),
    )

    assert resolved[0]["content"] == [
        path_note(record, "[File: notes.txt (text/plain) — Path: {path}]"),
        {"type": "text", "text": render_text_file(source)},
        {"type": "text", "text": "Please review."},
    ]


@pytest.mark.asyncio
async def test_attachment_reads_run_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Earlier turns and the current turn read attachment metadata and blobs on
    # worker threads; the loop keeps running while a read is blocked.
    store = AttachmentStore(tmp_path)
    notes_text = b"line one\n"
    notes = store.store("notes.txt", notes_text)
    report = store.store("report.pdf", b"%PDF-1.4 test-owned")
    resolver = ContentBlockResolver(store)
    get_record = store.get
    entered = threading.Event()
    release = threading.Event()
    threads: list[int] = []

    def blocked_get(attachment_id: str, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        entered.set()
        release.wait(timeout=5)
        return get_record(attachment_id, **kwargs)

    monkeypatch.setattr(store, "get", blocked_get)
    messages = [
        attachment_message(notes, block_type="file", message_id=EARLIER),
        attachment_message(report, block_type="file"),
    ]
    resolving = asyncio.create_task(
        resolver.resolve_messages(
            messages,
            generation_id=GENERATION,
            input_modalities=frozenset({"text", "pdf"}),
            wire_media_types=frozenset({"application/pdf"}),
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        loop = asyncio.get_running_loop()
        ticked_at = loop.time()
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert loop.time() - ticked_at < 1
        assert not resolving.done()
    finally:
        release.set()
    resolved = await asyncio.wait_for(resolving, timeout=5)

    assert threads and threading.get_ident() not in threads
    assert resolved[0]["content"][1] == {"type": "text", "text": render_text_file(notes_text)}
    assert resolved[1]["content"][0]["type"] == "document"


@pytest.mark.asyncio
async def test_a_slow_image_delays_only_requests_for_the_same_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path)
    picture = store.store("picture.png", PNG_BYTES)
    copy = store.store("copy.png", PNG_BYTES)
    other = store.store("other.png", _png_bytes("red"))
    report = store.store("report.pdf", PDF_BYTES)
    resolver = ContentBlockResolver(store)
    encoding = threading.Event()
    copy_delivered = threading.Event()
    release = threading.Event()
    repack = image_module.recompress_png
    deliver = store.get_for_session
    repacked: list[bytes] = []

    def held_repack(data: bytes, **kwargs: Any) -> bytes:
        repacked.append(data)
        if data == PNG_BYTES:
            encoding.set()
            assert release.wait(5)
        return repack(data, **kwargs)

    def observed_delivery(attachment_id: str, generation_id: str) -> Any:
        record = deliver(attachment_id, generation_id)
        if attachment_id == copy.id:
            copy_delivered.set()
        return record

    monkeypatch.setattr(image_module, "recompress_png", held_repack)
    monkeypatch.setattr(store, "get_for_session", observed_delivery)

    async def native(record: AttachmentRecord, block_type: str = "media") -> bytes:
        [resolved] = await resolver.resolve_messages(
            [attachment_message(record, block_type=block_type)],
            generation_id=f"generation-{record.id}",
            input_modalities=TEXT_IMAGE_PDF,
            wire_media_types=IMAGE_PDF_WIRE,
        )
        return base64.b64decode(resolved["content"][0]["base64"])

    async with asyncio.TaskGroup() as group:
        slow = group.create_task(native(picture))
        try:
            assert await asyncio.to_thread(encoding.wait, 5)
            async with asyncio.timeout(5):
                with Image.open(io.BytesIO(await native(other))) as image:
                    assert image.getpixel((0, 0)) == (255, 0, 0)
                assert await native(report, "file") == PDF_BYTES
            same = group.create_task(native(copy))
            assert await asyncio.to_thread(copy_delivered.wait, 5)
            assert not slow.done() and not same.done()
        finally:
            release.set()
    assert slow.result() == same.result()
    assert repacked.count(PNG_BYTES) == 1


@pytest.mark.asyncio
async def test_tool_results_of_one_batch_prepare_their_images_together(
    tmp_path: Path, deny_access, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path)
    records = [store.store(f"{color}.png", _png_bytes(color)) for color in ("red", "blue")]
    media = RequestMedia(ContentBlockResolver(store), cast(Any, None))
    repack = image_module.recompress_png
    # Preparing one image after the other would leave the first one waiting.
    both = threading.Barrier(2, timeout=5)

    def paired_repack(data: bytes, **kwargs: Any) -> bytes:
        both.wait()
        return repack(data, **kwargs)

    monkeypatch.setattr(image_module, "recompress_png", paired_repack)

    async def attach() -> list[dict[str, Any]]:
        results = [{"id": record.filename, "role": "tool"} for record in records]
        await media.attach_tool_result_content(
            results,
            [
                {
                    "tool_message_id": record.filename,
                    "attachment_id": record.id,
                    "filename": record.filename,
                    "media_type": record.media_type,
                }
                for record in records
            ],
            TEXT_IMAGE,
            IMAGE_WIRE,
            delivery_id=GENERATION,
        )
        return results

    for result in await attach():
        image, note = result[TOOL_RESULT_CONTENT_BLOCKS_FIELD]
        assert result["id"] in note["text"]
        with Image.open(io.BytesIO(base64.b64decode(image["base64"]))) as pixels:
            assert pixels.getpixel((0, 0)) == ImageColor.getrgb(Path(result["id"]).stem)

    deny_access(Path(records[1].file_path))
    with pytest.raises(AttachmentResolveError):
        await attach()


def _bmp_tool_image(path: str, encoded: str) -> dict[str, str]:
    return {"path": path, "filename": Path(path).name, "media_type": "image/bmp", "base64": encoded}


@pytest.mark.asyncio
async def test_local_tool_image_converts_loaded_pixels_without_its_source_file() -> None:
    source = io.BytesIO()
    Image.new("RGB", (12, 8), "blue").save(source, format="BMP")
    image = _bmp_tool_image("removed-original.bmp", base64.b64encode(source.getvalue()).decode())

    parts = await ContentBlockResolver.resolve_tool_media(
        image, TEXT_IMAGE, frozenset({"image/jpeg"}), ImageConverter()
    )

    assert parts[0]["media_type"] == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(parts[0]["base64"]))) as delivered:
        assert delivered.size == (12, 8)
    assert "converted copy" in parts[1]["text"]
    assert "removed-original.bmp" in parts[1]["text"]
    assert image["media_type"] == "image/bmp"


@pytest.mark.asyncio
async def test_local_tool_image_uses_repacked_png_without_a_conversion_note() -> None:
    source = io.BytesIO()
    Image.new("RGB", (96, 48), "blue").save(source, format="PNG", compress_level=0)
    raw = source.getvalue()
    image = {
        "path": "removed-original.png",
        "filename": "removed-original.png",
        "media_type": "image/png",
        "base64": base64.b64encode(raw).decode("ascii"),
    }

    media, note = await ContentBlockResolver.resolve_tool_media(
        image, TEXT_IMAGE, frozenset({"image/png"}), ImageConverter()
    )

    delivered = base64.b64decode(media["base64"], validate=True)
    assert media["media_type"] == "image/png" and len(delivered) < len(raw)
    assert "converted copy" not in note["text"]
    with Image.open(io.BytesIO(delivered)) as actual, Image.open(source) as expected:
        assert actual.tobytes() == expected.tobytes()


@pytest.mark.asyncio
async def test_local_tool_image_conversion_failure_retains_the_original_path() -> None:
    parts = await ContentBlockResolver.resolve_tool_media(
        _bmp_tool_image("broken.bmp", base64.b64encode(b"broken pixels").decode()),
        TEXT_IMAGE,
        frozenset({"image/png"}),
        ImageConverter(),
    )

    assert len(parts) == 1
    assert parts[0]["type"] == "text"
    assert "damaged or unreadable" in parts[0]["text"]
    assert "broken.bmp" in parts[0]["text"]
