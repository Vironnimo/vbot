"""Session management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace

from cli._pagination import encode_cursor
from cli._recovery import format_command, target_options
from cli.archive_management import (
    permanent_delete_refusal,
    unfinished_permanent_delete,
)
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

SESSION_TEXT_BUDGET = 10_000
SESSION_CURSOR_ERROR = "RPC result has an invalid Session cursor"
_TITLE_PREVIEW_CHARS = 120


def session_list(
    instance: ServerInstance,
    agent_id: str | None = None,
    *,
    project: str | None = None,
    no_project: bool = False,
    parent: str | None = None,
    parent_agent: str | None = None,
    include_subagents: bool = True,
    include_cron: bool = True,
    include_reflections: bool = True,
    include_channels: bool = True,
    limit: int = 40,
    cursor: dict[str, object] | None = None,
    all_pages: bool = False,
    json_output: bool = False,
) -> CommandResult:
    """Read one bounded Session page, or all pages when explicitly requested."""
    sessions: list[object] = []
    seen = {encode_cursor(cursor)} if cursor is not None else set()
    total_count: int | None = None
    requested_limit = limit
    while True:
        params: dict[str, object] = {
            "limit": limit,
            "include_subagents": include_subagents,
            "include_memory_reflections": include_reflections,
            "include_skill_reflections": include_reflections,
            "include_cron": include_cron,
        }
        if not include_channels:
            params["include_channels"] = False
        if agent_id is not None:
            params["agent_id"] = agent_id
        if project is not None or no_project:
            params["working_project_id"] = project
        if parent is not None:
            params["parent_session_id"] = parent
        if parent_agent is not None:
            params["parent_agent_id"] = parent_agent
        if cursor is not None:
            params["cursor"] = cursor
        payload = _rpc_call(instance, "session.list", params)
        if not payload.ok:
            return _session_list_failure(payload.to_command_result(), json_output)
        page = payload.data.get("sessions")
        if not isinstance(page, list) or any(
            not isinstance(session, dict)
            or not isinstance(session.get("id"), str)
            or not session["id"]
            for session in page
        ):
            return _session_list_failure(
                CommandResult(
                    ok=False, message="RPC result missing usable Session records", instance=instance
                ),
                json_output,
            )
        next_cursor = payload.data.get("next_cursor")
        if next_cursor is not None and not isinstance(next_cursor, dict):
            return _session_list_failure(
                CommandResult(ok=False, message=SESSION_CURSOR_ERROR, instance=instance),
                json_output,
            )
        count = payload.data.get("total_count")
        total_count = (
            count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
        )
        key = encode_cursor(next_cursor) if next_cursor is not None else None
        if key is not None and key in seen:
            return _session_list_failure(
                CommandResult(
                    ok=False,
                    message="Session pagination did not advance; listing stopped",
                    instance=instance,
                ),
                json_output,
            )
        if not all_pages and not json_output:
            message = _format_session_rows(
                instance,
                agent_id,
                page,
                total_count,
                next_cursor,
                limit,
                reduced=limit != requested_limit,
                project=project,
                no_project=no_project,
                parent=parent,
                parent_agent=parent_agent,
                include_subagents=include_subagents,
                include_cron=include_cron,
                include_reflections=include_reflections,
                include_channels=include_channels,
            )
            if len(message) + 1 > SESSION_TEXT_BUDGET:
                if limit <= 1:
                    return _session_list_failure(
                        CommandResult(
                            ok=False,
                            message="A Session record and its continuation exceed "
                            "the text output limit. "
                            "Use --json for complete records.",
                            instance=instance,
                        ),
                        json_output,
                    )
                # Fetch a smaller page from the SAME cursor. Slicing this page
                # would skip unseen Sessions when its server cursor is reused.
                limit = max(1, limit // 2)
                continue
            return CommandResult(ok=True, message=message, instance=instance)
        sessions.extend(page)
        cursor = next_cursor
        if cursor is None or not all_pages:
            break
        assert key is not None
        seen.add(key)
    if json_output:
        payload_data: dict[str, object] = {
            "ok": True,
            "agent_id": agent_id,
            "sessions": sessions,
            "total_count": total_count,
            "next_cursor": encode_cursor(cursor) if cursor is not None else None,
        }
        if project is not None or no_project:
            payload_data["project_id"] = project
        message = json.dumps(payload_data, ensure_ascii=True)
    else:
        message = _format_session_rows(
            instance,
            agent_id,
            sessions,
            total_count,
            cursor,
            limit,
            project=project,
            no_project=no_project,
            parent=parent,
            parent_agent=parent_agent,
            include_subagents=include_subagents,
            include_cron=include_cron,
            include_reflections=include_reflections,
            include_channels=include_channels,
        )
    return CommandResult(ok=True, message=message, instance=instance)


def _session_list_failure(result: CommandResult, json_output: bool) -> CommandResult:
    if not json_output:
        return result
    error: dict[str, object] = {"message": result.message}
    if result.failure is not None:
        error.update(
            code=result.failure.code,
            request_state=result.failure.request_state,
            http_status=result.failure.http_status,
        )
    return replace(result, message=json.dumps({"ok": False, "error": error}, ensure_ascii=True))


def session_create(
    instance: ServerInstance,
    agent_id: str,
    session_id: str | None,
    make_current: bool,
    ssh_directory: dict[str, str] | None = None,
    *,
    working_project: str | None = None,
    workspace: bool = False,
    overrides: dict[str, object] | None = None,
) -> CommandResult:
    """Create a session via `session.create` RPC."""

    params: dict[str, object] = {"agent_id": agent_id}
    if session_id is not None:
        params["session_id"] = session_id
    if make_current:
        params["make_current"] = True
    if ssh_directory is not None:
        params["ssh_directory"] = ssh_directory
    if workspace or working_project is not None:
        params["working_project_id"] = working_project
    if overrides:
        params["agent_overrides"] = overrides

    payload = _rpc_call(instance, "session.create", params)
    if not payload.ok:
        return payload.to_command_result()
    created_id = payload.data.get("session_id")
    if not isinstance(created_id, str) or not created_id:
        return CommandResult(False, "The server did not return the created Session id.", instance)
    current_suffix = " (now current)" if make_current else ""
    where = ""
    if ssh_directory:
        where = f" at {inline_text(ssh_directory['host'])}:{inline_text(ssh_directory['path'])}"
    elif project := payload.data.get("working_project_id"):
        where = f" in Project {inline_text(project)}"
    elif workspace:
        where = " in the Agent's Workspace"
    model_state = (
        f"\nModel overrides: {_model_settings_text(payload.data.get('agent_overrides'))}"
        if overrides
        else ""
    )
    return CommandResult(
        ok=True,
        message=(
            f"created session {inline_text(created_id)} for {inline_text(agent_id)}"
            f"{where}{current_suffix}{model_state}"
        ),
        instance=instance,
        data={
            **public_fields(
                payload.data,
                "agent_id",
                "session_id",
                "working_project_id",
                "ssh_directory",
                "execution",
                "agent_overrides",
            ),
            "made_current": make_current,
        },
    )


def session_delete(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    confirm: bool,
    permanent: bool = False,
) -> CommandResult:
    """Archive a session via `session.delete` RPC, or delete it permanently.

    Without ``permanent`` the session moves into an archive entry that
    ``vbot archive restore`` brings back. Only permanent deletion requires
    explicit ``--yes`` confirmation.
    """

    if permanent and not confirm:
        message = permanent_delete_refusal(
            instance,
            f"session {session_id} for {agent_id}",
            ("vbot", "session", "delete", agent_id, session_id, "--permanent"),
        )
        return CommandResult(ok=False, message=message, instance=instance, refused=True)

    params: dict[str, object] = {"agent_id": agent_id, "session_id": session_id}
    if permanent:
        params["permanent"] = True
    payload = _rpc_call(instance, "session.delete", params)
    if not payload.ok:
        return payload.to_command_result()
    next_id = payload.data.get("next_session_id", "unknown")
    next_session = f"next session: {inline_text(next_id) if next_id else 'none'}"
    subject = f"session {inline_text(session_id)} for {inline_text(agent_id)}"
    if payload.data.get("purged") is True:
        return CommandResult(
            True,
            f"deleted {subject} permanently; {next_session}",
            instance,
            data=public_fields(
                payload.data,
                "agent_id",
                "session_id",
                "next_session_id",
                "archive_entry_id",
                "purged",
                "purge_pending",
                "purge_reason",
            ),
        )
    entry_id = payload.data.get("archive_entry_id")
    if not isinstance(entry_id, str) or not entry_id or inline_text(entry_id) != entry_id:
        return CommandResult(
            False, "The server did not return a usable archive entry id for this Session.", instance
        )
    attention: tuple[str, ...] = ()
    ok = True
    if permanent:
        clause, attention, ok = unfinished_permanent_delete(instance, payload.data, entry_id)
        message = (
            f"deleted {subject} (archived as archive entry {entry_id}), {clause}; {next_session}"
        )
    else:
        message = (
            f"deleted {subject} (archived as archive entry "
            f"{entry_id}); {next_session}; restore with: "
            f"{format_command(('vbot', 'archive', 'restore', entry_id, *target_options(instance)))}"
        )
    return CommandResult(
        ok=ok,
        message=message,
        instance=instance,
        attention=attention,
        data=public_fields(
            payload.data,
            "agent_id",
            "session_id",
            "next_session_id",
            "archive_entry_id",
            "purged",
            "purge_pending",
            "purge_reason",
        ),
    )


def session_link_channel(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    channel_id: str,
    platform_conv_id: str,
) -> CommandResult:
    """Link a session to a channel conversation via `session.link_channel` RPC."""

    params = {
        "agent_id": agent_id,
        "session_id": session_id,
        "channel_id": channel_id,
        "platform_conv_id": platform_conv_id,
    }
    payload = _rpc_call(instance, "session.link_channel", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=(
            f"linked session {inline_text(session_id)} to channel {inline_text(channel_id)} "
            f"({inline_text(platform_conv_id)})"
        ),
        instance=instance,
        data=params,
    )


def session_fork(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    target_agent_id: str | None,
) -> CommandResult:
    """Fork a session via ``session.fork`` RPC."""

    params: dict[str, object] = {"agent_id": agent_id, "session_id": session_id}
    if target_agent_id is not None:
        params["target_agent_id"] = target_agent_id
    payload = _rpc_call(instance, "session.fork", params)
    if not payload.ok:
        return payload.to_command_result()
    session = payload.data.get("session")
    if not isinstance(session, dict) or not isinstance(session.get("id"), str) or not session["id"]:
        return CommandResult(
            ok=False, message="RPC result missing forked session", instance=instance
        )
    fork_id = inline_text(session["id"])
    destination = target_agent_id or agent_id
    source = _json_text(session.get("fork_source"))
    return CommandResult(
        ok=True,
        message=(
            f"forked session {inline_text(session_id)} to {fork_id} for {inline_text(destination)}"
            f"\nfork_source: {source}"
        ),
        instance=instance,
        data={
            "agent_id": destination,
            "session_id": session["id"],
            "fork_source": session.get("fork_source"),
        },
    )


def session_rename(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    title: str,
) -> CommandResult:
    """Set or clear a session title via ``session.rename`` RPC."""

    payload = _rpc_call(
        instance,
        "session.rename",
        {"agent_id": agent_id, "session_id": session_id, "title": title},
    )
    if not payload.ok:
        return payload.to_command_result()
    stored_title = payload.data.get("title")
    title_text = stored_title if isinstance(stored_title, str) and stored_title else "(automatic)"
    resolved_agent = _string_or_default(payload.data.get("agent_id"), agent_id)
    return CommandResult(
        ok=True,
        message=(
            f"renamed session {inline_text(session_id)} for {inline_text(resolved_agent)}"
            f"\ntitle: {inline_text(title_text)}"
        ),
        instance=instance,
        data={"agent_id": resolved_agent, "session_id": session_id, "title": stored_title},
    )


def session_preferences(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    action: str,
    *,
    mode: str | None = None,
    policy: str | None = None,
) -> CommandResult:
    """Read the exact Session's settings, or change one preference in one RPC."""
    params: dict[str, object] = {"agent_id": agent_id, "session_id": session_id}
    if action == "settings":
        method = "session.get"
    elif action in {"pin", "unpin"}:
        method = "session.set_pinned"
        params["pinned"] = action == "pin"
    elif action == "fast-mode":
        method = "session.set_fast_mode"
        params["enabled"] = mode == "on"
    elif action == "notifications":
        method = "session.notification_policy"
        params["policy"] = policy
    else:
        raise ValueError(f"Unsupported Session preference: {action}")
    payload = _rpc_call(instance, method, params)
    if not payload.ok:
        return payload.to_command_result()
    subject = f"Session {inline_text(session_id)} for {inline_text(agent_id)}"
    data = payload.data
    session = data.get("session")
    if action == "settings" and "session" in data and session is None:
        return CommandResult(False, f"{subject} was not found.", instance)
    if action == "settings" and isinstance(session, dict) and session.get("id") == session_id:
        message = "\n".join(
            (
                subject,
                f"Pinned: {'yes' if session.get('pinned_at') else 'no'}",
                f"Fast Mode: {'on' if session.get('fast_mode') else 'off'}",
                f"Notifications: {inline_text(session.get('notification_policy'))}",
                f"Working Project: {inline_text(session.get('working_project_id'))}",
                f"Model overrides: {_model_settings_text(session.get('agent_overrides'))}",
                f"Execution: {_json_text(session.get('execution'))}",
            )
        )
    elif action in {"pin", "unpin"} and "pinned_at" in data:
        message = f"{subject}: {'pinned' if data['pinned_at'] else 'unpinned'}"
    elif action == "fast-mode" and isinstance(data.get("fast_mode"), bool):
        message = f"{subject}: Fast Mode {'on' if data['fast_mode'] else 'off'}"
    elif (
        action == "notifications"
        and isinstance(session, dict)
        and session.get("notification_policy") in ("all", "errors", "muted")
    ):
        message = f"{subject}: notifications {session['notification_policy']}"
    else:
        return CommandResult(
            False, f"The server did not return the requested settings for {subject}.", instance
        )
    return CommandResult(
        True,
        message,
        instance,
        data={
            "agent_id": agent_id,
            "session_id": session_id,
            **public_fields(
                session if isinstance(session, dict) else data,
                "pinned_at",
                "fast_mode",
                "notification_policy",
                "working_project_id",
                "agent_overrides",
                "execution",
            ),
        },
    )


def session_set_model(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    overrides: dict[str, object],
    *,
    remember: bool,
) -> CommandResult:
    """Patch selected Model settings; the server reports the effective values."""
    if not overrides:
        return CommandResult(
            False, "Choose at least one Model setting to change or clear.", instance, refused=True
        )
    if remember and (
        set(overrides) - {"model", "thinking_effort"}
        or ("model" in overrides and overrides["model"] is None)
    ):
        return CommandResult(
            False,
            "--remember accepts an explicit Model or thinking effort. "
            "Omit it to change only this Session.",
            instance,
            refused=True,
        )
    params: dict[str, object] = {
        "agent_id": agent_id,
        "session_id": session_id,
        "agent_overrides": overrides,
    }
    if remember:
        params["remember"] = True
    payload = _rpc_call(instance, "session.set_agent_overrides", params)
    if not payload.ok:
        return payload.to_command_result()
    if not isinstance(payload.data.get("agent_overrides"), dict) or not isinstance(
        payload.data.get("effective"), dict
    ):
        return CommandResult(
            False, "The server did not return the saved Session Model settings.", instance
        )
    scope = (
        f"Updated Model settings for Session {inline_text(session_id)} of {inline_text(agent_id)}"
    )
    if remember:
        scope += " and this Agent's start values for new Sessions"
    return CommandResult(
        True,
        f"{scope}\nModel overrides: {_model_settings_text(payload.data['agent_overrides'])}"
        f"\nEffective: {_json_text(payload.data['effective'])}",
        instance,
        data={
            **public_fields(payload.data, "agent_id", "session_id", "agent_overrides", "effective"),
            "remembered": remember,
        },
    )


def session_set_compaction_policy(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    policy: dict[str, object] | None,
) -> CommandResult:
    """Set or clear a Session Policy override and show effective provenance."""

    payload = _rpc_call(
        instance,
        "session.set_compaction_policy",
        {"agent_id": agent_id, "session_id": session_id, "policy": policy},
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=(
            f"updated Session Policy for {session_id} ({agent_id})\n"
            f"override: {_json_text(payload.data.get('override'))}\n"
            f"effective: {_json_text(payload.data.get('effective'))}\n"
            f"source: {_string_or_default(payload.data.get('source'), '?')}"
        ),
        instance=instance,
        data=public_fields(
            payload.data, "agent_id", "session_id", "override", "effective", "source"
        ),
    )


def _format_session_rows(
    instance: ServerInstance,
    agent_id: str | None,
    sessions: Sequence[object],
    total_count: int | None,
    cursor: dict[str, object] | None,
    limit: int,
    *,
    reduced: bool = False,
    project: str | None = None,
    no_project: bool = False,
    parent: str | None = None,
    parent_agent: str | None = None,
    include_subagents: bool = True,
    include_cron: bool = True,
    include_reflections: bool = True,
    include_channels: bool = True,
) -> str:
    count = len(sessions)
    total = f" of {total_count}" if total_count is not None and total_count >= count else ""
    if project is not None:
        scope = f" in Project {inline_text(project)}"
    elif no_project:
        scope = " without a registered Working Project"
    elif agent_id is not None:
        scope = f" for {inline_text(agent_id)}"
    else:
        scope = " across Agents"
    if parent is not None:
        scope += f"; direct Sub-Agents of {inline_text(parent)}"
    excluded = [
        label
        for included, label in (
            (include_subagents, "subagents"),
            (include_cron, "cron"),
            (include_reflections, "reflections"),
            (include_channels, "channels"),
        )
        if not included
    ]
    if excluded:
        scope += f" (excluding {', '.join(excluded)})"
    lines = [f"sessions{scope}: showing {count}{total}, newest activity first"]
    if total_count is not None and total_count < count:
        lines.append(
            f"Note: the Session count changed while paging; the server now reports {total_count}."
        )
    if reduced:
        lines.append(f"Note: page size reduced to {limit} to fit the text output limit.")
    previews = any(len(_session_title(session)) > _TITLE_PREVIEW_CHARS for session in sessions)
    if previews:
        lines.append(
            "Note: long titles are previews ending in ...; --json includes complete records."
        )
    for session in sessions:
        lines.append(_format_session_row(session))
    if cursor is not None:
        continuation = (
            "vbot",
            "session",
            "list",
            *(("--agent", agent_id) if agent_id is not None else ()),
            *(("--project", project) if project is not None else ()),
            *(("--no-project",) if no_project else ()),
            *(("--parent", parent) if parent is not None else ()),
            *(("--parent-agent", parent_agent) if parent_agent is not None else ()),
            *(("--no-subagents",) if not include_subagents else ()),
            *(("--no-cron",) if not include_cron else ()),
            *(("--no-reflections",) if not include_reflections else ()),
            *(("--no-channels",) if not include_channels else ()),
            "--limit",
            str(limit),
            "--cursor",
            encode_cursor(cursor),
            *target_options(instance),
        )
        lines.append(f"Next: {format_command(continuation)}")
    return "\n".join(lines)


def _session_title(session: object) -> str:
    if not isinstance(session, dict):
        return ""
    title = session.get("title") or session.get("auto_title")
    return inline_text(title) if isinstance(title, str) else ""


def _format_session_row(session: object) -> str:
    if not isinstance(session, dict):
        return "- invalid session entry"

    session_id = _string_or_default(session.get("id"), "?")
    last_active_at = _string_or_default(session.get("last_active_at"), "-")
    fields = [f"- id={inline_text(session_id)}", f"last_active_at={inline_text(last_active_at)}"]
    if session.get("pinned_at"):
        fields.append("pinned=yes")
    owner = session.get("agent_address")
    if isinstance(owner, str):
        fields.append(f"agent={inline_text(owner)}")
    kinds = session.get("run_kinds")
    kind = (
        "subagent"
        if session.get("is_subagent_session") or session.get("subagent_parent")
        else ",".join(str(k) for k in kinds)
        if isinstance(kinds, list) and kinds
        else "conversation"
    )
    fields.append(f"type={inline_text(kind)}")
    activity = session.get("activity_state")
    if isinstance(activity, str) and activity:
        fields.append(f"activity={inline_text(activity)}")
    last_run = session.get("latest_completion_status")
    if isinstance(last_run, str) and last_run:
        fields.append(f"last_run={inline_text(last_run)}")
    if title := _session_title(session):
        if len(title) > _TITLE_PREVIEW_CHARS:
            title = title[:_TITLE_PREVIEW_CHARS] + "..."
        fields.append(f"title={json.dumps(title, ensure_ascii=False)}")
    source_channel_id = session.get("source_channel_id")
    if isinstance(source_channel_id, str) and source_channel_id:
        fields.append(f"channel={inline_text(source_channel_id)}")
    if "compaction_policy_override" in session:
        source = (
            "override" if session.get("compaction_policy_override") is not None else "inherited"
        )
        fields.append(f"compaction={source}")
    return record_fields(fields)


def _model_settings_text(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    fields = ("model", "thinking_effort", "temperature", "top_p")
    return _json_text({field: value[field] for field in fields if field in value})


def _json_text(value: object) -> str:
    if value is None:
        return "-"
    return inline_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
