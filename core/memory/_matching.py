"""Resolve copied or literal text against stored Memory entries."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Sequence

from core.memory._definitions import (
    MemoryInputError,
    MemoryMatchError,
    MemoryScope,
)


def match_memory_entries(entries: Sequence[str], old_text: str) -> list[int]:
    """Find stored or rendered entry text, preserving literal whole-entry priority."""
    shown = old_text.lstrip()
    bullet = len(shown) > 1 and shown[0] == "-" and shown[1].isspace()
    locator = (shown[2:] if bullet else shown).strip()
    if not locator:
        raise MemoryInputError("Nothing was changed. Supply part of an entry's text in old_text.")
    if len(locator) >= 2 and (locator[0], locator[-1]) in {('"', '"'), ("“", "”")}:
        from core.chat.wire_shaping import quote_external_value

        rendered = [quote_external_value(entry) for entry in entries]
        copied = _locator_matches(rendered, locator, whole_entry=True)
        if bullet:
            # Dropping the renderer's delimiters could redirect - "Rivet" to
            # the distinct entry that stores the quotation marks themselves.
            return copied
        if locator in entries:
            # Without a bullet the exact literal, including its quotes, is addressable.
            return [entries.index(locator)]
    else:
        fragment = _copied_fragment(locator)
        copied = _locator_matches(entries, fragment) if fragment else []
        if bullet:
            # An unquoted dash can be part of the stored fact itself.
            copied.extend(_locator_matches(entries, shown.strip()))
    # Literal text can itself describe an escape. A fragment with distinct
    # readings cannot choose between them, even if one is a whole entry.
    return sorted(set(copied).union(_locator_matches(entries, locator)))


def _copied_fragment(locator: str) -> str | None:
    """Decode only escapes Memory's renderer actually puts in a copy."""
    if "\\" not in locator:
        return None
    try:
        decoded = json.loads(f'"{locator}"')
    except ValueError:
        return None
    from core.chat.wire_shaping import quote_external_value

    return decoded if quote_external_value(decoded)[1:-1] == locator else None


def _locator_matches(entries: Sequence[str], locator: str, whole_entry: bool = False) -> list[int]:
    if locator in entries:
        return [entries.index(locator)]
    if not whole_entry:
        partial = [index for index, entry in enumerate(entries) if locator in entry]
        if partial:
            return partial
    whole: set[int] = set()
    partial_matches: set[int] = set()
    # A copied em dash can be one or two hyphens. Never equate a stored single
    # hyphen with a stored double hyphen by folding those spellings themselves.
    dash_forms = ("-", "--") if "—" in locator or any("—" in e for e in entries) else ("-",)
    for dash in dash_forms:
        needle = _loose_entry_key(locator, dash)
        if not needle:
            continue
        for index, entry in enumerate(entries):
            value = _loose_entry_key(entry, dash)
            if value == needle:
                whole.add(index)
            elif not whole_entry and needle in value:
                partial_matches.add(index)
    if whole:
        return [min(whole)] if len({entries[i] for i in whole}) == 1 else sorted(whole)
    return sorted(partial_matches)


def _loose_entry_key(text: str, dash: str) -> str:
    from core.tools.fuzzy_match import fold_for_search

    folded = unicodedata.normalize("NFKC", text.replace("—", dash)).casefold()
    return fold_for_search(folded).text.strip()


def _single_match(scope: MemoryScope, entries: list[str], old_text: str) -> int:
    matches = match_memory_entries(entries, old_text)
    if len(matches) != 1:
        raise MemoryMatchError(
            scope,
            old_text,
            matches=[entries[index] for index in matches],
            entries=entries,
        )
    return matches[0]
