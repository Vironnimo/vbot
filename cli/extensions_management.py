"""Extension visibility, enable/disable, and reload RPC commands for the vBot CLI.

`list` reads `extensions.list`; `reload` drives `extensions.reload` (a full,
restart-equivalent rebuild of the whole extension layer from disk); `enable` /
`disable` rewrite the full-replace `extensions` section through `settings.update`,
based on the section they read, and `set` writes its one config field through
`settings.patch`. Every change applies **live** without a restart: disabling
deactivates the extension immediately (hooks off, tools gone, shutdown fired), and
enabling rebuilds the layer so newly-loaded code takes effect at once.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from difflib import get_close_matches
from typing import Any

from cli._input import _read_stdin_utf8, _read_text_file, document_file_review
from cli._pagination import list_result
from cli._recovery import suggest_options
from cli.formatting import bool_text, inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_INTEGER_RE = re.compile(r"[+-]?\d+")
_RELOAD_STATUSES = ("loaded", "failed", "disabled", "overridden")
# A write based on the section it read is refused when another writer changed that
# section meanwhile; each attempt reads it again. A few attempts outlast an ordinary
# burst of concurrent edits without retrying indefinitely.
_SETTINGS_WRITE_ATTEMPTS = 3
_SETTINGS_CONFLICT = "settings_conflict"
_INCOMPLETE = (
    "Extension discovery is incomplete. Check access to the Extension directories on the server, "
    "then run vbot extensions reload on the same server."
)


def extensions_list(instance: ServerInstance) -> CommandResult:
    """Return formatted extension catalog output from `extensions.list` RPC."""

    catalog = _load_extensions(instance)
    if isinstance(catalog, CommandResult):
        return catalog
    extensions, incomplete = catalog
    result = list_result(
        instance,
        extensions,
        _format_extension_rows,
        incomplete_notice=_INCOMPLETE if incomplete else None,
        project=lambda page: {
            "extensions": [_public_extension(row) for row in page],
            **({"incomplete": True} if incomplete else {}),
        },
    )
    if any(isinstance(item, dict) and item.get("status") == "failed" for item in extensions):
        return replace(
            result,
            attention=(*result.attention, "Some Extensions failed to load; see their diagnostics"),
        )
    return result


def extensions_reload(instance: ServerInstance) -> CommandResult:
    """Rebuild the whole extension layer live via `extensions.reload`.

    Prints one summary line with all four status counts, one line per failed
    extension, and a pointer at `vbot extensions list` when anything failed.
    """

    catalog = _load_extensions(instance, reload=True)
    if isinstance(catalog, CommandResult):
        return catalog
    extensions, incomplete = catalog
    return CommandResult(
        data={
            "extensions": [_public_extension(ext) for ext in extensions],
            **({"incomplete": True} if incomplete else {}),
        },
        ok=not incomplete
        and not any(isinstance(ext, dict) and ext.get("status") == "failed" for ext in extensions),
        message=_format_reload_summary(extensions) + (f"\n{_INCOMPLETE}" if incomplete else ""),
        instance=instance,
    )


def _format_reload_summary(extensions: Sequence[Any]) -> str:
    counts = dict.fromkeys(_RELOAD_STATUSES, 0)
    for extension in extensions:
        if isinstance(extension, dict) and extension.get("status") in counts:
            counts[extension["status"]] += 1
    summary = ", ".join(f"{counts[status]} {status}" for status in _RELOAD_STATUSES)
    lines = [f"extensions reloaded: {summary}"]

    failed = [ext for ext in extensions if isinstance(ext, dict) and ext.get("status") == "failed"]
    for ext in failed:
        name = _extension_label(ext)
        error = ext.get("error")
        detail = error if isinstance(error, str) and error else "unknown error"
        lines.append(f"  {name} failed: {detail}")
    if failed:
        lines.append("run 'vbot extensions list' for details")
    return "\n".join(lines)


def extensions_enable(instance: ServerInstance, name: str) -> CommandResult:
    """Remove *name* from the disabled set via `settings.update` (applied live)."""

    return _set_disabled(instance, name, disable=False)


def extensions_disable(instance: ServerInstance, name: str) -> CommandResult:
    """Add *name* to the disabled set via `settings.update` (applied live, no restart)."""

    return _set_disabled(instance, name, disable=True)


def _set_disabled(instance: ServerInstance, name: str, *, disable: bool) -> CommandResult:
    record = _load_extension(instance, name)
    if isinstance(record, CommandResult):
        return record

    for _attempt in range(_SETTINGS_WRITE_ATTEMPTS):
        section = _load_extension_settings(instance)
        if isinstance(section, CommandResult):
            return section
        disabled = section["disabled"]
        if disable and name in disabled:
            return CommandResult(
                data={"name": name, "enabled": False, "changed": False},
                ok=True,
                message=f"extension '{name}' is already disabled (no change)",
                instance=instance,
            )
        if not disable and name not in disabled:
            return _enabled_result(instance, name)

        changed = [*disabled, name] if disable else [other for other in disabled if other != name]
        update = _rpc_call(
            instance,
            "settings.update",
            {
                "extensions": {"disabled": changed, "config": section["config"]},
                "base": {"extensions": section},
            },
        )
        if update.ok:
            if disable:
                return CommandResult(
                    data={"name": name, "enabled": False, "changed": True},
                    ok=True,
                    message=f"extension '{name}' disabled",
                    instance=instance,
                )
            return _enabled_result(instance, name)
        if update.failure is None or update.failure.code != _SETTINGS_CONFLICT:
            return update.to_command_result()

    action = "disabled" if disable else "enabled"
    return CommandResult(
        ok=False,
        message=(
            f"extension '{name}' was not {action}: the settings changed during each of "
            f"{_SETTINGS_WRITE_ATTEMPTS} attempts\n{update.message}"
        ),
        instance=instance,
        failure=update.failure,
    )


def _load_extension_settings(instance: ServerInstance) -> dict[str, Any] | CommandResult:
    """Read the persisted ``extensions`` section in the shape ``settings.update`` writes."""

    payload = _rpc_call(instance, "settings.values", {})
    if not payload.ok:
        return payload.to_command_result()
    settings = payload.data.get("settings")
    section = settings.get("extensions") if isinstance(settings, dict) else None
    disabled = section.get("disabled") if isinstance(section, dict) else None
    config = section.get("config") if isinstance(section, dict) else None
    if not isinstance(disabled, list) or not isinstance(config, dict):
        return CommandResult(
            ok=False, message="RPC result missing extensions settings", instance=instance
        )
    return {"disabled": disabled, "config": config}


def _enabled_result(instance: ServerInstance, name: str) -> CommandResult:
    """Report the saved switch separately from observed activation."""
    lines = [f"extension '{name}' enabled (saved)"]
    record = _load_extension(instance, name)
    if isinstance(record, CommandResult):
        lines.append(f"activation check failed: {record.message}")
        lines.append(
            "Inspect vbot extensions list with the same target; the enabled "
            "setting is already saved."
        )
        return replace(
            record,
            data={
                **(record.data if isinstance(record.data, dict) else {}),
                "name": name,
                "enabled": True,
                "saved": True,
            },
            message="\n".join(lines),
        )
    loaded = record.get("status") == "loaded"
    lines.append(f"status: {record.get('status', 'unknown')}")
    if record.get("error"):
        lines.append(f"error: {record['error']}")
    return CommandResult(
        data={
            "name": name,
            "enabled": True,
            "saved": True,
            "status": record.get("status", "unknown"),
            **public_fields(record, "error"),
        },
        ok=loaded,
        message="\n".join(lines),
        instance=instance,
    )


def extensions_show(instance: ServerInstance, name: str) -> CommandResult:
    """Show one extension's settings: schema fields, current values, secret state.

    This is the read half of the settings surface (``vbot extensions show <name>``): for
    a schema'd extension it renders each field with its live value (a secret shows
    only ``set``/``not set``, never the value); a schema-less extension falls back to
    its raw persisted config.
    """

    record = _load_extension(instance, name)
    if isinstance(record, CommandResult):
        return record
    return CommandResult(
        data=_public_settings(record),
        ok=True,
        message=_format_extension_settings(record),
        instance=instance,
    )


def extensions_set(instance: ServerInstance, name: str, field: str, value: str) -> CommandResult:
    """Write one extension setting, routed by the field's declared schema type.

    A ``secret`` field goes to the Secret Store via ``extensions.set_secret`` (the server maps
    the field key to its declared env key — the caller never names the env key). Every
    other field type is coerced to its declared type and written as that one config
    field via ``settings.patch``. Both take effect without a restart.
    """

    record = _load_extension(instance, name)
    if isinstance(record, CommandResult):
        return record
    if record.get("status") != "loaded":
        return CommandResult(
            ok=False,
            message=f"extension '{name}' is not loaded, so its settings cannot be set",
            instance=instance,
        )

    schema = record.get("settings_schema")
    if not isinstance(schema, list) or not schema:
        return CommandResult(
            ok=False,
            message=f"extension '{name}' declares no settings schema, so it has no settable fields",
            instance=instance,
        )

    field_declaration = _find_field(schema, field)
    if field_declaration is None:
        return CommandResult(
            ok=False,
            message=_format_unknown_field(name, field, schema),
            instance=instance,
        )

    if field_declaration.get("type") == "secret":
        return _set_secret(instance, name, field, value)

    coerced, error = _coerce_value(str(field_declaration.get("type")), value)
    if error is not None:
        return CommandResult(ok=False, message=f"{field}: {error}", instance=instance)
    return _set_config_value(instance, name, field, coerced)


def _set_secret(instance: ServerInstance, name: str, field: str, value: str) -> CommandResult:
    result = _rpc_call(
        instance, "extensions.set_secret", {"name": name, "key": field, "value": value}
    )
    if not result.ok:
        return result.to_command_result()
    if result.data.get("set"):
        message = f"secret '{field}' set for '{name}' (stored in the Secret Store, applied live)"
    else:
        message = f"secret '{field}' cleared for '{name}'"
    return CommandResult(
        data={"name": name, "field": field, "set": bool(result.data.get("set"))},
        ok=True,
        message=message,
        instance=instance,
    )


def _set_config_value(instance: ServerInstance, name: str, field: str, value: Any) -> CommandResult:
    # Only this field is written, so concurrent changes to other settings are kept.
    path = f"extensions.config[{json.dumps(name)}][{json.dumps(field)}]"
    update = _rpc_call(
        instance,
        "settings.patch",
        {"operations": [{"op": "set", "path": path, "value": value}]},
    )
    if not update.ok:
        return update.to_command_result()

    message = f"set '{name}.{field}' = {json.dumps(value)} (applied live)"
    return CommandResult(
        data={"name": name, "field": field, "value": value},
        ok=True,
        message=message,
        instance=instance,
    )


def _coerce_value(field_type: str, value: str) -> tuple[Any, str | None]:
    """Coerce a CLI string to the field's declared type, or return an error message."""

    if field_type == "number":
        text = value.strip()
        try:
            return (int(text) if _INTEGER_RE.fullmatch(text) else float(text)), None
        except ValueError:
            return None, f"'{value}' is not a number"
    if field_type == "toggle":
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True, None
        if low in ("false", "0", "no", "off"):
            return False, None
        return None, f"'{value}' is not a boolean (use true or false)"
    return value, None


def _load_extension(instance: ServerInstance, name: str) -> dict[str, Any] | CommandResult:
    catalog = _load_extensions(instance)
    if isinstance(catalog, CommandResult):
        return catalog
    extensions, incomplete = catalog
    for extension in extensions:
        if isinstance(extension, dict) and extension.get("name") == name:
            if extension.get("invalid_name") is True:
                return CommandResult(
                    False,
                    inline_text(extension.get("error") or name),
                    instance,
                    data=_public_extension(extension),
                )
            return extension
    if incomplete:
        return CommandResult(
            False,
            f"Cannot confirm Extension '{inline_text(name)}'. {_INCOMPLETE}",
            instance,
            data={"name": name, "incomplete": True},
        )
    return CommandResult(
        False,
        _format_unknown_extension(name, _known_names(extensions)),
        instance,
        data={"name": name, "status": "missing"},
    )


def _find_field(schema: Sequence[Any], field: str) -> dict[str, Any] | None:
    for declaration in schema:
        if isinstance(declaration, dict) and declaration.get("key") == field:
            return declaration
    return None


def _known_names(extensions: Sequence[Any]) -> list[str]:
    return [
        ext["name"]
        for ext in extensions
        if isinstance(ext, dict) and isinstance(ext.get("name"), str)
    ]


def _format_extension_settings(record: dict[str, Any]) -> str:
    name = _string_or_default(record.get("name"), "?")
    status = _string_or_default(record.get("status"), "?")
    lines = [f"{name}  {status}"]

    schema = record.get("settings_schema")
    raw_config = record.get("config")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}

    if not isinstance(schema, list):
        if status == "loaded":
            lines.append("  no settings schema")
            if config:
                lines.append(f"  raw config: {json.dumps(config)}")
        return "\n".join(lines)
    if not schema:
        lines.append("  no settings")
        return "\n".join(lines)

    lines.append("settings:")
    for declaration in schema:
        if isinstance(declaration, dict):
            lines.append(_format_settings_field(declaration, config))
    lines.append(f"set with: vbot extensions set {name} <field> <value>")
    return "\n".join(lines)


def _public_extension(row: object) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    result = public_fields(
        row,
        "name",
        "invalid_name",
        "status",
        "version",
        "description",
        "error",
        "overridden_by",
        "ready_state",
        "capability_errors",
    )
    if isinstance(capabilities := row.get("capabilities"), dict):
        result["capabilities"] = public_fields(
            capabilities, "hooks", "recall_backends", "interaction_handlers", "startup", "shutdown"
        )
        for key, state in (("tools", "ready"), ("commands", "registered")):
            if isinstance(items := capabilities.get(key), list):
                result["capabilities"][key] = [
                    public_fields(item, "name", state) for item in items if isinstance(item, dict)
                ]
    return result


def _public_settings(record: dict[str, Any]) -> dict[str, Any]:
    result = public_fields(record, "name", "status")
    config = record.get("config")
    schema = record.get("settings_schema")
    if not isinstance(schema, list):
        if isinstance(config, dict) and record.get("status") == "loaded":
            result["config"] = config
        return result
    fields = []
    for declaration in schema:
        if not isinstance(declaration, dict):
            continue
        field = public_fields(
            declaration,
            "key",
            "type",
            "label",
            "description",
            "options",
            "min",
            "max",
            "step",
            "required",
        )
        if field.get("type") == "secret":
            field["set"] = bool(declaration.get("set"))
        else:
            field.update(public_fields(declaration, "default"))
            if isinstance(config, dict) and field.get("key") in config:
                field["value"] = config[field["key"]]
        fields.append(field)
    result["fields"] = fields
    return result


def _format_settings_field(declaration: dict[str, Any], config: dict[str, Any]) -> str:
    key = _string_or_default(declaration.get("key"), "?")
    field_type = _string_or_default(declaration.get("type"), "?")
    label = declaration.get("label")
    suffix = f"   {label}" if isinstance(label, str) and label else ""
    for attribute in ("description", "options", "min", "max", "step", "required"):
        if attribute in declaration:
            suffix += f"\n    {attribute}: {json.dumps(declaration[attribute], ensure_ascii=False)}"

    if field_type == "secret":
        state = "set" if declaration.get("set") else "not set"
        return f"  {key} (secret): {state}{suffix}"
    if key in config:
        return f"  {key} ({field_type}): {json.dumps(config[key])}{suffix}"
    default = declaration.get("default")
    if default is not None:
        return f"  {key} ({field_type}): (default {json.dumps(default)}){suffix}"
    return f"  {key} ({field_type}): (unset){suffix}"


def _format_unknown_field(name: str, field: str, schema: Sequence[Any]) -> str:
    available = [
        str(declaration.get("key"))
        for declaration in schema
        if isinstance(declaration, dict) and declaration.get("key")
    ]
    lines = [f"extension '{name}' has no setting '{field}'"]
    if available:
        lines.append(f"available settings: {', '.join(available)}")
        suggestions = get_close_matches(field, available, n=1)
        if suggestions:
            lines.append(f"did you mean: {suggestions[0]}")
    return "\n".join(lines)


def _load_extensions(
    instance: ServerInstance, *, reload: bool = False
) -> tuple[list[Any], bool] | CommandResult:
    payload = _rpc_call(instance, "extensions.reload" if reload else "extensions.list", {})
    if not payload.ok:
        return payload.to_command_result()
    extensions = payload.data.get("extensions")
    if not isinstance(extensions, list):
        return CommandResult(
            ok=False, message="RPC result missing extensions list", instance=instance
        )
    return extensions, payload.data.get("incomplete") is True


def _format_extension_rows(extensions: Sequence[object]) -> str:
    if not extensions:
        return "no extensions discovered"

    lines = ["extensions:"]
    for extension in extensions:
        lines.extend(_format_extension_row(extension))
    return "\n".join(lines)


def _extension_label(extension: dict[str, Any]) -> str:
    name = _string_or_default(extension.get("name"), "?")
    return repr(name) if extension.get("invalid_name") is True else inline_text(name)


def _format_extension_row(extension: object) -> list[str]:
    if not isinstance(extension, dict):
        return ["- invalid extension entry"]

    name = _extension_label(extension)
    status = _string_or_default(extension.get("status"), "?")
    header = f"- {name}  {status}"
    version = extension.get("version")
    if isinstance(version, str) and version:
        header += f"  v{version}"
    description = extension.get("description")
    if isinstance(description, str) and description:
        header += f"  {description}"

    rows = [header]
    error = extension.get("error")
    if isinstance(error, str) and error:
        rows.append(f"    error: {error}")
    overridden_by = extension.get("overridden_by")
    if isinstance(overridden_by, str) and overridden_by:
        rows.append(f"    overridden by {overridden_by}")
    waiting_row = _format_waiting(extension)
    if waiting_row:
        rows.append(f"    {waiting_row}")
    capabilities = _format_capabilities(extension.get("capabilities"))
    if capabilities:
        rows.append(f"    {capabilities}")
    capability_errors = extension.get("capability_errors")
    if isinstance(capability_errors, list):
        for capability_error in capability_errors:
            if isinstance(capability_error, str) and capability_error:
                rows.append(f"    warning: {capability_error}")
    return rows


def _format_waiting(extension: dict[str, object]) -> str:
    """Render the derived waiting state, naming the not-ready tools.

    Only a ``loaded`` extension whose derived ``ready_state`` is ``"waiting"``
    prints this line. It names the not-ready tools and points at how to fix it, so
    an agent reading the output knows the next step is to configure the extension.
    """
    if extension.get("ready_state") != "waiting":
        return ""
    not_ready = _not_ready_tool_names(extension.get("capabilities"))
    suffix = f" ({', '.join(not_ready)})" if not_ready else ""
    name = _string_or_default(extension.get("name"), "<name>")
    return (
        f"waiting for configuration{suffix}: "
        f"run 'vbot extensions show {name}' to see its settings, then "
        f"'vbot extensions set {name} <field> <value>' (or Settings > Integrations > Extensions)"
    )


def _not_ready_tool_names(capabilities: object) -> list[str]:
    if not isinstance(capabilities, dict):
        return []
    tools = capabilities.get("tools")
    if not isinstance(tools, list):
        return []
    return [
        tool["name"]
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("name"), str)
        and tool.get("ready") is False
    ]


def _format_capabilities(capabilities: object) -> str:
    if not isinstance(capabilities, dict):
        return ""

    parts: list[str] = []
    hooks = capabilities.get("hooks")
    if isinstance(hooks, dict) and hooks:
        hook_summary = ", ".join(f"{event}({count})" for event, count in hooks.items())
        parts.append(f"hooks: {hook_summary}")
    tools = capabilities.get("tools")
    if isinstance(tools, list) and tools:
        parts.append(f"tools: {', '.join(_format_tool_entry(tool) for tool in tools)}")
    commands = capabilities.get("commands")
    if isinstance(commands, list) and commands:
        summary = ", ".join(
            f"/{inline_text(command.get('name'))} "
            f"(registered={bool_text(command.get('registered'))})"
            for command in commands
            if isinstance(command, dict)
        )
        parts.append(f"commands: {summary}")
    handlers = capabilities.get("interaction_handlers")
    if isinstance(handlers, list) and handlers:
        parts.append(f"interaction_handlers: {', '.join(map(inline_text, handlers))}")
    backends = capabilities.get("recall_backends")
    if isinstance(backends, list) and backends:
        parts.append(f"recall_backends: {', '.join(str(backend) for backend in backends)}")
    if capabilities.get("startup"):
        parts.append("startup")
    if capabilities.get("shutdown"):
        parts.append("shutdown")
    return "; ".join(parts)


def _format_tool_entry(tool: object) -> str:
    """Render one capability tool as ``name`` (or ``name (waiting)`` if not ready).

    Each tool is a ``{"name", "ready"}`` object; a not-ready tool is marked inline
    so the tool list itself shows what the extension is waiting on.
    """
    if not isinstance(tool, dict):
        return str(tool)
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        return str(tool)
    return name if tool.get("ready") is not False else f"{name} (waiting)"


def _format_unknown_extension(name: str, candidates: list[str]) -> str:
    lines = [f"extension '{name}' not found"]
    if candidates:
        lines.append(f"available extensions: {', '.join(candidates)}")
        suggestions = get_close_matches(name, candidates, n=1)
        if suggestions:
            lines.append(f"did you mean: {suggestions[0]}")
    return "\n".join(lines)


def extensions_operation(instance: ServerInstance, name: str, tokens: list[str]) -> CommandResult:
    """Discover and invoke an Extension's own CLI management surface."""
    catalog = _rpc_call(instance, "extensions.operation", {"name": name, "operation": "describe"})
    if not catalog.ok:
        return catalog.to_command_result()
    operations = catalog.data.get("operations")
    if not isinstance(operations, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("name"), str)
        or not isinstance(item.get("parameters"), dict)
        for item in operations
    ):
        return CommandResult(
            ok=False,
            message="The Extension operation catalog is unreadable. No operation ran.",
            instance=instance,
        )
    if not tokens:
        summary = [
            {key: item.get(key) for key in ("name", "description", "secret")} for item in operations
        ]
        next_step = (
            f"vbot extensions run {name} <operation> --help for the complete argument "
            "schema; keep the same target options"
        )

        def project(page: list[dict[str, Any]]) -> dict[str, Any]:
            return {"operations": page, "next": next_step}

        return list_result(
            instance,
            summary,
            lambda page: json.dumps(project(page), indent=2, ensure_ascii=False),
            project=project,
            json_text=True,
        )
    operation = next((item for item in operations if item["name"] == tokens[0]), None)
    if operation is None:
        names = [item["name"] for item in operations]
        return CommandResult(
            ok=False,
            message=json.dumps(
                {
                    "unknown_operation": tokens[0],
                    "available": names,
                    "suggestions": get_close_matches(tokens[0], names, n=3, cutoff=0.7),
                }
            ),
            instance=instance,
            refused=True,
        )
    if "--help" in tokens[1:]:
        return CommandResult(
            data=operation, ok=True, message=json.dumps(operation, indent=2), instance=instance
        )
    try:
        arguments = _operation_arguments(operation, tokens[1:])
    except (ValueError, UnicodeError) as error:
        return CommandResult(ok=False, message=str(error), instance=instance, refused=True)
    params = {"name": name, "operation": operation["name"], "arguments": arguments}
    if operation["name"] == "describe":
        params["invoke"] = True
    payload = _rpc_call(instance, "extensions.operation", params)
    if not payload.ok:
        return payload.to_command_result()
    failed = payload.data.get("state") in {"failed", "cancelled"}
    return CommandResult(
        data=dict(payload.data),
        ok=not failed,
        message=json.dumps(dict(payload.data), ensure_ascii=False, indent=2),
        instance=instance,
    )


def _operation_arguments(operation: dict[str, Any], tokens: list[str]) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    remaining = list(tokens)
    if operation.get("secret") and remaining != ["--stdin"]:
        raise ValueError(
            "Supply the entire secret operation input as a JSON object through --stdin."
        )
    stdin_used = "--stdin" in remaining
    if stdin_used:
        remaining.remove("--stdin")
        arguments = json.loads(_read_stdin())
        if not isinstance(arguments, dict):
            raise ValueError("Extension input must be a JSON object")
    properties = operation["parameters"].get("properties", {})
    # A string property with ``contentMediaType`` is a document: its argument
    # names a file, or ``-`` for standard input, so its text never enters the
    # shell. Without an identifier it is the positional argument.
    documents = [
        key
        for key, schema in properties.items()
        if isinstance(schema, dict) and schema.get("contentMediaType")
    ]
    positional = next(
        (key for key in ("id", "request_id", "job_id") if key in properties),
        documents[0] if documents else None,
    )
    aliases: dict[str, list[str]] = {}
    for name in properties:
        aliases.setdefault(name.replace("_", "-"), []).append(name)
    named: set[str] = set()
    if remaining and not remaining[0].startswith("--"):
        if positional is None or positional in arguments:
            raise ValueError("Unexpected or duplicate positional identifier")
        arguments[positional] = remaining.pop(0)
        named.add(positional)
    while remaining:
        token = remaining.pop(0)
        key = token.removeprefix("--")
        if token.startswith("--") and key not in properties:
            candidates = aliases.get(key, [])
            if len(candidates) > 1:
                raise ValueError(
                    "Ambiguous Extension argument. Use --stdin with the exact JSON property names."
                )
            if candidates:
                key = candidates[0]
        if not token.startswith("--") or key not in properties:
            options = [
                "--" + name
                for alias, keys in aliases.items()
                for name in ([alias] if len(keys) == 1 else keys)
            ]
            matches = suggest_options(token.split("=", 1)[0], options)
            hint = f" Did you mean {', '.join(matches)}?" if matches else ""
            raise ValueError(f"Unknown Extension argument.{hint} Available: {', '.join(options)}")
        if key in arguments:
            raise ValueError(f"Duplicate Extension argument {token}; supply it once")
        if not remaining:
            raise ValueError(f"Missing value for {token}; inspect operation --help")
        raw = remaining.pop(0)
        named.add(key)
        if properties[key].get("type") == "string" or (
            properties[key].get("enum")
            and all(isinstance(item, str) for item in properties[key]["enum"])
        ):
            arguments[key] = raw
        else:
            try:
                arguments[key] = json.loads(raw)
            except ValueError:
                raise ValueError(
                    f"{token} requires a JSON value; use --stdin for complex input"
                ) from None
        if "enum" in properties[key] and arguments[key] not in properties[key]["enum"]:
            choices = properties[key]["enum"]
            matches = get_close_matches(raw, [str(choice) for choice in choices], n=3, cutoff=0.7)
            hint = f" Did you mean {', '.join(matches)}?" if matches else ""
            raise ValueError(
                f"Invalid choice for {token}; "
                f"choose from {', '.join(str(choice) for choice in choices)}.{hint}"
            )
    sources = {key: arguments[key] for key in documents if key in named}
    if sum(source == "-" for source in sources.values()) > 1:
        raise ValueError(
            "Only one document can use standard input. Supply the other documents as files."
        )
    if review_files := document_file_review.get():
        sources.update(
            review_files({key: source for key, source in sources.items() if source != "-"})
        )
    for key, source in sources.items():
        arguments[key] = _read_document(key, source, stdin_used=stdin_used)
    return arguments


def _read_stdin() -> str:
    try:
        return _read_stdin_utf8(preserve_newlines=True).lstrip("\ufeff")
    except UnicodeError:
        raise ValueError("Standard input must be UTF-8. No operation ran.") from None
    except OSError as exc:
        raise ValueError(f"Cannot read standard input: {exc}") from None


def _read_document(key: str, source: str, *, stdin_used: bool) -> str:
    """The text of document argument *key*: the named file, or standard input for ``-``.

    Errors never repeat *source*: text pasted in place of a path can hold credentials.
    """
    flag = "--" + key
    if source == "-":
        if stdin_used:
            raise ValueError(f"--stdin already reads standard input; name a file for {flag}")
        return _read_stdin()
    try:
        return _read_text_file(source)
    except (OSError, ValueError) as error:
        reason = error.strerror if isinstance(error, OSError) and error.strerror else "unreadable"
        raise ValueError(
            f"The file named for {flag} cannot be read ({reason}); "
            "name a UTF-8 file or a UTF-16 file with BOM, or - to read standard input"
        ) from None
