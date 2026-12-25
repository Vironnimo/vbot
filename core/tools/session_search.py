"""Conversation search with bounded canonical context."""

from __future__ import annotations

import calendar
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, tzinfo
from datetime import time as datetime_time
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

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
    recall_visibilities,
)
from core.sessions.errors import SessionPageTooLargeError
from core.tools._named_zones import local_readings
from core.tools._programmatic_results import result_too_large
from core.tools._session_recall_results import (
    SESSION_SEARCH_RESULT_MAX_BYTES as SESSION_SEARCH_RESULT_MAX_BYTES,
)
from core.tools._session_recall_results import (
    _render_search_page,
    _search_context_for_hits,
    _search_result_text,
    _serialized_result_bytes,
    _SessionSearchError,
)
from core.tools._session_search_arguments import (
    SESSION_SEARCH_DEFAULT_LIMIT as SESSION_SEARCH_DEFAULT_LIMIT,
)
from core.tools._session_search_arguments import (
    alias_interval,
    keyword_query,
)
from core.tools._session_search_arguments import (
    normalize_search_arguments as _normalize_search_arguments,
)
from core.tools.contracts import ToolContractError, compile_tool_contract, ignored_fields_note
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
from core.utils.timestamps import named_timezone, parse_schedule_datetime

_LOGGER = get_logger("tools.session_search")

SESSION_SEARCH_TOOL_NAME = "session_search"
_HIDDEN_PARAMETERS: dict[str, JsonObject] = {
    "limit": {"type": "integer", "minimum": 1},
    "since": {"type": "string"},
    "until": {"type": "string"},
}
_SEARCH_INCLUDE_SUBAGENTS_DESCRIPTION = (
    "Include the selected Agent's Sub-Agent Sessions. Omit to include them only when "
    "session_id selects one or Permission Rules confine the search to a conversation tree."
)
_DESCRIPTION_SUFFIX = (
    "Returns excerpts from User and Assistant Messages and labeled summaries with selected "
    "context. Excludes the current Session, Tool Results and reasoning."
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
                "description": (
                    "Inclusive ISO-8601 start/end, such as 2026-07-01/. Either end can be open. "
                    "A date or month alone covers all of it. Values without an offset use local "
                    "time. Omit for all dates."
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
                    "Exact Session id from a result or the user. "
                    "Omit to search across past Sessions."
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
_DIRECT_CALL_CONTRACT = compile_tool_contract(
    name=SESSION_SEARCH_TOOL_NAME,
    input_schema=SESSION_SEARCH_TOOL_PARAMETERS,
    require_closed_input=False,
)


def build_session_search_description(recall_backend: Any) -> str:
    capabilities = _search_capabilities(recall_backend)
    if capabilities.tool_summary is not None:
        return f"{capabilities.tool_summary} {_DESCRIPTION_SUFFIX}"
    return f"Search past conversations. {_DESCRIPTION_SUFFIX}"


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


# Agent ids and display names in the requested Project or Identity scope.
AgentRoster = Callable[[str | None], Sequence[tuple[str, str]]]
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
    *,
    _arguments_prepared: bool = False,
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
            _arguments_prepared=_arguments_prepared,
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
    _arguments_prepared: bool = False,
) -> JsonObject:
    """Search past Sessions.

    ``timezone_name_loader`` returns the configured IANA timezone that reads
    period dates and times without an offset; without it they read as UTC.
    ``agent_roster`` resolves display names in the caller's Agent scope.
    ``skill_check`` checks availability of the extended Session inspection Skill.
    """
    started = time.perf_counter()
    resolved_sessions = sessions or _backend_sessions(recall_backend)
    resolved_name = _backend_name(recall_backend)
    try:
        call_note = context.ignored_fields_note if _arguments_prepared else None
        if not _arguments_prepared:
            # Direct handler callers do not pass through ToolRegistry.dispatch.
            repaired = _DIRECT_CALL_CONTRACT.normalize_arguments(
                _normalize_search_arguments(arguments)
            )
            arguments, ignored = _DIRECT_CALL_CONTRACT.drop_inert_fields(
                repaired, unadvertised=_HIDDEN_PARAMETERS
            )
            _DIRECT_CALL_CONTRACT.validate_arguments(arguments, unadvertised=_HIDDEN_PARAMETERS)
            if ignored:
                call_note = ignored_fields_note(SESSION_SEARCH_TOOL_NAME, ignored)
        # The loader reads Settings; keep that file access off the Event Loop.
        zone = (
            await run_tool_worker(_local_zone, timezone_name_loader)
            if timezone_name_loader is not None
            else _UTC_ZONE
        )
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
            call_note=call_note,
        )
        if context.programmatic:
            emitted = data
        else:
            context.add_display_count(
                len(data["items"]), "results", at_least=bool(data["items"] and data["has_more"])
            )
            context.presentation_details.extend(_search_display_results(data))
            emitted = _search_result_text(data)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Searched Sessions (backend=%s count=%s has_more=%s "
                "formatted_bytes=%s duration_ms=%s)",
                resolved_name,
                len(data["items"]),
                data["has_more"],
                await run_tool_worker(_serialized_result_bytes, emitted),
                round((time.perf_counter() - started) * 1000),
            )
        if call_note and not _arguments_prepared:
            emitted["note"] = call_note
        return tool_success(emitted)
    except SessionPageTooLargeError:
        return result_too_large()
    except ToolContractError as error:
        return tool_failure("invalid_arguments", str(error))
    except RecallSearchError as error:
        message = _backend_error_message(error)
        if error.code != "stale_cursor":
            message += await _read_hint(context, skill_check)
        return tool_failure(error.code, message)
    except _SessionSearchError as error:
        message = str(error)
        if error.code in {
            "current_session_unavailable",
            "session_search_unavailable",
            "invalid_backend_result",
            "invalid_backend",
        }:
            message += await _read_hint(context, skill_check)
        return tool_failure(error.code, message)
    except Exception:
        _LOGGER.error("session_search failed unexpectedly", exc_info=True)
        return tool_failure(
            "session_search_error",
            "Session search failed to read saved conversations."
            + await _read_hint(context, skill_check),
        )


def _backend_error_message(error: RecallSearchError) -> str:
    if error.code == "semantic_unavailable":
        return "Semantic search is unavailable. Changing the query cannot restore it."
    if error.code == "hybrid_unavailable":
        return "Both keyword and semantic search are unavailable."
    if error.code == "stale_cursor":
        return "Saved conversations changed during search. Repeat the search to use current data."
    return "Session search failed to read saved conversations."


async def _docs_skill(context: ToolContext, skill_check: SkillCheck | None) -> str | None:
    if (
        skill_check is None
        or context.permissions.restricted
        or context.ssh_directory is not None
        or not context.can_call("bash")
        or not context.can_call("skill")
    ):
        return None
    try:
        if await skill_check(context, _SESSION_DOCS_SKILL):
            return _SESSION_DOCS_SKILL
    except Exception:
        _LOGGER.warning("Could not check the Session inspection Skill", exc_info=True)
    return None


async def _read_hint(context: ToolContext, skill_check: SkillCheck | None) -> str:
    if await _docs_skill(context, skill_check):
        return (
            ' To read saved Messages, call skill with name "vbot-docs" '
            'and file_path "references/session-search.md".'
        )
    return " Tell the user which part of the saved conversation you could not verify."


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
            _arguments_prepared=True,
        ),
        summary="Search past conversations.",
        family="sessions",
        open_input_schema=True,
        argument_normalizer=_normalize_search_arguments,
        unadvertised_parameters=_HIDDEN_PARAMETERS,
        result_schema={
            "type": "object",
            "required": ["agent_id"],
        },
        parallel_safe=True,
        announce_changes=("description", "parameters.query", "parameters.include_subagents"),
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
    *,
    call_note: str | None = None,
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
            "Use the Messages still in context if they contain the requested passage.",
        )
    roles = SESSION_RECALL_DEFAULT_ROLES
    query, match_mode, query_note = keyword_query(query, capabilities)
    raw_order = capabilities.default_order
    period = _parse_period(arguments.get("period"), zone)
    if "since" in arguments or "until" in arguments:
        interval = _parse_period(alias_interval(arguments), zone)
        if (
            period is None
            or interval is None
            or (period.since, period.until) != (interval.since, interval.until)
        ):
            raise _SessionSearchError(
                "invalid_arguments",
                "period and since/until specify different times. Send only the intended range.",
            )
    since, until = (period.since, period.until) if period is not None else (None, None)
    limit, notes = _limit(arguments.get("limit"))
    if query_note is not None:
        notes.append(query_note)
    if agent_note is not None:
        notes.append(agent_note)
    if sessions is None:
        raise _SessionSearchError(
            "session_search_unavailable",
            "Saved Session data is unavailable. Changing the query cannot restore access.",
        )
    include_subagents = arguments.get("include_subagents", confined) is True
    # Backends admit only Recall-visible Sessions; the current conversation is
    # excluded explicitly because it belongs to the searching Agent.
    excluded_session_ids = (context.session_id,) if agent_id == context.agent_id else ()
    tree: frozenset[str] | None = None
    if confined:
        members, outside = await sessions.run_async(_own_tree, sessions, context)
        tree = members
        # The tree is mostly Sub-Agent Sessions; every other Session stays out
        # through the exclusions every backend applies, and the recheck below.
        excluded_session_ids = (*excluded_session_ids, *outside)
        notes.append(
            "Under the permission rules you inherited, this search covered only your own "
            "Agent's Sessions in this conversation's Sub-Agent tree."
        )
    if session_id is not None:
        session_id, include_subagents = await sessions.run_async(
            _searchable_session,
            sessions,
            context,
            agent_id,
            session_id,
            include_subagents,
            tree,
            allow_named_subagent="include_subagents" not in arguments,
        )
    request = RecallSearchRequest(
        agent_id=agent_id,
        project_id=context.project_id,
        session_id=session_id,
        query=query,
        since=since,
        until=until,
        roles=roles,
        match_mode=match_mode,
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
        allowed_session_ids=frozenset({session_id}) if session_id is not None else tree,
        masker=secret_masker_for(context) if secret_masker_for else EMPTY_MASKER,
        programmatic=context.programmatic,
    )
    if session_id is not None and not hits:
        # A Session can disappear or change visibility while the backend ranks its Messages.
        await sessions.run_async(
            _searchable_session,
            sessions,
            context,
            agent_id,
            session_id,
            include_subagents,
            tree,
            allow_placeholder=False,
        )
    if len(hits) != len(page.hits):
        page = replace(page, hits=tuple(hits))
    # Another Agent's Sessions are open to this search: say so when it finds nothing.
    other_agents_searchable = (
        requested is None
        and session_id is None
        and context.project_id is None
        and not context.permissions.restricted
    )
    other_agents: str | None = None
    if not hits and other_agents_searchable and agent_roster is not None:
        try:
            roster = await run_tool_worker(agent_roster, context.project_id)
        except Exception as error:
            _LOGGER.warning(
                "Could not list alternative Agents for session_search (%s)", type(error).__name__
            )
        else:
            other_agents = _agent_choices(
                [agent for agent, _ in roster if agent != context.agent_id], dict(roster)
            )
    return await _render_search_page(
        page,
        targets,
        session_contexts,
        project_id=context.project_id,
        agent_id=agent_id,
        period=period.text if period is not None else None,
        call_note=call_note,
        limit=limit,
        notes=notes,
        filtered=period is not None or session_id is not None,
        other_agents_searchable=other_agents_searchable,
        other_agents=other_agents or None,
        lookup_docs_skill=lambda: _docs_skill(context, skill_check),
        session_id=session_id,
        programmatic=context.programmatic,
    )


def _searchable_session(
    sessions: ChatSessionManager,
    context: ToolContext,
    agent_id: str,
    session_id: str,
    include_subagents: bool,
    tree: frozenset[str] | None,
    *,
    allow_placeholder: bool = True,
    allow_named_subagent: bool = False,
) -> tuple[str | None, bool]:
    """Resolve the target and its Sub-Agent filter within the caller's visibility."""
    target = SessionAddress(project_id=context.project_id, agent_id=agent_id, session_id=session_id)
    admitted = recall_visibilities(include_subagents=include_subagents or allow_named_subagent)
    placeholder = allow_placeholder and session_id.casefold() in {"none", "null"}
    in_scope = tree is None or session_id in tree
    source = sessions.descriptor_sources([target]).get(target) if in_scope else None
    if source is not None and source.recall_visibility in admitted:
        return session_id, include_subagents or source.recall_visibility == "subagent"
    if source is not None and source.recall_visibility == "subagent":
        raise _SessionSearchError(
            "session_unavailable",
            f'Session "{session_id}" is a Sub-Agent Session of {agent_id}. '
            "To search it, set include_subagents to true.",
        )
    if tree is not None:
        if placeholder:
            return None, include_subagents
        raise _SessionSearchError(
            "permission_denied",
            f'Session "{session_id}" is unavailable in this conversation tree. {_TREE_SCOPE} '
            "Check the Session id.",
        )
    hint = "Check session_id and the selected Agent."
    owners: list[str] = []
    if not context.permissions.restricted:
        # Only name owners whose exact target the caller could search with the same filters.
        alternatives = [
            address
            for address in sessions.addresses_by_id(session_id)
            if address.project_id == target.project_id
            and address.agent_id != agent_id
            and (address.agent_id, session_id) != (context.agent_id, context.session_id)
        ]
        owners = sorted(
            address.agent_id
            for address, entry in sessions.descriptor_sources(alternatives).items()
            if entry.recall_visibility in admitted
        )
        if owners:
            hint = "To search this id, set agent_id to " + " or ".join(owners) + "."
    if placeholder and not owners:
        return None, include_subagents
    raise _SessionSearchError(
        "session_unavailable",
        f'No searchable Session with id "{session_id}" was found for Agent {agent_id}. {hint}',
    )


async def _resolve_agent_id(
    requested: str | None,
    context: ToolContext,
    sessions: ChatSessionManager | None,
    agent_roster: AgentRoster | None,
) -> tuple[str, str | None]:
    """Return the Agent id *requested* names, with a note when a display name was read.

    An exact or uniquely case-folded id of an Agent or Session owner wins; otherwise one
    scoped Agent whose display name matches, ignoring case. A value nothing
    matches is returned unchanged under restrictive permission rules, whose
    refusal follows, and refused otherwise with the Agents it could name.
    """
    if requested is None or requested == context.agent_id:
        return context.agent_id, None
    owners: list[str] = []
    if sessions is not None:
        owners = await sessions.run_async(
            sessions.list_agent_ids, context.project_id, exclude_owner_managed=True
        )
    if requested in owners:
        return requested, None
    roster: Sequence[tuple[str, str]] = ()
    if agent_roster is not None:
        roster = await run_tool_worker(agent_roster, context.project_id)
    ids = {context.agent_id, *owners}
    ids.update(agent for agent, _ in roster)
    if requested in ids:
        return requested, None
    matches = sorted(agent for agent in ids if agent.casefold() == requested.casefold())
    if len(matches) == 1:
        return matches[0], None
    if matches:
        if context.permissions.restricted:
            return requested, None
        raise _SessionSearchError(
            "unknown_agent",
            f'Nothing was searched. Several Agent ids match "{requested}": '
            f"{', '.join(matches)}. Set agent_id to one of these exact ids.",
        )
    named = [
        (agent_id, name) for agent_id, name in roster if name.casefold() == requested.casefold()
    ]
    if len(named) == 1:
        agent_id, name = named[0]
        return agent_id, f'agent_id "{requested}" was read as the Agent {agent_id} ({name}).'
    if not named and requested.casefold() in {"none", "null"}:
        return context.agent_id, None
    if context.permissions.restricted:
        return requested, None
    if named:
        raise _SessionSearchError(
            "unknown_agent",
            f'Nothing was searched. Several Agents have the name "{requested}": '
            f"{', '.join(agent_id for agent_id, _ in named)}. Set agent_id to one of these ids.",
        )
    choices = _agent_choices(ids, dict(roster))
    if context.project_id is None:
        raise _SessionSearchError(
            "unknown_agent",
            f'Nothing was searched. No Agent has the id or name "{requested}". Agents: {choices}.',
        )
    raise _SessionSearchError(
        "unknown_agent",
        f'Nothing was searched. No Agent here has the id or name "{requested}". '
        f"Agents in this Project: {choices}.",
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
_DAY = re.compile(r"\d{4}(?:-\d{2}-\d{2}|\d{4}|-W\d{2}-\d|W\d{3})")


def _parse_datetime(
    value: str, name: str, *, end_of_range: bool, zone: _Zone
) -> tuple[datetime, bool]:
    """Parse one period endpoint; also report whether it was read in local time.

    A date or month covers all of it; a value without an offset is local time.
    """
    raw = value.strip()
    day: date | None = None
    try:
        if _DAY.fullmatch(raw) or _MONTH.fullmatch(raw):
            if _MONTH.fullmatch(raw):
                year, month = int(raw[:4]), int(raw[5:7])
                day = date(year, month, calendar.monthrange(year, month)[1] if end_of_range else 1)
            else:
                day = date.fromisoformat(raw)
            # Cover both readings of a repeated hour at either edge of a day.
            parsed = datetime.combine(
                day, datetime_time.max if end_of_range else datetime_time.min, tzinfo=zone.tz
            ).replace(fold=int(end_of_range))
            local = True
        else:
            parsed = parse_schedule_datetime(raw[:-1] + "Z" if raw.endswith("z") else raw)
            local = parsed.tzinfo is None
    except ValueError as error:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{name} '{raw}' is not an ISO-8601 date or time, such as 2026-07-01 or "
            "2026-07-01T09:00.",
        ) from error
    try:
        if day is not None:
            # A zone can skip midnight or even a whole calendar day. Show the
            # real boundary, but never search a neighbouring date in its place.
            parsed = parsed.astimezone(UTC).astimezone(zone.tz)
            if parsed.date() != day:
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' does not exist in {zone.name}. "
                    "Use a valid local date or include a UTC offset.",
                )
        elif parsed.tzinfo is None:
            readings = local_readings(parsed, zone.tz)
            if not readings:
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' does not exist in {zone.name}. "
                    "Use a valid local time or include a UTC offset.",
                )
            if len(readings) > 1:
                choices = " or ".join(t.astimezone(zone.tz).isoformat() for t in readings)
                raise _SessionSearchError(
                    "invalid_arguments",
                    f"{name} '{raw}' occurs twice in {zone.name}. Use {choices}.",
                )
            parsed = readings[0].astimezone(zone.tz)
        # A local date or explicit offset near the year bounds can overflow in UTC.
        parsed.astimezone(UTC)
    except OverflowError as error:
        raise _SessionSearchError(
            "invalid_arguments",
            f"{name} '{raw}' falls outside years 1-9999 in UTC. "
            "Choose another date or omit this endpoint.",
        ) from error
    return parsed, local


def _parse_period(value: Any, zone: _Zone = _UTC_ZONE) -> _Period | None:
    """Resolve a period to UTC bounds plus the range text the result states."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {value!r}. Use an ISO-8601 range such as 2026-07-01/2026-07-31.",
        )
    raw = value.strip()
    if "/" not in raw and (_MONTH.fullmatch(raw) or _DAY.fullmatch(raw)):
        raw = f"{raw}/{raw}"
    if raw.count("/") != 1:
        hint = ""
        if "/" not in raw:
            try:
                _parse_datetime(raw, "period", end_of_range=False, zone=zone)
            except _SessionSearchError:
                pass  # The proposed open range would still have an invalid endpoint.
            else:
                hint = f' For everything from {raw} on, use "{raw}/".'
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {raw!r}. Use start/end, such as 2026-07-01/2026-07-31. Omit "
            f"period to search all dates.{hint}",
        )
    start_raw, end_raw = (part.strip() for part in raw.split("/", 1))
    if not start_raw and not end_raw:
        raise _SessionSearchError(
            "invalid_arguments",
            f"Received period {raw!r} without a start or end. Supply a date, "
            "or omit period to search all dates.",
        )
    start = _endpoint(start_raw, "period start", end_of_range=False, zone=zone)
    end = _endpoint(end_raw, "period end", end_of_range=True, zone=zone)
    if start is not None and end is not None and start[0] > end[0]:
        start = _endpoint(end_raw, "period start", end_of_range=False, zone=zone)
        end = _endpoint(start_raw, "period end", end_of_range=True, zone=zone)
    local = any(bound is not None and bound[1] for bound in (start, end))
    text = "/".join(bound[0].isoformat() if bound is not None else "" for bound in (start, end))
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
    if isinstance(data, dict) and "items" in data:
        blocks.extend(_search_display_results(data))
    return blocks


def _search_display_results(data: JsonObject) -> list[JsonObject]:
    blocks: list[JsonObject] = []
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
