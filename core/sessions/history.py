"""Semantic Message history and Skill activation projections."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.sessions._types import (
    CHANNEL_MESSAGE_NOTE_PREFIX,
    EFFORT_CHANGE_NOTE_PREFIX,
    PROJECT_TOOL_LOADED_STATUS,
    PROJECT_TOOL_MESSAGE_NAME,
    PROMPT_BLOCK_CHANGE_NOTE_PREFIX,
    SKILL_AVAILABLE_NOTE_PREFIX,
    SKILL_CONTEXT_NOTE_PREFIX,
    SKILL_TOOL_LOADED_STATUS,
    SKILL_TOOL_MESSAGE_NAME,
    TOOL_CHANGE_NOTE_PREFIX,
)
from core.skills.policy import SkillPackageRef
from core.skills.skills import format_skill_activation_context

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage


def editable_session_message_index(messages: Sequence[ChatMessage], message_id: str | None) -> int:
    if not isinstance(message_id, str) or not message_id:
        raise ChatSessionError("history edit target must be a non-empty message id")
    # Match the store's edit target: the newest current User entry with this
    # public id. Imported/materialized ids are not a unique history position.
    index = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if messages[index].id == message_id and messages[index].role == "user"
        ),
        None,
    )
    if index is None:
        raise ChatSessionError(f"history edit target is not active: {message_id}")
    target = messages[index]
    if target.role != "user" or not isinstance(target.content, str) or target.sender is not None:
        raise ChatSessionError("history edit target must be an own plain-text user message")
    latest_takeover = max(
        (index for index, message in enumerate(messages) if message.role == "agent_takeover"),
        default=-1,
    )
    if index <= latest_takeover:
        raise ChatSessionError("history edit target cannot precede the latest agent takeover")
    return index


def _skill_context_note_content(name: str, content: str) -> str:
    return SKILL_CONTEXT_NOTE_PREFIX + json.dumps(
        {"name": name, "content": content}, ensure_ascii=False, separators=(",", ":")
    )


def is_skill_context_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(SKILL_CONTEXT_NOTE_PREFIX)
    )


def skill_context_note_payload(message: ChatMessage) -> tuple[str, str] | None:
    if not is_skill_context_note(message) or not isinstance(message.content, str):
        return None
    try:
        data = json.loads(message.content.removeprefix(SKILL_CONTEXT_NOTE_PREFIX))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    name, content = data.get("name"), data.get("content")
    return (name, content) if isinstance(name, str) and name and isinstance(content, str) else None


def skill_context_note_name(message: ChatMessage) -> str | None:
    payload = skill_context_note_payload(message)
    return payload[0] if payload else None


def skill_tool_activation(message: ChatMessage) -> tuple[str, str] | None:
    if (
        message.role != "tool"
        or message.name != SKILL_TOOL_MESSAGE_NAME
        or not isinstance(message.content, str)
    ):
        return None
    try:
        envelope = json.loads(message.content)
    except json.JSONDecodeError:
        return None
    if not isinstance(envelope, dict) or envelope.get("ok") is not True:
        return None
    data = envelope.get("data")
    if not isinstance(data, dict) or data.get("status") != SKILL_TOOL_LOADED_STATUS:
        return None
    name, content = data.get("name"), data.get("content")
    if not isinstance(name, str) or not name or not isinstance(content, str) or not content:
        return None
    resources = data.get("resource_files")
    files: list[str] = []
    guidance = ""
    directory = ""
    if resources is not None:
        if not isinstance(resources, dict):
            return None
        resource_guidance = resources.get("guidance")
        resource_files = resources.get("files")
        resource_directory = resources.get("directory", "")
        if (
            not isinstance(resource_guidance, str)
            or not isinstance(resource_files, list)
            or not all(isinstance(file, str) and file for file in resource_files)
            or not isinstance(resource_directory, str)
        ):
            return None
        guidance = resource_guidance
        files = resource_files
        directory = resource_directory
    access = data.get("environment_access", "")
    if not isinstance(access, str):
        return None
    return name, format_skill_activation_context(
        name,
        content,
        resource_files=files,
        resource_guidance=guidance,
        resource_directory=directory,
        environment_access=access,
    )


def skill_tool_activation_name(message: ChatMessage) -> str | None:
    activation = skill_tool_activation(message)
    return activation[0] if activation else None


def project_tool_context_id(message: ChatMessage) -> str | None:
    if (
        message.role != "tool"
        or message.name != PROJECT_TOOL_MESSAGE_NAME
        or not isinstance(message.content, str)
    ):
        return None
    return project_id_from_tool_result(message.content)


def project_id_from_tool_result(content: str) -> str | None:
    """Read a successful Project load from its stored Tool result envelope."""
    try:
        envelope = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(envelope, dict) or envelope.get("ok") is not True:
        return None
    data = envelope.get("data")
    value = (
        data.get("project_id")
        if isinstance(data, dict) and data.get("status") == PROJECT_TOOL_LOADED_STATUS
        else None
    )
    return value if isinstance(value, str) and value else None


def latest_project_tool_context_id(messages: list[ChatMessage]) -> str | None:
    for message in reversed(messages):
        if project_id := project_tool_context_id(message):
            return project_id
    return None


def image_reference_stats(messages: Sequence[ChatMessage]) -> tuple[int, int]:
    """Count User images and find the highest assigned number, including gaps."""
    from core.chat.content_blocks import MediaBlock

    count = highest = 0
    for message in messages:
        if not isinstance(message.content, list):
            continue
        for block in message.content:
            if isinstance(block, MediaBlock) and block.media_type.startswith("image/"):
                count += 1
                highest = max(highest, block.image_reference or 0)
    return count, highest


def _skill_contexts(messages: list[ChatMessage]) -> dict[str, str]:
    result: dict[str, str] = {}
    for message in messages:
        activation = skill_context_note_payload(message) or skill_tool_activation(message)
        if activation:
            result[activation[0]] = activation[1]
    return result


def skill_activation_contents(messages: list[ChatMessage]) -> dict[str, str]:
    return _skill_contexts(messages)


def skill_activation_packages(messages: list[ChatMessage]) -> dict[str, SkillPackageRef | None]:
    """Actual packages of the current epoch's activation carriers, when recorded."""
    result: dict[str, SkillPackageRef | None] = {}
    for message in messages:
        if message.role == "compaction_checkpoint":
            result.clear()
        activation = skill_context_note_payload(message) or skill_tool_activation(message)
        if activation:
            result[activation[0]] = message.skill_package
    return result


def current_skill_activation_contents(messages: list[ChatMessage]) -> dict[str, str]:
    checkpoint = max(
        (
            index
            for index, message in enumerate(messages)
            if message.role == "compaction_checkpoint"
        ),
        default=-1,
    )
    return _skill_contexts(messages[checkpoint + 1 :])


def is_channel_message_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(CHANNEL_MESSAGE_NOTE_PREFIX)
    )


def is_skill_available_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(SKILL_AVAILABLE_NOTE_PREFIX)
    )


def is_tool_change_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(TOOL_CHANGE_NOTE_PREFIX)
    )


def is_prompt_block_change_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(PROMPT_BLOCK_CHANGE_NOTE_PREFIX)
    )


def is_effort_change_note(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(EFFORT_CHANGE_NOTE_PREFIX)
    )
