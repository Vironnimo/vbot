"""Stateful Messages stream decoding into canonical Provider deltas."""

from __future__ import annotations

import json
from collections.abc import Callable
from io import StringIO
from typing import Any

from core.providers._messages_constants import (
    ANTHROPIC_ERROR_STOP_REASONS,
    ANTHROPIC_STOP_REASONS,
    ANTHROPIC_TOOL_STOP_REASONS,
    ANTHROPIC_TRUNCATED_STOP_REASONS,
    REASONING_META_CONTENT_BLOCKS,
    TEXT_BLOCK_TYPE,
    THINKING_BLOCK_TYPE,
    TOOL_USE_BLOCK_TYPE,
)
from core.providers._messages_wire import (
    _is_supported_reasoning_block,
    extract_anthropic_usage,
)
from core.providers._opencode_usage import merge_opencode_usage
from core.providers._tool_calls import claim_tool_call_id
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_ERROR,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TerminalOutcome,
)
from core.providers.errors import ProviderError, classify_in_band_error_type
from core.providers.reasoning import reasoning_token_count
from core.usage import request_token_count


def messages_terminal_outcome(stop_reason: Any, *, has_tool_calls: bool) -> TerminalOutcome:
    """Return the canonical terminal outcome of a Messages ``stop_reason``.

    Streams and completed responses of every Messages wire map it alike.
    """
    if not isinstance(stop_reason, str):
        return TERMINAL_OUTCOME_UNKNOWN
    if stop_reason in ANTHROPIC_TOOL_STOP_REASONS:
        return TERMINAL_OUTCOME_TOOL_CALLS
    if stop_reason in ANTHROPIC_STOP_REASONS:
        return TERMINAL_OUTCOME_TOOL_CALLS if has_tool_calls else TERMINAL_OUTCOME_STOP
    if stop_reason in ANTHROPIC_TRUNCATED_STOP_REASONS:
        return TERMINAL_OUTCOME_OUTPUT_TRUNCATED
    if stop_reason == "refusal":
        return TERMINAL_OUTCOME_CONTENT_FILTERED
    if stop_reason in ANTHROPIC_ERROR_STOP_REASONS:
        return TERMINAL_OUTCOME_ERROR
    return TERMINAL_OUTCOME_UNKNOWN


class AnthropicMessagesStreamDecoder:
    """Normalize one Anthropic Messages SSE stream into vBot deltas.

    Anthropic owns the shared Messages wire protocol. Providers exposing a
    compatible endpoint can configure the few places where their contract
    differs without maintaining a second event state machine.
    """

    def __init__(
        self,
        *,
        error_detail: Callable[[dict[str, Any]], str] | None = None,
        reasoning_block_normalizer: Callable[[Any], dict[str, Any]] | None = None,
        text_delta_in_thinking: bool = False,
        drop_stopped_reasoning_block: bool = False,
    ) -> None:
        self.content_blocks_by_index: dict[int, dict[str, Any]] = {}
        self._used_ids: set[str] = set()
        self.reasoning_meta_blocks: list[dict[str, Any]] = []
        # Cumulative raw Messages usage counters seen so far in the stream.
        self._usage: dict[str, Any] = {}
        self._error_detail = error_detail or self._anthropic_error_detail
        self._reasoning_block_normalizer = reasoning_block_normalizer or self._copy_reasoning_block
        self._text_delta_in_thinking = text_delta_in_thinking
        self._drop_stopped_reasoning_block = drop_stopped_reasoning_block

    def normalize(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize one parsed Messages event while retaining stream state."""

        event_type = event.get("type")
        if event_type == "ping":
            # Keep the transport alive without acknowledging Model output.
            return [{"type": "heartbeat"}]
        if event_type == "error":
            raise self._stream_error(event)
        if event_type == "message_start":
            message = event.get("message")
            self._merge_usage(message.get("usage") if isinstance(message, dict) else None)
            # Report input and cache counters at once, so they survive a stream
            # that ends before its terminal usage; output follows at the end.
            return self._usage_delta(include_output=False)
        if event_type == "content_block_start":
            return self._normalize_content_block_start(event)
        if event_type == "content_block_delta":
            return self._normalize_content_block_delta(event)
        if event_type == "content_block_stop":
            return self._normalize_content_block_stop(event)
        if event_type == "message_delta":
            return self._normalize_message_delta(event)
        return []

    def _stream_error(self, event: dict[str, Any]) -> ProviderError:
        """Classify an in-stream ``error`` event by its documented ``error.type``.

        The stream already returned HTTP 200, so the type is the only status
        evidence: ``overloaded_error``/``api_error`` and rate-limit/timeout
        types are retryable, request/auth/permission/billing types stay fatal,
        and an unknown type stays fatal.
        """

        error = event.get("error")
        error_type = error.get("type") if isinstance(error, dict) else None
        return classify_in_band_error_type(
            self._error_detail(event),
            classifier=error_type if isinstance(error_type, str) and error_type else None,
        )

    @staticmethod
    def _anthropic_error_detail(event: dict[str, Any]) -> str:
        error_info = event.get("error", {})
        message = (error_info.get("message") if isinstance(error_info, dict) else None) or str(
            event
        )
        return f"Provider stream error: {message}"

    @staticmethod
    def _copy_reasoning_block(block: Any) -> dict[str, Any]:
        return dict(block) if _is_supported_reasoning_block(block) else {}

    def _merge_usage(self, usage: Any) -> None:
        """Fold one event's cumulative counters into the stream's usage.

        Messages streams report usage cumulatively: ``message_start`` carries
        the input and cache counters, ``message_delta`` the output and, at
        some compatible gateways, a repeated or more authoritative input
        snapshot. A counter that an event omits or sends malformed keeps its
        earlier value, so input and its cache shares always stay consistent.
        """
        if not isinstance(usage, dict):
            return
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            if (count := request_token_count(usage.get(key))) is not None:
                self._usage[key] = count
        if (thinking := reasoning_token_count(usage)) is not None:
            self._usage["output_tokens_details"] = {"thinking_tokens": thinking}
        if isinstance(extension := usage.get("opencode"), dict):
            self._usage["opencode"] = merge_opencode_usage(self._usage.get("opencode"), extension)
        if usage.get("cost") is not None:
            self._usage["cost"] = usage["cost"]

    def _usage_delta(self, *, include_output: bool) -> list[dict[str, Any]]:
        normalized = extract_anthropic_usage({"usage": self._usage}) or {}
        # Messages streams sometimes start at zero even for a nonempty request.
        if normalized.get("input_tokens") == 0:
            normalized.pop("input_tokens")
        if not include_output:
            normalized.pop("output_tokens", None)
            normalized.pop("reasoning_tokens", None)
        return [{"type": "usage", **normalized}] if normalized else []

    def _normalize_content_block_start(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        index = self._stream_index(event)
        content_block = event.get("content_block")
        if index is None or not isinstance(content_block, dict):
            return []

        block_type = content_block.get("type")
        block_state: dict[str, Any] = {"type": block_type}
        if block_type == TOOL_USE_BLOCK_TYPE:
            tool_call_id = claim_tool_call_id(
                self._used_ids, content_block.get("id"), f"tool_call_{index}"
            )
            name = content_block.get("name")
            block_state["id"] = tool_call_id
            block_state["name"] = name if isinstance(name, str) else ""
            # Compatible gateways can supply complete input here instead of
            # fragments. Defer it so a subsequent delta cannot duplicate it.
            block_state["initial_input"] = content_block.get("input")
            self.content_blocks_by_index[index] = block_state
            # An empty/malformed name is still an addressable Tool attempt.
            # Register its identity even if no argument fragments follow, so
            # canonical finalization can reject it without losing its Result.
            return [
                {
                    "type": "tool_call_delta",
                    "id": tool_call_id,
                    "name_delta": block_state["name"],
                    "arguments_delta": "",
                }
            ]

        reasoning_block = self._reasoning_block_normalizer(content_block)
        if reasoning_block:
            block_state["block"] = reasoning_block
        self.content_blocks_by_index[index] = block_state
        if block_type == TEXT_BLOCK_TYPE:
            return self._normalize_text_delta(content_block, block_state)
        return [{"type": "model_progress"}] if reasoning_block else []

    def _normalize_content_block_delta(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        index = self._stream_index(event)
        delta = event.get("delta")
        if index is None or not isinstance(delta, dict):
            return []

        block_state = self.content_blocks_by_index.get(index, {})
        delta_type = delta.get("type")
        if delta_type == "text_delta":
            return self._normalize_text_delta(delta, block_state)
        if delta_type == "thinking_delta":
            return self._normalize_thinking_delta(delta, block_state)
        if delta_type == "signature_delta":
            self._apply_signature_delta(delta, block_state)
            return []
        if delta_type == "input_json_delta":
            return self._normalize_tool_input_delta(delta, block_state)
        return []

    def _normalize_content_block_stop(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        index = self._stream_index(event)
        if index is None:
            return []
        block_state = self.content_blocks_by_index.get(index, {})
        if block_state.get("type") == TOOL_USE_BLOCK_TYPE:
            return self._pending_tool_input(block_state)
        block = block_state.get("block")
        if isinstance(block, dict):
            for key in ("thinking", "text"):
                if (parts := block_state.pop(key, None)) is not None:
                    block[key] = parts.getvalue()
        reasoning_block = self._reasoning_block_normalizer(block)
        if not reasoning_block:
            return []

        self.reasoning_meta_blocks.append(reasoning_block)
        if self._drop_stopped_reasoning_block:
            self.content_blocks_by_index.pop(index, None)
        return [
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    REASONING_META_CONTENT_BLOCKS: [
                        dict(meta_block) for meta_block in self.reasoning_meta_blocks
                    ]
                },
            }
        ]

    def _normalize_message_delta(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        normalized_deltas: list[dict[str, Any]] = []
        delta = event.get("delta")
        if isinstance(delta, dict):
            stop_reason = delta.get("stop_reason")
            if stop_reason is not None:
                # Some gateways omit content_block_stop. These fragments and
                # the finish are one event, not evidence of progress past a Call.
                for state in self.content_blocks_by_index.values():
                    for fragment in self._pending_tool_input(state):
                        fragment["defer_tool_calls"] = True
                        normalized_deltas.append(fragment)
                normalized_deltas.append(
                    {
                        "type": "finish",
                        "reason": messages_terminal_outcome(
                            stop_reason,
                            has_tool_calls=self._has_stream_tool_calls(),
                        ),
                    }
                )

        usage = event.get("usage")
        if isinstance(usage, dict):
            self._merge_usage(usage)
            normalized_deltas.extend(self._usage_delta(include_output=True))
        return normalized_deltas

    def _normalize_text_delta(
        self,
        delta: dict[str, Any],
        block_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        text = delta.get("text")
        if not isinstance(text, str) or not text:
            return []
        if self._text_delta_in_thinking and block_state.get("type") == THINKING_BLOCK_TYPE:
            self._append_reasoning_fragment(block_state, "text", text)
            return [{"type": "reasoning_delta", "text": text}]
        return [{"type": "content_delta", "text": text}]

    def _normalize_thinking_delta(
        self,
        delta: dict[str, Any],
        block_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        thinking = delta.get("thinking")
        if not isinstance(thinking, str) or not thinking:
            return []
        self._append_reasoning_fragment(block_state, "thinking", thinking)
        return [{"type": "reasoning_delta", "text": thinking}]

    @staticmethod
    def _append_reasoning_fragment(block_state: dict[str, Any], key: str, fragment: str) -> None:
        block = block_state.get("block")
        if isinstance(block, dict):
            parts = block_state.get(key)
            if parts is None:
                parts = block_state[key] = StringIO()
                parts.write(str(block.get(key, "")))
            parts.write(fragment)

    @staticmethod
    def _apply_signature_delta(
        delta: dict[str, Any],
        block_state: dict[str, Any],
    ) -> None:
        signature = delta.get("signature")
        block = block_state.get("block")
        if isinstance(signature, str) and signature and isinstance(block, dict):
            block["signature"] = signature

    @staticmethod
    def _pending_tool_input(block_state: dict[str, Any]) -> list[dict[str, Any]]:
        initial = block_state.pop("initial_input", None)
        if initial is None or initial == {}:
            return []
        text = initial if isinstance(initial, str) else json.dumps(initial, ensure_ascii=False)
        return AnthropicMessagesStreamDecoder._normalize_tool_input_delta(
            {"partial_json": text}, block_state
        )

    @staticmethod
    def _normalize_tool_input_delta(
        delta: dict[str, Any],
        block_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if block_state.get("type") != TOOL_USE_BLOCK_TYPE:
            return []
        arguments_delta = delta.get("partial_json")
        if not isinstance(arguments_delta, str):
            arguments_delta = delta.get("input_delta")
        if not isinstance(arguments_delta, str) or not arguments_delta:
            return []
        block_state.pop("initial_input", None)
        tool_call_id = block_state.get("id")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            return []
        return [
            {
                "type": "tool_call_delta",
                "id": tool_call_id,
                "name_delta": "",
                "arguments_delta": arguments_delta,
            }
        ]

    @staticmethod
    def _stream_index(event: dict[str, Any]) -> int | None:
        index = event.get("index")
        return index if isinstance(index, int) else None

    def _has_stream_tool_calls(self) -> bool:
        return any(
            block.get("type") == TOOL_USE_BLOCK_TYPE
            for block in self.content_blocks_by_index.values()
        )
