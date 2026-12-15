"""Librarian Skill candidates, usage, aging and report calculations."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from core.prompts.briefs import LibrarianCandidate
from core.skills import SkillAuthoringService, SkillMetadata, SkillRecord, SkillRegistry
from core.skills.authoring import is_revertible_name
from core.skills.skill_validator import SKILL_NAME_TRIGGER_PATTERN
from core.skills.skills import scan_skill_resources
from core.statistics.skills import SkillActivationUse, SkillUse
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    from core.skills import SkillRevision


@dataclass(frozen=True)
class _Library:
    """One Agent's Skill library after aging, as consolidation sees it."""

    archived_names: tuple[str, ...]
    archived_revisions: tuple[int, ...]
    candidates: tuple[LibrarianCandidate, ...]
    fingerprint: str
    latest_revision: int = 0
    aging_source_fingerprint: str | None = None


def _library_skills(
    root: Path, records: Mapping[str, SkillRecord], agent_id: str | None = None
) -> dict[str, SkillMetadata]:
    """Unambiguous local packages keyed by history folder, in loaded name order."""
    home = root.resolve()
    registry = SkillRegistry.load(
        home, package_sources=[("agent", agent_id)] if agent_id is not None else None
    )
    counts = Counter(item.name for item in registry.diagnostics())
    skills = {}
    for skill in registry.list_all():
        package = skill.path.parent
        folder = package.name
        if (
            package.parent == home
            and skill.package_ref is not None
            and skill.package_ref.name == folder
            and folder in records
            and SKILL_NAME_TRIGGER_PATTERN.fullmatch(skill.name)
            and is_revertible_name(skill.name)
            and is_revertible_name(folder)
            and counts[skill.name] == 1
            and (skill.name == folder or skill.name not in records)
        ):
            skills[folder] = skill
    return skills


def librarian_candidates(
    authoring: SkillAuthoringService,
    root: Path,
    *,
    usage: Mapping[str, SkillUse],
    records: Mapping[str, SkillRecord] | None = None,
) -> tuple[LibrarianCandidate, ...]:
    """Return the Skills of the home ``root`` that a Librarian pass may change.

    A candidate is a loadable Skill the user has not pinned, whoever created
    it. ``usage`` is the Agent's Skill use by name. Blocking.
    """
    if records is None:
        records = authoring.records(root)
    return _candidates(_library_skills(root, records), records, usage)


def _candidates(
    skills: Mapping[str, SkillMetadata],
    records: Mapping[str, SkillRecord],
    usage: Mapping[str, SkillUse],
    visible: SkillRegistry | None = None,
) -> tuple[LibrarianCandidate, ...]:
    candidates: list[LibrarianCandidate] = []
    for folder, skill in skills.items():
        record = records[folder]
        if record.pinned:
            continue
        try:
            if visible is not None:
                effective = visible.get(skill.name)
                if (
                    skill.name in visible.allowlist_exclusions
                    or effective.package_ref != skill.package_ref
                    or effective.path != skill.path
                ):
                    continue
            text = skill.path.read_text(encoding="utf-8")
        except KeyError, OSError, UnicodeDecodeError:
            continue
        use = usage.get(skill.name)
        candidates.append(
            LibrarianCandidate(
                name=skill.name,
                description=skill.description,
                origin=record.origin,
                created=_date(record.created_at),
                changed=_date(record.changed_at or record.created_at),
                last_used=None if use is None else _date(use.last_activated),
                uses=0 if use is None else use.count,
                skill_md_chars=len(text),
                support_files=tuple(scan_skill_resources(skill.path.parent)),
            )
        )
    return tuple(candidates)


def _attended_changes(history: Sequence[SkillRevision]) -> dict[str, str]:
    """The time of each Skill's newest file change by an attended writer."""
    changed: dict[str, str] = {}
    for revision in history:
        if revision.files and revision.kind != "baseline" and revision.attended:
            changed.setdefault(revision.package_name, revision.at)
    return changed


def _inactive(
    record: SkillRecord, use: SkillUse | None, changed_at: str | None, cutoff: datetime
) -> bool:
    """Whether aging archives ``record``: unpinned and idle since ``cutoff``.

    ``changed_at`` is the Skill's newest change by an attended writer.
    """
    if record.pinned:
        return False
    moments = [record.created_at, changed_at, None if use is None else use.last_activated]
    try:
        last_activity = max(parse_timestamp(moment) for moment in moments if moment)
    except ValueError:
        # A time that cannot be read never ages a Skill.
        return False
    return last_activity < cutoff


def _library_usage(
    usage: Sequence[SkillActivationUse],
    agent_id: str,
    receivers: Mapping[str, frozenset[str]],
    skills: Mapping[str, SkillMetadata],
) -> dict[str, SkillUse]:
    """Actual private-package use, with conservative matching for legacy records.

    New records follow their resolved package regardless of who used it. Old
    records have no package evidence, so keep the former owner/receiver rule.
    One Session counts once even when it has both old and qualified activations.
    """
    selected: dict[str, dict[int, str]] = {}
    for use in usage:
        package = use.package
        if package is not None:
            if package.source != "agent" or package.location != agent_id:
                continue
            skill = skills.get(package.name)
            if skill is None:
                continue
            name = skill.name
        else:
            name = use.name
            if use.agent_id != agent_id and use.agent_id not in receivers.get(name, frozenset()):
                continue
        sessions = selected.setdefault(name, {})
        previous = sessions.get(use.session_key)
        if previous is None or parse_timestamp(use.last_activated) > parse_timestamp(previous):
            sessions[use.session_key] = use.last_activated
    return {
        name: SkillUse(
            last_activated=max(sessions.values(), key=parse_timestamp), count=len(sessions)
        )
        for name, sessions in selected.items()
    }


def _by_run(revision: SkillRevision, run_id: str | None) -> bool:
    """Whether ``revision`` is a write of the consolidation Run ``run_id``."""
    return run_id is not None and revision.actor == "librarian" and revision.run_id == run_id


def _counts_by_run(
    homes: Mapping[str, Sequence[SkillRevision]], wanted: set[str]
) -> dict[str, tuple[int, int, int]]:
    """Count distinct Skills each consolidation Run created, changed and merged away."""
    written: dict[str, list[tuple[str, SkillRevision]]] = {run_id: [] for run_id in wanted}
    for owner, revisions in homes.items():
        for revision in revisions:
            run_id = revision.run_id
            if run_id is not None and run_id in written and _by_run(revision, run_id):
                written[run_id].append((owner, revision))
    counts = {}
    for run_id, entries in written.items():
        created = {(owner, rev.skill) for owner, rev in entries if rev.kind == "create"}
        merged = {(owner, rev.skill) for owner, rev in entries if rev.reason == "absorbed"}
        changed = {(owner, rev.skill) for owner, rev in entries} - created - merged
        counts[run_id] = (len(created), len(changed), len(merged))
    return counts


def _fingerprint(latest_revisions: Mapping[str, int]) -> str:
    """Fingerprint the candidates by name and latest revision id."""
    payload = json.dumps(sorted(latest_revisions.items()), separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _latest_revisions(
    candidates: Sequence[LibrarianCandidate],
    history: Sequence[SkillRevision],
    skills: Mapping[str, SkillMetadata],
) -> dict[str, int]:
    """Return each candidate's newest revision from a newest-first history."""
    latest: dict[str, int] = {}
    for revision in history:
        skill = skills.get(revision.package_name)
        if skill is not None:
            latest.setdefault(skill.name, revision.id)
    return {candidate.name: latest.get(candidate.name, 0) for candidate in candidates}


def _date(timestamp: str) -> str:
    """The ISO date of a timestamp, in UTC."""
    try:
        return parse_timestamp(timestamp).date().isoformat()
    except ValueError:
        return timestamp[:10]
