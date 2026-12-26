"""Deliver Steers and prepare prompt changes before a Model attempt."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from core.chat._boundaries import _finish_visible_boundary
from core.chat._effort_epoch import thinking_effort
from core.chat._queued_input import (
    QueuedChatInput,
    persist_steering_input,
    rebuild_after_steering,
)
from core.chat._run_state import RequestBuildInputs, goal_is_open, refresh_run_permissions
from core.chat.errors import ChatError
from core.chat.events import _emit_display_records
from core.chat.messages import ChatMessage, JsonObject
from core.chat.wire_shaping import extend_request_with_notes
from core.extensions import SessionRequestContext
from core.runs import QueuedRunItem
from core.sessions import SESSION_GOAL_META_KEY, DeliveryReceiptWrite
from core.utils.logging import get_logger
from core.utils.ssh_authority import matches_working_directory, restrict_ssh_work

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import (
        ChatLoopDependencies,
        RequestState,
        _ModelTarget,
        _RunExecutionContext,
    )
    from core.extensions import ExtensionRegistry, PreparedSessionDelivery
    from core.sessions import TemporarySessionBinding


_LOGGER = get_logger("chat")


async def persist_owner_delivery(
    dependencies: ChatLoopDependencies,
    context: _RunExecutionContext,
    extension_registry: ExtensionRegistry,
    binding: TemporarySessionBinding,
    delivery: PreparedSessionDelivery,
) -> ChatMessage:
    """Acknowledge owner input or a Tool continuation only after its receipt commits."""
    run = context.run
    delivery_note = ChatMessage.note("\n\n".join(delivery.entries))
    await dependencies.sessions.append_messages_with_receipts_async(
        binding.address,
        generation_id=binding.generation_id,
        owner_name=binding.owner_name,
        messages=[delivery_note],
        deduplicate_carrier=True,
        receipts=[
            DeliveryReceiptWrite(
                0,
                delivery.delivery_id,
                delivery.content_hash,
                delivery.effect_kind,
                "note",
            )
        ],
    )
    await extension_registry.acknowledge_session_delivery(
        binding,
        dependencies.tools,
        SessionRequestContext(
            binding=binding,
            run_id=run.id,
            agent_id=run.agent_id,
            session_id=run.session_id,
            execution_owner=run.execution_owner,
        ),
        delivery,
    )
    return delivery_note


class StepInputs:
    """Track which notes and Tool catalog the current route has already adopted."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        requests: RequestBuilder,
        context: _RunExecutionContext,
    ) -> None:
        self._dependencies = dependencies
        self._requests = requests
        self._context = context
        self._owner_delivery_iteration: int | None = None
        self._evaluated_tool_key: tuple[int, str, bool] | None = None

    def reset_catalog(self) -> None:
        """A checkpoint or rebuilt request must measure its own Tool pin."""
        self._evaluated_tool_key = None

    async def deliver_steering(self) -> bool:
        context = self._context
        run = context.run
        session_address = context.session.address

        async def persist_input(item: QueuedRunItem) -> bool:
            executor = item.executor
            if not isinstance(executor, QueuedChatInput) or executor.request.content is None:
                raise ChatError("steering requires queued Chat input")
            authority = executor.request.ssh_authority
            if not matches_working_directory(authority, context.ssh_directory):
                # The Project may have been repointed since this item was selected.
                # It can still start its own Run under its original admission.
                async with self._dependencies.run_manager.queued_input_mutation(session_address):
                    if not (item.withdrawn or item.abandoned):
                        if item.admission.accessor_input_id is not None:
                            await self._dependencies.sessions.update_accessor_input_async(
                                session_address,
                                item.admission.accessor_input_id,
                                payload_patch={"steering": False},
                            )
                        item.steering = False
                return False
            # Keep speech-to-text cancellable and outside the Session lock.
            # Pass its result directly: failed attempts have no cached text
            # and must not retry inside the protected persistence boundary.
            preparation = executor.request.preparing
            if preparation is None:
                content = await self._requests.media.transcribe_user_audio(executor.request.content)
            else:
                try:
                    # A cancelled Run leaves selected input for its successor.
                    content = await asyncio.shield(preparation)
                except asyncio.CancelledError:
                    if item.abandoned or item.withdrawn:
                        return False
                    raise
            async with (
                self._dependencies.sessions.write_lock(session_address),
                item.steering_commit,
            ):
                return await _finish_visible_boundary(
                    persist_steering_input(context, item, self._dependencies, content),
                    run,
                    True,
                )

        return await self._dependencies.run_manager.deliver_steering(run, persist_input)

    async def prepare(
        self, target: _ModelTarget, request_iteration_number: int, *, delivered: bool
    ) -> tuple[RequestState, JsonObject]:
        context = self._context
        run, session = context.run, context.session
        session_address = session.address
        state = context.request_state
        assert state is not None
        messages = state.messages
        if delivered:
            restrict_ssh_work(context.request.ssh_authority)
        # A changed boundary applies both to the next Tools and to the
        # attachment paths in this request, including inherited Tool media.
        was_restricted = context.permissions.restricted
        metadata = await context.current_metadata(self._dependencies.sessions)
        permissions_rebuilt = await refresh_run_permissions(
            self._dependencies, context, force=delivered, metadata=metadata
        )
        rebuilt = delivered
        if delivered:
            context.tool_progress.repeated_calls.reset()
            await rebuild_after_steering(context, target, self._requests, self._dependencies.tools)
        else:
            # A note another writer added while the Model answered (a Secret,
            # a Channel or goal note) is replayed before that answer; the
            # request shows it there from now on, as the next Run would.
            _missing, rebuilt = await context.session_snapshot.missing_arrived_notes(
                messages,
                replay_policy=target.replay_policy,
                agent_model=target.model_reference,
                server_files=context.ssh_directory is None,
            )
            rebuilt = rebuilt or was_restricted != context.permissions.restricted
            if rebuilt:
                context.request_state = await self._requests.rebuild_live_request_state(
                    context.agent,
                    session,
                    inputs=RequestBuildInputs.from_context(context, target).with_session_messages(
                        context.session_snapshot.active_messages
                    ),
                    live_messages=messages,
                )
        if rebuilt:
            context.session_snapshot.forget_arrived_notes()
            assert context.request_state is not None
            state = context.request_state
            messages = state.messages
            self._evaluated_tool_key = None
        run.raise_if_cancelled()
        # Goals can be created or completed by a Tool inside this Run.
        context.goal_session = goal_is_open(metadata.get(SESSION_GOAL_META_KEY))
        # Tool changes are measured once per Run, after steering, and when
        # the Tool registry changed; the notes announcing them join this
        # request's boundary below, so the Tool list itself stays pinned.
        tool_catalog = None
        tool_epoch = state.tool_epoch
        if context.tool_progress.finalization_reason is None and tool_epoch is not None:
            tool_key = (
                self._dependencies.tools.revision,
                tool_epoch.pin.epoch,
                context.goal_session,
            )
            # A rebuilt state has not measured what its On-demand Tools load.
            if tool_key != self._evaluated_tool_key or (
                state.tool_loads is None and tool_epoch.loadable_names
            ):
                self._evaluated_tool_key = tool_key
                _, _, tool_catalog = await self._requests.tool_catalog.startup_catalog(
                    context, state
                )
                if state.startup_catalog is not None:
                    context.request_state = state = replace(state, startup_catalog=None)
        # Saved changes apply to the next Run. This Run keeps its admitted
        # effort; the System Prompt keeps the prompt epoch's pinned effort.
        live_effort = thinking_effort(context.agent)
        boundary_notes: list[ChatMessage] = []
        async with self._dependencies.sessions.write_lock(session_address):
            session.begin_defer_notes()
            binding = context.request.temporary_binding
            extension_registry = self._dependencies.get_extension_registry()
            try:
                if (
                    binding is not None
                    and extension_registry is not None
                    and self._owner_delivery_iteration != request_iteration_number
                ):
                    self._owner_delivery_iteration = request_iteration_number
                    delivery = await extension_registry.dispatch_session_before_request(
                        binding,
                        self._dependencies.tools,
                        SessionRequestContext(
                            binding=binding,
                            run_id=run.id,
                            agent_id=run.agent_id,
                            session_id=run.session_id,
                            execution_owner=run.execution_owner,
                        ),
                    )
                    if delivery is not None:
                        previous_delivery = (
                            await self._dependencies.sessions.lookup_delivery_receipt(
                                binding.address,
                                binding.generation_id,
                                binding.owner_name,
                                delivery.delivery_id,
                            )
                        )
                        delivery_note = await persist_owner_delivery(
                            self._dependencies, context, extension_registry, binding, delivery
                        )
                        if previous_delivery is None:
                            boundary_notes.append(delivery_note)
            except Exception:
                await session.flush_deferred_notes_async()
                raise
            try:
                # Keep Notes already prepared by request hooks before the
                # completion's independently acknowledged durable append.
                preceding_notes = session.take_deferred_notes()
                if preceding_notes:
                    await context.session_snapshot.append(session, preceding_notes)
                boundary_notes.extend(session.drain_pending_notes())
                session.begin_defer_notes()
                try:
                    completion_note = await self._dependencies.deliver_background_completions(
                        run, session
                    )
                    if completion_note is not None:
                        boundary_notes.append(completion_note)
                        _emit_display_records(run, [completion_note])
                except Exception:
                    _LOGGER.warning(
                        "Background completion injection failed for run %s",
                        run.id,
                        exc_info=True,
                    )
                if tool_catalog is not None:
                    state = await self._requests.tool_catalog.announce_tool_changes(
                        state,
                        tool_catalog,
                        session,
                        list_all=context.fallback_lists_all_tools(target),
                    )
                    context.request_state = state
                    # Only future image omissions use the new Tool availability.
                    context.image_budget.can_read_files = (
                        context.ssh_directory is None and "read" in state.allowed_tool_names
                    )
                if state.effort is not None and live_effort is not None:
                    effort_change = state.effort.plan(
                        live_effort, within_run=run.iteration_count > 0
                    )
                    if effort_change is not None:
                        session.add_note(effort_change.note_content())
                        state = replace(state, effort=state.effort.adopt(effort_change))
                        context.request_state = state
                if permissions_rebuilt:
                    permissions_note = await self._requests.plan_permissions_change(context)
                    if permissions_note is not None:
                        session.add_note(permissions_note)
            finally:
                await context.session_snapshot.flush_deferred_notes(session)
            boundary_notes.extend(session.drain_pending_notes())
        # Notes other writers added since the last request join it as well.
        arrived_notes, _misplaced = await context.session_snapshot.missing_arrived_notes(
            messages,
            replay_policy=target.replay_policy,
            agent_model=target.model_reference,
            delivering=boundary_notes,
            server_files=context.ssh_directory is None,
        )
        context.session_snapshot.forget_arrived_notes()
        # Other writers and this boundary may have appended notes in interleaved order.
        extend_request_with_notes(
            messages,
            [*arrived_notes, *boundary_notes],
            context.session_snapshot.active_messages,
            server_files=context.ssh_directory is None,
        )
        return state, metadata
