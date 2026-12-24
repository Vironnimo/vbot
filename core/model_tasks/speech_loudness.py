"""Level synthesized speech for immediate playback and for the finished recording."""

from __future__ import annotations

import asyncio
import io
import threading
from collections import deque
from collections.abc import Iterator
from fractions import Fraction
from itertools import chain
from typing import TYPE_CHECKING, Any, cast

from core.model_tasks.speech_audio import MAX_SPEECH_BYTES
from core.model_tasks.speech_types import SpeechAudioCallback, SpeechAudioChunk
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

if TYPE_CHECKING:
    import av

_LOGGER = get_logger("speech")
_TARGET_LUFS = -16.0
_MAX_GAIN_DB = 18.0
_PLAYBACK = BoundedWorkerPool(name="speech-level", max_workers=2)
_RECORDINGS = BoundedWorkerPool(name="speech-encode", max_workers=2)
# Input demuxer, output muxer and encoder. Raw Provider PCM has already become WAV.
_FORMATS = {
    "wav": ("wav", "wav", "pcm_s16le"),
    "mp3": ("mp3", "mp3", "libmp3lame"),
    "flac": ("flac", "flac", "flac"),
    "opus": ("ogg", "ogg", "libopus"),
    "aac": ("aac", "adts", "aac"),
}


def _filter(graph: av.filter.Graph, frame: av.AudioFrame | None) -> Iterator[av.AudioFrame]:
    import av

    graph.push(frame)
    while True:
        try:
            yield cast(av.AudioFrame, graph.pull())
        except av.error.BlockingIOError, av.error.EOFError:
            return


class _Normalizer:
    """Measure integrated loudness independently of transport packet sizes."""

    def __init__(self, rate: int, channels: int) -> None:
        import av

        if not 8000 <= rate <= 192000 or channels not in (1, 2):
            raise ValueError("Unsupported speech audio format")
        self.rate = rate
        self.channels = channels
        self.layout = "mono" if channels == 1 else "stereo"
        # FFmpeg rounds each 100 ms block down to whole samples. At 11025 Hz
        # the fourth block ends just before the first valid R128 reading.
        self._blocks = 4 if rate % 10 == 0 else 5
        self._window_bytes = self._blocks * (rate // 10) * 2 * channels
        self._short = bytearray()
        self._pending: deque[av.AudioFrame] = deque()
        self._gain: float | None = None
        self._input = self._output = 0

        def graph(source: str, *filters: tuple[str, str]) -> av.filter.Graph:
            chain = av.filter.Graph()
            chain.threads = 1
            chain.link_nodes(
                chain.add_abuffer(
                    sample_rate=rate, format=source, layout=self.layout, time_base=Fraction(1, rate)
                ),
                *(chain.add(name, options) for name, options in filters),
                chain.add("abuffersink"),
            )
            chain.configure()
            return chain

        # R128 emits packed doubles and integrated loudness every 100 ms. Mono
        # speech normally plays from both speakers at the original sample level.
        self._meter = graph("s16", ("ebur128", "metadata=1:dualmono=1"))
        # Limit between samples too. Leave 2 dB of headroom for lossy encoders,
        # disable automatic makeup gain and compensate the limiter's delay.
        self._limiter = graph(
            "dbl",
            ("aresample", str(min(rate * 4, 192000))),
            ("alimiter", "limit=0.794328:level=0:latency=1"),
            ("aformat", f"sample_rates={rate}:sample_fmts=s16"),
        )

    def frame(self, audio: bytes) -> av.AudioFrame:
        import av

        frame = av.AudioFrame(
            format="s16", layout=self.layout, samples=len(audio) // (2 * self.channels)
        )
        frame.sample_rate = self.rate
        frame.planes[0].update(audio)
        return frame

    def _level(self, frame: av.AudioFrame, gain: float) -> Iterator[av.AudioFrame]:
        # Ramp over a meter block so changing gain cannot click at its boundary.
        start = self._gain if self._gain is not None else gain
        self._gain = gain
        frame.make_writable()
        samples = memoryview(frame.planes[0]).cast("d")[: frame.samples * self.channels]
        slope = (gain - start) / len(samples)
        for index, sample in enumerate(samples):
            samples[index] = sample * (start + slope * index)
        yield from _filter(self._limiter, frame)

    def _process(self, frame: av.AudioFrame | None) -> Iterator[av.AudioFrame]:
        for block in _filter(self._meter, frame):
            self._pending.append(block)
            # Keep looking ahead so a quiet lead-in doesn't set the gain for
            # the first word.
            if len(self._pending) < self._blocks:
                continue
            reading = block.metadata.get("lavfi.r128.I")
            gain = self._gain or 1.0
            if reading is not None and (loudness := float(reading)) > -70:
                gain = 10 ** (min(_MAX_GAIN_DB, _TARGET_LUFS - loudness) / 20)
            yield from self._level(self._pending.popleft(), gain)
        if frame is None:
            while self._pending:
                yield from self._level(self._pending.popleft(), self._gain or 1.0)
            yield from _filter(self._limiter, None)

    def feed(self, audio: bytes | None) -> bytes:
        width = 2 * self.channels
        if audio is not None:
            self._input += len(audio)
            if self._input > MAX_SPEECH_BYTES:
                raise ValueError("Decoded speech exceeds the audio size limit")
            if self._input < self._window_bytes:
                self._short.extend(audio)
                return b""
            if self._short:
                audio = bytes(self._short) + audio
                self._short.clear()
            output = self._process(self.frame(audio))
        elif self._short:
            # Repeat only for measurement. Padding with silence would make a
            # short reply seem quieter and boost it too far.
            repeats = 1 + self._window_bytes // self._input
            window = bytes(self._short * repeats)[: self._window_bytes]
            output = chain(self._process(self.frame(window)), self._process(None))
        else:
            output = self._process(None)
        data = b"".join(memoryview(f.planes[0])[: f.samples * width] for f in output)
        data = data[: self._input - self._output]
        self._output += len(data)
        if audio is None and self._output != self._input:
            raise ValueError("Incomplete normalized speech")
        return data


class SpeechPlaybackLevels:
    """One playback's meter, independent of the decoder and the transport."""

    def __init__(self, callback: SpeechAudioCallback) -> None:
        self._callback = callback
        self._levels: _Normalizer | None = None

    def _process(self, chunk: SpeechAudioChunk | None) -> SpeechAudioChunk | None:
        if self._levels is None:
            if chunk is None:
                return None
            self._levels = _Normalizer(chunk.sample_rate_hz, 1)
        audio = self._levels.feed(chunk.audio if chunk else None)
        return SpeechAudioChunk(audio, self._levels.rate) if audio else None

    async def deliver(self, chunk: SpeechAudioChunk) -> None:
        if self._levels is not None and self._levels.rate != chunk.sample_rate_hz:
            await self.finish()
        # A local engine may return an entire sentence in a single callback.
        block_size = 32 * 1024
        for offset in range(0, len(chunk.audio), block_size):
            part = SpeechAudioChunk(chunk.audio[offset : offset + block_size], chunk.sample_rate_hz)
            if output := await _PLAYBACK.run(self._process, part):
                await self._callback(output)

    async def finish(self) -> None:
        if output := await _PLAYBACK.run(self._process, None):
            await self._callback(output)
        self._levels = None


def _encode(audio: bytes, audio_format: str, cancelled: threading.Event) -> bytes:
    import av

    demuxer, muxer, codec = _FORMATS[audio_format]
    output = io.BytesIO()
    with av.open(io.BytesIO(audio), "r", format=demuxer) as source:
        track = source.streams.audio[0]
        levels = _Normalizer(track.rate, track.channels)
        resampler = av.AudioResampler(format="s16", layout=levels.layout, rate=levels.rate)
        with av.open(output, "w", format=muxer) as destination:
            stream = cast(Any, destination.add_stream(codec, rate=levels.rate))
            stream.layout = levels.layout
            if audio_format in ("mp3", "aac", "opus"):
                stream.bit_rate = 96_000 * levels.channels

            position = 0

            def write(frame: av.AudioFrame | None) -> None:
                nonlocal position
                if frame is not None:
                    frame.pts = position
                    position += frame.samples
                for packet in stream.encode(frame):
                    # ADTS cannot signal encoder priming. Skip the extra leading
                    # AAC packet so the recording stays aligned with playback.
                    if audio_format == "aac" and packet.pts is not None and packet.pts < 0:
                        continue
                    destination.mux(packet)
                    if output.tell() > MAX_SPEECH_BYTES:
                        raise ValueError("Encoded speech exceeds the audio size limit")

            for frame in source.decode(audio=0):
                if cancelled.is_set():
                    return audio
                for pcm in resampler.resample(frame):
                    raw = bytes(memoryview(pcm.planes[0])[: pcm.samples * 2 * levels.channels])
                    if normalized := levels.feed(raw):
                        write(levels.frame(normalized))
            if tail := levels.feed(None):
                write(levels.frame(tail))
            if not position:
                raise ValueError("Speech response contained no samples")
            write(None)
    return output.getvalue()


def _recording(audio: bytes, audio_format: str, cancelled: threading.Event) -> bytes:
    import av

    try:
        return _encode(audio, audio_format, cancelled)
    except (av.error.FFmpegError, ValueError, IndexError, OverflowError) as exc:
        _LOGGER.warning(
            "Kept original speech after loudness processing failed (error=%s)", type(exc).__name__
        )
        return audio


async def normalize_recording(audio: bytes, audio_format: str) -> bytes:
    """Keep the original if a successful synthesis cannot be post-processed."""
    if audio_format not in _FORMATS or len(audio) > MAX_SPEECH_BYTES:
        return audio
    cancelled = threading.Event()
    work = asyncio.create_task(_RECORDINGS.run(_recording, audio, audio_format, cancelled))
    try:
        await asyncio.wait((work,))
    except asyncio.CancelledError:
        cancelled.set()
        work.cancel()
        await settle_before_cancelling(asyncio.gather(work, return_exceptions=True))
        raise
    return work.result()
