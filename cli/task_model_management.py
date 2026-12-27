"""Task-model binding management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from cli._pagination import list_result
from cli._recovery import format_command, target_options
from cli.config_management import parse_setting_value
from cli.formatting import bool_text as _bool_text
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.config_validation import JsonConfigValidationError


def task_model_list(instance: ServerInstance) -> CommandResult:
    """Return formatted task-model bindings from `task_model.settings` RPC."""

    payload = _rpc_call(instance, "task_model.settings", {})
    if not payload.ok:
        return payload.to_command_result()
    model_tasks = payload.data.get("model_tasks")
    if not isinstance(model_tasks, dict):
        return CommandResult(
            ok=False, message="RPC result missing model_tasks object", instance=instance
        )
    return list_result(
        instance,
        sorted(model_tasks.items()),
        lambda page: _format_binding_rows(dict(page)),
        project=lambda page: {"model_tasks": dict(page)},
    )


def task_model_status(instance: ServerInstance, task_type: str) -> CommandResult:
    """Return one task type's configured/usable state from `task_model.status`."""

    payload = _rpc_call(instance, "task_model.status", {"task_type": task_type})
    if not payload.ok:
        return payload.to_command_result()
    configured = _bool_text(payload.data.get("configured"))
    usable = _bool_text(payload.data.get("usable"))
    return CommandResult(
        data={"task_type": task_type, **public_fields(payload.data, "configured", "usable")},
        ok=True,
        message=f"task-model {task_type}: configured={configured} usable={usable}",
        instance=instance,
    )


def task_model_targets(instance: ServerInstance, task_type: str) -> CommandResult:
    """Return formatted target rows from `task_model.list_targets` RPC."""

    payload = _rpc_call(instance, "task_model.list_targets", {"task_type": task_type})
    if not payload.ok:
        return payload.to_command_result()
    targets = payload.data.get("targets")
    if not isinstance(targets, list):
        return CommandResult(ok=False, message="RPC result missing targets list", instance=instance)
    return list_result(
        instance, targets, lambda page: _format_target_rows(task_type, page), key="targets"
    )


def task_model_local_setup(instance: ServerInstance, action: str, target: str) -> CommandResult:
    """Show the reached engine installation state, including progress of a background job."""
    payload = _rpc_call(instance, f"task_model.local_setup_{action}", {"target": target})
    if not payload.ok:
        return payload.to_command_result()
    state = payload.data.get("state")
    if state not in ("missing", "installing", "ready", "failed", "restart_required"):
        return CommandResult(
            ok=False,
            message="The server did not return a recognized installation state.",
            instance=instance,
        )
    lines = [f"{inline_text(target)}: installation {state}"]
    for key in ("phase", "error"):
        if payload.data.get(key):
            lines.append(f"{key}: {inline_text(payload.data[key])}")
    progress = payload.data.get("progress")
    if state == "installing":
        if isinstance(progress, Mapping):
            lines.append(
                f"downloaded: {inline_text(progress.get('completed'))} of "
                f"{inline_text(progress.get('total'))} bytes"
            )
        command = format_command(
            ("vbot", "task-model", "local", "status", target, *target_options(instance))
        )
        lines.append(f"Next: {command}")
    elif state == "restart_required":
        lines.append("Restart the server to finish activating this engine.")
    if action == "cancel" and state == "missing":
        lines.append("No installation is running. Downloaded files are kept.")
    return CommandResult(
        data={
            "target": target,
            **public_fields(payload.data, "state", "phase", "error", "restart_available"),
            **(
                {"progress": public_fields(progress, "completed", "total")}
                if isinstance(progress, Mapping)
                else {}
            ),
        },
        ok=action == "status" or state != "failed",
        message="\n".join(lines),
        instance=instance,
        attention=(f"Installation {state}",)
        if state in ("failed", "installing", "restart_required")
        else (),
    )


def task_model_local_memory(
    instance: ServerInstance, *, unload: str | None = None
) -> CommandResult:
    """Show which engines occupy server memory and whether an unload took effect."""
    payload = (
        _rpc_call(instance, "task_model.local_memory_status", {})
        if unload is None
        else _rpc_call(instance, "task_model.local_unload", {"target": unload})
    )
    if not payload.ok:
        return payload.to_command_result()
    models = payload.data.get("models")
    if not isinstance(models, list):
        return CommandResult(
            ok=False,
            message="The server did not return local Model memory usage.",
            instance=instance,
        )
    if unload is not None:
        model = next(
            (row for row in models if isinstance(row, Mapping) and row.get("target") == unload),
            None,
        )
        released = payload.data.get("released")
        if (
            model is None
            or not isinstance(model.get("loaded"), bool)
            or not isinstance(model.get("busy"), bool)
            or not isinstance(released, bool)
        ):
            return CommandResult(
                ok=False,
                message=f"The server did not confirm the unload state for {inline_text(unload)}.",
                instance=instance,
            )
        if model["busy"]:
            state = (
                "released but busy again" if released else "not unloaded because the Model is busy"
            )
            state += ". Retry the unload when the Model is idle"
        elif model["loaded"]:
            state = "still loaded"
        else:
            state = "released from memory" if released else "already unloaded"
        return CommandResult(
            data={
                "model": public_fields(model, "target", "loaded", "busy"),
                "released": released,
            },
            ok=not model["busy"] and not model["loaded"],
            message=f"{inline_text(unload)}: {state}.",
            instance=instance,
        )
    lines = [f"{len(models)} local Models on the server:"]
    for row in models:
        if isinstance(row, Mapping):
            lines.append(
                record_fields(
                    [
                        f"- {inline_text(row.get('target'))}",
                        f"loaded={_bool_text(row.get('loaded'))}",
                        f"busy={_bool_text(row.get('busy'))}",
                    ]
                )
            )
    return CommandResult(
        data={
            "models": [
                public_fields(row, "target", "busy", "loaded")
                for row in models
                if isinstance(row, Mapping)
            ]
        },
        ok=True,
        message="\n".join(lines),
        instance=instance,
    )


def task_model_options(
    instance: ServerInstance, task_type: str, target: str | None
) -> CommandResult:
    """Return one target's option schema from `task_model.options` RPC."""

    params = {"task_type": task_type}
    if target is not None:
        params["target"] = target
    payload = _rpc_call(instance, "task_model.options", params)
    if not payload.ok:
        return payload.to_command_result()
    schema = payload.data.get("schema")
    if not isinstance(schema, dict) or not isinstance(schema.get("fields"), list):
        return CommandResult(ok=False, message="RPC result missing schema", instance=instance)

    def project(page: list[Any]) -> dict[str, Any]:
        return {**schema, "fields": page}

    return list_result(
        instance,
        schema["fields"],
        lambda page: json.dumps(project(page), indent=2, ensure_ascii=False, sort_keys=True),
        project=project,
        json_text=True,
    )


def task_model_set(
    instance: ServerInstance,
    task_type: str,
    target: str,
    options_json: str | None,
    option_pairs: Sequence[Sequence[str]] = (),
) -> CommandResult:
    """Bind a task type to a target via `task_model.update` RPC."""

    binding: dict[str, Any] = {"target": target}
    if options_json is not None:
        options = _option_json(instance, options_json, allow_text=False)
        if isinstance(options, CommandResult):
            return options
        if not isinstance(options, dict):
            return CommandResult(
                ok=False, message="--options must be a JSON object", instance=instance, refused=True
            )
        binding["options"] = options
    elif option_pairs:
        options = {}
        field_types = _option_field_types(instance, task_type, target)
        if isinstance(field_types, CommandResult):
            return field_types
        for pair in option_pairs:
            name, raw_value = pair
            if name in options:
                return _duplicate_option(instance, name)
            value = _option_value(instance, field_types.get(name), raw_value)
            if isinstance(value, CommandResult):
                return value
            options[name] = value
        binding["options"] = options

    payload = _rpc_call(instance, "task_model.update", {"model_tasks": {task_type: binding}})
    if not payload.ok:
        return payload.to_command_result()
    return _saved_binding_result(instance, payload.data, task_type)


def task_model_set_option(
    instance: ServerInstance,
    task_type: str,
    name: str,
    raw_value: str,
) -> CommandResult:
    """Set one option on the current binding without replacing sibling options."""

    field_types = _option_field_types(instance, task_type, None)
    if isinstance(field_types, CommandResult):
        return field_types
    value = _option_value(instance, field_types.get(name), raw_value)
    if isinstance(value, CommandResult):
        return value
    return _patch_task_model_options(instance, task_type, set_values={name: value})


def task_model_unset_option(
    instance: ServerInstance,
    task_type: str,
    name: str,
) -> CommandResult:
    """Remove one option from the current binding without replacing sibling options."""

    return _patch_task_model_options(instance, task_type, unset_names=[name])


_BOOLEAN_WORDS = {
    "true": True,
    "yes": True,
    "on": True,
    "1": True,
    "false": False,
    "no": False,
    "off": False,
    "0": False,
}


def _option_field_types(
    instance: ServerInstance, task_type: str, target: str | None
) -> dict[str, str] | CommandResult:
    """Return each option's declared field type for *target* (default: the bound one).

    A failed read stops the mutation instead of guessing the requested value's type.
    """

    params = {"task_type": task_type}
    if target is not None:
        params["target"] = target
    payload = _rpc_call(instance, "task_model.options", params)
    if not payload.ok:
        return payload.to_command_result()
    schema = payload.data.get("schema")
    fields = schema.get("fields") if isinstance(schema, Mapping) else None
    if not isinstance(fields, list):
        return CommandResult(
            ok=False,
            message=(
                "The server response did not include Task Model option types. Nothing was changed."
            ),
            instance=instance,
        )
    return {
        field["name"]: field["type"]
        for field in fields
        if isinstance(field, Mapping)
        and isinstance(field.get("name"), str)
        and isinstance(field.get("type"), str)
    }


def _duplicate_option(instance: ServerInstance, name: str) -> CommandResult:
    return CommandResult(
        ok=False,
        message=f"Duplicate option {name!r}. Nothing was changed. Specify each option only once.",
        instance=instance,
        refused=True,
    )


def _option_json(instance: ServerInstance, raw: str, *, allow_text: bool) -> Any:
    try:
        return parse_setting_value(raw, allow_text=allow_text)
    except JsonConfigValidationError as exc:
        return _duplicate_option(instance, exc.diagnostics[0].path)
    except (ValueError, RecursionError) as exc:
        source = "Option value" if allow_text else "--options"
        return CommandResult(
            ok=False,
            message=f"{source} is not valid JSON: {exc}",
            instance=instance,
            refused=True,
        )


def _option_value(instance: ServerInstance, field_type: str | None, raw_value: str) -> Any:
    """Read a CLI option value as the type its Settings field declares.

    Choice and text fields keep the text as written, so a duration choice
    ``"8"`` stays text; numbers, switches and JSON fields are parsed. A value
    that does not parse is sent as written, and the server names the problem.
    """

    if field_type in {"text", "textarea", "select"}:
        return raw_value
    if field_type == "boolean":
        return _BOOLEAN_WORDS.get(raw_value.strip().lower(), raw_value)
    return _option_json(instance, raw_value, allow_text=True)


def _patch_task_model_options(
    instance: ServerInstance,
    task_type: str,
    *,
    set_values: dict[str, Any] | None = None,
    unset_names: list[str] | None = None,
) -> CommandResult:
    params: dict[str, Any] = {"task_type": task_type}
    if set_values:
        params["set"] = set_values
    if unset_names:
        params["unset"] = unset_names
    payload = _rpc_call(instance, "task_model.patch_options", params)
    if not payload.ok:
        return payload.to_command_result()
    return _saved_binding_result(instance, payload.data, task_type)


def _saved_binding_result(
    instance: ServerInstance,
    payload: Mapping[str, Any],
    task_type: str,
) -> CommandResult:
    model_tasks = payload.get("model_tasks")
    if not isinstance(model_tasks, dict) or task_type not in model_tasks:
        return CommandResult(
            ok=False,
            message="RPC result missing saved task-model binding",
            instance=instance,
        )
    return CommandResult(
        data={"task_type": task_type, "binding": model_tasks[task_type]},
        ok=True,
        message=_format_binding_row(task_type, model_tasks[task_type]).removeprefix("- "),
        instance=instance,
    )


def task_model_clear(instance: ServerInstance, task_type: str) -> CommandResult:
    """Remove one task-type binding via `task_model.update` RPC."""

    params = {"model_tasks": {task_type: {"target": ""}}}
    payload = _rpc_call(instance, "task_model.update", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"task_type": task_type, "cleared": True},
        ok=True,
        message=f"cleared {task_type} binding",
        instance=instance,
    )


def _format_binding_rows(model_tasks: dict[str, Any]) -> str:
    if not model_tasks:
        return "no task-model bindings configured"

    lines = ["task-model bindings:"]
    for task_type in sorted(model_tasks):
        lines.append(_format_binding_row(task_type, model_tasks[task_type]))
    return "\n".join(lines)


def _format_binding_row(task_type: str, binding: object) -> str:
    if not isinstance(binding, dict):
        return f"- {task_type}: invalid binding entry"

    fields = [f"- {inline_text(task_type)}:", *_binding_fields(binding)]
    fallbacks = binding.get("fallbacks")
    if isinstance(fallbacks, list):
        for index, fallback in enumerate(fallbacks, 1):
            prefix = f"fallback[{index}]"
            if isinstance(fallback, dict):
                fields.extend(_binding_fields(fallback, prefix + "."))
            else:
                fields.append(f"{prefix}=invalid binding entry")
    return record_fields(fields)


def _binding_fields(binding: dict[str, Any], prefix: str = "") -> list[str]:
    target = inline_text(_string_or_default(binding.get("target"), "?"))
    options = binding.get("options")
    options_text = (
        inline_text(json.dumps(options, ensure_ascii=False, sort_keys=True))
        if isinstance(options, dict) and options
        else "{}"
    )
    return [f"{prefix}target={target}", f"{prefix}options={options_text}"]


def _format_target_rows(task_type: str, targets: Sequence[object]) -> str:
    if not targets:
        return f"no targets available for {task_type}"

    lines = [f"targets for {task_type}:"]
    for target in targets:
        lines.append(_format_target_row(target))
    return "\n".join(lines)


def _format_target_row(target: object) -> str:
    if not isinstance(target, dict):
        return "- invalid target entry"

    target_id = _string_or_default(target.get("id"), "?")
    kind = _string_or_default(target.get("kind"), "?")
    label = _string_or_default(target.get("label"), "?")
    usable = "yes" if target.get("usable") else "no"
    return record_fields(
        [f"- id={target_id}", f"kind={kind}", f"label={label}", f"usable={usable}"]
    )
