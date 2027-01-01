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
from core.chat._model_step import ModelStepBoundary
from core.chat._request_media import shrink_media_request
from core.chat._run_state import refresh_run_permissions
from core.chat._step_commit import FinalAnswer, StepCommit
from core.chat._step_inputs import StepInputs
from core.chat._step_outcomes import _combined_interrupted_result, _offered_tool_calls
from core.chat._step_outcomes import tool_iteration_limit as effective_tool_iteration_limit
from core.chat._stream_response import measured_model
from core.chat._tool_results import ToolResultPersistence
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.messages import (
    ChatMessage,
    JsonObject,
    _new_message_id,
    usage_token_is_estimated,
)
from core.chat.output_files import OutputFileScope
from core.chat.request_runner import RebuildImageUploadError
from core.chat.tool_dispatch import ToolRound
from core.chat.usage import projected_request_input
from core.chat.wire_shaping import ModelFacingHistory, _parse_response_tool_calls
from core.debug import DebugContext
from core.extensions import SessionRequestContext
from core.performance import Measurement, count, measure, record_span, session_track
from core.permissions import PermissionBoundary
from core.providers.adapter import (
    ProviderAdapter,
    request_body_recovery,
    request_input_budget,
)
from core.providers.errors import (
    ProviderContextOverflowError,
    ProviderImageLimitError,
    ProviderRequestTooLargeError,
)
from core.runs import RunInterruptedError
from core.sessions import SessionWriteLeaseScope
from core.usage import last_request_usage, request_token_count
from core.utils.logging import get_logger
from core.utils.retry import TransportObserver, TransportPhase

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import ChatLoopDependencies, _ModelTarget, _RunExecutionContext
    from core.chat.request_runner import WireRequestRunner
    from core.chat.wire_shaping import RequestImageBudget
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
    budget: RequestImageBudget,
    messages: list[JsonObject],
    size: int,
    image_sizes: tuple[int, ...],
) -> None:
    smaller = budget.reduce_upload(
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
        project_id = context.project_id

        inputs = StepInputs(self._dependencies, self._requests, context)
        interruption_chain = context.interruption_chain
        wire_history = ModelFacingHistory()
        answer: FinalAnswer | None = None
        overflow_recovery_iteration: int | None = None
        compaction_attempt_iteration: int | None = None
        steering_rebuilds = 0
        track = session_track(run.agent_id, run.session_id, project_id)
        run_args = {"run_id": run.id}

        commits = StepCommit(
            self._dependencies, self._requests, self._model_step, self._tool_results, context, track
        )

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

            delivered = await inputs.deliver_steering()
            if answer is not None and not delivered:
                # The selected input was withdrawn before delivery. Without new
                # User input, the persisted final answer remains the Run result.
                if self._dependencies.run_manager.pending_steering(run):
                    continue
                break
            answer = None
            state, metadata = await inputs.prepare(
                target, request_iteration_number, delivered=delivered
            )
            tools = state.tools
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
                    tools = state.tools
                    inputs.reset_catalog()
                    # A checkpoint or stale-result rebuild changed the request.
                    # Render its hooks/media afresh, without a second Compaction
                    # attempt or a second delivery of this step's input.
                    build_started = time.perf_counter()
                    (
                        messages_for_request,
                        request_estimate,
                        context_window,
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
                    context_window=context_window,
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
                        partial(_reduce_image_upload, context.image_budget, messages_for_request),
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
                            source=measured_model(target.model_reference),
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
                            image_base64_bytes=request_estimate.image_base64_bytes,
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
                    context.request_state = compacted
                    inputs.reset_catalog()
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

            result = await commits.commit(
                assistant_step,
                target=target,
                state=state,
                request_iteration_number=request_iteration_number,
                step_started_perf=step_started_perf,
                messages_for_request=messages_for_request,
                request_estimate=request_estimate,
                tool_round=tool_round,
                tool_dispatch_context=tool_dispatch_context,
                tool_iteration_limit=tool_iteration_limit,
            )
            if isinstance(result, ChatMessage):
                return result
            answer = result
            if answer is not None and not answer.awaiting_steering:
                break

        assert answer is not None
        if self._compaction_service is not None and run.compaction_state == "pending":
            try:
                await self._compaction_runs.maybe_auto_compact_state(
                    context,
                    target,
                    usage=answer.message.usage,
                    continuation_request_messages=[
                        *answer.messages_for_request,
                        answer.assistant_request_message,
                    ],
                    request_estimate=answer.estimate,
                    continue_same_run=False,
                )
            except asyncio.CancelledError:
                if not run.cancel_requested:
                    raise
                # Stop ends only this user-requested post-answer Compaction. The final
                # answer is already durable and remains the Run result; the Run
                # manager sees ``cancel_requested`` and marks the Run cancelled.
        return answer.message
