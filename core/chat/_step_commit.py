"""Commit one completed Assistant turn with its ordered Tool Results."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.chat._boundaries import _finish_visible_boundary
from core.chat._model_step import ModelStepBoundary
from core.chat._request_history import _prepare_tool_context
from core.chat._step_inputs import persist_owner_delivery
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
    _terminal_outcome_error,
    _terminal_tool_failure,
    _usage_token_count,
)
from core.chat._tool_results import ToolResultPersistence
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.chat.messages import ChatMessage, JsonObject
from core.chat.tool_dispatch import ToolRound, _fail_tool_calls_without_dispatch
from core.chat.usage import add_session_turn_usage
from core.chat.wire_shaping import _message_to_request_dict
from core.extensions import SessionRequestContext
from core.performance import measure, record_span
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_TOOL_CALLS,
)
from core.runs import MODEL_STEP_USAGE_EVENT, RunInterruptedError
from core.tools import model_tool_name
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import (
        ChatLoopDependencies,
        RequestState,
        _AssistantStep,
        _ModelTarget,
        _RunExecutionContext,
    )
    from core.chat.tool_dispatch import ToolDispatchContext
    from core.chat.usage import RequestContextEstimate


_LOGGER = get_logger("chat")


@dataclass(frozen=True)
class FinalAnswer:
    """Keep the finished answer and projection until any selected Steer is delivered."""

    message: ChatMessage
    messages_for_request: list[JsonObject]
    assistant_request_message: JsonObject
    estimate: RequestContextEstimate | None
    awaiting_steering: bool


class StepCommit:
    """Keep the Session write boundary and Usage accounting together across turns."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        requests: RequestBuilder,
        model_step: ModelStepBoundary,
        tool_results: ToolResultPersistence,
        context: _RunExecutionContext,
        track: str,
    ) -> None:
        self._dependencies = dependencies
        self._requests = requests
        self._model_step = model_step
        self._tool_results = tool_results
        self._context = context
        self._track = track
        self._emitted_change_stats: dict[str, object] | None = None
        run = context.run
        previous_usage = run.terminal_payload_extras.get("session_usage")
        if isinstance(previous_usage, dict):
            self._session_usage = previous_usage
        else:
            self._session_usage = context.session_snapshot.session_usage
            run.terminal_payload_extras["session_usage"] = self._session_usage

    async def commit(
        self,
        assistant_step: _AssistantStep,
        *,
        target: _ModelTarget,
        state: RequestState,
        request_iteration_number: int,
        step_started_perf: float,
        messages_for_request: list[JsonObject],
        request_estimate: RequestContextEstimate,
        tool_round: ToolRound | None,
        tool_dispatch_context: ToolDispatchContext,
        tool_iteration_limit: int | None,
    ) -> ChatMessage | FinalAnswer | None:
        """Return a final answer, an immediate stop message, or None for another attempt."""
        context = self._context
        run, session = context.run, context.session
        track, run_args = self._track, {"run_id": run.id}
        messages, tools = state.messages, state.tools
        interruption_chain = context.interruption_chain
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
            project_id=context.project_id,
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
            self._session_usage = add_session_turn_usage(
                self._session_usage, assistant_message.usage
            )
            run_usage = add_session_turn_usage(
                run.terminal_payload_extras.get("run_usage", {}), assistant_message.usage
            )
            run.terminal_payload_extras["run_usage"] = run_usage
            run.terminal_payload_extras["session_usage"] = self._session_usage
            run.emit(
                MODEL_STEP_USAGE_EVENT,
                {
                    "usage": dict(assistant_message.usage),
                    "model": assistant_message.model,
                    "message_id": assistant_message.id,
                    "session_usage": dict(self._session_usage),
                    "run_usage": run_usage,
                    "context_usage": dict(assistant_context_usage),
                    "iteration_count": run.iteration_count,
                },
                # Stop can arrive during the append. This event marks the
                # committed step for the Timeline even in that case.
                allow_after_cancel=True,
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
                    return None
                terminal_error = _terminal_outcome_error(
                    terminal_outcome,
                    has_tool_calls=False,
                )
                if terminal_error is not None:
                    raise terminal_error
                # Input selected after this check starts the next Run.
                return FinalAnswer(
                    assistant_message,
                    messages_for_request,
                    assistant_request_message,
                    assistant_context_estimate if assistant_request_messages else None,
                    awaiting_steering=bool(self._dependencies.run_manager.pending_steering(run)),
                )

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
                            f"you reached this Run's limit of {tool_iteration_limit} Tool rounds"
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
                        await persist_owner_delivery(
                            self._dependencies, context, extension_registry, binding, continuation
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

        self._emitted_change_stats = await self._tool_results.record_change_stats(
            context, self._emitted_change_stats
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
            if context.tool_progress.finalization_violations >= MAX_TOOL_FINALIZATION_VIOLATIONS:
                # The Model already received one correlated disabled-Tool
                # failure and ignored the boundary again. Complete gracefully
                # instead of creating an unbounded recovery loop.
                return assistant_message
        if finalization_request_reason is not None:
            context.tool_progress.finalization_reason = finalization_request_reason
        return None
