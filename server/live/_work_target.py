"""Select a personal Chat Session once per Live call, pinning its generation."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.agents import BUILTIN_AGENT_IDS, is_builtin_agent
from core.chat.errors import ChatSessionError
from core.projects import format_agent_address, parse_agent_address
from core.runs import ActiveRunError
from core.sessions import SESSION_ID_PATTERN, SessionAddress
from core.utils.ssh_authority import ssh_work_scope
from core.utils.text_match import canonical_casefold
from core.utils.workers import settle_before_cancelling
from server.access import bound_principal
from server.rpc._session_creation import _create_session
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.errors import RpcError
from server.rpc.event_bridge import publish_session_changed
from server.rpc.settings_methods import SETTINGS_RPC_WORKERS

if TYPE_CHECKING:
    from core.projects import RuntimeAgent
    from core.runtime.interfaces import RuntimeServices


class ConversationUnavailable(ValueError):  # noqa: N818 - names the outcome
    """The call cannot safely read or address this conversation."""

    def __init__(self, message: str = "The selected chat is no longer available.") -> None:
        super().__init__(message)


@dataclass(frozen=True)
class WorkTarget:
    agent_id: str
    session_id: str
    agent_name: str
    title: str
    generation_id: str
    created: bool = False
    agent_created_at: str = ""

    @property
    def address(self) -> SessionAddress:
        bare_id, project_id = parse_agent_address(self.agent_id)
        return SessionAddress(project_id, bare_id, self.session_id)


def _check_agent(agent: RuntimeAgent) -> None:
    if (
        is_builtin_agent(agent)
        or getattr(agent, "placement", None) is not None
        or getattr(agent, "extension_owner", None) is not None
    ):
        raise ConversationUnavailable()


def _incarnation(agent: RuntimeAgent) -> str | None:
    # Older Identity Agent files synthesize a fresh display timestamp on
    # every read. Only a new admission may establish a durable identity.
    return getattr(agent, "incarnation", agent.created_at)


async def _check_model(runtime: RuntimeServices, agent: RuntimeAgent) -> None:
    if not agent.model:
        raise ConversationUnavailable()
    await SETTINGS_RPC_WORKERS.run(
        runtime.agent_resolver.require_chat_model_configured, agent.model
    )


async def _global_selection(
    runtime: RuntimeServices, agent_id: str, mode: str
) -> tuple[RuntimeAgent, str | None, str | None]:
    """Check the selected Session's location, using the Agent default only for creation."""
    resolver = runtime.agent_resolver
    sessions = runtime.chat_sessions
    agent = await resolver.resolve_agent_async(None, agent_id, require_model=False)
    _check_agent(agent)
    if mode == "fixed" and (stamp := _incarnation(agent)) is not None:
        binding = await sessions.run_async(sessions.fixed_live_session, agent_id, stamp)
        if binding is not None:
            return agent, *binding
    elif mode == "active" and agent.current_session_id:
        return agent, agent.current_session_id, None
    if await sessions.run_async(resolver.run_target_ssh_directory, None, agent_id) is not None:
        raise ConversationUnavailable()
    await _check_model(runtime, agent)
    return agent, None, None


async def check_global_agent(state: Any, agent_id: str, *, mode: str = "fixed") -> bool:
    """Check the effective assistant and work location without creating a Session."""
    try:
        bare_id, project_id = parse_agent_address(agent_id)
        if project_id is not None or mode not in ("fixed", "active", "new"):
            return False
        _, session_id, generation_id = await _global_selection(state.runtime, bare_id, mode)
        if session_id is not None:
            await resolve_work_target(
                state,
                agent_id=bare_id,
                session_id=session_id,
                generation_id=generation_id,
                check_only=True,
            )
    except ValueError, ChatSessionError:
        return False
    return True


async def _existing(
    runtime: RuntimeServices,
    agent_id: str,
    address: SessionAddress,
    preparation: Any,
    *,
    generation_id: str | None,
    agent_created_at: str | None,
    capture_identity: bool = False,
) -> tuple[WorkTarget, RuntimeAgent]:
    sessions = runtime.chat_sessions
    # Use the same eligibility as a stored current-Session pointer. A full
    # Session-list summary would total every file changed over all its Runs.
    if not await sessions.run_async(sessions.existing_addresses, [address], personal_only=True):
        raise ConversationUnavailable()
    # Live delivers Chat input as no principal. Never inherit the initiating
    # operator's SSH authority when selecting or rechecking the work Session.
    resolver = runtime.agent_resolver
    if await sessions.run_async(resolver.session_ssh_directory, address) is not None:
        raise ConversationUnavailable()
    session, metadata = await sessions.get_with_metadata_async(
        address, expected_generation_id=generation_id
    )
    if not session.generation_id:
        raise ConversationUnavailable()
    agent = await resolver.resolve_agent_async(
        address.project_id, address.agent_id, session_id=address.session_id, allow_ssh=False
    )
    _check_agent(agent)
    incarnation = _incarnation(agent)
    if agent_created_at is not None and incarnation != agent_created_at:
        raise ConversationUnavailable()
    await _check_model(runtime, agent)
    project = await resolver.resolve_working_project_async(
        address.project_id, agent, session_id=address.session_id
    )
    await preparation.bind_working_project(project)
    if capture_identity and incarnation is None:
        incarnation = await sessions.run_async(runtime.agents.capture_creation_identity, agent.id)
    target = WorkTarget(
        agent_id=agent_id,
        session_id=address.session_id,
        agent_name=agent.name,
        title=metadata.get("title") or metadata.get("auto_title") or "",
        generation_id=session.generation_id,
        agent_created_at=incarnation or "",
    )
    return target, agent


async def _create_work_target(state: Any, agent: RuntimeAgent, mode: str) -> WorkTarget:
    """Preserve normal Chat creation and compensate cancellation during its write."""

    async def create() -> WorkTarget:
        incarnation = _incarnation(agent)
        if incarnation is None:
            incarnation = await state.runtime.chat_sessions.run_async(
                state.runtime.agents.capture_creation_identity, agent.id
            )
        with bound_principal(None), ssh_work_scope(False):
            created = await _create_session(
                state,
                {"agent_id": agent.id, "make_current": mode == "active"},
                initial_metadata=(
                    {"live_assistant_owner": incarnation} if mode == "fixed" else None
                ),
                include_generation=True,
                expected_agent_created_at=incarnation,
            )
        return WorkTarget(
            agent_id=agent.id,
            session_id=created["session_id"],
            agent_name=agent.name,
            title="",
            generation_id=created["generation_id"],
            created=True,
            agent_created_at=incarnation,
        )

    creation = asyncio.create_task(create())
    try:
        return await settle_before_cancelling(creation)
    except asyncio.CancelledError:
        if not creation.cancelled() and creation.exception() is None:
            await settle_before_cancelling(discard_unused_work_target(state, creation.result()))
        raise


async def resolve_work_target(
    state: Any,
    *,
    agent_id: str,
    session_id: str | None = None,
    generation_id: str | None = None,
    mode: str = "fixed",
    global_start: bool = False,
    check_only: bool = False,
) -> WorkTarget:
    """Resolve a Chat pin exactly, or apply the global assistant's policy at call start.

    The Live registry serializes starts. Keep the Agent scope stable across the
    check for an existing binding and ordinary Session creation.
    """
    runtime: RuntimeServices = state.runtime
    try:
        bare_id, project_id = parse_agent_address(agent_id)
        if mode not in ("fixed", "active", "new"):
            raise ConversationUnavailable()
        if session_id is None:
            if project_id is not None or generation_id is not None or check_only:
                raise ConversationUnavailable()
        elif not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
            raise ConversationUnavailable()
        selection = _agent_reference_lock(state) if session_id is None else nullcontext()
        async with (
            selection,
            state.chat_runs.prepare_admission(
                bare_id, project_id=project_id, session_id=session_id
            ) as preparation,
        ):
            incarnation = None
            if session_id is None:
                if global_start:
                    # A delayed start may have waited behind another call
                    # while the configured Agent was renamed or deselected.
                    settings = await SETTINGS_RPC_WORKERS.run(
                        runtime.storage.load_live_assistant_settings
                    )
                    if settings["agent_id"] != bare_id or settings["session_mode"] != mode:
                        raise ConversationUnavailable()
                agent, session_id, generation_id = await _global_selection(runtime, bare_id, mode)
                incarnation = _incarnation(agent)
                if session_id is None:
                    return await _create_work_target(state, agent, mode)
            address = SessionAddress(project_id, bare_id, session_id)
            target, _ = await _existing(
                runtime,
                agent_id,
                address,
                preparation,
                generation_id=generation_id,
                agent_created_at=incarnation,
                capture_identity=not check_only,
            )
            return target
    except ConversationUnavailable:
        raise
    except (ValueError, ChatSessionError, ActiveRunError, RpcError) as exc:
        raise ConversationUnavailable() from exc


async def validate_work_target(
    runtime: RuntimeServices, target: WorkTarget
) -> tuple[WorkTarget, RuntimeAgent]:
    """Return fresh labels and the effective Agent after checking the pin in one admission."""
    try:
        address = target.address
        async with runtime.chat_run_manager.prepare_admission(
            address.agent_id, project_id=address.project_id, session_id=address.session_id
        ) as preparation:
            return await _existing(
                runtime,
                target.agent_id,
                address,
                preparation,
                generation_id=target.generation_id,
                agent_created_at=target.agent_created_at,
            )
    except ConversationUnavailable:
        raise
    except (ValueError, ChatSessionError, ActiveRunError) as exc:
        raise ConversationUnavailable() from exc


async def discard_unused_work_target(state: Any, target: WorkTarget) -> None:
    """Compensate a failed call start only if its new Session is still unused."""
    if not target.created:
        return
    address = target.address
    sessions = state.runtime.chat_sessions
    try:
        async with state.chat_runs.session_admission_guard(address, created_session=True):
            discarded = await sessions.run_async(
                sessions.discard_unused, address, target.generation_id
            )
    except ActiveRunError:
        return
    if discarded:
        publish_session_changed(state, address)


def spoken_name(text: str) -> str:
    """Match capitalization and spacing variants without merging names like C# and C++."""
    return " ".join(canonical_casefold(text).split())


async def spoken_chat_matches(runtime: RuntimeServices, key: str) -> list[tuple[str, str, str]]:
    """Find a unique personal chat or return two matches to signal ambiguity."""
    if not key:
        return []
    sessions = runtime.chat_sessions
    matches = await sessions.run_async(
        sessions.personal_chat_title_matches,
        lambda title: spoken_name(title) == key,
        excluded_agent_ids=tuple(BUILTIN_AGENT_IDS.values()),
    )
    return [
        (format_agent_address(address.agent_id, address.project_id), address.session_id, generation)
        for address, generation in matches
    ]
