"""Prompt catalog formatting with stable ordering and framing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.prompts._types import (
    ChannelPromptMetadata,
    OnDemandEntry,
    SkillPromptMetadata,
)
from core.skills.skills import format_skill_catalog_entries
from core.tools.model_names import model_tool_name


def _format_tool_list(
    tool_definitions: list[dict[str, Any]], *, shell_name: str | None = None
) -> str:
    return "\n".join(
        f"- {model_tool_name(definition['name'], shell_name=shell_name)}: "
        f"{definition['description']}"
        for definition in tool_definitions
    )


def _format_on_demand_tool_list(
    entries: Sequence[OnDemandEntry], *, shell_name: str | None = None
) -> str:
    """Distinguish apps from callable Tools, preserving the given order."""
    lines = []
    for entry in entries:
        name = model_tool_name(entry.name, shell_name=shell_name)
        if entry.is_group:
            lines.append(f"- App: {name}" + (f" — {entry.summary}" if entry.summary else ""))
        else:
            lines.append(f"- {name}" + (f": {entry.summary}" if entry.summary else ""))
    return "\n".join(lines)


def format_app_catalog(groups: Mapping[str, str]) -> str:
    """Render just the app entries for a Model that lists ordinary Tools directly."""
    return _format_on_demand_tool_list(
        [OnDemandEntry(name, groups[name], is_group=True) for name in sorted(groups)]
    )


def _format_channel_list(channels: list[ChannelPromptMetadata]) -> str:
    # The ``core:channels`` block requires this producer, so with no enabled
    # channels the whole block renders nothing.
    return "\n".join(_channel_line(channel) for channel in channels)


def _channel_line(channel: ChannelPromptMetadata) -> str:
    """The line the ``core:channels`` block shows for one enabled channel."""
    return f"- {channel.id}: {channel.platform}"


def _format_skill_catalog(skills: Sequence[SkillPromptMetadata]) -> str:
    # The same origin headings and "- name: description" lines as the skill Tool's list.
    entries = format_skill_catalog_entries(skills)
    body = f"{entries}\n" if entries else ""
    return f"<available_skills>\n{body}</available_skills>"
