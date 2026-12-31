"""Bounded input decoding and target-aware preparation owned by speech execution.

Local engines consume the original recording once. Provider requests validate
accepted audio, optionally compress PCM16, or encode the configured fallback.
PyAV stays a lazy dependency, including for managed local speech workers.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, Any, cast, override

from core.model_tasks.constants import (
    DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS,
    TRANSCRIPTION_AUDIO_PROFILE_COMPATIBILITY,
)
from core.model_tasks.speech_types import SpeechError

if TYPE_CHECKING:
    from core.providers.task_client import TaskRequestRoute

MAX_TRANSCRIPTION_SECONDS = 30 * 60
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_MIN_LOSSLESS_TRANSFER_BYTES = 128 * 1024
_PCM16_LAYOUTS = {"1 channels": "mono", "2 channels": "stereo", "mono": "mono", "stereo": "stereo"}
_WAV_TRANSPORT_MEDIA_TYPE = "audio/flac; vbot-source=pcm16-wav"


class SpeechInputError(SpeechError, ValueError):
    """Invalid or oversized audio, before any Provider request is sent."""

    def __init__(self, message: str, *, too_large: bool = False) -> None:
        super().__init__(message)
        self.too_large = too_large


class _ConvertedAudioTooLargeError(SpeechInputError):
    def __init__(self) -> None:
        super().__init__(
            "Converted audio exceeds the transcription target's size limit. "
            "Use a shorter recording or a compressed transcription format.",
            too_large=True,
        )


@dataclass(frozen=True)
class TranscriptionInputPolicy:
    accepted_formats: frozenset[str]
    max_audio_bytes: int = 25_000_000
    max_request_bytes: int | None = None
    route: TaskRequestRoute | None = None
    rejected_formats: frozenset[str] = frozenset()
    prefer_flac: bool = False


@dataclass(frozen=True)
class PreparedTranscriptionAudio:
    audio: bytes
    filename: str
    media_type: str


def _check_wav_data(audio: bytes) -> None:
    """A decoder can silently accept just the available prefix of a WAV recording."""
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return
    offset = 12
    while offset + 8 <= len(audio):
        kind = audio[offset : offset + 4]
        size = int.from_bytes(audio[offset + 4 : offset + 8], "little")
        offset += 8
        if kind == b"data":
            # A streaming writer may have no final size to put in the header.
            if size not in (0xFFFFFFFF, 0x7FFFFFFF, 0x7FFFF000) and size > len(audio) - offset:
                raise SpeechInputError("WAV audio is truncated. Provide the complete recording.")
            return
        offset += size + (size & 1)


def _validated_frames(container: Any, check_cancel: Callable[[], None] | None) -> Generator[Any]:
    """Count actual decoded samples, never trusting a compressed file's duration."""
    from av.stream import Disposition

    tracks = container.streams.audio
    if not tracks:
        raise SpeechInputError("Audio input has no audio stream")
    track = next((s for s in tracks if s.disposition & Disposition.default), tracks[0])
    if track.codec_context is None:
        raise SpeechInputError("Audio input uses an unsupported codec")
    seconds = 0.0
    frames = iter(container.decode(track))
    while True:
        if check_cancel is not None:
            check_cancel()
        frame = next(frames, None)
        if frame is None:
            break
        if check_cancel is not None:
            check_cancel()
        if not 0 < frame.sample_rate <= 192_000 or not 0 < len(frame.layout.channels) <= 8:
            raise SpeechInputError("Audio input has an unsupported sample rate or channel count")
        if sum(plane.buffer_size for plane in frame.planes) > _MAX_FRAME_BYTES:
            raise SpeechInputError("Decoded audio frame exceeds the size limit", too_large=True)
        seconds += frame.samples / frame.sample_rate
        if seconds > MAX_TRANSCRIPTION_SECONDS + 1e-6:
            raise SpeechInputError(
                "Audio input exceeds the 30-minute transcription limit. Split the recording.",
                too_large=True,
            )
        if frame.samples:
            yield frame
    if seconds == 0:
        raise SpeechInputError("Audio input contains no audio samples")


def iter_decoded_frames(
    audio: bytes,
    *,
    sample_rate: int,
    sample_format: str,
    check_cancel: Callable[[], None] | None = None,
) -> Generator[Any]:
    """Decode once to bounded mono frames; closing the generator closes the input."""
    import av

    try:
        if check_cancel is not None:
            check_cancel()
        _check_wav_data(audio)
        with av.open(io.BytesIO(audio), mode="r") as container:
            resampler = av.AudioResampler(format=sample_format, layout="mono", rate=sample_rate)
            yield from _resample_frames(container, resampler, check_cancel)
    except av.error.FFmpegError as error:
        raise SpeechInputError("Audio input could not be decoded") from error


def _resample_frames(
    container: Any, resampler: Any, check_cancel: Callable[[], None] | None
) -> Generator[Any]:
    """Very short recordings can decode but yield no samples even after flushing."""
    saw_samples = False
    for frame in chain(_validated_frames(container, check_cancel), (None,)):
        if frame is None and check_cancel is not None:
            check_cancel()
        try:
            converted = resampler.resample(frame)
        except ValueError as error:
            # PyAV reports a changing decoded format/rate/layout as ValueError.
            raise SpeechInputError("Audio input could not be resampled") from error
        for output in converted:
            if output.samples:
                saw_samples = True
                yield output
    if not saw_samples:
        raise SpeechInputError("Audio input contains no audio samples")


class _LimitedOutput(io.BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit
        self.limit_error: _ConvertedAudioTooLargeError | None = None

    @override
    def write(self, data: Any) -> int:
        if self.tell() + len(data) > self._limit:
            self.limit_error = _ConvertedAudioTooLargeError()
            raise self.limit_error
        return super().write(data)


def _ebml_element(audio: bytes, offset: int, limit: int) -> tuple[int, int, int] | None:
    """Read one bounded EBML header element, without accepting unknown sizes."""
    if offset >= limit:
        return None
    id_size = 9 - audio[offset].bit_length()
    size_offset = offset + id_size
    if id_size > 4 or size_offset >= limit:
        return None
    size_size = 9 - audio[size_offset].bit_length()
    start = size_offset + size_size
    if size_size > 8 or start > limit:
        return None
    size_mask = (1 << (7 * size_size)) - 1
    size = int.from_bytes(audio[size_offset:start], "big") & size_mask
    if size == size_mask or start + size > limit:
        return None
    return int.from_bytes(audio[offset:size_offset], "big"), start, start + size


def _has_webm_header(audio: bytes) -> bool:
    # The Matroska/WebM demuxer reports both names. RFC 8794 identifies the
    # actual document type in the EBML header's DocType element (0x4282).
    header = _ebml_element(audio, 0, min(len(audio), 65_536))
    if header is None or header[0] != 0x1A45DFA3:
        return False
    _, offset, end = header
    document_type = None
    while offset < end:
        element = _ebml_element(audio, offset, end)
        if element is None:
            return False
        element_id, start, offset = element
        if element_id == 0x4282:
            if document_type is not None:
                return False
            document_type = audio[start:offset].rstrip(b"\x00")
    return document_type == b"webm"


def _has_mp4_header(audio: bytes) -> bool:
    # Shared MOV/MP4 demuxer aliases do not prove an MP4 file. Require a known
    # MP4/M4A major brand in the real ftyp box; unknown brands are converted.
    offset = 0
    limit = min(len(audio), 65_536)
    while offset + 8 <= limit:
        size = int.from_bytes(audio[offset : offset + 4], "big")
        kind = audio[offset + 4 : offset + 8]
        start = offset + 8
        if size == 1:
            if start + 8 > limit:
                return False
            size = int.from_bytes(audio[start : start + 8], "big")
            start += 8
        end = offset + size
        if end < start or end > limit:
            return False
        if kind == b"ftyp":
            return (
                end >= start + 8
                and (end - start) % 4 == 0
                and audio[start : start + 4]
                in {
                    b"isom",
                    b"iso2",
                    b"iso3",
                    b"iso4",
                    b"iso5",
                    b"iso6",
                    b"mp41",
                    b"mp42",
                    b"M4A ",
                    b"M4B ",
                }
            )
        if kind not in {b"free", b"skip", b"wide"}:
            return False
        offset = end
    return False


def _source_format(container: Any, audio: bytes) -> str | None:
    """Recognize a single audio stream from its demuxer and codec, not its name."""
    if len(container.streams) != 1 or not container.streams.audio:
        return None
    formats = set(container.format.name.split(","))
    context = container.streams.audio[0].codec_context
    if context is None:
        return None
    codec = context.name
    if "wav" in formats and codec.startswith("pcm_"):
        return "wav"
    if "flac" in formats and codec == "flac":
        return "flac"
    if "mp3" in formats and codec.startswith("mp3"):
        return "mp3"
    if "webm" in formats and codec in {"opus", "vorbis"} and _has_webm_header(audio):
        return "webm"
    if "ogg" in formats and codec in {"opus", "vorbis", "flac"}:
        return "ogg"
    if "mp4" in formats and codec in {"aac", "alac"} and _has_mp4_header(audio):
        return "m4a"
    if "aac" in formats and codec == "aac":
        return "aac"
    return None


def prepare_transcription_audio(
    audio: bytes,
    speech_settings: Mapping[str, Any],
    policy: TranscriptionInputPolicy,
    *,
    source_media_type: str = "",
    check_cancel: Callable[[], None] | None = None,
) -> PreparedTranscriptionAudio:
    """Validate the recording and choose a supported Provider representation."""
    import av

    if check_cancel is not None:
        check_cancel()
    stored_profile = speech_settings.get("transcription_audio")
    profile = (
        stored_profile
        if isinstance(stored_profile, Mapping)
        else DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS
    )
    compatibility = profile.get("profile") == TRANSCRIPTION_AUDIO_PROFILE_COMPATIBILITY
    accepted = policy.accepted_formats - policy.rejected_formats
    flac_for_wav = (
        policy.prefer_flac
        and "flac" in accepted
        and (compatibility or profile.get("format") != "wav")
    )
    try:
        _check_wav_data(audio)
        with av.open(io.BytesIO(audio), mode="r") as container:
            source_format = _source_format(container, audio)
            # Desktop wraps native WAV in FLAC for transport. A confirmed PCM16
            # stream can be sent as native WAV without running the fallback profile.
            transport_wav = source_media_type.strip().lower() == _WAV_TRANSPORT_MEDIA_TYPE
            if (
                source_format == "flac"
                and "wav" in accepted
                and (
                    (transport_wav and not flac_for_wav)
                    or (compatibility and "flac" in policy.rejected_formats)
                )
                and (layout := _pcm16_layout(container)) is not None
            ):
                try:
                    with closing(_validated_frames(container, check_cancel)) as frames:
                        return _encode(
                            frames,
                            "wav",
                            container.streams.audio[0].sample_rate,
                            layout,
                            policy.max_audio_bytes,
                            check_cancel,
                        )
                except _ConvertedAudioTooLargeError:
                    # The exact PCM fits only in FLAC. Start over for the
                    # configured WAV conversion, which may fit after resampling.
                    container.seek(0)
            elif (
                source_format is not None
                and source_format in accepted
                and len(audio) <= policy.max_audio_bytes
            ):
                with closing(_validated_frames(container, check_cancel)) as frames:
                    if (
                        source_format == "wav"
                        and flac_for_wav
                        and len(audio) >= _MIN_LOSSLESS_TRANSFER_BYTES
                        and (layout := _pcm16_layout(container)) is not None
                    ):
                        try:
                            compressed = _encode(
                                frames,
                                "flac",
                                container.streams.audio[0].sample_rate,
                                layout,
                                policy.max_audio_bytes,
                                check_cancel,
                            )
                        except _ConvertedAudioTooLargeError:
                            # The bounded writer stopped the optional conversion. Finish
                            # validating the accepted original before returning it.
                            pass
                        else:
                            return (
                                compressed
                                if len(compressed.audio) < len(audio)
                                else _prepared(audio, source_format)
                            )
                    for _frame in frames:
                        pass
                return _prepared(audio, source_format)
            return _convert(container, profile, policy, check_cancel)
    except _ConvertedAudioTooLargeError as error:
        raise SpeechInputError(str(error), too_large=True) from error
    except av.error.FFmpegError as error:
        raise SpeechInputError("Audio input could not be decoded or converted") from error


def _pcm16_layout(container: Any) -> str | None:
    codec = container.streams.audio[0].codec_context
    if (
        codec.name in {"pcm_s16le", "flac"}
        and codec.format is not None
        and codec.format.name == "s16"
    ):
        return _PCM16_LAYOUTS.get(codec.layout.name)
    return None


def _convert(
    container: Any,
    profile: Mapping[str, Any],
    policy: TranscriptionInputPolicy,
    check_cancel: Callable[[], None] | None,
) -> PreparedTranscriptionAudio:
    import av

    accepted = policy.accepted_formats - policy.rejected_formats
    output_format = profile.get("format", DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS["format"])
    if (
        profile.get("profile") == TRANSCRIPTION_AUDIO_PROFILE_COMPATIBILITY
        and policy.prefer_flac
        and output_format == "wav"
        and "flac" in accepted
    ):
        output_format = "flac"
    if output_format in policy.rejected_formats:
        output_format = "flac" if output_format == "wav" else "wav"
    if output_format not in {"wav", "flac"} or output_format not in accepted:
        raise SpeechInputError("Transcription conversion format is not supported by the target")
    rate = profile.get("sample_rate_hz", DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS["sample_rate_hz"])
    if type(rate) is not int or rate not in {16_000, 24_000, 48_000}:
        raise SpeechInputError("Unsupported transcription audio sample rate")

    resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)

    frames = _resample_frames(container, resampler, check_cancel)
    return _encode(frames, output_format, rate, "mono", policy.max_audio_bytes, check_cancel)


def _encode(
    frames: Iterable[Any],
    audio_format: str,
    rate: int,
    layout: str,
    limit_bytes: int,
    check_cancel: Callable[[], None] | None,
) -> PreparedTranscriptionAudio:
    import av

    output = _LimitedOutput(limit_bytes)
    # Omit FLAC tag padding and WAV's encoder tag so they do not consume the upload budget.
    options = (
        {"metadata_header_padding": "0"} if audio_format == "flac" else {"fflags": "+bitexact"}
    )
    try:
        with av.open(output, mode="w", format=audio_format, options=options) as encoded:
            codec = {"wav": "pcm_s16le", "flac": "flac"}[audio_format]
            stream = cast(Any, encoded.add_stream(codec, rate=rate))
            stream.layout = layout

            def emit(frame: Any) -> None:
                if check_cancel is not None:
                    check_cancel()
                for packet in stream.encode(frame):
                    encoded.mux(packet)

            for frame in frames:
                emit(frame)
            emit(None)
    except av.error.FFmpegError as error:
        # A file callback's limit error can surface as an FFmpeg mux/close error.
        if output.limit_error is not None:
            raise output.limit_error from error
        raise
    result = output.getvalue()
    if not result:
        raise SpeechInputError("Audio input could not be converted")
    return _prepared(result, audio_format)


def _prepared(audio: bytes, audio_format: str) -> PreparedTranscriptionAudio:
    media_type = {"mp3": "audio/mpeg", "m4a": "audio/mp4"}.get(
        audio_format, f"audio/{audio_format}"
    )
    return PreparedTranscriptionAudio(audio, f"recording.{audio_format}", media_type)
