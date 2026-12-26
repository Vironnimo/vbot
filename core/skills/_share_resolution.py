"""Resolve shared private Skill packages for activation, authoring and read guards."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from core.skills._global_scanning import _package_exclusions
from core.skills.authoring import SkillAuthoringService
from core.skills.policy import SkillPolicy
from core.skills.skills import (
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_BUNDLED,
    SKILL_ORIGIN_GLOBAL,
    SKILL_ORIGIN_PROJECT_PREFIX,
    SkillMetadata,
    SkillRegistry,
    SkillScan,
)
from core.utils.log_conditions import LoggedConditions

if TYPE_CHECKING:
    from core.skills.runtime import SkillRuntime


class SharedPackages:
    def __init__(self, runtime: SkillRuntime) -> None:
        self._runtime = runtime
        # Every receiver's registry build meets the same stale policy entries:
        # warn once per entry until it is resolved, not once per build.
        self._stale_shared = LoggedConditions()

    def receives(self, receiver_agent_id: str) -> bool:
        """Whether any other Identity Agent has shared Skills to this receiver.

        Part of the ``skills_for`` scoping decision: an agent with no private home
        and no Project must still get a scoped registry when others share to it.
        """
        shared = self._runtime._policy.load().shared
        for owner_id, skills in shared.items():
            if owner_id == receiver_agent_id:
                continue
            for receivers in skills.values():
                if receiver_agent_id in receivers:
                    return True
        return False

    def resolve(self, receiver_agent_id: str, names: Iterable[str]) -> dict[str, Path]:
        """Resolve named shared packages with at most one scan of each owner.

        This lookup is local to one operation, so authoring and explicit refreshes
        keep their existing freshness and cache-invalidation boundaries.
        """
        unresolved = set(names)
        if not unresolved:
            return {}
        policy = self._runtime._policy.load()
        shared = policy.shared
        if not shared:
            return {}
        disabled = _package_exclusions([], self._runtime.agent_skills_dir, policy.disabled_packages)
        environment = self._runtime._skill_environment(self._runtime._storage.load_environment())
        packages: dict[str, Path] = {}
        for owner_id, skills in sorted(shared.items()):
            if owner_id == receiver_agent_id:
                continue
            candidates = [
                name
                for name in sorted(unresolved)
                if receiver_agent_id in skills.get(name, frozenset())
            ]
            if not candidates or not self._runtime._agents.exists(owner_id):
                continue
            owner_root = self._runtime.agent_skills_dir(owner_id)
            registry = SkillRegistry.load(
                owner_root,
                environment=environment,
                excluded_packages=disabled,
            )
            for name in candidates:
                try:
                    skill = registry.get(name)
                except KeyError:
                    continue
                # The document path has already followed links. Keep the
                # original entry so authoring checks it in the winning home.
                assert skill.package_ref is not None
                packages[name] = owner_root / skill.package_ref.name
                unresolved.remove(name)
            if not unresolved:
                break
        return packages

    def directories(
        self,
        receiver_agent_id: str,
        *,
        scan: SkillScan,
        policy: SkillPolicy,
    ) -> list[Path]:
        """Resolve every owner's shared private Skill packages for one receiver.

        Deterministic order — sorted by owner id, then skill name — so first-found
        collision handling matches activation exactly. Only existing Identity
        Agents contribute; stale entries (an unknown owner id or a vanished package
        directory) are ignored at load with a warning, once per entry until it
        resolves, and stay in the policy file for the human manager to clean up.
        Only skills whose receiver list
        includes this receiver are inserted.
        """
        shared = policy.shared
        if not shared and not policy.unconfirmed:
            return []
        environment = self._runtime._skill_environment(self._runtime._storage.load_environment())
        directories: list[Path] = []
        for owner_id in sorted(shared.keys() | policy.unconfirmed.keys()):
            skills = shared.get(owner_id, {})
            if owner_id == receiver_agent_id:
                # The owner keeps its own copy via its private-home layer.
                continue
            if not self._runtime._agents.exists(owner_id):
                if (
                    self._stale_shared.started(("owner", owner_id))
                    and self._runtime._logger is not None
                ):
                    self._runtime._logger.warning(
                        "Ignored shared skills of an unknown agent (owner=%s)", owner_id
                    )
                continue
            self._stale_shared.ended(("owner", owner_id))
            owner_root = self._runtime.agent_skills_dir(owner_id)
            owner_registry: SkillRegistry | None = None
            for name, receivers in sorted(skills.items()):
                if receiver_agent_id not in receivers:
                    continue
                if owner_registry is None:
                    owner_registry = SkillRegistry.load(
                        owner_root, environment=environment, scan=scan
                    )
                entry = ("skill", owner_id, name)
                try:
                    skill = owner_registry.get(name)
                except KeyError:
                    if self._stale_shared.started(entry) and self._runtime._logger is not None:
                        self._runtime._logger.warning(
                            "Ignored shared skill without a private package (owner=%s skill=%s)",
                            owner_id,
                            name,
                        )
                    continue
                self._stale_shared.ended(entry)
                assert skill.package_ref is not None
                directories.append(owner_root / skill.package_ref.name)
        return directories

    def guard_reads(self, registry: SkillRegistry, agent_id: str, policy: SkillPolicy) -> None:
        for grant in policy.bindings:
            if grant.receiver != agent_id:
                continue
            try:
                package = registry.get(grant.name).package_ref
            except KeyError:
                continue
            if package and package.source == "agent" and package.location == grant.owner:
                registry.guard_package_reads(
                    grant.name, partial(self._runtime._policy.shared_read_guard, grant)
                )

    def background_protection(
        self, authoring: SkillAuthoringService, agent_id: str, names: tuple[str, ...]
    ) -> dict[str, str]:
        """Resolve private names before shares and check each owning home once."""
        environment = self._runtime._skill_environment(self._runtime._storage.load_environment())
        homes: dict[Path, dict[str, str]] = {}
        protection: dict[str, str] = {}
        own_root = self._runtime.agent_skills_dir(agent_id)
        own_packages = {
            skill.name: skill.path.parent
            for skill in SkillRegistry.load(
                own_root,
                environment=environment,
                excluded_packages=self._runtime._disabled_packages([]),
            ).list_all()
        }
        shared_packages = self.resolve(agent_id, set(names).difference(own_packages))
        for name in names:
            home = own_root
            package = own_packages.get(name)
            if package is None:
                package = shared_packages.get(name)
                if package is None:
                    continue
                home = package.parent
            if home not in homes:
                homes[home] = dict(authoring.background_protection(home))
            reason = homes[home].get(package.name)
            if reason is not None:
                protection[name] = reason
        return protection

    def scope(self, skill: SkillMetadata, agent_id: str) -> str | None:
        """Classify a winning package by its actual writable home for Skill authoring."""
        origin = skill.origin
        if origin == SKILL_ORIGIN_AGENT:
            return (
                "own"
                if skill.package_ref is not None and skill.package_ref.location == agent_id
                else "shared"
            )
        if origin == SKILL_ORIGIN_BUNDLED:
            return "bundled"
        if origin == SKILL_ORIGIN_GLOBAL:
            home = self._runtime.global_skills_dir.resolve()
            return "global" if skill.path.parent.parent == home else "external"
        if origin is not None and origin.startswith(SKILL_ORIGIN_PROJECT_PREFIX):
            return "project"
        return None
