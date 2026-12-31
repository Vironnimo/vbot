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

from core.automation._learning_history import skill_lineages
from core.prompts.briefs import LibrarianCandidate
from core.runs import RunKind
from core.skills import (
    SkillAuthoringError,
    SkillAuthoringService,
    SkillMetadata,
    SkillRecord,
    SkillRegistry,
    SkillWriter,
)
from core.skills.authoring import is_revertible_name
from core.skills.skill_validator import SKILL_NAME_TRIGGER_PATTERN
from core.skills.skills import scan_skill_resources
from core.statistics.skills import SkillActivationUse, SkillUse
from core.utils.logging import get_logger
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    from core.automation.librarian import LibrarianService
    from core.skills import SkillRevision


_LOGGER = get_logger("automation.librarian")

_LIBRARIAN_WRITER = SkillWriter(actor="librarian", run_kind=RunKind.LIBRARIAN.value)


# A history limit that reads every revision of a home.
_ALL_REVISIONS = 1_000_000


@dataclass(frozen=True)
class _Library:
    """One Agent's Skill library after aging, as consolidation sees it."""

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


def _recent_changes(history: Sequence[SkillRevision], cutoff: datetime) -> set[str]:
    """Keep every current package with an attended change inside the window."""
    # Revision order can differ from wall-clock order after a clock correction.
    # Follow restores without attributing a retired package's edits to a namesake.
    lineage, live = skill_lineages(history[::-1])
    recent = set()
    for revision in history:
        folder = revision.package_name
        if (
            folder in recent
            or lineage[revision.id] != live.get(folder)
            or not revision.files
            or revision.kind == "baseline"
            or not revision.attended
        ):
            continue
        try:
            if parse_timestamp(revision.at) < cutoff:
                continue
        except ValueError:
            pass  # An unreadable timestamp cannot prove inactivity.
        recent.add(folder)
    return recent


def _inactive(record: SkillRecord, use: SkillUse | None, cutoff: datetime) -> bool:
    """Check pin, creation and last use after excluding recently edited packages."""
    if record.pinned:
        return False
    try:
        return parse_timestamp(record.created_at) < cutoff and (
            use is None or parse_timestamp(use.last_activated) < cutoff
        )
    except ValueError:
        return False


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
    homes: Mapping[str, Sequence[SkillRevision]], wanted: set[str], *, by_name: bool = False
) -> dict[str, tuple[int, int, int]]:
    """Count distinct Skills each consolidation Run created, changed and merged away."""
    written: dict[str, list[tuple[tuple[str, int | str], SkillRevision]]] = {
        run_id: [] for run_id in wanted
    }
    for owner, revisions in homes.items():
        lineage = {} if by_name else skill_lineages(revisions)[0]
        for revision in revisions:
            run_id = revision.run_id
            if run_id is not None and run_id in written and _by_run(revision, run_id):
                key = owner, revision.skill if by_name else lineage[revision.id]
                written[run_id].append((key, revision))
    counts = {}
    for run_id, entries in written.items():
        created = {key for key, rev in entries if rev.kind == "create"}
        merged = {key for key, rev in entries if rev.reason == "absorbed"}
        changed = {key for key, rev in entries} - created - merged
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


def _scheduled_skills(
    owner: LibrarianService,
    agent_id: str,
    skills: Mapping[str, SkillMetadata],
    receivers: Mapping[str, frozenset[str]],
    scheduled: Mapping[str, frozenset[str]],
) -> set[str]:
    """Keep owner triggers and shared packages selected by a receiver's trigger."""
    protected = set(scheduled[agent_id])
    by_name = {skill.name: skill for skill in skills.values()}
    for target, triggers in scheduled.items():
        if target == agent_id:
            continue
        names = {name for name in triggers if name in by_name and target in receivers.get(name, ())}
        if not names:
            continue
        receiver = owner._runtime.agents.get(target)
        registry = owner._runtime.skills_for(None, target)
        for name in names:
            if not registry.is_allowed(name, receiver.allowed_skills):
                continue
            selected = registry.get(name)
            if (
                selected.package_ref == by_name[name].package_ref
                and selected.path == by_name[name].path
            ):
                protected.add(name)
    return protected


def _age_library(
    owner: LibrarianService,
    agent_id: str,
    activations: Sequence[SkillActivationUse],
    receivers: Mapping[str, frozenset[str]],
    scheduled: Mapping[str, frozenset[str]],
    cutoff: datetime,
    *,
    agent_created_at: str,
    archived: list[int | None],
) -> _Library:
    """Archive the inactive Skills, then describe what consolidation may change."""
    # Holding off other Skill writes keeps the activity read below true for
    # the archives: a person's change lands before it, which keeps the
    # Skill, or after the archive, never unseen in between.
    with owner._runtime.agents.lifecycle_guard(), owner._authoring.exclusive():
        owner._require_original_agent(agent_id, agent_created_at)
        root = owner._skills_dir(agent_id)
        if not root.is_dir():
            return _Library((), _fingerprint({}))
        history = owner._authoring.history(root, limit=_ALL_REVISIONS)
        records = owner._authoring.records(root)
        skills = _library_skills(root, records, agent_id)
        protected = _scheduled_skills(owner, agent_id, skills, receivers, scheduled)
        usage = _library_usage(activations, agent_id, receivers, skills)
        recent = _recent_changes(history, cutoff)
        visible = owner._runtime.skills_for(None, agent_id)
        before = _candidates(skills, records, usage, visible)
        before_revisions = _latest_revisions(before, history, skills)
        for folder, skill in skills.items():
            name = skill.name
            if name in protected:
                continue
            if folder in recent or not _inactive(records[folder], usage.get(name), cutoff):
                continue
            try:
                result = owner._authoring.delete(
                    root, name, writer=_LIBRARIAN_WRITER, reason="inactive"
                )
            except (SkillAuthoringError, OSError) as error:
                # One Skill that cannot move never stops the rest of the pass.
                _LOGGER.warning(
                    "Librarian kept an inactive Skill (agent=%s skill=%s): %s",
                    agent_id,
                    name,
                    error,
                )
                continue
            archived.append(result.revision)
        history = owner._authoring.history(root, limit=_ALL_REVISIONS)
        records = owner._authoring.records(root)
        skills = _library_skills(root, records, agent_id)
        candidates = _candidates(skills, records, usage, visible)
        latest = _latest_revisions(candidates, history, skills)
        # Removing already-reviewed candidates creates no new instructions
        # to consolidate. An outside edit to a retained candidate still does.
        only_aged = bool(archived) and latest == {
            name: revision for name, revision in before_revisions.items() if name in latest
        }
        return _Library(
            candidates,
            _fingerprint(latest),
            max((revision.id for revision in history), default=0),
            _fingerprint(before_revisions) if only_aged else None,
        )


def _fingerprint_now(
    owner: LibrarianService,
    agent_id: str,
    latest_revision: int,
    run_id: str | None,
    *,
    agent_created_at: str,
) -> str | None:
    """Fingerprint the result only if no outside writer changed the library.

    A concurrent change may never have reached the Librarian. Leave the
    fingerprint unset in that case so the next pass reviews it.
    """
    with owner._runtime.agents.lifecycle_guard(), owner._authoring.exclusive():
        owner._require_original_agent(agent_id, agent_created_at)
        root = owner._skills_dir(agent_id)
        if not root.is_dir():
            return _fingerprint({})
        history = owner._authoring.history(root, limit=_ALL_REVISIONS)
        if any(
            revision.id > latest_revision and not _by_run(revision, run_id) for revision in history
        ):
            return None
        records = owner._authoring.records(root)
        skills = _library_skills(root, records, agent_id)
        candidates = _candidates(skills, records, {}, owner._runtime.skills_for(None, agent_id))
        return _fingerprint(_latest_revisions(candidates, history, skills))
