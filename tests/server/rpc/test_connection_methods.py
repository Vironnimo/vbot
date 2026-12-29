"""Connection RPCs: listing, enablement, API keys and Custom Providers.

OAuth Device Flow RPCs live in ``test_connection_methods_oauth.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core.providers.accounts import ConnectionRef
from core.providers.credentials import ProviderCredentialResolver
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.providers import (
    AuthConfig,
    ConnectionConfig,
    ProviderConfig,
    ProviderRegistry,
)
from core.providers.reasoning import REASONING_INTENT_ON, ReasoningIntent
from core.runtime._workers import _RUNTIME_WORKERS
from core.runtime.runtime import Runtime
from core.secrets import CREDENTIAL_NAMES_IGNORE_CASE, CREDENTIALS, SecretStoreError
from core.settings.normalizers import custom_provider_revision
from core.storage import StorageError
from core.storage.storage import StorageManager
from core.utils.config import Config
from server.events import ServerEventBus
from tests.core.providers.openai_compatible_test_support import sent_payload
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    _no_models_dev_fetch,
    make_state,
    openrouter_provider,
    openrouter_provider_with_secondary_connection,
    resource_changes,
    rpc_error,
    rpc_result,
)

__all__ = ["_no_models_dev_fetch"]

_REPO_RESOURCES = Path(__file__).resolve().parents[3] / "resources"
_CONNECTION_LOGGER = "vbot.server.rpc.connection_methods"


def _stored_credentials(state: Any) -> dict[str, str]:
    """Return the configured data-directory credentials."""

    storage: StorageManager = state.runtime.storage
    return storage.load_environment()


def _openrouter_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY__WORK", raising=False)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider())
    return state


# ---------------------------------------------------------------------------
# connection.list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_list_returns_connections_with_usability_and_accounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.delenv("OPENAI_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    state = _openrouter_state(tmp_path, monkeypatch)
    state.runtime.storage.set_data_dir_credential("OPENROUTER_API_KEY__WORK", "sk-or-work")

    result = await rpc_result(state, "connection.list")

    assert result == {
        "connections": [
            {
                "id": "anthropic:api-key",
                "provider_id": "anthropic",
                "type": "api_key",
                "label": "API Key",
                "enabled": True,
                "usable": False,
                "accounts": [
                    {
                        "id": "default",
                        "usable": False,
                        "source": "process_env",
                        "credential_key": "ANTHROPIC_API_KEY",
                    }
                ],
            },
            {
                "id": "ollama:api-key",
                "provider_id": "ollama",
                "type": "api_key",
                "label": "API Key",
                "enabled": True,
                "usable": False,
                "accounts": [],
            },
            {
                "id": "openai:oauth",
                "provider_id": "openai",
                "type": "oauth",
                "label": "OAuth",
                "enabled": True,
                "usable": False,
                "accounts": [],
            },
            {
                "id": "openai:api-key",
                "provider_id": "openai",
                "type": "api_key",
                "label": "API Key",
                "enabled": True,
                "usable": True,
                "accounts": [
                    {
                        "id": "default",
                        "usable": True,
                        "source": "process_env",
                        "credential_key": "OPENAI_API_KEY",
                    }
                ],
            },
            {
                "id": "openrouter:api-key",
                "provider_id": "openrouter",
                "type": "api_key",
                "label": "API Key",
                "enabled": True,
                "usable": True,
                "accounts": [
                    {
                        "id": "work",
                        "usable": True,
                        "source": "data_dir",
                        "credential_key": "OPENROUTER_API_KEY__WORK",
                    }
                ],
            },
        ]
    }


# ---------------------------------------------------------------------------
# connection.set_enabled
# ---------------------------------------------------------------------------


def _ollama_state(*, reachable: bool | None) -> SimpleNamespace:
    """Ollama with a keyless local auto-refresh Connection and a keyed cloud one."""

    provider = ProviderConfig(
        id="ollama",
        name="Ollama",
        adapter="ollama",
        base_url="http://localhost:11434",
        models_endpoint="/api/tags",
        connections=[
            ConnectionConfig(
                id="local",
                type="none",
                label="Local",
                auth=AuthConfig(header="", prefix="", credential_key=""),
                auto_refresh=True,
            ),
            ConnectionConfig(
                id="cloud",
                type="api_key",
                label="Ollama Cloud",
                auth=AuthConfig(
                    header="Authorization",
                    prefix="Bearer ",
                    credential_key="OLLAMA_API_KEY",
                ),
            ),
        ],
    )
    enabled_writes: list[tuple[str, bool]] = []
    refresh_calls: list[dict[str, Any]] = []

    async def maybe_refresh_local_catalogs(*, force: bool = False) -> None:
        refresh_calls.append({"force": force})

    runtime = SimpleNamespace(
        providers=SimpleNamespace(get=lambda _provider_id: provider),
        provider_credentials=SimpleNamespace(
            has_credentials=lambda _provider_id, connection_id: connection_id == "ollama:local",
            is_connection_enabled=lambda _provider_id, _connection_id: False,
            is_usable=lambda _provider_id, _connection_id: False,
        ),
        storage=SimpleNamespace(
            set_provider_connection_enabled=lambda key, enabled: enabled_writes.append(
                (key, enabled)
            )
        ),
        maybe_refresh_local_catalogs=maybe_refresh_local_catalogs,
        connection_reachability=lambda _connection_id: reachable,
    )
    return SimpleNamespace(
        runtime=runtime,
        event_bus=ServerEventBus(),
        enabled_writes=enabled_writes,
        refresh_calls=refresh_calls,
    )


@pytest.mark.asyncio
async def test_external_login_enrollment_and_probe_never_manage_the_program_credentials() -> None:
    provider = ProviderConfig(
        id="claude-agent",
        name="Claude Agent",
        adapter="claude_agent",
        base_url="claude-code://local",
        connections=[
            ConnectionConfig(
                id="subscription",
                type="external",
                label="Claude Code login",
                auth=AuthConfig(header="", prefix=""),
                auto_refresh=True,
                setup_command="claude auth login",
                setup_url="https://example.test/setup",
            )
        ],
    )
    overrides: dict[str, bool] = {}
    auth: dict[str, Any] = {"connected": False, "status": "missing"}
    probes: list[tuple[bool, bool]] = []
    closed: list[tuple[str, str]] = []

    probing = asyncio.Event()
    release_probe = asyncio.Event()

    async def refresh(
        provider_id: str,
        local_id: str,
        *,
        status_only: bool = False,
        recheck_rejected: bool = False,
    ) -> dict[str, Any]:
        assert (provider_id, local_id) == ("claude-agent", "subscription")
        probes.append((status_only, recheck_rejected))
        probing.set()
        await release_probe.wait()
        return dict(auth)

    async def close(provider_id: str, local_id: str) -> None:
        closed.append((provider_id, local_id))

    registry = ProviderRegistry({provider.id: provider})
    state = SimpleNamespace(
        runtime=SimpleNamespace(
            providers=registry,
            provider_credentials=ProviderCredentialResolver(
                registry,
                process_env={},
                enabled_overrides_loader=lambda: overrides,
            ),
            storage=SimpleNamespace(
                set_provider_connection_enabled=lambda key, enabled: overrides.__setitem__(
                    key, enabled
                )
            ),
            refresh_external_connection=refresh,
            external_connection_status=lambda *_: dict(auth),
            close_connection_transports=close,
            account_credentials_changed=lambda *_: None,
            connection_reachability=lambda _: None,
        ),
        event_bus=ServerEventBus(),
    )
    listing = await rpc_result(state, "connection.list")
    assert not listing["connections"][0]["added"]
    assert not probes
    target = {"provider_id": provider.id, "connection_id": "claude-agent:subscription"}
    rejected = await rpc_error(state, "provider.connect", **target, account="work")
    assert rejected["code"] == "invalid_request"
    assert not overrides and not probes

    async def probe_while_listing(method: str, **params: Any) -> JsonObject:
        probing.clear()
        release_probe.clear()
        request = asyncio.create_task(rpc_result(state, method, **target, **params))
        try:
            await asyncio.wait_for(probing.wait(), 2)
            listed = await asyncio.wait_for(rpc_result(state, "connection.list"), 2)
            connection = listed["connections"][0]
            assert connection["enabled"] and connection["usable"]
            assert connection["external_auth"] == auth
        finally:
            release_probe.set()
            await request
        return request.result()

    result = await probe_while_listing("provider.connect")
    assert result["enabled"] and not result["connected"]
    assert result["setup_command"] == "claude auth login"
    assert overrides == {"claude-agent:subscription": True}
    auth.update(connected=True, status="ready", login_expires_at="2026-12-10T12:00:00Z")
    status = await probe_while_listing("provider.connection_status")
    assert status["connected"] and not status["flow_active"]
    assert status["login_expires_at"] == auth["login_expires_at"]
    assert probes == [(False, False), (True, False)]
    auth.update(status="login_unverified")
    manual = await probe_while_listing("provider.connection_status", recheck_rejected=True)
    assert manual["status"] == "login_unverified" and probes[-1] == (True, True)
    result = await probe_while_listing("provider.connect")
    assert result["status"] == "login_unverified" and probes[-1] == (False, True)
    invalid = await rpc_error(state, "provider.connection_status", **target, recheck_rejected="yes")
    assert invalid["code"] == "invalid_request"
    # A native status check may finish after disconnect. Its old result no longer applies.
    probing.clear()
    release_probe.clear()
    pending = asyncio.create_task(rpc_result(state, "provider.connection_status", **target))
    try:
        await asyncio.wait_for(probing.wait(), 2)
        await asyncio.wait_for(rpc_result(state, "provider.disconnect", **target), 2)
    finally:
        release_probe.set()
        retired = await pending
    assert retired["status"] == "disabled" and not retired["connected"]
    assert closed == [(provider.id, "subscription")]
    assert auth["connected"]  # Disconnect only disables vBot's enrollment.
    listing = await rpc_result(state, "connection.list")
    assert listing["connections"][0]["added"]
    assert not listing["connections"][0]["usable"]
    await rpc_result(state, "provider.connection_status", **target, recheck_rejected=True)
    assert len(probes) == 5  # Disabled connections do not start native probes.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connection_id", "enabled", "reachable", "expected", "probed"),
    [
        # Enabling a local auto-refresh Connection forces a probe and reports it;
        # "enabled, but not running" is a valid outcome and the enable sticks.
        pytest.param(
            "ollama:local",
            True,
            True,
            {"configured": True, "reachable": True},
            True,
            id="enable-local-running",
        ),
        pytest.param(
            "ollama:local",
            True,
            False,
            {"configured": True, "reachable": False},
            True,
            id="enable-local-not-running",
        ),
        pytest.param(
            "ollama:local",
            False,
            None,
            {"configured": True, "reachable": None},
            False,
            id="disable-local",
        ),
        pytest.param("ollama:cloud", False, None, {"configured": False}, False, id="disable-cloud"),
    ],
)
async def test_connection_set_enabled_persists_and_reports_local_reachability(
    connection_id: str,
    enabled: bool,
    reachable: bool | None,
    expected: JsonObject,
    probed: bool,
) -> None:
    state = _ollama_state(reachable=reachable)

    result = await rpc_result(
        state,
        "connection.set_enabled",
        provider_id="ollama",
        connection_id=connection_id,
        enabled=enabled,
    )

    assert result == {
        "provider_id": "ollama",
        "connection_id": connection_id,
        "enabled": enabled,
        **expected,
    }
    assert state.enabled_writes == [(connection_id, enabled)]
    assert state.refresh_calls == ([{"force": True}] if probed else [])
    assert resource_changes(state) == [{"kind": "providers"}]


# ---------------------------------------------------------------------------
# provider.set_key / provider.unset_key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True], ids=["save-after-failure", "remove"])
async def test_account_mutation_waits_for_a_superseding_extension_credential_reload(
    initialized_runtime_config: Config, monkeypatch: pytest.MonkeyPatch, remove: bool
) -> None:
    key = "OPENROUTER_API_KEY__WORK"
    token = "VBOT_MCP_SAMPLE_OAUTH_TOKENS"
    monkeypatch.delenv(key, raising=False)
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
    host = runtime._extension_host()
    if remove:
        host.set_credential(key, "old")
    run = _RUNTIME_WORKERS.run
    reload = runtime.reload_environment_credentials_async
    account_read, release_account = asyncio.Event(), asyncio.Event()
    token_read, release_token = asyncio.Event(), asyncio.Event()
    returned = asyncio.Event()

    async def hold_snapshots(function, *args, **kwargs):
        snapshot = await run(function, *args, **kwargs)
        if function == runtime.storage.load_environment and not token_read.is_set():
            if token not in snapshot:
                account_read.set()
                await release_account.wait()
            else:
                token_read.set()
                await release_token.wait()
                if not remove:
                    # The displaced save must read again when the new reload fails.
                    raise OSError("test-owned reload failure")
        return snapshot

    async def observe_reload() -> None:
        await reload()
        returned.set()

    monkeypatch.setattr(_RUNTIME_WORKERS, "run", hold_snapshots)
    monkeypatch.setattr(runtime, "reload_environment_credentials_async", observe_reload)
    params = {} if remove else {"value": "new"}
    rpc = asyncio.create_task(
        rpc_result(
            state,
            "provider.unset_key" if remove else "provider.set_key",
            provider_id="openrouter",
            account="work",
            **params,
        )
    )
    refresh = None
    try:
        await asyncio.wait_for(account_read.wait(), 2)
        refresh = asyncio.create_task(host.set_credential_async(token, "token"))
        await asyncio.wait_for(token_read.wait(), 2)
        release_account.set()
        await asyncio.sleep(0)
        assert not returned.is_set()
        assert not resource_changes(state)
        release_token.set()
        if remove:
            assert await refresh
        else:
            with pytest.raises(OSError, match="test-owned"):
                await refresh
        result = await asyncio.wait_for(rpc, 2)
        assert result["configured"] is (not remove)
        assert runtime.provider_credentials.is_usable("openrouter", "openrouter:api-key:work") is (
            not remove
        )
        assert resource_changes(state, "providers") == [{"kind": "providers"}]
    finally:
        release_account.set()
        release_token.set()
        if refresh is not None:
            await asyncio.gather(refresh, return_exceptions=True)
        await asyncio.gather(rpc, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account", "credential_key"),
    [(None, "OPENROUTER_API_KEY"), ("work", "OPENROUTER_API_KEY__WORK")],
)
async def test_provider_set_key_writes_the_account_credential_and_signals_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: str | None,
    credential_key: str,
) -> None:
    state = _openrouter_state(tmp_path, monkeypatch)
    account_params = {"account": account} if account else {}
    if account:
        state.runtime.storage.set_data_dir_credential("OPENROUTER_API_KEY__wOrK", "old-alias-key")

    result = await rpc_result(
        state, "provider.set_key", provider_id="openrouter", value="sk-or-test", **account_params
    )

    assert result == {
        "provider_id": "openrouter",
        "connection_id": "openrouter:api-key",
        "account": account or "default",
        "credential_key": credential_key,
        "configured": True,
    }
    assert _stored_credentials(state) == {credential_key: "sk-or-test"}
    account_suffix = f":{account}" if account else ""
    assert state.runtime.provider_credentials.has_credentials(
        "openrouter", f"openrouter:api-key{account_suffix}"
    )
    assert (
        state.runtime.provider_credentials.get_credentials(
            "openrouter", f"openrouter:api-key{account_suffix}"
        )
        == "sk-or-test"
    )
    # A credential change alters which Models are selectable and the Secret Store's counts.
    assert resource_changes(state) == [{"kind": "providers"}, {"kind": "data_store"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_id", "status", "body", "control", "expected"),
    [
        ("openrouter", 200, {"data": {"label": "test"}}, None, "verified"),
        ("openrouter", 401, {"error": "unauthorized"}, None, "rejected"),
        ("openrouter", 200, {"message": "unexpected"}, None, "unavailable"),
        ("openai", 200, {"data": []}, 200, "unsupported"),
        ("openai", 200, {"data": []}, 401, "verified"),
        ("xai", 200, {"api_key_id": "key", "api_key_disabled": True}, None, "rejected"),
        ("xai", 403, {"code": "unauthenticated:bad-credentials"}, None, "rejected"),
        (
            "xai",
            400,
            {"code": "invalid-argument", "error": "Incorrect API key provided."},
            None,
            "rejected",
        ),
        ("google", 400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, None, "rejected"),
        ("anthropic", 429, {}, None, "unavailable"),
    ],
)
async def test_connect_checks_the_submitted_account_key_before_replacing_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
    status: int,
    body: dict[str, Any],
    control: int | None,
    expected: str,
) -> None:
    state = _openrouter_state(tmp_path, monkeypatch)
    provider = ProviderRegistry.load(_REPO_RESOURCES).get(provider_id)
    state.runtime.providers.add(provider)
    connection = provider.get_connection("api-key")
    slot = connection.auth.credential_key + "__WORK"
    monkeypatch.delenv(slot, raising=False)
    state.runtime.storage.set_data_dir_credential(slot, "previous")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            assert request.headers[connection.auth.header] == connection.auth.prefix + "candidate"
            if provider_id == "openrouter":
                assert request.url.path == "/api/v1/key"
            if provider_id == "anthropic":
                assert "anthropic-version" in request.headers
            return httpx.Response(status, json=body)
        assert control is not None and len(requests) == 2
        assert request.headers[connection.auth.header] != connection.auth.prefix + "candidate"
        return httpx.Response(control, json=body)

    def client(*, base_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(respond))

    monkeypatch.setattr("core.providers.key_check.build_async_client", client)
    target = {
        "provider_id": provider_id,
        "connection_id": f"{provider_id}:api-key",
        "account": "work",
    }
    result = await rpc_result(state, "provider.set_key", **target, value="candidate", verify=True)
    assert result["verification"] == expected
    assert _stored_credentials(state)[slot] == (
        "candidate" if expected == "verified" else "previous"
    )
    assert len(requests) == (1 if control is None else 2)
    assert bool(resource_changes(state)) == (expected == "verified")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account", "credential_key", "remaining"),
    [
        (
            None,
            "OPENROUTER_API_KEY",
            {"OPENROUTER_API_KEY__WORK": "sk-or-work", "OPENROUTER_API_KEY__wOrK": "alias-work"},
        ),
        ("work", "OPENROUTER_API_KEY__WORK", {"OPENROUTER_API_KEY": "sk-or-default"}),
    ],
)
async def test_provider_unset_key_removes_only_the_account_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: str | None,
    credential_key: str,
    remaining: dict[str, str],
) -> None:
    state = _openrouter_state(tmp_path, monkeypatch)
    state.runtime.storage.set_data_dir_credential("OPENROUTER_API_KEY", "sk-or-default")
    state.runtime.storage.set_data_dir_credential("OPENROUTER_API_KEY__WORK", "sk-or-work")
    state.runtime.storage.set_data_dir_credential("OPENROUTER_API_KEY__wOrK", "alias-work")
    account_params = {"account": account} if account else {}

    result = await rpc_result(
        state, "provider.unset_key", provider_id="openrouter", **account_params
    )

    assert result == {
        "provider_id": "openrouter",
        "connection_id": "openrouter:api-key",
        "account": account or "default",
        "credential_key": credential_key,
        "removed": True,
        "configured": False,
    }
    if CREDENTIAL_NAMES_IGNORE_CASE:
        # On Windows the alias spelling is the same credential; its later write won.
        remaining = {
            name: value for name, value in remaining.items() if name != "OPENROUTER_API_KEY__WORK"
        }
    assert _stored_credentials(state) == remaining
    assert resource_changes(state) == [{"kind": "providers"}, {"kind": "data_store"}]


@pytest.mark.asyncio
async def test_provider_unset_key_reports_still_configured_from_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _openrouter_state(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")

    result = await rpc_result(state, "provider.unset_key", provider_id="openrouter")

    assert result["removed"] is False
    assert result["configured"] is True
    assert resource_changes(state, "data_store") == []


@pytest.mark.asyncio
async def test_opencode_key_mutations_update_both_provider_accounts(tmp_path: Path) -> None:
    """OpenCode Go and Zen share one API key, so either Provider's key RPC updates both."""

    providers = ProviderRegistry.load(_REPO_RESOURCES)
    storage = StorageManager(tmp_path)
    resolver = ProviderCredentialResolver(providers, process_env={})

    async def reload_credentials() -> None:
        resolver.reload_fallback_credentials(storage.load_environment())

    state = SimpleNamespace(
        runtime=SimpleNamespace(
            providers=providers,
            storage=storage,
            provider_credentials=resolver,
            reload_environment_credentials_async=reload_credentials,
        ),
        event_bus=ServerEventBus(),
    )
    targets = ("opencode-go", "opencode-zen")
    for provider, value in zip(targets, ("first-test", "second-test"), strict=True):
        result = await rpc_result(
            state,
            "provider.set_key",
            provider_id=provider,
            connection_id=f"{provider}:api-key",
            account="work",
            value=value,
        )
        assert value not in str(result)
        for target in targets:
            assert resolver.get_credentials(target, f"{target}:api-key:work") == value

    await rpc_result(
        state,
        "provider.unset_key",
        provider_id="opencode-go",
        connection_id="opencode-go:api-key",
        account="work",
    )

    for target in targets:
        assert not resolver.has_credentials(target, f"{target}:api-key:work")


@pytest.mark.asyncio
async def test_provider_key_changes_log_once_without_secret_or_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only an actual change is logged: a repeated save or removal stays silent."""

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    target = {"provider_id": "openai", "connection_id": "openai:api-key", "account": "private_slot"}

    def messages() -> list[str]:
        return [
            record.getMessage() for record in caplog.records if record.name == _CONNECTION_LOGGER
        ]

    with caplog.at_level(logging.INFO, logger=_CONNECTION_LOGGER):
        for _ in range(2):
            await rpc_result(state, "provider.set_key", **target, value="provider-secret-value")
        saved = messages()
        caplog.clear()
        removals = [await rpc_result(state, "provider.unset_key", **target) for _ in range(2)]
        removed = messages()

    assert [removal["removed"] for removal in removals] == [True, False]
    assert len(saved) == 1
    assert "provider=openai connection=api-key configured=true" in saved[0]
    assert len(removed) == 1
    assert "provider=openai connection=api-key configured=False" in removed[0]
    logged = " ".join(saved + removed)
    assert "provider-secret-value" not in logged
    assert "private_slot" not in logged


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def _ambiguous_provider() -> SimpleNamespace:
    provider = openrouter_provider()
    provider.id = "ambiguous"
    provider.connections.append(
        SimpleNamespace(
            id="secondary",
            type="api_key",
            label="Secondary API Key",
            auth=SimpleNamespace(credential_key="AMBIGUOUS_SECONDARY_API_KEY"),
        )
    )
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "code", "named"),
    [
        (
            "provider.set_key",
            {"provider_id": "openrouter", "value": "secret", "account": "Not-Valid"},
            "invalid_request",
            "Not-Valid",
        ),
        (
            "provider.unset_key",
            {"provider_id": "openrouter", "account": "UPPER"},
            "invalid_request",
            "UPPER",
        ),
        (
            "provider.set_key",
            {
                "provider_id": "openrouter",
                "connection_id": "openrouter:api-key:work",
                "value": "secret",
                "account": "personal",
            },
            "invalid_request",
            "params.account 'personal' conflicts with account 'work'",
        ),
        (
            "provider.set_key",
            {"provider_id": "openrouter", "connection_id": "openrouter:oauth", "value": "secret"},
            "invalid_request",
            "'openrouter:oauth' is not an API key connection",
        ),
        (
            "provider.unset_key",
            {"provider_id": "openrouter", "connection_id": "openrouter:oauth"},
            "invalid_request",
            "'openrouter:oauth' is not an API key connection",
        ),
        (
            "provider.set_key",
            {"provider_id": "ambiguous", "value": "secret"},
            "invalid_request",
            "has multiple API key connections; pass connection_id",
        ),
        (
            "connection.set_enabled",
            {"provider_id": "openrouter", "connection_id": "openrouter:api-key", "enabled": "yes"},
            "invalid_request",
            "params.enabled must be a boolean",
        ),
        # Enablement is Connection-level; an Account suffix is an invalid target.
        (
            "connection.set_enabled",
            {
                "provider_id": "openrouter",
                "connection_id": "openrouter:api-key:work",
                "enabled": True,
            },
            "invalid_request",
            "targets a connection, not an account",
        ),
        (
            "connection.list",
            {"x": 1},
            "invalid_request",
            "x",
        ),
        # An unknown Provider id is refused whether or not a Connection is named.
        (
            "provider.set_key",
            {"provider_id": "opneai", "value": "secret"},
            "domain_error",
            "unknown provider: opneai",
        ),
        (
            "provider.set_key",
            {
                "provider_id": "opneai",
                "connection_id": "opneai:api-key",
                "value": "candidate",
                "verify": True,
            },
            "domain_error",
            "unknown provider: opneai",
        ),
        (
            "provider.unset_key",
            {"provider_id": "opneai", "connection_id": "opneai:api-key"},
            "domain_error",
            "unknown provider: opneai",
        ),
        (
            "provider.set_key",
            {
                "provider_id": "openai",
                "connection_id": "openai:retired",
                "value": "candidate",
                "verify": True,
            },
            "domain_error",
            "openai:retired",
        ),
    ],
)
async def test_malformed_connection_requests_change_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    params: JsonObject,
    code: str,
    named: str,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.providers.add(openrouter_provider_with_secondary_connection())
    state.runtime.providers.add(_ambiguous_provider())
    state.runtime.providers.add(ProviderRegistry.load(_REPO_RESOURCES).get("openai"))

    error = await rpc_error(state, method, **params)

    assert error["code"] == code
    assert named in error["message"]
    assert state.runtime.storage.load_environment() == {}
    assert resource_changes(state) == []


# ---------------------------------------------------------------------------
# Custom Providers
# ---------------------------------------------------------------------------


def _custom_provider_payload(name: str = "Local AI", provider_id: str = "local-ai") -> JsonObject:
    return {
        "id": provider_id,
        "name": name,
        "adapter": "openai_compatible",
        "base_url": "http://127.0.0.1:8080/v1",
        "auth": "api_key",
        "models_endpoint": "/models",
        "models": {
            "chat-model": {
                "name": "Chat Model",
                "context_window": 65_536,
                "max_output_tokens": 2_048,
                "capabilities": {
                    "tools": True,
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                },
            }
        },
    }


@pytest.mark.asyncio
async def test_custom_provider_crud_is_live_and_keeps_key_out_of_settings(
    initialized_runtime_config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VBOT_CUSTOM_LOCAL_AI_API_KEY", raising=False)
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    try:
        state = SimpleNamespace(
            runtime=runtime,
            event_bus=ServerEventBus(),
            server_bind={"listen_host": "127.0.0.1", "listen_port": 8420, "port_source": "default"},
        )
        providers = runtime.providers
        models = runtime.models

        bundled = await rpc_error(
            state, "provider.custom_save", provider=_custom_provider_payload(provider_id="openai")
        )
        # Model discovery names files after the id; Windows reserves device names.
        reserved = await rpc_error(
            state, "provider.custom_save", provider=_custom_provider_payload(provider_id="con")
        )
        saved = await rpc_result(
            state,
            "provider.custom_save",
            provider=_custom_provider_payload(),
            api_key="secret",
            expected_revision="absent",
        )
        competing_create = await rpc_error(
            state,
            "provider.custom_save",
            provider=_custom_provider_payload("Other"),
            api_key="replacement",
            expected_revision="absent",
        )
        assert competing_create["code"] == "settings_conflict"

        assert bundled == {
            "code": "invalid_request",
            "message": "Custom Provider id 'openai' conflicts with a bundled Provider",
        }
        assert reserved["code"] == "invalid_request"
        assert reserved["message"].startswith("The Custom Provider id 'con' is reserved on Windows")
        assert saved["provider"]["usable"] is True
        assert "api_key" not in saved["provider"]
        assert runtime.providers is providers
        assert runtime.models is models
        assert providers.get("local-ai").custom is True
        assert models.get("local-ai", "chat-model").context_window == 65_536
        assert runtime.storage.load_environment()["VBOT_CUSTOM_LOCAL_AI_API_KEY"] == "secret"
        assert "secret" not in runtime.storage.settings_path.read_text(encoding="utf-8")
        assert resource_changes(state) == [
            {"kind": "providers"},
            {"kind": "models"},
            {"kind": "data_store"},
        ]

        updated = _custom_provider_payload("Renamed")
        updated["models"]["chat-model"]["name"] = "Renamed Model"
        await rpc_result(state, "provider.custom_save", provider=updated)

        assert providers.get("local-ai").name == "Renamed"
        assert models.get("local-ai", "chat-model").name == "Renamed Model"
        listed = await rpc_result(state, "provider.custom_list")
        assert [item["id"] for item in listed["providers"]] == ["local-ai"]

        # A save based on an outdated record is refused; the current revision passes.
        stale = await rpc_error(
            state,
            "provider.custom_save",
            provider=updated,
            expected_revision=saved["provider"]["revision"],
        )
        assert stale["code"] == "settings_conflict"
        current = listed["providers"][0]["revision"]
        assert current != saved["provider"]["revision"]
        await rpc_result(state, "provider.custom_save", provider=updated, expected_revision=current)
        stale_delete = await rpc_error(
            state,
            "provider.custom_delete",
            provider_id="local-ai",
            expected_revision=saved["provider"]["revision"],
        )
        assert stale_delete["code"] == "settings_conflict"
        assert runtime.storage.load_custom_providers_settings()["local-ai"]["name"] == "Renamed"
        assert runtime.storage.load_environment()["VBOT_CUSTOM_LOCAL_AI_API_KEY"] == "secret"

        # The settings projection keeps configured, enabled and usable distinct: the
        # bundled keyless local Ollama Connection needs no key but is not yet added,
        # and its reachability is unknown until a probe runs.
        settings = await rpc_result(state, "settings.get")
        ollama = next(item for item in settings["providers"]["items"] if item["id"] == "ollama")
        local = next(item for item in ollama["connections"] if item["id"] == "ollama:local")
        assert local == {
            "id": "ollama:local",
            "type": "none",
            "label": "Local",
            "model_probe_available": True,
            "added": False,
            "configured": True,
            "enabled": False,
            "usable": False,
            "reachable": None,
            "accounts": [{"id": "default", "usable": True, "source": "none", "credential_key": ""}],
        }
        custom_items = settings["providers"]["custom_endpoints"]["items"]
        assert [item["id"] for item in custom_items] == ["local-ai"]

        # An account credential that no longer decrypts is removed with the rest.
        secrets = runtime.storage.secrets
        unrelated = "VBOT_CUSTOM_LOCAL_AI_API_KEY__DEFAULT"
        secrets.set_entry(CREDENTIALS, unrelated, "not-an-account")
        secrets.set_entry(CREDENTIALS, "VBOT_CUSTOM_LOCAL_AI_API_KEY__WORK", "work-secret")
        document = json.loads(secrets.path.read_text(encoding="utf-8"))
        entries = document[CREDENTIALS]
        entries["VBOT_CUSTOM_LOCAL_AI_API_KEY__WORK"] = entries["VBOT_CUSTOM_LOCAL_AI_API_KEY"]
        secrets.path.write_text(json.dumps(document), encoding="utf-8")
        assert secrets.reload().damaged == ("credentials/VBOT_CUSTOM_LOCAL_AI_API_KEY__WORK",)

        async def unavailable() -> None:
            raise StorageError("Provider catalog unavailable")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(runtime, "reload_custom_providers_async", unavailable)
            failed = await rpc_error(
                state, "provider.custom_delete", provider_id="local-ai", expected_revision=current
            )
            assert failed["code"] == "domain_error"
        assert runtime.storage.load_custom_providers_settings() == {}
        assert providers.get("local-ai").custom
        assert secrets.entry_names(CREDENTIALS) == (unrelated,)
        # Publication may resume after another credential write.
        secrets.set_entry(CREDENTIALS, "VBOT_CUSTOM_LOCAL_AI_API_KEY__NEXT", "new-secret")

        async def verify_during_delete(*_args: Any) -> str:
            deleted = await rpc_result(
                state, "provider.custom_delete", provider_id="local-ai", expected_revision=current
            )
            assert deleted == {"provider_id": "local-ai", "deleted": True, "credentials_removed": 2}
            return "verified"

        monkeypatch.setattr("server.rpc.connection_methods.check_api_key", verify_during_delete)
        result = await rpc_result(
            state,
            "provider.set_key",
            provider_id="local-ai",
            connection_id="local-ai:default",
            value="candidate",
            verify=True,
        )
        assert result == {"verification": "unavailable"}
        assert resource_changes(state)[-1] == {"kind": "data_store"}
        assert runtime.storage.load_custom_providers_settings() == {}
        assert secrets.entry_names(CREDENTIALS) == (unrelated, "VBOT_CUSTOM_LOCAL_AI_API_KEY__NEXT")
        with pytest.raises(KeyError):
            providers.get("local-ai")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["settings-sync", "secrets-sync", "secrets-lock"])
async def test_custom_provider_delete_retries_only_its_original_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    storage = StorageManager(tmp_path)
    runtime = SimpleNamespace(
        storage=storage,
        reload_custom_providers_async=AsyncMock(),
        reload_environment_credentials_async=AsyncMock(),
    )
    state = SimpleNamespace(runtime=runtime, event_bus=ServerEventBus())
    provider = _custom_provider_payload()
    provider_id = provider.pop("id")
    revision = custom_provider_revision(
        storage.save_custom_provider_settings(provider_id, provider)
    )
    key = "VBOT_CUSTOM_LOCAL_AI_API_KEY"
    storage.set_data_dir_credential(key, "old")
    storage.set_data_dir_credential(key + "__WORK", "old")

    def fail_sync(_source: Path, target: Path) -> None:
        if target.stem + "-sync" == failure:
            raise OSError("directory unavailable")

    with monkeypatch.context() as interrupted:
        if failure == "secrets-lock":
            interrupted.setattr(
                "core.secrets.store._acquire_write_lock", Mock(side_effect=SecretStoreError("busy"))
            )
        else:
            interrupted.setattr("core.utils.atomic._fsync_replace_directories", fail_sync)
        failed = await rpc_error(
            state, "provider.custom_delete", provider_id=provider_id, expected_revision=revision
        )
    assert failed["code"] == "domain_error"
    assert storage.load_custom_providers_settings() == {}
    storage.set_data_dir_credential(key, "replacement")
    storage.set_data_dir_credential(key + "__NEXT", "added")
    deleted = await rpc_result(
        state, "provider.custom_delete", provider_id=provider_id, expected_revision=revision
    )
    assert deleted["credentials_removed"] == (1 if failure == "secrets-lock" else 2)
    assert storage.load_environment() == {key: "replacement", key + "__NEXT": "added"}


@pytest.mark.asyncio
async def test_custom_provider_wire_block_shapes_requests_live(
    initialized_runtime_config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``wire`` block is the Provider's wire profile data: requests, ``model.get``
    and the reasoning report use it, a save applies it to existing Adapters, and a
    block with entries vBot would ignore is refused without saving anything."""

    monkeypatch.delenv("VBOT_CUSTOM_LOCAL_AI_API_KEY", raising=False)
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    try:
        state = SimpleNamespace(
            runtime=runtime,
            event_bus=ServerEventBus(),
            server_bind={"listen_host": "127.0.0.1", "listen_port": 8420, "port_source": "default"},
        )
        provider = _custom_provider_payload()
        provider["models"]["chat-model"]["capabilities"]["reasoning"] = True
        provider["wire"] = {
            "family_defaults": [
                {
                    "when": {"prefix": "chat-", "connections": "default"},
                    "set": {
                        "protocol": "chat_completions",
                        "reasoning": {"dialect": "thinking_toggle", "floor": ["low", "high"]},
                    },
                }
            ]
        }
        await rpc_result(state, "provider.custom_save", provider=provider, api_key="secret")
        adapter = runtime.get_adapter(ConnectionRef("local-ai", "local-ai:default"))
        assert isinstance(adapter, OpenAICompatibleAdapter)
        url = "http://127.0.0.1:8080/v1/chat/completions"

        toggled = await sent_payload(
            adapter, url=url, model_id="chat-model", thinking_effort="high"
        )
        model = (await rpc_result(state, "model.get", model="local-ai/chat-model"))["model"]

        assert toggled["thinking"] == {"type": "enabled"}
        assert "reasoning_effort" not in toggled
        assert model["wire_profiles"]["default"]["reasoning_dialect"] == "thinking_toggle"
        assert model["wire_profiles"]["default"]["wire_status"] == "inferred"
        assert adapter.describe_reasoning_render("chat-model", "high") == (
            ReasoningIntent(REASONING_INTENT_ON)
        )

        # Existing rules remain corrections above explicit catalog facts after a live save.
        provider["models"]["chat-model"]["capabilities"]["reasoning"] = False
        provider["wire"]["rules"] = [
            {"when": {"prefix": "chat-"}, "set": {"reasoning": {"supported": True}}}
        ]
        await rpc_result(state, "provider.custom_save", provider=provider)
        corrected = await sent_payload(
            adapter, url=url, model_id="chat-model", thinking_effort="high"
        )
        assert corrected["thinking"] == {"type": "enabled"}

        refused = await rpc_error(
            state,
            "provider.custom_save",
            provider={**provider, "wire": {"connections": {"api-key": {}}}},
        )

        assert refused["code"] == "invalid_request"
        assert refused["data"] == {
            "wire_issues": [
                "wire.connections.api-key: unknown Connection (this Provider has default), "
                "ignoring it"
            ]
        }
        assert "was not saved" in refused["message"]
        assert (
            runtime.storage.load_custom_providers_settings()["local-ai"]["wire"]
            == (provider["wire"])
        )

        # Without a block, the same Adapter falls back to the protocol defaults.
        provider["models"]["chat-model"]["capabilities"]["reasoning"] = True
        await rpc_result(state, "provider.custom_save", provider={**provider, "wire": None})
        effort = await sent_payload(adapter, url=url, model_id="chat-model", thinking_effort="high")

        assert effort["reasoning_effort"] == "high"
        assert "thinking" not in effort
        assert "wire" not in runtime.storage.load_custom_providers_settings()["local-ai"]
        await adapter.aclose()
    finally:
        await runtime.aclose()
