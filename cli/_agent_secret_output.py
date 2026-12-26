"""Render Agent Secret metadata and restrict JSON to fields the CLI may disclose."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cli._agent_secret_catalog import JsonObject, _items, _name, _strings
from cli.formatting import inline_text, record_fields
from cli.rpc_client import public_fields

_STORED_LIFETIMES = frozenset({"permanent", "until"})


def _format_secret_catalog(groups: dict[str, list[Any]], overview: JsonObject) -> str:
    secrets, requests = groups["secrets"], groups["requests"]
    lines: list[str] = []
    if secrets:
        lines.append(
            f"{_count(len(secrets), 'Agent Secret')}{', by name' if len(secrets) > 1 else ''}:"
        )
        lines.extend(_secret_row(secret) for secret in secrets)
    elif not overview["secrets"]:
        lines.append("No Agent Secrets.")
    if requests:
        waits = "waits" if len(requests) == 1 else "wait"
        lines.append(f"{_count(len(requests), 'Secret request')} {waits} for the user's answer:")
        lines.extend(_request_row(request) for request in requests)
    elif not overview["requests"]:
        lines.append("No Secret request waits for the user.")
    return "\n".join(lines)


def _format_sources(sources: list[JsonObject]) -> str:
    if not sources:
        return "No Secret Sources: no enabled Extension provides one."
    lines = [f"{_count(len(sources), 'Secret Source')}:"]
    lines.extend(_source_row(source) for source in sources)
    return "\n".join(lines)


def _changed_parts(before: JsonObject, after: JsonObject, *, values_given: bool) -> list[str]:
    parts = [
        label
        for key, label in (
            ("agents", "granted Agents"),
            ("sinks", "allowed uses"),
            ("description", "description"),
            ("lifetime", "lifetime"),
            ("expires_at", "expiry"),
        )
        if before.get(key) != after.get(key)
    ]
    if values_given:
        parts.append("value")
    return parts


def _public_fields(record: JsonObject) -> list[dict[str, Any]]:
    fields = []
    for field in _items(record, "fields"):
        metadata = public_fields(field, "name", "concealed", "optional", "reference")
        if field.get("concealed") is False and isinstance(field.get("value"), str):
            metadata["value"] = field["value"]
        fields.append(metadata)
    return fields


def _public_secret(secret: JsonObject) -> dict[str, Any]:
    metadata = public_fields(
        secret,
        "id",
        "name",
        "kind",
        "lifetime",
        "expires_at",
        "session_id",
        "agents",
        "sinks",
        "description",
        "reference",
    )
    metadata["fields"] = _public_fields(secret)
    if isinstance(source := secret.get("source"), Mapping):
        metadata["source"] = public_fields(source, "source", "state", "reference")
    return metadata


def _public_request(request: JsonObject) -> dict[str, Any]:
    return {
        **public_fields(
            request,
            "id",
            "name",
            "kind",
            "agent_id",
            "project_id",
            "session_id",
            "lifetime",
            "replaces",
            "expires_at",
            "description",
        ),
        "fields": _public_fields(request),
    }


def _public_source(source: JsonObject) -> dict[str, Any]:
    return {
        **public_fields(source, "name", "label", "state", "reason", "capabilities"),
        "unlock_fields": [
            public_fields(item, "name", "label", "concealed", "required")
            for item in _items(source, "unlock_fields")
        ],
    }


def _public_entry(entry: JsonObject) -> dict[str, Any]:
    return {
        **public_fields(entry, "reference", "title", "kind", "container"),
        "fields": _public_fields(entry),
    }


def _secret_row(secret: JsonObject) -> str:
    lifetime = str(secret.get("lifetime"))
    fields = [
        _name(secret),
        f"id={inline_text(secret.get('id'))}",
        f"kind={inline_text(secret.get('kind'))}",
        f"lifetime={inline_text(lifetime)}",
    ]
    if secret.get("expires_at"):
        fields.append(f"expires={inline_text(secret.get('expires_at'))}")
    if secret.get("session_id"):
        fields.append(f"session={inline_text(secret.get('session_id'))}")
    if lifetime in _STORED_LIFETIMES:
        fields.append(f"agents={_joined(secret.get('agents'))}")
    fields.append(f"sinks={_joined(secret.get('sinks'))}")
    fields.append("fields=" + ",".join(_field_text(item) for item in _items(secret, "fields")))
    source = secret.get("source")
    if isinstance(source, Mapping):
        fields.append(f"source={inline_text(source.get('source'))}")
        fields.append(f"source_state={inline_text(source.get('state'))}")
    if secret.get("description"):
        fields.append(f"description={inline_text(secret.get('description'))}")
    return record_fields(fields)


def _request_row(request: JsonObject) -> str:
    fields = [
        inline_text(request.get("id")),
        f"name={inline_text(request.get('name'))}",
        f"kind={inline_text(request.get('kind'))}",
        f"agent={inline_text(request.get('agent_id'))}",
    ]
    if request.get("project_id"):
        fields.append(f"project={inline_text(request.get('project_id'))}")
    fields += [
        f"session={inline_text(request.get('session_id'))}",
        f"lifetime={inline_text(request.get('lifetime'))}",
        f"replaces={'yes' if request.get('replaces') else 'no'}",
        f"waits_until={inline_text(request.get('expires_at'))}",
    ]
    if request.get("description"):
        fields.append(f"description={inline_text(request.get('description'))}")
    return record_fields(fields)


def _source_row(source: JsonObject) -> str:
    fields = [
        inline_text(source.get("name")),
        f"label={inline_text(source.get('label'))}",
        f"state={inline_text(source.get('state'))}",
    ]
    unlock = [
        inline_text(item.get("name")) + ("" if item.get("required") is not False else "?")
        for item in _items(source, "unlock_fields")
    ]
    fields.append(f"unlock_fields={','.join(unlock) or 'none'}")
    if source.get("reason"):
        fields.append(f"reason={inline_text(source.get('reason'))}")
    return record_fields(fields)


def _entry_row(entry: JsonObject) -> str:
    fields = [
        inline_text(entry.get("reference")),
        f"title={inline_text(entry.get('title'))}",
        f"kind={inline_text(entry.get('kind'))}",
    ]
    if entry.get("container"):
        fields.append(f"container={inline_text(entry.get('container'))}")
    fields.append("fields=" + ",".join(_field_text(item) for item in _items(entry, "fields")))
    return record_fields(fields)


def _field_text(item: JsonObject) -> str:
    name = inline_text(item.get("name"))
    value = item.get("value")
    return (
        f"{name}:{inline_text(value)}"
        if item.get("concealed") is False and isinstance(value, str)
        else name
    )


def _grant_clause(secret: JsonObject) -> str:
    if str(secret.get("lifetime")) not in _STORED_LIFETIMES:
        return "."
    agents = _strings(secret.get("agents"))
    granted = (
        f" for {', '.join(inline_text(agent) for agent in agents)}"
        if agents
        else "; no Agent can use it until update --agent grants it"
    )
    nowhere = (
        "" if _strings(secret.get("sinks")) else "; it is allowed nowhere until --sink allows a use"
    )
    return f"{granted}{nowhere}."


def _source_name(secret: JsonObject) -> str:
    source = secret.get("source")
    return inline_text(source.get("source")) if isinstance(source, Mapping) else "its source"


def _joined(value: object) -> str:
    return ",".join(inline_text(item) for item in _strings(value)) or "none"


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number} {singular if number == 1 else plural or singular + 's'}"
