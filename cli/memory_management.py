"""Pinned Memory management RPC commands for the vBot CLI."""

from __future__ import annotations

from collections.abc import Mapping
from difflib import get_close_matches
from typing import Any

from cli._pagination import grouped_list_result, revision_pages, revision_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_AGENT_NOT_FOUND = "agent_not_found"


def _owner_params(owner_id: str, project: bool) -> dict[str, str]:
    return {"project_id" if project else "agent_id": owner_id}


def _response_scopes(data: Mapping[str, Any]) -> tuple[str, ...]:
    return ("project",) if "project_id" in data else ("agent", "user")


def memory_list(
    instance: ServerInstance, agent_id: str, scope: str | None = None, *, project: bool = False
) -> CommandResult:
    """Return formatted pinned memory entries from `memory.list` RPC."""

    payload = _rpc_call(instance, "memory.list", _owner_params(agent_id, project))
    if not payload.ok:
        return _memory_failure_result(
            instance, agent_id, payload.to_command_result(), project=project
        )
    available = payload.data.get("scopes")
    selected = (scope,) if scope else (("project",) if project else ("agent", "user"))
    if not isinstance(available, dict) or not all(
        isinstance(available.get(name), list)
        and all(isinstance(entry, dict) for entry in available[name])
        for name in selected
    ):
        return CommandResult(
            ok=False,
            instance=instance,
            message="The server returned no valid Memory entries for the requested scopes.",
        )

    def project_page(groups: dict[str, list[Any]]) -> dict[str, Any]:
        return {**payload.data, "scopes": groups}

    return grouped_list_result(
        instance,
        {name: available[name] for name in selected},
        lambda groups: _format_memory_response(
            project_page(groups), verb="pinned memory for", scope=scope, available=available
        ),
        project=project_page,
    )


def _is_unknown_agent(failed: CommandResult) -> bool:
    return failed.failure is not None and failed.failure.code == _AGENT_NOT_FOUND


def _memory_failure_result(
    instance: ServerInstance,
    agent_id: str,
    failed: CommandResult,
    *,
    project: bool = False,
) -> CommandResult:
    """Attach known agents to unknown-agent failures for one-retry fixes."""

    if project or not _is_unknown_agent(failed):
        return failed
    listing = _rpc_call(instance, "agent.list", {})
    agents = listing.data.get("agents") if listing.ok else None
    names: list[str] = []
    if isinstance(agents, list):
        for agent in agents:
            if isinstance(agent, dict) and isinstance(agent.get("id"), str):
                names.append(agent["id"])
    close = get_close_matches(agent_id, names, n=1)
    lines = [failed.message]
    if close:
        lines.append(f"did you mean: {close[0]}")
    if names:
        lines.append(f"available agents: {', '.join(names)}")
    return CommandResult(
        ok=False, message="\n".join(lines), instance=instance, failure=failed.failure
    )


def memory_add(
    instance: ServerInstance,
    agent_id: str,
    scope: str,
    content: str,
    *,
    project: bool = False,
) -> CommandResult:
    """Add one pinned memory entry via `memory.add` RPC."""

    return _memory_mutation(
        instance,
        "memory.add",
        agent_id=agent_id,
        scope=scope,
        content=content,
        verb="added",
        project=project,
    )


def memory_replace(
    instance: ServerInstance,
    agent_id: str,
    scope: str,
    entry_id: int,
    content: str,
    *,
    project: bool = False,
) -> CommandResult:
    """Replace one pinned memory entry's content via `memory.replace` RPC."""

    return _memory_mutation(
        instance,
        "memory.replace",
        agent_id=agent_id,
        scope=scope,
        entry_id=entry_id,
        content=content,
        verb="replaced",
        project=project,
    )


def memory_remove(
    instance: ServerInstance,
    agent_id: str,
    scope: str,
    entry_id: int,
    *,
    project: bool = False,
) -> CommandResult:
    """Remove one pinned memory entry and identify its history when available."""

    return _memory_mutation(
        instance,
        "memory.remove",
        agent_id=agent_id,
        scope=scope,
        entry_id=entry_id,
        verb="removed",
        project=project,
    )


def _memory_mutation(
    instance: ServerInstance,
    method: str,
    *,
    agent_id: str,
    scope: str,
    content: str | None = None,
    entry_id: int | None = None,
    verb: str,
    project: bool = False,
) -> CommandResult:
    params: dict[str, Any] = {**_owner_params(agent_id, project), "scope": scope}
    if entry_id is not None:
        params["entry_id"] = entry_id
    if content is not None:
        params["content"] = content
    payload = _rpc_call(instance, method, params)
    if not payload.ok:
        failed = payload.to_command_result()
        if _is_unknown_agent(failed):
            return _memory_failure_result(instance, agent_id, failed)
        if project and failed.failure is not None and failed.failure.code == "project_not_found":
            return failed
        if (
            entry_id is not None
            and failed.failure
            and failed.failure.code in {"not_found", "domain_error"}
        ):
            return _with_available_entry_ids(instance, agent_id, scope, failed, project=project)
        return failed
    entry = payload.data.get("entry")
    merged = (
        method == "memory.replace"
        and type(payload.data.get("merged_from")) is int
        and payload.data["merged_from"] == entry_id
    )
    if (
        not isinstance(entry, dict)
        or type(entry.get("id")) is not int
        or entry["id"] < 1
        or (entry_id is not None and entry["id"] != entry_id and not merged)
        or entry.get("scope") != scope
        or not isinstance(entry.get("content"), str)
    ):
        return CommandResult(
            ok=False,
            instance=instance,
            message="The server did not confirm the Memory entry. The outcome is unknown.",
        )
    revision = payload.data.get("revision")
    recorded = type(revision) is int and revision > 0
    label = (
        f"{verb} memory entry" if recorded or method == "memory.remove" else "Memory entry present"
    )
    if merged:
        label = f"Merged memory entry {entry_id} with an existing entry"
    lines = [f"{label} in {inline_text(agent_id)} (scope: {scope})", _format_entry(entry)]
    counts = _scope_counts(payload.data)
    if counts is not None:
        lines.append(f"remaining entries: {counts}")
    owner_flags = ("--project",) if project else ()
    if recorded:
        lines.append(f"Revision: {revision}")
    if payload.data.get("refresh_required") is True:
        lines.extend(memory_reload_guidance(instance, agent_id, project))
    elif recorded:
        inspect = ("vbot", "memory", "show", agent_id, str(revision), *owner_flags)
        lines.append("Next: " + format_command((*inspect, *target_options(instance))))
    elif method == "memory.remove":
        history = ("vbot", "memory", "history", agent_id, "--scope", scope, *owner_flags)
        lines.append(
            "The server returned no revision for this removal. Inspect the Memory history."
        )
        lines.append("Next: " + format_command((*history, *target_options(instance))))
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(
            payload.data,
            "agent_id",
            "project_id",
            "entry",
            "revision",
            "merged_from",
            "refresh_required",
            "warning",
        ),
    )


def memory_reload_guidance(instance: ServerInstance, owner_id: str, project: bool) -> list[str]:
    """Recover a failed list refresh without repeating the successful write."""
    owner_flags = ("--project",) if project else ()
    command = ("vbot", "memory", "list", owner_id, *owner_flags, *target_options(instance))
    return [
        "Memory was saved. Reload the list before making another change.",
        "Next: " + format_command(command),
    ]


def _format_memory_response(
    data: object, *, verb: str, scope: str | None = None, available: Mapping[str, Any] | None = None
) -> str:
    if not isinstance(data, dict):
        return "memory unavailable: unexpected RPC result"
    agent_id = _string_or_default(data.get("project_id", data.get("agent_id")), "?")
    scopes = data.get("scopes")
    lines = [f"{verb} {agent_id}:"]
    if not isinstance(scopes, dict):
        lines.append("no entries")
        return "\n".join(lines)
    total = 0
    for scope_name in (scope,) if scope is not None else _response_scopes(data):
        entries = scopes.get(scope_name)
        if not isinstance(entries, list):
            entries = []
        total += len(entries)
        if not entries and available and available.get(scope_name):
            continue
        lines.append(f"{scope_name} scope:")
        if not entries:
            lines.append("  (no entries)")
            continue
        for entry in entries:
            lines.append(f"  {_format_entry(entry)}")
    if total == 0:
        lines.append("no entries")
    return "\n".join(lines)


def _format_entry(entry: Mapping[str, Any]) -> str:
    entry_id = entry.get("id")
    content = inline_text(_string_or_default(entry.get("content"), ""))
    return f"#{inline_text(entry_id)}: {content}"


def _with_available_entry_ids(
    instance: ServerInstance,
    agent_id: str,
    scope: str,
    failed: CommandResult,
    *,
    project: bool = False,
) -> CommandResult:
    """Show the scope's existing entry ids after a failed entry mutation."""

    listing = _rpc_call(instance, "memory.list", _owner_params(agent_id, project))
    if not listing.ok:
        return CommandResult(
            ok=False,
            message=f"{failed.message}\nentry lookup failed: {listing.message}",
            instance=instance,
            failure=failed.failure,
        )
    scopes = listing.data.get("scopes")
    entries = scopes.get(scope) if isinstance(scopes, dict) else None
    ids = (
        [entry.get("id") for entry in entries if isinstance(entry, dict)]
        if isinstance(entries, list)
        else []
    )
    lines = [failed.message]
    if not isinstance(entries, list):
        lines.append("entry lookup returned no valid scope; existing entries are unknown")
    elif ids:
        lines.append(f"existing {scope}-scope entries: {', '.join(str(i) for i in ids)}")
    else:
        lines.append(f"{agent_id} has no {scope}-scope entries")
    return CommandResult(
        ok=False, message="\n".join(lines), instance=instance, failure=failed.failure
    )


def _scope_counts(data: Mapping[str, Any]) -> str | None:
    scopes = data.get("scopes")
    if not isinstance(scopes, dict):
        return None
    parts = []
    for scope_name in _response_scopes(data):
        entries = scopes.get(scope_name)
        count = len(entries) if isinstance(entries, list) else 0
        parts.append(f"{scope_name}={count}")
    return " ".join(parts)


def memory_history(
    instance: ServerInstance,
    agent_id: str,
    scope: str | None,
    limit: int,
    *,
    project: bool = False,
    before: int | None = None,
    all_pages: bool = False,
    before_position: int | None = None,
) -> CommandResult:
    """Return the newest Memory revisions from `memory.history` RPC."""

    params: dict[str, Any] = {**_owner_params(agent_id, project), "limit": limit}
    if scope is not None:
        params["scope"] = scope
    data = revision_pages(
        instance,
        lambda cursor: _rpc_call(instance, "memory.history", {**params, **cursor}),
        limit=limit,
        before=before,
        before_position=before_position,
        supports_positions=True,
        all_pages=all_pages,
    )
    if isinstance(data, CommandResult):
        return _memory_failure_result(instance, agent_id, data, project=project)
    total = data.get("total")
    scope_text = f" ({scope} scope)" if scope is not None else ""

    def render(revisions: list[dict[str, Any]]) -> str:
        if not revisions:
            scope_note = f" before revision {before}" if before is not None else ""
            if before_position is not None:
                scope_note = f" before history row {before_position}"
            return f"no Memory changes recorded for {agent_id}{scope_text}{scope_note}"
        lines = [
            f"Memory history of {agent_id}{scope_text}: {len(revisions)} of {total} revisions, "
            "newest first"
        ]
        for revision in revisions:
            lines.extend(_format_revision(revision))
        if (
            "next_before" not in data
            and "next_before_position" not in data
            and len(revisions) == len(data["revisions"])
            and isinstance(total, int)
            and total > len(revisions)
        ):
            lines.append(f"older revisions: re-run with --limit {total}")
        return "\n".join(lines)

    command = (
        "vbot",
        "memory",
        "history",
        agent_id,
        *(("--project",) if project else ()),
        *(("--scope", scope) if scope is not None else ()),
    )
    return revision_result(instance, data, render, command, limit=limit, all_pages=all_pages)


def memory_show(
    instance: ServerInstance, agent_id: str, revision: int, *, project: bool = False
) -> CommandResult:
    """Return the Memory entries as they were after one revision (`memory.show` RPC)."""

    payload = _rpc_call(
        instance, "memory.show", {**_owner_params(agent_id, project), "revision": revision}
    )
    if not payload.ok:
        return _memory_failure_result(
            instance, agent_id, payload.to_command_result(), project=project
        )
    scopes = payload.data.get("scopes")
    lines = [f"Memory of {agent_id} after revision {revision}:"]
    for scope_name in _response_scopes(payload.data):
        entries = scopes.get(scope_name) if isinstance(scopes, dict) else None
        lines.append(f"{scope_name} scope:")
        if not isinstance(entries, list) or not entries:
            lines.append("  (no entries)")
            continue
        lines.extend(f"  - {inline_text(_string_or_default(entry, ''))}" for entry in entries)
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(payload.data, "agent_id", "project_id", "revision", "scopes"),
    )


def memory_diff(
    instance: ServerInstance,
    agent_id: str,
    from_revision: int,
    to_revision: int | None,
    *,
    project: bool = False,
) -> CommandResult:
    """Return how Memory changed between two revisions (`memory.diff` RPC)."""

    params: dict[str, Any] = {**_owner_params(agent_id, project), "from": from_revision}
    if to_revision is not None:
        params["to"] = to_revision
    payload = _rpc_call(instance, "memory.diff", params)
    if not payload.ok:
        return _memory_failure_result(
            instance, agent_id, payload.to_command_result(), project=project
        )
    target = f"revision {to_revision}" if to_revision is not None else "now"
    changes = payload.data.get("changes")
    lines = [f"Memory of {agent_id} from revision {from_revision} to {target}:"]
    changed = False
    for scope_name in _response_scopes(payload.data):
        scope_changes = changes.get(scope_name) if isinstance(changes, dict) else None
        if not isinstance(scope_changes, list) or not scope_changes:
            continue
        changed = True
        lines.append(f"{scope_name} scope:")
        lines.extend(_format_change(change) for change in scope_changes)
    if not changed:
        lines.append("no differences")
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(payload.data, "agent_id", "project_id", "from", "to", "changes"),
    )


def memory_revert(
    instance: ServerInstance, agent_id: str, revisions: list[int], *, project: bool = False
) -> CommandResult:
    """Take back the changes of one or more revisions (`memory.revert` RPC)."""

    payload = _rpc_call(
        instance, "memory.revert", {**_owner_params(agent_id, project), "revisions": revisions}
    )
    if not payload.ok:
        return _memory_failure_result(
            instance, agent_id, payload.to_command_result(), project=project
        )
    named = ", ".join(str(revision) for revision in revisions)
    noun = "revisions" if len(revisions) > 1 else "revision"
    recorded = _records(payload.data.get("revisions"))
    if not recorded:
        message = f"nothing to revert in {agent_id}: the changes of {noun} {named} are already gone"
        return CommandResult(
            ok=True,
            message=message,
            instance=instance,
            data=public_fields(payload.data, "agent_id", "project_id", "revisions"),
        )
    lines = [f"reverted {noun} {named} in {agent_id}"]
    for revision in recorded:
        lines.extend(_format_revision(revision))
    counts = _scope_counts(payload.data)
    if counts is not None:
        lines.append(f"entries now: {counts}")
    if payload.data.get("refresh_required") is True:
        lines.extend(memory_reload_guidance(instance, agent_id, project))
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(
            payload.data, "agent_id", "project_id", "revisions", "refresh_required", "warning"
        ),
    )


_REVISION_KIND_TEXT = {
    "baseline": "history starts with the existing entries",
    "edit": "changed",
    "external": "file edited outside Memory",
}


def _records(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _format_revision(revision: Mapping[str, Any]) -> list[str]:
    kind = revision.get("kind")
    if kind == "revert":
        reverted = revision.get("reverts")
        targets = ", ".join(str(item) for item in reverted) if isinstance(reverted, list) else "?"
        what = f"revert of revision {targets}"
    else:
        what = _REVISION_KIND_TEXT.get(str(kind), str(kind))
    header = (
        f"revision {revision.get('id')}  {_string_or_default(revision.get('at'), '?')}  "
        f"{_string_or_default(revision.get('scope'), '?')} scope  {what}"
    )
    actor = revision.get("actor")
    if kind in ("edit", "revert") and isinstance(actor, str):
        header += f" by {actor}"
    if revision.get("ambiguous_id") is True:
        header += " (duplicate revision number, unavailable for show, diff or revert)"
    origin = [
        f"{name} {revision[key]}"
        for name, key in (("session", "session_id"), ("run", "run_id"))
        if isinstance(revision.get(key), str)
    ]
    if origin:
        header += f" ({', '.join(origin)})"
    changes = revision.get("changes")
    lines = [header]
    if isinstance(changes, list):
        lines.extend(_format_change(change) for change in changes)
    return lines


def _format_change(change: object) -> str:
    if not isinstance(change, dict):
        return "  ? unreadable change"
    text = inline_text(_string_or_default(change.get("text"), ""))
    op = change.get("op")
    index = change.get("index")
    position = ""
    if type(index) is int and index >= 0:
        side = "after" if op == "added" else "before"
        position = f"[{side} #{index + 1}] "
    if op == "added":
        return f"  + {position}{text}"
    if op == "removed":
        return f"  - {position}{text}"
    previous = inline_text(_string_or_default(change.get("previous"), ""))
    return f"  ~ {position}{previous}\n    -> {text}"
