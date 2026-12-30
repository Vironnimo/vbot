"""Discover packages for one registry and apply exclusions and first-found precedence."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from core.skills._metadata import SkillMetadata
from core.skills.policy import SkillPackageRef
from core.utils.file_status import is_dir_strict, is_file_strict
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.skills.skills import SkillScan

SKILL_FILENAME = "SKILL.md"
SKILL_ORIGIN_PROJECT_PREFIX = "project:"
_LOGGER = get_logger("skills")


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
    scanned_directory: Path | None = None


def _skill_directories(root: Path) -> tuple[Path, ...]:
    if not is_dir_strict(root):
        return ()
    # Shared layers select package roots, never the owner's entire home.
    if is_file_strict(root / SKILL_FILENAME):
        return (root,)
    # Check each candidate in its own load boundary so one inaccessible child
    # stays diagnostic without discarding its readable siblings.
    return tuple(sorted(root.iterdir(), key=lambda path: path.name))


class RegistryScan:
    """Accumulate one registry, even when several registries share filesystem reads."""

    def __init__(
        self,
        scan: SkillScan,
        excluded_packages: Collection[tuple[Path, str]] | None,
        logged: LoggedConditions,
        *,
        project_exclusions: Collection[str] = (),
        inventory: list[tuple[SkillMetadata, list[str]]] | None = None,
    ) -> None:
        self._scan = scan
        self._excluded = frozenset(
            (scan.path_key(home), name) for home, name in excluded_packages or ()
        )
        self._logged = logged
        self._inventory = inventory
        self._project_exclusions = frozenset(project_exclusions)
        self.project_names: set[str] = set()
        self.skills: dict[str, SkillMetadata] = {}
        self.diagnostics: list[SkillDiagnostic] = []
        self.skipped: dict[str, SkillMetadata] = {}

    def _report(self, diagnostic: SkillDiagnostic) -> None:
        self.diagnostics.append(diagnostic)
        for warning in diagnostic.warnings:
            if self._logged.started((str(diagnostic.path), warning)):
                _LOGGER.debug(
                    "Skill metadata diagnostic found (skill=%s path=%s): %s",
                    diagnostic.name,
                    diagnostic.path,
                    warning,
                )

    def load_root(
        self,
        skills_dir: Path,
        origin: str | None,
        package_source: tuple[str, str | None] | None,
        disabled_directories: frozenset[str] = frozenset(),
    ) -> None:
        try:
            skill_directories = self._scan.directories(skills_dir)
            if not skill_directories:
                return
            # A whole home can itself contain SKILL.md. Individually selected
            # shared and bundled packages also inherit their containing home's
            # exclusions. Configured folders always carry their own location.
            configured_folder = package_source is not None and package_source[0] == "folder"
            homes: tuple[Path, ...] = (self._scan.resolve(skills_dir),)
            if skill_directories == (skills_dir,) and not configured_folder:
                homes += (self._scan.resolve(skills_dir.parent),)
            if package_source is None or package_source == ("folder", None):
                package_source = ("folder", homes[0].as_posix())
        except OSError as exc:
            warnings = [f"Cannot scan skill directory {skills_dir}: {exc}"]
            self._report(
                SkillDiagnostic(
                    name=skills_dir.name,
                    path=skills_dir,
                    valid=False,
                    warnings=warnings,
                    loadable=False,
                )
            )
            return

        for skill_dir in skill_directories:
            if (
                disabled_directories
                and ("." if skill_dir == skills_dir else skill_dir.name) in disabled_directories
            ):
                continue
            self._load_directory(skill_dir, homes, origin, package_source)

    def _load_directory(
        self,
        skill_dir: Path,
        homes: tuple[Path, ...],
        origin: str | None,
        package_source: tuple[str, str | None],
    ) -> None:
        """Read one skill package directory into the load state."""
        skill_file = skill_dir / SKILL_FILENAME
        source, location = package_source
        package = SkillPackageRef(source, skill_dir.name, location)
        resolved_skill_file = skill_file
        try:
            if not is_dir_strict(skill_dir) or not is_file_strict(skill_file):
                return
            resolved_skill_file = self._scan.resolve(skill_file)
            skill, result = self._scan.metadata(skill_file, resolved_skill_file)
        except OSError as exc:
            warnings = [f"Cannot read skill metadata {skill_file}: {exc}"]
        except ValueError as exc:
            warnings = [str(exc)]
        else:
            if skill is not None:
                self._add_package(
                    replace(skill, origin=origin, package_ref=package, scanned_directory=skill_dir),
                    homes,
                    result.warnings,
                )
                return
            warnings = result.warnings
        self._report(
            SkillDiagnostic(
                name=skill_dir.name,
                path=resolved_skill_file,
                valid=False,
                warnings=warnings,
                loadable=False,
                package_ref=package,
                scanned_directory=skill_dir,
            )
        )

    def _add_package(
        self, skill: SkillMetadata, homes: tuple[Path, ...], warnings: list[str]
    ) -> None:
        # Policy follows the resolved home. Project selection applies only to
        # the Project layer, even when another layer scans that same home.
        project = (skill.origin or "").startswith(SKILL_ORIGIN_PROJECT_PREFIX)
        if (project and skill.name in self._project_exclusions) or any(
            (home, skill.name) in self._excluded for home in homes
        ):
            self.skipped.setdefault(skill.name, skill)
            return
        if project:
            # A private package can win the name and still use the Project grant.
            self.project_names.add(skill.name)
        if self._inventory is not None:
            # Each directory is independently selectable in the Project inventory,
            # including one hidden by an earlier package from the same Source.
            self._inventory.append((skill, warnings))
            return
        duplicate = skill.name in self.skills
        if duplicate:
            warnings = [
                *warnings,
                (
                    f"Duplicate skill name '{skill.name}' rejected; "
                    f"first found at {self.skills[skill.name].path}."
                ),
            ]
        else:
            self.skills[skill.name] = skill
        self._report(
            SkillDiagnostic(
                name=skill.name,
                path=skill.path,
                valid=not warnings,
                warnings=warnings,
                loadable=not duplicate,
                package_ref=skill.package_ref,
                scanned_directory=skill.scanned_directory,
            )
        )
