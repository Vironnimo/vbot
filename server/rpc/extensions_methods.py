"""Extension visibility and secret-field RPC handlers."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from core.chat import latest_session_context_usage
from core.extensions import ExtensionRecord, ExtensionRegistrationIdentity, SettingsFieldDeclaration
from core.extensions.extensions import ExtensionDeclarations
from core.extensions.operations import ExtensionOperationError
from core.runs import Run, RunAdmissionBlockedError
from core.tools._tool_readiness import tool_is_ready_async
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools
from server.events import (
    RESOURCE_KIND_COMMANDS,
    RESOURCE_KIND_DATA_STORE,
    RESOURCE_KIND_EXTENSIONS,
    RESOURCE_KIND_SKILLS,
)
from server.rpc._mutations import mutation_revision, serialized_mutation, state_read_lock
from server.rpc._session_execution import is_ssh_operator as is_operator
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.payloads import (
    history_message,
    projected_file_urls,
    windowed_history_message,
)
from server.rpc.validation import (
    _optional_bool,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.extensions")
# Projects an already-read temporary Session History snapshot (CPU and file
# capability checks); the Session read itself runs on the Session database's pool.
_HISTORY_WORKERS = BoundedWorkerPool(name="extension-history", max_workers=2)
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
                return {"extensions": rows, "settings": settings}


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


async def _set_extension_secret(state: Any, params: JsonObject) -> JsonObject:
    """Set or clear a schema'd extension's secret in the Secret Store.

    ``key`` is the **schema field key**, never the env key — the server looks up
    the declared ``env_key`` so a client can never choose where a secret lands.
    An empty ``value`` clears the credential; a non-empty value sets it. Either
    way, provider credentials are reloaded so live resolution sees the change
    immediately. The secret value is never logged.
    """
    _reject_unsupported(params, {"name", "key", "value"}, "extensions.set_secret")

    name = _required_string(params, "name")
    key = _required_string(params, "key")
    value = params.get("value", "")
    if not isinstance(value, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "extensions.set_secret value must be a string")

    field = _resolve_secret_field(state, name, key)
    env_key = field.env_key or ""

    try:
        runtime = state.runtime
        previous_value = (await _SETTINGS_WORKERS.run(runtime.storage.load_environment)).get(
            env_key
        )
        if value == "":
            changed = await _SETTINGS_WORKERS.run(
                runtime.storage.remove_data_dir_credential, env_key
            )
            new_state = False
        else:
            await _SETTINGS_WORKERS.run(runtime.storage.set_data_dir_credential, env_key, value)
            changed = previous_value != value
            new_state = True
        await runtime.reload_environment_credentials_async()
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    if changed:
        _LOGGER.info(
            "Extension secret %s (extension=%s field=%s)",
            "saved" if new_state else "removed",
            name,
            key,
        )
        # The Secret Store's status is part of the data store status.
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    return {"name": name, "key": key, "set": new_state}


def _resolve_secret_field(state: Any, name: str, key: str) -> SettingsFieldDeclaration:
    """Find the loaded extension's declared secret field for *key*, or fail."""
    registry = state.runtime.extensions
    record = None
    if registry is not None:
        record = next((item for item in registry.records() if item.name == name), None)
    if record is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"unknown extension: {name!r}")
    if record.status != "loaded":
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"extension {name!r} is not loaded")
    schema = record.declarations.settings_schema
    if not schema:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"extension {name!r} declares no settings schema")
    field: SettingsFieldDeclaration | None = next(
        (item for item in schema if item.key == key), None
    )
    if field is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"unknown settings field {key!r} for {name!r}")
    if field.type != "secret":
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"settings field {key!r} is not a secret")
    return field


async def _extension_operation(state: Any, params: JsonObject) -> JsonObject:
    name = _required_string(params, "name")
    operation = _required_string(params, "operation")
    fields = {"name", "operation", "arguments", "page"}
    if operation == "describe":
        fields.add("invoke")
    _reject_unsupported(params, fields, "extensions.operation")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Operation arguments must be an object")
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extensions are unavailable")
    try:
        page = params.get("page")
        if page is not None:
            _validate_page_context(state.runtime, registry, name, page)
        management = registry.management(name)
        # Legacy catalog requests can include an empty arguments object.
        if operation == "describe" and not _optional_bool(params, "invoke", default=False):
            return {"operations": management.describe()}
        result = dict(
            await management.invoke_from_rpc(operation, arguments, operator=is_operator())
        )
        # A reload or disable during the call retired the page: it must refresh
        # instead of receiving a result from the replaced registration.
        if page is not None:
            _validate_page_context(state.runtime, registry, name, page)
        return result
    except ExtensionOperationError as error:
        raise RpcError(error.code, str(error)) from error
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_pages(state: Any, params: JsonObject) -> JsonObject:
    """Project current Extension pages without disclosing local asset paths."""
    _reject_unsupported(params, set(), "extensions.pages")
    registry = state.runtime.extensions
    if registry is None:
        return {"pages": []}
    try:
        pages = await PAGE_CATALOG_WORKERS.for_owner(id(registry)).run(
            _page_projection, registry, state.file_delivery
        )
        return {"pages": pages}
    except (OSError, ValueError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


async def _extension_page_run(state: Any, params: JsonObject) -> JsonObject:
    """Open a parent-owned SSE capability for one live, owner-scoped Run."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "run_id", "after_sequence", "timeline", "child_limit"},
        "extensions.page_run",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    run_id = _required_string(params, "run_id")
    timeline = params.get("timeline", False)
    if not isinstance(timeline, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "extensions.page_run timeline must be a boolean")
    child_limit = _child_limit(params, "child_limit", "extensions.page_run child_limit")
    if child_limit and not timeline:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "extensions.page_run child_limit requires timeline"
        )
    after_sequence = params.get("after_sequence", 0)
    if (
        not isinstance(after_sequence, int)
        or isinstance(after_sequence, bool)
        or after_sequence < 0
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "extensions.page_run after_sequence must be a non-negative integer",
        )
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        host = registry.host_for(identity)
        temporary_agents = host.temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        inspection = await temporary_agents.owned_run(group_id, run_id)
        if inspection.run is None:
            return {"stream": None}
        # The durable inspection stays valid while the same registration and page own it.
        _validate_page_context(state.runtime, registry, name, page)
        if registry.host_for(identity).temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Read the live replay watermark after the ownership was re-verified.
        return {
            "replay_through_sequence": inspection.run.last_sequence,
            "participant_id": inspection.record.owner.participant_id,
            "stream": state.file_delivery.open_extension_run(
                extension=name,
                page=page["id"],
                epoch=page["epoch"],
                group_id=group_id,
                run_id=run_id,
                after_sequence=after_sequence,
                timeline=timeline,
                child_limit=child_limit,
            ),
        }
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_cancel_tool(state: Any, params: JsonObject) -> JsonObject:
    """Cancel one Tool Call through the page's existing owned-Run boundary."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "run_id", "tool_call_id"},
        "extensions.page_cancel_tool",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    run_id = _required_string(params, "run_id")
    tool_call_id = _required_string(params, "tool_call_id")
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        identity = ExtensionRegistrationIdentity(name, params["page"]["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        inspection = await temporary_agents.owned_run(group_id, run_id)
        if state.runtime.extensions is not registry or not registry.is_registration_current(
            identity
        ):
            raise ValueError("Extension page is unavailable; refresh the page")
        if inspection.run is None or not inspection.run.cancel_tool_call(tool_call_id):
            raise ValueError("Tool Call is no longer active; refresh the Session")
        return {"ok": True}
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_session(state: Any, params: JsonObject) -> JsonObject:
    """Resolve the Session to display in a host-rendered participant view."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "participant_id", "generation_id", "interaction"},
        "extensions.page_session",
    )
    if "interaction" in params and not isinstance(params["interaction"], bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "interaction must be a boolean")
    if "generation_id" in params:
        _required_string(params, "generation_id")
    return await _resolve_page_session(state, params, draft=False)


async def _extension_page_session_draft(state: Any, params: JsonObject) -> JsonObject:
    """Resolve an opaque host-composer draft on first send. Chat owns the message."""
    _reject_unsupported(
        params,
        {"name", "page", "target", "draft_key", "request_id"},
        "extensions.page_session_draft",
    )
    if not is_operator():
        raise RpcError("access_denied", "Only the user can start an Extension chat.")
    for key, limit in (("target", 1024), ("draft_key", 256), ("request_id", 128)):
        value = _required_string(params, key)
        if not value.strip() or len(value) > limit or not value.isprintable():
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{key} must be a bounded printable id")
    return await _resolve_page_session(state, params, draft=True)


async def _resolve_page_session(state: Any, params: JsonObject, *, draft: bool) -> JsonObject:
    name = _required_string(params, "name")
    registry = state.runtime.extensions
    requested = draft or params.get("interaction", False)
    operator = is_operator()
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        target = params
        if draft:
            target = await registry.resolve_session_draft(
                identity, page["id"], params["target"], params["draft_key"], params["request_id"]
            )
            _validate_page_context(state.runtime, registry, name, page)
        group_id = _required_string(target, "group_id")
        participant_id = _required_string(target, "participant_id")
        sessions = state.runtime.chat_sessions
        binding = await sessions.run_async(
            sessions.temporary_binding_by_participant,
            owner_name=name,
            group_id=group_id,
            participant_id=participant_id,
        )
        _validate_page_context(state.runtime, registry, name, page)
        if binding is None:
            raise ValueError("This participant has no Session in this Extension.")
        if "generation_id" in target and target["generation_id"] != binding.generation_id:
            raise RpcError("session_replaced", "This Session has been replaced. Refresh the page.")
        address = binding.address
        result = {
            "agent_id": address.agent_id,
            "project_id": address.project_id,
            "session_id": address.session_id,
        }
        if not draft and "interaction" not in params and "generation_id" not in params:
            return result
        writable = False
        if requested and operator:
            groups = registry.host_for(identity).temporary_agents
            if groups is not None:
                try:
                    await groups.chat_owner(binding)
                except RunAdmissionBlockedError:
                    pass  # The old conversation is still readable.
                else:
                    writable = True
                _validate_page_context(state.runtime, registry, name, page)
        return {
            **(target if draft else {}),
            **result,
            "group_id": group_id,
            "participant_id": participant_id,
            "generation_id": binding.generation_id,
            "writable": writable,
        }
    except ExtensionOperationError as error:
        raise RpcError(error.code, str(error)) from error
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_open_specialist(state: Any, params: JsonObject) -> JsonObject:
    """Open or recover one page request's operator Session under its declared task profile."""
    from core.settings.agent_defaults import AgentDefaults
    from server.rpc.session_methods import app_chat_model

    _reject_unsupported(
        params, {"name", "page", "profile", "request_id"}, "extensions.page_open_specialist"
    )
    name = _required_string(params, "name")
    profile_id = _required_string(params, "profile")
    request_id = _required_string(params, "request_id")
    if len(request_id) > 128 or not request_id.isascii() or not request_id.isprintable():
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "request_id must be a bounded printable id")
    runtime = state.runtime
    registry = runtime.extensions
    group = f"app-chat:{request_id}"
    try:
        _validate_page_context(runtime, registry, name, params.get("page"))
        identity = ExtensionRegistrationIdentity(name, params["page"]["epoch"])
        profile = registry.current_app_chat_profile(identity, profile_id)
        if profile is None:
            raise ValueError("This Extension does not declare the requested app chat profile")
        if unavailable := profile.unavailable_tool(name, runtime.tools):
            raise ValueError(f"App chat Tool '{unavailable}' is unavailable to this profile")
        host = registry.host_for(identity)
        sessions = runtime.chat_sessions
        binding = await sessions.run_async(
            sessions.temporary_binding_by_participant,
            owner_name=name,
            group_id=group,
            participant_id="operator",
        )
        if binding is None:
            defaults = await _SETTINGS_WORKERS.run(runtime.storage.load_defaults)
            agent_defaults = AgentDefaults.from_dict(defaults.get("agent"))
            model = await app_chat_model(runtime, profile.model or agent_defaults.model)
            config = profile.configuration(model, agent_defaults, host.state_dir)
            await _SETTINGS_WORKERS.run(
                runtime.agent_resolver.require_chat_model_configured, config.model
            )
            _validate_page_context(runtime, registry, name, params["page"])
            binding = await host.temporary_agents.create(group, "operator", config)
        _validate_page_context(runtime, registry, name, params["page"])
        if (
            binding.config.get("app_chat_profile") != profile.id
            or registry.session_capability(binding, runtime.tools) is None
        ):
            raise ValueError(
                "This chat has a different or unavailable profile. Open a new conversation."
            )
        return {
            "agent_id": binding.address.agent_id,
            "session_id": binding.address.session_id,
            "project_id": binding.address.project_id,
            "generation_id": binding.generation_id,
        }
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_history(state: Any, params: JsonObject) -> JsonObject:
    """Project one owner-bound temporary Session history for a registered page."""
    from server.timeline import capture_run_timeline

    _reject_unsupported(
        params,
        {"name", "page", "group_id", "participant_id", "query"},
        "extensions.page_history",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    query = params.get("query", {})
    if not isinstance(query, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "extensions.page_history query must be an object")
    # `child_limit` bounds the delivered steps of each Run, as in `chat.timeline`;
    # the page still reads complete Runs, so it is not part of the History query.
    child_limit = _child_limit(query, "child_limit", "extensions.page_history query.child_limit")
    query = {key: value for key, value in query.items() if key != "child_limit"}
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        host = registry.host_for(identity)
        temporary_agents = host.temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")

        def active_candidates() -> dict[str, Run]:
            if query.get("before"):
                return {}
            return {
                run.id: run
                for run in state.chat_runs.active_runs()
                if (owner := run.execution_owner) is not None
                and (owner.extension, owner.group_id, owner.participant_id)
                == (name, group_id, participant_id)
            }

        while True:
            candidates = active_candidates()
            snapshot = await temporary_agents.inspect(group_id, participant_id, query)
            if active_candidates() == candidates:
                break
        # Only a Run in this canonical participant's History may replace its
        # visible segment; descendants can share an execution owner.
        active_run = next(
            (
                run
                for record in snapshot.runs
                if (run := candidates.get(record["run_id"])) is not None
                and run.execution_owner is not None
                and run.execution_owner.generation_id == snapshot.generation_id
            ),
            None,
        )
        active_snapshot = capture_run_timeline(active_run) if active_run is not None else None
        projection = await _HISTORY_WORKERS.run(
            _temporary_history_projection,
            snapshot,
            state.file_delivery,
            active_snapshot,
            child_limit,
            newest=query.get("before") is None,
        )
        _validate_page_context(state.runtime, registry, name, page)
        return projection
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_timeline_children(state: Any, params: JsonObject) -> JsonObject:
    """Read the steps before a history gap of one participant's owned Run."""
    from server.timeline import timeline_children

    _reject_unsupported(
        params,
        {
            "name",
            "page",
            "group_id",
            "participant_id",
            "run_id",
            "before",
            "history_generation",
            "limit",
        },
        "extensions.page_timeline_children",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    run_id = _required_string(params, "run_id")
    before = _required_string(params, "before")
    generation = _required_string(params, "history_generation")
    limit = _child_limit(params, "limit", "extensions.page_timeline_children limit") or 100
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Ownership names the participant's Session; the read stays inside it.
        record = (await temporary_agents.owned_run(group_id, run_id)).record
        if record.owner.participant_id != participant_id:
            raise ValueError("The history position is unavailable; reload the conversation.")
        result = await timeline_children(
            state, record.address, run_id, before, limit, generation, include_file_urls=True
        )
        _validate_page_context(state.runtime, registry, name, page)
        return result
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_tool_call(state: Any, params: JsonObject) -> JsonObject:
    """Read the complete arguments and result of one Tool row of a participant's Run."""
    from server.timeline import timeline_tool_call

    _reject_unsupported(
        params,
        {
            "name",
            "page",
            "group_id",
            "participant_id",
            "run_id",
            "tool_id",
            "history_generation",
        },
        "extensions.page_tool_call",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    run_id = _required_string(params, "run_id")
    tool_id = _required_string(params, "tool_id")
    generation = _required_string(params, "history_generation")
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Ownership names the participant's Session; the read stays inside it.
        record = (await temporary_agents.owned_run(group_id, run_id)).record
        if record.owner.participant_id != participant_id:
            raise ValueError("The history position is unavailable; reload the conversation.")
        result = await timeline_tool_call(
            state, record.address, run_id, tool_id, generation, include_file_urls=True
        )
        _validate_page_context(state.runtime, registry, name, page)
        return result
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


def _child_limit(params: JsonObject, key: str, label: str) -> int:
    """A number of Run steps from 1 to 200 under ``key``, or 0 when absent."""
    value = params.get(key)
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 200:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{label} must be an integer from 1 to 200")
    return value


def _temporary_history_projection(
    snapshot: Any,
    delivery: Any,
    active_snapshot: JsonObject | None = None,
    child_limit: int = 0,
    *,
    newest: bool,
) -> JsonObject:
    """Use the ordinary client projection while withholding internal Session records."""
    from server.timeline import project_timeline_history

    project_record = windowed_history_message if child_limit else history_message
    messages = [
        {
            **record,
            "history_sequence": snapshot.page.record_sequences[index],
            "history_run_id": snapshot.page.record_run_ids[index],
        }
        for index, message in enumerate(snapshot.page.messages)
        if (record := project_record(message, file_delivery=delivery)) is not None
    ]
    response: JsonObject = {
        "messages": messages,
        "has_more": snapshot.page.has_more,
        "runs": list(snapshot.runs),
        "history_generation": snapshot.generation_id,
        "next_after": snapshot.after_cursor,
        "incremental": snapshot.incremental,
        "has_newer": snapshot.has_newer,
        "session_usage": snapshot.session_usage,
        "run_usage": snapshot.run_usage,
        "context_usage": latest_session_context_usage(list(snapshot.context_messages)),
    }
    if snapshot.page.before_cursor is not None:
        response["next_before"] = snapshot.page.before_cursor
    if active_snapshot is not None:
        response["active_run"] = {
            "run_id": active_snapshot["run_id"],
            "status": active_snapshot["state"]["status"],
            "started_at": active_snapshot["state"]["started_at"],
        }
    projection = project_timeline_history(
        response,
        active_snapshot,
        child_limit or None,
        context_messages=snapshot.context_messages if newest else (),
        file_delivery=delivery,
    )
    # Grant only the files of what the page receives; steps outside a Run's
    # window are granted with the page that loads them.
    projection["file_urls"] = projected_file_urls(
        {"messages": projection["messages"], "items": projection["items"]}, delivery
    )
    return projection


def _validate_page_context(runtime: Any, registry: Any, name: str, page: Any) -> None:
    """Require a page the installed registry's current registration declared.

    Reads only registry memory, so a check and the code after it see the same
    registration without an intervening await.
    """
    if not isinstance(page, dict):
        raise ValueError("page must be an object")
    page_id = page.get("id")
    epoch = page.get("epoch")
    if not isinstance(page_id, str) or not isinstance(epoch, str):
        raise ValueError("page requires id and epoch strings")
    identity = ExtensionRegistrationIdentity(name, epoch)
    if (
        registry is None
        or runtime.extensions is not registry
        or registry.current_page(identity, page_id) is None
    ):
        raise ValueError("Extension page is unavailable; refresh the page")


def _page_projection(registry: Any, delivery: Any) -> list[JsonObject]:
    """Read local page assets and mint capability URLs off the Event Loop."""
    pages = []
    for identity, declaration, entry in registry.page_declarations():
        try:
            page = delivery.open_extension_page(
                extension=identity.name,
                page=declaration.page_id,
                epoch=identity.epoch,
                entry=entry,
            )
        except (ValueError, OSError) as exc:
            # The file can change between the registry scan and URL creation.
            _LOGGER.debug(
                "Skipping unavailable Extension page (extension=%s page=%s): %s",
                identity.name,
                declaration.page_id,
                exc,
            )
            continue
        pages.append(
            {
                "extension": identity.name,
                "page": declaration.page_id,
                "title": declaration.title,
                "icon": declaration.icon,
                "route": f"extension:{identity.name}:{declaration.page_id}",
                "entry_url": page["url"],
                "epoch": identity.epoch,
                "badge": registry.page_badge(identity, declaration.page_id),
                "navigation": declaration.navigation,
                "services": list(declaration.services),
            }
        )
    return pages


async def _extension_requests(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, set(), "extensions.requests")
    registry = state.runtime.extensions
    if registry is None:
        return {"requests": []}
    owners = [
        (record, operations)
        for record in registry.records()
        if record.status == "loaded"
        and (operations := record.declarations.operations) is not None
        and operations.pending_inputs is not None
    ]
    operator = is_operator()
    batches = await asyncio.gather(
        *(operations.list_pending_inputs(operator=operator) for _, operations in owners)
    )
    if state.runtime.extensions is not registry:
        return {"requests": []}
    return {
        "requests": [
            request
            for (record, operations), batch in zip(owners, batches, strict=True)
            if record.declarations.operations is operations
            and operations.pending_inputs is not None
            for request in batch
        ]
    }


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return extension visibility and secret RPC handlers."""

    from server.rpc.extension_presentation import presentation_handlers

    return {
        **presentation_handlers(),
        "extensions.list": _list_extensions,
        "extensions.operation": _extension_operation,
        "extensions.page_history": _extension_page_history,
        "extensions.page_session": _extension_page_session,
        "extensions.page_session_draft": _extension_page_session_draft,
        "extensions.page_open_specialist": serialized_mutation(
            _extension_page_open_specialist, lock_attribute="_settings_mutation_lock"
        ),
        "extensions.page_run": _extension_page_run,
        "extensions.page_timeline_children": _extension_page_timeline_children,
        "extensions.page_tool_call": _extension_page_tool_call,
        "extensions.page_cancel_tool": _extension_page_cancel_tool,
        "extensions.pages": _extension_pages,
        "extensions.requests": _extension_requests,
        "extensions.reload": _reload_extensions,
        "extensions.set_secret": serialized_mutation(
            _set_extension_secret, lock_attribute="_settings_mutation_lock"
        ),
    }
