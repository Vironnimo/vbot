"""``model.refresh_db``: target roots, Connection iteration, failures and OAuth credentials."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from shutil import copy2
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx

from core.database import write_bootstrap_marker
from core.models import discovery
from core.models.database import (
    MODEL_DB_WORKERS,
    ModelDatabaseRefresh,
    read_model_database_manifest,
    write_model_database_manifest,
)
from core.models.discovery import ModelDiscoveryError
from core.models.models import ModelRegistry
from core.providers import _catalog_refresh
from core.providers.accounts import Account, ConnectionRef
from core.providers.credentials import ProviderCredentialResolver
from core.providers.errors import NetworkError, ProviderAuthError
from core.providers.providers import ProviderRegistry
from core.providers.token_store import OAuthToken
from core.runtime import Runtime
from core.utils.config import Config
from core.utils.errors import ConfigError
from core.utils.retry import MAX_RETRIES, retry_async
from server.events import ServerEventBus
from tests.server.rpc.oauth_provider_test_support import (
    api_key_connection,
    copilot_provider,
    oauth_connection,
    oauth_provider_state,
)
from tests.server.rpc_test_support import (
    FAKE_REFRESH_MODEL_CALLS,
    FAKE_REFRESH_MODEL_KWARGS,
    FAKE_REFRESH_MODEL_PROVIDER_IDS,
    JsonObject,
    StubAdapter,
    _no_models_dev_fetch,
    fake_fetch_model_catalog,
    make_state,
    openrouter_provider,
    resource_changes,
    rpc_error,
    rpc_result,
)

__all__ = ["_no_models_dev_fetch"]

_REPO_RESOURCES = Path(__file__).resolve().parents[3] / "resources"
_FETCHED_AT = "2026-05-08T19:08:00+00:00"
# Stands for the serving checkout's resources directory in parametrized params.
_SERVING_RESOURCES = "<serving resources>"


@pytest.fixture
def fake_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route discovery to ``fake_fetch_model_catalog`` and start from empty call records."""

    FAKE_REFRESH_MODEL_PROVIDER_IDS.clear()
    FAKE_REFRESH_MODEL_CALLS.clear()
    FAKE_REFRESH_MODEL_KWARGS.clear()
    monkeypatch.setattr(discovery, "fetch_model_catalog", fake_fetch_model_catalog)


def _api_key_provider(provider_id: str, credential_key: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=provider_id,
        name=provider_id,
        adapter="openai_compatible",
        base_url=f"https://{provider_id}.example/v1",
        defaults={},
        extra_headers={},
        models_endpoint="/models",
        connections=[
            SimpleNamespace(
                id="api-key",
                type="api_key",
                label="API Key",
                auth=SimpleNamespace(credential_key=credential_key),
            )
        ],
    )


def _custom_provider(provider_id: str, credential_key: str) -> SimpleNamespace:
    provider = _api_key_provider(provider_id, credential_key)
    provider.custom = True
    return provider


def _serve_resources_from(state: SimpleNamespace, resources_dir: Path) -> None:
    """Point the stub Runtime's system Model DB at a scratch checkout."""

    state.runtime.storage.resources_dir = resources_dir


def _multi_connection_openai() -> SimpleNamespace:
    """OpenAI with two credentialed catalog Connections and one without a key."""

    def connection(connection_id: str, credential_key: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=connection_id,
            type="api_key",
            label=connection_id,
            base_url="https://api.openai.com/v1",
            models_endpoint="/v1/models",
            auth=SimpleNamespace(credential_key=credential_key),
        )

    return SimpleNamespace(
        id="openai",
        name="OpenAI",
        adapter="openai",
        base_url="https://api.openai.com/v1",
        defaults={},
        extra_headers={},
        models_endpoint=None,
        connections=[
            connection("api-key", "OPENAI_PRIMARY_KEY"),
            connection("secondary", "OPENAI_SECONDARY_KEY"),
            connection("missing-creds", "OPENAI_MISSING_KEY"),
        ],
    )


# ---------------------------------------------------------------------------
# Refresh targets and registry reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize("target", ["runtime", "system"])
async def test_model_refresh_uses_started_runtime_storage_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, target: str
) -> None:
    """A runtime refresh publishes the catalogs it fetched to the runtime root,
    while Load keeps reading the bundled overrides; a system refresh writes only
    the serving checkout. Both record what they fetched, count the entries Load
    ignores and log each of them once."""

    resources_dir = tmp_path / "configured-resources"
    (resources_dir / "providers").mkdir(parents=True)
    copy2(_REPO_RESOURCES / "providers/openrouter.json", resources_dir / "providers")
    (resources_dir / "models").mkdir()
    override_text = '{"models": {"retired-model": {"name": "Retired"}}}\n'
    (resources_dir / "models/openrouter.overrides.json").write_text(override_text, encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    monkeypatch.setenv("RESOURCES_PATH", str(resources_dir))
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    runtime = Runtime(Config(data_dir=data_dir), safe_startup_mode="test")
    runtime.start()
    try:
        registry = runtime.models
        state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
        params = {"provider_id": "openrouter", "target": target}
        if target == "system":
            params["expected_resources_dir"] = str(resources_dir)
        loop_thread = threading.get_ident()
        operations: list[str] = []

        def off_loop(name: str, operation: Any) -> Any:
            def run(*args: Any, **kwargs: Any) -> Any:
                assert threading.get_ident() != loop_thread
                operations.append(name)
                return operation(*args, **kwargs)

            return run

        for name in ("begin_runtime_model_database_refresh", "begin_system_model_database_refresh"):
            monkeypatch.setattr(
                _catalog_refresh, name, off_loop("stage", getattr(_catalog_refresh, name))
            )
        monkeypatch.setattr(ModelRegistry, "validate", off_loop("validate", ModelRegistry.validate))
        for name in ("commit", "discard"):
            monkeypatch.setattr(
                ModelDatabaseRefresh, name, off_loop(name, getattr(ModelDatabaseRefresh, name))
            )

        # The started Runtime's LogManager stops propagation to the root logger.
        models_logger = logging.getLogger("vbot.models")
        models_logger.addHandler(caplog.handler)
        caplog.clear()
        try:
            with caplog.at_level(logging.WARNING, logger=models_logger.name):
                result = await rpc_result(state, "model.refresh_db", **params)
        finally:
            models_logger.removeHandler(caplog.handler)

        assert result["invalid_entry_count"] == 1
        assert set(operations) == {"stage", "validate", "commit", "discard"}
        assert [
            "openrouter/retired-model" in record.getMessage()
            for record in caplog.records
            if record.name == models_logger.name
        ] == [True]
        assert runtime.models is registry
        assert registry.get("openrouter", "fresh-model").name == "Fresh Model"
        destination = (
            runtime.storage.layout.models if target == "runtime" else resources_dir / "models"
        )
        other = resources_dir / "models" if target == "runtime" else runtime.storage.layout.models
        assert not (other / "openrouter.json").exists()
        assert sorted(path.name for path in destination.iterdir()) == [
            "manifest.json",
            "openrouter.json",
            *(["openrouter.overrides.json"] if target == "system" else []),
        ]
        assert (resources_dir / "models/openrouter.overrides.json").read_text(
            encoding="utf-8"
        ) == override_text
        manifest = read_model_database_manifest(destination)
        assert manifest is not None
        assert manifest.source == target
        assert set(manifest.catalogs) == {"openrouter.json"}
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize("cancel_during", ["stage", "commit"])
@pytest.mark.parametrize("cancellation", ["caller", "shutdown"])
async def test_refresh_cancellation_settles_publication_and_discards_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_during: str, cancellation: str
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    staged: list[ModelDatabaseRefresh] = []
    begin = _catalog_refresh.begin_runtime_model_database_refresh
    commit = ModelDatabaseRefresh.commit

    def pause() -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)

    def stage(*args: Any, **kwargs: Any) -> ModelDatabaseRefresh:
        result = begin(*args, **kwargs)
        staged.append(result)
        if cancel_during == "stage":
            pause()
        return result

    def publish(self: ModelDatabaseRefresh, *args: Any, **kwargs: Any) -> Any:
        result = commit(self, *args, **kwargs)
        if cancel_during == "commit":
            pause()
        return result

    monkeypatch.setattr(_catalog_refresh, "begin_runtime_model_database_refresh", stage)
    monkeypatch.setattr(ModelDatabaseRefresh, "commit", publish)
    task = asyncio.create_task(rpc_result(state, "model.refresh_db", provider_id="openrouter"))
    shutdown: asyncio.Task[None] | None = None
    try:
        await entered.wait()
        if cancellation == "shutdown":
            shutdown = asyncio.create_task(state.runtime.shutdown_catalog_refreshes())
            await asyncio.sleep(0)
            assert not shutdown.done()
        else:
            task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if shutdown is not None:
        await shutdown
        with pytest.raises(ConfigError):
            await state.runtime.refresh_model_database(provider_id="openrouter")
    assert len(staged) == 1
    assert not staged[0].resources_dir.exists()
    if cancel_during == "commit":
        assert state.runtime.models.get("openrouter", "fresh-model").name == "Fresh Model"
    else:
        assert not state.runtime.storage.layout.models.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize("change", ["replace", "delete"])
async def test_a_provider_change_supersedes_its_inflight_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    await rpc_result(state, "model.refresh_db", provider_id="openrouter")
    catalog = state.runtime.storage.layout.models / "openrouter.json"
    before = catalog.read_bytes()
    manifest = state.runtime.storage.layout.models / "manifest.json"
    manifest_before = manifest.read_bytes()
    events_before = list(resource_changes(state))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held_discovery(*args: Any, **kwargs: Any) -> discovery.PreparedModelCatalog:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await fake_fetch_model_catalog(*args, **kwargs)

    monkeypatch.setattr(discovery, "fetch_model_catalog", held_discovery)
    task = asyncio.create_task(state.runtime.refresh_model_database(provider_id="openrouter"))
    await entered.wait()
    if change == "replace":
        replacement = openrouter_provider()
        replacement.base_url = "https://replacement.invalid/v1"
        state.runtime.providers.add(replacement)
        try:
            async with asyncio.timeout(5):
                await state.runtime.refresh_model_database(provider_id="openrouter")
            assert not task.done()
            before, manifest_before = catalog.read_bytes(), manifest.read_bytes()
            events_before = list(resource_changes(state))
        finally:
            release.set()
    else:
        state.runtime.providers._providers.pop("openrouter")
        release.set()
    with pytest.raises(ConfigError):
        await task
    assert catalog.read_bytes() == before
    assert manifest.read_bytes() == manifest_before
    assert resource_changes(state) == events_before


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize("publication_phase", ["queued", "commit", "reload"])
async def test_provider_reload_waits_for_admitted_catalog_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publication_phase: str
) -> None:
    resources = tmp_path / "resources"
    (resources / "providers").mkdir(parents=True)
    copy2(_REPO_RESOURCES / "providers/openrouter.json", resources / "providers")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    monkeypatch.setenv("RESOURCES_PATH", str(resources))
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    runtime = Runtime(Config(data_dir=data_dir), safe_startup_mode="test")
    runtime.start()
    entered, release = asyncio.Event(), asyncio.Event()
    worker_release = threading.Event()
    loop = asyncio.get_running_loop()
    worker_run = MODEL_DB_WORKERS.run
    commit = ModelDatabaseRefresh.commit
    reload_registry = _catalog_refresh._reload_runtime_model_registry

    async def queued(operation: Any, *args: Any, **kwargs: Any) -> Any:
        if publication_phase == "queued" and operation.__name__ == "commit":
            entered.set()
            await release.wait()
        return await worker_run(operation, *args, **kwargs)

    def committing(self: ModelDatabaseRefresh, *args: Any, **kwargs: Any) -> Any:
        if publication_phase == "commit":
            loop.call_soon_threadsafe(entered.set)
            assert worker_release.wait(5)
        return commit(self, *args, **kwargs)

    async def reloading(*args: Any, **kwargs: Any) -> bool:
        if publication_phase == "reload":
            entered.set()
            await release.wait()
        return await reload_registry(*args, **kwargs)

    monkeypatch.setattr(MODEL_DB_WORKERS, "run", queued)
    monkeypatch.setattr(ModelDatabaseRefresh, "commit", committing)
    monkeypatch.setattr(_catalog_refresh, "_reload_runtime_model_registry", reloading)
    refresh = asyncio.create_task(runtime.refresh_model_database(provider_id="openrouter"))
    reload_task: asyncio.Task[None] | None = None
    original_provider = runtime.providers.get("openrouter")
    try:
        await entered.wait()
        runtime.storage.save_custom_provider_settings(
            "new-provider",
            {
                "name": "New Provider",
                "adapter": "openai_compatible",
                "base_url": "https://new.invalid/v1",
                "auth": "none",
                "models": {"new-model": {"capabilities": {}}},
            },
        )
        reload_task = asyncio.create_task(runtime.reload_custom_providers_async())
        await asyncio.sleep(0)
        assert not reload_task.done()
        assert runtime.providers.get("openrouter") is original_provider
        with pytest.raises(ConfigError):
            runtime.reload_custom_providers()
        release.set()
        worker_release.set()
        await refresh
        await reload_task
        assert runtime.providers.get("new-provider").base_url == "https://new.invalid/v1"
        assert runtime.models.get("new-provider", "new-model").model_id == "new-model"
        assert runtime.models.get("openrouter", "fresh-model").name == "Fresh Model"
    finally:
        release.set()
        worker_release.set()
        await asyncio.gather(
            refresh, *([reload_task] if reload_task else []), return_exceptions=True
        )
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
async def test_provider_refresh_reloads_the_shared_registry_and_signals_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refresh reloads the registry in place: holders that captured it at
    construction (task-model targets, status display, Recall) see the new catalog."""

    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    state = make_state(tmp_path, StubAdapter())
    _serve_resources_from(state, tmp_path / "system-resources")
    state.runtime.providers.add(openrouter_provider())
    registry = state.runtime.models

    result = await rpc_result(state, "model.refresh_db", provider_id="openrouter")

    assert result == {"provider_id": "openrouter", "model_count": 1, "fetched_at": _FETCHED_AT}
    assert FAKE_REFRESH_MODEL_PROVIDER_IDS == ["openrouter"]
    assert FAKE_REFRESH_MODEL_CALLS == ["openrouter-key"]
    assert state.runtime.models is registry
    assert registry.get("openrouter", "fresh-model").name == "Fresh Model"
    assert resource_changes(state) == [{"kind": "models"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize(
    ("target", "refreshed"),
    [
        ("runtime", ["custom", "lmstudio", "ollama", "ollama-cloud", "openrouter", "secondary"]),
        # Local inventories and Custom Providers belong only to the instance.
        ("system", ["ollama-cloud", "openrouter", "secondary"]),
    ],
)
async def test_global_refresh_covers_only_eligible_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    refreshed: list[str],
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("MISSING_REFRESH_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("SECONDARY_API_KEY", "secondary-key")
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-key")
    state = make_state(tmp_path, StubAdapter())
    resources_dir = tmp_path / "system-resources"
    _serve_resources_from(state, resources_dir)
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.add(_api_key_provider("missing-credentials", "MISSING_REFRESH_API_KEY"))
    state.runtime.providers.add(_api_key_provider("secondary", "SECONDARY_API_KEY"))
    state.runtime.providers.add(_custom_provider("custom", "CUSTOM_API_KEY"))
    bundled = ProviderRegistry.load(_REPO_RESOURCES)
    for provider_id in ("lmstudio", "ollama"):
        credential_key = f"{provider_id.upper()}_API_KEY"
        monkeypatch.setenv(credential_key, f"{provider_id}-key")
        provider = _api_key_provider(provider_id, credential_key)
        provider.catalog_scope = bundled.get(provider_id).catalog_scope
        state.runtime.providers.add(provider)
    state.runtime.providers.add(bundled.get("ollama-cloud"))
    registry = state.runtime.models
    params: JsonObject = {"target": target}
    if target == "system":
        params["expected_resources_dir"] = str(resources_dir)
    models_dev_catalog = object()

    async def fetch_models_dev_catalog() -> object:
        return models_dev_catalog

    async def project_canonical_layer(
        catalog: object, refresh_resources_dir: Path, *_args: object
    ) -> JsonObject:
        assert catalog is models_dev_catalog
        (refresh_resources_dir / "models/models.json").write_text(
            '{"models": {}}', encoding="utf-8"
        )
        return {"model_count": 0}

    monkeypatch.setattr(_catalog_refresh, "fetch_catalog", fetch_models_dev_catalog)
    monkeypatch.setattr(
        _catalog_refresh, "_refresh_canonical_layer_if_possible", project_canonical_layer
    )

    result = await rpc_result(state, "model.refresh_db", **params)

    assert result == {
        "providers": [
            {"provider_id": provider_id, "model_count": 1, "fetched_at": _FETCHED_AT}
            for provider_id in refreshed
        ],
        "refreshed_count": len(refreshed),
        "model_count": len(refreshed),
        "canonical": {"model_count": 0},
    }
    destination = (
        state.runtime.storage.layout.models if target == "runtime" else resources_dir / "models"
    )
    manifest = read_model_database_manifest(destination)
    assert manifest is not None
    assert set(manifest.catalogs) == {"models.json", *(f"{p}.json" for p in refreshed)}
    assert sorted(
        zip(FAKE_REFRESH_MODEL_PROVIDER_IDS, FAKE_REFRESH_MODEL_CALLS, strict=True)
    ) == sorted(
        (provider_id, "" if provider_id == "ollama-cloud" else f"{provider_id}-key")
        for provider_id in refreshed
    )
    assert state.runtime.models is registry
    assert registry.get("openrouter", "fresh-model").name == "Fresh Model"
    assert registry.get("secondary", "fresh-model").name == "Fresh Model"
    assert resource_changes(state) == [{"kind": "models"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_refresh", ["manual", "automatic"])
async def test_manual_and_local_refreshes_preserve_each_others_complete_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_refresh: str
) -> None:
    import core.models.discovery as discovery

    resources_dir = tmp_path / "resources"
    providers_dir = resources_dir / "providers"
    providers_dir.mkdir(parents=True)
    for provider_id in ("openrouter", "ollama"):
        copy2(_REPO_RESOURCES / f"providers/{provider_id}.json", providers_dir)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    monkeypatch.setenv("RESOURCES_PATH", str(resources_dir))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def refresh(
        provider: Any, credential: str, **kwargs: Any
    ) -> discovery.PreparedModelCatalog:
        if provider.id == "openrouter":
            first_started.set()
            await release_first.wait()
        return await fake_fetch_model_catalog(provider, credential, **kwargs)

    monkeypatch.setattr(discovery, "fetch_model_catalog", refresh)
    runtime = Runtime(Config(data_dir=data_dir), safe_startup_mode="test")
    runtime.start()
    runtime.storage.set_provider_connection_enabled("ollama:local", True)
    state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
    tasks: list[asyncio.Task] = []
    try:
        first = asyncio.create_task(rpc_result(state, "model.refresh_db", provider_id="openrouter"))
        tasks.append(first)
        await asyncio.wait_for(first_started.wait(), timeout=5)
        second = asyncio.create_task(
            runtime.maybe_refresh_local_catalogs(force=True)
            if second_refresh == "automatic"
            else rpc_result(state, "model.refresh_db", provider_id="ollama")
        )
        tasks.append(second)
        await asyncio.wait_for(asyncio.shield(second), timeout=5)
        assert not first.done()
        models_dir = runtime.storage.layout.models
        manifest = read_model_database_manifest(models_dir)
        assert manifest is not None and set(manifest.catalogs) == {"ollama.json"}
        assert runtime.models.get("ollama", "fresh-model").name == "Fresh Model"

        release_first.set()
        await asyncio.wait_for(first, timeout=5)
        manifest = read_model_database_manifest(models_dir)
        assert manifest is not None and set(manifest.catalogs) == {"ollama.json", "openrouter.json"}
        for provider_id in ("openrouter", "ollama"):
            assert (runtime.storage.layout.models / f"{provider_id}.json").is_file()
            assert runtime.models.get(provider_id, "fresh-model").name == "Fresh Model"
    finally:
        release_first.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_target", ["runtime", "system"])
async def test_slow_global_refresh_preserves_newer_observations_only_in_their_own_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_target: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    resources = tmp_path / "system-resources"
    _serve_resources_from(state, resources)
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.add(_api_key_provider("slow", "SLOW_API_KEY"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("SLOW_API_KEY", "test-key")
    first_fetched, slow_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observations = iter(("Earlier", "Later"))
    canonical_observations = iter(("Earlier", "Later"))

    async def fetch(
        provider: Any, credential: str, **kwargs: Any
    ) -> discovery.PreparedModelCatalog:
        result = await fake_fetch_model_catalog(provider, credential, **kwargs)
        if provider.id == "openrouter":
            result.model_name = next(observations)
            first_fetched.set()
        if provider.id == "slow":
            slow_started.set()
            await release.wait()
        return result

    async def canonical() -> str:
        return next(canonical_observations)

    async def project(marker: str, directory: Path, *_args: Any) -> JsonObject:
        (directory / "models/models.json").write_text(
            json.dumps({"models": {}, "marker": marker}), encoding="utf-8"
        )
        return {"model_count": 0}

    monkeypatch.setattr(discovery, "fetch_model_catalog", fetch)
    monkeypatch.setattr(_catalog_refresh, "_fetch_catalog_for_refresh", canonical)
    monkeypatch.setattr(_catalog_refresh, "_refresh_canonical_layer_if_possible", project)
    first = asyncio.create_task(state.runtime.refresh_model_database(target=first_target))
    try:
        async with asyncio.timeout(5):
            await first_fetched.wait()
            await slow_started.wait()
            await state.runtime.refresh_model_database(provider_id="openrouter", target="runtime")
        assert not first.done()
        assert state.runtime.models.get("openrouter", "fresh-model").name == "Later"
    finally:
        release.set()
        result = await first
    runtime_dir = state.runtime.storage.layout.models
    roots = [(runtime_dir, "Later")]
    assert not result.get("errors")
    if first_target == "system":
        roots.append((resources / "models", "Earlier"))
    else:
        assert [entry["provider_id"] for entry in result["providers"]] == ["slow"]
    for root, marker in roots:
        provider_data = json.loads((root / "openrouter.json").read_text(encoding="utf-8"))
        assert provider_data["models"]["fresh-model"]["name"] == marker
        assert json.loads((root / "models.json").read_text(encoding="utf-8"))["marker"] == marker
    assert state.runtime.models.get("openrouter", "fresh-model").name == "Later"
    assert state.runtime.models.get("slow", "fresh-model").name == "Fresh Model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize("reload_fails", [False, True])
async def test_superseded_single_provider_refresh_reports_the_published_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reload_fails: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    fetched, release = asyncio.Event(), asyncio.Event()
    fetch = _catalog_refresh._fetch_providers

    async def pause_after_fetch(*args: Any, **kwargs: Any) -> Any:
        prepared = await fetch(*args, **kwargs)
        if not fetched.is_set():
            fetched.set()
            await release.wait()
        return prepared

    monkeypatch.setattr(_catalog_refresh, "_fetch_providers", pause_after_fetch)
    first = asyncio.create_task(rpc_result(state, "model.refresh_db", provider_id="openrouter"))
    try:
        await fetched.wait()
        if reload_fails:

            async def unavailable(*args: Any, **kwargs: Any) -> bool:
                raise OSError("Could not reload the published catalog")

            with monkeypatch.context() as fail:
                fail.setattr(_catalog_refresh, "_reload_runtime_model_registry", unavailable)
                with pytest.raises(OSError):
                    await state.runtime.refresh_model_database(provider_id="openrouter")
        else:
            await rpc_result(state, "model.refresh_db", provider_id="openrouter")
        models_dir = state.runtime.storage.layout.models
        published = read_model_database_manifest(models_dir)
    finally:
        release.set()
    assert await first == {"provider_id": "openrouter", "model_count": 1, "fetched_at": _FETCHED_AT}
    assert state.runtime.models.get("openrouter", "fresh-model").name == "Fresh Model"
    assert published is not None
    assert read_model_database_manifest(models_dir) == published


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
async def test_runtime_refresh_drops_catalogs_of_providers_that_no_longer_exist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted Custom Provider's catalog leaves the runtime Model DB. Catalogs of
    existing Providers, Settings-only Custom Providers included, and catalogs the
    system Model DB ships stay."""

    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.add(_custom_provider("custom", "CUSTOM_API_KEY"))
    state.runtime.storage.save_custom_provider_settings(
        "settings-only",
        {
            "name": "Settings Only",
            "adapter": "openai_compatible",
            "base_url": "https://settings-only.example/v1",
        },
    )
    resources_dir = tmp_path / "system-resources"
    _serve_resources_from(state, resources_dir)
    runtime_models_dir = state.runtime.storage.layout.models
    catalogs = {
        resources_dir / "models": ["shipped"],
        runtime_models_dir: ["custom", "deleted-custom", "settings-only", "shipped"],
    }
    for models_dir, provider_ids in catalogs.items():
        models_dir.mkdir(parents=True, exist_ok=True)
        for provider_id in provider_ids:
            models_dir.joinpath(f"{provider_id}.json").write_text(
                json.dumps({"provider_id": provider_id, "models": {}}), encoding="utf-8"
            )
    write_model_database_manifest(
        runtime_models_dir,
        source="runtime",
        catalogs={
            f"{provider_id}.json": datetime.now(UTC) for provider_id in catalogs[runtime_models_dir]
        },
    )

    await rpc_result(state, "model.refresh_db", provider_id="openrouter")

    assert sorted(path.name for path in runtime_models_dir.glob("*.json")) == [
        "custom.json",
        "manifest.json",
        "openrouter.json",
        "settings-only.json",
        "shipped.json",
    ]


# ---------------------------------------------------------------------------
# Startup restore of a lost runtime Model DB
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize(
    ("runtime_root", "custom_provider", "rebuilt"),
    [
        pytest.param("incompatible", True, True, id="incompatible-with-custom-provider"),
        pytest.param("missing", True, True, id="missing-with-custom-provider"),
        pytest.param("incompatible", False, True, id="incompatible-without-custom-provider"),
        pytest.param("missing", False, False, id="missing-without-custom-provider"),
        pytest.param("empty", True, True, id="initialized-empty-with-custom-provider"),
        pytest.param("empty", False, False, id="initialized-empty-without-custom-provider"),
        pytest.param("compatible", True, False, id="compatible"),
    ],
)
async def test_startup_rebuilds_a_lost_runtime_model_db_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    runtime_root: str,
    custom_provider: bool,
    rebuilt: bool,
) -> None:
    """Only the Custom Provider catalogs no other source provides are refreshed;
    built-in Providers keep the bundled catalogs and local ones their sweep."""

    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-key")
    state = make_state(tmp_path, StubAdapter())
    _serve_resources_from(state, tmp_path / "system-resources")
    state.runtime.providers.add(openrouter_provider())
    if custom_provider:
        state.runtime.providers.add(_custom_provider("custom", "CUSTOM_API_KEY"))
    runtime_models_dir = state.runtime.storage.layout.models
    if runtime_root == "empty":
        runtime_models_dir.mkdir(parents=True)
    elif runtime_root != "missing":
        runtime_models_dir.mkdir(parents=True)
        runtime_models_dir.joinpath("custom.json").write_text(
            json.dumps({"provider_id": "custom", "models": {}}), encoding="utf-8"
        )
        write_model_database_manifest(
            runtime_models_dir, source="runtime", catalogs={"custom.json": datetime.now(UTC)}
        )
    if runtime_root == "incompatible":
        manifest_path = runtime_models_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_path.write_text(json.dumps(manifest | {"schema_version": 1}), encoding="utf-8")
    from server._app_lifecycle import _register_model_catalog_change_bridge

    _register_model_catalog_change_bridge(state)
    with caplog.at_level(logging.INFO, logger=_catalog_refresh._LOGGER.name):
        task = state.runtime.start_installation_catalog_restore()
        if task is not None:
            await task

    assert (task is not None) == rebuilt
    assert (["custom"] if rebuilt and custom_provider else []) == FAKE_REFRESH_MODEL_PROVIDER_IDS
    messages = [
        record.getMessage()
        for record in caplog.records
        if "runtime Model DB" in record.getMessage()
    ]
    if not rebuilt:
        assert messages == []
        assert resource_changes(state) == []
        return
    assert len(messages) == 1
    condition = "missing" if runtime_root == "empty" else runtime_root
    assert messages[0].startswith(f"Rebuilt the {condition} runtime Model DB")
    assert resource_changes(state) == [{"kind": "models"}]
    manifest_after = read_model_database_manifest(runtime_models_dir)
    assert manifest_after is not None
    assert set(manifest_after.catalogs) == ({"custom.json"} if custom_provider else set())
    if custom_provider:
        assert state.runtime.models.get("custom", "fresh-model").name == "Fresh Model"
    # The rebuilt root is compatible, so the next startup leaves it alone.
    assert state.runtime.start_installation_catalog_restore() is None


# ---------------------------------------------------------------------------
# Connection iteration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
async def test_provider_refresh_fetches_every_credentialed_catalog_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_PRIMARY_KEY", "primary-key")
    monkeypatch.setenv("OPENAI_SECONDARY_KEY", "secondary-key")
    monkeypatch.delenv("OPENAI_MISSING_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(_multi_connection_openai())

    await rpc_result(state, "model.refresh_db", provider_id="openai")

    # The Connection without a credential is skipped; the others merge into one catalog.
    assert sorted(
        (options["credential_connection"].id, credential)
        for options, credential in zip(
            FAKE_REFRESH_MODEL_KWARGS, FAKE_REFRESH_MODEL_CALLS, strict=True
        )
    ) == [("api-key", "primary-key"), ("secondary", "secondary-key")]
    assert state.runtime.models.get("openai", "fresh-model").name == "Fresh Model"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", "provider"])
async def test_refresh_reports_final_multi_connection_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
) -> None:
    provider = copilot_provider(
        api_key_connection(),
        replace(api_key_connection(), id="secondary"),
        models_endpoint="/models",
    )
    state = oauth_provider_state(tmp_path, provider)
    timestamps = [_FETCHED_AT, "2026-05-08T19:09:00+00:00"]
    clock = Mock()
    clock.now.side_effect = [datetime.fromisoformat(ts) for ts in timestamps]
    monkeypatch.setattr(discovery, "datetime", clock)
    fetch = discovery.fetch_model_catalog

    async def distinct_models(*args: Any, **kwargs: Any) -> discovery.PreparedModelCatalog:
        kwargs["raw_models"] = [{"id": kwargs["credential_connection"].id}]
        return await fetch(*args, **kwargs)

    monkeypatch.setattr(discovery, "fetch_model_catalog", distinct_models)
    params = {} if scope == "global" else {"provider_id": provider.id}
    result = await rpc_result(state, "model.refresh_db", **params)

    # Concurrent fetches may start in either order. The last write decides the timestamp.
    written = json.loads(
        (state.runtime.storage.layout.models / "github-copilot.json").read_text(encoding="utf-8")
    )
    assert len(written["models"]) == 2
    final = {"provider_id": provider.id, "model_count": 2, "fetched_at": written["fetched_at"]}
    if scope == "global":
        first, last = result["providers"]
        assert first["model_count"] == 1
        assert {first["fetched_at"], last["fetched_at"]} == set(timestamps)
        assert last == final
        assert result["refreshed_count"] == 1
        assert result["model_count"] == 2
    else:
        assert result == final


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
async def test_public_catalogs_refresh_without_credentials(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(ProviderRegistry.load(_REPO_RESOURCES).get("opencode-zen"))

    await rpc_result(state, "model.refresh_db", provider_id="opencode-zen")

    # Both the API-key and the OAuth Connection fetch the public catalog keyless.
    assert FAKE_REFRESH_MODEL_CALLS == ["", ""]
    assert {call["credential_connection"].id for call in FAKE_REFRESH_MODEL_KWARGS} == {
        "api-key",
        "account",
    }


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


def _openai_with_failing_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: set[str]
) -> tuple[Any, dict[str, int]]:
    """OpenAI whose ``failing`` Connections are unreachable; ``secondary`` auto-refreshes.

    Returns the state and the discovery attempts each failing Connection made.
    """

    attempts: dict[str, int] = {}

    async def selective_fetch(
        provider_config: Any, credential_value: str, **kwargs: Any
    ) -> discovery.PreparedModelCatalog:
        connection_id = kwargs["credential_connection"].id
        if connection_id in failing:
            # Like discovery, probe through the shared transient-failure retry.
            async def probe() -> None:
                attempts[connection_id] = attempts.get(connection_id, 0) + 1
                raise NetworkError("connection refused")

            try:
                await retry_async(probe)
            except NetworkError as error:
                raise ModelDiscoveryError(
                    f"Model discovery failed for {connection_id}: {error}"
                ) from error
        return await fake_fetch_model_catalog(provider_config, credential_value, **kwargs)

    async def skip_backoff(_delay: float) -> None:
        return None

    monkeypatch.setenv("OPENAI_PRIMARY_KEY", "primary-key")
    monkeypatch.setenv("OPENAI_SECONDARY_KEY", "secondary-key")
    monkeypatch.delenv("OPENAI_MISSING_KEY", raising=False)
    monkeypatch.setattr(discovery, "fetch_model_catalog", selective_fetch)
    monkeypatch.setattr("core.utils.retry._sleep", skip_backoff)
    state = make_state(tmp_path, StubAdapter())
    provider = _multi_connection_openai()
    provider.connections[1].auto_refresh = True
    state.runtime.providers.add(provider)
    return state, attempts


@pytest.mark.asyncio
async def test_provider_refresh_reports_a_failed_connection_beside_healthy_ones(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _attempts = _openai_with_failing_connections(tmp_path, monkeypatch, {"secondary"})

    result = await rpc_result(state, "model.refresh_db", provider_id="openai")

    assert result["provider_id"] == "openai"
    assert result["model_count"] == 1
    assert result["errors"] == [
        {
            "provider_id": "openai",
            "connection_id": "openai:secondary",
            "error": "Model discovery failed for secondary: connection refused",
        }
    ]
    assert state.runtime.models.get("openai", "fresh-model").name == "Fresh Model"


@pytest.mark.asyncio
async def test_provider_refresh_fails_with_the_first_error_when_every_connection_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, attempts = _openai_with_failing_connections(
        tmp_path, monkeypatch, {"api-key", "secondary"}
    )

    error = await rpc_error(state, "model.refresh_db", provider_id="openai")

    assert error == {
        "code": "domain_error",
        "message": "Model discovery failed for api-key: connection refused",
    }
    assert resource_changes(state) == []
    # An auto-refresh (local) Connection is probed once; others keep their retries.
    assert attempts == {"api-key": MAX_RETRIES + 1, "secondary": 1}


@pytest.mark.asyncio
async def test_global_refresh_continues_when_one_provider_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def selective_fetch(
        provider_config: Any, credential_value: str, **kwargs: Any
    ) -> discovery.PreparedModelCatalog:
        if provider_config.id == "openrouter":
            raise ModelDiscoveryError("Model discovery failed for 'openrouter': 503")
        return await fake_fetch_model_catalog(provider_config, credential_value, **kwargs)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("SECONDARY_API_KEY", "secondary-key")
    monkeypatch.setattr(discovery, "fetch_model_catalog", selective_fetch)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.add(_api_key_provider("secondary", "SECONDARY_API_KEY"))

    result = await rpc_result(state, "model.refresh_db")

    assert result["providers"] == [
        {"provider_id": "secondary", "model_count": 1, "fetched_at": _FETCHED_AT},
    ]
    assert result["refreshed_count"] == 1
    assert result["model_count"] == 1
    assert result["errors"] == [
        {
            "provider_id": "openrouter",
            "connection_id": "openrouter:api-key",
            "error": "Model discovery failed for 'openrouter': 503",
        }
    ]
    assert state.runtime.models.get("secondary", "fresh-model").name == "Fresh Model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
@pytest.mark.parametrize(
    ("params", "code", "named"),
    [
        ({"provider_id": "openrouter", "extra": True}, "invalid_request", "extra"),
        ({"target": "catalog"}, "invalid_request", "target must be 'runtime' or 'system'"),
        (
            {"expected_resources_dir": "C:/resources"},
            "invalid_request",
            "only valid for a system Model DB refresh",
        ),
        (
            {"target": "system", "expected_resources_dir": "C:/other-resources"},
            "invalid_request",
            "the serving checkout does not match",
        ),
        ({"provider_id": "missing"}, "domain_error", "unknown provider: missing"),
        *[
            (
                {
                    "provider_id": provider_id,
                    "target": "system",
                    "expected_resources_dir": _SERVING_RESOURCES,
                },
                "domain_error",
                f"Provider '{provider_id}' has an instance-specific catalog; "
                "refresh it into the runtime Model DB",
            )
            for provider_id in ("custom", "ollama", "lmstudio")
        ],
        # Neither the Provider nor its Connection declares a catalog endpoint.
        ({"provider_id": "openai"}, "domain_error", "does not support model refresh"),
        (
            {"provider_id": "openrouter"},
            "domain_error",
            "Provider credentials not found for provider 'openrouter'",
        ),
    ],
)
async def test_refused_model_refreshes_change_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    params: JsonObject,
    code: str,
    named: str,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    resources_dir = tmp_path / "system-resources"
    _serve_resources_from(state, resources_dir)
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.add(_custom_provider("custom", "CUSTOM_API_KEY"))
    for provider_id in ("ollama", "lmstudio"):
        state.runtime.providers.add(ProviderRegistry.load(_REPO_RESOURCES).get(provider_id))
    if params.get("expected_resources_dir") == _SERVING_RESOURCES:
        params = {**params, "expected_resources_dir": str(resources_dir)}

    error = await rpc_error(state, "model.refresh_db", **params)

    assert error["code"] == code
    assert named in error["message"]
    assert FAKE_REFRESH_MODEL_CALLS == []
    assert resource_changes(state) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_discovery")
async def test_refreshing_a_provider_whose_catalog_connection_is_disabled_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A disabled Connection is skipped even with a credential; the refusal must
    # say so instead of reporting missing credentials.
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    state.runtime.disabled_connections.add("openrouter:api-key")

    error = await rpc_error(state, "model.refresh_db", provider_id="openrouter")

    assert (error["code"], error["message"]) == (
        "domain_error",
        "Provider 'openrouter' has no enabled Connection to refresh: "
        "openrouter:api-key is disabled; enable it to refresh its Models",
    )
    assert FAKE_REFRESH_MODEL_CALLS == []


# ---------------------------------------------------------------------------
# OAuth credentials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", ["default", "work"])
async def test_model_refresh_db_uses_oauth_token_getter_for_fresh_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account_id: str,
) -> None:
    provider = copilot_provider(oauth_connection(), models_endpoint="/models")
    state = oauth_provider_state(tmp_path, provider)
    state.runtime.token_store.save(
        Account("github-copilot", "oauth", account_id),
        OAuthToken(access_token="stale-token", extra={"github_oauth_token": "github-secret"}),
    )
    refreshed: dict[str, Any] = {}
    state.runtime.provider_credentials = ProviderCredentialResolver(
        ProviderRegistry({provider.id: provider}),
        process_env={},
        token_store=state.runtime.token_store,
    )

    def reject_static_credential(*_args: Any) -> str:
        raise AssertionError("OAuth discovery must use the live getter")

    monkeypatch.setattr(
        state.runtime.provider_credentials, "get_credentials", reject_static_credential
    )

    def token_extra(connection: ConnectionRef) -> dict[str, str]:
        assert connection == ConnectionRef("github-copilot", f"github-copilot:oauth:{account_id}")
        assert "getter_args" in refreshed
        return {"copilot_api_endpoint": "https://api.enterprise.githubcopilot.com"}

    state.runtime.get_connection_token_extra = token_extra

    class StubOAuthTokenGetter:
        def __init__(
            self,
            token_store: Any,
            account: Account,
            config: Any,
        ) -> None:
            self.args = (token_store, account.provider_id, account.local_connection_id, config)
            refreshed["account_id"] = account.account_id

        async def __call__(self) -> str:
            refreshed["getter_args"] = self.args
            return "fresh-runtime-token"

    async def fake_refresh(
        provider: Any, credential: Any, **kwargs: Any
    ) -> discovery.PreparedModelCatalog:
        assert isinstance(credential, StubOAuthTokenGetter)
        refreshed["credential"] = await credential()
        refreshed["connection"] = kwargs["credential_connection"]
        return await fake_fetch_model_catalog(provider, refreshed["credential"], **kwargs)

    monkeypatch.setattr("core.providers._catalog_sources.OAuthTokenGetter", StubOAuthTokenGetter)
    monkeypatch.setattr(discovery, "fetch_model_catalog", fake_refresh)

    await rpc_result(state, "model.refresh_db", provider_id="github-copilot")

    assert refreshed["credential"] == "fresh-runtime-token"
    assert refreshed["connection"].id == "oauth"
    assert refreshed["account_id"] == account_id
    assert refreshed["connection"].base_url == "https://api.enterprise.githubcopilot.com"


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "error"),
    [
        # ``ProviderError`` subclasses and ``NetworkError`` are separate bases.
        pytest.param("global", ProviderAuthError("test-auth-failure"), id="global-auth"),
        pytest.param("provider", NetworkError("test-network-failure"), id="provider-network"),
    ],
)
async def test_model_refresh_continues_after_oauth_credential_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    error: Exception,
) -> None:
    provider = copilot_provider(oauth_connection(), api_key_connection(), models_endpoint="/models")
    state = oauth_provider_state(tmp_path, provider)
    models_dir = state.runtime.storage.resources_dir / "models"
    models_dir.mkdir(parents=True)
    old_model = {
        "name": "Old OAuth Model",
        "connections": ["oauth"],
        "capabilities": {"reasoning": {"supported": False}},
    }
    (models_dir / "github-copilot.json").write_text(
        json.dumps({"provider_id": provider.id, "models": {"old-model": old_model}}),
        encoding="utf-8",
    )

    async def failing_getter(_self: Any) -> str:
        raise error

    monkeypatch.setattr("core.providers.token_getter.OAuthTokenGetter.__call__", failing_getter)
    catalog_route = respx.get("https://api.githubcopilot.com/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "fresh-model"}]}),
    )
    params = {} if scope == "global" else {"provider_id": provider.id}

    result = await rpc_result(state, "model.refresh_db", **params)

    assert result["model_count"] == 2
    assert result["errors"] == [
        {"provider_id": provider.id, "connection_id": "github-copilot:oauth", "error": str(error)}
    ]
    assert catalog_route.call_count == 1
    assert catalog_route.calls[0].request.headers["Authorization"] == "Bearer api-key-secret"
    written = json.loads(
        (state.runtime.storage.layout.models / "github-copilot.json").read_text(encoding="utf-8")
    )
    assert written["models"]["old-model"] == old_model
    assert written["models"]["fresh-model"]["connections"] == ["api-key"]
