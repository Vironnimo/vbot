"""Start admitted Chat Runs and build their first Provider request."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.chat._context_commands import (
    CONTEXT_COMMAND_RUN_KINDS,
    CONTEXT_COMMANDS_META_KEY,
    ContextCommands,
    configured_commands,
    run_context_commands,
    starts_session,
)
from core.chat._message_history import (
    _add_context_note,
    _append_input_origin_note,
    _append_reply_surface_note,
)
from core.chat._request_history import _assign_session_image_references
from core.chat._run_context import create_run_execution_context
from core.chat._run_fallback import serve_with_fallback
from core.chat._run_finalization import (
    completion_outcome,
    finish_run,
    persist_terminal_error,
    register_run_end,
)
from core.chat._run_permissions import permission_scratch_root
from core.chat._run_state import (
    RequestBuildInputs,
    _SessionSnapshot,
    joined_input_authority,
    report_peer_message,
    report_subagent_reply_target,
    require_session_working_directory,
    subagent_input_reply_target,
)
from core.chat._scratch_context import (
    SCRATCH_ANNOUNCED_META_KEY,
    SCRATCH_RUN_KINDS,
    history_for_scratch_announcement,
    scratch_note,
    uses_scratch,
)
from core.chat._skill_activation import activate_input_skills
from core.chat._step_outcomes import OUTPUT_INTEGRITY_RECOVERY_NOTE
from core.chat._tool_context import _agent_workspace
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import masked_content
from core.chat.errors import ChatError
from core.chat.events import _emit_message_event, emit_display_records
from core.chat.imported_history import import_transition_note
from core.chat.messages import (
    PARENT_AGENT_INPUT_SYSTEM_REMINDER,
    SUBAGENT_REPLY_TO_USER_SYSTEM_REMINDER,
    ChatMessage,
)
from core.chat.model_resolution import parse_bare_model
from core.chat.wire_shaping import extend_request_with_notes
from core.computers.policy import delegated_ssh_authority
from core.extensions import HookContext, SessionRequestContext
from core.performance import measure, session_track
from core.projects import ProjectError
from core.providers.adapter import cache_tool_result_text
from core.runs import (
    COMPACTION_ABORTED_EVENT,
    USER_MESSAGE_EVENT,
    Run,
    RunInterruptedError,
    RunStatus,
)
from core.sessions import (
    ChatSession,
    SeenSkillsUpdate,
    SessionAddress,
    editable_session_message_index,
)
from core.tools.scratch_areas import ScratchUnavailableError
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.ssh_authority import admitted_ssh_scope, captured_ssh_target
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._agentic_progression import AgenticProgression
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import (
        ChatLoopDependencies,
        ReflectionNotifier,
        SessionTitleNotifier,
        _RunExecutionContext,
        _RunRequest,
    )
    from core.compaction import CompactionService

_LOGGER = get_logger("chat")
_HISTORY_CACHE_SESSIONS = 8
_HISTORY_CACHE_MESSAGES = 4096
_HISTORY_CACHE_BYTES = 32 * 1024 * 1024


def _notify_input_persisted(run: Run, request: _RunRequest) -> None:
    if request.input_persisted_hook is not None:
        try:
            request.input_persisted_hook()
        except Exception:
            _LOGGER.warning(
                "Input-persistence callback failed for run %s",
                run.id,
                exc_info=True,
            )


class RunExecution:
    """Execute one admitted Run, including recovery, fallback and terminal cleanup."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        requests: RequestBuilder,
        progression: AgenticProgression,
        compaction_service: CompactionService | None,
        reflection_service: ReflectionNotifier | None,
        session_title_service: SessionTitleNotifier | None,
    ) -> None:
        self._dependencies = dependencies
        self._scratch_failures = LoggedConditions()
        self._requests = requests
        self._progression = progression
        self._compaction_service = compaction_service
        self._reflection_service = reflection_service
        self._session_title_service = session_title_service
        self._history: OrderedDict[tuple[str, str], tuple[_SessionSnapshot, int]] = OrderedDict()
        self._history_bytes = 0

    async def _execute_run(
        self,
        run: Run,
        request: _RunRequest,
    ) -> ChatMessage:
        from core.providers._chat_completions_wire import cache_tool_argument_encodings

        address = SessionAddress(run.project_id, run.agent_id, run.session_id)
        metadata_revision = self._dependencies.sessions.metadata_revision
        session, metadata = await self._dependencies.sessions.get_with_metadata_async(
            address, expected_generation_id=run.expected_session_generation_id
        )
        authority = joined_input_authority(request.ssh_authority, delegated_ssh_authority(metadata))
        with (
            measure(
                "chat.run",
                track=session_track(run.agent_id, run.session_id, run.project_id),
                name="run",
                args={"run_id": run.id, "run_kind": str(run.run_kind)},
            ),
            admitted_ssh_scope(authority),
            cache_tool_result_text(),
            cache_tool_argument_encodings(),
        ):
            return await self._execute_admitted_run(
                run, request, session.for_run(run.id), metadata, metadata_revision
            )

    async def _execute_admitted_run(
        self,
        run: Run,
        request: _RunRequest,
        session: ChatSession,
        metadata: dict[str, Any],
        metadata_revision: int,
    ) -> ChatMessage:
        run.internal = request.internal
        extension_registry = self._dependencies.get_extension_registry()
        binding = request.temporary_binding
        if extension_registry is not None and binding is not None:

            async def notify_owner(status: RunStatus) -> None:
                await extension_registry.dispatch_session_run_finished(
                    binding,
                    self._dependencies.tools,
                    SessionRequestContext(
                        binding=binding,
                        run_id=run.id,
                        agent_id=run.agent_id,
                        session_id=run.session_id,
                        execution_owner=run.execution_owner,
                    ),
                    completion_outcome(status),
                )

            run.add_completion_observer(notify_owner)
        project_id = run.project_id
        session_address = SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        try:
            if captured_ssh_target() is not None:
                try:
                    await require_session_working_directory(self._dependencies, session_address)
                except (ProjectError, PermissionError) as error:
                    raise ChatError(str(error)) from error
            snapshot = await self._load_snapshot(run, session, request.edit_message_id)
            context = await create_run_execution_context(
                self._dependencies,
                self._requests,
                run,
                request,
                session=session,
                session_snapshot=snapshot,
                metadata=metadata,
                metadata_revision=metadata_revision,
            )
            if self._compaction_service is not None:
                run.set_compaction_state("idle")
            try:
                return await self._execute_run_impl(context)
            finally:
                if run.compaction_state == "pending":
                    run.emit(
                        COMPACTION_ABORTED_EVENT,
                        {"reason": "run_finished"},
                        allow_after_cancel=True,
                    )
                run.set_compaction_state("unavailable")
        except BaseException as exc:
            await persist_terminal_error(run, session, exc, sessions=self._dependencies.sessions)
            raise

    async def _load_snapshot(
        self, run: Run, session: ChatSession, edit_message_id: str | None
    ) -> _SessionSnapshot:
        """Lend a finished Run's snapshot exclusively to the next Run of its generation."""
        sessions = self._dependencies.sessions
        generation = session.generation_id
        assert generation is not None
        key = (sessions.history_id, generation)
        async with sessions.write_lock(session.address):
            entry = self._history.pop(key, None)
            if entry is not None:
                self._history_bytes -= entry[1]
            # An edit can target any earlier User message, even one hidden by
            # a checkpoint. Validate it against the complete current view.
            if entry is None or edit_message_id is not None:
                snapshot = await _SessionSnapshot.load(session, full=edit_message_id is not None)
            else:
                snapshot = entry[0]
                await snapshot.refresh(session)
                snapshot.forget_arrived_notes()
            if edit_message_id is not None:
                snapshot.begin_edit(edit_message_id)

        async def cache_at_completion(_status: RunStatus) -> None:
            # Run end finalizers and Tool tasks have settled. The next Run still
            # validates this cursor; the terminal summary itself arrives as a delta.
            # An abandoned edit still holds the complete pre-edit view.
            if (
                snapshot.pending_edit_message_id is not None
                or len(snapshot.active_lineage) > _HISTORY_CACHE_MESSAGES
            ):
                return
            weight = await snapshot.cache_weight(_HISTORY_CACHE_BYTES)
            if weight > _HISTORY_CACHE_BYTES:
                return
            self._history[key] = snapshot, weight
            self._history_bytes += weight
            while (
                len(self._history) > _HISTORY_CACHE_SESSIONS
                or self._history_bytes > _HISTORY_CACHE_BYTES
            ):
                _, (_, evicted_weight) = self._history.popitem(last=False)
                self._history_bytes -= evicted_weight

        run.add_completion_observer(cache_at_completion)
        return snapshot

    async def _execute_run_impl(
        self,
        context: _RunExecutionContext,
    ) -> ChatMessage:
        run = context.run
        request = context.request
        session = context.session
        agent = context.agent
        target = context.primary_target
        project_id = context.project_id
        session_address = SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        internal = request.internal
        # The Runs domain logs the one terminal line; Chat supplies the route.
        run.model = parse_bare_model(target.public_model)
        run.model_reference = target.model_reference
        run.run_overrides = request.run_overrides
        start_line_extras = ""
        if project_id is not None:
            start_line_extras += f" project={project_id}"
        if internal:
            start_line_extras += " internal=true"
        _LOGGER.debug(
            "Run started (run=%s agent=%s session=%s model=%s connection=%s%s)",
            run.id,
            run.agent_id,
            run.session_id,
            target.public_model,
            target.connection_id,
            start_line_extras,
        )

        context_commands: asyncio.Task[ChatMessage] | None = None
        pending_input_id: str | None = None
        try:
            # The first Run of a Session runs its context commands while it persists its input.
            context_commands = await self._start_context_commands(context)
            session.begin_defer_notes()
            # Commits with the first write that persists the Skill note (or in its place).
            record_seen_skills: SeenSkillsUpdate | None = None
            try:
                extension_registry = self._dependencies.get_extension_registry()
                if extension_registry is not None:
                    extension_ctx = HookContext(
                        session_id=run.session_id,
                        agent_id=run.agent_id,
                        run_id=run.id,
                        add_note=session.add_note,
                    )
                    await extension_registry.dispatch_run_start(
                        extension_ctx,
                        session_id=run.session_id,
                        agent_id=run.agent_id,
                    )

                run.raise_if_cancelled()
                assert context.initial_prompt_state is not None
                skill_announcement = await _CHAT_TRANSFORM_WORKERS.run(
                    self._requests._plan_skill_announcement,
                    context.initial_prompt_state.seen_skills,
                    agent,
                    context.skill_registry,
                )
                if skill_announcement.note is not None:
                    session.add_note(skill_announcement.note)
                record_seen_skills = skill_announcement.record_seen
                # Persists with the input, so the first request already tells it.
                prompt_block_change = await self._requests.plan_prompt_block_change(context)
                if prompt_block_change is not None:
                    session.add_note(prompt_block_change)
                # Speech-to-text runs before the Session lock and persists with
                # the message, so history shows what a voice message said. Stop
                # abandons it: the input persists without a transcription, and
                # the Run ends after that.
                user_content = request.content
                if not internal and not request.input_already_persisted and user_content:
                    try:
                        user_content = (
                            await request.preparing
                            if request.preparing is not None
                            else await self._requests.media.transcribe_user_audio(user_content)
                        )
                    except asyncio.CancelledError:
                        if not run.cancel_requested:
                            raise
                async with self._dependencies.sessions.write_lock(session_address):
                    # Another admitted Run may have appended while this Run was
                    # queued for the Session lock. Refresh before assigning image
                    # references so each persisted image stays unique.
                    await context.session_snapshot.refresh(session)
                    if (
                        transition := import_transition_note(
                            context.session_snapshot.active_messages,
                            context.session_snapshot.prefix,
                        )
                    ) is not None:
                        session.add_note(transition)
                    if request.edit_message_id is not None:
                        editable_session_message_index(
                            context.session_snapshot.active_lineage, request.edit_message_id
                        )
                    reply_target, target_changed = await subagent_input_reply_target(
                        context, request, self._dependencies.sessions
                    )
                    date_note = await _CHAT_TRANSFORM_WORKERS.run(
                        self._dependencies.local_date_reminder,
                        context.session_snapshot.active_messages,
                    )
                    if date_note is not None:
                        session.add_note(date_note)
                    if internal:
                        if not isinstance(request.content, str):
                            raise ChatError("internal runs require string content")
                        note = request.context_note
                        receipts = note.completion_receipts if isinstance(note, ChatMessage) else ()
                        if receipts and isinstance(note, ChatMessage):
                            note = replace(note, completion_receipts=())
                            if not note.content and not note.subagent_messages:
                                note = None
                        _add_context_note(session, note)
                        _append_reply_surface_note(
                            session,
                            request.reply_surface,
                            messages=context.session_snapshot.active_messages,
                        )
                        input_note = replace(
                            ChatMessage.note(request.content),
                            completion_receipts=receipts,
                        )
                        session.add_note_message(input_note)
                        pending_input_id = input_note.id
                        persisted_messages = session.take_deferred_notes()
                    elif request.input_already_persisted:
                        persisted_messages = session.take_deferred_notes()
                    else:
                        if user_content is None:
                            raise ChatError("content is required for non-retry runs")
                        _add_context_note(session, request.context_note)
                        _add_context_note(session, request.app_view)
                        _append_input_origin_note(session, request.input_origin)
                        if request.parent_agent_input:
                            session.add_note(PARENT_AGENT_INPUT_SYSTEM_REMINDER)
                        if target_changed and reply_target == "user":
                            session.add_note(SUBAGENT_REPLY_TO_USER_SYSTEM_REMINDER)
                        _append_reply_surface_note(
                            session,
                            request.reply_surface,
                            messages=context.session_snapshot.active_messages,
                        )
                        user_message = ChatMessage.user(
                            _assign_session_image_references(
                                masked_content(
                                    user_content,
                                    self._dependencies.secret_masker_for(
                                        session_address, passed_only=context.subagent_session
                                    ),
                                ),
                                context.session_snapshot.active_messages,
                                context.session_snapshot.prefix,
                            ),
                            sender=request.sender,
                            input_origin=request.input_origin,
                            cron_approval_scope=request.cron_approval_scope,
                        )
                        persisted_messages = [*session.take_deferred_notes(), user_message]
                    # One transaction persists the input, records the announced
                    # Skills and the Sub-Agent's answer destination, so cancellation
                    # cannot split the input from its routing change. An edit also
                    # replaces the edited history in that transaction.
                    if request.edit_message_id is not None:
                        await context.session_snapshot.apply_edit(
                            session,
                            persisted_messages,
                            seen_skills=record_seen_skills,
                            subagent_reply_target=reply_target,
                        )
                        # The edit replaced the work the plan was kept for.
                        await self._close_plan(session.address)
                    elif persisted_messages:
                        await context.session_snapshot.append(
                            session,
                            persisted_messages,
                            seen_skills=record_seen_skills,
                            subagent_reply_target=reply_target,
                        )
                    elif record_seen_skills is not None:
                        await _CHAT_TRANSFORM_WORKERS.run(
                            self._dependencies.sessions.record_seen_skills,
                            session_address,
                            record_seen_skills,
                        )
                    record_seen_skills = None
                    if not persisted_messages:
                        await context.session_snapshot.refresh(session)
                    if target_changed and reply_target is not None:
                        report_subagent_reply_target(
                            self._dependencies, session, reply_target, user_message.id
                        )
                    if request.session_message and request.sender is not None:
                        report_peer_message(self._dependencies, run, request.sender)
                    emit_display_records(run, persisted_messages)
                    if not internal and not request.input_already_persisted:
                        context.admit_quick_chat(user_message)
                        # A Stop during speech-to-text still persisted the input.
                        _emit_message_event(
                            run, USER_MESSAGE_EVENT, user_message, allow_after_cancel=True
                        )
                    if request.input_persisted_hook is not None:
                        pending_input_id = None
                        _notify_input_persisted(run, request)
            finally:
                # Deferred notes left by a failed input append still persist, and
                # an unrecorded Skill note carries its seen-Skill change along.
                remaining_notes = session.take_deferred_notes()
                if remaining_notes or record_seen_skills is not None:
                    await session.append_many_async(remaining_notes, seen_skills=record_seen_skills)
            ordinary_chat = (
                request.temporary_binding is None
                and request.temporary_parent_binding is None
                and run.execution_owner is None
            )
            if (
                not internal
                and not request.session_message
                and (ordinary_chat or request.owned_chat)
            ):
                if ordinary_chat and self._session_title_service is not None:
                    self._session_title_service.notify_user_message(
                        agent_id=run.agent_id,
                        session_id=run.session_id,
                        project_id=project_id,
                        agent=agent,
                        run_id=run.id,
                        cursor=context.session_snapshot.cursor,
                    )
                if isinstance(request.content, str):
                    session.activated_skill_contents(context.session_snapshot.active_messages)
                    session.begin_defer_notes()
                    try:
                        await activate_input_skills(
                            context, request.content, self._dependencies.tools
                        )
                        if session.has_deferred_notes:
                            async with self._dependencies.sessions.write_lock(session_address):
                                await context.session_snapshot.flush_deferred_notes(session)
                    finally:
                        await session.flush_deferred_notes_async()
            # A Stop during speech-to-text ends the Run here; the commands end with it.
            run.raise_if_cancelled()
            if context_commands is not None:
                pending, context_commands = context_commands, None
                await self._persist_context_commands(context, pending)
            run.raise_if_cancelled()
            request_build_started: float | None = time.perf_counter()
            context.request_state = await self._requests.build_request_state(
                agent,
                session,
                inputs=RequestBuildInputs.from_context(context, target).with_session_messages(
                    context.session_snapshot.active_messages
                ),
            )
            context.initial_prompt_state = None
            context.session_snapshot.forget_arrived_notes()
            try:
                checked_scratch = await self._announce_scratch(context)
            except ScratchUnavailableError:
                # Scratch's owner logged why the folder is unavailable.
                # The valid request built above remains ready to run.
                pass
            except RunInterruptedError:
                raise
            except Exception as error:
                # Announcement persistence and rebuilding are optional too;
                # no Scratch failure can mask the Agent's requested work.
                if self._scratch_failures.started(session_address, type(error).__name__):
                    _LOGGER.warning(
                        "Skipped Scratch announcement (agent=%s session=%s project=%s error=%s)",
                        session_address.agent_id,
                        session_address.session_id,
                        session_address.project_id,
                        type(error).__name__,
                    )
            else:
                if checked_scratch and self._scratch_failures.ended(session_address):
                    _LOGGER.info(
                        "Scratch announcement recovered (agent=%s session=%s project=%s)",
                        session_address.agent_id,
                        session_address.session_id,
                        session_address.project_id,
                    )

            context.request_build_started = request_build_started

            return await serve_with_fallback(
                context,
                self._requests,
                self._progression,
                OUTPUT_INTEGRITY_RECOVERY_NOTE,
                sessions=self._dependencies.sessions,
            )
        except BaseException as exc:
            await persist_terminal_error(run, session, exc, sessions=self._dependencies.sessions)
            raise
        finally:
            if context_commands is not None:
                # Ends the commands still running; their processes end with them.
                context_commands.cancel()
                await asyncio.gather(context_commands, return_exceptions=True)

            register_run_end(self._dependencies, self._reflection_service, context)
            if pending_input_id is not None and request.input_persisted_hook is not None:
                # Stop can interrupt a successful write. Deferred Notes can also
                # commit on retry, including in the run_end finalizer above.
                async def confirm_internal_input(_status: RunStatus) -> None:
                    if all(note.id != pending_input_id for note in session.take_deferred_notes()):
                        _notify_input_persisted(run, request)

                run.add_completion_finalizer(confirm_internal_input)
            await settle_before_cancelling(finish_run(self._dependencies, context))

    async def _close_plan(self, address: SessionAddress) -> None:
        plans = self._dependencies.plans
        plan = None if plans is None else await plans.get(address)
        if plans is not None and plan is not None:
            await plans.close(address, plan)

    async def _start_context_commands(
        self, context: _RunExecutionContext
    ) -> asyncio.Task[ChatMessage] | None:
        """Start the context commands of a Session's first Run; ``None`` when it has none."""
        get_runner = self._dependencies.get_context_command_runner
        runner = get_runner() if get_runner is not None else None
        run, request = context.run, context.request
        if (
            runner is None
            or run.run_kind not in CONTEXT_COMMAND_RUN_KINDS
            or request.temporary_binding is not None
            or request.temporary_parent_binding is not None
            or run.execution_owner is not None
            or request.edit_message_id is not None
            or request.input_already_persisted
            or not starts_session(context.session_snapshot.active_messages)
        ):
            return None
        try:
            sessions = self._dependencies.sessions
            ran = await sessions.metadata_value_async(
                context.session.address, CONTEXT_COMMANDS_META_KEY
            )
            planned = (
                None
                if ran is not None
                else await _CHAT_TRANSFORM_WORKERS.run(self._configured_context_commands, context)
            )
        except Exception as error:
            # The commands only add context; the Agent's requested work goes on.
            _LOGGER.warning(
                "Skipped context commands (agent=%s session=%s error=%s)",
                run.agent_id,
                run.session_id,
                type(error).__name__,
            )
            return None
        if planned is None:
            return None
        return asyncio.create_task(
            run_context_commands(
                runner,
                planned,
                context.permissions,
                self._dependencies.secret_masker_for(
                    context.session.address, passed_only=context.subagent_session
                ),
            ),
            name=f"context-commands-{run.id}",
        )

    def _configured_context_commands(self, context: _RunExecutionContext) -> ContextCommands | None:
        """The commands of the Run's Working Project or Identity Agent. Blocking."""
        working_project_id = context.run.working_project_id
        if working_project_id is None and context.ssh_directory is not None:
            # Identity Agent commands are configured for its own Workspace.
            return None
        project = (
            self._dependencies.projects.get(working_project_id) if working_project_id else None
        )
        if project is not None and project.ssh_directory != context.ssh_directory:
            raise ChatError("The Project working directory changed during this Run.")
        return configured_commands(
            project=project,
            project_cwd=context.project_cwd,
            agent=context.agent,
            workspace=_agent_workspace(context.agent, Path(self._dependencies.storage.data_dir)),
        )

    async def _persist_context_commands(
        self, context: _RunExecutionContext, pending: asyncio.Task[ChatMessage]
    ) -> None:
        """Persist the outputs of the context commands as one note after the input."""
        session = context.session
        sessions = self._dependencies.sessions
        try:
            note = await pending
            async with sessions.write_lock(session.address):
                await context.session_snapshot.refresh(session)
                await context.session_snapshot.commit(
                    session,
                    partial(
                        session.append_many_async,
                        [note],
                        metadata_update={CONTEXT_COMMANDS_META_KEY: {"note_id": note.id}},
                    ),
                    written=[note],
                )
        except RunInterruptedError:
            raise
        except Exception as error:
            _LOGGER.warning(
                "Context command note not saved (agent=%s session=%s error=%s)",
                context.run.agent_id,
                context.run.session_id,
                type(error).__name__,
            )

    async def _announce_scratch(self, context: _RunExecutionContext) -> bool:
        """Announce the folder before the Model can use it or read about it in its permissions."""
        scratch = self._dependencies.scratch_areas
        state = context.request_state
        if (
            context.ssh_directory is not None
            or scratch is None
            or state is None
            or context.run.run_kind not in SCRATCH_RUN_KINDS
        ):
            return False
        measured = await self._requests.tool_catalog.startup_catalog(context, state)
        if state.startup_catalog is not measured:
            context.request_state = state = replace(state, startup_catalog=measured)
        catalog = measured[2]
        tool_names = set(catalog.offered_by_name)
        if context.request.tool_restriction is not None:
            tool_names.intersection_update(context.request.tool_restriction)
        denial = context.request.tool_denial_resolver
        if denial is not None:
            tool_names = {name for name in tool_names if denial(name) is None}
        if (
            not uses_scratch(context.run.run_kind, tool_names)
            and permission_scratch_root(context.permissions) is None
        ):
            return False
        session = context.session
        history = context.session_snapshot.active_lineage
        history_length = len(history)
        # Tell the Agent about the same folder the Permission Boundary covers.
        folder = context.permission_sources.scratch_folder
        if folder is None:
            if context.permissions.restricted:
                return False
            folder = await scratch.folder_for(session.address)
        sessions = self._dependencies.sessions
        async with sessions.write_lock(session.address):
            await context.session_snapshot.refresh(session)
            announced = await sessions.metadata_value_async(
                session.address, SCRATCH_ANNOUNCED_META_KEY
            )
            own = str(folder.own)
            prior = announced if isinstance(announced, dict) else {}
            changed = bool(prior) and (
                folder.recreated
                or prior.get("own") != own
                or prior.get("incarnation") != folder.incarnation
            )
            effective = await _CHAT_TRANSFORM_WORKERS.run(
                history_for_scratch_announcement,
                context.session_snapshot.active_messages,
                prior.get("note_id") if not changed else None,
            )
            if effective is None:
                return True
            note = scratch_note(folder)
            await context.session_snapshot.commit(
                session,
                partial(
                    session.append_many_async,
                    [note],
                    metadata_update={
                        SCRATCH_ANNOUNCED_META_KEY: {
                            "own": own,
                            "incarnation": folder.incarnation,
                            "note_id": note.id,
                        }
                    },
                ),
                written=[note],
            )
        # In the ordinary case the built request already covers everything but
        # this note. A replaced lineage or concurrent append needs a full replay.
        if (
            context.session_snapshot.active_lineage is history
            and len(history) == history_length + 1
            and history[-1].id == note.id
        ):
            effective.append(note)
            extend_request_with_notes(
                state.messages,
                [note],
                effective,
                server_files=context.ssh_directory is None,
            )
            return True
        context.request_state = await self._requests.rebuild_live_request_state(
            context.agent,
            session,
            inputs=RequestBuildInputs.from_context(
                context, context.primary_target
            ).with_session_messages(context.session_snapshot.active_messages),
            live_messages=state.messages,
        )
        return True
