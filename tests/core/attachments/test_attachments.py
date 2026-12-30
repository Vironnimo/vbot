"""Tests for blob-backed attachment storage."""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from core.attachments import attachments as attachments_module
from core.attachments.attachments import (
    _MAX_OOXML_CONTENT_TYPES_BYTES,
    AttachmentError,
    AttachmentNotFoundError,
    AttachmentStore,
    AttachmentTooLargeError,
    AttachmentTypeNotAllowedError,
    sniff_media_type,
    validate_attachment_metadata_file,
)
from core.storage.layout import DataDirectoryLayout

_EMPTY_ID3_TAG = b"ID3\x04\x00\x00\x00\x00\x00\x00"
_OOXML_PREFIX = "application/vnd.openxmlformats-officedocument."
_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_OOXML_FORMATS = (
    ("docx", "wordprocessingml.document", "word/document.xml"),
    ("xlsx", "spreadsheetml.sheet", "xl/workbook.xml"),
    ("pptx", "presentationml.presentation", "ppt/presentation.xml"),
)


def _build_ooxml_payload(
    content_types_xml: bytes,
    *,
    compression: int = zipfile.ZIP_DEFLATED,
    parts: tuple[str, ...] = ("word/document.xml",),
) -> bytes:
    """Build a minimal ZIP with a manifest and its declared main document parts."""
    buffer = io.BytesIO()
    # A fixed timestamp keeps the bytes, and the test ids derived from them, identical
    # across collections; xdist workers collect independently and must agree.
    entry = zipfile.ZipInfo("[Content_Types].xml", date_time=(2020, 1, 1, 0, 0, 0))
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(entry, content_types_xml, compress_type=compression)
        for part in parts:
            archive.writestr(zipfile.ZipInfo(part, date_time=(2020, 1, 1, 0, 0, 0)), b"<document/>")
    return buffer.getvalue()


_DOCX_CONTENT_TYPES = (
    b'<?xml version="1.0"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Override PartName="/word/document.xml" '
    b'ContentType="application/vnd.openxmlformats-officedocument.'
    b'wordprocessingml.document.main+xml"/></Types>'
)


@pytest.mark.parametrize(
    ("filename", "data", "expected_media_type"),
    [
        ("photo.jpg", b"\xff\xd8\xff\x00\x10", "image/jpeg"),
        ("diagram.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00", "image/png"),
        ("song.mp3", _EMPTY_ID3_TAG, "audio/mpeg"),
        ("clip.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav"),
        ("movie.mp4", b"\x00\x00\x00\x18ftypisommp4-data", "video/mp4"),
        ("report.pdf", b"%PDF-1.7\n1 0 obj\n", "application/pdf"),
        ("notes.txt", "héllo wörld\n".encode(), "text/plain"),
        ("payload.bin", b"\x00\x01\x02\xff\xfe", "application/octet-stream"),
        # Text that merely starts with a media magic word stays text.
        ("notes.md", b"ID3 tags are read by the player.\n", "text/plain"),
        ("notes.md", b"ID3v2 notes\n", "text/plain"),
        ("file.bin", b"ID3\x04\x00", "application/octet-stream"),
        ("file.bin", b"ID3\x04\x00\xff\x00\x00\x00\x00", "application/octet-stream"),
        ("file.bin", b"\xff\xfa\x90\x02", "application/octet-stream"),
        ("file.bin", b"\xff\xfa\xfc\x00", "application/octet-stream"),
        ("notes.md", b"OggS container notes\n", "text/plain"),
        ("notes.md", b"fLaC is the FLAC magic.\n", "text/plain"),
        ("notes.md", b"GIF8 is how a GIF starts.\n", "text/plain"),
        ("notes.md", b"GIF89a version notes\n", "text/plain"),
        ("notes.md", b"the ftype command in Windows\n", "text/plain"),
        ("notes.md", b"RIFF vs WAVE and AAC\n", "text/plain"),
        ("notes.md", b"%PDF is a signature.\n", "text/plain"),
        # The same magic words with plausible headers keep their media type.
        ("file.bin", b"\0\0\0\1ftyp" + (24).to_bytes(8, "big") + b"avif" + bytes(4), "image/avif"),
        ("file.bin", b"ID3\x03\x00\x00\x00\x00\x02\x01rest", "audio/mpeg"),
        ("file.bin", b"OggS\x00\x02" + b"\x00" * 21, "audio/ogg"),
        ("file.bin", b"fLaC\x80\x00\x00\x22" + b"\x00" * 34, "audio/flac"),
        ("file.bin", b"GIF87a\x10\x00\x10\x00\x00\x00\x00\x3b", "image/gif"),
        # Global colour tables (flag 0x80) of 2 and 256 entries precede the first block.
        ("file.bin", b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"\x00" * 6 + b"\x2c", "image/gif"),
        ("file.bin", b"GIF89a\x01\x00\x01\x00\x87\x00\x00" + b"\xff" * 768 + b"\x21", "image/gif"),
        # An oversized manifest is refused even when it carries the docx marker.
        ("report.docx", _build_ooxml_payload(_DOCX_CONTENT_TYPES), _DOCX_MEDIA_TYPE),
        (
            "report.bin",
            _build_ooxml_payload(_DOCX_CONTENT_TYPES.decode().encode("utf-16")),
            _DOCX_MEDIA_TYPE,
        ),
        (
            "bomb.docx",
            _build_ooxml_payload(
                b"wordprocessingml.document" + b" " * (_MAX_OOXML_CONTENT_TYPES_BYTES + 1)
            ),
            "application/octet-stream",
        ),
    ],
)
def test_sniff_media_type_classifies_by_content(
    filename: str,
    data: bytes,
    expected_media_type: str,
) -> None:
    assert sniff_media_type(data, filename) == expected_media_type


@pytest.mark.parametrize(
    ("tail", "media_type"),
    [
        ("🧪".encode(), "text/plain"),
        (b"\xf0\x9f\xa7", "application/octet-stream"),
        (b"\xf0\x9f\xa7x", "application/octet-stream"),
    ],
    ids=["split-character", "incomplete-character", "bad-continuation"],
)
def test_text_sniffing_validates_utf8_across_chunks(tail: bytes, media_type: str) -> None:
    assert sniff_media_type(b"x" * (64 * 1024 - 1) + tail, "notes.txt") == media_type


@pytest.mark.parametrize(
    "damage",
    [
        "encrypted",
        "unsupported_compression",
        "invalid_deflate",
        "invalid_entry_name",
        "bzip2",
        "lzma",
        "zstandard",
        "oversized",
        "malformed_xml",
        "unknown_encoding",
        "doctype",
        "missing_part",
        "embedded_only",
        "ambiguous_main",
    ],
)
def test_unreadable_ooxml_stays_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    compression = {
        "unsupported_compression": 99,
        "bzip2": zipfile.ZIP_BZIP2,
        "lzma": zipfile.ZIP_LZMA,
        "zstandard": zipfile.ZIP_ZSTANDARD,
    }.get(damage, zipfile.ZIP_DEFLATED)
    manifest = _DOCX_CONTENT_TYPES
    parts: tuple[str, ...] = ("word/document.xml",)
    if damage == "malformed_xml":
        manifest = manifest.removesuffix(b"</Types>")
    elif damage == "unknown_encoding":
        manifest = manifest.replace(b'"1.0"?>', b'"1.0" encoding="unknown"?>')
    elif damage == "doctype":
        manifest = manifest.replace(
            b"?><Types", b'?><!DOCTYPE Types [<!ENTITY example "expanded">]><Types'
        )
    elif damage == "missing_part":
        parts = ()
    elif damage == "embedded_only":
        manifest = manifest.replace(
            b'Override PartName="/word/document.xml"', b'Default Extension="docx"'
        ).replace(b".main+xml", b"")
    elif damage == "ambiguous_main":
        manifest = manifest.replace(
            b"</Types>",
            b'<Override PartName="/xl/workbook.xml" ContentType="'
            b'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            b"</Types>",
        )
        parts += ("xl/workbook.xml",)
    payload = bytearray(_build_ooxml_payload(manifest, parts=parts))
    central_header = payload.index(b"PK\x01\x02")
    if damage == "encrypted":
        payload[6] |= 1
        payload[central_header + 8] |= 1
    elif damage == "invalid_entry_name":
        # A ZIP directory entry marked UTF-8 but containing an undecodable byte.
        payload[central_header + 9] |= 0x08
        payload[central_header + 46] = 0xFF
    elif compression != zipfile.ZIP_DEFLATED:
        # These methods must be rejected from their headers, without needing
        # the optional codec module to be present on the host.
        payload[8:10] = compression.to_bytes(2, "little")
        payload[central_header + 10 : central_header + 12] = compression.to_bytes(2, "little")
    elif damage == "invalid_deflate":
        compressed_start = 30 + len(b"[Content_Types].xml")
        payload[compressed_start:central_header] = b"\xff" * (central_header - compressed_start)
    elif damage == "oversized":
        # A tiny fixture with an oversized declaration suffices: sniffing must
        # refuse it without creating any entry reader or decompressor.
        declared_size = (_MAX_OOXML_CONTENT_TYPES_BYTES + 1).to_bytes(4, "little")
        payload[22:26] = declared_size
        payload[central_header + 24 : central_header + 28] = declared_size

    if damage in {"unsupported_compression", "bzip2", "lzma", "zstandard", "oversized"}:

        def refuse_entry_open(*args: object, **kwargs: object) -> None:
            pytest.fail("Unsupported or oversized manifests must be rejected before opening")

        monkeypatch.setattr(zipfile.ZipFile, "open", refuse_entry_open)

    assert sniff_media_type(bytes(payload), "report.docx") == "application/octet-stream"
    record = AttachmentStore(tmp_path).store("report.docx", bytes(payload))
    assert record.media_type == "application/octet-stream"
    assert Path(record.file_path).read_bytes() == payload


@pytest.mark.parametrize(
    ("filename", "data", "expected_media_type", "expected_extension"),
    [
        ("photo.jpg", b"\xff\xd8\xff\x00\x10", "image/jpeg", ".jpg"),
        ("diagram.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00", "image/png", ".png"),
        ("report.pdf", b"%PDF-1.7\n1 0 obj\n", "application/pdf", ".pdf"),
        ("project.zip", b"PK\x05\x06" + bytes(18), "application/octet-stream", ".bin"),
        ("custom.xyz", b"\xfe\xff\x10", "application/octet-stream", ".bin"),
        ("notes.txt", b"line one\nline two\n", "text/plain", ".txt"),
        *[
            (
                f"report.{extension}",
                _build_ooxml_payload(
                    _DOCX_CONTENT_TYPES.replace(b"wordprocessingml.document", subtype.encode())
                    .replace(b"word/document.xml", part.encode())
                    .replace(
                        b"</Types>",
                        (
                            f'<Default Extension="{embedded_extension}" '
                            f'ContentType="{_OOXML_PREFIX}{embedded_subtype}"/></Types>'
                        ).encode()
                        if embedded_extension
                        else b"</Types>",
                    ),
                    compression=compression,
                    parts=(part,),
                ),
                _OOXML_PREFIX + subtype,
                f".{extension}",
            )
            for extension, subtype, part in _OOXML_FORMATS
            for embedded_extension, embedded_subtype, _embedded_part in (
                ("", "", ""),
                *(item for item in _OOXML_FORMATS if item[0] != extension),
            )
            for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ],
    ],
)
def test_store_happy_path_persists_blob_and_sidecar(
    tmp_path: Path,
    filename: str,
    data: bytes,
    expected_media_type: str,
    expected_extension: str,
) -> None:
    # Arrange
    store = AttachmentStore(tmp_path)

    # Act
    record = store.store(filename, data)

    # Assert
    assert record.id
    assert record.filename == filename
    assert record.media_type == expected_media_type
    assert record.size_bytes == len(data)
    assert record.stored_at.endswith("+00:00")
    assert datetime.fromisoformat(record.stored_at).utcoffset() == timedelta(0)

    blob_path = Path(record.file_path)
    assert blob_path.exists()
    assert blob_path.name == f"{record.id}{expected_extension}"
    assert blob_path.read_bytes() == data

    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    assert sidecar_path.exists()

    sidecar_payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar_payload["id"] == record.id
    assert sidecar_payload["filename"] == filename
    assert sidecar_payload["media_type"] == expected_media_type
    assert sidecar_payload["size_bytes"] == len(data)
    assert sidecar_payload["format_version"] == 1
    # The blob path follows from the data directory and is never stored.
    assert "file_path" not in sidecar_payload
    assert "text_content" not in sidecar_payload
    assert validate_attachment_metadata_file(sidecar_path).diagnostics == ()

    loaded = store.get(record.id)
    assert loaded == record


@pytest.mark.asyncio
async def test_store_async_keeps_the_event_loop_responsive_during_the_blob_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AttachmentStore(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    write_blob = attachments_module.write_new_bytes

    def slow_write_blob(path: Path, data: bytes) -> None:
        entered.set()
        release.wait(timeout=5)
        write_blob(path, data)

    monkeypatch.setattr(attachments_module, "write_new_bytes", slow_write_blob)
    storing = asyncio.create_task(store.store_async("photo.jpg", b"\xff\xd8\xff\x00\x10"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        loop = asyncio.get_running_loop()
        ticked_at = loop.time()
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert loop.time() - ticked_at < 1
        assert not storing.done()
    finally:
        release.set()
    record = await storing

    assert store.get(record.id).media_type == "image/jpeg"


def test_failed_sidecar_publication_releases_the_new_blob_and_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject_sidecar(_path: Path, _text: str) -> None:
        raise UnicodeError

    monkeypatch.setattr(attachments_module, "atomic_write_text", reject_sidecar)
    with pytest.raises(UnicodeError):
        AttachmentStore(tmp_path).store("notes.txt", b"notes")

    assert list(DataDirectoryLayout(tmp_path).attachments.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "data", "expected_filename", "blob_suffix"),
    [
        ("camera-upload", b"\xff\xd8\xff\x00\x10", "camera-upload.jpg", ".jpg"),
        ("voice-message", _EMPTY_ID3_TAG, "voice-message.mp3", ".mp3"),
        ("unknown", b"\xff", "unknown.bin", ".bin"),
        ("document", b"%PDF-1.7\n1 0 obj\n", "document.pdf", ".pdf"),
        ("notes", b"line one\nline two\n", "notes.txt", ".txt"),
        ("notes.", b"line one", "notes.txt", ".txt"),
        ("notes.md.  ", b"line one", "notes.md", ".txt"),
        ("report.DOC.  ", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "report.DOC", ".doc"),
        ("...", b"\xff\xd8\xff\x00\x10", "attachment.jpg", ".jpg"),
        ("field-\udcff.txt", b"notes", "field-\ufffd.txt", ".txt"),
        # An existing extension is kept; the blob still uses the canonical one.
        ("original.jpeg", b"\xff\xd8\xff\x00\x10", "original.jpeg", ".jpg"),
    ],
)
def test_store_names_the_attachment_and_its_blob(
    tmp_path: Path,
    filename: str,
    data: bytes,
    expected_filename: str,
    blob_suffix: str,
) -> None:
    store = AttachmentStore(tmp_path)

    record = store.store(filename, data)

    assert record.filename == expected_filename
    assert store.get(record.id).filename == expected_filename
    assert Path(record.file_path).suffix == blob_suffix


@pytest.mark.parametrize(
    ("filename", "data", "expected_media_type"),
    [
        ("voice.ogg", b"OggS\x00\x02opus-data", "audio/ogg"),
        ("song.mp3", _EMPTY_ID3_TAG, "audio/mpeg"),
        ("raw.mp3", b"\xff\xfb\x90\x00", "audio/mpeg"),
        ("raw-crc.mp3", b"\xff\xfa\x90\x00", "audio/mpeg"),
        ("low-rate.mp3", b"\xff\xe3\x38\xc0", "audio/mpeg"),
        ("clip.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav"),
        ("track.flac", b"fLaC\x00\x00\x00\x22flac-data", "audio/flac"),
        ("audio.m4a", b"\x00\x00\x00\x18ftypM4A m4a-data", "audio/mp4"),
        ("movie.mp4", b"\x00\x00\x00\x18ftypisommp4-data", "video/mp4"),
        ("movie.mov", b"\x00\x00\x00\x14ftypqt  mov-data", "video/quicktime"),
        ("clip.webm", b"\x1a\x45\xdf\xa3webm-data", "video/webm"),
        ("old.avi", b"RIFF\x24\x00\x00\x00AVI avi-data", "video/x-msvideo"),
    ],
)
def test_store_accepts_audio_and_video_files(
    tmp_path: Path,
    filename: str,
    data: bytes,
    expected_media_type: str,
) -> None:
    # Arrange
    store = AttachmentStore(tmp_path)

    # Act
    record = store.store(filename, data)

    # Assert
    assert record.media_type == expected_media_type
    assert record.transcription is None


@pytest.mark.parametrize(
    ("transcription", "expected"),
    [("hello world", "hello world"), ("hello \ud800world", "hello \ufffdworld")],
)
def test_set_transcription_persists_and_keeps_unknown_sidecar_fields(
    tmp_path: Path, transcription: str, expected: str
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("voice.ogg", b"OggS\x00\x02opus-data")
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    payload["duration_ms"] = 1200
    sidecar_path.write_text(json.dumps(payload), encoding="utf-8")

    updated = store.set_transcription(record.id, transcription)

    assert updated.transcription == expected
    assert store.get(record.id).transcription == expected
    stored = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert stored == {**payload, "transcription": expected}
    report = validate_attachment_metadata_file(sidecar_path)
    assert [(item.severity, item.path) for item in report.diagnostics] == [
        ("warning", "$.duration_ms")
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"format_version": 2},
        {"format_version": None},
        {"size_bytes": -1},
        {"media_type": "application/x-unknown"},
        {"media_type": []},
        {"media_type": {}},
        None,
    ],
    ids=[
        "newer-version",
        "no-version",
        "negative-size",
        "unstored-type",
        "array-media-type",
        "object-media-type",
        "unreadable",
    ],
)
def test_sidecar_that_fails_to_load_is_unavailable_and_never_rewritten(
    tmp_path: Path, change: dict[str, object] | None, deny_access, monkeypatch
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("voice.ogg", b"OggS\x00\x02opus-data")
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    unreadable = change is None
    payload = {**json.loads(sidecar_path.read_text(encoding="utf-8")), **(change or {})}
    payload = {key: value for key, value in payload.items() if value is not None}
    original = json.dumps(payload)
    sidecar_path.write_text(original, encoding="utf-8")
    if unreadable:
        deny_access(sidecar_path)

    with pytest.raises(AttachmentError) as failed:
        store.get(record.id)
    assert not isinstance(failed.value, AttachmentNotFoundError)
    assert isinstance(failed.value.__cause__, OSError) == unreadable
    with pytest.raises(AttachmentError):
        store.set_transcription(record.id, "hello world")

    monkeypatch.undo()
    assert sidecar_path.read_text(encoding="utf-8") == original
    report = validate_attachment_metadata_file(sidecar_path)
    assert report.ok == unreadable
    if change and "media_type" in change:
        assert [(item.severity, item.path) for item in report.diagnostics] == [
            ("error", "$.media_type")
        ]


def test_set_transcription_rejects_empty_text(tmp_path: Path) -> None:
    # Arrange
    store = AttachmentStore(tmp_path)
    record = store.store("voice.ogg", b"OggS\x00\x02opus-data")

    # Act / Assert
    with pytest.raises(AttachmentError):
        store.set_transcription(record.id, "   ")


def test_store_rejects_invalid_requests_before_writing_files(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path, max_size_bytes=4)

    with pytest.raises(AttachmentTooLargeError):
        store.store("too-large.txt", b"12345")
    with pytest.raises(AttachmentTooLargeError):
        store.store_output("too-large.bin", b"12345")
    with pytest.raises(AttachmentTooLargeError):
        store.ensure_within_limit(5)
    # At the limit and an unknown (None) size both pass.
    store.ensure_within_limit(4)
    store.ensure_within_limit(None)
    with pytest.raises(AttachmentTypeNotAllowedError):
        store.store("opaque.bin", b"\xff", require_known_type=True)
    assert not DataDirectoryLayout(tmp_path).attachments.exists()


def test_saved_output_preserves_names_and_bytes(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)

    data = b"MZ\x90\x00\x03\x00\x00\x00"
    binary = store.store_output("payload.exe", data)
    assert binary.media_type == "application/octet-stream"
    assert Path(binary.file_path).read_bytes() == data

    empty_zip = b"PK\x05\x06" + bytes(18)
    archive = store.store_output("project files.zip", empty_zip)
    assert archive.media_type == "application/octet-stream"
    assert archive.filename == "project files.zip"
    assert Path(archive.file_path).name == f"{archive.id}.bin"
    assert Path(archive.file_path).read_bytes() == empty_zip
    assert AttachmentStore(tmp_path).get(archive.id) == archive

    text = store.store_output("README", b"original")
    store.store_output("README", b"revised")
    assert store.get(text.id).filename == "README"
    assert Path(text.file_path).read_bytes() == b"original"


@pytest.mark.parametrize("filename", ["../outside", r"C:\report", "bad\r\nname", ".."])
def test_saved_output_requires_a_display_basename(tmp_path: Path, filename: str) -> None:
    with pytest.raises(AttachmentError, match="basename"):
        AttachmentStore(tmp_path).store_output(filename, b"content")
    assert not DataDirectoryLayout(tmp_path).attachments.exists()


@pytest.mark.parametrize(
    "attachment_id",
    ["00000000-0000-4000-8000-000000000000", "../../etc/passwd", "", "not-a-uuid"],
    ids=["missing", "path-traversal", "empty", "not-a-uuid"],
)
def test_get_unknown_or_malformed_id_is_not_found(tmp_path: Path, attachment_id: str) -> None:
    store = AttachmentStore(tmp_path)

    with pytest.raises(AttachmentNotFoundError):
        store.get(attachment_id)


def test_get_uses_canonical_blob_path_when_sidecar_path_is_stale(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"canonical path")
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    payload["file_path"] = str(tmp_path / "outside.txt")
    sidecar_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = store.get(record.id)

    assert loaded.file_path == record.file_path


def _other_id(sidecar: bytes) -> bytes:
    payload = json.loads(sidecar)
    payload["id"] = "00000000-0000-4000-8000-000000000000"
    return json.dumps(payload).encode()


def _not_utf8(_sidecar: bytes) -> bytes:
    return b"\xff\xfe"


@pytest.mark.parametrize("corrupt", [_other_id, _not_utf8], ids=["id-mismatch", "not-utf8"])
def test_get_refuses_a_corrupt_sidecar(tmp_path: Path, corrupt: Callable[[bytes], bytes]) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"notes")
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    sidecar_path.write_bytes(corrupt(sidecar_path.read_bytes()))

    with pytest.raises(AttachmentError):
        store.get(record.id)
    report = validate_attachment_metadata_file(sidecar_path)
    assert not report.ok
    if corrupt is _other_id:
        assert report.diagnostics[0].path == "$.id"


@pytest.mark.parametrize(
    "failure", ["missing", "unreadable", "truncated", "linked-blob", "linked-sidecar"]
)
def test_get_rejects_unavailable_blob_with_existing_sidecar(
    tmp_path: Path, failure: str, deny_access
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"missing blob")
    target = tmp_path / "private"
    if failure == "unreadable":
        deny_access(Path(record.file_path))
    elif failure == "missing":
        Path(record.file_path).unlink()
    elif failure == "truncated":
        Path(record.file_path).write_bytes(b"missing")
    else:
        path = Path(record.file_path)
        if failure == "linked-sidecar":
            path = path.with_suffix(".json")
        path.rename(target)
        try:
            path.symlink_to(target)
        except OSError:
            pytest.skip("symlink creation is unavailable")

    with pytest.raises(AttachmentError) as failed:
        store.get(record.id)
    assert isinstance(failed.value, AttachmentNotFoundError) == (failure == "missing")
    assert isinstance(failed.value.__cause__, OSError) == (failure == "unreadable")
    with pytest.raises(AttachmentError):
        store.set_transcription(record.id, "must not cache into a redirected attachment")
    if failure.startswith("linked-"):
        assert target.is_file()
        if failure == "linked-sidecar":
            assert "transcription" not in json.loads(target.read_text(encoding="utf-8"))


def test_session_attachment_paths_refuse_a_redirected_generation(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("report.txt", b"session report")
    first = record.session_path(tmp_path, "first")
    redirected = first.parent.with_name("second")
    try:
        redirected.symlink_to(first.parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    with pytest.raises(OSError):
        store.get_for_session(record.id, "second")
    assert first.read_bytes() == b"session report"


@pytest.mark.parametrize("redirect", ["attachment-folder", "artifacts-parent", "configured-root"])
def test_attachment_paths_allow_configured_aliases_but_refuse_redirected_managed_children(
    tmp_path: Path, redirect: str
) -> None:
    data = tmp_path / "data"
    store = AttachmentStore(data)
    record = store.store("notes.txt", b"keep me")
    folder = Path(record.file_path).parent
    redirected = folder if redirect == "attachment-folder" else folder.parent
    if redirect == "configured-root":
        redirected = data
    private = tmp_path / "private"
    redirected.rename(private)
    try:
        redirected.symlink_to(private, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    original = {p.relative_to(private): p.read_bytes() for p in private.rglob("*") if p.is_file()}
    try:
        if redirect == "configured-root":
            assert store.get(record.id) == record
            assert store.set_transcription(record.id, "cached").transcription == "cached"
            another = store.store("another.txt", b"new upload")
            store.delete(another.id)
            store.delete(record.id)
            assert list((private / "artifacts" / "attachments").iterdir()) == []
            return
        with pytest.raises(AttachmentError):
            store.get(record.id)
        with pytest.raises(AttachmentError):
            store.set_transcription(record.id, "must not cache")
        with pytest.raises(AttachmentError):
            store.store("new.txt", b"must not write")
        with pytest.raises(AttachmentError):
            store.delete(record.id)
        assert {
            p.relative_to(private): p.read_bytes() for p in private.rglob("*") if p.is_file()
        } == original
    finally:
        redirected.unlink()


def test_get_accepts_uppercase_attachment_id(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"uppercase")

    loaded = store.get(record.id.upper())

    assert loaded == record


def test_delete_removes_blob_and_sidecar_and_missing_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    store = AttachmentStore(tmp_path)
    store.delete("00000000-0000-4000-8000-000000000001")
    assert not DataDirectoryLayout(tmp_path).attachments.exists()
    record = store.store("notes.txt", b"to delete")
    blob_path = Path(record.file_path)
    session_file = record.session_path(tmp_path, "test-generation")
    adjacent_file = session_file.with_suffix(".png")
    adjacent_file.write_bytes(b"keep me")
    adjacent_blob = blob_path.with_suffix(".png")
    adjacent_blob.write_bytes(b"other original")
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"
    assert blob_path.exists()
    assert sidecar_path.exists()

    # Act
    unlink = Path.unlink

    def fail_sidecar(path: Path, missing_ok: bool = False) -> None:
        if path == sidecar_path:
            raise PermissionError("metadata still in use")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_sidecar)
        with pytest.raises(AttachmentError) as error:
            store.delete(record.id)
        assert isinstance(error.value.__cause__, PermissionError)
    assert not blob_path.exists()
    assert sidecar_path.is_file()
    store.delete(record.id)
    store.delete(record.id)

    # Assert
    assert not blob_path.exists()
    assert not sidecar_path.exists()
    assert not session_file.exists()
    assert adjacent_file.read_bytes() == b"keep me"
    assert adjacent_blob.read_bytes() == b"other original"


@pytest.mark.parametrize("changed", ["original", "copy"])
def test_session_attachment_delivery_refreshes_same_size_changes(
    tmp_path: Path, changed: str
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"original")
    blob = Path(record.file_path)

    def deliver() -> Path:
        return Path(store.get_for_session(record.id, "test-generation").file_path)

    copy = deliver()
    assert deliver().read_bytes() == b"original"
    edited = blob if changed == "original" else copy
    status = edited.stat()
    edited.write_bytes(b"modified")
    # In-place restores can preserve the modification time as well as the size.
    os.utime(edited, ns=(status.st_atime_ns, status.st_mtime_ns))

    assert deliver() == copy
    expected = b"modified" if changed == "original" else b"original"
    assert copy.read_bytes() == blob.read_bytes() == expected


@pytest.mark.parametrize("replacement", [b"", b"longer than the original file"])
def test_session_attachment_delivery_rejects_an_incomplete_copy(
    tmp_path: Path, replacement: bytes
) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"original")
    blob = Path(record.file_path)
    blob.write_bytes(replacement)

    with pytest.raises(OSError):
        record.session_path(tmp_path, "test-generation")

    folder = DataDirectoryLayout(tmp_path).session_attachments / "test-generation"
    assert not (folder / blob.name).exists()
    blob.write_bytes(b"original")
    assert record.session_path(tmp_path, "test-generation").read_bytes() == b"original"


def test_delete_rejects_path_traversal_id_without_removing_existing_files(tmp_path: Path) -> None:
    # Arrange
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", b"keep me")
    blob_path = Path(record.file_path)
    sidecar_path = DataDirectoryLayout(tmp_path).attachments / f"{record.id}.json"

    # Act / Assert
    with pytest.raises(AttachmentNotFoundError):
        store.delete("../../etc/passwd")

    assert blob_path.exists()
    assert sidecar_path.exists()


def test_attachment_ids_never_reuse_a_reserved_sidecar_or_an_existing_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.utils import ids

    values = iter((1, 2, 2, 3))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))
    attachments_dir = DataDirectoryLayout(tmp_path).attachments
    attachments_dir.mkdir(parents=True)
    # A blob without sidecar, as an interrupted store can leave it behind.
    orphan = attachments_dir / "att_000000000001.txt"
    orphan.write_bytes(b"orphan")
    store = AttachmentStore(tmp_path)

    first = store.store("first.txt", b"first")
    # The id reserved by the first store is taken for every blob extension.
    second = store.store("second.pdf", b"%PDF-1.7 second")

    assert first.id == "att_000000000002"
    assert second.id == "att_000000000003"
    assert orphan.read_bytes() == b"orphan"
    assert not (attachments_dir / "att_000000000001.json").exists()
    assert Path(store.get(first.id).file_path).read_bytes() == b"first"
    assert Path(store.get(second.id).file_path).read_bytes() == b"%PDF-1.7 second"


@pytest.mark.parametrize(
    "data",
    [
        # Header only: the first block is missing.
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00",
        # No colour table, and the byte after the header is no block marker.
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00\x00",
        # A marker inside the declared colour table does not count.
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x2c",
        # Colour table cut short before the first block.
        b"GIF89a\x01\x00\x01\x00\x87\x00\x00" + b"\xff" * 767,
    ],
)
def test_gif_signature_without_a_first_block_is_not_gif(data: bytes) -> None:
    assert sniff_media_type(data, "file.gif") != "image/gif"


@pytest.mark.parametrize("data", [b"BMW is a car maker\n", b"BM25 ranking notes\n"])
def test_bm_prefixed_text_is_stored_as_text(tmp_path: Path, data: bytes) -> None:
    store = AttachmentStore(tmp_path)
    record = store.store("notes.txt", data)
    assert record.media_type == "text/plain"
    assert Path(record.file_path).suffix == ".txt"
    assert Path(record.file_path).read_bytes() == data
    assert store.get(record.id).media_type == "text/plain"


def test_bmp_sniffing_requires_plausible_headers() -> None:
    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="BMP")
    data = output.getvalue()
    assert sniff_media_type(data, "arbitrary.txt") == "image/bmp"
    assert sniff_media_type(b"BM" + b"\x00" * 20, "x.bmp") != "image/bmp"
    for offset, replacement in [
        (6, b"BAD!"),
        (10, (9999).to_bytes(4, "little")),
        (14, (9999).to_bytes(4, "little")),
    ]:
        malformed = data[:offset] + replacement + data[offset + 4 :]
        assert sniff_media_type(malformed, "x.bmp") != "image/bmp"
    assert sniff_media_type(data[:54], "x.bmp") != "image/bmp"
