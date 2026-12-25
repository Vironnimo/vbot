"""Compaction Model invocation, acceptance, and durable usage boundary."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.chat.messages import usage_token_is_estimated
from core.chat.streaming import (
    STREAM_PROGRESS_TIMEOUT_SECONDS,
    StreamingAccumulator,
    StreamRecoveryAction,
    decide_stream_recovery,
    iter_with_chunk_timeout,
    stream_stall_timeout,
)
from core.chat.wire_shaping import system_reminder_request_message
from core.compaction._estimates import _model_request_input_budget, _ModelRequestInput
from core.compaction._overflow import (
    OVERFLOW_TARGET_RATIO,
    OVERFLOW_TOOL_CHARACTERS,
    OverflowProjection,
    smaller_compaction_request,
)
from core.compaction._workers import COMPACTION_WORKERS
from core.compaction.errors import CompactionIncompleteError, CompactionLimitError
from core.providers.adapter import (
    TERMINAL_OUTCOME_STOP,
    ProviderAdapter,
    estimate_wire_request_input_tokens,
    message_has_image_input,
    request_input_budget,
    terminal_outcome_from_response,
)
from core.providers.errors import (
    ProviderContextOverflowError,
    ProviderRouteStreamingUnsupportedError,
    ProviderStreamingUnsupportedError,
)
from core.providers.providers import RequestInput
from core.usage import last_request_usage
from core.utils.logging import get_logger
from core.utils.retry import compute_retry_delay

if TYPE_CHECKING:
    from core.sessions import SessionAddress
    from core.usage import UsageRecorder

_LOGGER = get_logger("compaction")

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep

# A retryable Provider failure, such as a stream cut short by a dropped
# connection, gets one more attempt; recovery beyond it belongs to the caller.
MODEL_REQUEST_ATTEMPTS = 2
MODEL_REQUEST_TIMEOUT_SECONDS = 7 * 60
MAX_SUMMARY_CHARACTERS = 100_000
_TIME_LIMIT_MESSAGE = "Compaction exceeded its 7-minute time limit. No checkpoint was saved."
# Reasons for each sentence: compaction/agent-facing-text.md.
EMPTY_SUMMARY_RETRY_NOTE = (
    "Your previous response contained no text. "
    "Write the checkpoint text now as plain text without calling Tools."
)


def _has_text_content(response: Mapping[str, Any]) -> bool:
    content = response.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(text, str) and bool(text.strip())
            for item in content
            if isinstance(item, (str, dict))
            for text in (item if isinstance(item, str) else item.get("text"),)
        )
    return False


async def _send_streaming_model_request(
    adapter: Any,
    messages: list[dict[str, Any]],
    request_options: dict[str, Any],
    *,
    deadline: float | None = None,
    refresh_projection: Callable[[], tuple[list[dict[str, Any]], list[dict[str, Any]]] | None]
    | None = None,
    usage_recorder: UsageRecorder | None = None,
    model_reference: str | None = None,
    input_estimate: int | None = None,
    estimate_factor: float = 1.0,
    session_address: SessionAddress | None = None,
    run_id: str | None = None,
    owner_name: str | None = None,
    group_id: str | None = None,
) -> dict[str, Any]:
    """Consume one canonical stream, accepting only a completed text response.

    ``messages`` and ``request_options["tools"]`` are already the Model-facing
    projection (``core.chat.wire_shaping.model_facing_request``).

    Some providers (observed on OpenRouter's stealth tier) reject large
    non-streaming completions outright while streaming the same payload fine,
    so Compaction always streams. Adapter deltas are already normalized and must
    never be passed back through a raw-wire response parser.

    A retryable Provider failure is retried in place once after the shared
    backoff. Confirmed Context rejection permits at most three smaller views,
    reducing Tool observations before dropping older complete exchanges.
    Acceptance failures and cancellation are never retried. Every
    attempt records its own Usage. One absolute deadline covers all attempts
    and their backoff, even while the Model keeps producing deltas.

    ``input_estimate`` is the uncorrected selected-wire estimate of exactly
    ``messages`` and their Tools. Every image-free attempt whose Provider measures its
    input, whatever its outcome, teaches it with that measurement to the input
    estimate calibration of ``model_reference``.
    """
    model = model_reference or str(request_options.get("model_id") or "unknown")
    model_id = str(request_options.get("model_id") or model)
    plain = bool(
        isinstance(adapter, ProviderAdapter) and adapter.wire.route_fact(model_id, "stream") == 1
    )
    remember_plain = False
    original_messages = messages
    original_estimate = input_estimate
    recovery_budget: RequestInput | None = None
    reduction = 0
    omitted_exchanges = 0
    overflow_error: ProviderContextOverflowError | None = None
    retry_note: dict[str, Any] | None = None

    def with_retry_note(request: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [*request, retry_note] if retry_note is not None else request

    def reduce_request(
        characters: int, omit_old_exchanges: bool
    ) -> tuple[OverflowProjection, _ModelRequestInput, bool]:
        def estimate(request: Sequence[dict[str, Any]]) -> int:
            return estimate_wire_request_input_tokens(
                adapter,
                request,
                model_id=model_id,
                tools=request_options.get("tools"),
            )

        initial = (
            original_estimate if original_estimate is not None else estimate(original_messages)
        )
        capacity = _reported_input_capacity(adapter, model_id, request_options)
        target = round(initial * OVERFLOW_TARGET_RATIO)

        def within_target(request: Sequence[dict[str, Any]]) -> bool:
            tokens = estimate([*request, retry_note] if retry_note is not None else request)
            return tokens <= target and (
                capacity is None or round(tokens * estimate_factor) <= capacity
            )

        projected = smaller_compaction_request(
            original_messages,
            tool_characters=characters,
            omit_old_exchanges=omit_old_exchanges,
            within_target=within_target,
        )
        projected = replace(projected, messages=with_retry_note(projected.messages))
        counted = _model_request_input_budget(
            adapter,
            model_id,
            projected.messages,
            request_options.get("tools"),
            factor=estimate_factor,
        )
        return (
            projected,
            counted,
            capacity is None or counted.budget.tokens <= capacity,
        )

    budget = (
        asyncio.timeout_at(deadline)
        if deadline is not None
        else asyncio.timeout(MODEL_REQUEST_TIMEOUT_SECONDS)
    )
    try:
        async with budget:
            transient_retries = 0
            while True:
                _check_request_active(budget)
                if refresh_projection is not None:
                    fresh = await COMPACTION_WORKERS.run(refresh_projection)
                    if fresh is not None:
                        original_messages, fresh_tools = fresh
                        if "tools" in request_options:
                            request_options = {**request_options, "tools": fresh_tools}
                        counted = await COMPACTION_WORKERS.run(
                            _model_request_input_budget,
                            adapter,
                            model_id,
                            original_messages,
                            request_options.get("tools"),
                            factor=estimate_factor,
                        )
                        original_estimate = counted.estimated
                        messages = original_messages
                        if reduction:
                            # Fresh visibility can make the selected view too
                            # large again. Fit the new projection before sending.
                            while True:
                                projected, counted, fits = await COMPACTION_WORKERS.run(
                                    reduce_request,
                                    OVERFLOW_TOOL_CHARACTERS[reduction - 1],
                                    reduction == len(OVERFLOW_TOOL_CHARACTERS),
                                )
                                if fits:
                                    break
                                if reduction == len(OVERFLOW_TOOL_CHARACTERS):
                                    assert overflow_error is not None
                                    raise overflow_error
                                reduction += 1
                            messages = projected.messages
                            omitted_exchanges = projected.omitted_exchanges
                        elif retry_note is not None:
                            messages = with_retry_note(messages)
                            counted = await COMPACTION_WORKERS.run(
                                _model_request_input_budget,
                                adapter,
                                model_id,
                                messages,
                                request_options.get("tools"),
                                factor=estimate_factor,
                            )
                        input_estimate, recovery_budget = counted.estimated, counted.budget
                try:
                    scope = (
                        request_input_budget(model_id, recovery_budget)
                        if recovery_budget is not None
                        else nullcontext()
                    )
                    with scope:
                        response = await _stream_attempt(
                            adapter,
                            messages,
                            request_options,
                            budget=budget,
                            plain=plain,
                            model=model,
                            usage_recorder=usage_recorder,
                            calibration=(
                                (model_reference, input_estimate)
                                if model_reference is not None and input_estimate is not None
                                else None
                            ),
                            session_address=session_address,
                            run_id=run_id,
                            owner_name=owner_name,
                            group_id=group_id,
                        )
                    _check_request_active(budget)
                    if not _has_text_content(response) and retry_note is None:
                        retry_note = system_reminder_request_message(EMPTY_SUMMARY_RETRY_NOTE)
                        messages = with_retry_note(messages)
                        counted = await COMPACTION_WORKERS.run(
                            _model_request_input_budget,
                            adapter,
                            model_id,
                            messages,
                            request_options.get("tools"),
                            factor=estimate_factor,
                        )
                        input_estimate, recovery_budget = counted.estimated, counted.budget
                        continue
                    if remember_plain and isinstance(adapter, ProviderAdapter):
                        adapter.wire.remember_route(model_id, "stream")
                    if omitted_exchanges:
                        response["_compaction_omitted_exchanges"] = omitted_exchanges
                    return response
                except ProviderStreamingUnsupportedError as error:
                    if plain:
                        raise
                    plain = True
                    remember_plain = isinstance(error, ProviderRouteStreamingUnsupportedError)
                except ProviderContextOverflowError as error:
                    overflow_error = error
                    while reduction < len(OVERFLOW_TOOL_CHARACTERS):
                        characters = OVERFLOW_TOOL_CHARACTERS[reduction]
                        reduction += 1
                        projected, counted, fits = await COMPACTION_WORKERS.run(
                            reduce_request,
                            characters,
                            reduction == len(OVERFLOW_TOOL_CHARACTERS),
                        )
                        previous_estimate = input_estimate
                        if previous_estimate is None:
                            previous_estimate = await COMPACTION_WORKERS.run(
                                estimate_wire_request_input_tokens,
                                adapter,
                                messages,
                                model_id=model_id,
                                tools=request_options.get("tools"),
                            )
                        if (
                            fits
                            and projected.messages != messages
                            and counted.estimated < previous_estimate
                        ):
                            messages = projected.messages
                            input_estimate = counted.estimated
                            recovery_budget = counted.budget
                            omitted_exchanges = projected.omitted_exchanges
                            break
                    else:
                        raise
                except Exception as error:
                    if transient_retries >= MODEL_REQUEST_ATTEMPTS - 1 or not getattr(
                        error, "retryable", False
                    ):
                        raise
                    transient_retries += 1
                    hint = getattr(error, "retry_after", None)
                    delay, _ = compute_retry_delay(
                        transient_retries - 1,
                        retry_after=hint if isinstance(hint, (int, float)) else None,
                    )
                    _LOGGER.debug(
                        "Compaction Model request failed; retrying once in %.2fs "
                        "(run=%s session=%s model=%s cause=%s: %s)",
                        delay,
                        run_id,
                        session_address.session_id if session_address is not None else None,
                        model,
                        type(error).__name__,
                        error,
                    )
                    await _sleep(delay)
    except TimeoutError as error:
        if not budget.expired():
            raise
        raise CompactionLimitError(_TIME_LIMIT_MESSAGE) from error


def _reported_input_capacity(adapter: Any, model_id: str, options: dict[str, Any]) -> int | None:
    """Input room reported by the Provider, after reserving the original output allowance."""
    input_limit = getattr(adapter, "input_token_limit", None)
    reported_limit = input_limit(model_id) if callable(input_limit) else None
    limit = reported_limit if isinstance(reported_limit, int) and reported_limit > 0 else None
    reported = (
        adapter.admission_context_window
        if isinstance(adapter, ProviderAdapter)
        else getattr(adapter, "reported_context_window", None)
    )
    window = reported(model_id) if callable(reported) else None
    if not isinstance(window, int) or window <= 0:
        return limit
    minimum = getattr(adapter, "minimum_output_tokens", None)
    reserve = (
        minimum(model_id, options.get("thinking_effort"), explicit_limit=options.get("max_tokens"))
        if callable(minimum)
        else 0
    )
    window_limit = window - max(1, reserve)
    return window_limit if limit is None else min(limit, window_limit)


async def _completed_summary(
    adapter: Any, messages: list[dict[str, Any]], options: dict[str, Any]
) -> AsyncGenerator[dict[str, Any]]:
    raw = await adapter.send(messages, **options)
    # The accumulator finalizes text once, just as on the streaming path.
    # Splitting here too can discard summary text before a literal closing tag.
    response = adapter.normalize_response(raw, model_id=options["model_id"])
    if usage := response.get("usage"):
        yield {"type": "usage", **usage}
    if response.get("tool_calls"):
        raise CompactionIncompleteError("Summary requested Tools instead of completing its summary")
    if reasoning := response.get("reasoning"):
        yield {"type": "reasoning_delta", "text": reasoning}
    if content := response.get("content"):
        yield {"type": "content_delta", "text": content}
    yield {"type": "finish", "reason": terminal_outcome_from_response(response)}


async def _stream_attempt(
    adapter: Any,
    messages: list[dict[str, Any]],
    request_options: dict[str, Any],
    *,
    budget: asyncio.Timeout,
    plain: bool,
    model: str,
    usage_recorder: UsageRecorder | None,
    calibration: tuple[str, int] | None,
    session_address: SessionAddress | None,
    run_id: str | None,
    owner_name: str | None,
    group_id: str | None,
) -> dict[str, Any]:
    """Run one stream attempt and record its Usage, whatever its outcome.

    *calibration* is the request's Model reference and uncorrected input
    estimate; a measured input teaches it to the input estimate calibration.
    """
    accumulator = StreamingAccumulator()
    call_id = (
        await usage_recorder.start(
            model=model,
            kind="compaction",
            agent_id=session_address.agent_id if session_address is not None else None,
            session_id=session_address.session_id if session_address is not None else None,
            project_id=session_address.project_id if session_address is not None else None,
            run_id=run_id,
            owner_name=owner_name,
            group_id=group_id,
        )
        if usage_recorder is not None
        else None
    )
    try:
        # Close the Provider iterator before recording failure or cancellation;
        # an output limit can stop consumption between two stream reads.
        source = (
            _completed_summary(adapter, messages, request_options)
            if plain
            else adapter.stream(messages, **request_options)
        )
        chunk_timeout_seconds = stream_stall_timeout(adapter)
        try:
            stream_failed = False
            try:
                summary_characters = 0
                model_output = False
                async for delta in iter_with_chunk_timeout(
                    source,
                    timeout_seconds=chunk_timeout_seconds,
                    progress_timeout_seconds=(
                        STREAM_PROGRESS_TIMEOUT_SECONDS
                        if chunk_timeout_seconds is not None
                        else None
                    ),
                ):
                    kind = delta.get("type")
                    if kind == "usage":
                        # Even a late response can report billable work.
                        accumulator.add_delta(delta)
                    _check_request_active(budget)
                    if kind in ("heartbeat", "usage"):
                        continue
                    model_output = True
                    if kind == "content_delta" and isinstance(delta.get("text"), str):
                        summary_characters += len(delta["text"])
                        if summary_characters > MAX_SUMMARY_CHARACTERS:
                            raise CompactionLimitError(
                                f"Compaction exceeded its {MAX_SUMMARY_CHARACTERS:,}-character "
                                "summary limit. No checkpoint was saved."
                            )
                    accumulator.add_delta(delta)
            except BaseException:
                stream_failed = True
                raise
            finally:
                if close := getattr(source, "aclose", None):
                    try:
                        await close()
                    except Exception as error:
                        if not stream_failed:
                            raise
                        # Cleanup must not turn a limit or cancellation into a
                        # retryable Provider error and start another request.
                        _LOGGER.warning(
                            "Compaction stream cleanup failed while aborting "
                            "(run=%s model=%s cause=%s)",
                            run_id,
                            model,
                            type(error).__name__,
                        )
        except ProviderStreamingUnsupportedError as error:
            _check_request_active(budget)
            if model_output:
                raise CompactionIncompleteError(
                    "Summary stream failed after Model output"
                ) from error
            raise
        except Exception as error:
            _check_request_active(budget)
            if (
                decide_stream_recovery(
                    error,
                    can_restart=False,
                    has_partial_content=bool(accumulator.partial_content),
                    finish_received=accumulator.finish_reason is not None,
                )
                is not StreamRecoveryAction.ACCEPT_COMPLETE
            ):
                raise
            # The normalized finish is authoritative even when transport
            # teardown fails; the summary and deadline checks still apply.
        _check_request_active(budget)
        if accumulator.finish_reason != TERMINAL_OUTCOME_STOP:
            raise CompactionIncompleteError(
                "Summary stream did not complete successfully "
                f"(outcome={accumulator.finish_reason or 'missing'})"
            )
        if accumulator.has_partial_tool_call:
            raise CompactionIncompleteError(
                "Summary stream requested Tools instead of completing its summary"
            )
        response = accumulator.finalize_assistant_fields().to_response_dict()
    except BaseException as exc:
        if usage_recorder is not None and call_id is not None:
            await usage_recorder.finish(
                call_id,
                accumulator.usage,
                status=(
                    "cancelled"
                    if isinstance(exc, asyncio.CancelledError) and not budget.expired()
                    else "failed"
                ),
                # The expired time budget cancels a request still in progress.
                failure="limit" if budget.expired() else exc,
            )
            await _learn_input_estimate(usage_recorder, calibration, accumulator.usage, messages)
        raise
    if usage_recorder is not None and call_id is not None:
        response["usage"] = await usage_recorder.finish(call_id, accumulator.usage)
        await _learn_input_estimate(usage_recorder, calibration, accumulator.usage, messages)
    return response


async def _learn_input_estimate(
    usage_recorder: UsageRecorder,
    calibration: tuple[str, int] | None,
    usage: Mapping[str, Any] | None,
    messages: list[dict[str, Any]],
) -> None:
    """Teach the calibration one attempt's measured input; estimated input never teaches.

    The recorder ignores unusable samples (``is_usable_sample``).
    """
    if calibration is None or usage is None:
        return
    request_usage = last_request_usage(usage)
    if usage_token_is_estimated(request_usage, "input_tokens"):
        return
    measured = request_usage.get("input_tokens")
    if not isinstance(measured, int) or isinstance(measured, bool):
        return
    model_reference, estimated = calibration

    def record() -> None:
        if not any(map(message_has_image_input, messages)):
            usage_recorder.record_input_estimate(
                model_reference, measured=measured, estimated=estimated
            )

    await COMPACTION_WORKERS.run(record)


def _check_request_active(budget: asyncio.Timeout) -> None:
    """Reject late output or retries even if the Adapter suppressed cancellation."""
    # A buffered stream can reach the deadline without yielding to its timer.
    deadline = budget.when()
    if budget.expired() or (deadline is not None and asyncio.get_running_loop().time() >= deadline):
        raise CompactionLimitError(_TIME_LIMIT_MESSAGE)
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
