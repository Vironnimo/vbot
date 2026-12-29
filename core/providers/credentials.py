"""Provider credential resolution and connection usability.

Credentials are resolved per connection *account* — a named credential
slot (see :mod:`core.providers.accounts`). API-key connections (and
OAuth stubs that carry a ``credential_key``) map accounts to environment
keys derived from the connection's base ``credential_key``; token-store
OAuth connections map accounts to per-account token files.

The resolver is also the single owner of connection *usability*: a
connection is usable when it is enabled (user override in settings
``providers.connections``, else its type default — see
:func:`core.providers.providers.connection_default_enabled`) AND has
credentials. Gating consumers (model listing, task targets, auto-refresh,
usage probes, chat connection selection) ask :meth:`is_usable`;
credential-management surfaces keep asking :meth:`has_credentials`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from copy import copy

from core.providers.account_catalogs import (
    OAUTH_CATALOG_GRANT,
    AccountCatalogs,
    ModelAccountRoutes,
    credential_fingerprint,
)
from core.providers.accounts import (
    DEFAULT_ACCOUNT_ID,
    Account,
    ProviderAccount,
    account_id_from_credential_key,
    derive_credential_key,
    split_connection_id,
    validate_account_id,
)
from core.providers.openai_subscription_auth import openai_usage_fingerprint
from core.providers.providers import (
    ConnectionConfig,
    ProviderRegistry,
    connection_default_enabled,
)
from core.providers.token_store import TokenStore
from core.secrets import credential_name_key
from core.utils.errors import ConfigError
from core.utils.workers import BoundedWorkerPool

# Local Settings, Account and catalog snapshots. Network calls remain asynchronous.
PROVIDER_ACCESS_WORKERS = BoundedWorkerPool(name="catalog-access", max_workers=4)


class ProviderCredentialResolver:
    """Resolve provider credentials from process env with data-dir fallback."""

    def __init__(
        self,
        provider_registry: ProviderRegistry,
        *,
        fallback_credentials: Mapping[str, str] | None = None,
        process_env: Mapping[str, str] | None = None,
        token_store: TokenStore | None = None,
        account_catalogs: AccountCatalogs | None = None,
        enabled_overrides_loader: Callable[[], Mapping[str, bool]] | None = None,
    ) -> None:
        self.account_catalogs = account_catalogs
        self._provider_registry = provider_registry
        self._fallback_credentials = dict(fallback_credentials or {})
        self._process_env = os.environ if process_env is None else process_env
        self._token_store = token_store
        # Read live on every check (no reload hook) so an enable/disable
        # applies to the next listing/request without a restart. ``None``
        # means "no overrides" — type defaults apply.
        self._enabled_overrides_loader = enabled_overrides_loader

    def snapshot_connection_settings(
        self, overrides: Mapping[str, bool] | None = None
    ) -> ProviderCredentialResolver:
        """Read Connection status against one already-loaded Settings document."""
        enabled = dict(self._enabled_overrides() if overrides is None else overrides)
        view = copy(self)
        view._enabled_overrides_loader = lambda: enabled
        return view

    def reload_fallback_credentials(self, fallback_credentials: Mapping[str, str]) -> None:
        """Replace the data-dir credential snapshot without replacing this resolver.

        Runtime services receive this resolver through dependency injection at
        startup. Preserving its identity makes a credential reload visible to
        every already-wired consumer instead of leaving some of them with a
        stale pre-reload instance.
        """

        self._fallback_credentials = dict(fallback_credentials)

    def has_credentials(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether a provider, connection, or account has credentials.

        *connection_id* uses the compositional ``provider:connection[:account]``
        grammar. Without an account part, any usable account on the
        connection counts; without a connection id, any usable account on
        any connection counts.
        """

        provider_config = self._provider_registry.get(provider_id)
        if connection_id is not None:
            connection, account_id = self._get_connection(provider_id, connection_id)
            return self._has_connection_credentials(provider_id, connection, account_id)

        for connection in provider_config.connections:
            if self._has_connection_credentials(provider_id, connection, None):
                return True
        return False

    def is_connection_enabled(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether a connection (or any of a provider's) is enabled.

        Enablement is connection-level — an account part in *connection_id*
        is ignored. The user override from settings wins; without one the
        connection's type default applies (keyed → enabled, keyless → disabled).
        """

        provider_config = self._provider_registry.get(provider_id)
        if connection_id is not None:
            connection, _account_id = self._get_connection(provider_id, connection_id)
            return self._connection_enabled(provider_id, connection)

        return any(
            self._connection_enabled(provider_id, connection)
            for connection in provider_config.connections
        )

    def is_connection_added(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether a connection has been explicitly added by the user.

        Credentialed connections are added by storing their credential. Keyless
        connections have no credential artifact, so the presence of their
        persisted enablement override is the durable enrollment marker. The
        override's value is deliberately irrelevant: disabling an added local
        Provider must not move it back into the Add Provider catalog.
        """

        provider_config = self._provider_registry.get(provider_id)
        if connection_id is not None:
            connection, _account_id = self._get_connection(provider_id, connection_id)
            return self._connection_added(provider_id, connection)

        return any(
            self._connection_added(provider_id, connection)
            for connection in provider_config.connections
        )

    def is_usable(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether a connection (or any of a provider's) is enabled AND credentialed.

        This is the gate for behavior: model listing, task-target expansion,
        catalog auto-refresh, usage probes, and chat connection selection all
        ask this. Without a *connection_id*, the provider counts as usable when
        at least one connection is both enabled and credentialed (the
        conjunction is per connection, never across two different ones).
        """

        provider_config = self._provider_registry.get(provider_id)
        if connection_id is not None:
            connection, account_id = self._get_connection(provider_id, connection_id)
            return self._connection_enabled(
                provider_id, connection
            ) and self._has_connection_credentials(provider_id, connection, account_id)

        return any(
            self._connection_enabled(provider_id, connection)
            and self._has_connection_credentials(provider_id, connection, None)
            for connection in provider_config.connections
        )

    def account_catalog_fingerprint(
        self, account: Account, *, used_token: str | None = None
    ) -> str | None:
        """Identify one grant across token rotations and reject results for replaced credentials."""
        connection = self._get_local_connection(account.provider_id, account.local_connection_id)
        if self._uses_token_store(connection):
            token = self._token_store.load(account) if self._token_store else None
            if token is None or (used_token is not None and used_token != token.access_token):
                return None
            return token.extra.get(OAUTH_CATALOG_GRANT) or credential_fingerprint(
                token.access_token
            )
        try:
            credential = self.get_credentials(account.provider_id, account.connection_id)
        except ConfigError:
            return None
        if used_token is not None and credential != used_token:
            return None
        return credential_fingerprint(credential)

    def account_usage_fingerprint(
        self,
        account: Account,
        *,
        used_token: str | None = None,
        used_chatgpt_account_id: str | None = None,
    ) -> str | None:
        """Check the login that supplied a usage measurement without refreshing it."""
        if account.provider_id != "openai":
            return self.account_catalog_fingerprint(account, used_token=used_token)
        token = self._token_store.load(account) if self._token_store else None
        if token is None or (used_token is not None and used_token != token.access_token):
            return None
        return openai_usage_fingerprint(token.access_token, token.extra, used_chatgpt_account_id)

    def account_model_routes(self, provider_id: str, connection_id: str) -> ModelAccountRoutes:
        """Snapshot Account access once for a list or a single routing decision."""
        if self.account_catalogs is None:
            return ModelAccountRoutes(connection_id)
        connection, pinned_account = self._get_connection(provider_id, connection_id)
        candidates: list[tuple[str, frozenset[str] | None]] = []
        for slot in self.list_accounts(provider_id, connection.id):
            if not slot.usable or (pinned_account is not None and slot.id != pinned_account):
                continue
            account = Account(provider_id, connection.id, slot.id)
            fingerprint = self.account_catalog_fingerprint(account)
            if fingerprint is not None:
                candidates.append((slot.id, self.account_catalogs.get(account, fingerprint)))
        return ModelAccountRoutes(connection_id, tuple(candidates))

    def _connection_enabled(self, provider_id: str, connection: ConnectionConfig) -> bool:
        overrides = self._enabled_overrides()
        override = overrides.get(f"{provider_id}:{connection.id}")
        if isinstance(override, bool):
            return override
        return connection_default_enabled(connection)

    def _connection_added(self, provider_id: str, connection: ConnectionConfig) -> bool:
        if connection.type in {"none", "external"}:
            return f"{provider_id}:{connection.id}" in self._enabled_overrides()
        return self._has_connection_credentials(provider_id, connection, None)

    def _enabled_overrides(self) -> Mapping[str, bool]:
        if self._enabled_overrides_loader is None:
            return {}
        return self._enabled_overrides_loader()

    def get_credentials(self, provider_id: str, connection_id: str | None = None) -> str:
        """Return the configured credential value for a provider, connection, or account.

        With an account part in *connection_id*, exactly that account's
        credential is returned. Without one, the first usable account in
        deterministic order (``default`` first, then sorted) is used.
        """

        provider_config = self._provider_registry.get(provider_id)
        if connection_id is not None:
            connection, account_id = self._get_connection(provider_id, connection_id)
            return self._get_connection_credentials(provider_id, connection, account_id)

        for connection in provider_config.connections:
            if self._has_connection_credentials(provider_id, connection, None):
                return self._get_connection_credentials(provider_id, connection, None)

        credential_names = ", ".join(
            connection.auth.credential_key for connection in provider_config.connections
        )
        raise ConfigError(
            f"Provider credentials not found for provider '{provider_id}': "
            f"credentials '{credential_names}' are not set"
        )

    def list_accounts(self, provider_id: str, local_connection_id: str) -> list[ProviderAccount]:
        """Return the connection's accounts, default first then sorted."""

        connection = self._get_local_connection(provider_id, local_connection_id)
        return self._connection_accounts(provider_id, connection)

    def resolve_account_id(
        self,
        provider_id: str,
        local_connection_id: str,
        account_id: str | None = None,
    ) -> str:
        """Resolve an explicit or implicit account id to a usable account.

        An explicit *account_id* must name an account with a credential;
        ``None`` resolves to the first usable account in deterministic
        order. Raises ``ConfigError`` when no usable account matches.
        """

        accounts = self.list_accounts(provider_id, local_connection_id)
        if account_id is not None:
            validate_account_id(account_id)
            if any(account.id == account_id and account.usable for account in accounts):
                return account_id
            raise ConfigError(
                f"No credential for account '{account_id}' on provider "
                f"'{provider_id}' connection '{local_connection_id}'"
            )

        for account in accounts:
            if account.usable:
                return account.id
        raise ConfigError(
            f"No usable account for provider '{provider_id}' connection '{local_connection_id}'"
        )

    def _get_connection_credentials(
        self,
        provider_id: str,
        connection: ConnectionConfig,
        account_id: str | None,
    ) -> str:
        if account_id is not None:
            return self._get_account_credentials(provider_id, connection, account_id)

        first_usable = self._first_usable_account_id(provider_id, connection)
        if first_usable is not None:
            return self._get_account_credentials(provider_id, connection, first_usable)

        if self._uses_token_store(connection):
            raise ConfigError(
                f"Provider credentials not found for provider '{provider_id}': "
                f"OAuth token for connection '{connection.id}' is not set"
            )
        raise ConfigError(
            f"Provider credentials not found for provider '{provider_id}': "
            f"credential '{connection.auth.credential_key}' is not set"
        )

    def _get_account_credentials(
        self,
        provider_id: str,
        connection: ConnectionConfig,
        account_id: str,
    ) -> str:
        if connection.type == "none":
            if account_id == DEFAULT_ACCOUNT_ID:
                return ""
            raise ConfigError("Keyless connections use the default account")
        if connection.type == "external":
            if account_id == DEFAULT_ACCOUNT_ID and self._connection_added(provider_id, connection):
                return ""
            raise ConfigError(
                "External connections use the program's own login and default account"
            )
        if self._uses_token_store(connection):
            token = None
            if self._token_store is not None:
                token = self._token_store.load(Account(provider_id, connection.id, account_id))
            if token is not None:
                return token.access_token
            raise ConfigError(
                f"Provider credentials not found for provider '{provider_id}': OAuth token "
                f"for connection '{connection.id}' account '{account_id}' is not set"
            )

        derived_key = derive_credential_key(connection.auth.credential_key, account_id)
        _, credential_value = self._environment_account_values(connection).get(account_id, ("", ""))
        if credential_value:
            return credential_value

        raise ConfigError(
            f"Provider credentials not found for provider '{provider_id}': credential "
            f"'{derived_key}' for account '{account_id}' is not set"
        )

    def _get_connection(
        self,
        provider_id: str,
        connection_id: str,
    ) -> tuple[ConnectionConfig, str | None]:
        local_id, account_id = split_connection_id(provider_id, connection_id)
        provider_config = self._provider_registry.get(provider_id)
        try:
            return provider_config.get_connection(local_id), account_id
        except KeyError as error:
            raise ConfigError(
                f"Unknown connection id '{connection_id}' for provider '{provider_id}'"
            ) from error

    def _get_local_connection(
        self,
        provider_id: str,
        local_connection_id: str,
    ) -> ConnectionConfig:
        provider_config = self._provider_registry.get(provider_id)
        try:
            return provider_config.get_connection(local_connection_id)
        except KeyError as error:
            raise ConfigError(
                f"Unknown connection id '{local_connection_id}' for provider '{provider_id}'"
            ) from error

    def _has_connection_credentials(
        self,
        provider_id: str,
        connection: ConnectionConfig,
        account_id: str | None,
    ) -> bool:
        accounts = self._connection_accounts(provider_id, connection)
        if account_id is None:
            return any(account.usable for account in accounts)
        return any(account.id == account_id and account.usable for account in accounts)

    def _first_usable_account_id(
        self,
        provider_id: str,
        connection: ConnectionConfig,
    ) -> str | None:
        for account in self._connection_accounts(provider_id, connection):
            if account.usable:
                return account.id
        return None

    def _connection_accounts(
        self,
        provider_id: str,
        connection: ConnectionConfig,
    ) -> list[ProviderAccount]:
        if connection.type == "none":
            # A keyless connection has exactly one implicit, always-usable
            # account — there is no credential to discover or scan for.
            return [ProviderAccount(id=DEFAULT_ACCOUNT_ID, usable=True, source="none")]
        if connection.type == "external":
            return [
                ProviderAccount(
                    id=DEFAULT_ACCOUNT_ID,
                    usable=self._connection_added(provider_id, connection),
                    source="external",
                )
            ]
        if self._uses_token_store(connection):
            return self._token_store_accounts(provider_id, connection)
        return self._environment_accounts(connection)

    def _token_store_accounts(
        self,
        provider_id: str,
        connection: ConnectionConfig,
    ) -> list[ProviderAccount]:
        if self._token_store is None:
            return []
        return [
            ProviderAccount(
                id=account_id,
                usable=self._token_store.has_valid_token(
                    Account(provider_id, connection.id, account_id)
                ),
                source="oauth",
            )
            for account_id in self._token_store.list_account_ids(provider_id, connection.id)
        ]

    def _environment_accounts(self, connection: ConnectionConfig) -> list[ProviderAccount]:
        base_key = connection.auth.credential_key
        accounts = [
            ProviderAccount(
                id=account_id,
                usable=bool(value),
                source=source,
                credential_key=derive_credential_key(base_key, account_id),
            )
            for account_id, (source, value) in self._environment_account_values(connection).items()
        ]
        return sorted(
            accounts,
            key=lambda account: (account.id != DEFAULT_ACCOUNT_ID, account.id),
        )

    def _environment_account_values(
        self, connection: ConnectionConfig
    ) -> dict[str, tuple[str, str]]:
        """Select each Account's source and value once for projection and lookup."""

        base_key = credential_name_key(connection.auth.credential_key)
        accounts: dict[str, tuple[str, str]] = {}
        sources: list[tuple[str, Mapping[str, str]]] = [
            ("process_env", self._process_env),
            ("data_dir", self._fallback_credentials),
        ]
        for source, mapping in sources:
            # Canonical uppercase suffixes sort before their case aliases.
            # The same source's winner must not depend on insertion order.
            for env_key in sorted(
                key for key in mapping if credential_name_key(key).startswith(base_key)
            ):
                account_id = account_id_from_credential_key(base_key, env_key)
                if account_id is None or account_id in accounts:
                    continue
                accounts[account_id] = (source, mapping[env_key])
        return accounts

    def _uses_token_store(self, connection: ConnectionConfig) -> bool:
        return connection.type == "oauth" and (
            connection.oauth is not None or not connection.auth.credential_key
        )
