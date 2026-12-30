"""Assemble one Team and a visible report from an ordered source list."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from core.projects._source_cache import SnapshotPath
from core.projects.scan_report import FindingType, ScanFinding, ScanReport
from core.projects.sources._reading import SourceError
from core.projects.sources.catalog import (
    AgentAdapter,
    DetectedSource,
    default_adapters,
    detect_sources,
    folder_source_path,
    source_definition,
)
from core.projects.sources.profile import AgentProfile, SourceSelection


@dataclass(frozen=True)
class ScanResult:
    team: list[AgentProfile]
    report: ScanReport
    shadowed: tuple[AgentProfile, ...] = ()
    sources: tuple[dict[str, Any], ...] = ()
    team_complete: bool = True
    disabled_skill_packages: frozenset[tuple[str, str]] = frozenset()


def scan_project(
    root: Path,
    *,
    sources: list[SourceSelection],
    adapters: dict[str, AgentAdapter] | None = None,
    detected: list[DetectedSource] | None = None,
    disabled_skill_packages: frozenset[tuple[str, str]] = frozenset(),
    previous_team: Sequence[AgentProfile] = (),
    source_path: Callable[[Path], str] = str,
) -> ScanResult:
    detected = (
        detect_sources(
            root,
            adapters=adapters,
            selections=sources,
            disabled_skill_packages=disabled_skill_packages,
        )
        if detected is None
        else detected
    )
    by_id = {item.definition.id: item for item in detected}
    winners: dict[str, AgentProfile] = {}
    skills: dict[str, str] = {}
    shadowed: list[AgentProfile] = []
    findings: list[ScanFinding] = []
    source_rows: list[dict[str, Any]] = []
    team_complete = root.is_dir()
    for selection in sources:
        item = by_id.get(selection.id)
        if item is None:
            definition = source_definition(selection.id)
            if selection.enabled and (folder := folder_source_path(selection.id)) is not None:
                findings.append(
                    ScanFinding(FindingType.INVALID_SOURCE, f"Skill folder not found: {folder}")
                )
            source_rows.append(
                {
                    **selection.to_dict(),
                    "detected": False,
                    "kind": definition.kind if definition else "unknown",
                    "ecosystem": definition.ecosystem if definition else "unknown",
                    "agents": 0,
                    "skills": 0,
                    "paths": [],
                }
            )
            continue
        if selection.enabled and previous_team and any(a.name_unconfirmed for a in item.agents):
            item = _retain_unavailable_names(root, item, previous_team, source_path)
        source_rows.append(item.to_dict(enabled=selection.enabled))
        if selection.agent_paths is not None:
            source_rows[-1]["agent_paths"] = list(selection.agent_paths)
        if not selection.enabled:
            continue
        if item.problem:
            if item.definition.kind == "agents" and item.input_unreadable:
                team_complete = False
            findings.append(ScanFinding(FindingType.INVALID_SOURCE, item.problem))
            continue
        for agent in item.agents:
            if not selection.includes(root, agent.source_path):
                shadowed.append(agent)
                findings.append(
                    ScanFinding(
                        FindingType.SOURCE_SCOPE,
                        "Definition is outside this Source's selected Agent paths; "
                        "expand its paths to include all detected definitions.",
                        agent.agent_id,
                        agent.source_path,
                    )
                )
                continue
            if agent.input_unreadable:
                team_complete = False
            if not agent.agent_id:
                findings.append(
                    ScanFinding(
                        FindingType.UNSLUGIFIABLE_NAME,
                        agent.unavailable_reason or "Invalid Agent name.",
                        source_path=agent.source_path,
                    )
                )
                shadowed.append(agent)
            elif agent.agent_id in winners:
                shadowed.append(agent)
                winner = winners[agent.agent_id]
                findings.append(
                    ScanFinding(
                        FindingType.SLUG_COLLISION,
                        f"{agent.display_name} from {agent.source} is shadowed by "
                        f"{winner.source} ({source_path(winner.source_path)}).",
                        agent.agent_id,
                        agent.source_path,
                    )
                )
            else:
                winners[agent.agent_id] = agent
                if agent.unavailable_reason:
                    findings.append(
                        ScanFinding(
                            FindingType.INVALID_SOURCE,
                            agent.unavailable_reason,
                            agent.agent_id,
                            agent.source_path,
                        )
                    )
        for name in sorted(item.skill_names):
            if name in skills:
                findings.append(
                    ScanFinding(
                        FindingType.SKILL_COLLISION,
                        f"Skill '{name}' from {selection.id} is shadowed by {skills[name]}.",
                    )
                )
            else:
                skills[name] = selection.id
    return ScanResult(
        sorted(winners.values(), key=lambda agent: agent.agent_id),
        ScanReport(tuple(findings)),
        tuple(shadowed),
        tuple(source_rows),
        team_complete,
        disabled_skill_packages,
    )


def _retain_unavailable_names(
    root: Path,
    item: DetectedSource,
    previous_team: Sequence[AgentProfile],
    source_path: Callable[[Path], str],
) -> DetectedSource:
    """Keep a known winner's place when a broken definition only supplies a filename id."""
    unknown = {source_path(a.source_path) for a in item.agents if a.name_unconfirmed}
    known: dict[str, list[AgentProfile]] = {}
    for member in previous_team:
        if member.source != item.definition.ecosystem:
            continue
        path = source_path(member.source_path)
        if member.declaration_path is not None:
            # A broken declaration can hide the reference entirely. Preserve
            # the role at its declaration and suppress any guessed file name.
            declaration = source_path(member.declaration_path)
            if declaration in unknown:
                known.setdefault(path, [])
                path = declaration
        known.setdefault(path, []).append(member)
    named = {
        (source_path(member.source_path), member.agent_id)
        for member in item.agents
        if not member.name_unconfirmed
    }
    members: list[AgentProfile] = []
    for member in item.agents:
        if not member.name_unconfirmed:
            members.append(member)
            continue
        path = source_path(member.source_path)
        # A guessed filename must not displace another member when we know
        # this file's names. Keep nameless rows for the invalid-name finding.
        if path not in known or not member.agent_id:
            members.append(member)
        for previous in known.get(path, []):
            identity = (source_path(previous.source_path), previous.agent_id)
            if identity in named:
                continue
            named.add(identity)
            file = previous.source_path
            if isinstance(file, SnapshotPath) and file.snapshot is not None:
                file = root / file.relative_to(file.snapshot.path())
            members.append(
                replace(
                    member,
                    agent_id=previous.agent_id,
                    display_name=previous.display_name,
                    source_path=file,
                    declaration_path=member.source_path if file != member.source_path else None,
                )
            )
    return replace(item, agents=tuple(members))


def read_profile(
    root: Path,
    sources: list[SourceSelection],
    agent_id: str,
    adapters: dict[str, AgentAdapter] | None = None,
    *,
    selected: AgentProfile | None = None,
) -> AgentProfile | None:
    """Reload the selected definition, falling back to discovery if it disappeared."""
    adapters = default_adapters() if adapters is None else adapters
    if selected is not None:
        for selection in sources:
            definition = source_definition(selection.id)
            if (
                selection.enabled
                and definition is not None
                and definition.kind == "agents"
                and definition.ecosystem == selected.source
                and not definition.has_linked_parent(root)
                and selection.includes(root, selected.source_path)
            ):
                agent = adapters[selected.source].read(root, selected)
                if agent is not None and agent.name_unconfirmed and selected.agent_id == agent_id:
                    return replace(
                        agent, agent_id=selected.agent_id, display_name=selected.display_name
                    )
                if agent is not None and agent.agent_id == agent_id:
                    return agent
                break
    # A removed or renamed selected definition may expose a previously shadowed
    # winner. Preserve the ordinary ordered search for that uncommon case.
    for selection in sources:
        definition = source_definition(selection.id)
        if not selection.enabled or definition is None or definition.kind != "agents":
            continue
        try:
            if definition.has_linked_parent(root):
                continue
            agents = adapters[definition.ecosystem].scan(root)
        except OSError, SourceError:
            # As in Team discovery, one unavailable Source cannot hide an
            # otherwise readable definition from another Source. A failed
            # direct read of the selected definition above still propagates.
            continue
        for agent in agents:
            if agent.agent_id == agent_id and selection.includes(root, agent.source_path):
                return agent
    return None
