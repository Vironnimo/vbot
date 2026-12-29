"""Models: the models.dev catalog client and its projection for refresh.

Fixture-driven (``fixtures/models_dev_catalog.json``, a trimmed real capture), no
network: reasoning control derivation, the lab-spec ladder lift, the canonical
projection (the assembly file contract), per-provider section facts, the
canonical refresh, and shape verification.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.models.models import ModelRegistry
from core.models.models_dev import (
    MODELS_DEV_CATALOG_URL,
    ModelsDevCatalog,
    ModelsDevError,
    derive_reasoning_control,
    fetch_catalog,
    lift_canonical_ladder,
    project_canonical_models,
    refresh_canonical_layer,
)

CATALOG_FIXTURE = Path(__file__).parent / "fixtures" / "models_dev_catalog.json"


def _raw_catalog() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(CATALOG_FIXTURE.read_text(encoding="utf-8"))
    return raw


@pytest.fixture(scope="module")
def catalog() -> ModelsDevCatalog:
    """Read-only for every test that uses it."""

    return ModelsDevCatalog(_raw_catalog())


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param(
            [{"type": "effort", "values": ["low", "ludicrous", "high"]}],
            {"control": "levels", "levels": ["low", "high"]},
            id="effort-keeps-known-levels",
        ),
        pytest.param(
            [{"type": "budget_tokens", "min": 1024, "max": 32768}],
            {"control": "budget", "budget_max": 32768},
            id="budget-with-max",
        ),
        # About half of the budget_tokens options carry no max.
        pytest.param(
            [{"type": "budget_tokens", "min": 1024}], {"control": "budget"}, id="budget-without-max"
        ),
        pytest.param([{"type": "toggle"}], {"control": "on_off"}, id="toggle"),
        pytest.param(
            [
                {"type": "toggle"},
                {"type": "budget_tokens", "min": 1024, "max": 64000},
                {"type": "effort", "values": ["high", "max"]},
            ],
            {"control": "levels", "levels": ["high", "max"]},
            id="effort-wins",
        ),
        pytest.param(None, None, id="no-options"),
    ],
)
def test_reasoning_control_derives_from_options(
    options: list[dict[str, Any]] | None, expected: dict[str, Any] | None
) -> None:
    assert derive_reasoning_control(options) == expected


@pytest.mark.parametrize(
    ("canonical_id", "expected"),
    [
        # The lab spec, not OpenRouter's deviating [high, xhigh].
        ("deepseek/deepseek-v4-pro", {"control": "levels", "levels": ["high", "max"]}),
        # Reasoning-capable, but the lab does not key it by this wire id: hand path.
        ("deepseek/deepseek-r1", None),
        # Reasoning at the lab without options: no fabricated ladder.
        ("alibaba/qwen3.5-plus", None),
    ],
)
def test_canonical_ladder_lifts_only_the_lab_spec(
    catalog: ModelsDevCatalog, canonical_id: str, expected: dict[str, Any] | None
) -> None:
    assert lift_canonical_ladder(catalog, canonical_id) == expected


def test_canonical_projection_follows_the_assembly_file_contract(
    catalog: ModelsDevCatalog,
) -> None:
    projected = project_canonical_models(catalog)

    # No provider_id: a canonical record is not a Provider file.
    assert projected["deepseek/deepseek-v4-pro"] == {
        "name": "DeepSeek V4 Pro",
        "family": "deepseek-thinking",
        "capabilities": {
            "vision": False,
            "tools": True,
            "json_mode": True,
            "reasoning": {"supported": True, "control": "levels", "levels": ["high", "max"]},
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "supported_parameters": ["temperature"],
        },
        "context_window": 1000000,
        "max_output_tokens": 384000,
        "temperature": True,
        "knowledge": "2025-05",
        "release_date": "2026-04-24",
        "last_updated": "2026-04-24",
        "pricing": {
            "source": "models.dev:deepseek/deepseek-v4-pro",
            "rates": {"input": 0.435, "output": 0.87, "cache_read": 0.003625},
        },
    }
    capabilities = {
        model_id: {
            key: projected[model_id]["capabilities"][key]
            for key in ("vision", "json_mode", "reasoning", "input_modalities")
        }
        for model_id in (
            "google/gemini-2.5-flash",
            "alibaba/qwen3.5-plus",
            "xai/grok-4.20-0309-non-reasoning",
        )
    }
    assert capabilities == {
        # pdf and video stay verbatim; vision derives from image input.
        "google/gemini-2.5-flash": {
            "vision": True,
            "json_mode": True,
            "reasoning": {"supported": True, "control": "budget", "budget_max": 24576},
            "input_modalities": ["text", "image", "audio", "video", "pdf"],
        },
        # No structured_output means no json_mode; reasoning without options stays bare.
        "alibaba/qwen3.5-plus": {
            "vision": True,
            "json_mode": False,
            "reasoning": {"supported": True},
            "input_modalities": ["text", "image", "video"],
        },
        # xAI's non-reasoning twin is its own id, mirrored with reasoning unsupported.
        "xai/grok-4.20-0309-non-reasoning": {
            "vision": True,
            "json_mode": True,
            "reasoning": {"supported": False},
            "input_modalities": ["text", "image", "pdf"],
        },
    }


def test_provider_sections_supply_the_facts_bare_endpoints_omit(
    catalog: ModelsDevCatalog,
) -> None:
    openrouter_v4 = {"models_dev_id": "openrouter", "wire_id": "deepseek/deepseek-v4-pro"}
    openrouter_gemini = {"models_dev_id": "openrouter", "wire_id": "google/gemini-2.5-flash"}
    lab_v4 = {"models_dev_id": "deepseek", "wire_id": "deepseek-v4-pro"}

    assert catalog.model(**lab_v4).canonical_pointer == "deepseek/deepseek-v4-pro"
    # A deviating ladder is stamped with the section's own reasoning flag.
    assert catalog.model(**openrouter_v4).reasoning_block == {
        "supported": True,
        "control": "levels",
        "levels": ["high", "xhigh"],
    }
    # The lab does not deviate from its own spec; the Model inherits it at load.
    assert catalog.model(**lab_v4).reasoning_block is None
    lab_model = catalog.providers["deepseek"]["models"]["deepseek-v4-pro"]
    reseller = ModelsDevCatalog(
        {
            "models": catalog.models,
            "providers": {
                **catalog.providers,
                "reseller": {"models": {"deepseek/deepseek-v4-pro": lab_model}},
            },
        }
    )
    assert reseller.model("reseller", "deepseek/deepseek-v4-pro").reasoning_block is None
    assert catalog.model(**openrouter_v4).interleaved_field == "reasoning_content"
    assert catalog.model(**openrouter_gemini).interleaved_field is None
    assert catalog.model(**openrouter_v4).limits == (1048576, 384000)
    assert catalog.model(**openrouter_gemini).modalities == (
        ["text", "image", "audio", "video", "pdf"],
        ["text"],
    )
    assert catalog.model(**lab_v4).family == "deepseek-thinking"
    # The section's default package is not a fact about one Model.
    assert catalog.providers["openrouter"]["npm"] == "@openrouter/ai-sdk-provider"
    assert catalog.model(**openrouter_v4).npm is None
    assert catalog.model(**lab_v4).reasoning_supported is True
    assert (
        catalog.model(
            models_dev_id="xai", wire_id="grok-4.20-0309-non-reasoning"
        ).reasoning_supported
        is False
    )
    assert (
        ModelsDevCatalog(
            {
                "models": catalog.models,
                "providers": {**catalog.providers, "new": {"models": {"m": {}}}},
            }
        )
        .model(models_dev_id="new", wire_id="m")
        .reasoning_supported
        is None
    )


@pytest.mark.parametrize(
    ("lookup", "expected"),
    [
        ("canonical_pointer", None),
        ("interleaved_field", None),
        ("limits", (None, None)),
        ("modalities", None),
        ("family", None),
        ("npm", None),
        ("reasoning_supported", None),
    ],
)
def test_provider_section_lookups_tolerate_unknown_models(
    catalog: ModelsDevCatalog, lookup: str, expected: object
) -> None:
    assert getattr(catalog.model("openrouter", "does/not-exist"), lookup) == expected
    assert getattr(catalog.model("opencode-go", "x"), lookup) == expected


@pytest.mark.asyncio
async def test_canonical_refresh_writes_the_layer_and_seeds_overrides(
    tmp_path: Path, catalog: ModelsDevCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    models_dir = tmp_path / "models"
    event_loop_thread = threading.get_ident()

    def project_on_worker(catalog: ModelsDevCatalog) -> dict[str, dict[str, Any]]:
        assert threading.get_ident() != event_loop_thread
        return project_canonical_models(catalog)

    monkeypatch.setattr("core.models.models_dev.project_canonical_models", project_on_worker)
    result = await refresh_canonical_layer(tmp_path, catalog=catalog)

    canonical = json.loads((models_dir / "models.json").read_text(encoding="utf-8"))
    assert "deepseek/deepseek-v4-pro" in canonical["models"]
    assert sorted(path.name for path in models_dir.iterdir()) == [
        "models.json",
        "models.overrides.json",
    ]
    assert result["model_count"] == len(catalog.models)


@pytest.mark.asyncio
async def test_canonical_refresh_keeps_hand_overrides(
    tmp_path: Path, catalog: ModelsDevCatalog, deny_access, monkeypatch: pytest.MonkeyPatch
) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)
    hand: dict[str, Any] = {
        "models": {"meta/llama-4-scout-17b-instruct": {"capabilities": {"reasoning": {}}}}
    }
    (models_dir / "models.overrides.json").write_text(json.dumps(hand), encoding="utf-8")
    deny_access(models_dir / "models.overrides.json")

    await refresh_canonical_layer(tmp_path, catalog=catalog)

    monkeypatch.undo()
    assert json.loads((models_dir / "models.overrides.json").read_text(encoding="utf-8")) == hand


@pytest.mark.asyncio
async def test_canonical_refresh_prices_provider_files_without_credentials(
    tmp_path: Path,
) -> None:
    raw = _raw_catalog()
    raw["providers"]["openai"]["models"]["gpt-5.5"]["cost"] = {
        "input": 2,
        "output": 8,
        "cache_read": 0.2,
    }
    raw["providers"]["openai"]["models"]["text-embedding-3-small"] = {"cost": {"input": 0.02}}
    raw["providers"]["openai"]["models"]["price-removed"] = {}
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    path = models_dir / "gateway.json"
    path.write_text(
        json.dumps(
            {
                "provider_id": "gateway",
                "models": {
                    "gpt-5.5": {
                        "canonical": "openai/gpt-5.5",
                        "name": "Gateway Model",
                        "capabilities": {
                            "vision": False,
                            "tools": True,
                            "json_mode": False,
                            "reasoning": {"supported": True},
                        },
                        "pricing": {"source": "models.dev:openai/gpt-5.5", "rates": {"input": 99}},
                    },
                    "gpt-5.5-guess": {
                        "pricing": {
                            "source": "models.dev:openai/gpt-5.5-guess",
                            "rates": {"input": 99},
                        }
                    },
                    "price-removed": {
                        "pricing": {
                            "source": "models.dev:openai/price-removed",
                            "rates": {"input": 1},
                        }
                    },
                    "malformed": None,
                    # The Provider's own catalog price wins over models.dev.
                    "text-embedding-3-small": {
                        "pricing": {
                            "source": "gateway:text-embedding-3-small",
                            "rates": {"input": 0.03},
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    raw["providers"]["openai"]["models"]["malformed"] = {"cost": {"input": 4}}
    old_price = ModelRegistry.load(tmp_path).pricing_for("gateway/gpt-5.5")
    assert old_price is not None and old_price.rates.input == 99
    await refresh_canonical_layer(
        tmp_path, catalog=ModelsDevCatalog(raw), provider_catalog_ids={"gateway": "openai"}
    )

    models = json.loads(path.read_text(encoding="utf-8"))["models"]
    assert models["gpt-5.5"]["pricing"]["rates"] == {"input": 2, "output": 8, "cache_read": 0.2}
    fresh_price = ModelRegistry.load(tmp_path).pricing_for("gateway/gpt-5.5")
    assert fresh_price is not None and fresh_price.rates.input == 2
    assert models["malformed"] is None
    assert models["gpt-5.5-guess"]["pricing"]["rates"] == {"input": 99}
    assert "pricing" not in models["price-removed"]
    assert models["text-embedding-3-small"]["pricing"]["rates"] == {"input": 0.03}
    canonical = json.loads((models_dir / "models.json").read_text(encoding="utf-8"))
    assert canonical["models"]["openai/gpt-5.5"]["pricing"]["rates"]["input"] == 2


@pytest.mark.asyncio
async def test_fetch_catalog_reads_the_public_endpoint() -> None:
    raw = _raw_catalog()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == MODELS_DEV_CATALOG_URL
        return httpx.Response(200, json=raw)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalog = await fetch_catalog(client=client)

    assert "deepseek/deepseek-v4-pro" in catalog.models


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200, content=b"<html>Outage</html>"), id="html"),
        pytest.param(
            httpx.Response(307, headers={"Location": "/other"}, json=_raw_catalog()), id="redirect"
        ),
        pytest.param(
            httpx.Response(
                200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"broken")
            ),
            id="corrupt-compression",
        ),
        pytest.param(httpx.Response(200, json={"models": {"x/y": {}}}), id="missing-providers"),
        pytest.param(
            httpx.Response(
                200,
                json={"models": {"x/y": {"reasoning": True}}, "providers": {"p": {"models": {}}}},
            ),
            id="model-without-modalities",
        ),
    ],
)
async def test_fetch_catalog_aborts_on_a_diverged_shape(response: httpx.Response) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == MODELS_DEV_CATALOG_URL
        return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(ModelsDevError):
            await fetch_catalog(client=client)
