"""Extension operation dispatch, pending requests, credentials and handler registration."""

from __future__ import annotations

import asyncio
from typing import Any

from core.extensions import SettingsFieldDeclaration
from core.extensions.operations import ExtensionOperationError
from core.utils.logging import get_logger
from server.events import RESOURCE_KIND_DATA_STORE
from server.rpc._extension_catalog import (
    _SETTINGS_WORKERS,
    _list_extensions,
    _reload_extensions,
)
from server.rpc._extension_catalog import PAGE_CATALOG_WORKERS as PAGE_CATALOG_WORKERS
from server.rpc._extension_catalog import _extensions_payload as _extensions_payload
from server.rpc._extension_pages import (
    _extension_page_cancel_tool,
    _extension_page_history,
    _extension_page_open_specialist,
    _extension_page_run,
    _extension_page_session,
    _extension_page_session_draft,
    _extension_page_timeline_children,
    _extension_page_tool_call,
    _extension_pages,
    _validate_page_context,
)
from server.rpc._extension_pages import _page_projection as _page_projection
from server.rpc._mutations import serialized_mutation
from server.rpc._session_execution import is_ssh_operator as is_operator
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import (
    _optional_bool,
    _reject_unsupported,
    _required_string,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.extensions")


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
