"""Ollama catalog."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from core.models.models import (
    REASONING_CONTROL_LEVELS,
    REASONING_CONTROL_ON_OFF,
    Capabilities,
    Model,
    ReasoningCapabilities,
    text_embedding_capabilities,
)
from core.providers._ollama_constants import (
    _CAPABILITY_COMPLETION,
    _CAPABILITY_DECISION,
    _CAPABILITY_EMBEDDING,
    _CAPABILITY_THINKING,
    _CAPABILITY_TOOLS,
    _CAPABILITY_VISION,
    OLLAMA_GPT_OSS_EFFORTS,
)
from core.providers.reasoning import THINKING_EFFORT_RANKS


def _enrich_from_show(model: Model, show_response: Mapping[str, Any]) -> Model:
    """Return *model* enriched with capabilities and window from ``/api/show``."""

    # A partial detail response cannot erase facts from the same refresh's
    # /api/tags listing. Thinking controls are independent of capability names.
    names = _capability_names(show_response.get("capabilities"))
    capabilities = _ollama_capabilities(model.model_id, names) if names else model.capabilities
    if "chat" in capabilities.task_types:
        reported = _reported_thinking(show_response.get("thinking"))
        if reported is not None:
            capabilities = replace(capabilities, reasoning=reported)
        elif capabilities.reasoning.supported and model.capabilities.reasoning.control:
            capabilities = replace(capabilities, reasoning=model.capabilities.reasoning)
    return replace(
        model,
        capabilities=capabilities,
        context_window=_context_window_from_show(show_response) or model.context_window,
    )


def _capability_names(raw_capabilities: Any) -> set[str]:
    """Return the capability names of an ``/api/tags`` or ``/api/show`` entry."""

    if not isinstance(raw_capabilities, list):
        return set()
    return {name for name in raw_capabilities if isinstance(name, str) and name.strip()}


def _ollama_capabilities(
    model_id: str, capability_names: set[str], thinking_metadata: Any = None
) -> Capabilities:
    """Project Ollama capability names into vBot capabilities.

    ``embedding`` marks a Model that returns vectors through the embeddings
    API. Without ``completion`` it is an embedding Model only, never offered as
    a chat Model; an entry without capability names stays a conservative
    text Model until ``/api/show`` reports them.
    """

    vision = _CAPABILITY_VISION in capability_names
    if _CAPABILITY_DECISION in capability_names:
        # Decision checkpoints may inherit chat capabilities from their base
        # model. Their native scoring route produces decisions, not chat text.
        inputs: tuple[str, ...] = ("text", "image") if vision else ("text",)
        if "audio" in capability_names:
            inputs += ("audio",)
        return Capabilities(
            vision=vision,
            tools=False,
            json_mode=False,
            reasoning=ReasoningCapabilities(supported=False),
            input_modalities=inputs,
            output_modalities=("decisions",),
        )
    embedding = _CAPABILITY_EMBEDDING in capability_names
    if embedding and _CAPABILITY_COMPLETION not in capability_names:
        return text_embedding_capabilities()
    return Capabilities(
        vision=vision,
        tools=_CAPABILITY_TOOLS in capability_names,
        json_mode=False,
        reasoning=_ollama_reasoning_capabilities(
            model_id, _CAPABILITY_THINKING in capability_names, thinking_metadata
        ),
        input_modalities=("text", "image") if vision else ("text",),
        output_modalities=("text", "embeddings") if embedding else ("text",),
    )


def _reported_thinking(metadata: Any) -> ReasoningCapabilities | None:
    # /api/show reports controls separately from the "thinking" capability.
    # That capability alone says nothing about toggle versus effort levels.
    values = metadata.get("values") if isinstance(metadata, Mapping) else None
    if isinstance(values, list) and values:
        if all(value is False for value in values):
            return ReasoningCapabilities(supported=False)
        mandatory = not any(value is False for value in values)
        levels = tuple(
            value
            for value in values
            if isinstance(value, str) and value in THINKING_EFFORT_RANKS and value != "none"
        )
        if levels:
            return ReasoningCapabilities(
                supported=True,
                control=REASONING_CONTROL_LEVELS,
                levels=levels,
                mandatory=mandatory,
            )
        if any(value is True for value in values):
            return ReasoningCapabilities(
                supported=True, control=REASONING_CONTROL_ON_OFF, mandatory=mandatory
            )
        if any(isinstance(value, str) and value for value in values):
            return ReasoningCapabilities(supported=True)
    return None


def _ollama_reasoning_capabilities(
    model_id: str,
    thinking: bool,
    metadata: Any,
) -> ReasoningCapabilities:
    if (reported := _reported_thinking(metadata)) is not None:
        return reported
    if not thinking:
        return ReasoningCapabilities(supported=False)
    if _is_gpt_oss_model(model_id):
        return ReasoningCapabilities(
            supported=True,
            control=REASONING_CONTROL_LEVELS,
            levels=OLLAMA_GPT_OSS_EFFORTS,
        )
    return ReasoningCapabilities(supported=True)


def _is_gpt_oss_model(model_id: str) -> bool:
    return model_id.split("::", 1)[0].split(":", 1)[0].lower() == "gpt-oss"


def _context_window_from_show(show_response: Mapping[str, Any]) -> int | None:
    """Read the model's theoretical max context from ``model_info``.

    The window lives under the key ``"<architecture>.context_length"`` where
    ``<architecture>`` is ``model_info["general.architecture"]`` (e.g.
    ``mistral3.context_length``). Only that exact key is read — a suffix scan
    would wrongly match ``*.rope.scaling.original_context_length``.
    """

    model_info = show_response.get("model_info")
    if not isinstance(model_info, Mapping):
        return None
    architecture = model_info.get("general.architecture")
    if not isinstance(architecture, str) or not architecture:
        return None
    value = model_info.get(f"{architecture}.context_length")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _positive_int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value
