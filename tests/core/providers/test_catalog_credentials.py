"""Account selection for the Provider-owned catalog discovery credential."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import respx

from core.models.models import ModelRegistry
from core.providers import _catalog_sources
from core.providers.account_catalogs import (
    AccountCatalogs,
    account_model_routes,
    credential_fingerprint,
)
from core.providers.accounts import Account
from core.providers.credentials import ProviderCredentialResolver
from core.providers.providers import AuthConfig, ConnectionConfig, OAuthConfig, ProviderRegistry
from core.providers.runtime import ProviderRuntime
from core.providers.token_store import OAuthToken, TokenStore
from core.storage import StorageManager


class _RecordingTokenGetter:
    instances: list[_RecordingTokenGetter] = []

    def __init__(self, token_store: Any, account: Account, oauth: Any) -> None:
        self.account = account
        _RecordingTokenGetter.instances.append(self)

    async def __call__(self) -> str:
        return f"token-for-{self.account.account_id}"


class _AccountResolvingCredentials:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str | None]] = []

    def resolve_account_id(
        self, provider_id: str, connection_id: str, account_id: str | None = None
    ) -> str:
        self.requests.append((provider_id, connection_id, account_id))
        return account_id or "first_usable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connection_id", "expected_request", "expected_account"),
    [
        ("openai:subscription:work", "work", "work"),
        ("openai:subscription", None, "first_usable"),
    ],
)
async def test_oauth_credential_honors_explicit_account_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connection_id: str,
    expected_request: str | None,
    expected_account: str,
) -> None:
    _RecordingTokenGetter.instances = []
    monkeypatch.setattr(_catalog_sources, "OAuthTokenGetter", _RecordingTokenGetter)
    credentials = _AccountResolvingCredentials()
    storage = StorageManager(tmp_path)
    runtime = ProviderRuntime(
        providers=ProviderRegistry({}),
        models=ModelRegistry({}),
        credentials=cast(Any, credentials),
        token_store=TokenStore(storage.secrets),
        storage=storage,
        resources_path=storage.resources_dir,
        logger=logging.getLogger("vbot.providers.runtime"),
    )
    connection = ConnectionConfig(
        id="subscription",
        type="oauth",
        label="Subscription",
        auth=AuthConfig(header="Authorization", prefix="Bearer "),
        oauth=OAuthConfig(
            flow="device", client_id="client", device_auth_url="", token_url="", scopes=[]
        ),
    )

    async with runtime.discovery_credential("openai", connection_id, connection) as (
        _connection,
        credential,
    ):
        assert not isinstance(credential, str)
        assert await credential() == f"token-for-{expected_account}"

    assert credentials.requests == [("openai", "subscription", expected_request)]
    assert [getter.account for getter in _RecordingTokenGetter.instances] == [
        Account("openai", "subscription", expected_account)
    ]


@pytest.mark.asyncio
@respx.mock
async def test_copilot_discovery_uses_the_selected_accounts_refreshed_endpoint(
    tmp_path: Path,
) -> None:
    resources = Path(__file__).resolve().parents[3] / "resources"
    registry = ProviderRegistry.load(resources)
    storage = StorageManager(tmp_path)
    tokens = TokenStore(storage.secrets)
    runtime = ProviderRuntime(
        providers=registry,
        models=ModelRegistry({}),
        credentials=ProviderCredentialResolver(registry, token_store=tokens),
        token_store=tokens,
        storage=storage,
        resources_path=resources,
        logger=logging.getLogger("vbot.providers.runtime"),
    )
    provider = "github-copilot"
    connection = registry.get(provider).get_connection("oauth")
    assert connection.oauth is not None and connection.oauth.token_exchange_url
    work_endpoint = "https://api.enterprise.githubcopilot.com"
    personal_endpoint = "https://api.individual.githubcopilot.com"
    tokens.save(
        Account(provider, connection.id, "work"),
        OAuthToken(
            access_token="expired-work-token",
            expires_at=datetime(2000, 1, 1, tzinfo=UTC),
            extra={"github_oauth_token": "work-login"},
        ),
    )

    async def exchange(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer work-login"
        await tokens.save_async(
            Account(provider, connection.id),
            OAuthToken("personal-token", extra={"copilot_api_endpoint": personal_endpoint}),
        )
        return httpx.Response(
            200, json={"token": "work-token", "endpoints": {"api": work_endpoint}}
        )

    respx.get(connection.oauth.token_exchange_url).mock(side_effect=exchange)
    try:
        for target, expected_token, expected_endpoint in (
            ("github-copilot:oauth", "work-token", work_endpoint),
            ("github-copilot:oauth", "personal-token", personal_endpoint),
            ("github-copilot:oauth:work", "work-token", work_endpoint),
        ):
            async with runtime.discovery_credential(provider, target, connection) as (
                route,
                getter,
            ):
                assert not isinstance(getter, str)
                assert await getter() == expected_token
                assert route.base_url == expected_endpoint
    finally:
        await runtime.aclose_transports()
        runtime.close_wire_observations()
        tokens.close()


@pytest.mark.asyncio
@respx.mock
async def test_private_catalog_selects_per_account_and_survives_an_offline_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    resources = Path(__file__).resolve().parents[3] / "resources"
    registry = ProviderRegistry.load(resources)
    keys = {"OPENCODE_API_KEY": "personal", "OPENCODE_API_KEY__WORK": "business"}
    store = tmp_path / "private-catalogs"

    def resolver() -> ProviderCredentialResolver:
        return ProviderCredentialResolver(
            registry, process_env=keys, account_catalogs=AccountCatalogs(store)
        )

    credentials = resolver()
    storage = StorageManager(tmp_path)
    runtime = ProviderRuntime(
        providers=registry,
        models=ModelRegistry({}),
        credentials=credentials,
        token_store=TokenStore(storage.secrets),
        storage=storage,
        resources_path=resources,
        logger=logging.getLogger("vbot.providers.runtime"),
    )
    provider = "opencode-zen"
    route = "opencode-zen:api-key"
    memberships = {"Bearer personal": ["one"], "Bearer business": ["two"]}

    def models(request: httpx.Request) -> httpx.Response:
        ids = memberships[request.headers["Authorization"]]
        return httpx.Response(200, json={"data": [{"id": model} for model in ids]})

    endpoint = respx.get("https://opencode.ai/inference/v1/models").mock(side_effect=models)
    started, release = asyncio.Event(), asyncio.Event()
    held_accounts: set[str] = set()

    async def hold_go(request: httpx.Request) -> httpx.Response:
        held_accounts.add(request.headers["Authorization"])
        if len(held_accounts) == len(memberships):
            started.set()
        await release.wait()
        return models(request)

    respx.get("https://opencode.ai/inference/go/v1/models").mock(side_effect=hold_go)
    slow = asyncio.create_task(
        _catalog_sources.refresh_account_catalogs(runtime, provider_id="opencode-go")
    )
    try:
        async with asyncio.timeout(3):
            await started.wait()
            assert (
                await _catalog_sources.refresh_account_catalogs(runtime, provider_id="opencode-go")
                == []
            )
            assert (
                await _catalog_sources.refresh_account_catalogs(runtime, provider_id=provider) == []
            )
        assert not slow.done()
    finally:
        release.set()
        await slow
    assert endpoint.call_count == 2
    choices = account_model_routes(credentials, provider, route)
    assert choices("one") == route + ":default"
    assert choices("two") == route + ":work"
    assert choices("missing") is None
    assert account_model_routes(credentials, provider, route + ":default")("two") is None

    memberships["Bearer personal"] = ["three"]
    assert (
        await _catalog_sources.refresh_account_catalogs(runtime, provider_id=provider, force=True)
        == []
    )
    restarted = resolver()
    assert account_model_routes(restarted, provider, route)("one") is None
    assert account_model_routes(restarted, provider, route)("three") == route + ":default"
    memberships["Bearer business"] = [" "]
    errors = await _catalog_sources.refresh_account_catalogs(
        runtime, provider_id=provider, force=True
    )
    assert [error["connection_id"] for error in errors] == [route + ":work"]
    assert route in caplog.text and route + ":work" not in caplog.text
    assert account_model_routes(credentials, provider, route)("two") == route + ":work"
    assert account_model_routes(credentials, provider, route)("three") == route + ":default"
    memberships["Bearer business"] = ["two"]
    memberships["Bearer personal"] = []
    assert (
        await _catalog_sources.refresh_account_catalogs(runtime, provider_id=provider, force=True)
        == []
    )
    assert account_model_routes(credentials, provider, route)("three") is None
    # A replaced slot does not inherit the previous workspace. A confirmed sibling still wins.
    keys["OPENCODE_API_KEY"] = "new"
    assert account_model_routes(restarted, provider, route)("two") == route + ":work"
    assert account_model_routes(restarted, provider, route)("unknown") == route + ":default"
    del keys["OPENCODE_API_KEY"]
    previously_chosen = account_model_routes(restarted, provider, route)("two")
    keys["OPENCODE_API_KEY"] = "personal"
    assert previously_chosen == route + ":work"
    assert restarted.get_credentials(provider, previously_chosen) == "business"
    assert all("business" not in path.read_text() for path in store.rglob("*.json"))
    await runtime.aclose_transports()
    runtime.close_wire_observations()


def test_private_catalog_can_replace_a_damaged_membership(tmp_path: Path) -> None:
    account = Account("opencode-zen", "api-key", "private_slot")
    credential = credential_fingerprint("test-key")
    model_ids = frozenset({"model"})
    AccountCatalogs(tmp_path).replace(account, credential, model_ids)
    next(tmp_path.rglob("*.json")).write_text("[" * 25000 + "]" * 25000, encoding="utf-8")
    catalog = AccountCatalogs(tmp_path)
    assert catalog.get(account, credential) is None
    assert catalog.replace(account, credential, model_ids)
    assert AccountCatalogs(tmp_path).get(account, credential) == model_ids


def test_private_catalog_retries_unreadable_membership_without_logging_account(
    tmp_path: Path,
    deny_access,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    account = Account("opencode-zen", "api-key", "private_slot")
    credential = credential_fingerprint("test-key")
    model_ids = frozenset({"model"})
    AccountCatalogs(tmp_path).replace(account, credential, model_ids)
    catalog = AccountCatalogs(tmp_path)
    deny_access(next(tmp_path.rglob("*.json")))

    with caplog.at_level(logging.INFO, logger="vbot.providers.catalogs"):
        assert catalog.get(account, credential) is None
        assert catalog.get(account, credential) is None
        monkeypatch.undo()
        assert catalog.get(account, credential) == model_ids

    assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.INFO]
    assert account.account_id not in caplog.text
