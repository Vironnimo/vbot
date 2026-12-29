"""Rank the calling Agent's available Tool definitions for one search."""

from __future__ import annotations

import math
import re
import unicodedata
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
    text = unicodedata.normalize("NFC", text)
    words = _WORD.findall(_CAMEL.sub(" ", text).casefold())
    return {_singular(word) for word in words if word not in _IGNORE}


def _name_key(name: str) -> str:
    # Deferred actions use the server name from the summary, which can be Unicode.
    return unicodedata.normalize("NFC", name).casefold()


def _identifiers(query: str) -> list[str]:
    # A decomposed accent would split a word before ranking or even select a
    # different app from the pieces.
    return _IDENTIFIER.findall(unicodedata.normalize("NFC", query))


def search_groups(query: str, groups: Mapping[str, str]) -> set[str]:
    """Identify named groups from registry names and summaries before catalogs are available."""

    return _scope(query, groups)[0]


def _scope(query: str, groups: Mapping[str, str]) -> tuple[set[str], set[str], list[set[str]]]:
    """Separate named groups from the action to rank within them.

    Also return the words of each group named without its registry name. They
    can equally mean something else, such as "memory" in "save to memory".
    """

    ids: dict[str, set[str]] = defaultdict(set)
    aliases: dict[str, set[str]] = defaultdict(set)
    exact = {name.casefold(): name for name in groups}
    longest = 1
    for group, summary in groups.items():
        identifier = _WORD.findall(group.casefold())
        longest = max(longest, len(identifier))
        ids["".join(identifier)].add(group)
        if identifier[:1] == ["mcp"]:
            ids["".join(identifier[1:])].add(group)
        # A short application label can identify a connection with an arbitrary ID.
        # Never infer a group from individual words in server guidance.
        if _WORD.fullmatch(label := unicodedata.normalize("NFC", summary.strip())):
            aliases[label.casefold()].add(group)
    aliases.update(ids)  # An ID takes precedence over another connection's label.
    aliases.pop("", None)

    # Preserve app and action identifiers. Splitting get_scene_info would
    # select an unrelated app named "scene" and could even start its server.
    words = _identifiers(query)
    folded = [word.casefold() for word in words]
    joined = ["".join(_WORD.findall(word)) for word in folded]
    selected = {exact[word] for word in folded if word in exact}
    names: list[set[str]] = []

    def select_alias(start: int, end: int) -> bool:
        # Joining the words accepts "home assistant", "home-assistant",
        # "home_assistant" and "homeassistant". Exact spelling breaks ties.
        found = aliases.get("".join(joined[start:end]), set())
        if len(found) > 1:
            written = "_".join(folded[start:end])
            found = {g for g in found if g.casefold().removeprefix("mcp_") == written}
        if len(found) != 1:
            return False
        selected.update(found)
        names.append(_words(" ".join(words[start:end])))
        return True

    # An explicit ID protects nearby action words from being mistaken for
    # other apps. "alias and ID" names both apps just like "ID and alias".
    i = next((pos for pos, word in enumerate(folded) if word in exact), 0)
    start = i
    while start >= 2 and folded[start - 1] == "and":
        for width in range(min(longest + 1, start - 1), 0, -1):
            if select_alias(start - 1 - width, start - 1):
                start -= width + 1
                break
        else:
            break
    action = words[:start]
    while i < len(words):
        if folded[i] in exact:
            i += 1
            continue
        if selected and (i == 0 or folded[i - 1] != "and"):
            action.append(words[i])
            i += 1
            continue
        # Consume the longest complete ID first, e.g. "work files" before "work".
        for width in range(min(longest + 1, len(words) - i), 0, -1):
            if select_alias(i, i + width):
                i += width
                break
        else:
            action.append(words[i])
            i += 1
    return selected, _words(" ".join(action)), names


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


def search_tools(
    query: str,
    definitions: Mapping[str, Mapping[str, Any]],
    groups: Mapping[str, str] | None = None,
) -> list[str]:
    """Return matching registry names, ranked by field and inverse document frequency.

    ``groups`` maps further known groups to their summaries, for those without a
    definition here.
    """

    lookup = _name_key(query.strip())
    if exact := sorted(key for key in definitions if _name_key(key) == lookup):
        return exact
    known = {
        group: summary or ""
        for d in definitions.values()
        for group, summary in d.get("groups", {}).items()
    }
    selected, terms, names = _scope(query, {**known, **(groups or {})})
    ranked = _rank(lookup, definitions, selected, terms, names)
    first = _written_names(query, definitions, selected)
    return first + [key for key in ranked if key not in first]


def _written_names(
    query: str, definitions: Mapping[str, Mapping[str, Any]], selected: set[str]
) -> list[str]:
    """Return the Tools the query spells out, such as "web_fetch" in "web_fetch page".

    Only an underscored name is certain. A plain one such as "status" can be an
    ordinary word. An app in the query excludes the other apps' actions, but not
    a Tool outside the apps: "computer_apps for Godot" still means computer_apps.
    """

    written = {
        word.casefold(): position
        for position, word in enumerate(_identifiers(query))
        if "_" in word
    }
    found: dict[str, int] = {}
    for key, definition in definitions.items():
        groups = definition.get("groups")
        if groups and selected and selected.isdisjoint(groups):
            continue
        for name in (key, definition["name"]):
            if (position := written.get(_name_key(name))) is not None:
                found[key] = position
    return sorted(found, key=lambda key: (found[key], key))


def _rank(
    lookup: str,
    definitions: Mapping[str, Mapping[str, Any]],
    selected: set[str],
    terms: set[str],
    names: list[set[str]],
) -> list[str]:
    named: set[str] = set().union(*names)
    if selected:
        # A Tool outside the apps competes when it answers to the same name.
        definitions = {
            key: d
            for key, d in definitions.items()
            if not selected.isdisjoint(d.get("groups", ()))
            or (
                not d.get("groups")
                and any(name and name <= _matches(name, d).keys() for name in names)
            )
        }
        if not terms:
            return sorted(
                definitions,
                key=lambda key: (
                    not definitions[key].get("groups"),
                    definitions[key].get("search_kind", "tool") != "tool",
                    key,
                ),
            )
    exact = sorted(key for key, d in definitions.items() if _name_key(d["name"]) == lookup)
    if exact:
        return exact
    if not terms:
        return []
    matches: dict[str, dict[str, float]] = {}
    counts: Counter[str] = Counter()
    for key, definition in definitions.items():
        if selected and definition.get("groups"):
            # The app's name is not enough: its action must match as well.
            if hits := _matches(terms, definition):
                hits.update(dict.fromkeys(named, 1.5))
        else:
            hits = _matches(terms | named, definition)
        if hits:
            matches[key] = hits
            counts.update(hits.keys())
    idf = {
        word: 1 + math.log((len(definitions) + 1) / (count + 1)) for word, count in counts.items()
    }

    # A query like "get HTTP" should not also load every Tool that says "get".
    # Measure coverage independently of the field bonus, so a description
    # remains discoverable alongside a name matching the same words. An action
    # does not earn coverage from its app's name, which all its actions share.
    coverage = {
        key: math.fsum(
            idf[word] * min(weight, 1.0)
            for word, weight in hits.items()
            if word not in named or not definitions[key].get("groups")
        )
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
    prefer_tools = bool(selected) and not any(
        d.get("search_kind") in terms for d in definitions.values()
    )

    def rank(key: str) -> tuple[bool, float, str]:
        supporting = definitions[key].get("search_kind", "tool") != "tool"
        return prefer_tools and supporting, -scores[key], key

    return sorted(scores, key=rank)
