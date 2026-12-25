"""Speech diagnostics preserve exact uploads under live Debug and retention policy."""

import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from core.debug import SpeechDebugDisabledError, SpeechDebugStore
from core.debug import speech as speech_module
from core.storage.layout import DataDirectoryLayout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (None, None),
        (RuntimeError("inference sentinel"), "inference sentinel"),
        (httpx.LocalProtocolError("header sentinel"), "[REDACTED]"),
    ],
)
async def test_original_upload_and_outcome_survive_reopening(
    tmp_path: Path, error: Exception | None, message: str | None
) -> None:
    settings = {"enabled": True, "speech_recording_limit": 10}
    store = SpeechDebugStore(tmp_path, lambda: settings)
    audio = b"exact original upload\x00\xff"
    capture = store.begin(audio, "audio/webm;codecs=opus")
    assert capture is not None
    capture.finish("Licht an." if error is None else None, error)
    reopened = SpeechDebugStore(tmp_path, lambda: settings)
    records = (await reopened.list_async()).recordings
    assert len(records) == 1
    record = records[0]
    assert record["text"] == ("Licht an." if error is None else None)
    assert record["error"] == (
        None if error is None else {"type": type(error).__name__, "message": message}
    )
    assert await reopened.audio_async(record["recording_id"]) == (audio, "audio/webm")
    if os.name == "posix":
        directory = DataDirectoryLayout(tmp_path).debug / "speech"
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in directory.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_finished", [False, True])
async def test_speech_metadata_write_error_keeps_a_published_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement_finished: bool
) -> None:
    settings = {"enabled": True}
    store = SpeechDebugStore(tmp_path, lambda: settings)
    write_metadata = speech_module.atomic_write_text

    def interrupted_publish(path: Path, text: str, *, mode: int) -> None:
        if replacement_finished:
            write_metadata(path, text, mode=mode)
        raise OSError("controlled metadata write failure")

    monkeypatch.setattr(speech_module, "atomic_write_text", interrupted_publish)
    capture = store.begin(b"probe audio", "audio/wav")
    assert capture is not None
    capture.finish("test transcript", None)
    records = (await store.list_async()).recordings
    if replacement_finished:
        (record,) = records
        assert await store.audio_async(record["recording_id"]) == (b"probe audio", "audio/wav")
    else:
        assert records == []
        assert list((DataDirectoryLayout(tmp_path).debug / "speech").iterdir()) == []


@pytest.mark.asyncio
async def test_debug_must_be_enabled_at_admission_and_publication_and_clear_works_while_off(
    tmp_path: Path,
) -> None:
    settings: dict[str, Any] = {"enabled": False}
    store = SpeechDebugStore(tmp_path, lambda: settings)
    assert store.begin(b"not recorded", "audio/wav") is None
    settings["enabled"] = True
    capture = store.begin(b"in flight", "audio/wav")
    assert capture is not None
    settings["enabled"] = False
    capture.finish("too late", None)
    await store.prune_async()  # drain the earlier publication while capture is off
    with pytest.raises(SpeechDebugDisabledError):
        await store.list_async()
    settings["enabled"] = True
    assert (await store.list_async()).recordings == []
    capture = store.begin(b"retained", "audio/wav")
    assert capture is not None
    capture.finish("retained text", None)
    record = (await store.list_async()).recordings[0]
    directory = DataDirectoryLayout(tmp_path).debug / "speech"
    partial = directory / f".{record['recording_id']}.json.{uuid4().hex}.tmp"
    partial.write_text("partial transcript")
    unrelated = directory / f".other.json.{uuid4().hex}.tmp"
    unrelated.write_text("unrelated")
    settings["enabled"] = False
    with pytest.raises(SpeechDebugDisabledError):
        await store.audio_async(record["recording_id"])
    await store.clear_async()
    assert not partial.exists()
    assert unrelated.read_text() == "unrelated"
    settings["enabled"] = True
    assert (await store.list_async()).recordings == []


@pytest.mark.asyncio
async def test_retention_removes_oldest_audio_and_results_and_applies_a_smaller_limit(
    tmp_path: Path,
) -> None:
    settings = {"enabled": True, "speech_recording_limit": 2}
    times = iter(["2026-10-30T01:00:00+01:00", "2026-10-30T00:00:01Z", "2026-10-30T00:00:02Z"])
    store = SpeechDebugStore(
        tmp_path, lambda: settings, clock=lambda: datetime.fromisoformat(next(times))
    )
    for index in range(3):
        capture = store.begin(bytes([index]), "audio/wav")
        assert capture is not None
        capture.finish(str(index), None)
        await store.list_async()
    assert [record["text"] for record in (await store.list_async()).recordings] == ["2", "1"]
    directory = DataDirectoryLayout(tmp_path).debug / "speech"
    (directory / f".stt_unfinished.json.{uuid4().hex}.tmp").write_text("partial transcript")
    settings["speech_recording_limit"] = 1
    await store.prune_async()
    records = (await store.list_async()).recordings
    assert [record["text"] for record in records] == ["2"]
    assert len(list(directory.iterdir())) == 2
    for recording_id in ("../outside", records[0]["recording_id"].upper()):
        with pytest.raises(ValueError):
            await store.audio_async(recording_id)
    with pytest.raises(FileNotFoundError):
        await store.audio_async("stt_missing")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    ["unreadable", "invalid_timestamp", "invalid_duration", "invalid_version", "invalid_error"],
)
async def test_unreadable_metadata_cannot_authorize_retention_cleanup(
    tmp_path: Path, deny_access: Any, problem: str
) -> None:
    settings = {"enabled": True, "speech_recording_limit": 2}
    store = SpeechDebugStore(tmp_path, lambda: settings)
    capture = store.begin(b"keep this audio", "audio/wav")
    assert capture is not None
    capture.finish("first", None)
    recording_id = (await store.list_async()).recordings[0]["recording_id"]
    directory = DataDirectoryLayout(tmp_path).debug / "speech"
    healthy = store.begin(b"healthy audio", "audio/wav")
    assert healthy is not None
    healthy.finish("healthy", None)
    await store.list_async()
    metadata = directory / f"{recording_id}.json"
    if problem == "unreadable":
        deny_access(metadata)
    else:
        data = json.loads(metadata.read_text(encoding="utf-8"))
        damage: dict[str, dict[str, Any]] = {
            "invalid_timestamp": {"timestamp": "invalid"},
            "invalid_duration": {"duration_ms": float("nan")},
            "invalid_version": {"format_version": True},
            "invalid_error": {"text": None, "error": {"type": "RuntimeError"}},
        }
        data.update(damage[problem])
        metadata.write_text(json.dumps(data), encoding="utf-8")
    capture = store.begin(b"new audio", "audio/wav")
    assert capture is not None
    capture.finish("second", None)
    listing = await store.list_async()
    assert listing.unreadable_count == 1
    assert [record["text"] for record in listing.recordings] == ["healthy"]
    with pytest.raises(PermissionError if problem == "unreadable" else ValueError):
        await store.prune_async()
    assert (directory / f"{recording_id}.audio").read_bytes() == b"keep this audio"
