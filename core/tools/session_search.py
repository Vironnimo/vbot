"""Conversation search with bounded canonical context."""

from __future__ import annotations

import calendar
import inspect
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, tzinfo
from datetime import time as datetime_time
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from jsonschema import Draft202012Validator

from core.recall import (
    RECALL_BACKEND_CANONICAL_SCAN,
    CanonicalSessionRecallBackend,
    RecallSearchCapabilities,
    RecallSearchError,
    RecallSearchPage,
    RecallSearchRequest,
)
from core.recall.canonical import (
    SESSION_RECALL_DEFAULT_ROLES,
)
from core.recall.sqlite_fts import SqliteFtsRecallBackend
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import (
    ChatSessionManager,
    SessionAddress,
)
from core.tools._argument_repair import load_json_value, normalize_schema_value
from core.tools._session_recall_results import (
    SESSION_SEARCH_DEFAULT_LIMIT as SESSION_SEARCH_DEFAULT_LIMIT,
)
from core.tools._session_recall_results import (
    SESSION_SEARCH_RESULT_MAX_BYTES as SESSION_SEARCH_RESULT_MAX_BYTES,
)
from core.tools._session_recall_results import (
    _render_search_page,
    _search_context_for_hits,
    _serialized_result_bytes,
    _SessionSearchError,
)
from core.tools.contracts import ToolContractError
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    display_notice,
    display_results,
    display_text,
    result_count_fact_builder,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone

_LOGGER = get_logger("tools.session_search")

SESSION_SEARCH_TOOL_NAME = "session_search"
_TOLERATED_VALUE_SCHEMAS = {
    "limit": {"type": "integer"},
    "include_subagents": {"type": "boolean"},
}
_SEARCH_INCLUDE_SUBAGENTS_DESCRIPTION = (
    "Include delegated Sessions owned by the selected Agent. To search another Agent, "
    "set agent_id too. Omit to exclude delegated Sessions."
)
_DESCRIPTION_SUFFIX = (
    "Searches User and Assistant text and labeled conversation summaries in past Sessions. "
    "Returns matching excerpts with selected conversation context, not full transcripts. "
    "Tool Results and reasoning are not searched."
)
SESSION_SEARCH_TOOL_DESCRIPTION = (
    f"{SqliteFtsRecallBackend.search_capabilities().tool_summary} {_DESCRIPTION_SUFFIX}"
)


def build_session_search_parameters(recall_backend: Any | None = None) -> JsonObject:
    query_description = SqliteFtsRecallBackend.search_capabilities().query_description
    if recall_backend is not None:
        capabilities = _search_capabilities(recall_backend)
        query_description = capabilities.query_description or (capabilities.guidance)
    return {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "description": query_description,
            },
            "period": {
                "type": "string",
                "minLength": 2,
                "description": (
                    "Time range as ISO-8601 start/end, for example 2026-07-01/2026-07-31. "
                    "Both ends are included and either may be empty; a single date or month "
                    "means all of it. Dates and times without an offset are local time. Omit "
                    "for all dates. Filters matches; selected context may fall outside the range."
                ),
            },
            "agent_id": {
                "type": "string",
                "minLength": 1,
                "description": "Id or name of the Agent whose Sessions to search, such as an "
                "Agent the user names. Omit for the current Agent.",
            },
            "session_id": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Session id from a result or the user, to search within that past "
                    "conversation. "
                    "Omit to search across Sessions. The current Session cannot be searched."
                ),
            },
            "include_subagents": {
                "type": "boolean",
                "description": _SEARCH_INCLUDE_SUBAGENTS_DESCRIPTION,
            },
        },
        "required": ["query"],
    }


SESSION_SEARCH_TOOL_PARAMETERS = build_session_search_parameters()


def build_session_search_description(recall_backend: Any) -> str:
    capabilities = _search_capabilities(recall_backend)
    if capabilities.tool_summary is not None:
        return f"{capabilities.tool_summary} {_DESCRIPTION_SUFFIX}"
    return f"Search past conversations. {_DESCRIPTION_SUFFIX} {capabilities.guidance}"


@dataclass(frozen=True)
class _Zone:
    """The timezone that reads dates and times given without an offset."""

    tz: tzinfo
    name: str


_UTC_ZONE = _Zone(UTC, "UTC")


@dataclass(frozen=True)
class _Period:
    since: datetime | None
    until: datetime | None
    # The inclusive range searched, as the Model should read it back.
    text: str


# Each Identity Agent as (id, display name), built-in Agents included; read off the Event Loop.
AgentRoster = Callable[[], Sequence[tuple[str, str]]]
# Whether the calling Run can load the named Skill now; wired to ``skill_loadable``.
SkillCheck = Callable[[ToolContext, str], Awaitable[bool]]
# The Skill that searches Sessions beyond session_search, Tool Results included.
_SESSION_DOCS_SKILL = "vbot-docs"


def make_session_search_handler(
    recall_backend: Any,
    sessions: ChatSessionManager | None = None,
    timezone_name_loader: Callable[[], str] | None = None,
    agent_roster: AgentRoster | None = None,
    skill_check: SkillCheck | None = None,
    secret_masker_for: Callable[[ToolContext], SecretMasker] | None = None,
):
    resolved_sessions = sessions or _backend_sessions(recall_backend)

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return await session_search_handler(
            context,
            arguments,
            recall_backend,
            sessions=resolved_sessions,
            timezone_name_loader=timezone_name_loader,
            agent_roster=agent_roster,
            skill_check=skill_check,
            secret_masker_for=secret_masker_for,
        )

    return handler


async def session_search_handler(
    context: ToolContext,
    arguments: JsonObject,
    recall_backend: Any,
    *,
    sessions: ChatSessionManager | None = None,
    timezone_name_loader: Callable[[], str] | None = None,
    agent_roster: AgentRoster | None = None,
    skill_check: SkillCheck | None = None,
    secret_masker_for: Callable[[ToolContext], SecretMasker] | None = None,
) -> JsonObject:
    """Search past Sessions.

    ``timezone_name_loader`` returns the configured IANA timezone that reads
    period dates and times without an offset; without it they read as UTC.
    ``agent_roster`` lets ``agent_id`` name an Identity Agent by its display
    name; without it only Agent ids that own Sessions are accepted.
    ``skill_check`` lets an empty result name the Skill that searches further.
    """
    started = time.perf_counter()
    resolved_sessions = sessions or _backend_sessions(recall_backend)
    resolved_name = _backend_name(recall_backend)
    try:
        # The loader reads Settings; keep that file access off the Event Loop.
        zone = (
            await run_tool_worker(_local_zone, timezone_name_loader)
            if timezone_name_loader is not None
            else _UTC_ZONE
        )
        arguments = _normalize_search_arguments(arguments, zone)
        if not isinstance(arguments, dict):
            raise _SessionSearchError("invalid_arguments", "arguments must be an object")
        _validate_session_search_fields(arguments, zone)
        capabilities = _search_capabilities(recall_backend)
        data = await _search_sessions(
            context,
            arguments,
            recall_backend,
            capabilities,
            resolved_sessions,
            zone,
            agent_roster,
            skill_check,
            secret_masker_for,
        )
        result = tool_success(data)
        _LOGGER.debug(
            "Searched Sessions (backend=%s count=%s has_more=%s formatted_bytes=%s duration_ms=%s)",
            resolved_name,
            len(data.get("items", [])) if isinstance(data.get("items"), list) else 0,
            data.get("has_more", False),
            _serialized_result_bytes(data),
            round((time.perf_counter() - started) * 1000),
        )
        return result
    except RecallSearchError as error:
        return tool_failure(error.code, _backend_error_message(error))
    except _SessionSearchError as error:
        return tool_failure(error.code, str(error))
    except Exception:
        _LOGGER.error("session_search failed unexpectedly", exc_info=True)
        return tool_failure(
            "session_search_error",
            "Session search failed to read saved conversations. This is not a no-match result. "
            "Use another available way to inspect the saved conversations, or report the failure.",
        )


def _backend_error_message(error: RecallSearchError) -> str:
    if error.code == "semantic_unavailable":
        return (
            "Semantic search is unavailable. Changing query terms will not restore it. "
            "Use another available way to read saved conversations, or ask for the search "
            "configuration or service to be checked."
        )
    if error.code == "hybrid_unavailable":
        return (
            "Both keyword and semantic search are unavailable. Use another available way "
            "to read saved conversations, or report that search is unavailable."
        )
    if error.code == "stale_cursor":
        return "Saved conversations changed during search. Repeat the search to use current data."
    return (
        "Session search failed. Use another available way to read saved "
        "conversations, or report the failure."
    )


def register_session_search_tool(
    registry: ToolRegistry,
    recall_backend: Any,
    sessions: ChatSessionManager | None = None,
    *,
    timezone_name_loader: Callable[[], str] | None = None,
    agent_roster: AgentRoster | None = None,
    skill_check: SkillCheck | None = None,
) -> None:
    if isinstance(recall_backend, ChatSessionManager):
        sessions = recall_backend
        recall_backend = CanonicalSessionRecallBackend(recall_backend)
    registry.register(
        SESSION_SEARCH_TOOL_NAME,
        build_session_search_description(recall_backend),
        build_session_search_parameters(recall_backend),
        make_session_search_handler(
            recall_backend,
            sessions,
            timezone_name_loader,
            agent_roster,
            skill_check,
            registry.secret_masker_for,
        ),
        summary="Search past conversations.",
        family="sessions",
        open_input_schema=True,
        handler_validates_arguments=True,
        result_schema={
            "type": "object",
            "required": ["items", "has_more"],
        },
        parallel_safe=True,
        announce_changes=("description", "parameters.query"),
        display=ToolDisplay(
            parts_builder=_display_search_parts,
            fact_builder=result_count_fact_builder("items", at_least_field="has_more"),
            hidden_argument_keys=("query",),
            detail_builder=_session_search_details,
        ),
    )


async def _search_sessions(
    context: ToolContext,
    arguments: JsonObject,
    recall_backend: Any,
    capabilities: RecallSearchCapabilities,
    sessions: ChatSessionManager | None,
    zone: _Zone,
    agent_roster: AgentRoster | None = None,
    skill_check: SkillCheck | None = None,
    secret_masker_for: Callable[[ToolContext], SecretMasker] | None = None,
) -> JsonObject:
    query = _required_string(arguments, "query")
    requested = _optional_string(arguments.get("agent_id"))
    agent_id, agent_note = await _resolve_agent_id(requested, context, sessions, agent_roster)
    confined = _confined_to_tree(context)
    if agent_id != context.agent_id and context.permissions.restricted:
        # The rules confine what this Session reads; another Agent's conversations
        # can hold what they keep from it.
        raise _SessionSearchError(
            "permission_denied",
            f'agent_id "{requested}" names another Agent. '
            + (
                f"{_TREE_SCOPE} Omit agent_id."
                if confined
                else "Under your permission rules, session_search searches only your own "
                "Agent's Sessions, including its Sub-Agent Sessions with include_subagents. "
                "Omit agent_id."
            ),
        )
    session_id = _optional_string(arguments.get("session_id"))
    if agent_id == context.agent_id and session_id == context.session_id:
        raise _SessionSearchError(
            "current_session_unavailable",
            "session_id refers to the current conversation, which session_search excludes. "
            "Use the Messages already in your context. To find past conversations, omit "
            "session_id or use a past Session id.",
        )
    roles = SESSION_RECALL_DEFAULT_ROLES
    match_mode = capabilities.default_match
    raw_order = capabilities.default_order
    period = _parse_period(arguments.get("period"), zone)
    since, until = (period.since, period.until) if period is not None else (None, None)
    limit, notes = _limit(arguments.get("limit"))
    if agent_note is not None:
        notes.append(agent_note)
    if sessions is None:
        raise _SessionSearchError(
            "session_search_unavailable",
            "Saved Session data is unavailable. Changing the query will not restore access; "
            "report this limitation if no other way to read the saved conversations is available.",
        )
    include_subagents = arguments.get("include_subagents") is True
    # Backends admit only Recall-visible Sessions; the current conversation is
    # excluded explicitly because it belongs to the searching Agent.
    excluded_session_ids = (context.session_id,) if agent_id == context.agent_id else ()
    tree: frozenset[str] | None = None
    if confined:
        members, outside = await sessions.run_async(_own_tree, sessions, context)
        tree = members
        if session_id is not None and session_id not in members:
            raise _SessionSearchError(
                "permission_denied",
                f'session_id "{session_id}" is outside this conversation. {_TREE_SCOPE} '
                "Omit session_id.",
            )
        # The tree is mostly Sub-Agent Sessions; every other Session stays out
        # through the exclusions every backend applies, and the recheck below.
        include_subagents = True
        excluded_session_ids = (*excluded_session_ids, *outside)
        notes.append(
            "Under the permission rules you inherited, this search covered only your own "
            "Agent's Sessions in this conversation's Sub-Agent tree."
        )
    request = RecallSearchRequest(
        agent_id=agent_id,
        project_id=context.project_id,
        session_id=session_id,
        query=query,
        since=since,
        until=until,
        roles=roles,
        match_mode=match_mode,  # type: ignore[arg-type]
        order=str(raw_order),  # type: ignore[arg-type]
        offset=0,
        limit=limit,
        snapshot_id=None,
        excluded_session_ids=excluded_session_ids,
        include_subagents=include_subagents,
    )
    page = await _call_search_page(recall_backend, request)
    hits, targets, session_contexts = await run_tool_worker(
        _search_context_for_hits,
        list(page.hits),
        agent_id=agent_id,
        project_id=context.project_id,
        sessions=sessions,
        include_subagents=include_subagents,
        excluded_session_ids=excluded_session_ids,
        allowed_session_ids=tree,
        masker=secret_masker_for(context) if secret_masker_for else EMPTY_MASKER,
    )
    if len(hits) != len(page.hits):
        page = replace(page, hits=tuple(hits))
    # Another Agent's Sessions are open to this search: say so when it finds nothing.
    other_agents_searchable = (
        requested is None and context.project_id is None and not context.permissions.restricted
    )
    other_agents: str | None = None
    docs_skill: str | None = None
    if not hits:
        if other_agents_searchable and agent_roster is not None:
            roster = await run_tool_worker(agent_roster)
            other_agents = _agent_choices(
                [agent for agent, _ in roster if agent != context.agent_id], dict(roster)
            )
        # Permission Rules keep the Skill's script from the Session database.
        if (
            skill_check is not None
            and not context.permissions.restricted
            and await skill_check(context, _SESSION_DOCS_SKILL)
        ):
            docs_skill = _SESSION_DOCS_SKILL
    data = _render_search_page(
        page,
        targets,
        session_contexts,
        project_id=context.project_id,
        agent_id=agent_id,
        period=period.text if period is not None else None,
        limit=limit,
        notes=notes,
        filtered=period is not None or session_id is not None,
        other_agents_searchable=other_agents_searchable,
        other_agents=other_agents or None,
        docs_skill=docs_skill,
    )
    return data


async def _resolve_agent_id(
    requested: str | None,
    context: ToolContext,
    sessions: ChatSessionManager | None,
    agent_roster: AgentRoster | None,
) -> tuple[str, str | None]:
    """Return the Agent id *requested* names, with a note when a display name was read.

    An exact or case-folded id of an Agent or Session owner wins; otherwise one
    Identity Agent whose display name matches, ignoring case. A value nothing
    matches is returned unchanged under restrictive permission rules, whose
    refusal follows, and refused otherwise with the Agents it could name.
    """
    if requested is None or requested == context.agent_id:
        return context.agent_id, None
    roster: Sequence[tuple[str, str]] = ()
    if agent_roster is not None and context.project_id is None:
        roster = await run_tool_worker(agent_roster)
    owners: list[str] = []
    if sessions is not None:
        owners = await sessions.run_async(
            sessions.list_agent_ids, context.project_id, exclude_owner_managed=True
        )
    ids = {agent_id.casefold(): agent_id for agent_id in [*owners, *(a for a, _ in roster)]}
    ids.setdefault(context.agent_id.casefold(), context.agent_id)
    if requested.casefold() in ids:
        return ids[requested.casefold()], None
    named = [
        (agent_id, name) for agent_id, name in roster if name.casefold() == requested.casefold()
    ]
    if len(named) == 1:
        agent_id, name = named[0]
        return agent_id, f'agent_id "{requested}" was read as the Agent {agent_id} ({name}).'
    if context.permissions.restricted:
        return requested, None
    if named:
        raise _SessionSearchError(
            "unknown_agent",
            f'Nothing was searched. Several Agents have the name "{requested}": '
            f"{', '.join(agent_id for agent_id, _ in named)}. Set agent_id to one of these ids.",
        )
    choices = _agent_choices(ids.values(), dict(roster))
    if context.project_id is None:
        raise _SessionSearchError(
            "unknown_agent",
            f'Nothing was searched. No Agent has the id or name "{requested}". Agents: {choices}.',
        )
    raise _SessionSearchError(
        "unknown_agent",
        f'Nothing was searched. No Agent of this Project has Sessions under the id "{requested}". '
        f"Agents with Sessions here: {choices}.",
    )


def _agent_choices(agent_ids: Iterable[str], names: dict[str, str]) -> str:
    """Agent ids in order, each with its display name where it has one."""
    return ", ".join(
        f"{agent_id} ({names[agent_id]})" if names.get(agent_id) else agent_id
        for agent_id in sorted(set(agent_ids))
    )


# What a Session under an inherited ceiling can search, for its refusals.
_TREE_SCOPE = (
    "Under the permission rules you inherited, session_search searches only your own "
    "Agent's Sessions in this conversation's Sub-Agent tree."
)


def _confined_to_tree(context: ToolContext) -> bool:
    """Whether the Run inherited a ceiling: then only its own conversation tree is searchable.

    A Sub-Agent or Cron Session bounded by whoever caused it could otherwise
    pass on what its Agent's unrestricted Sessions hold. An Agent restricted
    only by its own rules keeps searching all of its Sessions.
    """
    return any(layer.source != "agent" for layer in context.permissions.layers)


def _own_tree(
    sessions: ChatSessionManager, context: ToolContext
) -> tuple[frozenset[str], tuple[str, ...]]:
    """Blocking: the caller's Sessions in its conversation tree, and its other live Sessions.

    The tree is the farthest live ancestor and every Sub-Agent Session below it,
    as the Scratch Area places them; an unreadable link fails the search.
    """
    # Imported here: the Sub-Agent package imports the Tools.
    from core.subagents.links import ancestors, descendants

    address = SessionAddress(
        project_id=context.project_id, agent_id=context.agent_id, session_id=context.session_id
    )
    chain = ancestors(sessions, address, strict=True)
    root = chain[-1] if chain else address
    members = (root, *(link.session for link in descendants(sessions, root, strict=True)))
    tree = frozenset(
        member.session_id
        for member in members
        if member.agent_id == context.agent_id
        and (member.project_id or None) == (context.project_id or None)
    )
    outside = tuple(
        revision.address.session_id
        for revision in sessions.list_history_revisions(context.agent_id, context.project_id)
        if revision.address.session_id not in tree
    )
    return tree, outside


def _limit(value: Any) -> tuple[int, list[str]]:
    """The requested hit count (validated before) capped at the Tool's maximum."""
    if value is None:
        return SESSION_SEARCH_DEFAULT_LIMIT, []
    requested = int(value)
    if requested > SESSION_SEARCH_DEFAULT_LIMIT:
        return SESSION_SEARCH_DEFAULT_LIMIT, [
            f"limit is at most {SESSION_SEARCH_DEFAULT_LIMIT}; this search returned up to "
            f"{SESSION_SEARCH_DEFAULT_LIMIT} matches."
        ]
    return requested, []


async def _call_search_page(backend: Any, request: RecallSearchRequest) -> RecallSearchPage:
    method = backend.search_page
    if inspect.iscoroutinefunction(method):
        result = await method(request)
    else:
        result = await run_tool_worker(method, request)
        if inspect.isawaitable(result):
            result = await result
    if not isinstance(result, RecallSearchPage):
        raise _SessionSearchError(
            "invalid_backend_result",
            "Session search returned an unusable result. Report the search "
            "failure; do not treat it as an empty search.",
        )
    return result


def _search_capabilities(backend: Any) -> RecallSearchCapabilities:
    method = getattr(backend, "search_capabilities", None)
    if callable(method):
        result = method()
        if isinstance(result, RecallSearchCapabilities):
            return result
    raise _SessionSearchError(
        "invalid_backend",
        "Session search is not correctly configured. Report the "
        "configuration problem; changing the query will not fix it.",
    )


def _backend_sessions(backend: Any) -> ChatSessionManager | None:
    value = getattr(backend, "sessions", None)
    return value if isinstance(value, ChatSessionManager) else None


def _backend_name(backend: Any) -> str:
    known = {
        "CanonicalSessionRecallBackend": RECALL_BACKEND_CANONICAL_SCAN,
        "SqliteFtsRecallBackend": "sqlite_fts",
        "VectorRecallBackend": "vector",
        "HybridRecallBackend": "hybrid",
    }
    class_name = backend.__class__.__name__
    return known.get(class_name, class_name.removesuffix("RecallBackend").lower() or "backend")


def _normalize_search_arguments(arguments: Any, zone: _Zone = _UTC_ZONE) -> JsonObject:
    """Recover clear search intent without dropping meaningful instructions."""
    if isinstance(arguments, str):
        try:
            arguments = load_json_value(arguments)
        except ValueError as error:
            raise _SessionSearchError(
                "invalid_arguments", "Provide search arguments as an object with query text."
            ) from error
    if not isinstance(arguments, dict):
        raise _SessionSearchError(
            "invalid_arguments", "Provide search arguments as an object with query text."
        )
    values = dict(arguments)
    entries: list[tuple[str, Any]] = []
    for wrapper in ("request", "search"):
        if wrapper in values:
            entries.extend(_normalize_search_arguments(values.pop(wrapper), zone).items())
    entries.extend(values.items())
    fields = (
        "query",
        "period",
        "agent_id",
        "session_id",
        "include_subagents",
        "limit",
        "since",
        "until",
    )
    spellings = {key.replace("_", ""): key for key in fields}
    spellings.update(
        q="query",
        qurey="query",
        searchquery="query",
        agent="agent_id",
        session="session_id",
        maxresults="limit",
        topk="limit",
    )
    normalized: JsonObject = {}
    supplied: dict[str, tuple[str, Any]] = {}
    for key, value in entries:
        given = value
        spelling = str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")
        if spelling in {"action", "operation"}:
            if isinstance(value, str) and value.strip().casefold() == "search":
                continue
            raise _SessionSearchError(
                "invalid_arguments",
                "This Tool searches conversation text. Use query for search; use another "
                "available way to list Sessions or read a full transcript.",
            )
        field = spellings.get(spelling)
        if field is None:
            field = str(key)
        if field in _TOLERATED_VALUE_SCHEMAS:
            schema = _TOLERATED_VALUE_SCHEMAS[field]
            value = normalize_schema_value(
                value, schema, root_schema=schema, root_validator=Draft202012Validator(schema)
            )
        if (
            field in {"query", "agent_id", "session_id"}
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            value = str(value)
        if field in {"query", "agent_id", "session_id"} and isinstance(value, str):
            value = value.strip()
        if field in normalized and normalized[field] != value:
            raise _SessionSearchError(
                "invalid_arguments",
                str(
                    ToolContractError.conflicting_values(
                        field, supplied[field], (key, given), tool_name="session_search"
                    )
                ),
            )
        normalized[field] = value
        supplied.setdefault(field, (key, given))
    # Empty known selections have an owner-defined omission meaning, but only
    # after every alias has been compared. Unknown effects remain present.
    for field in fields:
        if field != "query" and field in normalized and normalized[field] in (None, ""):
            del normalized[field]
    if "since" in normalized or "until" in normalized:
        start, end = normalized.pop("since", ""), normalized.pop("until", "")
        if not isinstance(start, str) or not isinstance(end, str):
            raise _SessionSearchError(
                "invalid_arguments", "Use ISO-8601 dates for the search period."
            )
        interval = f"{start}/{end}"
        if "period" in normalized and _period_bounds(normalized["period"], zone) != (
            _period_bounds(interval, zone)
        ):
            raise _SessionSearchError(
                "invalid_arguments",
                "Provide one time range using period; remove the competing since/until range.",
            )
        normalized["period"] = interval
    return normalized


_PAGING_FIELDS = frozenset({"page", "offset", "cursor", "next_cursor"})


def _validate_session_search_fields(arguments: JsonObject, zone: _Zone = _UTC_ZONE) -> None:
    allowed = {"query", "period", "agent_id", "session_id", "include_subagents", "limit"}
    unsupported = sorted(set(arguments) - allowed)
    if unsupported:
        paging = (
            " There are no result pages; narrow query, period or session_id to see other matches."
            if _PAGING_FIELDS.intersection(unsupported)
            else ""
        )
        raise _SessionSearchError(
            "invalid_arguments",
            f"Unsupported arguments: {', '.join(unsupported)}. Use query with optional period, "
            "agent_id, session_id and include_subagents. This Tool searches text; it cannot "
            f"list Sessions or read a full transcript.{paging}",
        )
    _required_string(arguments, "query")
    for key in ("agent_id", "session_id"):
        if key in arguments:
            _required_string(arguments, key)
    if "period" in arguments:
        _parse_period(arguments["period"], zone)
    if "include_subagents" in arguments and not isinstance(arguments["include_subagents"], bool):
        raise _SessionSearchError("invalid_arguments", "include_subagents must be a boolean")
    limit = arguments.get("limit")
    if "limit" in arguments and (
        not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
    ):
        raise _SessionSearchError(
            "invalid_arguments",
            f"limit must be a whole number from 1 to {SESSION_SEARCH_DEFAULT_LIMIT}; omit it "
            f"for up to {SESSION_SEARCH_DEFAULT_LIMIT} matches.",
        )


def _required_string(arguments: JsonObject, key: str) -> str:
    value = _optional_string(arguments.get(key))
    if value is None:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{key} must contain text."
            + (
                " Provide words to search for; this Tool has no listing mode."
                if key == "query"
                else f" Omit {key} when no specific target is needed."
            ),
        )
    return value


def _optional_string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _local_zone(timezone_name_loader: Callable[[], str] | None) -> _Zone:
    if timezone_name_loader is None:
        return _UTC_ZONE
    try:
        name = timezone_name_loader()
        return _Zone(named_timezone(name), name)
    except ZoneInfoNotFoundError, ValueError, OSError:
        _LOGGER.warning("session_search could not load the configured timezone; using UTC")
        return _UTC_ZONE


_MONTH = re.compile(r"\d{4}-\d{2}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_datetime(
    value: str, name: str, *, end_of_range: bool, zone: _Zone
) -> tuple[datetime, bool]:
    """Parse one period endpoint; also report whether it was read in local time.

    A date or month covers all of it; a value without an offset is local time.
    """
    raw = value.strip()
    try:
        if _MONTH.fullmatch(raw) or _DAY.fullmatch(raw):
            year, month = int(raw[:4]), int(raw[5:7])
            if len(raw) == 10:
                first = last = date.fromisoformat(raw)
            else:
                first = date(year, month, 1)
                last = date(year, month, calendar.monthrange(year, month)[1])
            day, boundary = (
                (last, datetime_time.max) if end_of_range else (first, datetime_time.min)
            )
            return datetime.combine(day, boundary, tzinfo=zone.tz), True
        parsed = datetime.fromisoformat(raw[:-1] + "Z" if raw.endswith("z") else raw)
    except ValueError as error:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{name} '{raw}' is not an ISO-8601 date or time, such as 2026-07-01 or "
            "2026-07-01T09:00.",
        ) from error
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone.tz), True
    return parsed, False


def _parse_period(value: Any, zone: _Zone = _UTC_ZONE) -> _Period | None:
    """Resolve a period to UTC bounds plus the range text the result states."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _SessionSearchError(
            "invalid_arguments", "period must be an ISO-8601 start/end interval"
        )
    raw = value.strip()
    if "/" not in raw and (_MONTH.fullmatch(raw) or _DAY.fullmatch(raw)):
        raw = f"{raw}/{raw}"
    if raw.count("/") != 1:
        hint = f' For everything from {raw} on, use "{raw}/".' if "/" not in raw else ""
        raise _SessionSearchError(
            "invalid_arguments",
            "period must use start/end, such as 2026-07-01/2026-07-31. Omit "
            f"period to search all dates.{hint}",
        )
    start_raw, end_raw = (part.strip() for part in raw.split("/", 1))
    if not start_raw and not end_raw:
        raise _SessionSearchError("invalid_arguments", "period must contain at least one endpoint")
    start = _endpoint(start_raw, "period start", end_of_range=False, zone=zone)
    end = _endpoint(end_raw, "period end", end_of_range=True, zone=zone)
    if start is not None and end is not None and start[0] > end[0]:
        start = _endpoint(end_raw, "period start", end_of_range=False, zone=zone)
        end = _endpoint(start_raw, "period end", end_of_range=True, zone=zone)
    local = any(bound is not None and bound[1] for bound in (start, end))
    text = "/".join(
        bound[0].isoformat(timespec="seconds") if bound is not None else ""
        for bound in (start, end)
    )
    return _Period(
        since=start[0].astimezone(UTC) if start is not None else None,
        until=end[0].astimezone(UTC) if end is not None else None,
        text=f"{text} ({zone.name})" if local else text,
    )


def _endpoint(
    raw: str, name: str, *, end_of_range: bool, zone: _Zone
) -> tuple[datetime, bool] | None:
    if not raw:
        return None
    return _parse_datetime(raw, name, end_of_range=end_of_range, zone=zone)


def _period_bounds(value: Any, zone: _Zone) -> tuple[datetime | None, datetime | None]:
    period = _parse_period(value, zone)
    return (period.since, period.until) if period is not None else (None, None)


def _display_search_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    """Show the query the call searched for as the row's value."""
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        return ()
    return (ToolDisplayPart(query, truncate="never", tooltip="none"),)


_HIT_KINDS = {"user": "User", "assistant": "Assistant"}
_CONTENT_KINDS = {"conversation_excerpt": "Conversation", "compaction_summary": "Summary"}


def _session_search_details(arguments: JsonObject, result: JsonObject | None) -> list[JsonObject]:
    """Show the user the query and each match with its conversation, time and excerpt."""
    blocks = [display_text("query", source="arguments", path=("query",))]
    data = result.get("data") if isinstance(result, dict) and result.get("ok") is True else None
    if not isinstance(data, dict):
        return blocks
    raw_items = data.get("items")
    items = (
        [item for item in raw_items if isinstance(item, dict)]
        if isinstance(raw_items, list)
        else []
    )
    if not items:
        blocks.append(display_notice("info", "No saved conversation matched the search."))
    else:
        titles = {
            descriptor.get("session_id"): descriptor.get("title")
            for descriptor in data.get("sessions") or []
            if isinstance(descriptor, dict)
        }
        blocks.append(display_results([_match_display(item, titles) for item in items]))
    if data.get("has_more") is True:
        blocks.append(display_notice("info", "Additional search candidates are not shown."))
    if data.get("degraded") is True:
        blocks.append(
            display_notice("warning", "The search ran in a reduced mode; matches may be missing.")
        )
    return blocks


def _match_display(item: JsonObject, titles: dict[Any, Any]) -> dict[str, str | None]:
    title = titles.get(item.get("session_id"))
    kind = _CONTENT_KINDS.get(str(item.get("content_kind"))) or _HIT_KINDS.get(
        str(item.get("role"))
    )
    if item.get("include_subagents") is True:
        kind = f"{kind} · Sub-Agent" if kind else "Sub-Agent"
    if item.get("match_kind") == "semantic_candidate":
        kind = f"{kind} · Semantic candidate" if kind else "Semantic candidate"
    excerpt = item.get("excerpt")
    text = None
    if isinstance(excerpt, dict) and isinstance(excerpt.get("text"), str):
        text = excerpt["text"].strip()
        if text and excerpt.get("leading_truncated") is True:
            text = f"…{text}"
        if text and excerpt.get("trailing_truncated") is True:
            text = f"{text}…"
    timestamp = item.get("timestamp")
    return {
        "title": title if isinstance(title, str) and title.strip() else "Untitled conversation",
        "meta": kind,
        "time": timestamp if isinstance(timestamp, str) else None,
        "text": text,
    }


__all__ = [
    "SESSION_SEARCH_DEFAULT_LIMIT",
    "SESSION_SEARCH_RESULT_MAX_BYTES",
    "SESSION_SEARCH_TOOL_DESCRIPTION",
    "SESSION_SEARCH_TOOL_NAME",
    "SESSION_SEARCH_TOOL_PARAMETERS",
    "build_session_search_description",
    "build_session_search_parameters",
    "make_session_search_handler",
    "register_session_search_tool",
    "session_search_handler",
]
