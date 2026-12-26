"""Memory listings and bounded prompt rendering with full-file read stamps."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from core.memory._definitions import (
    _BULLET_PREFIX,
    _EMPTY_SCOPE_TEXT,
    _LOGGER,
    _MAX_SCOPE_BUDGET,
    _PROMPT_CUT_CONDITIONS,
    _PROMPT_CUT_LIST_HINT,
    _PROMPT_CUT_NOTICE,
    MEMORY_SCOPE_LABELS,
    MemoryError,
    MemoryScope,
    memory_file,
)
from core.memory._entries import _total
from core.memory._files import (
    _decode_entries,
    _read_file,
)
from core.tools.file_state import FileRead
from core.utils.log_conditions import LoggedConditions

_UNREADABLE_PROMPT_FILES = LoggedConditions()


def _render_prompt_scope(
    workspace: Path,
    scope: MemoryScope,
    memory_tool: str | None,
    on_read: Callable[[FileRead], None] | None,
    *,
    strict: bool,
) -> str:
    """Render one scope for the System Prompt, cut to the scope's budget."""
    path = memory_file(workspace, scope)
    reads: list[FileRead] = []
    try:
        entries = _decode_entries(path, _read_file(path, on_read=reads.append))
    except (MemoryError, OSError) as error:
        if strict:
            raise MemoryError(str(error)) from error
        if _UNREADABLE_PROMPT_FILES.started(path):
            _LOGGER.warning(
                "Omitted unreadable Memory from the prompt (path=%s error=%s)",
                path,
                type(error.__cause__ or error).__name__,
            )
        return ""
    if _UNREADABLE_PROMPT_FILES.ended(path):
        _LOGGER.info("Restored Memory in the prompt (path=%s)", path)
    used = _total(entries)
    budget = _MAX_SCOPE_BUDGET[scope]
    shown, omitted = _fit_budget(entries, budget)
    condition = str(path)
    if not omitted:
        if on_read is not None:
            for read in reads:
                on_read(read)
        if _PROMPT_CUT_CONDITIONS.ended(condition):
            _LOGGER.info("Showed all Memory entries in the prompt again (path=%s)", path)
        return _format_scope(scope, used, entries)
    if _PROMPT_CUT_CONDITIONS.started(condition):
        _LOGGER.warning(
            "Left Memory entries above the budget out of the prompt "
            "(path=%s chars=%d budget=%d omitted=%d)",
            path,
            used,
            budget,
            len(omitted),
        )
    list_hint = (
        _PROMPT_CUT_LIST_HINT.format(memory_tool=memory_tool, scope=scope)
        if memory_tool is not None
        else ""
    )
    notice = _PROMPT_CUT_NOTICE.format(
        count=len(omitted),
        noun="entry" if len(omitted) == 1 else "entries",
        chars=_total(omitted),
        budget=budget,
        list_hint=list_hint,
    )
    return f"{_format_scope(scope, used, shown, placeholder=False)}\n{notice}"


def _fit_budget(entries: Sequence[str], budget: int) -> tuple[list[str], list[str]]:
    """Split *entries* into those that fit *budget* in file order and the rest.

    An entry that does not fit is skipped and later, shorter ones still fit, so one
    oversized entry cannot hide the others.
    """
    shown: list[str] = []
    omitted: list[str] = []
    used = 0
    for entry in entries:
        if used + len(entry) <= budget:
            shown.append(entry)
            used += len(entry)
        else:
            omitted.append(entry)
    return shown, omitted


def _format_scope(
    scope: MemoryScope, used: int, entries: Sequence[str], *, placeholder: bool = True
) -> str:
    """Return a scope's label with its usage, then *entries* as ``- `` bullets.

    With no entries, *placeholder* adds the empty-scope text below the label.
    """
    # Chat's quoting imports prompt state, which itself imports Memory.
    from core.chat.wire_shaping import quote_external_value

    label = f"{MEMORY_SCOPE_LABELS[scope]} ({used}/{_MAX_SCOPE_BUDGET[scope]} chars used)"
    if not entries:
        return f"{label}\n{_EMPTY_SCOPE_TEXT}" if placeholder else label
    body = "\n".join(f"{_BULLET_PREFIX}{quote_external_value(entry)}" for entry in entries)
    return f"{label}\n{body}"
