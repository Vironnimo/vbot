"""Agentic Model and Tool progression within a Run."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from core.attachments import AttachmentStore
from core.chat._boundaries import _finish_visible_boundary
from core.chat._effort_epoch import thinking_effort
from core.chat._model_step import ModelStepBoundary
from core.chat._queued_input import (
    QueuedChatInput,
    persist_steering_input,
    rebuild_after_steering,
)
from core.chat._request_history import _prepare_tool_context
from core.chat._request_media import shrink_media_request
from core.chat._run_state import RequestBuildInputs, goal_is_open, refresh_run_permissions
from core.chat._step_outcomes import (
    MAX_IDENTICAL_FAILED_TOOL_CALLS,
    MAX_TOOL_FINALIZATION_VIOLATIONS,
    STREAM_RECOVERY_NOTE,
    TOOL_FINALIZATION_DISABLED_FAILURE_CODE,
    TOOL_FINALIZATION_DISABLED_FAILURE_MESSAGE,
    TOOL_FINALIZATION_NOTE,
    TOOL_ITERATION_LIMIT_FAILURE_CODE,
    TOOL_ITERATION_LIMIT_FAILURE_MESSAGE,
    _combined_interrupted_result,
    _offered_tool_calls,
    _terminal_outcome_error,
    _terminal_tool_failure,
    _usage_token_count,
)
from core.chat._step_outcomes import (
    tool_iteration_limit as effective_tool_iteration_limit,
)
from core.chat._tool_results import ToolResultPersistence
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.chat.events import _emit_display_records
from core.chat.messages import (
    ChatMessage,
    JsonObject,
    _new_message_id,
    usage_token_is_estimated,
)
from core.chat.output_files import OutputFileScope
from core.chat.request_runner import RebuildImageUploadError
from core.chat.tool_dispatch import (
    ToolRound,
    _fail_tool_calls_without_dispatch,
)
from core.chat.usage import (
    add_session_turn_usage,
    projected_request_input,
)
from core.chat.wire_shaping import (
    ModelFacingHistory,
    _message_to_request_dict,
    _parse_response_tool_calls,
    extend_request_with_notes,
)
from core.debug import DebugContext
from core.extensions import SessionRequestContext
from core.performance import Measurement, count, measure, record_span, session_track
from core.permissions import PermissionBoundary
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_TOOL_CALLS,
    ProviderAdapter,
    request_body_recovery,
    request_input_budget,
)
from core.providers.errors import (
    ProviderContextOverflowError,
    ProviderImageLimitError,
    ProviderRequestTooLargeError,
)
from core.runs import (
    MODEL_STEP_USAGE_EVENT,
    QueuedRunItem,
    RunInterruptedError,
)
from core.sessions import (
    SESSION_GOAL_META_KEY,
    DeliveryReceiptWrite,
    SessionAddress,
    SessionWriteLeaseScope,
)
from core.tools import model_tool_name
from core.usage import last_request_usage, request_token_count
from core.utils.logging import get_logger
from core.utils.retry import TransportObserver, TransportPhase
from core.utils.ssh_authority import matches_working_directory, restrict_ssh_work

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import ChatLoopDependencies, _ModelTarget, _RunExecutionContext
    from core.chat.request_runner import WireRequestRunner
    from core.compaction import CompactionService
    from core.compaction.run_coordination import CompactionRunCoordinator


_LOGGER = get_logger("chat")
# Full network requests only. Keep enough room for multiple new Tool
# batches before the next change to a cached prefix.
_IMAGE_UPLOAD_LIMIT = 32 * 1024 * 1024
_IMAGE_UPLOAD_TARGET = 12 * 1024 * 1024


@contextmanager
def _exclude_unsent_request(response: Measurement) -> Iterator[None]:
    try:
        yield
    except RebuildImageUploadError:
        response.discard()
        raise


def _reduce_image_upload(
    context: _RunExecutionContext,
    messages: list[JsonObject],
    size: int,
    image_sizes: tuple[int, ...],
) -> None:
    smaller = context.image_budget.reduce_upload(
        messages, size_bytes=size, target_bytes=_IMAGE_UPLOAD_TARGET, image_sizes=image_sizes
    )
    if smaller is not None:
        raise RebuildImageUploadError(smaller)


# Allow late input during preparation and again during Compaction. A steady
# stream of new messages must still let the Model see the ones already taken.
_MAX_STEERING_REBUILDS = 2


def _record_payload(
    track: str, run_id: str, iteration: int, has_images: bool, payload: dict[str, int | str]
) -> TransportObserver:
    args = {"run_id": run_id, "iteration": iteration}
    count(
        "provider.image_request" if has_images else "provider.request_without_images",
        track=track,
        args={**args, **payload},
    )

    def observe(phase: TransportPhase, started: float, ended: float) -> None:
        record_span(f"provider.{phase}", started, ended=ended, track=track, args=args)

    return observe


def _response_metrics(message: ChatMessage) -> dict[str, int]:
    """Report Chat's first-output latency and only measured input and cache counters."""
    usage = last_request_usage(message.usage)
    counters = {
        key: value
        for key in ("input_tokens", "cache_read_tokens", "cache_write_tokens")
        if (value := request_token_count(usage.get(key))) is not None
    }
    if usage_token_is_estimated(usage, "input_tokens"):
        counters.pop("input_tokens", None)
    speed = (message.usage or {}).get("speed")
    if isinstance(speed, dict) and type(first := speed.get("first_token_ms")) is int:
        counters["first_token_ms"] = first
    return counters


class AgenticProgression:
    """Advance completed Model and Tool boundaries until a Run has a final answer."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        requests: RequestBuilder,
        wire_requests: WireRequestRunner,
        compaction_runs: CompactionRunCoordinator,
        compaction_service: CompactionService | None,
        *,
        max_tool_iterations: int | None,
        attachment_store: AttachmentStore | None,
    ) -> None:
        self._dependencies = dependencies
        self._requests = requests
        self._wire_requests = wire_requests
        self._compaction_runs = compaction_runs
        self._compaction_service = compaction_service
        self._max_tool_iterations = max_tool_iterations
        self._attachment_store = attachment_store
        self._tool_results = ToolResultPersistence(dependencies, requests)
        self._model_step = ModelStepBoundary(dependencies, requests)

    async def _send_until_final(
        self,
        context: _RunExecutionContext,
        target: _ModelTarget,
    ) -> ChatMessage:
        # Tool Calls start while the Model still streams. However the
        # progression ends, none of them outlives it. They start before the
        # progression takes the Session write lock to persist their turn and
        # waits for them there; the lease scope lets them write to the Session
        # under that lease instead of waiting for it.
        with SessionWriteLeaseScope():
            async with AsyncExitStack() as tool_rounds:
                return await self._advance_until_final(context, target, tool_rounds)

    async def _advance_until_final(
        self,
        context: _RunExecutionContext,
        target: _ModelTarget,
        tool_rounds: AsyncExitStack,
    ) -> ChatMessage:
        if context.request_state is None:
            raise AssertionError("Run request state must be built before Model progression")
        run = context.run
        session = context.session
        project_id = context.project_id
        session_address = SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        state = context.request_state
        messages = state.messages
        tools = state.tools
        previous_usage = run.terminal_payload_extras.get("session_usage")
        if isinstance(previous_usage, dict):
            session_usage = previous_usage
        else:
            session_usage = context.session_snapshot.session_usage
            run.terminal_payload_extras["session_usage"] = session_usage
        interruption_chain = context.interruption_chain
        wire_history = ModelFacingHistory()
        emitted_change_stats: dict[str, object] | None = None
        # The Tool registry revision and prompt epoch whose Tool changes were
        # last announced; ``None`` evaluates at the next request boundary.
        evaluated_tool_key: tuple[int, str, bool] | None = None
        # Set when a final answer is followed by selected steering input.
        awaiting_steering = False
        overflow_recovery_iteration: int | None = None
        compaction_attempt_iteration: int | None = None
        owner_delivery_iteration: int | None = None
        steering_rebuilds = 0
        track = session_track(run.agent_id, run.session_id, project_id)
        run_args = {"run_id": run.id}

        async def output_permissions() -> PermissionBoundary:
            # A Project or its grants can change while the Model streams.
            await refresh_run_permissions(self._dependencies, context)
            return context.permissions

        async def admit_model_request() -> None:
            registry = self._dependencies.get_extension_registry()
            if registry is None:
                raise RuntimeError("Session owner is unavailable")
            await registry.dispatch_session_before_model_request(
                context.owner_binding,
                self._dependencies.tools,
                SessionRequestContext(
                    binding=context.owner_binding,
                    run_id=run.id,
                    agent_id=run.agent_id,
                    session_id=run.session_id,
                    execution_owner=run.execution_owner,
                    model=target.model_reference,
                ),
            )

        def late_steering() -> bool:
            return steering_rebuilds < _MAX_STEERING_REBUILDS and bool(
                self._dependencies.run_manager.pending_steering(run)
            )

        async def request_is_current() -> bool:
            nonlocal steering_rebuilds
            if context.owner_binding is not None:
                await admit_model_request()
            # Last safe check after retry waits and owner admission. Dispatch
            # accounting commits this attempt to its immutable request next.
            if late_steering():
                return False
            steering_rebuilds = 0
            return True

        while True:
            # The previous turn has left its Session write lock, even on a
            # retry or Steer. Retire its tasks before preparing another one.
            # The enclosing exit stack also drains the last or aborted turn.
            await tool_rounds.aclose()
            # Rebuilding an unsent request keeps the same iteration, including
            # any committed owner delivery and attempted Compaction.
            request_iteration_number = run.iteration_count + 1
            # Step 1 began before the Run assembled its initial request state.
            build_started = context.request_build_started or time.perf_counter()
            context.request_build_started = None
            run.raise_if_cancelled()

            async def persist_input(item: QueuedRunItem) -> bool:
                executor = item.executor
                if not isinstance(executor, QueuedChatInput) or executor.request.content is None:
                    raise ChatError("steering requires queued Chat input")
                authority = executor.request.ssh_authority
                if not matches_working_directory(authority, context.ssh_directory):
                    # The Project may have been repointed since this item was selected.
                    # It can still start its own Run under its original admission.
                    async with self._dependencies.run_manager.queued_input_mutation(
                        session_address
                    ):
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
                    content = await self._requests.media.transcribe_user_audio(
                        executor.request.content
                    )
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

            delivered = await self._dependencies.run_manager.deliver_steering(run, persist_input)
            if awaiting_steering and not delivered:
                # The selected input was withdrawn before delivery. Without new
                # User input, the persisted final answer remains the Run result.
                if self._dependencies.run_manager.pending_steering(run):
                    continue
                break
            awaiting_steering = False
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
                await rebuild_after_steering(
                    context, target, self._requests, self._dependencies.tools
                )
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
                        inputs=RequestBuildInputs.from_context(
                            context, target
                        ).with_session_messages(context.session_snapshot.active_messages),
                        live_messages=messages,
                    )
            if rebuilt:
                context.session_snapshot.forget_arrived_notes()
                assert context.request_state is not None
                state = context.request_state
                messages = state.messages
                tools = state.tools
                evaluated_tool_key = None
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
                if tool_key != evaluated_tool_key or (
                    state.tool_loads is None and tool_epoch.loadable_names
                ):
                    evaluated_tool_key = tool_key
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
                        and owner_delivery_iteration != request_iteration_number
                    ):
                        owner_delivery_iteration = request_iteration_number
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
                            delivery_note = ChatMessage.note("\n\n".join(delivery.entries))
                            await self._dependencies.sessions.append_messages_with_receipts_async(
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
                            if previous_delivery is None:
                                boundary_notes.append(delivery_note)
                            await extension_registry.acknowledge_session_delivery(
                                binding,
                                self._dependencies.tools,
                                SessionRequestContext(
                                    binding=binding,
                                    run_id=run.id,
                                    agent_id=run.agent_id,
                                    session_id=run.session_id,
                                    execution_owner=run.execution_owner,
                                ),
                                delivery,
                            )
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
                        tools = state.tools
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
            if context.owner_binding is not None and context.request.temporary_binding is None:
                # Descendants have no private input-delivery boundary. Admit their
                # Run before automatic Compaction can spend on its first request.
                await admit_model_request()
            (
                messages_for_request,
                request_estimate,
                context_window,
                context_capacity,
            ) = await self._model_step._prepare_model_request(context, target, state)
            # A Steer during hooks or media preparation changes the input that
            # Compaction must size. Reuse normal delivery and rebuild from history.
            if (
                self._compaction_service is not None
                and overflow_recovery_iteration != request_iteration_number
                and compaction_attempt_iteration != request_iteration_number
                and not late_steering()
            ):
                # This request is needed: steering has been delivered (or its
                # withdrawal ended the Run), complete Tool Results and pending
                # notes are present, and hooks/media have shaped the exact input.
                run.raise_if_cancelled()
                attempts = context.compaction_attempts
                compacted_state = await self._compaction_runs.maybe_auto_compact_state(
                    context,
                    target,
                    usage=None,
                    context_window=context_window,
                    continuation_request_messages=messages_for_request,
                    request_estimate=request_estimate,
                    allow_continuation=True,
                    allow_soft=True,
                )
                context.request_state = compacted_state
                if context.compaction_attempts != attempts:
                    compaction_attempt_iteration = request_iteration_number
                    # The attempt is measured as ``chat.compaction``, also when it
                    # failed and left the request unchanged.
                    build_started = time.perf_counter()
                if compacted_state is not state:
                    state = compacted_state
                    messages = state.messages
                    tools = state.tools
                    evaluated_tool_key = None
                    # A checkpoint or stale-result rebuild changed the request.
                    # Render its hooks/media afresh, without a second Compaction
                    # attempt or a second delivery of this step's input.
                    build_started = time.perf_counter()
                    (
                        messages_for_request,
                        request_estimate,
                        _,
                        context_capacity,
                    ) = await self._model_step._prepare_model_request(context, target, state)
            if late_steering():
                steering_rebuilds += 1
                context.request_build_started = build_started
                continue

            target.adapter.set_debug_context(
                DebugContext(
                    run_id=run.id,
                    agent_id=run.agent_id,
                    session_id=run.session_id,
                    provider_id=target.provider_id,
                    connection_id=target.connection_id,
                    model_id=target.model_id,
                    streaming=True,
                    iteration_number=request_iteration_number,
                )
            )
            _LOGGER.debug(
                "Iteration %d requested (run=%s model=%s messages=%d)",
                request_iteration_number,
                run.id,
                target.model_id,
                len(messages_for_request),
            )
            # Finalization requests keep the pinned Tool list: dropping it would
            # change the Provider prompt-cache prefix. The finalization note and
            # the bounded refusal below stop further Tool use instead.
            # Calls resolve against the listed Tools plus those announced as
            # enabled; a Tool announced as removed keeps its own name.
            offered_tool_names = [str(tool.get("name")) for tool in tools]
            removed_tool_names: frozenset[str] = frozenset()
            if state.tool_epoch is not None:
                offered_tool_names.extend(state.tool_epoch.announced_names)
                removed_tool_names = state.tool_epoch.removed_names
            step_started_perf = time.perf_counter()
            record_span(
                "chat.request_build",
                build_started,
                ended=step_started_perf,
                track=track,
                name="request build",
                args=run_args,
            )
            workspace = getattr(context.agent, "workspace", None)
            output_scope = OutputFileScope(
                context.project_cwd
                if context.project_cwd is not None
                else Path(workspace)
                if workspace
                else None,
                context.permissions,
                attachment_store=self._attachment_store,
                ssh_directory=context.ssh_directory,
                refresh_permissions=output_permissions,
            )
            tool_dispatch_context = self._model_step.tool_context(
                context, target, state, removed_tool_names
            )
            # The Assistant turn is named before the request, so the Tool Calls
            # that start while it streams report the turn they belong to.
            assistant_message_id = _new_message_id()
            tool_round: ToolRound | None = None
            tool_iteration_limit = effective_tool_iteration_limit(
                self._max_tool_iterations, context.request.max_tool_iterations
            )
            if context.tool_progress.finalization_reason is None and (
                tool_iteration_limit is None
                or context.tool_progress.iteration_count < tool_iteration_limit
            ):
                # Only a turn whose Tool Calls may run starts them early; the
                # others are refused once the response is complete.
                tool_round = ToolRound(
                    tool_dispatch_context,
                    assistant_message_id=assistant_message_id,
                    iteration_number=request_iteration_number,
                )
                tool_rounds.push_async_callback(tool_round.aclose)

            def start_tool_calls(
                raw_calls: list[JsonObject],
                tool_round: ToolRound | None = tool_round,
                offered_tool_names: list[str] = offered_tool_names,
                removed_tool_names: frozenset[str] = removed_tool_names,
                public_model: str = target.public_model,
            ) -> None:
                assert tool_round is not None
                tool_calls = _offered_tool_calls(
                    _parse_response_tool_calls(raw_calls) or [],
                    offered_tool_names,
                    self._dependencies.tools,
                    removed=removed_tool_names,
                    shell_name=context.ssh_directory.shell_name if context.ssh_directory else None,
                )
                # A restart before the turn persists still shows these calls.
                context.stream_draft.record_tool_calls(model=public_model, tool_calls=tool_calls)
                tool_round.start(tool_calls)

            assistant_step = None
            recovered_body_limit = None
            rebuild: RebuildImageUploadError | None = None
            while True:
                run.raise_if_cancelled()
                request_context_usage = context.context_usage.project_prepared(
                    request_estimate,
                    context_window=context_capacity,
                )
                self._requests.targets.raise_if_measured_context_exhausted(
                    context.session_snapshot.active_messages,
                    run,
                    context_capacity,
                    context_usage=request_context_usage,
                )
                soft_limit = (
                    target.adapter.wire.route_fact(target.model_id, "body_bytes")
                    if isinstance(target.adapter, ProviderAdapter)
                    else None
                )
                if type(soft_limit) is not int or not await _CHAT_TRANSFORM_WORKERS.run(
                    context.image_budget.can_retire, messages_for_request
                ):
                    soft_limit = None
                upload = None
                if request_estimate.has_images and isinstance(target.adapter, ProviderAdapter):
                    upload = target.adapter.image_upload_check(
                        target.model_id,
                        min(soft_limit, _IMAGE_UPLOAD_LIMIT) if soft_limit else _IMAGE_UPLOAD_LIMIT,
                        partial(_reduce_image_upload, context, messages_for_request),
                    )
                try:
                    with (
                        request_body_recovery(target.model_id, soft_limit, upload=upload),
                        request_input_budget(
                            target.model_id, projected_request_input(request_context_usage)
                        ),
                        measure(
                            "provider.response",
                            track=track,
                            name="provider response",
                            args={**run_args, "iteration": request_iteration_number},
                        ) as response,
                        _exclude_unsent_request(response),
                    ):
                        if request_estimate.has_images:
                            response.annotate(
                                image_count=request_estimate.image_count,
                                image_base64_bytes=request_estimate.image_base64_bytes,
                            )
                        assistant_step = await self._wire_requests.send_assistant_request(
                            context.agent,
                            target.adapter,
                            target.model_id,
                            target.model_reference,
                            messages_for_request,
                            tools,
                            run,
                            passed_only=context.subagent_session,
                            history=wire_history,
                            fast_mode=metadata.get("fast_mode") is True,
                            shell_name=context.ssh_directory.shell_name
                            if context.ssh_directory
                            else None,
                            finish_response=partial(
                                self._model_step.finish_response,
                                context=context,
                                target=target,
                                messages_for_request=messages_for_request,
                                output_scope=output_scope,
                                request_context_usage=request_context_usage,
                                request_estimate=request_estimate,
                                offered_tool_names=offered_tool_names,
                                removed_tool_names=removed_tool_names,
                                tool_round=tool_round,
                            ),
                            prompt_cache_affinity_id=context.prompt_cache_affinity_id,
                            chunk_timeout_seconds=target.chunk_timeout_seconds,
                            stream_draft=context.stream_draft,
                            output_scope=output_scope,
                            public_model=target.public_model,
                            request_context_usage=request_context_usage,
                            provider_id=target.provider_id,
                            connection_id=target.connection_id,
                            recovery=context.recovery,
                            message_id=assistant_message_id,
                            on_payload=partial(
                                _record_payload,
                                track,
                                run.id,
                                request_iteration_number,
                                request_estimate.has_images,
                            ),
                            on_tool_calls=start_tool_calls if tool_round is not None else None,
                            on_tool_preview=tool_round.preview if tool_round is not None else None,
                            effort=state.effort,
                            # Run Admission Guards keep the Session in this
                            # generation while the Run is active.
                            session_generation_id=context.session_snapshot.cursor.generation_id,
                            chat_origin=context.chat_origin,
                            session_owner_name=(
                                context.request.temporary_binding.owner_name
                                if context.request.temporary_binding is not None
                                else ""
                            ),
                            before_request=request_is_current,
                            rebuild=rebuild,
                        )
                        if assistant_step is None:
                            # No physical attempt started. The outer loop retires
                            # this unused Tool round and delivers the late input.
                            steering_rebuilds += 1
                            break
                        response.annotate(**_response_metrics(assistant_step.message))
                except ProviderContextOverflowError:
                    # Only establishment failures reach here. A fatal break after
                    # visible output or started Tools returns a step for persistence.
                    if (
                        overflow_recovery_iteration == request_iteration_number
                        or self._compaction_service is None
                    ):
                        raise
                    overflow_recovery_iteration = request_iteration_number
                    compacted = await self._compaction_runs.maybe_auto_compact_state(
                        context,
                        target,
                        usage=None,
                        continuation_request_messages=messages_for_request,
                        request_estimate=request_estimate,
                        allow_continuation=True,
                        provider_overflow=True,
                    )
                    if compacted is state:
                        raise
                    context.request_state = state = compacted
                    messages, tools = state.messages, state.tools
                    evaluated_tool_key = None
                    break
                except (
                    RebuildImageUploadError,
                    ProviderRequestTooLargeError,
                    ProviderImageLimitError,
                ) as exc:
                    if isinstance(exc, RebuildImageUploadError):
                        # Do not retain traceback frames containing the large payload.
                        rebuild = exc.with_traceback(None)
                        tool_rounds.push_async_callback(
                            rebuild.cancel_unused, self._dependencies.usage_recorder
                        )
                        smaller, rebuild.messages = rebuild.messages, []
                    elif isinstance(exc, ProviderImageLimitError):
                        if not exc.request_only:
                            limit = min(target.max_request_images or exc.max_images, exc.max_images)
                            target = replace(target, max_request_images=limit)
                        smaller = await _CHAT_TRANSFORM_WORKERS.run(
                            partial(
                                context.image_budget.project,
                                messages_for_request,
                                image_limit=target.max_request_images,
                                request_limit=exc if exc.request_only else None,
                                remember=True,
                            )
                        )
                    else:
                        smaller = await _CHAT_TRANSFORM_WORKERS.run(
                            shrink_media_request,
                            messages_for_request,
                            exc,
                            context.image_budget,
                            target.max_request_images,
                        )
                    if smaller == messages_for_request:
                        raise
                    if (
                        isinstance(exc, ProviderRequestTooLargeError)
                        and exc.status_code == 413
                        and exc.size_bytes
                        and exc.size_bytes > 1
                    ):
                        recovered_body_limit = exc.max_bytes or exc.size_bytes - 1
                    messages_for_request = smaller
                    request_estimate = await _CHAT_TRANSFORM_WORKERS.run(
                        context.context_usage.prepare,
                        messages_for_request,
                        target=target,
                        tools=tools,
                        scope=context.prompt_cache_affinity_id,
                    )
                    continue
                except RunInterruptedError as exc:
                    if exc.result is None and interruption_chain:
                        exc.result = _combined_interrupted_result(interruption_chain)
                    raise
                if (
                    recovered_body_limit
                    and isinstance(target.adapter, ProviderAdapter)
                    and assistant_step.failure is None
                ):
                    target.adapter.wire.remember_route(
                        target.model_id, "body_bytes", recovered_body_limit
                    )
                break
            if assistant_step is None:
                continue
            # This is the sole mutation point for the Iteration count: one
            # completed request/response pair, independent of how many Tool
            # Calls or readable Assistant blocks the response contains.
            run.iteration_count = request_iteration_number
            assistant_message = assistant_step.message
            terminal_outcome = assistant_step.terminal_outcome
            recovery = assistant_step.recovery
            recovery_note = assistant_step.recovery_note
            started_tool_calls = tool_round.calls if tool_round is not None else []
            # Both an interrupted partial and a finished readable stream may
            # already be visible when Cancel arrives, and started Tool Calls may
            # already have effects. Preparation and lock admission are both
            # cancellable; neither may lose this boundary.
            preserve_after_cancel = (
                assistant_message.interrupted
                or bool(started_tool_calls)
                or (
                    not assistant_message.tool_calls
                    and (
                        (
                            bool(assistant_message.content)
                            if isinstance(assistant_message.content, str)
                            else False
                        )
                        or bool(assistant_message.reasoning)
                    )
                )
            )
            if not preserve_after_cancel:
                run.raise_if_cancelled()

            (
                assistant_message,
                assistant_request_message,
                assistant_request_messages,
                assistant_context_usage,
                assistant_context_estimate,
            ) = await _finish_visible_boundary(
                self._model_step.prepare_assistant(
                    context,
                    target,
                    assistant_message,
                    terminal_outcome=terminal_outcome,
                    messages_for_request=messages_for_request,
                    request_estimate=request_estimate,
                    request_tools=tools,
                ),
                run,
                preserve_after_cancel,
            )
            assert assistant_message.usage is not None
            run.input_token_total += _usage_token_count(assistant_message.usage, "input_tokens")
            run.output_token_total += _usage_token_count(assistant_message.usage, "output_tokens")
            _LOGGER.debug(
                "Iteration %d completed (run=%s duration_ms=%d input_tokens=%d "
                "output_tokens=%d tool_calls=%d)",
                request_iteration_number,
                run.id,
                round((time.perf_counter() - step_started_perf) * 1000),
                _usage_token_count(assistant_message.usage, "input_tokens"),
                _usage_token_count(assistant_message.usage, "output_tokens"),
                len(assistant_message.tool_calls or ()),
            )
            # Hold the per-session append lock from the assistant tool-call
            # message through its tool results so a writer on another accessor
            # (a channel observed note, session.link_channel) cannot land between
            # them and break the tool-cycle ordering invariant.
            repeated_failed_tool: str | None = None
            async with self._model_step._assistant_persistence_boundary(
                run,
                project_id=project_id,
                preserve_after_cancel=preserve_after_cancel,
            ):
                preserved_cancelled_output = run.cancel_requested and preserve_after_cancel
                persist_started = time.perf_counter()

                async def persist_assistant(message: ChatMessage) -> None:
                    # The Assistant entry holds the streamed output and deletes its
                    # draft; no earlier draft write may commit after it.
                    await context.stream_draft.settle()
                    await context.session_snapshot.append(session, [message])

                await _finish_visible_boundary(
                    persist_assistant(assistant_message), run, preserve_after_cancel
                )
                session.assistant_message_id = assistant_message.id
                record_span(
                    "chat.persist",
                    persist_started,
                    track=track,
                    name="persist assistant",
                    args=run_args,
                )
                run.terminal_payload_extras["context_usage"] = assistant_context_usage
                session_usage = add_session_turn_usage(session_usage, assistant_message.usage)
                run_usage = add_session_turn_usage(
                    run.terminal_payload_extras.get("run_usage", {}), assistant_message.usage
                )
                run.terminal_payload_extras["run_usage"] = run_usage
                run.terminal_payload_extras["session_usage"] = session_usage
                run.emit(
                    MODEL_STEP_USAGE_EVENT,
                    {
                        "usage": dict(assistant_message.usage),
                        "model": assistant_message.model,
                        "message_id": assistant_message.id,
                        "session_usage": dict(session_usage),
                        "run_usage": run_usage,
                        "context_usage": dict(assistant_context_usage),
                        "iteration_count": run.iteration_count,
                    },
                    allow_after_cancel=preserved_cancelled_output,
                )
                messages.extend(assistant_request_messages)
                if assistant_message.interrupted:
                    if (
                        isinstance(assistant_message.content, str)
                        or assistant_message.reasoning is not None
                    ):
                        interruption_chain.append(assistant_message)
                elif terminal_outcome != TERMINAL_OUTCOME_OUTPUT_TRUNCATED:
                    # A complete response finishes the unfinished step, so its
                    # earlier fragments are no longer a partial Run result.
                    interruption_chain.clear()

                if not assistant_message.tool_calls:
                    if assistant_step.failure is not None:
                        raise assistant_step.failure
                    if preserved_cancelled_output:
                        # The already visible response is durable; end the turn
                        # without new provider work (no auto-compaction). The Run
                        # manager sees ``cancel_requested`` and marks it cancelled.
                        return assistant_message
                    if recovery == "interrupt":
                        raise RunInterruptedError(
                            assistant_message.interruption_cause or "internal",
                            result=_combined_interrupted_result(interruption_chain),
                        ) from assistant_step.recovery_error
                    if recovery == "continue":
                        if not context.recovery.available(target.model_reference):
                            # The last failure rides along for the terminal log line.
                            raise context.recovery.exhausted(
                                result=_combined_interrupted_result(interruption_chain),
                            ) from context.recovery.last_error
                        await session.add_note_async(recovery_note or STREAM_RECOVERY_NOTE)
                        await context.session_snapshot.refresh(session)
                        continue
                    terminal_error = _terminal_outcome_error(
                        terminal_outcome,
                        has_tool_calls=False,
                    )
                    if terminal_error is not None:
                        raise terminal_error
                    if self._dependencies.run_manager.pending_steering(run):
                        awaiting_steering = True
                        continue
                    # Input selected after this check starts the next Run.
                    break

                finalization_violation = context.tool_progress.finalization_reason is not None
                end_after_tools = False
                finalization_request_reason: str | None = None

                session.begin_defer_notes()
                try:
                    if preserved_cancelled_output:
                        # Cancel arrived while started Tool Calls ran. The turn
                        # is durable; the calls that finished keep their results.
                        if tool_round is not None:
                            await self._tool_results._persist_cancelled_tool_round(
                                context, tool_dispatch_context, tool_round, assistant_message.id
                            )
                        return assistant_message
                    terminal_error = _terminal_outcome_error(
                        terminal_outcome,
                        has_tool_calls=True,
                    )
                    if terminal_outcome == TERMINAL_OUTCOME_TOOL_CALLS and tool_round is not None:
                        context.tool_progress.iteration_count += 1
                        with measure(
                            "chat.tool_round",
                            track=track,
                            name="tool round",
                            args={**run_args, "tool_calls": len(assistant_message.tool_calls)},
                        ):
                            # Calls that arrived only with the end of the
                            # response start now, after the started ones.
                            finished = await self._tool_results._finish_tool_round(
                                context,
                                tool_dispatch_context,
                                tool_round,
                                assistant_message.id,
                                assistant_message.tool_calls[len(started_tool_calls) :],
                            )
                            if finished is None:
                                return assistant_message
                            tool_messages, media_outputs = finished
                    else:
                        # The terminal outcome or the Run forbids further calls.
                        # Calls that already started keep their real results.
                        tool_messages, media_outputs = [], []
                        if tool_round is not None and started_tool_calls:
                            context.tool_progress.iteration_count += 1
                            finished = await self._tool_results._finish_tool_round(
                                context, tool_dispatch_context, tool_round, assistant_message.id
                            )
                            if finished is None:
                                return assistant_message
                            tool_messages, media_outputs = finished
                        retryable: bool | None = None
                        if terminal_outcome != TERMINAL_OUTCOME_TOOL_CALLS:
                            failure_code, failure_message = _terminal_tool_failure(terminal_outcome)
                        elif finalization_violation:
                            failure_code = TOOL_FINALIZATION_DISABLED_FAILURE_CODE
                            failure_message = TOOL_FINALIZATION_DISABLED_FAILURE_MESSAGE
                            retryable = False
                        else:
                            # The iteration ceiling prevented opening a round.
                            assert tool_iteration_limit is not None
                            finalization_request_reason = (
                                "you reached this Run's limit of "
                                f"{tool_iteration_limit} Tool rounds"
                            )
                            failure_code = TOOL_ITERATION_LIMIT_FAILURE_CODE
                            failure_message = TOOL_ITERATION_LIMIT_FAILURE_MESSAGE.format(
                                limit=tool_iteration_limit
                            )
                            retryable = False
                        try:
                            async for refusal in _fail_tool_calls_without_dispatch(
                                tool_dispatch_context,
                                assistant_message.tool_calls[len(started_tool_calls) :],
                                code=failure_code,
                                message=failure_message,
                                retryable=retryable,
                                start_index=len(started_tool_calls),
                            ):
                                tool_messages.append(refusal)
                        except asyncio.CancelledError:
                            if not run.cancel_requested:
                                raise
                            # finish() already transferred native media out of
                            # the round. Keep it and every completed refusal.
                            await self._tool_results._persist_cancelled_results(
                                context,
                                tool_dispatch_context,
                                assistant_message.id,
                                tool_messages,
                                media_outputs,
                            )
                            return assistant_message
                    # From here until their Results are persisted and
                    # acknowledged, a Run cancel must not drop work already done.
                    tool_messages, media_outputs = await _finish_visible_boundary(
                        self._requests.media.store_tool_media(tool_messages, media_outputs),
                        run,
                        True,
                    )
                    tool_request_messages: list[JsonObject] = []
                    for tool_message in tool_messages:
                        assert tool_message.tool_call_id is not None
                        request_message = _message_to_request_dict(tool_message)
                        messages.append(request_message)
                        tool_request_messages.append(request_message)
                    repeated_failed_tool = context.tool_progress.failed_calls.observe(
                        assistant_message.tool_calls,
                        tool_messages,
                        tool_dispatch_context.registry,
                    )
                    if repeated_failed_tool is not None and finalization_request_reason is None:
                        display_name = model_tool_name(
                            repeated_failed_tool,
                            shell_name=context.ssh_directory.shell_name
                            if context.ssh_directory
                            else None,
                        )
                        finalization_request_reason = (
                            f"you called {display_name} with the same "
                            f"arguments {MAX_IDENTICAL_FAILED_TOOL_CALLS} times and it failed "
                            "each time"
                        )
                    if finalization_request_reason is not None:
                        session.add_note(
                            TOOL_FINALIZATION_NOTE.format(reason=finalization_request_reason)
                        )
                    if recovery == "continue" and recovery_note is not None:
                        # The stream broke after these calls started; the note
                        # follows their results.
                        session.add_note(recovery_note)
                    loaded_tools = await _finish_visible_boundary(
                        self._tool_results._persist_tool_results(
                            context, tool_dispatch_context, assistant_message.id, tool_messages
                        ),
                        run,
                        True,
                    )
                    if loaded_tools:
                        # The loaded Tools are known now: callable with the
                        # loaded definition, and no longer loadable.
                        state = await self._requests.tool_catalog.adopt_tool_changes(
                            state,
                            loaded_tools,
                            list_all=context.fallback_lists_all_tools(target),
                        )
                        context.request_state = state
                        tools = state.tools
                    binding = context.request.temporary_binding
                    extension_registry = self._dependencies.get_extension_registry()
                    if assistant_step.failure is not None:
                        raise assistant_step.failure
                    if terminal_error is not None:
                        raise terminal_error
                    if media_outputs:
                        media_started = time.perf_counter()
                        delivery_id = await session.attachment_delivery_id(
                            full_access=not context.permissions.restricted
                        )
                        await self._requests.media.attach_tool_result_content(
                            tool_request_messages,
                            media_outputs,
                            target.input_modalities,
                            target.wire_media_types,
                            delivery_id=delivery_id,
                            max_image_bytes=target.max_image_bytes,
                            image_resolution=target.image_resolution,
                            server_files=context.ssh_directory is None,
                        )
                        record_span(
                            "chat.media_prepare",
                            media_started,
                            track=track,
                            name="prepare Tool media",
                            args=run_args,
                        )
                    if binding is not None:
                        if extension_registry is None:
                            raise ChatError(
                                "This Session is no longer available. "
                                "Check its state through its Extension."
                            )
                        decision = await extension_registry.reconcile_session_tool_batch(
                            binding,
                            self._dependencies.tools,
                            SessionRequestContext(
                                binding=binding,
                                run_id=run.id,
                                agent_id=run.agent_id,
                                session_id=run.session_id,
                                execution_owner=run.execution_owner,
                            ),
                            tool_dispatch_context.delivery_receipts,
                            tuple(
                                message.tool_call_id
                                for message in [
                                    *tool_dispatch_context.programmatic_results,
                                    *tool_messages,
                                ]
                                if message.tool_call_id is not None
                            ),
                            tool_dispatch_context.turn_end_requested,
                        )
                        continuation = decision.continuation
                        if continuation is not None:
                            continuation_note = ChatMessage.note("\n\n".join(continuation.entries))
                            await self._dependencies.sessions.append_messages_with_receipts_async(
                                binding.address,
                                generation_id=binding.generation_id,
                                owner_name=binding.owner_name,
                                messages=[continuation_note],
                                deduplicate_carrier=True,
                                receipts=[
                                    DeliveryReceiptWrite(
                                        0,
                                        continuation.delivery_id,
                                        continuation.content_hash,
                                        continuation.effect_kind,
                                        "note",
                                    )
                                ],
                            )
                            await extension_registry.acknowledge_session_delivery(
                                binding,
                                self._dependencies.tools,
                                SessionRequestContext(
                                    binding=binding,
                                    run_id=run.id,
                                    agent_id=run.agent_id,
                                    session_id=run.session_id,
                                    execution_owner=run.execution_owner,
                                ),
                                continuation,
                            )
                            # The next boundary delivers the committed Note in Session
                            # order with deferred Tool notes. A duplicate receipt adds none.
                            await context.session_snapshot.refresh(session)
                        end_after_tools = decision.end
                    elif tool_dispatch_context.turn_end_requested:
                        end_after_tools = True
                    # Honored only after every sibling tool result is persisted, so
                    # this cooperative stop never itself dangles the assistant turn.
                    # The forceful task.cancel() in Run.request_cancel persists
                    # only the calls that finished; those it stopped (and every
                    # call after a process kill) stay unanswered on disk. That
                    # persisted state is not corruption —
                    # request assembly repairs it via _repair_dangling_tool_calls,
                    # synthesizing the missing results before any provider sees it.
                    run.raise_if_cancelled()
                finally:
                    await session.flush_deferred_notes_async()

            emitted_change_stats = await self._tool_results.record_change_stats(
                context, emitted_change_stats
            )

            # Bound the live request view as well, before Compaction estimates or
            # another Tool cycle. Canonical artifacts remain available to reopen.
            limited_messages, tool_context_estimate = await _CHAT_TRANSFORM_WORKERS.run(
                _prepare_tool_context,
                messages,
                [*messages_for_request, assistant_request_message, *tool_request_messages],
                budget=context.image_budget,
                image_limit=target.max_request_images,
                accounting=context.context_usage,
                target=target,
                tools=tools,
                scope=context.prompt_cache_affinity_id,
            )
            messages[:] = limited_messages
            tool_context_usage = context.context_usage.project_prepared(
                tool_context_estimate,
                context_window=assistant_context_usage.get("context_window"),
            )
            run.terminal_payload_extras["context_usage"] = tool_context_usage

            if end_after_tools:
                return assistant_message

            if finalization_violation:
                context.tool_progress.finalization_violations += 1
                if (
                    context.tool_progress.finalization_violations
                    >= MAX_TOOL_FINALIZATION_VIOLATIONS
                ):
                    # The Model already received one correlated disabled-Tool
                    # failure and ignored the boundary again. Complete gracefully
                    # instead of creating an unbounded recovery loop.
                    return assistant_message
            if finalization_request_reason is not None:
                context.tool_progress.finalization_reason = finalization_request_reason

        if self._compaction_service is not None and run.compaction_state == "pending":
            try:
                await self._compaction_runs.maybe_auto_compact_state(
                    context,
                    target,
                    usage=assistant_message.usage,
                    continuation_request_messages=[
                        *messages_for_request,
                        assistant_request_message,
                    ],
                    request_estimate=(
                        assistant_context_estimate if assistant_request_messages else None
                    ),
                    continue_same_run=False,
                )
            except asyncio.CancelledError:
                if not run.cancel_requested:
                    raise
                # Stop ends only this user-requested post-answer Compaction. The final
                # answer is already durable and remains the Run result; the Run
                # manager sees ``cancel_requested`` and marks the Run cancelled.
        return assistant_message
