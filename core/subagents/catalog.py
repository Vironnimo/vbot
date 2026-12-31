"""Prompt-visible catalog of additional Sub-Agent targets."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.agents._types import runtime_delegation_bindings
from core.projects import (
    AgentResolutionError,
    InvalidAgentAddressError,
    ProjectError,
    ProjectNotFoundError,
    ResolutionProjectNotFoundError,
    format_agent_address,
    parse_agent_address,
)
from core.projects.projects import SshProjectAccessError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.agents._types import RuntimeDelegationBinding
    from core.computers.ssh import SshDirectory
    from core.projects.projects import Project
    from core.runtime.interfaces import RuntimeServices

_LOGGER = get_logger("subagents")


@dataclass(frozen=True)
class SubAgentPromptTarget:
    """One additional Agent the caller may select explicitly in a Tool call."""

    agent_id: str
    name: str
    description: str = ""


def build_subagent_prompt_targets(
    runtime: RuntimeServices,
    agent: Any,
    project_id: str | None,
    *,
    ssh_directory: SshDirectory | None = None,
) -> list[SubAgentPromptTarget]:
    """Return the caller's additional targets in deterministic Tool-call form.

    The calling Agent is deliberately absent: self-delegation is implicit whenever
    the ``subagent`` Tool is active and is selected by omitting ``agent_id``. A
    Project Agent sees allowed peers from its own cached Team as bare ids. An
    Identity Agent sees allowed Identity Agents as bare ids and Project Agents as
    qualified ``agent@project`` ids.
    """
    from core.tools.availability import agent_tool_settings

    return subagent_targets(
        runtime,
        agent.id,
        project_id,
        agent_tool_settings(agent.tools),
        delegation_bindings=runtime_delegation_bindings(agent),
        ssh_directory=ssh_directory,
    )


def subagent_targets(
    runtime: RuntimeServices,
    caller_agent_id: str,
    project_id: str | None,
    tool_settings: Any,
    *,
    delegation_bindings: Mapping[str, RuntimeDelegationBinding] | None = None,
    ssh_directory: SshDirectory | None = None,
    check_alias: str | None = None,
) -> list[SubAgentPromptTarget]:
    """Return the additional targets a caller with these Tool settings may select.

    The same catalog the System Prompt block shows, so an error can name the
    exact choices without revealing Agents the caller cannot use. Checking an
    alias requires proof that the name is not an available target.
    """
    from core.tools.availability import subagent_allowed_agents

    allowed = subagent_allowed_agents(tool_settings)
    if project_id is not None:
        try:
            project = runtime.projects.get(project_id)
            if project.ssh_directory == ssh_directory:
                return _project_targets(runtime, caller_agent_id, project, allowed, check_alias)
        except SshProjectAccessError:
            if check_alias is not None:
                raise
        return []
    return _identity_targets(
        runtime, caller_agent_id, allowed, delegation_bindings or {}, ssh_directory, check_alias
    )


def _project_targets(
    runtime: RuntimeServices,
    caller_agent_id: str,
    project: Project,
    allowed: list[str],
    check_alias: str | None,
) -> list[SubAgentPromptTarget]:
    allowed_set = set(allowed)
    wildcard = "*" in allowed_set
    targets: list[SubAgentPromptTarget] = []
    for member in runtime.agent_resolver.team_for_project(project, check_member=check_alias):
        if member.agent_id == caller_agent_id:
            continue
        if not wildcard and member.agent_id not in allowed_set:
            continue
        targets.append(
            SubAgentPromptTarget(
                agent_id=member.agent_id,
                name=member.display_name,
                description=member.description,
            )
        )
    return sorted(targets, key=lambda target: target.agent_id)


def _identity_targets(
    runtime: RuntimeServices,
    caller_agent_id: str,
    allowed: list[str],
    delegation_bindings: Mapping[str, RuntimeDelegationBinding],
    ssh_directory: SshDirectory | None,
    check_alias: str | None,
) -> list[SubAgentPromptTarget]:
    wildcard = "*" in allowed
    listing = runtime.agents.list_with_order()
    roster = listing.agents
    identities = {agent.id: agent for agent in roster}
    targets: dict[str, SubAgentPromptTarget] = {}
    candidates = set(identities) if wildcard else set()
    candidates.update(target for target in allowed if "@" not in target and target != "*")
    candidates.update(runtime.agents.automatic_targets(caller_agent_id, roster))
    for target_id in candidates - {caller_agent_id}:
        identity = identities.get(target_id)
        if identity is None:
            continue
        binding = delegation_bindings.get(target_id)
        listed = target_id in allowed and (
            binding is None or runtime.agents.delegation_target_allowed(target_id, binding)
        )
        if runtime.agents.placement_target_allowed(
            caller_agent_id, target_id, listed=listed, wildcard=wildcard, roster=roster
        ):
            targets[target_id] = SubAgentPromptTarget(
                target_id, identity.name, identity.description
            )

    if check_alias is not None and check_alias not in targets:
        listing.require_complete()

    # Most grants name only identities. Read a Project's Team once, and only
    # if the wildcard or an explicit qualified address needs that Project.
    selected: dict[str, set[str]] = {}
    if wildcard:
        try:
            projects = runtime.projects.list(allow_partial=True)
        except (OSError, ProjectError) as error:
            _LOGGER.warning("Project catalog unavailable for Sub-Agent targets: %s", error)
            projects = []
        project_ids = [
            project.project_id for project in projects if project.ssh_directory == ssh_directory
        ]
    else:
        for configured_target in allowed:
            try:
                target_id, project_id = parse_agent_address(configured_target)
            except InvalidAgentAddressError:
                _LOGGER.warning(
                    "Skipping invalid configured Sub-Agent target %r", configured_target
                )
                continue
            if project_id is not None:
                selected.setdefault(project_id, set()).add(target_id)
        project_ids = list(selected)

    for project_id in project_ids:
        try:
            project = runtime.projects.get(project_id)
            if project.ssh_directory != ssh_directory:
                continue
            team = runtime.agent_resolver.team_for_project(project)
        except ProjectNotFoundError, ResolutionProjectNotFoundError, SshProjectAccessError:
            continue
        except (AgentResolutionError, OSError, ValueError) as error:
            _LOGGER.warning(
                "Skipping unavailable Project %r in Sub-Agent prompt catalog: %s",
                project_id,
                error,
            )
            continue
        for member in team:
            if wildcard and member.unavailable_reason:
                continue
            if not wildcard and member.agent_id not in selected[project_id]:
                continue
            qualified_id = format_agent_address(member.agent_id, project_id)
            targets[qualified_id] = SubAgentPromptTarget(
                qualified_id, member.display_name, member.description
            )
    return [targets[target_id] for target_id in sorted(targets)]


__all__ = ["SubAgentPromptTarget", "build_subagent_prompt_targets", "subagent_targets"]
