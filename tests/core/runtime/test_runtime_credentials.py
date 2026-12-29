"""Runtime credential sources: data-directory credentials behind the process environment."""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
import respx

from core.chat.errors import ChatError
from core.chat.model_resolution import _resolve_agent_connection
from core.providers.account_catalogs import account_model_routes, credential_fingerprint
from core.providers.accounts import Account, ConnectionRef
from core.providers.token_getter import OAuthTokenGetter
from core.providers.token_store import OAuthToken, TokenStore
from core.runtime.runtime import Runtime
from core.secrets import CREDENTIALS, SecretStore
from core.utils.config import Config
from core.utils.errors import ConfigError
from tests.core.channels.channels_test_support import make_config
from tests.core.extensions.extension_test_support import write_extension
from tests.core.providers.oauth_test_support import (
    OPENAI_TOKEN_URL,
    jwt_with_account,
    openai_oauth_config,
)
from tests.core.providers.usage_test_support import USAGE_RESPONSES, FakeTransport

OPENROUTER = ConnectionRef("openrouter", "openrouter:api-key")


@respx.mock
@pytest.mark.asyncio
async def test_restart_reuses_only_usage_of_the_same_login(
    initialized_runtime_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = initialized_runtime_config
    secrets = SecretStore(config.data_dir)
    key = "OLLAMA_API_KEY__WORK"
    monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OLLAMA_API_KEY", "unchanged")
    secrets.set_entry(CREDENTIALS, key, "first-key")
    tokens = TokenStore(secrets)
    account = Account("openai", "subscription")
    access = jwt_with_account("same-account")
    tokens.save(account, OAuthToken(access, "refresh"))
    other = Account("openai", "subscription", "other")
    tokens.save(other, OAuthToken(access + "-other"))
    routed = Account("openai", "subscription", "routed")
    tokens.save(routed, OAuthToken("opaque", extra={"chatgpt_account_id": "first"}))
    copilot = Account("github-copilot", "oauth")
    tokens.save(copilot, OAuthToken("short-lived", extra={"github_oauth_token": "github-login"}))
    transport = FakeTransport(USAGE_RESPONSES)
    monkeypatch.setattr("core.providers.usage.HttpxUsageTransport.get", transport.get)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        assert await runtime.provider_usage.collect_history_sample()
        history = (await runtime.provider_usage.history_report()).samples
        calls = len(transport.calls)
    finally:
        await runtime.aclose()

    proof = (config.data_dir / "artifacts" / "provider-usage-logins").read_bytes()
    public = str(history[0].to_dict()).encode()
    for token in ("first-key", access, "github-login"):
        assert token.encode() not in proof + public
        assert credential_fingerprint(token).encode() not in proof + public

    # A replaced API key and a new login to the same workspace must not
    # inherit the old measurements. Ordinary OAuth renewal is different.
    secrets.set_entry(CREDENTIALS, key, "replacement")
    tokens.save(other, OAuthToken(access + "-reconnected"))
    tokens.save(routed, OAuthToken("opaque", extra={"chatgpt_account_id": "second"}))
    tokens.save(copilot, OAuthToken("renewed", extra={"github_oauth_token": "github-login"}))
    getter = OAuthTokenGetter(tokens, account, openai_oauth_config())
    respx.post(OPENAI_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": access + "2", "expires_in": 600})
    )
    await getter.refresh_after_rejection(access, status_code=401, response_body="")

    runtime.start()
    try:
        assert await runtime.provider_usage._initial_history_delay() > 0  # noqa: SLF001
        restored = {
            (row["connection"], row["account"]) for row in runtime.provider_usage.observations()
        }
        assert ("ollama-cloud:api-key", "default") in restored
        assert ("openai:subscription", "default") in restored
        assert ("github-copilot:oauth", "default") in restored
        previous = {(row["connection"], row["account"]) for row in history[0].providers}
        assert previous - restored == {
            ("ollama-cloud:api-key", "work"),
            ("openai:subscription", "other"),
            ("openai:subscription", "routed"),
        }
        assert (await runtime.provider_usage.history_report()).samples == history
        assert len(transport.calls) == calls
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_data_dir_credentials_supply_providers_behind_the_process_environment(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    SecretStore(config.data_dir).set_entry(CREDENTIALS, "OPENROUTER_API_KEY", "sk-or-from-data-dir")
    # A plaintext .env of an earlier vBot is never read.
    config.data_dir.joinpath(".env").write_text("OPENAI_API_KEY=sk-plaintext\n", encoding="utf-8")
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        adapter = runtime.get_adapter(OPENROUTER)
        assert runtime.has_provider_credentials("openrouter") is True
        assert runtime.get_provider_credentials("openrouter") == "sk-or-from-data-dir"
        assert await adapter._token_getter() == "sk-or-from-data-dir"  # type: ignore[attr-defined]
        # Data-directory credentials never leak into the live process environment.
        assert "OPENROUTER_API_KEY" not in os.environ

        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-from-process")
        assert runtime.get_provider_credentials("openrouter") == "sk-or-from-process"
        adapter = runtime.get_adapter(OPENROUTER)
        assert await adapter._token_getter() == "sk-or-from-process"  # type: ignore[attr-defined]

        # Even an empty process value wins over the data-directory fallback.
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        assert runtime.has_provider_credentials("openrouter") is False
        with pytest.raises(ConfigError):
            runtime.get_adapter(OPENROUTER)

        # Provider-level status: usable as soon as any Connection is usable.
        assert runtime.has_provider_credentials("openai") is False
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake-key")
        assert runtime.has_provider_credentials("openai") is True
    finally:
        runtime.stop()


def test_environment_credentials_prefer_the_process_and_reload_into_live_resolvers(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("CHANNEL_TOKEN_TEST", "GITHUB_TOKEN", "GitHub_Token", "OPENCODE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        assert runtime.environment_credential_source("CHANNEL_TOKEN_TEST") is None
        assert runtime.resolve_environment_credential("CHANNEL_TOKEN_TEST") == ""

        runtime.storage.set_data_dir_credential("CHANNEL_TOKEN_TEST", "data-token")
        runtime.storage.set_data_dir_credential("GITHUB_TOKEN", "fallback-token")
        runtime.reload_environment_credentials()
        assert runtime.environment_credential_source("CHANNEL_TOKEN_TEST") == "data_dir"
        assert runtime.resolve_environment_credential("CHANNEL_TOKEN_TEST") == "data-token"

        monkeypatch.setenv("CHANNEL_TOKEN_TEST", "process-token")
        assert runtime.environment_credential_source("CHANNEL_TOKEN_TEST") == (
            "process_environment"
        )
        assert runtime.resolve_environment_credential("CHANNEL_TOKEN_TEST") == "process-token"

        # The fallback follows the host's name case rules: a Skill granting
        # ``GitHub_Token`` resolves a data-directory ``GITHUB_TOKEN`` on Windows,
        # and every spelling resolves the uppercase entry, never an older
        # lowercase one an earlier build stored beside it.
        runtime.storage.secrets.set_entry(CREDENTIALS, "github_token", "older-spelling")
        runtime.reload_environment_credentials()
        for ignore_case in (True, False):
            monkeypatch.setattr("core.runtime.runtime._ENVIRONMENT_NAMES_IGNORE_CASE", ignore_case)
            if ignore_case:
                for spelling in ("GitHub_Token", "github_token"):
                    assert runtime.resolve_environment_credential(spelling) == "fallback-token"
                assert runtime.environment_credential_source("GitHub_Token") == "data_dir"
            else:
                assert runtime.resolve_environment_credential("GitHub_Token") == ""
                assert runtime.environment_credential_source("GitHub_Token") is None
            assert runtime.resolve_environment_credential("GITHUB_TOKEN") == "fallback-token"

        # A post-start API key enables bare-model resolution in the already
        # injected chat and Agent resolvers, without a restart or a pin.
        dependencies = runtime.chat_loop._dependencies  # noqa: SLF001 - injected resolver seam.
        injected_resolver = dependencies.provider_credentials
        model = "opencode-go/deepseek-v4-pro"
        agent = runtime.agents.update("main", model=model)
        with pytest.raises(ChatError):
            _resolve_agent_connection(dependencies, agent)

        runtime.storage.set_data_dir_credential("OPENCODE_API_KEY", "test-secret")
        runtime.reload_environment_credentials()

        assert runtime.provider_credentials is injected_resolver
        assert _resolve_agent_connection(dependencies, agent) == (
            "opencode-go",
            "opencode-go:api-key:default",
        )
        runtime.agent_resolver.require_model_configured(model)
    finally:
        runtime.stop()


@pytest.mark.asyncio
async def test_environment_credential_names_join_every_owner_and_each_resolved_name(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_extension(
        config.data_dir / "extensions",
        "hub",
        "def register(api):\n"
        "    api.register_settings([\n"
        "        {'key': 'token', 'type': 'secret', 'label': 'Token', 'env_key': 'HUB_TOKEN'},\n"
        "    ])\n",
    )
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        await runtime.channel_service.create_channel(
            replace(make_config(enabled=False), agent_id="main")
        )
        await runtime.reload_extensions()
        runtime.storage.set_data_dir_credential("STORED_TOKEN", "stored")
        runtime.reload_environment_credentials()

        names = runtime.environment_credential_names()
        for name in (
            "OPENAI_API_KEY",
            "OPENAI_API_KEY__WORK",  # an Account of the Connection
            "BRAVE_API_KEY",
            "TELEGRAM_BOT_TOKEN_TG_ASSISTANT",
            "HUB_TOKEN",
            "STORED_TOKEN",
        ):
            assert name in names
        assert not any(name in names for name in ("PATH", "OPENAI_API_KEY__DEFAULT", "MCP_TOKEN"))
        # A name vBot's consumers resolve, such as an MCP credential reference, counts from then on.
        runtime.resolve_environment_credential("MCP_TOKEN")
        assert "MCP_TOKEN" in runtime.environment_credential_names()
        # Names compare as the host compares them.
        monkeypatch.setattr("core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE", True)
        assert "openai_api_key__work" in runtime.environment_credential_names()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_account_catalog_refresh_follows_key_changes_without_blocking_local_settings(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "OPENCODE_API_KEY__WORK"
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.setenv(key, "initial")
    pending = asyncio.Event()
    release = asyncio.Event()
    published = asyncio.Event()
    runtime.add_model_catalog_changed_callback(published.set)
    requests: list[tuple[str, str]] = []

    async def fetch(provider, _connection, credential):
        requests.append((provider.id, credential))
        if len(requests) == 2:
            pending.set()
        await release.wait()
        return credential, frozenset({credential})

    monkeypatch.setattr("core.models.discovery.fetch_account_model_ids", fetch)
    usage = FakeTransport(USAGE_RESPONSES)
    monkeypatch.setattr("core.providers.usage.HttpxUsageTransport.get", usage.get)
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert requests == []
    monkeypatch.delenv(key)

    # Account invalidation, catalog enrollment and resolution must agree
    # when the Secret Store retains a mixed-case spelling on Windows.
    monkeypatch.setattr("core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE", True)
    key = "opencode_api_key__Work"
    runtime.storage.set_data_dir_credential(key, "first")
    await runtime.reload_environment_credentials_async()
    try:
        await pending.wait()
        await runtime.provider_usage.report(["opencode-go:api-key:work"])
        assert usage.calls[-1][1]["Authorization"] == "Bearer first"
        # Neither an unrelated write nor replacing the key waits for the old HTTP requests.
        runtime.storage.set_data_dir_credential("OTHER_SERVICE", "new")
        await runtime.reload_environment_credentials_async()
        assert runtime.provider_usage.observations()[0]["account"] == "work"
        runtime.storage.set_data_dir_credential(key, "replacement")
        await runtime.reload_environment_credentials_async()
        assert runtime.provider_usage.observations() == []
        await runtime.provider_usage.report(["opencode-go:api-key:work"])
        assert usage.calls[-1][1]["Authorization"] == "Bearer replacement"
    finally:
        release.set()
    expected_providers = {"opencode-zen", "opencode-go"}
    async with asyncio.timeout(3):
        while any(
            account_model_routes(runtime.provider_credentials, provider, f"{provider}:api-key")(
                "first"
            )
            is not None
            for provider in expected_providers
        ):
            await published.wait()
            published.clear()
    assert sorted(requests) == sorted(
        (provider, token) for provider in expected_providers for token in ("first", "replacement")
    )
    for provider in expected_providers:
        routes = account_model_routes(runtime.provider_credentials, provider, f"{provider}:api-key")
        assert routes("first") is None
        assert routes("replacement") == f"{provider}:api-key:work"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["restart", "remove-provider"])
async def test_worker_publication_invalidates_only_current_accounts(
    config: Config, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    key = "OPENROUTER_API_KEY"
    monkeypatch.delenv(key, raising=False)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    if change == "remove-provider":
        runtime.storage.save_custom_provider_settings(
            "local-ai",
            {"name": "Local", "adapter": "openai_compatible", "base_url": "http://localhost"},
        )
        runtime.reload_custom_providers()
    runtime.storage.set_data_dir_credential(key, "old")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    list_ids = runtime.providers.list_ids
    invalidated = Mock()

    def held_ids() -> list[str]:
        ids = list_ids()
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return ids

    def watch_accounts() -> None:
        for owner in (runtime._provider_operations(), runtime.chat_loop, runtime.provider_usage):
            monkeypatch.setattr(owner, "account_credentials_changed", invalidated)

    watch_accounts()
    monkeypatch.setattr(runtime.providers, "list_ids", held_ids)
    pending = asyncio.create_task(asyncio.to_thread(runtime.reload_environment_credentials))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        monkeypatch.setattr(runtime.providers, "list_ids", list_ids)
        if change == "remove-provider":
            runtime.storage.delete_custom_provider_settings("local-ai")
            await runtime.reload_custom_providers_async()
        else:
            runtime.storage.set_data_dir_credential(key, "new")
            await runtime.aclose()
            runtime.start()
            watch_accounts()
        release.set()
        await pending
        if change == "remove-provider":
            assert runtime.get_provider_credentials("openrouter") == "old"
            invalidated.assert_called_with("openrouter", "api-key", "default")
        else:
            assert runtime.get_provider_credentials("openrouter") == "new"
            invalidated.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["reload", "restart"])
async def test_async_credential_reload_cannot_restore_a_superseded_snapshot(
    config: Config, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    monkeypatch.delenv("CHANNEL_TOKEN_TEST", raising=False)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    loop = asyncio.get_running_loop()
    retire = Mock(wraps=runtime._provider_operations().retire_http_transports)
    monkeypatch.setattr(runtime._provider_operations(), "retire_http_transports", retire)
    entered = asyncio.Event()
    release = threading.Event()
    load_environment = runtime.storage.load_environment

    def old_snapshot() -> dict[str, str]:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return {"CHANNEL_TOKEN_TEST": "old"}

    monkeypatch.setattr(runtime.storage, "load_environment", old_snapshot)
    pending = asyncio.create_task(runtime.reload_environment_credentials_async())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        monkeypatch.setattr(runtime.storage, "load_environment", load_environment)
        runtime.storage.set_data_dir_credential("CHANNEL_TOKEN_TEST", "new")
        if replacement == "restart":
            await runtime.aclose()
            runtime.start()
        else:
            runtime.reload_environment_credentials()
        release.set()
        await pending
        assert runtime.resolve_environment_credential("CHANNEL_TOKEN_TEST") == "new"
        # Only a published snapshot retires pools; stale reads cannot disturb them.
        assert retire.call_count == (1 if replacement == "reload" else 0)
    finally:
        release.set()
        await pending
        await runtime.aclose()
