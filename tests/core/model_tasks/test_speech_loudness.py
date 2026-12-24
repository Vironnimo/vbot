"""Synthesized speech levels at the public playback and recording boundaries."""

from __future__ import annotations

import io
import wave
from unittest.mock import AsyncMock, patch

import av
import numpy as np
import pytest

from core.model_tasks import (
    SpeechExecutionError,
    SpeechService,
    SpeechSynthesisResult,
    TaskModelBinding,
)
from core.model_tasks.speech_audio import pcm_to_wav
from core.model_tasks.speech_types import SpeechAudioChunk
from tests.core.model_tasks.test_task_execution import _StubModelTasks

_RATE = 24_000


def _service(path, target):
    binding = TaskModelBinding("text_to_speech", target, {})
    return SpeechService(_StubModelTasks(binding), None, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("amplitude", [1100, 24000])
async def test_playback_and_saved_speech_share_levels_and_preserve_samples(tmp_path, amplitude):
    service = _service(tmp_path, "local/test")
    # A steady reference tone with one isolated peak and a partial final block.
    samples = (amplitude * np.sin(np.arange(_RATE + 317) * 2 * np.pi * 440 / _RATE)).astype("<i2")
    samples[_RATE // 2] = 32767
    raw = samples.tobytes()
    heard = bytearray()

    async def receive(chunk):
        assert chunk.sample_rate_hz == _RATE
        heard.extend(chunk.audio)

    async def synthesize(*args, on_audio, **kwargs):
        for offset in range(0, _RATE, 600):
            await on_audio(SpeechAudioChunk(raw[offset : offset + 600], _RATE))
        assert heard  # Starts while the rest of the speech is still being generated.
        await on_audio(SpeechAudioChunk(raw[_RATE:], _RATE))
        return SpeechSynthesisResult(pcm_to_wav(raw, _RATE), "audio/wav", "wav")

    try:
        with patch.object(service._local_executor, "synthesize", synthesize):
            artifact = await service.synthesize_artifact("hello", on_audio=receive)
        with wave.open(str(artifact.file_path)) as saved:
            assert saved.getframerate() == _RATE
            assert saved.getnframes() == len(samples)
            assert saved.readframes(len(samples)) == heard
        output = np.frombuffer(heard, "<i2").astype(float)
        assert np.max(np.abs(output)) < 29_000
        # -16 LUFS for this mono reference played through both speakers.
        assert np.std(output[: _RATE // 5]) == pytest.approx(4000, rel=0.15)
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "muxer, codec, media_type", [("mp3", "libmp3lame", "audio/mpeg"), ("adts", "aac", "audio/aac")]
)
async def test_provider_recording_keeps_its_format_and_duration_without_autoplay(
    tmp_path, muxer, codec, media_type
):
    service = _service(tmp_path, "openrouter/test-tts::api-key")
    samples = (900 * np.sin(np.arange(_RATE) * 2 * np.pi * 440 / _RATE)).astype("<i2")
    output = io.BytesIO()
    with av.open(output, "w", format=muxer) as container:
        stream = container.add_stream(codec, rate=_RATE)
        stream.layout = "mono"
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = _RATE
        for packet in (*stream.encode(frame), *stream.encode(None)):
            container.mux(packet)
    with av.open(io.BytesIO(output.getvalue())) as original:
        original_length = sum(f.samples for f in original.decode(audio=0))
        original_format = original.format.name
    provider = AsyncMock()
    provider.synthesize.return_value = SpeechSynthesisResult(
        output.getvalue(), media_type, "wav", "generation"
    )
    try:
        with patch("core.model_tasks.speech.prepare_task_client", return_value=provider):
            result = await service.synthesize("hello")
        assert result.generation_id == "generation"
        assert result.media_type == media_type
        with av.open(io.BytesIO(result.audio)) as source:
            assert source.format.name == original_format
            assert source.streams.audio[0].rate == _RATE
            decoded = np.concatenate([f.to_ndarray().ravel() for f in source.decode(audio=0)])
        assert len(decoded) == original_length
        assert np.std(decoded) == pytest.approx(0.12, rel=0.12)
        provider.synthesize.assert_awaited_once()
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("rate, amplitude", [(24000, 0), (24000, 1100), (11025, 1100)])
async def test_short_reply_keeps_its_length_and_uses_the_same_target(tmp_path, rate, amplitude):
    service = _service(tmp_path, "local/test")
    samples = (amplitude * np.sin(np.arange(rate // 12) * 2 * np.pi * 440 / rate)).astype("<i2")
    response = SpeechSynthesisResult(pcm_to_wav(samples.tobytes(), rate), "audio/x-wav", "wav")
    try:
        with patch.object(service._local_executor, "synthesize", return_value=response):
            result = await service.synthesize("hello")
        with wave.open(io.BytesIO(result.audio)) as saved:
            assert saved.getnframes() == len(samples)
            output = np.frombuffer(saved.readframes(len(samples)), "<i2")
            if amplitude:
                assert np.std(output) == pytest.approx(4000, rel=0.1)
            else:
                assert not output.any()
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_short_playback_failure_after_synthesis_is_not_retryable(tmp_path):
    service = _service(tmp_path, "local/test")
    pcm = bytes(4800)

    async def synthesize(*args, on_audio, **kwargs):
        await on_audio(SpeechAudioChunk(pcm, _RATE))
        return SpeechSynthesisResult(pcm_to_wav(pcm, _RATE), "audio/wav", "wav")

    try:
        with (
            patch.object(service._local_executor, "synthesize", side_effect=synthesize) as engine,
            pytest.raises(SpeechExecutionError) as failure,
        ):
            await service.synthesize("hello", on_audio=AsyncMock(side_effect=OSError()))
        assert isinstance(failure.value.__cause__, OSError)
        assert not failure.value.retryable
        engine.assert_awaited_once()
    finally:
        await service.aclose()
