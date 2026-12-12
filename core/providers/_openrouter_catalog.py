"""Openrouter catalog."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal, DecimalException
from typing import Any

from core.models.models import (
    MODEL_TASK_ORDER,
    REASONING_CONTROL_LEVELS,
    Capabilities,
    Model,
    ReasoningCapabilities,
    derive_model_task_types,
)
from core.models.pricing import TokenPricing, nonnegative_amount
from core.providers.reasoning import THINKING_EFFORT_ORDER

# OpenRouter prices are USD per token; the Model DB stores USD per million.
_TOKENS_PER_MILLION = Decimal(1_000_000)


def _normalize_task_parameters(raw_parameters: Any) -> dict[str, Any]:
    """Project a media API's typed parameter schema to plain JSON data.

    Known spec shapes are validated strictly (an ``enum`` needs a string list,
    a ``range`` numeric bounds); an unknown spec ``type`` is kept verbatim so
    a feed extension survives the projection and only the render layer needs
    to learn it. Shapeless entries are dropped.
    """

    if not isinstance(raw_parameters, Mapping):
        return {}
    parameters: dict[str, Any] = {}
    for name, spec in raw_parameters.items():
        if not isinstance(name, str) or not name or not isinstance(spec, Mapping):
            continue
        spec_type = spec.get("type")
        if not isinstance(spec_type, str) or not spec_type:
            continue
        if spec_type == "enum":
            values = spec.get("values")
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                continue
            parameters[name] = {"type": "enum", "values": list(values)}
        elif spec_type == "range":
            minimum = spec.get("min")
            maximum = spec.get("max")
            if not isinstance(minimum, int | float) or not isinstance(maximum, int | float):
                continue
            parameters[name] = {"type": "range", "min": minimum, "max": maximum}
        elif spec_type == "boolean":
            parameters[name] = {"type": "boolean"}
        else:
            parameters[name] = {str(key): value for key, value in spec.items()}
    return parameters


def _passthrough_from_detail(detail: Any) -> dict[str, list[str]]:
    """Collect per-provider passthrough keys from an endpoint-detail response.

    Multiple endpoints of the same upstream provider merge their key lists
    (union, sorted) so the projection is deterministic regardless of endpoint
    ordering.
    """

    if not isinstance(detail, Mapping):
        return {}
    endpoints = detail.get("endpoints")
    if not isinstance(endpoints, list):
        return {}
    passthrough: dict[str, set[str]] = {}
    for endpoint in endpoints:
        if not isinstance(endpoint, Mapping):
            continue
        slug = endpoint.get("provider_slug")
        keys = endpoint.get("allowed_passthrough_parameters")
        if not isinstance(slug, str) or not slug or not isinstance(keys, list):
            continue
        valid_keys = {key for key in keys if isinstance(key, str) and key}
        if valid_keys:
            passthrough.setdefault(slug, set()).update(valid_keys)
    return {slug: sorted(keys) for slug, keys in sorted(passthrough.items())}


def _openrouter_task_types(
    raw: Mapping[str, Any],
    input_modalities: list[str],
    output_modalities: list[str],
) -> tuple[str, ...]:
    """Derive OpenRouter tasks, conservatively separating music from audio.

    OpenRouter currently exposes Music and conversational Audio models through
    the same ``output_modalities=audio`` filter and publishes no explicit Music
    task tag. Its Music models have a distinct capability signature: text plus
    optional image input, audio output, and no audio input. Keeping this rule in
    the provider normalizer avoids misclassifying GPT Audio as Music while the
    provider feed lacks a first-class semantic tag.
    """

    tasks = set(derive_model_task_types(input_modalities, output_modalities))
    inputs = set(input_modalities)
    outputs = set(output_modalities)
    architecture = raw.get("architecture")
    modality = architecture.get("modality") if isinstance(architecture, Mapping) else None
    if (
        modality == "text+image->text+audio"
        and inputs == {"text", "image"}
        and {"text", "audio"}.issubset(outputs)
    ):
        tasks.add("music_generation")
    return tuple(task for task in MODEL_TASK_ORDER if task in tasks)


def _speech_catalog_model(entry: Mapping[str, Any], model: Model) -> Model:
    """Enrich a listed speech Model with the speech endpoint's own wire values."""
    modalities = entry.get("output_modalities")
    if not isinstance(modalities, list):
        return model
    for item in modalities:
        if not isinstance(item, Mapping) or item.get("type") != "speech":
            continue
        specs = item.get("supported_parameters")
        if not isinstance(specs, Mapping):
            continue
        parameters: dict[str, Any] = {}
        voices = model.capabilities.supported_voices
        voice = specs.get("voice")
        if isinstance(voice, Mapping):
            listed = _read_optional_string_list(voice, "values")
            if listed:
                voices = tuple(listed)
            parameters["voice"] = {"type": "string"}
            if voices:
                parameters["voice"]["default"] = voices[0]

        formats = specs.get("response_format")
        if isinstance(formats, Mapping) and (
            values := _read_optional_string_list(formats, "values")
        ):
            parameters["response_format"] = {
                "type": "enum",
                "values": values,
                "default": "mp3" if "mp3" in values else values[0],
            }
        speed = specs.get("speed")
        if isinstance(speed, Mapping) and speed.get("type") == "range":
            parameters.update(_normalize_task_parameters({"speed": speed}))
        if parameters:
            return replace(
                model,
                capabilities=replace(
                    model.capabilities,
                    supported_voices=voices,
                    task_options={
                        **model.capabilities.task_options,
                        "text_to_speech": {"parameters": parameters},
                    },
                ),
            )
    return model


def _normalize_video_options(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Project OpenRouter's dedicated video catalog to typed task options."""

    parameters: dict[str, Any] = {}
    enum_fields = (
        ("resolution", "supported_resolutions"),
        ("aspect_ratio", "supported_aspect_ratios"),
        ("size", "supported_sizes"),
    )
    for name, source_name in enum_fields:
        values = _read_optional_string_list(entry, source_name)
        if values:
            parameters[name] = {"type": "enum", "values": values}

    durations = entry.get("supported_durations")
    if isinstance(durations, list):
        values = [str(value) for value in durations if isinstance(value, int) and value > 0]
        if values:
            parameters["duration"] = {"type": "enum", "values": values}
    if entry.get("generate_audio") is True:
        parameters["generate_audio"] = {"type": "boolean"}
    if entry.get("seed") is True:
        parameters["seed"] = {"type": "boolean"}

    options: dict[str, Any] = {}
    if parameters:
        options["parameters"] = parameters
    frame_images = _read_optional_string_list(entry, "supported_frame_images")
    supported_frames = [
        frame_type for frame_type in frame_images if frame_type in {"first_frame", "last_frame"}
    ]
    if supported_frames:
        options["frame_images"] = supported_frames
    passthrough = _read_optional_string_list(entry, "allowed_passthrough_parameters")
    if passthrough:
        options["passthrough_parameters"] = passthrough
    return options


def _image_catalog_model(entry: Mapping[str, Any], image_options: dict[str, Any]) -> Model:
    """Build a minimal ``Model`` for an image-API-only catalog entry.

    The image API publishes no context window, no chat parameters, and no
    reasoning facts — the entry exists so the model appears as an
    image-generation target with its typed option schema; chat-facing
    capabilities honestly stay off/unknown.
    """

    raw_architecture = entry.get("architecture")
    architecture = raw_architecture if isinstance(raw_architecture, Mapping) else {}
    input_modalities = _read_optional_string_list(architecture, "input_modalities") or ["text"]
    output_modalities = _read_optional_string_list(architecture, "output_modalities") or ["image"]
    name = entry.get("name")
    task_options = {"image_generation": image_options} if image_options else {}
    return Model(
        model_id=str(entry["id"]),
        name=name if isinstance(name, str) and name else str(entry["id"]),
        capabilities=Capabilities(
            vision="image" in input_modalities,
            tools=False,
            json_mode=False,
            reasoning=ReasoningCapabilities(supported=False),
            input_modalities=tuple(input_modalities),
            output_modalities=tuple(output_modalities),
            task_options=task_options,
        ),
        context_window=None,
        max_output_tokens=None,
    )


def _video_catalog_model(entry: Mapping[str, Any], video_options: dict[str, Any]) -> Model:
    """Build a minimal ``Model`` for a video-API-only catalog entry."""

    name = entry.get("name")
    task_options = {"video_generation": video_options} if video_options else {}
    return Model(
        model_id=str(entry["id"]),
        name=name if isinstance(name, str) and name else str(entry["id"]),
        capabilities=Capabilities(
            vision=False,
            tools=False,
            json_mode=False,
            reasoning=ReasoningCapabilities(supported=False),
            input_modalities=("text",),
            output_modalities=("video",),
            task_options=task_options,
        ),
        context_window=None,
        max_output_tokens=None,
    )


def _task_catalog_pricing(
    model_id: str, raw: Mapping[str, Any], output_modalities: list[str]
) -> TokenPricing | None:
    """Project native embedding/Decision prices; chat retains models.dev prices.

    The catalog reports USD per token, including explicit free rates. Unknown,
    variable (negative), malformed or non-finite rates stay unknown individually.
    """

    if not {"embeddings", "decisions"}.intersection(output_modalities):
        return None
    pricing = raw.get("pricing")
    if not isinstance(pricing, Mapping):
        return None
    rates: dict[str, float] = {}
    for source_key, rate_key in (
        ("prompt", "input"),
        ("completion", "output"),
        ("input_cache_read", "cache_read"),
        ("input_cache_write", "cache_write"),
    ):
        value = pricing.get(source_key)
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            continue
        try:
            per_token = Decimal(str(value))
            if not per_token.is_finite() or per_token < 0:
                continue
            amount = nonnegative_amount(float(per_token * _TOKENS_PER_MILLION))
        except DecimalException, OverflowError:
            continue
        if amount is not None:
            rates[rate_key] = amount
    return TokenPricing.from_cost(rates, source=f"openrouter:{model_id}")


def _openrouter_reasoning(
    supported_parameters: Sequence[str], reasoning: Any
) -> ReasoningCapabilities:
    """Prefer the gateway's effort ladder when it names usable active levels."""

    supported = "reasoning" in supported_parameters or "include_reasoning" in supported_parameters
    if not supported or not isinstance(reasoning, Mapping):
        return ReasoningCapabilities(supported=supported)

    mandatory = reasoning.get("mandatory") is True
    # Explicit null admits every gateway effort. A missing key says nothing.
    efforts = (
        THINKING_EFFORT_ORDER
        if "supported_efforts" in reasoning and reasoning["supported_efforts"] is None
        else _read_optional_string_list(reasoning, "supported_efforts")
    )
    levels = tuple(
        level
        for level in THINKING_EFFORT_ORDER
        if level in efforts and not (mandatory and level == "none")
    )
    if not levels or levels == ("none",):
        # Leave the control open for models.dev or wire defaults.
        return ReasoningCapabilities(supported=True, mandatory=mandatory)
    return ReasoningCapabilities(
        supported=True, mandatory=mandatory, control=REASONING_CONTROL_LEVELS, levels=levels
    )


def _openrouter_runtime_metadata(architecture: Mapping[str, Any]) -> Mapping[str, Any]:
    metadata: dict[str, Any] = {}
    modality = architecture.get("modality")
    if isinstance(modality, str) and modality:
        metadata["modality"] = modality
    return {"openrouter": metadata} if metadata else {}


def _read_optional_string_list(data: Mapping[str, Any], key: str) -> list[str]:
    """Read an optional list-of-strings field, returning ``[]`` when absent or malformed.

    Used for OpenRouter fields that are present-but-empty on most models (such as
    ``supported_voices`` on non-TTS models) where a missing or wrong-shaped value
    is a normal "not applicable" signal rather than a hard schema error.
    """

    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return []
    return value
