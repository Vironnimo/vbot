"""Replay Skill revisions into package lineages and archive records."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from core.skills._history_codec import SkillRevision


@dataclass(frozen=True)
class SkillRecord:
    """Provenance and state of one live Skill in a writable home.

    ``origin`` is who created it (``human``, ``agent``, ``reflection`` or
    ``librarian``); ``created_at`` is its first revision; ``changed_at`` and
    ``changed_by`` name its last change of package files, if any.
    """

    name: str
    origin: str
    pinned: bool
    created_at: str
    changed_at: str | None
    changed_by: str | None
    # Internal evidence for the manager. A baseline can also have an Agent
    # origin and a timestamp, but it does not prove when a Skill was created.
    recorded_creation: bool = False
    creation_session_id: str | None = None
    creation_session_generation_id: str | None = None
    archived_periods: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "pinned": self.pinned,
            "created_at": self.created_at,
            "changed_at": self.changed_at,
            "changed_by": self.changed_by,
        }


@dataclass(frozen=True)
class SkillArchiveInfo:
    """What the history knows about one archived package."""

    archive_id: str
    skill: str
    revision: int
    at: str
    actor: str
    reason: str | None
    absorbed_into: str | None
    origin: str
    created_at: str
    pinned: bool
    package_name: str
    lineage_id: int
    absorbed_into_lineage_id: int | None
    restored: bool = False


@dataclass
class _Lineage:
    id: int
    live: bool
    origin: str
    created_at: str
    pinned: bool = False
    changed_at: str | None = None
    changed_by: str | None = None
    files: dict[str, str] = field(default_factory=dict)


@dataclass
class RevisionLog:
    signature: tuple[int, int, int, int] | None
    skipped: int = 0
    revisions: list[SkillRevision] = field(default_factory=list)
    by_id: dict[int, SkillRevision] = field(default_factory=dict)
    # Byte span of each revision's line, for reading its stored texts back.
    spans: dict[int, tuple[int, int]] = field(default_factory=dict)
    lineages: dict[str, _Lineage] = field(default_factory=dict)
    archives: dict[str, SkillArchiveInfo] = field(default_factory=dict)
    archived_periods: dict[int, list[tuple[str, str]]] = field(default_factory=dict)

    def record(self, name: str, lineage: _Lineage) -> SkillRecord:
        start = self.by_id[lineage.id]
        return SkillRecord(
            name=name,
            origin=lineage.origin,
            pinned=lineage.pinned,
            created_at=lineage.created_at,
            changed_at=lineage.changed_at,
            changed_by=lineage.changed_by,
            recorded_creation=start.kind == "create",
            creation_session_generation_id=start.session_generation_id
            if start.kind == "create"
            else None,
            creation_session_id=start.session_id if start.kind == "create" else None,
            archived_periods=tuple(self.archived_periods.get(lineage.id, ())),
        )

    def advance(self, revision: SkillRevision, span: tuple[int, int]) -> None:
        """Apply one revision to the replayed state."""
        self.revisions.append(revision)
        self.by_id[revision.id] = revision
        self.spans[revision.id] = span
        package_name = revision.package_name
        lineage = self.lineages.get(package_name)
        if revision.kind in ("baseline", "create") or lineage is None:
            lineage = _Lineage(
                id=revision.id,
                live=revision.live is not False,
                origin=revision.origin or "human",
                created_at=revision.created_at or revision.at,
            )
            self.lineages[package_name] = lineage
        for record in revision.files:
            if record.after is None:
                lineage.files.pop(record.path, None)
            else:
                lineage.files[record.path] = record.after
        if revision.files and revision.kind != "baseline":
            lineage.changed_at = revision.at
            lineage.changed_by = revision.actor
        if revision.live is True:
            lineage.live = True
            archived = self.archives.get(revision.archive_id or "")
            if archived is not None:
                lineage.id = archived.lineage_id
                # A different package may have occupied this folder in between.
                self.archived_periods.setdefault(lineage.id, []).append((archived.at, revision.at))
                self.archives[archived.archive_id] = replace(archived, restored=True)
            else:
                lineage.id = revision.id
            if revision.origin is not None and revision.kind != "create":
                lineage.origin = revision.origin
                lineage.created_at = revision.created_at or lineage.created_at
        if revision.pinned is not None:
            lineage.pinned = revision.pinned
        if revision.live is False:
            if revision.archive_id is not None:
                previous_archive = self.archives.get(revision.archive_id)
                holder = self.lineages.get(
                    revision.absorbed_into_package or revision.absorbed_into or ""
                )
                if (
                    previous_archive is not None
                    and previous_archive.absorbed_into == revision.absorbed_into
                ):
                    holder_id = previous_archive.absorbed_into_lineage_id
                else:
                    holder_id = holder.id if holder is not None and holder.live else None
                self.archives[revision.archive_id] = SkillArchiveInfo(
                    archive_id=revision.archive_id,
                    skill=revision.skill,
                    revision=revision.id,
                    at=revision.at,
                    actor=revision.actor,
                    reason=revision.reason,
                    absorbed_into=revision.absorbed_into,
                    origin=lineage.origin,
                    created_at=lineage.created_at,
                    pinned=lineage.pinned,
                    package_name=package_name,
                    lineage_id=lineage.id,
                    absorbed_into_lineage_id=holder_id,
                )
            lineage.live = False
            lineage.files = {}
