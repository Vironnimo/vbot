"""Build the Activity picker and inspect or stop the selected background work."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from cli.tui.actions import _current
from cli.tui.dialogs import Picker, TextDialog
from cli.tui.rendering import (
    flatten,
    pretty,
    terminal_label,
    tool_summary,
)
from cli.tui.state import Conversation, JsonObject

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp


def _choices(view: Conversation, work_state: JsonObject) -> list[tuple[str, Any]]:
    choices: list[tuple[str, Any]] = []
    seen: set[str] = set()
    # A fork shares the transcript, but its source still owns that work.
    for item in flatten([row for row in view.items if not row.get("inherited")]):
        if item.get("type") != "tool_call":
            continue
        result = item.get("result") or {}
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                continue
        if not isinstance(result, dict):
            continue
        data = result.get("data") or {}
        if not isinstance(data, dict):
            continue
        if item.get("name") == "subagent" and data.get("id") and data["id"] not in seen:
            seen.add(data["id"])
            description = (item.get("arguments") or {}).get("description") or data.get(
                "agent_id", data["id"]
            )
            choices.append(
                (f"Sub-Agent · {description} · {data.get('status', '')}", ("subagent", data))
            )
        if data.get("command_id") and data["command_id"] not in seen:
            seen.add(data["command_id"])
            command = tool_summary(item)
            if not command:
                arguments = item.get("arguments")
                value = arguments.get("command") if isinstance(arguments, dict) else None
                command = value if isinstance(value, str) and value else data["command_id"]
            choices.append((f"Command · {command}", ("command", data)))
    for row in view.facts.get("reflection_runs", []):
        choices.append(
            (
                f"Background review · {row.get('kind', '')} · {row.get('status', '')}",
                ("detail", row),
            )
        )
    for entry in work_state.get("running", []):
        kind = entry["kind"]
        identity = entry["id"]
        choices = [
            choice
            for choice in choices
            if not (
                choice[1][0] == kind
                and choice[1][1].get("id", choice[1][1].get("command_id")) == identity
            )
        ]
        data = dict(entry)
        if kind == "command":
            data["command_id"] = identity
        choices.insert(
            0, (f"{kind.capitalize()} · {entry['label']} · {entry['status']}", (kind, data))
        )
    choices.append(("Inspect all current background work", ("work", work_state)))
    return choices


def _address(agent: str, project: str | None) -> str:
    return agent + "@" + project if project and "@" not in agent else agent


async def menu(app: ConversationApp) -> None:
    view = app._require_session("Activity")
    if view is None:
        return
    key = view.key

    work_state = await app.client.rpc("chat.work", view.params())
    if not _current(app, view, key):
        return
    choices = _choices(view, work_state)
    selected = await app.push_screen_wait(
        Picker("Activity · selected conversation and its Sub-Agents", choices)
    )
    if not selected or not _current(app, view, key):
        return
    kind, data = selected
    if kind == "subagent":
        child = _address(data["agent_id"], data.get("project_id"))
        work = {"agent_id": child, "session_id": data["session_id"], "id": data["id"]}
        result = await app.client.rpc("subagent.inspect", work)
        if not _current(app, view, key):
            return
        choices = [
            ("Open Sub-Agent Session", "open"),
            ("Inspect work and outcome", "detail"),
        ]
        # Live rows name the selection from before the picker opened.
        # History rows need the exact inspection to identify today's work.
        selection = data if data.get("generation_id") else result
        if selection.get("generation_id"):
            choices.append(("Stop this Sub-Agent and its background work", "stop"))
        action = await app.push_screen_wait(Picker("Sub-Agent", choices))
        if not _current(app, view, key):
            return
        target = result.get("agent_id", data.get("agent_id"))
        project = result.get("project_id", data.get("project_id"))
        target = _address(target, project)
        session = result.get("session_id", data.get("session_id"))
        if action == "open":
            await app.navigation.open(
                Conversation(
                    target,
                    session=session,
                    parent={"agent_id": view.agent, "session_id": view.session},
                )
            )
        elif action == "stop":
            await app.client.rpc(
                "subagent.stop",
                {
                    **work,
                    "expected_generation_id": selection["generation_id"],
                    "scope": "tree",
                    "run_id": selection.get("run_id")
                    if selection.get("status") == "running"
                    else None,
                    "item_id": selection.get("item_id"),
                },
            )
            current = await app.client.rpc("subagent.inspect", work)
            if _current(app, view, key):
                app._notice(f"Sub-Agent status is {terminal_label(current['status'])}.")
        elif action == "detail":
            await app.push_screen_wait(
                TextDialog("Sub-Agent activity", pretty(result), read_only=True)
            )
    elif kind == "command":
        action = await app.push_screen_wait(
            Picker(
                "Background command",
                [("Read current output", "command_output"), ("Stop command", "stop_command")],
            )
        )
        if action and _current(app, view, key):
            result = await app.client.rpc(
                f"chat.{action}",
                {
                    "session_id": data.get("session_id", view.session),
                    "command_id": data["command_id"],
                },
            )
            await app.push_screen_wait(TextDialog("Command output", pretty(result), read_only=True))
    elif kind == "terminal":
        target = _address(data["agent_id"], data.get("project_id"))
        await app.navigation.open(Conversation(target, session=data["session_id"]))
    else:
        result = data
        await app.push_screen_wait(TextDialog("Background work", pretty(result), read_only=True))
