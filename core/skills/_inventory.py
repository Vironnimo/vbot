"""Human Skill inventory, package selection and access projections."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import Agent
from core.projects import Project, effective_project_allowed_skills
from core.projects._ssh_repository import require_source_access
from core.projects.projects import SshProjectAccessError
from core.skills._authoring_documents import _document_revision
from core.skills._global_scanning import _origin_layers, _package_exclusions
from core.skills.authoring import SkillAuthoringError, SkillRecord
from core.skills.policy import SkillPackageRef, SkillPolicy
from core.skills.skills import (
    SKILL_FILENAME,
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_GLOBAL,
    WILDCARD_ALLOWLIST,
    SkillDiagnostic,
    SkillMetadata,
    SkillRegistry,
    SkillScan,
    project_skill_origin,
)
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_bytes
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.skills._global_scanning import _GlobalRoot
    from core.skills.runtime import SkillRuntime, _ProjectSkillBundle


type _PackageIds = dict[tuple[SkillPackageRef, str | None], str]
type _PackageMatch = tuple[_ManagerSource, SkillMetadata | SkillDiagnostic, str | None]


class SkillInventory:
    def __init__(self, owner: SkillRuntime) -> None:
        self._owner = owner

    def _catalog_path(self, project: Project) -> Path:
        return (
            DataDirectoryLayout(self._owner._projects.data_dir).artifacts
            / "ssh-skill-catalogs"
            / f"{project.project_id}.json"
        )

    @staticmethod
    def _catalog_binding(project: Project) -> dict[str, Any]:
        assert project.ssh_directory is not None
        return {
            "directory": [
                project.ssh_directory.host,
                project.ssh_directory.path,
                project.ssh_directory.platform,
            ],
            "sources": [source.to_dict() for source in project.sources],
        }

    def remember_catalog(self, project: Project, scan: SkillScan) -> None:
        """Persist only human inventory metadata from a completed SSH configuration scan."""
        directory = project.ssh_directory
        assert directory is not None
        require_source_access(directory)
        entries = []
        for source in _project_sources(project):
            for skill, _ in scan.project_packages(source.root)[0]:
                assert skill.package_ref is not None
                entries.append(
                    {
                        "id": source.physical_id(skill, scan.path_key),
                        "name": skill.name,
                        "description": skill.description,
                        "package": replace(skill.package_ref, location=source.location).to_dict(),
                        "source": source.source_id,
                        "directory": source.directory(skill),
                        "source_label": source.project_label(skill),
                    }
                )
        data = json.dumps(
            {"binding": self._catalog_binding(project), "skills": entries}, ensure_ascii=False
        ).encode()
        path = self._catalog_path(project)
        try:
            if path.is_file() and path.read_bytes() == data:
                return
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_bytes(path, data, owner_only=True)
        except OSError:
            # This disposable display cache cannot block a live Skill scan.
            return

    def _last_seen(self, project: Project) -> list[dict[str, Any]] | None:
        if project.ssh_directory is None:
            return None
        try:
            require_source_access(project.ssh_directory)
            with self._catalog_path(project).open("rb") as source:
                data = json.loads(source.read(8 * 1024 * 1024 + 1))
            if not isinstance(data, dict) or data.get("binding") != self._catalog_binding(project):
                return None
            entries = data["skills"]
            if not isinstance(entries, list) or len(entries) > 4096:
                return None
            rows = []
            for entry in entries:
                if not isinstance(entry, dict) or not all(
                    isinstance(entry.get(key), str) for key in ("id", "name", "description")
                ):
                    return None
                package = SkillPackageRef.from_dict(entry["package"])
                if package.source != "folder":
                    return None
                if project.disabled_skill_packages and "source" not in entry:
                    # A winner-only catalog predates directory switches.
                    return None
                selector = (entry.get("source"), entry.get("directory"))
                if not isinstance(entry.get("source_label", ""), str):
                    return None
                rows.append(
                    {
                        "id": _project_entry_id(entry["id"], project.project_id),
                        "package": package.to_dict(),
                        "name": entry["name"],
                        "description": entry["description"],
                        "origin": project_skill_origin(project.display_name),
                        "project_id": project.project_id,
                        "source_kind": "project",
                        "source_label": entry.get("source_label"),
                        "editable_scope": None,
                        "owner_id": None,
                        "shared": False,
                        "shared_with": [],
                        "disabled": selector in project.disabled_skill_packages,
                        "status": "last_scanned",
                        "missing": [],
                        "optional_missing": [],
                        "warnings": [],
                        **_record_fields(None),
                    }
                )
            return rows
        except SshProjectAccessError, OSError, KeyError, TypeError, ValueError, RecursionError:
            return None

    def available_projects(
        self, scan: SkillScan | None = None, *, candidates: list[Project] | None = None
    ) -> list[Project]:
        projects: list[Project] = []
        for project in self._owner._projects.list() if candidates is None else candidates:
            try:
                if project.ssh_directory is None:
                    with ssh_work_scope(False):
                        project = self._owner._projects.refresh_sources(
                            project.project_id, skill_scan=scan
                        )
                else:
                    snapshot = project.cached_repository_root
                    if snapshot is None:
                        continue
                    project = replace(project, source_snapshot=snapshot)
            except SshProjectAccessError:
                continue
            projects.append(project)
        return projects

    def _manager_sources(
        self,
        global_roots: list[_GlobalRoot],
        projects: list[Project],
        agents: list[Agent] | None = None,
        resolve: Callable[[Path], Path] = Path.resolve,
    ) -> list[_ManagerSource]:
        origins = _origin_layers(global_roots)
        sources = [
            _ManagerSource(root.root, origin, None, None, root.kind, root.location)
            for root, origin in zip(global_roots, origins, strict=True)
        ]
        sources.extend(source for project in projects for source in _project_sources(project))
        sources.extend(
            _ManagerSource(
                self._owner.agent_skills_dir(agent.id), SKILL_ORIGIN_AGENT, agent.id, None, "agent"
            )
            for agent in (self._owner._agents.list() if agents is None else agents)
        )
        unique_sources: dict[tuple[Path, str | None, str | None], _ManagerSource] = {}
        for source in sources:
            key = (resolve(source.root), source.owner_id, source.project_id)
            unique_sources.setdefault(key, source)
        return list(unique_sources.values())

    def _inventoried_package(self, entry_id: str, *, for_switch: bool) -> _PackageMatch:
        """Match a current id or inspect an old document id without granting a switch."""
        environment = self._owner._skill_environment(self._owner._storage.load_environment())
        scan = SkillScan()
        projects = self.available_projects(scan)
        available = {project.project_id for project in projects}
        for project in self._owner._projects.list():
            if project.project_id not in available and any(
                row["id"] == entry_id
                or (not for_switch and row["id"] == _project_entry_id(entry_id, project.project_id))
                for row in self._last_seen(project) or []
            ):
                assert project.ssh_directory is not None
                with ssh_work_scope(project.ssh_directory):
                    projects.append(self._owner._projects.refresh_sources(project.project_id))
        previous_matches: list[_PackageMatch] = []
        global_roots = self._owner._global_roots(self._owner._storage.load_settings())
        for source in self._manager_sources(global_roots, projects, resolve=scan.path_key):
            candidates, diagnostics = source.packages(scan, environment)
            packages: list[SkillMetadata | SkillDiagnostic] = [skill for skill, _ in candidates]
            if not for_switch:
                packages.extend(diagnostics)
            for skill in packages:
                physical_id = source.physical_id(skill, scan.path_key)
                current_id = source.entry_id(physical_id)
                if current_id == entry_id:
                    return source, skill, None
                if not for_switch and physical_id == entry_id:
                    # Old global and Project rows shared the same physical id.
                    # Only a unique global row can repair a global bookmark.
                    previous_matches.append((source, skill, None if source.project else current_id))
        if for_switch:
            raise ValueError(
                "This Skill inventory ID is missing or out of date. "
                "Run 'vbot skill inventory' and use the current ID for the intended source."
            )
        if len(previous_matches) == 1:
            return previous_matches[0]
        if previous_matches:
            for source, skill, _ in previous_matches:
                if source.project is None:
                    return source, skill, None
            raise ValueError(
                "This Skill inventory id matches several Projects. "
                "Select a Project entry from the current inventory."
            )
        raise ValueError("Skill is no longer present in the inventory")

    @contextmanager
    def _selected_package(
        self, entry_id: str, expected_incarnation: str | None, *, for_switch: bool
    ) -> Iterator[_PackageMatch]:
        package = self._inventoried_package(entry_id, for_switch=for_switch)
        if expected_incarnation is None:
            yield package
            return
        source, _, _ = package
        if source.owner_id is None:
            raise ValueError("An Agent incarnation requires a private Skill package.")
        with self._owner._agents.incarnation_guard(source.owner_id, expected_incarnation):
            yield package

    def inspect_skill(
        self, entry_id: str, *, expected_incarnation: str | None = None
    ) -> dict[str, Any]:
        """Read exactly one currently inventoried package without activating it."""
        with self._selected_package(entry_id, expected_incarnation, for_switch=False) as (
            _,
            skill,
            canonical_id,
        ):
            content = skill.path.read_text(encoding="utf-8")
            return {
                "id": entry_id,
                **({"canonical_id": canonical_id} if canonical_id is not None else {}),
                "content": content,
                "content_revision": _document_revision(content),
            }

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
        with self._selected_package(entry_id, expected_incarnation, for_switch=True) as (
            source,
            skill,
            _,
        ):
            name = skill.name
            ref = source.package_ref(name)
            if source.project is not None:
                assert source.source_id is not None
                self._owner._projects.set_skill_package_disabled(
                    source.project, source.source_id, source.directory(skill), disabled=disabled
                )
                self._owner.invalidate_project_skills(source.project.project_id)
            else:
                assert ref is not None
                self._owner._policy.set_package_disabled(ref, disabled=disabled)
            return {"name": name, "disabled": disabled, "project_id": source.project_id}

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
        environment = self._owner._skill_environment(self._owner._storage.load_environment())
        policy = self._owner._policy.load()
        scan = SkillScan()
        projects = self.available_projects(scan)
        # A configured folder can also be a Project Source. Its policy switches
        # exclude candidates even when the Project itself allows the package.
        global_roots = self._owner._global_roots(self._owner._storage.load_settings())
        exclusions = _package_exclusions(
            global_roots, self._owner.agent_skills_dir, policy.disabled_packages
        )
        policy_exclusions = {(scan.path_key(home), name) for home, name in exclusions}
        agents = [
            agent if agent.incarnation is not None else self._owner._agents.identify(agent.id)
            for agent in self._owner._agents.list()
        ]

        # (metadata, source, warnings, loadable) per scanned package.
        raw_entries: list[tuple[SkillMetadata, _ManagerSource, list[str], bool]] = []
        merged_roots: list[Path] = []
        merged_origins: list[str | None] = []
        merged_sources: list[tuple[str, str | None]] = []

        def add_root(source: _ManagerSource) -> None:
            package_source = (
                ("folder", None)
                if source.kind == "project"
                else (source.kind, source.owner_id or source.location)
            )
            packages, diagnostics = source.packages(scan, environment)
            for skill, warnings in packages:
                raw_entries.append((skill, source, warnings, True))
            for diagnostic in diagnostics:
                placeholder = SkillMetadata(
                    name=diagnostic.name,
                    description="",
                    path=diagnostic.path,
                    package_ref=diagnostic.package_ref,
                    scanned_directory=diagnostic.scanned_directory,
                )
                raw_entries.append((placeholder, source, diagnostic.warnings, False))
            merged_roots.append(source.root)
            merged_origins.append(source.origin)
            merged_sources.append(package_source)

        for source in self._manager_sources(global_roots, projects, agents, scan.path_key):
            add_root(source)

        merged = SkillRegistry.load(
            merged_roots[0],
            extra_dirs=merged_roots[1:],
            environment=environment,
            origins=merged_origins,
            package_sources=merged_sources,
            scan=scan,
        )
        bundles = {
            project.project_id: self._owner._build_project_skill_bundle(
                project.project_id, project=project, scan=scan, probe_ssh=False
            )
            for project in projects
        }
        for project in projects:
            if project.ssh_directory is not None:
                merged.bind_ssh_resources(
                    project.repository_root(),
                    project.ssh_directory,
                    bundles[project.project_id].ssh_requirements,
                )
        global_root = scan.path_key(self._owner.global_skills_dir)
        records = self._home_records(agents)
        creations: dict[str, dict[str, Any]] = {}
        skills: list[dict[str, Any]] = []
        package_ids: _PackageIds = {}
        project_candidates: dict[str, dict[str, list[str]]] = {
            project.project_id: {} for project in projects
        }
        for skill, source, warnings, loadable in raw_entries:
            root, origin, owner_id = source.root, source.origin, source.owner_id
            if loadable:
                availability = merged.availability_for_package(skill)
                missing = list(availability.missing)
                optional_missing = list(availability.optional_missing)
                status = "available" if availability.state == "available" else "unavailable"
            else:
                missing = []
                optional_missing = []
                status = "invalid"
            ref = source.package_ref(skill.name)
            disabled = ref in policy.disabled_packages if ref is not None else False
            if source.project is not None and skill.scanned_directory is not None:
                disabled = (
                    source.source_id,
                    source.directory(skill),
                ) in source.project.disabled_skill_packages
            if disabled:
                # A package turned off outranks every other state in display.
                status = "disabled"
            private = owner_id if skill.scanned_directory != root else None
            shared_receivers = policy.shared.get(private, {}).get(skill.name) if private else None
            shared_receivers = shared_receivers or frozenset()
            unconfirmed = policy.unconfirmed.get(private, {}).get(skill.name) if private else None
            entry_id = source.entry_id(source.physical_id(skill, scan.path_key))
            # Activations and history follow the scanned package directory, even
            # if resolving its document leads into a different package or home.
            package = skill.package_ref
            if package is None:
                # A failed root scan has no package directory.
                package = source.package_ref(skill.path.parent.name) or SkillPackageRef(
                    "folder",
                    skill.path.parent.name,
                    source.location or scan.path_key(root).as_posix(),
                )
            else:
                if source.kind == "project" and source.location is not None:
                    package = replace(package, location=source.location)
                if loadable:
                    package_ids.setdefault((package, source.project_id), entry_id)
                    if (
                        source.project is not None
                        and not disabled
                        and (scan.path_key(root), skill.name) not in policy_exclusions
                    ):
                        project_candidates[source.project.project_id].setdefault(
                            skill.name, []
                        ).append(entry_id)
            editable_scope = (
                (f"agent:{owner_id}" if owner_id else "global" if source.kind == "home" else None)
                if loadable and skill.scanned_directory != root
                else None
            )
            record = records.get(editable_scope, {}).get(package.name) if editable_scope else None
            if record is not None and (record.recorded_creation or record.archived_periods):
                creations[entry_id] = {
                    "created_at": record.created_at if record.recorded_creation else None,
                    "session_id": record.creation_session_id,
                    "session_generation_id": record.creation_session_generation_id,
                    "archived_periods": record.archived_periods,
                }
            skills.append(
                {
                    "id": entry_id,
                    "package": package.to_dict(),
                    "editable_scope": editable_scope,
                    "source_kind": source.kind,
                    "source_label": source.project_label(skill)
                    if source.project is not None
                    else (root.parent.name if root.name == "skills" else root.name)
                    if origin == SKILL_ORIGIN_GLOBAL and scan.path_key(root) != global_root
                    else None,
                    "name": skill.name,
                    "description": skill.description,
                    "origin": origin,
                    "owner_id": owner_id,
                    "project_id": source.project_id,
                    "shared": bool(shared_receivers),
                    "shared_with": sorted(shared_receivers),
                    **({"unconfirmed_shares": sorted(unconfirmed)} if unconfirmed else {}),
                    "disabled": disabled,
                    "status": status,
                    "missing": missing,
                    "optional_missing": optional_missing,
                    "warnings": warnings,
                    **_record_fields(record),
                }
            )
        projects_by_id = {project.project_id: project for project in projects}
        project_pools = [
            self._project_skill_access(project, project_candidates[project.project_id])
            for project in sorted(
                projects,
                key=lambda project: (project.display_name.casefold(), project.project_id),
            )
        ]
        for cold in self._owner._projects.list():
            if cold.project_id in projects_by_id:
                continue
            rows = self._last_seen(cold)
            if rows is not None:
                skills.extend(rows)
                candidates: dict[str, list[str]] = {}
                for row in rows:
                    if not row["disabled"]:
                        candidates.setdefault(row["name"], []).append(row["id"])
                project_pools.append(self._project_skill_access(cold, candidates))
        archived, unavailable = self._archived_entries(agents)
        return {
            "skills": skills,
            # Only the usage projection needs this. The inventory RPC drops it.
            "_creations": creations,
            "archived": archived,
            **({"unavailable_archives": unavailable} if unavailable else {}),
            "agents": [
                {
                    **self._agent_skill_access(
                        agent, package_ids, projects_by_id, bundles, scan, policy
                    ),
                    "placement": self._owner._agents.resolved_placement(agent, agents),
                }
                for agent in agents
            ],
            "projects": project_pools,
            "policy_diagnostics": self._owner._policy.validation_diagnostics(),
            "stale_shared": self._stale_shared_entries(policy, scan=scan),
        }

    def _writable_homes(self, agents: list[Agent]) -> list[tuple[str, Path]]:
        homes = [("global", self._owner.global_skills_dir)]
        homes.extend(
            (f"agent:{agent.id}", self._owner.agent_skills_dir(agent.id)) for agent in agents
        )
        return homes

    def _home_records(self, agents: list[Agent]) -> dict[str, dict[str, SkillRecord]]:
        if self._owner._authoring is None:
            return {}
        return {
            scope: self._owner._authoring.records(home)
            for scope, home in self._writable_homes(agents)
            if home.is_dir()
        }

    def _archived_entries(self, agents: list[Agent]) -> tuple[list[dict[str, Any]], list[str]]:
        if self._owner._authoring is None:
            return [], []
        entries: list[dict[str, Any]] = []
        unavailable: list[str] = []
        for scope, home in self._writable_homes(agents):
            try:
                packages = self._owner._authoring.archived(home)
            except SkillAuthoringError, OSError:
                unavailable.append(scope)
                continue
            entries.extend({"scope": scope, **item.to_dict()} for item in packages)
        return entries, unavailable

    def _agent_skill_access(
        self,
        agent: Agent,
        package_ids: _PackageIds,
        projects: dict[str, Project],
        bundles: dict[str, _ProjectSkillBundle],
        scan: SkillScan,
        policy: SkillPolicy,
    ) -> dict[str, Any]:
        """Project one Identity Agent's effective Skill grants for the manager.

        Uses the registry a new Session of the Agent resolves (its default Project
        when that Project still exists; an existing Session keeps the Project it
        works in), so every listed name is one the Agent can see or be granted.
        ``own`` marks a package from this Agent's private home. ``grant`` names why
        a Skill is (not) granted, first match wins: ``own`` private package not in
        ``excluded_skills``, ``project`` granted by the default Project (which
        outranks an exclusion), ``excluded`` by ``excluded_skills``, ``allowed`` by
        ``allowed_skills``, else ``not_selected``. ``available`` reports whether its
        requirements, including Skill dependencies under this Agent's grants, are met.
        """
        root_project_id = agent.root_project_id
        project = projects.get(root_project_id) if root_project_id is not None else None
        project_id = project.project_id if project is not None else None
        registry = self._owner._build_agent_skill_registry(
            project_id,
            agent.id,
            frozenset(agent.excluded_skills),
            project=project,
            project_bundle=bundles.get(project_id) if project_id is not None else None,
            scan=scan,
            policy=policy,
        )
        wildcard = WILDCARD_ALLOWLIST in agent.allowed_skills
        selected = set(agent.allowed_skills)
        excluded = set(agent.excluded_skills)
        skills: list[dict[str, Any]] = []
        for skill in registry.list_all():
            package = skill.package_ref
            assert package is not None
            own = package.source == "agent" and package.location == agent.id
            if own and skill.name not in excluded:
                grant = "own"
            elif skill.name in registry.always_allowed:
                grant = "project"
            elif skill.name in excluded:
                grant = "excluded"
            elif wildcard or skill.name in selected:
                grant = "allowed"
            else:
                grant = "not_selected"
            availability = registry.availability_for(skill.name, agent.allowed_skills)
            in_project = project is not None and skill.origin == project_skill_origin(
                project.display_name
            )
            skills.append(
                {
                    "name": skill.name,
                    "package_id": package_ids.get((package, project_id if in_project else None)),
                    "own": own,
                    "grant": grant,
                    "available": availability.state == "available",
                }
            )
        return {
            "id": agent.id,
            "name": agent.name,
            "incarnation": agent.incarnation,
            "root_project_id": root_project_id,
            "allowed_skills": list(agent.allowed_skills),
            "excluded_skills": list(agent.excluded_skills),
            "mode": "all" if wildcard else "selected",
            "skills": skills,
        }

    @staticmethod
    def _project_skill_access(
        project: Project,
        candidates: dict[str, list[str]],
    ) -> dict[str, Any]:
        """Rank eligible packages in Source and directory order, then apply name selection."""
        active = set(effective_project_allowed_skills(project, frozenset(candidates)))
        entries = [
            {
                "name": name,
                "package_id": ids[0],
                **({"next_package_id": ids[1]} if len(ids) > 1 else {}),
                "active": name in active,
            }
            for name, ids in sorted(candidates.items())
        ]
        return {
            "project_id": project.project_id,
            "name": project.display_name,
            "skills_project_disabled": list(project.skills_project_disabled),
            "skills": entries,
        }

    def _stale_shared_entries(
        self, policy: Any, *, scan: SkillScan | None = None
    ) -> list[dict[str, Any]]:
        """Report shared policy entries whose owner or package no longer exists."""
        environment = self._owner._skill_environment(self._owner._storage.load_environment())
        stale: list[dict[str, Any]] = []
        for owner_id in sorted(policy.shared.keys() | policy.unconfirmed.keys()):
            skills = {**policy.shared.get(owner_id, {}), **policy.unconfirmed.get(owner_id, {})}
            names = (
                self._owner._shared.owned(owner_id, environment, scan=scan)
                if skills and self._owner._agents.exists(owner_id)
                else frozenset()
            )
            for name in sorted(skills):
                if name not in names:
                    stale.append({"agent_id": owner_id, "name": name})
        return stale


def _project_sources(project: Project) -> Iterator[_ManagerSource]:
    for source_id, root in project.skill_sources:
        yield _ManagerSource(
            root,
            project_skill_origin(project.display_name),
            None,
            project,
            "project",
            f"ssh://{project.ssh_directory.host}{project.source_path(root)}"
            if project.ssh_directory is not None
            else None,
            source_id,
        )


@dataclass(frozen=True)
class _ManagerSource:
    """One inventoried Skill root: its origin tag, owning Agent or Project, and kind.

    ``kind`` says where the root comes from, so a client can explain why a
    package is or is not editable: ``home`` (the user's global home), ``folder``
    (a configured ``skill_directories`` entry), ``extension`` (a loaded
    Extension's ``skills/``), ``bundled``, ``project`` or ``agent``.
    ``location`` names the folder (as configured) or the Extension.
    """

    root: Path
    origin: str | None
    owner_id: str | None
    project: Project | None
    kind: str
    location: str | None = None
    source_id: str | None = None

    @property
    def project_id(self) -> str | None:
        return self.project.project_id if self.project is not None else None

    def directory(self, skill: SkillMetadata | SkillDiagnostic) -> str:
        assert skill.scanned_directory is not None
        return skill.scanned_directory.relative_to(self.root).as_posix()

    def project_label(self, skill: SkillMetadata) -> str:
        assert self.project is not None
        package = skill.scanned_directory or self.root
        root = self.project.repository_root()
        label = (
            package.relative_to(root).as_posix()
            if package.is_relative_to(root)
            else package.as_posix()
        )
        # A folder Source may point straight at a package already discovered
        # as a child of a different Source. The two selections stay separate.
        return f"{label}/." if skill.scanned_directory == self.root else label

    def packages(
        self, scan: SkillScan, environment: dict[str, str]
    ) -> tuple[list[tuple[SkillMetadata, list[str]]], list[SkillDiagnostic]]:
        if self.project is not None:
            return scan.project_packages(self.root)
        registry = SkillRegistry.load(
            self.root,
            environment=environment,
            scan=scan,
            package_sources=[(self.kind, self.owner_id or self.location)],
        )
        return [
            (skill, registry.warnings_for(skill.name)) for skill in registry.list_all()
        ], registry.invalid_diagnostics()

    def entry_id(self, physical_id: str) -> str:
        """Bind each global row to the same source that owns its policy switch."""
        if self.project_id is not None:
            return _project_entry_id(physical_id, self.project_id)
        if self.owner_id is not None:
            return physical_id
        identity = f"global\0{self.kind}\0{self.location or ''}\0{physical_id}"
        return hashlib.sha256(identity.encode()).hexdigest()

    def physical_id(
        self, skill: SkillMetadata | SkillDiagnostic, resolve: Callable[[Path], Path]
    ) -> str:
        if self.kind == "project" and self.location is not None:
            root = self.location
            document = f"{root}/{skill.path.relative_to(self.root).as_posix()}"
        else:
            home, path = resolve(self.root), resolve(skill.path)
            root = home.as_posix()
            document = path.as_posix()
            # Keep ordinary package ids stable. Only a redirect can erase the
            # scanned directory from the document path and conflate aliases.
            ref = skill.package_ref
            if ref is not None and path not in (
                home / SKILL_FILENAME,
                home / ref.name / SKILL_FILENAME,
            ):
                document += f"\0{ref.name}"
        identity = f"{root}\0{document}\0{self.owner_id or ''}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def package_ref(self, name: str) -> SkillPackageRef | None:
        """The Skill Policy entry that turns this root's package ``name`` off.

        ``None`` for a Project's own Skill, which its Project turns off.
        """
        if self.kind == "project":
            return None
        if self.kind == "agent":
            return SkillPackageRef("agent", name, self.owner_id)
        return SkillPackageRef(self.kind, name, self.location)


def _project_entry_id(package_id: str, project_id: str) -> str:
    """Scope the physical package id, also used by saved SSH catalogs, to its Project."""
    return hashlib.sha256(f"{project_id}\0{package_id}".encode()).hexdigest()


def _record_fields(record: SkillRecord | None) -> dict[str, Any]:
    """Inventory fields of a writable package's history record."""
    if record is None:
        return {
            "created_by": None,
            "created_at": None,
            "changed_at": None,
            "changed_by": None,
            "pinned": False,
        }
    return {
        "created_by": record.origin,
        "created_at": record.created_at,
        "changed_at": record.changed_at,
        "changed_by": record.changed_by,
        "pinned": record.pinned,
    }
