"""Reserve a Session, admit its first or next Run and roll back unused generations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from core.agents import is_live_agent
from core.chat._queued_input import QueuedChatInput as _QueuedRunExecutor
from core.chat._run_state import _RunRequest
from core.chat._secret_capture import masked_context_note, prepare_run_input
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import ContentBlock
from core.chat.errors import ChatError, ChatSessionError
from core.chat.messages import (
    ChatMessage,
    InputOrigin,
    JsonObject,
    MessageSender,
    ReplySurface,
)
from core.chat.model_resolution import validate_run_model
from core.computers import normalize_execution
from core.computers.ssh import SshDirectory
from core.permissions import PermissionCeiling
from core.projects import AgentOverrides
from core.runs import (
    ActiveRunError,
    CompletionActivity,
    Run,
    RunAdmission,
    RunContinuationSource,
    RunExecutor,
    RunKind,
)
from core.secrets.agent_secrets import SecretMasker
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SESSION_EPHEMERAL_META_KEY,
    ChatSession,
    SessionAddress,
    WorkingProjectChoice,
    editable_session_message_index,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies
    from core.chat.chat import ChatLoop

_LOGGER = get_logger("chat")


@dataclass(frozen=True)
class _NewSession:
    """The Session a Run start creates once its target validated.

    ``session_id`` is the id it gets (the store allocates one when ``None``),
    ``agent_overrides`` are stored with it in the creating write, ``actor``
    names who asked for it (see ``ChatSessionManager.create``), and
    ``working_project_id`` is the working Project a Session of an Identity
    Agent starts in (a Project id, ``None`` for the Workspace, or the Agent's
    default Project), and ``ephemeral`` makes it an Ephemeral Session.
    """

    session_id: str | None = None
    agent_overrides: AgentOverrides = field(default_factory=AgentOverrides)
    actor: str | None = None
    working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT
    ephemeral: bool = False
    fast_mode: bool = False
    ssh_directory: SshDirectory | None = None
    execution: JsonObject | None = None

    def metadata(self, agent: Any, permission_ceiling: PermissionCeiling | None) -> JsonObject:
        """The metadata the Session is created with."""
        metadata = (
            self.agent_overrides.with_ceiling(permission_ceiling)
            .capture(agent)
            .capture_access(agent)
            .session_metadata()
        )
        if self.fast_mode:
            metadata["fast_mode"] = True
        if self.ephemeral:
            metadata[SESSION_EPHEMERAL_META_KEY] = True
        if self.execution is not None:
            metadata["execution"] = normalize_execution(self.execution)
        return metadata


async def admit_run(
    loop: ChatLoop,
    agent_id: str,
    content: str | list[ContentBlock] | None = None,
    *,
    session_id: str | None,
    create_missing: bool,
    new_session: _NewSession | None = None,
    internal: bool = False,
    input_origin: InputOrigin | None = None,
    sender: MessageSender | None = None,
    reply_surface: ReplySurface | None = None,
    project_id: str | None = None,
    run_overrides: AgentOverrides | None = None,
    tool_restriction: Sequence[str] | None = None,
    tool_denial_resolver: Callable[[str], str | None] | None = None,
    max_tool_iterations: int | None = None,
    input_persisted_hook: Callable[[], None] | None = None,
    run_kind: RunKind = RunKind.USER,
    work_id: str | None = None,
    contributes_to_agent_activity: bool = True,
    completion_activity: CompletionActivity | None = None,
    schedule_id: str | None = None,
    schedule_scope: str | None = None,
    cron_approval_scope: str | None = None,
    notification_policy: Callable[[], str] | None = None,
    edit_message_id: str | None = None,
    source_session_id: str | None = None,
    continuation_source: RunContinuationSource | None = None,
    expected_session_generation_id: str | None = None,
    context_note: str | ChatMessage | None = None,
    context_note_factory: Callable[[], str] | None = None,
    permission_ceiling: PermissionCeiling | None = None,
    auto_resume_of: str | None = None,
    retry_of: str | None = None,
    start_guard: Callable[[], None] | None = None,
    prepare_guard: Callable[[], Awaitable[None]] | None = None,
) -> Run:
    _validate_run_tool_iteration_limit(max_tool_iterations)
    if continuation_source is not None and (
        continuation_source.project_id,
        continuation_source.agent_id,
        continuation_source.session_id,
    ) != (project_id, agent_id, session_id):
        raise ChatError("Continuation settings belong to another Session")
    if session_id is None and create_missing and new_session is None:
        new_session = _NewSession()
    async with loop._dependencies.run_manager.prepare_admission(
        agent_id,
        project_id=project_id,
        session_id=new_session.session_id if new_session is not None else session_id,
    ) as preparation:
        if prepare_guard is not None:
            await prepare_guard()
        session = None
        if new_session is None:
            try:
                session = await get_session(
                    loop._dependencies, agent_id, session_id, project_id=project_id
                )
            except SessionNotFoundError:
                if not create_missing:
                    raise
                new_session = _NewSession(session_id=session_id)
        binding = None
        if session_id is not None:
            binding = await loop._owned_runs.input_binding(
                SessionAddress(project_id, agent_id, session_id),
                allow_app_chat=edit_message_id is not None,
            )
        if expected_session_generation_id is not None and (
            session is None or session.generation_id != expected_session_generation_id
        ):
            raise SessionNotFoundError("The completion's Session was replaced")
        if (
            continuation_source is not None
            and continuation_source.generation_id is not None
            and (session is None or session.generation_id != continuation_source.generation_id)
        ):
            raise ChatError("The continuation's Session is no longer available")
        resolver = loop._dependencies.agent_resolver
        if binding is not None:
            agent = await resolver.resolve_temporary_agent_async(
                binding.address, generation_id=binding.generation_id, session=binding.address
            )
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, session_id=session_id
            )
        elif new_session is None:
            agent = await resolver.resolve_agent_async(
                project_id, agent_id, session_id=session_id, run_overrides=run_overrides
            )
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, session_id=session_id
            )
        else:
            agent = await resolver.resolve_agent_async(
                project_id,
                agent_id,
                new_session_overrides=new_session.agent_overrides,
                run_overrides=run_overrides,
            )
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, requested=new_session.working_project_id
            )
        await preparation.bind_working_project(working_project_id)
        _reject_live_input(agent, run_kind)
        await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, loop._dependencies, agent)
        session_agent = agent
        if run_overrides is not None and not run_overrides.is_empty:
            # Capture ordinary defaults, never the temporary Run settings. A
            # replaced Session Model need not be available for this Run.
            session_agent = await resolver.resolve_agent_async(
                project_id,
                agent_id,
                session_id=session_id if new_session is None else None,
                new_session_overrides=new_session.agent_overrides if new_session else None,
                require_model=False,
            )
        if new_session is not None:
            session = await preparation.create_session(
                loop._dependencies.sessions,
                actor=new_session.actor,
                run_kind=run_kind if run_kind is RunKind.CRON else None,
                metadata=new_session.metadata(session_agent, permission_ceiling),
                ssh_directory=new_session.ssh_directory,
                working_project_id=_stored_working_project(project_id, working_project_id),
            )
        else:
            assert session is not None
            await loop._dependencies.sessions.run_async(
                resolver.capture_session_settings, session.address, session_agent
            )
            if permission_ceiling is not None:
                await loop._dependencies.sessions.run_async(
                    resolver.join_session_ceiling, session.address, permission_ceiling
                )
        if edit_message_id is not None:
            if internal or not isinstance(content, str):
                raise ChatError("history edits require visible plain-text content")
            editable_session_message_index(await session.load_active_async(), edit_message_id)
        manager = loop._dependencies.run_manager
        try:
            content, masker_for_input = await prepare_run_input(
                loop._dependencies,
                session.address,
                content,
                internal=internal,
                sender=sender,
                reply_surface=reply_surface,
                run_kind=run_kind,
            )
        except BaseException:
            if new_session is not None:
                preparation.release()
                await discard_new_session(loop._dependencies, session)
            raise
        request = _RunRequest(
            content=content,
            run_overrides=run_overrides,
            internal=internal,
            input_origin=input_origin,
            sender=sender,
            reply_surface=reply_surface,
            tool_restriction=(tuple(tool_restriction) if tool_restriction is not None else None),
            tool_denial_resolver=tool_denial_resolver,
            max_tool_iterations=max_tool_iterations,
            input_persisted_hook=input_persisted_hook,
            edit_message_id=edit_message_id,
            extension_app_chat=binding is not None,
            context_note=masked_context_note(context_note, masker_for_input()),
            cron_approval_scope=cron_approval_scope,
        )
        address = SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session.id)
        try:
            return await manager.start(
                address,
                _QueuedRunExecutor(loop, request),
                admission=RunAdmission(
                    working_project_id=working_project_id,
                    run_kind=run_kind,
                    work_id=work_id,
                    contributes_to_agent_activity=contributes_to_agent_activity,
                    completion_activity=completion_activity,
                    schedule_id=schedule_id,
                    schedule_scope=schedule_scope,
                    run_overrides=run_overrides,
                    notification_policy=notification_policy,
                    prepare_executor=_run_start_preparer(
                        context_note_factory, masker_for_input, start_guard
                    ),
                    source_session_id=source_session_id,
                    parent_source=(
                        continuation_source.parent_source if continuation_source else None
                    ),
                    expected_session_generation_id=(
                        expected_session_generation_id
                        or (continuation_source.generation_id if continuation_source else None)
                        or session.generation_id
                    ),
                    history_edit=edit_message_id is not None,
                    auto_resume_of=auto_resume_of,
                    retry_of=retry_of,
                ),
            )
        except BaseException:
            # Another request may already have used the Session we just created.
            if new_session is not None:
                preparation.release()
                await discard_new_session(loop._dependencies, session)
            raise


async def discard_new_session(dependencies: ChatLoopDependencies, session: ChatSession) -> None:
    """Remove a Session this start created for a Run it could not start (best effort)."""
    sessions = dependencies.sessions
    address = session.address
    try:
        async with dependencies.run_manager.session_admission_guard(address, created_session=True):
            if session.generation_id is not None:
                discarded = await sessions.run_async(
                    sessions.discard_unused, address, session.generation_id
                )
                if discarded and dependencies.secrets is not None:
                    await dependencies.secrets.run_async(
                        dependencies.secrets.remove_session,
                        address,
                        generation_id=session.generation_id,
                    )
    except ActiveRunError:
        # Active/queued work or another lifecycle operation owns this Session now.
        return
    except Exception:
        _LOGGER.warning(
            "Could not remove the unused new Session (agent=%s session=%s)",
            address.agent_id,
            address.session_id,
            exc_info=True,
        )


async def get_session(
    dependencies: ChatLoopDependencies,
    agent_id: str,
    session_id: str | None,
    *,
    project_id: str | None = None,
) -> ChatSession:
    if session_id is None:
        raise ChatSessionError("session id is required")
    return await dependencies.sessions.get_async(
        SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
    )


def _stored_working_project(project_id: str | None, working_project_id: str | None) -> str | None:
    """Return the working Project a new Session stores: none for a Project Session."""
    return None if project_id is not None else working_project_id


def _reject_live_input(agent: Any, run_kind: RunKind) -> None:
    """Refuse typed input to a Session that records a Live voice call."""
    if is_live_agent(agent) and run_kind != RunKind.LIVE:
        raise ChatError("This Session records a Live voice call; it takes no typed messages.")


def _validate_run_tool_iteration_limit(max_tool_iterations: int | None) -> None:
    if max_tool_iterations is not None and max_tool_iterations < 0:
        raise ChatError("max tool iterations must not be negative")


def _run_start_preparer(
    factory: Callable[[], str] | None,
    masker_for_input: Callable[[], SecretMasker],
    guard: Callable[[], None] | None,
) -> Callable[[RunExecutor], RunExecutor] | None:
    """Check live access and resolve programmatic context at actual Run start."""
    if factory is None and guard is None:
        return None

    def prepare(executor: RunExecutor) -> RunExecutor:
        if guard is not None:
            guard()
        if factory is not None:
            return _prepare_context_input(factory, masker_for_input, executor)
        return executor

    return prepare


def _prepare_context_input(
    factory: Callable[[], str], masker_for_input: Callable[[], SecretMasker], executor: RunExecutor
) -> RunExecutor:
    assert isinstance(executor, _QueuedRunExecutor)
    return replace(
        executor, request=replace(executor.request, context_note=masker_for_input().mask(factory()))
    )
