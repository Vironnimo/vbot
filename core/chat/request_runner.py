"""Wire-request and stream execution for one Model step of a ChatLoop."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from core.chat._boundaries import _finish_visible_boundary
from core.chat._output_speed import STREAM_TIMING_FIELD, OutputTimer
from core.chat._run_state import (
    ChatLoopDependencies,
    _AssistantStep,
)
from core.chat._step_outcomes import (
    OUTPUT_INTEGRITY_RECOVERY_NOTE,
)
from core.chat._stream_response import ToolCallSink as ToolCallSink
from core.chat._stream_response import ToolPreviewSink as ToolPreviewSink
from core.chat._stream_response import (
    _check_empty_response,
    _needs_visible_answer_recovery,
    _record_first_token,
    _StreamRestartNeeded,
    consume_stream_response,
)
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.events import (
    _emit_assistant_events,
    _exception_to_error_kind,
)
from core.chat.messages import ChatMessage, JsonObject
from core.chat.output_files import OutputFileScope
from core.chat.recovery import (
    IncompleteResponseError,
    RecoveryBudget,
)
from core.chat.streaming import (
    STREAM_CHUNK_TIMEOUT_SECONDS,
    StreamingAccumulator,
    finalize_model_response,
)
from core.chat.wire_shaping import (
    ModelFacingHistory,
    _assistant_message_from_response,
    model_facing_request,
    route_effort,
)
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    ProviderAdapter,
    session_request_context,
    terminal_outcome_from_response,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
    ProviderRouteStreamingUnsupportedError,
    ProviderTimeoutError,
)
from core.runs import (
    PROVIDER_REQUEST_STATUS_EVENT,
)
from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.retry import RetryNotice, caller_owns_retries
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._effort_epoch import EffortState
    from core.chat._request_timeline import RequestTimeline
    from core.chat._stream_draft import StreamDraft
    from core.runs import Run
    from core.usage import ChatOrigin, UsageRecorder


_LOGGER = get_logger("chat")

# A restart loses every Responses socket at once. Four 19 MB histories
# share about 13 seconds of upload at 48 Mbit/s, before compression.
_RESUME_UPLOADS = 4
_LARGE_IMAGE_UPLOAD = 4 * 1024 * 1024

_PrepareAttempt = Callable[[], Awaitable[tuple[list[JsonObject], list[JsonObject], str | None]]]


_FinishResponse = Callable[
    [ChatMessage, str | None, str, Exception | Literal["incomplete"], OutputTimer],
    Awaitable[ChatMessage],
]


def _normalize_non_streaming_step(
    normalized: JsonObject,
    *,
    model_id: str,
    response_model: str,
    public_model: str,
    message_id: str | None = None,
) -> _AssistantStep:
    """Normalize one Provider response and build its canonical Assistant step."""
    normalized = finalize_model_response(normalized)
    terminal_outcome = terminal_outcome_from_response(normalized)
    _check_empty_response(normalized, terminal_outcome)
    message = _assistant_message_from_response(
        public_model,
        normalized,
        reasoning_scope=response_model,
        message_id=message_id,
    )
    if _needs_visible_answer_recovery(
        terminal_outcome,
        content=message.content,
        reasoning=message.reasoning,
        tool_calls=message.tool_calls,
        ended_in_reasoning=False,
    ):
        _LOGGER.debug(
            "Provider ended a non-streaming response without a complete answer; "
            "requesting a continuation (model=%s)",
            model_id,
        )
        return _AssistantStep(
            message=replace(
                message,
                interrupted=True,
                interruption_cause="provider",
            ),
            terminal_outcome=None,
            recovery="continue",
            recovery_note=OUTPUT_INTEGRITY_RECOVERY_NOTE,
        )
    return _AssistantStep(
        message=message,
        terminal_outcome=terminal_outcome,
    )


class RebuildImageUploadError(ProviderError):
    """Local preflight changed the request. Keep the unsent dispatch intent."""

    def __init__(self, messages: list[JsonObject]) -> None:
        super().__init__("Rebuild the unsent image request", retryable=False)
        self.messages = messages
        self.call_id: str | None = None

    def take_call_id(self) -> str | None:
        call_id, self.call_id = self.call_id, None
        return call_id

    async def cancel_unused(self, recorder: UsageRecorder | None) -> None:
        # Steering, cancellation or a failed recount can end this step before
        # the smaller request takes ownership of the original Usage intent.
        if recorder is not None and (call_id := self.take_call_id()) is not None:
            await recorder.finish(call_id, status="cancelled")


class WireRequestRunner:
    """Sends one ChatLoop Model step over the wire and recovers its stream.

    Every request streams. Only a Provider that declares a request cannot
    stream (``ProviderStreamingUnsupportedError`` before any output) is asked
    for a completed response instead; no other path sends without streaming.

    Only the first large uploads after Auto-Resume share capacity across Runs.
    The resolved target, tools and Run travel through the arguments.
    """

    def __init__(
        self,
        *,
        dependencies: ChatLoopDependencies,
    ) -> None:
        self._dependencies = dependencies
        self._resume_uploads = asyncio.BoundedSemaphore(_RESUME_UPLOADS)

    async def _wait_for_resume_upload(self, run: Run, budget: RecoveryBudget, target: str) -> None:
        # Waiting precedes the request timer and Usage. A retry still has
        # to fit the recovery window opened by its first failure.
        deadline = budget.deadline(target)
        remaining = None if deadline is None else max(0.0, deadline - budget.clock())
        run.waiting_for_resume_upload = self._resume_uploads.locked()
        try:
            async with asyncio.timeout(remaining):
                await self._resume_uploads.acquire()
        except TimeoutError as exc:
            raise budget.exhausted() from exc
        finally:
            run.waiting_for_resume_upload = False

    async def send_assistant_request(
        self,
        agent: Any,
        adapter: Any,
        model_id: str,
        response_model: str,
        messages: list[JsonObject],
        tools: list[JsonObject],
        run: Run,
        prompt_cache_affinity_id: str,
        output_scope: OutputFileScope,
        chunk_timeout_seconds: float | None = STREAM_CHUNK_TIMEOUT_SECONDS,
        stream_draft: StreamDraft | None = None,
        *,
        finish_response: _FinishResponse,
        history: ModelFacingHistory | None = None,
        passed_only: bool,
        fast_mode: bool,
        public_model: str,
        request_context_usage: JsonObject,
        image_base64_bytes: int = 0,
        provider_id: str = "",
        connection_id: str = "",
        recovery: RecoveryBudget | None = None,
        message_id: str | None = None,
        timeline: RequestTimeline | None = None,
        on_tool_calls: ToolCallSink | None = None,
        on_tool_preview: ToolPreviewSink | None = None,
        effort: EffortState | None = None,
        shell_name: str | None = None,
        session_generation_id: str | None = None,
        chat_origin: ChatOrigin | None = None,
        session_owner_name: str | None = None,
        before_request: Callable[[], Awaitable[bool]] | None = None,
        rebuild: RebuildImageUploadError | None = None,
    ) -> _AssistantStep | None:
        """Send one Model step; its Assistant messages name ``public_model``.

        ``public_model`` is the user-facing Model string of the answering route:
        the Agent's primary Model, or the fallback candidate serving this Run.
        ``message_id`` names the Assistant turn this step builds. ``on_tool_calls``
        receives each Tool Call as soon as the stream has moved past it, in
        order; calls that arrive only with the end of the response are not
        passed. ``on_tool_preview`` receives a streaming call's completed
        top-level argument fields each time one completes. Once a call was
        passed, the stream is never replayed: a break keeps the output so far
        with exactly the passed calls (see
        :data:`TOOL_CALLS_STREAM_RECOVERY_NOTE`). ``effort`` is the Session's
        thinking effort state; without it the request uses the Agent's effort.
        ``session_generation_id`` is the Session generation the Run works in, and
        ``connection_id`` (``provider:connection``) the Connection that serves the
        request; both and the admitted Chat origin are recorded with each
        attempt's Usage. ``before_request``
        admits each physical attempt after retry waiting, before accounting or
        sending it. False returns None so Chat can rebuild a stale request without
        spending an attempt. A raised refusal still stops the step. A usable
        response goes to ``finish_response`` once, outside the Provider retry budget.
        """
        messages, effort_kwargs = route_effort(
            effort, messages, adapter=adapter, model_id=model_id, fallback=agent.thinking_effort
        )
        address = SessionAddress(run.project_id, run.agent_id, run.session_id)
        source_messages, source_tools = messages, tools
        projected_masker = None
        request_context = {
            **session_request_context(
                adapter,
                address,
                working_project_id=run.working_project_id,
                lineage_id=prompt_cache_affinity_id,
                generation_id=session_generation_id,
                kind="chat",
            ),
            **effort_kwargs,
            **adapter.fast_mode_kwargs(model_id, enabled=fast_mode),
        }
        # Sampling reaches the wire only when configured; otherwise the
        # Provider's own default applies.
        temperature = agent.temperature
        top_p = agent.top_p

        async def prepare_attempt() -> tuple[list[JsonObject], list[JsonObject], str | None]:
            nonlocal messages, tools, projected_masker
            # Recheck grants after every admission. Projecting retained history
            # and recording dispatch intent are independent, local operations.
            masker = self._dependencies.secret_masker_for(address, passed_only=passed_only)
            projection = None
            if masker is not projected_masker:
                projection = asyncio.create_task(
                    _CHAT_TRANSFORM_WORKERS.run(
                        history.project if history is not None else model_facing_request,
                        source_messages,
                        source_tools,
                        masker,
                        shell_name=shell_name,
                    )
                )
            try:
                call_id = (
                    rebuild.take_call_id() if rebuild else None
                ) or await self._start_usage_call(
                    public_model,
                    run,
                    session_generation_id,
                    connection_id,
                    chat_origin,
                    session_owner_name,
                )
            except BaseException:
                if projection is not None:
                    projection.cancel()
                    await settle_before_cancelling(
                        asyncio.gather(projection, return_exceptions=True)
                    )
                raise
            if projection is not None:
                try:
                    messages, tools = await projection
                except BaseException as exc:
                    recorder = self._dependencies.usage_recorder
                    if recorder is not None and call_id is not None:
                        await recorder.finish(
                            call_id,
                            status="cancelled"
                            if isinstance(exc, asyncio.CancelledError)
                            else "failed",
                            failure=exc,
                        )
                    raise
                projected_masker = masker
            return messages, tools, call_id

        budget = recovery if recovery is not None else RecoveryBudget()
        refusal = budget.take_stream_refusal(response_model)
        use_streaming = refusal is None and not (
            isinstance(adapter, ProviderAdapter)
            and adapter.wire.route_fact(model_id, "stream") == 1
        )
        learn_plain = refusal == "route"
        pace_upload = (
            image_base64_bytes >= _LARGE_IMAGE_UPLOAD
            and run.auto_resume_of is not None
            and run.iteration_count == 0
            and chunk_timeout_seconds is not None
            and isinstance(adapter, ProviderAdapter)
            and adapter.reports_remote_upload_acceptance(model_id)
        )
        uploading = False
        pending_wait: JsonObject | None = None

        def publish_status(status: JsonObject) -> None:
            nonlocal pending_wait
            if status["state"] == "waiting" and pace_upload and use_streaming:
                pending_wait = status
                return
            run.emit(PROVIDER_REQUEST_STATUS_EVENT, status)

        def retry_notice(notice: RetryNotice) -> None:
            if (
                not notice.waiting
                and pace_upload
                and use_streaming
                and self._resume_uploads.locked()
            ):
                # Backoff ended, but the retry is still waiting locally.
                run.emit(PROVIDER_REQUEST_STATUS_EVENT, {"state": "finished"})
            publish_status(
                {
                    "state": "retrying" if notice.waiting else "waiting",
                    "model": response_model,
                    "attempt": notice.attempt,
                    "max_attempts": notice.max_attempts,
                    "delay_seconds": notice.delay_seconds,
                    "error_kind": _exception_to_error_kind(notice.error),
                }
            )
            if notice.waiting:
                # Each attempt is DEBUG; the Run's terminal line reports the count.
                run.retry_count += 1
                _LOGGER.debug(
                    "Provider request retry scheduled (run=%s model=%s attempt=%d/%d cause=%s)",
                    run.id,
                    response_model,
                    notice.attempt,
                    notice.max_attempts,
                    type(notice.error).__name__,
                )

        # Publish the guard's projection while the Provider is working. Active
        # History reads and the live stream must describe the same request.
        run.terminal_payload_extras["context_usage"] = request_context_usage
        publish_status(
            {"state": "waiting", "model": response_model, "context_usage": request_context_usage}
        )

        async def admit() -> bool:
            nonlocal uploading, pending_wait
            if pace_upload and use_streaming:
                await self._wait_for_resume_upload(run, budget, response_model)
                uploading = True
                run.raise_if_cancelled()
                if not budget.available(response_model):
                    raise budget.exhausted() from budget.last_error
            # A Steer that arrived during the wait must reach this request.
            if before_request is not None and not await before_request():
                return False
            if pending_wait is not None:
                run.emit(PROVIDER_REQUEST_STATUS_EVENT, pending_wait)
                pending_wait = None
            return True

        def release_upload() -> None:
            nonlocal uploading
            if uploading:
                uploading = False
                self._resume_uploads.release()

        try:
            while True:
                run.raise_if_cancelled()
                if not await budget.begin(response_model, retry_notice, admit=admit):
                    if not use_streaming:
                        budget.defer_plain_request(response_model, route_wide=learn_plain)
                    return None
                reasoning = adapter.describe_reasoning_render(
                    model_id,
                    effort_kwargs["thinking_effort"],
                )
                run.thinking_effort = reasoning.effort_level
                if run.thinking_effort is None:
                    run.thinking_effort = {"off": "none", "default": "", "on": "on"}.get(
                        reasoning.kind
                    )
                try:
                    # One Chat budget covers establishment and open-stream
                    # recovery. Standalone Adapter consumers keep their retries.
                    timer = OutputTimer() if timeline is None else timeline.attempt()
                    with caller_owns_retries(
                        timer.request_sent,
                        on_packet=timer.packet_received,
                        on_payload=None if timeline is None else timeline.dispatched,
                        on_response_start=release_upload if uploading else None,
                    ):
                        if use_streaming:
                            (
                                step,
                                call_id,
                                preserve_after_cancel,
                            ) = await self._consume_stream_attempt(
                                agent,
                                adapter,
                                model_id,
                                response_model,
                                prepare_attempt,
                                run,
                                public_model=public_model,
                                timer=timer,
                                can_restart=budget.available(response_model),
                                chunk_timeout_seconds=chunk_timeout_seconds,
                                request_context=request_context,
                                stream_draft=stream_draft,
                                output_scope=output_scope,
                                temperature=temperature,
                                top_p=top_p,
                                fallback_follows=budget.patience(response_model).fallback_follows,
                                recovery_deadline=budget.deadline(response_model),
                                message_id=message_id,
                                on_tool_calls=on_tool_calls,
                                on_tool_preview=on_tool_preview,
                            )
                        else:
                            deadline = budget.deadline(response_model)
                            remaining = (
                                max(0.0, deadline - budget.clock())
                                if deadline is not None
                                else None
                            )
                            try:
                                async with asyncio.timeout(remaining):
                                    (
                                        step,
                                        call_id,
                                    ) = await self._send_non_streaming_assistant_request(
                                        agent,
                                        adapter,
                                        model_id,
                                        response_model,
                                        prepare_attempt,
                                        run,
                                        public_model=public_model,
                                        request_context=request_context,
                                        temperature=temperature,
                                        top_p=top_p,
                                        timer=timer,
                                        message_id=message_id,
                                    )
                            except TimeoutError as exc:
                                raise ProviderTimeoutError(
                                    "Model recovery time budget exhausted"
                                ) from exc
                            if learn_plain and isinstance(adapter, ProviderAdapter):
                                adapter.wire.remember_route(model_id, "stream")
                            preserve_after_cancel = False
                except RebuildImageUploadError:
                    budget.release_unsent(response_model)
                    if not use_streaming:
                        budget.defer_plain_request(response_model, route_wide=learn_plain)
                    raise
                except _StreamRestartNeeded as restart:
                    if restart.non_streaming:
                        learn_plain = isinstance(
                            restart.cause, ProviderRouteStreamingUnsupportedError
                        )
                        use_streaming = False
                    else:
                        budget.failed(restart.cause, response_model)
                    continue
                except (ProviderError, NetworkError) as exc:
                    if getattr(exc, "retryable", False):
                        budget.failed(exc, response_model)
                    if (
                        (not use_streaming or isinstance(exc, IncompleteResponseError))
                        and getattr(exc, "retryable", False)
                        and budget.available(response_model)
                    ):
                        continue
                    if isinstance(exc, NetworkError):
                        raise budget.exhausted() from exc
                    raise
                finally:
                    # No response start on a failed attempt. Release before backoff.
                    release_upload()
                status = (
                    "cancelled"
                    if use_streaming and run.cancel_requested
                    else "failed"
                    if step.message.interrupted or step.failure or step.recovery_error
                    else "completed"
                )
                if status != "completed" or step.terminal_outcome not in ("stop", "tool_calls"):
                    usage = dict(step.message.usage or {})
                    usage.pop(STREAM_TIMING_FIELD, None)
                    step = replace(step, message=replace(step.message, usage=usage))
                message = await _finish_visible_boundary(
                    finish_response(
                        step.message,
                        call_id,
                        status,
                        step.failure or step.recovery_error or "incomplete",
                        timer,
                    ),
                    run,
                    preserve_after_cancel,
                )
                step = replace(step, message=message)
                if not use_streaming:
                    _emit_assistant_events(run, message)
                if (
                    step.recovery == "continue"
                    or step.terminal_outcome == TERMINAL_OUTCOME_OUTPUT_TRUNCATED
                ):
                    # A stream break carries its real error (including Retry-After)
                    # separately from a fatal error to raise after persistence.
                    budget.failed(step.recovery_error or IncompleteResponseError(), response_model)
                elif not step.message.interrupted:
                    # A complete response ends this Model step. The next request
                    # starts a new step without its attempts, deadline or backoff.
                    budget.complete(response_model)
                return step
        finally:
            # Admission can end before the attempt (Steer, refusal or cancellation).
            release_upload()
            run.emit(PROVIDER_REQUEST_STATUS_EVENT, {"state": "finished"})

    async def _send_non_streaming_assistant_request(
        self,
        agent: Any,
        adapter: Any,
        model_id: str,
        response_model: str,
        prepare_attempt: _PrepareAttempt,
        run: Run,
        *,
        public_model: str,
        request_context: dict[str, Any],
        temperature: float | None,
        top_p: float | None,
        message_id: str | None,
        timer: OutputTimer,
    ) -> tuple[_AssistantStep, str | None]:
        """Ask for a completed response: only after the Provider refused to stream."""
        send_started = time.perf_counter()
        recorder = self._dependencies.usage_recorder
        messages, tools, call_id = await prepare_attempt()
        normalized: JsonObject | None = None
        try:
            if isinstance(adapter, ProviderAdapter):
                adapter.ensure_available()
            timer.request_sent()
            response = await adapter.send(
                messages,
                model_id=model_id,
                temperature=temperature,
                top_p=top_p,
                tools=tools,
                **request_context,
            )
            timer.finish()
            # Without streaming, the first output arrives with the whole response.
            _record_first_token(run, send_started, response_model)
            # A buffered response may arrive while the Adapter handles Stop.
            # Extract its Usage but never accept the late answer or Tool Calls.
            normalized = await _finish_visible_boundary(
                _CHAT_TRANSFORM_WORKERS.run(
                    adapter.normalize_response, response, model_id=model_id
                ),
                run,
                True,
            )
            run.raise_if_cancelled()
            step = await _CHAT_TRANSFORM_WORKERS.run(
                _normalize_non_streaming_step,
                normalized,
                model_id=model_id,
                response_model=response_model,
                public_model=public_model,
                message_id=message_id,
            )
        except RebuildImageUploadError as rebuild:
            rebuild.call_id = call_id
            raise
        except BaseException as exc:
            if recorder is not None and call_id is not None:
                usage = normalized.get("usage") if normalized is not None else None
                if usage is None and isinstance(exc, ProviderError | NetworkError):
                    usage = exc.failure_usage
                await recorder.finish(
                    call_id,
                    usage,
                    status="cancelled"
                    if run.cancel_requested or isinstance(exc, asyncio.CancelledError)
                    else "failed",
                    failure=exc,
                )
            if isinstance(exc, Exception):
                run.raise_if_cancelled()
            raise
        marks = timer.marks() or {}
        if "window_ms" in marks:
            marks["first_token_ms"] = marks["window_ms"]
            if step.message.content or step.message.tool_calls:
                marks["first_answer_ms"] = marks["window_ms"]
        step = replace(
            step,
            message=replace(
                step.message,
                thinking_effort=run.thinking_effort,
                usage={**(step.message.usage or {}), STREAM_TIMING_FIELD: marks},
            ),
        )
        return step, call_id

    async def _start_usage_call(
        self,
        public_model: str,
        run: Run,
        session_generation_id: str | None,
        connection_id: str,
        chat_origin: ChatOrigin | None,
        session_owner_name: str | None,
    ) -> str | None:
        recorder = self._dependencies.usage_recorder
        if recorder is None:
            return None
        return await recorder.start(
            model=public_model,
            kind="chat",
            agent_id=run.agent_id,
            session_id=run.session_id,
            project_id=run.project_id,
            run_id=run.id,
            owner_name=run.execution_owner.extension if run.execution_owner is not None else None,
            group_id=run.execution_owner.group_id if run.execution_owner is not None else None,
            session_generation_id=session_generation_id,
            connection_id=connection_id or None,
            chat_origin=chat_origin,
            session_owner_name=session_owner_name,
        )

    async def _consume_stream_attempt(
        self,
        agent: Any,
        adapter: Any,
        model_id: str,
        response_model: str,
        prepare_attempt: _PrepareAttempt,
        run: Run,
        *,
        public_model: str,
        can_restart: bool,
        output_scope: OutputFileScope,
        chunk_timeout_seconds: float | None = STREAM_CHUNK_TIMEOUT_SECONDS,
        request_context: dict[str, Any] | None = None,
        stream_draft: StreamDraft | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        fallback_follows: bool = False,
        recovery_deadline: float | None = None,
        message_id: str | None = None,
        on_tool_calls: ToolCallSink | None = None,
        on_tool_preview: ToolPreviewSink | None = None,
        timer: OutputTimer,
    ) -> tuple[_AssistantStep, str | None, bool]:
        accumulator = StreamingAccumulator(timer)
        recorder = self._dependencies.usage_recorder
        messages, tools, call_id = await prepare_attempt()
        try:
            step = await consume_stream_response(
                agent,
                adapter,
                model_id,
                response_model,
                messages,
                tools,
                run,
                accumulator,
                public_model=public_model,
                can_restart=can_restart,
                output_scope=output_scope,
                chunk_timeout_seconds=chunk_timeout_seconds,
                request_context=request_context,
                stream_draft=stream_draft,
                temperature=temperature,
                top_p=top_p,
                fallback_follows=fallback_follows,
                recovery_deadline=recovery_deadline,
                message_id=message_id,
                on_tool_calls=on_tool_calls,
                on_tool_preview=on_tool_preview,
            )
        except RebuildImageUploadError as rebuild:
            rebuild.call_id = call_id
            raise
        except BaseException as exc:
            if recorder is not None and call_id is not None:
                await recorder.finish(
                    call_id,
                    accumulator.usage,
                    status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                    failure=exc,
                )
            if stream_draft is not None and isinstance(exc, Exception):
                # The attempt left no Assistant entry: a restart or fallback
                # replaces its output, and a failure ends the Run without it.
                await stream_draft.discard()
            raise
        # Started Tool Calls and readable output may already be visible. Their
        # accounting and Assistant turn must survive a concurrent Run cancellation.
        preserve_after_cancel = (
            step.message.interrupted
            or accumulator.has_taken_tool_calls
            or (
                not step.message.tool_calls and bool(step.message.content or step.message.reasoning)
            )
        )
        return step, call_id, preserve_after_cancel
