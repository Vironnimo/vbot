"""Agent Secret commands: the values Agents use by reference, their requests and Sources.

Every command goes through the ``agent_secrets.*`` RPCs and names a Secret by its
name or id, which ``agent_secrets.list`` resolves. A value enters only from a
hidden prompt or from piped stdin (``--value-stdin``), never from the command
line, and only ``reveal`` prints one. What hands out access refuses inside an
Agent's Run, like ``devices approve``: revealing a value, answering or declining
a request, unlocking a Secret Source, and granting a Secret to more Agents or
allowing it in more places. Values an Agent supplies itself (``add``, a new
value) stay allowed there.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from cli._agent_secret_catalog import JsonObject as JsonObject
from cli._agent_secret_catalog import (
    _absent,
    _items,
    _matches,
    _missing,
    _name,
    _normalized_name,
    _one_secret,
    _overview,
    _refused,
    _resolve_request,
    _resolve_secret,
    _resolve_source,
    _widening,
)
from cli._agent_secret_fields import _default_field, _Field, _InputError, _kind_fields, _read_fields
from cli._agent_secret_output import (
    _changed_parts,
    _count,
    _entry_row,
    _format_secret_catalog,
    _format_sources,
    _grant_clause,
    _public_entry,
    _public_request,
    _public_secret,
    _public_source,
    _secret_row,
    _source_name,
    _source_row,
)
from cli._pagination import grouped_list_result, list_result
from cli._recovery import format_command, target_options
from cli.device_management import run_refusal
from cli.formatting import inline_text
from cli.rpc_client import public_fields, rpc_call
from cli.server_management import CommandResult, ServerInstance

_RUN_AGENT_ENV = "VBOT_RUN_AGENT_ID"
#: Entries a source listing shows before it asks for a narrower one.
ENTRY_LIMIT = 50


_SETTINGS = "Settings -> Secrets"


def agent_secrets_list(instance: ServerInstance) -> CommandResult:
    """Every Agent Secret and the Secret requests waiting for the user."""
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    return grouped_list_result(
        instance,
        {key: _items(overview, key) for key in ("secrets", "requests")},
        lambda groups: _format_secret_catalog(groups, overview),
        project=lambda rows: {
            "secrets": [_public_secret(item) for item in rows["secrets"]],
            "requests": [_public_request(item) for item in rows["requests"]],
        },
    )


def agent_secrets_add(
    instance: ServerInstance,
    name: str,
    *,
    kind: str | None,
    user: str | None,
    agents: Sequence[str] | None,
    sinks: Sequence[str] | None,
    description: str | None,
    expires_at: datetime | None,
    value_stdin: bool,
) -> CommandResult:
    """Store a new Secret; inside an Agent's Run it is granted to that Agent by default."""
    normalized = _normalized_name(name)
    if normalized is None:
        return _refused(
            instance,
            "Secret names start with a letter and use letters, digits and underscores, such "
            "as GITHUB_TOKEN. Nothing was stored.",
            before_request=True,
        )
    kind = kind or ("login" if user is not None else "token")
    if user is not None and kind != "login":
        return _refused(
            instance,
            f"--user is a login's username; a {kind} Secret has none. Nothing was stored. "
            "Drop --user, or use --kind login.",
            before_request=True,
        )
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    existing = next(
        (
            secret
            for secret in _items(overview, "secrets")
            if secret.get("name") == normalized and secret.get("session_id") is None
        ),
        None,
    )
    if existing is not None:
        return _refused(
            instance,
            f"An Agent Secret named {normalized} already exists "
            f"({inline_text(existing.get('id'))}). Nothing was stored. To replace its value, "
            "run: "
            f"{_command(instance, 'update', normalized, '--value-stdin')}",
        )
    run_agent = os.environ.get(_RUN_AGENT_ENV, "").strip()
    grants = list(agents) if agents is not None else ([run_agent] if run_agent else [])
    try:
        values = _read_fields(
            _kind_fields(kind, new=True),
            subject=normalized,
            value_stdin=value_stdin,
            multiline=kind == "text",
        )
    except _InputError as error:
        return _refused(instance, f"{error} Nothing was stored.")
    if user is not None:
        values["username"] = user
    params: dict[str, Any] = {"name": normalized, "kind": kind, "values": values, "agents": grants}
    if sinks is not None:
        params["sinks"] = list(sinks)
    if description:
        params["description"] = description
    if expires_at is not None:
        params["expires_at"] = expires_at.isoformat()
    payload = rpc_call(instance, "agent_secrets.create", params)
    if not payload.ok:
        return payload.to_command_result()
    secret = payload.data.get("secret")
    if not isinstance(secret, Mapping):
        return _missing(instance, "secret")
    return CommandResult(
        ok=True,
        message=f"Stored the Agent Secret {_name(secret)}{_grant_clause(secret)}\n"
        + _secret_row(secret),
        instance=instance,
        data={"secret": _public_secret(secret)},
    )


def agent_secrets_update(
    instance: ServerInstance,
    target: str,
    *,
    agents: Sequence[str] | None,
    sinks: Sequence[str] | None,
    description: str | None,
    expires_at: datetime | None,
    permanent: bool,
    user: str | None,
    value_stdin: bool,
) -> CommandResult:
    """Change the named parts of a Secret and show it as it is now."""
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    secret = _resolve_secret(instance, overview, target, nothing="Nothing was changed.")
    if isinstance(secret, CommandResult):
        return secret
    name = _name(secret)
    kind = str(secret.get("kind"))
    if (user is not None or value_stdin) and isinstance(secret.get("source"), Mapping):
        return _refused(
            instance,
            f"{name} takes its values from {_source_name(secret)}; change them there. "
            "Nothing was changed.",
        )
    if user is not None and kind != "login":
        return _refused(
            instance,
            f"--user is a login's username; {name} is a {kind} Secret. Nothing was changed.",
        )
    widened = _widening(secret, agents, sinks)
    if widened and os.environ.get(_RUN_AGENT_ENV, "").strip():
        retry = _command(
            instance,
            "update",
            name,
            *(["--agent", *agents] if agents is not None else []),
            *(["--sink", *sinks] if sinks is not None else []),
        )
        return _refused(
            instance,
            "Inside an Agent's Run, agent-secrets update does not grant a Secret to more "
            f"Agents or allow it in more places (here: {widened}). Nothing was changed. The "
            f"user can make this change in {_SETTINGS} or run in their terminal: {retry}",
        )
    values: dict[str, str] = {}
    if value_stdin:
        try:
            values = _read_fields(
                _kind_fields(kind, new=False),
                subject=name,
                value_stdin=True,
                multiline=kind == "text",
                keep_empty=True,
            )
        except _InputError as error:
            return _refused(instance, f"{error} Nothing was changed.")
        if not values:
            return _refused(instance, "No new value was entered. Nothing was changed.")
    if user is not None:
        values["username"] = user
    params: dict[str, Any] = {"id": secret.get("id")}
    if values:
        params["values"] = values
    if agents is not None:
        params["agents"] = list(agents)
    if sinks is not None:
        params["sinks"] = list(sinks)
    if description is not None:
        params["description"] = description
    if expires_at is not None:
        params["expires_at"] = expires_at.isoformat()
    if permanent:
        params["permanent"] = True
    payload = rpc_call(instance, "agent_secrets.update", params)
    if not payload.ok:
        return payload.to_command_result()
    updated = payload.data.get("secret")
    if not isinstance(updated, Mapping):
        return _missing(instance, "secret")
    changed = _changed_parts(secret, updated, values_given=bool(values))
    first = (
        f"Updated the Agent Secret {name}: {', '.join(changed)}."
        if changed
        else f"{name} already had these settings; nothing was changed."
    )
    return CommandResult(
        ok=True,
        message=f"{first}\n{_secret_row(updated)}",
        instance=instance,
        data={"secret": _public_secret(updated), "changed": changed},
    )


def agent_secrets_delete(instance: ServerInstance, target: str) -> CommandResult:
    """Delete a Secret; a name that no Secret has is reported, not an error."""
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    matches = _matches(_items(overview, "secrets"), target)
    if not matches:
        return CommandResult(
            ok=True,
            message=f"{_absent(overview, target)} Nothing was deleted.",
            instance=instance,
            attention=("nothing was deleted",),
            data={"target": target, "deleted": False},
        )
    secret = _one_secret(instance, matches, nothing="Nothing was deleted.")
    if isinstance(secret, CommandResult):
        return secret
    payload = rpc_call(instance, "agent_secrets.delete", {"id": secret.get("id")})
    if not payload.ok:
        return payload.to_command_result()
    name, secret_id = _name(secret), inline_text(secret.get("id"))
    after = (
        f"its entry in {_source_name(secret)} stays."
        if isinstance(secret.get("source"), Mapping)
        else "its stored value cannot be restored."
    )
    return CommandResult(
        ok=True,
        message=f"Deleted the Agent Secret {name} ({secret_id}); {after}",
        instance=instance,
        data={"id": secret.get("id"), "name": secret.get("name"), "deleted": True},
    )


def agent_secrets_reveal(instance: ServerInstance, target: str, field: str | None) -> CommandResult:
    """Print one field's value, the only command whose output carries one."""
    refusal = run_refusal(
        "agent-secrets reveal",
        "vBot shows Secret values only as their references there. Nothing was revealed. The "
        f"user can see the value in {_SETTINGS} or run in their terminal: "
        + _command(instance, "reveal", target, *(["--field", field] if field else [])),
    )
    if refusal is not None:
        return _refused(instance, refusal, before_request=True)
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    secret = _resolve_secret(instance, overview, target, nothing="Nothing was revealed.")
    if isinstance(secret, CommandResult):
        return secret
    names = [str(item.get("name")) for item in _items(secret, "fields")]
    chosen = field.strip().lower() if field else _default_field(names)
    if chosen not in names:
        return _refused(
            instance,
            f"{_name(secret)} has no field {inline_text(chosen)}; its fields are "
            f"{', '.join(inline_text(item) for item in names)}. Nothing was revealed.",
        )
    payload = rpc_call(instance, "agent_secrets.reveal", {"id": secret.get("id"), "field": chosen})
    if not payload.ok:
        return payload.to_command_result()
    value = payload.data.get("value")
    if not isinstance(value, str):
        return _missing(instance, "value")
    return CommandResult(
        ok=True,
        message=value,
        instance=instance,
        data={"id": secret.get("id"), "field": chosen, "value": value},
    )


def agent_secrets_answer(
    instance: ServerInstance,
    target: str,
    *,
    user: str | None,
    permanent: bool,
    expires_at: datetime | None,
    value_stdin: bool,
) -> CommandResult:
    """Store the user's answer to a waiting request; the requesting Agent continues."""
    refusal = run_refusal(
        "agent-secrets answer",
        "requests are the user's to answer, in the form vBot shows them or in their "
        f"terminal: {_command(instance, 'answer', target)}. Nothing was stored.",
    )
    if refusal is not None:
        return _refused(instance, refusal, before_request=True)
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    request = _resolve_request(instance, overview, target, nothing="Nothing was stored.")
    if isinstance(request, CommandResult):
        return request
    kind = str(request.get("kind"))
    name = inline_text(request.get("name"))
    if user is not None and kind != "login":
        return _refused(
            instance,
            f"--user is a login's username; the request asks for a {kind} Secret. "
            "Nothing was stored.",
        )
    try:
        values = _read_fields(
            _kind_fields(kind, new=True),
            subject=name,
            value_stdin=value_stdin,
            multiline=kind == "text",
        )
    except _InputError as error:
        return _refused(instance, f"{error} Nothing was stored.")
    if user is not None:
        values["username"] = user
    params: dict[str, Any] = {"id": request.get("id"), "values": values}
    if permanent:
        params["lifetime"] = "permanent"
    if expires_at is not None:
        params["lifetime"] = "until"
        params["expires_at"] = expires_at.isoformat()
    payload = rpc_call(instance, "agent_secrets.answer", params)
    if not payload.ok:
        return payload.to_command_result()
    secret = payload.data.get("secret")
    if not isinstance(secret, Mapping):
        return _missing(instance, "secret")
    agent = inline_text(request.get("agent_id"))
    return CommandResult(
        ok=True,
        message=f"Answered the request of {agent} for {name}; the Agent continues with it.\n"
        + _secret_row(secret),
        instance=instance,
        data={"request_id": request.get("id"), "secret": _public_secret(secret)},
    )


def agent_secrets_decline(instance: ServerInstance, target: str) -> CommandResult:
    refusal = run_refusal(
        "agent-secrets decline",
        "requests are the user's to answer, in the form vBot shows them or in their "
        f"terminal: {_command(instance, 'decline', target)}. Nothing was changed.",
    )
    if refusal is not None:
        return _refused(instance, refusal, before_request=True)
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    request = _resolve_request(instance, overview, target, nothing="Nothing was changed.")
    if isinstance(request, CommandResult):
        return request
    payload = rpc_call(instance, "agent_secrets.decline", {"id": request.get("id")})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=(
            f"Declined the request of {inline_text(request.get('agent_id'))} for "
            f"{inline_text(request.get('name'))}; the Agent continues without it."
        ),
        instance=instance,
        data={"request_id": request.get("id"), "declined": True},
    )


def agent_secrets_sources(instance: ServerInstance) -> CommandResult:
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    return list_result(
        instance,
        _items(overview, "sources"),
        _format_sources,
        project=lambda rows: {"sources": [_public_source(item) for item in rows]},
    )


def agent_secrets_source_unlock(
    instance: ServerInstance, target: str, *, value_stdin: bool
) -> CommandResult:
    refusal = run_refusal(
        "agent-secrets source unlock",
        f"only the user unlocks a Secret Source, in {_SETTINGS} or in their terminal: "
        f"{_command(instance, 'source', 'unlock', target)}. Nothing was unlocked.",
    )
    if refusal is not None:
        return _refused(instance, refusal, before_request=True)
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    source = _resolve_source(instance, overview, target)
    if isinstance(source, CommandResult):
        return source
    label = inline_text(source.get("label") or source.get("name"))
    fields = [
        _Field(
            name=str(item.get("name")),
            label=inline_text(item.get("label") or item.get("name")),
            concealed=item.get("concealed") is not False,
            optional=item.get("required") is False,
        )
        for item in _items(source, "unlock_fields")
    ]
    try:
        inputs = (
            _read_fields(fields, subject=label, value_stdin=value_stdin, multiline=False)
            if fields
            else {}
        )
    except _InputError as error:
        return _refused(instance, f"{error} Nothing was unlocked.")
    payload = rpc_call(
        instance, "agent_secrets.source_unlock", {"source": source.get("name"), "inputs": inputs}
    )
    if not payload.ok:
        return payload.to_command_result()
    state = payload.data.get("state")
    if state != "available":
        reason = payload.data.get("reason")
        return CommandResult(
            ok=False,
            message=f"{label} is still {inline_text(state)} after unlocking"
            + (f": {inline_text(reason)}." if reason else ".")
            + "\n"
            + _source_row(payload.data),
            instance=instance,
        )
    return CommandResult(
        ok=True,
        message=f"Unlocked {label}.\n{_source_row(payload.data)}",
        instance=instance,
        data=_public_source(payload.data),
    )


def agent_secrets_source_lock(instance: ServerInstance, target: str) -> CommandResult:
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    source = _resolve_source(instance, overview, target)
    if isinstance(source, CommandResult):
        return source
    payload = rpc_call(instance, "agent_secrets.source_lock", {"source": source.get("name")})
    if not payload.ok:
        return payload.to_command_result()
    label = inline_text(source.get("label") or source.get("name"))
    return CommandResult(
        ok=True,
        message=f"Locked {label}; Secrets from it fail until the user unlocks it again.\n"
        + _source_row(payload.data),
        instance=instance,
        data=_public_source(payload.data),
    )


def agent_secrets_source_entries(
    instance: ServerInstance,
    target: str,
    *,
    container: str | None,
    query: str | None,
    offset: int = 0,
    limit: int = ENTRY_LIMIT,
    all_pages: bool = False,
) -> CommandResult:
    if limit < 1:
        return CommandResult(False, "--limit needs a positive integer.", instance, refused=True)
    if offset < 0:
        return CommandResult(
            ok=False, instance=instance, refused=True, message="--offset needs 0 or more."
        )
    overview = _overview(instance)
    if isinstance(overview, CommandResult):
        return overview
    source = _resolve_source(instance, overview, target)
    if isinstance(source, CommandResult):
        return source
    params: dict[str, Any] = {"source": source.get("name")}
    if container is not None:
        params["container"] = container
    payload = rpc_call(instance, "agent_secrets.source_entries", params)
    if not payload.ok:
        return payload.to_command_result()
    label = inline_text(source.get("label") or source.get("name"))
    entries = payload.data.get("entries")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        return _missing(instance, "entries")
    if query:
        needle = query.casefold()
        entries = [item for item in entries if needle in str(item.get("title", "")).casefold()]
    scope = "".join(
        [
            f" in {inline_text(container)}" if container is not None else "",
            f" whose title contains {inline_text(query)!r}" if query else "",
        ]
    )
    page = entries[offset : None if all_pages else offset + limit]
    total = len(entries)
    if not entries:
        heading = f"{label} has no entries{scope}."
    elif not page:
        heading = f"No entries remain at offset {offset} in {label} ({total} matches{scope})."
    else:
        heading = f"{_count(total, 'entry', 'entries')}{scope} in {label}"
        if offset or len(page) < total:
            heading += f"; showing {offset + 1} to {offset + len(page)}"
        heading += ":"
    lines = [heading, *(_entry_row(entry) for entry in page)]
    containers = [inline_text(item) for item in payload.data.get("containers") or ()]
    if containers and container is None:
        lines.append(f"Containers: {', '.join(containers)}")
    if offset + len(page) < total:
        command = _command(
            instance,
            "source",
            "entries",
            str(source.get("name")),
            *((f"--container={container}",) if container is not None else ()),
            *((f"--query={query}",) if query is not None else ()),
            *(("--limit", str(limit)) if limit != ENTRY_LIMIT else ()),
            "--offset",
            str(offset + len(page)),
        )
        lines.append(f"Next: {command}")
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data={
            **public_fields(payload.data, "source", "containers"),
            "entries": [_public_entry(item) for item in page],
            "total": total,
            "next_offset": offset + len(page) if offset + len(page) < total else None,
        },
    )


def _command(instance: ServerInstance, *tokens: str) -> str:
    """A follow-up command line that reaches the same server."""
    return format_command(
        (
            "vbot",
            "agent-secrets",
            *tokens,
            *target_options(instance),
        )
    )
