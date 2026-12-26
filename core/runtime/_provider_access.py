"""Provider access through the Runtime's live, readiness-checked registries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatError
from core.chat.status_report import StatusWireProfile
from core.debug import ProviderDebugRecorder
from core.models.models import Model
from core.providers._wire_profile_files import WireProfileFile
from core.providers.accounts import ConnectionRef, split_connection_id
from core.providers.adapter import ProviderAdapter
from core.providers.providers import ConnectionConfig
from core.providers.reasoning import ReasoningIntent
from core.providers.runtime import ProviderRuntime
from core.providers.token_getter import TokenGetter
from core.providers.wire_observations import ObservedFacts
from core.providers.wire_profile import ProfileStatus, Verification, WireProfile
from core.runtime._service_graph import RuntimeServiceGraph
from core.runtime.interfaces import LoggerProtocol
from core.utils.errors import ConfigError

if TYPE_CHECKING:
    from core.providers.http import ProviderHTTPTransportScope
    from core.sessions import SessionAddress


class RuntimeProviders(RuntimeServiceGraph):
    """Bind the current service graph to ProviderRuntime and resolve Agent diagnostics."""

    logger: LoggerProtocol | None

    def _provider_operations(self) -> ProviderRuntime:
        self._ensure_started()
        if self._provider_runtime is None:
            raise RuntimeError("Provider runtime not available")
        self._provider_runtime.rebind(
            providers=self.providers,
            models=self.models,
            credentials=self.provider_credentials,
            token_store=self.token_store,
            storage=self.storage,
            logger=self.logger,
        )
        return self._provider_runtime

    async def close_session_transports(self, sessions: Iterable[SessionAddress]) -> None:
        """Close the Provider transports kept open for these Session addresses.

        A Codex WebSocket outlives its Run for the Session's next one; an
        archived Session no longer needs it.
        """
        if self._provider_runtime is not None:
            await self._provider_runtime.close_session_transports(sessions)

    async def close_connection_transports(
        self, provider_id: str, connection_id: str | None = None
    ) -> None:
        """Close the Provider transports kept open on a Connection whose credentials changed.

        ``connection_id`` is the local id (``subscription``); without it every
        Connection of the Provider closes.
        """
        if self._provider_runtime is not None:
            await self._provider_runtime.close_connection_transports(provider_id, connection_id)

    def get_adapter(self, connection: ConnectionRef) -> ProviderAdapter:
        """Return a fully wired Adapter for one exact Provider Connection."""
        return self._provider_operations().get_adapter(connection)

    def prepare_provider_http(
        self, connection: ConnectionRef
    ) -> tuple[TokenGetter, ProviderHTTPTransportScope]:
        """Bind fresh credentials and reusable connections to one effective Account."""
        return self._provider_operations().prepare_provider_http(connection)

    def get_connection_token_getter(self, connection: ConnectionRef) -> TokenGetter:
        """Return the refresh-capable token getter for one Provider Connection."""
        return self._provider_operations().get_connection_token_getter(connection)

    def provider_debug_recorder(
        self, *, body_limit: int | None = None
    ) -> ProviderDebugRecorder | None:
        """Return a new Provider trace recorder while debug mode is on, else None."""
        return self._provider_operations().debug_recorder(body_limit=body_limit)

    def get_connection_token_extra(self, connection: ConnectionRef) -> Mapping[str, str]:
        """Return persisted OAuth metadata for one Provider Connection."""
        return self._provider_operations().get_connection_token_extra(connection)

    def wire_profile(self, provider_id: str, connection_id: str, model_id: str) -> WireProfile:
        """Return the wire profile requests use for one Model on one local Connection id."""
        return self._provider_operations().wire_profile(provider_id, connection_id, model_id)

    def wire_status(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> tuple[ProfileStatus, Verification | None]:
        """Return the wire profile ``(status, verification)`` without resolving the profile."""
        return self._provider_operations().wire_status(provider_id, connection_id, model_id)

    def forget_wire_facts(
        self, provider_id: str, connection_id: str | None = None, model_id: str | None = None
    ) -> int:
        """Drop what live traffic taught about a Provider, a Connection, or one Model."""
        return self._provider_operations().forget_wire_facts(provider_id, connection_id, model_id)

    def wire_profile_files(self) -> Mapping[str, WireProfileFile]:
        """Return the wire profile data by Provider id, Custom Provider blocks included."""
        return self._provider_operations().wire_profile_files

    def learned_wire_facts(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> ObservedFacts:
        """Return what live traffic showed for one Model on one local Connection id."""
        return self._provider_operations().learned_wire_facts(provider_id, connection_id, model_id)

    def describe_agent_wire_profile(self, agent: Any) -> StatusWireProfile | None:
        """Describe the wire profile of the Connection the Agent's Model resolves to.

        Returns ``None`` when the Model cannot resolve to a Connection.
        """
        target = self._agent_wire_target(agent)
        if target is None:
            return None
        provider_id, connection_id, local_connection_id, model_id = target
        profile = self.wire_profile(provider_id, local_connection_id, model_id)
        return StatusWireProfile(
            connection_id=connection_id,
            status=profile.status,
            verified_at=profile.verification.date if profile.verification is not None else None,
            learned=self.learned_wire_facts(provider_id, local_connection_id, model_id),
        )

    def describe_agent_reasoning_render(self, agent: Any) -> ReasoningIntent | None:
        """Describe the reasoning a request with the Agent's thinking effort carries.

        Describes the wire profile of the Connection the Agent's Model resolves
        to, learned facts included; ``None`` when the Model cannot resolve to a
        Connection.
        """
        target = self._agent_wire_target(agent)
        if target is None:
            return None
        provider_id, _connection_id, local_connection_id, model_id = target
        return self._provider_operations().describe_reasoning_render(
            provider_id, local_connection_id, model_id, agent.thinking_effort
        )

    def _agent_wire_target(self, agent: Any) -> tuple[str, str, str, str] | None:
        """Return ``(provider, connection, local connection, model)`` of the Agent's Model.

        Resolves the Connection as chat does (a pinned ``::connection`` suffix,
        else the first usable Connection); ``None`` when the Model cannot
        resolve to one.
        """
        from core.chat.model_resolution import resolve_agent_model_target

        try:
            provider_id, model_id, connection_id = resolve_agent_model_target(self, agent)
            local_connection_id, _account = split_connection_id(provider_id, connection_id)
        except ChatError, ConfigError, KeyError:
            return None
        return provider_id, connection_id, local_connection_id, model_id

    def model_database_refresh(self) -> AbstractAsyncContextManager[None]:
        """Coordinate manual and automatic Model DB refresh transactions."""
        return self._provider_operations().model_database_refresh()

    async def refresh_model_database(
        self, *, provider_id: str | None = None, target: str = "runtime"
    ) -> dict[str, Any]:
        """Refresh and publish Provider catalogs through the Provider owner."""
        return await self._provider_operations().refresh_model_database(
            provider_id=provider_id, target=target
        )

    def provider_discovery_credential(
        self, provider_id: str, connection_id: str, connection: ConnectionConfig
    ) -> AbstractAsyncContextManager[tuple[ConnectionConfig, str | TokenGetter]]:
        """Resolve a catalog credential and its current token-derived endpoint."""
        return self._provider_operations().discovery_credential(
            provider_id, connection_id, connection
        )

    def external_connection_status(self, provider_id: str, connection_id: str) -> dict[str, Any]:
        """Read the cached native-program login status."""
        return self._provider_operations().external_connection_status(provider_id, connection_id)

    def add_external_status_changed_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Subscribe to cached native login changes."""
        return self._provider_operations().add_external_status_changed_callback(callback)

    async def claude_code_login_executable(self) -> str:
        """Resolve the Claude Code program used by the server's subscription Connection."""
        return await self._provider_operations().claude_code_login_executable()

    async def refresh_external_connection(
        self,
        provider_id: str,
        connection_id: str,
        *,
        status_only: bool = False,
        recheck_rejected: bool = False,
    ) -> dict[str, Any]:
        """Check the external login and refresh its available Models."""
        return await self._provider_operations().refresh_external_connection(
            provider_id, connection_id, status_only=status_only, recheck_rejected=recheck_rejected
        )

    def start_auto_catalog_refresh(self) -> asyncio.Task[None]:
        """Refresh local and account-specific Model availability for startup or listing."""
        return self._provider_operations().start_auto_catalog_refresh()

    def start_account_catalog_refresh(self, provider_id: str) -> asyncio.Task[None] | None:
        """Refresh a Provider's private account catalogs after login or enablement."""
        return self._provider_operations().start_account_catalog_refresh(provider_id)

    def start_external_catalog_refresh(self) -> asyncio.Task[None] | None:
        """Start native discovery separately from local HTTP listing sweeps."""
        return self._provider_operations().start_external_catalog_refresh()

    def start_installation_catalog_restore(self) -> asyncio.Task[None] | None:
        """Restore a lost installation catalog once, before local startup sweeps."""
        return self._provider_operations().start_installation_catalog_restore()

    async def shutdown_catalog_refreshes(self) -> None:
        """Cancel and drain the Provider owner's background catalog operations."""
        if self._provider_runtime is not None:
            await self._provider_runtime.shutdown_catalog_refreshes()

    async def maybe_refresh_local_catalogs(self, *, force: bool = False) -> None:
        """Refresh enabled local Provider catalogs without disrupting live registries."""
        if self._provider_runtime is None:
            return
        await self._provider_operations().maybe_refresh_local_catalogs(force=force)

    def add_model_catalog_changed_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Subscribe to automatic catalog changes and successful startup restores.

        Returns an unsubscribe function.
        """
        return self._provider_operations().add_catalog_changed_callback(callback)

    def connection_reachability(self, connection_id: str) -> bool | None:
        """Return the latest local catalog probe outcome for one Connection."""
        if self._provider_runtime is None:
            return None
        return self._provider_operations().connection_reachability(connection_id)

    def local_context_windows(self) -> Mapping[str, Any]:
        """Return live context windows for local Models.

        The user's Settings, overridden by the window LM Studio reports for a loaded instance.
        """
        return self._provider_operations().local_context_windows()

    def has_provider_credentials(self, provider_id: str) -> bool:
        """Return whether a Provider has usable configured credentials."""
        return self._provider_operations().has_provider_credentials(provider_id)

    def get_provider_credentials(self, provider_id: str) -> str:
        """Return the configured credential value for a Provider."""
        return self._provider_operations().get_provider_credentials(provider_id)

    def get_model(self, provider_id: str, model_id: str) -> Model:
        """Look up one Model through the live Provider-owned registry view."""
        return self._provider_operations().get_model(provider_id, model_id)
