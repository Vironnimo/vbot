"""Provider-agnostic helpers for chat streaming accumulation."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from io import StringIO
from typing import Any, Literal

from core.chat._output_speed import (
    REPORTED_DURATION_FIELD,
    REPORTED_SPEED_FIELD,
    OutputTimer,
    reported_speed,
)
from core.chat._stream_repetition import StreamRepetitionGuard, before_repetition
from core.chat._tool_argument_preview import ToolArgumentPreview
from core.chat.messages import USAGE_OUTPUT_TOKENS_ESTIMATED_FIELD
from core.providers.adapter import (
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TOOL_CALL_REJECTION_FIELD,
    ProviderAdapter,
    TerminalOutcome,
    normalize_tool_call_candidates,
    terminal_outcome_from_response,
)
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderPartialResponseError,
    ProviderRateLimitError,
    ProviderRouteStreamingUnsupportedError,
    ProviderStreamingUnsupportedError,
    ProviderTimeoutError,
    ProviderUsageLimitError,
)
from core.providers.reasoning import (
    hidden_reasoning_meta_count,
    merge_reasoning_meta,
    split_inline_reasoning,
)
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    REASONING_DELTA_EVENT,
    TOOL_CALL_DELTA_EVENT,
    RunInterruptedError,
)
from core.tools import registry_tool_name
from core.usage import normalize_request_usage
from core.utils.errors import ProviderError, VBotError
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp

JsonObject = dict[str, Any]

_LOGGER = get_logger("chat")

STREAM_CHUNK_TIMEOUT_SECONDS = 180.0
STREAM_PROGRESS_TIMEOUT_SECONDS = 900.0
STREAM_EVENT_EMIT_INTERVAL_SECONDS = 0.04
# A broken Model can stream almost empty opaque Reasoning items without end:
# 5,594 in one response were observed on 2026-12-23, while 16,135 other stored
# responses carried at most 17. This many already reserve about 131k tokens.
MAX_REASONING_ITEMS = 256


class StreamingError(VBotError):
    """Base error for provider-agnostic streaming helpers."""


class StreamingDeltaError(StreamingError):
    """Raised when an adapter yields an invalid normalized streaming delta."""

    failure_class = "provider"


class StreamingRepetitionError(StreamingDeltaError):
    """Generation looped in one channel; the looping output was removed."""

    def __init__(self, channel: Literal["content", "reasoning"]) -> None:
        super().__init__(
            "The Model response was stopped after excessive repetition; "
            "the repeated output was omitted."
        )
        self.channel = channel


class StreamingChunkTimeoutError(StreamingError):
    """Raised when a provider stream stalls between chunks."""

    failure_class = "timeout"


class StreamingProgressTimeoutError(StreamingError):
    """Raised when heartbeats continue but the Model produces no delta."""

    failure_class = "timeout"


class StreamBrokenAfterToolCallsError(StreamingError):
    """A stream broke after some of its Tool Calls were handed out to run.

    ``response`` holds the output that arrived, with exactly the handed-out
    Tool Calls; a replay would run them twice, so the caller continues from it.
    """

    def __init__(self, cause: Exception, response: JsonObject) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.response = response


class StreamRecoveryAction(Enum):
    """What the chat loop should do when a streaming attempt breaks.

    The single, provider-agnostic vocabulary for stream-break recovery: deciding
    which action applies is :func:`decide_stream_recovery` (here); executing it —
    restarting, falling back to non-streaming, finalizing the partial answer,
    interrupting after bounded recovery, or re-raising — stays in the chat loop.
    """

    ACCEPT_COMPLETE = "accept_complete"
    RESTART = "restart"
    FALLBACK = "fallback"
    PRESERVE_PARTIAL = "preserve_partial"
    INTERRUPT = "interrupt"
    FAIL = "fail"


def decide_stream_recovery(
    error: Exception,
    *,
    can_restart: bool,
    has_partial_content: bool,
    finish_received: bool = False,
    fallback_follows: bool = False,
    tools_started: bool = False,
) -> StreamRecoveryAction:
    """Decide how to recover from a broken streaming attempt.

    Provider-agnostic: it reads only normalized vBot errors plus the attempt's
    state, so the same matrix holds for every adapter. Answer text blocks replay
    because a second attempt could duplicate user-visible output. Readable
    Reasoning and an in-flight Tool Call do not: neither has a Tool side effect,
    and both can be discarded before the attempt is retried.

    A normalized finish delta is the provider's logical completion boundary. A
    later transport error therefore cannot turn the completed response back into
    a partial one; the accumulated response is accepted as complete. Other
    Provider failures still follow their normal recovery policy after a finish.
    Before answer text a drop can otherwise be replayed cleanly: a
    streaming-unsupported error falls back to a non-streaming request, a
    restartable transient (transport/timeout drop or chunk stall) replays the
    whole stream while restarts remain and interrupts when that budget is
    exhausted; anything else fails. Once answer text has escaped, the stream is
    never replayed and accumulated content is preserved as an interrupted
    Assistant boundary. Transient failures permit same-Run continuation; fatal
    failures are raised after preserving that boundary. Started Tool Calls
    (``tools_started``) block replay the same way: a second attempt would run
    them again.

    A rate-limit failure fails immediately when another route of the Model
    fallback chain can take over (``fallback_follows``) instead of burning
    same-model restarts: quota pressure rarely clears within seconds. On the
    last route the Chat budget and Retry-After backoff apply.
    """
    if finish_received and isinstance(
        error,
        NetworkError
        | ProviderTimeoutError
        | StreamingChunkTimeoutError
        | StreamingProgressTimeoutError,
    ):
        return StreamRecoveryAction.ACCEPT_COMPLETE
    if not has_partial_content and not tools_started:
        if _is_streaming_fallback_error(error):
            return StreamRecoveryAction.FALLBACK
        if _is_stream_restartable_error(error):
            if fallback_follows and _is_rate_limit_error(error):
                # A retryable Provider failure still belongs to the Run-local
                # Model fallback policy; rate limits skip straight to it.
                return StreamRecoveryAction.FAIL
            if can_restart:
                return StreamRecoveryAction.RESTART
            # A retryable Provider failure still belongs to the Run-local Model
            # fallback policy once same-Model recovery is exhausted. Transport
            # and timeout failures become interruptions, which can also advance
            # the configured chain before ending the Run.
            if _is_model_fallback_trigger(error):
                return StreamRecoveryAction.FAIL
            return StreamRecoveryAction.INTERRUPT
        return StreamRecoveryAction.FAIL
    if _is_stream_restartable_error(error) or _is_streaming_fallback_error(error):
        return StreamRecoveryAction.PRESERVE_PARTIAL
    return StreamRecoveryAction.FAIL


def _is_streaming_fallback_error(error: Exception) -> bool:
    """Whether a streaming failure should fall back to a non-streaming request.

    Only ``ProviderStreamingUnsupportedError`` qualifies (a provider/model that
    cannot serve this request as a stream at all); the chat loop applies it only
    before any visible delta has been emitted.
    """
    return isinstance(error, ProviderStreamingUnsupportedError)


def _is_stream_restartable_error(error: Exception) -> bool:
    """Whether a streaming failure may be replayed as a fresh stream.

    True for retryable transport/timeout failures (``NetworkError``,
    ``ProviderTimeoutError``, retryable ``ProviderError``) and for a mid-stream
    chunk stall (``StreamingChunkTimeoutError``) — the provider went silent after
    the connect succeeded, which is exactly the transient "not yet visible" case
    the restart was built for (it carries no ``retryable`` attribute, so it is
    matched by type). The chat loop restarts from scratch only before answer
    text has been emitted, so the replay cannot duplicate an answer the user
    already saw — this is the streaming analogue of the
    streaming-to-non-streaming fallback.
    """
    if isinstance(error, (StreamingChunkTimeoutError, StreamingProgressTimeoutError)):
        return True
    return bool(getattr(error, "retryable", False))


def _is_model_fallback_trigger(error: Exception) -> bool:
    """Whether a propagated error should switch the agent to its fallback model.

    Retryable Provider errors propagate directly. Exhausted transport failures
    instead become RunInterruptedError, preserving their terminal cause when no
    configured fallback is available.
    """
    return isinstance(error, ProviderError) and error.retryable


def _is_rate_limit_error(error: Exception) -> bool:
    """Whether the failure is a provider rate limit (HTTP 429 family)."""
    return isinstance(error, ProviderRateLimitError)


# Message markers of a fatal error that is clearly model-scoped: the requested
# model is unknown, deactivated, or not served by this account. Deliberately
# narrow: billing and permission refusals are account-scoped, and
# content-policy and context-overflow fatals must never match, because
# switching models cannot fix them.
_MODEL_SCOPED_FATAL_MARKERS = (
    "model not found",
    "model_not_found",
    "unknown model",
    "no such model",
    "invalid model",
    "not a valid model",
)
_MISSING_MODEL = re.compile(r"""\bmodel(?:\s+[`"']?[\w./:@-]+[`"']?)?\s+does not exist\b""")


# Message markers of a fatal error scoped to the account behind a Connection:
# billing, quota and permission refusals. Another Connection can still serve.
_ACCOUNT_SCOPED_FATAL_MARKERS = (
    "payment_required",
    "payment required",
    "billing",
    "insufficient_quota",
    "insufficient quota",
    "insufficient credit",
    "insufficient balance",
    "credit_balance",
    "credit balance",
    "spend_limit",
    "spend limit",
    "usage_not_included",
    "permission_denied",
    "permission_error",
    "permission denied",
)


def model_fallback_scope(
    error: ProviderError | RunInterruptedError,
) -> Literal["route", "connection"] | None:
    """Which later routes of the Model fallback chain may take over after ``error``.

    ``"route"``: any later route. That holds for retryable ``ProviderError``
    failures (transient and provider-specific), exhausted
    provider/network/timeout interruptions, and fatal errors that are clearly
    model-scoped (404 or unknown-model wording): the binding itself is dead.
    Raw ``NetworkError`` must first exhaust same-Model recovery; a later route
    may use a different host, so its normalized interruption can advance.

    ``"connection"``: only routes on another Connection or account. That holds
    for auth failures, a reached usage limit, and billing, quota and permission
    refusals, which belong to the account behind the failed route's Connection.

    ``None``: no route. Streaming-unsupported and every other fatal class
    (context/token limits, content policy) would either fail again or silently
    change the outcome's meaning on another Model.
    """
    if isinstance(error, RunInterruptedError):
        return "route" if error.cause in {"provider", "network", "timeout"} else None
    if isinstance(error, ProviderStreamingUnsupportedError | ProviderPartialResponseError):
        return None
    if isinstance(error, ProviderAuthError | ProviderUsageLimitError):
        return "connection"
    if error.fallback_scope is not None:
        return error.fallback_scope
    if error.retryable or getattr(error, "status_code", None) == 404:
        return "route"
    message = str(error).lower()
    if getattr(error, "status_code", None) == 402 or any(
        marker in message for marker in _ACCOUNT_SCOPED_FATAL_MARKERS
    ):
        return "connection"
    if any(marker in message for marker in _MODEL_SCOPED_FATAL_MARKERS) or _MISSING_MODEL.search(
        message
    ):
        return "route"
    return None


def stream_stall_timeout(adapter: Any) -> float | None:
    """Return the per-chunk stall timeout for requests through ``adapter``.

    Local inference servers (Ollama, llama.cpp, vLLM) can stay silent for
    minutes during prompt prefill, so the stall guards are off when the
    Adapter's endpoint is local (``ProviderAdapter.local_endpoint``); every
    remote Provider keeps the default timeout. Pass the result as
    ``timeout_seconds`` to :func:`iter_with_chunk_timeout`; ``None`` also turns
    off its Model-progress window.
    """
    if getattr(adapter, "local_endpoint", False) is True:
        return None
    return STREAM_CHUNK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class StreamingVisibleDelta:
    """A public Run/SSE delta event ready for ChatLoop emission."""

    event_type: str
    payload: JsonObject


class StreamingDeltaBatcher:
    """Bound the Run-event rate while preserving visible delta order.

    Provider streams may yield hundreds of tiny fragments per second. Keeping
    every fragment as its own replayable Run event needlessly pressures the
    browser transport and its sequence reducer. The first fragment remains
    immediate; later adjacent fragments are merged and released at the bounded
    cadence or at the next stable stream boundary.
    """

    def __init__(self, interval_seconds: float = STREAM_EVENT_EMIT_INTERVAL_SECONDS) -> None:
        if interval_seconds <= 0:
            raise ValueError("stream event emit interval must be positive")
        self._interval_seconds = interval_seconds
        self._next_emit_at = 0.0
        self._pending: list[StreamingVisibleDelta] = []

    def add(
        self,
        delta: StreamingVisibleDelta,
        *,
        now: float | None = None,
    ) -> list[StreamingVisibleDelta]:
        """Accept one delta and return a batch when the cadence is due."""
        current_time = time.monotonic() if now is None else now
        if self._next_emit_at == 0.0:
            self._next_emit_at = current_time + self._interval_seconds
            return [delta]

        self._append_pending(delta)
        if current_time < self._next_emit_at:
            return []

        self._next_emit_at = current_time + self._interval_seconds
        return self.flush()

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def seconds_until_flush(self, *, now: float | None = None) -> float | None:
        if not self._pending:
            return None
        current_time = time.monotonic() if now is None else now
        return max(0.0, self._next_emit_at - current_time)

    def flush(self, *, now: float | None = None) -> list[StreamingVisibleDelta]:
        """Return and clear every pending delta in its original order."""
        pending = self._pending
        self._pending = []
        if pending and now is not None:
            self._next_emit_at = now + self._interval_seconds
        return pending

    def _append_pending(self, delta: StreamingVisibleDelta) -> None:
        if self._pending:
            merged = _merge_adjacent_visible_deltas(self._pending[-1], delta)
            if merged is not None:
                self._pending[-1] = merged
                return
        self._pending.append(delta)


def _merge_adjacent_visible_deltas(
    existing: StreamingVisibleDelta,
    incoming: StreamingVisibleDelta,
) -> StreamingVisibleDelta | None:
    if existing.event_type != incoming.event_type:
        return None

    if existing.event_type == ASSISTANT_OUTPUT_DELTA_EVENT:
        return _merge_text_visible_delta(existing, incoming, "content_delta")
    if existing.event_type == REASONING_DELTA_EVENT:
        if existing.payload.get("summary_index") != incoming.payload.get("summary_index"):
            return None
        merged = _merge_text_visible_delta(existing, incoming, "reasoning_delta")
        if "duration_ms" in incoming.payload:
            merged.payload["duration_ms"] = incoming.payload["duration_ms"]
        if "summary_index" in existing.payload:
            merged.payload["summary_index"] = existing.payload["summary_index"]
            merged.payload["summary_text"] = (
                existing.payload["summary_text"] + incoming.payload["summary_text"]
            )
        return merged
    if existing.event_type != TOOL_CALL_DELTA_EVENT:
        return None

    existing_id = existing.payload.get("tool_call_id")
    if (
        not isinstance(existing_id, str)
        or incoming.payload.get("tool_call_id") != existing_id
        or "previous_tool_call_id" in incoming.payload
    ):
        return None
    payload = dict(existing.payload)
    for key in ("name_delta", "arguments_delta"):
        combined = f"{existing.payload.get(key, '')}{incoming.payload.get(key, '')}"
        if combined:
            payload[key] = combined
    if "preview_arguments" in incoming.payload:
        payload["preview_arguments"] = incoming.payload["preview_arguments"]
    return StreamingVisibleDelta(event_type=existing.event_type, payload=payload)


def _merge_text_visible_delta(
    existing: StreamingVisibleDelta,
    incoming: StreamingVisibleDelta,
    payload_key: str,
) -> StreamingVisibleDelta:
    return StreamingVisibleDelta(
        event_type=existing.event_type,
        payload={
            payload_key: f"{existing.payload.get(payload_key, '')}"
            f"{incoming.payload.get(payload_key, '')}",
        },
    )


@dataclass(frozen=True)
class StreamingAssistantFields:
    """Final canonical assistant fields assembled from normalized deltas."""

    content: str | None
    reasoning: str | None
    reasoning_meta: JsonObject | None
    tool_calls: list[JsonObject] | None
    finish_reason: TerminalOutcome | None
    usage: JsonObject | None = None
    reasoning_timing: JsonObject | None = None
    reasoning_summary: list[str] | None = None

    def to_response_dict(self) -> JsonObject:
        """Return fields in the same shape as adapter response normalization."""
        result: JsonObject = {
            "content": self.content,
            "reasoning": self.reasoning,
            "reasoning_meta": self.reasoning_meta,
            "tool_calls": self.tool_calls,
        }
        if self.reasoning_summary is not None:
            result["reasoning_summary"] = self.reasoning_summary
        if self.finish_reason is not None:
            result["terminal_outcome"] = self.finish_reason
        if self.usage is not None:
            result["usage"] = self.usage
        return result


@dataclass
class _ToolCallFragments:
    stream_slot: str
    synthetic_id_suffix: str
    provider_id: str | None = None
    name_text: str = ""
    arguments: StringIO = field(default_factory=StringIO)
    rejection: object = None
    preview: ToolArgumentPreview = field(default_factory=ToolArgumentPreview)

    @property
    def tool_call_id(self) -> str:
        """Return the Provider id, or a finalization-safe deterministic fallback."""
        return self.provider_id or f"tool_call_{self.synthetic_id_suffix}"

    def accept_provider_id(self, provider_id: str | None) -> None:
        """Adopt a real id whenever its stable stream slot supplies one."""
        if provider_id is not None:
            self.provider_id = provider_id

    def append(self, *, name_delta: str, arguments_delta: str) -> None:
        """Append true deltas verbatim.

        Adapters own wire snapshots and emit only unseen suffixes. Repeated or
        prefix-overlapping bytes are therefore meaningful content, including
        a second identical top-level argument value that finalization expands
        into a sibling Call.
        """
        self.name_text += name_delta
        self.arguments.write(arguments_delta)

    def arguments_closed(self) -> bool:
        """Whether the call has a name and its arguments form one complete JSON value."""
        text = self.arguments.getvalue().strip()
        if not self.name_text or not text:
            return False
        try:
            json.loads(text)
        except ValueError:
            return False
        return True

    def to_tool_calls(self) -> list[JsonObject]:
        return normalize_tool_call_candidates(
            tool_call_id=self.provider_id,
            name=self.name_text,
            arguments=self.arguments.getvalue(),
            fallback_id=f"tool_call_{self.synthetic_id_suffix}",
            rejection=self.rejection,
        )


class StreamingAccumulator:
    """Accumulate normalized provider deltas into final assistant fields.

    A Tool Call with complete JSON arguments can start once its Adapter marks
    it done or the stream moves past it to a later Tool Call, answer text or
    Reasoning. A call with incomplete arguments still waits.
    :meth:`take_completed_tool_calls` hands complete
    calls to a caller that runs them while the Model is still writing; a taken
    call is final, and the finished Assistant fields carry exactly the calls
    that were taken.
    """

    def __init__(self, output_timer: OutputTimer | None = None) -> None:
        self._content_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._content_guard = StreamRepetitionGuard()
        self._reasoning_guard = StreamRepetitionGuard()
        self._reasoning_summary: list[list[str]] = []
        self._last_text_delta_type: str | None = None
        self._reasoning_meta: JsonObject | None = None
        self._hidden_reasoning_count = 0
        self._meta_text_field: str | None = None
        self._meta_text_parts: list[str] = []
        self._reasoning_started_perf: float | None = None
        self._reasoning_duration_ms: int | None = None
        self._reasoning_started_at: datetime | None = None
        self._reasoning_completed_at: datetime | None = None
        self._tool_calls: OrderedDict[str, _ToolCallFragments] = OrderedDict()
        # The slot whose fragments are still arriving; every earlier slot is complete.
        self._open_tool_slot: str | None = None
        # Calls already handed out, frozen per slot in the order they were taken.
        self._taken_tool_calls: OrderedDict[str, list[JsonObject]] = OrderedDict()
        self._defer_tool_calls = False
        self._finish_reason: TerminalOutcome | None = None
        self._usage: JsonObject | None = None
        self._output_timer = output_timer or OutputTimer()
        self._answer_content_span: tuple[int, int] | None = None

    @property
    def finish_reason(self) -> TerminalOutcome | None:
        """Return the normalized finish reason, if the stream provided one."""
        return self._finish_reason

    @property
    def usage(self) -> JsonObject | None:
        """Return reported counters even when the attempt has no usable output."""
        return dict(self._usage) if self._usage is not None else None

    @property
    def partial_reasoning(self) -> str | None:
        """Return accumulated reasoning text so far, or None if empty."""
        return _joined_or_none(self._reasoning_parts)

    @property
    def has_model_output(self) -> bool:
        """Any Model output that rules out replaying the request in completed mode."""
        return bool(
            self.partial_content
            or self.partial_reasoning
            or self._reasoning_meta
            or self.has_partial_tool_call
            or self.has_taken_tool_calls
            or self.finish_reason is not None
        )

    @property
    def partial_content(self) -> str | None:
        """Return accumulated visible content so far, or None if empty."""
        return _joined_or_none(self._content_parts)

    @property
    def ends_with_reasoning(self) -> bool:
        """Whether readable Reasoning was the stream's final text phase."""
        return self._last_text_delta_type == "reasoning_delta"

    @property
    def reasoning_timing(self) -> JsonObject | None:
        """Return the measured first-to-last reasoning delta span, or None.

        The duration uses a monotonic clock; the display timestamps are UTC ISO
        strings captured at the first and last accepted reasoning delta, matching
        the canonical ``timing`` payload shape used by Tool Calls and Runs.
        """
        if self._reasoning_duration_ms is None:
            return None
        assert self._reasoning_started_at is not None and self._reasoning_completed_at is not None
        return {
            "started_at": format_canonical_timestamp(self._reasoning_started_at),
            "completed_at": format_canonical_timestamp(self._reasoning_completed_at),
            "duration_ms": self._reasoning_duration_ms,
        }

    def request_sent(self) -> None:
        """Start timing this attempt's output (``output_timing``)."""
        self._hidden_reasoning_count = 0
        self._output_timer.request_sent()

    def response_completed(self) -> None:
        """Freeze the complete attempt, including any Usage after its finish event."""
        self._output_timer.finish()

    @property
    def output_timing(self) -> JsonObject | None:
        """Return the semantic timing marks for this attempt."""
        return self._output_timer.marks(answer_content_span=self._answer_content_span)

    @property
    def has_partial_tool_call(self) -> bool:
        """Whether any Tool Call fragment arrived during this attempt."""
        return bool(self._tool_calls)

    @property
    def has_taken_tool_calls(self) -> bool:
        """Whether a caller took complete Tool Calls during this attempt."""
        return bool(self._taken_tool_calls)

    def take_completed_tool_calls(self) -> list[JsonObject]:
        """Return the Tool Calls completed since the last take, in stream order.

        Only a leading run of complete slots is handed out, so taken calls are
        always a prefix of the final Tool Calls and keep their final positions.
        A slot can expand into several calls (consecutive JSON argument values).
        """
        if self._finish_reason is None:
            if self._defer_tool_calls:
                return []
        elif self._finish_reason != TERMINAL_OUTCOME_TOOL_CALLS:
            return []
        taken: list[JsonObject] = []
        for slot, fragments in self._tool_calls.items():
            if slot in self._taken_tool_calls:
                continue
            if self._finish_reason is None and (
                slot == self._open_tool_slot or not fragments.arguments_closed()
            ):
                break
            calls = fragments.to_tool_calls()
            self._taken_tool_calls[slot] = calls
            taken.extend(calls)
        return taken

    def add_delta(self, delta: JsonObject) -> list[StreamingVisibleDelta]:
        """Accept one normalized provider delta and return public deltas to emit."""
        delta_type = _require_delta_type(delta)
        if delta.get("defer_tool_calls") is True:
            self._defer_tool_calls = True
        match delta_type:
            case "content_delta":
                visible_delta = self._add_content_delta(delta)
            case "reasoning_delta":
                visible_delta = self._add_reasoning_delta(delta)
            case "tool_call_delta":
                visible_delta = self._add_tool_call_delta(delta)
            case "model_progress":
                # The stall guards already saw progress. Keep any open Call pending.
                return []
            case "tool_call_done":
                slot, _ = _tool_call_stream_slot(delta)
                if slot == self._open_tool_slot:
                    self._open_tool_slot = None
                return []
            case "reasoning_meta":
                self._add_reasoning_meta(delta)
                return []
            case "usage":
                self._add_usage(delta)
                return []
            case "usage_limit_warning" | "provider_retry":
                # Only Chat has an interactive Run to present this progress.
                return []
            case "finish":
                self._add_finish(delta)
                return []
            case _:
                raise StreamingDeltaError(f"unsupported streaming delta type: {delta_type}")

        if visible_delta is None:
            return []
        return [visible_delta]

    def finalize_assistant_fields(self) -> StreamingAssistantFields:
        """Build final fields, preserving malformed Tool Calls as rejected calls."""
        tool_calls: list[JsonObject] = []
        for slot, fragments in self._tool_calls.items():
            taken = self._taken_tool_calls.get(slot)
            tool_calls.extend(taken if taken is not None else fragments.to_tool_calls())
        content, reasoning = self._finalize_text()
        return StreamingAssistantFields(
            content=content,
            reasoning=reasoning,
            reasoning_meta=self._reasoning_snapshot(),
            tool_calls=tool_calls or None,
            finish_reason=self._finish_reason,
            usage=dict(self._usage) if self._usage is not None else None,
            reasoning_timing=self.reasoning_timing,
            reasoning_summary=["".join(section) for section in self._reasoning_summary] or None,
        )

    def finalize_partial_fields(self) -> StreamingAssistantFields:
        """Build assistant fields from a stream that broke before it finished.

        Taken Tool Calls stay, because the caller already runs them. Any other
        Tool Call fragment was never handed out or executed and is dropped. No
        ``finish_reason`` is set, so the result reads as an unfinished
        Assistant turn the next request can continue.
        """
        taken = [call for calls in self._taken_tool_calls.values() for call in calls]
        content, reasoning = self._finalize_text()
        return StreamingAssistantFields(
            content=content,
            reasoning=reasoning,
            reasoning_meta=self._reasoning_snapshot(),
            tool_calls=taken or None,
            finish_reason=None,
            usage=dict(self._usage) if self._usage is not None else None,
            reasoning_timing=self.reasoning_timing,
            reasoning_summary=["".join(section) for section in self._reasoning_summary] or None,
        )

    def _finalize_text(self) -> tuple[str | None, str | None]:
        raw_content = _joined_or_none(self._content_parts)
        content, reasoning = split_inline_reasoning(
            raw_content, _joined_or_none(self._reasoning_parts)
        )
        # The shared parser only removes leading Reasoning/history and trims
        # the remaining suffix. Keep its boundary, including a mid-delta one,
        # for first-answer latency; native Reasoning and literal tags stay.
        self._answer_content_span = None
        if raw_content != content:
            start = raw_content.rfind(content) if raw_content and content else 0
            self._answer_content_span = (start, start + len(content or ""))
        return content, reasoning

    def _add_content_delta(self, delta: JsonObject) -> StreamingVisibleDelta | None:
        text = _optional_delta_string(delta, "text")
        if not text:
            return None
        self._open_tool_slot = None
        self._last_text_delta_type = "content_delta"
        self._output_timer.output(
            text, answer=True, content=True, streamed=delta.get("streamed") is not False
        )
        self._content_parts.append(text)
        self._check_repetition("content", self._content_guard, self._content_parts, text)
        return StreamingVisibleDelta(
            event_type=ASSISTANT_OUTPUT_DELTA_EVENT,
            payload={"content_delta": text},
        )

    def _add_reasoning_delta(self, delta: JsonObject) -> StreamingVisibleDelta | None:
        text = _optional_delta_string(delta, "text")
        if not text:
            return None
        # A rejected delta must not enter the partial response kept on failure.
        raw_index = delta.get("summary_index")
        raw_text = delta.get("summary_text")
        summary: tuple[int, str] | None = None
        if (
            isinstance(raw_index, int)
            and not isinstance(raw_index, bool)
            and isinstance(raw_text, str)
        ):
            if raw_index < 0 or raw_index > len(self._reasoning_summary):
                raise StreamingDeltaError("reasoning summary sections must arrive in order")
            summary = (raw_index, raw_text)
        self._open_tool_slot = None
        self._last_text_delta_type = "reasoning_delta"
        self._record_reasoning_activity()
        self._output_timer.output(text, answer=False, streamed=delta.get("streamed") is not False)
        self._reasoning_parts.append(text)
        self._check_repetition("reasoning", self._reasoning_guard, self._reasoning_parts, text)
        # Measure before batching. The final visible delta and the saved
        # Thinking row then agree even at a rounding boundary.
        payload: JsonObject = {"reasoning_delta": text, "duration_ms": self._reasoning_duration_ms}
        if summary is not None:
            index, summary_text = summary
            if index == len(self._reasoning_summary):
                self._reasoning_summary.append([])
            self._reasoning_summary[index].append(summary_text)
            payload.update(summary_index=index, summary_text=summary_text)
        return StreamingVisibleDelta(event_type=REASONING_DELTA_EVENT, payload=payload)

    def _check_repetition(
        self,
        channel: Literal["content", "reasoning"],
        guard: StreamRepetitionGuard,
        parts: list[str],
        text: str,
    ) -> None:
        if (span := guard.feed(text)) is None:
            return
        self._discard_looping_generation()
        parts[:] = [before_repetition(parts, span)]
        raise StreamingRepetitionError(channel)

    def _discard_looping_generation(self) -> None:
        """Count what the loop generated, then drop its replay and display state."""
        if "output_tokens" not in (self._usage or {}):
            from core.utils.tokens import estimate_output_tokens

            # The discarded output still consumed generation. Preserve an
            # explicitly estimated count before removing it from the response.
            usage = dict(self._usage or {})
            reported_reasoning = usage.get("reasoning_tokens")
            usage["output_tokens"] = estimate_output_tokens(
                {
                    "content": self.partial_content,
                    "reasoning": self.partial_reasoning,
                    "reasoning_meta": self._reasoning_meta,
                },
                reasoning_tokens=(
                    reported_reasoning if isinstance(reported_reasoning, int) else None
                ),
            )
            usage[USAGE_OUTPUT_TOKENS_ESTIMATED_FIELD] = True
            usage["estimated"] = True
            self._usage = usage
        # An altered response cannot replay its signed Reasoning, and display
        # sections from the rejected output must not reintroduce its loop.
        self._reasoning_meta = None
        self._meta_text_field = None
        self._meta_text_parts.clear()
        self._reasoning_summary.clear()

    def _record_reasoning_activity(self) -> None:
        now_perf = time.monotonic()
        wall_time = datetime.now(UTC)
        if self._reasoning_started_perf is None:
            self._reasoning_started_perf = now_perf
            self._reasoning_started_at = wall_time
        self._reasoning_duration_ms = max(
            0, round((now_perf - self._reasoning_started_perf) * 1000)
        )
        self._reasoning_completed_at = wall_time

    def _add_tool_call_delta(self, delta: JsonObject) -> StreamingVisibleDelta | None:
        stream_slot, synthetic_id_suffix = _tool_call_stream_slot(delta)
        provider_id = _optional_tool_call_provider_id(delta)
        name_delta = _optional_delta_string(delta, "name_delta")
        arguments_delta = _optional_delta_string(delta, "arguments_delta")
        rejection = delta.get(TOOL_CALL_REJECTION_FIELD)
        if stream_slot in self._taken_tool_calls:
            # The call already runs as it was when the stream moved past it.
            # A Provider that returns to it breaks stream order; keep what ran.
            if name_delta or arguments_delta or rejection is not None:
                _LOGGER.warning(
                    "Provider stream returned to a Tool Call that already started; "
                    "ignoring the late fragment"
                )
            return None
        self._open_tool_slot = stream_slot

        had_fragments = stream_slot in self._tool_calls
        fragments = self._tool_calls.setdefault(
            stream_slot,
            _ToolCallFragments(
                stream_slot=stream_slot,
                synthetic_id_suffix=synthetic_id_suffix,
            ),
        )
        previous_id = fragments.tool_call_id
        fragments.accept_provider_id(provider_id)
        if fragments.rejection is None:
            fragments.rejection = rejection
        id_changed = had_fragments and previous_id != fragments.tool_call_id
        if not name_delta and not arguments_delta and not id_changed:
            return None
        fragments.append(name_delta=name_delta, arguments_delta=arguments_delta)
        if name_delta or arguments_delta:
            self._output_timer.output(
                name_delta + arguments_delta,
                answer=True,
                streamed=delta.get("streamed") is not False,
            )

        # Tool-call deltas are transient. Before an index-based wire supplies its
        # real id, this field is only a stable display correlation handle; the
        # persisted Tool Call is synthesized only at finalization if no id ever
        # arrived. This keeps public Run-event order unchanged while allowing a
        # late Provider id to become canonical.
        payload: JsonObject = {"tool_call_id": fragments.tool_call_id}
        if id_changed:
            payload["previous_tool_call_id"] = previous_id
        if name_delta:
            # Displays use registry names; a name split across deltas is
            # corrected when the finished Tool Call replaces the transient row.
            payload["name_delta"] = registry_tool_name(name_delta)
        if arguments_delta:
            payload["arguments_delta"] = arguments_delta
            if fragments.preview.push(arguments_delta):
                # Each completed top-level string field: the row shows the
                # Tool's display of these fields while the call is written.
                payload["preview_arguments"] = fragments.preview.fields() or {}
        return StreamingVisibleDelta(event_type=TOOL_CALL_DELTA_EVENT, payload=payload)

    def written_tool_call_name(self, tool_call_id: str) -> str | None:
        """The registry name of a call whose arguments the Model is still writing.

        A call whose arguments are already complete starts with its final
        display, so it gets None.
        """
        for fragments in self._tool_calls.values():
            if fragments.tool_call_id == tool_call_id:
                if fragments.arguments_closed():
                    return None
                return registry_tool_name(fragments.name_text)
        return None

    def _add_reasoning_meta(self, delta: JsonObject) -> None:
        reasoning_meta = delta.get("reasoning_meta")
        if not isinstance(reasoning_meta, dict):
            raise StreamingDeltaError("reasoning_meta delta must include an object")
        if (field := delta.get("append_text_to")) is not None:
            text = _require_delta_string(delta, "text")
            if field != self._meta_text_field or self._meta_text_field is None:
                base = self._reasoning_snapshot() or {}
                rows = base.get(field) if isinstance(field, str) else None
                if (
                    not isinstance(rows, list)
                    or not rows
                    or not isinstance(rows[-1], dict)
                    or not isinstance(rows[-1].get("text"), str)
                ):
                    raise StreamingDeltaError(
                        "reasoning_meta text append requires a preceding text item"
                    )
                self._reasoning_meta = base
                self._meta_text_field = field
                self._meta_text_parts.clear()
            self._meta_text_parts.append(text)
            return
        if self._meta_text_field is not None and self._meta_text_field in reasoning_meta:
            self._meta_text_parts.clear()
            self._meta_text_field = None
        self._reasoning_meta = merge_reasoning_meta(self._reasoning_meta, reasoning_meta)
        hidden_count = hidden_reasoning_meta_count(self._reasoning_meta)
        if hidden_count > self._hidden_reasoning_count:
            self._hidden_reasoning_count = hidden_count
            self._output_timer.pause_for_hidden_reasoning()
        # Each Responses item is complete, never a fragment, so a runaway count
        # is a loop the text guards cannot see. Kept, it could exceed any window.
        items = self._reasoning_meta.get("reasoning_items")
        if isinstance(items, list) and len(items) > MAX_REASONING_ITEMS:
            self._discard_looping_generation()
            raise StreamingRepetitionError("reasoning")

    def _reasoning_snapshot(self) -> JsonObject | None:
        if self._reasoning_meta is None:
            return None
        result = self._reasoning_meta.copy()
        if self._meta_text_field is not None:
            rows = result[self._meta_text_field].copy()
            last = rows[-1]
            rows[-1] = {**last, "text": last["text"] + "".join(self._meta_text_parts)}
            result[self._meta_text_field] = rows
        return result

    def _add_usage(self, delta: JsonObject) -> None:
        from core.models.pricing import nonnegative_amount, project_cost

        raw_delta = delta
        delta = normalize_request_usage(delta)
        usage = dict(self._usage or {})
        has_counter = False
        for token_key in ("input_tokens", "output_tokens"):
            if token_key not in delta:
                continue
            token_count = delta[token_key]
            if isinstance(token_count, bool) or not isinstance(token_count, int) or token_count < 0:
                raise StreamingDeltaError(f"usage delta {token_key} must be a non-negative integer")
            usage[token_key] = token_count
            has_counter = True
        reported_cost = nonnegative_amount(delta.get("reported_cost_usd"))
        snapshot = project_cost(delta.get("cost"))
        if snapshot is not None:
            usage["cost"] = snapshot
            if snapshot["source"] == "unknown" and reported_cost is None:
                usage.pop("reported_cost_usd", None)
        if raw_delta.get("last_request_usage") == {}:
            usage.pop(REPORTED_SPEED_FIELD, None)
            usage.pop(REPORTED_DURATION_FIELD, None)
        speed_rate = reported_speed(delta.get(REPORTED_SPEED_FIELD))
        for detail_key in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
            detail_tokens = delta.get(detail_key)
            if (
                isinstance(detail_tokens, int)
                and not isinstance(detail_tokens, bool)
                and detail_tokens >= 0
            ):
                usage[detail_key] = detail_tokens
                has_counter = True
        if (
            not has_counter
            and reported_cost is None
            and snapshot is None
            and speed_rate is None
            and "last_request_usage" not in delta
            and delta is raw_delta
        ):
            raise StreamingDeltaError(
                "usage delta must include a token count, reported cost, or decode speed"
            )
        if isinstance(parts := delta.get("request_token_parts"), dict):
            usage["request_token_parts"] = {**usage.get("request_token_parts", {}), **parts}
        if reported_cost is not None:
            usage["reported_cost_usd"] = reported_cost
        for measurement in (REPORTED_SPEED_FIELD, REPORTED_DURATION_FIELD):
            value = reported_speed(delta.get(measurement))
            if value is not None:
                usage[measurement] = value
        if "last_request_usage" in delta:
            final = delta["last_request_usage"]
            if not isinstance(final, dict):
                raise StreamingDeltaError("last_request_usage must be an object")
            previous = usage.get("last_request_usage")
            # Only the wire's explicit empty snapshot starts another physical attempt.
            last = (
                dict(previous)
                if raw_delta["last_request_usage"] and isinstance(previous, dict)
                else {}
            )
            for token_key in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
            ):
                if token_key not in final:
                    continue
                token_count = final[token_key]
                if (
                    isinstance(token_count, bool)
                    or not isinstance(token_count, int)
                    or token_count < 0
                ):
                    raise StreamingDeltaError(
                        f"last_request_usage {token_key} must be a non-negative integer"
                    )
                last[token_key] = token_count
            if "reported_cost_usd" in final:
                cost = nonnegative_amount(final["reported_cost_usd"])
                if cost is None:
                    raise StreamingDeltaError(
                        "last_request_usage reported_cost_usd must be non-negative"
                    )
                last["reported_cost_usd"] = cost
            if (last_cost := project_cost(final.get("cost"))) is not None:
                last["cost"] = last_cost
            usage["last_request_usage"] = last
        if usage:
            self._usage = normalize_request_usage(usage)

    def _add_finish(self, delta: JsonObject) -> None:
        reason = delta.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise StreamingDeltaError("finish reason must be a string")
        if reason is None:
            self._finish_reason = TERMINAL_OUTCOME_UNKNOWN
            return
        self._finish_reason = terminal_outcome_from_response({"terminal_outcome": reason})


def finalize_model_response(response: JsonObject) -> JsonObject:
    """Finalize a completed Adapter response, like the streaming accumulator.

    Both completed-send fallbacks use this boundary before creating Messages
    or handing the response to another Model-task consumer. Do not mutate the
    Adapter's response, or parse the resulting text again during ingestion.
    """
    result = dict(response)
    if isinstance(usage := result.get("usage"), dict):
        result["usage"] = normalize_request_usage(usage)
    content = result.get("content")
    reasoning = result.get("reasoning")
    if isinstance(content, str) and (reasoning is None or isinstance(reasoning, str)):
        result["content"], result["reasoning"] = split_inline_reasoning(content, reasoning)
    return result


async def stream_model_response(
    adapter: Any,
    messages: list[JsonObject],
    *,
    model_id: str,
    on_tool_calls: Callable[[list[JsonObject]], None] | None = None,
    on_usage: Callable[[JsonObject], None] | None = None,
    project_request: Callable[[list[JsonObject], JsonObject], tuple[list[JsonObject], JsonObject]]
    | None = None,
    **request_options: Any,
) -> JsonObject:
    """Stream one Model request and return its completed, normalized response.

    The result has the shape ``normalize_response`` returns (``content``,
    ``reasoning``, ``reasoning_meta``, ``tool_calls``, ``terminal_outcome``,
    ``usage``). Every kernel Model request outside Chat goes through here, so
    stall timeouts apply and a Provider that rejects large completed responses
    still answers. ``on_tool_calls`` receives each Tool Call once the stream
    has moved past it, while the Model is still writing. A stream that breaks
    after that raises :class:`StreamBrokenAfterToolCallsError` with the output
    so far instead of a replayable error. ``on_usage`` receives the Usage
    accumulated so far after each usage delta, so a caller can record what a
    stream that later fails or is cancelled consumed; it must be cheap and
    synchronous, and an exception it raises is logged without ending the
    stream. Stall guards follow
    :func:`stream_stall_timeout`, so a local Provider's long prefill is not cut off.

    Only a Provider that declares this request cannot stream
    (``ProviderStreamingUnsupportedError``, before any output) is asked for a
    completed response instead. When supplied, `project_request` prepares
    the wire messages and options for each actual attempt, including that fallback.
    """
    accumulator = StreamingAccumulator()
    chunk_timeout_seconds = stream_stall_timeout(adapter)
    if isinstance(adapter, ProviderAdapter):
        adapter.ensure_available()

    def attempt() -> tuple[list[JsonObject], JsonObject]:
        return (
            project_request(messages, request_options)
            if project_request
            else (messages, request_options)
        )

    async def plain() -> JsonObject:
        shown_messages, shown_options = attempt()
        try:
            raw = await adapter.send(shown_messages, model_id=model_id, **shown_options)
            normalized = finalize_model_response(adapter.normalize_response(raw, model_id=model_id))
        except (ProviderError, NetworkError) as error:
            if on_usage is not None and error.failure_usage is not None:
                _report_usage(on_usage, error.failure_usage)
            raise
        if (
            on_tool_calls is not None
            and normalized.get("tool_calls")
            and terminal_outcome_from_response(normalized) == TERMINAL_OUTCOME_TOOL_CALLS
        ):
            on_tool_calls(list(normalized["tool_calls"]))
        return normalized

    if isinstance(adapter, ProviderAdapter) and adapter.wire.route_fact(model_id, "stream") == 1:
        return await plain()
    shown_messages, shown_options = attempt()
    source = adapter.stream(shown_messages, model_id=model_id, **shown_options)
    awaiting_delta = True
    completed_response = False
    try:
        async for delta in iter_with_chunk_timeout(
            source,
            timeout_seconds=chunk_timeout_seconds,
            progress_timeout_seconds=(
                STREAM_PROGRESS_TIMEOUT_SECONDS if chunk_timeout_seconds is not None else None
            ),
        ):
            if delta.get("type") == "heartbeat":
                continue
            awaiting_delta = False
            accumulator.add_delta(delta)
            if on_usage is not None and delta.get("type") == "usage":
                _report_usage(on_usage, accumulator.usage or {})
            if on_tool_calls is not None and (completed := accumulator.take_completed_tool_calls()):
                on_tool_calls(completed)
            awaiting_delta = True
        awaiting_delta = False
        if accumulator.finish_reason is None:
            raise NetworkError("Provider stream ended without finish delta")
        if on_tool_calls is not None and (completed := accumulator.take_completed_tool_calls()):
            on_tool_calls(completed)
        completed_response = True
    except ProviderStreamingUnsupportedError as exc:
        if accumulator.has_taken_tool_calls:
            raise StreamBrokenAfterToolCallsError(
                exc, accumulator.finalize_partial_fields().to_response_dict()
            ) from exc
        if accumulator.has_model_output:
            raise
        if isinstance(adapter, ProviderAdapter):
            adapter.ensure_available()
        normalized = await plain()
        if isinstance(exc, ProviderRouteStreamingUnsupportedError) and isinstance(
            adapter, ProviderAdapter
        ):
            adapter.wire.remember_route(model_id, "stream")
        completed_response = True
        return normalized
    except Exception as exc:
        if (
            awaiting_delta
            and decide_stream_recovery(
                exc,
                can_restart=False,
                has_partial_content=bool(accumulator.partial_content),
                finish_received=accumulator.finish_reason is not None,
                tools_started=accumulator.has_taken_tool_calls,
            )
            is StreamRecoveryAction.ACCEPT_COMPLETE
        ):
            # Logical completion survives a later transport failure, just as
            # in Chat. Callback and normalization failures still propagate.
            completed_response = True
            return accumulator.finalize_assistant_fields().to_response_dict()
        if isinstance(exc, StreamingRepetitionError):
            # A guard can add an output estimate without a Provider usage
            # delta. Standalone callers account through this observer alone.
            if on_usage is not None and accumulator.usage is not None:
                _report_usage(on_usage, accumulator.usage)
            try:
                await _close_model_stream(source)
            except asyncio.CancelledError:
                if not accumulator.has_taken_tool_calls:
                    raise
                # Once calls escaped, their sanitized response must reach the
                # caller even when transport cleanup is cancelled.
        if accumulator.has_taken_tool_calls:
            raise StreamBrokenAfterToolCallsError(
                exc, accumulator.finalize_partial_fields().to_response_dict()
            ) from exc
        raise
    finally:
        # The consumer can fail between reads while the Provider generator
        # still owns a connection or native conversation. Await its close
        # before returning output or propagating the original failure.
        try:
            await _close_model_stream(source)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            # A caller aborting cleanup must not receive a retryable failure.
            # Preserve a broken stream's already handed-out Tool Calls, though.
            if (
                task is not None
                and task.cancelling()
                and (completed_response or not accumulator.has_taken_tool_calls)
            ):
                raise
    return accumulator.finalize_assistant_fields().to_response_dict()


def _report_usage(on_usage: Callable[[JsonObject], None], usage: JsonObject) -> None:
    """Hand *usage* to the caller's observer; its failure never ends the stream."""
    try:
        on_usage(usage)
    except Exception:
        _LOGGER.warning("Usage observer failed during a Model stream", exc_info=True)


class _StreamReadTimer:
    """One timer for a stream; only the task currently inside anext can time out."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.handle: asyncio.TimerHandle | None = None
        self.scope: asyncio.Timeout | None = None
        self.when = 0.0

    async def read(self, iterator: AsyncIterator[JsonObject], delay: float) -> JsonObject:
        if delay <= 0:
            raise TimeoutError
        self.when = self.loop.time() + delay
        if self.handle is None or self.when < self.handle.when():
            if self.handle is not None:
                self.handle.cancel()
            self.handle = self.loop.call_at(self.when, self._check)
        self.scope = asyncio.Timeout(None)
        try:
            async with self.scope:
                return await anext(iterator)
        finally:
            self.scope = None

    def _check(self) -> None:
        self.handle = None
        if self.scope is None:
            return
        if self.when > self.loop.time():
            self.handle = self.loop.call_at(self.when, self._check)
        else:
            self.scope.reschedule(self.loop.time())

    def close(self) -> None:
        if self.handle is not None:
            self.handle.cancel()
        self.scope = None


async def iter_with_chunk_timeout(
    source: AsyncIterator[JsonObject],
    *,
    timeout_seconds: float | None = STREAM_CHUNK_TIMEOUT_SECONDS,
    progress_timeout_seconds: float | None = STREAM_PROGRESS_TIMEOUT_SECONDS,
    deadline: float | None = None,
) -> AsyncIterator[JsonObject]:
    """Yield stream chunks with separate transport and Model-progress timeouts.

    Model requests disable both stall windows for local Providers whose prefill
    can be silent for minutes (:func:`stream_stall_timeout`). Provider
    heartbeats reset the transport window but not ``progress_timeout_seconds``:
    OpenAI-compatible gateways may buffer a complete Tool Call while sending SSE
    comments, so those comments prove the request is alive without pretending
    the Model produced a delta.
    A Provider-owned retry pauses the stall windows during its announced backoff.
    An optional monotonic deadline bounds recovery regardless of fresh deltas.
    """
    if timeout_seconds is None and progress_timeout_seconds is None and deadline is None:
        async for chunk in source:
            yield _stream_delta(chunk)
            # Local Providers may deliver an entirely buffered response without
            # I/O. Let Stop and other Runs progress after this accepted delta.
            await asyncio.sleep(0)
        return
    iterator = source.__aiter__()
    progress_remaining = progress_timeout_seconds
    provider_backoff_until = 0.0
    timer = _StreamReadTimer()
    try:
        while True:
            started = time.monotonic()
            deadline_remaining = None if deadline is None else max(0.0, deadline - started)
            backoff = max(0.0, provider_backoff_until - started)
            transport_wait = None if timeout_seconds is None else timeout_seconds + backoff
            progress_wait = None if progress_remaining is None else progress_remaining + backoff
            wait_timeout = _minimum_timeout(transport_wait, progress_wait, deadline_remaining)
            try:
                assert wait_timeout is not None
                chunk = await timer.read(iterator, wait_timeout)
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                try:
                    await _close_model_stream(iterator)
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                # Attribute the failure to the bound that sized this read.
                if deadline_remaining is not None and wait_timeout == deadline_remaining:
                    raise StreamingProgressTimeoutError(
                        "Model recovery time budget exhausted"
                    ) from exc
                if progress_wait is not None and wait_timeout == progress_wait:
                    raise StreamingProgressTimeoutError(
                        "provider connection stayed alive but produced no Model delta for "
                        f"{progress_timeout_seconds:g} seconds"
                    ) from exc
                active_stall_seconds = (
                    timeout_seconds if timeout_seconds is not None else wait_timeout
                )
                raise StreamingChunkTimeoutError(
                    f"provider stream stalled for {active_stall_seconds or 0.0:g} seconds"
                ) from exc
            chunk = _stream_delta(chunk)
            if chunk["type"] == "provider_retry":
                provider_backoff_until = time.monotonic() + chunk.get("delay_seconds", 0)
                progress_remaining = progress_timeout_seconds
            elif chunk["type"] in ("heartbeat", "usage_limit_warning"):
                if progress_remaining is not None:
                    active_wait = time.monotonic() - max(started, provider_backoff_until)
                    progress_remaining = max(0.0, progress_remaining - max(0.0, active_wait))
            else:
                provider_backoff_until = 0.0
                progress_remaining = progress_timeout_seconds
            yield chunk
            if timeout_seconds is None and progress_timeout_seconds is None:
                # A recovery deadline adds a timer but a buffered local
                # read still need not suspend. Keep Stop responsive here too.
                await asyncio.sleep(0)
    except asyncio.CancelledError, GeneratorExit:
        await _close_model_stream(iterator)
        raise
    finally:
        timer.close()


def _minimum_timeout(*timeouts: float | None) -> float | None:
    values = [value for value in timeouts if value is not None]
    return min(values) if values else None


def _stream_delta(delta: JsonObject) -> JsonObject:
    """Check the event before the read timer or a consumer inspects its fields."""
    if _require_delta_type(delta) == "provider_retry":
        delay = delta.get("delay_seconds", 0)
        if type(delay) not in (int, float) or not 0 <= delay <= sys.float_info.max:
            # This hint is optional. Keep the retry event without letting
            # an unusable delay break the stream or disable the stall timer.
            delta = dict(delta)
            del delta["delay_seconds"]
    return delta


def _require_delta_type(delta: JsonObject) -> str:
    return _require_delta_string(delta if isinstance(delta, dict) else {}, "type")


def _require_delta_string(delta: JsonObject, key: str) -> str:
    value = delta.get(key)
    if not isinstance(value, str) or not value:
        raise StreamingDeltaError(f"streaming delta {key} must be a non-empty string")
    return value


def _optional_delta_string(delta: JsonObject, key: str) -> str:
    value = delta.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StreamingDeltaError(f"streaming delta {key} must be a string")
    return value


def _tool_call_stream_slot(delta: JsonObject) -> tuple[str, str]:
    slot = delta.get("slot")
    if isinstance(slot, int) and not isinstance(slot, bool):
        return f"index:{slot}", str(slot)
    if isinstance(slot, str) and slot:
        return f"slot:{slot}", slot

    provider_id = _require_delta_string(delta, "id")
    return f"id:{provider_id}", provider_id


def _optional_tool_call_provider_id(delta: JsonObject) -> str | None:
    provider_id = delta.get("id")
    if provider_id is None:
        return None
    if not isinstance(provider_id, str) or not provider_id:
        raise StreamingDeltaError("streaming delta id must be a non-empty string")
    return provider_id


def _joined_or_none(parts: list[str]) -> str | None:
    if not parts:
        return None
    return "".join(parts)


async def _close_async_iterator(iterator: AsyncIterator[JsonObject]) -> None:
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    result = close()
    if result is not None:
        await result


async def _close_model_stream(iterator: AsyncIterator[JsonObject]) -> None:
    """Close an abandoned stream without replacing its output or primary failure."""
    try:
        await _close_async_iterator(iterator)
    except Exception as exc:
        # The caller reports the primary failure. Cleanup must not discard
        # already visible output or started Tool Calls.
        _LOGGER.debug("Failed to close Model stream (error_type=%s)", type(exc).__name__)
