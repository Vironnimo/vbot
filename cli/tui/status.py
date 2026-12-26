"""Project location, Model, context meter and status hints for a conversation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual.content import Content

from cli.formatting import ssh_location
from cli.tui.rendering import terminal_label
from cli.tui.state import Conversation

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp


def display_path(path: str) -> str:
    """A path on the server's computer, as the file pickers write it."""
    return path.replace("\\", "/")


def short_model(reference: str) -> str:
    """`provider/model::connection` reads as the Model alone in the header."""
    base = reference.partition("::")[0]
    return base.rpartition("/")[2] or base


def compact_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}".removesuffix(".0") + "M"
    if value >= 1_000:
        return f"{value // 1_000}k"
    return str(value)


_STATUS_HINTS = (
    (" · Ctrl+X stops", "ctrl+x stop"),
    (" · F10 stops all", "f10 stop all"),
    (" · Ctrl+B returns to the parent", "ctrl+b parent"),
    (" · F6", "f6 queue"),
    (" · F7", "f7 open"),
)


def split_status_hint(message: str) -> tuple[str, str]:
    for suffix, label in _STATUS_HINTS:
        if message.endswith(suffix):
            return message.removesuffix(suffix), label
    return message, ""


def _context_bar(used: int, window: int) -> tuple[str, int, str]:
    pct = max(0, used * 100 // window)
    filled = min(5, max(1 if used > 0 else 0, round(used * 5 / window)))
    bar = "▰" * filled + "▱" * (5 - filled)
    style = "$error" if pct >= 90 else "$warning" if pct >= 75 else "$text-muted"
    return bar, pct, style


def where_content(where: str) -> Content:
    """Highlight the Project/Workspace name while keeping the path quiet."""
    head, sep, rest = where.partition(" · ")
    if not sep:
        return Content.assemble((head, "$foreground"))
    return Content.assemble((head, "$foreground"), (" · ", "$text-dim"), (rest, "$text-muted"))


def where_text(app: ConversationApp, view: Conversation) -> str:
    """The Project the conversation works in and its server-side directory.

    Mirrors the WebUI's composer row: the Project on the left, the Model and
    its context load on the right. A draft without a chosen Project works
    where the Agent's default Project does; an Agent without one works in its
    Workspace.
    """
    if ssh := ssh_location(view.facts.get("ssh_directory") or view.ssh_directory):
        return f"SSH · {ssh}"
    project_id = view.project if (view.session or view.project_selected) else None
    if project_id is None and view.session is None and not view.project_selected:
        address_project = view.agent.partition("@")[2] if "@" in view.agent else ""
        project_id = address_project or _agent_value(app, view.agent, "root_project_id")
    if project_id:
        project = next(
            (row for row in app.navigation.projects if row.get("project_id") == project_id),
            None,
        )
        name = str((project or {}).get("display_name") or project_id)
        if ssh := ssh_location((project or {}).get("ssh_directory")):
            return f"{name} · {ssh}"
        cwd = (project or {}).get("cwd")
        return f"{name} · {display_path(str(cwd))}" if cwd else name
    workspace = _agent_value(app, view.agent, "workspace")
    if workspace:
        return f"Workspace · {display_path(workspace)}"
    return "Workspace"


def _agent_value(app: ConversationApp, agent: str, key: str) -> str | None:
    row = app._agent_row(agent)
    value = (row or {}).get(key)
    return value if isinstance(value, str) and value else None


def welcome_subtitle(agent: str, model: object, effort: object) -> str:
    meta = [agent]
    if isinstance(model, str) and model:
        meta.append(short_model(model))
    if isinstance(effort, str) and effort:
        meta.append(effort)
    return " · ".join(meta)


def context_display(
    view: Conversation, width: int, model: object, effort: object
) -> tuple[str, Content]:
    """Styled Model, thinking effort and color-coded context meter."""
    segments: list[str | tuple[str, str]] = []
    plain_parts: list[str] = []

    def add_sep() -> None:
        if segments:
            segments.append((" · ", "$text-dim"))

    if isinstance(model, str) and model:
        name = terminal_label(short_model(model))
        add_sep()
        segments.append((name, "$foreground"))
        plain_parts.append(name)
    if isinstance(effort, str) and effort:
        effort = terminal_label(effort)
        add_sep()
        segments.append((effort, "$text-muted"))
        plain_parts.append(effort)
    context = view.facts.get("context_usage") or {}
    used = context.get("input_tokens", context.get("total_tokens", context.get("tokens")))
    window = context.get("context_window")
    if isinstance(used, int):
        add_sep()
        if isinstance(window, int) and window > 0:
            bar, pct, bar_style = _context_bar(used, window)
            if width >= 92:
                usage = f"{bar} {pct}% ({compact_tokens(used)}/{compact_tokens(window)})"
            else:
                usage = f"{bar} {pct}%"
            segments.append((usage, bar_style))
            plain_parts.append(usage)
        else:
            usage = f"{compact_tokens(used)} context"
            segments.append((usage, "$text-muted"))
            plain_parts.append(usage)
    plain = " · ".join(plain_parts)
    return plain, Content.assemble(*segments) if segments else Content("")
