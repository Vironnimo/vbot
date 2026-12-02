"""Media options."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from core.model_tasks._option_types import (
    OPENAI_TTS_FORMAT_CHOICES,
    OPENAI_TTS_VOICES,
    OPENROUTER_TTS_FORMAT_CHOICES,
    PROVIDER_DEFAULT_CHOICE_LABEL,
    STT_RESPONSE_FORMAT_CHOICES,
    TaskModelOptionChoice,
    TaskModelOptionField,
    _parameter_is_supported,
    _string_values,
    _task_options,
    _to_choices,
)
from core.model_tasks.constants import (
    TASK_MUSIC_GENERATION,
    TASK_SPEECH_TO_TEXT,
    TASK_TEXT_TO_SPEECH,
    TASK_VIDEO_GENERATION,
)
from core.models import Model


def _text_to_speech_fields(
    provider_id: str,
    model: Model | None,
) -> tuple[TaskModelOptionField, ...]:
    if catalog_fields := _speech_catalog_fields(TASK_TEXT_TO_SPEECH, provider_id, model):
        return catalog_fields
    format_choices = (
        OPENAI_TTS_FORMAT_CHOICES if provider_id == "openai" else OPENROUTER_TTS_FORMAT_CHOICES
    )
    fields: list[TaskModelOptionField] = [
        _tts_voice_field(model, provider_id),
        TaskModelOptionField(
            name="response_format",
            type="select",
            label="Format",
            default="mp3",
            options=_to_choices(format_choices),
        ),
        TaskModelOptionField(
            name="speed",
            type="number",
            label="Speed",
            default=1.0,
            min_value=0.25,
            max_value=4.0,
            step=0.05,
        ),
    ]
    if provider_id == "mistral":
        # Without Model facts expose only the endpoint's conservative MP3 default.
        return (fields[0], replace(fields[1], options=_to_choices((("mp3", "MP3"),))))
    # ``instructions`` is model-specific — only OpenAI's ``gpt-4o-mini-tts``
    # advertises support for it. The override file flags it in
    # ``supported_parameters``; we surface it exactly when present.
    if model is not None and "instructions" in model.capabilities.supported_parameters:
        fields.append(
            TaskModelOptionField(
                name="instructions",
                type="textarea",
                label="Instructions",
                default="",
                description="Optional speaking style instructions for the selected model.",
            )
        )
    return tuple(fields)


def _tts_voice_field(model: Model | None, provider_id: str) -> TaskModelOptionField:
    """Build the TTS ``voice`` field.

    The shape depends on what we know about the model:

    * ``model.capabilities.supported_voices`` non-empty → ``select`` with
      those voices (the only authoritative list — published by the
      provider per model). Its default is the catalog's ``voice`` default
      when that voice is listed. OpenRouter falls back to the first listed
      voice when the dedicated speech catalog is unavailable.
    * Otherwise, ``provider_id == "openai"`` → ``select`` with the OpenAI
      canonical voice list (kokoro, gemini-tts, voxtral, … may also
      accept these names, but we do not invent them as a default).
    * Mistral defaults to its supported ``gb_jane_neutral`` preset, including
      when voice discovery is unavailable and the field stays free text.
    * Otherwise → ``text`` field with no default. The model is unknown
      to us and the user is expected to provide a voice id the provider
      accepts; this replaces the previous bug that always sent the
      OpenAI list to every provider.
    """

    if model is not None and model.capabilities.supported_voices:
        catalog_voice = _task_options(model, TASK_TEXT_TO_SPEECH).get("parameters")
        catalog_default = (
            catalog_voice.get("voice", {}).get("default")
            if isinstance(catalog_voice, Mapping)
            else None
        )
        choices = tuple(
            TaskModelOptionChoice(value=voice_id, label=voice_id)
            for voice_id in model.capabilities.supported_voices
        )
        default_voice = None
        if catalog_default in model.capabilities.supported_voices:
            default_voice = catalog_default
        elif provider_id == "openrouter":
            default_voice = choices[0].value
        elif provider_id == "mistral" and "gb_jane_neutral" in model.capabilities.supported_voices:
            default_voice = "gb_jane_neutral"
        return TaskModelOptionField(
            name="voice",
            type="select",
            label="Voice",
            required=True,
            default=default_voice,
            options=choices,
        )
    if provider_id == "openai":
        return TaskModelOptionField(
            name="voice",
            type="select",
            label="Voice",
            default="alloy",
            required=True,
            options=_to_choices(OPENAI_TTS_VOICES),
        )
    return TaskModelOptionField(
        name="voice",
        type="text",
        label="Voice",
        default="gb_jane_neutral" if provider_id == "mistral" else "",
        description="Voice id supported by the selected model.",
    )


def _speech_to_text_fields(
    provider_id: str,
    model: Model | None,
) -> tuple[TaskModelOptionField, ...]:
    if catalog_fields := _speech_catalog_fields(TASK_SPEECH_TO_TEXT, provider_id, model):
        return catalog_fields
    fields: list[TaskModelOptionField] = [
        TaskModelOptionField(
            name="language",
            type="text",
            label="Language",
            default="auto",
            description="ISO-639-1 code, or auto to let the provider detect it.",
        ),
        TaskModelOptionField(
            name="temperature",
            type="number",
            label="Temperature",
            default=0,
            min_value=0,
            max_value=1,
            step=0.1,
        ),
    ]
    if provider_id not in {"openrouter", "mistral"}:
        fields.insert(
            1,
            TaskModelOptionField(
                name="prompt",
                type="textarea",
                label="Prompt",
                default="",
                description="Optional vocabulary or context bias for the transcription.",
            ),
        )
    if (
        provider_id not in {"openrouter", "mistral"}
        and model is not None
        and "response_format" in model.capabilities.supported_parameters
    ):
        fields.append(
            TaskModelOptionField(
                name="response_format",
                type="select",
                label="Response format",
                default="json",
                options=_to_choices(STT_RESPONSE_FORMAT_CHOICES),
                description="Format the provider returns the transcription in.",
            )
        )
    return tuple(fields)


def _speech_catalog_fields(
    task_type: str, provider_id: str, model: Model | None
) -> tuple[TaskModelOptionField, ...]:
    """Render reported speech parameters; the catalog owns supported choices."""
    parameters = _task_options(model, task_type).get("parameters")
    if not isinstance(parameters, Mapping):
        return ()
    labels = {
        "voice": "Voice",
        "response_format": "Format",
        "speed": "Speed",
        "instructions": "Instructions",
        "style": "Style",
        "language": "Language",
        "mode": "Transcription mode",
        "temperature": "Temperature",
        "context_bias": "Vocabulary and context",
        "timestamp_granularities": "Timestamps",
        "word_timestamps": "Word timestamps",
        "diarize": "Identify speakers",
    }
    descriptions = {
        "style": "How the voice should sound, for example calm and warm.",
        "mode": "Verbatim keeps every spoken word; smart removes fillers and formats the text.",
        "context_bias": "Names or terms to recognize, one entry per line.",
        "word_timestamps": "Return times for each word; uses verbatim mode without vocabulary.",
        "diarize": (
            "Add speaker labels; uses verbatim mode without vocabulary."
            if provider_id == "google"
            else "Add speaker labels using segment timestamps, overriding the timestamp choice."
        ),
    }
    fields: list[TaskModelOptionField] = []
    for name in labels:
        spec = parameters.get(name)
        if not isinstance(spec, Mapping):
            continue
        if name == "voice":
            fields.append(_tts_voice_field(model, provider_id))
            continue
        field = TaskModelOptionField(
            name=name,
            type="text",
            label=labels[name],
            description=descriptions.get(name, ""),
            default=spec.get("default"),
        )
        if spec.get("type") == "enum":
            values = _string_values(spec)
            choices = tuple(
                TaskModelOptionChoice(value=value, label="Automatic" if value == "auto" else value)
                for value in values
            )
            if name == "timestamp_granularities":
                choices = (TaskModelOptionChoice(value="", label="None"), *choices)
                field = replace(field, default="")
            fields.append(replace(field, type="select", options=choices))
        elif spec.get("type") == "boolean":
            fields.append(replace(field, type="boolean"))
        elif spec.get("type") == "range":
            fields.append(
                replace(
                    field,
                    type="number",
                    min_value=spec.get("min"),
                    max_value=spec.get("max"),
                    step=0.1,
                )
            )
        elif spec.get("type") == "string":
            fields.append(
                replace(
                    field,
                    type="textarea"
                    if name in {"context_bias", "instructions", "style"}
                    else "text",
                )
            )
    return tuple(fields)


def _video_generation_fields(
    provider_id: str,
    model: Model | None,
) -> tuple[TaskModelOptionField, ...]:
    if provider_id not in {"openrouter", "google"}:
        return ()
    task_options = _task_options(model, TASK_VIDEO_GENERATION)
    parameters = task_options.get("parameters")
    if not isinstance(parameters, Mapping):
        parameters = {}

    fields: list[TaskModelOptionField] = []
    for name in ("resolution", "aspect_ratio", "size", "duration"):
        if name == "size" and any(
            conflict in parameters for conflict in ("resolution", "aspect_ratio")
        ):
            continue
        values = _string_values(parameters.get(name))
        if len(values) < 2:
            continue
        labels = (
            tuple(TaskModelOptionChoice(value=value, label=f"{value} seconds") for value in values)
            if name == "duration"
            else tuple(TaskModelOptionChoice(value=value, label=value) for value in values)
        )
        fields.append(
            TaskModelOptionField(
                name=name,
                type="select",
                label={
                    "resolution": "Resolution",
                    "aspect_ratio": "Aspect ratio",
                    "size": "Size",
                    "duration": "Duration",
                }[name],
                default="",
                options=(
                    TaskModelOptionChoice(value="", label=PROVIDER_DEFAULT_CHOICE_LABEL),
                    *labels,
                ),
            )
        )
    if _parameter_is_supported(parameters.get("generate_audio")):
        fields.append(
            TaskModelOptionField(
                name="generate_audio",
                type="boolean",
                label="Generate audio",
                default=None,
            )
        )
    if _parameter_is_supported(parameters.get("seed")):
        fields.append(
            TaskModelOptionField(
                name="seed",
                type="number",
                label="Seed",
                default=None,
                step=1,
                description="Reproducible generation seed.",
            )
        )

    passthrough = task_options.get("passthrough_parameters")
    if isinstance(passthrough, list | tuple) and passthrough:
        allowed = ", ".join(str(value) for value in passthrough)
        fields.append(
            TaskModelOptionField(
                name="provider_options",
                type="json",
                label="Provider options",
                default={},
                description=(
                    "Provider-specific options sent as provider.options, keyed by upstream "
                    f"provider slug. Catalog-advertised passthrough keys: {allowed}."
                ),
            )
        )
    return tuple(fields)


def _music_generation_fields(
    provider_id: str,
    model: Model | None,
) -> tuple[TaskModelOptionField, ...]:
    if provider_id == "google":
        return _google_music_fields(model)
    if provider_id != "openrouter":
        return ()
    supported = set(model.capabilities.supported_parameters) if model is not None else set()
    fields: list[TaskModelOptionField] = []
    if not supported or "temperature" in supported:
        fields.append(
            TaskModelOptionField(
                name="temperature",
                type="number",
                label="Temperature",
                default=None,
                min_value=0,
                max_value=2,
                step=0.1,
            )
        )
    if not supported or "top_p" in supported:
        fields.append(
            TaskModelOptionField(
                name="top_p",
                type="number",
                label="Top P",
                default=None,
                min_value=0,
                max_value=1,
                step=0.05,
            )
        )
    if not supported or "seed" in supported:
        fields.append(
            TaskModelOptionField(
                name="seed",
                type="number",
                label="Seed",
                default=None,
                step=1,
                description="Reproducible generation seed.",
            )
        )
    return tuple(fields)


def _google_music_fields(model: Model | None) -> tuple[TaskModelOptionField, ...]:
    """Lyria takes no sampling controls; only a cataloged audio format choice."""

    parameters = _task_options(model, TASK_MUSIC_GENERATION).get("parameters")
    if not isinstance(parameters, Mapping):
        return ()
    values = _string_values(parameters.get("response_format"))
    if len(values) < 2:
        return ()
    return (
        TaskModelOptionField(
            name="response_format",
            type="select",
            label="Format",
            default="",
            options=(
                TaskModelOptionChoice(value="", label=PROVIDER_DEFAULT_CHOICE_LABEL),
                *(TaskModelOptionChoice(value=value, label=value.upper()) for value in values),
            ),
            description="Audio format of the generated track.",
        ),
    )
