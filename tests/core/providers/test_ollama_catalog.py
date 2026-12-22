"""Ollama catalog discovery: ``/api/tags`` normalization, Connection scope, and
``/api/show`` enrichment."""

from __future__ import annotations

from typing import Any

import pytest

from core.models.models import (
    REASONING_CONTROL_LEVELS,
    REASONING_CONTROL_ON_OFF,
    ReasoningCapabilities,
)
from core.providers.errors import ProviderError
from core.providers.ollama import OllamaAdapter
from tests.core.providers.ollama_test_support import CLOUD_CONFIG, LOCAL_CONFIG

# Real /api/show shape (trimmed to the consumed fields).
SHOW_RESPONSE: dict[str, Any] = {
    "capabilities": ["completion", "vision", "tools"],
    "details": {
        "format": "gguf",
        "family": "mistral3",
        "parameter_size": "8.9B",
        "quantization_level": "Q4_K_M",
    },
    "model_info": {
        "general.architecture": "mistral3",
        "mistral3.context_length": 262144,
        "mistral3.rope.scaling.original_context_length": 16384,
    },
}


def _show(response: dict[str, Any] | Exception, posted: list | None = None):
    """A /api/show POST double answering every Model with ``response``."""

    async def post_json(endpoint: str, payload: dict[str, Any]) -> Any:
        if posted is not None:
            posted.append((endpoint, payload))
        if isinstance(response, Exception):
            raise response
        return response

    return post_json


def test_local_tags_entry_is_stamped_local_with_conservative_facts() -> None:
    # Real /api/tags local entry (trimmed).
    model = OllamaAdapter.normalize_catalog_entry(
        {
            "name": "ministral-3:8b",
            "model": "ministral-3:8b",
            "size": 6022236616,
            "details": {
                "format": "gguf",
                "family": "mistral3",
                "parameter_size": "8.9B",
                "quantization_level": "Q4_K_M",
            },
        }
    )

    assert model.model_id == "ministral-3:8b"
    assert model.family == "mistral3"
    assert model.metadata["ollama"] == {"local": True}
    assert model.capabilities.tools is False
    assert model.context_window is None


def test_proxied_cloud_tags_entry_is_stamped_remote_by_remote_host() -> None:
    # ``remote_host`` is the fact; the ``:cloud`` name suffix is convention.
    model = OllamaAdapter.normalize_catalog_entry(
        {
            "name": "kimi-k2.6:cloud",
            "model": "kimi-k2.6:cloud",
            "remote_model": "kimi-k2.6",
            "remote_host": "https://ollama.com:443",
            "details": {"family": "kimi"},
        }
    )

    assert model.metadata["ollama"] == {"remote": True}
    assert model.family == "kimi"


def test_direct_cloud_connection_is_authoritative_remote_scope() -> None:
    baseline = OllamaAdapter.normalize_catalog_entry(
        {"name": "glm-5.1", "model": "glm-5.1", "details": {"family": "glm5.1"}}
    )

    model = OllamaAdapter.finalize_discovered_model(
        baseline, CLOUD_CONFIG.get_connection("api-key")
    )

    assert baseline.metadata["ollama"] == {"local": True}
    assert model.metadata["ollama"] == {"remote": True}


@pytest.mark.asyncio
async def test_current_tags_facts_survive_partial_show_enrichment() -> None:
    model = OllamaAdapter.normalize_catalog_entry(
        {
            "model": "ministral-3:8b",
            "details": {"family": "mistral3", "context_length": 262144},
            "capabilities": ["vision", "completion", "tools", "thinking"],
            "thinking": {"values": ["low", "high"]},
        }
    )

    assert model.context_window == 262144
    assert model.capabilities.vision is True
    assert model.capabilities.tools is True
    assert model.capabilities.input_modalities == ("text", "image")
    assert model.capabilities.reasoning.levels == ("low", "high")

    partial = {
        "capabilities": ["vision", "completion", "tools", "thinking"],
        "model_info": {"general.architecture": "mistral3", "mistral3.context_length": True},
    }
    enriched = await OllamaAdapter.enrich_discovered_models({model.model_id: model}, _show(partial))
    assert enriched[model.model_id] == model

    controls = {"thinking": {"values": [False]}}
    enriched = await OllamaAdapter.enrich_discovered_models(
        {model.model_id: model}, _show(controls)
    )
    updated = enriched[model.model_id]
    assert updated.capabilities.reasoning == ReasoningCapabilities(supported=False)
    assert updated.capabilities.vision and updated.capabilities.tools
    assert updated.context_window == model.context_window


@pytest.mark.parametrize(
    ("capabilities", "task_types"),
    [
        pytest.param(["embedding"], ("text_embedding",), id="embedding-only"),
        pytest.param(
            ["completion", "embedding"], ("chat", "text_output", "text_embedding"), id="both"
        ),
    ],
)
@pytest.mark.asyncio
async def test_embedding_capability_tags_the_model_for_text_embedding(
    capabilities: list[str], task_types: tuple[str, ...]
) -> None:
    tags_model = OllamaAdapter.normalize_catalog_entry(
        {
            "model": "nomic-embed-text:latest",
            "details": {"family": "nomic-bert"},
            "capabilities": capabilities,
        }
    )
    untagged = OllamaAdapter.normalize_catalog_entry(
        {"model": "nomic-embed-text:latest", "details": {"family": "nomic-bert"}}
    )
    show = {
        "capabilities": capabilities,
        "model_info": {"general.architecture": "nomic-bert", "nomic-bert.context_length": 2048},
    }

    enriched = await OllamaAdapter.enrich_discovered_models(
        {"nomic-embed-text:latest": untagged}, _show(show)
    )

    # Both catalog paths read the capability; locality stays stamped.
    for model in (tags_model, enriched["nomic-embed-text:latest"]):
        assert set(model.capabilities.task_types) == set(task_types)
        assert model.metadata["ollama"] == {"local": True}
    assert enriched["nomic-embed-text:latest"].context_window == 2048


@pytest.mark.parametrize(
    ("reported", "inputs", "tasks"),
    [
        (["decision"], ("text",), ("decision",)),
        (["decision", "vision"], ("text", "image"), ("image_input", "decision")),
        (
            ["decision", "vision", "audio", "completion", "thinking", "tools", "embedding"],
            ("text", "image", "audio"),
            ("image_input", "audio_input", "decision"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_decision_capability_selects_native_scoring_in_both_catalog_paths(
    reported: list[str], inputs: tuple[str, ...], tasks: tuple[str, ...]
) -> None:
    model_id = "future-decision-model:latest"
    show = {"capabilities": reported}
    tagged = OllamaAdapter.normalize_catalog_entry({"model": model_id, **show})
    baseline = OllamaAdapter.normalize_catalog_entry({"model": model_id})
    enriched = await OllamaAdapter.enrich_discovered_models({model_id: baseline}, _show(show))
    incomplete = await OllamaAdapter.enrich_discovered_models(
        {model_id: tagged}, _show({"model_info": {}, "thinking": {"values": [True]}})
    )

    for model in (tagged, enriched[model_id], incomplete[model_id]):
        assert model.capabilities.output_modalities == ("decisions",)
        assert model.capabilities.input_modalities == inputs
        assert set(model.capabilities.task_types) == set(tasks)
        assert model.capabilities.tools is False
        assert model.capabilities.reasoning.supported is False
        assert model.capabilities.json_mode is False


def test_tags_entry_without_model_id_raises() -> None:
    with pytest.raises(ProviderError):
        OllamaAdapter.normalize_catalog_entry({"details": {}})


@pytest.mark.asyncio
async def test_show_fills_capabilities_and_the_exact_architecture_window() -> None:
    base = OllamaAdapter.normalize_catalog_entry(
        {"model": "ministral-3:8b", "details": {"family": "mistral3", "context_length": 4096}}
    )
    posted: list[tuple[str, dict[str, Any]]] = []

    enriched = await OllamaAdapter.enrich_discovered_models(
        {"ministral-3:8b": base}, _show(SHOW_RESPONSE, posted)
    )

    model = enriched["ministral-3:8b"]
    assert posted == [("/api/show", {"model": "ministral-3:8b"})]
    assert model.capabilities.tools is True
    assert model.capabilities.vision is True
    assert model.capabilities.reasoning.supported is False
    # Only "<arch>.context_length" counts, never the rope-scaling original length.
    assert model.context_window == 262144
    assert model.metadata["ollama"] == {"local": True}
    assert model.family == "mistral3"


@pytest.mark.parametrize(
    ("model_id", "values", "expected"),
    [
        ("kimi-k2.6:cloud", None, ReasoningCapabilities(supported=True)),
        pytest.param(
            "gpt-oss:20b",
            None,
            ReasoningCapabilities(True, REASONING_CONTROL_LEVELS, ("low", "medium", "high")),
            id="gpt-oss-fallback-levels",
        ),
        pytest.param(
            "glm-future",
            [False, "high", "max"],
            ReasoningCapabilities(True, REASONING_CONTROL_LEVELS, ("high", "max")),
            id="reported-levels",
        ),
        pytest.param(
            "gpt-oss:future",
            ["high", "max"],
            ReasoningCapabilities(True, REASONING_CONTROL_LEVELS, ("high", "max"), mandatory=True),
            id="reported-levels-beat-name-fallback",
        ),
        pytest.param(
            "always-thinking",
            [True],
            ReasoningCapabilities(True, REASONING_CONTROL_ON_OFF, mandatory=True),
            id="reported-mandatory-toggle",
        ),
        pytest.param(
            "mandatory-levels",
            ["low", "high"],
            ReasoningCapabilities(True, REASONING_CONTROL_LEVELS, ("low", "high"), mandatory=True),
            id="reported-mandatory-levels",
        ),
        pytest.param(
            "future-toggle",
            [False, True],
            ReasoningCapabilities(True, REASONING_CONTROL_ON_OFF),
            id="reported-toggle",
        ),
        pytest.param(
            "future-non-thinker",
            [False],
            ReasoningCapabilities(False),
            id="reported-denial",
        ),
        pytest.param(
            "future-controls",
            ["provider-specific"],
            ReasoningCapabilities(True),
            id="unknown-control-names-do-not-invent-a-ladder",
        ),
    ],
)
@pytest.mark.asyncio
async def test_thinking_capability_maps_to_the_model_reasoning_control(
    model_id: str, values: list[Any] | None, expected: ReasoningCapabilities
) -> None:
    base = OllamaAdapter.normalize_catalog_entry({"model": model_id})
    show = {
        "capabilities": ["completion", "tools", "thinking"],
        "model_info": {},
        **({"thinking": {"values": values}} if values is not None else {}),
    }

    enriched = await OllamaAdapter.enrich_discovered_models({model_id: base}, _show(show))

    reasoning = enriched[model_id].capabilities.reasoning
    assert reasoning == expected
    assert (
        OllamaAdapter.normalize_catalog_entry({"model": model_id, **show}).capabilities.reasoning
        == expected
    )


@pytest.mark.asyncio
async def test_discovery_stamps_no_replay_scope_so_thinking_models_inherit_full_history() -> None:
    model_ids = ("glm-4.7:latest", "glm-5.2")
    show = {"capabilities": ["completion", "thinking"], "model_info": {}}

    enriched = await OllamaAdapter.enrich_discovered_models(
        {
            model_id: OllamaAdapter.normalize_catalog_entry({"model": model_id})
            for model_id in model_ids
        },
        _show(show),
    )
    adapter = OllamaAdapter(LOCAL_CONFIG, "", model_lookup=enriched.get)

    for model_id in model_ids:
        assert enriched[model_id].metadata["ollama"] == {"local": True}
        assert adapter.reasoning_replay_policy(model_id) == "full_history"
    await adapter.aclose()


@pytest.mark.asyncio
async def test_failed_show_keeps_the_conservative_baseline() -> None:
    base = OllamaAdapter.normalize_catalog_entry({"model": "broken-model"})

    enriched = await OllamaAdapter.enrich_discovered_models(
        {"broken-model": base}, _show(ProviderError("boom", retryable=False))
    )

    # No enriched entry; discovery keeps the baseline Model.
    assert enriched == {}


@pytest.mark.asyncio
async def test_missing_architecture_leaves_the_window_honestly_unknown() -> None:
    base = OllamaAdapter.normalize_catalog_entry({"model": "odd-model"})
    show = {"capabilities": ["completion"], "model_info": {"other.context_length": 4096}}

    enriched = await OllamaAdapter.enrich_discovered_models({"odd-model": base}, _show(show))

    assert enriched["odd-model"].context_window is None
