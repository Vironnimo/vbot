"""Rank the calling Agent's available Tool definitions for one search."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any

_WORD = re.compile(r"[^\W_]+")
_IDENTIFIER = re.compile(r"\w+(?:[./:-]\w+)*")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_ROW = re.compile(r"[^\n]+")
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


def search_groups(query: str, groups: Mapping[str, str]) -> set[str]:
    """Identify named groups from registry names and summaries before catalogs are available."""

    return _scope(query, groups)[0]


def _scope(query: str, groups: Mapping[str, str]) -> tuple[set[str], set[str]]:
    """Separate explicitly named groups from the action to rank within them."""

    ids: dict[tuple[str, ...], set[str]] = defaultdict(set)
    aliases: dict[tuple[str, ...], set[str]] = defaultdict(set)
    exact = {name.casefold(): name for name in groups}
    for group, summary in groups.items():
        identifier = tuple(_WORD.findall(group.casefold()))
        ids[identifier].add(group)
        if identifier[:1] == ("mcp",):
            ids[identifier[1:]].add(group)
            ids[(group.casefold().removeprefix("mcp_"),)].add(group)
        # A short application label can identify a connection with an arbitrary ID.
        # Never infer a group from individual words in server guidance.
        if _WORD.fullmatch(label := summary.strip()):
            aliases[(label.casefold(),)].add(group)
    aliases.update(ids)  # An ID takes precedence over another connection's label.

    # Consume the longest complete ID first, e.g. "work files" before "work".
    widths = sorted({len(alias) for alias in aliases if alias}, reverse=True)
    # Preserve app and action identifiers. Splitting get_scene_info would
    # select an unrelated app named "scene" and could even start its server.
    words = _IDENTIFIER.findall(query)
    folded = tuple(word.casefold() for word in words)
    selected = {exact[word] for word in folded if word in exact}
    action: list[str] = []
    i = 0
    while i < len(words):
        if folded[i] in exact:
            i += 1
            continue
        if selected and (i == 0 or folded[i - 1] != "and"):
            action.append(words[i])
            i += 1
            continue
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
    # Keep each word's strongest field. Asking for a kind such as "prompts"
    # should favor that kind over Tools that merely mention it in their names.
    weights = dict.fromkeys(terms & _words(definition.get("description") or ""), 1.0)
    weights.update(dict.fromkeys(terms & _words(definition.get("summary") or ""), 1.25))
    weights.update(dict.fromkeys(terms & _words(definition["name"]), 1.5))
    if (kind := definition.get("search_kind")) in terms:
        weights[kind] = 2.0

    # One action can cover thousands of Resource names and URIs. Scan rows
    # lazily and retain only the query words, never the entire vocabulary.
    if missing := terms - weights.keys():
        for row in _ROW.finditer(definition.get("search_terms") or ""):
            for word in missing & _words(row.group()):
                weights[word] = 0.75
            if len(weights) == len(terms):
                break

    # Argument names can refine a match. A shared parameter like "path"
    # should never qualify a Tool on its own.
    if weights and len(weights) < len(terms):
        properties = definition.get("parameters", {}).get("properties", {})
        arguments = (terms - weights.keys()) & _words(" ".join(properties))
        weights.update(dict.fromkeys(arguments, 0.25))
    return weights


def search_tools(query: str, definitions: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Return matching registry names, ranked by field and inverse document frequency."""

    lookup = query.strip().casefold()
    if exact := sorted(key for key in definitions if key.casefold() == lookup):
        return exact
    groups, terms = _scope(
        query,
        {d["group"]: d.get("group_summary") or "" for d in definitions.values() if d.get("group")},
    )
    if groups:
        definitions = {key: d for key, d in definitions.items() if d.get("group") in groups}
        if not terms:
            return sorted(
                definitions,
                key=lambda key: (definitions[key].get("search_kind", "tool") != "tool", key),
            )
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
    # Within a named app, put relevant task Tools before supporting entries.
    # An explicit kind (e.g. "prompts") opts into ranking all kinds together.
    prefer_tools = bool(groups) and not any(
        d.get("search_kind") in terms for d in definitions.values()
    )

    def rank(key: str) -> tuple[bool, float, str]:
        supporting = definitions[key].get("search_kind", "tool") != "tool"
        return prefer_tools and supporting, -scores[key], key

    return sorted(scores, key=rank)
