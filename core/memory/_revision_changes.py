"""Compare and apply Memory revisions in the original and resulting positions."""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass


from core.memory._revision_codec import MemoryChange


def diff_entries(before: Sequence[str], after: Sequence[str]) -> tuple[MemoryChange, ...]:
    """Describe how the entry list *before* became *after*, entry by entry."""
    return _diff_values(before, after, lambda entry: entry)


def _diff_values[T](
    before: Sequence[T], after: Sequence[T], text: Callable[[T], str]
) -> tuple[MemoryChange, ...]:
    # Keep unchanged edge occurrences attached before matching the middle.
    # Otherwise a repeated value can make SequenceMatcher prefer a shifted
    # longer block, describing a simple insertion as moving existing entries.
    prefix = 0
    while prefix < min(len(before), len(after)) and before[prefix] == after[prefix]:
        prefix += 1
    before_end, after_end = len(before), len(after)
    while (
        before_end > prefix
        and after_end > prefix
        and before[before_end - 1] == after[after_end - 1]
    ):
        before_end -= 1
        after_end -= 1
    changes: list[MemoryChange] = []
    matcher = difflib.SequenceMatcher(
        a=list(before[prefix:before_end]), b=list(after[prefix:after_end]), autojunk=False
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        i1, i2, j1, j2 = i1 + prefix, i2 + prefix, j1 + prefix, j2 + prefix
        paired = min(i2 - i1, j2 - j1) if tag == "replace" else 0
        for offset in range(paired):
            changes.append(
                MemoryChange(
                    "replaced",
                    text(after[j1 + offset]),
                    i1 + offset,
                    previous=text(before[i1 + offset]),
                )
            )
        for index in range(i1 + paired, i2):
            changes.append(MemoryChange("removed", text(before[index]), index))
        for index in range(j1 + paired, j2):
            changes.append(MemoryChange("added", text(after[index]), index))
    return tuple(changes)


def apply_changes(entries: list[str], changes: Iterable[MemoryChange]) -> None:
    """Apply a revision's changes in their recorded coordinate systems, in place."""
    _apply_values(entries, changes, texts=lambda values: values, store=lambda _, text: text)


def _apply_values[T](
    entries: list[T],
    changes: Iterable[MemoryChange],
    *,
    texts: Callable[[Sequence[T]], Sequence[str]],
    store: Callable[[T | None, str], T],
) -> None:
    changes = tuple(changes)
    # Replacements and removals use the original positions; additions use the
    # resulting positions. Inserting first can make a removal hit a moved copy.
    for change in sorted(changes, key=lambda change: change.index, reverse=True):
        if change.op == "added":
            continue
        target = change.previous if change.op == "replaced" else change.text
        index = _position(texts(entries), target, change.index)
        if index is None:
            continue
        if change.op == "removed":
            entries.pop(index)
        else:
            entries[index] = store(entries[index], change.text)
    for change in sorted(changes, key=lambda change: change.index):
        if change.op == "added":
            entries.insert(min(max(change.index, 0), len(entries)), store(None, change.text))


def _position(entries: Sequence[str], text: str | None, hint: int) -> int | None:
    if 0 <= hint < len(entries) and entries[hint] == text:
        return hint
    try:
        return entries.index(text) if text is not None else None
    except ValueError:
        return None
