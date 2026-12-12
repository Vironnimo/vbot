"""Run-event projection and chat failure persistence."""

from __future__ import annotations

import inspect
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from core.chat.errors import ChatError, ToolIterationLimitError
from core.chat.messages import (
    ERROR_KIND_AUTH,
    ERROR_KIND_CONFIG,
    ERROR_KIND_NETWORK,
    ERROR_KIND_PROVIDER_ERROR,
    ERROR_KIND_PROVIDER_FATAL,
    ERROR_KIND_PROVIDER_OVERLOAD,
    ERROR_KIND_RATE_LIMIT,
    ERROR_KIND_TIMEOUT,
    ERROR_KIND_TOOL_ITERATIONS,
    ChatMessage,
    JsonObject,
    _format_timestamp,
)
from core.chat.streaming import (
    StreamingChunkTimeoutError,
    StreamingDeltaError,
)
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    ERROR_MESSAGE_PERSISTED_EVENT,
    GOAL_EVENT_RECORDED_EVENT,
    REASONING_EVENT,
    SUBAGENT_MESSAGE_RECORDED_EVENT,
    WIDGET_STATE_RECORDED_EVENT,
    Run,
)
from core.sessions import ChatSession
from core.utils.errors import ConfigError, ProviderError, VBotError


async def _close_adapter(adapter: Any) -> None:
    close_method = getattr(adapter, "aclose", None)
    if not callable(close_method):
        return
    result = close_method()
    if inspect.isawaitable(result):
        await result


def _emit_assistant_events(run: Run, message: ChatMessage) -> None:
    delivery = run.last_sequence + 1
    if message.reasoning:
        _emit_message_event(run, REASONING_EVENT, message, delivery=delivery)
    if message.content:
        _emit_message_event(run, ASSISTANT_OUTPUT_EVENT, message, delivery=delivery)


def _emit_streaming_assistant_events(
    run: Run, message: ChatMessage, *, allow_after_cancel: bool = False
) -> None:
    # ``allow_after_cancel`` finalizes readable text the user already saw
    # streaming, whether it was interrupted or logically complete before Stop.
    delivery = run.last_sequence + 1
    if message.reasoning:
        _emit_message_event(
            run,
            REASONING_EVENT,
            message,
            delivery=delivery,
            allow_after_cancel=allow_after_cancel,
        )
    _emit_message_event(
        run,
        ASSISTANT_OUTPUT_EVENT,
        message,
        delivery=delivery,
        allow_after_cancel=allow_after_cancel,
    )


def _emit_message_event(
    run: Run,
    event_type: str,
    message: ChatMessage,
    *,
    delivery: int | None = None,
    allow_after_cancel: bool = False,
) -> None:
    run.emit(
        event_type,
        {
            "message": _visible_message_payload(message),
            "message_sequence": delivery or run.last_sequence + 1,
        },
        allow_after_cancel=allow_after_cancel,
    )


def _emit_display_records(run: Run, messages: Sequence[ChatMessage]) -> None:
    """Announce the goal changes, Sub-Agent messages and widget states notes record."""
    for message in messages:
        if message.role != "note":
            continue
        if message.goal_event is not None:
            run.emit(
                GOAL_EVENT_RECORDED_EVENT,
                {
                    "id": message.id,
                    "timestamp": message.timestamp,
                    **message.goal_event.to_dict(),
                },
                allow_after_cancel=True,
            )
        if message.subagent_messages:
            run.emit(
                SUBAGENT_MESSAGE_RECORDED_EVENT,
                {
                    "id": message.id,
                    "timestamp": message.timestamp,
                    "messages": [entry.to_dict() for entry in message.subagent_messages],
                },
                allow_after_cancel=True,
            )
        if message.widget_states:
            run.emit(
                WIDGET_STATE_RECORDED_EVENT,
                {
                    "id": message.id,
                    "timestamp": message.timestamp,
                    "widgets": [entry.to_dict() for entry in message.widget_states],
                },
                allow_after_cancel=True,
            )


def _visible_message_payload(message: ChatMessage) -> JsonObject:
    data = message.to_dict()
    data.pop("reasoning_meta", None)
    data.pop("subagent_reply_target", None)
    data.pop("reasoning_scope", None)
    return data


def _emit_tool_context_event(run: Run, event_type: str, payload: JsonObject) -> None:
    run.emit(event_type, payload)


def _exception_to_error_kind(exc: Exception) -> str:
    if isinstance(exc, ProviderError) and exc.public_error_kind is not None:
        return exc.public_error_kind
    if isinstance(exc, ProviderRateLimitError):
        return ERROR_KIND_RATE_LIMIT
    if isinstance(exc, ProviderTimeoutError):
        return ERROR_KIND_TIMEOUT
    if isinstance(exc, StreamingChunkTimeoutError):
        return ERROR_KIND_TIMEOUT
    if isinstance(exc, StreamingDeltaError):
        return ERROR_KIND_PROVIDER_ERROR
    if isinstance(exc, NetworkError):
        return ERROR_KIND_NETWORK
    if isinstance(exc, ProviderAuthError):
        return ERROR_KIND_AUTH
    if isinstance(exc, ProviderError):
        if exc.retryable:
            return ERROR_KIND_PROVIDER_OVERLOAD
        return ERROR_KIND_PROVIDER_FATAL
    if isinstance(exc, ToolIterationLimitError):
        return ERROR_KIND_TOOL_ITERATIONS
    if isinstance(exc, (ChatError, ConfigError, VBotError)):
        return ERROR_KIND_CONFIG
    return ERROR_KIND_PROVIDER_ERROR


async def _persist_run_error(run: Run, session: ChatSession, exc: Exception) -> None:
    # Persists the user-visible error message only. The failure itself is logged
    # centrally by Run.mark_failed once the re-raised exception reaches the run
    # executor, so logging here would duplicate that entry.
    if run.terminal_payload_extras.get("error_message_id"):
        return
    expected = isinstance(exc, VBotError)
    kind = _exception_to_error_kind(exc) if expected else "internal_error"
    content = (
        str(exc)
        if expected
        else "An internal error stopped this Run. Check the application logs for details."
    )
    error_message = ChatMessage.error(error_kind=kind, content=content)
    await session.append_async(error_message)
    run.terminal_payload_extras["error_message_id"] = error_message.id
    _emit_message_event(run, ERROR_MESSAGE_PERSISTED_EVENT, error_message)


def _timing_payload(
    run: Run, call_id: str, started_at: datetime, started_perf: float
) -> JsonObject:
    completed_at = datetime.now(UTC)
    duration_ms = max(0, round((time.perf_counter() - started_perf) * 1000))
    timing: JsonObject = {
        "started_at": _format_timestamp(started_at),
        "completed_at": _format_timestamp(completed_at),
        "duration_ms": duration_ms,
    }
    # Keep a streamed Tool's first appearance across reloads. The timeline
    # already resolves provisional ids, retries and later uses of the same id.
    # The Tool's own clock always starts at dispatch.
    if run.timeline and (first_seen := run.timeline.tool_first_seen_at(call_id)):
        visible_at = datetime.fromisoformat(first_seen)
        if visible_at <= started_at:
            timing["preview_started_at"] = _format_timestamp(visible_at)
    return timing
