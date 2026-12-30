"""Skill scope resolution, inventory, sharing, and registry caches."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Any

from core.agents import AgentStore, app_chat_profile
from core.extensions import ExtensionRegistry
from core.projects import (
    Project,
    ProjectNotFoundError,
    ProjectStore,
    effective_project_allowed_skills,
)
from core.projects._ssh_repository import require_source_access, ssh_source_resolution
from core.skills._global_scanning import (
    _AGENTS_DIRNAME,
    _SKILLS_DIRNAME,
    PreparedGlobalSkills,
    _global_roots,
    _GlobalRoot,
    _origin_layers,
    _package_exclusions,
    bundled_skill_path,
    load_global_skill_registry,
)
from core.skills._inventory import SkillInventory
from core.skills._merge_access import check_merge_access, verify_projects
from core.skills._share_resolution import SharedPackages
from core.skills._shares import ShareBinding
from core.skills._ssh_requirements import UNCHECKED, SshRequirements, probe_requirements
from core.skills.authoring import (
    ArchivedSkill,
    SkillAuthoringService,
    SkillWriter,
    SkillWriteResult,
)
from core.skills.policy import SkillPackageRef, SkillPolicy, SkillPolicyService
from core.skills.skills import (
    MAILBOX_SKILL,
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_BUNDLED,
    SkillMetadata,
    SkillRegistry,
    SkillScan,
    _same_packages,
    load_project_skill_registry,
    project_skill_origin,
)
from core.storage import StorageManager
from core.utils.ssh_authority import ssh_work_authority

_SSH_REQUIREMENTS_RETRY_SECONDS = 15.0


def _project_skill_roots(project: Project) -> tuple[list[Path], list[frozenset[str]]]:
    """Bind the Project's stable Source selectors to this scan's ordered roots."""
    sources = project.skill_sources
    disabled: dict[str, set[str]] = {}
    for source, directory in project.disabled_skill_packages:
        disabled.setdefault(source, set()).add(directory)
    return [root for _, root in sources], [
        frozenset(disabled.get(source, ())) for source, _ in sources
    ]


def _excluded_project_names(project: Project, roots: list[Path]) -> frozenset[tuple[Path, str]]:
    """Apply Project Skill Selection across all of its Sources."""
    return frozenset((root, name) for root in roots for name in project.skills_project_disabled)


@dataclass(frozen=True)
class _ProjectSkillBundle:
    registry: SkillRegistry
    # Project pool winners before the separate name-wide Project Skill Selection.
    own_skills: tuple[SkillMetadata, ...]
    # The Project record the bundle was built from, Sources included.
    project: Project
    ssh_requirements: SshRequirements = UNCHECKED
    retry_ssh_after: float | None = None

    @property
    def names(self) -> frozenset[str]:
        return frozenset(skill.name for skill in self.own_skills)

    def matches_configuration(self, project: Project) -> bool:
        """Whether the current record still resolves the same Skill roots and grants.

        Discovery can persist new Sources outside the RPC invalidation path.
        Timestamps are not inputs, including defaults on older hand-written records.
        """
        return (
            self.project.cwd == project.cwd
            and self.project.ssh_directory == project.ssh_directory
            and (
                project.ssh_directory is None
                or self.project.source_snapshot == project.cached_repository_root
            )
            and self.project.display_name == project.display_name
            and self.project.sources == project.sources
            and self.project.skills_project_disabled == project.skills_project_disabled
            and self.project.disabled_skill_packages == project.disabled_skill_packages
        )

    def same_as(self, other: _ProjectSkillBundle) -> bool:
        """Whether ``other`` leaves this bundle and its dependent registries current."""
        return (
            self.project == other.project
            and _same_packages(self.own_skills, other.own_skills)
            and self.retry_ssh_after == other.retry_ssh_after
            and self.registry.same_catalog(other.registry)
        )


@dataclass(frozen=True)
class _AgentSkillBundle:
    registry: SkillRegistry
    grants: frozenset[ShareBinding]


class SkillRuntime:
    """Own the effective Skill layer and every scoped registry cache."""

    def __init__(
        self,
        *,
        registry: SkillRegistry,
        policy: SkillPolicyService,
        storage: StorageManager,
        agents: AgentStore,
        projects: Callable[[], ProjectStore],
        extensions: ExtensionRegistry | None,
        resources_path: Path,
        logger: Any,
        reload_skills: Callable[[], None],
        authoring: SkillAuthoringService | None = None,
        docs_path: Path | None = None,
        mailbox_access: Callable[[str], bool] | None = None,
    ) -> None:
        self._skills = registry
        self._docs_path = docs_path
        # Answers provenance, pins and archives of the writable homes; without it
        # the inventory carries no records and no archive.
        self._authoring = authoring
        self._policy = policy
        self._storage = storage
        self._agents = agents
        self._get_projects = projects
        self._extensions = extensions
        self._resources_path = resources_path
        self._logger = logger
        self._reload = reload_skills
        self._mailbox_access = mailbox_access
        self._shared = SharedPackages(self)
        self._project_skills: dict[str, _ProjectSkillBundle] = {}
        self._agent_skills: dict[tuple[str | None, str], _AgentSkillBundle] = {}
        # Scans run in workers as well as on the Event Loop. Hold this lock only
        # around cache metadata; mutations must never wait for filesystem scans.
        self._cache_lock = threading.RLock()
        self._cache_generation = 0
        self._changed_callbacks: list[Callable[[], None]] = []
        self._inventory = SkillInventory(self)

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to Skill package changes made outside the operator surface.

        Operator mutations publish their own invalidation; this channel reports
        changes an Agent makes through its Skill authoring Tool. Returns an
        unsubscribe function.
        """
        with self._cache_lock:
            self._changed_callbacks.append(callback)

        def unsubscribe() -> None:
            with self._cache_lock:
                if callback in self._changed_callbacks:
                    self._changed_callbacks.remove(callback)

        return unsubscribe

    def notify_changed(self) -> None:
        """Tell subscribers that a Skill package was created, changed, or removed."""
        with self._cache_lock:
            callbacks = tuple(self._changed_callbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception as error:
                if self._logger is not None:
                    self._logger.error(
                        "Skill change callback failed: %s",
                        error,
                        exc_info=(type(error), error, error.__traceback__),
                    )

    @property
    def registry(self) -> SkillRegistry:
        return self._skills

    @property
    def _projects(self) -> ProjectStore:
        return self._get_projects()

    def rebind(
        self,
        *,
        registry: SkillRegistry,
        extensions: ExtensionRegistry | None,
        logger: Any,
    ) -> None:
        self._skills = registry
        self._extensions = extensions
        self._logger = logger

    @property
    def docs_path(self) -> Path | None:
        """The documentation generation installed with the current global scan."""
        return self._docs_path

    def replace_registry(self, prepared: PreparedGlobalSkills) -> None:
        with self._cache_lock:
            self._skills = prepared.registry
            self._docs_path = prepared.docs_path
            self.invalidate_project_skills()

    def reload_environment(self, fallback_environment: dict[str, str]) -> None:
        """Refresh requirements in every cached scope, including held Run references."""
        environment = self._skill_environment(fallback_environment)
        with self._cache_lock:
            self._cache_generation += 1
            self._skills.reload_environment(environment)
            for bundle in self._project_skills.values():
                bundle.registry.reload_environment(environment)
            for entry in self._agent_skills.values():
                entry.registry.reload_environment(environment)

    def load_global_registry(self) -> PreparedGlobalSkills:
        return load_global_skill_registry(
            storage=self._storage,
            resources_path=self._resources_path,
            settings=self._storage.load_settings(),
            fallback_environment=self._storage.load_environment(),
            extensions=self._extensions,
            disabled_packages=self._policy.load().disabled_packages,
            logger=self._logger,
        )

    def _disabled_packages(self, global_roots: list[_GlobalRoot]) -> frozenset[tuple[Path, str]]:
        """The (Skill home, name) pairs of every package the Skill Policy turns off."""
        return _package_exclusions(
            global_roots, self.agent_skills_dir, self._policy.load().disabled_packages
        )

    def _skill_environment(self, fallback_environment: dict[str, str]) -> dict[str, str]:
        environment = dict(fallback_environment)
        environment.update(os.environ)
        return environment

    def _global_roots(self, settings: dict[str, object]) -> list[_GlobalRoot]:
        return _global_roots(
            self._storage,
            self._resources_path,
            settings,
            self._extensions,
            self._logger,
            self._docs_path,
        )

    def agent_skills_dir(self, agent_id: str) -> Path:
        """Return an agent's private skill home (``<data_dir>/agents/<id>/skills``)."""
        return self._storage.data_dir / _AGENTS_DIRNAME / agent_id / _SKILLS_DIRNAME

    def agent_owns_private_skill(self, agent_id: str, name: str) -> bool:
        """Whether an Identity Agent owns an individual private package of that name."""
        environment = self._skill_environment(self._storage.load_environment())
        return name in self._shared.owned(agent_id, environment)

    @property
    def global_skills_dir(self) -> Path:
        """Return the user-curated global skills directory (``<data_dir>/skills``)."""
        return self._storage.data_dir / _SKILLS_DIRNAME

    def archived_skill(self, agent_id: str | None, name: str) -> ArchivedSkill | None:
        """Return the archived Skill *name* of the homes a Run sees, own home first.

        ``agent_id`` names an Identity Agent's own home; the global home is always
        searched.
        """
        if self._authoring is None:
            return None
        homes = [self.global_skills_dir]
        if agent_id is not None:
            homes.insert(0, self.agent_skills_dir(agent_id))
        for home in homes:
            archived = self._authoring.archived_skill(home, name)
            if archived is not None:
                return archived
        return None

    def shared_skill_receivers(self, owner_id: str) -> dict[str, frozenset[str]]:
        """Map each Skill of ``owner_id``'s private home that it shares to its receiver Agents.

        Skills shared with nobody but the owner are absent. Librarian aging counts
        the receivers' use of a shared Skill as use of the owner's Skill.
        """
        shared = self._policy.load().shared.get(owner_id, {})
        return {
            name: frozenset(receivers - {owner_id})
            for name, receivers in shared.items()
            if receivers - {owner_id}
        }

    @contextmanager
    def merge_guard(self) -> Iterator[None]:
        """Keep selection, source deletion and access updates on the same Agents.

        Lock order is Agent lifecycle, Project configuration, Skill authoring,
        then policy. Each store still writes independently. Automation
        references follow after this section.
        """
        if self._authoring is None:
            raise RuntimeError("Skill authoring is not configured")
        with (
            self._agents.lifecycle_guard(),
            self._projects.configuration_guard(),
            self._authoring.exclusive(),
            self._policy.exclusive(),
        ):
            yield

    def verify_merge_projects(self, owner: str, name: str, target: str) -> dict[str, Project]:
        """Verify relevant authorized SSH catalogs before taking mutation locks."""
        authority = ssh_work_authority()
        if authority is False:
            return {}
        return verify_projects(self, owner, name, target, authority)

    def prepare_skill_merge(
        self, owner_id: str, name: str, target: str, *, verified: dict[str, Project] | None = None
    ) -> tuple[str, ...]:
        """Refuse lost access before a merge, otherwise snapshot its actual users.

        Build the same registries as activation with the proposed share/selection
        changes, without persisting them. Every registered Project Context is a
        scope an Identity Agent can load; only contexts that can currently load
        this exact source package require access to its exact successor.
        """
        with self._agents.lifecycle_guard():
            return check_merge_access(self, owner_id, name, target, verified)

    def preserve_merged_skill_access(self, agent_id: str, target: str) -> None:
        """Keep a prior grant after the Skill's share moved to its successor."""
        with self._agents.lifecycle_guard():
            agent = self._agents.get(agent_id)
            changes: dict[str, Any] = {}
            allowed = agent.allowed_skills
            if allowed is not None and "*" not in allowed and target not in allowed:
                changes["allowed_skills"] = [*allowed, target]
            if target in agent.excluded_skills:
                changes["excluded_skills"] = [
                    name for name in agent.excluded_skills if name != target
                ]
            if changes:
                self._agents.update(agent_id, **changes)
                self.invalidate_agent_skills(agent_id)

    def background_protection(self, agent_id: str, names: Iterable[str]) -> dict[str, str]:
        """Return why a background Run of *agent_id* cannot change each named Skill.

        Names are Skills the Agent sees as its own: its private Skills and those
        other Agents share with it. The reason is ``pinned`` or ``unknown`` for
        the package that owns the name (see
        ``SkillAuthoringService.background_protection``). Names a background Run
        can change are absent.
        """
        if self._authoring is None:
            return {}
        names = tuple(names)
        if not names:
            return {}
        return self._shared.background_protection(self._authoring, agent_id, names)

    @ssh_source_resolution()
    def skills_for(
        self, project_id: str | None, identity_agent_id: str | None = None
    ) -> SkillRegistry:
        """Return the skill registry a run should use, scoped to project and agent.

        ``project_id is None`` starts with the global registry. A set ``project_id`` returns
        the project's merged registry — the project's own skill directory (its
        declared source format's location) first,
        then the bundled pool. When ``identity_agent_id`` names an **identity** agent,
        its private home is layered on top when present (agent > project > global >
        bundled). The agent's own Skills and the effective Skill set of a selected
        Project are always allowed in that scoped registry: Project Context therefore
        grants what the Project uses without mutating the Agent's configured personal
        allowlist. An Identity Agent's ``excluded_skills`` are removed from what its
        ``allowed_skills`` grants and from its own Skills in that scoped registry,
        never from the Project grant; an Agent with exclusions always gets a scoped
        registry.
        This is the single seam every run-time skill consumer (prompt
        assembly, triggers, the ``skill`` tool, autocomplete) resolves through, so
        scoping lives in exactly one place.

        **Contract:** ``identity_agent_id`` carries the run's agent id only when the
        run executes as an identity agent (a run whose Session works in a Project
        passes that Project as ``project_id``). A config-agent run passes ``None``: config
        agents own no private home, and agent ids are project-local, so a team slug
        that merely collides with an identity agent's id must never pull that
        identity agent's private skills into the project run (the project skill
        whitelist is a trust boundary; private skills bypass it as always-allowed).
        The identity-store existence check below is defense in depth against a stray
        ``agents/<id>/skills`` directory that belongs to no stored agent.
        """
        # An inventory or explicit Project Context read can discover and persist
        # Sources without the Project RPC. Validate that layer before reusing an
        # Agent registry which embeds its packages and grants.
        agent = self._agents.find(identity_agent_id) if identity_agent_id is not None else None
        profile = app_chat_profile(agent)
        if profile is not None:
            return self._agent_skill_registry(None, profile.agent_id, frozenset(), profile.skills)
        project_bundle = self._project_skill_bundle(project_id) if project_id is not None else None
        if agent is not None:
            exclusions = frozenset(agent.excluded_skills)
            if (
                project_id is not None
                or exclusions
                or self.agent_skills_dir(agent.id).is_dir()
                or self._shared.receives(agent.id)
            ):
                return self._agent_skill_registry(project_id, agent.id, exclusions)
        if project_bundle is None:
            return self._scope_mailbox_skill(self._skills, agent.id if agent is not None else None)
        return project_bundle.registry

    def _scope_mailbox_skill(
        self, registry: SkillRegistry, agent_id: str | None = None
    ) -> SkillRegistry:
        mailbox_access = self._mailbox_access
        if agent_id is None or mailbox_access is None:
            return registry.hide_package(MAILBOX_SKILL)
        # Runs hold their registry across multiple Tool calls. Read the Channel
        # owner's published snapshot when the package is requested, not at scan time.
        return registry.hide_package(MAILBOX_SKILL, when=lambda: not mailbox_access(agent_id))

    def refresh_skills_for(
        self, project_id: str | None, identity_agent_id: str | None = None
    ) -> SkillRegistry:
        """Rescan every Skill source, then resolve one fresh scoped registry.

        Compaction uses this as an explicit prompt-refresh boundary. The global reload
        also invalidates Project- and Agent-scoped caches, so the returned registry
        reflects bundled, global, extension, Project, and private Skill changes from
        one coherent scan generation.
        """
        self._reload()
        return self.skills_for(project_id, identity_agent_id)

    def project_own_skills(self, project_id: str) -> list[SkillMetadata]:
        """Scan the Project's enabled packages for Statistics, without personal grants."""
        project = self._projects.refresh_sources(project_id)
        environment = self._skill_environment(self._storage.load_environment())
        roots, disabled = _project_skill_roots(project)
        registry = load_project_skill_registry(
            roots, [], environment, disabled_directories=disabled
        )
        if project.ssh_directory is not None:
            registry.bind_ssh_resources(project.repository_root(), project.ssh_directory)
        return registry.list_all()

    @ssh_source_resolution()
    def project_context_skills(
        self,
        project_id: str,
        identity_agent_id: str | None = None,
        allowed_skills: Sequence[str] | None = None,
        skill_ceiling: frozenset[str] | None = None,
    ) -> list[SkillMetadata]:
        """Return the complete effective Skill set carried by Project Context.

        Project-owned Skills are active by default except explicit Project
        disables. This is the same Project policy used for Project Agents and
        the temporary Project grant applied to Identity Runs.
        """
        self._projects.refresh_sources(project_id)
        bundle = self._project_skill_bundle(project_id)
        allowed_names = set(effective_project_allowed_skills(bundle.project, bundle.names))
        if identity_agent_id is None:
            candidates = bundle.registry.list_all()
        else:
            registry = self.skills_for(project_id, identity_agent_id)
            if skill_ceiling is not None:
                registry = registry.restricted_to(skill_ceiling)
            candidates = registry.filter_allowed(
                list(allowed_skills) if allowed_skills is not None else ["*"]
            )
        return [skill for skill in candidates if skill.name in allowed_names]

    def inspect_skill(
        self, entry_id: str, *, expected_incarnation: str | None = None
    ) -> dict[str, Any]:
        """Read exactly one currently inventoried package without activating it."""
        return self._inventory.inspect_skill(entry_id, expected_incarnation=expected_incarnation)

    def set_package_disabled(
        self, entry_id: str, *, disabled: bool, expected_incarnation: str | None = None
    ) -> dict[str, Any]:
        """Turn the inventoried package ``entry_id`` off, or on again.

        Only that package changes: a same-named package of another source stays
        as it is, and one that this package hid from the same pool loads again.
        A Project's own Skill is turned off in its Project
        (``disabled_skill_packages``); every other package in the Skill Policy.
        Returns ``name``, ``disabled`` and the ``project_id`` of a Project Skill
        (``None`` otherwise). The caller reloads the global registry for a policy
        change. Raises ``ValueError`` for an unknown or unloadable package, and
        ``SkillPolicyError`` or ``ProjectError`` when the change cannot be saved.
        """
        return self._inventory.set_package_disabled(
            entry_id, disabled=disabled, expected_incarnation=expected_incarnation
        )

    def skill_inventory(self) -> dict[str, Any]:
        """One pass over every Skill source for the human manager (no exclusions).

        Unlike ``skills_for`` this never applies the policy disable switch, so a
        disabled Skill stays visible and manageable here. Every scanned package
        is listed per source — a same-name Skill in two sources appears once per
        origin — annotated with its origin, owner (private homes only), Project
        (Project Skill directories only), share and disable state, availability,
        and warnings. Availability evaluates each package's own requirements
        against one merged dependency registry, even when another package with the
        same name takes precedence there. Stale policy entries (an unknown owner or
        a vanished package) are reported for cleanup, not silently dropped.

        ``agents`` projects each Identity Agent's effective Skill access (roster
        order) and ``projects`` each Project's Skill pool (by display name). Their
        ``package_id`` names the inventory entry of the package that wins there.

        A package in a writable home (``editable_scope`` set) carries its history
        record: ``created_by`` (``human``, ``agent``, ``reflection`` or
        ``librarian``), ``created_at``, ``changed_at``, ``changed_by`` and
        ``pinned``. ``archived`` lists every writable home's archived packages.
        """
        return self._inventory.skill_inventory()

    def project_skill_pool(self, project_id: str) -> list[SkillMetadata]:
        """Return the Project's own scanned Skills, sorted by name.

        Project Skills are active unless listed in ``skills_project_disabled``.
        Packages switched off in the manager are absent.
        """
        return list(self._project_skill_bundle(project_id).own_skills)

    def project_skill_names(self, project_id: str | None) -> frozenset[str]:
        """Return the names of a project's own scanned skills (empty for identity).

        The resolver uses this to compute a Project Agent's active skills
        ``project skills − skills_project_disabled``. Cached with the project's
        merged registry so it does not re-scan the repo every resolve.
        """
        if project_id is None:
            return frozenset()
        return self._project_skill_bundle(project_id).names

    def invalidate_project_skills(self, project_id: str | None = None) -> None:
        """Drop the cached project skills for one project, or for all when ``None``.

        Agent-aware registries embed the project layer, so this also drops the
        cached agent registries for that project (or all of them when ``None``) to
        keep them coherent with the project pool.
        """
        with self._cache_lock:
            self._cache_generation += 1
            if project_id is None:
                self._project_skills.clear()
                self._agent_skills.clear()
                return
            self._project_skills.pop(project_id, None)
            self._drop_agent_skills(lambda key: key[0] == project_id)

    def refresh_project_skills(self, project: Project) -> None:
        """Rescan one Project's Skills; keep its caches when the rescan changes nothing.

        ``project`` is the freshly read record with current Sources. A rescan equal
        to the cached one (same record, Skill names and catalog) keeps that bundle
        and the Agent registries embedding it, so repeated opens neither rebuild
        them nor discard scoped scans running meanwhile. Otherwise the rescan
        replaces the bundle and those Agent registries rebuild, as after
        :meth:`invalidate_project_skills`.
        """
        project_id = project.project_id
        with self._cache_lock:
            generation = self._cache_generation
            cached = self._project_skills.get(project_id)
        fresh = self._build_project_skill_bundle(project_id, project=project)
        with self._cache_lock:
            if generation != self._cache_generation:
                # Caches were invalidated during the rescan, which may predate that.
                self.invalidate_project_skills(project_id)
            elif cached is None or not cached.same_as(fresh):
                self._cache_generation += 1
                self._project_skills[project_id] = fresh
                self._drop_agent_skills(lambda key: key[0] == project_id)

    def invalidate_agent_skills(self, agent_id: str | None = None) -> None:
        """Drop a Skill owner's and its receivers' caches, or all when ``None``.

        Private-home writes also change the shared layer of every receiver. Keep
        that dependency here so Tool and Accessor writers only identify the owner,
        including when creating or deleting a package named by an existing share.
        All Project contexts of each affected Identity Agent must rebuild.
        """
        with self._cache_lock:
            self._cache_generation += 1
            if agent_id is None:
                self._agent_skills.clear()
                return
            # The owner may already be archived. Inspect the grants that built
            # each registry, not the grants that still resolve after the move.
            self._drop_agent_skills(
                lambda key: (
                    key[1] == agent_id
                    or any(grant.owner == agent_id for grant in self._agent_skills[key].grants)
                )
            )

    def _drop_agent_skills(self, predicate: Callable[[tuple[str | None, str]], bool]) -> None:
        for key in [key for key in self._agent_skills if predicate(key)]:
            del self._agent_skills[key]

    def _agent_skill_registry(
        self,
        project_id: str | None,
        agent_id: str,
        exclusions: frozenset[str],
        bundled_skills: tuple[str, ...] | None = None,
    ) -> SkillRegistry:
        # A cached registry is reused only while it carries the Agent's current
        # ``excluded_skills``: an Agent update (or a hand edit of agent.json) that
        # changes them replaces the entry without any explicit invalidation.
        key = (project_id, agent_id)
        ceiling = frozenset(bundled_skills) if bundled_skills is not None else None

        def matching_cached() -> SkillRegistry | None:
            cached = self._agent_skills.get(key)
            if (
                cached is not None
                and cached.grants == grants
                and cached.registry.allowlist_exclusions == exclusions
                and cached.registry.selection_ceiling == ceiling
            ):
                if project_id is not None:
                    # Another lookup can replace both cache layers after this
                    # caller checked the Project but before it requests the Agent layer.
                    require_source_access(self._project_skills[project_id].project.ssh_directory)
                return cached.registry
            return None

        while True:
            with self._cache_lock:
                generation = self._cache_generation
            policy = self._policy.load()
            grants = frozenset(grant for grant in policy.bindings if grant.receiver == agent_id)
            with self._cache_lock:
                if generation != self._cache_generation:
                    continue
                if (cached := matching_cached()) is not None:
                    return cached
            registry = (
                self._build_bundled_profile_registry(bundled_skills)
                if bundled_skills is not None
                else self._build_agent_skill_registry(
                    project_id, agent_id, exclusions, policy=policy
                )
            )
            if project_id is not None:
                # A Source refresh may have changed the record during this scan
                # without going through a caller that invalidates our caches.
                self._project_skill_bundle(project_id)
            with self._cache_lock:
                if generation == self._cache_generation:
                    if (current := matching_cached()) is not None:
                        return current
                    self._agent_skills[key] = _AgentSkillBundle(registry, grants)
                    return registry

    def _build_bundled_profile_registry(self, names: tuple[str, ...]) -> SkillRegistry:
        """App profiles select exact bundled packages, independent of ordinary name precedence."""
        disabled = self._policy.load().disabled_packages
        bundled = self._resources_path / _SKILLS_DIRNAME
        packages = [
            bundled_skill_path(bundled, name, self._docs_path)
            for name in names
            if SkillPackageRef("bundled", name) not in disabled
        ]
        if not packages:
            return SkillRegistry({}).restricted_to(names)
        return (
            SkillRegistry.load(
                packages[0],
                extra_dirs=packages[1:],
                environment=self._skill_environment(self._storage.load_environment()),
                origins=[SKILL_ORIGIN_BUNDLED] * len(packages),
                package_sources=[("bundled", None)] * len(packages),
            )
            .restricted_to(names)
            .hide_package(MAILBOX_SKILL)
        )

    def _build_agent_skill_registry(
        self,
        project_id: str | None,
        agent_id: str,
        exclusions: frozenset[str] = frozenset(),
        *,
        project: Project | None = None,
        project_bundle: _ProjectSkillBundle | None = None,
        scan: SkillScan | None = None,
        policy: SkillPolicy | None = None,
        removed_own_names: frozenset[str] = frozenset(),
    ) -> SkillRegistry:
        scan = scan or SkillScan()
        policy = policy or self._policy.load()
        settings = self._storage.load_settings()
        environment = self._skill_environment(self._storage.load_environment())
        agent_root = self.agent_skills_dir(agent_id)
        global_roots = self._global_roots(settings)
        scan_roots = [root.root for root in global_roots]
        roots: list[Path] = [agent_root]
        origins: list[str | None] = [SKILL_ORIGIN_AGENT]
        package_sources: list[tuple[str, str | None]] = [("agent", agent_id)]
        project_allowed_names: set[str] = set()
        disabled_directories: list[frozenset[str]] = []
        if project_id is not None:
            project = project or self._projects.refresh_sources(project_id, skill_scan=scan)
            if project.ssh_directory is not None:
                project = replace(project, source_snapshot=project.repository_root())
            project_roots, disabled = _project_skill_roots(project)
            roots.extend(project_roots)
            # The first scan root is the Agent's private home.
            disabled_directories = [frozenset(), *disabled]
            package_sources.extend([("folder", None)] * len(project_roots))
            origins.extend([project_skill_origin(project.display_name)] * len(project_roots))
            project_bundle = project_bundle or self._project_skill_bundle(project_id)
            project_allowed_names.update(
                effective_project_allowed_skills(
                    project,
                    project_bundle.names,
                )
            )
        # Shared layer (own > project > shared > global > bundled): every other
        # owner's individually resolved shared package directories — never an
        # owner's whole skills home, so unshared neighbours cannot leak. They are
        # tagged with the receiver-facing Agent origin, so catalogs render them
        # indistinguishably among "Your own skills", and they are NOT added to
        # ``always_allowed``: they pass through the receiver's ``allowed_skills``
        # filter exactly like global skills.
        shared_package_dirs = self._shared.directories(agent_id, scan=scan, policy=policy)
        roots.extend(shared_package_dirs)
        package_sources.extend(
            ("agent", package.parent.parent.name) for package in shared_package_dirs
        )
        origins.extend(SKILL_ORIGIN_AGENT for _ in shared_package_dirs)
        roots.extend(scan_roots)
        origins.extend(_origin_layers(global_roots))
        package_sources.extend((root.kind, root.location) for root in global_roots)
        # First-found-wins ordering makes agent skills win over project, project over
        # shared, shared over bundled. The agent's own skills are always-allowed for
        # it unless its ``excluded_skills`` turn them off, so they bypass the owner's
        # ``allowed_skills`` filter without leaking to other agents (whose registries
        # never scan this home). Project Context is itself the authorization to use
        # that Project's effective Skill set: those exact Project-granted names also
        # bypass the Identity Agent's unrelated personal allowlist and its exclusions
        # while this project-scoped registry is active.
        excluded_packages = _package_exclusions(
            global_roots, self.agent_skills_dir, policy.disabled_packages
        )
        # A disabled private package grants nothing to a same-named replacement.
        agent_own_names = (
            frozenset(
                skill.name
                for skill in SkillRegistry.load(
                    agent_root,
                    environment=environment,
                    excluded_packages=excluded_packages,
                    scan=scan,
                ).list_all()
            )
            - removed_own_names
        )
        if project_id is not None:
            assert project is not None
            excluded_packages |= _excluded_project_names(project, project_roots)
        registry = SkillRegistry.load(
            roots[0],
            extra_dirs=roots[1:],
            environment=environment,
            always_allowed=(agent_own_names - exclusions) | project_allowed_names,
            origins=origins,
            package_sources=package_sources,
            excluded_packages=excluded_packages,
            disabled_directories=disabled_directories,
            allowlist_exclusions=exclusions,
            scan=scan,
        )

        if project is not None and project.ssh_directory is not None:
            assert project_bundle is not None
            registry.bind_ssh_resources(
                project.repository_root(), project.ssh_directory, project_bundle.ssh_requirements
            )
        self._shared.guard_reads(registry, agent_id, policy)
        return self._scope_mailbox_skill(registry, agent_id)

    def _resolve_shared_skills_dir(self, receiver_agent_id: str, name: str) -> Path | None:
        """Return the owning skills home of the effective shared Skill instance.

        Mirrors the registry's first-found ordering (sorted owner ids), so a
        ``skill_manage`` mutation lands in exactly the package activation serves.
        ``None`` when no other agent shares that name with the receiver.
        """
        package = self._shared.resolve(receiver_agent_id, [name]).get(name)
        return package.parent if package is not None else None

    def _resolve_external_skill_scope(
        self, agent_id: str, name: str, project_id: str | None
    ) -> str | None:
        """Return where ``name`` resolves in the caller's live Skill pool.

        The agent-scoped registry is the same seam ``skill`` resolves through, so
        this answers how the name is *visible* to the agent (bundled / global /
        project / own / shared) — never how the authoring core sees it, which only knows
        the target root. ``own`` identifies the caller's package; another Agent
        origin means a Skill shared into this agent. ``global`` is a package in the global home
        (``<data_dir>/skills``), which an attended Agent can change, while
        ``external`` is a global Skill from a configured skill folder or an
        Extension. ``None`` means genuinely unknown, which includes a name that
        only a Project which does not exist could provide.
        """
        try:
            skill = self.skills_for(project_id, agent_id).get(name)
        except KeyError, ProjectNotFoundError:
            return None
        return self._shared.scope(skill, agent_id)

    def publish_agent_skill(
        self, agent_id: str, name: str, *, writer: SkillWriter
    ) -> SkillWriteResult:
        """Move an Identity Agent's private Skill into the global home.

        The private package goes into the Agent's Skill Archive with the reason
        ``published``. What pointed at the private package follows it: its shares
        end (receivers reach the global Skill through their own selection), a
        turned-off private package stays off as the global package, and an Agent
        whose ``allowed_skills`` lists names without ``*`` gets the name, so the
        Agent keeps the Skill it had always allowed as its own. The caller
        reloads the global Skills.
        """
        if self._authoring is None:
            raise RuntimeError("Skill authoring is not configured")
        with self._agents.lifecycle_guard(), self._authoring.exclusive(), self._policy.exclusive():
            policy = self._policy.load_for_update()
            result = self._authoring.publish(
                self.agent_skills_dir(agent_id), self.global_skills_dir, name, writer=writer
            )
            try:
                private = SkillPackageRef("agent", name, agent_id)
                if private in policy.disabled_packages:
                    self._policy.set_package_disabled(SkillPackageRef("home", name), disabled=True)
                    self._policy.set_package_disabled(private, disabled=False)
                # End stored grants even when all receivers are archived.
                self._policy.move_shared(agent_id, name, None)
                allowed = self._agents.get(agent_id).allowed_skills
                if allowed is not None and "*" not in allowed and name not in allowed:
                    self._agents.update(agent_id, allowed_skills=[*allowed, name])
                return result
            finally:
                # The package moved even if a later policy or selection write failed.
                self.invalidate_agent_skills(None)

    def _project_skill_bundle(self, project_id: str) -> _ProjectSkillBundle:
        while True:
            project = self._projects.get(project_id)
            require_source_access(project.ssh_directory)
            checked_project = None
            with self._cache_lock:
                cached = self._project_skills.get(project_id)
                if cached is not None:
                    if cached.matches_configuration(project):
                        if cached.retry_ssh_after is None or monotonic() < cached.retry_ssh_after:
                            return cached
                        # Re-probe the matching Skill inputs, not the SSH repository.
                        checked_project = replace(
                            project, source_snapshot=cached.project.source_snapshot
                        )
                    else:
                        self.invalidate_project_skills(project_id)
                generation = self._cache_generation
            bundle = self._build_project_skill_bundle(project_id, project=checked_project)
            if not bundle.matches_configuration(self._projects.get(project_id)):
                continue
            with self._cache_lock:
                if generation == self._cache_generation:
                    if checked_project is not None:
                        self._cache_generation += 1
                        self._project_skills[project_id] = bundle
                        self._drop_agent_skills(lambda key: key[0] == project_id)
                        return bundle
                    if project_id not in self._project_skills:
                        self._project_skills[project_id] = bundle
                        return bundle
                    # A competing lookup published first. Recheck its Anchor and target.

    def _build_project_skill_bundle(
        self,
        project_id: str,
        *,
        project: Project | None = None,
        scan: SkillScan | None = None,
        probe_ssh: bool = True,
    ) -> _ProjectSkillBundle:
        scan = scan or SkillScan()
        project = project or self._projects.refresh_sources(project_id, skill_scan=scan)
        if project.ssh_directory is not None:
            project = replace(project, source_snapshot=project.repository_root())
        settings = self._storage.load_settings()
        global_roots = self._global_roots(settings)
        scan_roots = [root.root for root in global_roots]
        environment = self._skill_environment(self._storage.load_environment())
        origin = project_skill_origin(project.display_name)
        # A configured global folder can also be a Project source. Only
        # name exclusions stay in the pool as inactive choices.
        policy_exclusions = self._disabled_packages(global_roots)
        project_roots, disabled = _project_skill_roots(project)
        own = load_project_skill_registry(
            project_roots,
            [],
            environment,
            project_origin=origin,
            excluded_packages=policy_exclusions,
            disabled_directories=disabled,
            scan=scan,
        )
        registry = load_project_skill_registry(
            project_roots,
            scan_roots,
            environment,
            project_origin=origin,
            bundled_origins=_origin_layers(global_roots),
            bundled_package_sources=[(root.kind, root.location) for root in global_roots],
            excluded_packages=policy_exclusions | _excluded_project_names(project, project_roots),
            disabled_directories=disabled,
            scan=scan,
        )
        facts = UNCHECKED
        retry_ssh_after = None
        if project.ssh_directory is not None:
            if probe_ssh:
                # Include same-named and disabled packages for the human manager,
                # which reports each package independently of runtime precedence.
                packages = (
                    skill.requirements
                    for root in project_roots
                    for skill, _ in scan.project_packages(root)[0]
                )
                result = probe_requirements(project.ssh_directory, packages)
                if result is None:
                    retry_ssh_after = monotonic() + _SSH_REQUIREMENTS_RETRY_SECONDS
                else:
                    facts = result
            else:
                with self._cache_lock:
                    cached = self._project_skills.get(project_id)
                    if cached is not None and cached.matches_configuration(project):
                        facts = cached.ssh_requirements
            registry.bind_ssh_resources(project.repository_root(), project.ssh_directory, facts)
            own.bind_ssh_resources(project.repository_root(), project.ssh_directory, facts)
            self._inventory.remember_catalog(project, scan)
        return _ProjectSkillBundle(
            registry=self._scope_mailbox_skill(registry),
            own_skills=tuple(own.list_all()),
            project=project,
            ssh_requirements=facts,
            retry_ssh_after=retry_ssh_after,
        )


__all__ = ["load_global_skill_registry"]
