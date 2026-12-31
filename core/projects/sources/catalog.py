"""Source detection, ordered selection and collision-safe refresh, owned by Projects."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.projects._source_cache import SnapshotPath
from core.projects.paths import expand_local_path
from core.projects.sources._reading import SourceError, is_dir_strict, is_file_strict
from core.projects.sources.profile import AgentProfile, SourceSelection
from core.utils.file_status import is_link_status, stat_or_none

if TYPE_CHECKING:
    from core.skills.skills import SkillScan

type SourceKind = Literal["agents", "skills"]


class AgentAdapter(Protocol):
    source: str

    def scan(self, root: Path) -> list[AgentProfile]: ...

    def read(self, root: Path, selected: AgentProfile) -> AgentProfile | None: ...


@dataclass(frozen=True)
class SourceDefinition:
    id: str
    ecosystem: str
    kind: SourceKind
    paths: tuple[str, ...]

    def has_linked_parent(self, root: Path) -> bool:
        """Check the directories above this Agent Source's files and discovery roots."""
        parents = {p for name in self.paths for p in Path(name).parents if p.parts}
        # A shorter prefix comes first, before any check would follow its link.
        for parent in sorted(parents):
            status = stat_or_none(root / parent, follow_symlinks=False)
            if status is not None and is_link_status(status):
                return True
        return False


SOURCE_DEFINITIONS = (
    SourceDefinition(
        "opencode.agents",
        "opencode",
        "agents",
        (
            ".opencode/agents",
            ".opencode/agent",
            "opencode.json",
            "opencode.jsonc",
            ".opencode/opencode.json",
            ".opencode/opencode.jsonc",
        ),
    ),
    SourceDefinition("opencode.skills", "opencode", "skills", (".opencode/skills",)),
    SourceDefinition("claude.agents", "claude", "agents", (".claude/agents",)),
    SourceDefinition("claude.skills", "claude", "skills", (".claude/skills",)),
    SourceDefinition("shared.skills", "shared", "skills", (".agents/skills",)),
    SourceDefinition("codex.agents", "codex", "agents", (".codex/agents", ".codex/config.toml")),
    SourceDefinition("codex.skills", "codex", "skills", (".codex/skills",)),
    SourceDefinition("copilot.agents", "copilot", "agents", (".github/agents",)),
    SourceDefinition("copilot.skills", "copilot", "skills", (".github/skills",)),
    SourceDefinition("cursor.agents", "cursor", "agents", (".cursor/agents",)),
    SourceDefinition("cursor.skills", "cursor", "skills", (".cursor/skills",)),
    SourceDefinition("gemini.agents", "gemini", "agents", (".gemini/agents",)),
    SourceDefinition("gemini.skills", "gemini", "skills", (".gemini/skills",)),
)
SOURCE_CATALOG = {source.id: source for source in SOURCE_DEFINITIONS}

# A Skill folder the user added to a Project: ``folder:<path>``, the path
# repository-relative when the folder lies inside the repository, else absolute.
FOLDER_SOURCE_PREFIX = "folder:"


def folder_source_path(source_id: str) -> str | None:
    """The stored folder path of a Skill folder Source id, else ``None``."""
    if not source_id.startswith(FOLDER_SOURCE_PREFIX):
        return None
    return source_id.removeprefix(FOLDER_SOURCE_PREFIX) or None


def source_definition(source_id: str) -> SourceDefinition | None:
    """The definition of a catalog or Skill folder Source; ``None`` for unknown ids."""
    if (path := folder_source_path(source_id)) is not None:
        return SourceDefinition(source_id, "folder", "skills", (path,))
    return SOURCE_CATALOG.get(source_id)


def definition_locations(
    root: Path, selections: list[SourceSelection], ecosystem: str
) -> tuple[Path, ...]:
    """Where a definition could replace a Team member's that comes from *ecosystem*'s Source.

    Every location of each switched-on Agent Source up to and including the
    member's own, in priority order, also those not created yet: a definition of
    the member's name there wins over or ties with its current one at the next
    Team rescan (the name can come from a file's content, so whole folders
    count). Later Sources never win. A restricted member never changes them.
    """
    found: list[Path] = []
    for selection in selections:
        definition = source_definition(selection.id)
        if not selection.enabled or definition is None or definition.kind != "agents":
            continue
        found.extend(root / path for path in definition.paths)
        if definition.ecosystem == ecosystem:
            break
    return tuple(found)


def default_adapters() -> dict[str, AgentAdapter]:
    from core.projects.sources.codex import CodexAdapter
    from core.projects.sources.markdown import MarkdownAdapter
    from core.projects.sources.opencode import OpenCodeAdapter

    return {
        adapter.source: adapter
        for adapter in (
            OpenCodeAdapter(),
            MarkdownAdapter("claude", ".claude/agents"),
            CodexAdapter(),
            MarkdownAdapter("copilot", ".github/agents"),
            MarkdownAdapter("cursor", ".cursor/agents"),
            MarkdownAdapter("gemini", ".gemini/agents"),
        )
    }


@dataclass(frozen=True)
class DetectedSource:
    definition: SourceDefinition
    agents: tuple[AgentProfile, ...] = ()
    skill_names: frozenset[str] = frozenset()
    paths: tuple[str, ...] = ()
    problem: str | None = None
    input_unreadable: bool = False

    def to_dict(self, *, enabled: bool = True) -> dict[str, Any]:
        return {
            "id": self.definition.id,
            "ecosystem": self.definition.ecosystem,
            "kind": self.definition.kind,
            "enabled": enabled,
            "detected": bool(self.paths),
            "paths": list(self.paths),
            "agents": len(self.agents),
            "skills": len(self.skill_names),
            "problem": self.problem,
        }


def detect_sources(
    root: Path,
    *,
    adapters: dict[str, AgentAdapter] | None = None,
    skill_scan: SkillScan | None = None,
    selections: list[SourceSelection] | None = None,
    disabled_skill_packages: frozenset[tuple[str, str]] = frozenset(),
) -> list[DetectedSource]:
    """Detect the catalog Sources present in ``root`` plus the Skill folders ``selections`` add."""
    from core.skills import scan_project_skill_names

    adapters = default_adapters() if adapters is None else adapters
    definitions = [
        *SOURCE_DEFINITIONS,
        *(
            definition
            for selection in selections or ()
            if folder_source_path(selection.id) is not None
            and (definition := source_definition(selection.id)) is not None
        ),
    ]
    skill_folders = [
        (item.id, path) for item in definitions if item.kind == "skills" for path in item.paths
    ]
    active_ids = {item.id for item in selections or () if item.enabled}
    active_duplicates = _duplicate_skill_folders(root, _selected_skill_folders(selections or []))
    catalog_duplicates = _duplicate_skill_folders(root, skill_folders)
    detected: list[DetectedSource] = []
    for definition in definitions:
        paths: list[str] = []
        skill_paths: list[str] = []
        duplicates = active_duplicates if definition.id in active_ids else catalog_duplicates
        try:
            if definition.kind == "agents" and definition.has_linked_parent(root):
                raise SourceError("Linked source directories are not scanned.")
            for relative in definition.paths:
                path = root / relative
                if definition.kind == "skills":
                    linked = (definition.id, relative) in duplicates
                    if linked and definition.ecosystem != "folder":
                        continue
                    if is_dir_strict(path):
                        paths.append(relative)
                        if not linked:
                            skill_paths.append(relative)
                elif is_dir_strict(path) or is_file_strict(path):
                    paths.append(relative)
            if not paths:
                continue
            agents: tuple[AgentProfile, ...] = ()
            skill_names: frozenset[str] = frozenset()
            if definition.kind == "agents":
                agents = tuple(adapters[definition.ecosystem].scan(root))
            elif definition.kind == "skills":
                skill_names = scan_project_skill_names(
                    [root / relative for relative in skill_paths],
                    scan=skill_scan,
                    disabled_directories=frozenset(
                        directory
                        for source, directory in disabled_skill_packages
                        if source == definition.id
                    ),
                )
            detected.append(DetectedSource(definition, agents, skill_names, tuple(paths)))
        except (OSError, SourceError) as error:
            detected.append(
                DetectedSource(
                    definition,
                    paths=tuple(paths or definition.paths),
                    problem=str(error),
                    input_unreadable=isinstance(error, OSError),
                )
            )
    return detected


def refresh_sources(
    selections: list[SourceSelection],
    detected: list[DetectedSource],
    *,
    root: Path | None = None,
) -> list[SourceSelection]:
    """Append new sources without replacing any existing name's definition."""
    existing = {item.id for item in selections}
    active = {item.id for item in selections if item.enabled}
    by_id = {selection.id: selection for selection in selections}
    agent_names = {
        agent.agent_id
        for item in detected
        if item.definition.id in active
        for agent in item.agents
        if agent.agent_id
        and (root is None or by_id[item.definition.id].includes(root, agent.source_path))
    }
    skill_names = {
        name for item in detected if item.definition.id in active for name in item.skill_names
    }
    result = list(selections)
    for item in detected:
        if item.definition.id in existing:
            continue
        incoming = {agent.agent_id for agent in item.agents if agent.agent_id}
        enabled = not (incoming & agent_names or item.skill_names & skill_names)
        result.append(SourceSelection(item.definition.id, enabled))
        if enabled:
            agent_names |= incoming
            skill_names |= item.skill_names
    return result


def initial_sources(detected: list[DetectedSource]) -> list[SourceSelection]:
    """Select every detected source for a new Project."""
    return [SourceSelection(item.definition.id, True) for item in detected]


def skill_roots(root: Path, selections: list[SourceSelection]) -> list[Path]:
    return [path for _, path in skill_source_roots(root, selections)]


def skill_source_roots(root: Path, selections: list[SourceSelection]) -> list[tuple[str, Path]]:
    """Keep the owning Source id through link filtering and repository moves."""
    selected = _selected_skill_folders(selections)
    duplicates = _duplicate_skill_folders(root, selected)
    return [(source, root / path) for source, path in selected if (source, path) not in duplicates]


def _selected_skill_folders(selections: list[SourceSelection]) -> list[tuple[str, str]]:
    return [
        (selection.id, path)
        for selection in selections
        if selection.enabled
        if (definition := source_definition(selection.id)) is not None
        and definition.kind == "skills"
        for path in definition.paths
    ]


def _duplicate_skill_folders(root: Path, folders: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """Prefer the direct path to a Skill folder, then the first Source in order.

    A link in a parent directory or a re-point to a formerly external folder
    can also make two Sources name the same packages. The inventory offers one
    switch for each, so the loader must never reintroduce them through an alias.
    """
    winners: dict[Path | str, tuple[tuple[str, str], bool]] = {}
    duplicates: set[tuple[str, str]] = set()
    for entry in folders:
        try:
            target, direct = _skill_folder_identity(root, entry[1])
        except OSError, ValueError:
            # An unavailable candidate cannot establish that it supplies these Skills.
            continue
        if target in winners:
            previous, was_direct = winners[target]
            if was_direct or not direct:
                duplicates.add(entry)
                continue
            duplicates.add(previous)
        winners[target] = entry, direct
    return duplicates


def _skill_folder_identity(
    root: Path, relative: str, *, strict: bool = True
) -> tuple[Path | str, bool]:
    if isinstance(root, SnapshotPath) and root.snapshot is not None:
        name = PurePosixPath(relative).as_posix()
        if root.snapshot.windows_target:
            name = name.casefold()
        target = root.snapshot.folder_aliases.get(name, name)
        return target, target == name
    path = root / relative
    resolved = path.resolve(strict=strict)
    # A link to the repository itself is common to all of its Sources.
    # Only a link below that root makes a repository folder an alias.
    direct = resolved == path.absolute()
    if not direct and path.is_relative_to(root):
        direct = resolved == root.resolve(strict=strict) / path.relative_to(root)
    return resolved, direct


def normalize_sources(value: Any) -> list[SourceSelection]:
    if not isinstance(value, list):
        raise ValueError("sources must be an ordered list.")
    seen: set[str] = set()
    result: list[SourceSelection] = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) - {"id", "enabled", "agent_paths"}:
            raise ValueError("Each source must contain id, enabled and optional agent_paths only.")
        source_id = entry.get("id")
        enabled = entry.get("enabled", True)
        if (
            not isinstance(source_id, str)
            or not source_id
            or source_id in seen
            or not isinstance(enabled, bool)
        ):
            raise ValueError("Sources require unique ids and boolean switches.")
        if source_id.startswith(FOLDER_SOURCE_PREFIX) and (
            folder_source_path(source_id) is None or "agent_paths" in entry
        ):
            raise ValueError("A Skill folder Source names its folder after 'folder:' only.")
        # Unknown ids remain inert for future adapters and are preserved on disk.
        seen.add(source_id)
        paths = entry.get("agent_paths")
        if paths is not None and (
            not isinstance(paths, list)
            or not all(isinstance(path, str) and path.strip() for path in paths)
        ):
            raise ValueError("agent_paths must be a list of repository-relative patterns.")
        result.append(SourceSelection(source_id, enabled, None if paths is None else tuple(paths)))
    return result


def adopt_folder_sources(
    root: Path, selections: list[SourceSelection], *, known: set[str]
) -> list[SourceSelection]:
    """Store each newly added Skill folder Source in its canonical form.

    Source ids in ``known`` are already stored and stay as they are, even when
    their folder is gone. A new folder must be an existing directory; inside the
    repository it is kept repository-relative, so it follows a re-pointed
    Project, and elsewhere absolute. Two Sources may not name one folder.
    """
    result: list[SourceSelection] = []
    added: list[str] = []
    for selection in selections:
        raw = folder_source_path(selection.id)
        if raw is None or selection.id in known:
            result.append(selection)
            continue
        folder = expand_local_path(raw)
        folder = folder if folder.is_absolute() else root / folder
        if not is_dir_strict(folder):
            raise ValueError(f"Skill folder is not an existing directory: {raw}")
        # Normalized, not resolved: a folder reached through a link stays that link.
        folder = Path(os.path.normpath(folder))
        try:
            stored = folder.relative_to(root).as_posix()
        except ValueError:
            stored = folder.as_posix()
        added.append(stored)
        result.append(replace(selection, id=f"{FOLDER_SOURCE_PREFIX}{stored}"))
    claimed = {
        _skill_folder_identity(root, path, strict=False)[0]
        for item in [
            *SOURCE_DEFINITIONS,
            *(source_definition(selection.id) for selection in selections if selection.id in known),
        ]
        if item is not None and item.kind == "skills"
        for path in item.paths
    }
    for path in added:
        target, _ = _skill_folder_identity(root, path)
        if target in claimed:
            raise ValueError(f"Skill folder {path} is already a Source of this Project.")
        claimed.add(target)
    return result
