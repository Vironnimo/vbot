"""Chat Completions catalog value parsing and capability projection."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers._chat_completions_constants import (
    CONTEXT_WINDOW_KEYS,
    JSON_MODE_PARAMETER_NAMES,
    MAX_OUTPUT_TOKEN_KEYS,
    REASONING_PARAMETER_NAMES,
)

INPUT_MODALITY_KEYS = ("input_modalities", "inputModalities", "modalities")
OUTPUT_MODALITY_KEYS = ("output_modalities", "outputModalities")


def _read_optional_mapping(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    if isinstance(value, dict):
        return value
    return {}


def _read_mapping(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"Expected '{key}' to be an object")
    return value


def _read_non_empty_string(data: Mapping[str, Any], key: str) -> str:
    value = _read_string(data, key)
    if not value:
        raise ValueError(f"Expected '{key}' to be a non-empty string")
    return value


def _read_optional_non_empty_string(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _read_string(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Expected '{key}' to be a string")
    return value


def _read_string_list(data: Mapping[str, Any], key: str) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Expected '{key}' to be a list of strings")
    return value


def _read_optional_string_set(data: Mapping[str, Any], key: str) -> set[str]:
    value = data.get(key)
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def _read_first_optional_string_tuple(
    metadata_sources: tuple[Mapping[str, Any], ...],
    keys: tuple[str, ...],
) -> tuple[str, ...]:
    for source in metadata_sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                return tuple(value)
    return ()


def _read_first_optional_int(data: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = data.get(key)
        parsed_value = _parse_optional_int(value)
        if parsed_value is not None and parsed_value > 0:
            return parsed_value
    return None


def _parse_optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _has_image_modality(raw: Mapping[str, Any], architecture: Mapping[str, Any]) -> bool:
    return _modalities_include_image(raw) or _modalities_include_image(architecture)


def _modalities_include_image(data: Mapping[str, Any]) -> bool:
    for key in INPUT_MODALITY_KEYS:
        value = data.get(key)
        if isinstance(value, list) and any(_modality_is_image(item) for item in value):
            return True
    return False


def _modality_is_image(value: Any) -> bool:
    if isinstance(value, str):
        return "image" in value.lower()
    if isinstance(value, dict):
        return any(_modality_is_image(item) for item in value.values())
    return False


def _read_tools_flag(*metadata_sources: Mapping[str, Any]) -> bool | None:
    return _read_first_optional_bool(
        metadata_sources,
        ("supports_tools", "tools", "tool_calls", "function_calling"),
    )


def _read_json_flag(
    raw: Mapping[str, Any],
    top_provider: Mapping[str, Any],
    architecture: Mapping[str, Any],
    supported_parameters: set[str],
) -> bool | None:
    if supported_parameters & JSON_MODE_PARAMETER_NAMES:
        return True
    return _read_first_optional_bool(
        (raw, top_provider, architecture),
        (
            "supports_json_mode",
            "json_mode",
            "supports_structured_outputs",
            "structured_outputs",
        ),
    )


class _ChatListing:
    """The same optional facts drive normalization and sparse-catalog carry-forward."""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        architecture = self.architecture = _read_optional_mapping(raw, "architecture")
        top_provider = self.top_provider = _read_optional_mapping(raw, "top_provider")
        self.name = _read_optional_non_empty_string(raw, "name")
        self.parameters = _read_optional_string_set(raw, "supported_parameters")
        self.tools = _read_tools_flag(raw, top_provider, architecture)
        self.json_mode = _read_json_flag(raw, top_provider, architecture, self.parameters)
        self.inputs = _read_first_optional_string_tuple((architecture, raw), INPUT_MODALITY_KEYS)
        self.outputs = _read_first_optional_string_tuple((architecture, raw), OUTPUT_MODALITY_KEYS)
        self.vision = _has_image_modality(raw, architecture)


def normalize_chat_model(raw: Mapping[str, Any]) -> Model:
    listing = _ChatListing(raw)
    model_id = _read_non_empty_string(raw, "id")
    return Model(
        model_id=model_id,
        name=listing.name or model_id,
        capabilities=Capabilities(
            vision=listing.vision,
            tools=listing.tools is not False,
            json_mode=listing.json_mode is True,
            reasoning=ReasoningCapabilities(
                supported=_supports_reasoning(
                    raw, listing.top_provider, listing.architecture, listing.parameters
                ),
            ),
            input_modalities=listing.inputs,
            output_modalities=listing.outputs or ("text",),
            supported_parameters=tuple(listing.parameters),
        ),
        # A window-less endpoint leaves the fact unknown. The read-side
        # default chain (resolve_context_window) fills the gap at use time.
        context_window=_read_first_optional_int(raw, CONTEXT_WINDOW_KEYS)
        or _read_first_optional_int(listing.architecture, CONTEXT_WINDOW_KEYS),
        max_output_tokens=_read_first_optional_int(listing.top_provider, MAX_OUTPUT_TOKEN_KEYS)
        or _read_first_optional_int(raw, MAX_OUTPUT_TOKEN_KEYS)
        or _read_first_optional_int(listing.architecture, MAX_OUTPUT_TOKEN_KEYS),
    )


def reported_chat_fields(raw: Mapping[str, Any], model: Model) -> frozenset[str]:
    """Distinguish reported facts from the compatible normalizer's defaults."""
    listing = _ChatListing(raw)
    fields = set()
    if listing.name:
        fields.add("name")
    if model.context_window is not None:
        fields.add("context_window")
    if model.max_output_tokens is not None:
        fields.add("max_output_tokens")
    if listing.tools is not None:
        fields.add("tools")
    if listing.json_mode is not None:
        fields.add("json_mode")
    if model.capabilities.reasoning.supported is not None:
        fields.add("reasoning")
    if isinstance(raw.get("supported_parameters"), list):
        fields.add("supported_parameters")
    if listing.inputs or listing.vision:
        fields.update(("input_modalities", "vision", "task_types"))
    if listing.outputs:
        fields.update(("output_modalities", "task_types"))
    return frozenset(fields)


def _supports_reasoning(
    raw: Mapping[str, Any],
    top_provider: Mapping[str, Any],
    architecture: Mapping[str, Any],
    supported_parameters: set[str],
) -> bool | None:
    """Return the listing's reasoning support: ``None`` when it says nothing.

    A listing without any reasoning signal leaves support unknown, so file
    defaults, models.dev and wire rules still decide; only an explicit ``false``
    marks the Model as not reasoning.
    """

    flags = (
        _read_reasoning_flag(raw),
        _read_reasoning_flag(architecture),
        _read_first_optional_bool(
            (raw, top_provider, architecture),
            ("supports_reasoning", "reasoning_supported"),
        ),
    )
    if (
        supported_parameters & REASONING_PARAMETER_NAMES
        or True in flags
        or _has_non_empty_list(raw, "reasoning_efforts")
        or _has_non_empty_list(raw, "reasoningEfforts")
    ):
        return True
    return False if False in flags else None


def _read_reasoning_flag(data: Mapping[str, Any]) -> bool | None:
    reasoning = data.get("reasoning")
    if isinstance(reasoning, dict) and isinstance(reasoning.get("supported"), bool):
        return bool(reasoning["supported"])
    return None


def _read_first_optional_bool(
    metadata_sources: tuple[Mapping[str, Any], ...], keys: tuple[str, ...]
) -> bool | None:
    for source in metadata_sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, bool):
                return value
    return None


def _has_non_empty_list(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key)
    return isinstance(value, list) and len(value) > 0
