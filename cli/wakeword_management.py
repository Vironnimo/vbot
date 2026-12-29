"""Desktop wakeword destinations over the connected server's management RPC."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from typing import Any

from cli._server_target import CommandResult, ServerInstance, resolve_instance
from cli.formatting import inline_text
from cli.rpc_client import rpc_call


def dispatch_wakeword(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    params: dict[str, Any] = {"action": args.command}
    agent = os.environ.get("VBOT_RUN_AGENT_ID")
    session = os.environ.get("VBOT_RUN_SESSION_ID")
    if agent or session:
        if not agent or not session:
            return CommandResult(
                False, "Wakeword routing needs the Run's Agent and Session.", instance, refused=True
            )
        if getattr(args, "_target_arguments", {}) and instance.url != resolve_instance().url:
            return CommandResult(
                False,
                "Use the Run's server. Omit server options and select a Desktop with --computer.",
                instance,
                refused=True,
            )
        project = os.environ.get("VBOT_RUN_PROJECT_ID")
        params["caller"] = {
            "agent_id": f"{agent}@{project}" if project else agent,
            "session_id": session,
        }
    if args.command != "list" and args.computer is not None:
        params["computer_id"] = args.computer
    if args.command == "set":
        if args.session == "this" and "caller" not in params:
            return CommandResult(
                False,
                "--session this needs an Agent Run. "
                "Use --session-id with an id from vbot session list.",
                instance,
                refused=True,
            )
        for key, value in (
            ("agent_id", args.agent),
            ("session", args.session),
            ("session_id", args.session_id),
            ("phrase", args.phrase),
        ):
            if value is not None:
                params[key] = value
        if args.reset:
            params["reset"] = True
    payload = rpc_call(instance, "voice.wakeword_routing", params)
    if not payload.ok:
        return payload.to_command_result()
    try:
        if args.command == "list":
            message = _computers(payload.data["computers"])
        else:
            message = _routing(payload.data, args)
    except KeyError, TypeError, AttributeError:
        return CommandResult(
            False,
            "Incomplete Wakeword reply. Check wakeword show before repeating a change.",
            instance,
        )
    return CommandResult(True, message, instance, data=payload.data)


def _computers(computers: list[dict[str, Any]]) -> str:
    lines = [f"Registered Desktops: {len(computers)}"]
    for item in computers:
        state = "online" if item["online"] else "offline"
        routing = "supported" if item["shared"] else "unavailable"
        lines.append(
            f"{inline_text(item['id'])}  {inline_text(item['name'])}  {state}, routing {routing}"
        )
    if any(item["online"] and item["shared"] for item in computers):
        return "\n".join(lines)
    supported = [inline_text(item["id"]) for item in computers if item["shared"]]
    if supported:
        lines.append(
            "No connected Desktop supports Wakeword routing. "
            f"Reconnect a Desktop that supports it ({', '.join(supported)})."
        )
    elif any(item["online"] for item in computers):
        lines.append("No connected Desktop supports Wakeword routing. Check the Desktop version.")
    else:
        lines.append(
            "No Desktop is connected to this server. Open vBot Desktop and connect to this server."
        )
    return "\n".join(lines)


def _destination(action: Mapping[str, Any]) -> str:
    if action.get("type") == "live_voice":
        return f"Live voice {inline_text(action['mode'])}"
    agent = inline_text(action["agent_id"]) if action["agent_id"] else "no Agent"
    behavior = action["session_behavior"]
    if behavior == "fixed":
        return f"{agent}, fixed Session {inline_text(action['session_id'])}"
    return f"{agent}, {inline_text(behavior)} Session"


def _routing(data: Mapping[str, Any], args: argparse.Namespace) -> str:
    routing = data["routing"]
    title = "Wakeword routing"
    if args.command == "set":
        scope = inline_text(args.phrase) if args.phrase else "default"
        title = f"Wakeword {scope} " + ("saved" if routing["changed"] else "unchanged")
    desktop = f"{inline_text(data['computer_name'])} ({inline_text(data['computer_id'])})"
    default = {
        key: routing[f"default_{key}"] for key in ("agent_id", "session_behavior", "session_id")
    }
    lines = [
        f"{title} on {desktop}",
        f"Voice: {inline_text(routing['state'])}",
        f"Default: {_destination(default)}",
    ]
    if routing.get("error_code"):
        lines.append(f"Voice error: {inline_text(routing['error_code'])}")
    for item in routing["phrases"]:
        action = item["action"]
        details = ["active" if item["active"] else "inactive"]
        if action["type"] == "command":
            overrides = [
                key
                for key, field in (("Agent", "agent_id"), ("Session", "session_behavior"))
                if action.get(field)
            ]
            details.append("overrides " + " and ".join(overrides) if overrides else "uses default")
        if item.get("problem"):
            details.append(inline_text(item["problem"]))
        lines.append(
            f"{inline_text(item['model_id'])} ({inline_text(item['label'])}): "
            f"{_destination(item['effective'])} [{', '.join(details)}]"
        )
    if not any(p["active"] and p["action"]["type"] == "command" for p in routing["phrases"]):
        lines.append("No active wake phrase sends commands to an Agent.")
    return "\n".join(lines)
