"""Models: the generic ``refresh_models`` pipeline and its catalog request.

Provider-specific projections live in ``test_discovery_projection.py``; Account
token recovery lives in ``test_discovery_auth_recovery.py``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, override

import httpx
import pytest
import respx

from core.models.database import (
    MODEL_DB_WORKERS,
    begin_runtime_model_database_refresh,
    select_model_database_files,
)
from core.models.discovery import (
    ModelDiscoveryError,
    build_discovery_request,
    fetch_model_catalog,
    refresh_models,
)
from core.models.models import Capabilities, Model, ModelRegistry, ReasoningCapabilities
from core.models.models_dev import ModelsDevCatalog
from core.providers.adapter_types import ADAPTER_TYPES
from core.providers.errors import CatalogEntrySkipped
from core.providers.ollama import OllamaAdapter
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.storage.layout import DataDirectoryLayout
from core.utils.retry import MAX_RETRIES

from .discovery_test_support import (
    API_KEY,
    OPENAI_SUBSCRIPTION_MODELS_URL,
    SIMPLE_MODELS_URL,
    api_key_connection,
    jwt_with_openai_account,
    keyless_connection,
    mock_openai_codex_package,
    model_data,
    openai_subscription_config,
    openrouter_config,
    read_models_file,
    simple_compatible_config,
)


def _capabilities(**changes: Any) -> Capabilities:
    facts: dict[str, Any] = {
        "vision": False,
        "tools": True,
        "json_mode": True,
        "reasoning": ReasoningCapabilities(supported=False),
    }
    return Capabilities(**(facts | changes))


class _RejectIds:
    def __init__(self, *rejected: str) -> None:
        self._rejected = rejected

    def accepts(self, entry: Mapping[str, Any] | Model) -> bool:
        model_id = entry.model_id if isinstance(entry, Model) else entry.get("id")
        return model_id not in self._rejected


@pytest.mark.asyncio
async def test_provider_catalog_names_cannot_overwrite_the_canonical_layer_or_manifest(
    tmp_path: Path,
) -> None:
    resources = tmp_path / "resources"
    data_dir = tmp_path / "data"
    bundled = resources / "models"
    bundled.mkdir(parents=True)
    canonical = bundled / "models.json"
    canonical.write_text(json.dumps({"models": {"lab/base": model_data("Base")}}), encoding="utf-8")
    ids = ("models", "manifest")
    refresh = begin_runtime_model_database_refresh(resources, data_dir, provider_ids=ids)
    for provider_id in ids:
        provider = simple_compatible_config(id=provider_id)
        await refresh_models(
            provider, "", refresh.resources_dir, raw_models=[{"id": provider_id + "-model"}]
        )
    refresh.commit(providers=ids)
    # An unrelated refresh also retains both installation-only catalogs.
    begin_runtime_model_database_refresh(resources, data_dir, provider_ids=ids).commit()
    runtime_models = DataDirectoryLayout(data_dir).models
    assert select_model_database_files(resources, runtime_models).canonical == canonical
    registry = ModelRegistry.load(resources, runtime_models_dir=runtime_models)
    for provider_id in ids:
        assert [entry.model_id for entry in registry.list_for_provider(provider_id)] == [
            provider_id + "-model"
        ]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_source", ["http", "native"])
async def test_refresh_writes_only_a_pure_projection(tmp_path: Path, catalog_source: str) -> None:
    """The projection keeps only accepted Models and no override; no raw
    response dump is written. Overrides apply when the registry loads."""

    resources_dir = tmp_path / "resources"
    models_dir = resources_dir / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "simple.overrides.json").write_text(
        json.dumps(
            {
                "provider_id": "simple",
                "models": {
                    "model-a": {"name": "Corrected Model A"},
                    "override-only": model_data("Override Only"),
                },
            }
        ),
        encoding="utf-8",
    )
    raw_models: list[dict[str, Any]] = [
        {"id": "model-a", "name": "Model A", "future_field": "value"},
        {"id": "model-b", "name": "Model B"},
        {"id": "raw-filtered", "name": "Raw Filtered"},
        {"id": "model-filtered", "name": "Model Filtered"},
    ]
    payload = {
        "data": raw_models,
        "extra_key": "preserved",
    }
    native = catalog_source == "native"
    route = (
        respx.get(SIMPLE_MODELS_URL).mock(return_value=httpx.Response(200, json=payload))
        if not native
        else None
    )

    result = await refresh_models(
        simple_compatible_config(
            extra_headers={"X-Title": "vBot"}, models_endpoint=None if native else "/models"
        ),
        API_KEY,
        resources_dir,
        raw_filter=_RejectIds("raw-filtered"),
        model_filter=_RejectIds("model-filtered"),
        raw_models=raw_models if native else None,
    )

    projection = read_models_file(resources_dir, "simple.json")
    assert result == {
        "provider_id": "simple",
        "model_count": 2,
        "fetched_at": projection["fetched_at"],
    }
    assert sorted(path.name for path in models_dir.iterdir()) == [
        "simple.json",
        "simple.overrides.json",
    ]
    assert set(projection) == {"provider_id", "source", "fetched_at", "models"}
    assert (projection["provider_id"], projection["source"]) == ("simple", "discovery")
    assert set(projection["models"]) == {"model-a", "model-b"}
    assert projection["models"]["model-a"]["name"] == "Model A"
    assert "future_field" not in projection["models"]["model-a"]
    registry = ModelRegistry.load(resources_dir)
    assert registry.get("simple", "model-a").name == "Corrected Model A"
    assert registry.get("simple", "override-only").name == "Override Only"
    if route is not None:
        headers = route.calls.last.request.headers
        assert (headers["Authorization"], headers["X-Title"]) == (f"Bearer {API_KEY}", "vBot")
    else:
        # A native catalog needs no HTTP endpoint and still uses the complete
        # filtering, projection, override separation and registry publication.
        assert respx.calls.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_available", [False, True])
async def test_partial_compatible_refresh_updates_only_reported_facts(
    tmp_path: Path, catalog_available: bool
) -> None:
    config = simple_compatible_config()

    async def refresh(catalog: ModelsDevCatalog | None = None, **fields: Any) -> Model:
        await refresh_models(
            config,
            API_KEY,
            tmp_path,
            credential_connection=config.connections[0],
            models_dev_catalog=catalog if catalog_available else None,
            raw_models=[{"id": "m", **fields}],
        )
        return ModelRegistry.load(tmp_path).get(config.id, "m")

    await refresh(
        name="Named",
        supports_json_mode=True,
        supports_tools=False,
        input_modalities=["text", "image"],
        output_modalities=["text", "image"],
    )
    model = await refresh(description="Chat", display_hint="new", context_length=8192)
    assert model.context_window == 8192
    assert model.name == "Named"
    assert model.capabilities.json_mode is True
    assert model.capabilities.tools is False
    assert model.capabilities.vision is True

    # An empty stored task list derives all routes from the earlier modalities.
    projection = read_models_file(tmp_path, "simple.json")
    projection["models"]["m"]["capabilities"]["task_types"] = []
    (tmp_path / "models" / "simple.json").write_text(json.dumps(projection), encoding="utf-8")
    model = await refresh(input_modalities=["text", "image", "video"])
    assert model.capabilities.output_modalities == ("text", "image")
    assert "image_generation" in model.capabilities.task_types
    assert "video_understanding" in model.capabilities.task_types

    public = {
        "reasoning": False,
        "modalities": {"input": ["text", "image"], "output": ["text", "audio"]},
    }
    catalog = ModelsDevCatalog(
        {
            "models": {"lab/unrelated": public},
            "providers": {config.id: {"models": {"m": public}}},
        }
    )
    if catalog_available:
        model = await refresh(catalog=catalog)
        assert model.capabilities.output_modalities == ("text", "audio")
        assert "image_generation" not in model.capabilities.task_types
        assert "audio_generation" not in model.capabilities.task_types

    model = await refresh(catalog=catalog, input_modalities=["text"], output_modalities=["image"])
    assert model.name == "Named"
    assert model.capabilities.input_modalities == ("text",)
    assert model.capabilities.output_modalities == ("image",)
    assert model.capabilities.task_types == ("image_generation",)

    model = await refresh(
        catalog=catalog,
        name="Renamed",
        architecture={"json_mode": False, "input_modalities": ["text"]},
        output_modalities=["text"],
    )
    assert model.name == "Renamed"
    assert model.capabilities.json_mode is False
    assert model.capabilities.tools is False
    assert model.capabilities.input_modalities == ("text",)
    assert model.capabilities.output_modalities == ("text",)
    assert model.capabilities.vision is False
    assert "image_generation" not in model.capabilities.task_types
    assert "video_understanding" not in model.capabilities.task_types


_STUB_MODELS = {
    model.model_id: model
    for model in (
        Model(
            model_id="voices",
            name="Voices",
            capabilities=_capabilities(
                tools=False,
                output_modalities=("speech",),
                supported_parameters=("response_format", "seed"),
                supported_voices=("af_aoede", "af_sky"),
                task_types=("audio_generation", "text_to_speech"),
            ),
            context_window=4096,
            max_output_tokens=None,
        ),
        Model(
            model_id="window-less",
            name="Window-less",
            capabilities=_capabilities(),
            context_window=None,
            max_output_tokens=None,
        ),
        Model(
            model_id="shared-wire",
            name="Shared Wire",
            capabilities=_capabilities(),
            context_window=272_000,
            max_output_tokens=128_000,
            connection_context_windows={"api-key": 1_050_000, "subscription": 272_000},
        ),
        Model(
            model_id="bare-reasoning",
            name="Bare Reasoning",
            capabilities=_capabilities(reasoning=ReasoningCapabilities(supported=True)),
            context_window=32000,
            max_output_tokens=4096,
        ),
        Model(
            model_id="levels",
            name="Levels",
            capabilities=_capabilities(
                reasoning=ReasoningCapabilities(
                    supported=True, control="levels", levels=("low", "medium", "high")
                )
            ),
            context_window=128000,
            max_output_tokens=16000,
            family="gpt-5.2",
        ),
        Model(
            model_id="budget",
            name="Budget",
            capabilities=_capabilities(
                reasoning=ReasoningCapabilities(supported=True, control="budget", budget_max=32000)
            ),
            context_window=200000,
            max_output_tokens=64000,
        ),
    )
}


class _StubAdapter(OpenAICompatibleAdapter):
    @classmethod
    @override
    def normalize_catalog_entry(
        cls, raw: Mapping[str, Any], defaults: Mapping[str, Any] | None = None
    ) -> Model:
        if raw["id"] == "skip-me":
            raise CatalogEntrySkipped("not a chat model")
        if raw["id"] == "broken":
            raise ValueError("schema mismatch")
        return _STUB_MODELS[raw["id"]]


@respx.mock
@pytest.mark.asyncio
async def test_normalized_models_round_trip_through_the_written_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(ADAPTER_TYPES, "stub", _StubAdapter)
    resources_dir = tmp_path / "resources"
    respx.get(SIMPLE_MODELS_URL).mock(
        return_value=httpx.Response(
            200, json={"data": [{"id": "skip-me"}, *({"id": key} for key in _STUB_MODELS)]}
        )
    )

    result = await refresh_models(simple_compatible_config(adapter="stub"), API_KEY, resources_dir)

    written = read_models_file(resources_dir, "simple.json")["models"]
    assert result["model_count"] == len(_STUB_MODELS)
    assert "skip-me" not in written
    assert written["voices"]["capabilities"]["supported_voices"] == ["af_aoede", "af_sky"]
    assert written["window-less"]["context_window"] is None
    assert written["shared-wire"]["connection_context_windows"] == {
        "api-key": 1_050_000,
        "subscription": 272_000,
    }
    # Unset reasoning control fields and an unknown family are omitted.
    assert written["bare-reasoning"]["capabilities"]["reasoning"] == {"supported": True}
    assert "family" not in written["bare-reasoning"]
    assert written["levels"]["capabilities"]["reasoning"] == {
        "supported": True,
        "control": "levels",
        "levels": ["low", "medium", "high"],
    }
    assert written["levels"]["family"] == "gpt-5.2"
    assert written["budget"]["capabilities"]["reasoning"] == {
        "supported": True,
        "control": "budget",
        "budget_max": 32000,
    }
    registry = ModelRegistry.load(resources_dir)
    assert {model_id: registry.get("simple", model_id) for model_id in _STUB_MODELS} == (
        _STUB_MODELS
    )


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter", "response", "expected_calls"),
    [
        pytest.param(
            "openai_compatible", httpx.Response(200, text="not-json"), 1, id="invalid-json"
        ),
        pytest.param(
            "openai_compatible",
            httpx.Response(200, content=b"[" * 25000 + b"]" * 25000),
            1,
            id="json-depth",
        ),
        pytest.param("openai_compatible", httpx.Response(200, json={"items": []}), 1, id="no-list"),
        pytest.param("openai_compatible", httpx.Response(307, json={"data": []}), 1, id="redirect"),
        pytest.param("openai_compatible", httpx.Response(404), 1, id="fatal-status"),
        pytest.param(
            "openai_compatible",
            httpx.Response(500, text="echoed-credential"),
            MAX_RETRIES + 1,
            id="retries-exhausted",
        ),
        pytest.param("unknown_adapter", httpx.Response(200), 0, id="unknown-adapter"),
        pytest.param(
            "stub",
            httpx.Response(200, json={"data": [{"id": "broken"}]}),
            1,
            id="normalizer-error",
        ),
    ],
)
async def test_failed_refresh_raises_and_writes_no_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    adapter: str,
    response: httpx.Response,
    expected_calls: int,
) -> None:
    monkeypatch.setitem(ADAPTER_TYPES, "stub", _StubAdapter)
    route = respx.get(SIMPLE_MODELS_URL).mock(return_value=response)
    resources_dir = tmp_path / "resources"

    with (
        caplog.at_level(logging.WARNING, logger="vbot.models.discovery"),
        pytest.raises(ModelDiscoveryError, match="provider 'simple'") as caught,
    ):
        await refresh_models(simple_compatible_config(adapter=adapter), API_KEY, resources_dir)

    # The error names the Provider; callers log what they catch, discovery does not.
    if not response.is_success and expected_calls:
        assert str(response.status_code) in str(caught.value)
        assert "echoed-credential" not in str(caught.value)
        assert "echoed-credential" not in caplog.text
    assert [record for record in caplog.records if record.name == "vbot.models.discovery"] == []
    assert route.call_count == expected_calls
    assert not (resources_dir / "models" / "simple.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damaged",
    [
        b"\x80",
        b"[" * 25000 + b"]" * 25000,
        json.dumps({"provider_id": "other", "models": {"fresh": model_data("Wrong")}}).encode(),
    ],
    ids=["utf8", "depth", "wrong-provider"],
)
async def test_refresh_rebuilds_a_malformed_catalog(tmp_path: Path, damaged: bytes) -> None:
    config = simple_compatible_config()
    catalog = tmp_path / "models" / "simple.json"
    catalog.parent.mkdir()
    catalog.write_bytes(damaged)

    await refresh_models(config, API_KEY, tmp_path, raw_models=[{"id": "fresh"}])

    fresh = ModelRegistry.load(tmp_path).get(config.id, "fresh")
    assert fresh.name == "fresh"
    assert fresh.context_window is None


@pytest.mark.asyncio
async def test_refresh_leaves_an_unreadable_catalog_intact(
    tmp_path: Path, deny_access, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = api_key_connection("PRIMARY")
    secondary = replace(primary, id="secondary")
    config = simple_compatible_config(connections=[primary, secondary])
    catalog = tmp_path / "models" / "simple.json"
    catalog.parent.mkdir()
    previous = json.dumps(
        {
            "provider_id": config.id,
            "models": {"other": _existing_model("Other Connection", [secondary.id])},
        }
    )
    catalog.write_text(previous, encoding="utf-8")
    deny_access(catalog)

    with pytest.raises(ModelDiscoveryError) as error:
        await refresh_models(
            config,
            API_KEY,
            tmp_path,
            credential_connection=primary,
            raw_models=[{"id": "fresh"}],
        )

    assert isinstance(error.value.__cause__, PermissionError)
    monkeypatch.undo()
    assert catalog.read_text(encoding="utf-8") == previous


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient_failure",
    [httpx.Response(503), httpx.ConnectError("connection reset")],
    ids=["status", "transport"],
)
async def test_transient_failure_is_retried_with_fresh_auth_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transient_failure: httpx.Response | Exception
) -> None:
    tokens = iter(("first-test-token", "second-test-token"))

    async def getter() -> str:
        return next(tokens)

    route = respx.get(SIMPLE_MODELS_URL).mock(
        side_effect=[transient_failure, httpx.Response(200, json={"data": [{"id": "model-a"}]})]
    )

    result = await refresh_models(simple_compatible_config(), getter, tmp_path / "resources")

    assert result["model_count"] == 1
    assert [call.request.headers["Authorization"] for call in route.calls] == [
        "Bearer first-test-token",
        "Bearer second-test-token",
    ]


def _existing_model(name: str, connections: list[str]) -> dict[str, Any]:
    return model_data(name) | {"connections": connections}


@pytest.mark.asyncio
async def test_connection_refresh_preserves_other_memberships_of_unscoped_models(
    tmp_path: Path,
) -> None:
    primary = api_key_connection("PRIMARY")
    secondary = replace(primary, id="secondary")
    config = simple_compatible_config(connections=[primary, secondary])
    entry = {"reasoning": False, "modalities": {"input": ["text"], "output": ["embeddings"]}}
    fetched = await fetch_model_catalog(
        config,
        API_KEY,
        credential_connection=primary,
        models_dev_catalog=ModelsDevCatalog(
            {
                "models": {"lab/unrelated": entry},
                "providers": {config.id: {"models": {"vectors": entry}}},
            }
        ),
        raw_models=[
            {"id": "shared", "context_window": 8_000},
            {"id": "vectors", "context_window": 4096},
            {"id": "membership"},
            {"id": "modalities"},
            {"id": "pointer"},
        ],
    )
    # A sibling publication lands after the primary Connection's fetch.
    catalog = tmp_path / "models" / "simple.json"
    catalog.parent.mkdir()
    catalog.write_text(
        json.dumps(
            {
                "provider_id": config.id,
                "models": {
                    "shared": model_data("Shared") | {"context_window": 10_000},
                    "vectors": model_data("Vector Model")
                    | {
                        "metadata": {config.id: None},
                        "capabilities": model_data()["capabilities"]
                        | {
                            "output_modalities": ["embeddings"],
                            "task_types": ["text_embedding"],
                            "task_options": {"text_embedding": {"parameters": {}}},
                        },
                    },
                    "removed": _existing_model("Removed from primary", []),
                    "unscoped": model_data("Unscoped") | {"connections": None},
                    "membership": {"connections": [{}]},
                    "modalities": {
                        "connections": [secondary.id],
                        "capabilities": {"input_modalities": [{}]},
                    },
                    "pointer": {"canonical": {"id": 1}},
                },
            }
        ),
        encoding="utf-8",
    )

    report = await MODEL_DB_WORKERS.run(fetched.write, tmp_path)
    assert report["model_count"] == 7

    registry = ModelRegistry.load(tmp_path)
    assert registry.get(config.id, "unscoped").connections == (secondary.id,)
    assert registry.get(config.id, "membership").connections == (primary.id,)
    assert set(registry.get(config.id, "modalities").connections) == {primary.id, secondary.id}
    assert "canonical" not in read_models_file(tmp_path, "simple.json")["models"]["pointer"]
    shared = registry.get(config.id, "shared")
    assert set(shared.connections) == {primary.id, secondary.id}
    assert shared.context_window_for(primary.id) == 8_000
    assert shared.context_window_for(secondary.id) == 10_000
    assert registry.get(config.id, "removed").connections == (secondary.id,)
    vectors = registry.get(config.id, "vectors")
    assert vectors.name == "Vector Model"
    assert vectors.context_window_for(primary.id) == 4096
    assert vectors.capabilities.output_modalities == ("embeddings",)
    assert vectors.capabilities.task_types == ("text_embedding",)
    assert "text_embedding" in vectors.capabilities.task_options


@respx.mock
@pytest.mark.asyncio
async def test_connection_refresh_replaces_only_its_own_catalog_entries(tmp_path: Path) -> None:
    config = openai_subscription_config()
    resources_dir = tmp_path / "resources"
    models_dir = resources_dir / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "openai.json").write_text(
        json.dumps(
            {
                "provider_id": "openai",
                "source": "discovery",
                "fetched_at": "2026-05-08T19:08:00+00:00",
                "models": {
                    "gpt-5.2": _existing_model("GPT-5.2", ["api-key"]),
                    "gpt-future": _existing_model("Future Platform Model", ["api-key"])
                    | {
                        "context_window": 1_050_000,
                        "capabilities": {
                            **model_data("unused")["capabilities"],
                            "json_mode": False,
                        },
                    },
                    "stale": _existing_model("Stale Subscription Model", ["subscription"]),
                },
            }
        ),
        encoding="utf-8",
    )
    access_token = jwt_with_openai_account("acct_openai")
    mock_openai_codex_package()
    route = respx.get(f"{OPENAI_SUBSCRIPTION_MODELS_URL}?client_version=0.144.6").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [
                    {"slug": "gpt-5-codex", "display_name": "GPT-5 Codex", "visibility": "list"},
                    {
                        "slug": "gpt-future",
                        "display_name": "Future Codex",
                        "visibility": "list",
                        "context_window": 272_000,
                        "input_modalities": ["text", "image", "audio"],
                        "supported_parameters": ["tools", "response_format", "reasoning"],
                    },
                    {"slug": "codex-auto-review", "display_name": "Review", "visibility": "hide"},
                ]
            },
        )
    )

    result = await refresh_models(
        config, access_token, resources_dir, credential_connection=config.connections[0]
    )

    written = read_models_file(resources_dir, "openai.json")["models"]
    assert result["model_count"] == 3
    assert {model_id: data["connections"] for model_id, data in written.items()} == {
        "gpt-5.2": ["api-key"],
        "gpt-5-codex": ["subscription"],
        "gpt-future": ["api-key", "subscription"],
    }
    registry = ModelRegistry.load(resources_dir)
    assert registry.get("openai", "gpt-5.2").connections == ("api-key",)
    assert registry.get("openai", "gpt-5-codex").connections == ("subscription",)
    shared = registry.get("openai", "gpt-future")
    assert shared.context_window_for("api-key") == 1_050_000
    assert shared.context_window_for("subscription") == 272_000
    assert shared.context_window == 272_000
    assert shared.capabilities.json_mode is True
    assert "audio_input" in shared.capabilities.task_types
    assert "speech_to_text" not in shared.capabilities.task_types
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == f"Bearer {access_token}"
    assert headers["chatgpt-account-id"] == "acct_openai"

    # Reverse the refresh order: a sparse Platform listing plus a larger public
    # limit must not rewrite the retained Subscription limit or its richer facts.
    platform_config, platform = _openai_platform()
    catalog = ModelsDevCatalog(
        {
            "models": {
                "other/unrelated": {
                    "reasoning": False,
                    "modalities": {"input": ["text"], "output": ["text"]},
                    "limit": {"context": 32768, "output": 4096},
                }
            },
            "providers": {
                "openai": {
                    "models": {
                        "gpt-future": {
                            "reasoning": True,
                            "modalities": {"input": ["text", "image"], "output": ["text"]},
                            "limit": {"context": 1_050_000, "output": 128_000},
                        }
                    }
                }
            },
        }
    )
    platform_route = respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "gpt-future", "object": "model"}]})
    )
    await refresh_models(
        platform_config,
        API_KEY,
        resources_dir,
        credential_connection=platform,
        models_dev_catalog=catalog,
    )
    shared = ModelRegistry.load(resources_dir).get("openai", "gpt-future")
    assert shared.context_window_for("api-key") == 1_050_000
    assert shared.context_window_for("subscription") == 272_000
    assert shared.capabilities.json_mode is True
    assert shared.capabilities.vision is True

    # Without the public feed, carry forward this Connection's own earlier
    # value, not the smaller Model fallback belonging to Subscription.
    await refresh_models(platform_config, API_KEY, resources_dir, credential_connection=platform)
    shared = ModelRegistry.load(resources_dir).get("openai", "gpt-future")
    assert shared.context_window_for("api-key") == 1_050_000
    assert shared.context_window_for("subscription") == 272_000
    assert shared.capabilities.json_mode is True

    # An actual reported change on that same Connection replaces its own limit
    # and Provider-wide facts; missing facts alone never assert a new denial.
    platform_route.mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "gpt-future",
                        "object": "model",
                        "context_window": 900_000,
                        "json_mode": False,
                    }
                ]
            },
        )
    )
    await refresh_models(
        platform_config,
        API_KEY,
        resources_dir,
        credential_connection=platform,
        models_dev_catalog=catalog,
    )
    shared = ModelRegistry.load(resources_dir).get("openai", "gpt-future")
    assert shared.context_window_for("api-key") == 900_000
    assert shared.context_window_for("subscription") == 272_000
    assert shared.capabilities.json_mode is False

    route.mock(return_value=httpx.Response(200, json={"models": []}))
    await refresh_models(
        config, access_token, resources_dir, credential_connection=config.connections[0]
    )
    remaining = read_models_file(resources_dir, "openai.json")["models"]["gpt-future"]
    assert remaining["connections"] == ["api-key"]
    assert remaining["context_window"] == 900_000
    assert "connection_context_windows" not in remaining

    # Without a canonical fallback, a newly serving Connection stays unknown;
    # carry-forward must not copy the sibling Connection's private limit.
    route.mock(
        return_value=httpx.Response(
            200, json={"models": [{"slug": "gpt-future", "visibility": "list"}]}
        )
    )
    await refresh_models(
        config, access_token, resources_dir, credential_connection=config.connections[0]
    )
    shared = ModelRegistry.load(resources_dir).get("openai", "gpt-future")
    assert shared.context_window is None
    assert shared.context_window_for("api-key") == 900_000
    assert shared.context_window_for("subscription") is None


def _secondary_openrouter() -> tuple[ProviderConfig, ConnectionConfig]:
    secondary = ConnectionConfig(
        id="secondary",
        type="api_key",
        label="Secondary",
        auth=AuthConfig(header="x-api-key", prefix="Token ", credential_key="SECONDARY_KEY"),
    )
    config = openrouter_config()
    return replace(config, connections=[*config.connections, secondary]), secondary


def _keyless_localhost() -> tuple[ProviderConfig, ConnectionConfig]:
    class CatalogAdapter(OpenAICompatibleAdapter):
        @classmethod
        def discovery_params(cls, *, connection: ConnectionConfig | None = None) -> dict[str, str]:
            return {"family": "A+B & C"}

    connection = keyless_connection()
    config = simple_compatible_config(
        id="localhost",
        base_url="http://localhost:9999/v1",
        models_endpoint="/models?installed=true",
        extension_adapter=CatalogAdapter,
        connections=[connection],
    )
    return config, connection


def _codex_subscription() -> tuple[ProviderConfig, ConnectionConfig]:
    config = openai_subscription_config()
    return config, config.connections[0]


def _openai_platform() -> tuple[ProviderConfig, ConnectionConfig]:
    platform = api_key_connection("OPENAI_API_KEY", models_endpoint="/models")
    config = openai_subscription_config()
    return replace(config, connections=[platform, *config.connections]), platform


_CODEX_TOKEN = jwt_with_openai_account("acct_openai")
_CODEX_HEADERS = {
    "Authorization": f"Bearer {_CODEX_TOKEN}",
    "chatgpt-account-id": "acct_openai",
    "OpenAI-Beta": "responses=experimental",
    "originator": "vbot",
}


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "package_version", "credential", "expected_url", "expected_headers"),
    [
        pytest.param(
            _codex_subscription,
            "0.144.6",
            _CODEX_TOKEN,
            f"{OPENAI_SUBSCRIPTION_MODELS_URL}?client_version=0.144.6",
            _CODEX_HEADERS,
            id="connection-endpoint-and-current-codex-version",
        ),
        pytest.param(
            _codex_subscription,
            "next",
            _CODEX_TOKEN,
            f"{OPENAI_SUBSCRIPTION_MODELS_URL}?client_version=0.177.3",
            _CODEX_HEADERS,
            id="bad-package-metadata-falls-back",
        ),
        pytest.param(
            _openai_platform,
            None,
            API_KEY,
            "https://api.openai.com/v1/models",
            {"Authorization": f"Bearer {API_KEY}"},
            id="openai-platform-without-codex-routing",
        ),
        pytest.param(
            _secondary_openrouter,
            None,
            API_KEY,
            "https://openrouter.ai/api/v1/models?output_modalities="
            "text%2Ctranscription%2Cspeech%2Cimage%2Caudio%2Cvideo%2Cembeddings%2Cdecisions",
            {"X-Title": "vBot", "x-api-key": f"Token {API_KEY}"},
            id="selected-connection-auth",
        ),
        pytest.param(
            _keyless_localhost,
            None,
            "",
            "http://localhost:9999/v1/models?installed=true&family=A%2BB+%26+C",
            {},
            id="keyless-connection-sends-no-auth",
        ),
    ],
)
async def test_discovery_request_resolves_the_selected_connection(
    target: Any,
    package_version: str | None,
    credential: str,
    expected_url: str,
    expected_headers: dict[str, str],
) -> None:
    config, connection = target()
    if package_version is not None:
        mock_openai_codex_package(package_version)

    request = await build_discovery_request(config, connection)

    assert request.url == expected_url
    assert request.base_url == (connection.base_url or config.base_url)
    assert request.headers(credential) == expected_headers


@pytest.mark.asyncio
async def test_connection_without_models_endpoint_is_rejected(tmp_path: Path) -> None:
    config = simple_compatible_config(models_endpoint=None)
    connection = config.connections[0]

    with pytest.raises(ValueError, match="does not define a models_endpoint"):
        await build_discovery_request(config, connection)
    with pytest.raises(ValueError, match="does not define a models_endpoint"):
        await refresh_models(
            config, API_KEY, tmp_path / "resources", credential_connection=connection
        )


@respx.mock
@pytest.mark.asyncio
async def test_every_chat_adapter_has_a_discovery_normalizer() -> None:
    """A Provider refreshes its catalog through its own chat Adapter; Ollama Cloud
    chats over OpenAI compatibility but discovers through the Ollama-native API."""

    connection = keyless_connection()

    bound = {
        adapter: (
            await build_discovery_request(
                simple_compatible_config(adapter=adapter, connections=[connection]), connection
            )
        ).adapter_class
        for adapter in ADAPTER_TYPES
    }

    assert bound == {
        adapter: OllamaAdapter if adapter == "ollama_cloud" else adapter_class
        for adapter, adapter_class in ADAPTER_TYPES.items()
    }
