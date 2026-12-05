"""Runtime wiring of local Provider Connections: opt-in, context windows, catalog refresh."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx

import core.models.discovery as discovery_module
import core.providers._catalog_refresh as provider_runtime_module
from core.chat._model_step import ModelStepBoundary
from core.chat._request_images import RequestImageBudget
from core.chat._request_targets import RequestTargets
from core.chat.streaming import stream_stall_timeout
from core.models.database import read_model_database_manifest
from core.models.discovery import ModelDiscoveryError
from core.models.models import Capabilities, Model, ModelRegistry, ReasoningCapabilities
from core.providers.accounts import ConnectionRef
from core.providers.adapter import request_input_budget
from core.providers.errors import NetworkError
from core.providers.ollama import OllamaAdapter
from core.providers.providers import RequestInput
from core.providers.token_getter import StaticTokenGetter
from core.runtime.runtime import Runtime
from core.storage.layout import DataDirectoryLayout
from core.utils.errors import ConfigError, StorageError
from core.utils.retry import retry_async

LOCAL = ConnectionRef("ollama", "ollama:local")


@dataclass
class _LocalCatalog:
    provider_id: str
    model_ids: tuple[str, ...] = ("local:latest",)

    def write(self, resources_dir: Path) -> dict[str, Any]:
        record = {
            "name": "Local",
            "capabilities": {
                "vision": False,
                "tools": True,
                "json_mode": False,
                "reasoning": {"supported": False},
            },
            "context_window": 32768,
        }
        catalog = {"provider_id": self.provider_id, "models": dict.fromkeys(self.model_ids, record)}
        (resources_dir / "models" / f"{self.provider_id}.json").write_text(
            json.dumps(catalog), encoding="utf-8"
        )
        return {"provider_id": self.provider_id, "model_count": len(self.model_ids)}


async def _fetch_local_catalog(provider: Any, credential: str, **kwargs: Any) -> _LocalCatalog:
    return _LocalCatalog(provider.id)


def _record_reloads(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Replace the live registry swap; return the list of recorded reloads."""
    reloads: list[object] = []

    async def reload_async(resources_dir: Any, **kwargs: Any) -> None:
        reloads.append(1)

    monkeypatch.setattr(runtime.models, "reload_async", reload_async)
    return reloads


def _local_model(model_id: str, metadata: dict[str, Any]) -> Model:
    return Model(
        model_id=model_id,
        name=model_id,
        capabilities=Capabilities(
            vision=False,
            tools=True,
            json_mode=False,
            reasoning=ReasoningCapabilities(supported=False),
        ),
        context_window=262144,
        max_output_tokens=None,
        metadata=metadata,
    )


@pytest.mark.asyncio
async def test_keyless_local_connection_is_usable_only_after_opt_in(runtime: Runtime) -> None:
    # The keyless Connection passes the credential gate without any environment.
    assert runtime.provider_credentials.has_credentials("ollama", "ollama:local") is True
    assert runtime.provider_credentials.get_credentials("ollama", "ollama:local") == ""
    getter = runtime.get_connection_token_getter(LOCAL)
    assert isinstance(getter, StaticTokenGetter)
    assert await getter() == ""

    runtime.storage.set_provider_connection_enabled("ollama:local", True)

    adapter = runtime.get_adapter(LOCAL)
    assert isinstance(adapter, OllamaAdapter)
    # A local server's prefill can be silent for minutes: no stall guard.
    assert adapter.local_endpoint is True
    assert stream_stall_timeout(adapter) is None

    # An explicit nonexistent Account stays invalid after enabling the Connection.
    missing_account = ConnectionRef("ollama", "ollama:local:other")
    with pytest.raises(ConfigError):
        runtime.get_connection_token_getter(missing_account)
    with pytest.raises(ConfigError):
        runtime.get_adapter(missing_account)


@pytest.mark.parametrize(
    "settings_read_fails", [False, True], ids=["user-override", "settings-read-failure"]
)
def test_local_context_resolver_enforces_the_effective_window(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, settings_read_fails: bool
) -> None:
    entries = {
        "ministral-3:8b": _local_model("ministral-3:8b", {"ollama": {"local": True}}),
        "big-local": _local_model("big-local", {"ollama": {"local": True}}),
        "kimi-k2.6:cloud": _local_model("kimi-k2.6:cloud", {"ollama": {"remote": True}}),
    }
    monkeypatch.setattr(runtime.models, "get", lambda provider_id, model_id: entries[model_id])
    runtime.storage.update_settings_sections(
        {"local_models": {"context_windows": {"ollama/ministral-3:8b": 16384}}}
    )
    if settings_read_fails:
        monkeypatch.setattr(
            runtime.storage,
            "load_local_models_settings",
            Mock(side_effect=StorageError("Settings could not be read")),
        )

    resolver = runtime._provider_operations()._local_context_resolver("ollama")  # noqa: SLF001

    # An unreadable override uses the same local cap as an absent one. Remote
    # and unknown Models never receive a local limit.
    assert resolver("ministral-3:8b") == (32768 if settings_read_fails else 16384)
    assert resolver("big-local") == 32768
    assert resolver("kimi-k2.6:cloud") is None
    assert resolver("missing") is None


@respx.mock
@pytest.mark.asyncio
async def test_lm_studio_served_window_replaces_the_local_setting_while_loaded(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _local_model("gemma", {"lmstudio": {"local": True}})
    monkeypatch.setattr(runtime.models, "get", lambda provider_id, model_id: model)
    runtime.storage.update_settings_sections(
        {"local_models": {"context_windows": {"lmstudio/gemma": 16384}}}
    )
    runtime.storage.set_provider_connection_enabled("lmstudio:local", True)

    def listing(*windows: int) -> httpx.Response:
        instances = [
            {"id": f"gemma:{n}", "config": {"context_length": w}} for n, w in enumerate(windows)
        ]
        entry = {"type": "llm", "key": "gemma", "max_context_length": 262144}
        return httpx.Response(200, json={"models": [{**entry, "loaded_instances": instances}]})

    # Loaded by someone else at 8192; then unloaded and loaded again by vBot.
    respx.get("http://localhost:1234/api/v1/models").mock(
        side_effect=[listing(8192), listing(8192), listing(), listing(), listing(12288)]
    )
    load_route = respx.post("http://localhost:1234/api/v1/models/load").mock(
        return_value=httpx.Response(200, json={"instance_id": "gemma"})
    )
    respx.post("http://localhost:1234/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi."}}]},
        )
    )
    adapter = runtime.get_adapter(ConnectionRef("lmstudio", "lmstudio:local"))
    try:
        # The served window is the live window for Chat, Compaction and /status.
        await adapter.send([{"role": "user", "content": "Hello"}], model_id="gemma")
        assert runtime.local_context_windows()["lmstudio/gemma"] == 8192
    finally:
        await adapter.aclose()

    # A fresh Run must confirm the old reading before it can compact a larger
    # prompt. The server still serves 8192 on the first check, then unloads it.
    adapter = runtime.get_adapter(ConnectionRef("lmstudio", "lmstudio:local"))
    deps = Mock(models=runtime.models, providers=runtime.providers)
    deps.get_local_context_windows = runtime.local_context_windows
    deps.get_extension_registry.return_value = None
    deps.local_date_reminder.return_value = None
    target = Mock(
        adapter=adapter,
        provider_id="lmstudio",
        connection_id="local",
        model_id="gemma",
        max_request_images=None,
    )
    targets = RequestTargets(deps, max_image_bytes=None)
    step = ModelStepBoundary(deps, Mock())
    context = Mock(image_budget=RequestImageBudget(), prompt_cache_affinity_id="test")
    state = Mock(messages=[{"role": "user", "content": "long " * 9000}], tools=[])
    try:
        await step._prepare_model_request(context, target, state)
        assert targets.resolve_context_window(None, target) == 8192
        await step._prepare_model_request(context, target, state)
        assert targets.resolve_context_window(None, target) == 16384
        with request_input_budget("gemma", RequestInput.measured(9000)):
            await adapter.send(state.messages, model_id="gemma", max_tokens=512)
    finally:
        await adapter.aclose()
    assert json.loads(load_route.calls.last.request.content)["context_length"] == 16384
    # What the new instance reports wins over what vBot asked for.
    assert runtime.local_context_windows()["lmstudio/gemma"] == 12288


@pytest.mark.asyncio
async def test_local_catalog_refresh_throttles_probes_and_logs_reachability_transitions(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        provider_runtime_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    ttl = provider_runtime_module.LOCAL_CATALOG_REFRESH_TTL_SECONDS
    sweep_seconds: list[float] = []
    outcomes: list[Exception | None] = []
    calls: list[str] = []
    probe_attempts: list[str] = []

    async def fake_fetch(provider: Any, credential: str, **kwargs: Any) -> _LocalCatalog:
        calls.append(provider.id)
        clock[0] += sweep_seconds.pop(0) if sweep_seconds else 0.0
        outcome = outcomes.pop(0) if outcomes else None
        if outcome is not None:
            # Like discovery, probe through the shared transient-failure retry.
            async def probe() -> None:
                probe_attempts.append(provider.id)
                raise outcome

            try:
                await retry_async(probe)
            except NetworkError as error:
                raise ModelDiscoveryError(str(error)) from error
        return _LocalCatalog(provider.id)

    monkeypatch.setattr(discovery_module, "fetch_model_catalog", fake_fetch)
    reloads = _record_reloads(runtime, monkeypatch)
    logger = Mock()
    runtime.logger = logger

    # A disabled local Connection is completely passive: never probed.
    await runtime.maybe_refresh_local_catalogs()
    assert calls == []
    assert runtime.connection_reachability("ollama:local") is None

    runtime.storage.set_provider_connection_enabled("ollama:local", True)
    # The TTL runs from the end of a sweep, so one slower than the TTL does not
    # let the next caller start another sweep at once.
    sweep_seconds.append(ttl + 5)
    await runtime.maybe_refresh_local_catalogs()
    await runtime.maybe_refresh_local_catalogs()
    # One sweep inside the TTL, one in-place registry reload, a reachable server.
    assert calls == ["ollama"]
    assert len(reloads) == 1
    assert runtime.connection_reachability("ollama:local") is True

    # ``force`` re-probes inside the TTL (used right after an enable).
    outcomes.append(NetworkError("connection refused"))
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert calls == ["ollama", "ollama"]
    assert runtime.connection_reachability("ollama:local") is False
    # A failing server keeps the stale catalog.
    assert len(reloads) == 1

    clock[0] += ttl + 1
    outcomes.append(NetworkError("connection refused"))
    await runtime.maybe_refresh_local_catalogs()
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert calls == ["ollama"] * 4
    assert len(reloads) == 2
    # Each failed sweep probed once: the TTL, not a backoff series, is its retry.
    assert probe_attempts == ["ollama", "ollama"]

    # Only the transitions are logged: one unreachable warning, one recovery.
    assert logger.warning.call_count == 1
    assert "became unreachable" in logger.warning.call_args.args[0]
    assert logger.info.call_count == 1
    assert "recovered" in logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_picker_revisits_a_healthy_local_connection_while_another_is_still_fetching(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("lmstudio:local", "ollama:local"):
        runtime.storage.set_provider_connection_enabled(key, True)
    clock = [1000.0]
    monkeypatch.setattr(
        provider_runtime_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    waiting, released, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    runtime.add_model_catalog_changed_callback(published.set)
    lmstudio_checks = 0

    async def fetch(provider: Any, credential: str, **kwargs: Any) -> _LocalCatalog:
        nonlocal lmstudio_checks
        if provider.id == "ollama":
            waiting.set()
            await released.wait()
            return _LocalCatalog(provider.id)
        lmstudio_checks += 1
        return _LocalCatalog(provider.id, (f"revision-{lmstudio_checks}",))

    monkeypatch.setattr(discovery_module, "fetch_model_catalog", fetch)
    first = runtime.start_auto_catalog_refresh()
    try:
        async with asyncio.timeout(5):
            await waiting.wait()
            await published.wait()
            # Let that Connection finish its cleanup and start its TTL before advancing time.
            source = provider_runtime_module._source(
                runtime._provider_operations(), "lmstudio:local", runtime.providers.get("lmstudio")
            )
            async with source.lock:
                assert runtime.models.get("lmstudio", "revision-1").name == "Local"
            assert not first.done()
            clock[0] += provider_runtime_module.LOCAL_CATALOG_REFRESH_TTL_SECONDS + 1
            await runtime.start_auto_catalog_refresh()
            assert runtime.models.get("lmstudio", "revision-2").name == "Local"
    finally:
        released.set()
        await first
    assert runtime.models.get("ollama", "local:latest").name == "Local"
    assert runtime.models.get("lmstudio", "revision-2").name == "Local"


@pytest.mark.asyncio
async def test_local_catalog_refresh_keeps_the_published_database_when_staging_is_invalid(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.storage.set_provider_connection_enabled("ollama:local", True)

    def fail_validation(cls: type, resources_dir: Any) -> list[str]:
        raise ValueError("invalid staged Model DB")

    monkeypatch.setattr(discovery_module, "fetch_model_catalog", _fetch_local_catalog)
    monkeypatch.setattr(ModelRegistry, "validate", classmethod(fail_validation))
    reloads = _record_reloads(runtime, monkeypatch)

    await runtime.maybe_refresh_local_catalogs()

    assert reloads == []
    assert list(DataDirectoryLayout(runtime.storage.data_dir).models.iterdir()) == []
    assert not (runtime.storage.data_dir / "models").exists()
    assert runtime.connection_reachability("ollama:local") is True


@pytest.mark.asyncio
async def test_local_catalog_refresh_stages_the_model_db_off_the_event_loop(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.storage.set_provider_connection_enabled("ollama:local", True)

    monkeypatch.setattr(discovery_module, "fetch_model_catalog", _fetch_local_catalog)
    reloads = _record_reloads(runtime, monkeypatch)
    begin = provider_runtime_module.begin_runtime_model_database_refresh
    entered = threading.Event()
    release = threading.Event()
    threads: list[int] = []
    staging_dirs: list[Any] = []

    def blocked_begin(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        entered.set()
        release.wait(timeout=5)
        refresh = begin(*args, **kwargs)
        staging_dirs.append(refresh.resources_dir)
        return refresh

    monkeypatch.setattr(
        provider_runtime_module, "begin_runtime_model_database_refresh", blocked_begin
    )
    refreshing = asyncio.create_task(runtime.maybe_refresh_local_catalogs())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        # The Event Loop keeps serving while the staging copy is blocked.
        for _ in range(3):
            await asyncio.sleep(0)
        assert not refreshing.done()
    finally:
        release.set()
    await asyncio.wait_for(refreshing, timeout=10)

    assert threads and threading.get_ident() not in threads
    assert reloads == [1]
    assert staging_dirs and not staging_dirs[0].exists()


@pytest.mark.asyncio
async def test_local_catalog_refresh_signals_only_a_changed_model_catalog(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.storage.set_provider_connection_enabled("ollama:local", True)
    served = ["signal-a:latest"]
    failures: list[Exception] = []

    async def fake_fetch(provider: Any, credential: str, **kwargs: Any) -> _LocalCatalog:
        if failures:
            raise failures.pop()
        return _LocalCatalog(provider.id, tuple(served))

    monkeypatch.setattr(discovery_module, "fetch_model_catalog", fake_fetch)
    logger = Mock()
    runtime.logger = logger
    signals: list[str] = []

    def failing_subscriber() -> None:
        raise RuntimeError("subscriber failed")

    runtime.add_model_catalog_changed_callback(failing_subscriber)
    unsubscribe = runtime.add_model_catalog_changed_callback(lambda: signals.append("models"))

    # A newly served Model changes the catalog; a failing subscriber is only logged.
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert signals == ["models"]
    assert runtime.models.get("ollama", "signal-a:latest").name == "Local"
    assert logger.error.call_count == 1
    # The sweep publishes and records only the local catalog it fetched, so it
    # never makes a bundled catalog look newer than a later vBot update's.
    runtime_models_dir = runtime.storage.layout.models
    assert sorted(path.name for path in runtime_models_dir.iterdir()) == [
        "manifest.json",
        "ollama.json",
    ]
    manifest = read_model_database_manifest(runtime_models_dir)
    assert manifest is not None
    assert set(manifest.catalogs) == {"ollama.json"}

    # Republishing the same catalog and a failed sweep leave it unchanged.
    await runtime.maybe_refresh_local_catalogs(force=True)
    failures.append(ModelDiscoveryError("connection refused"))
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert signals == ["models"]

    unsubscribe()
    served.append("signal-b:latest")
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert runtime.models.get("ollama", "signal-b:latest").name == "Local"
    assert signals == ["models"]
