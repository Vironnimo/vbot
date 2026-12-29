"""Model methods."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from difflib import get_close_matches
from pathlib import Path
from typing import Any

from core.models.models import Capabilities, Model, narrow_chat_input_tasks
from core.models.query import ModelQuery
from core.providers.account_catalogs import ModelAccountRoutes, account_model_routes
from core.providers.accounts import ConnectionRef
from core.providers.reasoning import REASONING_INTENT_EFFORT, THINKING_EFFORT_ORDER
from core.providers.reasoning_dialects import describe_profile_reasoning
from core.providers.wire_profile import ReasoningWire, WireProfile
from core.statistics import ModelRouteUse
from core.utils.errors import ConfigError, StorageError
from core.utils.workers import BoundedWorkerPool
from server.events import RESOURCE_KIND_MODEL_FAVORITES, RESOURCE_KIND_MODELS
from server.rpc._mutations import serialized_mutation, state_read_lock
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.payloads import (
    _model_detail_response,
    _model_response,
    _wire_profile_detail_response,
    _wire_status_response,
)
from server.rpc.provider_access import (
    _connection_reachability,
)
from server.rpc.statistics_methods import statistics_service
from server.rpc.validation import (
    _optional_bool,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
type _EffortMaps = dict[tuple[bool, str, tuple[str, ...]], tuple[ReasoningWire, dict[str, str]]]

_LOGGER = logging.getLogger("vbot.server.rpc.connection_methods")


MODEL_LIST_SORTS = ("name", "usage")

# How far back `model.list` with sort "usage" counts the user's own Chat requests.
MODEL_USAGE_DAYS = 30

# Match the Statistics index's patience for a competing read. The first
# caller can itself be rebuilding the index, beyond the CLI's RPC deadline.
MODEL_USAGE_WAIT_SECONDS = 1.0

_MODEL_REFRESH_TARGET_RUNTIME = "runtime"

_MODEL_REFRESH_TARGET_SYSTEM = "system"

_MODEL_REFRESH_TARGETS = frozenset({_MODEL_REFRESH_TARGET_RUNTIME, _MODEL_REFRESH_TARGET_SYSTEM})

LOCAL_CATALOG_REFRESH_WAIT_SECONDS = 3.0

_MODEL_READ_WORKERS = BoundedWorkerPool(name="model-access", max_workers=4)


async def _read_catalog[Result](state: Any, project: Callable[[], Result]) -> Result:
    """Keep Connection Settings stable and retry across a background catalog publication."""
    async with state_read_lock(state, "_settings_mutation_lock"):
        while True:
            revision = state.runtime.models.catalog_revision
            try:
                result = await _MODEL_READ_WORKERS.run(project)
            except RpcError:
                if state.runtime.models.catalog_revision != revision:
                    continue
                raise
            except Exception as exc:
                raise _map_expected_error(exc) from exc
            if state.runtime.models.catalog_revision == revision:
                return result


async def _list_models(state: Any, params: JsonObject) -> JsonObject:
    """List the Models of usable Connections, by Provider and Model id.

    ``sort: "usage"`` instead puts the Models of the user's own recent Chat
    requests first and offers their preferred Connection. When Statistics
    cannot be read, use the bare route and name order with ``usage_unavailable``.
    """
    _reject_unsupported(params, rpc_request_fields("model.list"), "model.list")
    compact = _optional_bool(params, "compact", default=False)
    include_connection_matches = _optional_bool(params, "include_connection_matches", default=False)
    sort = params.get("sort", "name")
    if sort not in MODEL_LIST_SORTS:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"Unknown sort {sort!r}; use one of: {', '.join(MODEL_LIST_SORTS)}.",
        )

    try:
        model_query = ModelQuery.from_filters(
            {
                key: value
                for key, value in params.items()
                if key not in {"sort", "compact", "include_connection_matches"}
            }
        )
    except (KeyError, ValueError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

    # Give local auto-refresh catalogs (e.g. Ollama) a small window to update
    # before listing; on timeout the sweep finishes in the background and this
    # call serves the last known catalog. The runtime method is throttled and
    # never raises.
    await _await_auto_catalog_refresh(state.runtime)
    usage = await _listing_usage(state) if sort == "usage" else None

    models = await _read_catalog(
        state,
        lambda: _project_model_list(
            state.runtime,
            model_query,
            compact=compact,
            usage=usage,
            include_connection_matches=include_connection_matches,
        ),
    )
    if sort == "name":
        return {"models": models}
    if usage is None:
        return {"models": models, "sort": "name", "usage_unavailable": True}
    return {"models": models, "sort": "usage", "usage_days": MODEL_USAGE_DAYS}


async def _listing_usage(state: Any) -> _ModelUsage | None:
    async def read() -> _ModelUsage | None:
        try:
            since = datetime.now(UTC) - timedelta(days=MODEL_USAGE_DAYS)
            routes = await statistics_service(state).model_route_usage_async(since=since)
            return await _MODEL_READ_WORKERS.run(_ModelUsage, routes)
        except Exception as exc:
            _LOGGER.warning("Model usage is unavailable for model.list: %s", exc)
            return None

    task = asyncio.create_task(read(), name="model-list-usage")
    try:
        done, _ = await asyncio.wait({task}, timeout=MODEL_USAGE_WAIT_SECONDS)
        if done:
            return task.result()
        _LOGGER.warning("Model usage timed out for model.list")
        return None
    finally:
        # Cancel queued work on timeout or disconnection. An admitted worker
        # keeps its slot and reports late failures until it settles. Waiting
        # for cancellation here would put that work back on the critical path.
        task.cancel()


def _project_model_list(
    runtime: Any,
    model_query: ModelQuery,
    *,
    compact: bool,
    usage: _ModelUsage | None,
    include_connection_matches: bool,
) -> list[JsonObject]:
    # Context is known only after resolving a Connection and local policy.
    selected_models = runtime.models.query(replace(model_query, min_context_window=None))
    local_context_windows, usable_connections, account_routes = _model_access_snapshot(
        runtime, {provider_id for provider_id, _ in selected_models}
    )

    models: list[JsonObject] = []
    effort_maps: _EffortMaps = {}
    for provider_id, model in selected_models:
        allowed_connections = {}
        available_accounts = {}
        for connection in usable_connections[provider_id]:
            if not model.allows_connection(connection.id):
                continue
            ids = account_routes[provider_id, connection.id].allowed_accounts(model.model_id)
            if ids == []:
                continue
            allowed_connections[connection.id] = connection
            if ids is not None:
                available_accounts[connection.id] = ids
        if not allowed_connections:
            continue
        # Select before filtering. A minimum must never move a request from
        # the user's subscription to another Connection that happens to fit.
        connections = list(allowed_connections)
        bare = connections[0]
        preferred = usage.preferred(provider_id, model.model_id, connections) if usage else bare
        if preferred != bare:
            connections.remove(preferred)
            connections.insert(0, preferred)
        provider = _provider_config_or_none(runtime, provider_id)
        # A normal hit still describes the whole Model. Only when it fails
        # may the CLI request separate hits, each scoped to one explicit pin.
        candidates = connections if include_connection_matches else [preferred]
        for selected in candidates:
            alternative = selected != preferred
            offered = [selected] if alternative else connections
            response = _model_response(
                provider_id,
                model,
                provider_config=provider,
                local_context_windows=local_context_windows,
                connections=offered,
                compact=compact,
            )
            if not _attach_model_wires(
                response,
                model,
                runtime,
                provider_id,
                query=model_query,
                compact=compact,
                effort_maps=effort_maps,
            ):
                continue
            if alternative:
                response["matched_id"] = f"{response['id']}::{selected}"
                response["connection_label"] = allowed_connections[selected].label
                if selected in available_accounts:
                    response["available_accounts"] = {selected: available_accounts[selected]}
            elif available_accounts:
                response["available_accounts"] = available_accounts
            if response["wire_profiles"][selected].get("fast_mode"):
                response["fast_mode"] = True
            reachable = _model_reachability(
                runtime, provider_id, [allowed_connections[key] for key in offered]
            )
            if reachable is not None:
                response["reachable"] = reachable
            if usage is not None:
                usage.annotate(response, bare, preferred, compact=compact)
            models.append(response)
            if not alternative:
                break
    if usage is not None:
        models.sort(key=usage.order)
    return models


class _ModelUsage:
    """One read of recent route counts, shared by selection and ordering."""

    def __init__(self, routes: Sequence[ModelRouteUse]) -> None:
        self._calls: dict[str, int] = {}
        self._model_routes: dict[str, dict[str, int]] = {}
        self._provider_routes: dict[str, dict[str, int]] = {}
        for route in routes:
            self._calls[route.model] = self._calls.get(route.model, 0) + route.calls
            provider_id = route.model.split("/", 1)[0]
            by_provider = self._provider_routes.setdefault(provider_id, {})
            if not route.connection_id:
                continue
            # Usage ranks portable Connection bindings. Requests may record an exact Account.
            connection_id = route.connection_id.removeprefix(f"{provider_id}:").partition(":")[0]
            by_model = self._model_routes.setdefault(route.model, {})
            by_model[connection_id] = by_model.get(connection_id, 0) + route.calls
            by_provider[connection_id] = by_provider.get(connection_id, 0) + route.calls

    def preferred(self, provider: str, model: str, allowed: list[str]) -> str:
        """Prefer this Model's most used Connection, then its Provider's, else the bare route."""
        for counts in (
            self._model_routes.get(f"{provider}/{model}", {}),
            self._provider_routes.get(provider, {}),
        ):
            usable = [connection for connection in counts if connection in allowed]
            if usable:
                return max(usable, key=counts.__getitem__)
        return allowed[0]

    def order(self, model: JsonObject) -> tuple[bool, int]:
        # Preserve catalog name order for ties, including unused Models.
        return model["provider_id"] not in self._provider_routes, -self._calls.get(model["id"], 0)

    def annotate(self, model: JsonObject, bare: str, preferred: str, *, compact: bool) -> None:
        model_id = model["id"]
        calls = self._calls.get(model_id, 0)
        if calls or not compact:
            if calls:
                group = "used"
            elif model["provider_id"] in self._provider_routes:
                group = "provider_used"
            else:
                group = "other"
            usage: JsonObject = {"group": group, "calls": calls}
            if counts := self._model_routes.get(model_id):
                usage["routes"] = [
                    {"connection_id": connection, "calls": count}
                    for connection, count in sorted(counts.items(), key=lambda item: -item[1])
                ]
            model["usage"] = usage
        if preferred != bare:
            model["preferred_id"] = f"{model_id}::{preferred}"
        elif not compact:
            model["preferred_id"] = model_id


def _model_access_snapshot(
    runtime: Any, provider_ids: set[str]
) -> tuple[Any, dict[str, list[Any]], dict[tuple[str, str], ModelAccountRoutes]]:
    """Read credential/settings projections together, without loop-owned wire state."""
    windows = runtime.local_context_windows()
    credentials = runtime.provider_credentials
    if provider_ids:
        try:
            overrides = runtime.storage.load_providers_settings()["connections"]
        except StorageError:
            # Retain the live resolver's per-Connection retries when the
            # Settings snapshot itself could not be read.
            pass
        else:
            credentials = credentials.snapshot_connection_settings(overrides)
    usable: dict[str, list[Any]] = {}
    for provider_id in provider_ids:
        provider = _provider_config_or_none(runtime, provider_id)
        usable[provider_id] = [
            connection
            for connection in getattr(provider, "connections", ())
            if credentials.is_usable(provider_id, f"{provider_id}:{connection.id}")
        ]
    account_routes = {
        (provider_id, connection.id): account_model_routes(
            credentials, provider_id, f"{provider_id}:{connection.id}"
        )
        for provider_id, connections in usable.items()
        for connection in connections
    }
    return windows, usable, account_routes


async def _get_model(state: Any, params: JsonObject) -> JsonObject:
    """Return the complete public data for one exact Provider Model."""

    _reject_unsupported(params, rpc_request_fields("model.get"), "model.get")
    model_reference = _required_string(params, "model")
    bare_reference, pin_separator, connection_suffix = model_reference.rpartition("::")
    if not pin_separator:
        bare_reference, connection_suffix = model_reference, ""
    provider_id, separator, model_id = bare_reference.partition("/")
    if separator != "/" or not provider_id or not model_id:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.model must be '<provider>/<model-id>'",
        )

    await _await_auto_catalog_refresh(state.runtime)
    return await _read_catalog(
        state,
        lambda: _project_model_detail(state.runtime, provider_id, model_id, connection_suffix),
    )


def _project_model_detail(
    runtime: Any, provider_id: str, model_id: str, connection_suffix: str
) -> JsonObject:
    pinned_connection, _, pinned_account = connection_suffix.partition(":")
    bare_reference = f"{provider_id}/{model_id}"
    try:
        model = runtime.models.get(provider_id, model_id)
    except KeyError as exc:
        candidates = [
            f"{candidate_provider}/{candidate_model.model_id}"
            for candidate_provider, candidate_model in runtime.models.query(ModelQuery())
        ]
        suggestions = get_close_matches(bare_reference, candidates, n=3, cutoff=0.35)
        suffix = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"unknown Model {bare_reference!r}{suffix}",
        ) from exc

    local_context_windows, usable_connections, account_routes = _model_access_snapshot(
        runtime, {provider_id}
    )
    allowed_connections = []
    for connection in usable_connections[provider_id]:
        if pinned_connection and connection.id != pinned_connection:
            continue
        if not model.allows_connection(connection.id):
            continue
        routes = account_routes[provider_id, connection.id]
        if routes(model_id) is None:
            continue
        if pinned_account:
            ids = routes.allowed_accounts(model_id)
            if ids is not None and pinned_account not in ids:
                continue
            if ids is None and not runtime.provider_credentials.is_usable(
                provider_id,
                f"{provider_id}:{connection_suffix}",
            ):
                continue
        allowed_connections.append(connection)
    connections = [connection.id for connection in allowed_connections]
    response = _model_detail_response(
        provider_id,
        model,
        provider_config=_provider_config_or_none(runtime, provider_id),
        local_context_windows=local_context_windows,
        connections=connections,
    )
    response["usable_connections"] = connections
    _attach_model_wires(response, model, runtime, provider_id, detailed=True)
    reachable = _model_reachability(runtime, provider_id, allowed_connections)
    if reachable is not None:
        response["reachable"] = reachable
    return {"model": response}


def _wire_input_capabilities(profile: WireProfile, catalog: Capabilities) -> Capabilities:
    if "chat" not in catalog.task_types:
        return catalog
    inputs = profile.effective_input_modalities(catalog.input_modalities)
    if inputs == catalog.input_modalities:
        return catalog
    return replace(
        catalog,
        input_modalities=inputs,
        vision="image" in inputs,
        task_types=narrow_chat_input_tasks(
            catalog.task_types, catalog.input_modalities, inputs, catalog.output_modalities
        ),
    )


def _effort_map(profile: WireProfile, cache: _EffortMaps | None) -> dict[str, str]:
    """Canonical levels this route sends differently from the saved preference."""
    wire = profile.reasoning
    if wire.supported is False or wire.dialect == "none":
        return {}
    # A ladder only selects a candidate. Reuse requires the entire reasoning
    # policy to match. Leave arbitrary dialect-specific JSON options uncached.
    key = (profile.known_model, wire.dialect, wire.ladder)
    if cache is not None and not wire.options:
        cached = cache.get(key)
        if cached is not None and cached[0] == wire:
            return cached[1].copy()
    levels: dict[str, str] = {}
    for effort in THINKING_EFFORT_ORDER:
        rendered = describe_profile_reasoning(profile, effort)
        level = rendered.effort_level
        if (
            rendered.kind == REASONING_INTENT_EFFORT
            and level is not None
            and level in THINKING_EFFORT_ORDER
            and level != effort
        ):
            levels[effort] = level
    if cache is not None and not wire.options:
        cache[key] = (wire, levels)
    return levels


def _attach_model_wires(
    response: JsonObject,
    model: Model,
    runtime: Any,
    provider_id: str,
    *,
    query: ModelQuery | None = None,
    detailed: bool = False,
    compact: bool = False,
    effort_maps: _EffortMaps | None = None,
) -> bool:
    """Project the bare or pinned route and drop a list hit if that route cannot serve it."""
    model_id = model.model_id
    capabilities = response["capabilities"]
    advertised = model.capabilities
    profiles: dict[str, JsonObject] = response["wire_profiles"]
    window = response.get("effective_context_window", model.context_window)
    for index, (connection_id, wire) in enumerate(profiles.items()):
        profile = runtime.wire_profile(provider_id, connection_id, model_id)
        selected = _wire_input_capabilities(profile, advertised)
        if (
            index == 0
            and query is not None
            and (selected is not advertised or query.min_context_window is not None)
            and not query.matches(replace(model, capabilities=selected, context_window=window))
        ):
            return False
        if detailed:
            facts = runtime.learned_wire_facts(provider_id, connection_id, model_id)
            wire.update(_wire_profile_detail_response(profile, facts))
        else:
            wire.update(
                _wire_status_response(profile.status, profile.verification, compact=compact)
            )
            if profile.request.fast_mode:
                wire["fast_mode"] = True
        effective: dict[str, Any] = {
            "input_modalities": list(selected.input_modalities),
            "task_types": list(selected.task_types),
            "vision": selected.vision,
        }
        # A pinned Connection can snap differently, including an explicit
        # empty map when only the bare route remaps levels.
        effort_map = _effort_map(profile, effort_maps)
        if index == 0:
            if effort_map:
                capabilities["effort_map"] = effort_map
        elif effort_map != capabilities.get("effort_map", {}):
            wire["effort_map"] = effort_map
        if not compact:
            effective["supported_parameters"] = list(
                profile.effective_parameters(advertised.supported_parameters)
            )
        if index == 0:
            capabilities.update(effective)
        else:
            wire.update(
                (key, value) for key, value in effective.items() if capabilities[key] != value
            )
    return True


async def _forget_wire_facts(state: Any, params: JsonObject) -> JsonObject:
    """Drop learned wire facts for a Provider or one of its Models, optionally on one Connection."""

    _reject_unsupported(
        params, rpc_request_fields("model.forget_wire_facts"), "model.forget_wire_facts"
    )
    reference = _required_string(params, "model")
    bare_reference = reference.rpartition("::")[0] if "::" in reference else reference
    provider_id, _separator, model_id = bare_reference.partition("/")
    connection_id = params.get("connection")
    if connection_id is not None and (not isinstance(connection_id, str) or not connection_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.connection must be a non-empty string")
    runtime = state.runtime
    provider = _provider_config_or_none(runtime, provider_id)
    if provider is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"unknown Provider {provider_id!r}")
    if connection_id is not None:
        connection_id = connection_id.removeprefix(f"{provider_id}:")
        known = [connection.id for connection in getattr(provider, "connections", ())]
        if connection_id not in known:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"unknown Connection {connection_id!r} of {provider_id!r}; "
                f"choices: {', '.join(known)}",
            )
    forgotten = runtime.forget_wire_facts(provider_id, connection_id, model_id or None)
    return {
        "provider_id": provider_id,
        "model_id": model_id or None,
        "connection_id": connection_id,
        "forgotten": forgotten,
    }


async def _routing_provider_options(state: Any, params: JsonObject) -> JsonObject:
    """Return provider slugs selectable for OpenRouter globally or per Model."""

    _reject_unsupported(
        params, rpc_request_fields("provider.routing_options"), "provider routing options"
    )
    provider_id = _required_string(params, "provider_id")
    if provider_id != "openrouter":
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"provider '{provider_id}' does not expose routing options",
        )
    model_id = params.get("model_id")
    if model_id is not None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.model_id must be a non-empty string")
        model_id = model_id.strip()

    adapter: Any = None
    try:
        runtime = state.runtime
        _windows, usable, _account_routes = await _MODEL_READ_WORKERS.run(
            _model_access_snapshot, runtime, {provider_id}
        )
        if not usable[provider_id]:
            raise ConfigError("OpenRouter has no usable Connection")
        connection_id = f"{provider_id}:{usable[provider_id][0].id}"

        def prepare() -> None:
            nonlocal adapter
            adapter = runtime.get_adapter(ConnectionRef(provider_id, connection_id))

        await _MODEL_READ_WORKERS.run(prepare)
        loader = getattr(adapter, "routing_provider_options", None)
        if not callable(loader):
            raise ConfigError("OpenRouter Adapter does not expose routing options")
        providers = await loader(model_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    finally:
        if adapter is not None:
            await adapter.aclose()
    return {"providers": providers}


def _model_reachability(
    runtime: Any, provider_id: str, allowed_connections: list[Any]
) -> bool | None:
    """Return ``False`` when a model is only served by unreachable local endpoints.

    Only local auto-refresh connections carry a probe outcome. A model whose
    every usable connection is such a connection with a failed last probe is
    marked ``reachable: false`` so pickers can badge it ("service not running")
    while keeping it selectable. Any non-probed (remote) connection or an
    unknown probe state means no statement — the key is omitted.
    """

    saw_probe_failure = False
    for connection in allowed_connections:
        if not getattr(connection, "auto_refresh", False):
            return None
        probe = _connection_reachability(runtime, f"{provider_id}:{connection.id}")
        if probe is not False:
            return None
        saw_probe_failure = True
    return False if saw_probe_failure else None


def _provider_config_or_none(runtime: Any, provider_id: str) -> Any:
    try:
        return runtime.providers.get(provider_id)
    except KeyError, AttributeError:
        return None


async def _await_auto_catalog_refresh(runtime: Any) -> None:
    refresh_task = runtime.start_auto_catalog_refresh()
    # ``asyncio.wait`` (unlike ``wait_for``) does not cancel on timeout — the
    # sweep keeps running in the background and later calls see its result.
    if refresh_task.done():
        done = {refresh_task}
    else:
        done, _pending = await asyncio.wait(
            {refresh_task}, timeout=LOCAL_CATALOG_REFRESH_WAIT_SECONDS
        )
    for task in done:
        # The runtime method is designed never to raise; consume a defensive
        # surprise so it degrades to a logged stale-catalog listing.
        exception = task.exception()
        if exception is not None:
            _LOGGER.warning("Model catalog auto-refresh failed: %s", exception)


async def _refresh_model_db(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("model.refresh_db"), "model refresh")
    try:
        runtime = state.runtime
        target = params.get("target", _MODEL_REFRESH_TARGET_RUNTIME)
        if not isinstance(target, str) or target not in _MODEL_REFRESH_TARGETS:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "model refresh target must be 'runtime' or 'system'"
            )
        if target == _MODEL_REFRESH_TARGET_RUNTIME:
            if "expected_resources_dir" in params:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "expected_resources_dir is only valid for a system Model DB refresh",
                )
        else:
            expected_resources_dir = _required_string(params, "expected_resources_dir")
            if not await _MODEL_READ_WORKERS.run(
                lambda: (
                    Path(expected_resources_dir).resolve()
                    == runtime.storage.resources_dir.resolve()
                )
            ):
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "the serving checkout does not match the requested system Model DB",
                )
        provider_id = _required_string(params, "provider_id") if "provider_id" in params else None
        result: JsonObject = await runtime.refresh_model_database(
            provider_id=provider_id, target=target
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # Manual refresh always signals success, even when the effective catalog is unchanged.
    publish_resource_changed(state, RESOURCE_KIND_MODELS)
    return result


async def _model_favorites(state: Any, params: JsonObject) -> JsonObject:
    """Return the Model ids the user marked as favorites, for every Model picker."""
    _reject_unsupported(params, rpc_request_fields("model.favorites"), "model.favorites")
    try:
        favorites = await _MODEL_READ_WORKERS.run(state.runtime.storage.load_model_favorites)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"models": favorites}


async def _set_model_favorite(state: Any, params: JsonObject) -> JsonObject:
    """Add or remove one favorite by Model id, whose every Connection then counts.

    One item at a time, because two windows that each saved their whole list
    would lose each other's change. The id need not be in today's catalog: a
    favorite of a Model that left it waits for the Model to return.
    """
    _reject_unsupported(params, rpc_request_fields("model.set_favorite"), "model.set_favorite")
    model = _required_string(params, "model").strip()
    favorite = params.get("favorite")
    if not isinstance(favorite, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.favorite must be a boolean")
    try:
        favorites, changed = await _MODEL_READ_WORKERS.run(
            state.runtime.storage.set_model_favorite, model, favorite
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if changed:
        publish_resource_changed(state, RESOURCE_KIND_MODEL_FAVORITES)
    return {"models": favorites}


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered model RPC handlers."""
    return {
        "model.favorites": _model_favorites,
        "model.forget_wire_facts": _forget_wire_facts,
        "model.get": _get_model,
        "model.list": _list_models,
        "model.refresh_db": _refresh_model_db,
        "model.set_favorite": serialized_mutation(
            _set_model_favorite, lock_attribute="_settings_mutation_lock"
        ),
        "provider.routing_options": _routing_provider_options,
    }
