"""Swarm references that Agents send to file Tools, and the Swarm Tool calls they mean.

Swarm participants see Wiki pages as ``w3`` and Board posts as ``#42``, and some
send them to file Tools: a page number as a path, a
post as ``message_id`` (Swarm Sessions, 2026-10-12), a page as ``page_id`` of an
``edit`` (2026-10-13). The file Tools cannot run such a call, but their errors
name the Swarm call that reads or changes the page or post, when the Agent is
offered that Tool. The bundled Swarm Extension owns these Tools; this module is
the one place outside it that names them and their call shape
(``extensions/swarm.md``).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

SWARM_WIKI_TOOL = "swarm_wiki"
SWARM_BOARD_TOOL = "swarm_board"

_PAGE_NUMBER = re.compile(r"w(\d+)(?:\.md)?", re.IGNORECASE)
# Only large, bare positions suggest a possible Wiki continuation (Swarm run
# 2026-10-12). Explicit lines always keep their units regardless of size.
_CHARACTER_POSITIONS = 1000


def wiki_page_call(
    missing: Path,
    cwd: Path,
    offers: Callable[[str], bool],
    *,
    change: bool = False,
    positions: Mapping[str, int] | None = None,
    line_numbers: bool = False,
) -> str | None:
    """Name the swarm_wiki call for a missing path that is a bare Wiki page number.

    ``missing`` is the resolved path; only a page number in the working directory
    itself (``w3``, ``w3.md``) counts, and only when the Agent is offered swarm_wiki.
    A file read's ``positions`` are its ``offset`` and ``limit``. The call carries them when each
    reads as a character count, and otherwise says they were left out.
    """
    match = _PAGE_NUMBER.fullmatch(missing.name)
    if match is None or os.path.normcase(missing.parent) != os.path.normcase(cwd):
        return None
    if not offers(SWARM_WIKI_TOOL):
        return None
    page = f"w{int(match[1])}"
    if change:
        return _change_call(page)
    arguments: dict[str, str | int] = {"action": "read", "page_id": page}
    left_out = ""
    if (
        positions
        and not line_numbers
        and "offset" in positions
        and all(value >= _CHARACTER_POSITIONS for value in positions.values())
    ):
        arguments.update(positions)
        call = json.dumps(arguments, ensure_ascii=False)
        return (
            f"If these are character positions from a Wiki read, use {SWARM_WIKI_TOOL} {call}. "
            "For line numbers, omit offset and limit and use query with words from the passage."
        )
    if positions:
        named = " and ".join(f"{name} {value}" for name, value in positions.items())
        left_out = (
            f" The call leaves out {named}: {SWARM_WIKI_TOOL} counts them in characters, not "
            "lines. To read around a passage, add query with words from it."
        )
    call = json.dumps(arguments, ensure_ascii=False)
    return f"Swarm Wiki page {page} reads with {SWARM_WIKI_TOOL} {call}.{left_out}"


def wiki_change_call(page_id: Any, offers: Callable[[str], bool]) -> str | None:
    """Name the swarm_wiki call that changes page ``page_id``, when it is offered.

    A file change sent with ``page_id`` instead of a path meant that Wiki page.
    """
    if not isinstance(page_id, str):
        return None
    match = _PAGE_NUMBER.fullmatch(page_id.strip())
    if match is None or not offers(SWARM_WIKI_TOOL):
        return None
    return _change_call(f"w{int(match[1])}")


def _change_call(page: str) -> str:
    return (
        f'Swarm Wiki page {page} changes with {SWARM_WIKI_TOOL}: action "update", '
        f'page_id "{page}", and old_text and new_text for the passage.'
    )


def board_post_call(message_id: Any, offers: Callable[[str], bool]) -> str | None:
    """Name the swarm_board call that reads post ``message_id``, when it is offered."""
    if not isinstance(message_id, str) or not message_id.strip():
        return None
    if not offers(SWARM_BOARD_TOOL):
        return None
    post = message_id.strip()
    call = json.dumps({"action": "read", "message_id": post}, ensure_ascii=False)
    return f"{post} is a Swarm Board post; read it with {SWARM_BOARD_TOOL} {call}."
