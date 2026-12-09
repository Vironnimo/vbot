"""CLI argument translation for Agents, Projects, Sessions, chat, the data store and
Agent Secrets."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any, Literal

from cli import agent_secret_management as secrets
from cli._input import _read_secret, _read_stdin_utf8, _read_text_file, stdin_is_terminal
from cli._roster_order import reorder_roster
from cli.agent_management import PermissionEdit, agent_soul
from cli.archive_management import archive_list, archive_purge, archive_restore, archive_show
from cli.chat_management import ChatRequest, chat
from cli.data_store_management import (
    data_store_compact,
    data_store_config_backup_list,
    data_store_config_backup_restore,
    data_store_config_backup_show,
    data_store_convert,
    data_store_incident_acknowledge,
    data_store_secrets_convert,
    data_store_secrets_list,
    data_store_secrets_reset,
    data_store_secrets_set,
    data_store_secrets_status,
    data_store_secrets_unset,
    data_store_snapshot_create,
    data_store_snapshot_list,
    data_store_snapshot_restore,
    data_store_snapshot_verify,
    data_store_status,
    data_store_unregister,
)
from cli.formatting import inline_text
from cli.project_management import (
    project_add,
    project_clear_override,
    project_detect,
    project_list,
    project_remove,
    project_set,
    project_set_override,
    project_show,
)
from cli.server_management import CommandResult, ServerInstance
from cli.session_management import (
    _session_list_failure,
    session_create,
    session_delete,
    session_fork,
    session_link_channel,
    session_list,
    session_preferences,
    session_rename,
    session_set_compaction_policy,
    session_set_model,
)
from cli.session_reads import session_search, session_show, session_usage


def dispatch_agent_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_agents: Callable[[ServerInstance], CommandResult],
    show_agent: Callable[[ServerInstance, str], CommandResult],
    create_agent: Callable[[ServerInstance, str, str, dict[str, Any]], CommandResult],
    update_agent: Callable[[ServerInstance, str, dict[str, Any]], CommandResult],
    rename_agent: Callable[[ServerInstance, str, str], CommandResult],
    delete_agent: Callable[[ServerInstance, str, bool, bool], CommandResult],
) -> CommandResult:
    """Dispatch one parsed agent command against the server RPC client."""

    if args.command == "list":
        return list_agents(instance)
    if args.command == "show":
        return show_agent(instance, args.id)
    if args.command == "soul":
        content = None
        if args.soul_command == "set":
            try:
                if args.stdin:
                    if stdin_is_terminal():
                        raise ValueError("Pipe UTF-8 text into --stdin or pass --file <path>.")
                    content = _read_stdin_utf8(preserve_newlines=True)
                else:
                    content = _read_text_file(args.content_file, preserve_newlines=True)
            except UnicodeDecodeError:
                return CommandResult(
                    False, "SOUL.md input must be UTF-8 on stdin.", instance, refused=True
                )
            except (OSError, ValueError) as error:
                return CommandResult(
                    False,
                    f"Cannot read SOUL.md input: {inline_text(error)}",
                    instance,
                    refused=True,
                )
        return agent_soul(
            instance, args.id, revision=getattr(args, "revision", None), content=content
        )
    placement = getattr(args, "placement", None)
    owner = getattr(args, "owner", None)
    if (placement == "private") != bool(owner) or (owner is not None and placement != "private"):
        return CommandResult(
            ok=False,
            message="--owner is required exactly with --placement private. Nothing was changed.",
            instance=instance,
            refused=True,
        )
    tool_access_error = _agent_tool_access_args_error(args)
    if tool_access_error is not None:
        return CommandResult(ok=False, message=tool_access_error, instance=instance, refused=True)
    if args.command == "create":
        return create_agent(instance, args.id, args.name, _agent_changes_from_args(args))
    if args.command == "update":
        return update_agent(instance, args.id, _agent_changes_from_args(args))
    if args.command == "rename":
        return rename_agent(instance, args.id, args.new_id)
    if args.command == "reorder":
        return reorder_roster(instance, "agent", args.ids)
    if args.command == "delete":
        return delete_agent(instance, args.id, args.permanent, args.yes)
    raise ValueError(f"Unsupported agent command: {args.command}")


def _agent_tool_access_args_error(args: argparse.Namespace) -> str | None:
    mode = getattr(args, "tool_access_mode", None)
    allowed = getattr(args, "tool_allow", None)
    denied = getattr(args, "tool_deny", None)
    if mode is None and (allowed is not None or denied is not None):
        return "--tool-allow and --tool-deny require --tool-access-mode"
    if allowed is not None and mode != "selected":
        return "--tool-allow is valid only with --tool-access-mode selected"
    if (
        getattr(args, "tools_on_demand", None) is None
        and getattr(args, "always_loaded", None) is not None
    ):
        return "--always-loaded requires --tools-on-demand"
    permissions = getattr(args, "permissions", None)
    adds_rules = bool(getattr(args, "allow_rule", None) or getattr(args, "deny_rule", None))
    if getattr(args, "permission_profile", None) is not None and (
        permissions is not None or adds_rules or getattr(args, "clear_permissions", False)
    ):
        return (
            "Choose --permission-profile on its own, or use the individual permission flags "
            "(--permissions, --allow-rule, --deny-rule, --clear-permissions)."
        )
    if getattr(args, "clear_permissions", False) and (permissions is not None or adds_rules):
        return (
            "--clear-permissions removes the agent's own rules; leave out --permissions, "
            "--allow-rule and --deny-rule, or drop --clear-permissions"
        )
    if permissions == "full_access" and adds_rules:
        return (
            "--permissions full-access lifts every limit, so it takes no --allow-rule or "
            "--deny-rule; choose work-dir, work-dir-read-only or a JSON object"
        )
    return None


def _agent_changes_from_args(args: argparse.Namespace) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if args.placement is not None:
        changes["placement"] = {"kind": args.placement}
        if args.placement == "private":
            changes["placement"]["owner_id"] = args.owner
    if args.command == "update" and getattr(args, "name", None) is not None:
        changes["name"] = args.name
    if getattr(args, "description", None) is not None:
        changes["description"] = args.description
    if getattr(args, "clear_model", False):
        changes["model"] = ""
    elif args.model is not None:
        changes["model"] = args.model
    if getattr(args, "clear_fallback_models", False):
        changes["fallback_models"] = []
    elif getattr(args, "fallback_models", None) is not None:
        changes["fallback_models"] = list(args.fallback_models)
    if args.clear_temperature:
        changes["temperature"] = None
    elif args.temperature is not None:
        changes["temperature"] = args.temperature
    if args.clear_top_p:
        changes["top_p"] = None
    elif args.top_p is not None:
        changes["top_p"] = args.top_p
    if args.clear_thinking_effort:
        changes["thinking_effort"] = None
    elif args.thinking_effort is not None:
        changes["thinking_effort"] = args.thinking_effort
    if args.memory_prompt_mode is not None:
        changes["memory_prompt_mode"] = args.memory_prompt_mode
    if args.project_memory is not None:
        changes["project_memory_enabled"] = args.project_memory == "true"
    if args.custom_system_prompt is not None:
        changes["custom_system_prompt_enabled"] = args.custom_system_prompt == "true"
    if args.librarian is not None:
        changes["librarian_enabled"] = args.librarian == "true"
    if (
        args.tool_access_mode is not None
        or args.tool_allow is not None
        or args.tool_deny is not None
    ):
        tool_access: dict[str, Any] = {}
        if args.tool_access_mode is not None:
            tool_access["mode"] = args.tool_access_mode
        if args.tool_access_mode == "selected":
            tool_access["allowed"] = list(args.tool_allow or [])
        elif args.tool_allow is not None:
            tool_access["allowed"] = list(args.tool_allow)
        if args.tool_deny is not None:
            tool_access["denied"] = list(args.tool_deny)
        changes["tool_access"] = tool_access
    tools_on_demand = getattr(args, "tools_on_demand", None)
    if tools_on_demand is not None:
        # The flags replace the agent's own setting; a part they leave out follows the
        # shared default, and a setting with neither part is removed.
        tool_loading: dict[str, Any] = {}
        if tools_on_demand != "default":
            tool_loading["on_demand"] = tools_on_demand == "on"
        always_loaded = getattr(args, "always_loaded", None)
        if always_loaded is not None:
            tool_loading["always_loaded"] = list(always_loaded)
        changes["tool_loading"] = tool_loading or None
    permission_edit = _permission_edit_from_args(args)
    if permission_edit is not None:
        changes["permission_rules"] = permission_edit
        if permission_edit.clear:
            changes["permission_profile"] = None
    if args.permission_profile is not None:
        changes["permission_profile"] = args.permission_profile
    if args.allowed_skills is not None:
        changes["allowed_skills"] = list(args.allowed_skills)
    if args.excluded_skills is not None:
        changes["excluded_skills"] = list(args.excluded_skills)
    if getattr(args, "context_commands", None) is not None:
        changes["context_commands"] = list(args.context_commands)
    if args.subagent_allow is not None:
        if args.command == "create":
            changes["tools"] = {"subagent": {"allowed_agents": list(args.subagent_allow)}}
        else:
            changes["subagent_allow"] = list(args.subagent_allow)
    if getattr(args, "clear_compaction_policy", False):
        changes["compaction_policy"] = None
    elif args.compaction_policy is not None:
        changes["compaction_policy"] = args.compaction_policy
    if getattr(args, "default_workspace", False):
        changes["workspace"] = None
    elif getattr(args, "workspace", None) is not None:
        changes["workspace"] = args.workspace
    if getattr(args, "copy_workspace_files", False):
        changes["copy_workspace_identity_files"] = True
    if getattr(args, "clear_project", False):
        changes["root_project_id"] = None
    elif getattr(args, "project", None) is not None:
        changes["root_project_id"] = args.project
    if getattr(args, "current_session_id", None) is not None:
        changes["current_session_id"] = args.current_session_id
    return changes


def _permission_edit_from_args(args: argparse.Namespace) -> PermissionEdit | None:
    permissions = getattr(args, "permissions", None)
    allow = tuple(getattr(args, "allow_rule", None) or ())
    deny = tuple(getattr(args, "deny_rule", None) or ())
    clear = bool(getattr(args, "clear_permissions", False))
    if permissions is None and not (allow or deny or clear):
        return None
    if isinstance(permissions, dict):
        return PermissionEdit(rules=permissions, allow=allow, deny=deny)
    return PermissionEdit(preset=permissions, allow=allow, deny=deny, clear=clear)


def _ssh_directory(args: argparse.Namespace) -> dict[str, str] | None:
    return {"host": args.ssh[0], "path": args.ssh[1]} if args.ssh else None


def dispatch_project_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    add_project_fn: Callable[
        [ServerInstance, str | None, dict[str, Any]], CommandResult
    ] = project_add,
    list_projects_fn: Callable[[ServerInstance], CommandResult] = project_list,
    show_project_fn: Callable[[ServerInstance, str], CommandResult] = project_show,
    set_project_fn: Callable[[ServerInstance, str, dict[str, Any]], CommandResult] = project_set,
    set_override_fn: Callable[
        [ServerInstance, str, str, str, str], CommandResult
    ] = project_set_override,
    clear_override_fn: Callable[
        [ServerInstance, str, str, str], CommandResult
    ] = project_clear_override,
    remove_project_fn: Callable[
        [ServerInstance, str, bool, bool, bool], CommandResult
    ] = project_remove,
) -> CommandResult:
    """Dispatch one parsed project command against the server RPC client."""

    if args.command == "add":
        return add_project_fn(instance, args.cwd, _project_add_fields_from_args(args))
    if args.command == "list":
        return list_projects_fn(instance)
    if args.command == "reorder":
        return reorder_roster(instance, "project", args.ids)
    if args.command == "show":
        return show_project_fn(instance, args.id)
    if args.command == "set":
        return set_project_fn(instance, args.id, _project_set_changes_from_args(args))
    if args.command == "set-override":
        return set_override_fn(instance, args.id, args.agent, args.field, args.value)
    if args.command == "clear-override":
        return clear_override_fn(instance, args.id, args.agent, args.field)
    if args.command == "rm":
        return remove_project_fn(
            instance, args.id, args.copy_rooted_agent_files, args.permanent, args.yes
        )
    if args.command == "detect":
        return project_detect(instance, args.cwd, _ssh_directory(args))
    raise ValueError(f"Unsupported project command: {args.command}")


def _project_add_fields_from_args(args: argparse.Namespace) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if ssh := _ssh_directory(args):
        fields["ssh_directory"] = ssh
    if args.name is not None:
        fields["display_name"] = args.name
    if args.default_agent is not None:
        fields["default_agent"] = args.default_agent
    if args.default_model is not None:
        fields["default_model"] = args.default_model
    _apply_project_default_knobs(args, fields)
    if args.sources is not None:
        fields["sources"] = args.sources
    if args.model_mappings is not None:
        fields["model_mappings"] = args.model_mappings
    if args.auto_load is not None:
        fields["auto_load"] = list(args.auto_load)
    _apply_project_instruction_switches(args, fields)
    _apply_project_capability_fields(args, fields)
    return fields


def _project_set_changes_from_args(args: argparse.Namespace) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if ssh := _ssh_directory(args):
        changes["ssh_directory"] = ssh
    elif args.cwd is not None:
        changes["cwd"] = args.cwd
    if args.name is not None:
        changes["display_name"] = args.name
    if args.clear_default_agent:
        changes["default_agent"] = None
    elif args.default_agent is not None:
        changes["default_agent"] = args.default_agent
    if args.clear_default_model:
        changes["default_model"] = None
    elif args.default_model is not None:
        changes["default_model"] = args.default_model
    _apply_project_default_knobs(args, changes)
    if args.sources is not None:
        changes["sources"] = args.sources
    if args.model_mappings is not None:
        changes["model_mappings"] = args.model_mappings
    if args.auto_load is not None:
        changes["auto_load"] = list(args.auto_load)
    if args.context_commands is not None:
        changes["context_commands"] = list(args.context_commands)
    _apply_project_instruction_switches(args, changes)
    _apply_project_capability_fields(args, changes)
    return changes


def _apply_project_instruction_switches(args: argparse.Namespace, target: dict[str, Any]) -> None:
    if getattr(args, "memory", None) is not None:
        target["memory_enabled"] = args.memory == "on"
    for switch in ("auto_instructions", "folder_instructions"):
        value = getattr(args, switch, None)
        if value is not None:
            target[switch] = value == "on"


def _apply_project_capability_fields(args: argparse.Namespace, target: dict[str, Any]) -> None:
    value = getattr(args, "disabled_project_skills", None)
    if value is not None:
        target["skills_project_disabled"] = list(value)


def _apply_project_default_knobs(args: argparse.Namespace, target: dict[str, Any]) -> None:
    """Map the sampling/thinking flags into a project add/set payload.

    Mirrors ``_agent_changes_from_args``: a ``--clear-*`` flag wins and sends
    ``null`` (fall through to the global default); otherwise a provided value is
    sent.
    """
    if args.clear_default_temperature:
        target["default_temperature"] = None
    elif args.default_temperature is not None:
        target["default_temperature"] = args.default_temperature
    if args.clear_default_top_p:
        target["default_top_p"] = None
    elif args.default_top_p is not None:
        target["default_top_p"] = args.default_top_p
    if args.clear_default_thinking_effort:
        target["default_thinking_effort"] = None
    elif args.default_thinking_effort is not None:
        target["default_thinking_effort"] = args.default_thinking_effort


def dispatch_session_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_sessions_fn: Callable[[ServerInstance, str | None], CommandResult] = session_list,
    create_session_fn: Callable[..., CommandResult] = session_create,
    delete_session_fn: Callable[
        [ServerInstance, str, str, bool, bool], CommandResult
    ] = session_delete,
    link_session_fn: Callable[
        [ServerInstance, str, str, str, str], CommandResult
    ] = session_link_channel,
    fork_session_fn: Callable[[ServerInstance, str, str, str | None], CommandResult] = session_fork,
    rename_session_fn: Callable[[ServerInstance, str, str, str], CommandResult] = session_rename,
    set_session_policy_fn: Callable[
        [ServerInstance, str, str, dict[str, object] | None], CommandResult
    ] = session_set_compaction_policy,
) -> CommandResult:
    """Dispatch one parsed session command against the server RPC client."""

    if args.command.startswith("permissions-"):
        from cli.approval_management import dispatch_session_permissions

        return dispatch_session_permissions(args, instance)

    if args.command == "show":
        return session_show(
            instance,
            args.session,
            agent_id=args.agent,
            summary=args.summary,
            limit=args.limit,
            cursor=args.cursor,
            run_id=args.run,
            entry=args.entry,
            offset=args.offset,
            all_pages=args.all,
            json_output=args.json,
        )
    if args.command == "usage":
        return session_usage(instance, args.sessions, agent_id=args.agent, json_output=args.json)
    if args.command == "search":
        return session_search(
            instance,
            args.agent,
            args.session,
            args.query,
            own=args.own,
            after_entry=args.after_entry,
            limit=args.limit,
            cursor=args.cursor,
            all_pages=args.all,
            json_output=args.json,
        )
    if args.command == "list":
        if (
            args.agent is not None
            and args.agent_filter is not None
            and args.agent != args.agent_filter
        ):
            return _session_list_failure(
                CommandResult(
                    ok=False,
                    message="Conflicting Agent filters; use one --agent",
                    instance=instance,
                    refused=True,
                ),
                args.json,
            )
        agent = args.agent_filter if args.agent_filter is not None else args.agent
        if args.project is not None and agent is not None:
            return _session_list_failure(
                CommandResult(
                    ok=False,
                    message="--project cannot be combined with --agent; choose one scope.",
                    instance=instance,
                    refused=True,
                ),
                args.json,
            )
        if args.project is not None and (args.parent is not None or args.parent_agent is not None):
            parent_flags = " and ".join(
                flag
                for flag, value in (
                    ("--parent", args.parent),
                    ("--parent-agent", args.parent_agent),
                )
                if value is not None
            )
            return _session_list_failure(
                CommandResult(
                    ok=False,
                    message=f"--project cannot be combined with {parent_flags}. Choose one scope.",
                    instance=instance,
                    refused=True,
                ),
                args.json,
            )
        if args.parent is not None and args.no_subagents:
            return _session_list_failure(
                CommandResult(
                    ok=False,
                    message=(
                        "--parent lists Sub-Agent Sessions and cannot be combined with "
                        "--no-subagents."
                    ),
                    instance=instance,
                    refused=True,
                ),
                args.json,
            )
        if (
            args.limit != 40
            or args.cursor is not None
            or args.all
            or args.json
            or args.project is not None
            or args.parent
            or args.parent_agent
            or args.no_subagents
            or args.no_cron
            or args.no_reflections
            or args.no_channels
        ):
            return session_list(
                instance,
                agent,
                project=args.project,
                limit=args.limit,
                cursor=args.cursor,
                all_pages=args.all,
                json_output=args.json,
                parent=args.parent,
                parent_agent=args.parent_agent,
                include_subagents=not args.no_subagents,
                include_cron=not args.no_cron,
                include_reflections=not args.no_reflections,
                include_channels=not args.no_channels,
            )
        return list_sessions_fn(instance, agent)
    if args.command in {"create", "model"}:
        overrides: dict[str, object] = {}
        for field in ("model", "thinking_effort", "temperature", "top_p"):
            if getattr(args, "clear_" + field, False):
                overrides[field] = None
            elif (value := getattr(args, field)) is not None:
                overrides[field] = value
        if args.command == "create":
            initial: dict[str, Any] = {}
            if args.working_project is not None or args.workspace:
                initial.update(working_project=args.working_project, workspace=args.workspace)
            if overrides:
                initial["overrides"] = overrides
            return create_session_fn(
                instance,
                args.agent,
                args.id,
                args.make_current,
                _ssh_directory(args),
                **initial,
            )
        return session_set_model(
            instance, args.agent, args.session, overrides, remember=args.remember
        )
    if args.command in {"settings", "pin", "unpin", "fast-mode", "notifications"}:
        return session_preferences(
            instance,
            args.agent,
            args.session,
            args.command,
            mode=getattr(args, "mode", None),
            policy=getattr(args, "policy", None),
        )
    if args.command == "delete":
        return delete_session_fn(instance, args.agent, args.session, args.yes, args.permanent)
    if args.command == "fork":
        return fork_session_fn(instance, args.agent, args.session, args.target_agent)
    if args.command == "rename":
        return rename_session_fn(instance, args.agent, args.session, args.title or "")
    if args.command == "set-compaction-policy":
        return set_session_policy_fn(instance, args.agent, args.session, args.policy)
    if args.command == "link-channel":
        return link_session_fn(instance, args.agent, args.session, args.channel, args.conversation)
    raise ValueError(f"Unsupported session command: {args.command}")


def dispatch_archive_command(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    """Dispatch one parsed archive command against the server RPC client."""

    if args.command == "list":
        return archive_list(
            instance,
            kind=args.kind,
            agent_id=args.agent,
            project_id=args.project,
            limit=args.limit,
            cursor=args.cursor,
            all_pages=args.all,
        )
    if args.command == "show":
        return archive_show(
            instance, args.entry_id, limit=args.limit, offset=args.offset, all_pages=args.all
        )
    if args.command == "restore":
        return archive_restore(instance, args.entry_id, args.target_id)
    if args.command == "purge":
        return archive_purge(
            instance,
            args.entry_ids,
            all_matching=args.all,
            kind=args.kind,
            agent_id=args.agent,
            project_id=args.project,
            confirm=args.yes,
        )
    raise ValueError(f"Unsupported archive command: {args.command}")


def dispatch_chat_command(
    args: argparse.Namespace, instance: ServerInstance, *, agent_call: bool
) -> CommandResult:
    """Send one message to an Agent Session and follow the Run it starts."""
    content_mode: Literal["command", "message"] | None = None
    if args.slash_command:
        content_mode = "command"
    elif agent_call:
        content_mode = "message"
    overrides: dict[str, Any] = {}
    if args.model is not None:
        overrides["model"] = args.model
    if args.thinking_effort is not None:
        overrides["thinking_effort"] = args.thinking_effort
    if args.temperature is not None:
        overrides["temperature"] = args.temperature
    if args.top_p is not None:
        overrides["top_p"] = args.top_p
    return chat(
        instance,
        ChatRequest(
            agent=args.agent,
            prompt=args.prompt,
            prompt_file=args.prompt_file,
            wait_seconds=args.wait,
            content_mode=content_mode,
            session_id=args.session,
            continue_latest=args.continue_latest,
            overrides=overrides,
            working_project_id=args.working_project,
            ssh_directory=_ssh_directory(args),
            workspace=args.workspace,
            ephemeral=args.ephemeral,
            attachments=tuple(args.attachments),
            json_output=args.json,
        ),
    )


def dispatch_data_store_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    status_fn: Callable[..., CommandResult] = data_store_status,
    snapshot_list_fn: Callable[[ServerInstance], CommandResult] = data_store_snapshot_list,
    snapshot_create_fn: Callable[[ServerInstance, str], CommandResult] = data_store_snapshot_create,
    snapshot_verify_fn: Callable[[ServerInstance, str], CommandResult] = data_store_snapshot_verify,
    snapshot_restore_fn: Callable[..., CommandResult] = data_store_snapshot_restore,
    incident_acknowledge_fn: Callable[
        [ServerInstance, str], CommandResult
    ] = data_store_incident_acknowledge,
    unregister_fn: Callable[[ServerInstance, str, bool], CommandResult] = data_store_unregister,
    config_backup_list_fn: Callable[
        [ServerInstance], CommandResult
    ] = data_store_config_backup_list,
    config_backup_show_fn: Callable[
        [ServerInstance, str], CommandResult
    ] = data_store_config_backup_show,
    config_backup_restore_fn: Callable[..., CommandResult] = data_store_config_backup_restore,
    secrets_status_fn: Callable[[ServerInstance], CommandResult] = data_store_secrets_status,
    convert_fn: Callable[[ServerInstance, bool], CommandResult] = data_store_convert,
    secrets_convert_fn: Callable[
        [ServerInstance, bool], CommandResult
    ] = data_store_secrets_convert,
    secrets_reset_fn: Callable[[ServerInstance, bool], CommandResult] = data_store_secrets_reset,
    secrets_list_fn: Callable[[ServerInstance], CommandResult] = data_store_secrets_list,
    secrets_set_fn: Callable[[ServerInstance, str, str], CommandResult] = data_store_secrets_set,
    secrets_unset_fn: Callable[[ServerInstance, str], CommandResult] = data_store_secrets_unset,
    read_secret_fn: Callable[[str], str] = _read_secret,
) -> CommandResult:
    """Dispatch operator controls for the canonical databases, configuration backups
    and the Secret Store."""

    if args.command == "status":
        return status_fn(instance, verify_search=args.verify_search)
    if args.command == "compact":
        return data_store_compact(instance, args.name, args.yes)
    if args.command == "snapshot":
        if args.snapshot_command == "list":
            return snapshot_list_fn(instance)
        if args.snapshot_command == "create":
            return snapshot_create_fn(instance, args.reason)
        if args.snapshot_command == "verify":
            return snapshot_verify_fn(instance, args.snapshot_id)
        if args.snapshot_command == "restore":
            return snapshot_restore_fn(
                instance,
                args.snapshot_id,
                args.yes,
                args.database,
                documents=args.documents,
                complete=args.all,
            )
    if args.command == "config-backup":
        if args.config_backup_command == "list":
            return config_backup_list_fn(instance)
        if args.config_backup_command == "show":
            return config_backup_show_fn(instance, args.backup_id)
        if args.config_backup_command == "restore":
            return config_backup_restore_fn(
                instance, args.backup_id, args.yes, args.file, complete=args.all
            )
    if args.command == "incident" and args.incident_command == "acknowledge":
        return incident_acknowledge_fn(instance, args.incident_id)
    if args.command == "unregister":
        return unregister_fn(instance, args.name, args.yes)
    if args.command == "convert":
        return convert_fn(instance, args.yes)
    if args.command == "secrets":
        if args.secrets_command == "list":
            return secrets_list_fn(instance)
        if args.secrets_command == "set":
            try:
                value = read_secret_fn(f"Value of {args.name} (not shown): ")
            except (OSError, UnicodeError, EOFError) as exc:
                return CommandResult(
                    ok=False,
                    message=f"cannot read the value: {exc}",
                    instance=instance,
                    refused=True,
                )
            return secrets_set_fn(instance, args.name, value)
        if args.secrets_command == "unset":
            return secrets_unset_fn(instance, args.name)
        if args.secrets_command == "status":
            return secrets_status_fn(instance)
        if args.secrets_command == "convert":
            return secrets_convert_fn(instance, args.yes)
        if args.secrets_command == "reset":
            return secrets_reset_fn(instance, args.yes)
    raise ValueError(f"Unsupported data-store command: {args.command}")


def dispatch_agent_secrets_command(
    args: argparse.Namespace, instance: ServerInstance
) -> CommandResult:
    """Dispatch the Agent Secret commands; an expiry becomes one point in time here."""
    if args.command == "list":
        return secrets.agent_secrets_list(instance)
    if args.command == "add":
        return secrets.agent_secrets_add(
            instance,
            args.name,
            kind=args.kind,
            user=args.user,
            agents=args.agents,
            sinks=args.sinks,
            description=args.description,
            expires_at=args.expires_at,
            value_stdin=args.value_stdin,
        )
    if args.command == "update":
        changes = (
            args.agents,
            args.sinks,
            args.description,
            args.expires_at,
            args.user,
        )
        if all(item is None for item in changes) and not (args.permanent or args.value_stdin):
            return CommandResult(
                ok=False,
                message=(
                    "agent-secrets update needs at least one change: --agent, --sink, "
                    "--description, --for, --until, --permanent, --user or --value-stdin. "
                    "Nothing was changed."
                ),
                instance=instance,
                refused=True,
            )
        return secrets.agent_secrets_update(
            instance,
            args.secret,
            agents=args.agents,
            sinks=args.sinks,
            description=args.description,
            expires_at=args.expires_at,
            permanent=args.permanent,
            user=args.user,
            value_stdin=args.value_stdin,
        )
    if args.command == "delete":
        return secrets.agent_secrets_delete(instance, args.secret)
    if args.command == "reveal":
        return secrets.agent_secrets_reveal(instance, args.secret, args.field)
    if args.command == "answer":
        return secrets.agent_secrets_answer(
            instance,
            args.request,
            user=args.user,
            permanent=args.permanent,
            expires_at=args.expires_at,
            value_stdin=args.value_stdin,
        )
    if args.command == "decline":
        return secrets.agent_secrets_decline(instance, args.request)
    if args.command == "source":
        if args.source_command == "list":
            return secrets.agent_secrets_sources(instance)
        if args.source_command == "unlock":
            return secrets.agent_secrets_source_unlock(
                instance, args.source, value_stdin=args.value_stdin
            )
        if args.source_command == "lock":
            return secrets.agent_secrets_source_lock(instance, args.source)
        if args.source_command == "entries":
            return secrets.agent_secrets_source_entries(
                instance,
                args.source,
                container=args.container,
                query=args.query,
                offset=args.offset,
                limit=args.limit,
                all_pages=args.all,
            )
    raise ValueError(f"Unsupported agent-secrets command: {args.command}")
