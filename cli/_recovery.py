"""Failure guidance for the shared CLI output owner; never executes recovery steps."""

from __future__ import annotations

import argparse
import os
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any

from cli._server_target import CommandResult, ServerInstance, is_loopback_target, is_url_target
from cli.formatting import inline_text


def suggest_options(option: str, available: Iterable[str]) -> list[str]:
    """Compare long names without rewarding both flags for starting with '--'."""
    if not option.startswith("--"):
        return get_close_matches(option, available, n=3, cutoff=0.7)
    names = (flag[2:] for flag in available if flag.startswith("--"))
    # Keep short prefixes like --po for --port without matching --format to --port.
    return ["--" + name for name in get_close_matches(option[2:], names, n=3, cutoff=2 / 3)]


@dataclass(frozen=True)
class RecoveryGuidance:
    explanation: str
    commands: tuple[tuple[str, ...], ...]


_INSPECTIONS = {
    "agent": ("agent", "list"),
    "project": ("project", "list"),
    "archive": ("archive", "list"),
    "channel": ("channel", "list"),
    "provider": ("provider", "list"),
    "model": ("model", "list"),
    "tool": ("tool", "list"),
    "prompt": ("prompt", "list"),
    "skill": ("skill", "inventory"),
    "task-model": ("task-model", "list"),
    "extensions": ("extensions", "list"),
    "automation": ("automation", "list"),
    "devices": ("devices", "list"),
    "config": ("config", "list"),
    "log": ("log", "list"),
    "debug": ("debug", "status"),
    "performance": ("performance", "status"),
    "statistics": ("statistics", "overview"),
    "permission-profiles": ("permission-profiles", "list"),
    "approvals": ("approvals", "list"),
    "external": ("external", "sources"),
    "data-store": ("data-store", "status"),
    "agent-secrets": ("agent-secrets", "list"),
    "server": ("server", "status"),
    "update": ("server", "status"),
    "autostart": ("autostart", "status"),
}

_CODE_GUIDANCE = {
    "invalid_request": "Check the arguments and allowed values in command help.",
    "method_not_found": "The server does not recognize this operation. Check that the CLI and "
    "target server use compatible vBot versions; update on the machine that owns each install.",
    "internal_error": "The server could not finish the request. Inspect current state and "
    "the server logs before deciding which step to retry.",
    "active_run": "A Run is active. Inspect its Session and wait for it to finish before retrying.",
    "agent_busy": "The Agent is busy. Inspect its Sessions and wait for active work to finish.",
    "session_busy": "The Session is busy. Inspect it and wait for active work to finish.",
    "project_busy": "The Project is busy. Inspect its Agents and wait for active work to finish.",
    "agent_in_use": "The Agent id is still referenced by the items the error lists. Change or "
    "remove those references before retrying.",
    "project_in_use": "The Project is still referenced. Inspect its Agents and dependencies "
    "before changing or removing those references.",
    "session_in_use": "The Automations listed above use this Session. Inspect them before "
    "changing their Session or removing them.",
    "last_agent": (
        "The last Chat Agent cannot be removed. "
        "Inspect the Agent list and keep at least one in chat."
    ),
    "agent_order_conflict": "The Agent list changed. Read its current order before submitting "
    "a new complete order.",
    "settings_conflict": "The settings changed before this command could save. "
    "Review the current values before trying again.",
    "oauth_not_supported": "This Connection does not support OAuth. Inspect the Provider's "
    "Connections and choose the authentication method they advertise.",
    "run_cancelled": "The Run was cancelled. Inspect its Session for completed work before "
    "starting another Run.",
    "session_capability_expired": "The Session capability expired. Reload the Extension page "
    "to obtain a current capability.",
    "channel_config_error": "Inspect the Channel configuration and the reported invalid field.",
    "performance_recording_active": "A performance recording is already running. Inspect it "
    "and stop it before starting another.",
    "performance_recording_inactive": "No performance recording is running. Inspect the "
    "current status or list stored recordings.",
    "archive_restore_conflict": "The id is taken by a live resource. Re-run with --as <new-id> "
    "to restore under a new id, or remove the conflicting resource first.",
    "archive_not_restorable": "Resolve the blockers above, then restore the entry again.",
    "archive_entry_busy": "Another operation is using this archive entry. Retry after it finished.",
    "auth_required": "The server admits only signed-in devices. On the server's computer the "
    "CLI signs in with the server's local access token; on another computer, sign in with vbot "
    "devices pair and the server's https:// address.",
    "access_denied": "The server's access mode refuses this connection. On the server's "
    "computer, inspect it with: vbot application access show",
    "auth_disabled": "Pairing and sign-in links exist only in the access mode 'With login "
    "(internet)'. On the server's computer, inspect it with: vbot application access show",
    "rate_limited": "Too many attempts in a short time. Wait a few minutes before retrying.",
    "devices_unavailable": "The server's device store is unavailable. Inspect the server log "
    "on the server's computer.",
}

_ARCHIVE_CODES = frozenset(
    {
        "archive_entry_not_found",
        "archive_entry_busy",
        "archive_restore_conflict",
        "archive_not_restorable",
    }
)

# Names both lists without parsing the address: 'agent list' holds only Identity Agents.
_AGENT_NOT_FOUND_EXPLANATION = (
    "The Agent was not found. 'vbot agent list' shows Identity Agents; for a Project "
    "Team member addressed as agent@project, 'vbot project show <project>' shows that "
    "Project's Team. Reuse an exact id from the matching list."
)


_OWN_RUN_BUSY_EXPLANATION = (
    "This command runs in a Run of Agent '{agent_id}', and that Run keeps the Agent busy "
    "until it ends, so the Agent cannot run this command on itself. Ask the user to run it "
    "outside this Agent's Runs, for example in a terminal; do not retry it or start it in "
    "the background."
)


def recovery_guidance(args: argparse.Namespace, result: CommandResult | None) -> RecoveryGuidance:
    """Choose valid read/help commands from known context, without inferring rollback."""
    help_command = ("vbot", *args._command_path.split(), "--help")
    if result is None:
        # No resolved result to identify the target or any changes already made.
        return RecoveryGuidance("", (help_command,))
    if args.area == "session" and args.command == "wait" and "\nNext: " in result.message:
        # The Run reader supplies its own target-preserving read or transcript command.
        return RecoveryGuidance("", ())
    if args.area == "doctor":
        # Doctor already reports a remedy for each finding and never mutates.
        return RecoveryGuidance("", ())
    if result.refused:
        # The CLI refused before it sent or saved anything: no state to inspect.
        return RecoveryGuidance("Nothing was changed.", (help_command,))
    failure = result.failure
    code = failure.code if failure else None
    explanation = _CODE_GUIDANCE.get(
        code or "",
        "",
    )
    area = args.area
    inspection = _inspection(args)
    if (
        area == "task-model"
        and args.command == "set"
        and failure is not None
        and (
            failure.method == "task_model.options"
            or (failure.data or {}).get("reason") == "invalid_target"
            or (code is not None and code.endswith("_not_found"))
        )
    ):
        inspection = ["task-model", "target", "list", args.task_type]
    if code == "agent_not_found":
        if area == "agent" and args.command == "soul" and args.soul_command == "set":
            explanation = (
                "The Agent whose SOUL.md you read is no longer at this id. "
                "Choose the intended Agent and read its SOUL.md before editing."
            )
        else:
            explanation = _AGENT_NOT_FOUND_EXPLANATION
    elif code == "command_not_found" and area == "chat":
        explanation = "Use /help to list the Slash Commands for this Agent."
        inspection = ["chat", "--agent", args.agent, "--command", "/help"]
        if args.session:
            inspection.extend(("--session", args.session))
    elif code and code not in _CODE_GUIDANCE and code.endswith("_not_found"):
        explanation = (
            "The requested resource was not found. Read the current list and reuse "
            "an exact id; an omitted row in a paginated list does not prove absence."
        )
    elif code and code.endswith("_already_exists"):
        explanation = (
            "A resource with this identifier already exists. Inspect it before "
            "choosing another id or updating the existing resource."
        )
    if (
        area == "channel"
        and args.command == "telegram-invite"
        and isinstance(result.data, Mapping)
        and (setup_id := result.data.get("setup_id"))
    ):
        inspection = ["channel", "telegram", "status", setup_id]
    elif area == "wakeword" and code == "session_not_found":
        inspection = ["session", "list", *(["--agent", args.agent] if args.agent else [])]
    elif area == "wakeword" and code == "agent_not_found":
        explanation = "Choose an Identity Agent from the Agent list."
        inspection = ["agent", "list"]
    elif area == "wakeword" and code in {
        "computer_not_found",
        "computer_ambiguous",
        "computer_not_allowed",
        "computer_offline",
        "computer_capability_unavailable",
        "computer_capability_not_shared",
    }:
        explanation = ""
        inspection = ["wakeword", "list"]
    elif area == "config" and args.command in {"get", "describe"} and code == "invalid_request":
        # A rejected path also fails describe; discover valid paths without that filter.
        inspection = ["config", "list"]
    elif code in {"project_not_found", "project_already_exists", "project_in_use", "project_busy"}:
        inspection = ["project", "list"]
    elif code in {"channel_not_found", "channel_already_exists"}:
        inspection = ["channel", "list"]
    elif code == "session_in_use":
        inspection = ["automation", "list"]
    elif code == "session_not_found" and getattr(args, "agent", None):
        inspection = ["session", "list", args.agent]
    elif code in {"agent_not_found", "last_agent", "agent_order_conflict", "agent_in_use"}:
        inspection = ["agent", "list"]
    elif code == "skill_not_found":
        inspection = ["skill", "inventory"]
    elif (
        area == "agent"
        and args.command == "soul"
        and failure
        and (code == "soul_conflict" or failure.request_state == "unknown")
    ):
        inspection = ["agent", "soul", "get", args.id]
        if code == "soul_conflict":
            explanation = (
                "SOUL.md was not overwritten. Merge your edits into the current text "
                "and use its revision."
            )
    elif (
        area == "provider"
        and args.command.startswith("custom-")
        and code
        and code.endswith("_not_found")
    ):
        inspection = ["provider", "custom", "list"]
    elif code == "agent_busy" and getattr(args, "id", None) and area == "agent":
        if args.id == os.environ.get("VBOT_RUN_AGENT_ID", "").strip():
            # The Agent's own Run keeps it busy; waiting inside that Run never ends it.
            explanation = _OWN_RUN_BUSY_EXPLANATION.format(agent_id=args.id)
        else:
            inspection = ["session", "list", args.id]
    elif code == "oauth_not_supported":
        inspection = ["provider", "list"]
    elif code in _ARCHIVE_CODES:
        inspection = ["archive", "list"]
    if code in {"archive_entry_busy", "archive_not_restorable"} and failure is not None:
        data = failure.data or {}
        target = _target_options(args, result)
        explanation = (
            _archive_busy_guidance(data, target)
            if code == "archive_entry_busy"
            else _not_restorable_guidance(data, target)
        )
        entry_id = data.get("entry_id")
        if isinstance(entry_id, str) and entry_id and inline_text(entry_id) == entry_id:
            inspection = ["archive", "show", entry_id]

    if (
        area == "chat"
        and failure
        and failure.method in {"chat.timeline", "chat.queue_list", "chat.run_result"}
    ):
        # Receipt reconciliation already prints the confirmed Session's status command.
        # The original CLI address may now belong to another Session.
        inspection = None
    sign_in: tuple[str, ...] | None = None
    if code == "auth_disabled" and area == "devices":
        inspection = None
    if code in {"auth_required", "access_denied", "devices_unavailable"} and result is not None:
        from cli.server_client import access_refusal

        explanation = access_refusal(result.instance, code, command=False) or explanation
        if code == "auth_required" and not is_loopback_target(result.instance):
            if result.instance.url.startswith("https://"):
                sign_in = ("vbot", "devices", "pair", result.instance.url)
            inspection = None

    if failure and failure.request_state in {"not_sent", "unknown"}:
        # The transport result already explains delivery and possible partial effects.
        explanation = ""
        if (
            failure.request_state == "not_sent"
            and result
            and result.instance.host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}
            and not is_url_target(result.instance)
        ):
            inspection = ["server", "status"]
    if area == "devices" and getattr(args, "command", None) in {"pair", "logout"}:
        # Both explain their own outcome; listing needs the sign-in they handle.
        explanation, inspection, sign_in = "", None, None

    commands = [sign_in] if sign_in else []
    if inspection:
        commands.append(("vbot", *inspection, *_target_options(args, result)))
    if code == "internal_error" and area != "log":
        commands.append(("vbot", "log", "list", *_target_options(args, result)))
    commands.append(help_command)
    # Values originate only from resource/target fields, never mutation payloads or credentials.
    safe_commands = tuple(
        command for command in commands if all(inline_text(token) == token for token in command)
    )
    return RecoveryGuidance(explanation, safe_commands)


def _archive_busy_guidance(data: Mapping[str, Any], target: tuple[str, ...]) -> str:
    """What to do about an archive entry another operation holds, by what holds it."""
    if isinstance(data.get("problem"), str):
        return (
            "An interrupted restore of this entry cannot finish. Resolve the problem the "
            "message names, or move the folder it names out of the data directory, then "
            "restart that server on its own computer: its next start finishes or undoes "
            "the restore."
        )
    if data.get("state") == "purging":
        command = _purge_command(data, target)
        return (
            "This entry is being deleted permanently and will not become restorable. vBot "
            "finishes the deletion in the background"
            + (f"; '{command}' finishes it now." if command else ".")
        )
    return _CODE_GUIDANCE["archive_entry_busy"]


# Blockers no action resolves: only deleting such an entry is left.
_FINAL_BLOCKERS = ("kind_not_restorable", "older_format", "payload_missing")


def _not_restorable_guidance(data: Mapping[str, Any], target: tuple[str, ...]) -> str:
    """Resolve the blockers; offer deleting the entry only when none can be resolved."""
    blockers = data.get("blockers")
    codes = (
        {
            blocker["code"]
            for blocker in blockers
            if isinstance(blocker, dict) and isinstance(blocker.get("code"), str)
        }
        if isinstance(blockers, list)
        else set()
    )
    final = [code for code in _FINAL_BLOCKERS if code in codes]
    if not final:
        return _CODE_GUIDANCE["archive_not_restorable"]
    command = _purge_command(data, target)
    return f"This entry can never be restored ({', '.join(final)})." + (
        f" If it is no longer needed, '{command}' deletes it permanently." if command else ""
    )


def _purge_command(data: Mapping[str, Any], target: tuple[str, ...]) -> str | None:
    entry_id = data.get("entry_id")
    if not isinstance(entry_id, str) or not entry_id or inline_text(entry_id) != entry_id:
        return None
    return format_command(("vbot", "archive", "purge", entry_id, "--yes", *target))


def _inspection(args: argparse.Namespace) -> list[str] | None:
    area = args.area
    if (
        area == "automation"
        and args.command in {"activity", "overview", "events"}
        and args.cursor is not None
    ):
        # The selected server itself can be wrong. Do not suggest its job list.
        return None
    if area == "wakeword" and args.command == "set":
        return ["wakeword", "show", *(["--computer", args.computer] if args.computer else [])]
    if area == "channel" and args.command == "whatsapp-account":
        return ["channel", "whatsapp", "status", args.id]
    if area == "channel" and args.command.startswith("telegram-"):
        if args.command == "telegram-revoke":
            return ["channel", "telegram", "chats", args.id]
        if args.command != "telegram-status" and getattr(args, "setup_id", None):
            return ["channel", "telegram", "status", args.setup_id]
    if area == "chat":
        if args.session:
            return ["session", "show", args.session, "--agent", args.agent, "--summary"]
        return ["session", "list", args.agent]
    if area in {"session", "memory"}:
        if area == "session" and args.command in {"permissions-set", "permissions-revoke"}:
            return ["session", "permissions", "show", args.agent, args.session]
        agent = getattr(args, "agent", None)
        if not agent:
            return ["agent", "list"]
        if area == "memory" and args.command in {"history", "show", "diff", "revert"}:
            return [
                "memory",
                "history",
                agent,
                *(["--project"] if getattr(args, "project", False) else []),
            ]
        command = [area, "list", agent]
        if area == "memory":
            project = getattr(args, "project", False)
            scopes = {"project"} if project else {"agent", "user"}
            if args.scope in scopes:
                command.extend(("--scope", args.scope))
            if project:
                command.append("--project")
        return command
    if area == "config" and getattr(args, "path", None):
        return ["config", "describe", args.path]
    if area == "provider" and args.command.startswith("custom-"):
        provider = getattr(args, "provider", None)
        return (
            ["provider", "custom", "show", provider] if provider else ["provider", "custom", "list"]
        )
    if area == "prompt":
        return ["prompt", "list", "--scope", args.scope] if args.scope else ["prompt", "list"]
    if area == "skill" and getattr(args, "scope", None):
        if args.scope == "own":
            # This Run shorthand belongs to install, not the read command.
            return ["skill", "inventory"]
        return ["skill", "read", "--scope", args.scope]
    if area == "extensions" and getattr(args, "selector", None) not in {
        None,
        "list",
        "reload",
        "enable",
        "disable",
    }:
        if args.command in {"run", "operations"}:
            return ["extensions", "operations", args.selector]
        return ["extensions", "show", args.selector]
    if area == "task-model" and args.command == "local-unload":
        return ["task-model", "local", "memory"]
    if area == "task-model" and getattr(args, "task_type", None):
        if args.command == "options":
            return ["task-model", "target", "list", args.task_type]
        if args.command == "set":
            if not (args.option_pairs or args.options_json is not None or args.options_stdin):
                return ["task-model", "target", "list", args.task_type]
            return ["task-model", "option", "list", args.task_type, args.target]
        return ["task-model", "option", "list", args.task_type]
    if area in {"doctor", "home", "uninstall", "desktop"}:
        # These can fail before a target is resolved, or use an install-record target.
        # Do not invent defaults and thereby inspect a different instance.
        return None
    return list(_INSPECTIONS[area]) if area in _INSPECTIONS else None


def _target_options(args: argparse.Namespace, result: CommandResult) -> tuple[str, ...]:
    return target_options(
        result.instance,
        include_data_dir=not is_url_target(result.instance)
        or bool(getattr(args, "data_dir", None)),
    )


def target_options(instance: ServerInstance, *, include_data_dir: bool = True) -> tuple[str, ...]:
    """Keep a resolved target in a follow-up command, including its local credential source."""
    address = (
        ("--url", instance.url)
        if is_url_target(instance)
        else ("--host", instance.host, "--port", str(instance.port))
    )
    return (*address, *(("--data-dir", str(instance.data_dir)) if include_data_dir else ()))


def format_command(tokens: tuple[str, ...]) -> str:
    """Render literal arguments for the platform's usual shell, including paths with spaces."""
    if os.name != "nt":
        return shlex.join(tokens)
    return " ".join(
        token if re.fullmatch(r"[\w./:@=,+%-]+", token) else "'" + token.replace("'", "''") + "'"
        for token in tokens
    )
