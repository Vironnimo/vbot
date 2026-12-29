"""Model catalog RPCs: ``model.list``, ``model.get`` and ``provider.routing_options``.

``model.refresh_db`` lives in ``test_model_methods_refresh.py``.
"""

from __future__ import annotations

import asyncio
import threading
from copy import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, override

import pytest

from core.models import Capabilities, Model, ReasoningCapabilities
from core.providers._wire_profile_files import parse_wire_profile_file
from core.providers.account_catalogs import ModelAccountRoutes
from core.providers.credentials import ProviderCredentialResolver
from core.providers.providers import ProviderRegistry
from core.statistics import ModelRouteUse, StatisticsUnavailableError
from core.utils.errors import StorageError
from core.utils.workers import settle_before_cancelling
from server.rpc import model_methods
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    _no_models_dev_fetch,
    make_state,
    openrouter_provider,
    resource_changes,
    rpc_error,
    rpc_result,
)

__all__ = ["_no_models_dev_fetch"]


def _model(model_id: str, name: str, **fields: Any) -> Model:
    capabilities = {
        "vision": True,
        "tools": True,
        "json_mode": True,
        "reasoning": ReasoningCapabilities(supported=True),
        **fields.pop("capabilities", {}),
    }
    fields.setdefault("context_window", 256000)
    fields.setdefault("max_output_tokens", 32000)
    return Model(model_id=model_id, name=name, capabilities=Capabilities(**capabilities), **fields)


# ---------------------------------------------------------------------------
# model.list / model.get
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["model.list", "model.get"])
async def test_model_read_keeps_credential_state_until_its_projection_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    await rpc_result(
        state, "provider.set_key", provider_id="openai", connection_id="openai:api-key", value="key"
    )
    entered = asyncio.Event()
    mutation_waiting = asyncio.Event()
    release = threading.Event()
    event_loop = asyncio.get_running_loop()
    snapshot = model_methods._model_access_snapshot

    class ObservedLock(asyncio.Lock):
        @override
        async def acquire(self) -> Literal[True]:
            if self.locked():
                mutation_waiting.set()
            return await super().acquire()

    def read_snapshot(runtime: Any, provider_ids: set[str]) -> Any:
        event_loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        return snapshot(runtime, provider_ids)

    state._settings_mutation_lock = ObservedLock()
    monkeypatch.setattr(model_methods, "_model_access_snapshot", read_snapshot)
    model_id = state.runtime.models._models["openai"][0].model_id
    params = {"model": f"openai/{model_id}"} if method == "model.get" else {}
    read = asyncio.create_task(rpc_result(state, method, **params))
    remove: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        remove = asyncio.create_task(
            rpc_result(
                state, "provider.unset_key", provider_id="openai", connection_id="openai:api-key"
            )
        )
        await asyncio.wait_for(mutation_waiting.wait(), 1)
        assert not remove.done()
        release.set()
        result = await read
        if method == "model.get":
            assert result["model"]["usable_connections"] == ["api-key"]
        else:
            assert any(model["provider_id"] == "openai" for model in result["models"])
        assert (await remove)["removed"]
    finally:
        release.set()
        await asyncio.gather(
            read, *([remove] if remove is not None else []), return_exceptions=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_failed", [False, True])
async def test_model_list_uses_one_connection_settings_read_or_live_checks_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_failed: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    reads = 0

    def settings() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if snapshot_failed and reads == 1:
            raise StorageError("temporary failure")
        return {"connections": {"openai:api-key": True}}

    resources = Path(__file__).resolve().parents[3] / "resources"
    providers = ProviderRegistry({"openai": ProviderRegistry.load(resources).get("openai")})
    credentials = ProviderCredentialResolver(
        providers,
        process_env={"OPENAI_API_KEY": "test-key"},
        enabled_overrides_loader=lambda: settings()["connections"],
    )
    monkeypatch.setattr(state.runtime, "providers", providers)
    monkeypatch.setattr(
        type(state.runtime), "provider_credentials", property(lambda _: credentials)
    )
    monkeypatch.setattr(state.runtime.storage, "load_providers_settings", settings)
    result = await rpc_result(state, "model.list", provider_id="openai")

    assert result["models"]
    assert reads > 1 if snapshot_failed else reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["model.list", "model.get"])
async def test_model_read_retries_projection_if_catalog_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    state = make_state(tmp_path, StubAdapter())
    snapshot = model_methods._model_access_snapshot
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    projected = asyncio.Event()
    release = threading.Event()
    threads: list[int] = []

    def pause_initial_projection(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        result = snapshot(*args, **kwargs)
        if len(threads) == 1:
            loop.call_soon_threadsafe(projected.set)
            assert release.wait(2)
        return result

    monkeypatch.setattr(model_methods, "_model_access_snapshot", pause_initial_projection)
    params = {"provider_id": "openai"} if method == "model.list" else {"model": "openai/gpt-5.2"}
    read = asyncio.create_task(rpc_result(state, method, **params))
    try:
        async with asyncio.timeout(2):
            await projected.wait()
            state.runtime.models._models["openai"] = [
                _model("gpt-5.2", "Revised", connection_context_windows={"api-key": 1050000})
            ]
            state.runtime.models.catalog_revision += 1
            release.set()
            result = await read
    finally:
        release.set()
        await asyncio.gather(read, return_exceptions=True)

    (row,) = result["models"] if method == "model.list" else [result["model"]]
    assert row["name"] == "Revised"
    assert row["effective_context_window"] == 1050000
    assert len(threads) == 2 and event_loop_thread not in threads


@pytest.mark.asyncio
async def test_model_list_returns_all_models_across_providers_with_full_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-key")
    monkeypatch.delenv("OPENAI_OAUTH_TOKEN", raising=False)
    state = make_state(tmp_path, StubAdapter())
    monkeypatch.setattr(
        state.runtime.providers,
        "list_ids",
        lambda: ["openai", "anthropic", "ollama"],
    )
    state.runtime.models._models["openai"] = [
        state.runtime.models._models["openai"][1],
        state.runtime.models._models["openai"][0],
    ]

    result = await rpc_result(state, "model.list")

    assert result == {
        "models": [
            {
                "id": "anthropic/claude-sonnet-4-20250219",
                "provider_id": "anthropic",
                "model_id": "claude-sonnet-4-20250219",
                "name": "Claude Sonnet 4",
                "capabilities": {
                    "vision": True,
                    "tools": True,
                    "json_mode": False,
                    "effort_map": {"minimal": "low", "xhigh": "high", "max": "high"},
                    "reasoning": {
                        "supported": True,
                        "control": None,
                        "levels": [],
                        "mandatory": False,
                    },
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                    "supported_parameters": [],
                    "task_types": [
                        "chat",
                        "text_output",
                        "image_input",
                        "image_understanding",
                    ],
                },
                "context_window": 200000,
                "effective_context_window": 200000,
                "local": False,
                "max_output_tokens": 64000,
                "connections": [],
                "recommended_temperature": None,
                "recommended_top_p": None,
                "wire_profiles": {"api-key": {"wire_status": "inferred", "verified_at": None}},
            },
            {
                "id": "ollama/llama3.2",
                "provider_id": "ollama",
                "model_id": "llama3.2",
                "name": "Llama 3.2",
                "capabilities": {
                    "vision": False,
                    "tools": True,
                    "json_mode": False,
                    "reasoning": {
                        "supported": False,
                        "control": None,
                        "levels": [],
                        "mandatory": False,
                    },
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "supported_parameters": [],
                    "task_types": ["chat", "text_output"],
                },
                "context_window": 128000,
                "effective_context_window": 128000,
                "local": False,
                "max_output_tokens": 8192,
                "connections": [],
                "recommended_temperature": None,
                "recommended_top_p": None,
                "wire_profiles": {"api-key": {"wire_status": "inferred", "verified_at": None}},
            },
            {
                "id": "openai/gpt-4.1-mini",
                "provider_id": "openai",
                "model_id": "gpt-4.1-mini",
                "name": "GPT-4.1 mini",
                "capabilities": {
                    "vision": False,
                    "tools": True,
                    "json_mode": True,
                    "reasoning": {
                        "supported": False,
                        "control": None,
                        "levels": [],
                        "mandatory": False,
                    },
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "supported_parameters": [],
                    "task_types": ["chat", "text_output"],
                },
                "context_window": 128000,
                "effective_context_window": 128000,
                "local": False,
                "max_output_tokens": 16000,
                "connections": [],
                "recommended_temperature": None,
                "recommended_top_p": None,
                "wire_profiles": {"api-key": {"wire_status": "inferred", "verified_at": None}},
            },
            {
                "id": "openai/gpt-5.2",
                "provider_id": "openai",
                "model_id": "gpt-5.2",
                "name": "GPT-5.2",
                "capabilities": {
                    "vision": True,
                    "tools": True,
                    "json_mode": True,
                    "effort_map": {"minimal": "low", "xhigh": "high", "max": "high"},
                    "reasoning": {
                        "supported": True,
                        "control": None,
                        "levels": [],
                        "mandatory": False,
                    },
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                    "supported_parameters": [],
                    "task_types": [
                        "chat",
                        "text_output",
                        "image_input",
                        "image_understanding",
                    ],
                },
                "context_window": 256000,
                "effective_context_window": 256000,
                "local": False,
                "max_output_tokens": 32000,
                "connections": [],
                "recommended_temperature": None,
                "recommended_top_p": None,
                "wire_profiles": {"api-key": {"wire_status": "inferred", "verified_at": None}},
            },
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        # Ollama has no usable Connection, so its Models are never listed.
        pytest.param(
            {},
            [
                "anthropic/claude-sonnet-4-20250219",
                "openai/gpt-4.1-mini",
                "openai/gpt-5.2",
                "openai/gpt-image",
            ],
            id="usable-connections-only",
        ),
        pytest.param({"task": "image_generation"}, ["openai/gpt-image"], id="task"),
        pytest.param({"output_modality": "audio"}, [], id="output-modality"),
        pytest.param(
            {"capability": "tools", "min_context_window": 200000},
            ["anthropic/claude-sonnet-4-20250219", "openai/gpt-5.2"],
            id="capability-and-context-window",
        ),
        pytest.param(
            {"provider_id": "anthropic"},
            ["anthropic/claude-sonnet-4-20250219"],
            id="provider",
        ),
        pytest.param(
            {"provider_id": "OpenAI"},
            ["openai/gpt-4.1-mini", "openai/gpt-5.2", "openai/gpt-image"],
            id="provider-case-insensitive",
        ),
        pytest.param({"provider_id": "nonexistent"}, [], id="unknown-provider"),
        pytest.param({"query": "GPT 5"}, ["openai/gpt-5.2"], id="query"),
    ],
)
async def test_model_list_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    params: JsonObject,
    expected: list[str],
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.models._models["openai"].append(
        _model(
            "gpt-image",
            "GPT Image",
            capabilities={
                "tools": False,
                "json_mode": False,
                "reasoning": ReasoningCapabilities(supported=False),
                "input_modalities": ("text", "image"),
                "output_modalities": ("text", "image"),
            },
            context_window=128000,
        )
    )

    result = await rpc_result(state, "model.list", **params)

    assert [model["id"] for model in result["models"]] == expected


@pytest.mark.asyncio
async def test_model_catalog_only_reports_explicit_zdr_for_its_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    providers = ProviderRegistry.load(Path(__file__).resolve().parents[3] / "resources")
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    for provider_id in ("opencode-go", "opencode-zen", "ollama-cloud"):
        state.runtime.providers.add(providers.get(provider_id))
    confirmed = _model("shared", "Shared", metadata={"opencode_go": {"zdr": True}})
    state.runtime.models._models = {
        "opencode-go": [
            confirmed,
            _model("unknown", "Unknown"),
            _model("malformed", "Malformed", metadata={"opencode_go": {"zdr": "true"}}),
        ],
        "opencode-zen": [confirmed],
        "ollama-cloud": [
            _model("first", "First"),
            _model("second", "Second"),
            _model("excepted", "Excepted", metadata={"ollama_cloud": {"zdr": False}}),
        ],
    }
    for compact in (False, True):
        rows = (await rpc_result(state, "model.list", compact=compact))["models"]
        assert len(rows) == 7
        assert {row["id"]: row["zdr"] for row in rows if "zdr" in row} == {
            "opencode-go/shared": True,
            "ollama-cloud/first": True,
            "ollama-cloud/second": True,
        }
    detail = await rpc_result(state, "model.get", model="opencode-go/shared::api-key")
    assert detail["model"]["zdr"] is True


@pytest.mark.asyncio
async def test_model_list_outputs_per_model_connections_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The WebUI offers a Model only on the Connections its allowlist names; a
    Model whose allowlist matches no usable Connection is not listed at all."""

    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "oauth-token")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.models._models["openai"] = [
        _model("gpt-5.2", "GPT-5.2", connections=("api-key",)),
        _model("gpt-5.5", "GPT-5.5", connections=("oauth",)),
        _model("gpt-ghost", "GPT Ghost", connections=("subscription",)),
    ]

    result = await rpc_result(state, "model.list")

    by_id = {model["id"]: model for model in result["models"]}
    assert by_id["openai/gpt-5.2"]["connections"] == ["api-key"]
    assert by_id["openai/gpt-5.5"]["connections"] == ["oauth"]
    assert "openai/gpt-ghost" not in by_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fast_connection", ["oauth", "api-key"])
async def test_model_catalog_reports_wire_profiles_per_usable_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast_connection: str,
) -> None:
    """``model.list`` reports each usable Connection's wire status; ``model.get``
    adds the profile summary and the facts live traffic taught, as requests use them,
    until ``model.forget_wire_facts`` drops them."""

    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "oauth-token")
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    runtime.models._models["openai"] = [
        _model(
            "gpt-5.2",
            "GPT-5.2",
            capabilities={"supported_parameters": ("temperature", "tools", "top_p")},
            metadata={"openai": {"sampling": {"top_p": True, "temperature": True}}},
            recommended_temperature=0.0,
        ),
        runtime.models.get("openai", "gpt-4.1-mini"),
    ]
    wire_file = parse_wire_profile_file(
        "openai",
        {
            "format_version": 1,
            "connections": {"api-key": {"reasoning": {"snap": "up", "off": "lowest"}}},
            "family_defaults": [
                {
                    "when": {"connections": [fast_connection], "prefix": ["gpt-5.2"]},
                    "set": {"request": {"fast_mode": True}},
                }
            ],
            "models": {
                "gpt-5.2": {
                    "verified": {"date": "2026-09-30", "connections": ["api-key"]},
                    "set": {
                        "reasoning": {
                            "dialect": "reasoning_effort",
                            "levels": ["low", "high", "max"],
                        },
                        "replay": {"fidelity": "readable_only"},
                    },
                }
            },
        },
        source="openai.json",
        report=lambda issue: pytest.fail(issue),
    )
    assert wire_file is not None
    runtime.wire_profiles.replace_files({"openai": wire_file})
    before_learning = (await rpc_result(state, "model.list"))["models"]
    before_model = next(row for row in before_learning if row["id"] == "openai/gpt-5.2")
    assert before_model["capabilities"]["supported_parameters"] == ["temperature", "tools", "top_p"]
    verified = runtime.wire_profile("openai", "api-key", "gpt-5.2")
    sibling = runtime.wire_profile("openai", "oauth", "gpt-4.1-mini")
    runtime.wire_observations.record_rejected_parameter("openai", "oauth", "gpt-5.2", "top_p")
    runtime.wire_observations.record_exclusive_parameters(
        "openai", "oauth", "gpt-5.2", ("temperature", "top_k")
    )
    runtime.wire_observations.record_reasoning_field(
        "openai", "oauth", "gpt-5.2", "reasoning_content"
    )
    runtime.wire_observations.record_max_output_tokens("openai", "oauth", "gpt-5.2", 64000)
    runtime.wire_observations.record_context_window("openai", "oauth", "gpt-5.2", 272000)

    listed = {model["id"]: model for model in (await rpc_result(state, "model.list"))["models"]}
    compact = {
        model["id"]: model
        for model in (await rpc_result(state, "model.list", compact=True))["models"]
    }
    model = (await rpc_result(state, "model.get", model="openai/gpt-5.2"))["model"]
    pinned = (await rpc_result(state, "model.get", model="openai/gpt-5.2::api-key"))["model"]

    assert runtime.wire_profile("openai", "api-key", "gpt-5.2") is verified
    assert runtime.wire_profile("openai", "oauth", "gpt-4.1-mini") is sibling
    assert listed["openai/gpt-5.2"]["capabilities"]["supported_parameters"] == [
        "temperature",
        "tools",
    ]
    assert model["capabilities"]["supported_parameters"] == ["temperature", "tools"]
    assert pinned["capabilities"]["supported_parameters"] == ["temperature", "tools", "top_p"]
    bare_efforts = {"minimal": "low", "medium": "low", "xhigh": "high"}
    pinned_efforts = {"none": "low", "minimal": "low", "medium": "high", "xhigh": "max"}
    assert model["capabilities"]["effort_map"] == bare_efforts
    assert compact["openai/gpt-5.2"]["capabilities"]["effort_map"] == bare_efforts
    assert pinned["capabilities"]["effort_map"] == pinned_efforts
    assert listed["openai/gpt-5.2"]["wire_profiles"] == {
        "oauth": {
            "wire_status": "configured",
            "verified_at": None,
            **({"fast_mode": True} if fast_connection == "oauth" else {}),
        },
        "api-key": {
            "wire_status": "verified",
            "verified_at": "2026-09-30",
            "supported_parameters": ["temperature", "tools", "top_p"],
            "effort_map": pinned_efforts,
            **({"fast_mode": True} if fast_connection == "api-key" else {}),
        },
    }
    assert listed["openai/gpt-5.2"].get("fast_mode", False) is (fast_connection == "oauth")
    assert listed["openai/gpt-4.1-mini"]["wire_profiles"] == {
        "oauth": {"wire_status": "inferred", "verified_at": None},
        "api-key": {"wire_status": "inferred", "verified_at": None},
    }
    reduced = compact["openai/gpt-5.2"]
    assert "effective_context_window" not in reduced
    assert "local" not in reduced
    assert "recommended_top_p" not in reduced
    assert reduced["recommended_temperature"] == 0.0
    assert reduced["wire_profiles"] == {
        connection: {
            key: value
            for key, value in wire.items()
            if key != "supported_parameters" and value is not None
        }
        for connection, wire in listed["openai/gpt-5.2"]["wire_profiles"].items()
    }
    assert reduced["capabilities"] == {
        key: value
        for key, value in listed["openai/gpt-5.2"]["capabilities"].items()
        if key not in {"json_mode", "output_modalities", "supported_parameters"}
    }
    assert model["wire_profiles"] == {
        "oauth": {
            "wire_status": "configured",
            "verified_at": None,
            "protocol": "chat_completions",
            **({"fast_mode": True} if fast_connection == "oauth" else {}),
            "reasoning_dialect": "reasoning_effort",
            "reasoning_ladder": ["low", "high", "max"],
            "replay_fidelity": "readable_only",
            "learned": {
                "reasoning_field": "reasoning_content",
                "rejected_parameters": ["top_p"],
                "exclusive_parameters": [["temperature", "top_k"]],
                "rejected_efforts": [],
                "reasoning_returned": True,
                "max_output_tokens": 64000,
                "context_window": 272000,
            },
        },
        "api-key": {
            "wire_status": "verified",
            "verified_at": "2026-09-30",
            "protocol": "chat_completions",
            "supported_parameters": ["temperature", "tools", "top_p"],
            "effort_map": pinned_efforts,
            **({"fast_mode": True} if fast_connection == "api-key" else {}),
            "reasoning_dialect": "reasoning_effort",
            "reasoning_ladder": ["low", "high", "max"],
            "replay_fidelity": "readable_only",
            "learned": {
                "reasoning_field": None,
                "rejected_parameters": [],
                "exclusive_parameters": [],
                "rejected_efforts": [],
                "reasoning_returned": False,
                "max_output_tokens": None,
                "context_window": None,
            },
        },
    }

    refused = await rpc_error(
        state, "model.forget_wire_facts", model="openai/gpt-5.2", connection="nowhere"
    )
    forgotten = await rpc_result(
        state, "model.forget_wire_facts", model="openai/gpt-5.2", connection="openai:oauth"
    )
    model = (await rpc_result(state, "model.get", model="openai/gpt-5.2"))["model"]

    assert runtime.wire_profile("openai", "api-key", "gpt-5.2") is verified
    assert runtime.wire_profile("openai", "oauth", "gpt-4.1-mini") is sibling
    assert refused["code"] == "invalid_request"
    assert forgotten == {
        "provider_id": "openai",
        "model_id": "gpt-5.2",
        "connection_id": "oauth",
        "forgotten": 1,
    }
    assert model["wire_profiles"]["oauth"]["learned"]["rejected_parameters"] == []
    assert model["capabilities"]["supported_parameters"] == ["temperature", "tools", "top_p"]


@pytest.mark.asyncio
async def test_catalog_search_and_detail_use_the_selected_connections_media_and_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "token")
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    provider = runtime.providers.get("openai")
    runtime.models._models[provider.id] = [
        _model(
            "multimodal",
            "Multimodal",
            connection_context_windows={"api-key": 1050000},
            capabilities={
                "input_modalities": ("text", "image", "pdf", "audio"),
                # Native audio in Chat does not imply a transcription service.
                "task_types": (
                    "chat",
                    "text_output",
                    "image_input",
                    "image_understanding",
                    "file_input",
                    "file_understanding",
                    "audio_input",
                ),
            },
        )
    ]
    file = parse_wire_profile_file(
        provider.id,
        {
            "format_version": 1,
            "connections": {
                "oauth": {"media": {"types": ["audio/wav"]}},
                "api-key": {"media": {"types": ["image/png", "application/pdf", "audio/wav"]}},
            },
        },
        source="openai.json",
        report=lambda issue: pytest.fail(issue),
    )
    assert file is not None
    runtime.wire_profiles.replace_files({provider.id: file})

    result = await rpc_result(state, "model.list", provider_id=provider.id)
    (bare,) = result["models"]
    assert bare["capabilities"]["input_modalities"] == ["text", "audio"]
    assert bare["capabilities"]["vision"] is False
    assert bare["capabilities"]["task_types"] == ["chat", "text_output", "audio_input"]
    assert bare["wire_profiles"]["api-key"]["vision"] is True
    assert bare["wire_profiles"]["api-key"]["input_modalities"] == ["text", "image", "pdf", "audio"]
    assert bare["wire_profiles"]["api-key"]["effective_context_window"] == 1050000
    assert bare["effective_context_window"] == bare["context_window"] == 256000
    for filters in (
        {"capability": "vision"},
        {"input_modality": "image"},
        {"task": "image_understanding"},
        {"input_modality": "pdf"},
        {"task": "file_understanding"},
        {"min_context_window": 500000},
    ):
        result = await rpc_result(state, "model.list", provider_id=provider.id, **filters)
        assert result["models"] == []
        explicit = await rpc_result(
            state, "model.list", provider_id=provider.id, include_connection_matches=True, **filters
        )
        (match,) = explicit["models"]
        assert match["matched_id"] == bare["id"] + "::api-key"
        assert match["connection_label"] == "API Key"
        assert match["effective_context_window"] == 1050000
        assert match["capabilities"]["vision"] is True
        assert "file_understanding" in match["capabilities"]["task_types"]
        assert "speech_to_text" not in match["capabilities"]["task_types"]
        assert list(match["wire_profiles"]) == ["api-key"]
    pinned = (await rpc_result(state, "model.get", model=bare["id"] + "::api-key"))["model"]
    assert pinned["capabilities"]["vision"] is True
    assert "image_understanding" in pinned["capabilities"]["task_types"]
    assert pinned["effective_context_window"] == 1050000
    assert pinned["context_window"] == bare["context_window"]

    state.statistics_service = _RouteUsage([ModelRouteUse(bare["id"], "openai:api-key", 1)])
    for compact in (False, True):
        result = await rpc_result(
            state,
            "model.list",
            provider_id=provider.id,
            capability="vision",
            min_context_window=500000,
            sort="usage",
            compact=compact,
        )
        (preferred,) = result["models"]
        assert preferred["preferred_id"] == bare["id"] + "::api-key"
        assert preferred["capabilities"]["vision"] is True
        assert preferred["effective_context_window"] == 1050000
        assert preferred["wire_profiles"]["oauth"]["vision"] is False
        assert preferred["wire_profiles"]["oauth"]["effective_context_window"] == 256000
    monkeypatch.delenv("OPENAI_OAUTH_TOKEN")
    result = await rpc_result(
        state, "model.list", provider_id=provider.id, capability="vision", min_context_window=500000
    )
    assert [model["id"] for model in result["models"]] == [bare["id"]]


@pytest.mark.asyncio
async def test_minimum_context_filters_the_offered_window_without_switching_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "token")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.models._models["openai"] = [
        _model("local", "Local", context_window=131072, metadata={"openai": {"local": True}}),
        _model("unknown", "Unknown", context_window=None),
        _model("limited", "Limited", connection_context_windows={"api-key": 16384}),
    ]
    state.statistics_service = _RouteUsage([ModelRouteUse("openai/limited", "openai:api-key", 5)])
    params = {"provider_id": "openai", "min_context_window": 64000}
    result = await rpc_result(state, "model.list", **params)
    assert [row["id"] for row in result["models"]] == ["openai/limited"]
    result = await rpc_result(state, "model.list", sort="usage", **params)
    assert result["models"] == []

    # A match on the bare route still needs an explicit pin when the
    # preferred route differs. Unknown and local capped windows stay excluded.
    result = await rpc_result(
        state, "model.list", sort="usage", include_connection_matches=True, **params
    )
    (alternative,) = result["models"]
    assert alternative["matched_id"] == "openai/limited::oauth"
    assert alternative["preferred_id"] == "openai/limited::api-key"
    assert alternative["usage"]["calls"] == 5


@pytest.mark.asyncio
async def test_explicit_matches_only_expand_a_miss_and_respect_account_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "token")
    state = make_state(tmp_path, StubAdapter())
    connections = state.runtime.providers.get("openai").connections
    for key in ("team", "unavailable", "disabled"):
        connection = copy(connections[1])
        connection.id = key
        connection.label = key.title()
        connections.append(connection)
    state.runtime.disabled_connections.add("openai:disabled")
    state.runtime.models._models["openai"] = [
        _model(
            "small", "Small", context_window=1050000, connection_context_windows={"oauth": 272000}
        ),
        _model("large", "Large", context_window=1050000),
    ]
    state.statistics_service = _RouteUsage([ModelRouteUse("openai/small", "openai:oauth:work", 10)])
    monkeypatch.setattr(
        model_methods,
        "account_model_routes",
        lambda _credentials, _provider, route: ModelAccountRoutes(
            route,
            (("default", frozenset()), ("work", frozenset({"small", "large"})))
            if route != "openai:unavailable"
            else (("default", frozenset()),),
        ),
    )

    result = await rpc_result(
        state,
        "model.list",
        provider_id="openai",
        sort="usage",
        min_context_window=500000,
        include_connection_matches=True,
    )

    key, team, large = result["models"]
    assert [key["matched_id"], team["matched_id"]] == [
        "openai/small::api-key",
        "openai/small::team",
    ]
    for row, connection_id in ((key, "api-key"), (team, "team")):
        assert row["id"] == row["preferred_id"] == "openai/small"
        assert row["available_accounts"] == {connection_id: ["work"]}
        assert row["usage"]["group"] == "used"
    assert large["id"] == "openai/large"
    assert "matched_id" not in large
    assert list(large["wire_profiles"]) == ["oauth", "api-key", "team"]


@pytest.mark.asyncio
async def test_model_get_returns_complete_model_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.models._models["openai"].append(
        _model(
            "gpt-4o-mini-tts",
            "GPT-4o mini TTS",
            capabilities={
                "vision": False,
                "tools": False,
                "json_mode": False,
                "reasoning": ReasoningCapabilities(supported=False),
                "input_modalities": ("text",),
                "output_modalities": ("speech",),
                "supported_parameters": ("voice", "speed"),
                "supported_voices": ("en-us-harper:mai-voice-2", "de-de-klaus:mai-voice-2"),
                "task_options": {"text_to_speech": {"codec": "mp3"}},
            },
            context_window=None,
            max_output_tokens=None,
            family="gpt-4o",
            metadata={"source": "test"},
        )
    )

    model = (await rpc_result(state, "model.get", model="openai/gpt-4o-mini-tts"))["model"]

    assert model["id"] == "openai/gpt-4o-mini-tts"
    assert model["family"] == "gpt-4o"
    assert model["metadata"] == {"source": "test"}
    assert model["capabilities"]["supported_voices"] == [
        "de-de-klaus:mai-voice-2",
        "en-us-harper:mai-voice-2",
    ]
    assert model["capabilities"]["task_options"] == {"text_to_speech": {"codec": "mp3"}}
    assert model["capabilities"]["reasoning"] == {
        "supported": False,
        "control": None,
        "levels": [],
        "budget_max": None,
        "mandatory": False,
    }
    assert model["usable_connections"] == ["api-key"]

    monkeypatch.setattr(
        model_methods,
        "account_model_routes",
        lambda _credentials, _provider, route: ModelAccountRoutes(
            route, (("default", frozenset()), ("work", frozenset({"gpt-4o-mini-tts"})))
        ),
    )
    for account, allowed in (("default", []), ("work", ["api-key"])):
        detail = (
            await rpc_result(state, "model.get", model=f"openai/gpt-4o-mini-tts::api-key:{account}")
        )["model"]
        assert detail["capabilities"] == model["capabilities"]
        assert detail["usable_connections"] == allowed
        assert list(detail["wire_profiles"]) == allowed


class _RouteUsage:
    """Statistics that answer ``model_route_usage`` with fixed routes, or fail."""

    def __init__(self, routes: list[ModelRouteUse] | None) -> None:
        self.routes = routes
        self.since: list[datetime] = []

    async def model_route_usage_async(self, *, since: datetime) -> tuple[ModelRouteUse, ...]:
        self.since.append(since)
        if self.routes is None:
            raise StatisticsUnavailableError("Statistics are busy; retry shortly")
        return tuple(self.routes)


@pytest.mark.asyncio
@pytest.mark.parametrize("availability", ["ready", "busy", "slow"])
async def test_model_list_sorted_by_usage_puts_used_models_and_their_connections_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    availability: str,
) -> None:
    """A bare openai id resolves to oauth, the first usable Connection; the user's
    requests went through api-key, so the listed ids pin it."""

    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("OPENAI_OAUTH_TOKEN", "oauth-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.models._models["openai"].append(
        _model("gpt-5.5", "GPT-5.5", connections=("oauth",))
    )
    statistics = _RouteUsage(
        [
            ModelRouteUse("openai/gpt-5.2", "openai:api-key", 3),
            ModelRouteUse("openai/gpt-5.2", "openai:api-key:work", 9),
            # Requests recorded before Chat stored the Connection count for the Model only.
            ModelRouteUse("openai/gpt-5.2", "", 5),
            ModelRouteUse("openai/gpt-5.2", "openai:oauth", 2),
            ModelRouteUse("openai/gpt-5.5", "openai:oauth", 6),
            ModelRouteUse("gone/model", "gone:key", 99),
        ]
        if availability == "ready"
        else None
    )
    state.statistics_service = statistics

    release = asyncio.Event()
    reads: list[asyncio.Task[Any]] = []
    if availability == "slow":
        monkeypatch.setattr(model_methods, "MODEL_USAGE_WAIT_SECONDS", 0.0)

        async def rebuilding(*, since: datetime) -> tuple[ModelRouteUse, ...]:
            task = asyncio.current_task()
            assert task is not None
            reads.append(task)
            # Like a submitted Statistics worker, cancellation must wait for settlement.
            await settle_before_cancelling(release.wait())
            return ()

        monkeypatch.setattr(statistics, "model_route_usage_async", rebuilding)

    try:
        result = await rpc_result(state, "model.list", sort="usage")
        compact = await rpc_result(state, "model.list", sort="usage", compact=True)
    finally:
        release.set()
        await asyncio.gather(*reads, return_exceptions=True)
    if availability == "slow":
        assert len(reads) == 2 and all(read.cancelled() for read in reads)
    assert [row["id"] for row in compact["models"]] == [row["id"] for row in result["models"]]

    if availability != "ready":
        assert result["sort"] == "name"
        assert result["usage_unavailable"] is True
        assert [model["id"] for model in result["models"]] == [
            "anthropic/claude-sonnet-4-20250219",
            "openai/gpt-4.1-mini",
            "openai/gpt-5.2",
            "openai/gpt-5.5",
        ]
        return
    assert result["sort"] == "usage"
    assert result["usage_days"] == model_methods.MODEL_USAGE_DAYS
    assert datetime.now(UTC) - statistics.since[0] >= timedelta(days=30)
    assert [
        (model["preferred_id"], model["usage"]["group"], model["usage"]["calls"])
        for model in result["models"]
    ] == [
        ("openai/gpt-5.2::api-key", "used", 19),
        ("openai/gpt-5.5", "used", 6),
        # Unused, so it takes the Connection the user's requests used most for its Provider.
        ("openai/gpt-4.1-mini::api-key", "provider_used", 0),
        ("anthropic/claude-sonnet-4-20250219", "other", 0),
    ]
    by_id = {model["id"]: model for model in result["models"]}
    assert by_id["openai/gpt-5.2"]["usage"]["routes"] == [
        {"connection_id": "api-key", "calls": 12},
        {"connection_id": "oauth", "calls": 2},
    ]
    assert "routes" not in by_id["openai/gpt-4.1-mini"]["usage"]
    first, second, unused, other = compact["models"]
    assert first["preferred_id"] == "openai/gpt-5.2::api-key"
    assert first["usage"] == by_id["openai/gpt-5.2"]["usage"]
    assert "preferred_id" not in second
    assert unused["preferred_id"] == "openai/gpt-4.1-mini::api-key"
    assert "usage" not in unused
    assert "usage" not in other and "preferred_id" not in other


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named"),
    [
        ("model.list", {"provider_id": "openai", "extra": True}, "extra"),
        ("model.list", {"min_context_window": -1}, ""),
        ("model.list", {"include_connection_matches": 1}, "include_connection_matches"),
        ("model.list", {"sort": "recent"}, "use one of: name, usage"),
        ("model.get", {"model": "openai/gpt-4.1-mni"}, "did you mean: openai/gpt-4.1-mini"),
        ("model.get", {"model": "gpt-4.1-mini"}, "params.model must be '<provider>/<model-id>'"),
        ("provider.routing_options", {"provider_id": "openai"}, "does not expose routing"),
    ],
)
async def test_malformed_model_catalog_requests_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    params: JsonObject,
    named: str,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    state = make_state(tmp_path, StubAdapter())

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert named in error["message"]


# ---------------------------------------------------------------------------
# Local catalog auto-refresh budget
# ---------------------------------------------------------------------------


def _local_model() -> Model:
    return _model("local-fresh", "Local Fresh")


@pytest.mark.asyncio
@pytest.mark.parametrize("sweep_fails", [False, True])
async def test_model_list_waits_for_a_fast_local_catalog_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sweep_fails: bool,
) -> None:
    """A sweep that finishes within the budget is listed; a failing one degrades
    to the last known catalog instead of failing the listing."""

    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    state = make_state(tmp_path, StubAdapter())

    async def maybe_refresh_local_catalogs() -> None:
        if sweep_fails:
            raise RuntimeError("unexpected")
        state.runtime.models._models["openai"].append(_local_model())

    state.runtime.maybe_refresh_local_catalogs = maybe_refresh_local_catalogs

    result = await rpc_result(state, "model.list", provider_id="openai")

    listed = "openai/local-fresh" in [model["id"] for model in result["models"]]
    assert listed is not sweep_fails


@pytest.mark.asyncio
async def test_model_list_serves_the_stale_catalog_while_a_slow_sweep_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setattr(model_methods, "LOCAL_CATALOG_REFRESH_WAIT_SECONDS", 0.0)
    state = make_state(tmp_path, StubAdapter())
    release = asyncio.Event()
    finished = asyncio.Event()

    async def maybe_refresh_local_catalogs() -> None:
        await release.wait()
        if not finished.is_set():
            state.runtime.models._models["openai"].append(_local_model())
            finished.set()

    state.runtime.maybe_refresh_local_catalogs = maybe_refresh_local_catalogs
    try:
        stale = await rpc_result(state, "model.list", provider_id="openai")
        # The budget expired, but the sweep was not cancelled.
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=1.0)
        fresh = await rpc_result(state, "model.list", provider_id="openai")
    finally:
        release.set()
        await state.runtime.shutdown_catalog_refreshes()

    assert "openai/local-fresh" not in [model["id"] for model in stale["models"]]
    assert "openai/local-fresh" in [model["id"] for model in fresh["models"]]


@pytest.mark.asyncio
async def test_shutdown_cancels_and_drains_background_local_catalog_sweeps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_methods, "LOCAL_CATALOG_REFRESH_WAIT_SECONDS", 0.0)
    state = make_state(tmp_path, StubAdapter())
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def maybe_refresh_local_catalogs() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    state.runtime.maybe_refresh_local_catalogs = maybe_refresh_local_catalogs
    await rpc_result(state, "model.list")
    await asyncio.wait_for(started.wait(), timeout=1.0)

    await state.runtime.shutdown_catalog_refreshes()

    assert cancelled.is_set()


# ---------------------------------------------------------------------------
# provider.routing_options
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_routing_options_delegates_to_openrouter_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RoutingAdapter(StubAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.model_ids: list[str | None] = []
            self.closed = False

        async def routing_provider_options(
            self, model_id: str | None = None
        ) -> list[dict[str, str]]:
            self.model_ids.append(model_id)
            return [{"slug": "anthropic", "name": "Anthropic"}]

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    adapter = RoutingAdapter()
    state = make_state(tmp_path, adapter)
    state.runtime.providers.add(openrouter_provider())

    result = await rpc_result(
        state,
        "provider.routing_options",
        provider_id="openrouter",
        model_id="anthropic/claude-sonnet-4",
    )

    assert result == {"providers": [{"slug": "anthropic", "name": "Anthropic"}]}
    assert adapter.model_ids == ["anthropic/claude-sonnet-4"]
    assert adapter.closed is True


@pytest.mark.asyncio
async def test_model_favorites_change_one_id_at_a_time_and_reach_other_windows(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())

    assert await rpc_result(state, "model.favorites") == {"models": []}
    await rpc_result(state, "model.set_favorite", model="openai/gpt", favorite=True)
    added = await rpc_result(state, "model.set_favorite", model=" retired/model ", favorite=True)
    assert added == {"models": ["openai/gpt", "retired/model"]}
    assert len(resource_changes(state, "model_favorites")) == 2
    revision = state.runtime.storage.settings_revision
    for model, favorite in (("openai/gpt", True), ("absent/model", False)):
        repeated = await rpc_result(state, "model.set_favorite", model=model, favorite=favorite)
        assert repeated == added
    assert state.runtime.storage.settings_revision == revision
    assert len(resource_changes(state, "model_favorites")) == 2
    assert await rpc_result(state, "model.favorites") == added

    removed = await rpc_result(state, "model.set_favorite", model="openai/gpt", favorite=False)
    assert removed == {"models": ["retired/model"]}
    assert await rpc_result(state, "model.favorites") == removed
    cleared = await rpc_result(state, "model.set_favorite", model="retired/model", favorite=False)
    assert cleared == {"models": []}
    assert len(resource_changes(state, "model_favorites")) == 4
    assert "model_favorites" not in state.runtime.storage.load_settings()

    # A change through the Settings paths reaches open windows just the same.
    changes = len(resource_changes(state, "model_favorites"))
    await rpc_result(
        state,
        "settings.patch",
        operations=[{"op": "set", "path": "models.favorites", "value": ["local/model"]}],
    )
    assert len(resource_changes(state, "model_favorites")) == changes + 1
    assert await rpc_result(state, "model.favorites") == {"models": ["local/model"]}

    error = await rpc_error(state, "model.set_favorite", model="openai/gpt", favorite="yes")
    assert error["code"] == RPC_ERROR_INVALID_REQUEST
