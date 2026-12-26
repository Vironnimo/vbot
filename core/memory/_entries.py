"""Memory entry normalization, mutation budgets and change logging."""

from __future__ import annotations

from collections.abc import Sequence

from core.memory._definitions import (
    _LOGGER,
    _MAX_ENTRY_LENGTH,
    _MAX_SCOPE_BUDGET,
    _WHITESPACE_PATTERN,
    MemoryBudgetError,
    MemoryEntry,
    MemoryError,
    MemoryInputError,
    MemoryScope,
    MemoryWriter,
)


def _normalize_entry_content(content: object) -> str:
    if not isinstance(content, str):
        raise MemoryInputError("Nothing was changed. Supply the entry as text in content.")
    normalized = _WHITESPACE_PATTERN.sub(" ", content).strip()
    if not normalized:
        raise MemoryInputError("Nothing was changed. Supply the entry's text in content.")
    if len(normalized) > _MAX_ENTRY_LENGTH:
        raise MemoryInputError(
            f"Nothing was changed. The entry contains {len(normalized)} characters. "
            f"Shorten it to {_MAX_ENTRY_LENGTH} characters or fewer."
        )
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError as error:
        raise MemoryInputError(
            "Nothing was changed. Replace the invalid Unicode character in content and retry."
        ) from error
    return normalized


def _log_mutation(
    event: str,
    scope: MemoryScope,
    before: Sequence[str],
    after: Sequence[str],
    writer: MemoryWriter,
) -> None:
    """Log one changed Memory file: counts and sizes only, never entry text."""
    if list(before) == list(after):
        return
    _LOGGER.info(
        "Memory entry %s (agent=%s project=%s scope=%s actor=%s entries=%d chars_delta=%+d)",
        event,
        writer.agent_id or "unknown",
        writer.project_id or "none",
        scope,
        writer.actor,
        len(after),
        _total(after) - _total(before),
    )


def _total(entries: Sequence[str]) -> int:
    return sum(len(entry) for entry in entries)


def _enforce_scope_budget(scope: MemoryScope, entries: list[str], previous_total: int) -> None:
    """Reject a mutation that pushes a scope's tool-managed entries past its budget.

    A non-increasing change (shrink or remove) is always allowed so the model can
    always dig out of an over-budget state — e.g. after the budget is lowered or
    pre-existing entries already exceed it.
    """
    budget = _MAX_SCOPE_BUDGET[scope]
    total = _total(entries)
    if total > budget and total > previous_total:
        raise MemoryBudgetError(scope, total, budget)


def _scope_usage(scope: MemoryScope, entries: Sequence[str]) -> tuple[int, int]:
    return _total(entries), _MAX_SCOPE_BUDGET[scope]


def _entry_index(entry_id: int, entries: list[str]) -> int:
    if not isinstance(entry_id, int) or isinstance(entry_id, bool):
        raise MemoryError("entry_id must be an integer")
    if entry_id < 1 or entry_id > len(entries):
        raise MemoryError(f"entry_id must be between 1 and {len(entries)}")
    return entry_id - 1


def _memory_entries(scope: MemoryScope, entries: list[str]) -> list[MemoryEntry]:
    return [
        MemoryEntry(id=index, scope=scope, content=entry) for index, entry in enumerate(entries, 1)
    ]
