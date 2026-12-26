"""Replay Memory edits by occurrence for Run summaries and undo conflicts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from core.memory._revision_links import MemoryRevisionLinks

if TYPE_CHECKING:
    from core.memory.memory import MemoryScope


from core.memory._revision_changes import _apply_values, _diff_values, _position, diff_entries
from core.memory._revision_codec import MemoryChange, MemoryRevision


@dataclass(frozen=True)
class MemoryRevertConflict:
    """A change that cannot be taken back because a later change built on it.

    ``text`` is the entry text of the change; ``later`` lists the revisions
    that changed it since. ``missing`` says the revert needs that text but no
    entry reads it anymore; a strict revert also refuses a change whose text a
    later revision touched while the entry still reads it.
    """

    revision: int
    change: MemoryChange
    text: str
    later: tuple[int, ...]
    missing: bool = True


def later_touches(
    targets: Sequence[MemoryRevision],
    revisions: Sequence[MemoryRevision],
    *,
    exempt_positions: Collection[int],
) -> list[MemoryRevertConflict]:
    """Return a conflict for each change of *targets* a later revision touched.

    A later revision of the same scope touches a change when it adds, removes or
    replaces an entry whose text is the change's text (for a removal, the
    removed text), whether or not the change could still be taken back.
    Revisions in *exempt* never touch. Conflicts follow *targets* order.
    """
    conflicts: list[MemoryRevertConflict] = []
    for target in targets:
        for change in target.changes:
            later = tuple(
                revision.id
                for revision in revisions
                if revision.position > target.position
                and revision.scope == target.scope
                and revision.position not in exempt_positions
                and any(
                    item.text == change.text or item.previous == change.text
                    for item in revision.changes
                )
            )
            if later:
                conflicts.append(
                    MemoryRevertConflict(target.id, change, change.text, later, missing=False)
                )
    return conflicts


@dataclass(frozen=True)
class _TrackedEntry:
    text: str
    first_text: str
    identity: object = field(default_factory=object)


@dataclass(frozen=True)
class _RevisionEntries:
    revision_id: int
    before: tuple[_TrackedEntry, ...]
    after: tuple[_TrackedEntry, ...]


def _apply_tracked_changes(
    before: Sequence[_TrackedEntry], changes: Sequence[MemoryChange]
) -> list[_TrackedEntry]:
    """Replay positions while retaining each surviving occurrence's identity."""
    entries = list(before)
    _apply_values(
        entries,
        changes,
        texts=lambda values: [entry.text for entry in values],
        store=lambda old, text: replace(old, text=text) if old else _TrackedEntry(text, text),
    )
    return entries


def _replay_tracked_entries(
    links: MemoryRevisionLinks,
) -> tuple[dict[MemoryScope, list[_TrackedEntry]], dict[int, _RevisionEntries]]:
    """Derive occurrence identities, including restores recorded by earlier reverts.

    Nothing new is persisted: a revert's targets tell us which original entries
    it restored. A damaged/incomplete history or an old incorrect revert keeps
    its recorded state instead of inventing provenance that does not match it.
    """
    states: dict[MemoryScope, list[_TrackedEntry]] = {}
    snapshots: dict[int, _RevisionEntries] = {}
    for revision in links.rows:
        before = states.get(revision.scope, [])
        changes = revision.changes
        if revision.entries is not None:
            changes = diff_entries([entry.text for entry in before], revision.entries)
        after = _apply_tracked_changes(before, changes)
        targets = links.parents.get(revision.position)
        if targets is not None:
            restored = list(before)
            conflicts: list[MemoryRevertConflict] = []
            for target in sorted(targets, key=lambda item: item.position, reverse=True):
                conflicts.extend(_revert_entries(restored, target, snapshots))
            if not conflicts and [entry.text for entry in restored] == [
                entry.text for entry in after
            ]:
                after = restored
        snapshots[revision.position] = _RevisionEntries(revision.id, tuple(before), tuple(after))
        states[revision.scope] = after
    return states, snapshots


@dataclass
class MemoryRunEdit:
    """The resulting change to one Memory entry across consecutive edits of a Run."""

    scope: MemoryScope
    original: str | None
    text: str | None
    revisions: list[int]

    @property
    def kind(self) -> str:
        if self.original == self.text:
            return ""
        if self.original is None:
            return "added"
        return "removed" if self.text is None else "replaced"

    @property
    def shown(self) -> str:
        return self.text if self.text is not None else self.original or ""


def memory_edits_by_run(
    revisions: Sequence[MemoryRevision],
    wanted: Collection[str],
    *,
    agent_id: str | None = None,
    links: MemoryRevisionLinks | None = None,
) -> dict[str, list[MemoryRunEdit]]:
    """Group recorded edits by Run and entry occurrence, in first-edit order.

    Another writer touching the occurrence breaks the chain. A removal and a
    re-addition with the same text can cancel within a Run when nothing else
    touched that text in between.
    """
    runs = {
        revision.position: revision.run_id
        for revision in revisions
        if revision.kind == "edit"
        and revision.run_id is not None
        and revision.run_id in wanted
        and (agent_id is None or revision.agent_id == agent_id)
    }
    if not runs:
        return {}
    _, snapshots = _replay_tracked_entries(links or MemoryRevisionLinks(revisions))
    edits: dict[str, list[MemoryRunEdit]] = {}
    active: dict[object, tuple[str, MemoryRunEdit]] = {}
    removed: dict[tuple[MemoryScope, str], list[tuple[str, MemoryRunEdit]]] = {}
    for revision in revisions:
        run_id = runs.get(revision.position)
        scope = revision.scope
        snapshot = snapshots[revision.position]
        before = {entry.identity: entry.text for entry in snapshot.before}
        after = {entry.identity: entry.text for entry in snapshot.after}
        for identity in dict.fromkeys((*before, *after)):
            previous, current = before.get(identity), after.get(identity)
            if previous == current:
                continue
            continuation = active.pop(identity, None)
            for text in (previous, current):
                if text is not None:
                    pending = removed.get((scope, text))
                    if pending and pending[-1][0] != run_id:
                        del removed[scope, text]
            if run_id is None:
                continue
            if previous is None and current is not None:
                matching = removed.get((scope, current))
                if matching:
                    continuation = matching.pop()
            if continuation is not None and continuation[0] == run_id:
                edit = continuation[1]
                edit.text = current
                if edit.revisions[-1] != revision.id:
                    edit.revisions.append(revision.id)
            else:
                edit = MemoryRunEdit(scope, previous, current, [revision.id])
                edits.setdefault(run_id, []).append(edit)
            if current is not None:
                active[identity] = (run_id, edit)
            elif edit.original is not None:
                removed.setdefault((scope, edit.original), []).append((run_id, edit))
    return {run_id: [edit for edit in items if edit.kind] for run_id, items in edits.items()}


def _revert_entries(
    entries: list[_TrackedEntry],
    target: MemoryRevision,
    snapshots: dict[int, _RevisionEntries],
) -> list[MemoryRevertConflict]:
    """Undo one revision against current occurrences, preserving unrelated edits."""
    conflicts: list[MemoryRevertConflict] = []
    snapshot = snapshots[target.position]
    # A recorded revert's text-only diff may describe a different moved copy
    # than its semantic undo restored. Its reconstructed identities resolve
    # that ambiguity when this revert is itself taken back.
    changes = (
        _diff_values(snapshot.before, snapshot.after, lambda entry: entry.text)
        if target.kind == "revert"
        else target.changes
    )
    removals = [change for change in changes if change.op == "removed"]
    additions = sorted(
        (change for change in changes if change.op == "added"),
        key=lambda change: change.index,
    )
    before_text = [entry.text for entry in snapshot.before]
    after_text = [entry.text for entry in snapshot.after]
    positions = {entry.identity: index for index, entry in enumerate(entries)}
    undo: dict[int, _TrackedEntry | None] = {}
    for change in changes:
        if change.op == "removed":
            continue
        after_index = change.index
        previous: _TrackedEntry | None = None
        if change.op == "replaced":
            # Replacement positions refer to the state before this revision.
            after_index -= sum(item.index < change.index for item in removals)
            for added in additions:
                if added.index <= after_index:
                    after_index += 1
            before_index = _position(before_text, change.previous, change.index)
            if before_index is not None:
                previous = snapshot.before[before_index]
        resolved_after = _position(after_text, change.text, after_index)
        expected = snapshot.after[resolved_after] if resolved_after is not None else None
        position = positions.get(expected.identity) if expected is not None else None
        if (
            position is None
            or entries[position].text != change.text
            or (change.op == "replaced" and previous is None)
        ):
            later = _later_changes(snapshots, target.position, expected)
            if change.op == "replaced" or later.replaced:
                conflicts.append(MemoryRevertConflict(target.id, change, change.text, later.ids))
            continue
        if position in undo:
            # An incomplete or damaged revision can resolve two changes to
            # one occurrence. Popping it twice would remove its neighbor.
            conflicts.append(MemoryRevertConflict(target.id, change, change.text, ()))
            continue
        undo[position] = previous
    # Resolve occurrences before changing the list. A move removes its added
    # occurrence before restoring the original one, even when texts are equal.
    for position, previous in sorted(undo.items(), reverse=True):
        if previous is None:
            entries.pop(position)
        else:
            entries[position] = previous
    original = Counter(before_text)
    # A fact explicitly added back can satisfy a removal. An original neighbor
    # that later acquired its text is still a distinct surviving occurrence.
    original_text = {entry.identity: entry.text for entry in snapshot.before}
    remaining = Counter(
        entry.text
        for entry in entries
        if original_text.get(entry.identity, entry.first_text) == entry.text
    )
    for change in sorted(removals, key=lambda change: change.index):
        if remaining[change.text] >= original[change.text]:
            continue
        before_index = _position(before_text, change.text, change.index)
        if before_index is None:
            continue
        positions = {entry.identity: index for index, entry in enumerate(entries)}
        if snapshot.before[before_index].identity in positions:
            # This removal was already undone. A later replacement of that
            # restored occurrence must not be duplicated or overwritten.
            continue
        following = next(
            (
                positions[entry.identity]
                for entry in snapshot.before[before_index + 1 :]
                if entry.identity in positions
            ),
            None,
        )
        preceding = next(
            (
                positions[entry.identity]
                for entry in reversed(snapshot.before[:before_index])
                if entry.identity in positions
            ),
            None,
        )
        position = (
            following
            if following is not None
            else preceding + 1
            if preceding is not None
            else min(max(change.index, 0), len(entries))
        )
        entries.insert(position, snapshot.before[before_index])
        remaining[change.text] += 1
    return conflicts


def revert_revisions(
    states: dict[MemoryScope, list[str]],
    targets: Sequence[MemoryRevision],
    links: MemoryRevisionLinks,
) -> tuple[dict[MemoryScope, list[str]], list[MemoryRevertConflict]]:
    """Take the *targets* back from the current *states*, newest first.

    Added occurrences disappear, removed occurrences return beside their
    surviving neighbors and replacements regain their previous entries. An
    effect already gone needs nothing. Later edits of the same occurrence
    conflict; unrelated entries with identical text never stand in for it.
    """
    tracked, snapshots = _replay_tracked_entries(links)
    for scope, entries in states.items():
        before = tracked.get(scope, [])
        tracked[scope] = _apply_tracked_changes(
            before, diff_entries([entry.text for entry in before], entries)
        )
    conflicts: list[MemoryRevertConflict] = []
    for target in sorted(targets, key=lambda revision: revision.position, reverse=True):
        conflicts.extend(_revert_entries(tracked.setdefault(target.scope, []), target, snapshots))
    return {
        scope: [entry.text for entry in entries] for scope, entries in tracked.items()
    }, conflicts


@dataclass(frozen=True)
class _LaterChanges:
    ids: tuple[int, ...]
    replaced: bool


def _later_changes(
    snapshots: dict[int, _RevisionEntries], target_position: int, expected: _TrackedEntry | None
) -> _LaterChanges:
    ids: list[int] = []
    replaced = False
    if expected is not None:
        for position, snapshot in snapshots.items():
            if (
                position > target_position
                and expected in snapshot.before
                and expected not in snapshot.after
            ):
                ids.append(snapshot.revision_id)
                if any(entry.identity is expected.identity for entry in snapshot.after):
                    replaced = True
    return _LaterChanges(tuple(ids), replaced)
