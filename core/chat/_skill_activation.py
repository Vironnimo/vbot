"""Deterministic Skill triggers and active Session environment grants."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from core.chat._tool_context import _dispatch_allowed_tools
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.commands import CommandDispatcher
from core.sessions import ChatSession
from core.skills.requirements import SkillRequirements, environment_requirement_names
from core.skills.skill_validator import SKILL_SLASH_TRIGGER_PATTERN, triggered_skill_names
from core.tools.skill import load_skill_content
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._run_state import _RunExecutionContext
    from core.skills.skills import SkillRegistry
    from core.tools.tools import ToolRegistry


_LOGGER = get_logger("chat")


def _active_skill_env_keys(
    session: ChatSession,
    skill_registry: SkillRegistry | None,
    allowed_skills: Sequence[str] | None,
) -> tuple[str, ...]:
    """Grant environment keys only for active packages still in this Run's selection."""
    if skill_registry is None:
        return ()
    names: list[str] = []
    for skill_name, package in session.activated_skill_packages().items():
        if not skill_registry.is_allowed(skill_name, allowed_skills):
            continue
        try:
            skill = skill_registry.get(skill_name)
        except KeyError:
            continue
        # Older activations carry only the name. A recorded package never
        # authorizes a same-named replacement in a different Skill scope.
        if package is not None and skill.package_ref != package:
            continue
        names.extend(environment_requirement_names(skill.requirements))
    return tuple(dict.fromkeys(names))


def _without_built_in_command(content: str) -> str:
    """Drop a leading Built-in Command: it takes ``/name`` before a Skill of that name.

    A Run a command starts shows the user's typed command as its message.
    """
    match = SKILL_SLASH_TRIGGER_PATTERN.match(content)
    if match is None or match.group(1).lower() not in CommandDispatcher.BUILT_IN_COMMANDS:
        return content
    return content[match.end() :]


async def activate_input_skills(
    context: _RunExecutionContext, content: str, tools: ToolRegistry
) -> None:
    content = _without_built_in_command(content)
    if not triggered_skill_names(content):
        return
    state = context.request_state
    allowed = _dispatch_allowed_tools(
        context.agent,
        tools,
        context.request.tool_restriction,
        base_allowed_tools=state.allowed_tool_names if state is not None else None,
    )
    denial = context.request.tool_denial_resolver
    shell: Literal["local", "ssh"] | None = None
    if (allowed is None or "bash" in allowed or "*" in allowed) and (
        denial is None or denial("bash") is None
    ):
        shell = "ssh" if context.ssh_directory is not None else "local"
    await _CHAT_TRANSFORM_WORKERS.run(
        _activate_triggered_skills,
        context.agent,
        context.session,
        content,
        context.skill_registry,
        shell,
    )


def _activate_triggered_skills(
    agent: Any,
    session: ChatSession,
    content: str,
    skill_registry: SkillRegistry,
    shell: Literal["local", "ssh"] | None,
) -> None:

    allowed_skills = getattr(agent, "allowed_skills", None)
    if allowed_skills is None:
        allowed_skills = ["*"]
    allowed_by_name = _allowed_loadable_skills(skill_registry, allowed_skills)
    slash_match = SKILL_SLASH_TRIGGER_PATTERN.match(content)
    leading_name = slash_match.group(1) if slash_match else None
    for skill_name in triggered_skill_names(content):
        skill = allowed_by_name.get(skill_name)
        if skill is None:
            if skill_name != leading_name and not _skill_exists(skill_registry, skill_name):
                # `$5` or `$HOME` in ordinary text names no Skill: nothing to tell the Model.
                _LOGGER.debug(
                    "Ignored skill trigger '%s' for agent=%s session=%s: no such skill",
                    skill_name,
                    agent.id,
                    session.id,
                )
                continue
            _LOGGER.warning(
                "Ignored skill trigger '%s' for agent=%s session=%s "
                "because it is not allowed or loadable",
                skill_name,
                agent.id,
                session.id,
            )
            session.add_note(
                f"Skill trigger '{skill_name}' did not match an allowed loadable skill."
            )
            continue
        unavailable_reason = _unavailable_skill_reason(
            skill_registry,
            skill_name,
            allowed_skills,
        )
        if unavailable_reason is not None:
            _LOGGER.warning(
                "Ignored skill trigger '%s' for agent=%s session=%s because it is unavailable: %s",
                skill_name,
                agent.id,
                session.id,
                unavailable_reason,
            )
            session.add_note(
                f"Skill trigger '{skill_name}' matched a skill, but it is unavailable: "
                f"{unavailable_reason}"
            )
            continue
        try:
            data = skill_registry.read(
                skill.name,
                load_skill_content,
                skill.name,
                skill.path,
                resource_directory=getattr(skill, "resource_directory", None),
                shell=shell,
                env_keys=environment_requirement_names(
                    getattr(skill, "requirements", SkillRequirements())
                ),
            )
        except OSError as error:
            _LOGGER.warning(
                "Failed to load triggered skill '%s' for agent=%s session=%s: %s",
                skill_name,
                agent.id,
                session.id,
                error,
            )
            session.add_note(f"Skill trigger '{skill_name}' could not be loaded: {error}")
            continue
        except ValueError as error:
            _LOGGER.warning(
                "Failed to parse triggered skill '%s' for agent=%s session=%s: %s",
                skill_name,
                agent.id,
                session.id,
                error,
            )
            session.add_note(f"Skill trigger '{skill_name}' could not be loaded: {error}")
            continue
        if session.activate_skill_context(skill.name, data, package=skill.package_ref):
            _LOGGER.debug(
                "Activated triggered skill '%s' for agent=%s session=%s",
                skill.name,
                agent.id,
                session.id,
            )


def _skill_exists(skill_registry: SkillRegistry, skill_name: str) -> bool:
    try:
        skill_registry.get(skill_name)
    except KeyError:
        return False
    return True


def _allowed_loadable_skills(
    skill_registry: SkillRegistry,
    allowed_skills: list[str],
) -> dict[str, Any]:
    return {
        skill.name: skill
        for skill in skill_registry.list_all()
        if skill_registry.is_allowed(skill.name, allowed_skills)
    }


def _unavailable_skill_reason(
    skill_registry: SkillRegistry,
    skill_name: str,
    allowed_skills: list[str],
) -> str | None:
    availability = skill_registry.availability_for(skill_name, allowed_skills)
    if availability.state == "available":
        return None
    missing = list(availability.missing)
    return "; ".join(missing) if missing else str(availability.state)
