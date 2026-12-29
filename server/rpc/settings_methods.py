"""Settings methods."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Any

from core.debug.store import DebugTraceStore
from core.extensions import SettingsFieldDeclaration, validate_extension_config
from core.fetch_config import WEB_FETCH_CREDENTIALS, WEB_FETCH_PRICING, WEB_FETCH_PROVIDERS
from core.model_tasks import SUPPORTED_TASK_TYPES, TASK_TEXT_EMBEDDING
from core.providers import connection_default_enabled
from core.recall.recall import FIRST_PARTY_RECALL_BACKENDS
from core.search_config import FIRST_PARTY_WEB_SEARCH_PROVIDERS, WEB_SEARCH_CREDENTIALS
from core.settings import (
    SettingsPatchOperation,
    SettingsPathError,
    SettingsValidationError,
    build_effective_settings,
    catalog_payload,
    parse_patch_operations,
    parse_settings_path,
    parse_settings_update,
    parse_settings_update_base,
    setting_details,
    settings_values_equal,
)
from core.settings.agent_defaults import effective_agent_defaults
from core.settings.normalizers import normalize_model_task_settings
from core.settings.settings import available_timezone_names
from core.tools.web_fetch import find_local_browser
from core.utils.errors import StorageError
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool
from server.events import (
    RESOURCE_KIND_AGENTS,
    RESOURCE_KIND_COMMANDS,
    RESOURCE_KIND_DATA_STORE,
    RESOURCE_KIND_EXTENSIONS,
    RESOURCE_KIND_MODEL_FAVORITES,
    RESOURCE_KIND_SETTINGS,
    RESOURCE_KIND_SETUP,
    RESOURCE_KIND_SKILLS,
)
from server.rpc._mutations import serialized_mutation, serialized_read
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.connection_methods import custom_provider_items
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.provider_access import _provider_settings_connection
from server.rpc.validation import (
    _ensure_model_connection_supported,
    _optional_bool,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

if TYPE_CHECKING:
    from core.runtime import SettingsChangeEffects

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.settings")
SETTINGS_RPC_WORKERS = BoundedWorkerPool(name="settings-rpc", max_workers=2)

_MISSING = object()

# The only variables settings.set_service_key may write: the keys the web Tools read.
_SERVICE_KEY_VARIABLES = frozenset(
    (*WEB_SEARCH_CREDENTIALS.values(), *WEB_FETCH_CREDENTIALS.values())
)


async def _get_settings_raw(state: Any, params: JsonObject) -> JsonObject:
    try:
        settings = await SETTINGS_RPC_WORKERS.run(state.runtime.storage.load_settings)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"settings": dict(settings)}


async def _get_public_settings(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("settings.values"), "settings.values")
    try:
        values = build_effective_settings(
            await SETTINGS_RPC_WORKERS.run(state.runtime.storage.load_settings)
        )
        _apply_runtime_values(state, values)
        return {"settings": values}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _settings_catalog(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("settings.catalog"), "settings.catalog")
    prefix = params.get("prefix")
    if prefix is not None and not isinstance(prefix, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.prefix must be a string")

    def project() -> JsonObject:
        raw_settings = state.runtime.storage.load_settings()
        effective = build_effective_settings(raw_settings)
        entries = catalog_payload(prefix)
        for index, entry in enumerate(entries):
            if "<" in entry["path"]:
                continue
            entries[index] = _runtime_setting_details(
                state, raw_settings, entry["path"], True, effective=effective
            )
        entries.extend(_dynamic_catalog_entries(state, raw_settings, prefix, effective))
        if prefix and not entries:
            raise SettingsPathError(f"no settings paths match {prefix!r}")
        return {"settings": entries}

    try:
        return await SETTINGS_RPC_WORKERS.run(project)
    except SettingsPathError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _get_setting_path(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("settings.get_path"), "settings.get_path")
    path = _required_string(params, "path")
    allow_missing = params.get("allow_missing", False)
    if not isinstance(allow_missing, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.allow_missing must be a boolean")
    try:
        return {
            "setting": await SETTINGS_RPC_WORKERS.run(
                _runtime_setting_details,
                state,
                await SETTINGS_RPC_WORKERS.run(state.runtime.storage.load_settings),
                path,
                allow_missing,
            )
        }
    except SettingsPathError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


@asynccontextmanager
async def _live_assistant_selection(state: Any, agent_id: str | None) -> AsyncIterator[None]:
    """Keep selection and persistence together against an Agent rename or deletion."""
    if not agent_id:
        yield
        return
    async with _agent_reference_lock(state):
        agent = await SETTINGS_RPC_WORKERS.run(state.runtime.agents.find, agent_id)
        if (
            agent is None
            or agent.builtin is not None
            or agent.placement is not None
            or agent.extension_owner is not None
        ):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "live_assistant.agent_id must name an existing user-owned Chat Agent",
            )
        yield


async def _patch_setting_paths(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("settings.patch"), "settings.patch")
    try:
        operations = parse_patch_operations(params.get("operations"))
    except SettingsPathError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

    storage = state.runtime.storage
    validated_defaults: dict[str, bool] = {}

    def validate_candidate(previous: JsonObject, candidate: JsonObject) -> None:
        validated_defaults.update(
            _validate_public_settings_candidate(state.runtime, previous, candidate, operations)
        )

    def project_changes() -> list[JsonObject]:
        effective = build_effective_settings(saved)
        # A patch can disable the Extension that supplied a validated Connection.
        # Prefer live defaults and retain the validated ones for withdrawn entries.
        if validated_defaults:
            validated_defaults.update(_connection_defaults(state.runtime))
        return [
            _runtime_setting_details(
                state,
                saved,
                operation.resolved.canonical_path,
                True,
                effective=effective,
                connection_defaults=validated_defaults,
            )
            for operation in operations
        ]

    try:
        edits_access = any(
            operation.resolved.path.values == ("defaults", "agent", "permission_rules")
            for operation in operations
        )
        agent_id = next(
            (
                op.value
                for op in operations
                if op.resolved.path.values == ("live_assistant", "agent_id")
            ),
            None,
        )
        async with _live_assistant_selection(state, agent_id):
            previous, saved, changed_paths = await SETTINGS_RPC_WORKERS.run(
                storage.patch_settings,
                operations,
                validate_candidate=validate_candidate,
                before_write=partial(_preserve_shared_access, state.runtime)
                if edits_access
                else None,
            )
        operational = [path for path in changed_paths if not path.startswith("appearance.")]
        if operational:
            _LOGGER.info("Settings paths updated (paths=%s)", ",".join(operational))
        await apply_saved_settings(
            state,
            previous,
            saved,
            refresh_sections={
                ".".join(operation.resolved.path.values[:2]) for operation in operations
            },
        )
        changes = await SETTINGS_RPC_WORKERS.run(project_changes)
    except SettingsPathError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return {
        "changed": list(changed_paths),
        "changes": changes,
        "restart_required": any(change.get("restart_required") is True for change in changes),
    }


async def _get_settings(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("settings.get"), "settings.get")
    include_timezones = _optional_bool(params, "include_timezones", default=True)
    try:
        return await _settings_response(state, include_timezones=include_timezones)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _settings_timezones(_state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, frozenset(), "settings.timezones")
    return {"timezones": list(await SETTINGS_RPC_WORKERS.run(available_timezone_names))}


def _preserve_shared_access(runtime: Any, previous: JsonObject, candidate: JsonObject) -> None:
    def access(document: JsonObject) -> Any:
        defaults = document.get("defaults") or {}
        return effective_agent_defaults(defaults.get("agent")).get("permission_rules")

    if access(previous) != access(candidate):
        runtime.agent_resolver.preserve_shared_access()


async def _update_settings(state: Any, params: JsonObject) -> JsonObject:
    include_timezones = _optional_bool(params, "include_timezones", default=True)
    sections = dict(params)
    sections.pop("include_timezones", None)
    raw_base = sections.pop("base", None)
    try:
        settings_update = parse_settings_update(sections)
        base = None if raw_base is None else parse_settings_update_base(raw_base, settings_update)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

    storage = state.runtime.storage
    previous_settings = await SETTINGS_RPC_WORKERS.run(storage.load_settings)

    if "recall" in settings_update:
        _validate_recall_backend_known(state.runtime, settings_update["recall"]["backend"])

    _validate_model_connections(state.runtime.models, settings_update)
    if "model_tasks" in settings_update:
        try:
            settings_update["model_tasks"] = await SETTINGS_RPC_WORKERS.run(
                state.runtime.model_tasks.prepare_update, settings_update["model_tasks"]
            )
        except Exception as exc:
            raise _map_expected_error(exc) from exc

    newly_enabled: set[str] = set()
    newly_disabled: set[str] = set()
    if "extensions" in settings_update:
        _validate_extension_configs(state.runtime, settings_update["extensions"])
        previous = await SETTINGS_RPC_WORKERS.run(storage.load_extensions_settings)
        old_disabled = set(previous.get("disabled", []))
        new_disabled = set(settings_update["extensions"].get("disabled", []))
        newly_enabled = old_disabled - new_disabled
        newly_disabled = new_disabled - old_disabled

    try:
        edits_access = "permission_rules" in settings_update.get("defaults", {}).get("agent", {})
        agent_id = settings_update.get("live_assistant", {}).get("agent_id")
        async with _live_assistant_selection(state, agent_id):
            await SETTINGS_RPC_WORKERS.run(
                storage.update_settings_sections,
                settings_update,
                base=base,
                before_write=partial(_preserve_shared_access, state.runtime)
                if edits_access
                else None,
            )
        saved_settings = await SETTINGS_RPC_WORKERS.run(storage.load_settings)
        changed_paths = await SETTINGS_RPC_WORKERS.run(
            _changed_section_paths, previous_settings, saved_settings, settings_update.keys()
        )
        if changed_paths:
            details = ""
            if newly_enabled:
                details += f" extensions_enabled={','.join(sorted(newly_enabled))}"
            if newly_disabled:
                details += f" extensions_disabled={','.join(sorted(newly_disabled))}"
            _LOGGER.info("Settings updated (paths=%s%s)", ",".join(changed_paths), details)
        requested = {
            f"{section}.{field}" for section, fields in settings_update.items() for field in fields
        }
        requested.update(section for section, fields in settings_update.items() if not fields)
        # Saving a whole Skills or Recall section explicitly refreshes its catalog.
        requested.update(settings_update.keys() & {"skills", "recall"})
        await apply_saved_settings(
            state, previous_settings, saved_settings, refresh_sections=requested
        )
        response = await _settings_response(state, include_timezones=include_timezones)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return response


def _changed_section_paths(
    previous: JsonObject, saved: JsonObject, sections: Collection[str]
) -> list[str]:
    # The public server, skills and subagents sections have flat storage
    # keys. Compare their public values, ignoring materialized defaults.
    before = build_effective_settings(previous)
    after = build_effective_settings(saved)
    return [
        path
        for section in sorted(sections)
        if section != "appearance"
        for path in _changed_setting_paths(section, before[section], after[section])
    ]


def _changed_setting_paths(path: str, previous: Any, current: Any) -> list[str]:
    """Dotted paths of the leaves that differ, for a log line: names, never values."""
    if settings_values_equal(previous, current):
        return []
    if isinstance(previous, Mapping) or isinstance(current, Mapping):
        before = previous if isinstance(previous, Mapping) else {}
        after = current if isinstance(current, Mapping) else {}
        return [
            changed
            for key in sorted(set(before) | set(after), key=str)
            for changed in _changed_setting_paths(
                f"{path}.{key}", before.get(key, _MISSING), after.get(key, _MISSING)
            )
        ] or [path]
    return [path]


async def apply_saved_settings(
    state: Any,
    previous: JsonObject,
    saved: JsonObject,
    *,
    refresh_sections: Collection[str] = (),
    publish_settings: bool = True,
) -> None:
    """Reconcile the saved configuration and invalidate every successful effect."""
    effects: SettingsChangeEffects = await state.runtime.apply_settings_change(
        previous, saved, refresh_sections=refresh_sections
    )
    if publish_settings:
        publish_resource_changed(state, RESOURCE_KIND_SETTINGS)
    _publish_settings_effects(state, effects)
    if effects.error is not None:
        raise effects.error


def _publish_settings_effects(state: Any, effects: SettingsChangeEffects) -> None:
    """Invalidate the catalogs the Runtime reports a Settings change affected.

    A reloaded, enabled or disabled Extension changes its Commands and page
    registrations (descriptors, epochs), like an explicit ``extensions.reload``.
    A rescanned Skill layer (Skill directories or Extension Skill folders)
    changes the Skill inventory. Changed shared Agent defaults change every
    Agent's effective configuration, its Permission Rules included.
    """
    if effects.commands_changed:
        publish_resource_changed(state, RESOURCE_KIND_COMMANDS)
        publish_resource_changed(state, RESOURCE_KIND_EXTENSIONS)
    if effects.skills_changed:
        publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    if effects.agents_changed:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    if effects.setup_changed:
        publish_resource_changed(state, RESOURCE_KIND_SETUP)
    if effects.model_favorites_changed:
        publish_resource_changed(state, RESOURCE_KIND_MODEL_FAVORITES)


def _validate_public_settings_candidate(
    runtime: Any,
    previous: JsonObject,
    candidate: JsonObject,
    operations: list[SettingsPatchOperation],
) -> dict[str, bool]:
    """Validate a patch and retain the defaults of the Connections it touches."""

    for operation in operations:
        _public_extension_field(
            runtime,
            operation.resolved.path.values,
            operation.resolved.canonical_path,
        )
    effective = build_effective_settings(candidate)
    changed_roots = {operation.resolved.path.values[0] for operation in operations}
    if "recall" in changed_roots:
        _validate_recall_backend_known(runtime, effective["recall"]["backend"])
    model_sections = changed_roots & {"defaults", "compaction", "session_titles"}
    if model_sections:
        _validate_model_connections(
            runtime.models,
            {section: effective[section] for section in model_sections},
        )
    if any(
        operation.resolved.path.values[:2] == ("extensions", "config") for operation in operations
    ):
        _validate_extension_configs(runtime, {"config": effective["extensions"]["config"]})
    changed_tasks = {
        operation.resolved.path.values[1]
        for operation in operations
        if operation.resolved.path.values[:1] == ("model_tasks",)
        and len(operation.resolved.path.values) > 1
    }
    previous_tasks = {}
    if changed_tasks:
        # Invalid old bindings must not prevent a patch from repairing/removing them.
        with suppress(StorageError):
            previous_tasks = normalize_model_task_settings(previous.get("model_tasks"))
    task_updates = {}
    for task_type in changed_tasks:
        binding = effective["model_tasks"].get(task_type)
        if isinstance(binding, dict) and binding.get("target"):
            task_updates[task_type] = {
                "target": binding["target"],
                "options": binding.get("options", {}),
                "fallbacks": binding.get("fallbacks", []),
            }
    if task_updates:
        prepared = runtime.model_tasks.prepare_update(task_updates, current=previous_tasks)
        for task_type, binding in prepared.items():
            raw_binding = candidate["model_tasks"][task_type]
            for field in ("options", "fallbacks"):
                if field in raw_binding:
                    raw_binding[field] = binding[field]
    keys = [
        operation.resolved.path.values[2]
        for operation in operations
        if operation.resolved.path.values[:2] == ("providers", "connections")
    ]
    if not keys:
        return {}
    defaults = _connection_defaults(runtime)
    return {key: _connection_default(defaults, key) for key in keys}


def _connection_defaults(runtime: Any) -> dict[str, bool]:
    return {
        f"{provider_id}:{connection.id}": connection_default_enabled(connection)
        for provider_id in runtime.providers.list_ids()
        for connection in runtime.providers.get(provider_id).connections
    }


def _connection_default(defaults: Mapping[str, bool], key: str) -> bool:
    if key not in defaults:
        available = ", ".join(sorted(defaults)) or "none"
        raise SettingsPathError(f"unknown Provider Connection {key!r}; available: {available}")
    return defaults[key]


def _apply_runtime_values(state: Any, values: JsonObject) -> None:
    """Replace restart-applied configured values with the active runtime values."""

    values["server"]["port"] = state.server_bind["listen_port"]

    runtime = state.runtime
    with suppress(AttributeError, RuntimeError):
        values["attachments"]["max_size_bytes"] = runtime.attachment_store.max_size_bytes
    with suppress(AttributeError, RuntimeError):
        values["speech"]["upload_max_size_bytes"] = runtime.speech_upload_max_size_bytes


def _runtime_setting_details(
    state: Any,
    raw_settings: JsonObject,
    path: str,
    allow_missing: bool,
    *,
    effective: JsonObject | None = None,
    connection_defaults: Mapping[str, bool] | None = None,
) -> JsonObject:
    parsed = parse_settings_path(path)
    values = parsed.values
    field = _public_extension_field(state.runtime, values, path)
    default = field.default if field is not None else None
    if len(values) == 3 and values[:2] == ("providers", "connections"):
        if connection_defaults is None:
            connection_defaults = _connection_defaults(state.runtime)
        default = _connection_default(connection_defaults, values[2])
    details = setting_details(
        raw_settings,
        parsed,
        allow_missing=allow_missing,
        effective=effective,
        runtime_default=default,
    )

    if values == ("server", "port"):
        desired = details.get("value")
        active = state.server_bind["listen_port"]
        details["value"] = active
        details["source"] = state.server_bind["port_source"]
        _set_restart_state(details, active, desired)
    elif values == ("attachments", "max_size_bytes"):
        desired = details.get("value")
        try:
            active = state.runtime.attachment_store.max_size_bytes
        except AttributeError, RuntimeError:
            active = details.get("value")
        details["value"] = active
        _set_restart_state(details, active, desired)
    elif values == ("speech", "upload_max_size_bytes"):
        desired = details.get("value")
        try:
            active = state.runtime.speech_upload_max_size_bytes
        except AttributeError, RuntimeError:
            active = details.get("value")
        details["value"] = active
        _set_restart_state(details, active, desired)
    elif values[:2] == ("providers", "connections") and not details["configured"]:
        details["source"] = "provider_default"
    elif field is not None:
        details["type"] = {
            "text": "string",
            "textarea": "string",
            "number": "number",
            "toggle": "boolean",
        }[field.type]
        details["description"] = field.description or field.label

    return details


def _set_restart_state(details: JsonObject, active: Any, desired: Any) -> None:
    """Expose the normalized next-start value when it differs from active state."""

    details["restart_required"] = active != desired
    if active != desired:
        details["pending_value"] = deepcopy(desired)
    else:
        details.pop("pending_value", None)


def _public_extension_field(
    runtime: Any, values: tuple[str, ...], rendered_path: str
) -> SettingsFieldDeclaration | None:
    if len(values) != 4 or values[:2] != ("extensions", "config"):
        return None
    extension_name, field_name = values[2], values[3]
    registry = getattr(runtime, "extensions", None)
    if registry is None:
        return None
    record = next((item for item in registry.records() if item.name == extension_name), None)
    schema = record.declarations.settings_schema if record is not None else None
    field: SettingsFieldDeclaration | None = next(
        (item for item in schema or [] if item.key == field_name), None
    )
    if field is None or field.type != "secret":
        return field
    raise SettingsPathError(
        f"{rendered_path} is a secret; use 'vbot extensions set {extension_name} "
        f"{field_name} --stdin'"
    )


def _dynamic_catalog_entries(
    state: Any,
    raw_settings: JsonObject,
    prefix: str | None,
    effective: JsonObject,
) -> list[JsonObject]:
    paths: set[str] = set()
    connection_defaults = _connection_defaults(state.runtime)
    for key in connection_defaults:
        paths.add(f"providers.connections[{json.dumps(key, ensure_ascii=False)}]")

    for model in effective["local_models"]["context_windows"]:
        paths.add(f"local_models.context_windows[{json.dumps(model, ensure_ascii=False)}]")
    for task in set(SUPPORTED_TASK_TYPES) | set(effective["model_tasks"]):
        encoded_task = json.dumps(task, ensure_ascii=False)
        paths.add(f"model_tasks[{encoded_task}].target")
        paths.add(f"model_tasks[{encoded_task}].options")
        if task != TASK_TEXT_EMBEDDING:
            paths.add(f"model_tasks[{encoded_task}].fallbacks")
    for model in effective["providers"]["openrouter"]["routing"]["models"]:
        paths.add(f"providers.openrouter.routing.models[{json.dumps(model, ensure_ascii=False)}]")

    registry = getattr(state.runtime, "extensions", None)
    if registry is not None:
        for record in registry.records():
            for field in record.declarations.settings_schema or []:
                if field.type == "secret":
                    continue
                extension_name = json.dumps(record.name, ensure_ascii=False)
                field_name = json.dumps(field.key, ensure_ascii=False)
                paths.add(f"extensions.config[{extension_name}][{field_name}]")

    entries: list[JsonObject] = []
    normalized_prefix = (prefix or "").strip()
    for path in sorted(paths):
        if normalized_prefix and not path.startswith(normalized_prefix):
            continue
        try:
            entries.append(
                _runtime_setting_details(
                    state,
                    raw_settings,
                    path,
                    True,
                    effective=effective,
                    connection_defaults=connection_defaults,
                )
            )
        except SettingsPathError:
            continue
    return entries


def _validate_extension_configs(runtime: Any, extensions_update: JsonObject) -> None:
    """Reject a schema'd extension's config that violates its declared schema.

    Schema validation lives here (not in ``core/settings/``) because this is the
    layer where the loaded registry — and thus the schemas — is available
    (design decision #2). No-schema and not-loaded names pass through unchanged.
    """
    config = extensions_update.get("config", {})
    if not isinstance(config, dict):
        return
    schemas = _loaded_extension_schemas(runtime)
    for name, extension_config in config.items():
        schema = schemas.get(name)
        if schema is None or not isinstance(extension_config, dict):
            continue
        errors = validate_extension_config(schema, extension_config)
        if errors:
            joined = "; ".join(errors)
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"invalid extension config for {name!r}: {joined}",
            )


def _loaded_extension_schemas(runtime: Any) -> dict[str, Any]:
    """Map each loaded extension's name → its declared settings schema (if any)."""
    registry = getattr(runtime, "extensions", None)
    if registry is None:
        return {}
    schemas: dict[str, Any] = {}
    for record in registry.records():
        if record.status != "loaded":
            continue
        schema = record.declarations.settings_schema
        if schema:
            schemas[record.name] = schema
    return schemas


def _available_recall_backends(runtime: Any) -> list[str]:
    """Return selectable recall backend names from the runtime registry.

    The runtime's registry is the source of truth (built-ins + extension
    backends). Falls back to the first-party set when the runtime predates the
    accessor (e.g. a test stub), so the Settings Recall panel still populates.
    """
    getter = getattr(runtime, "available_recall_backends", None)
    if callable(getter):
        return sorted(getter())
    return sorted(FIRST_PARTY_RECALL_BACKENDS)


def _validate_model_connections(models: Any, settings_update: JsonObject) -> None:
    """Reject default-agent, summary and title models on a forbidden connection."""
    agent_defaults = settings_update.get("defaults", {}).get("agent", {})
    model_binding = agent_defaults.get("model")
    if isinstance(model_binding, str):
        _ensure_model_connection_supported(models, "defaults.agent.model", model_binding)
    fallback_models = agent_defaults.get("fallback_models")
    if isinstance(fallback_models, list):
        for index, binding in enumerate(fallback_models):
            if isinstance(binding, str):
                _ensure_model_connection_supported(
                    models,
                    f"defaults.agent.fallback_models[{index}]",
                    binding,
                )

    compaction_strategy = settings_update.get("compaction", {}).get("strategy", {})
    summary_model = (
        compaction_strategy.get("summary_model") if isinstance(compaction_strategy, dict) else None
    )
    if isinstance(summary_model, str):
        _ensure_model_connection_supported(models, "compaction.summary_model", summary_model)

    title_model = settings_update.get("session_titles", {}).get("model")
    if isinstance(title_model, str) and title_model:
        _ensure_model_connection_supported(models, "session_titles.model", title_model)


def _validate_recall_backend_known(runtime: Any, backend: str) -> None:
    """Reject a ``settings.update`` recall backend the registry does not know."""
    available = _available_recall_backends(runtime)
    if backend not in available:
        allowed = ", ".join(available)
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.recall.backend must be one of: {allowed}",
        )


async def _settings_response(state: Any, *, include_timezones: bool) -> JsonObject:
    response = await SETTINGS_RPC_WORKERS.run(
        _settings_response_payload, state, include_timezones=include_timezones
    )
    response["debug"]["trace_count"] = await _trace_count(
        state.runtime, response["debug"]["trace_limit"]
    )
    return response


def _settings_response_payload(state: Any, *, include_timezones: bool) -> JsonObject:
    runtime = state.runtime
    raw_settings = runtime.storage.load_settings()
    effective = build_effective_settings(raw_settings)
    appearance = effective["appearance"]
    web_search = effective["web_search"]
    providers = effective["providers"]
    credentials = runtime.provider_credentials.snapshot_connection_settings(
        providers["connections"]
    )

    response = {
        "general": {
            "server": _server_bind_response(state),
            "data_directory": str(runtime.storage.data_dir),
            "build": runtime.build.to_payload(),
            "keep_awake": effective["server"]["keep_awake"],
            "resume_interrupted_runs": effective["server"]["resume_interrupted_runs"],
            "timezone": effective["server"]["timezone"],
            **(
                {"available_timezones": list(available_timezone_names())}
                if include_timezones
                else {}
            ),
        },
        "providers": {
            "items": [
                _provider_settings_item(runtime, provider_id, providers, credentials)
                for provider_id in runtime.providers.list_ids()
            ],
            "custom_endpoints": {
                "supported": True,
                "items": custom_provider_items(
                    runtime, providers=providers["custom"], credentials=credentials
                ),
            },
        },
        "appearance": {
            "language": appearance["language"],
            "available_languages": runtime.storage.supported_appearance_languages(),
            "chat_width": appearance["chat_width"],
            "chat_working_mode": appearance["chat_working_mode"],
            "ui_layout": appearance["ui_layout"],
        },
        "defaults": effective["defaults"],
        "subagents": effective["subagents"],
        "compaction": effective["compaction"],
        "recall": {
            "backend": effective["recall"]["backend"],
            "available_backends": _available_recall_backends(runtime),
        },
        "web_fetch": {
            **effective["web_fetch"],
            "available_providers": list(WEB_FETCH_PROVIDERS),
            # The installed browser the fallback would use, or None.
            "local_browser": _settings_browser_name(state),
            "services": [
                {**item, "pricing_url": WEB_FETCH_PRICING[item["id"]]}
                for item in _service_key_items(runtime, WEB_FETCH_CREDENTIALS)
            ],
        },
        "web_search": {
            "provider": web_search["provider"],
            "fallback_provider": web_search["fallback_provider"],
            "available_providers": sorted(FIRST_PARTY_WEB_SEARCH_PROVIDERS),
            "default_count": web_search["default_count"],
            "searxng": dict(web_search["searxng"]),
            # Keyed providers only; SearXNG and DuckDuckGo need no key.
            "services": _service_key_items(runtime, WEB_SEARCH_CREDENTIALS),
        },
        "debug": {
            "enabled": effective["debug"]["enabled"],
            "trace_limit": effective["debug"]["trace_limit"],
            "speech_recording_limit": effective["debug"]["speech_recording_limit"],
            "trace_count": 0,
        },
        "archive": effective["archive"],
        "permissions": effective["permissions"],
        "reflection": effective["reflection"],
        "librarian": effective["librarian"],
        "speech": {
            key: value
            for key, value in effective["speech"].items()
            if key != "upload_max_size_bytes"
        },
        "model_tasks": effective["model_tasks"],
        "live_assistant": effective["live_assistant"],
        "session_titles": effective["session_titles"],
        "notifications": effective["notifications"],
        "local_models": effective["local_models"],
        "skills": {
            "default_directory": str(runtime.storage.data_dir / "skills"),
            "directories": effective["skills"]["directories"],
        },
    }
    return response


def _settings_browser_name(state: Any) -> str | None:
    """Briefly reuse the installed-browser label when Settings views refresh together."""
    now = time.monotonic()
    cached = getattr(state, "_settings_browser", None)
    if cached is None or now >= cached[0]:
        browser = find_local_browser()
        cached = (now + 3.0, browser.name if browser else None)
        state._settings_browser = cached
    return cached[1]


def _service_key_items(runtime: Any, credentials: Mapping[str, str]) -> list[JsonObject]:
    """Project whether each web service's API key is usable and where it comes from.

    ``configured`` trims the value like the web Tools do, so a blank value (such
    as an empty process-environment variable) counts as missing. ``source`` names
    where the lookup finds the variable (``process_environment``, ``data_dir``,
    or ``None``), even when its value is blank. Values never leave the server.
    """
    return [
        {
            "id": provider,
            "api_key_env": variable,
            "configured": bool(runtime.resolve_environment_credential(variable).strip()),
            "source": runtime.environment_credential_source(variable),
        }
        for provider, variable in credentials.items()
    ]


async def _set_service_key(state: Any, params: JsonObject) -> JsonObject:
    """Save (or, with an empty value, remove) one web service API key in the Secret Store."""
    _reject_unsupported(
        params, {"api_key_env", "value", "include_timezones"}, "settings.set_service_key"
    )
    include_timezones = _optional_bool(params, "include_timezones", default=True)
    variable = _required_string(params, "api_key_env")
    if variable not in _SERVICE_KEY_VARIABLES:
        allowed = ", ".join(sorted(_SERVICE_KEY_VARIABLES))
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.api_key_env must be one of: {allowed}")
    raw_value = params.get("value")
    if not isinstance(raw_value, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.value must be a string")
    value = raw_value.strip()
    if "\n" in value or "\r" in value:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.value must be a single line")

    runtime = state.runtime
    previous_value = (await SETTINGS_RPC_WORKERS.run(runtime.storage.load_environment)).get(
        variable
    )
    try:
        if value:
            await SETTINGS_RPC_WORKERS.run(runtime.storage.set_data_dir_credential, variable, value)
            changed = previous_value != value
        else:
            changed = await SETTINGS_RPC_WORKERS.run(
                runtime.storage.remove_data_dir_credential, variable
            )
        await runtime.reload_environment_credentials_async()
    except Exception as exc:
        await _restore_service_key(runtime, variable, previous_value)
        raise _map_expected_error(exc) from exc

    if changed:
        _LOGGER.info(
            "Web service API key %s (variable=%s effective_source=%s)",
            "saved" if value else "removed",
            variable,
            runtime.environment_credential_source(variable),
        )
        # settings.get projects key availability and source in both web panels.
        publish_resource_changed(state, RESOURCE_KIND_SETTINGS)
        # The Secret Store's status is part of the data store status.
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    try:
        return await _settings_response(state, include_timezones=include_timezones)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _restore_service_key(runtime: Any, variable: str, previous_value: str | None) -> None:
    """Put back the credential a failed key write replaced; a blank one is left out."""
    try:
        if previous_value:
            await SETTINGS_RPC_WORKERS.run(
                runtime.storage.set_data_dir_credential, variable, previous_value
            )
        else:
            await SETTINGS_RPC_WORKERS.run(runtime.storage.remove_data_dir_credential, variable)
        await runtime.reload_environment_credentials_async()
    except Exception as rollback_error:
        _LOGGER.error(
            "Web service API key rollback failed (variable=%s): %s",
            variable,
            rollback_error,
            exc_info=(type(rollback_error), rollback_error, rollback_error.__traceback__),
        )


async def _trace_count(runtime: Any, trace_limit: int) -> int:
    """Return the number of stored debug traces, or 0 if the store is unavailable."""
    try:
        store = DebugTraceStore(
            data_dir=runtime.storage.data_dir,
            trace_limit=trace_limit,
        )
        return await store.count_traces_async()
    except FileNotFoundError, OSError:
        # Expected when the trace store has never been written; not an error.
        return 0
    except Exception:
        _LOGGER.warning("Failed to read debug trace count; reporting 0", exc_info=True)
        return 0


def _server_bind_response(state: Any) -> JsonObject:
    return dict(state.server_bind)


def _provider_settings_item(
    runtime: Any, provider_id: str, providers: JsonObject, credentials: Any
) -> JsonObject:
    provider = runtime.providers.get(provider_id)
    credentials_configured = credentials.has_credentials(provider_id)
    item: JsonObject = {
        "id": provider.id,
        "name": provider.name,
        "base_url": provider.base_url,
        "models_endpoint": getattr(provider, "models_endpoint", None),
        "connections": [
            _provider_settings_connection(runtime, credentials, provider, connection)
            for connection in provider.connections
        ],
        "credentials_configured": credentials_configured,
        "status": "configured" if credentials_configured else "missing_credentials",
        "model_count": len(runtime.models.list_for_provider(provider_id)),
        "kind": "remote" if provider.base_url else "local",
        "editable": bool(getattr(provider, "custom", False)),
    }
    if getattr(provider, "custom", False):
        item["custom"] = True
        item["adapter"] = provider.adapter
    if provider.id == "openrouter":
        item["routing"] = providers["openrouter"]["routing"]
    if getattr(provider, "adapter", None) == "claude_agent":
        item["executable_path"] = providers["claude_agent"]["executable_path"]
    return item


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered settings RPC handlers."""
    return {
        "settings.get_raw": serialized_read(
            _get_settings_raw, lock_attribute="_settings_mutation_lock"
        ),
        "settings.get": serialized_read(_get_settings, lock_attribute="_settings_mutation_lock"),
        "settings.timezones": _settings_timezones,
        "settings.values": serialized_read(
            _get_public_settings, lock_attribute="_settings_mutation_lock"
        ),
        "settings.catalog": serialized_read(
            _settings_catalog, lock_attribute="_settings_mutation_lock"
        ),
        "settings.get_path": serialized_read(
            _get_setting_path, lock_attribute="_settings_mutation_lock"
        ),
        "settings.patch": serialized_mutation(
            _patch_setting_paths, lock_attribute="_settings_mutation_lock"
        ),
        "settings.update": serialized_mutation(
            _update_settings, lock_attribute="_settings_mutation_lock"
        ),
        "settings.set_service_key": serialized_mutation(
            _set_service_key, lock_attribute="_settings_mutation_lock"
        ),
    }
