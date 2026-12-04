"""CLI argument translation for content, automation, Settings, and diagnostics."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from typing import Any

from cli._input import (
    _optional_content_from_args,
    _prompt_content_from_args,
    _read_stdin_utf8,
    _read_text_file,
)
from cli.config_management import coerce_config_value
from cli.cron_management import (
    cron_convert_to_reminder,
    cron_create,
    cron_delete,
    cron_disable,
    cron_enable,
    cron_events,
    cron_list,
    cron_mark_read,
    cron_report,
    cron_retry_delivery,
    cron_runs,
    cron_secret,
    cron_show,
    cron_update,
)
from cli.debug_management import (
    debug_model_probe,
    debug_speech_clear,
    debug_speech_recordings,
    debug_status,
    debug_trace_clear,
    debug_trace_list,
    debug_trace_show,
)
from cli.device_management import (
    devices_approve,
    devices_deny,
    devices_list,
    devices_pending,
    devices_rename,
    devices_revoke,
)
from cli.formatting import inline_text
from cli.librarian_management import (
    librarian_overview,
    librarian_run,
    librarian_status,
    librarian_undo,
)
from cli.log_management import log_read
from cli.memory_management import (
    memory_add,
    memory_diff,
    memory_history,
    memory_list,
    memory_remove,
    memory_replace,
    memory_revert,
    memory_show,
)
from cli.performance_management import (
    performance_heap,
    performance_history,
    performance_record_start,
    performance_record_stop,
    performance_recordings,
    performance_status,
)
from cli.prompt_management import (
    prompt_create,
    prompt_remove,
    prompt_reset_layout,
    prompt_set_layout,
    prompt_show,
)
from cli.server_management import CommandResult, ServerInstance
from cli.skill_management import (
    skill_archived,
    skill_create,
    skill_delete,
    skill_history,
    skill_inspect,
    skill_install,
    skill_inventory,
    skill_purge,
    skill_read,
    skill_remove_file,
    skill_restore,
    skill_revert,
    skill_set_disabled,
    skill_set_pinned,
    skill_share,
    skill_unshare,
    skill_update,
    skill_write_file,
)
from cli.statistics_management import statistics_period, statistics_report


def _statistics_report_adapter(
    instance: ServerInstance, section: str, since: str | None, until: str | None
) -> CommandResult:
    """Adapt the keyword-only statistics report call to a positional signature.

    ``statistics_report`` takes ``since``/``until`` as keyword-only options; the
    dispatcher and its injected test double use a uniform positional signature,
    so this thin adapter bridges the two.
    """

    return statistics_report(instance, section, since=since, until=until)


def dispatch_tool_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_tools_fn: Callable[[ServerInstance], CommandResult],
) -> CommandResult:
    """Dispatch one parsed tool command against the server RPC client."""

    if args.command == "list":
        return list_tools_fn(instance)
    if args.command == "show":
        from cli.tool_management import tool_show

        return tool_show(instance, args.name)
    raise ValueError(f"Unsupported tool command: {args.command}")


def dispatch_prompt_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_prompts_fn: Callable[[ServerInstance, str], CommandResult],
    update_prompt_fn: Callable[[ServerInstance, str, str, str], CommandResult],
    reset_prompt_fn: Callable[[ServerInstance, str, str], CommandResult],
    preview_prompt_fn: Callable[[ServerInstance, str, str], CommandResult],
    create_prompt_fn: Callable[
        [ServerInstance, str, str | None, int | None, str], CommandResult
    ] = prompt_create,
    remove_prompt_fn: Callable[[ServerInstance, str, str], CommandResult] = prompt_remove,
    set_prompt_layout_fn: Callable[
        [ServerInstance, list[object], str], CommandResult
    ] = prompt_set_layout,
    reset_prompt_layout_fn: Callable[[ServerInstance, str], CommandResult] = prompt_reset_layout,
) -> CommandResult:
    """Dispatch one parsed prompt command against the server RPC client."""

    if args.command == "list":
        return list_prompts_fn(instance, args.scope)
    if args.command == "show":
        return prompt_show(instance, args.block_id, args.scope)
    if args.command == "update":
        try:
            content = _prompt_content_from_args(args)
        except (OSError, ValueError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read prompt content file: {exc}",
                instance=instance,
                refused=True,
            )
        return update_prompt_fn(instance, args.block_id, content, args.scope)
    if args.command == "reset":
        return reset_prompt_fn(instance, args.block_id, args.scope)
    if args.command == "create":
        try:
            create_content = _optional_content_from_args(args)
        except (OSError, ValueError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read prompt content file: {exc}",
                instance=instance,
                refused=True,
            )
        return create_prompt_fn(instance, args.slug, create_content, args.position, args.scope)
    if args.command == "remove":
        return remove_prompt_fn(instance, args.block_id, args.scope)
    if args.command == "set-layout":
        return set_prompt_layout_fn(instance, args.layout_json, args.scope)
    if args.command == "reset-layout":
        return reset_prompt_layout_fn(instance, args.scope)
    if args.command == "preview":
        return preview_prompt_fn(instance, args.agent, args.scope)
    raise ValueError(f"Unsupported prompt command: {args.command}")


def dispatch_log_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_logs_fn: Callable[[ServerInstance], CommandResult],
    read_log_fn: Callable[[ServerInstance, str], CommandResult],
) -> CommandResult:
    """Dispatch one parsed log command against the server RPC client."""

    if args.command == "list":
        return list_logs_fn(instance)
    if args.command == "read":
        if args.limit < 0:
            return CommandResult(
                ok=False,
                message="--limit must be zero or positive",
                instance=instance,
                refused=True,
            )
        if args.page_size is not None and args.page_size < 1:
            return CommandResult(
                False, "--page-size requires a positive entry count.", instance, refused=True
            )
        if args.before is not None and args.before <= 0:
            return CommandResult(
                False, "--before requires a positive byte offset.", instance, refused=True
            )
        from cli._output import json_requested

        paged = (
            args.page_size is not None
            or args.before is not None
            or args.all
            or json_requested(args)
        )
        if paged or args.limit != 100 or args.level is not None or args.query is not None:
            return log_read(
                instance,
                args.file,
                limit=0 if args.all else args.page_size or args.limit,
                level=args.level,
                query=args.query,
                before=args.before,
                json_output=json_requested(args),
                paged=paged,
            )
        return read_log_fn(instance, args.file)
    raise ValueError(f"Unsupported log command: {args.command}")


def dispatch_skill_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_skills_fn: Callable[[ServerInstance], CommandResult],
    read_skills_fn: Callable[[ServerInstance, str], CommandResult] = skill_read,
    create_skill_fn: Callable[
        [ServerInstance, str, str, str, str | None], CommandResult
    ] = skill_create,
    update_skill_fn: Callable[
        [ServerInstance, str, str, str, str | None], CommandResult
    ] = skill_update,
    delete_skill_fn: Callable[[ServerInstance, str, str], CommandResult] = skill_delete,
    write_skill_file_fn: Callable[
        [ServerInstance, str, str, str, str], CommandResult
    ] = skill_write_file,
    remove_skill_file_fn: Callable[
        [ServerInstance, str, str, str, bool], CommandResult
    ] = skill_remove_file,
    inventory_skills_fn: Callable[[ServerInstance], CommandResult] = skill_inventory,
    set_skill_disabled_fn: Callable[
        [ServerInstance, str, bool], CommandResult
    ] = skill_set_disabled,
    share_skill_fn: Callable[
        [ServerInstance, str, str, Sequence[str]], CommandResult
    ] = skill_share,
    unshare_skill_fn: Callable[[ServerInstance, str, str], CommandResult] = skill_unshare,
) -> CommandResult:
    """Dispatch one parsed skill command against the server RPC client."""

    if args.command == "list":
        return list_skills_fn(instance)
    if args.command == "inventory":
        return inventory_skills_fn(instance)
    if args.command == "install":
        return skill_install(
            instance,
            args.source,
            args.scope,
            path=args.path,
            ref=args.ref,
            shell_cli_token=getattr(args, "_shell_cli_token", None),
            dry_run=args.dry_run,
            replace=args.replace,
            confirm=args.yes,
        )
    if args.command == "inspect":
        return skill_inspect(instance, args.id)
    if args.command in {"disable", "enable"}:
        return set_skill_disabled_fn(instance, args.name, args.command == "disable")
    if args.command == "share":
        return share_skill_fn(instance, args.agent, args.name, args.receivers)
    if args.command == "unshare":
        return unshare_skill_fn(instance, args.agent, args.name)
    if args.command == "read":
        if args.name is not None:
            return skill_read(instance, args.scope, args.name)
        return read_skills_fn(instance, args.scope)
    if args.command in {"create", "update", "write-file"}:
        try:
            content = _prompt_content_from_args(args)
        except (OSError, ValueError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read skill content file: {exc}",
                instance=instance,
                refused=True,
            )
        if args.command == "create":
            return create_skill_fn(instance, args.scope, args.name, content, args.source)
        if args.command == "update":
            return update_skill_fn(instance, args.scope, args.name, content, args.source)
        return write_skill_file_fn(instance, args.scope, args.name, args.path, content)
    if args.command == "delete":
        return delete_skill_fn(instance, args.scope, args.name)
    if args.command == "remove-file":
        return remove_skill_file_fn(instance, args.scope, args.name, args.path, args.yes)
    if args.command == "history":
        return skill_history(
            instance, args.scope, args.name, args.limit, before=args.before, all_pages=args.all
        )
    if args.command == "revert":
        return skill_revert(instance, args.scope, args.revisions)
    if args.command == "archived":
        return skill_archived(instance, args.scope)
    if args.command == "restore":
        return skill_restore(instance, args.scope, args.archive_id)
    if args.command == "purge":
        return skill_purge(instance, args.scope, args.archive_id, args.yes)
    if args.command in {"pin", "unpin"}:
        return skill_set_pinned(instance, args.scope, args.name, args.command == "pin")
    raise ValueError(f"Unsupported skill command: {args.command}")


def dispatch_memory_command(
    args: argparse.Namespace,
    instance: ServerInstance,
) -> CommandResult:
    """Dispatch one parsed memory command against the server RPC client."""

    project = args.project
    scope = getattr(args, "scope", None)
    if (project and scope not in {None, "project"}) or (not project and scope == "project"):
        return CommandResult(
            ok=False,
            message=(
                "Project Memory needs --project and scope project; personal Memory uses "
                "scope agent or user without --project. Nothing was changed."
            ),
            instance=instance,
            refused=True,
        )
    if project:
        scope = "project"
    elif scope is None and args.command in {"add", "replace", "remove"}:
        scope = "agent"
    try:
        content = _optional_content_from_args(args)
    except (OSError, ValueError) as exc:
        return CommandResult(
            ok=False,
            message=f"cannot read memory entry file: {exc}",
            instance=instance,
            refused=True,
        )
    if args.command == "list":
        return memory_list(instance, args.agent, scope, project=project)
    if args.command == "add":
        return memory_add(instance, args.agent, scope or "agent", content or "", project=project)
    if args.command == "replace":
        return memory_replace(
            instance, args.agent, scope or "agent", args.entry_id, content or "", project=project
        )
    if args.command == "remove":
        return memory_remove(instance, args.agent, scope or "agent", args.entry_id, project=project)
    if args.command == "history":
        return memory_history(
            instance,
            args.agent,
            scope,
            args.limit,
            project=project,
            before=args.before,
            before_position=args.before_position,
            all_pages=args.all,
        )
    if args.command == "show":
        return memory_show(instance, args.agent, args.revision, project=project)
    if args.command == "diff":
        return memory_diff(
            instance, args.agent, args.from_revision, args.to_revision, project=project
        )
    if args.command == "revert":
        return memory_revert(instance, args.agent, args.revisions, project=project)
    raise ValueError(f"Unsupported memory command: {args.command}")


def dispatch_librarian_command(
    args: argparse.Namespace,
    instance: ServerInstance,
) -> CommandResult:
    """Dispatch one parsed Librarian command against the server RPC client."""

    if args.command == "status":
        if args.agent is None:
            return librarian_overview(instance)
        return librarian_status(instance, args.agent)
    if args.command == "run":
        return librarian_run(instance, args.agent)
    if args.command == "undo":
        return librarian_undo(instance, args.agent, args.started_at, as_json=args.json)
    raise ValueError(f"Unsupported librarian command: {args.command}")


def dispatch_automation_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    create_cron_fn: Callable[[ServerInstance, dict[str, Any]], CommandResult] = cron_create,
    list_cron_fn: Callable[[ServerInstance], CommandResult] = cron_list,
    update_cron_fn: Callable[[ServerInstance, str, dict[str, Any]], CommandResult] = cron_update,
    delete_cron_fn: Callable[[ServerInstance, str], CommandResult] = cron_delete,
    enable_cron_fn: Callable[[ServerInstance, str], CommandResult] = cron_enable,
    disable_cron_fn: Callable[[ServerInstance, str], CommandResult] = cron_disable,
) -> CommandResult:
    """Dispatch one parsed cron command against the server RPC client."""

    if args.command == "list":
        return list_cron_fn(instance)
    if args.command == "show":
        return cron_show(instance, args.id)
    if args.command in {"activity", "overview"}:
        return cron_report(instance, args.command, args.cursor, args.json, args.limit, args.all)
    if args.command == "events":
        return cron_events(
            instance, args.start, args.end, args.cursor, args.json, args.limit, args.all
        )
    if args.command == "runs":
        return cron_runs(
            instance, args.id, args.before, args.limit, args.failed, args.json, args.all
        )
    if args.command == "mark-read":
        return cron_mark_read(instance, args.id, args.through, args.alert_at)
    if args.command == "convert-to-reminder":
        return cron_convert_to_reminder(instance, args.id)
    if (
        args.command in {"create", "update"}
        and args.task
        and (args.prompt_file is not None or args.prompt is not None)
    ):
        return CommandResult(
            False, "The program supplies the prompt for --task.", instance, refused=True
        )
    if args.command in {"create", "update"} and args.prompt_file is not None:
        try:
            args.prompt = _read_text_file(args.prompt_file)
        except (OSError, ValueError) as error:
            return CommandResult(
                False,
                f"Cannot read the Automation prompt from {inline_text(args.prompt_file)}: "
                f"{inline_text(error)}",
                instance,
                refused=True,
            )
        args.prompt_file = None
    if args.command == "create":
        if args.event_time is not None and args.event is None:
            return CommandResult(
                ok=False,
                message="--event-time needs --event <event-id>",
                instance=instance,
                refused=True,
            )
        if not args.task and args.prompt is None:
            return CommandResult(
                ok=False,
                refused=True,
                instance=instance,
                message="Supply --prompt or --file for this trigger.",
            )
        fields = _cron_create_fields_from_args(args)
        refusal = _add_cron_delivery_and_watch(args, fields)
        if refusal is not None:
            return CommandResult(ok=False, message=refusal, instance=instance, refused=True)
        return create_cron_fn(instance, fields)
    if args.command == "update":
        changes = _cron_changes_from_args(args)
        refusal = _add_cron_delivery_and_watch(args, changes)
        if refusal is not None:
            return CommandResult(ok=False, message=refusal, instance=instance, refused=True)
        return update_cron_fn(instance, args.id, changes)
    if args.command == "delete":
        return delete_cron_fn(instance, args.id)
    if args.command == "enable":
        return enable_cron_fn(instance, args.id)
    if args.command == "disable":
        return disable_cron_fn(instance, args.id)
    if args.command == "secret":
        return cron_secret(instance, args.id, rotate=args.rotate)
    if args.command == "retry-delivery":
        retry_fields: dict[str, Any] = {}
        refusal = _add_cron_delivery(args, retry_fields)
        if refusal is not None:
            message = (
                json.dumps({"ok": False, "error": {"message": refusal}}) if args.json else refusal
            )
            return CommandResult(ok=False, message=message, instance=instance, refused=True)
        return cron_retry_delivery(instance, args.id, retry_fields, as_json=args.json)
    raise ValueError(f"Unsupported cron command: {args.command}")


def dispatch_devices_command(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    if args.command == "list":
        return devices_list(instance)
    if args.command == "pending":
        return devices_pending(instance, args.code)
    if args.command == "approve":
        return devices_approve(instance, args.code, assume_yes=args.yes)
    if args.command == "deny":
        return devices_deny(instance, args.code)
    if args.command == "rename":
        return devices_rename(instance, args.id, args.name)
    if args.command == "revoke":
        return devices_revoke(instance, args.id)
    if args.command == "pair":
        from cli.device_pairing import devices_pair

        return devices_pair(instance)
    if args.command == "logout":
        from cli.device_pairing import devices_logout

        return devices_logout(instance)
    raise ValueError(f"Unsupported devices command: {args.command}")


def _cron_create_fields_from_args(args: argparse.Namespace) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "agent_id": args.agent,
    }
    if not args.task:
        fields["prompt"] = args.prompt
    if args.name is not None:
        fields["name"] = args.name
    if args.cron is not None:
        fields["schedule_type"] = "cron"
        fields["cron_expression"] = args.cron
    elif args.every is not None:
        fields["schedule_type"] = "interval"
        fields["interval_seconds"] = args.every * 60
    elif args.event is not None:
        fields["schedule_type"] = "event"
        fields["event_id"] = args.event
        if args.event_time is not None:
            fields["event_time"] = args.event_time
    elif args.task:
        fields["schedule_type"] = "task"
    elif args.on_startup:
        fields["schedule_type"] = "startup"
        fields["startup_mode"] = args.on_startup
    elif args.webhook:
        fields["schedule_type"] = "webhook"
    elif args.email is not None:
        fields["schedule_type"] = "email"
    else:
        fields["schedule_type"] = "once"
        fields["run_at"] = args.at
    if args.repeat is not None:
        fields["repeat"] = args.repeat
    if args.session is not None:
        fields["session_id"] = args.session
    _add_cron_execution_fields(args, fields)
    return fields


def _cron_changes_from_args(args: argparse.Namespace) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if args.agent is not None:
        changes["agent_id"] = args.agent
    if args.name is not None:
        changes["name"] = args.name
    if args.prompt is not None:
        changes["prompt"] = args.prompt
    if args.cron is not None:
        changes["schedule_type"] = "cron"
        changes["cron_expression"] = args.cron
    elif args.every is not None:
        changes["schedule_type"] = "interval"
        changes["interval_seconds"] = args.every * 60
    elif args.at is not None:
        changes["schedule_type"] = "once"
        changes["run_at"] = args.at
    elif args.event is not None:
        changes["schedule_type"] = "event"
        changes["event_id"] = args.event
    elif args.task:
        changes["schedule_type"] = "task"
    elif args.on_startup:
        changes["schedule_type"] = "startup"
        changes["startup_mode"] = args.on_startup
    elif args.webhook:
        changes["schedule_type"] = "webhook"
    elif args.email is not None:
        changes["schedule_type"] = "email"
    if args.event_time is not None:
        changes["event_time"] = args.event_time
    if args.repeat is not None:
        changes["repeat"] = args.repeat
    if args.session is not None:
        changes["session_id"] = args.session
    if args.clear_session:
        changes["session_id"] = None
    if args.status is not None:
        changes["status"] = args.status
    _add_cron_execution_fields(args, changes)
    return changes


def _add_cron_execution_fields(args: argparse.Namespace, fields: dict[str, Any]) -> None:
    """Send only chosen settings; the server merges override leaves atomically."""
    if args.notification_policy is not None:
        fields["notification_policy"] = args.notification_policy
    if args.same_session:
        fields["session_rule"] = "same"
    if args.working_project is not None:
        fields["working_project_id"] = args.working_project
    elif args.no_project:
        fields["working_project_id"] = None
    overrides: dict[str, Any] = {}
    if args.model is not None:
        overrides["model"] = args.model
    elif getattr(args, "clear_model", False):
        overrides["model"] = None
    if args.thinking_effort is not None:
        if args.thinking_effort in {"", "default"}:
            overrides["thinking_effort_default"] = True
        else:
            overrides["thinking_effort"] = args.thinking_effort
    elif getattr(args, "clear_thinking_effort", False):
        overrides["thinking_effort"] = None
    if overrides:
        fields["run_overrides"] = overrides
    permissions = getattr(args, "permissions", None)
    if isinstance(permissions, dict):
        fields["permission_rules"] = permissions
    elif permissions is not None:
        from core.permissions import apply_preset

        fields["permission_rules"] = apply_preset(permissions, {})
    elif getattr(args, "clear_permissions", False):
        fields["permission_rules"] = None


def _add_cron_delivery(args: argparse.Namespace, fields: dict[str, Any]) -> str | None:
    """Read the same explicit destination for configuration and retained-message repair."""
    chat = {
        "channel_id": args.channel,
        "platform_target": args.chat,
        "thread_id": args.thread,
    }
    flags = {"channel_id": "--channel", "platform_target": "--chat", "thread_id": "--thread"}
    named = [flags[name] for name, value in chat.items() if value]
    # A chat named alone is clear enough: it can only mean delivery to that chat.
    kind = getattr(args, "deliver", None) or ("chat" if named else None)
    if kind == "chat":
        if not args.channel or not args.chat:
            return (
                "chat delivery needs --channel <channel-id> and --chat <chat-id>; vbot channel "
                "list shows the Channels and their allowed_chat_ids. Nothing was changed."
            )
        fields["delivery"] = {"kind": "chat", **{k: v for k, v in chat.items() if v}}
    elif kind is not None:
        if named:
            verb = "applies" if len(named) == 1 else "apply"
            return (
                f"{' and '.join(named)} {verb} only to --deliver chat, not --deliver {kind}. "
                "Nothing was changed."
            )
        fields["delivery"] = {"kind": kind}
    return None


def _add_cron_delivery_and_watch(args: argparse.Namespace, fields: dict[str, Any]) -> str | None:
    """Add ``delivery`` and ``watch`` as the cron RPCs take them; a text refuses the call."""
    refusal = _add_cron_delivery(args, fields)
    if refusal is not None:
        return refusal
    watch_runs = getattr(args, "watch_runs", None)
    if args.watch is not None:
        target = args.watch.strip()
        is_url = target.casefold().startswith(("http://", "https://"))
        fields["watch"] = {"url" if is_url else "command": target}
    elif getattr(args, "clear_watch", False):
        if watch_runs is not None:
            return "--watch-runs needs a watch; --clear-watch removes it. Nothing was changed."
        fields["watch"] = None
    elif watch_runs is not None and args.command == "create":
        return (
            "--watch-runs needs --watch <command-or-url>, the check before each Run. Without "
            "--watch, the job runs at every due time. Nothing was changed."
        )
    if watch_runs is not None:
        # On update without --watch, cron_update completes it with the stored target.
        fields.setdefault("watch", {})["always"] = watch_runs == "always"
    return _add_cron_email(args, fields)


def _add_cron_email(args: argparse.Namespace, fields: dict[str, Any]) -> str | None:
    """Add ``email`` as the cron RPCs take it; on update, cron_update completes what is left out."""
    email: dict[str, Any] = {}
    if args.email is not None:
        email["channel_id"] = args.email
    if args.email_from is not None:
        email["senders"] = args.email_from
    elif getattr(args, "clear_email_from", False):
        email["senders"] = []
    if args.email_subject is not None:
        email["subject"] = args.email_subject
    elif getattr(args, "clear_email_subject", False):
        email["subject"] = None
    if not email:
        return None
    if args.command == "create" and args.email is None:
        return (
            "--email-from and --email-subject narrow an --email <channel-id> job, the email "
            "Channel whose mails start the Runs. Nothing was changed."
        )
    fields["email"] = email
    return None


def dispatch_statistics_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    statistics_report_fn: Callable[
        [ServerInstance, str, str | None, str | None], CommandResult
    ] = _statistics_report_adapter,
) -> CommandResult:
    """Dispatch one parsed statistics command against the server RPC client.

    The subcommand name is the report section; ``--since``/``--until`` pass
    through verbatim (``None`` when the flag was omitted) so the server owns
    their validation.
    """

    if args.command.startswith("period-"):
        return statistics_period(instance, args.command)
    if args.command == "run-activity" and (args.limit is not None or args.offset or args.all):
        from cli.statistics_management import statistics_run_activity

        return statistics_run_activity(
            instance,
            args.since,
            args.until,
            limit=args.limit,
            offset=args.offset,
            all_rows=args.all,
            json_output=args.json,
        )
    if args.period or args.json:
        return statistics_report(
            instance,
            args.command,
            since=args.since,
            until=args.until,
            period=args.period,
            json_output=args.json,
        )
    return statistics_report_fn(instance, args.command, args.since, args.until)


def dispatch_debug_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    debug_status_fn: Callable[[ServerInstance], CommandResult] = debug_status,
    trace_list_fn: Callable[[ServerInstance], CommandResult] = debug_trace_list,
    trace_show_fn: Callable[[ServerInstance, str], CommandResult] = debug_trace_show,
    trace_clear_fn: Callable[[ServerInstance], CommandResult] = debug_trace_clear,
    model_probe_fn: Callable[[ServerInstance, str, str], CommandResult] = debug_model_probe,
) -> CommandResult:
    """Dispatch one parsed debug command against the server RPC client."""

    if args.command == "status":
        return debug_status_fn(instance)
    if args.command == "traces":
        return trace_list_fn(instance)
    if args.command == "speech-list":
        return debug_speech_recordings(
            instance, limit=args.limit, offset=args.offset, all_rows=args.all
        )
    if args.command == "speech-show":
        return debug_speech_recordings(instance, recording_id=args.recording_id)
    if args.command == "speech-clear":
        return debug_speech_clear(instance, args.yes)
    if args.command == "trace":
        return trace_show_fn(instance, args.trace_id)
    if args.command == "clear":
        return trace_clear_fn(instance)
    if args.command == "probe":
        return model_probe_fn(instance, args.provider, args.connection)
    raise ValueError(f"Unsupported debug command: {args.command}")


def dispatch_performance_command(
    args: argparse.Namespace, instance: ServerInstance
) -> CommandResult:
    """Dispatch one parsed performance command against the server RPC client."""

    if args.command == "status":
        return performance_status(instance)
    if args.command == "record-start":
        return performance_record_start(instance, args.label, args.max_seconds)
    if args.command == "record-stop":
        return performance_record_stop(instance)
    if args.command == "recordings":
        return performance_recordings(instance, args.limit)
    if args.command == "heap":
        return performance_heap(instance, args.top)
    if args.command == "history":
        return performance_history(instance, args.hours, args.at, args.metric)
    raise ValueError(f"Unsupported performance command: {args.command}")


def dispatch_config_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    raw_config_fn: Callable[[ServerInstance], CommandResult],
    list_config_fn: Callable[[ServerInstance, str | None], CommandResult],
    describe_config_fn: Callable[[ServerInstance, str], CommandResult],
    effective_config_fn: Callable[[ServerInstance], CommandResult],
    get_config_fn: Callable[[ServerInstance, str], CommandResult],
    set_config_fn: Callable[[ServerInstance, str, Any], CommandResult],
    unset_config_fn: Callable[[ServerInstance, str], CommandResult],
    patch_config_fn: Callable[[ServerInstance, list[dict[str, Any]]], CommandResult],
) -> CommandResult:
    """Dispatch one parsed config command against the server RPC client."""

    if args.command is None:
        return list_config_fn(instance, None)
    if args.command == "list":
        return list_config_fn(instance, args.prefix)
    if args.command == "describe":
        return describe_config_fn(instance, args.path)
    if args.command == "effective":
        return effective_config_fn(instance)
    if args.command == "raw":
        return raw_config_fn(instance)
    if args.command == "get":
        if args.details:
            return describe_config_fn(instance, args.path)
        return get_config_fn(instance, args.path)
    if args.command == "set":
        if args.stdin:
            try:
                stdin = getattr(args, "_reviewed_stdin", None)
                coerced = json.loads(_read_stdin_utf8() if stdin is None else stdin)
            except OSError, ValueError:
                return CommandResult(
                    ok=False,
                    message="--stdin requires one valid UTF-8 JSON value; no setting was changed",
                    instance=instance,
                    refused=True,
                )
        else:
            coerced = coerce_config_value(args.value)
        return set_config_fn(instance, args.path, coerced)
    if args.command == "unset":
        return unset_config_fn(instance, args.path)
    if args.command == "patch":
        operations = [
            {"op": "set", "path": path, "value": coerce_config_value(value)}
            for path, value in args.set_values
        ]
        operations.extend({"op": "unset", "path": path} for path in args.unset_paths)
        if not operations:
            return CommandResult(
                ok=False,
                message="config patch requires at least one --set or --unset operation",
                instance=instance,
                refused=True,
            )
        return patch_config_fn(instance, operations)
    raise ValueError(f"Unsupported config command: {args.command}")
