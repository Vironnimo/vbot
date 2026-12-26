"""Skill metadata registry for local agent skills.

Skills are reusable playbooks stored under ``<data_dir>/skills/<skill-id>/``.
Each skill directory must contain a ``SKILL.md`` file. Project-owned skills live
in the ordered source roots supplied by Projects. The registry reads the Markdown front matter
for prompt metadata and filters it through an agent's ``allowed_skills`` list.
"""

from __future__ import annotations

import copy
import os
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from core.channels.himalaya import CONFIG_KEY
from core.skills._availability import RequirementEvaluator
from core.skills._ssh_requirements import UNCHECKED, SshRequirements
from core.skills.policy import SkillPackageRef
from core.skills.requirements import (
    AVAILABLE,
    RequirementParseError,
    SkillAvailability,
    SkillRequirements,
    parse_vbot_requirements,
)
from core.skills.skill_validator import (
    ValidationResult,
    metadata_field_text,
    normalize_and_validate_skill_metadata,
    parse_skill_front_matter,
    split_skill_document,
)
from core.utils.file_status import is_dir_strict, is_file_strict, is_link_status, stat_or_none
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory

WILDCARD_ALLOWLIST = "*"
SKILL_FILENAME = "SKILL.md"
RESOURCE_DIRECTORIES = ("scripts", "references", "assets")

# Origin tags identify which scope a loaded skill came from, so the prompt catalog
# and the ``skill`` tool can group skills by where they live. They are opaque
# strings stored per skill at load (the runtime supplies them per scan root); the
# skills domain only records and orders them — the human-facing labels live in the
# prompt layer. A project's tag carries its display name after the prefix.
SKILL_ORIGIN_AGENT = "agent"
SKILL_ORIGIN_GLOBAL = "global"
SKILL_ORIGIN_BUNDLED = "bundled"
MAILBOX_SKILL = SkillPackageRef("bundled", "himalaya")
SKILL_ORIGIN_PROJECT_PREFIX = "project:"

_LOGGER = get_logger("skills")
# Windows environment variable names are case-insensitive (``os.environ`` reports
# them upper-cased), so ``env: GitHub_Token`` must match ``GITHUB_TOKEN`` there.
# POSIX names stay case-sensitive.
_ENVIRONMENT_NAMES_IGNORE_CASE = os.name == "nt"


def _environment_key(name: str) -> str:
    """Return the lookup key for an environment variable name on this platform."""
    return name.upper() if _ENVIRONMENT_NAMES_IGNORE_CASE else name


def _requirement_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Snapshot *environment* keyed for :func:`_environment_key` lookups.

    On a case-insensitive platform, names differing only in case collapse to one
    entry; the later mapping entry wins, so a process value merged after the
    data-directory credential fallback keeps precedence.
    """
    return {_environment_key(name): value for name, value in environment.items()}


def format_skill_activation_context(
    skill_name: str,
    content: str,
    *,
    resource_files: Sequence[str] = (),
    resource_guidance: str = "",
    resource_directory: str = "",
    environment_access: str = "",
) -> str:
    """Render the complete provider-facing context for one activated Skill."""
    lines = [f'<skill_content name="{escape(skill_name, quote=True)}">']
    if environment_access:
        lines.extend(["<environment_access>", environment_access, "</environment_access>"])
    if resource_files or resource_guidance:
        lines.append(
            format_skill_resources(
                [escape(path) for path in resource_files],
                escape(resource_guidance, quote=False),
                escape(resource_directory),
            )
        )
    if content:
        lines.append(content)
    lines.append("</skill_content>")
    return "\n".join(lines)


def format_skill_resources(files: Sequence[str], guidance: str, directory: str = "") -> str:
    """Present resource paths relative to their directory, including stored script paths.

    Older activation carriers have no directory and retain their original paths.
    New carriers keep the persisted file meanings and add the directory for presentation.
    """
    lines = [guidance] if guidance else []
    prefix = directory.rstrip("/") + "/" if directory else ""
    if directory:
        lines.append(f"Skill directory: {directory}")
    lines.append("<resources>")
    lines.extend(f"- {path.removeprefix(prefix) if prefix else path}" for path in files)
    lines.append("</resources>")
    return "\n".join(lines)


def project_skill_origin(project_display_name: str) -> str:
    """Return the origin tag for a project's own skills, carrying its display name."""
    return f"{SKILL_ORIGIN_PROJECT_PREFIX}{project_display_name}"


def skill_origin_sort_key(origin: str | None) -> tuple[int, str]:
    """Order origins for catalog/list grouping: bundled, global, project(s), agent.

    Within the project tier, group by display name. Unknown/absent origins sort
    last so a registry built without origin tags still renders deterministically.
    """
    if origin == SKILL_ORIGIN_BUNDLED:
        return (0, "")
    if origin == SKILL_ORIGIN_GLOBAL:
        return (1, "")
    if origin is not None and origin.startswith(SKILL_ORIGIN_PROJECT_PREFIX):
        return (2, origin[len(SKILL_ORIGIN_PROJECT_PREFIX) :])
    if origin == SKILL_ORIGIN_AGENT:
        return (3, "")
    return (4, origin or "")


def skill_origin_label(origin: str | None) -> str:
    """Model-facing heading of one catalog origin group (path-free English)."""
    if origin == SKILL_ORIGIN_BUNDLED:
        return "Bundled skills"
    if origin == SKILL_ORIGIN_GLOBAL:
        return "Your global skills"
    if origin is not None and origin.startswith(SKILL_ORIGIN_PROJECT_PREFIX):
        return f"Skills from project '{origin[len(SKILL_ORIGIN_PROJECT_PREFIX) :]}'"
    if origin == SKILL_ORIGIN_AGENT:
        return "Your own skills"
    return "Skills"


class SkillCatalogEntry(Protocol):
    """Skill fields one catalog line shows."""

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def origin(self) -> str | None: ...


def format_skill_catalog_entries(
    skills: Iterable[SkillCatalogEntry], *, marks: Mapping[str, str] | None = None
) -> str:
    """Render ``- name: description`` lines under origin headings in catalog order.

    A multi-line description folds onto its one line; ``marks`` appends a
    parenthesized note to the named Skills' lines.
    """
    grouped: dict[str | None, list[SkillCatalogEntry]] = {}
    for skill in skills:
        grouped.setdefault(skill.origin, []).append(skill)
    lines: list[str] = []
    for origin in sorted(grouped, key=skill_origin_sort_key):
        lines.append(f"{skill_origin_label(origin)}:")
        for skill in grouped[origin]:
            line = f"- {skill.name}: {' '.join(skill.description.split())}"
            mark = (marks or {}).get(skill.name)
            lines.append(f"{line} ({mark})" if mark else line)
    return "\n".join(lines)


@dataclass(frozen=True)
class SkillMetadata:
    """Metadata for a loadable local skill."""

    name: str
    description: str
    path: Path
    license: str | None = None
    compatibility: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    allowed_tools: list[str] = field(default_factory=list)
    requirements: SkillRequirements = field(default_factory=SkillRequirements)
    # The scope this skill was scanned from (see the ``SKILL_ORIGIN_*`` tags), set
    # at load by the registry from its scan-root origins. ``None`` when the loader
    # was given no origins (e.g. a single-directory scan), which renders ungrouped.
    origin: str | None = None
    package_ref: SkillPackageRef | None = None
    resource_directory: str | None = None


def _same_packages(left: object, right: object) -> bool:
    """Only reuse a catalog if its package metadata compares successfully."""
    try:
        return left == right
    except RecursionError:
        # YAML aliases can form cycles in metadata or compatibility. Keep
        # such Skills loadable and publish the freshly scanned packages.
        return False


@dataclass(frozen=True)
class SkillDiagnostic:
    """Validation diagnostics for a loadable or rejected skill directory."""

    name: str
    path: Path
    valid: bool
    warnings: list[str]
    loadable: bool
    # Keep the scanned directory even when a duplicate declaration is rejected
    # and its resolved document is shared with the winning package.
    package_ref: SkillPackageRef | None = None


class SkillScan:
    """One operation's filesystem reads, shared by its scoped projections.

    Cache source discovery and parsed documents by their input paths: aliases
    can supply different fallback names and path-bearing diagnostics. Origins,
    duplicate handling, exclusions and grants are still evaluated per registry.
    Discard the scan after the operation so external edits need no invalidation.
    """

    def __init__(self) -> None:
        self._paths: dict[Path, Path | OSError] = {}
        self._directories: dict[str, tuple[Path, ...] | OSError] = {}
        self._metadata: dict[
            str, tuple[SkillMetadata | None, ValidationResult] | OSError | ValueError
        ] = {}

    def resolve(self, path: Path) -> Path:
        """Resolve each input once; Windows canonicalization is filesystem I/O too.

        A resolved path resolves to itself, so this operation never asks the
        filesystem again for a path it returned.
        """
        if path not in self._paths:
            try:
                resolved = path.resolve()
            except OSError as error:
                self._paths[path] = error
            else:
                self._paths[path] = resolved
                self._paths.setdefault(resolved, resolved)
        result = self._paths[path]
        if isinstance(result, OSError):
            raise result
        return result

    def path_key(self, path: Path) -> Path:
        """Index even a failed path for exclusions and inventory diagnostics.

        The loader still calls resolve(), so a failed resolution prevents
        loading that source for the entire scan, including its policy checks.
        """
        try:
            return self.resolve(path)
        except OSError:
            return path

    def directories(self, root: Path) -> tuple[Path, ...]:
        key = str(root)
        if key not in self._directories:
            try:
                self._directories[key] = _skill_directories(root)
            except OSError as error:
                self._directories[key] = error
        result = self._directories[key]
        if isinstance(result, OSError):
            raise result
        return result

    def metadata(self, path: Path, resolved: Path) -> tuple[SkillMetadata | None, ValidationResult]:
        key = str(path)
        if key not in self._metadata:
            try:
                self._metadata[key] = _PARSED_SKILL_FILES.read(path, resolved)
            except (OSError, ValueError) as error:
                self._metadata[key] = error
        result = self._metadata[key]
        if isinstance(result, (OSError, ValueError)):
            raise result
        return result


def allows_vbot_cli(registry: SkillRegistry | None, allowed_skills: Sequence[str] | None) -> bool:
    """Whether this Skill selection permits a restricted Agent to run the vBot CLI."""
    name = "vbot-docs"
    return (
        registry is not None
        and registry.is_allowed(name, allowed_skills)
        and registry.availability_for(name, allowed_skills).state == "available"
        and registry.get(name).package_ref == SkillPackageRef("bundled", name)
    )


class SkillRegistry:
    """Scans local skill directories and filters prompt-visible metadata."""

    def __init__(
        self,
        skills: dict[str, SkillMetadata],
        diagnostics: list[SkillDiagnostic] | None = None,
        environment: Mapping[str, str] | None = None,
        always_allowed: Iterable[str] | None = None,
        excluded_skills: Mapping[str, SkillMetadata] | None = None,
        allowlist_exclusions: Iterable[str] | None = None,
    ) -> None:
        self._skills = skills
        self._read_guards: dict[str, Callable[[], AbstractContextManager[None]]] = {}
        self._selection_ceiling: frozenset[str] | None = None
        self._package_visibility: tuple[tuple[str, Callable[[], bool] | None], ...] = ()
        self._ssh_requirements: dict[Path, SshRequirements] = {}
        self._environment_source: SkillRegistry | None = None
        self._diagnostics = list(diagnostics or [])
        self._environment = _requirement_environment(
            os.environ if environment is None else environment
        )
        # Names that bypass an agent's ``allowed_skills`` filter for *this* registry
        # only. The runtime sets this to an agent's own private skills it has not
        # excluded plus the active Project grant, so an agent-scoped registry
        # exposes them while a shared registry (global/project) leaves it empty and
        # filters as before.
        self._always_allowed = frozenset(always_allowed or ())
        # An Identity Agent's ``excluded_skills``: names removed from what its
        # ``allowed_skills`` grants (including ``*``). They never remove an
        # ``always_allowed`` name, and an excluded Skill stays loaded, so a
        # dependency on it reports "not allowed" like any other unallowed Skill.
        self._allowlist_exclusions = frozenset(allowlist_exclusions or ())
        # Packages turned off by the Skill Policy: read, then kept out of the
        # effective pool before they could claim their name. They are invisible to
        # every read answer (get/list_all/filter_allowed/availability) but stay
        # reachable via ``excluded_skills()``; editor-scope loads never exclude.
        self._excluded_skills = dict(excluded_skills or {})

    @classmethod
    def load(
        cls,
        skills_dir: Path,
        extra_dirs: list[Path] | None = None,
        environment: Mapping[str, str] | None = None,
        always_allowed: Iterable[str] | None = None,
        origins: Sequence[str | None] | None = None,
        package_sources: Sequence[tuple[str, str | None]] | None = None,
        excluded_packages: Collection[tuple[Path, str]] | None = None,
        allowlist_exclusions: Iterable[str] | None = None,
        scan: SkillScan | None = None,
    ) -> SkillRegistry:
        """Load all valid skills from immediate subdirectories of scan roots.

        Missing skill roots are treated as empty.  A directory is a skill only
        when it contains ``SKILL.md`` with loadable YAML front matter.  When
        duplicate names are found, the first scanned directory wins and the
        rejected duplicate is preserved as a diagnostic.  ``always_allowed`` names
        bypass the ``allowed_skills`` filter for this registry (the runtime passes
        an agent's own private skills it has not excluded and its Project grant).
        ``origins`` is a parallel sequence of origin tags for ``[skills_dir,
        *extra_dirs]``; each loaded skill records the tag of the root it came from
        (missing/short → ``None``), so the catalog can group by scope.
        ``package_sources`` parallels those roots with internal source/location
        pairs for recorded activations; the loaded package directory supplies
        the name. An unspecified source defaults to the resolved folder root.
        ``excluded_packages`` (the packages the Skill Policy turns off) names
        packages by the Skill home directory that contains them and their
        Skill name. Such a package is skipped before it claims its name, so a
        same-named package from a later root still loads. Runtime consumers pass
        the policy's turned-off packages; editor-scope loads omit them so those
        packages stay visible and editable for the human manager.
        ``allowlist_exclusions`` (an Identity Agent's ``excluded_skills``) keeps
        matching skills loaded but removes them from every allowlist grant; it
        never overrides ``always_allowed``.
        """
        skills: dict[str, SkillMetadata] = {}
        diagnostics: list[SkillDiagnostic] = []
        scan_roots = [skills_dir, *(extra_dirs or [])]
        origin_tags = list(origins) if origins is not None else []
        scan = scan or SkillScan()
        exclusion = _PackageExclusion(
            frozenset((scan.path_key(home), name) for home, name in excluded_packages or ())
        )
        for index, scan_root in enumerate(scan_roots):
            origin = origin_tags[index] if index < len(origin_tags) else None
            source = (
                package_sources[index]
                if package_sources is not None and index < len(package_sources)
                else None
            )
            _load_skill_root(scan_root, skills, diagnostics, origin, exclusion, scan, source)

        excluded_skills = exclusion.skipped
        return cls(
            skills,
            diagnostics,
            environment=environment,
            always_allowed=always_allowed,
            excluded_skills=excluded_skills,
            allowlist_exclusions=allowlist_exclusions,
        )

    @property
    def selection_ceiling(self) -> frozenset[str] | None:
        """An owned-execution ceiling, independent of private/Project grants."""
        return self._selection_ceiling

    def for_project_team(self) -> SkillRegistry:
        """Only a live Project source may satisfy a Team member's admitted name.

        This view follows the current scan. Keep it separate from an owned
        Session's permanent ceiling, which a later scan must still respect.
        """
        view = copy.copy(self)
        view._skills = {
            name: skill
            for name, skill in self._skills.items()
            if (skill.origin or "").startswith(SKILL_ORIGIN_PROJECT_PREFIX)
        }
        view._environment_source = self._environment_source or self
        return view

    def restricted_to(self, names: Iterable[str]) -> SkillRegistry:
        """Return a scoped view; never mutate the shared registry or widen a ceiling."""
        selected = frozenset(names)
        if "*" in selected:
            return self
        view = copy.copy(self)
        view._selection_ceiling = (
            selected if self._selection_ceiling is None else selected & self._selection_ceiling
        )
        view._environment_source = self._environment_source or self
        return view

    def hide_package(
        self, package: SkillPackageRef, *, when: Callable[[], bool] | None = None
    ) -> SkillRegistry:
        """Hide one resolved package, optionally consulting a live predicate at lookup."""
        name = next(
            (name for name, skill in self._skills.items() if skill.package_ref == package), None
        )
        if name is None:
            return self
        view = copy.copy(self)
        view._package_visibility += ((name, when),)
        view._environment_source = self._environment_source or self
        return view

    def guard_package_reads(
        self, name: str, guard: Callable[[], AbstractContextManager[None]]
    ) -> None:
        """Bind access to the package selected at scan time, including on scoped views."""
        self._read_guards[name] = guard

    def read[T, **P](
        self, name: str, operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Keep a shared package's authorization live through the synchronous file read."""
        guard = self._read_guards.get(name)
        with guard() if guard else nullcontext():
            return operation(*args, **kwargs)

    def same_catalog(self, other: SkillRegistry) -> bool:
        """Whether replacing this registry would leave its complete catalog unchanged."""
        return (
            _same_packages(self._skills, other._skills)
            and self._ssh_requirements == other._ssh_requirements
            and self._diagnostics == other._diagnostics
            and (self._environment_source or self)._environment
            == (other._environment_source or other)._environment
            and _same_packages(self._excluded_skills, other._excluded_skills)
            and self._always_allowed == other._always_allowed
            and self._allowlist_exclusions == other._allowlist_exclusions
            and self._selection_ceiling == other._selection_ceiling
            and self._package_visibility == other._package_visibility
        )

    @property
    def always_allowed(self) -> frozenset[str]:
        """Names that bypass the allowlist and its exclusions in this registry."""
        return self._always_allowed

    @property
    def allowlist_exclusions(self) -> frozenset[str]:
        """Names removed from every allowlist grant in this registry."""
        return self._allowlist_exclusions

    def reload_environment(self, environment: dict[str, str]) -> None:
        """Refresh requirement inputs while preserving loaded packages and policy."""
        source = self._environment_source or self
        source._environment = _requirement_environment(environment)

    def bind_ssh_resources(
        self, snapshot: Path, directory: SshDirectory, facts: SshRequirements = UNCHECKED
    ) -> None:
        """Use executable remote paths and stable package references for SSH Skills."""
        self._ssh_requirements[snapshot] = facts
        for name, skill in self._skills.items():
            if not skill.path.is_relative_to(snapshot):
                continue
            relative = skill.path.parent.relative_to(snapshot).as_posix()
            remote = directory.resolve(relative)
            ref = skill.package_ref
            if ref is not None and ref.location is not None:
                home = Path(ref.location).relative_to(snapshot).as_posix()
                ref = replace(ref, location=f"ssh://{directory.host}{directory.resolve(home)}")
            self._skills[name] = replace(
                skill, resource_directory=directory.native_path(remote), package_ref=ref
            )

    def get(self, name: str) -> SkillMetadata:
        """Return one skill by name.

        Raises:
            KeyError: If no loaded skill matches *name*.
        """
        skill = self._skills.get(name)
        if skill is None or any(
            hidden_name == name and (when is None or when())
            for hidden_name, when in self._package_visibility
        ):
            raise KeyError(f"Skill not found: {name}")
        return skill

    def list_all(self) -> list[SkillMetadata]:
        """Return all loaded skills sorted by name."""
        skills = self._visible_skills()
        return [skills[name] for name in sorted(skills)]

    def excluded_skills(self) -> list[SkillMetadata]:
        """Return the turned-off packages this registry skipped, sorted by name.

        Only the human-facing manager consumes these; every runtime answer
        (``get``/``list_all``/``filter_allowed``/availability) treats a disabled
        skill exactly like one that never loaded.
        """
        return [self._excluded_skills[name] for name in sorted(self._excluded_skills)]

    def diagnostics(self) -> list[SkillDiagnostic]:
        """Return diagnostics for loadable and rejected skill directories."""
        return sorted(
            self._diagnostics, key=lambda diagnostic: (diagnostic.name, str(diagnostic.path))
        )

    def invalid_diagnostics(self) -> list[SkillDiagnostic]:
        """Return diagnostics for rejected skill directories only."""
        return [diagnostic for diagnostic in self.diagnostics() if not diagnostic.loadable]

    def warnings_for(self, name: str) -> list[str]:
        """Return validation warnings for a loaded skill by name."""
        return [
            warning
            for diagnostic in self._diagnostics
            if diagnostic.name == name and diagnostic.loadable
            for warning in diagnostic.warnings
        ]

    def filter_allowed(self, allowed_skills: list[str]) -> list[SkillMetadata]:
        """Return available skills visible to an agent's ``allowed_skills`` setting.

        ``["*"]`` exposes every skill, ``[]`` exposes none, and any other list
        exposes only exact skill-name matches.  Unknown allowlist entries are
        ignored because skills are prompt metadata, not hard execution gates.
        The registry's ``allowlist_exclusions`` are removed from that grant, and
        its ``always_allowed`` names are visible regardless of both.
        Skills with unmet vBot requirements remain loadable but are not returned
        for prompt/tool visibility.
        """
        skills = self._visible_skills()
        allowed_names = self._allowed_names(allowed_skills, skills)
        evaluator = self._requirement_evaluator(skills, allowed_names)
        return [
            skills[name] for name in sorted(allowed_names) if evaluator.is_available(skills[name])
        ]

    def is_allowed(self, name: str, allowed_skills: Sequence[str] | None) -> bool:
        """Return whether a loaded skill is visible through an allowlist."""

        try:
            self.get(name)
        except KeyError:
            return False
        return name in self._allowed_names(allowed_skills, self._skills)

    def availability_for(
        self,
        name: str,
        allowed_skills: Sequence[str] | None = None,
    ) -> SkillAvailability:
        """Return the runtime availability of a loadable skill."""

        skills = self._visible_skills()
        skill = skills.get(name)
        if skill is None:
            return SkillAvailability("invalid", (f"skill '{name}' is not loadable",), ())
        return self._availability(skill, allowed_skills, skills)

    def _availability(
        self,
        skill: SkillMetadata,
        allowed_skills: Sequence[str] | None,
        skills: Mapping[str, SkillMetadata],
    ) -> SkillAvailability:
        # The allowlist constrains dependencies. A package without requirements
        # has none to resolve, even when another package shadows its name.
        if skill.requirements.empty:
            return AVAILABLE
        allowed_names = self._allowed_names(allowed_skills, skills)
        return self._requirement_evaluator(skills, allowed_names, skill.package_ref).availability(
            skill
        )

    def availability_for_package(
        self,
        skill: SkillMetadata,
        allowed_skills: Sequence[str] | None = None,
    ) -> SkillAvailability:
        """Evaluate this package with the registry's environment and dependency pool.

        Inventory may supply a same-named package shadowed in the merged pool;
        its own requirements must still determine its displayed availability.
        """
        return self._availability(skill, allowed_skills, self._visible_skills())

    def _visible_skills(self) -> dict[str, SkillMetadata]:
        hidden = {name for name, when in self._package_visibility if when is None or when()}
        if not hidden:
            return self._skills
        return {name: skill for name, skill in self._skills.items() if name not in hidden}

    def _requirement_evaluator(
        self,
        skills: Mapping[str, SkillMetadata],
        allowed_names: set[str],
        package: SkillPackageRef | None = None,
    ) -> RequirementEvaluator:
        environment = (self._environment_source or self)._environment

        def environment_value(name: str) -> str | None:
            # The Shell supplies this virtual grant only at command launch.
            # Inventory also checks this package when a namesake shadows it.
            if name == CONFIG_KEY and (
                package == MAILBOX_SKILL
                or (
                    (skill := skills.get(MAILBOX_SKILL.name)) and skill.package_ref == MAILBOX_SKILL
                )
            ):
                return "managed"
            return environment.get(_environment_key(name))

        return RequirementEvaluator(
            skills,
            allowed_names,
            environment_value,
            self._ssh_requirements,
        )

    def _allowed_names(
        self, allowed_skills: Sequence[str] | None, skills: Mapping[str, SkillMetadata]
    ) -> set[str]:
        if allowed_skills is None or WILDCARD_ALLOWLIST in allowed_skills:
            allowed = set(skills)
        else:
            allowed = {name for name in allowed_skills if name in skills}
        allowed -= self._allowlist_exclusions
        allowed |= {name for name in self._always_allowed if name in skills}
        if self._selection_ceiling is not None:
            allowed &= self._selection_ceiling
        return allowed


@dataclass
class _PackageExclusion:
    """The packages a load skips, and the first skipped package of each name."""

    packages: frozenset[tuple[Path, str]]
    skipped: dict[str, SkillMetadata] = field(default_factory=dict)

    def skips(self, skill: SkillMetadata, home: Path) -> bool:
        # The home is the resolved directory the package was scanned in (also for
        # a package-root scan), so a linked package directory still matches.
        if not self.packages:
            return False
        if (home, skill.name) not in self.packages:
            return False
        self.skipped.setdefault(skill.name, skill)
        return True


def _load_skill_root(
    skills_dir: Path,
    skills: dict[str, SkillMetadata],
    diagnostics: list[SkillDiagnostic],
    origin: str | None,
    exclusion: _PackageExclusion,
    scan: SkillScan,
    package_source: tuple[str, str | None] | None,
) -> None:
    try:
        skill_directories = scan.directories(skills_dir)
        if not skill_directories:
            return
        # A configured folder is its own policy location, even when it points
        # directly to a package. Individually selected shared and bundled
        # packages are disabled in their containing home.
        configured_folder = package_source is not None and package_source[0] == "folder"
        home = skills_dir
        if skill_directories == (skills_dir,) and not configured_folder:
            home = skills_dir.parent
        home = scan.resolve(home)
        if package_source is None or package_source == ("folder", None):
            package_source = ("folder", scan.resolve(skills_dir).as_posix())
    except OSError as exc:
        warnings = [f"Cannot scan skill directory {skills_dir}: {exc}"]
        diagnostics.append(
            SkillDiagnostic(
                name=skills_dir.name,
                path=skills_dir,
                valid=False,
                warnings=warnings,
                loadable=False,
            )
        )
        _log_validation_warnings(skills_dir.name, skills_dir, warnings)
        return

    for skill_dir in skill_directories:
        _load_skill_directory(
            skill_dir,
            home,
            skills,
            diagnostics,
            origin,
            exclusion,
            scan,
            package_source,
        )


def _skill_directories(root: Path) -> tuple[Path, ...]:
    if not is_dir_strict(root):
        return ()
    # Shared layers select package roots, never the owner's entire home.
    if is_file_strict(root / SKILL_FILENAME):
        return (root,)
    # Check each candidate in its own load boundary so one inaccessible child
    # stays diagnostic without discarding its readable siblings.
    return tuple(sorted(root.iterdir(), key=lambda path: path.name))


def _load_skill_directory(
    skill_dir: Path,
    home: Path,
    skills: dict[str, SkillMetadata],
    diagnostics: list[SkillDiagnostic],
    origin: str | None,
    exclusion: _PackageExclusion,
    scan: SkillScan,
    package_source: tuple[str, str | None],
) -> None:
    """Read one skill package directory (in the resolved ``home``) into the load state."""
    skill_file = skill_dir / SKILL_FILENAME
    source, location = package_source
    package = SkillPackageRef(source, skill_dir.name, location)
    resolved_skill_file = skill_file
    try:
        if not is_dir_strict(skill_dir) or not is_file_strict(skill_file):
            return
        resolved_skill_file = scan.resolve(skill_file)
        skill, result = scan.metadata(skill_file, resolved_skill_file)
    except OSError as exc:
        warnings = [f"Cannot read skill metadata {skill_file}: {exc}"]
        diagnostics.append(
            SkillDiagnostic(
                name=skill_dir.name,
                path=resolved_skill_file,
                valid=False,
                warnings=warnings,
                loadable=False,
                package_ref=package,
            )
        )
        _log_validation_warnings(skill_dir.name, resolved_skill_file, warnings)
        return
    except ValueError as exc:
        warnings = [str(exc)]
        diagnostics.append(
            SkillDiagnostic(
                name=skill_dir.name,
                path=resolved_skill_file,
                valid=False,
                warnings=warnings,
                loadable=False,
                package_ref=package,
            )
        )
        _log_validation_warnings(skill_dir.name, resolved_skill_file, warnings)
        return

    if skill is None:
        diagnostics.append(
            SkillDiagnostic(
                name=skill_dir.name,
                path=resolved_skill_file,
                valid=False,
                warnings=result.warnings,
                loadable=False,
                package_ref=package,
            )
        )
        _log_validation_warnings(skill_dir.name, resolved_skill_file, result.warnings)
        return

    skill = replace(skill, origin=origin, package_ref=package)
    if exclusion.skips(skill, home):
        return
    if skill.name in skills:
        warnings = [
            *result.warnings,
            (
                f"Duplicate skill name '{skill.name}' rejected; "
                f"first found at {skills[skill.name].path}."
            ),
        ]
        diagnostics.append(
            SkillDiagnostic(
                name=skill.name,
                path=skill.path,
                valid=False,
                warnings=warnings,
                loadable=False,
                package_ref=package,
            )
        )
        _log_validation_warnings(skill.name, skill.path, warnings)
        return

    skills[skill.name] = skill
    diagnostics.append(
        SkillDiagnostic(
            name=skill.name,
            path=skill.path,
            valid=len(result.warnings) == 0,
            warnings=result.warnings,
            loadable=True,
            package_ref=package,
        )
    )
    _log_validation_warnings(skill.name, skill.path, result.warnings)


def _read_skill_metadata(skill_file: Path) -> tuple[SkillMetadata | None, ValidationResult]:
    return _parse_skill_metadata(skill_file, skill_file.read_text(encoding="utf-8"))


def _parse_skill_metadata(
    skill_file: Path, content: str
) -> tuple[SkillMetadata | None, ValidationResult]:
    front_matter, body, document_warnings = split_skill_document(content)
    fields, parse_warnings = parse_skill_front_matter(front_matter)
    fields, result = normalize_and_validate_skill_metadata(
        fields,
        directory_name=skill_file.parent.name,
        skill_file=skill_file,
        body=body,
        parse_warnings=[*document_warnings, *parse_warnings],
    )
    name = metadata_field_text(fields.get("name"))
    description = metadata_field_text(fields.get("description"))
    metadata = _optional_mapping(fields.get("metadata"))
    try:
        requirements = parse_vbot_requirements(metadata)
    except RequirementParseError as exc:
        return None, ValidationResult(valid=False, warnings=[*result.warnings, str(exc)])

    return (
        SkillMetadata(
            name=name,
            description=description,
            path=skill_file.resolve(),
            license=_optional_string(fields.get("license")),
            compatibility=fields.get("compatibility"),
            metadata=metadata,
            allowed_tools=_optional_string_list(fields.get("allowed-tools")),
            requirements=requirements,
        ),
        result,
    )


# A second write within one timestamp tick of the filesystem (up to two seconds
# on FAT) can keep a file's size and modification time, so a parse is reused
# only for a file that has been left alone at least that long.
_SETTLED_FILE_AGE_NS = 2_000_000_000
_PARSED_FILE_LIMIT = 4096


class _ParsedSkillFiles:
    """Parsed ``SKILL.md`` files of this process, reused while the file is unchanged.

    Reading a file is a pure function of its input path (the fallback name and
    diagnostics name it), its resolved path and its content. An entry is
    therefore keyed by the input path and reused only while the resolved path,
    the file's identity, size and modification time are still the same; every
    reader gets its own copies of the mutable fields. Only loadable packages
    are kept, and only once their modification time is a few seconds old: a
    write within the same timestamp tick could otherwise go unnoticed.
    Registries reload on every Project open, inventory and explicit refresh,
    so this spares re-parsing YAML that has not changed.
    """

    def __init__(self, *, clock: Callable[[], int] = time.time_ns) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[
            str, tuple[tuple[object, ...], SkillMetadata | None, ValidationResult]
        ] = {}

    def read(
        self, skill_file: Path, resolved: Path
    ) -> tuple[SkillMetadata | None, ValidationResult]:
        from core.projects._source_cache import SnapshotPath

        # Process-wide memoization must not pin retired repository snapshots.
        if isinstance(resolved, SnapshotPath):
            return _read_skill_metadata(skill_file)
        try:
            status = os.stat(resolved)
        except OSError:
            # The read reports why the file is unavailable.
            return _read_skill_metadata(skill_file)
        signature = (resolved, status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
        key = str(skill_file)
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None and entry[0] == signature:
            copied = _copied_skill_file(entry[1], entry[2])
            if copied is not None:
                return copied
        skill, result = _read_skill_metadata(skill_file)
        settled = self._clock() - status.st_mtime_ns >= _SETTLED_FILE_AGE_NS
        if not settled or skill is None or skill.path != resolved:
            return skill, result
        copied = _copied_skill_file(skill, result)
        if copied is None:
            return skill, result
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (signature, skill, result)
            while len(self._entries) > _PARSED_FILE_LIMIT:
                del self._entries[next(iter(self._entries))]
        return copied


def _copied_skill_file(
    skill: SkillMetadata | None, result: ValidationResult
) -> tuple[SkillMetadata | None, ValidationResult] | None:
    """Copy the mutable parts of one read; ``None`` when they nest too deeply to copy."""
    copied_result = ValidationResult(valid=result.valid, warnings=list(result.warnings))
    if skill is None:
        return None, copied_result
    try:
        return (
            replace(
                skill,
                metadata=copy.deepcopy(skill.metadata),
                compatibility=copy.deepcopy(skill.compatibility),
                allowed_tools=list(skill.allowed_tools),
            ),
            copied_result,
        )
    except RecursionError:
        return None


_PARSED_SKILL_FILES = _ParsedSkillFiles()


def scan_skill_resources(skill_dir: Path, *, unreadable: list[str] | None = None) -> list[str]:
    """List regular resources and optionally collect package paths we could not check."""
    from core.skills._packages import excluded

    resources: list[str] = []
    pending = [skill_dir]
    while pending:
        directory = pending.pop()
        try:
            for path in directory.iterdir():
                relative = path.relative_to(skill_dir).as_posix()
                if relative == SKILL_FILENAME or excluded(relative):
                    continue
                try:
                    status = stat_or_none(path, follow_symlinks=False)
                except OSError:
                    if unreadable is not None:
                        unreadable.append(relative)
                    continue
                if status is None or is_link_status(status):
                    continue
                if stat.S_ISDIR(status.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(status.st_mode):
                    resources.append(relative)
        except OSError as error:
            # Package replacement can remove a subdirectory queued earlier in this scan.
            if directory != skill_dir and isinstance(error, FileNotFoundError | NotADirectoryError):
                continue
            if unreadable is not None:
                unreadable.append(directory.relative_to(skill_dir).as_posix())
    order = {directory: index for index, directory in enumerate(RESOURCE_DIRECTORIES)}
    return sorted(
        resources, key=lambda value: (order.get(value.split("/", 1)[0], len(order)), value)
    )


def _optional_string(value: Any) -> str | None:
    text = metadata_field_text(value)
    return text or None


def _optional_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _optional_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def load_project_skill_registry(
    project_roots: Sequence[Path],
    bundled_scan_roots: Sequence[Path],
    environment: Mapping[str, str] | None = None,
    *,
    project_origin: str | None = None,
    bundled_origins: Sequence[str | None] | None = None,
    bundled_package_sources: Sequence[tuple[str, str | None]] | None = None,
    excluded_packages: Collection[tuple[Path, str]] | None = None,
    scan: SkillScan | None = None,
) -> SkillRegistry:
    """Load ordered Project roots before the ordinary global pool."""
    roots = [*project_roots, *bundled_scan_roots]
    if not roots:
        return SkillRegistry({}, environment=environment)
    origins = [project_origin] * len(project_roots) + (
        list(bundled_origins) if bundled_origins is not None else [None] * len(bundled_scan_roots)
    )
    return SkillRegistry.load(
        roots[0],
        extra_dirs=roots[1:],
        environment=environment,
        origins=origins,
        package_sources=[
            *([("folder", None)] * len(project_roots)),
            *(bundled_package_sources or [("folder", None)] * len(bundled_scan_roots)),
        ],
        excluded_packages=excluded_packages,
        scan=scan,
    )


def scan_skill_names(
    skills_dir: Path,
    environment: Mapping[str, str] | None = None,
    *,
    scan: SkillScan | None = None,
) -> frozenset[str]:
    """Return the names of the skills defined directly under one skill directory.

    Scans only ``skills_dir`` (no extra/bundled roots), so the result is exactly
    the skills that directory owns. A missing directory yields an empty set. The
    runtime uses this for both a project's own skills and an agent's private
    skills home.
    """
    registry = SkillRegistry.load(skills_dir, environment=environment, scan=scan)
    return frozenset(skill.name for skill in registry.list_all())


def find_skill_package_dir(
    skills_dir: Path,
    name: str,
    environment: Mapping[str, str] | None = None,
    *,
    for_repair: bool = False,
) -> Path | None:
    """Return the package directory in one skill home whose loaded skill name matches.

    The comparison uses the normalized front-matter name — the same key the
    registry uses — so a policy entry naming a skill resolves to the exact
    package the owner's registry serves. ``None`` means no package carries that
    name (a stale policy entry). Only ``skills_dir`` is read, never its parents.

    File edits can also locate a rejected package by exact folder. This only
    selects a candidate. Authoring checks the declaration and paths before use.
    """
    registry = SkillRegistry.load(skills_dir, environment=environment)
    try:
        return registry.get(name).path.parent
    except KeyError:
        if for_repair:
            document = skills_dir.resolve() / name / SKILL_FILENAME
            for item in registry.invalid_diagnostics():
                if item.name == name and item.path == document:
                    return document.parent
        return None


def scan_project_skill_names(
    project_roots: Sequence[Path],
    environment: Mapping[str, str] | None = None,
    *,
    scan: SkillScan | None = None,
) -> frozenset[str]:
    return frozenset(
        name for root in project_roots for name in scan_skill_names(root, environment, scan=scan)
    )


# Skill registries are reloaded often — once per project, per run, and on every
# explicit reload — so re-logging a skill's metadata diagnostic on each scan floods
# debug logs. Remember the (path, warning) pairs already logged in this process and
# emit each one once; the memory is bounded, so a forgotten pair logs again. A
# server restart starts a fresh process and logs the current diagnostics again.
# This is a process-scoped logging concern (it lives beside the module logger it
# guards), not an injectable service — the diagnostics returned to callers are
# never deduplicated, so the UI still sees every warning on every load.
_LOGGED_SKILL_WARNINGS = LoggedConditions()


def _log_validation_warnings(skill_name: str, skill_path: Path, warnings: list[str]) -> None:
    for warning in warnings:
        if _LOGGED_SKILL_WARNINGS.started((str(skill_path), warning)):
            _LOGGER.debug(
                "Skill metadata diagnostic found (skill=%s path=%s): %s",
                skill_name,
                skill_path,
                warning,
            )


def resolve_package_resource(root: Path, resource: str) -> Path:
    """Resolve a portable resource path within one Skill package.

    Internal/generated paths and redirects outside the package are refused.
    Existence and content handling belong to the reader using the resource.
    """
    from core.skills._packages import PackageError, excluded, package_path

    normalized = package_path(resource.replace("\\", "/"))
    if excluded(normalized):
        raise PackageError("Internal or generated package files are not Skill resources.")
    directory = root.resolve()
    candidate = directory.joinpath(*normalized.split("/")).resolve()
    relative = candidate.relative_to(directory).as_posix()
    if excluded(relative):
        raise PackageError("Internal or generated package files are not Skill resources.")
    return candidate
