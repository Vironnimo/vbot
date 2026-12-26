"""Validate and resolve Secret, request and Source selections from the Agent Secret catalog."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from difflib import get_close_matches
from typing import Any

from cli.formatting import inline_text
from cli.rpc_client import rpc_call
from cli.server_management import CommandResult, ServerInstance

JsonObject = Mapping[str, Any]


def _overview(instance: ServerInstance) -> JsonObject | CommandResult:
    payload = rpc_call(instance, "agent_secrets.list", {})
    if not payload.ok:
        return payload.to_command_result()
    for field in ("secrets", "requests", "sources"):
        rows = payload.data.get(field)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return _missing(instance, field)
    return payload.data


def _matches(rows: Sequence[JsonObject], target: str) -> list[JsonObject]:
    """An exact id takes precedence over a normalized Secret name."""
    by_id = [row for row in rows if row.get("id") == target.strip()]
    if by_id:
        return by_id
    name = _normalized_name(target)
    return [row for row in rows if name is not None and row.get("name") == name]


def _resolve_secret(
    instance: ServerInstance, overview: JsonObject, target: str, *, nothing: str
) -> JsonObject | CommandResult:
    matches = _matches(_items(overview, "secrets"), target)
    if not matches:
        return _refused(instance, f"{_absent(overview, target)} {nothing}")
    return _one_secret(instance, matches, nothing=nothing)


def _one_secret(
    instance: ServerInstance, matches: Sequence[JsonObject], *, nothing: str
) -> JsonObject | CommandResult:
    if len(matches) > 1:
        choices = ", ".join(
            f"{inline_text(item.get('id'))} ({_lifetime_text(item)})" for item in matches
        )
        return _refused(
            instance,
            f"{_name(matches[0])} names {len(matches)} Agent Secrets; name one by its id: "
            f"{choices}. {nothing}",
        )
    return matches[0]


def _absent(overview: JsonObject, target: str) -> str:
    names = [str(item.get("name")) for item in _items(overview, "secrets")]
    shown = _normalized_name(target) or target.strip()
    if not names:
        return f"No Agent Secret is named {inline_text(shown)}; there are no Agent Secrets."
    closest = get_close_matches(shown, names, n=3, cutoff=0.6)
    listed = closest if closest else names[:20]
    label = "Closest names" if closest else "Agent Secrets"
    more = f" and {len(names) - len(listed)} more" if not closest and len(names) > 20 else ""
    return (
        f"No Agent Secret is named {inline_text(shown)}. {label}: "
        f"{', '.join(inline_text(item) for item in listed)}{more}."
    )


def _resolve_request(
    instance: ServerInstance, overview: JsonObject, target: str, *, nothing: str
) -> JsonObject | CommandResult:
    requests = _items(overview, "requests")
    matches = _matches(requests, target)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        waiting = ", ".join(
            f"{inline_text(item.get('id'))} ({inline_text(item.get('name'))})" for item in requests
        )
        return _refused(
            instance,
            f"No waiting Secret request has the id or name {inline_text(target.strip())}; a "
            f"request no longer waits once it is answered, declined or withdrawn. {nothing} "
            + (f"Waiting requests: {waiting}." if waiting else "No request waits."),
        )
    choices = ", ".join(
        f"{inline_text(item.get('id'))} (from {inline_text(item.get('agent_id'))})"
        for item in matches
    )
    return _refused(
        instance,
        f"{len(matches)} requests ask for {inline_text(matches[0].get('name'))}; name one by "
        f"its id: {choices}. {nothing}",
    )


def _resolve_source(
    instance: ServerInstance, overview: JsonObject, target: str
) -> JsonObject | CommandResult:
    sources = _items(overview, "sources")
    wanted = target.strip().casefold()
    match = next(
        (
            source
            for source in sources
            if wanted in {str(source.get("name")).casefold(), str(source.get("label")).casefold()}
        ),
        None,
    )
    if match is not None:
        return match
    available = ", ".join(inline_text(source.get("name")) for source in sources)
    return _refused(
        instance,
        f"No Secret Source is named {inline_text(target.strip())}. Nothing was changed. "
        + (
            f"Secret Sources: {available}."
            if available
            else "No enabled Extension provides a Secret Source."
        ),
    )


def _widening(secret: JsonObject, agents: Sequence[str] | None, sinks: Sequence[str] | None) -> str:
    """What a change adds to who may use a Secret and where; empty when it adds nothing."""
    added: list[str] = []
    if agents is not None:
        new = [agent for agent in agents if agent not in _strings(secret.get("agents"))]
        if new:
            added.append(f"Agents {', '.join(inline_text(agent) for agent in new)}")
    if sinks is not None:
        new = [sink for sink in sinks if sink not in _strings(secret.get("sinks"))]
        if new:
            added.append(f"uses {', '.join(new)}")
    return " and ".join(added)


def _normalized_name(raw: str) -> str | None:
    from core.secrets.agent_secrets import SecretRecordError, normalize_secret_name

    try:
        return normalize_secret_name(raw)
    except SecretRecordError:
        return None


def _lifetime_text(secret: JsonObject) -> str:
    lifetime = inline_text(secret.get("lifetime"))
    if secret.get("session_id"):
        return f"{lifetime}, Session {inline_text(secret.get('session_id'))}"
    if secret.get("expires_at"):
        return f"{lifetime} {inline_text(secret.get('expires_at'))}"
    return lifetime


def _name(item: JsonObject) -> str:
    return inline_text(item.get("name"))


def _items(data: JsonObject, key: str) -> list[JsonObject]:
    value = data.get(key)
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _strings(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _refused(
    instance: ServerInstance, message: str, *, before_request: bool = False
) -> CommandResult:
    return CommandResult(ok=False, message=message, instance=instance, refused=before_request)


def _missing(instance: ServerInstance, key: str) -> CommandResult:
    return CommandResult(ok=False, message=f"RPC result missing {key}", instance=instance)
