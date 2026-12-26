"""Captured Chat input retained by the Run Queue."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from core.agents.temporary import TemporaryAgent
from core.chat._message_history import (
    _add_context_note,
    _append_input_origin_note,
    _append_reply_surface_note,
)
from core.chat._plan_followup import with_plan_sentence
from core.chat._request_history import _assign_session_image_references
from core.chat._run_state import (
    RequestBuildInputs,
    _RunRequest,
    combine_tool_denials,
    joined_input_authority,
    owned_skill_registry,
    report_peer_message,
    report_subagent_reply_target,
    ssh_scope_fields,
    subagent_input_reply_target,
)
from core.chat._skill_activation import activate_input_skills
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import ContentBlock, masked_content
from core.chat.errors import ChatError
from core.chat.events import _visible_message_payload
from core.chat.messages import (
    PARENT_AGENT_STEERING_SYSTEM_REMINDER,
    SUBAGENT_REPLY_TO_USER_SYSTEM_REMINDER,
    ChatMessage,
    InputOrigin,
    ReplySurface,
)
from core.projects.projects import SshProjectAccessError
from core.runs import USER_MESSAGE_EVENT, QueuedRunItem, Run, RunKind, RunStatus
from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.ssh_authority import matches_working_directory, ssh_work_authority

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import ChatLoopDependencies, _ModelTarget, _RunExecutionContext
    from core.chat.chat import ChatLoop
    from core.computers.ssh import SshDirectory
    from core.sessions import TemporarySessionBinding
    from core.tools import ToolRegistry


_LOGGER = get_logger("chat")

STEERING_SYSTEM_REMINDER = (
    "The following user message was added to your current task. "
    "Apply its corrections and additional instructions to that task. "
    "If the message asks a question or requests a status update, answer briefly and then resume "
    "any unfinished work on the task. "
    "If the user clearly cancels or replaces the task, follow that change."
)


@dataclass(frozen=True)
class QueuedChatInput:
    """Editable queued executor retaining every immutable admission input."""

    loop: ChatLoop
    request: _RunRequest

    def prepare_media(self, item: QueuedRunItem) -> None:
        """Overlap preparation with an active Run. A successor can use the same result."""
        content = self.request.content
        if not isinstance(content, list) or item.future.done():
            return
        task = asyncio.create_task(
            self.loop._requests.media.transcribe_user_audio(content),
            name=f"chat:prepare:{item.item_id}",
        )
        item.executor = replace(self, request=replace(self.request, preparing=task))

        def settled(future: asyncio.Future[Run]) -> None:
            # The Run may already have finished before this callback gets a turn.
            # Terminal Runs no longer accept completion observers.
            if (
                future.cancelled()
                or future.exception() is not None
                or future.result().status != RunStatus.RUNNING
            ):
                task.cancel()
            elif not task.done():
                # A successor took the item but can still fail before executor entry.
                async def cancel_unused(_status: object) -> None:
                    task.cancel()

                future.result().add_completion_observer(cancel_unused)

        item.future.add_done_callback(settled)
        # A withdrawal can leave an already failed preparation without a consumer.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def __call__(self, run: Run) -> ChatMessage:
        request = self.request
        if request.owned_chat:
            if run.execution_owner is None or run.accessor_input_id is None:
                raise ChatError("The owner of this Chat input is unavailable.")
            binding = await self.loop.owned_chat_binding(
                SessionAddress(run.project_id, run.agent_id, run.session_id), run.execution_owner
            )
            request = replace(request, temporary_binding=binding)
        elif request.extension_app_chat:
            binding = await self.app_chat_binding(
                SessionAddress(run.project_id, run.agent_id, run.session_id),
                run.expected_session_generation_id,
            )
            request = replace(request, temporary_binding=binding)
        return await self.loop._execution._execute_run(run, request)

    async def app_chat_binding(
        self, address: SessionAddress, generation_id: str | None
    ) -> TemporarySessionBinding:
        """Resolve the registered profile admitted by this queued operator input."""
        binding = await self.loop._input_binding(address, allow_app_chat=True)
        if binding is None or binding.generation_id != generation_id:
            raise ChatError("This Extension chat was replaced. Open it again in its page.")
        return binding

    async def check_target(self, address: SessionAddress, action: str) -> bool | SshDirectory:
        original, caller = self.request.ssh_authority, ssh_work_authority()
        if original is not True or caller is not True:
            deps = self.loop._dependencies
            try:
                directory = await deps.sessions.run_async(
                    deps.agent_resolver.session_ssh_directory, address
                )
            except SshProjectAccessError as error:
                raise ChatError(
                    f"This input cannot {action} a Run in a different working directory."
                ) from error
            if not all(matches_working_directory(scope, directory) for scope in (original, caller)):
                raise ChatError(
                    f"This input cannot {action} a Run in a different working directory."
                )
        return joined_input_authority(original, caller)

    def with_edited_content(
        self,
        content: str | list[ContentBlock],
        input_origin: InputOrigin | None,
        reply_surface: ReplySurface | None = None,
    ) -> QueuedChatInput:
        return replace(
            self,
            request=replace(
                self.request,
                **ssh_scope_fields(
                    joined_input_authority(self.request.ssh_authority, ssh_work_authority())
                ),
                content=content,
                cron_approval_scope=None,
                input_origin=input_origin,
                reply_surface=reply_surface or self.request.reply_surface,
            ),
        )


async def persist_steering_input(
    context: _RunExecutionContext,
    item: QueuedRunItem,
    dependencies: ChatLoopDependencies,
    content: str | list[ContentBlock],
) -> bool:
    """Append one user input before the Queue relinquishes it."""
    executor = item.executor
    if not isinstance(executor, QueuedChatInput):
        raise ChatError("queued input is not a Chat request")
    request = executor.request
    if request.content is None:
        raise ChatError("steering requires user content")
    session = context.session
    await context.session_snapshot.refresh(session)
    reply_target, target_changed = await subagent_input_reply_target(
        context, request, dependencies.sessions
    )
    plan = await dependencies.stored_plan(session.address)
    # Transcription, lock acquisition and the history reads above can all yield
    # to Stop all. Leave the selected item for the successor until we commit it.
    if request.owned_chat:
        try:
            await executor.loop.check_queued_owner(session.address, item)
        except ChatError:
            # Release the selection in both projections. Keep the receipt
            # queued until the owner can revalidate the next start.
            if item.admission.accessor_input_id is not None:
                await dependencies.sessions.update_accessor_input_async(
                    session.address,
                    item.admission.accessor_input_id,
                    payload_patch={"steering": False},
                )
            item.steering = False
            return False
    if item not in dependencies.run_manager.pending_steering(context.run):
        return False
    if item.admission.prepare_executor is not None:
        # A guarded Channel reply must still be authorized after media preparation
        # and any wait for the Session lock, just as on a queued start.
        item.admission.prepare_executor(executor)
    session.begin_defer_notes()
    _append_reply_surface_note(
        session, request.reply_surface, messages=context.session_snapshot.active_messages
    )
    _append_input_origin_note(session, request.input_origin)
    _add_context_note(session, request.context_note)
    _add_context_note(session, request.app_view)
    if target_changed and reply_target == "user":
        session.add_note(SUBAGENT_REPLY_TO_USER_SYSTEM_REMINDER)
    if not request.session_message:
        session.add_note(
            with_plan_sentence(
                PARENT_AGENT_STEERING_SYSTEM_REMINDER
                if request.parent_agent_input
                else STEERING_SYSTEM_REMINDER,
                plan,
                context.run.id,
                continues_work=context.run.run_kind == RunKind.SYSTEM,
            )
        )
    message = ChatMessage.user(
        _assign_session_image_references(
            masked_content(
                content,
                dependencies.secret_masker_for(
                    session.address, passed_only=context.subagent_session
                ),
            ),
            context.session_snapshot.active_messages,
        ),
        input_origin=request.input_origin,
        sender=request.sender,
    )
    active_request = replace(
        context.request,
        reply_surface=request.reply_surface or context.request.reply_surface,
        tool_denial_resolver=combine_tool_denials(
            context.request.tool_denial_resolver, request.tool_denial_resolver
        ),
        **ssh_scope_fields(
            joined_input_authority(context.request.ssh_authority, request.ssh_authority)
        ),
    )
    # Resolve the execution authority before this commit. Once it succeeds the
    # Queue must acknowledge this input even if a downstream observer fails.
    direct_input = (
        not request.internal
        and not request.parent_agent_input
        and not request.session_message
        and item.admission.run_kind in (RunKind.USER, RunKind.CHANNEL)
        and (request.sender is None or request.sender.kind != "session")
    )
    titles = (
        executor.loop._session_title_service
        if (
            direct_input
            and context.run.execution_owner is None
            and context.owner_binding is None
            and context.request.temporary_parent_binding is None
        )
        else None
    )
    batch = await session.append_many_async(
        [*session.take_deferred_notes(), message],
        since=context.session_snapshot.cursor if titles is not None else None,
        subagent_reply_target=reply_target,
        # A human can Steer even a continuation with no opening User entry.
        # Record this in the same commit, independently of Accessor receipts.
        metadata_update={"user_steered": True}
        if direct_input
        and item.admission.run_kind == RunKind.USER
        and request.input_origin != "extension"
        and context.run.run_kind != RunKind.USER
        else None,
        steering_source=(
            replace(
                context.run.capture_continuation_source(),
                parent_source=item.admission.parent_source,
            )
            if context.run.execution_owner is None
            and (context.run.parent_source is not None or item.admission.parent_source is not None)
            else None
        ),
        accessor_input_ids=(item.admission.accessor_input_id,)
        if item.admission.accessor_input_id is not None
        else (),
    )
    context.request = active_request
    if direct_input:
        context.direct_user_input = True
        context.admit_quick_chat(message)
    if target_changed and reply_target is not None:
        report_subagent_reply_target(dependencies, session, reply_target, message.id)
    if request.session_message and request.sender is not None:
        report_peer_message(dependencies, context.run, request.sender)
    try:
        context.run.emit(
            USER_MESSAGE_EVENT,
            {
                "message": _visible_message_payload(message),
                "queue_item_id": item.item_id,
            },
            allow_after_cancel=True,
        )
        if titles is not None and batch is not None:
            titles.notify_user_message(
                agent_id=context.run.agent_id,
                session_id=context.run.session_id,
                project_id=context.project_id,
                agent=context.agent,
                run_id=context.run.id,
                cursor=batch.cursor,
            )
    except Exception, asyncio.CancelledError:
        _LOGGER.warning(
            "Steering notification failed after commit (run=%s)", context.run.id, exc_info=True
        )
    return True


async def rebuild_after_steering(
    context: _RunExecutionContext,
    target: _ModelTarget,
    requests: RequestBuilder,
    tools: ToolRegistry,
) -> None:
    """Resolve newly supplied media and Skills, keeping the live Run request state."""
    session = context.session
    await context.session_snapshot.refresh(session)
    if context.project_id is not None and not isinstance(context.agent, TemporaryAgent):
        # A Steer can arrive after a Project Skill was disabled, even without
        # a Compaction. Refresh activation without replacing the pinned catalog.
        registry = await _CHAT_TRANSFORM_WORKERS.run(
            requests.resolve_activation_skills,
            context.skill_project_id,
            None,
            session.address,
        )
        context.skill_registry = owned_skill_registry(
            registry.for_project_team(), context.owner_binding
        )
    session.activated_skill_contents(context.session_snapshot.active_messages)
    session.begin_defer_notes()
    try:
        # All fresh User messages since the previous Model boundary are eligible.
        for message in reversed(context.session_snapshot.active_messages):
            if message.role == "assistant":
                break
            if (
                message.role == "user"
                and message.input_origin != "extension"
                and isinstance(message.content, str)
                and (message.sender is None or message.sender.kind != "session")
            ):
                await activate_input_skills(context, message.content, tools)
    finally:
        await session.flush_deferred_notes_async()
    await context.session_snapshot.refresh(session)
    context.request_state = await requests.rebuild_live_request_state(
        context.agent,
        session,
        inputs=RequestBuildInputs.from_context(context, target).with_session_messages(
            context.session_snapshot.active_messages
        ),
        live_messages=context.request_state.messages if context.request_state else [],
    )
