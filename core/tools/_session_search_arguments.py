"""Agent call dialects and keyword query syntax accepted by Session search."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from functools import cache
from typing import TYPE_CHECKING, Any, cast

from core.utils.json_schema import validator_for_schema

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

from core.recall import RecallMatchMode, RecallSearchCapabilities
from core.tools._argument_repair import load_json_value, normalize_schema_value, same_json_value
from core.tools.call_syntax import is_placeholder, spelling
from core.tools.contracts import ToolContractError

SESSION_SEARCH_DEFAULT_LIMIT = 10

_FIELDS = (
    "query",
    "period",
    "agent_id",
    "session_id",
    "include_subagents",
    "limit",
    "since",
    "until",
)
_ALIASES = {spelling(field): field for field in _FIELDS} | {
    "q": "query",
    "qurey": "query",
    "search": "query",
    "searchquery": "query",
    "agent": "agent_id",
    "session": "session_id",
    "maxresults": "limit",
    "topk": "limit",
}
_COERCIONS = {"include_subagents": "boolean", "limit": "integer"}


@cache
def _coercion(kind: str) -> Draft202012Validator:
    return validator_for_schema({"type": kind})


# Keep meaningful search conditions out of the shared inert-field path.
_UNSUPPORTED = {
    **dict.fromkeys(
        ("role", "roles", "speaker", "includetoolresults", "includereasoning"),
        "Remove the role filter to search User and Assistant messages and summaries.",
    ),
    "source": "Remove source to search User and Assistant messages and summaries.",
    **dict.fromkeys(
        (
            "match",
            "matchmode",
            "literalmatch",
            "regex",
            "regexp",
            "casesensitive",
            "exact",
            "exactmatch",
            "wholeword",
            "fuzzy",
            "semantic",
            "operator",
        ),
        "Remove the match setting and express the search in query.",
    ),
    **dict.fromkeys(
        ("sort", "order", "orderby", "sortby"),
        "Remove the sort setting. Use period to restrict the dates.",
    ),
    **dict.fromkeys(
        ("page", "pagesize", "pagenumber", "offset", "cursor", "nextcursor"),
        "There are no result pages. Narrow query, period or session_id to see other matches.",
    ),
    **dict.fromkeys(
        ("date", "from", "to", "start", "end", "after", "before", "startdate", "enddate"),
        "Specify the inclusive date range in period.",
    ),
    **dict.fromkeys(
        ("project", "projectid"),
        "Remove the Project field to search the calling Session's Project scope.",
    ),
}


def _shown(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:100]


def _entries(value: Any, depth: int = 0) -> Iterator[tuple[str, Any]]:
    if depth > 8:
        raise ToolContractError("Too many nested search objects. Send one object with query.")
    if isinstance(value, str):
        try:
            value = load_json_value(value)
        except ToolContractError:
            raise
        except ValueError as error:
            raise ToolContractError(
                "Provide one search argument object with query text."
            ) from error
    if not isinstance(value, dict):
        raise ToolContractError("Provide one search argument object with query text.")
    for key, item in value.items():
        # A search string is the query. Only an actual object or an encoded object
        # wraps other arguments. Preserve text that merely starts with a brace.
        if key == "search" and isinstance(item, str) and item.lstrip().startswith("{"):
            try:
                obj = load_json_value(item)
            except ToolContractError:
                raise
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                item = obj
        if key == "request" or (key == "search" and isinstance(item, dict)):
            yield from _entries(item, depth + 1)
        else:
            yield key, item


def normalize_search_arguments(arguments: Any) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    supplied: dict[str, tuple[str, Any]] = {}
    for key, given in _entries(arguments):
        name = spelling(key)
        value = given
        if name in {"action", "operation"}:
            if isinstance(value, str) and value.strip().casefold() == "search":
                continue
            raise ToolContractError(
                f"Unsupported {key} {_shown(value)}. To search conversation text, send query."
            )
        if name in _UNSUPPORTED and value not in (None, "", [], {}):
            raise ToolContractError(f"Unsupported {key} {_shown(value)}. {_UNSUPPORTED[name]}")
        field = _ALIASES.get(name, key)
        kind = _COERCIONS.get(field)
        if kind is not None:
            validator = _coercion(kind)
            schema = cast(dict[str, Any], validator.schema)
            value = normalize_schema_value(
                value, schema, root_schema=schema, root_validator=validator
            )
        if field in {"query", "agent_id", "session_id"}:
            if isinstance(value, str):
                value = value.strip()
            elif isinstance(value, int) and not isinstance(value, bool):
                value = str(value)
        if field in normalized and not same_json_value(normalized[field], value):
            raise ToolContractError.conflicting_values(
                field, supplied[field], (key, given), tool_name="session_search"
            )
        normalized[field] = value
        supplied.setdefault(field, (key, given))
    # An explicit empty alias cannot cancel a conflicting selection. Real IDs,
    # even when they spell a placeholder, must be resolved in the search scope.
    for field in normalized.keys() & (set(_FIELDS) - {"query"}):
        value = normalized[field]
        if value is None or (isinstance(value, str) and not value.strip()):
            del normalized[field]
            continue
        # Punctuation alone can be a malformed but explicit range, such as "/".
        if (
            field not in {"agent_id", "session_id"}
            and isinstance(value, str)
            and spelling(value)
            and is_placeholder(value)
        ):
            del normalized[field]
    if "include_subagents" in normalized and not isinstance(normalized["include_subagents"], bool):
        raise ToolContractError(
            f"include_subagents received {_shown(normalized['include_subagents'])}. "
            "Use true or false, or omit it."
        )
    limit = normalized.get("limit")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ToolContractError(
            f"limit received {_shown(limit)}. Use a whole number from 1 to "
            f"{SESSION_SEARCH_DEFAULT_LIMIT}, or omit limit."
        )
    # Compare competing ranges only in the actual configured timezone.
    if ("since" in normalized or "until" in normalized) and "period" not in normalized:
        normalized["period"] = alias_interval(normalized)
        normalized.pop("since", None)
        normalized.pop("until", None)
    return normalized


def alias_interval(arguments: dict[str, Any]) -> str:
    for key in ("since", "until"):
        if key in arguments and not isinstance(arguments[key], str):
            raise ToolContractError(
                f"{key} received {_shown(arguments[key])}. Use an ISO-8601 date such as 2026-07-01."
            )
    return f"{arguments.get('since', '')}/{arguments.get('until', '')}"


_QUOTES = {'"': '"', "“": "”", "„": "“"}
_SIMPLE_TERMS = re.compile(r"[\w-]+(?:\s+[\w-]+)*")
_ALTERNATIVES = re.compile(r"[\w-]+\*?(?:\s+OR\s+[\w-]+\*?)+")
_STAR_TERMS = re.compile(r"[\w-]+\*?(?:\s+[\w-]+\*?)*")


def keyword_query(
    query: str, capabilities: RecallSearchCapabilities
) -> tuple[str, RecallMatchMode, str | None]:
    """Interpret familiar, unambiguous notation only for an advertised literal arm."""
    mode = capabilities.default_match
    if not capabilities.match_modes:
        return query, mode, None
    if (
        len(query) >= 3
        and _QUOTES.get(query[0]) == query[-1]
        and "phrase" in capabilities.match_modes
    ):
        inner = query[1:-1].strip()
        if _SIMPLE_TERMS.fullmatch(inner):
            return inner, "phrase", f"Keyword search used the phrase {_shown(inner)}."
    if not _STAR_TERMS.fullmatch(query):
        return query, mode, None
    notes: list[str] = []
    alternatives = "any_term" in capabilities.match_modes and _ALTERNATIVES.fullmatch(query)
    if "*" in query:
        query = " ".join(token.removesuffix("*") for token in query.split())
        notes.append(f"Keyword search used {_shown(query)} without the trailing *.")
    if alternatives:
        query = " ".join(re.split(r"\s+OR\s+", query))
        mode = "any_term"
        notes.append("Keyword search looked for any of the terms joined by OR.")
    return query, mode, " ".join(notes) or None
