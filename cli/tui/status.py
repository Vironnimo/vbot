"""Project location, Model, context meter and status hints for a conversation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual.content import Content

from cli.formatting import ssh_location
from cli.tui.rendering import terminal_label
from cli.tui.state import Conversation, JsonObject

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


def _context_warning(used: int, window: int | None, policy: JsonObject) -> tuple[str, str]:
    """Match the WebUI ring, but keep the trigger visible even at critical fill."""
    fill = used / window if window else None
    point = None
    detail = ""
    if policy.get("enabled") is False:
        detail = "Auto-compact off"
    elif policy.get("enabled") is True:
        trigger = policy.get("trigger") or {}
        kind = trigger.get("type")
        threshold = trigger.get("threshold")
        tokens = trigger.get("tokens")
        if (
            window
            and kind == "context_ratio"
            and isinstance(threshold, (int, float))
            and threshold > 0
        ):
            point = threshold
            detail = f"Compact at {threshold * 100:g}%"
        if (
            kind in {"input_tokens", "context_ratio"}
            and isinstance(tokens, int)
            and tokens > 0
            and (not window or point is None or tokens / window < point)
        ):
            if used >= tokens and not window:
                return "$warning", "Compaction threshold met"
            point = tokens / window if window else None
            detail = f"Compact at {tokens:,} tokens"
        if point is not None and fill is not None and fill >= point:
            detail = "Compaction threshold met"

    if fill is None:
        return "$text-muted", detail
    # Allow for binary rounding at e.g. 80% - 10 percentage points.
    warn_at = point - 0.1 - 1e-9 if point is not None and point < 1 else 0.7
    style = "$error" if fill >= 0.9 else "$warning" if fill >= warn_at else "$text-muted"
    return style, detail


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
    view: Conversation, width: int, model: object, effort: object, *, limit: int
) -> Content:
    """Styled Model, thinking effort and color-coded context meter."""
    segments: list[str | tuple[str, str]] = []
    separator = (" · ", "$text-dim")

    if isinstance(model, str) and model:
        segments.append((terminal_label(short_model(model)), "$foreground"))
    if isinstance(effort, str) and effort:
        if segments:
            segments.append(separator)
        segments.append((terminal_label(effort), "$text-muted"))
    settings = Content.assemble(*segments)
    context = view.facts.get("context_usage") or {}
    used = context.get("input_tokens", context.get("total_tokens", context.get("tokens")))
    if not isinstance(used, int):
        return settings.truncate(limit, ellipsis=True)
    window = context.get("context_window")
    if not isinstance(window, int) or window <= 0:
        window = None
    style, detail = _context_warning(used, window, view.facts.get("compaction_policy") or {})
    if window:
        filled = min(5, max(1 if used > 0 else 0, round(used * 5 / window)))
        bar = "▰" * filled + "▱" * (5 - filled)
        usage = f"{bar} {max(0, used * 100 // window)}%"
        if width >= 92:
            usage += f" ({compact_tokens(used)}/{compact_tokens(window)})"
    else:
        usage = f"{compact_tokens(used)} context"
    if detail:
        usage += f" · {detail}"
    meter = Content.assemble((usage, style))
    # Give the warning priority over a long Model name, even on narrow terminals.
    room = limit - meter.cell_length - len(separator[0])
    if not settings.plain or room < 1:
        return meter.truncate(limit, ellipsis=True)
    return Content.assemble(settings.truncate(room, ellipsis=True), separator, meter)
