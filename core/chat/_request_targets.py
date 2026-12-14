"""Model-route acquisition, media limits and Context policy for Chat requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.attachments.images import ImageResolution
from core.chat._run_state import _ModelTarget
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError, ModelAccessError
from core.chat.events import _close_adapter
from core.chat.messages import ChatMessage, JsonObject
from core.chat.model_resolution import (
    _ensure_provider_exists,
    _model_family_for_target,
    _model_input_modalities_for_target,
    _resolve_agent_connection,
    _resolve_fallback_chain,
    _split_agent_model,
    parse_model_with_connection,
    resolve_agent_context_window,
    resolve_model_target,
    resolve_route_context_window,
)
from core.chat.recovery import RouteHealth
from core.chat.streaming import stream_stall_timeout
from core.chat.usage import latest_session_context_usage
from core.providers.account_catalogs import WORKSPACE_CATALOG_PROVIDERS, account_model_routes
from core.providers.accounts import DEFAULT_ACCOUNT_ID, ConnectionRef, split_connection_id
from core.providers.adapter import ProviderAdapter
from core.providers.providers import context_capacity
from core.runs import Run
from core.utils.errors import ConfigError, ProviderError, VBotError
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies

_LOGGER = get_logger("chat")


def _resolved_model_reference(
    dependencies: ChatLoopDependencies,
    provider_id: str,
    connection_id: str,
    model_id: str,
) -> str:
    """Return the exact Provider/Model/Connection/Account scope for one request."""

    local_connection_id, explicit_account_id = split_connection_id(provider_id, connection_id)
    resolved_account_id = dependencies.provider_credentials.resolve_account_id(
        provider_id,
        local_connection_id,
        explicit_account_id,
    )
    connection_suffix = local_connection_id
    if resolved_account_id != DEFAULT_ACCOUNT_ID:
        connection_suffix = f"{connection_suffix}:{resolved_account_id}"
    bare_reference = f"{provider_id}/{model_id}"
    return f"{bare_reference}::{connection_suffix}"


def _resolve_image_size_limit(adapter: Any, model_id: str) -> int | None:
    value = adapter.image_size_limit(model_id)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _resolve_image_resolution(adapter: Any, model_id: str) -> ImageResolution | None:
    lookup = getattr(adapter, "image_resolution", None)
    value = lookup(model_id) if callable(lookup) else None
    return value if isinstance(value, ImageResolution) else None


def _resolve_request_image_limit(adapter: Any, model_id: str) -> int | None:
    value = adapter.request_image_limit(model_id)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


@dataclass(frozen=True)
class _ChainRoute:
    """One route of a Run's Model fallback chain, the primary route first."""

    binding: str
    provider_id: str
    connection_id: str
    model_id: str
    # Exact Provider/Model/Connection/account scope (``_ModelTarget.model_reference``).
    reference: str

    @property
    def connection_scope(self) -> str:
        """The Provider, Connection and account the route's credentials belong to."""
        return f"{self.provider_id}::{self.reference.partition('::')[2]}"

    @property
    def resolved_connection(self) -> ConnectionRef:
        """Pin the selected Account, including the default omitted from its reference."""
        suffix = self.reference.partition("::")[2]
        if ":" not in suffix:
            suffix = f"{suffix}:{DEFAULT_ACCOUNT_ID}"
        return ConnectionRef(self.provider_id, f"{self.provider_id}:{suffix}")


def _resolve_chain_routes(dependencies: ChatLoopDependencies, agent: Any) -> list[_ChainRoute]:
    """Resolve and deduplicate the Agent's exact fallback routes. Blocking."""
    routes = []
    seen: set[str] = set()
    for binding, provider_id, connection_id in _resolve_fallback_chain(dependencies, agent):
        _, model_id = _split_agent_model(binding)
        try:
            reference = _resolved_model_reference(
                dependencies, provider_id, connection_id, model_id
            )
        except (ConfigError, VBotError, KeyError) as error:
            _LOGGER.warning(
                "Skipping unresolvable fallback model %r for agent %s (%s)",
                binding,
                getattr(agent, "id", "?"),
                error,
            )
            continue
        if reference in seen:
            continue
        seen.add(reference)
        routes.append(
            _ChainRoute(
                binding=binding,
                provider_id=provider_id,
                connection_id=connection_id,
                model_id=model_id,
                reference=reference,
            )
        )
    return routes


class RequestTargets:
    """Resolve a request route and own Adapter acquisition until handed to its caller."""

    def __init__(self, dependencies: ChatLoopDependencies, *, max_image_bytes: int | None) -> None:
        self._dependencies = dependencies
        self._max_image_bytes = max_image_bytes
        # Both Runs and manual Compaction consult this Chat Loop's known limits.
        self.health = RouteHealth()

    async def for_agent(self, agent: Any) -> _ModelTarget:
        """Resolve the Agent's Connection and acquire its exact request target offloop."""

        def binding() -> tuple[str, str, str, str]:
            provider_id, connection_id = _resolve_agent_connection(self._dependencies, agent)
            _ensure_provider_exists(self._dependencies.providers, provider_id)
            _, model_id = _split_agent_model(agent.model)
            return provider_id, connection_id, model_id, agent.model

        return await self._acquire(binding)

    async def for_run_start(self, agent: Any) -> tuple[_ModelTarget, list[_ChainRoute]]:
        """Start with the configured Model or the first accessible explicit fallback."""
        if not getattr(agent, "fallback_models", None):
            return await self.for_agent(agent), []
        chain = await _CHAT_TRANSFORM_WORKERS.run(_resolve_chain_routes, self._dependencies, agent)
        try:
            primary = await self.for_agent(agent)
        except ModelAccessError:
            for index, route in enumerate(chain):
                target = await self.acquire_fallback(route, agent)
                if target is not None:
                    return target, chain[index + 1 :]
            raise
        return primary, [route for route in chain if route.reference != primary.model_reference]

    async def acquire_fallback(self, route: _ChainRoute, agent: Any) -> _ModelTarget | None:
        """Skip a configured fallback whose Adapter or Account is no longer available."""
        try:
            return await self.create(
                route.provider_id, route.connection_id, route.model_id, public_model=route.binding
            )
        except (ConfigError, VBotError, KeyError) as exc:
            _LOGGER.warning(
                "Skipping fallback candidate %s for agent %s (%s)", route.binding, agent.id, exc
            )
            return None

    async def create(
        self,
        provider_id: str,
        connection_id: str,
        model_id: str,
        *,
        public_model: str,
    ) -> _ModelTarget:
        """Acquire an already chosen route without losing an Adapter on cancellation."""

        def binding() -> tuple[str, str, str, str]:
            route = connection_id
            if provider_id in WORKSPACE_CATALOG_PROVIDERS:
                resolver = self._dependencies.provider_credentials
                allowed = account_model_routes(resolver, provider_id, connection_id)(model_id)
                if allowed is None or not resolver.is_usable(provider_id, allowed):
                    raise ModelAccessError(
                        f"Model {model_id!r} is unavailable on Connection {connection_id!r}"
                    )
                route = allowed
            return provider_id, route, model_id, public_model

        return await self._acquire(binding)

    async def _acquire(self, binding: Callable[[], tuple[str, str, str, str]]) -> _ModelTarget:
        adapter: Any | None = None

        def prepare() -> _ModelTarget:
            nonlocal adapter
            provider_id, connection_id, model_id, public_model = binding()
            adapter = self._dependencies.get_adapter(ConnectionRef(provider_id, connection_id))
            return self._create_model_target(
                provider_id, connection_id, model_id, public_model=public_model, adapter=adapter
            )

        try:
            return await _CHAT_TRANSFORM_WORKERS.run(prepare)
        except BaseException:
            # The worker settles before cancellation is raised. Retain the Adapter
            # separately so both cancelled results and failed route metadata close it.
            if adapter is not None:
                try:
                    await settle_before_cancelling(_close_adapter(adapter))
                except Exception:
                    _LOGGER.warning("Could not close aborted Chat Adapter setup", exc_info=True)
            raise

    def _create_model_target(
        self,
        provider_id: str,
        connection_id: str,
        model_id: str,
        *,
        public_model: str,
        adapter: Any,
    ) -> _ModelTarget:
        return _ModelTarget(
            provider_id=provider_id,
            connection_id=connection_id,
            model_id=model_id,
            model_reference=_resolved_model_reference(
                self._dependencies,
                provider_id,
                connection_id,
                model_id,
            ),
            public_model=public_model,
            adapter=adapter,
            replay_policy=adapter.reasoning_replay_policy(model_id),
            input_modalities=_model_input_modalities_for_target(
                self._dependencies,
                provider_id,
                model_id,
            ),
            wire_media_types=adapter.wire_media_support(model_id),
            chunk_timeout_seconds=stream_stall_timeout(adapter),
            max_image_bytes=self.image_size_limit(adapter, model_id),
            image_resolution=_resolve_image_resolution(adapter, model_id),
            max_request_images=_resolve_request_image_limit(adapter, model_id),
            model_family=_model_family_for_target(self._dependencies, provider_id, model_id),
        )

    def image_size_limit(self, adapter: Any, model_id: str) -> int | None:
        limit = _resolve_image_size_limit(adapter, model_id)
        configured = self._max_image_bytes
        return (
            min(configured, limit)
            if configured is not None and limit is not None
            else (configured if configured is not None else limit)
        )

    async def resolve_context_capacity_async(self, agent: Any, target: _ModelTarget) -> int | None:
        """Read the live Settings-derived Context capacity on the Chat workers."""
        return await _CHAT_TRANSFORM_WORKERS.run(self.resolve_context_capacity, agent, target)

    async def agent_context_capacity(self, agent: Any) -> int | None:
        """The Context capacity a Run of ``agent`` budgets against, without starting one.

        Acquires the route a Run resolves to and reads its capacity
        (:meth:`resolve_context_capacity`). A Model without a usable route
        keeps the window of its Model route (:func:`resolve_agent_context_window`).
        """
        try:
            target = await self.for_agent(agent)
        except VBotError:
            return await _CHAT_TRANSFORM_WORKERS.run(
                lambda: resolve_agent_context_window(
                    self._dependencies,
                    agent,
                    local_context_windows=self._dependencies.get_local_context_windows,
                )
            )
        try:
            if isinstance(target.adapter, ProviderAdapter):
                await target.adapter.refresh_admission_context(target.model_id)
            return await self.resolve_context_capacity_async(agent, target)
        finally:
            await _close_adapter(target.adapter)

    def resolve_context_capacity(self, agent: Any, target: _ModelTarget) -> int | None:
        """The input tokens one request to the target may hold.

        The context window, or the Provider's smaller input limit for the Model
        when it reports one (``ProviderAdapter.input_token_limit``). The
        Session's Context usage is measured against this capacity.
        """
        context_window = self.resolve_context_window(agent, target)
        if context_window is None:
            return None
        return context_capacity(context_window, target.adapter.input_token_limit(target.model_id))

    def resolve_context_window(self, agent: Any, target: _ModelTarget) -> int | None:
        """The Context window a request to the target fills.

        A window the Provider reported for the route wins
        (``ProviderAdapter.admission_context_window``: one a rejection stated, or
        the one a loaded local instance serves). Otherwise the route's effective
        window (:func:`resolve_route_context_window`): the Connection's catalog
        window through the read-side chain, with local-Model policy (the user's
        setting, else the local cap) for a flagged-local Model. ``None`` only
        when nothing is reported and the catalog has no entry for the Model.
        Reads Settings, so callers run it off the Event Loop.
        """
        del agent  # The target carries the resolved Model and Connection.
        reported = (
            target.adapter.admission_context_window(target.model_id)
            if isinstance(target.adapter, ProviderAdapter)
            else target.adapter.reported_context_window(target.model_id)
        )
        if reported is not None:
            return reported
        return resolve_route_context_window(
            self._dependencies,
            target.provider_id,
            target.connection_id,
            target.model_id,
            # Live read through the runtime's single source of truth (no reload
            # hook, StorageError-tolerant), so a settings change applies to the
            # next request without re-implementing the storage read here.
            local_context_windows=self._dependencies.get_local_context_windows,
        )

    @staticmethod
    def raise_if_measured_context_exhausted(
        session_messages: list[ChatMessage],
        run: Run,
        context_capacity: int | None,
        *,
        context_usage: JsonObject | None = None,
    ) -> None:
        """Fail fast when the measured request already fills the Model's Context capacity.

        The same measured anchor plus request delta drives the indicator and
        Compaction. The estimation margin belongs to the Adapter's output clamp
        and does not inflate the displayed Context or override a measured anchor.
        """

        if context_capacity is None:
            return
        projection = context_usage or latest_session_context_usage(session_messages)
        if projection is None or "provider_input_tokens" not in projection:
            return
        projected_tokens = int(projection["tokens"])
        if projected_tokens < context_capacity:
            return
        _LOGGER.error(
            "Run %s pre-send context guard tripped (agent=%s session=%s "
            "projected_input_tokens=%d context_capacity=%d)",
            run.id,
            run.agent_id,
            run.session_id,
            projected_tokens,
            context_capacity,
        )
        raise ProviderError(
            "Context usage fills the Model's Context capacity; compact the Context before "
            f"retrying (projected_input_tokens={projected_tokens}, "
            f"context_capacity={context_capacity})",
            retryable=False,
        )

    def resolve_summary_adapter(
        self,
        active: _ModelTarget,
        summary_model: str,
        *,
        excluded_accounts: frozenset[str],
    ) -> tuple[Any, _ChainRoute | None]:
        """Acquire the exact Summary route, or reuse the active Adapter without a new route.

        A configured summary Model that names the active Model, without another
        Connection, is the active target: it reuses the active adapter so the
        summary request keeps the Run's Provider prompt cache.
        """
        try:
            provider_id, summary_model_id, connection_suffix = parse_model_with_connection(
                summary_model
            )
            if (
                provider_id == active.provider_id
                and summary_model_id == active.model_id
                and (
                    not connection_suffix
                    or f"{provider_id}:{connection_suffix}" == active.connection_id
                )
            ):
                return active.adapter, None
            _, _, connection_id = resolve_model_target(self._dependencies, summary_model)
            reference = _resolved_model_reference(
                self._dependencies, provider_id, connection_id, summary_model_id
            )
            route = _ChainRoute(
                summary_model, provider_id, connection_id, summary_model_id, reference
            )
            if route.connection_scope in excluded_accounts:
                return active.adapter, None
            # A concurrent credential edit must not change the Account between
            # checking its quota and acquiring its Adapter.
            summary_adapter = self._dependencies.get_adapter(route.resolved_connection)
        except ChatError, ConfigError, VBotError, KeyError:
            _LOGGER.warning(
                "Invalid compaction summary model %r; using active run model instead.",
                summary_model,
                exc_info=True,
            )
            return active.adapter, None

        return summary_adapter, route
