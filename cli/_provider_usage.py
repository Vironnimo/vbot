"""Query and render live subscription Usage and stored Provider history."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from cli._pagination import list_result
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.formatting import value_text as _value_text
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance


def _public_usage(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(row, "connection", "account", "display_name", "plan", "error", "warning")
    if isinstance(windows := row.get("windows"), list):
        result["windows"] = [
            public_fields(
                window,
                "label",
                "role",
                "used_percent",
                "reset_at",
                "window_seconds",
                "used_units",
                "remaining_units",
                "total_units",
                "unit",
                "unlimited",
            )
            for window in windows
            if isinstance(window, Mapping)
        ]
    if isinstance(credits := row.get("credits"), Mapping):
        result["credits"] = public_fields(credits, "enabled", "balance", "unit")
    return result


def _public_sample(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(row, "sampled_at")
    if isinstance(providers := row.get("providers"), list):
        result["providers"] = [_public_usage(provider) for provider in providers]
    return result


def provider_usage(
    instance: ServerInstance,
    connections: Sequence[str] | None = None,
) -> CommandResult:
    """Return live Provider subscription usage from `provider.usage` RPC."""

    params: dict[str, Any] = {}
    if connections is not None:
        params["connections"] = list(connections)
    payload = _rpc_call(instance, "provider.usage", params)
    if not payload.ok:
        return payload.to_command_result()

    providers = payload.data.get("providers")
    if not isinstance(providers, list):
        return CommandResult(
            ok=False,
            message="RPC result missing providers list",
            instance=instance,
        )
    failed = sum(1 for item in providers if isinstance(item, Mapping) and item.get("error"))
    missing_ids = set(connections or ())
    for item in providers:
        if isinstance(item, Mapping) and isinstance(item.get("connection"), str):
            connection = item["connection"]
            missing_ids.discard(connection)
            missing_ids.discard(f"{connection}:{item.get('account', 'default')}")
    missing = sorted(missing_ids)
    generated_at = payload.data.get("generated_at")

    def render(page: list[Any]) -> str:
        message = _format_usage_report(generated_at, page)
        if missing:
            message += "\nNo usage report for: " + ", ".join(
                inline_text(connection) for connection in missing
            )
        return message

    result = list_result(
        instance,
        providers,
        render,
        project=lambda page: {
            "generated_at": generated_at,
            "providers": [_public_usage(row) for row in page],
            "missing": missing,
        },
    )
    if not result.ok:
        return result
    return replace(
        result,
        ok=failed < len(providers) or (not providers and not connections),
        attention=(
            f"Usage unavailable for {failed + len(missing)} "
            f"of {len(providers) + len(missing)} Connections",
        )
        if failed or missing
        else (),
    )


def provider_usage_history(
    instance: ServerInstance,
    since: str | None = None,
    until: str | None = None,
) -> CommandResult:
    """Return recorded usage-limit observations from `provider.usage_history`."""

    params: dict[str, Any] = {}
    if since is not None:
        params["since"] = since
    if until is not None:
        params["until"] = until
    payload = _rpc_call(instance, "provider.usage_history", params)
    if not payload.ok:
        return payload.to_command_result()
    samples = payload.data.get("samples")
    if not isinstance(samples, list):
        return CommandResult(False, "RPC result missing usage samples list", instance)
    generated_at = payload.data.get("generated_at")
    return list_result(
        instance,
        samples,
        lambda page: _format_usage_history({"generated_at": generated_at, "samples": page}),
        project=lambda page: {
            "generated_at": generated_at,
            "samples": [_public_sample(row) for row in page],
        },
    )


def provider_usage_history_clear(instance: ServerInstance, confirm: bool) -> CommandResult:
    """Delete all recorded usage observations after explicit confirmation."""

    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                "refusing to delete the provider usage history without confirmation; "
                "re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    payload = _rpc_call(instance, "provider.usage_history.clear", {})
    if not payload.ok:
        return payload.to_command_result()
    deleted_samples = _value_text(payload.data.get("deleted_samples"))
    return CommandResult(
        data=public_fields(payload.data, "deleted_samples"),
        ok=True,
        message=f"deleted provider usage history: {deleted_samples} samples",
        instance=instance,
    )


def _format_usage_history(data: Mapping[str, Any]) -> str:
    samples = data.get("samples")
    if not isinstance(samples, list):
        samples = []
    lines = [
        "provider usage history:",
        f"generated_at: {_string_or_default(data.get('generated_at'), '?')}",
    ]
    if not samples:
        lines.append("no recorded usage samples in the selected window")
        return "\n".join(lines)
    for sample in samples:
        if not isinstance(sample, dict):
            lines.append("- invalid sample entry")
            continue
        sampled_at = _string_or_default(sample.get("sampled_at"), "?")
        providers = sample.get("providers")
        if not isinstance(providers, list) or not providers:
            lines.append(f"- {sampled_at}  (no usable connections)")
            continue
        lines.append(f"- {sampled_at}")
        for provider in providers:
            if not isinstance(provider, dict):
                lines.append("  - invalid provider entry")
                continue
            connection = _usage_target(provider)
            if warning := _string_or_default(provider.get("warning"), ""):
                lines.append(f"  {connection}: warning: {inline_text(warning)}")
            credits = _format_usage_credits(provider.get("credits"))
            if credits is not None:
                lines.append(f"  {connection}: {credits.strip()}")
            error = provider.get("error")
            if isinstance(error, str) and error:
                lines.append(f"  {connection}: error: {inline_text(error)}")
                continue
            windows = provider.get("windows")
            if not isinstance(windows, list) or not windows:
                if credits is None:
                    lines.append(f"  - {connection}: windows: none")
                continue
            for window in windows:
                lines.append(f"  {connection}: {_format_usage_window(window).strip()}")
    return "\n".join(lines)


def _usage_target(provider: Mapping[str, Any]) -> str:
    connection = _string_or_default(provider.get("connection"), "?")
    account = _string_or_default(provider.get("account"), "default")
    return inline_text(connection if account == "default" else f"{connection}:{account}")


def _format_usage_report(generated_at: object, providers: Sequence[object]) -> str:
    lines = [
        "provider usage:",
        f"generated_at: {_string_or_default(generated_at, '?')}",
    ]
    if not providers:
        lines.append("no supported usable connections")
        return "\n".join(lines)

    for provider in providers:
        if not isinstance(provider, dict):
            lines.append("- invalid provider usage entry")
            continue
        connection = _usage_target(provider)
        display_name = _string_or_default(provider.get("display_name"), connection)
        plan = _string_or_default(provider.get("plan"), "-")
        lines.append(f"- {display_name} ({connection})  plan: {plan}")
        if warning := _string_or_default(provider.get("warning"), ""):
            lines.append(f"  warning: {inline_text(warning)}")
        credits_line = _format_usage_credits(provider.get("credits"))
        if credits_line is not None:
            lines.append(credits_line)
        error = provider.get("error")
        if isinstance(error, str) and error:
            lines.append(f"  error: {inline_text(error)}")
        windows = provider.get("windows")
        if not isinstance(windows, list) or not windows:
            if not error:
                lines.append("  windows: none")
            continue
        for window in windows:
            lines.append(_format_usage_window(window))
    return "\n".join(lines)


def _format_usage_window(window: object) -> str:
    if not isinstance(window, dict):
        return "  - invalid usage window"
    label = inline_text(_string_or_default(window.get("label"), "?"))
    if role := _string_or_default(window.get("role"), ""):
        label = f"{label} ({inline_text(role)})"
    reset_at = _string_or_default(window.get("reset_at"), "-")
    if window.get("unlimited") is True:
        return f"  - {label}: unlimited reset_at={reset_at}"
    used = _usage_number(window.get("used_percent"))
    if used is not None:
        usage = f"used={used:g}% remaining={max(0.0, 100.0 - used):g}%"
    else:
        usage = "used=? remaining=?"
    line = f"  - {label}: {usage} reset_at={reset_at}"
    unit = _string_or_default(window.get("unit"), "units")
    used_units = _usage_number(window.get("used_units"))
    total_units = _usage_number(window.get("total_units"))
    remaining_units = _usage_number(window.get("remaining_units"))
    if used_units is not None and total_units is not None:
        return f"{line} units={_units(used_units)}/{_units(total_units)} {unit}"
    if used_units is not None:
        line += f" units={_units(used_units)} {unit}"
    if remaining_units is not None:
        line += f" remaining_units={_units(remaining_units)} {unit}"
    if total_units is not None:
        line += f" total_units={_units(total_units)} {unit}"
    return line


def _units(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def _format_usage_credits(credits: object) -> str | None:
    if not isinstance(credits, dict):
        return None
    balance = _usage_number(credits.get("balance"))
    enabled = credits.get("enabled") is True
    if balance is None:
        return "  credits: available" if enabled else None
    unit = _string_or_default(credits.get("unit"), "credits")
    if unit == "USD":
        amount = "<0.01" if 0 < balance < 0.005 else f"{balance:.2f}"
    else:
        amount = f"{balance:g}"
    state = " (disabled)" if balance > 0 and not enabled else ""
    return f"  credits: {amount} {unit}{state}"


def _usage_number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None
