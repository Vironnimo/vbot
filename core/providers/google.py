"""Google AI Studio (Gemini API) provider adapter.

Speaks native Gemini ``generateContent`` through the shared
:class:`GeminiCompatibleAdapter` codec. This module owns only what is specific
to Google's own endpoint: the ``/v1beta/models`` catalog shape (which also
classifies Google's task Models for their Task Model wires) and Google's
error semantics (an invalid key is HTTP 400, an exhausted daily or zero quota
is HTTP 429 like a per-minute throttle).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, override

import httpx

from core.models.models import (
    Capabilities,
    Model,
    ReasoningCapabilities,
    text_embedding_capabilities,
)
from core.providers._chat_completions_catalog import (
    _parse_optional_int,
    _read_non_empty_string,
    _read_optional_non_empty_string,
)
from core.providers.errors import CatalogEntrySkipped, ProviderAuthError, ProviderError
from core.providers.gemini_compatible import GeminiCompatibleAdapter
from core.providers.http import classify_http_status
from core.providers.providers import ConnectionConfig

__all__ = ["GoogleAdapter"]

# ``GET /v1beta/models`` pages at 50 entries by default; 1000 is the documented
# maximum and returns the whole public lineup in one page.
_MODELS_PAGE_SIZE = "1000"

# Agents Google serves only through its Interactions API (``antigravity-*``
# answered generateContent with HTTP 400 "This model only supports
# Interactions API", live 2026-11-17; Deep Research is documented as an
# Interactions-only agent).
_INTERACTIONS_ONLY = re.compile(r"^(?:antigravity-|deep-research-)")
_TTS = re.compile(r"-tts(?:-|$)")
_TRANSCRIBE = re.compile(r"-transcribe(?:-|$)")
_IMAGE = re.compile(r"(?:-image(?:-|$)|^nano-banana|^gemini-nano-banana)")
_MUSIC = re.compile(r"^lyria-")
_MUSIC_WAV = re.compile(r"^lyria-3\.5(?:-|$)")
_VIDEO = re.compile(r"^gemini-omni-")
# Bidi Live Models that hold a voice conversation; Live transcription,
# speech-to-speech translation and robotics streaming are other jobs.
_LIVE_VOICE = re.compile(r"(?:-live(?:-|$)|-native-audio-)")
_LIVE_OTHER = re.compile(r"(?:-(?:transcribe|translate|duplex)(?:-|$)|^gemini-robotics-)")
# aistudio.google.com/docs/live-api/thinking: 4 Live and Live 1 support
# asynchronous Tools at every level and require them above minimal.
_LIVE_ASYNC = re.compile(r"^gemini-(?:4-live|live-1)(?:-|$)")
_LIVE_EXTENDED_THINKING = re.compile(r"^gemini-3\.8-live-extended-thinking(?:-|$)")
_LIVE_THINKING_LEVELS = re.compile(r"^gemini-3\.1-flash-live(?:-|$)")

_RETRY_DELAY = re.compile(r"^(\d+(?:\.\d+)?)s$")
_ZERO_LIMIT = re.compile(r"\blimit: 0(?![\d.])")
# Throttle messages name the wait ("Please retry in 41.5s."); the Decisions API
# sends only that message, with a string ``code`` and no RetryInfo detail.
_RETRY_IN = re.compile(r"retry in (\d+(?:\.\d+)?)\s*s(?![a-z])", re.IGNORECASE)
# Google's invalid-key message. The Live API reports it only as the reason of
# a WebSocket close (1007 "API key not valid. Please pass a valid API key.").
_API_KEY_REJECTED = re.compile(r"\bAPI key (?:not valid|expired)\b")


def catalog_identity(raw: Mapping[str, Any]) -> tuple[str, str]:
    """Read the native Model id and display name before task filtering."""
    model_id = _read_non_empty_string(raw, "name").removeprefix("models/")
    return model_id, _read_optional_non_empty_string(raw, "displayName") or model_id


class GoogleAdapter(GeminiCompatibleAdapter):
    """Native Gemini API at ``generativelanguage.googleapis.com``.

    Request rules (reasoning ladder, media, limits) come from
    ``resources/wire/google.json`` like every other Gemini route.
    """

    @classmethod
    def discovery_params(cls, *, connection: ConnectionConfig | None = None) -> dict[str, str]:
        """Request the complete Model listing in one page."""

        del connection
        return {"pageSize": _MODELS_PAGE_SIZE}

    @classmethod
    @override
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize one native ``models/<id>`` entry into a vBot Model.

        Each entry becomes the Model of the vBot task its API method and id
        family serve (Chat, embeddings, Decisions, speech, image, music, video
        or Live voice); entries without such a task are skipped. The listing
        reports limits and a ``thinking`` flag but no modalities, so a Chat
        Model's inputs stay text until models.dev enrichment widens them.
        """

        del defaults
        model_id, name = catalog_identity(raw)
        listed = raw.get("supportedGenerationMethods")
        methods = frozenset(
            method
            for method in (listed if isinstance(listed, list) else ())
            if isinstance(method, str)
        )
        capabilities = _family_capabilities(model_id, methods, raw)
        if capabilities is None:
            raise CatalogEntrySkipped(f"Skipped model without a vBot task: {model_id}")
        return Model(
            model_id=model_id,
            name=name,
            capabilities=capabilities,
            context_window=_parse_optional_int(raw.get("inputTokenLimit")),
            max_output_tokens=_output_limit(capabilities, raw),
        )

    @override
    def _classify_http_status(
        self,
        status_code: int,
        *,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        _classify_google_status(status_code, detail=detail, response_headers=response_headers)

    @classmethod
    @override
    def classify_task_http_status(
        cls,
        status_code: int,
        *,
        idempotent: bool,
        extra_retryable: set[int] | None,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        _classify_google_status(
            status_code,
            detail=detail,
            response_headers=response_headers,
            idempotent=idempotent,
            extra_retryable=extra_retryable,
        )


def _family_capabilities(
    model_id: str, methods: frozenset[str], raw: Mapping[str, Any]
) -> Capabilities | None:
    """Map one listing entry to the capabilities of the vBot task it serves.

    The listing names the API method of each Model but no modalities, so the
    method and Google's id families decide the task. ``None`` skips the entry.
    """

    if "embedContent" in methods:
        return _embedding_capabilities()
    if "createDecision" in methods:
        return _decision_capabilities()
    # The listing omits methods for Live 1 and Live Duplex 1. Only Live 1
    # also serves BidiGenerateContent (aistudio.google.com/docs/models/gemini-live-1).
    if "bidiGenerateContent" in methods or (model_id == "gemini-live-1" and not methods):
        if _LIVE_VOICE.search(model_id) and not _LIVE_OTHER.search(model_id):
            return _live_voice_capabilities(model_id)
        return None
    if "generateContent" not in methods or _INTERACTIONS_ONLY.search(model_id):
        return None
    if _TTS.search(model_id):
        return _speech_synthesis_capabilities(model_id)
    if _TRANSCRIBE.search(model_id):
        return _transcription_capabilities()
    if _IMAGE.search(model_id):
        return _image_generation_capabilities(model_id)
    if _MUSIC.search(model_id):
        return _music_capabilities(model_id)
    if _VIDEO.search(model_id):
        return _video_capabilities(model_id)
    return _chat_capabilities(raw)


def _output_limit(capabilities: Capabilities, raw: Mapping[str, Any]) -> int | None:
    """Return the text output ceiling; vector and judgment outputs have none."""

    if {"embeddings", "decisions"} & set(capabilities.output_modalities):
        return None
    return _parse_optional_int(raw.get("outputTokenLimit"))


def _chat_capabilities(raw: Mapping[str, Any]) -> Capabilities:
    thinking = raw.get("thinking")
    return Capabilities(
        vision=False,
        tools=True,
        json_mode=True,
        reasoning=ReasoningCapabilities(supported=thinking if isinstance(thinking, bool) else None),
        input_modalities=("text",),
        output_modalities=("text",),
    )


def _task_capabilities(
    inputs: tuple[str, ...],
    outputs: tuple[str, ...],
    task_types: tuple[str, ...] = (),
) -> Capabilities:
    return Capabilities(
        vision="image" in inputs,
        tools=False,
        json_mode=False,
        reasoning=ReasoningCapabilities(supported=False),
        input_modalities=inputs,
        output_modalities=outputs,
        task_types=task_types,
    )


def _embedding_capabilities() -> Capabilities:
    # Every Gemini embedding Model shortens its vector with outputDimensionality.
    return text_embedding_capabilities(("dimensions",))


def _decision_capabilities() -> Capabilities:
    """Gemini Decision 1 on ``POST /v1beta/decisions``.

    The listing reports no Decision facts, so the published ones are stated
    here (aistudio.google.com/docs/decisions-api#limits and
    /docs/pricing#gemini-decision, 2026-11-17): only input tokens are billed.
    """

    return Capabilities(
        vision=False,
        tools=False,
        json_mode=False,
        reasoning=ReasoningCapabilities(supported=False),
        input_modalities=("text",),
        output_modalities=("decisions",),
        task_options={
            "decision": {
                "limits": {
                    "max_input_tokens": 262144,
                    "max_questions": 1000,
                    "max_choices": 255,
                    "max_levels": 255,
                },
                "pricing": {"source": "google:decision", "rates": {"input": 0.1, "output": 0}},
            }
        },
    )


def _live_voice_capabilities(model_id: str) -> Capabilities:
    """Gemini Live on ``BidiGenerateContent``: a prebuilt voice and function Tools.

    Declare asynchronous Tools for Models that require them in some or
    all thinking modes (aistudio.google.com/docs/live-api/tools).
    """

    parameters: dict[str, Any] = {
        "voice": {
            "type": "enum",
            "values": [voice.lower() for voice in _TTS_VOICES],
            "default": "kore",
        },
        "backend": {"type": "enum", "values": ["none", "vbot"], "default": "none"},
    }
    facts: dict[str, Any] = {"parameters": parameters}
    extended = bool(_LIVE_EXTENDED_THINKING.search(model_id))
    asynchronous = extended or bool(_LIVE_ASYNC.search(model_id))
    if asynchronous:
        facts["tool_calls"] = "non_blocking"
    if asynchronous or _LIVE_THINKING_LEVELS.search(model_id):
        levels = ["low", "medium", "high"]
        if not extended:
            levels.insert(0, "minimal")
        parameters["thinking_level"] = {"type": "enum", "values": levels, "default": levels[0]}
    return replace(
        _task_capabilities(("text", "audio"), ("text", "audio"), ("live_voice",)),
        task_options={"live_voice": facts},
    )


# Prebuilt voices of every Gemini TTS Model (aistudio.google.com/docs/speech-generation,
# reviewed 2026-11-17). Keep existing lowercase Gemini selections; voice names are not
# case-sensitive (3.8 Flash Lite and 2.5 Flash TTS, live 2026-11-17).
_TTS_VOICES = (
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe",
    "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib",
    "Rasalgethi", "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux", "Pulcherrima",
    "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat",
)  # fmt: skip
# TTS generations before 3.8 take style directions only inside the spoken text:
# gemini-3.1-flash-tts-preview answered ``speech_metadata`` with HTTP 400 "Speech
# metadata is not supported for this model" (live 2026-11-17).
_TTS_WITHOUT_STYLE = re.compile(r"^gemini-(?:2\.5|3\.1)-")
# Language codes ``audioTranscriptionConfig.languageCodes`` accepts
# (aistudio.google.com/docs/transcribe, reviewed 2026-11-17).
_TRANSCRIPTION_LANGUAGES = (
    "af-ZA", "am-ET", "ar-EG", "hy-AM", "as-IN", "az-AZ", "be-BY", "bn-BD", "bn-IN", "bs-BA",
    "bg-BG", "rup-BG", "my-MM", "yue-Hant-HK", "ca-ES", "ceb", "km-KH", "hr-HR", "cs-CZ",
    "da-DK", "nl-NL", "en-GB", "en-IN", "en-US", "et-EE", "fa-IR", "fil-PH", "fi-FI", "fr-FR",
    "gl-ES", "ka-GE", "de-DE", "el-GR", "gu-IN", "ha-NG", "he-IL", "hi-IN", "hu-HU", "is-IS",
    "id-ID", "it-IT", "ja-JP", "jv-ID", "kea-CV", "kn-IN", "kk-KZ", "ko-KR", "ky-KG", "lv-LV",
    "ln-CD", "lt-LT", "mk-MK", "ms-MY", "ml-IN", "mt-MT", "cmn-Hans-CN", "mr-IN", "mn-MN",
    "ne-NP", "nb-NO", "or-IN", "pl-PL", "pt-BR", "pt-PT", "pa-IN", "pa-Guru-IN", "ro-RO",
    "ru-RU", "sr-RS", "sd-Arab-IN", "sk-SK", "sl-SI", "es-419", "es-US", "sw-KE", "sv-SE",
    "tg-TJ", "te-IN", "th-TH", "tr-TR", "uk-UA", "uz-UZ", "vi-VN",
)  # fmt: skip


def _speech_synthesis_capabilities(model_id: str) -> Capabilities:
    """Gemini TTS on ``generateContent``: a prebuilt voice, and a style on 3.8+."""

    parameters: dict[str, Any] = {"voice": {"type": "string", "default": "kore"}}
    if not _TTS_WITHOUT_STYLE.search(model_id):
        parameters["style"] = {"type": "string"}
    return replace(
        _task_capabilities(("text",), ("speech",)),
        supported_parameters=tuple(parameters),
        supported_voices=tuple(voice.lower() for voice in _TTS_VOICES),
        task_options={"text_to_speech": {"parameters": parameters}},
    )


def _transcription_capabilities() -> Capabilities:
    """Gemini Transcribe and its ``audioTranscriptionConfig`` controls."""

    parameters: dict[str, Any] = {
        "language": {
            "type": "enum",
            "values": ["auto", *_TRANSCRIPTION_LANGUAGES],
            "default": "auto",
        },
        "mode": {"type": "enum", "values": ["verbatim", "smart"], "default": "verbatim"},
        "context_bias": {"type": "string"},
        "word_timestamps": {"type": "boolean", "default": False},
        "diarize": {"type": "boolean", "default": False},
    }
    return replace(
        _task_capabilities(("audio",), ("transcription",)),
        supported_parameters=tuple(parameters),
        task_options={"speech_to_text": {"parameters": parameters}},
    )


def _image_generation_capabilities(model_id: str) -> Capabilities:
    """Nano Banana on ``generateContent``, with the image controls its family documents."""

    capabilities = _task_capabilities(("text", "image"), ("text", "image"), ("image_generation",))
    for pattern, family in _IMAGE_FAMILIES:
        if pattern.search(model_id):
            parameters: dict[str, Any] = {
                name: {"type": "enum", "values": list(values)}
                for name, values in family.items()
                if isinstance(values, tuple)
            }
            maximum = family.get("max_references")
            if isinstance(maximum, int):
                parameters["input_references"] = {"max": maximum}
            return replace(
                capabilities,
                task_options={"image_generation": {"parameters": parameters}},
            )
    return capabilities


# Nano Banana image controls per family, from Google's image generation guide
# and Model pages (read 2026-11-17): ``imageConfig.aspectRatio`` and
# ``imageSize`` values, the thinking levels callers may choose, and the
# documented number of reference images. Other image ids get no facts.
_STANDARD_ASPECT_RATIOS = (
    "1:1",
    "2:3",
    "3:2",
    "3:4",
    "4:3",
    "4:5",
    "5:4",
    "9:16",
    "16:9",
    "21:9",
)
_EXTREME_ASPECT_RATIOS = ("1:4", "4:1", "1:8", "8:1")
_IMAGE_FAMILIES: tuple[tuple[re.Pattern[str], Mapping[str, tuple[str, ...] | int]], ...] = (
    (
        re.compile(r"^gemini-nano-banana-2\.1(?:-|$)"),
        {
            "aspect_ratio": _STANDARD_ASPECT_RATIOS + _EXTREME_ASPECT_RATIOS,
            "resolution": ("1K", "2K", "4K"),
            "thinking_level": ("minimal", "medium", "high"),
            "max_references": 14,
        },
    ),
    (
        # 1K only, so no resolution choice; no documented reference maximum.
        re.compile(r"^gemini-3\.1-flash-lite-image(?:-|$)"),
        {"aspect_ratio": _STANDARD_ASPECT_RATIOS, "thinking_level": ("minimal", "high")},
    ),
    (
        re.compile(r"^gemini-3\.1-flash-image(?:-|$)"),
        {
            "aspect_ratio": _STANDARD_ASPECT_RATIOS + _EXTREME_ASPECT_RATIOS,
            "resolution": ("512", "1K", "2K", "4K"),
            "thinking_level": ("minimal", "high"),
            "max_references": 14,
        },
    ),
    (
        # Thinking is always on and has no level control.
        re.compile(r"^(?:gemini-3-pro-image|nano-banana-pro)(?:-|$)"),
        {
            "aspect_ratio": _STANDARD_ASPECT_RATIOS,
            "resolution": ("1K", "2K", "4K"),
            "max_references": 14,
        },
    ),
    (
        # One size only; Google: "works best with up to 3 images as input".
        re.compile(r"^gemini-2\.5-flash-image(?:-|$)"),
        {"aspect_ratio": _STANDARD_ASPECT_RATIOS, "max_references": 3},
    ),
)


def _music_capabilities(model_id: str) -> Capabilities:
    """Lyria: text and up to 10 images in, one track with lyrics text out.

    Google documents a WAV choice beside the default MP3 only for Lyria 3.5
    (``generationConfig.responseFormat.audio``; Lyria guide, read 2026-11-17).
    """

    capabilities = _task_capabilities(
        ("text", "image"), ("text", "audio"), ("music_generation", "audio_generation")
    )
    if not _MUSIC_WAV.search(model_id):
        return capabilities
    return replace(
        capabilities,
        task_options={
            "music_generation": {
                "parameters": {"response_format": {"type": "enum", "values": ["mp3", "wav"]}}
            }
        },
    )


# Omni generations limited to 10-second clips: 1.1 Flash and the shut-down
# preview, which Google now serves as 1.1 Flash (its quota errors name
# ``gemini-omni-1.1-flash``, live 2026-11-17).
_VIDEO_TEN_SECONDS = re.compile(r"^gemini-omni-(?:1\.1-|flash-preview)")


def _video_capabilities(model_id: str) -> Capabilities:
    """Gemini Omni Flash on the Interactions API, with its ``response_format`` controls.

    Durations are whole seconds from 3 to 15 (1.1 Flash: 3 to 10), aspect
    ratios 16:9 and 9:16, resolutions 360p to 4k; up to two images become the
    first and last frame (Omni guide and Model page, read 2026-11-17). Omni
    also edits uploaded videos, which vBot does not send.
    """

    longest = 10 if _VIDEO_TEN_SECONDS.search(model_id) else 15
    return replace(
        _task_capabilities(("text", "image", "video"), ("text", "video"), ("video_generation",)),
        task_options={
            "video_generation": {
                "parameters": {
                    "duration": {
                        "type": "enum",
                        "values": [str(seconds) for seconds in range(3, longest + 1)],
                    },
                    "aspect_ratio": {"type": "enum", "values": ["16:9", "9:16"]},
                    "resolution": {"type": "enum", "values": ["360p", "720p", "1080p", "4k"]},
                },
                "frame_images": ["first_frame", "last_frame"],
            }
        },
    )


def _classify_google_status(
    status_code: int,
    *,
    detail: str,
    response_headers: httpx.Headers,
    idempotent: bool = False,
    extra_retryable: set[int] | None = None,
) -> None:
    """Apply Google's error semantics on top of the shared status policy."""

    if status_code < 400:
        return
    error = _google_error(detail)
    if status_code == 400 and (
        _error_reason(error) == "API_KEY_INVALID" or _API_KEY_REJECTED.search(detail)
    ):
        rejected = ProviderAuthError(f"Google AI Studio rejected the API key: {detail}")
        rejected.status_code = status_code
        raise rejected
    if status_code == 429:
        if _quota_exhausted(error, detail):
            exhausted = ProviderError(
                f"Google AI Studio quota exhausted for this Model: {detail}", retryable=False
            )
            exhausted.fallback_scope = "connection"
            exhausted.status_code = status_code
            raise exhausted
        # Live setup closes can carry only the message, without a JSON envelope.
        delay = _retry_delay_seconds(error or {"message": detail})
        if delay is not None and "retry-after" not in response_headers:
            response_headers = httpx.Headers({**response_headers, "retry-after": delay})
    classify_http_status(
        status_code,
        idempotent=idempotent,
        extra_retryable=extra_retryable,
        detail=detail,
        response_headers=response_headers,
    )


def _google_error(detail: str) -> Mapping[str, Any]:
    """Return the ``error`` object of a Google error body inside ``detail``.

    The Interactions API wraps some errors in a one-element array
    (``[{"error": {...}}]`` for an invalid key, live 2026-11-17).
    """

    starts = [index for index in (detail.find("{"), detail.find("[")) if index >= 0]
    if not starts:
        return {}
    try:
        body = json.loads(detail[min(starts) :])
    except ValueError, RecursionError:
        return {}
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, Mapping):
        error = body.get("error", body)
        if isinstance(error, Mapping):
            return error
    return {}


def _details(error: Mapping[str, Any], type_suffix: str) -> list[Mapping[str, Any]]:
    details = error.get("details")
    if not isinstance(details, list):
        return []
    return [
        item
        for item in details
        if isinstance(item, Mapping) and str(item.get("@type", "")).endswith(type_suffix)
    ]


def _error_reason(error: Mapping[str, Any]) -> str | None:
    for info in _details(error, "google.rpc.ErrorInfo"):
        reason = info.get("reason")
        if isinstance(reason, str):
            return reason
    return None


def _quota_exhausted(error: Mapping[str, Any], detail: str) -> bool:
    """Whether retrying cannot succeed soon: a zero limit or a daily quota.

    Gemini RPC errors name a zero limit in the message (``limit: 0,``; the
    Interactions API writes ``limit: 0 input tokens per minute``) and a daily
    quota in ``QuotaFailure``; the Interactions API reports a daily quota as
    the string code ``quota_exceeded``.
    """

    if _ZERO_LIMIT.search(detail) or error.get("code") == "quota_exceeded":
        return True
    for failure in _details(error, "google.rpc.QuotaFailure"):
        violations = failure.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if isinstance(violation, Mapping) and "PerDay" in str(violation.get("quotaId", "")):
                return True
    return False


def _retry_delay_seconds(error: Mapping[str, Any]) -> str | None:
    for info in _details(error, "google.rpc.RetryInfo"):
        delay = info.get("retryDelay")
        if isinstance(delay, str) and (match := _RETRY_DELAY.match(delay)):
            return str(float(match.group(1)))
    message = error.get("message")
    if isinstance(message, str) and (match := _RETRY_IN.search(message)):
        return str(float(match.group(1)))
    return None
