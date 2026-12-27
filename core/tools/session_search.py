"""Conversation search with bounded canonical context."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from core.recall import (
    RECALL_BACKEND_CANONICAL_SCAN,
    CanonicalSessionRecallBackend,
    RecallSearchCapabilities,
    RecallSearchError,
    RecallSearchPage,
    RecallSearchRequest,
)
from core.recall.canonical import SESSION_RECALL_DEFAULT_ROLES
from core.recall.sqlite_fts import SqliteFtsRecallBackend
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import ChatSessionManager
from core.sessions.errors import SessionPageTooLargeError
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
from core.tools._session_search_arguments import keyword_query
from core.tools._session_search_arguments import (
    normalize_search_arguments as _normalize_search_arguments,
)
from core.tools._session_search_display import (
    _display_search_parts,
    _search_display_results,
    _session_search_details,
)
from core.tools._session_search_period import _UTC_ZONE, _local_zone, _search_period, _Zone
from core.tools._session_search_scope import AgentRoster as AgentRoster
from core.tools._session_search_scope import (
    _agent_choices,
    _optional_string,
    _own_tree,
    _resolve_target,
    _searchable_session,
)
from core.tools.contracts import ToolContractError, compile_tool_contract, ignored_fields_note
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    result_count_fact_builder,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger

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
    target = await _resolve_target(requested, context, arguments, sessions, agent_roster)
    agent_id = target.agent_id
    session_id = target.session_id
    roles = SESSION_RECALL_DEFAULT_ROLES
    query, match_mode, query_note = keyword_query(query, capabilities)
    raw_order = capabilities.default_order
    period = _search_period(arguments, zone)
    since, until = (period.since, period.until) if period is not None else (None, None)
    limit, notes = _limit(arguments.get("limit"))
    if query_note is not None:
        notes.append(query_note)
    if target.agent_note is not None:
        notes.append(target.agent_note)
    if sessions is None:
        raise _SessionSearchError(
            "session_search_unavailable",
            "Saved Session data is unavailable. Changing the query cannot restore access.",
        )
    include_subagents = arguments.get("include_subagents", target.confined) is True
    # Backends admit only Recall-visible Sessions; the current conversation is
    # excluded explicitly because it belongs to the searching Agent.
    excluded_session_ids = (context.session_id,) if agent_id == context.agent_id else ()
    tree: frozenset[str] | None = None
    if target.confined:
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
        excluded_times=period.excluded_times if period else (),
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
