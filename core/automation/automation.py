"""Automation primitives for programmatic chat run triggering."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any

from core.chat import ChatLoop, ChatMessage, MessageSender, ReplySurface
from core.chat.content_blocks import ContentBlock
from core.chat.messages import SubAgentMessage
from core.runs import (
    ActiveRunError,
    ChatRunManager,
    CompletionActivity,
    Run,
    RunAdmissionBlockedError,
    RunCancelledError,
    RunExecutionOwner,
    RunKind,
    WaitingWorkAdmission,
)
from core.secrets._references import EMPTY_MASKER, SecretMasker
from core.sessions import AGENT_DEFAULT_PROJECT, SessionAddress, WorkingProjectChoice
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.permissions import PermissionCeiling
    from core.projects import AgentOverrides
    from core.runs import RunContinuationSource
    from core.runtime.runtime import Runtime
    from core.secrets.agent_secrets import AgentSecrets
    from core.sessions import ChatSession, ChatSessionManager

from core.automation._completion import (
    CompletionChangedCallback,
    OwnedCompletionValidator,
    _CompletionDeliveryCoordinator,
)

_LOGGER = get_logger("automation")

# Opens a follow-up Run for results a request already carried that the Model never answered.
# Backoff for a failed reminder append and for blocked follow-up Run admission.

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.

"""Raise ``RunAdmissionBlockedError`` when an execution owner can no longer receive work."""


def _optional_run_kwargs(
    callback: Callable[[], None] | None,
    contributes_to_agent_activity: bool,
    run_kind: RunKind,
    context_note: str | None = None,
    completion_activity: CompletionActivity | None = None,
    schedule_id: str | None = None,
    notification_policy: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Project non-default Run options onto the ChatLoop call."""
    options: dict[str, Any] = {}
    if context_note is not None:
        options["context_note"] = context_note
    if completion_activity is not None:
        options["completion_activity"] = completion_activity
    if schedule_id is not None:
        options["schedule_id"] = schedule_id
    if notification_policy is not None:
        options["notification_policy"] = notification_policy
    if callback is not None:
        options["input_persisted_hook"] = callback
    if not contributes_to_agent_activity:
        options["contributes_to_agent_activity"] = False
    if run_kind is not RunKind.USER:
        options["run_kind"] = run_kind
    return options


def _optional_tool_kwargs(
    restriction: Sequence[str] | None,
    denial_resolver: Callable[[str], str | None] | None,
    max_tool_iterations: int | None,
    permission_ceiling: PermissionCeiling | None = None,
) -> dict[str, Any]:
    """Omit unrestricted defaults so unrelated trigger call shapes stay stable."""
    options: dict[str, Any] = {}
    if permission_ceiling is not None:
        options["permission_ceiling"] = permission_ceiling
    if restriction is not None:
        options["tool_restriction"] = restriction
    if denial_resolver is not None:
        options["tool_denial_resolver"] = denial_resolver
    if max_tool_iterations is not None:
        options["max_tool_iterations"] = max_tool_iterations
    return options


class TriggerService:
    """Start programmatic chat runs and queue triggers behind active runs."""

    def __init__(
        self,
        chat_loop: ChatLoop,
        chat_run_manager: ChatRunManager,
        runtime: Runtime,
        *,
        sessions: ChatSessionManager | None = None,
        secret_masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER,
        secrets: AgentSecrets | None = None,
    ) -> None:
        self._chat_loop = chat_loop
        self._chat_run_manager = chat_run_manager
        self._runtime = runtime
        self._completion_delivery = _CompletionDeliveryCoordinator(
            self._chat_loop,
            chat_run_manager,
            sessions,
            secret_masker,
            secrets,
        )

    def submit_completion(
        self,
        address: SessionAddress,
        *,
        notice_id: str,
        origin_run_id: str,
        body: str,
        execution_owner: RunExecutionOwner | None = None,
        wake: bool = True,
        subagent_message: SubAgentMessage | None = None,
        continuation_source: RunContinuationSource | None = None,
        expected_session_generation_id: str | None = None,
        filter_body: Callable[[SessionAddress, str], Awaitable[str]] | None = None,
    ) -> asyncio.Future[None]:
        """Coalesce one background result at the target Session's next Run boundary.

        An idle Session gets a Run that delivers it; with ``wake=False`` it is
        persisted without one and reaches the Agent with its next Run. A
        ``subagent_message`` travels as the display record of the delivering
        note, so the conversation shows the message where it arrived.
        ``continuation_source`` preserves captured settings after an origin Run
        leaves bounded lookup retention; cancellation still uses ``origin_run_id``.
        ``filter_body`` can replace the pending body for the current recipient
        before it reaches history, capture or a Model request.
        """
        return self._completion_delivery.submit(
            address,
            notice_id=notice_id,
            origin_run_id=origin_run_id,
            body=body,
            execution_owner=execution_owner,
            wake=wake,
            subagent_message=subagent_message,
            continuation_source=continuation_source,
            expected_session_generation_id=expected_session_generation_id,
            filter_body=filter_body,
        )

    def set_owned_completion_starter(self, starter: Callable[..., Awaitable[Run]]) -> None:
        self._completion_delivery.set_owned_starter(starter)

    def set_owned_completion_validator(self, validator: OwnedCompletionValidator) -> None:
        """Install the check that an owned completion may still reach its Session.

        Every submission carrying an execution owner, and every Session-write
        fallback for one, is checked; a rejected owner's result is withdrawn.
        """
        self._completion_delivery.set_owned_validator(validator)

    async def close_execution_group(self, extension: str, group_id: str, epoch: str) -> None:
        await self._completion_delivery.close_execution_group(extension, group_id, epoch)

    def has_execution_work(self, owner: RunExecutionOwner) -> bool:
        return self._completion_delivery.has_execution_work(owner)

    def pending_completion_wakes(self, address: SessionAddress) -> int:
        """How many held results will still wake the Session at *address*.

        A result counts from its submission until the Model answered a request
        that carried it, or it was persisted without waking the Session
        (``wake=False``, a Run the user stopped), withdrawn or failed.
        """
        return self._completion_delivery.pending_wakes(address)

    def suppress_completion_wakes(
        self,
        addresses: Sequence[SessionAddress],
        *,
        reason: str = "user",
        initiator: str = "user_stop_all",
    ) -> Awaitable[int]:
        """Suppress held wakes now; await their pending admission cleanup."""
        return self._completion_delivery.suppress_wakes(addresses, reason, initiator)

    def hold_completion_wakes(self, addresses: Iterable[SessionAddress]) -> None:
        """Hold idle wake Runs for *addresses* until Auto-Resume admits its Runs."""
        self._completion_delivery.hold_wakes(addresses)

    def release_completion_wakes(self, addresses: Iterable[SessionAddress]) -> None:
        """Release held idle wake Runs for *addresses*."""
        self._completion_delivery.release_wakes(addresses)

    def add_completion_changed_callback(
        self, callback: CompletionChangedCallback
    ) -> Callable[[], None]:
        """Call *callback* with a Session address whenever its held results change.

        That is when one is submitted, consumed, withdrawn or failed, or stops
        waking the Session. Returns the unsubscribe function.
        """
        return self._completion_delivery.add_changed_callback(callback)

    def cancel_completion(
        self,
        address: SessionAddress,
        *,
        notice_id: str,
    ) -> bool:
        """Withdraw one pending automatic result after another durable delivery.

        Returns False when it is no longer pending, or its delivery already
        claimed it: it is then delivered once, as submitted.
        """
        return self._completion_delivery.cancel(
            address,
            notice_id=notice_id,
        )

    def set_completion_run_relay(
        self,
        relay: Callable[[Run, ReplySurface], Awaitable[None]] | None,
    ) -> None:
        """Route idle-session completion Run replies through their latest accessor."""
        self._completion_delivery.set_run_relay(relay)

    async def deliver_background_completions(
        self, run: Run, session: ChatSession
    ) -> ChatMessage | None:
        """Commit ready results and return their Note for the next Model request."""
        return await self._completion_delivery.deliver_to_request(run, session)

    async def aclose(self) -> None:
        """Stop and drain automatic background-completion delivery."""
        await self._completion_delivery.aclose()

    async def trigger_run(
        self,
        agent_id: str,
        message: str | list[ContentBlock],
        session_id: str | None = None,
        *,
        internal: bool = False,
        sender: MessageSender | None = None,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
        run_overrides: AgentOverrides | None = None,
        actor: str | None = None,
        tool_restriction: Sequence[str] | None = None,
        tool_denial_resolver: Callable[[str], str | None] | None = None,
        max_tool_iterations: int | None = None,
        waiting_work_admission: WaitingWorkAdmission | None = None,
        input_persisted_hook: Callable[[], None] | None = None,
        run_kind: RunKind = RunKind.USER,
        work_id: str | None = None,
        contributes_to_agent_activity: bool = True,
        context_note: str | None = None,
        context_note_factory: Callable[[], str] | None = None,
        completion_activity: CompletionActivity | None = None,
        schedule_id: str | None = None,
        cron_approval_scope: str | None = None,
        expected_session_generation_id: str | None = None,
        notification_policy: Callable[[], str] | None = None,
        permission_ceiling: PermissionCeiling | None = None,
        start_guard: Callable[[], None] | None = None,
        prepare_guard: Callable[[], Awaitable[None]] | None = None,
    ) -> Run:
        """Start a run immediately, or queue it until the target session is idle.

        ``project_id=None`` keeps today's global/identity behavior. A set
        ``project_id`` creates the auto-session under that project's anchor and
        scopes the Run to the project (cwd = repo, project files in the prompt).
        ``max_tool_iterations`` narrows the Run's dispatched Tool-iteration limit
        (``ChatLoop.start_run``); ``None`` keeps the loop's limit.
        ``context_note`` is stored as a note right before the message, for
        context the Model reads with it. ``completion_activity`` decides from
        the finished Run's status and result whether it counts as Agent
        activity, overriding ``contributes_to_agent_activity``.
        With no ``session_id``, ``working_project_id`` and ``actor`` select the
        new Session's working Project and creation attribution, as in Chat.
        ``run_overrides`` replaces Model settings only for the triggered Run,
        including when it waits in the Queue; Session defaults stay unchanged.
        ``permission_ceiling`` bounds the Run by the boundary of the Session
        that caused it, such as a Cron job's creator (``ChatLoop.start_run``).
        """
        tool_kwargs = _optional_tool_kwargs(
            tool_restriction,
            tool_denial_resolver,
            max_tool_iterations,
            permission_ceiling,
        )
        run_kwargs = _optional_run_kwargs(
            input_persisted_hook,
            contributes_to_agent_activity,
            run_kind,
            context_note,
            completion_activity,
            schedule_id,
            notification_policy,
        )
        if cron_approval_scope is not None:
            run_kwargs["cron_approval_scope"] = cron_approval_scope
        if work_id is not None:
            run_kwargs["work_id"] = work_id
        if context_note_factory is not None:
            run_kwargs["context_note_factory"] = context_note_factory
        if run_overrides is not None and not run_overrides.is_empty:
            run_kwargs["run_overrides"] = run_overrides
        if session_id is None:
            session_kwargs: dict[str, Any] = {}
            if ssh_directory is not None:
                session_kwargs["ssh_directory"] = ssh_directory
            if working_project_id is not AGENT_DEFAULT_PROJECT:
                session_kwargs["working_project_id"] = working_project_id
            if actor is not None:
                session_kwargs["actor"] = actor
            try:
                if internal:
                    return await self._chat_loop.start_run_in_new_session(
                        agent_id,
                        message,
                        internal=True,
                        reply_surface=reply_surface,
                        project_id=project_id,
                        **session_kwargs,
                        **tool_kwargs,
                        **run_kwargs,
                    )
                return await self._chat_loop.start_run_in_new_session(
                    agent_id,
                    message,
                    sender=sender,
                    reply_surface=reply_surface,
                    project_id=project_id,
                    **session_kwargs,
                    **tool_kwargs,
                    **run_kwargs,
                )
            finally:
                self.release_waiting_work(waiting_work_admission)

        target_session_id = session_id
        if expected_session_generation_id is not None:
            run_kwargs["expected_session_generation_id"] = expected_session_generation_id
        if start_guard is not None:
            run_kwargs["start_guard"] = start_guard
        if prepare_guard is not None:
            run_kwargs["prepare_guard"] = prepare_guard
        try:
            if internal:
                run = await self._chat_loop.start_run(
                    agent_id,
                    message,
                    session_id=target_session_id,
                    internal=True,
                    reply_surface=reply_surface,
                    project_id=project_id,
                    **tool_kwargs,
                    **run_kwargs,
                )
            else:
                run = await self._chat_loop.start_run(
                    agent_id,
                    message,
                    session_id=target_session_id,
                    sender=sender,
                    reply_surface=reply_surface,
                    project_id=project_id,
                    **tool_kwargs,
                    **run_kwargs,
                )
        except RunAdmissionBlockedError:
            self.release_waiting_work(waiting_work_admission)
            raise
        except ActiveRunError:
            try:
                if internal:
                    if waiting_work_admission is None:
                        queued_item = await self._chat_loop.queue_run(
                            agent_id,
                            message,
                            session_id=target_session_id,
                            internal=True,
                            reply_surface=reply_surface,
                            project_id=project_id,
                            **tool_kwargs,
                            **run_kwargs,
                        )
                    else:
                        queued_item = await self._chat_loop.queue_run(
                            agent_id,
                            message,
                            session_id=target_session_id,
                            internal=True,
                            reply_surface=reply_surface,
                            project_id=project_id,
                            **tool_kwargs,
                            waiting_work_admission=waiting_work_admission,
                            **run_kwargs,
                        )
                else:
                    if waiting_work_admission is None:
                        queued_item = await self._chat_loop.queue_run(
                            agent_id,
                            message,
                            session_id=target_session_id,
                            sender=sender,
                            reply_surface=reply_surface,
                            project_id=project_id,
                            **tool_kwargs,
                            **run_kwargs,
                        )
                    else:
                        queued_item = await self._chat_loop.queue_run(
                            agent_id,
                            message,
                            session_id=target_session_id,
                            sender=sender,
                            reply_surface=reply_surface,
                            project_id=project_id,
                            **tool_kwargs,
                            waiting_work_admission=waiting_work_admission,
                            **run_kwargs,
                        )
                try:
                    return await queued_item.future
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    # Removing one Queue item is a domain cancellation, not
                    # cancellation of the producer's long-lived scheduler.
                    raise RunCancelledError("Queued Run was removed before admission") from None
            except BaseException:
                self.release_waiting_work(waiting_work_admission)
                raise
        except BaseException:
            self.release_waiting_work(waiting_work_admission)
            raise
        else:
            self.release_waiting_work(waiting_work_admission)
            return run

    def reserve_waiting_work(self, *, scope: str, scope_limit: int) -> WaitingWorkAdmission:
        """Reserve shared queue capacity before an ingress path does costly work."""
        return self._chat_run_manager.reserve_waiting_work(
            scope=scope,
            scope_limit=scope_limit,
        )

    def release_waiting_work(self, admission: WaitingWorkAdmission | None) -> bool:
        """Release an ingress reservation that did not become a queued Run."""
        if admission is None:
            return False
        return self._chat_run_manager.release_waiting_work(admission)

    def running_run(self, run_id: str) -> Run | None:
        """Return the Run *run_id* while it runs; None once it ended or when it is unknown."""
        if not self._chat_run_manager.is_running(run_id):
            return None
        return self._chat_run_manager.get(run_id)

    async def start_compaction_run(
        self,
        agent_id: str,
        session_id: str,
        instruction: str | None = None,
        *,
        project_id: str | None = None,
    ) -> Run:
        """Start manual Compaction as the Session's observable active Run."""
        return await self._chat_loop.start_compaction_run(
            agent_id,
            session_id,
            instruction,
            project_id=project_id,
        )
