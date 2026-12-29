"""Derive Run changes and per-owner undo plans from Memory and Skill revisions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, Protocol

from core.memory import (
    MemoryError,
    MemoryRevision,
    MemoryRevisionLinks,
    MemoryScope,
    MemoryWriter,
    memory_edits_by_run,
)
from core.skills import (
    SkillReference,
    SkillRevision,
)
from core.utils.errors import VBotError

LearningStore = Literal["memory", "skill"]
# A Memory change shows at most this much of its entry text.
PREVIEW_CHARACTERS = 160
_SKILL_DOCUMENT = "SKILL.md"


@dataclass(frozen=True)
class LearningChange:
    """One change a Run made, as the user sees it.

    A Memory change is the Run's net effect on one entry: ``kind`` is
    ``added``, ``replaced`` or ``removed``, ``scope`` names the Memory and
    ``text`` holds the entry's (new) text, cut to :data:`PREVIEW_CHARACTERS`.
    An entry the Run added and removed again, or changed back, is no change. A
    Skill change sums up what the Run did to one package: ``kind`` is
    ``created``, ``changed`` (its ``SKILL.md`` or both written and removed files),
    ``archived`` (``absorbed_into`` names the Skill that took over its
    instructions, ``followed`` the planned reference moves),
    ``file_written`` or ``file_removed``; ``files`` lists the changed package
    files. ``removed_files`` names those last deleted by the Run.
    ``revisions`` are the history revisions behind the change; ``undone``
    says they were taken back. Undoing a merge restores the Skill but moves
    nothing in ``followed`` back.
    """

    store: LearningStore
    kind: str
    revisions: tuple[int, ...]
    undone: bool
    scope: MemoryScope | None = None
    text: str | None = None
    skill: str | None = None
    files: tuple[str, ...] = ()
    removed_files: tuple[str, ...] = ()
    absorbed_into: str | None = None
    followed: tuple[SkillReference, ...] = ()
    project_id: str | None = None
    skill_owner_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "store": self.store,
            "kind": self.kind,
            "revisions": list(self.revisions),
            "undone": self.undone,
        }
        if self.store == "memory":
            data["scope"] = self.scope
            data["text"] = self.text
            if self.project_id is not None:
                data["project_id"] = self.project_id
        else:
            data["skill"] = self.skill
            data["files"] = list(self.files)
            if self.removed_files:
                data["removed_files"] = list(self.removed_files)
            if self.skill_owner_id is not None:
                data["skill_owner_id"] = self.skill_owner_id
            if self.absorbed_into is not None:
                data["absorbed_into"] = self.absorbed_into
            if self.followed:
                data["followed"] = [reference.to_dict() for reference in self.followed]
        return data


@dataclass(frozen=True)
class LearningSummary:
    """Counts of one Run's changes: Memory entries, distinct Skills, all undone."""

    memory: int
    skills: int
    undone: bool

    def to_dict(self) -> dict[str, Any]:
        return {"memory": self.memory, "skills": self.skills, "undone": self.undone}


@dataclass(frozen=True)
class RunLearningChanges:
    """Every Memory and Skill change of one Run, Memory first, in history order."""

    agent_id: str
    run_id: str
    changes: tuple[LearningChange, ...]

    @property
    def summary(self) -> LearningSummary:
        return LearningSummary(
            memory=sum(1 for change in self.changes if change.store == "memory"),
            skills=sum(1 for change in self.changes if change.store == "skill"),
            undone=bool(self.changes) and all(change.undone for change in self.changes),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "run_id": self.run_id,
            "summary": self.summary.to_dict(),
            "changes": [change.to_dict() for change in self.changes],
        }


class LearningError(VBotError):
    """A Run's changes cannot be read or undone."""


class LearningUndoError(LearningError):
    """The undo was refused before anything changed."""


class _Revision(Protocol):
    """What both histories' revisions share."""

    @property
    def id(self) -> int: ...

    @property
    def kind(self) -> str: ...

    @property
    def run_id(self) -> str | None: ...

    @property
    def reverts(self) -> tuple[int, ...]: ...


@dataclass(frozen=True)
class _Histories:
    """Personal and shared histories read under the Agent and Project guards."""

    memory: list[MemoryRevision]
    skills: Mapping[str, tuple[Path, list[SkillRevision]]]
    projects: Mapping[str, tuple[Path, list[MemoryRevision]]]

    @cached_property
    def memory_links(self) -> dict[str | None, MemoryRevisionLinks]:
        homes: dict[str | None, MemoryRevisionLinks] = {None: MemoryRevisionLinks(self.memory)}
        homes.update({key: MemoryRevisionLinks(rows) for key, (_, rows) in self.projects.items()})
        return homes

    def check_memory_lineages(
        self, agent_id: str, run_ids: set[str], *, partial: bool = False
    ) -> set[str]:
        """Check all participating owners before writes. Batch reads can omit unsafe Runs."""
        valid = run_ids.copy()
        for project_id, links in self.memory_links.items():
            if not links.duplicates:
                continue
            for row in links.rows:
                if (
                    row.kind != "edit"
                    or row.run_id is None
                    or row.run_id not in valid
                    or project_id is not None
                    and row.agent_id != agent_id
                ):
                    continue
                try:
                    links.require([row])
                except MemoryError as error:
                    if partial:
                        valid.remove(row.run_id)
                    else:
                        owner = (
                            f"Project '{project_id}'"
                            if project_id is not None
                            else f"Agent '{agent_id}'"
                        )
                        raise LearningError(f"{owner}: {error}") from error
        return valid

    def changes(self, agent_id: str, run_id: str) -> RunLearningChanges:
        return self.changes_for_runs(agent_id, {run_id})[run_id]

    def changes_for_runs(self, agent_id: str, wanted: set[str]) -> dict[str, RunLearningChanges]:
        changes: dict[str, list[LearningChange]] = {run_id: [] for run_id in wanted}
        for project_id, links in self.memory_links.items():
            by_run = memory_edits_by_run(
                links.rows,
                wanted,
                agent_id=agent_id if project_id is not None else None,
                links=links,
            )
            if not by_run:
                continue
            # Reverts can belong to another Run, so resolve them over the whole home.
            undone = links.undone
            for run_id, edits in by_run.items():
                for entry in edits:
                    changes[run_id].append(
                        LearningChange(
                            store="memory",
                            kind=entry.kind,
                            revisions=tuple(entry.revisions),
                            undone=all(revision in undone for revision in entry.revisions),
                            scope=entry.scope,
                            text=_preview(entry.shown),
                            project_id=project_id,
                        )
                    )
        for owner_id, (_, history) in self.skills.items():
            skill_runs = _skill_revisions(history, wanted)
            if not skill_runs:
                continue
            undone = undone_revision_ids(history)
            for (run_id, _), writes in skill_runs.items():
                changes[run_id].append(
                    replace(
                        _skill_change(writes, undone),
                        skill_owner_id=owner_id if owner_id != agent_id else None,
                    )
                )
        return {
            run_id: RunLearningChanges(agent_id, run_id, tuple(entries))
            for run_id, entries in changes.items()
        }

    def pending_memory(self, run_id: str) -> list[int]:
        """Return the Run's personal Memory revisions not undone yet, oldest first.

        Memory revisions whose changes cancel out within the Run have nothing to
        take back and are left out.
        """
        links = self.memory_links[None]
        memory_undone = links.undone
        memory = {
            revision
            for entry in memory_edits_by_run(self.memory, {run_id}, links=links).get(run_id, ())
            for revision in entry.revisions
            if revision not in memory_undone
        }
        return sorted(memory)

    def memory_undos(self, agent_id: str, run_id: str, workspace: Path) -> list[_MemoryUndo]:
        personal = self.pending_memory(run_id)
        plans = (
            [_MemoryUndo(None, workspace, personal, self.memory_links[None].related_ids(run_id))]
            if personal
            else []
        )
        for project_id, (anchor, revisions) in self.projects.items():
            links = self.memory_links[project_id]
            undone = links.undone
            pending = sorted(
                {
                    revision
                    for entry in memory_edits_by_run(
                        revisions, {run_id}, agent_id=agent_id, links=links
                    ).get(run_id, ())
                    for revision in entry.revisions
                    if revision not in undone
                }
            )
            if pending:
                plans.append(
                    _MemoryUndo(
                        project_id,
                        anchor,
                        pending,
                        links.related_ids(run_id, agent_id=agent_id),
                    )
                )
        return plans

    def skill_undos(
        self,
        run_id: str,
        extra: Mapping[str, Sequence[int]],
        *,
        expected_reflection_skills: str | None,
    ) -> list[_SkillUndo]:
        missing = set(extra).difference(self.skills)
        if missing:
            owners = ", ".join(sorted(missing))
            raise LearningUndoError(
                f"Nothing was undone: the Skill owners are unavailable: {owners}."
            )
        plans = []
        reflection: list[tuple[str, SkillRevision]] = []
        for owner_id, (home, history) in self.skills.items():
            undone = undone_revision_ids(history)
            writes = [r for r in history if r.run_id == run_id and r.kind != "revert"]
            if expected_reflection_skills is not None:
                if any(r.actor != "reflection" for r in writes):
                    raise LearningUndoError("Only a Reflection's Skill changes can be undone here.")
                reflection.extend((owner_id, r) for r in writes if r.id not in undone)
            named = set(extra.get(owner_id, ())) | {r.id for r in writes}
            pending = sorted(named - undone)
            if pending:
                plans.append(
                    _SkillUndo(
                        owner_id, home, pending, _lineage(history, run_id, revision_ids=named)
                    )
                )
        if expected_reflection_skills is not None and (
            extra
            or not reflection
            or reflection_skill_version(reflection) != expected_reflection_skills
        ):
            raise LearningUndoError(
                "The Reflection no longer matches this selection. Refresh Skills and try again."
            )
        return plans


def reflection_skill_version(writes: Iterable[tuple[str, SkillRevision]]) -> str:
    """Bind the Skill manager's undo to the whole set of still-effective writes it showed."""
    identities = sorted(
        (owner, r.id, r.at, r.run_id, r.package_name, r.kind, r.subject_created_at)
        for owner, r in writes
    )
    return hashlib.sha256(json.dumps(identities).encode()).hexdigest()


def skill_lineages(
    revisions: Sequence[SkillRevision],
) -> tuple[dict[int, int], dict[str, int]]:
    """Keep package identity across restores, even if a folder was reused in between."""
    live: dict[str, int] = {}
    archives: dict[str, int] = {}
    lineage: dict[int, int] = {}
    for row in revisions:
        folder = row.package_name
        if row.kind in ("create", "baseline"):
            live[folder] = row.id
        elif row.live is True:
            live[folder] = archives.get(row.archive_id or "", row.id)
        lineage[row.id] = live.setdefault(folder, row.id)
        if row.live is False:
            if row.archive_id:
                archives[row.archive_id] = lineage[row.id]
            del live[folder]
    return lineage, live


def _skill_revisions(
    history: Sequence[SkillRevision], wanted: set[str]
) -> dict[tuple[str, int], list[SkillRevision]]:
    by_package: dict[tuple[str, int], list[SkillRevision]] = {}
    lineage, _ = skill_lineages(history)
    for revision in history:
        run_id = revision.run_id
        if run_id is not None and run_id in wanted and revision.kind != "revert":
            by_package.setdefault((run_id, lineage[revision.id]), []).append(revision)
    return by_package


@dataclass(frozen=True)
class _SkillUndo:
    owner_id: str
    home: Path
    revisions: list[int]
    related: set[int]


@dataclass(frozen=True)
class _MemoryUndo:
    project_id: str | None
    workspace: Path
    revisions: list[int]
    related: set[int]

    def writer(self, agent_id: str, actor: str) -> MemoryWriter:
        return MemoryWriter(agent_id=agent_id, actor=actor, project_id=self.project_id)


def undone_revision_ids(revisions: Sequence[_Revision]) -> set[int]:
    """Return the ids of revisions a ``revert`` took back that is itself not undone.

    A revert always comes after what it takes back, so walking newest first
    decides every revert before the revisions it names.
    """
    reverted_by: dict[int, list[int]] = {}
    for revision in revisions:
        for target in revision.reverts:
            reverted_by.setdefault(target, []).append(revision.id)
    undone: set[int] = set()
    for revision in sorted(revisions, key=lambda item: item.id, reverse=True):
        if any(reverter not in undone for reverter in reverted_by.get(revision.id, ())):
            undone.add(revision.id)
    return undone


def _lineage(
    revisions: Sequence[_Revision],
    run_id: str,
    *,
    agent_id: str | None = None,
    revision_ids: Iterable[int] = (),
) -> set[int]:
    """Return the Run's revisions and every revert chain that started from one of them.

    An earlier undo (or the restore of a failed one) left those reverts; they
    belong to the Run's own change and never block undoing it again.
    """
    lineage = set(revision_ids) | {
        revision.id
        for revision in revisions
        if revision.run_id == run_id
        and (agent_id is None or getattr(revision, "agent_id", None) == agent_id)
    }
    for revision in revisions:
        if any(target in lineage for target in revision.reverts):
            lineage.add(revision.id)
    return lineage


def _skill_change(revisions: Sequence[SkillRevision], undone: set[int]) -> LearningChange:
    final = {record.path: record.change for revision in revisions for record in revision.files}
    files = tuple(final)
    removed = tuple(path for path, action in final.items() if action == "deleted")
    last = revisions[-1]
    absorbed_into = None
    followed: tuple[SkillReference, ...] = ()
    if last.live is False:
        kind = "archived"
        absorbed_into = last.absorbed_into
        followed = last.followed
        files = ()
        removed = ()
    elif any(revision.kind == "create" for revision in revisions):
        kind = "created"
    elif _SKILL_DOCUMENT in files or 0 < len(removed) < len(files):
        kind = "changed"
    elif not removed:
        kind = "file_written"
    else:
        kind = "file_removed"
    return LearningChange(
        store="skill",
        kind=kind,
        revisions=tuple(revision.id for revision in revisions),
        undone=all(revision.id in undone for revision in revisions),
        skill=last.skill,
        files=files,
        removed_files=removed,
        absorbed_into=absorbed_into,
        followed=followed,
    )


def _preview(text: str) -> str:
    if len(text) <= PREVIEW_CHARACTERS:
        return text
    return text[: PREVIEW_CHARACTERS - 1].rstrip() + "…"
