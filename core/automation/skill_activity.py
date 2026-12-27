"""Recent Skill History grouped by the learning operations that can undo it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from heapq import nlargest
from pathlib import Path
from typing import Any

from core.agents import AgentStore
from core.automation._librarian_history import _aging_archive, _verified_pass_counts
from core.automation._librarian_state import LibrarianPass
from core.automation.learning import reflection_skill_version, undone_revision_ids
from core.automation.librarian import LibrarianService
from core.skills import SkillAuthoringError, SkillAuthoringService, SkillRevision
from core.skills.authoring import skill_owner_roster

_GROUP_LIMIT = 20
_GLOBAL = ""  # An Agent id is never empty.


@dataclass(frozen=True)
class _Change:
    owner: str
    revision: SkillRevision
    current: bool
    archived: bool
    undone: bool

    @property
    def order(self) -> tuple[str, int, str]:
        return self.revision.at, self.revision.id, self.owner

    def to_dict(
        self, *, grouped: bool, allow_action: bool, incarnation: str | None
    ) -> dict[str, Any]:
        revision = self.revision
        action = None
        if allow_action and not self.undone:
            if self.archived:
                # Group undo follows revert chains, including partial undo.
                # A standalone Restore would instead block the group's undo.
                action = "restore" if not grouped and revision.kind == "archive" else "revert"
            elif self.current and revision.live is not False:
                action = "revert"
        # A revision number alone could target the same number in a new
        # Agent's home. Never stamp a legacy Agent during an activity read.
        if self.owner and action == "revert" and not incarnation:
            action = None
        result = {
            **revision.to_dict(),
            "scope": f"agent:{self.owner}" if self.owner else "global",
            "package": revision.package_name,
            "current": self.current,
            "undone": self.undone,
            "action": action,
        }
        if incarnation:
            result["expected_incarnation"] = incarnation
        return result


def _changes(owner: str, revisions: list[SkillRevision], archived: set[str]) -> list[_Change]:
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
    undone = undone_revision_ids(revisions)
    return [
        _Change(
            owner,
            row,
            current=live.get(row.package_name) == lineage[row.id],
            archived=row.live is False and row.archive_id in archived,
            undone=row.id in undone,
        )
        for row in revisions
        if row.kind != "baseline"
    ]


def _subject(changes: list[_Change], incarnations: dict[str, str | None]) -> str | None:
    """A shared Skill's owner can differ from the Agent that changed it."""
    stamps = {row.revision.subject_created_at for row in changes if row.revision.subject_created_at}
    if stamps:
        matches = [owner for owner, stamp in incarnations.items() if stamp in stamps]
        return matches[0] if len(stamps) == len(matches) == 1 else None
    # Learning accepts an unstamped legacy Run contained in one home.
    owners = {item.owner for item in changes}
    if len(owners) == 1 and changes[0].revision.actor == "reflection":
        return changes[0].owner or None
    return None


def recent_skill_activity(
    *,
    agents: AgentStore,
    authoring: SkillAuthoringService,
    global_root: Path,
    agent_root: Callable[[str], Path],
    librarian: LibrarianService,
    run_active: Callable[[str], bool],
) -> dict[str, Any]:
    """Read settled revisions once per writable home. Limit groups, never their members."""
    passes: dict[str, tuple[str, LibrarianPass]] = {}
    by_run: dict[str, str] = {}
    by_archive: dict[tuple[str, int], str] = {}
    with agents.lifecycle_guard(), authoring.exclusive():
        roster = skill_owner_roster(agents, include_builtins=False)
        incarnations = {agent.id: agent.incarnation for agent in roster.agents}
        running: dict[str, str] = {}
        for owner in incarnations:
            records, running_since = librarian.recorded_passes(owner)
            if running_since:
                running[owner] = running_since
            for record in records:
                key = f"pass:{owner}:{record.started_at}"
                passes[key] = (owner, record)
                if record.run_id:
                    by_run[record.run_id] = key
                for revision in record.archived_revisions:
                    by_archive[owner, revision] = key
        histories = {}
        archives = {}
        incomplete_homes: set[str] = set()
        for owner in (_GLOBAL, *incarnations):
            root = agent_root(owner) if owner else global_root
            try:
                revisions, skipped = authoring.recorded_history(root)
            except SkillAuthoringError:
                incomplete_homes.add(owner)
                continue
            if skipped:
                incomplete_homes.add(owner)
            archives[owner] = (
                authoring.recoverable_archive_ids(root)
                if any(row.archive_id for row in revisions)
                else set()
            )
            histories[owner] = revisions

    # A cleanly truncated log can still parse without skipped lines. Use the
    # same evidence as Librarian status and Undo, without reopening any home.
    complete = (
        roster.complete
        and not incomplete_homes
        and all(
            counts is not None for counts in _verified_pass_counts(list(passes.values()), histories)
        )
    )
    groups: dict[str, list[_Change]] = {}
    for owner, revisions in histories.items():
        for item in _changes(owner, revisions, archives[owner]):
            row = item.revision
            key = f"revision:{owner}:{row.id}"
            if _aging_archive(row):
                key = by_archive.get((owner, row.id), key)
            elif row.actor == "librarian" and row.run_id:
                key = by_run.get(row.run_id, key)
            elif row.actor == "reflection" and row.run_id and row.kind != "revert":
                key = f"reflection:{row.run_id}"
            groups.setdefault(key, []).append(item)

    recent = nlargest(
        _GROUP_LIMIT, groups, key=lambda group: max(item.order for item in groups[group])
    )
    # The Librarian overview has its own time line. A busy home must not
    # displace the Undo state of a pass still shown there.
    pass_states = {}
    for key, (owner, record) in passes.items():
        if key not in groups:
            continue
        remaining = [item for item in groups[key] if not item.undone]
        pass_states[key] = {
            "agent_id": owner,
            "started_at": record.started_at,
            "undone": complete and not remaining,
            "can_undo": complete and owner not in running and _can_undo(remaining),
        }

    result = []
    for key in recent:
        changes = sorted(groups[key], key=lambda item: item.order, reverse=True)
        latest = changes[0].revision
        group: dict[str, Any] = {
            "key": key,
            "kind": "single",
            "agent_id": _subject(changes, incarnations),
            "at": latest.at,
            "run_id": latest.run_id,
            "started_at": None,
            "can_undo": False,
        }
        active = latest.run_id is not None and run_active(latest.run_id)
        if key in passes:
            owner, record = passes[key]
            active = running.get(owner) == record.started_at
            group.update(pass_states[key], kind="librarian", run_id=record.run_id)
        elif key.startswith("reflection:"):
            remaining = [item for item in changes if not item.undone]
            group.update(
                kind="reflection",
                undone=complete and not remaining,
                can_undo=complete
                and not active
                and bool(incarnations.get(group["agent_id"]))
                and _can_undo(remaining),
                expected=reflection_skill_version(
                    (item.owner, item.revision) for item in remaining
                ),
            )
        elif (
            latest.actor == "librarian"
            and changes[0].owner in running
            and latest.at >= running[changes[0].owner]
        ):
            # Aging can publish an archive just before the progress record lands.
            active = True
        group["active"] = active
        grouped = group["kind"] != "single"
        group["changes"] = [
            item.to_dict(
                grouped=grouped,
                allow_action=not active and item.owner not in incomplete_homes,
                incarnation=incarnations.get(item.owner),
            )
            for item in changes
        ]
        result.append(group)
    return {
        "groups": result,
        "passes": list(pass_states.values()),
        "history_incomplete": not complete,
    }


def _can_undo(remaining: list[_Change]) -> bool:
    """Leave later edits to the conflict checks, but never offer a purged archive."""
    return bool(remaining) and all(
        item.revision.live is not False or item.archived for item in remaining
    )
