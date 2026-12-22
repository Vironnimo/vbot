"""Model management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cli._pagination import list_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance


def model_list(
    instance: ServerInstance,
    filters: Mapping[str, Any] | None = None,
) -> CommandResult:
    """List available models via `model.list` RPC."""

    params = dict(filters or {})
    filtered = any(key != "sort" for key in params)
    if any(
        params.get(key)
        for key in ("min_context_window", "capabilities", "tasks", "input_modalities")
    ):
        params["include_connection_matches"] = True
    payload = _rpc_call(instance, "model.list", params)
    if not payload.ok:
        return payload.to_command_result()
    models = payload.data.get("models")
    if not isinstance(models, list):
        return CommandResult(ok=False, message="RPC result missing models list", instance=instance)

    def render(page: list[Any]) -> str:
        if payload.data.get("sort") == "usage" and page:
            return _format_models_by_usage(page, payload.data.get("usage_days"), models)
        message = _format_model_rows(page, filtered=filtered)
        if payload.data.get("usage_unavailable") and page:
            message = (
                "Note: Usage could not be read right now, so the Models are in name order.\n"
                + message
            )
        return message

    context = {
        k: payload.data[k] for k in ("sort", "usage_days", "usage_unavailable") if k in payload.data
    }
    return list_result(instance, models, render, project=lambda page: {**context, "models": page})


def model_show(instance: ServerInstance, model: str) -> CommandResult:
    """Show the complete public Model projection from `model.get`."""

    payload = _rpc_call(instance, "model.get", {"model": model})
    if not payload.ok:
        return payload.to_command_result()
    model_data = payload.data.get("model")
    if not isinstance(model_data, dict):
        return CommandResult(
            ok=False,
            message=f"RPC result missing Model data: {model}",
            instance=instance,
        )
    return CommandResult(
        data={"model": model_data},
        ok=True,
        message=json.dumps(model_data, indent=2, ensure_ascii=False, sort_keys=True),
        instance=instance,
    )


def model_forget_wire_facts(
    instance: ServerInstance, model: str, connection: str | None = None
) -> CommandResult:
    """Drop what live traffic taught vBot about a Provider's or one Model's wire."""

    params: dict[str, Any] = {"model": model}
    if connection is not None:
        params["connection"] = connection
    payload = _rpc_call(instance, "model.forget_wire_facts", params)
    if not payload.ok:
        return payload.to_command_result()
    forgotten = payload.data.get("forgotten")
    count = forgotten if isinstance(forgotten, int) else 0
    scope = model if connection is None else f"{model} on {connection}"
    message = (
        f"forgot learned wire facts of {count} Model target(s) for {scope}"
        if count
        else f"no learned wire facts for {scope}"
    )
    return CommandResult(
        data={**params, "forgotten": count}, ok=True, message=message, instance=instance
    )


def model_favorites(
    instance: ServerInstance, model: str | None = None, *, favorite: bool = True
) -> CommandResult:
    """Read favorites or change one Model id without replacing other favorites."""
    if model is None:
        payload = _rpc_call(instance, "model.favorites", {})
    else:
        model = model.partition("::")[0].strip()
        payload = _rpc_call(instance, "model.set_favorite", {"model": model, "favorite": favorite})
    if not payload.ok:
        return payload.to_command_result()
    ids = payload.data.get("models")
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        return CommandResult(
            ok=False,
            message="The server did not return the saved favorite Models.",
            instance=instance,
        )
    if model is not None:
        if (model in ids) != favorite:
            return CommandResult(
                ok=False,
                message=f"The saved favorites do not match the request for {inline_text(model)}.",
                instance=instance,
            )
        state = "is a favorite" if favorite else "is outside the favorites"
        message = f"{inline_text(model)} {state} across all Connections."
    else:
        return list_result(
            instance,
            ids,
            lambda page: "\n".join(
                [
                    f"{len(ids)} favorite Models in saved order.",
                    *(f"- {inline_text(item)}" for item in page),
                ]
            ),
            key="models",
        )
    return CommandResult(
        data={"model": model, "favorite": favorite, "models": ids},
        ok=True,
        message=message,
        instance=instance,
    )


def model_refresh(
    instance: ServerInstance,
    provider_id: str | None = None,
    *,
    target: str | None = None,
    expected_resources_dir: Path | None = None,
) -> CommandResult:
    """Refresh model database via `model.refresh_db` RPC."""

    params: dict[str, Any] = {}
    if provider_id is not None:
        params["provider_id"] = provider_id
    if target is not None:
        params["target"] = target
    if expected_resources_dir is not None:
        params["expected_resources_dir"] = str(expected_resources_dir.resolve())
    payload = _rpc_call(instance, "model.refresh_db", params)
    if not payload.ok:
        return payload.to_command_result()
    errors = payload.data.get("errors")
    invalid_count = payload.data.get("invalid_entry_count")
    warnings: tuple[str, ...] = ()
    if type(invalid_count) is int and invalid_count > 0:
        noun = "entry" if invalid_count == 1 else "entries"
        warnings = (
            f"Ignored {invalid_count} invalid catalog {noun}. See the server log for details.",
        )
    return CommandResult(
        data={
            **public_fields(
                payload.data, "provider_id", "model_count", "refreshed_count", "invalid_entry_count"
            ),
            "errors": [
                public_fields(entry, "provider_id", "connection_id", "message", "error")
                for entry in (errors if isinstance(errors, list) else [])
                if isinstance(entry, Mapping)
            ],
        },
        ok=not errors,
        attention=warnings,
        message=_format_refresh_result(instance, payload.data, provider_id, warnings, target),
        instance=instance,
    )


def _format_model_rows(models: Sequence[object], *, filtered: bool) -> str:
    if not models:
        return "no usable models match these filters" if filtered else "no models available"

    lines = ["models:", *_connection_notes(models)]
    for model in models:
        lines.append(_format_model_row(model))
    return "\n".join(lines)


# Headings of the usage groups `model.list` returns with sort "usage"; {days} is its window.
_USAGE_GROUP_HEADINGS = (
    ("used", "Used in the last {days} days, most requests first:"),
    ("provider_used", "Not used in that time, from the Providers used:"),
    ("other", "Other Models:"),
)


def _connection_notes(models: Sequence[object]) -> list[str]:
    entries = [model for model in models if isinstance(model, dict)]
    if any(model.get("matched_id") for model in entries):
        return [
            "Use the full id ending in ::<connection> to select the listed Connection. "
            "Rows marked “alternative connection” use a different route from your preferred "
            "Connection."
        ]
    if any(model.get("preferred_id", model.get("id")) != model.get("id") for model in entries):
        return [
            "Note: An id ending in ::<connection> keeps requests on the Connection used so far; "
            "the id without it can resolve to another Connection."
        ]
    return []


def _format_models_by_usage(
    models: Sequence[object], days: object, catalog: Sequence[object]
) -> str:
    entries = [model for model in models if isinstance(model, dict)]
    summary = f"{len(catalog)} usable Models"
    if any(isinstance(model, dict) and model.get("matched_id") for model in catalog):
        count = len({_string_or_default(m.get("id"), "?") for m in catalog if isinstance(m, dict)})
        summary = "1 usable Model" if count == 1 else f"{count} usable Models"
    if all(
        _usage(model).get("group", "other") == "other"
        for model in catalog
        if isinstance(model, dict)
    ):
        return "\n".join(
            [
                f"{summary} in name order; none was used in the last {days} days.",
                *_connection_notes(entries),
                *(_format_model_row(model) for model in models),
            ]
        )
    lines = [
        f"{summary}, ordered by use in the last {days} days.",
        *_connection_notes(entries),
    ]
    for group, heading in _USAGE_GROUP_HEADINGS:
        rows = [model for model in entries if _usage(model).get("group", "other") == group]
        if rows:
            lines.append(heading.format(days=days))
            lines.extend(_format_model_row(model) for model in rows)
    return "\n".join(lines)


def _usage(model: Mapping[str, Any]) -> Mapping[str, Any]:
    usage = model.get("usage")
    return usage if isinstance(usage, Mapping) else {}


def _format_model_row(model: object) -> str:
    if not isinstance(model, dict):
        return "- invalid model entry"

    matched_id = model.get("matched_id")
    model_id = _string_or_default(matched_id or model.get("preferred_id", model.get("id")), "?")
    name = _string_or_default(model.get("name"), "?")
    context_window = _stringify_or_default(
        model.get("effective_context_window", model.get("context_window")), "?"
    )
    fields = [f"- id: {model_id}"]
    if matched_id:
        label = _string_or_default(model.get("connection_label"), model_id.rpartition("::")[2])
        fields.append(f"alternative connection: {inline_text(label)}")
    fields.extend([f"name: {name}", f"context_window: {context_window}"])
    calls = _usage(model).get("calls")
    if isinstance(calls, int) and calls:
        routes = _usage(model).get("routes")
        via = (
            ", ".join(
                f"{route.get('connection_id')} {route.get('calls')}"
                for route in routes
                if isinstance(route, Mapping)
            )
            if isinstance(routes, list)
            else ""
        )
        scope = "model requests" if matched_id else "requests"
        fields.append(f"{scope}: {calls}" + (f" ({via})" if via else ""))
    if "reachable" in model:
        fields.append(f"reachable: {'yes' if model.get('reachable') else 'no'}")
    capabilities = _capability_names(model.get("capabilities"))
    if capabilities:
        fields.append(f"capabilities: {','.join(capabilities)}")
    tasks = _string_items(model.get("capabilities"), "task_types")
    if tasks:
        fields.append(f"tasks: {','.join(tasks)}")
    return record_fields(fields, separator="  ")


def _capability_names(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    names = [name for name in ("vision", "tools", "json_mode") if value.get(name) is True]
    reasoning = value.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("supported") is True:
        names.append("reasoning")
    return names


def _string_items(value: object, key: str) -> list[str]:
    if not isinstance(value, dict):
        return []
    items = value.get(key)
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, str) and item]


def _format_refresh_result(
    instance: ServerInstance,
    data: Mapping[str, Any],
    provider_id: str | None,
    warnings: tuple[str, ...],
    target: str | None,
) -> str:
    if provider_id is not None:
        subject = _string_or_default(data.get("provider_id"), provider_id)
    else:
        subject = f"{data.get('refreshed_count', '?')} providers"
    lines = [
        f"refreshed {inline_text(subject)} ({inline_text(data.get('model_count', '?'))} models)"
    ]
    lines.extend(f"Note: {warning}" for warning in warnings)
    errors = data.get("errors")
    if not isinstance(errors, list) or not errors:
        return "\n".join(lines)

    lines.append(f"refresh incomplete: {len(errors)} failed")
    options = target_options(instance)
    for entry in errors:
        failure = entry if isinstance(entry, Mapping) else {}
        label = failure.get("connection_id") or failure.get("provider_id") or provider_id
        detail = failure.get("error") or failure.get("message") or "discovery failed"
        lines.append(f"  {inline_text(label or 'unknown')}: {inline_text(detail)}")
        if isinstance(label, str) and label and inline_text(label) == label:
            command = format_command(("vbot", "provider", "status", label, *options))
            lines.append(f"  Inspect: {command}")
    lines.append("Saved credentials need not be written again.")
    if target == "system":
        lines.append("After correcting the errors, repeat the same system catalog refresh.")
    else:
        selection = (provider_id,) if provider_id is not None else ()
        retry = format_command(("vbot", "model", "refresh", *selection, *options))
        lines.append(f"After correcting the errors, retry: {retry}")
    return "\n".join(lines)


def _stringify_or_default(value: object, default: str) -> str:
    if value is None:
        return default
    return str(value)
