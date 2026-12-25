"""Chat admission and Queue coordination."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from core.agents import is_live_agent
from core.chat._accessor_inputs import AccessorChatSubmission, AccessorInputs
from core.chat._agentic_progression import AgenticProgression
from core.chat._external_run import ExternalRun, start_external_run
from core.chat._queued_input import QueuedChatInput as _QueuedRunExecutor
from core.chat._request_builder import RequestBuilder
from core.chat._run_execution import RunExecution
from core.chat._run_state import (
    _RunRequest,
    joined_input_authority,
    require_session_working_directory,
)
from core.chat._secret_capture import masked_context_note, prepare_run_input
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.block_resolver import ContentBlockResolver
from core.chat.compaction_host import ChatCompactionHost
from core.chat.content_blocks import ContentBlock, masked_content
from core.chat.errors import (
    ChatError,
    ChatSessionError,
    CompactionUnavailableError,
)
from core.chat.file_mentions import MentionRead
from core.chat.messages import (
    ChatMessage,
    InputOrigin,
    JsonObject,
    MessageSender,
    ReplySurface,
    _display_content_preview,
    queue_content_is_editable,
)
from core.chat.model_resolution import (
    validate_run_model,
)
from core.chat.request_runner import WireRequestRunner
from core.compaction.run_coordination import CompactionRunCoordinator
from core.computers import normalize_execution
from core.computers.policy import delegated_ssh_authority
from core.computers.ssh import SshDirectory
from core.permissions import PermissionCeiling
from core.projects import AgentOverrides
from core.runs import (
    ActiveRunError,
    CompletionActivity,
    QueuedRunItem,
    Run,
    RunAdmission,
    RunCancelledError,
    RunContinuationSource,
    RunExecutionOwner,
    RunExecutor,
    RunKind,
    WaitingWorkAdmission,
)
from core.secrets.agent_secrets import SecretMasker
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SESSION_EPHEMERAL_META_KEY,
    ChatSession,
    SessionAddress,
    TemporarySessionBinding,
    WorkingProjectChoice,
    editable_session_message_index,
)
from core.sessions.errors import SessionAlreadyExistsError, SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_authority, ssh_work_scope

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies, ReflectionNotifier, SessionTitleNotifier
    from core.compaction import CompactionService
    from core.computers.ssh import SshDirectory
    from core.tools.on_demand import ToolListing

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


class ChatLoop:
    """Admit and queue Chat Runs through the shared Run manager."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        *,
        max_tool_iterations: int | None = None,
        attachment_resolver: ContentBlockResolver | None = None,
        compaction_service: CompactionService | None = None,
        reflection_service: ReflectionNotifier | None = None,
        session_title_service: SessionTitleNotifier | None = None,
    ) -> None:
        _validate_run_tool_iteration_limit(max_tool_iterations)
        self._dependencies = dependencies
        self._max_tool_iterations = max_tool_iterations
        self._attachment_resolver = attachment_resolver
        self._compaction_service = compaction_service
        self._reflection_service = reflection_service
        self._session_title_service = session_title_service
        self._accessor_inputs = AccessorInputs(self)
        wire_requests = WireRequestRunner(dependencies=dependencies)
        self._requests = RequestBuilder(dependencies, wire_requests, attachment_resolver)
        self._compaction_runs = CompactionRunCoordinator(
            host=ChatCompactionHost(dependencies, self._requests, compaction_service)
        )
        progression = AgenticProgression(
            dependencies,
            self._requests,
            wire_requests,
            self._compaction_runs,
            compaction_service,
            max_tool_iterations=max_tool_iterations,
            attachment_store=attachment_resolver.attachment_store if attachment_resolver else None,
        )
        self._execution = RunExecution(
            dependencies,
            self._requests,
            progression,
            compaction_service,
            reflection_service,
            session_title_service,
        )

    @property
    def compaction_service(self) -> CompactionService | None:
        """The loop's Compaction service; ``None`` disables Compaction."""
        return self._compaction_service

    async def lookup_accessor_input(
        self, input_id: str, *, request_hash: str, owned_operator: bool = False
    ) -> AccessorChatSubmission | None:
        """Resolve a durable retry before any new Session or input expansion."""
        return await self._accessor_inputs.lookup(
            input_id, request_hash, owned_operator=owned_operator
        )

    async def owned_chat_writable(self, binding: TemporarySessionBinding) -> bool:
        """A display hint only. Admission always rechecks the live binding."""
        try:
            await self._accessor_inputs.chat_owner(binding)
        except ChatError:
            return False
        return True

    async def check_queued_owner(self, address: SessionAddress, item: QueuedRunItem) -> None:
        await self._accessor_inputs.check_queued_owner(address, item)

    async def owned_chat_binding(
        self, address: SessionAddress, owner: RunExecutionOwner
    ) -> TemporarySessionBinding:
        return await self._accessor_inputs.owned_binding(address, owner)

    async def submit_accessor_input(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        input_id: str,
        request_hash: str,
        fresh_input_id: bool = False,
        owned_operator: bool = False,
        session_id: str | None = None,
        new_session: bool = False,
        agent_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        input_source_id: str | None = None,
        automation_id: str | None = None,
        schedule_scope: str | None = None,
        expected_generation_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
        ephemeral: bool = False,
        fast_mode: bool = False,
        execution: JsonObject | None = None,
        input_origin: InputOrigin | None = None,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
        context_note: str | ChatMessage | None = None,
        ui_context: dict[str, str | list[str]] | None = None,
        file_reads: Sequence[MentionRead] = (),
    ) -> AccessorChatSubmission:
        """Commit normal Accessor input and install it in the shared Run Queue."""
        return await self._accessor_inputs.submit(
            agent_id,
            content,
            input_id=input_id,
            request_hash=request_hash,
            fresh_input_id=fresh_input_id,
            owned_operator=owned_operator,
            session_id=session_id,
            new_session=new_session,
            agent_overrides=agent_overrides,
            run_overrides=run_overrides,
            input_source_id=input_source_id,
            automation_id=automation_id,
            schedule_scope=schedule_scope,
            expected_generation_id=expected_generation_id,
            working_project_id=working_project_id,
            ephemeral=ephemeral,
            fast_mode=fast_mode,
            execution=execution,
            ssh_directory=ssh_directory,
            input_origin=input_origin,
            reply_surface=reply_surface,
            project_id=project_id,
            context_note=context_note,
            ui_context=ui_context,
            file_reads=file_reads,
        )

    async def restore_accessor_inputs(self) -> None:
        """Recover accepted, unstarted inputs before the server admits clients."""
        await self._accessor_inputs.restore()

    async def submit_session_message(
        self,
        *,
        source: SessionAddress,
        source_ref: str,
        expected_source_generation_id: str,
        target: SessionAddress,
        expected_generation_id: str,
        content: str,
        input_id: str,
        request_hash: str,
    ) -> AccessorChatSubmission:
        """Durably accept attributed peer input into the existing Session Queue.

        The caller authorizes the source and destination before this seam.
        Both generations are rechecked before acceptance; the accepted message
        steers a busy Run and starts a Run when idle.
        """
        if source == target:
            raise ChatError("A Session cannot send a peer message to itself.")
        if not content.strip() or not source_ref:
            raise ChatError("A Session message needs content and a source reference.")
        return await self._accessor_inputs.submit(
            target.agent_id,
            content,
            input_id=input_id,
            request_hash=request_hash,
            session_id=target.session_id,
            project_id=target.project_id,
            sender=MessageSender(id=source_ref, display_name=source.agent_id, kind="session"),
            expected_generation_id=expected_generation_id,
            source=source,
            expected_source_generation_id=expected_source_generation_id,
        )

    def prepare_accessor_inputs(self) -> None:
        """Install startup input projections before bootstrap yields to producers."""
        self._accessor_inputs.prepare()

    async def remove_accessor_queued(self, address: SessionAddress, item_id: str) -> bool:
        """Persist withdrawal before removing a queued input."""
        return await self._accessor_inputs.remove(address, item_id)

    async def steer_accessor_queued(self, address: SessionAddress, item_id: str) -> QueuedRunItem:
        """Persist steering selection before exposing it in the Queue."""
        return await self._accessor_inputs.steer(address, item_id)

    async def update_accessor_queued(
        self,
        address: SessionAddress,
        item_id: str,
        content: str | list[ContentBlock],
        *,
        input_origin: InputOrigin | None = None,
        reply_surface: ReplySurface | None = None,
        file_reads: Sequence[MentionRead] = (),
        expected_content: str | None = None,
    ) -> bool:
        """Persist edited captured input before replacing its queued executor."""
        return await self._accessor_inputs.update(
            address,
            item_id,
            content,
            input_origin=input_origin,
            reply_surface=reply_surface,
            file_reads=file_reads,
            expected_content=expected_content,
        )

    def run_executor(
        self,
        content: str | list[ContentBlock],
        *,
        reply_surface: ReplySurface | None = None,
        temporary_parent_binding: TemporarySessionBinding | None = None,
        parent_agent_input: bool = False,
        context_note: str | None = None,
    ) -> RunExecutor:
        """Return a run-manager executor that runs *content* through this loop.

        The run's project anchor rides ``run.project_id`` (set by the run manager
        from the ``project_id`` passed to ``start``/``enqueue``), not this
        closure: an identity run keeps ``run.project_id is None`` and today's
        behavior; a project run executes project-scoped (session under the
        project anchor, tool cwd = repo). The public way for other domains
        (sub-agents) to hand the run manager an executor. ``parent_agent_input``
        marks *content* as written by the Parent Agent of a Sub-Agent Session.
        The executor can steer a running Run when the request allows it.
        """
        request = _RunRequest(
            content=content,
            reply_surface=reply_surface,
            temporary_parent_binding=temporary_parent_binding,
            parent_agent_input=parent_agent_input,
            context_note=context_note,
        )
        return _QueuedRunExecutor(self, request)

    async def send(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        session_id: str | None = None,
        input_origin: InputOrigin | None = None,
        project_id: str | None = None,
    ) -> ChatMessage:
        """Run one persisted chat turn and return the final assistant message.

        ``project_id=None`` is the global identity session (today's behavior,
        exactly unchanged); a set ``project_id`` opens the session under the
        project anchor and resolves tool cwd to the project repo.
        """
        try:
            run = await self._start_run(
                agent_id,
                content,
                session_id=session_id,
                create_missing=True,
                input_origin=input_origin,
                project_id=project_id,
            )
        except SessionAlreadyExistsError as conflict:
            if session_id is None:
                raise
            # A concurrent creator won after our lookup. Resolve the Agent and
            # Working Project again against the generation that actually exists.
            run = await self.start_run(
                agent_id,
                content,
                session_id=session_id,
                expected_session_generation_id=conflict.generation_id,
                input_origin=input_origin,
                project_id=project_id,
            )
        return cast(ChatMessage, await run.wait())

    async def start_run(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        session_id: str,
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
        """Start one chat run against an existing session for server-facing callers.

        ``project_id=None`` keeps today's identity behavior; a set ``project_id``
        opens the session under the project anchor and keys the run to it.

        ``tool_restriction`` limits which tools this run may actually *dispatch*
        (an intersection with the agent's effective allowlist); it deliberately
        does not touch the provider tool definitions or the system prompt, so a
        restricted run keeps a byte-identical prompt prefix (the prompt-cache
        invariant). ``None`` is the unrestricted default.

        ``max_tool_iterations`` narrows the loop's dispatched Tool-iteration
        limit for this run only (it never raises it); reaching it fails further
        Tool Calls with ``tool_iteration_limit`` and asks for the final answer.
        ``None`` keeps the loop's limit, which is unlimited by default.

        ``source_session_id`` attributes a review Run executing in a fork to the
        Session it examines; it is accessor-only provenance on the Run.

        ``run_overrides`` replaces Model settings only for this Run. It does
        not change the Session's saved settings or the Agent's defaults.
        ``continuation_source`` keeps the originating delegation ancestry and
        binds a completion to the captured Session generation.

        ``context_note`` is stored as a note right before the input, for context
        the Model reads with it, such as what happened since the previous Run;
        a prepared note keeps its display record, and an internal Run stores it
        before its input note too.

        ``context_note_factory`` replaces that note at actual Run start, after
        any Queue wait. It must be synchronous and use only in-memory state;
        it may refuse admission before a Run is created.

        ``start_guard`` can refuse admission at the same point without supplying a note.
        ``prepare_guard`` can perform I/O once the Run preparation holds the target stable.

        ``permission_ceiling`` bounds this Run by the boundary of the Session
        that caused it (a Cron job's creator) on top of the Agent's own rules.
        It is joined into the Session's stored ceiling, so every later Run of
        the Session, follow-ups included, stays within it.
        """
        return await self._start_run(
            agent_id,
            content,
            session_id=session_id,
            create_missing=False,
            internal=internal,
            input_origin=input_origin,
            sender=sender,
            reply_surface=reply_surface,
            project_id=project_id,
            run_overrides=run_overrides,
            tool_restriction=tool_restriction,
            tool_denial_resolver=tool_denial_resolver,
            max_tool_iterations=max_tool_iterations,
            input_persisted_hook=input_persisted_hook,
            run_kind=run_kind,
            work_id=work_id,
            contributes_to_agent_activity=contributes_to_agent_activity,
            completion_activity=completion_activity,
            schedule_id=schedule_id,
            schedule_scope=schedule_scope,
            cron_approval_scope=cron_approval_scope,
            notification_policy=notification_policy,
            source_session_id=source_session_id,
            continuation_source=continuation_source,
            expected_session_generation_id=expected_session_generation_id,
            context_note=context_note,
            context_note_factory=context_note_factory,
            permission_ceiling=permission_ceiling,
            auto_resume_of=auto_resume_of,
            retry_of=retry_of,
            start_guard=start_guard,
            prepare_guard=prepare_guard,
        )

    async def edit_run(
        self,
        agent_id: str,
        content: str,
        *,
        session_id: str,
        message_id: str,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
    ) -> Run:
        """Start one idle-only Run from an earlier active plain-text User message."""
        return await self._start_run(
            agent_id,
            content,
            session_id=session_id,
            create_missing=False,
            reply_surface=reply_surface,
            project_id=project_id,
            edit_message_id=message_id,
        )

    async def start_run_in_new_session(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        session_id: str | None = None,
        agent_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
        ephemeral: bool = False,
        execution: JsonObject | None = None,
        actor: str | None = None,
        internal: bool = False,
        input_origin: InputOrigin | None = None,
        sender: MessageSender | None = None,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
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
        context_note: str | ChatMessage | None = None,
        context_note_factory: Callable[[], str] | None = None,
        permission_ceiling: PermissionCeiling | None = None,
        auto_resume_of: str | None = None,
    ) -> Run:
        """Validate a target, create its Session, and start one Run.

        A new conversation and automation entry points use this instead of
        creating a Session before target/model/provider validation: the Agent,
        its Model (including an override Model) and Provider are checked first,
        then the Session is created with ``agent_overrides`` in the same write,
        so the first Run already runs with them. A rejected start leaves no
        Session behind: a start the Run manager refuses after the creation
        removes the Session again. ``session_id`` is the id the new Session gets
        (an existing Session at that id fails the start); ``actor`` names who
        asked for the Session (``rpc``, ``command``) and makes its creation log
        at INFO. A Session of an Identity Agent works in ``working_project_id``
        for its whole life: a Project id (it must exist), ``None`` for the
        Agent's Workspace, or by default the Agent's default Project; a Project
        Agent's Session works in its address Project and takes no other.
        ``ephemeral`` creates an Ephemeral Session (``SESSION_EPHEMERAL_META_KEY``).
        The server-facing :meth:`start_run` contract still requires an explicitly
        existing Session. ``context_note`` is as in :meth:`start_run`.
        """
        return await self._start_run(
            agent_id,
            content,
            session_id=None,
            create_missing=True,
            new_session=_NewSession(
                session_id=session_id,
                agent_overrides=agent_overrides or AgentOverrides(),
                actor=actor,
                working_project_id=working_project_id,
                ephemeral=ephemeral,
                execution=execution,
                ssh_directory=ssh_directory,
            ),
            internal=internal,
            input_origin=input_origin,
            sender=sender,
            reply_surface=reply_surface,
            project_id=project_id,
            run_overrides=run_overrides,
            tool_restriction=tool_restriction,
            tool_denial_resolver=tool_denial_resolver,
            max_tool_iterations=max_tool_iterations,
            input_persisted_hook=input_persisted_hook,
            run_kind=run_kind,
            work_id=work_id,
            contributes_to_agent_activity=contributes_to_agent_activity,
            completion_activity=completion_activity,
            schedule_id=schedule_id,
            schedule_scope=schedule_scope,
            cron_approval_scope=cron_approval_scope,
            notification_policy=notification_policy,
            context_note=context_note,
            context_note_factory=context_note_factory,
            permission_ceiling=permission_ceiling,
            auto_resume_of=auto_resume_of,
        )

    async def queue_run(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        session_id: str,
        internal: bool = False,
        input_origin: InputOrigin | None = None,
        sender: MessageSender | None = None,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
        run_overrides: AgentOverrides | None = None,
        tool_restriction: Sequence[str] | None = None,
        tool_denial_resolver: Callable[[str], str | None] | None = None,
        max_tool_iterations: int | None = None,
        waiting_work_admission: WaitingWorkAdmission | None = None,
        input_persisted_hook: Callable[[], None] | None = None,
        run_kind: RunKind = RunKind.USER,
        work_id: str | None = None,
        contributes_to_agent_activity: bool = True,
        completion_activity: CompletionActivity | None = None,
        schedule_id: str | None = None,
        schedule_scope: str | None = None,
        cron_approval_scope: str | None = None,
        notification_policy: Callable[[], str] | None = None,
        context_note: str | ChatMessage | None = None,
        context_note_factory: Callable[[], str] | None = None,
        permission_ceiling: PermissionCeiling | None = None,
        steering: bool = False,
        expected_session_generation_id: str | None = None,
        start_guard: Callable[[], None] | None = None,
        prepare_guard: Callable[[], Awaitable[None]] | None = None,
    ) -> QueuedRunItem:
        """Queue one chat run for a busy session or start it immediately when idle.

        ``project_id`` scopes the session/run to a project anchor; ``None`` keeps
        today's identity behavior. ``max_tool_iterations`` and ``context_note``
        are as in :meth:`start_run`.
        ``steering`` selects eligible input at admission. Live input can carry
        its context note into the active Run with the same atomic append.
        """
        async with self._dependencies.run_manager.prepare_admission(
            agent_id, project_id=project_id, session_id=session_id
        ) as preparation:
            if prepare_guard is not None:
                await prepare_guard()
            _validate_run_tool_iteration_limit(max_tool_iterations)
            session = await self._get_session_async(agent_id, session_id, project_id=project_id)
            if expected_session_generation_id not in (None, session.generation_id):
                raise SessionNotFoundError("The target Session was replaced")
            await self._input_binding(session.address)
            resolver = self._dependencies.agent_resolver
            agent = await resolver.resolve_agent_async(
                project_id, agent_id, session_id=session_id, run_overrides=run_overrides
            )
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, session_id=session_id
            )
            await preparation.bind_working_project(working_project_id)
            _reject_live_input(agent, run_kind)
            await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
            channel_message = (
                run_kind == RunKind.CHANNEL
                and reply_surface is not None
                and reply_surface.kind == "channel"
                and not internal
            )
            if channel_message:
                # Channel ingress uses this one admission path even on an idle Session.
                await self._dependencies.sessions.run_async(
                    resolver.capture_session_settings, session.address, agent
                )
            manager = self._dependencies.run_manager
            prepared_content, masker_for_input = await prepare_run_input(
                self._dependencies,
                session.address,
                content,
                internal=internal,
                sender=sender,
                reply_surface=reply_surface,
                run_kind=run_kind,
            )
            assert prepared_content is not None
            request = _RunRequest(
                content=prepared_content,
                run_overrides=run_overrides,
                internal=internal,
                input_origin=input_origin,
                sender=sender,
                reply_surface=reply_surface,
                tool_restriction=(
                    tuple(tool_restriction) if tool_restriction is not None else None
                ),
                tool_denial_resolver=tool_denial_resolver,
                max_tool_iterations=max_tool_iterations,
                input_persisted_hook=input_persisted_hook,
                context_note=masked_context_note(context_note, masker_for_input()),
                cron_approval_scope=cron_approval_scope,
            )
            # Live input carries a conversation snapshot with each request. It
            # can steer only when that snapshot is persisted with the input.
            steering_request = (
                replace(request, context_note=None) if run_kind == RunKind.LIVE else request
            )
            steerable = (
                steering_request.supports_steering
                and (channel_message or run_kind in {RunKind.USER, RunKind.LIVE})
                and context_note_factory is None
                and (start_guard is None or channel_message)
            )
            if steering and not steerable:
                raise ChatError("this queued input cannot steer a Run")
            if permission_ceiling is not None:
                await self._dependencies.sessions.run_async(
                    resolver.join_session_ceiling, session.address, permission_ceiling
                )
            executor = _QueuedRunExecutor(self, request)
            item = await manager.enqueue(
                SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session.id),
                executor,
                display_content=_display_content_preview(prepared_content),
                editable=queue_content_is_editable(prepared_content),
                steerable=steerable,
                steering=steering,
                internal=internal,
                waiting_work_admission=waiting_work_admission,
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
                    expected_session_generation_id=session.generation_id,
                ),
            )
            if steering:
                executor.prepare_media(item)
            return item

    async def build_queue_update(
        self,
        agent_id: str,
        session_id: str,
        content: str | list[ContentBlock],
        queued_item: QueuedRunItem,
        input_origin: InputOrigin | None = None,
        project_id: str | None = None,
        reply_surface: ReplySurface | None = None,
    ) -> tuple[str, RunExecutor, str]:
        """Build replacement data for a queued run without mutating queue state."""
        executor = queued_item.executor
        if not isinstance(executor, _QueuedRunExecutor) or executor.loop is not self:
            raise ChatError("queued item is not an editable chat request")
        await executor.check_target(SessionAddress(project_id, agent_id, session_id), "edit")
        resolver = self._dependencies.agent_resolver
        if executor.request.extension_app_chat or executor.request.owned_chat:
            address = SessionAddress(project_id, agent_id, session_id)
            if executor.request.owned_chat:
                await self.check_queued_owner(address, queued_item)
                assert queued_item.admission.owner is not None
                binding = await self.owned_chat_binding(address, queued_item.admission.owner)
            else:
                binding = await executor.app_chat_binding(
                    address, queued_item.admission.expected_session_generation_id
                )
            agent = await resolver.resolve_temporary_agent_async(
                address, generation_id=binding.generation_id, session=address
            )
        else:
            agent = await resolver.resolve_agent_async(
                project_id,
                agent_id,
                session_id=session_id,
                run_overrides=executor.request.run_overrides,
            )
        await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
        session = await self._get_session_async(agent_id, session_id, project_id=project_id)
        masker = self._dependencies.secret_masker_for(
            session.address, passed_only=await self._dependencies.input_passed_only(session.address)
        )
        content = masked_content(content, masker)
        return (
            session.id,
            executor.with_edited_content(content, input_origin, reply_surface),
            _display_content_preview(content),
        )

    async def start_compaction_run(
        self,
        agent_id: str,
        session_id: str,
        instruction: str | None = None,
        *,
        project_id: str | None = None,
    ) -> Run:
        """Start manual Compaction as the Session's active observable Run.

        A Session of a temporary Agent compacts as that Agent, from the admitted
        configuration of its binding, as the Session's own Runs run. The
        owner-managed Session itself keeps the Extension's Session Tools and
        prompt blocks in the compacted request and the next prompt epoch; a
        child Session the Agent delegated to itself has neither.
        """
        async with self._dependencies.run_manager.prepare_admission(
            agent_id, project_id=project_id, session_id=session_id
        ) as preparation:
            compaction_service = self._compaction_service
            if compaction_service is None:
                raise CompactionUnavailableError("Compaction is not available.")

            session = await self._get_session_async(agent_id, session_id, project_id=project_id)
            resolver = self._dependencies.agent_resolver
            sessions = self._dependencies.sessions
            metadata = await sessions.get_metadata_async(session.address)
            with ssh_work_scope(
                joined_input_authority(ssh_work_authority(), delegated_ssh_authority(metadata))
            ):
                await require_session_working_directory(self._dependencies, session.address)
                binding = await sessions.run_async(sessions.temporary_binding, session.address)
                if binding is None:
                    binding = await sessions.run_async(
                        sessions.temporary_agent_binding, project_id, agent_id
                    )
                agent = (
                    await resolver.resolve_temporary_agent_async(
                        binding.address,
                        generation_id=binding.generation_id,
                        session=session.address,
                    )
                    if binding is not None
                    else await resolver.resolve_agent_async(
                        project_id, agent_id, session_id=session_id
                    )
                )
                working_project_id = await resolver.resolve_working_project_async(
                    project_id, agent, session_id=session_id
                )
                await preparation.bind_working_project(working_project_id)
                return await self._dependencies.run_manager.start(
                    SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session.id),
                    lambda run: self._compaction_runs.execute_manual_run(
                        run,
                        agent,
                        session,
                        compaction_service,
                        instruction=instruction,
                        temporary_binding=binding,
                    ),
                    admission=RunAdmission(
                        working_project_id=working_project_id,
                        contributes_to_agent_activity=binding is None,
                        expected_session_generation_id=session.generation_id,
                    ),
                )

    async def compact_session(
        self,
        agent_id: str,
        session_id: str,
        instruction: str | None = None,
        *,
        project_id: str | None = None,
    ) -> str:
        """Run manual Compaction to completion for synchronous accessors."""
        try:
            run = await self.start_compaction_run(
                agent_id,
                session_id,
                instruction,
                project_id=project_id,
            )
        except CompactionUnavailableError:
            return "Compaction is not available."
        except ActiveRunError:
            return "Cannot compact while a run is active for this session."

        try:
            await run.wait()
        except RunCancelledError:
            # A Stop during the commit leaves the checkpoint stored.
            if "checkpoint_id" not in run.terminal_payload_extras:
                return "Compaction cancelled."
        except Exception as exc:
            return f"Compaction failed: {exc}"
        return "Context compacted."

    async def _start_run(
        self,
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
        async with self._dependencies.run_manager.prepare_admission(
            agent_id,
            project_id=project_id,
            session_id=new_session.session_id if new_session is not None else session_id,
        ) as preparation:
            if prepare_guard is not None:
                await prepare_guard()
            session = None
            if new_session is None:
                try:
                    session = await self._get_session_async(
                        agent_id, session_id, project_id=project_id
                    )
                except SessionNotFoundError:
                    if not create_missing:
                        raise
                    new_session = _NewSession(session_id=session_id)
            binding = None
            if session_id is not None:
                binding = await self._input_binding(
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
            resolver = self._dependencies.agent_resolver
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
            await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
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
                    self._dependencies.sessions,
                    actor=new_session.actor,
                    run_kind=run_kind if run_kind is RunKind.CRON else None,
                    metadata=new_session.metadata(session_agent, permission_ceiling),
                    ssh_directory=new_session.ssh_directory,
                    working_project_id=_stored_working_project(project_id, working_project_id),
                )
            else:
                assert session is not None
                await self._dependencies.sessions.run_async(
                    resolver.capture_session_settings, session.address, session_agent
                )
                if permission_ceiling is not None:
                    await self._dependencies.sessions.run_async(
                        resolver.join_session_ceiling, session.address, permission_ceiling
                    )
            if edit_message_id is not None:
                if internal or not isinstance(content, str):
                    raise ChatError("history edits require visible plain-text content")
                editable_session_message_index(await session.load_active_async(), edit_message_id)
            manager = self._dependencies.run_manager
            try:
                content, masker_for_input = await prepare_run_input(
                    self._dependencies,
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
                    await self._discard_new_session(session)
                raise
            request = _RunRequest(
                content=content,
                run_overrides=run_overrides,
                internal=internal,
                input_origin=input_origin,
                sender=sender,
                reply_surface=reply_surface,
                tool_restriction=(
                    tuple(tool_restriction) if tool_restriction is not None else None
                ),
                tool_denial_resolver=tool_denial_resolver,
                max_tool_iterations=max_tool_iterations,
                input_persisted_hook=input_persisted_hook,
                edit_message_id=edit_message_id,
                extension_app_chat=binding is not None,
                context_note=masked_context_note(context_note, masker_for_input()),
                cron_approval_scope=cron_approval_scope,
            )
            address = SessionAddress(
                project_id=project_id, agent_id=agent_id, session_id=session.id
            )
            try:
                return await manager.start(
                    address,
                    _QueuedRunExecutor(self, request),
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
                    await self._discard_new_session(session)
                raise

    async def _discard_new_session(self, session: ChatSession) -> None:
        """Remove a Session this start created for a Run it could not start (best effort)."""
        sessions = self._dependencies.sessions
        address = session.address
        try:
            async with self._dependencies.run_manager.session_admission_guard(
                address, created_session=True
            ):
                if session.generation_id is not None:
                    discarded = await sessions.run_async(
                        sessions.discard_unused, address, session.generation_id
                    )
                    if discarded and self._dependencies.secrets is not None:
                        await self._dependencies.secrets.run_async(
                            self._dependencies.secrets.remove_session,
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

    async def mask_user_input(self, address: SessionAddress, content: str) -> str:
        """Mask text for the Session receiving an Extension input."""
        masker = self._dependencies.secret_masker_for(
            address, passed_only=await self._dependencies.input_passed_only(address)
        )
        return masker.mask(content)

    async def start_temporary_run(
        self,
        binding: TemporarySessionBinding,
        content: str,
        *,
        owner: Any = None,
        input_id: str | None = None,
        owner_carrier: tuple[ChatMessage, str, str] | None = None,
        resume_carrier: bool = False,
    ) -> Run:
        """Start one owner-authorized temporary Session through the normal Chat engine."""

        async with self._dependencies.run_manager.prepare_admission(
            binding.address.agent_id,
            project_id=binding.address.project_id,
            session_id=binding.address.session_id,
        ) as preparation:
            current = await self._dependencies.sessions.run_async(
                self._dependencies.sessions.temporary_binding, binding.address
            )
            if current != binding:
                raise ChatError(
                    "This Session is no longer available. Check its state through its Extension."
                )
            agent = await self._dependencies.agent_resolver.resolve_temporary_agent_async(
                binding.address, generation_id=binding.generation_id, session=binding.address
            )
            working_project_id = (
                await self._dependencies.agent_resolver.resolve_working_project_async(
                    binding.address.project_id, agent, session_id=binding.address.session_id
                )
            )
            await preparation.bind_working_project(working_project_id)
            await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
            await self._get_session_async(
                binding.address.agent_id,
                binding.address.session_id,
                project_id=binding.address.project_id,
            )
            request = _RunRequest(
                content=content,
                temporary_binding=binding,
                input_already_persisted=owner_carrier is not None,
            )
            return await self._dependencies.run_manager.start(
                binding.address,
                lambda run: self._execution._execute_run(run, request),
                admission=RunAdmission(
                    working_project_id=working_project_id,
                    contributes_to_agent_activity=False,
                    owner=owner,
                    input_id=input_id,
                    owner_carrier=owner_carrier,
                    resume_carrier=resume_carrier,
                    expected_session_generation_id=binding.generation_id,
                ),
            )

    async def start_owned_continuation(
        self,
        address: SessionAddress,
        owner: Any,
        content: str,
        input_id: str,
        input_persisted_hook: Callable[[], None] | None = None,
        *,
        completion_receipts: tuple[str, ...] = (),
        expected_session_generation_id: str | None = None,
    ) -> Run:
        """Continue a normal Session under an Extension-owned descendant Run."""
        async with self._dependencies.run_manager.prepare_admission(
            address.agent_id, project_id=address.project_id, session_id=address.session_id
        ) as preparation:
            if not isinstance(content, str) or not content:
                raise ChatError("owned continuation content is required")
            if not isinstance(input_id, str) or not input_id:
                raise ChatError("owned continuation input id is required")
            parent = await self._dependencies.sessions.run_async(
                self._dependencies.sessions.temporary_binding_by_participant,
                owner_name=owner.extension,
                group_id=owner.group_id,
                participant_id=owner.participant_id,
            )
            if parent is not None and (
                parent.address.agent_id != address.agent_id
                or parent.address.project_id != address.project_id
            ):
                parent = None
            agent = (
                await self._dependencies.agent_resolver.resolve_temporary_agent_async(
                    parent.address, generation_id=parent.generation_id, session=address
                )
                if parent is not None
                else await self._dependencies.agent_resolver.resolve_agent_async(
                    address.project_id, address.agent_id, session_id=address.session_id
                )
            )
            working_project_id = (
                await self._dependencies.agent_resolver.resolve_working_project_async(
                    address.project_id, agent, session_id=address.session_id
                )
            )
            await preparation.bind_working_project(working_project_id)
            await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
            session = await self._get_session_async(
                address.agent_id,
                address.session_id,
                project_id=address.project_id,
            )
            if expected_session_generation_id not in (None, session.generation_id):
                raise SessionNotFoundError("The completion's Session was replaced")
            request = _RunRequest(
                content=content,
                internal=True,
                input_persisted_hook=input_persisted_hook,
                context_note=replace(ChatMessage.note(""), completion_receipts=completion_receipts)
                if completion_receipts
                else None,
                temporary_parent_binding=parent,
            )
            return await self._dependencies.run_manager.start(
                address,
                lambda run: self._execution._execute_run(run, request),
                admission=RunAdmission(
                    working_project_id=working_project_id,
                    run_kind=RunKind.SYSTEM,
                    contributes_to_agent_activity=False,
                    owner=owner,
                    input_id=input_id,
                    expected_session_generation_id=(
                        expected_session_generation_id or session.generation_id
                    ),
                ),
            )

    async def _input_binding(
        self, address: SessionAddress, *, allow_app_chat: bool = False
    ) -> TemporarySessionBinding | None:
        """Only explicitly registered app chat bindings accept an operator's ordinary input."""
        try:
            binding = await self._dependencies.sessions.run_async(
                self._dependencies.sessions.temporary_binding, address
            )
        except SessionNotFoundError:
            return None
        return self._checked_input_binding(binding, allow_app_chat=allow_app_chat)

    def _checked_input_binding(
        self, binding: TemporarySessionBinding | None, *, allow_app_chat: bool
    ) -> TemporarySessionBinding | None:
        """Apply the current Extension grant to a stored binding."""
        if binding is not None:
            if allow_app_chat and binding.config.get("app_chat_profile"):
                registry = self._dependencies.get_extension_registry()
                if (
                    registry is None
                    or registry.session_capability(binding, self._dependencies.tools) is None
                ):
                    raise ChatError(
                        "This Extension chat profile changed or was disabled. "
                        "Open a new conversation in its page."
                    )
                return binding
            raise ChatError(
                "This Session is managed by an Extension. Use that Extension to resume it."
            )
        return None

    async def _get_session_async(
        self,
        agent_id: str,
        session_id: str | None,
        *,
        project_id: str | None = None,
    ) -> ChatSession:
        if session_id is None:
            raise ChatSessionError("session id is required")
        return await self._dependencies.sessions.get_async(
            SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
        )

    async def preview_tool_definitions(
        self,
        agent: Any,
        *,
        session_tool_grants: Sequence[str] = (),
        ssh_directory: SshDirectory | None = None,
    ) -> list[JsonObject]:
        """Inspect production Tool visibility without starting a Run or calling a Model."""
        listing, _ = await self.preview_prompt_inputs(
            agent, session_tool_grants=session_tool_grants, ssh_directory=ssh_directory
        )
        return listing.definitions

    async def preview_prompt_inputs(
        self,
        agent: Any,
        *,
        session_tool_grants: Sequence[str] = (),
        ssh_directory: SshDirectory | None = None,
    ) -> tuple[ToolListing, str]:
        """Resolve the Tool catalog and Model's direct-input suffix for one prompt preview."""
        return await self._requests.tool_catalog.preview_prompt_inputs(
            agent, session_tool_grants=session_tool_grants, ssh_directory=ssh_directory
        )

    def account_credentials_changed(
        self, provider_id: str, local_connection_id: str, account_id: str
    ) -> None:
        """Forget the previous credential's quota when its Account slot is replaced."""
        from core.providers.accounts import DEFAULT_ACCOUNT_ID

        scope = f"{provider_id}::{local_connection_id}"
        if account_id != DEFAULT_ACCOUNT_ID:
            scope = f"{scope}:{account_id}"
        self._requests.targets.health.credentials_changed(scope)

    async def context_capacity(self, agent: Any) -> int | None:
        """Return the Context capacity *agent*'s Runs budget against on its Model's route."""
        return await self._requests.targets.agent_context_capacity(agent)

    async def start_external_run(
        self,
        agent_id: str,
        *,
        model: str,
        title: str,
        run_kind: RunKind = RunKind.LIVE,
        extra_tools: Sequence[str] = (),
        on_cancel: Callable[[], None] | None = None,
    ) -> ExternalRun:
        """Start a Run in a new Session whose turns a Model outside the loop produces.

        The Session is titled *title*; *model* is recorded on its Assistant
        messages. The Model can call the Agent's Tools and *extra_tools*
        (:attr:`ExternalRun.tool_definitions`). The Run does not count as Agent
        activity. *on_cancel* is called when the user cancels the Run, so the
        owner can end the conversation.
        """
        return await start_external_run(
            self._dependencies,
            self._requests,
            agent_id,
            model=model,
            title=title,
            run_kind=run_kind,
            extra_tools=extra_tools,
            on_cancel=on_cancel,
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
