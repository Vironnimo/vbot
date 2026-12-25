"""Models: Provider-specific catalog projections through ``refresh_models``.

Each test drives one Provider's discovery hooks (primary and task
catalogs, per-model enrichment, Connection filters, models.dev enrichment)
end to end: HTTP catalog -> raw dump and projection -> ``ModelRegistry``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from core.models import ModelQuery
from core.models.discovery import refresh_models
from core.models.models import ModelRegistry
from core.models.models_dev import ModelsDevCatalog
from core.providers import OpenCodeGoAdapter, OpenCodeZenAdapter
from core.providers._wire_profile_files import (
    WIRE_PROFILE_FORMAT_VERSION,
    parse_wire_profile_file,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig

from .discovery_test_support import (
    API_KEY,
    FIXTURES_DIR,
    GITHUB_COPILOT_MODELS_URL,
    OPENCODE_GO_MODELS_URL,
    OPENROUTER_IMAGE_MODELS_URL,
    OPENROUTER_MODELS_URL,
    OPENROUTER_VIDEO_MODELS_URL,
    api_key_connection,
    fixture_models_dev_catalog,
    github_copilot_config,
    keyless_connection,
    model_data,
    opencode_go_config,
    openrouter_config,
    raw_openrouter_model,
    read_models_file,
    simple_compatible_config,
)


@respx.mock
@pytest.mark.asyncio
async def test_opencode_zen_writes_admitted_models_and_merges_connections(tmp_path: Path) -> None:
    """New Models use defaults; only exact known restrictions deny admission.

    A refresh without models.dev keeps what earlier enrichment projected.
    """
    resources_dir = tmp_path / "resources"
    config = ProviderConfig(
        id="opencode-zen",
        name="OpenCode Zen",
        adapter="opencode_zen",
        base_url="https://opencode.ai/zen/v1",
        connections=[
            api_key_connection("OPENCODE_API_KEY", models_endpoint="/models"),
            ConnectionConfig(
                id="account",
                type="oauth",
                label="OpenCode Account",
                auth=AuthConfig(header="Authorization", prefix="Bearer "),
                models_endpoint="/models",
            ),
        ],
        defaults={"max_tokens": 8192},
        models_endpoint="/models",
        models_dev_id="opencode",
        catalog_exclusions=frozenset({"glm-5"}),
    )
    modalities = {"input": ["text", "image", "video", "audio", "pdf"], "output": ["text"]}

    def section_model(model_id: str, npm: str | None = None) -> dict[str, Any]:
        return {"id": model_id, "name": model_id, **({"provider": {"npm": npm}} if npm else {})}

    catalog = ModelsDevCatalog(
        {
            "models": {
                "google/gemini-3.5-flash": {
                    "id": "google/gemini-3.5-flash",
                    "name": "Gemini 3.5 Flash",
                    "modalities": modalities,
                    "reasoning": True,
                }
            },
            "providers": {
                "opencode": {
                    "id": "opencode",
                    "name": "OpenCode",
                    # The section's default package is no Model's protocol hint.
                    "npm": "@ai-sdk/openai-compatible",
                    "models": {
                        "gemini-3.5-flash": {
                            **section_model("gemini-3.5-flash", "@ai-sdk/google"),
                            "name": "Gemini 3.5 Flash",
                            "family": "gemini",
                            "limit": {"context": 1_048_576, "output": 65_536},
                            "cost": {"input": 1, "output": 2},
                            "modalities": modalities,
                            "reasoning": True,
                            "tool_call": True,
                            "reasoning_options": [
                                {"type": "effort", "values": ["minimal", "low", "medium", "high"]}
                            ],
                        },
                        "claude-future-6": section_model("claude-future-6", "@ai-sdk/anthropic"),
                        "unreviewed-future-model": section_model(
                            "unreviewed-future-model", "@ai-sdk/openai-compatible"
                        ),
                        "muse-spark-1.3-contributor-free": section_model(
                            "muse-spark-1.3-contributor-free", "@ai-sdk/openai"
                        ),
                    },
                }
            },
        }
    )
    live_ids = [
        "gemini-3.5-flash",
        "claude-future-6",
        "glm-5.1",
        "glm-5",
        "unreviewed-future-model",
        "deepseek-future-free",
        "muse-spark-1.3-contributor-free",
        "mimo-v2.6-flash-free",
    ]
    route = respx.get("https://opencode.ai/zen/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": item, "recommended_api": "messages"}
                    if item == "unreviewed-future-model"
                    else {"id": item}
                    for item in live_ids
                ]
            },
        )
    )

    counts = [
        (
            await refresh_models(
                config,
                credential,
                resources_dir,
                credential_connection=config.get_connection(connection_id),
                models_dev_catalog=catalog,
            )
        )["model_count"]
        for connection_id, credential in (("api-key", "api-key-secret"), ("account", "token"))
    ]

    written = read_models_file(resources_dir, "opencode-zen.json")["models"]
    gemini = written["gemini-3.5-flash"]
    assert counts == [6, 6]
    assert route.call_count == 2
    assert set(written) == {
        "gemini-3.5-flash",
        "claude-future-6",
        "glm-5.1",
        "unreviewed-future-model",
        "deepseek-future-free",
        "muse-spark-1.3-contributor-free",
    }
    assert gemini["connections"] == ["api-key", "account"]
    assert (gemini["context_window"], gemini["max_output_tokens"]) == (1_048_576, 65_536)
    assert gemini["capabilities"]["input_modalities"] == modalities["input"]
    assert written["claude-future-6"]["metadata"] == {"opencode_zen": {"npm": "@ai-sdk/anthropic"}}
    assert "metadata" not in written["glm-5.1"]

    registry = ModelRegistry.load(resources_dir)
    adapter = OpenCodeZenAdapter(
        config, "key", model_lookup=lambda model_id: registry.get("opencode-zen", model_id)
    )
    profiles = {model_id: adapter.wire_profile(model_id) for model_id in written}
    assert {
        model_id: (profile.protocol, profile.admission.state)
        for model_id, profile in profiles.items()
    } == {
        "gemini-3.5-flash": ("gemini", "available"),
        "claude-future-6": ("messages", "available"),
        "glm-5.1": ("chat_completions", "available"),
        "unreviewed-future-model": ("messages", "available"),
        "deepseek-future-free": ("chat_completions", "available"),
        "muse-spark-1.3-contributor-free": ("responses", "available"),
    }
    assert profiles["claude-future-6"].provenance["protocol"] == "catalog_hint"
    await adapter.aclose()

    # A refresh while models.dev is unreachable keeps every earlier enrichment,
    # so no hint-routed Model loses its protocol or admission.
    await refresh_models(
        config,
        "api-key-secret",
        resources_dir,
        credential_connection=config.get_connection("api-key"),
    )

    def without_connection_order(models: dict[str, Any]) -> dict[str, Any]:
        return {
            model_id: {**data, "connections": sorted(data["connections"])}
            for model_id, data in models.items()
        }

    after_outage = read_models_file(resources_dir, "opencode-zen.json")["models"]
    assert without_connection_order(after_outage) == without_connection_order(written)

    # A successful public feed can also omit one exact entry. Earlier facts
    # survive for Models the live endpoint still lists, but fresh facts win.
    route.mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": model_id,
                        **(
                            {
                                "context_window": 200000,
                                "max_output_tokens": 10000,
                                "reasoning": {"supported": False},
                            }
                            if model_id == "gemini-3.5-flash"
                            else {}
                        ),
                    }
                    for model_id in live_ids
                ]
            },
        )
    )
    await refresh_models(
        config,
        "api-key-secret",
        resources_dir,
        credential_connection=config.get_connection("api-key"),
        models_dev_catalog=fixture_models_dev_catalog(),
    )
    after_partial = read_models_file(resources_dir, "opencode-zen.json")["models"]
    refreshed_gemini = after_partial["gemini-3.5-flash"]
    assert set(after_partial) == set(written)
    assert (refreshed_gemini["context_window"], refreshed_gemini["max_output_tokens"]) == (
        200000,
        10000,
    )
    assert refreshed_gemini["capabilities"]["reasoning"] == {"supported": False}
    assert refreshed_gemini["metadata"] == gemini["metadata"]
    assert refreshed_gemini["pricing"] == gemini["pricing"]
    assert refreshed_gemini["capabilities"]["input_modalities"] == modalities["input"]
    loaded = ModelRegistry.load(resources_dir)
    assert "gemini-3.5-flash" in {
        model.model_id for _, model in loaded.query(ModelQuery(tasks=("file_understanding",)))
    }
    new_model = loaded.get("opencode-zen", "deepseek-future-free")
    assert new_model.context_window is None
    assert new_model.max_output_tokens is None
    assert new_model.pricing is None
    assert new_model.capabilities.tools is True
    assert "chat" in new_model.capabilities.task_types


@respx.mock
@pytest.mark.asyncio
async def test_refresh_admits_by_the_wire_files_it_is_given(tmp_path: Path) -> None:
    """A Runtime's wire data, Custom Provider blocks included, decides what is written."""
    config = simple_compatible_config()
    wire_file = parse_wire_profile_file(
        "simple",
        {
            "format_version": WIRE_PROFILE_FORMAT_VERSION,
            "rules": [
                {
                    "when": {"ids": ["old-model"]},
                    "set": {"admission": {"state": "retired", "message": "gone"}},
                }
            ],
        },
        source="test",
        report=pytest.fail,
    )
    assert wire_file is not None
    respx.get("https://simple.example/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "old-model"}, {"id": "new-model"}]})
    )

    await refresh_models(
        config,
        API_KEY,
        tmp_path,
        credential_connection=config.get_connection("api-key"),
        wire_files={"simple": wire_file},
    )

    assert set(read_models_file(tmp_path, "simple.json")["models"]) == {"new-model"}


@respx.mock
@pytest.mark.asyncio
async def test_opencode_go_projects_its_catalog_without_excluded_models(tmp_path: Path) -> None:
    resources_dir = tmp_path / "resources"
    config = opencode_go_config(catalog_exclusions=frozenset({"broken-preview"}))
    native = {
        "id": "future-chat",
        "type": "chat",
        "name": "Future Chat",
        "go": {"zdr": True},
        "api": {"chat-completions": {"compatibility": {"reasoning_field": "reasoning_content"}}},
        "capabilities": {
            "tools": {"supported": False},
            "structured_output": True,
            "reasoning": {"supported": True, "effort": ["max"]},
            "temperature": False,
            "top_p": False,
            "top_k": False,
        },
        "modalities": {
            "input": [
                "text",
                "image/jpeg",
                "image/png",
                "application/pdf",
                "audio/mpeg",
                "video/mp4",
            ],
            "output": ["text"],
        },
        "limit": {"context": 32768, "input": 24576, "output": 8192},
        "cost": {"text": {"input": {"price": 1}, "output": {"price": 2}}},
    }
    catalog = ModelsDevCatalog(
        {
            "models": {"future-chat": {"reasoning": False, "modalities": {"input": ["text"]}}},
            "providers": {
                "opencode-go": {
                    "id": "opencode-go",
                    "models": {
                        "future-chat": {
                            "id": "future-chat",
                            "provider": {"npm": "@ai-sdk/anthropic"},
                            "modalities": {"input": ["text", "image", "video"], "output": ["text"]},
                            "cost": {"input": 9, "output": 10},
                            "limit": {"context": 200000},
                            "reasoning": False,
                            "tool_call": True,
                        },
                    },
                }
            },
        }
    )
    route = respx.get(OPENCODE_GO_MODELS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    raw_openrouter_model(model_id="deepseek/deepseek-r1", name="DeepSeek R1"),
                    raw_openrouter_model(model_id="broken-preview", name="Broken"),
                    native,
                    {"id": "unavailable-codec", "api": {"interactions": {}}},
                ]
            },
        )
    )

    result = await refresh_models(config, API_KEY, resources_dir, models_dev_catalog=catalog)

    assert result["model_count"] == 2
    previous = read_models_file(resources_dir, "opencode-go.json")
    assert set(previous["models"]) == {
        "deepseek/deepseek-r1",
        "future-chat",
    }
    registry = ModelRegistry.load(resources_dir)
    model = registry.get("opencode-go", "deepseek/deepseek-r1")
    assert model.name == "DeepSeek R1"
    assert registry.get("opencode-go", "future-chat").metadata["opencode_go"]["zdr"] is True
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"

    # When the gateway's upstream catalog is down, identity still confirms
    # availability. A stale mirror cannot replace the Model's native wire.
    # The prior record may omit the default modalities implied by vision.
    sparse = previous["models"][model.model_id]["capabilities"]
    sparse.pop("input_modalities")
    sparse.pop("output_modalities")
    (resources_dir / "models" / "opencode-go.json").write_text(
        json.dumps(previous), encoding="utf-8"
    )
    route.mock(
        return_value=httpx.Response(
            200, json={"data": [{"id": "future-chat"}, {"id": model.model_id}]}
        )
    )
    await refresh_models(config, API_KEY, resources_dir, models_dev_catalog=catalog)
    registry = ModelRegistry.load(resources_dir)
    assert registry.get("opencode-go", model.model_id) == model
    future = registry.get("opencode-go", "future-chat")
    assert future.name == "Future Chat"
    assert "zdr" not in future.metadata["opencode_go"]
    assert future.pricing is not None
    assert future.pricing.source == "opencode-go:future-chat"
    assert (future.pricing.rates.input, future.pricing.rates.output) == (1, 2)
    assert (future.context_window, future.max_output_tokens) == (32768, 8192)
    assert future.capabilities.input_modalities == ("text", "image", "audio")
    assert "speech_to_text" in future.capabilities.task_types
    for task in ("file_understanding", "video_understanding"):
        assert registry.query(ModelQuery(tasks=(task,))) == []
    assert future.capabilities.tools is False and future.capabilities.json_mode is True
    assert future.capabilities.supported_parameters == ("response_format",)
    assert future.capabilities.reasoning.levels == ("max",)
    adapter = OpenCodeGoAdapter(config, API_KEY, model_lookup=lambda _: future)
    try:
        assert adapter.wire_profile("future-chat").protocol == "chat_completions"
        assert adapter.input_token_limit("future-chat") == 24576
        sent = respx.post("https://opencode-go.example/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        )
        await adapter.send(
            [{"role": "user", "content": "ok"}],
            model_id="future-chat",
            temperature=0.2,
            top_p=0.7,
            top_k=4,
        )
        assert {"temperature", "top_p", "top_k"}.isdisjoint(
            json.loads(sent.calls.last.request.content)
        )
    finally:
        await adapter.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_github_copilot_projects_selectable_models_and_their_metadata(
    tmp_path: Path,
) -> None:
    resources_dir = tmp_path / "resources"
    payload = json.loads(
        (FIXTURES_DIR / "github_copilot_models_raw.json").read_text(encoding="utf-8")
    )
    selectable = {entry["id"] for entry in payload["data"]}
    # Hidden, non-chat and websocket-only entries are not projected.
    payload["data"] += [
        {
            "id": "hidden-chat",
            "name": "Hidden Chat",
            "model_picker_enabled": False,
            "capabilities": {"type": "chat", "supports": {}},
        },
        {
            "id": "embedding-only",
            "name": "Embedding Only",
            "capabilities": {"type": "embeddings", "supports": {}},
        },
        {
            "id": "websocket-only",
            "name": "Websocket Only",
            "supported_endpoints": ["ws:/responses"],
            "capabilities": {"type": "chat", "supports": {}},
        },
    ]
    route = respx.get(GITHUB_COPILOT_MODELS_URL).mock(
        return_value=httpx.Response(200, json=payload)
    )

    result = await refresh_models(github_copilot_config(), API_KEY, resources_dir)

    written = read_models_file(resources_dir, "github-copilot.json")["models"]
    assert result["model_count"] == len(selectable)
    assert set(written) == selectable
    assert written["gpt-5-mini"]["metadata"]["github_copilot"] == {
        "family": "gpt-5-mini",
        "parallel_tool_calls": True,
        "reasoning_efforts": ["low", "medium", "high"],
        "streaming": True,
        "structured_outputs": True,
        "supported_endpoints": ["/chat/completions", "/responses", "ws:/responses"],
        "tool_calls": True,
        "vendor": "Azure OpenAI",
        "version": "gpt-5-mini",
    }
    registry = ModelRegistry.load(resources_dir)
    gpt_4o = registry.get("github-copilot", "gpt-4o")
    assert (gpt_4o.capabilities.vision, gpt_4o.context_window, gpt_4o.max_output_tokens) == (
        True,
        128000,
        4096,
    )
    assert registry.get("github-copilot", "gemini-2.5-pro").capabilities.reasoning.supported
    assert registry.get("github-copilot", "gpt-5-mini").metadata["github_copilot"][
        "supported_endpoints"
    ] == ("/chat/completions", "/responses", "ws:/responses")
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert headers["Copilot-Integration-Id"] == "vbot"


@respx.mock
@pytest.mark.asyncio
async def test_nous_projects_agent_models_for_the_selected_connection(tmp_path: Path) -> None:
    resources_dir = tmp_path / "resources"
    connection = ConnectionConfig(
        id="subscription",
        type="oauth",
        label="Portal Login",
        auth=AuthConfig(header="Authorization", prefix="Bearer "),
        models_endpoint="/models",
    )
    config = ProviderConfig(
        id="nous",
        name="Nous Portal",
        adapter="nous",
        base_url="https://inference-api.nousresearch.com/v1",
        connections=[connection],
        defaults={"max_tokens": 32000},
    )
    route = respx.get("https://inference-api.nousresearch.com/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "vendor/agent-model",
                        "name": "Agent Model",
                        "supported_parameters": ["tools", "reasoning"],
                        "context_length": 200000,
                        "top_provider": {"max_completion_tokens": 64000},
                    },
                    {"id": "Hermes-4-70B", "name": "Hermes 4 70B"},
                ]
            },
        )
    )

    result = await refresh_models(
        config, "nous-oauth-jwt", resources_dir, credential_connection=connection
    )

    written = read_models_file(resources_dir, "nous.json")["models"]
    assert result["model_count"] == 1
    assert set(written) == {"vendor/agent-model"}
    assert written["vendor/agent-model"]["connections"] == ["subscription"]
    assert written["vendor/agent-model"]["max_output_tokens"] == 32000
    assert route.calls.last.request.headers["authorization"] == "Bearer nous-oauth-jwt"


@respx.mock
@pytest.mark.asyncio
async def test_stepfun_direct_refresh_keeps_other_connection_memberships(tmp_path: Path) -> None:
    """A refresh replaces only the refreshed Connection's memberships."""

    resources_dir = tmp_path / "resources"
    models_dir = resources_dir / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "stepfun.json").write_text(
        json.dumps(
            {
                "provider_id": "stepfun",
                "models": {
                    "step-3.7-flash": model_data() | {"connections": ["step-plan"]},
                    "step-3.5-flash": model_data() | {"connections": ["step-plan", "direct-api"]},
                    "step-router-v1": model_data() | {"connections": ["step-plan"]},
                    "retired": model_data() | {"connections": ["direct-api"]},
                },
            }
        ),
        encoding="utf-8",
    )
    direct = api_key_connection(
        "STEPFUN_DIRECT_API_KEY",
        id="direct-api",
        label="Direct API",
        mode="direct_api",
        models_endpoint="/models",
    )
    config = ProviderConfig(
        id="stepfun",
        name="StepFun",
        adapter="stepfun",
        base_url="https://api.stepfun.com/v1",
        connections=[direct],
        defaults={"temperature": 0.5},
        context_window=256000,
    )
    live_ids = ["step-3.7-flash", "step-router-v1", "step-tts-2", "step-future"]
    route = respx.get("https://api.stepfun.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": item} for item in live_ids]})
    )

    result = await refresh_models(
        config, "direct-token", resources_dir, credential_connection=direct
    )

    written = read_models_file(resources_dir, "stepfun.json")["models"]
    assert result["model_count"] == 4
    assert {model_id: data["connections"] for model_id, data in written.items()} == {
        "step-3.7-flash": ["step-plan", "direct-api"],
        "step-3.5-flash": ["step-plan"],
        "step-router-v1": ["step-plan"],
        "step-future": ["direct-api"],
    }
    assert route.calls.last.request.headers["authorization"] == "Bearer direct-token"


@respx.mock
@pytest.mark.asyncio
async def test_xai_subscription_uses_plain_oauth_discovery(tmp_path: Path) -> None:
    """xAI inherits the OpenAI catalog normalizer but not Codex account routing:
    its token carries no ChatGPT account claim and needs no ``client_version``."""

    resources_dir = tmp_path / "resources"
    subscription = ConnectionConfig(
        id="subscription",
        type="oauth",
        label="SuperGrok Login (Subscription)",
        auth=AuthConfig(header="Authorization", prefix="Bearer "),
        models_endpoint="/language-models",
    )
    config = ProviderConfig(
        id="xai",
        name="xAI",
        adapter="xai",
        base_url="https://api.x.ai/v1",
        connections=[subscription],
        defaults={"max_tokens": 8192},
    )
    route = respx.get("https://api.x.ai/v1/language-models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "grok-4.5",
                        "name": "Grok 4.5",
                        "input_modalities": ["text", "image"],
                        "output_modalities": ["text"],
                        "context_window": 500000,
                    }
                ]
            },
        )
    )

    result = await refresh_models(
        config, "xai-token-without-chatgpt-claim", resources_dir, credential_connection=subscription
    )

    written = read_models_file(resources_dir, "xai.json")["models"]
    request = route.calls.last.request
    assert result["model_count"] == 1
    assert (written["grok-4.5"]["name"], written["grok-4.5"]["connections"]) == (
        "Grok 4.5",
        ["subscription"],
    )
    assert request.headers["Authorization"] == "Bearer xai-token-without-chatgpt-claim"
    assert "chatgpt-account-id" not in request.headers
    assert "client_version" not in request.url.params


@respx.mock
@pytest.mark.asyncio
async def test_openai_platform_discovers_new_chat_models_and_typed_embeddings(
    tmp_path: Path,
) -> None:
    """Sparse chat entries stay selectable; known task endpoints do not become chat."""

    resources_dir = tmp_path / "resources"
    models_dir = resources_dir / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "openai.json").write_text(
        json.dumps(
            {
                "provider_id": "openai",
                "models": {
                    "gpt-5-codex": model_data() | {"connections": ["subscription"]},
                    "subscription-only": model_data() | {"connections": ["subscription"]},
                },
            }
        ),
        encoding="utf-8",
    )
    platform = api_key_connection("OPENAI_API_KEY", models_endpoint="/models")
    config = ProviderConfig(
        id="openai",
        name="OpenAI",
        adapter="openai",
        base_url="https://api.openai.com/v1",
        connections=[platform],
    )
    chat_ids = [
        "gpt-5.2",
        "gpt-5-codex",
        "gpt-future",
        "unknown-future-model",
        "gpt-future-2027-01-01",
        "ft:gpt-future:org:custom:id",
        "gpt-audio",
    ]
    embedding_ids = ["text-embedding-3-small", "text-embedding-ada-002"]
    task_ids = [
        "whisper-1",
        "gpt-image-2",
        "gpt-realtime-2",
        "gpt-live-1",
        "gpt-4o-transcribe",
        "gpt-4o-mini-tts",
        "omni-moderation-latest",
        "davinci-002",
        "gpt-3.5-turbo-instruct",
        "sora-2",
        "ft:davinci-002:org:custom:id",
    ]
    live_ids = [*chat_ids, *embedding_ids, *task_ids]
    route = respx.get("https://api.openai.com/v1/models").mock(
        return_value=httpx.Response(
            200, json={"data": [{"id": item, "object": "model"} for item in live_ids]}
        )
    )

    await refresh_models(config, API_KEY, resources_dir, credential_connection=platform)

    written = read_models_file(resources_dir, "openai.json")["models"]
    assert {model_id: data["connections"] for model_id, data in written.items()} == {
        **{model_id: ["api-key"] for model_id in [*chat_ids, *embedding_ids]},
        "gpt-5-codex": ["subscription", "api-key"],
        "subscription-only": ["subscription"],
    }
    registry = ModelRegistry.load(resources_dir, custom_providers={})
    for model_id in chat_ids:
        model = registry.get("openai", model_id)
        assert "chat" in model.capabilities.task_types
        assert model.capabilities.tools is True
        if model_id != "gpt-5-codex":
            assert model.capabilities.reasoning.supported is None
            assert model.context_window is None
            assert model.max_output_tokens is None
    small = registry.get("openai", "text-embedding-3-small")
    assert small.capabilities.task_types == ("text_embedding",)
    assert small.capabilities.supported_parameters == ("dimensions",)
    assert registry.get("openai", "text-embedding-ada-002").capabilities.supported_parameters == ()
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert "chatgpt-account-id" not in request.headers
    assert "client_version" not in request.url.params


def _ollama_config(connection: ConnectionConfig, **changes: Any) -> ProviderConfig:
    return ProviderConfig(
        **{
            "id": "ollama",
            "name": "Ollama",
            "adapter": "ollama",
            "base_url": "http://localhost:11434",
            "connections": [connection],
            "models_endpoint": "/api/tags",
        }
        | changes
    )


@respx.mock
@pytest.mark.asyncio
async def test_ollama_enriches_tags_through_api_show(tmp_path: Path) -> None:
    connection = keyless_connection()
    respx.get("http://localhost:11434/api/tags").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "ministral-3:8b",
                        "model": "ministral-3:8b",
                        "details": {"family": "mistral3"},
                    },
                    {
                        "name": "kimi-k2.6:cloud",
                        "model": "kimi-k2.6:cloud",
                        "remote_model": "kimi-k2.6",
                        "remote_host": "https://ollama.com:443",
                        "details": {"family": "kimi"},
                    },
                ]
            },
        )
    )
    show_responses = {
        "ministral-3:8b": {
            "capabilities": ["completion", "vision", "tools"],
            "model_info": {
                "general.architecture": "mistral3",
                "mistral3.context_length": 262144,
                "mistral3.rope.scaling.original_context_length": 16384,
            },
        },
        "kimi-k2.6:cloud": {"capabilities": ["completion", "tools", "thinking"], "model_info": {}},
    }
    show_route = respx.post("http://localhost:11434/api/show").mock(
        side_effect=lambda request: httpx.Response(
            200, json=show_responses[json.loads(request.content)["model"]]
        )
    )

    result = await refresh_models(
        _ollama_config(connection), "", tmp_path / "resources", credential_connection=connection
    )

    registry = ModelRegistry.load(tmp_path / "resources")
    local = registry.get("ollama", "ministral-3:8b")
    cloud = registry.get("ollama", "kimi-k2.6:cloud")
    assert result["model_count"] == 2
    assert show_route.call_count == 2
    assert (local.capabilities.tools, local.capabilities.vision) == (True, True)
    assert local.context_window == 262144
    assert local.metadata["ollama"] == {"local": True}
    assert local.connections == ("local",)
    assert cloud.capabilities.reasoning.supported is True
    assert cloud.metadata["ollama"] == {"remote": True}


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("thinking_values", [None, [False, "low", "high"]])
async def test_direct_ollama_cloud_catalog_is_remote_and_public(
    tmp_path: Path, thinking_values: list[Any] | None
) -> None:
    connection = api_key_connection(
        "OLLAMA_API_KEY", mode="cloud", catalog_requires_credentials=False
    )
    config = _ollama_config(connection, id="ollama-cloud", base_url="https://ollama.com")
    tags_route = respx.get("https://ollama.com/api/tags").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [{"name": "glm-5.1", "model": "glm-5.1", "details": {"family": "glm5.1"}}]
            },
        )
    )
    show_route = respx.post("https://ollama.com/api/show").mock(
        return_value=httpx.Response(
            200,
            json={
                "capabilities": ["completion", "tools", "thinking"],
                "model_info": {"general.architecture": "glm5.1", "glm5.1.context_length": 202752},
                **(
                    {"thinking": {"values": thinking_values}} if thinking_values is not None else {}
                ),
            },
        )
    )

    catalog = fixture_models_dev_catalog()
    catalog = ModelsDevCatalog(
        {
            "models": catalog.models,
            "providers": {
                **catalog.providers,
                "ollama-cloud": {
                    "models": {
                        "glm-5.1": {
                            "reasoning": True,
                            "reasoning_options": [{"type": "effort", "values": ["high", "max"]}],
                        }
                    }
                },
            },
        }
    )
    result = await refresh_models(
        config,
        "",
        tmp_path / "resources",
        credential_connection=connection,
        models_dev_catalog=catalog,
    )

    model = ModelRegistry.load(tmp_path / "resources").get("ollama-cloud", "glm-5.1")
    assert result["model_count"] == 1
    assert model.metadata["ollama"] == {"remote": True}
    assert model.connections == ("api-key",)
    assert model.context_window == 202752
    assert model.capabilities.reasoning.control == "levels"
    assert model.capabilities.reasoning.levels == (
        ("low", "high") if thinking_values is not None else ("high", "max")
    )
    assert "Authorization" not in tags_route.calls.last.request.headers
    assert "Authorization" not in show_route.calls.last.request.headers


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 500])
async def test_failed_ollama_enrichment_keeps_the_conservative_catalog(
    tmp_path: Path, status: int
) -> None:
    connection = keyless_connection()
    respx.get("http://localhost:11434/api/tags").mock(
        return_value=httpx.Response(
            200, json={"models": [{"model": "ministral-3:8b", "details": {"family": "mistral3"}}]}
        )
    )
    show_route = respx.post("http://localhost:11434/api/show").mock(
        return_value=httpx.Response(status, json={"error": "enrichment unavailable"})
    )

    result = await refresh_models(
        _ollama_config(connection), "", tmp_path / "resources", credential_connection=connection
    )

    model = ModelRegistry.load(tmp_path / "resources").get("ollama", "ministral-3:8b")
    assert result["model_count"] == 1
    assert show_route.call_count == 1
    assert (model.capabilities.tools, model.context_window) == (False, None)


def _catalog(*entries: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"data": list(entries)})


def _audio_model(model_id: str, output: str) -> dict[str, Any]:
    input_modalities = ["audio"] if output == "transcription" else ["text"]
    return raw_openrouter_model(
        model_id=model_id,
        name=model_id,
        input_modalities=input_modalities,
        output_modalities=[output],
    )


@respx.mock
@pytest.mark.asyncio
async def test_openrouter_merges_combined_and_task_catalogs(tmp_path: Path) -> None:
    """Fetch text and media together, then enrich and extend the image catalog."""

    resources_dir = tmp_path / "resources"
    gpt_audio = raw_openrouter_model(
        model_id="openai/gpt-audio", name="GPT Audio", output_modalities=["text", "audio"]
    )
    catalog = respx.get(OPENROUTER_MODELS_URL).mock(
        return_value=_catalog(
            raw_openrouter_model(model_id="openai/gpt-4o", name="GPT-4o"),
            gpt_audio,
            raw_openrouter_model(
                model_id="recraft/recraft-v3", name="Recraft V3", output_modalities=["image"]
            ),
            _audio_model("openai/whisper-1", "transcription"),
            _audio_model("openai/gpt-4o-mini-tts", "speech"),
        )
    )
    respx.get(OPENROUTER_IMAGE_MODELS_URL).mock(
        return_value=_catalog(
            {
                "id": "recraft/recraft-v3",
                "name": "Recraft: Recraft V3",
                "supported_parameters": {"n": {"type": "range", "min": 1, "max": 6}},
            },
            {
                "id": "future-lab/pixel-marvel",
                "name": "Pixel Marvel",
                "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]},
                "supported_parameters": {
                    "aspect_ratio": {"type": "enum", "values": ["1:1", "16:9"]}
                },
            },
        )
    )
    respx.get(f"{OPENROUTER_IMAGE_MODELS_URL}/recraft/recraft-v3/endpoints").mock(
        return_value=httpx.Response(
            200,
            json={
                "endpoints": [
                    {
                        "provider_slug": "recraft",
                        "allowed_passthrough_parameters": ["style", "controls"],
                    }
                ]
            },
        )
    )
    respx.get(f"{OPENROUTER_IMAGE_MODELS_URL}/future-lab/pixel-marvel/endpoints").mock(
        return_value=httpx.Response(200, json={"endpoints": []})
    )
    respx.get(OPENROUTER_VIDEO_MODELS_URL).mock(return_value=_catalog())

    result = await refresh_models(openrouter_config(), API_KEY, resources_dir)

    assert catalog.call_count == 1
    written = read_models_file(resources_dir, "openrouter.json")["models"]
    assert result["model_count"] == 6
    assert set(written) == {
        "openai/gpt-4o",
        "openai/gpt-audio",
        "openai/whisper-1",
        "openai/gpt-4o-mini-tts",
        "recraft/recraft-v3",
        "future-lab/pixel-marvel",
    }
    recraft = written["recraft/recraft-v3"]
    assert recraft["name"] == "Recraft V3"
    assert recraft["capabilities"]["task_options"]["image_generation"] == {
        "parameters": {"n": {"type": "range", "min": 1, "max": 6}},
        "passthrough": {"recraft": ["controls", "style"]},
    }
    pixel = ModelRegistry.load(resources_dir).get("openrouter", "future-lab/pixel-marvel")
    assert pixel.name == "Pixel Marvel"
    assert pixel.capabilities.task_options["image_generation"]["parameters"]["aspect_ratio"][
        "values"
    ] == ("1:1", "16:9")


@respx.mock
@pytest.mark.asyncio
async def test_failed_optional_openrouter_catalogs_do_not_block_the_refresh(
    tmp_path: Path,
) -> None:
    resources_dir = tmp_path / "resources"
    rejected = httpx.Response(400, text="Invalid request")
    main = _catalog(raw_openrouter_model(model_id="model-a", name="Model A"))
    respx.get(OPENROUTER_MODELS_URL).mock(return_value=main)
    respx.get(OPENROUTER_IMAGE_MODELS_URL).mock(return_value=rejected)
    respx.get(OPENROUTER_VIDEO_MODELS_URL).mock(return_value=_catalog())

    result = await refresh_models(openrouter_config(), API_KEY, resources_dir)

    written = read_models_file(resources_dir, "openrouter.json")["models"]
    assert result["model_count"] == 1
    assert "task_options" not in written["model-a"]["capabilities"]
    assert ModelRegistry.load(resources_dir).get("openrouter", "model-a").name == "Model A"
