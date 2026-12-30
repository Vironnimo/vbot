"""Extension catalog snapshots, readiness and serialized reload."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from core.extensions import ExtensionRecord, SettingsFieldDeclaration
from core.extensions.extensions import ExtensionDeclarations
from core.extensions.settings_schema import extension_name_error
from core.tools._tool_readiness import tool_is_ready_async
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools
from server.events import (
    RESOURCE_KIND_COMMANDS,
    RESOURCE_KIND_EXTENSIONS,
    RESOURCE_KIND_SKILLS,
)
from server.rpc._mutations import mutation_revision, serialized_mutation, state_read_lock
from server.rpc.error_mapping import _map_expected_error
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import (
    _reject_unsupported,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_SETTINGS_WORKERS = BoundedWorkerPool(name="extension-settings", max_workers=2)
PAGE_CATALOG_WORKERS = OwnerWorkerPools[int](name="extension-pages", max_workers=2)


async def _list_extensions(state: Any, params: JsonObject) -> JsonObject:
    """Return every discovered extension record plus its persisted config.

    Records come from the runtime's :class:`ExtensionRegistry` (in load order);
    the persisted ``settings.extensions.config`` for each name is merged in so the
    management surface can render and edit per-extension config, and a loaded
    extension's declared settings schema (with live secret state) is surfaced so
    the WebUI can render a real form. When no extensions loaded (no registry),
    the list is empty.
    """
    _reject_unsupported(params, rpc_request_fields("extensions.list"), "extensions.list")
    try:
        return await _extensions_payload(state)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _reload_extensions(state: Any, params: JsonObject) -> JsonObject:
    """Rebuild the whole extension layer live, then return the ``extensions.list`` shape.

    The explicit reload trigger: it drives ``Runtime.reload_extensions`` (a full,
    restart-equivalent rebuild from disk under the runtime's serialization lock),
    then returns the freshly rebuilt catalog in the same shape as
    :func:`_list_extensions`, so the caller sees the new state without a second
    round-trip. Rejects params like ``extensions.list``.
    """
    _reject_unsupported(params, rpc_request_fields("extensions.reload"), "extensions.reload")
    try:
        await _SERIALIZED_RELOAD(state, params)
        return await _extensions_payload(state)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _publish_reload(state: Any, params: JsonObject) -> JsonObject:
    previous = state.runtime.extensions
    completed = False
    try:
        await state.runtime.reload_extensions()
        completed = True
    finally:
        # A contribution refresh can fail after the replacement went live.
        # Keep the error, but retire clients' old Commands, page epochs and Skills.
        if completed or state.runtime.extensions is not previous:
            publish_resource_changed(state, RESOURCE_KIND_COMMANDS)
            publish_resource_changed(state, RESOURCE_KIND_EXTENSIONS)
            publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return {}


_SERIALIZED_RELOAD = serialized_mutation(_publish_reload, lock_attribute="_settings_mutation_lock")


async def _extensions_payload(state: Any) -> JsonObject:
    """Build the shared ``extensions.list`` / ``extensions.reload`` catalog payload.

    ``settings`` is the persisted ``extensions`` section as ``settings.update``
    writes it, entries without a record and the saved ``disabled`` order included,
    so a writer can change one entry and send the section it read as ``base``.
    """
    while True:
        registry = state.runtime.extensions
        revision = mutation_revision(state, "_settings_mutation_lock")
        if registry is not None:
            # Page diagnostics depend on filesystem I/O, independent of Settings.
            await PAGE_CATALOG_WORKERS.for_owner(id(registry)).run(registry.page_declarations)
        async with state_read_lock(state, "_settings_mutation_lock"):
            settings = await _SETTINGS_WORKERS.run(state.runtime.storage.load_extensions_settings)
            if state.runtime.extensions is not registry or revision != mutation_revision(
                state, "_settings_mutation_lock"
            ):
                continue
            records = registry.records() if registry is not None else []
            incomplete = registry is not None and registry.installed_names() is None
            rows = [_extension_response(record, settings["config"], state) for record in records]
            readiness = []
            for record, row in zip(records, rows, strict=True):
                required = (
                    [tool.name for tool in record.declarations.tools]
                    if record.status == "loaded"
                    else []
                )
                visible = [item["name"] for item in row["capabilities"]["tools"]]
                tools = {}
                for name in dict.fromkeys((*required, *visible)):
                    # A declared Tool may have been skipped on a name collision.
                    with suppress(Exception):
                        tool = state.runtime.tools.get(name)
                        if tool.extension == record.name:
                            tools[name] = tool
                if required or visible:
                    readiness.append((row, required, tools))
        # The registry, its Tools, command ownership and secret indicators were
        # captured together. Only their potentially blocking live predicates remain.
        await asyncio.gather(
            *(_fill_readiness(row, required, tools) for row, required, tools in readiness)
        )
        async with state_read_lock(state, "_settings_mutation_lock"):
            if state.runtime.extensions is registry and revision == mutation_revision(
                state, "_settings_mutation_lock"
            ):
                result: JsonObject = {"extensions": rows, "settings": settings}
                if incomplete:
                    result["incomplete"] = True
                return result


async def _fill_readiness(row: JsonObject, required: list[str], tools: dict[str, Any]) -> None:
    checks = await asyncio.gather(*(tool_is_ready_async(tool) for tool in tools.values()))
    ready = dict(zip(tools, checks, strict=True))
    for item in row["capabilities"]["tools"]:
        item["ready"] = ready.get(item["name"], False)
    row["ready_state"] = "ready" if all(ready.get(name, False) for name in required) else "waiting"


def _extension_response(
    record: ExtensionRecord,
    config_map: dict[str, dict[str, Any]],
    state: Any,
) -> JsonObject:
    manifest = record.manifest
    return {
        "name": record.name,
        **({"invalid_name": True} if extension_name_error(record.name) else {}),
        "status": record.status,
        "disabled": record.status == "disabled",
        "root": str(record.root_path),
        "entry": str(record.entry_path),
        "error": record.error,
        "overridden_by": record.overridden_by,
        "capability_errors": list(record.capability_errors),
        "version": manifest.version if manifest is not None else None,
        "description": manifest.description if manifest is not None else None,
        "display_name": manifest.display_name if manifest is not None else None,
        "api_version": manifest.api_version if manifest is not None else None,
        "config": config_map.get(record.name, {}),
        "settings_schema": _settings_schema_response(record, state),
        "capabilities": _extension_capabilities(record, state),
        "ready_state": "ready",
    }


def _settings_schema_response(record: ExtensionRecord, state: Any) -> list[JsonObject] | None:
    """Serialize a loaded extension's declared settings schema, or ``None``.

    ``None`` when the record is not ``loaded`` or declared no schema. Each field
    is ``{key, type, label, description, required, default}``; a secret field
    additionally carries its declared ``env_key`` and a live ``set`` bool (never
    the secret value). Never includes a secret's value anywhere.
    """
    if record.status != "loaded":
        return None
    schema = record.declarations.settings_schema
    if not schema:
        return None
    return [_settings_field_response(field, state) for field in schema]


def _settings_field_response(field: SettingsFieldDeclaration, state: Any) -> JsonObject:
    response: JsonObject = {
        "key": field.key,
        "type": field.type,
        "label": field.label,
        "description": field.description,
        "required": field.required,
        "default": field.default,
    }
    if field.type == "secret":
        env_key = field.env_key or ""
        response["env_key"] = env_key
        response["set"] = _credential_is_set(state, env_key)
    return response


def _credential_is_set(state: Any, env_key: str) -> bool:
    """Resolve a secret's live set/unset state without exposing its value."""
    if not env_key:
        return False
    resolved: str = state.runtime.resolve_environment_credential(env_key)
    return resolved.strip() != ""


def _extension_capabilities(record: ExtensionRecord, state: Any) -> JsonObject:
    """Summarize what a loaded extension contributed (empty for failed/disabled).

    Each declared tool becomes ``{"name", "ready"}``: the declared name is looked
    up live in the runtime ``ToolRegistry`` and its readiness re-evaluated. A name
    that never registered (e.g. skipped on a collision) reports ``ready: false`` —
    it is not offered anywhere, which is exactly what an unready tool means here.
    """
    # register() may have collected partial declarations before failing.
    # Only a loaded record has participated in capability installation.
    declarations = record.declarations if record.status == "loaded" else ExtensionDeclarations()
    tool_names = [
        declaration.name
        for declaration in declarations.tools
        if getattr(declaration, "catalog_visible", True)
    ]
    if declarations.operations is not None:
        tool_names.extend(declarations.operations.catalog_visible_tool_names)
    return {
        "hooks": {
            event: len(handlers) for event, handlers in declarations.hooks.items() if handlers
        },
        "tools": [{"name": name} for name in tool_names],
        "commands": [
            {
                "name": declaration.name,
                "registered": _command_is_registered(
                    state,
                    record.name,
                    declaration.name,
                ),
            }
            for declaration in declarations.commands
        ],
        "recall_backends": [declaration.name for declaration in declarations.recall_backends],
        "interaction_handlers": [
            declaration.prefix for declaration in declarations.interaction_handlers
        ],
        "startup": bool(declarations.startup),
        "shutdown": bool(declarations.shutdown),
    }


def _command_is_registered(
    state: Any,
    extension_name: str,
    command_name: str,
) -> bool:
    return bool(state.command_dispatcher.extension_command_owner(command_name) == extension_name)
