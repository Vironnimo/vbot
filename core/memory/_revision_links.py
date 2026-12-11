"""Resolve numeric Memory references against the earlier rows of the same scope."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.memory._definitions import MemoryScope
    from core.memory._history import MemoryRevision


def ambiguous_revision_ids(revisions: Iterable[MemoryRevision]) -> set[int]:
    """Numbers that cannot address a single row in the owner's history."""
    counts = Counter(revision.id for revision in revisions)
    return {number for number, count in counts.items() if count > 1}


def _texts(revision: MemoryRevision) -> set[str]:
    return {
        text
        for change in revision.changes
        for text in (change.previous, change.text)
        if text is not None
    }


class MemoryRevisionLinks:
    """Position-based revert links for an owner's readable rows, in append order."""

    def __init__(self, revisions: Sequence[MemoryRevision]) -> None:
        self.rows = revisions
        self.duplicates = ambiguous_revision_ids(revisions)
        self.parents: dict[int, tuple[MemoryRevision, ...]] = {}
        self._ambiguous: dict[int, tuple[MemoryRevision, ...]] = {}
        referenced = {(row.scope, number) for row in revisions for number in row.reverts}
        if not referenced:
            return
        prior: dict[tuple[MemoryScope, int], list[MemoryRevision]] = defaultdict(list)
        for row in revisions:
            if row.kind == "revert":
                choices = [prior[(row.scope, number)] for number in row.reverts]
                parents = tuple(parent for candidates in choices for parent in candidates)
                if any(len(candidates) > 1 for candidates in choices):
                    self._ambiguous[row.position] = parents
                elif all(choices):
                    self.parents[row.position] = parents
            if (row.scope, row.id) in referenced:
                prior[row.scope, row.id].append(row)

    @cached_property
    def _undone_positions(self) -> set[int]:
        positions: set[int] = set()
        for row in reversed(self.rows):
            if row.position not in positions:
                positions.update(parent.position for parent in self.parents.get(row.position, ()))
        return positions

    @cached_property
    def undone(self) -> set[int]:
        """Public IDs whose specific row was taken back by an active revert."""
        return {
            row.id
            for row in self.rows
            if row.position in self._undone_positions and row.id not in self.duplicates
        }

    def pending_targets(self, targets: Sequence[MemoryRevision]) -> list[MemoryRevision]:
        """Skip scopes already settled by an active revert of the same selection.

        One revert row records the entire selection for one scope. A different
        selection, even a subset of that row, still needs normal conflict checks.
        """
        selected: dict[MemoryScope, set[int]] = defaultdict(set)
        for target in targets:
            selected[target.scope].add(target.position)
        for position, parents in self.parents.items():
            if parents and position not in self._undone_positions:
                scope = parents[0].scope
                if selected.get(scope) == {parent.position for parent in parents}:
                    del selected[scope]
        return [target for target in targets if target.scope in selected]

    def related_positions(self, roots: Collection[int]) -> set[int]:
        """Resolve a set of unique roots and follow their provable descendants."""
        positions = {
            row.position for row in self.rows if row.id in roots and row.id not in self.duplicates
        }
        for position, parents in self.parents.items():
            if any(parent.position in positions for parent in parents):
                positions.add(position)
        return positions

    def related_ids(self, run_id: str, *, agent_id: str | None = None) -> set[int]:
        roots = {
            row.id
            for row in self.rows
            if row.kind == "edit"
            and row.run_id == run_id
            and (agent_id is None or row.agent_id == agent_id)
        }
        if not roots:
            return set()
        positions = self.related_positions(roots)
        return {
            row.id
            for row in self.rows
            if row.position in positions and row.id not in self.duplicates
        }

    def require(self, targets: Sequence[MemoryRevision]) -> None:
        """Require a unique address and unambiguous occurrence identity for each target."""
        from core.memory._definitions import MemoryError

        for target in targets:
            if target.id in self.duplicates:
                raise MemoryError(
                    f"Memory history contains multiple revisions numbered {target.id}. "
                    "This operation needs a unique revision."
                )
            if self._ambiguous and self._could_depend_on_ambiguous_revert(target):
                raise MemoryError(
                    f"The {target.scope} Memory history has a revert with ambiguous "
                    "revision references affecting this change."
                )

    def _could_depend_on_ambiguous_revert(self, target: MemoryRevision) -> bool:
        # Follow occurrence names through recorded replacements. For a removal its
        # surviving neighbors also matter: they determine where its undo reinserts it.
        names = _texts(target)
        if any(change.op == "removed" for change in target.changes):
            from core.memory._history import apply_changes

            neighbors: list[str] = []
            for row in self.rows:
                if row.position >= target.position:
                    break
                if row.scope == target.scope:
                    if row.entries is not None:
                        neighbors = list(row.entries)
                    else:
                        apply_changes(neighbors, row.changes)
            names.update(neighbors)

        aliases: dict[str, set[str]] = defaultdict(set)
        for row in self.rows:
            if row.scope == target.scope:
                for change in row.changes:
                    if change.previous is not None:
                        aliases[change.text].add(change.previous)
                        aliases[change.previous].add(change.text)
        pending = list(names)
        while pending:
            new = aliases[pending.pop()] - names
            pending.extend(new)
            names.update(new)

        boundary = -1
        for row in self.rows:
            if row.scope != target.scope or row.kind != "revert":
                continue
            candidates = self._ambiguous.get(row.position)
            if candidates is None:
                parents = self.parents.get(row.position, ())
                if not any(parent.position <= boundary for parent in parents):
                    continue
                candidates = parents
            if any(not names.isdisjoint(_texts(item)) for item in (row, *candidates)):
                boundary = row.position
                if target.position <= boundary:
                    return True
        return False
