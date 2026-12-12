"""Telegram setup, invitations and chat access over the Channel RPC."""

from __future__ import annotations

import argparse
import os
import secrets
from collections.abc import Mapping
from typing import Any

from cli._input import _read_secret
from cli._recovery import format_command, target_options
from cli._server_target import CommandResult, ServerInstance, resolve_instance
from cli.formatting import inline_text
from cli.rpc_client import public_fields, rpc_call

_BOT = ("id", "username", "name")
_CHAT = ("chat_id", "username", "name", "kind")
_OPEN_SETUP = "Ask the user to open Telegram setup in this Session in vBot."


def dispatch_telegram(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    action = args.command.removeprefix("telegram-")
    if action in {"chats", "revoke"}:
        return _chat_access(action, args, instance)

    params: dict[str, Any] = {}
    agent = os.environ.get("VBOT_RUN_AGENT_ID")
    session = os.environ.get("VBOT_RUN_SESSION_ID")
    if agent or session:
        if not agent or not session:
            return CommandResult(
                False, "Telegram setup needs the Run's Agent and Session.", instance, refused=True
            )
        if action not in {"setup", "rotate", "invite", "status", "cancel"}:
            return CommandResult(False, _OPEN_SETUP, instance, refused=True)
        if getattr(args, "_target_arguments", {}) and instance.url != resolve_instance().url:
            return CommandResult(
                False, "Use the Run's server. Omit server options.", instance, refused=True
            )
        project = os.environ.get("VBOT_RUN_PROJECT_ID")
        params["caller"] = {
            "agent_id": f"{agent}@{project}" if project else agent,
            "session_id": session,
        }

    if action in {"setup", "rotate", "invite"}:
        method = "channel.telegram.setup"
        if action == "setup":
            params["mode"] = "connect"
        else:
            params.update(id=args.id, mode="group" if action == "invite" and args.group else action)
    else:
        params["setup_id"] = args.setup_id
        method = "channel.telegram.status" if action == "status" else "channel.telegram.step"
        if action != "status":
            params["action"] = action
        if action == "token":
            try:
                token = _read_secret("Telegram bot token: ").strip()
            except OSError, ValueError:
                return CommandResult(
                    False,
                    "Cannot read the token. Pipe it on UTF-8 stdin or use the hidden prompt "
                    "without --json.",
                    instance,
                    refused=True,
                )
            if not token:
                return CommandResult(False, "Enter a non-empty bot token.", instance, refused=True)
            params["token"] = token
        elif action == "create":
            username = (
                args.username if args.username is not None else f"vbot_{secrets.token_hex(4)}_bot"
            )
            params.update(
                action="manage", manager_id=args.manager_id, name=args.name, username=username
            )
            if args.enable_management:
                params["enable_management"] = True
        elif action in {"confirm", "relink"}:
            params["confirmation"] = args.confirmation
    if getattr(args, "agent", None):
        params["agent_id"] = args.agent

    reply = rpc_call(instance, method, params)
    if not reply.ok:
        return reply.to_command_result()
    # Starting an invitation never returns its private URL. Resolve it for the
    # operator in the same command, retaining the setup id even if that read fails.
    if action == "invite" and not agent and reply.data.get("phase") == "pair":
        status = rpc_call(instance, "channel.telegram.status", {"setup_id": reply.data["setup_id"]})
        if not status.ok:
            data = _setup_fields(reply.data, operator=False)
            return CommandResult(
                False,
                f"Invitation {inline_text(data['setup_id'])} started. "
                f"Could not read its link. {status.message}",
                instance,
                failure=status.failure,
                data=data,
            )
        reply = status
    data = _setup_fields(reply.data, operator=not agent)
    return CommandResult(
        True,
        _progress(instance, data, operator=not agent),
        instance,
        data=data,
        attention=("Telegram setup needs attention.",)
        if data.get("phase") in {"failed", "expired"}
        else (),
    )


def _setup_fields(row: Mapping[str, Any], *, operator: bool) -> dict[str, Any]:
    data = public_fields(
        row, "setup_id", "mode", "phase", "channel_id", "agent_id", "expires_at", "error", "result"
    )
    if operator:
        data.update(public_fields(row, "link", "confirmation"))
    data["bot"] = public_fields(row["bot"], *_BOT) if row.get("bot") else None
    data["contact"] = public_fields(row["contact"], *_CHAT) if row.get("contact") else None
    data["agents"] = [public_fields(a, "id", "name", "kind") for a in row.get("agents", ())]
    data["managers"] = [public_fields(m, *_BOT, "can_manage_bots") for m in row.get("managers", ())]
    return data


def _label(row: Mapping[str, Any]) -> str:
    parts = [row.get("kind"), row.get("name")]
    if username := row.get("username"):
        parts.append(f"@{username}")
    parts.append(row.get("chat_id") or row.get("id"))
    return " ".join(inline_text(part) for part in parts if part)


def _progress(instance: ServerInstance, data: Mapping[str, Any], *, operator: bool) -> str:
    setup_id = inline_text(data["setup_id"])
    phase = data["phase"]
    mode = data["mode"]
    lines = [f"Telegram setup {setup_id} ({inline_text(mode)}, {inline_text(phase)})"]
    if channel := data.get("channel_id"):
        lines.append(f"Channel: {inline_text(channel)}")
    if bot := data["bot"]:
        lines.append(f"Bot: {_label(bot)}")
    if contact := data["contact"]:
        lines.append(f"Chat: {_label(contact)}")
    if agent_id := data.get("agent_id"):
        lines.append(f"Identity Agent: {inline_text(agent_id)}")
    if error := data.get("error"):
        lines.append(inline_text(error))

    def command(action: str, *args: str) -> str:
        return format_command(
            ("vbot", "channel", "telegram", action, setup_id, *args, *target_options(instance))
        )

    if phase == "done":
        lines.append(
            {
                "connected": "Bot connected.",
                "already_connected": "Bot already configured. Check the Channel status.",
                "rotated": "Token replaced.",
                "allowed": "Chat allowed.",
            }.get(data.get("result", ""), "Setup complete.")
        )
    elif phase == "failed":
        lines.append(_OPEN_SETUP if not operator else f"To restart: {command('reset')}")
    elif phase == "expired":
        lines.append("Start a new setup.")
    elif phase != "cancelled":
        if expires := data.get("expires_at"):
            lines.append(f"Expires: {inline_text(expires)}")
        if not operator:
            lines.append(_OPEN_SETUP + " Keep tokens and private links out of messages.")
        elif phase == "token":
            if mode == "connect":
                lines.append("For a new bot, send /newbot to @BotFather on Telegram.")
            lines.append(f"Enter the token at the hidden prompt: {command('token')}")
            if mode == "connect" and data["managers"]:
                lines.append("Or create a bot through one of these Channels:")
                for manager in data["managers"]:
                    hint = "" if manager["can_manage_bots"] else " (requires --enable-management)"
                    lines.append(f"  {_label(manager)}{hint}")
                lines.append(
                    "Management lets that bot retrieve and replace tokens of bots it creates. "
                    "It stays enabled if you cancel setup."
                )
                managers = data["managers"]
                if len(managers) == 1 and not managers[0]["can_manage_bots"]:
                    create = command("create", managers[0]["id"], "--enable-management")
                    lines.append(f"To grant permission and create a bot: {create}")
                else:
                    choice = managers[0]["id"] if len(managers) == 1 else "<manager-channel-id>"
                    lines.append(f"To create a bot: {command('create', choice)}")
        elif phase in {"pair", "managed"}:
            if link := data.get("link"):
                if phase == "managed":
                    lines.append(
                        "Open in Telegram with an account allowed to chat with the manager bot. "
                        "Keep the suggested username so vBot can match the new bot."
                    )
                elif mode == "group":
                    lines.append("Open in Telegram and select the group to add.")
                else:
                    lines.append(
                        "Only the intended person should open this link and tap Start in Telegram."
                    )
                lines.append(inline_text(link))
            else:
                lines.append("Read status to get the private Telegram link.")
            lines.append(f"Next: {command('status')}")
        elif phase in {"confirm", "rotate"}:
            confirmation = f"--confirmation={data['confirmation']}"
            options = [confirmation]
            if phase == "rotate":
                lines.append("Check the bot before replacing its token.")
            else:
                lines.append("Check the bot and chat before granting access.")
                lines.append(
                    "Group members can use the Tools allowed by the Channel's group settings."
                    if mode == "group"
                    else "Only approve someone you trust. They can ask the Agent to use any Tool."
                )
                if mode == "connect" and not agent_id:
                    lines.extend(f"  {_label(item)}" for item in data["agents"])
                    options.extend(["--agent", "<agent-id>"])
            lines.append(f"To approve: {command('confirm', *options)}")
            if mode == "connect":
                lines.append(
                    f"Wrong account? Get a new private link: {command('relink', confirmation)}"
                )
            elif mode in {"invite", "group"}:
                lines.append(f"Wrong chat? Get a new invitation: {command('reset')}")
    return "\n".join(lines)


def _chat_access(action: str, args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    params = {"id": args.id}
    if action == "revoke":
        params["chat_id"] = args.chat_id
        if basis := getattr(args, "_access_review_basis", None):
            params["access_review_basis"] = basis
        reply = rpc_call(instance, "channel.telegram.revoke", params)
        if not reply.ok:
            return reply.to_command_result()
        data = public_fields(reply.data, "id", "chat_id", "removed")
        outcome = "Access removed" if data["removed"] else "No access to remove"
        return CommandResult(
            True,
            f"{outcome} for {inline_text(args.chat_id)} on {inline_text(args.id)}.",
            instance,
            data=data,
        )

    reply = rpc_call(instance, "channel.telegram.directory", params)
    if not reply.ok:
        return reply.to_command_result()
    data = public_fields(reply.data, "id", "error")
    data["bot"] = public_fields(reply.data["bot"], *_BOT) if reply.data.get("bot") else None
    chats = [public_fields(chat, *_CHAT) for chat in reply.data["chats"]]
    data["chats"] = chats
    lines = [f"{inline_text(args.id)}: {len(chats)} allowed chats"]
    if bot := data["bot"]:
        lines.append(f"Bot: {_label(bot)}")
    lines.extend(_label(chat) for chat in chats)
    if error := data.get("error"):
        lines.append(inline_text(error))
    return CommandResult(
        True,
        "\n".join(lines),
        instance,
        data=data,
        attention=(inline_text(error),) if error else (),
    )
