"""Provider-agnostic helpers for chat streaming accumulation."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from core.chat._output_speed import (
    REPORTED_DURATION_FIELD,
    REPORTED_SPEED_FIELD,
    OutputTimer,
    reported_speed,
)
from core.chat._stream_deltas import (
    STREAM_EVENT_EMIT_INTERVAL_SECONDS as STREAM_EVENT_EMIT_INTERVAL_SECONDS,
)
from core.chat._stream_deltas import (
    StreamingDeltaBatcher as StreamingDeltaBatcher,
)
from core.chat._stream_deltas import (
    StreamingVisibleDelta as StreamingVisibleDelta,
)
from core.chat._stream_deltas import (
    _optional_delta_string,
    _optional_tool_call_provider_id,
    _require_delta_string,
    _require_delta_type,
    _stream_delta,
    _tool_call_stream_slot,
    _ToolCallFragments,
)
from core.chat._stream_recovery import (
    StreamBrokenAfterToolCallsError as StreamBrokenAfterToolCallsError,
)
from core.chat._stream_recovery import (
    StreamingChunkTimeoutError as StreamingChunkTimeoutError,
)
from core.chat._stream_recovery import (
    StreamingDeltaError as StreamingDeltaError,
)
from core.chat._stream_recovery import (
    StreamingError as StreamingError,
)
from core.chat._stream_recovery import (
    StreamingProgressTimeoutError as StreamingProgressTimeoutError,
)
from core.chat._stream_recovery import (
    StreamingRepetitionError as StreamingRepetitionError,
)
from core.chat._stream_recovery import (
    StreamRecoveryAction as StreamRecoveryAction,
)
from core.chat._stream_recovery import (
    decide_stream_recovery as decide_stream_recovery,
)
from core.chat._stream_recovery import (
    model_fallback_scope as model_fallback_scope,
)
from core.chat._stream_repetition import StreamRepetitionGuard, before_repetition
from core.chat._stream_timeout import _close_model_stream as _close_model_stream
from core.chat._stream_timeout import _StreamReadTimer
from core.chat.messages import USAGE_OUTPUT_TOKENS_ESTIMATED_FIELD
from core.providers.adapter import (
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TOOL_CALL_REJECTION_FIELD,
    ProviderAdapter,
    TerminalOutcome,
    terminal_outcome_from_response,
)
from core.providers.errors import (
    NetworkError,
    ProviderRouteStreamingUnsupportedError,
    ProviderStreamingUnsupportedError,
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
)
from core.tools import registry_tool_name
from core.usage import discard_inconsistent_token_subsets, normalize_request_usage
from core.utils.errors import ProviderError
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp

JsonObject = dict[str, Any]

_LOGGER = get_logger("chat")

STREAM_CHUNK_TIMEOUT_SECONDS = 180.0
STREAM_PROGRESS_TIMEOUT_SECONDS = 900.0
# A broken Model can stream almost empty opaque Reasoning items without end:
# 5,594 in one response were observed on 2026-12-23, while 16,135 other stored
# responses carried at most 17. This many already reserve about 131k tokens.
MAX_REASONING_ITEMS = 256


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
    phase: str | None = None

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
        if self.phase is not None:
            result["phase"] = self.phase
        if self.finish_reason is not None:
            result["terminal_outcome"] = self.finish_reason
        if self.usage is not None:
            result["usage"] = self.usage
        return result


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
        self._final_answer: str | None = None
        self._phase: str | None = None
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
        if self._usage is None:
            return None
        usage = dict(self._usage)
        # Deltas can report subsets before a later increase in the total.
        # Only reconcile the snapshot. Repaired requests sum partial attempts.
        if "last_request_usage" in usage:
            last = dict(usage["last_request_usage"])
            discard_inconsistent_token_subsets(last)
            usage["last_request_usage"] = last
        else:
            discard_inconsistent_token_subsets(usage)
        return usage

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
    def stopped_with_content(self) -> bool:
        """A stop can supply the entire answer in the terminal snapshot."""
        return (
            self._finish_reason == TERMINAL_OUTCOME_STOP
            and not self.has_partial_tool_call
            and bool((self._final_answer or self.partial_content or "").strip())
        )

    @property
    def ends_with_reasoning(self) -> bool:
        """Whether readable Reasoning was the stream's final text phase."""
        return self._last_text_delta_type == "reasoning_delta" and not (
            self._finish_reason == TERMINAL_OUTCOME_STOP and self._final_answer
        )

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
                if self._finish_reason is not None:
                    # A finish covers only the Calls received before it. Keep
                    # late attempts for correlation without authorizing them.
                    self._finish_reason = TERMINAL_OUTCOME_UNKNOWN
                visible_delta = self._add_tool_call_delta(delta)
            case "model_progress":
                self._output_timer.model_active()
                # The stall guards already saw progress. Keep any open Call pending.
                return []
            case "tool_call_done":
                slot, _ = _tool_call_stream_slot(delta)
                if slot == self._open_tool_slot:
                    self._open_tool_slot = None
                return []
            case "reasoning_meta":
                self._output_timer.model_active()
                self._add_reasoning_meta(delta)
                return []
            case "usage":
                self._add_usage(delta)
                return []
            case "provider_retry":
                self._output_timer.model_restarts()
                return []
            case "usage_limit_warning":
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
        return self._assistant_fields(tool_calls, self._finish_reason)

    def finalize_partial_fields(self) -> StreamingAssistantFields:
        """Build assistant fields from a stream that broke before it finished.

        Taken Tool Calls stay, because the caller already runs them. Any other
        Tool Call fragment was never handed out or executed and is dropped. No
        ``finish_reason`` is set, so the result reads as an unfinished
        Assistant turn the next request can continue.
        """
        taken = [call for calls in self._taken_tool_calls.values() for call in calls]
        return self._assistant_fields(taken, None)

    def _assistant_fields(
        self, tool_calls: list[JsonObject], finish_reason: TerminalOutcome | None
    ) -> StreamingAssistantFields:
        answer = self._final_answer if finish_reason == TERMINAL_OUTCOME_STOP else None
        content, reasoning = self._finalize_text(answer)
        return StreamingAssistantFields(
            content=content,
            phase=self._phase if finish_reason is not None else None,
            reasoning=reasoning,
            reasoning_meta=self._reasoning_snapshot(),
            tool_calls=tool_calls or None,
            finish_reason=finish_reason,
            usage=self.usage,
            reasoning_timing=self.reasoning_timing,
            reasoning_summary=["".join(section) for section in self._reasoning_summary] or None,
        )

    def _finalize_text(self, answer: str | None) -> tuple[str | None, str | None]:
        raw_content = _joined_or_none(self._content_parts)
        content, reasoning = split_inline_reasoning(
            answer or raw_content, _joined_or_none(self._reasoning_parts)
        )
        # Find the actual answer in the streamed text, after any commentary
        # and inline Reasoning. A terminal snapshot can contain text for which
        # no matching streamed timing was observed.
        self._answer_content_span = None
        if raw_content != content:
            start = raw_content.rfind(content) if raw_content and content else 0
            self._answer_content_span = (
                (start, start + len(content or "")) if start >= 0 else (0, 0)
            )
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
        payload: JsonObject = {"content_delta": text}
        if delta.get("starts_message") is True:
            payload["starts_message"] = True
        return StreamingVisibleDelta(event_type=ASSISTANT_OUTPUT_DELTA_EVENT, payload=payload)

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
            _ToolCallFragments(synthetic_id_suffix=synthetic_id_suffix),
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
        outcome = terminal_outcome_from_response({"terminal_outcome": reason})
        if self._tool_calls and self._finish_reason not in (None, outcome):
            # A repeated accounting frame may restate a finish. A conflicting
            # finish cannot turn refused or incomplete Calls into work.
            outcome = TERMINAL_OUTCOME_UNKNOWN
        self._finish_reason = outcome
        self._final_answer = _optional_delta_string(delta, "final_answer") or None
        self._phase = _optional_delta_string(delta, "phase") or None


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
    timer = _StreamReadTimer(timeout_seconds, progress_timeout_seconds, deadline, time.monotonic)
    try:
        while True:
            try:
                chunk = await timer.next_chunk(iterator)
            except StopAsyncIteration:
                return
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


def _joined_or_none(parts: list[str]) -> str | None:
    if not parts:
        return None
    return "".join(parts)
