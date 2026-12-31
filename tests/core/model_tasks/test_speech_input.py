"""Speech input limits follow decoded audio, with prompt decoder cleanup."""

from __future__ import annotations

import asyncio
import io
import random
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import av
import pytest
from av.stream import Disposition

from core.model_tasks import speech_input
from core.model_tasks.speech_input import (
    SpeechInputError,
    TranscriptionInputPolicy,
    iter_decoded_frames,
    prepare_transcription_audio,
)

_RATE = 16_000
_FLAC_POLICY = TranscriptionInputPolicy(frozenset({"flac"}), prefer_flac=True)


def _flac(samples: int) -> bytes:
    output = io.BytesIO()
    with av.open(output, mode="w", format="flac") as container:
        stream = container.add_stream("flac", rate=_RATE)
        stream.layout = "mono"
        frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        frame.sample_rate = _RATE
        frame.planes[0].update(bytes(samples * 2))
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return output.getvalue()


@pytest.mark.parametrize(
    ("container_format", "codec", "expected_format"),
    [
        ("webm", "libopus", "webm"),
        ("matroska", "libopus", "flac"),
        ("mp4", "aac", "m4a"),
        ("ipod", "aac", "m4a"),
        ("mov", "aac", "flac"),
    ],
)
def test_original_container_is_preserved_only_when_its_actual_type_is_accepted(
    container_format: str, codec: str, expected_format: str
) -> None:
    output = io.BytesIO()
    with av.open(output, mode="w", format=container_format) as container:
        container.metadata["title"] = "webm isom M4A "
        stream = cast(Any, container.add_stream(codec, rate=48_000))
        stream.layout = "mono"
        frame = av.AudioFrame(format="fltp", layout="mono", samples=4800)
        frame.sample_rate = 48_000
        frame.planes[0].update(bytes(frame.planes[0].buffer_size))
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    original = output.getvalue()
    prepared = prepare_transcription_audio(
        original,
        {"transcription_audio": {"format": "flac", "sample_rate_hz": _RATE}},
        TranscriptionInputPolicy(frozenset({"webm", "m4a", "wav", "flac"})),
        source_media_type="audio/flac; vbot-source=pcm16-wav",
    )

    assert prepared.filename == f"recording.{expected_format}"
    assert (prepared.audio == original) == (expected_format != "flac")
    with av.open(io.BytesIO(prepared.audio), mode="r") as container:
        assert sum(frame.samples for frame in container.decode(audio=0)) > 0
    if container_format == "mp4":
        unsupported = original.replace(b"mp4a", b"z99z").replace(b"esds", b"z99z")
        with pytest.raises(SpeechInputError):
            prepare_transcription_audio(unsupported, {}, _FLAC_POLICY)


def test_transcription_uses_the_default_audio_track() -> None:
    output = io.BytesIO()
    pcm = b"\x12\x34" * 1600
    with av.open(output, mode="w", format="matroska") as container:
        tracks = [container.add_stream("pcm_s16le", rate=_RATE) for _ in range(2)]
        for i, track in enumerate(tracks):
            track.layout = "mono"
            track.disposition = Disposition(i)
        for track, samples in zip(tracks, (bytes(len(pcm)), pcm), strict=True):
            frame = av.AudioFrame(format="s16", layout="mono", samples=1600)
            frame.sample_rate = _RATE
            frame.planes[0].update(samples)
            for packet in track.encode(frame):
                container.mux(packet)
    original = output.getvalue()
    prepared = prepare_transcription_audio(
        original, {"transcription_audio": {"format": "flac", "sample_rate_hz": _RATE}}, _FLAC_POLICY
    )
    for audio in (original, prepared.audio):
        frames = iter_decoded_frames(audio, sample_rate=_RATE, sample_format="s16")
        assert b"".join(frame.to_ndarray().tobytes() for frame in frames) == pcm


@pytest.mark.parametrize("case", ["mono", "stereo", "custom-wav", "unverified", "incompressible"])
def test_pcm16_transfer_shrinks_only_when_allowed_and_preserves_samples(case: str) -> None:
    channels = 2 if case == "stereo" else 1
    pcm = (b"\x00\x80\xff\x7f\x12\x00\x00\x00" + bytes(248)) * 1024
    if case == "incompressible":
        pcm = random.Random(42).randbytes(len(pcm))
    output = io.BytesIO()
    with wave.open(output, "wb") as recording:
        recording.setparams((channels, 2, 44_100, 0, "NONE", "not compressed"))
        recording.writeframes(pcm)
    wav = output.getvalue()
    profile = {}
    if case == "custom-wav":
        profile = {
            "transcription_audio": {"profile": "custom", "format": "wav", "sample_rate_hz": 16_000}
        }
    policy = TranscriptionInputPolicy(frozenset({"wav", "flac"}), prefer_flac=case != "unverified")

    with pytest.raises(SpeechInputError):
        prepare_transcription_audio(wav[: -2 * channels], profile, policy)
    prepared = prepare_transcription_audio(wav, profile, policy)

    if case not in {"mono", "stereo"}:
        assert prepared.audio == wav
        assert prepared.media_type == "audio/wav"
        return
    assert prepared.filename == "recording.flac"
    assert len(prepared.audio) < len(wav)
    with av.open(io.BytesIO(prepared.audio), mode="r") as recording:
        stream = recording.streams.audio[0]
        assert (stream.sample_rate, stream.channels) == (44_100, channels)
        assert b"".join(frame.to_ndarray().tobytes() for frame in recording.decode(audio=0)) == pcm

    wav_only = replace(policy, max_audio_bytes=len(wav), rejected_formats=frozenset({"flac"}))
    retry = prepare_transcription_audio(prepared.audio, profile, wav_only)
    assert retry.filename == "recording.wav"
    with wave.open(io.BytesIO(retry.audio), "rb") as recording:
        assert (recording.getframerate(), recording.getnchannels()) == (44_100, channels)
        assert recording.readframes(recording.getnframes()) == pcm


@pytest.mark.parametrize("route", ["local", "provider"])
def test_changing_decoded_sample_rate_is_an_input_error(route: str) -> None:
    segments = []
    for rate in (44_100, 48_000):
        output = io.BytesIO()
        with av.open(output, mode="w", format="mp3") as container:
            stream = container.add_stream("libmp3lame", rate=rate)
            stream.layout = "mono"
            frame = av.AudioFrame(format="fltp", layout="mono", samples=rate // 10)
            frame.sample_rate = rate
            frame.planes[0].update(bytes(frame.planes[0].buffer_size))
            for packet in stream.encode(frame):
                container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)
        segments.append(output.getvalue())
    audio = b"".join(segments)

    with pytest.raises(SpeechInputError) as error:
        if route == "provider":
            prepare_transcription_audio(audio, {}, _FLAC_POLICY)
        else:
            list(iter_decoded_frames(audio, sample_rate=_RATE, sample_format="fltp"))
    assert not error.value.too_large


@pytest.mark.parametrize("route", ["local", "provider"])
def test_duration_limit_counts_decoded_samples_including_the_exact_boundary(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(speech_input, "MAX_TRANSCRIPTION_SECONDS", 0.1)
    exact, over = _flac(1600), _flac(1601)
    open_container = av.open

    @contextmanager
    def misleading_duration(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with open_container(*args, **kwargs) as container:
            # A demuxer's duration is merely metadata; the frames remain real FLAC.
            yield SimpleNamespace(
                duration=999 * av.time_base,
                streams=container.streams,
                format=container.format,
                decode=container.decode,
            )

    monkeypatch.setattr(av, "open", misleading_duration)

    if route == "provider":
        assert prepare_transcription_audio(exact, {}, _FLAC_POLICY).audio == exact
        with pytest.raises(SpeechInputError) as error:
            prepare_transcription_audio(over, {}, _FLAC_POLICY)
    else:
        assert (
            sum(
                frame.samples
                for frame in iter_decoded_frames(exact, sample_rate=_RATE, sample_format="s16")
            )
            == 1600
        )
        with pytest.raises(SpeechInputError) as error:
            list(iter_decoded_frames(over, sample_rate=_RATE, sample_format="s16"))

    assert error.value.too_large


@pytest.mark.parametrize("route", ["local", "provider"])
def test_decoded_frame_limit_rejects_compressed_input_before_delivery(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    audio = _flac(1600)
    with av.open(io.BytesIO(audio), mode="r") as container:
        frame = next(container.decode(audio=0))
        allocation = sum(plane.buffer_size for plane in frame.planes)
    monkeypatch.setattr(speech_input, "_MAX_FRAME_BYTES", allocation - 1)

    with pytest.raises(SpeechInputError) as error:
        if route == "provider":
            prepare_transcription_audio(audio, {}, _FLAC_POLICY)
        else:
            next(iter_decoded_frames(audio, sample_rate=_RATE, sample_format="s16"))

    assert error.value.too_large


@pytest.mark.parametrize("ending", ["cancel", "close"])
def test_stopping_decoded_frames_closes_the_input_container(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    audio = _flac(_RATE)
    open_container = av.open
    closed = False
    cancelled = False

    @contextmanager
    def tracked_open(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal closed
        try:
            with open_container(*args, **kwargs) as container:
                yield container
        finally:
            closed = True

    def check_cancel() -> None:
        if cancelled:
            raise asyncio.CancelledError()

    monkeypatch.setattr(av, "open", tracked_open)
    frames = iter_decoded_frames(
        audio, sample_rate=_RATE, sample_format="s16", check_cancel=check_cancel
    )
    try:
        assert next(frames).samples > 0
        assert not closed
        if ending == "cancel":
            cancelled = True
            with pytest.raises(asyncio.CancelledError):
                next(frames)
        else:
            frames.close()
        assert closed
    finally:
        frames.close()
