"""Verify Project catalogs and simulate access before a private Skill merge."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from core.projects import Project, ProjectError
from core.skills.authoring import SkillMergeAccessError
from core.skills.policy import SkillPackageRef, SkillPolicy
from core.skills.skills import SkillRegistry, SkillScan
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.skills.runtime import SkillRuntime


def verify_projects(
    runtime: SkillRuntime, owner: str, name: str, target: str, authority: bool | SshDirectory
) -> dict[str, Project]:
    own = SkillRegistry.load(runtime.agent_skills_dir(owner))
    try:
        if _private_merge_is_project_independent(
            runtime, own, runtime._policy.load(), owner, name, target
        ):
            return {}
    except KeyError:
        return {}
    verified = {}
    for project in runtime._projects.list():
        directory = project.ssh_directory
        if directory is None or (authority is not True and authority != directory):
            continue
        try:
            with ssh_work_scope(directory):
                checked = runtime._projects.refresh_sources(project.project_id)
                runtime.refresh_project_skills(checked)
                verified[project.project_id] = checked
        except (OSError, ValueError, ProjectError) as error:
            raise SkillMergeAccessError([(owner, None, "unknown_project_access")]) from error
    return verified


def check_merge_access(
    runtime: SkillRuntime,
    owner_id: str,
    name: str,
    target: str,
    verified: dict[str, Project] | None,
) -> tuple[str, ...]:
    """Simulate the share change and source removal under the caller's lifecycle guard."""
    scan = SkillScan()
    own = SkillRegistry.load(runtime.agent_skills_dir(owner_id), scan=scan)
    try:
        document = own.get(name).path
        successor = own.get(target).path
    except KeyError:
        # The authoring Tool reports an absent source or invalid target.
        return ()
    policy = runtime._policy.load_for_update()
    owner_shares = dict(policy.shared.get(owner_id, {}))
    receivers = owner_shares.pop(name, frozenset())
    owner_shares[target] = owner_shares.get(target, frozenset()) | receivers
    proposed = replace(
        policy,
        shared={**policy.shared, owner_id: owner_shares},
        # Simulate deletion for name resolution and Skill dependencies.
        disabled_packages=policy.disabled_packages | {SkillPackageRef("agent", name, owner_id)},
    )
    projects: list[Project | None] = [None]
    candidates = runtime._projects.list()
    # Private packages outrank every Project package. If both packages
    # are independently usable by their owner, a remote Project cannot
    # change this replacement's access and it never needs to be contacted.
    private_merge = _private_merge_is_project_independent(
        runtime, own, policy, owner_id, name, target
    )
    local = [project for project in candidates if project.ssh_directory is None]
    projects.extend(runtime._inventory.available_projects(scan, candidates=local))
    if not private_merge:
        for remote in candidates:
            if remote.ssh_directory is not None:
                checked = (verified or {}).get(remote.project_id)
                if checked is None or (
                    remote.ssh_directory != checked.ssh_directory
                    or remote.sources != checked.sources
                ):
                    raise SkillMergeAccessError([(owner_id, None, "unknown_project_access")])
                projects.append(replace(remote, source_snapshot=checked.source_snapshot))
    permitted: set[str] = set()
    blocked: list[tuple[str, str | None, str]] = []
    for agent_id in sorted({owner_id, *receivers}):
        agent = runtime._agents.find(agent_id)
        if agent is None or agent.builtin is not None:
            continue
        exclusions = frozenset(agent.excluded_skills)
        allowed = agent.allowed_skills
        proposed_allowed = None if allowed is None else [*allowed, target]
        for project in projects:
            project_id = project.project_id if project is not None else None
            bundle = (
                runtime._build_project_skill_bundle(
                    project_id, project=project, scan=scan, probe_ssh=False
                )
                if project_id is not None
                else None
            )
            registry = runtime._build_agent_skill_registry(
                project_id,
                agent_id,
                exclusions,
                project=project,
                project_bundle=bundle,
                scan=scan,
                policy=policy,
            )
            if not _can_load_package(registry, name, document, allowed):
                continue
            permitted.add(agent_id)
            after = runtime._build_agent_skill_registry(
                project_id,
                agent_id,
                exclusions - {target},
                project=project,
                project_bundle=bundle,
                scan=scan,
                policy=proposed,
                removed_own_names=frozenset({name}) if agent_id == owner_id else frozenset(),
            )
            if _can_load_package(after, target, successor, proposed_allowed):
                continue
            if SkillPackageRef("agent", target, owner_id) in policy.disabled_packages:
                reason = "disabled"
            elif any(
                skill.name == target and skill.path != successor for skill in after.list_all()
            ):
                reason = "shadowed"
            else:
                reason = "unavailable"
            blocked.append(
                (agent.name or agent_id, project.display_name if project else None, reason)
            )
            # One inaccessible context is enough to refuse this Agent's
            # merge; repeating it adds no recovery information.
            break
    if blocked:
        raise SkillMergeAccessError(blocked)
    return tuple(sorted(permitted))


def _private_merge_is_project_independent(
    runtime: SkillRuntime,
    registry: SkillRegistry,
    policy: SkillPolicy,
    owner_id: str,
    name: str,
    target: str,
) -> bool:
    owner = runtime._agents.find(owner_id)
    return (
        owner is not None
        and name not in owner.excluded_skills
        and not policy.shared.get(owner_id, {}).get(name)
        and registry.get(name).requirements.required is None
        and registry.get(target).requirements.required is None
        and SkillPackageRef("agent", target, owner_id) not in policy.disabled_packages
    )


def _can_load_package(
    registry: SkillRegistry, name: str, path: Path, allowed: list[str] | None
) -> bool:
    try:
        skill = registry.get(name)
    except KeyError:
        return False
    return (
        skill.path == path
        and registry.is_allowed(name, allowed)
        and registry.availability_for(name, allowed).state == "available"
    )
