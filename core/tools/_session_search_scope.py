"""Resolve Agent and Session selectors and restrict searches to the visible tree."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from core.sessions import ChatSessionManager, SessionAddress, recall_visibilities
from core.tools._session_recall_results import _SessionSearchError
from core.tools.tools import JsonObject, ToolContext, run_tool_worker
from core.utils.text_match import canonical_casefold

# Agent ids and display names in the requested Project or Identity scope.
AgentRoster = Callable[[str | None], Sequence[tuple[str, str]]]


@dataclass(frozen=True)
class _SearchTarget:
    agent_id: str
    agent_note: str | None
    session_id: str | None
    confined: bool


async def _resolve_target(
    requested: str | None,
    context: ToolContext,
    arguments: JsonObject,
    sessions: ChatSessionManager | None,
    agent_roster: AgentRoster | None,
) -> _SearchTarget:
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
    return _SearchTarget(agent_id, agent_note, session_id, confined)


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
    scoped Agent whose display name matches, ignoring case and canonical spelling. A value nothing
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
    requested_name = canonical_casefold(requested)
    named = [
        (agent_id, name) for agent_id, name in roster if canonical_casefold(name) == requested_name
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


def _optional_string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
