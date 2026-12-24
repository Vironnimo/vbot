"""Model and reasoning choices for the terminal conversation accessor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cli.tui.dialogs import Picker, TextDialog
from cli.tui.rendering import pretty
from cli.tui.state import Conversation, JsonObject
from cli.tui.transport import ClientError
from core.providers.reasoning import THINKING_EFFORT_ORDER
from core.settings import ALLOWED_THINKING_EFFORTS

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp


_MODEL_CHANGED = "The Model changed. Open F4 again to choose a thinking effort for it."


def _current(app: ConversationApp, view: Conversation, key: tuple) -> bool:
    return app.conversation is view and view.key == key and view.available


def configured_value(app: ConversationApp, view: Conversation, field: str) -> Any:
    """Read the Agent/Team Agent's effective value from the loaded roster."""
    if "@" in view.agent:
        agent_id, _separator, project_id = view.agent.partition("@")
        project = next(
            (row for row in app.navigation.projects if row.get("project_id") == project_id), None
        )
        scan = (project or {}).get("scan") or {}
        team = scan.get("team", [])
        row = next((item for item in team if item.get("agent_id") == agent_id), None)
    else:
        row = next((item for item in app.navigation.agents if item.get("id") == view.agent), None)
    effective = (row or {}).get("effective")
    value = effective.get(field) if isinstance(effective, dict) else None
    return value.get("value") if isinstance(value, dict) else None


def effective_value(app: ConversationApp, view: Conversation, field: str) -> Any:
    """Resolve a Session capture or draft override before its Agent setting."""
    if field in view.overrides and view.overrides[field] is not None:
        return view.overrides[field]
    return configured_value(app, view, field)


def model_reference(app: ConversationApp, view: Conversation) -> str | None:
    value = effective_value(app, view, "model")
    return value if isinstance(value, str) and value else None


def _current_effort_label(app: ConversationApp, view: Conversation) -> str:
    value = effective_value(app, view, "thinking_effort")
    return value if isinstance(value, str) and value else "not set"


def model_choices(models: Any, *, current: str | None = None) -> list[tuple[str, str]]:
    """Project a Model catalog into the labels and references every TUI picker uses."""
    if not isinstance(models, list):
        return []
    current_base = current.partition("::")[0] if current else None
    choices: list[tuple[str, str]] = []
    for row in models:
        if not isinstance(row, dict):
            continue
        provider = row.get("provider_id")
        model_id = row.get("model_id")
        reference = row.get("id")
        if (
            not isinstance(reference, str)
            and isinstance(provider, str)
            and isinstance(model_id, str)
        ):
            reference = f"{provider}/{model_id}"
        if not isinstance(reference, str) or not reference:
            continue
        name = row.get("name") or model_id or reference
        label = f"{name} · {reference}"
        if current == reference:
            label += " · current"
        elif current and reference == current_base:
            # A bare Model can use a different Connection (even a paid one).
            # Keep the exact pin selectable separately from automatic routing.
            connection, _, account = current.partition("::")[2].partition(":")
            profiles = row.get("wire_profiles")
            accounts = (row.get("available_accounts") or {}).get(connection)
            if (profiles is None or connection in profiles) and (
                not account or accounts is None or account in accounts
            ):
                choices.append((f"{name} · {current} · current", current))
            label += " · automatic connection"
        choices.append((label, reference))
    return choices


def _reasoning_choices(
    model: JsonObject, model_reference: str, current_effort: str | None
) -> tuple[list[tuple[str, str]], str]:
    """Expose the selected Model's effective Connection ladder within accepted values.

    Returns the choices, or none and the notice that explains why: the Model has
    no thinking effort levels, or its Connection cannot accept an effort.
    """
    reasoning = (model.get("capabilities") or {}).get("reasoning") or {}
    if reasoning.get("supported") is False:
        return [], "This Model offers no thinking effort levels."

    profiles = model.get("wire_profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    usable = model.get("usable_connections")
    if not isinstance(usable, list):
        usable = list(profiles)
    pinned = model_reference.partition("::")[2] if "::" in model_reference else None
    pinned_connection = pinned.split(":", 1)[0] if pinned else None
    connection: str | None
    if pinned_connection:
        if pinned_connection not in usable:
            return [], (
                f"The pinned Connection {pinned_connection} is unavailable; "
                "choose another Model first."
            )
        connection = pinned_connection
    else:
        connection = next(iter(usable), None)
    profile = profiles.get(connection) if isinstance(connection, str) else None
    if isinstance(profile, dict) and profile.get("reasoning_dialect") == "none":
        return [], f"Connection {connection} cannot send a thinking effort for this Model."
    ladder = profile.get("reasoning_ladder") if isinstance(profile, dict) else None
    if not isinstance(ladder, list) or not ladder:
        ladder = list(THINKING_EFFORT_ORDER)

    mandatory = reasoning.get("mandatory") is True
    efforts: list[str] = []
    for value in ladder:
        if (
            isinstance(value, str)
            and value in ALLOWED_THINKING_EFFORTS
            and not (value == "none" and mandatory)
            and value not in efforts
        ):
            efforts.append(value)
    choices = [
        (f"{value} · current" if value == current_effort else value, value) for value in efforts
    ]
    return choices, "" if choices else "This Model offers no thinking effort levels."


async def menu(app: ConversationApp) -> None:
    """Open model settings while preserving conversation and async stale guards."""
    view = app.conversation
    if view is None or not view.available:
        return
    key = view.key
    generation = view.expected_generation_id
    current_model = model_reference(app, view)

    def model_unchanged() -> bool:
        if model_reference(app, view) == current_model:
            return True
        app._notice(_MODEL_CHANGED, error=True)
        return False

    model_label = current_model or "not configured"
    operation = await app.push_screen_wait(
        Picker(
            f"Session settings · Model {model_label} · "
            f"preferred effort {_current_effort_label(app, view)}",
            [
                ("Choose Model", "model"),
                ("Choose thinking effort", "thinking_effort"),
                ("Inspect context and Usage", "usage"),
            ],
        )
    )
    if not _current(app, view, key):
        return
    if operation == "usage":
        await app.push_screen_wait(
            TextDialog(
                "Context and Usage",
                pretty(
                    {
                        field: view.facts.get(field)
                        for field in ("context_usage", "session_usage", "compaction_policy")
                    }
                ),
                read_only=True,
            )
        )
        return
    if operation == "model":
        response = await app.client.rpc("model.list", {"task": "chat"})
        if not _current(app, view, key):
            return
        choices = model_choices(response.get("models"), current=current_model)
        if not choices:
            app._notice("No usable chat Models are available.", error=True)
            return
    elif operation == "thinking_effort":
        if not model_unchanged():
            return
        choices, unavailable = [], ""
        if current_model:
            try:
                response = await app.client.rpc("model.get", {"model": current_model})
            except (ClientError, OSError) as exc:
                if not _current(app, view, key):
                    return
                app._notice(f"Could not read Model reasoning capabilities: {exc}", error=True)
            else:
                if not _current(app, view, key) or not model_unchanged():
                    return
                model = response.get("model")
                if isinstance(model, dict):
                    current_effort = effective_value(app, view, "thinking_effort")
                    choices, unavailable = _reasoning_choices(
                        model,
                        current_model,
                        current_effort if isinstance(current_effort, str) else None,
                    )
                else:
                    unavailable = "Could not read Model reasoning capabilities."
        else:
            app._notice("No effective Model is configured; choose a Model first.")
            return
        if not choices:
            if unavailable:
                app._notice(unavailable)
            return
    else:
        return

    value = await app.push_screen_wait(Picker(f"Choose {operation.replace('_', ' ')}", choices))
    if value is None or not _current(app, view, key):
        return
    if operation == "thinking_effort" and not model_unchanged():
        return
    changes: JsonObject = {operation: value}
    if view.session:
        if not generation or view.expected_generation_id != generation:
            app.navigation.schedule_refresh()
            app._notice("Reopen the Session before changing its settings.", error=True)
            return
        view.refresh_revision += 1
        params = {**view.params(), "agent_overrides": changes, "expected_generation_id": generation}
        if operation == "thinking_effort":
            params["expected_model"] = current_model
        try:
            result = await app.client.rpc("session.set_agent_overrides", params)
        except ClientError as exc:
            if exc.code == "session_not_found":
                if _current(app, view, key):
                    app.navigation.schedule_refresh()
                raise
            if operation != "thinking_effort" or exc.code != "settings_conflict":
                raise
            if _current(app, view, key):
                app.navigation.schedule_refresh()
                app._notice(_MODEL_CHANGED, error=True)
            return
        if view.key != key or not view.available or view.expected_generation_id != generation:
            return
        # A read started while the mutation was pending can still contain the
        # previous settings. Its response must not replace this confirmed result.
        view.refresh_revision += 1
        view.overrides = result.get("agent_overrides") or {}
    else:
        for field, replacement in changes.items():
            if replacement is None:
                view.overrides.pop(field, None)
            else:
                view.overrides[field] = replacement
    app.submissions.changed(view)
    app._notice("Session setting saved" if view.session else "Draft setting selected")
