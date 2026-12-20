"""Rank the calling Agent's available Tool definitions for one search."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any

_WORD = re.compile(r"[^\W_]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_IGNORE = frozenset(
    _WORD.findall(
        "a an and are as at be by can for from how i in is it mcp of on or that the this to "
        "tool tools use using with"
    )
)


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes", "zzes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(text: str) -> set[str]:
    words = _WORD.findall(_CAMEL.sub(" ", text).casefold())
    return {_singular(word) for word in words if word not in _IGNORE}


def _scope(query: str, definitions: Mapping[str, Mapping[str, Any]]) -> tuple[set[str], set[str]]:
    """Separate explicitly named groups from the action to rank within them."""

    groups = {
        (d["group"], (d.get("group_summary") or "").strip())
        for d in definitions.values()
        if d.get("group")
    }
    # A connection can be listed before its first catalog arrives. Keep an
    # explicit app query scoped even if none of its actions are ready yet.
    groups.update(
        (key, (d.get("summary") or "").strip())
        for key, d in definitions.items()
        if key.startswith("mcp_") and not d.get("group")
    )
    ids: dict[tuple[str, ...], set[str]] = defaultdict(set)
    aliases: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for group, summary in groups:
        identifier = tuple(_WORD.findall(group.casefold()))
        ids[identifier].add(group)
        if identifier[:1] == ("mcp",):
            ids[identifier[1:]].add(group)
        # A short application label can identify a connection with an arbitrary ID.
        # Never infer a group from individual words in server guidance.
        if _WORD.fullmatch(summary):
            aliases[(summary.casefold(),)].add(group)
    aliases.update(ids)  # An ID takes precedence over another connection's label.

    # Consume the longest complete ID first, e.g. "work files" before "work".
    widths = sorted({len(alias) for alias in aliases if alias}, reverse=True)
    words = _WORD.findall(query)
    folded = tuple(word.casefold() for word in words)
    selected: set[str] = set()
    action: list[str] = []
    i = 0
    while i < len(words):
        for width in widths:
            if i + width > len(words):
                continue
            found = aliases.get(folded[i : i + width])
            if found and len(found) == 1:
                selected.update(found)
                i += width
                break
        else:
            action.append(words[i])
            i += 1
    return selected, _words(" ".join(action))


def _matches(terms: set[str], definition: Mapping[str, Any]) -> dict[str, float]:
    name = terms & _words(definition["name"])
    summary = terms & _words(definition.get("summary") or "")
    description = terms & _words(definition.get("description") or "")
    if not (name or summary or description):
        return {}

    # Argument names can refine a match. A shared parameter like "path"
    # should never qualify a Tool on its own. Count each word only once.
    properties = definition.get("parameters", {}).get("properties", {})
    arguments = terms & _words(" ".join(properties))
    weights = dict.fromkeys(arguments, 0.25)
    weights.update(dict.fromkeys(description, 1.0))
    weights.update(dict.fromkeys(summary, 1.25))
    weights.update(dict.fromkeys(name, 1.5))
    return weights


def search_tools(query: str, definitions: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Return matching registry names, ranked by field and inverse document frequency."""

    lookup = query.strip().casefold()
    if exact := sorted(key for key in definitions if key.casefold() == lookup):
        return exact
    groups, terms = _scope(query, definitions)
    if groups:
        definitions = {key: d for key, d in definitions.items() if d.get("group", key) in groups}
        if not terms:
            return sorted(definitions)
    exact = sorted(key for key, d in definitions.items() if d["name"].casefold() == lookup)
    if exact:
        return exact
    if not terms:
        return []
    matches: dict[str, dict[str, float]] = {}
    counts: Counter[str] = Counter()
    for key, definition in definitions.items():
        if hits := _matches(terms, definition):
            matches[key] = hits
            counts.update(hits.keys())
    idf = {
        word: 1 + math.log((len(definitions) + 1) / (count + 1)) for word, count in counts.items()
    }

    # A query like "get HTTP" should not also load every Tool that says "get".
    # Measure coverage independently of the field bonus, so a description
    # remains discoverable alongside a name matching the same words.
    coverage = {
        key: math.fsum(idf[word] * min(weight, 1.0) for word, weight in hits.items())
        for key, hits in matches.items()
    }
    cutoff = max(coverage.values(), default=0) / 2
    scores = {
        key: math.fsum(idf[word] * weight for word, weight in hits.items())
        for key, hits in matches.items()
        if coverage[key] > cutoff
    }
    return sorted(scores, key=lambda key: (-scores[key], key))
