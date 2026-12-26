"""List and edit Custom Provider definitions with revision-checked saves."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from cli._pagination import list_result
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance


def _public_custom_provider(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    return public_fields(
        row,
        "id",
        "name",
        "auth",
        "adapter",
        "base_url",
        "models_endpoint",
        "models",
        "defaults",
        "wire",
        "revision",
        "connection_id",
        "credentials_configured",
        "usable",
        "model_count",
    )


def provider_custom_list(instance: ServerInstance) -> CommandResult:
    """List Settings-owned Custom Providers."""

    payload = _rpc_call(instance, "provider.custom_list", {})
    if not payload.ok:
        return payload.to_command_result()
    providers = payload.data.get("providers")
    if not isinstance(providers, list):
        return CommandResult(
            ok=False,
            message="RPC result missing providers list",
            instance=instance,
        )
    return list_result(
        instance,
        providers,
        _format_custom_providers,
        project=lambda page: {"providers": [_public_custom_provider(row) for row in page]},
    )


def _format_custom_providers(providers: list[Any]) -> str:
    if not providers:
        return "no Custom Providers configured"
    lines = ["Custom Providers:"]
    for provider in providers:
        if not isinstance(provider, Mapping):
            continue
        provider_id = _string_or_default(provider.get("id"), "?")
        name = _string_or_default(provider.get("name"), provider_id)
        auth = _string_or_default(provider.get("auth"), "?")
        base_url = _string_or_default(provider.get("base_url"), "?")
        model_count = provider.get("model_count")
        count = model_count if isinstance(model_count, int) else "?"
        configured = "yes" if provider.get("credentials_configured") else "no"
        lines.append(
            f"- id: {provider_id}  name: {name}  auth: {auth}  "
            f"configured: {configured}  models: {count}  endpoint: {base_url}"
        )
    return "\n".join(lines)


def _custom_definitions(instance: ServerInstance) -> dict[str, Mapping[str, Any]] | CommandResult:
    listing = _rpc_call(instance, "provider.custom_list", {})
    if not listing.ok:
        return listing.to_command_result()
    providers = listing.data.get("providers")
    if not isinstance(providers, list) or any(
        not isinstance(item, Mapping) or not isinstance(item.get("id"), str) for item in providers
    ):
        return CommandResult(
            ok=False,
            message="The Custom Provider definitions are unavailable. Nothing was changed.",
            instance=instance,
        )
    return {item["id"]: item for item in providers}


def provider_custom_show(instance: ServerInstance, provider_id: str) -> CommandResult:
    definitions = _custom_definitions(instance)
    if isinstance(definitions, CommandResult):
        return definitions
    if provider_id not in definitions:
        available = ", ".join(inline_text(key) for key in definitions) or "none"
        return CommandResult(
            ok=False,
            message=f"Unknown Custom Provider {inline_text(provider_id)}. Known ids: {available}",
            instance=instance,
        )
    return CommandResult(
        data={"provider": _public_custom_provider(definitions[provider_id])},
        ok=True,
        message=json.dumps(definitions[provider_id], sort_keys=True, indent=2),
        instance=instance,
    )


def provider_custom_save(
    instance: ServerInstance,
    provider_id: str,
    *,
    name: str,
    adapter: str,
    base_url: str,
    auth: str,
    api_key: str | None = None,
    models_endpoint: str | None = None,
    model_ids: Sequence[str] = (),
    models: Mapping[str, Any] | None = None,
    defaults: Mapping[str, Any] | None = None,
    revision: str | None = None,
    wire: Mapping[str, Any] | None = None,
    clear_wire: bool = False,
) -> CommandResult:
    """Create or replace one Custom Provider through RPC.

    The command-line options replace the record's endpoint, authentication,
    discovery path and Model list. Omitted defaults and wire settings survive
    an edit, as do the saved facts of retained Models named with --model.
    """

    definitions = _custom_definitions(instance)
    if isinstance(definitions, CommandResult):
        return definitions
    stored = definitions.get(provider_id, {})
    stored_models = stored.get("models")
    if not isinstance(stored_models, Mapping):
        stored_models = {}

    provider: dict[str, Any] = {
        "id": provider_id,
        "name": name,
        "adapter": adapter,
        "base_url": base_url,
        "auth": auth,
        "models": dict(models)
        if models is not None
        else {
            model_id: dict(stored_models[model_id])
            if isinstance(stored_models.get(model_id), Mapping)
            else {"name": model_id, "capabilities": {}}
            for model_id in model_ids
        },
    }
    if models_endpoint is not None:
        provider["models_endpoint"] = models_endpoint
    if defaults is not None:
        provider["defaults"] = dict(defaults)
    elif isinstance(stored.get("defaults"), Mapping) and stored["defaults"]:
        provider["defaults"] = dict(stored["defaults"])
    if wire is not None:
        provider["wire"] = dict(wire)
    elif not clear_wire and isinstance(stored.get("wire"), Mapping):
        provider["wire"] = dict(stored["wire"])
    params: dict[str, Any] = {"provider": provider}
    if revision is not None:
        params["expected_revision"] = revision
    elif provider_id not in definitions:
        params["expected_revision"] = "absent"
    elif isinstance(stored.get("revision"), str):
        # Refuse the save if another writer changed the record after the listing.
        params["expected_revision"] = stored["revision"]
    else:
        return CommandResult(
            ok=False,
            message="Missing saved Custom Provider revision. Nothing was changed.",
            instance=instance,
        )
    if api_key is not None:
        params["api_key"] = api_key

    payload = _rpc_call(instance, "provider.custom_save", params)
    if not payload.ok:
        return payload.to_command_result()
    result = payload.data.get("provider")
    if not isinstance(result, Mapping):
        return CommandResult(
            ok=False,
            message="RPC result missing provider",
            instance=instance,
        )
    saved_id = _string_or_default(result.get("id"), provider_id)
    count = result.get("model_count")
    model_count = count if isinstance(count, int) else len(provider["models"])
    usable = "usable" if result.get("usable") else "not usable"
    return CommandResult(
        data={"provider": _public_custom_provider(result)},
        ok=True,
        message=f"saved Custom Provider {saved_id} ({model_count} models, {usable})",
        instance=instance,
    )


def provider_custom_delete(
    instance: ServerInstance,
    provider_id: str,
) -> CommandResult:
    """Delete one Custom Provider through RPC."""

    payload = _rpc_call(
        instance,
        "provider.custom_delete",
        {"provider_id": provider_id},
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"provider_id": provider_id, "deleted": True},
        ok=True,
        message=f"deleted Custom Provider {provider_id}",
        instance=instance,
    )
