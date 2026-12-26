"""Session admission for direct creation, App Chat, Side Chat and forks."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

from core.agents import APP_CHAT_PROFILES
from core.chat.commands import create_side_chat
from core.chat.errors import ChatSessionError
from core.chat.messages import ChatMessage
from core.computers.policy import working_directory_execution
from core.projects import (
    AgentOverrides,
    InvalidAgentAddressError,
    format_agent_address,
    parse_agent_address,
)
from core.runtime._setup import setup_agent
from core.sessions import (
    FORK_SOURCE_META_KEY,
    SESSION_ID_PATTERN,
    SIDE_CHAT_LAUNCH_PREFIX,
    SessionAddress,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.logging import get_logger
from server.rpc._session_execution import (
    check_existing_ssh_selection,
    check_project_ssh_selection,
    checked_ssh_directory,
    optional_execution,
    optional_ssh_directory,
)
from server.rpc.agent_refs import _guard_agent_lifecycle
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_AGENT_NOT_FOUND,
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INPUT_CONFLICT,
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.event_bridge import publish_session_changed
from server.rpc.validation import (
    _optional_agent_overrides,
    _optional_bool,
    _optional_string,
    _optional_working_project,
    _reject_unsupported,
    _required_agent_address,
    _required_session_address,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.agents")


async def app_chat_model(runtime: Any, configured: str | None) -> str:
    """Resolve the Model for a specialist independently of the first Agent's capabilities."""
    if configured:
        return configured
    initial = await runtime.chat_sessions.run_async(setup_agent, runtime)
    model = initial.model if initial is not None else None
    if isinstance(model, str) and model:
        return model
    raise RpcError(
        RPC_ERROR_INVALID_REQUEST,
        "Choose a Model in first setup or set the default Agent Model to use app chat.",
    )


@_guard_agent_lifecycle
async def _create_app_chat(state: Any, params: JsonObject) -> JsonObject:
    """Start a canonical specialist Session, or recover the caller's exact launch."""
    _reject_unsupported(params, {"profile", "session_id"}, "session.create_app_chat")
    profile_id = _required_string(params, "profile")
    session_id = _optional_string(params, "session_id")
    if session_id is not None and SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.session_id is not a valid Session id")
    profile = APP_CHAT_PROFILES.get(profile_id)
    if profile is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"Unknown app chat profile: {profile_id}")
    sessions = state.runtime.chat_sessions
    # An older installation may already have a user's Agent with the same id.
    agent = await sessions.run_async(state.runtime.agents.builtin_agent, profile.builtin)
    if agent is None:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, f"The {profile_id} app chat Agent is unavailable")
    if session_id is not None:
        address = SessionAddress(None, agent.id, session_id)
        try:
            async with state.chat_runs.prepare_admission(
                agent.id, project_id=None, session_id=session_id
            ):
                launch_id = await sessions.metadata_value_async(address, "app_chat_launch_id")
                existing = await sessions.get_async(address)
        except SessionNotFoundError:
            pass
        else:
            if launch_id != session_id:
                raise RpcError(
                    RPC_ERROR_INPUT_CONFLICT, "Session id already belongs to a different launch"
                )
            return {
                "agent_id": agent.id,
                "session_id": session_id,
                "generation_id": existing.generation_id,
            }
    target: JsonObject = {
        "agent_id": agent.id,
        "session_id": session_id,
        "working_project_id": None,
    }
    if not agent.model:
        target["agent_overrides"] = {"model": await app_chat_model(state.runtime, agent.model)}
    created = await _create_session(
        state,
        target,
        initial_metadata={"app_chat_launch_id": session_id} if session_id is not None else None,
        include_generation=True,
    )
    return {
        "agent_id": agent.id,
        "session_id": created["session_id"],
        "generation_id": created["generation_id"],
    }


async def _create_session(
    state: Any,
    params: JsonObject,
    *,
    initial_messages: Sequence[ChatMessage] = (),
    initial_metadata: JsonObject | None = None,
    include_generation: bool = False,
    expected_agent_created_at: str | None = None,
) -> JsonObject:
    agent_id, project_id = _required_agent_address(params, "agent_id")
    session_id = _optional_string(params, "session_id")
    make_current = _optional_bool(params, "make_current", default=False)
    if make_current and project_id is not None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "make_current is only available for Identity Agents. "
            "Omit it to create a Session for the Project Agent. Nothing was changed.",
        )
    overrides = _optional_agent_overrides(params, allow_clear=False)
    execution = optional_execution(state, params)
    directory = optional_ssh_directory(params, project_id)
    requested_project = (
        None if directory is not None else _optional_working_project(params, project_id)
    )
    chat_sessions = state.runtime.chat_sessions
    resolver = state.runtime.agent_resolver
    working_project_id: str | None = None

    def create_session() -> Any:
        created = chat_sessions.create(
            agent_id,
            session_id=session_id,
            project_id=project_id,
            actor="rpc",
            ssh_directory=directory,
            working_project_id=working_project_id if project_id is None else None,
            metadata={
                **(initial_metadata or {}),
                **AgentOverrides(**(overrides or {}))
                .capture(agent)
                .capture_access(agent)
                .session_metadata(),
                **({"execution": execution} if execution is not None else {}),
            },
            **({"initial_messages": initial_messages} if initial_messages else {}),
        )
        if make_current and project_id is None:
            state.runtime.agents.update(agent_id, current_session_id=created.id)
        return created

    try:
        async with state.chat_runs.prepare_admission(
            agent_id, project_id=project_id, session_id=session_id
        ) as preparation:
            # One resolver seam validates both sources: identity agents through the
            # store, project agents through the team scan. The session is then created
            # under the matching anchor (identity dir vs. project anchor).
            await check_project_ssh_selection(state, project_id, execution=execution)
            agent = await resolver.resolve_agent_async(
                project_id,
                agent_id,
                **({"new_session_overrides": AgentOverrides(**overrides)} if overrides else {}),
                **({"require_model": False} if expected_agent_created_at is not None else {}),
            )
            if (
                expected_agent_created_at is not None
                and agent.created_at != expected_agent_created_at
            ):
                raise RpcError(RPC_ERROR_INPUT_CONFLICT, "The intended Agent has been replaced.")
            # The Session works in this Project for its whole life: the requested
            # one (it must exist), the Workspace (null), or the Agent's default
            # Project; a Team Agent's Session in its Team's Project.
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, requested=requested_project
            )
            project_directory = await check_project_ssh_selection(
                state, working_project_id, execution=execution
            )
            if directory is not None:
                if session_id is not None and await chat_sessions.run_async(
                    chat_sessions.exists, SessionAddress(project_id, agent_id, session_id)
                ):
                    raise ChatSessionError(f"session already exists: {session_id}")
                directory = await checked_ssh_directory(directory)
            await preparation.bind_working_project(working_project_id)
            session = await chat_sessions.run_async(create_session)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # Session creation is the single emit point for the sessions channel: it also
    # covers /new and /handoff, which create their session through here. Other
    # windows refresh their session list (and the make-current marking) for this
    # agent; they do NOT switch to the new session. Scoped to the new Session so
    # windows not listing this Agent ignore it.
    publish_session_changed(state, SessionAddress(project_id, agent_id, session.id))
    response: JsonObject = {
        "agent_id": agent_id,
        "session_id": session.id,
        "working_project_id": working_project_id,
    }
    response["agent_overrides"] = AgentOverrides(**(overrides or {})).capture(agent).as_dict()
    if include_generation:
        response["generation_id"] = session.generation_id
    if directory is not None:
        response["ssh_directory"] = directory.to_dict()
    effective_directory = directory or project_directory
    if execution is not None or effective_directory is not None:
        response["execution"] = working_directory_execution(execution, effective_directory)
    return response


async def _create_side_chat(state: Any, params: JsonObject) -> JsonObject:
    """Resolve a side-chat composer's first send to one persistent child Session."""
    _reject_unsupported(
        params,
        {"agent_id", "session_id", "launch_id", "source_generation_id"},
        "session.create_side_chat",
    )
    source = _required_session_address(params)
    launch_id = _required_string(params, "launch_id")
    if SESSION_ID_PATTERN.fullmatch(source.session_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.session_id is not a valid Session id")
    if SESSION_ID_PATTERN.fullmatch(launch_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.launch_id is not a valid launch id")
    generation = _required_string(params, "source_generation_id")
    if SESSION_ID_PATTERN.fullmatch(generation) is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.source_generation_id must be a generation id"
        )
    agent_address = format_agent_address(source.agent_id, source.project_id)
    source_key = f"{agent_address}/{source.session_id}/{generation}"
    try:
        checked_generation = await check_existing_ssh_selection(state, source)
        if checked_generation is not None and checked_generation != generation:
            raise RpcError(RPC_ERROR_DOMAIN, "The source Session has been replaced.")
        await state.runtime.agent_resolver.resolve_agent_async(
            source.project_id, source.agent_id, require_model=False
        )
        child = await create_side_chat(
            state.runtime.chat_sessions,
            source,
            request_id=f"{SIDE_CHAT_LAUNCH_PREFIX}{launch_id}",
            request_hash=hashlib.sha256(source_key.encode("utf-8")).hexdigest(),
            expected_source_generation_id=generation,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, child.address)
    return {
        "agent_id": child.address.agent_id,
        "project_id": child.address.project_id,
        "session_id": child.id,
        "generation_id": child.generation_id,
    }


async def _fork_session(state: Any, params: JsonObject) -> JsonObject:
    """Copy a session 1:1 into a fresh id, optionally re-homed to another agent.

    A general capability: the fork is a normal, visible session that records its
    provenance (``fork_source``). Sessions owns the fork policy: Channel and
    Sub-Agent bindings stay behind so the fork is unbound, and a fork into
    another Agent leaves the pinned Skill catalog behind so the target re-pins
    its own.
    """
    _reject_unsupported(params, rpc_request_fields("session.fork"), "session.fork")

    source_agent_id, source_project_id = _required_agent_address(params, "agent_id")
    session_id = _required_string(params, "session_id")
    source_address = SessionAddress(source_project_id, source_agent_id, session_id)
    target_explicit = "target_agent_id" in params
    target_agent_id, target_project_id = _optional_fork_target(
        params, source_agent_id, source_project_id
    )

    re_homed = (target_agent_id, target_project_id) != (source_agent_id, source_project_id)

    resolver = state.runtime.agent_resolver
    try:
        # Resolve both endpoints through the one seam so an unknown source or
        # target agent fails before any file work (mirrors session.create/delete).
        generation = await check_existing_ssh_selection(state, source_address)
        await check_project_ssh_selection(state, target_project_id)
        await resolver.resolve_agent_async(source_project_id, source_agent_id, require_model=False)
        if re_homed:
            await resolver.resolve_agent_async(
                target_project_id, target_agent_id, require_model=False
            )
        fork = await state.runtime.chat_sessions.fork(
            source_address,
            expected_source_generation_id=generation,
            target_agent_id=target_agent_id if target_explicit else None,
            # Without a target the fork stays in the source's scope, which for a
            # Project Session is its Project.
            target_project_id=target_project_id,
        )
        fork_address = SessionAddress(target_project_id, target_agent_id, fork.id)
        fork_metadata = await state.runtime.chat_sessions.get_metadata_async(fork_address)
        fork_source = fork_metadata.get(FORK_SOURCE_META_KEY)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # Same emit point as session.create: other windows on the *target* agent
    # refresh their session list so the fork shows immediately.
    publish_session_changed(state, fork_address)
    _LOGGER.info(
        "Session forked (source_agent=%s source_session=%s target_agent=%s target_session=%s)",
        format_agent_address(source_agent_id, source_project_id),
        session_id,
        format_agent_address(target_agent_id, target_project_id),
        fork.id,
    )
    return {
        "session": {
            "id": fork.id,
            "agent_id": format_agent_address(target_agent_id, target_project_id),
            "fork_source": fork_source,
        }
    }


def _optional_fork_target(
    params: JsonObject, source_agent_id: str, source_project_id: str | None
) -> tuple[str, str | None]:
    """Parse the optional ``target_agent_id`` fork destination, defaulting to source.

    Absent → fork within the source's own (agent, project). A malformed address is
    a client error surfaced as ``invalid_request`` (mirrors ``_required_agent_address``).
    """
    raw = _optional_string(params, "target_agent_id")
    if raw is None:
        return source_agent_id, source_project_id
    try:
        return parse_agent_address(raw)
    except InvalidAgentAddressError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
