"""Canonical history, media and SDK event translation for Claude Agent."""

from __future__ import annotations

import contextlib
import copy
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any, TextIO

from core.attachments.images import PixelExactImageData
from core.models.pricing import nonnegative_amount
from core.providers._claude_agent_usage import _WINDOWS
from core.providers._messages_constants import REASONING_META_CONTENT_BLOCKS
from core.providers._messages_stream import messages_terminal_outcome
from core.providers._native_agent_wire import calls, visible_message
from core.providers._usage_parsers import _epoch_to_iso
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    canonical_tool_result_is_error,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.anthropic_compatible import extract_anthropic_usage
from core.providers.errors import (
    ClaudeAgentAccessError,
    ClaudeAgentLoginRequiredError,
    ProviderContextOverflowError,
    ProviderError,
    ProviderRequestTooLargeError,
    ProviderUsageLimitError,
    context_overflow_error,
)
from core.usage import request_token_count, set_request_token_sum

JsonObject = dict[str, Any]

#: Tool Call ids the Messages API accepts.
_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BLOCK_ORDER = "claude_block_order"


def record(value: Any) -> JsonObject:
    """Read SDK dataclasses and fake wire records through the same private seam."""
    if isinstance(value, dict):
        return value
    if is_dataclass(value) and not isinstance(value, type):

        def convert(item: Any) -> Any:
            if is_dataclass(item) and not isinstance(item, type):
                return record(item)
            if isinstance(item, list):
                return [convert(child) for child in item]
            if isinstance(item, dict):
                return {key: convert(child) for key, child in item.items()}
            return item

        result = {entry.name: convert(getattr(value, entry.name)) for entry in fields(value)}
        result.setdefault("type", type(value).__name__)
        return result
    raise ProviderError("Claude Code returned an unsupported message", retryable=False)


def kind(value: JsonObject) -> str:
    raw = value.get("type", "")
    mapping = {
        "StreamEvent": "stream_event",
        "AssistantMessage": "assistant",
        "ResultMessage": "result",
        "ConversationResetMessage": "conversation_reset",
        "SystemMessage": "system",
        "UserMessage": "user",
        "RateLimitEvent": "rate_limit_event",
    }
    return str(mapping.get(raw, raw))


def content_blocks(content: Any) -> list[JsonObject]:
    if not isinstance(content, list):
        return [{"type": "text", "text": str(content)}] if content else []
    blocks: list[JsonObject] = []
    for block in content:
        if not isinstance(block, Mapping):
            raise ProviderError("Unsupported Claude Agent content block", retryable=False)
        block_type = block.get("type")
        if block_type == "text":
            blocks.append({"type": "text", "text": str(block.get("text", ""))})
        elif block_type in {"media", "document"} and "source" not in block:
            mime = block.get("media_type")
            data = block.get("base64")
            if mime not in {
                "image/png",
                "image/jpeg",
                "image/gif",
                "image/webp",
                "application/pdf",
            } or not isinstance(data, str):
                raise ProviderError(
                    "Claude Agent supports images and PDF documents", retryable=False
                )
            blocks.append(
                {
                    "type": "document" if mime == "application/pdf" else "image",
                    "source": {"type": "base64", "media_type": mime, "data": data},
                }
            )
        elif block_type in {"image", "document"} and isinstance(block.get("source"), Mapping):
            blocks.append(copy.deepcopy(dict(block)))
        else:
            raise ProviderError("Unsupported Claude Agent content type", retryable=False)
    return blocks


def prompt_content(messages: Sequence[Mapping[str, Any]]) -> list[JsonObject]:
    """The next user input as native blocks; earlier history lives in the transcript."""
    return [
        block
        for message in messages
        for block in content_blocks(message.get("content", ""))
        if not _empty_text(block)
    ]


def _empty_text(block: Mapping[str, Any]) -> bool:
    # The Messages API rejects empty text blocks.
    return block.get("type") == "text" and not block.get("text")


def tool_result_blocks(message: Mapping[str, Any]) -> list[JsonObject]:
    native = [{"type": "text", "text": tool_result_text(message.get("content", ""))}]
    native.extend(content_blocks(tool_result_content_blocks(message)))
    return native


def tool_result(message: Mapping[str, Any]) -> tuple[JsonObject, list[JsonObject] | None]:
    native = tool_result_blocks(message)
    failed = canonical_tool_result_is_error(message)
    mcp_content = []
    replacement = False
    for block in native:
        if block["type"] == "text":
            mcp_content.append(block)
        elif block["type"] == "image" and block["source"]["type"] == "base64":
            source = block["source"]
            # Claude Code can convert MCP screenshots to JPEG. Use the same
            # native blocks as restore via PostToolUse, without also sending
            # the pixels in the MCP result. Failed calls skip PostToolUse.
            if not failed and isinstance(source["data"], PixelExactImageData):
                return {"content": [native[0]], "isError": False}, native
            mcp_content.append(
                {"type": "image", "mimeType": source["media_type"], "data": source["data"]}
            )
        else:
            replacement = True
    return {
        "content": mcp_content,
        "isError": failed,
    }, native if replacement and not failed else None


def reasoning_blocks(reasoning_meta: Any) -> list[JsonObject]:
    """Signed Claude Reasoning blocks that the Messages API accepts back unchanged."""
    blocks = (
        reasoning_meta.get(REASONING_META_CONTENT_BLOCKS)
        if isinstance(reasoning_meta, Mapping)
        else None
    )
    result: list[JsonObject] = []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, Mapping):
            continue
        if (
            block.get("type") == "thinking"
            and isinstance(block.get("thinking"), str)
            and isinstance(block.get("signature"), str)
            and block["signature"]
        ):
            result.append(
                {"type": "thinking", "thinking": block["thinking"], "signature": block["signature"]}
            )
        elif (
            block.get("type") == "redacted_thinking"
            and isinstance(block.get("data"), str)
            and block["data"]
        ):
            result.append({"type": "redacted_thinking", "data": block["data"]})
    return result


def continuation_message(message: Mapping[str, Any]) -> JsonObject:
    """Include the same signed state in the live prefix check as in a restore."""
    result = visible_message(message)
    if message.get("role") == "assistant":
        meta = message.get("reasoning_meta")
        if isinstance(meta, Mapping) and (signed := reasoning_blocks(meta)):
            result["thinking"] = signed
            result[_BLOCK_ORDER] = meta.get(_BLOCK_ORDER)
    return result


def _assistant_blocks(
    visible: list[JsonObject], signed: list[JsonObject], order: Any
) -> list[JsonObject]:
    """Replay interleaved thinking without storing a second copy of text or arguments.

    Each text span records its character count. A changed projection or an
    older record must still send every current block exactly once.
    """
    fallback = signed + visible
    if not signed or not isinstance(order, list):
        return fallback
    text = "".join(block["text"] for block in visible if block["type"] == "text")
    tools = [block for block in visible if block["type"] == "tool_use"]
    restored: list[JsonObject] = []
    offset = tool = thinking = 0
    for item in order:
        if type(item) is int and 0 < item <= len(text) - offset:
            restored.append({"type": "text", "text": text[offset : offset + item]})
            offset += item
        elif item == "thinking" and thinking < len(signed):
            restored.append(signed[thinking])
            thinking += 1
        elif item == "tool_use" and tool < len(tools):
            restored.append(tools[tool])
            tool += 1
        else:
            return fallback
    if (offset, tool, thinking) != (len(text), len(tools), len(signed)):
        return fallback
    return restored


def native_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    tool_name: Callable[[str], str],
    reasoning: bool = True,
) -> list[JsonObject]:
    """Translate canonical history into the Messages API turns Claude Code resumes from.

    Consecutive turns of one role merge, Tool Results lead their user turn,
    signed Reasoning returns in its original position unless thinking is off for
    the request, and every Tool Call id
    becomes unique and wire-valid. Results without a Call cannot be sent and
    are dropped; Calls without a Result are a canonical history defect.
    """
    native: list[JsonObject] = []
    used_ids: set[str] = set()
    open_calls: dict[str, list[str]] = {}

    def close_calls() -> None:
        if any(open_calls.values()):
            raise ProviderError(
                "Claude Agent received Tool Calls without Tool Results.", retryable=False
            )
        open_calls.clear()

    def append(role: str, blocks: list[JsonObject]) -> None:
        if not blocks:
            return
        if native and native[-1]["role"] == role:
            merged = native[-1]["content"] + blocks
            if role == "user":
                merged = [block for block in merged if block["type"] == "tool_result"] + [
                    block for block in merged if block["type"] != "tool_result"
                ]
            native[-1]["content"] = merged
        else:
            native.append({"role": role, "content": blocks})

    for message in messages:
        role = message.get("role")
        if role == "assistant":
            close_calls()
            visible: list[JsonObject] = []
            content = message.get("content")
            if isinstance(content, str) and content:
                visible.append({"type": "text", "text": content})
            elif isinstance(content, list):
                visible.extend(
                    {"type": "text", "text": block["text"]}
                    for block in content
                    if isinstance(block, Mapping)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                    and block["text"]
                )
            for call in calls(message):
                call_id = str(call.get("id") or "")
                native_id = call_id
                if not _NATIVE_ID.fullmatch(native_id) or native_id in used_ids:
                    native_id = f"toolu_vbot_{len(used_ids)}"
                    while native_id in used_ids:
                        native_id += "_"
                used_ids.add(native_id)
                open_calls.setdefault(call_id, []).append(native_id)
                arguments = call.get("arguments")
                visible.append(
                    {
                        "type": "tool_use",
                        "id": native_id,
                        "name": tool_name(str(call.get("name") or "")),
                        "input": arguments if isinstance(arguments, dict) else {"input": arguments},
                    }
                )
            if visible:
                # Reasoning alone is no Assistant turn.
                meta = message.get("reasoning_meta")
                signed = reasoning_blocks(meta) if reasoning else []
                order = meta.get(_BLOCK_ORDER) if isinstance(meta, Mapping) else None
                append("assistant", _assistant_blocks(visible, signed, order))
        elif role == "tool":
            waiting = open_calls.get(str(message.get("tool_call_id")))
            if not waiting:
                continue
            result: JsonObject = {
                "type": "tool_result",
                "tool_use_id": waiting.pop(0),
            }
            if canonical_tool_result_is_error(message):
                result["is_error"] = True
            blocks = [block for block in tool_result_blocks(message) if not _empty_text(block)]
            if blocks:
                result["content"] = blocks
            append("user", [result])
        elif role == "user":
            append("user", prompt_content([message]))
    if native and native[-1]["role"] == "user":
        close_calls()
    return native


@dataclass(frozen=True)
class Restore:
    """How a new native process continues canonical history.

    ``prompt`` is the next user input. An empty block list starts a turn from
    the Tool Results at the end of the transcript.
    """

    transcript: list[JsonObject]
    prompt: list[JsonObject]


def restore(
    messages: Sequence[Mapping[str, Any]],
    *,
    tool_name: Callable[[str], str],
    reasoning: bool = True,
) -> Restore:
    native = native_messages(messages, tool_name=tool_name, reasoning=reasoning)
    if not native or native[-1]["role"] != "user":
        raise ProviderError("Claude Agent received no new conversation input.", retryable=False)
    tail = native.pop()["content"]
    results = [block for block in tail if block["type"] == "tool_result"]
    if results:
        # Some CLI versions drop text mixed into the last restored Result
        # turn. Send that Steer as live input after the Tool Results are loaded.
        native.append({"role": "user", "content": results})
    return Restore(native, [block for block in tail if block["type"] != "tool_result"])


def write_transcript(
    stream: TextIO, messages: Sequence[Mapping[str, Any]], *, session_id: str, cwd: str, model: str
) -> str:
    """Write the native turns one at a time and return the final entry's UUID.

    The entry layout is Claude Code's own and not a public SDK contract; the
    minimal fields here are what its loader needs to rebuild the turns.
    """
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    parent: str | None = None
    for index, message in enumerate(messages):
        entry_id = str(uuid.uuid4())
        content = message["content"]
        body: JsonObject = (
            {"role": "user", "content": content}
            if message["role"] == "user"
            else {
                "id": f"msg_vbot_{index}",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": content,
                "stop_reason": (
                    "tool_use"
                    if any(block["type"] == "tool_use" for block in content)
                    else "end_turn"
                ),
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        )
        stream.write(
            json.dumps(
                {
                    "parentUuid": parent,
                    "isSidechain": False,
                    "type": message["role"],
                    "message": body,
                    "uuid": entry_id,
                    "timestamp": now,
                    "sessionId": session_id,
                    "cwd": cwd,
                    "userType": "external",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        stream.write("\n")
        parent = entry_id
    assert parent is not None  # Only a nonempty history gets a transcript.
    return parent


def _remember_count(counters: JsonObject, key: str, value: int) -> None:
    # A bad snapshot cannot displace a valid reading or prevent a later correction.
    previous = request_token_count(counters.get(key))
    if previous is None:
        counters[key] = value
    elif request_token_count(value) is not None:
        counters[key] = max(previous, value)


def _http_error_status(value: Any) -> int | None:
    return value if type(value) is int and 400 <= value <= 599 else None


_ABORTED_TURNS = ("aborted_streaming", "aborted_tools")


def _retry_delta(message: JsonObject) -> JsonObject:
    info = message.get("data", message)
    if not isinstance(info, Mapping):
        return {"type": "provider_retry", "error_kind": "provider_error"}
    status = _http_error_status(info.get("error_status"))
    category = info.get("error")
    if category == "rate_limit" or status == 429:
        error_kind = "rate_limit"
    elif category == "overloaded" or status == 529:
        error_kind = "provider_overloaded"
    elif isinstance(info.get("no_response"), Mapping) or status in (408, 504):
        error_kind = "timeout"
    else:
        error_kind = "provider_error"
    delta: JsonObject = {"type": "provider_retry", "error_kind": error_kind}
    attempt, maximum = info.get("attempt"), info.get("max_retries")
    if type(attempt) is int and type(maximum) is int and 1 <= attempt <= maximum < 2**53:
        delta.update(attempt=attempt, max_attempts=maximum)
    delay = info.get("retry_delay_ms")
    if type(delay) is int and 0 <= delay < 2**53:
        delta["delay_seconds"] = delay / 1000
    return delta


@dataclass(frozen=True)
class ResultCost:
    """The SDK's cumulative price estimate at a native turn boundary."""

    session_id: str
    total_usd: float


def _estimated_cost(billing_source: str, sdk_estimate: Any) -> JsonObject:
    estimate = nonnegative_amount(sdk_estimate)
    if estimate:
        # The SDK computes this from local prices. It never gives us a charge.
        return {
            "amount_usd": estimate,
            "source": "provider",
            "estimated": True,
            "billing_source": billing_source,
        }
    return {
        "amount_usd": None,
        "source": "unknown",
        "reason": "missing_billing",
        "billing_source": billing_source,
    }


def _unparsed_tool_input(arguments: Any) -> bool:
    """Match Claude Code's parse error envelope, not a user argument with the same name."""
    if not isinstance(arguments, dict) or len(arguments) != 1:
        return False
    error = arguments.get("__unparsedToolInput")
    return (
        isinstance(error, dict)
        and isinstance(error.get("raw"), str)
        and type(error.get("len")) is int
    )


@dataclass
class _ToolInput:
    """Join the SDK ToolUseBlock to its matching stream boundary in either order."""

    index: int
    call_id: str
    name: str
    call: JsonObject | None = None
    stopped: bool = False


class StreamState:
    """One vBot Model step, even while the native Claude turn spans Tools."""

    def __init__(
        self,
        names: Mapping[str, str],
        *,
        subscription: bool,
        fresh_native_turn: bool = False,
        prior_result_cost: ResultCost | None = None,
        display_timezone: tzinfo = UTC,
    ) -> None:
        self.names = names
        self.display_timezone = display_timezone
        self.subscription = subscription
        self._fresh_native_turn = fresh_native_turn
        self._prior_result_cost = prior_result_cost
        self.result_cost: ResultCost | None = None
        self._cost_reset = False
        self._native_retried = False
        self.text = ""
        self.reasoning = ""
        self.calls: list[JsonObject] = []
        self.streamed: set[str] = set()
        self.message_id = ""
        self.stop_reason: str | None = None
        self.usage: JsonObject = {}
        self._usage_by_message: dict[str, JsonObject] = {}
        self._overage_observed: set[bool] = set()
        self.error_code: str | None = None
        self.rate_limit: JsonObject = {}
        self._reasoning_blocks: list[JsonObject] = []
        self._open_reasoning: dict[Any, JsonObject] = {}
        self._order: list[str | int] = []
        self._open_tool: _ToolInput | None = None
        self._cut_tool = False

    def _tool_block(self, block: JsonObject, parts: list[JsonObject]) -> None:
        tool = self._open_tool
        if self._cut_tool:
            raise ProviderError("Claude Code cut off a Tool input.", retryable=False)
        if tool is not None and (
            tool.call is not None
            or (tool.call_id, tool.name) != (block.get("id"), block.get("name"))
        ):
            raise ProviderError("Claude Code returned mismatched Tool input.", retryable=False)
        name = self.names.get(str(block.get("name", "")))
        arguments = block.get("input", {})
        if name is None or _unparsed_tool_input(arguments):
            # Claude Code rejects unoffered Tools and invalid JSON itself and
            # can follow up with another API message. There is no MCP Call.
            self._open_tool = None
            return
        call = {"id": block.get("id"), "name": name, "arguments": arguments}
        if tool is None or tool.stopped:
            # Complete SDK responses can also arrive without partial events.
            parts.append(self._complete_call(call))
        else:
            tool.call = call

    def _complete_call(self, call: JsonObject) -> JsonObject:
        self._open_tool = None
        self.calls.append(call)
        self._order.append("tool_use")
        return {
            "type": "tool_call_delta",
            "id": call["id"],
            "name_delta": call["name"],
            "arguments_delta": json.dumps(call["arguments"], sort_keys=True),
            "streamed": False,
        }

    def _begin_message(
        self, message_id: str, parts: list[JsonObject], *, start: bool = False
    ) -> None:
        if start or message_id != self.message_id:
            tool = self._open_tool
            if self.calls or (tool is not None and (tool.call is not None or not start)):
                # Never let another API message finish a pending Call.
                raise ProviderError("Claude Code cut off a Tool input.", retryable=False)
            self._open_tool = None
            self._cut_tool = False
            self.stop_reason = None
            self.error_code = None
        self.message_id = message_id
        if message_id not in self._usage_by_message:
            self._usage_by_message[message_id] = {}
            if len(self._usage_by_message) > 1:
                # The native harness dispatched another API request internally.
                # Its output may arrive without counters or an observable start.
                self.usage["last_request_usage"] = {}
                parts.append({"type": "usage", "last_request_usage": {}})
                # Signed Reasoning belongs to the API message that produced it.
                self._open_reasoning.clear()
                if self._reasoning_blocks:
                    self._reasoning_blocks = []
                    self._order = [part for part in self._order if part != "thinking"]
                    parts.append(self._reasoning_meta())

    def _add_text(self, text: str, *, start: bool = False) -> None:
        self.text += text
        if start or not self._order or not isinstance(self._order[-1], int):
            self._order.append(len(text))
        else:
            self._order[-1] += len(text)

    def _layout(self) -> JsonObject:
        if not self._reasoning_blocks:
            return {}
        order = [part for part in self._order if part]
        default: list[str | int] = ["thinking"] * len(self._reasoning_blocks)
        if self.text:
            default.append(len(self.text))
        default.extend(["tool_use"] * len(self.calls))
        return {_BLOCK_ORDER: order} if order != default else {}

    def _reasoning_meta(self) -> JsonObject:
        return {
            "type": "reasoning_meta",
            "reasoning_meta": {
                REASONING_META_CONTENT_BLOCKS: copy.deepcopy(self._reasoning_blocks)
            },
        }

    def _keep_reasoning(self, block: JsonObject, parts: list[JsonObject]) -> None:
        signed = reasoning_blocks({REASONING_META_CONTENT_BLOCKS: [block]})
        if signed:
            self._reasoning_blocks.extend(signed)
            self._order.append("thinking")
            parts.append(self._reasoning_meta())

    def update_usage(self, raw: Any) -> JsonObject | None:
        if not isinstance(raw, dict):
            return None
        counters = self._usage_by_message.setdefault(self.message_id, {})
        for key, value in raw.items():
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                _remember_count(counters, key, value)
            elif key == "output_tokens_details" and isinstance(value, dict):
                thinking = value.get("thinking_tokens")
                if isinstance(thinking, int) and not isinstance(thinking, bool) and thinking >= 0:
                    saved = counters.setdefault(key, {})
                    _remember_count(saved, "thinking_tokens", thinking)
        normalized = extract_anthropic_usage({"usage": counters})
        if normalized is None:
            return None
        if len(self._usage_by_message) > 1:
            # The SDK reports message start on receipt. The dispatch time of this
            # internal Model request is unavailable to the Chat timer.
            normalized["last_request_usage"] = dict(normalized)
            normalized_calls = [
                extract_anthropic_usage({"usage": value}) or {}
                for value in self._usage_by_message.values()
            ]
            for field in (
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
            ):
                values = [item[field] for item in normalized_calls if field in item]
                if values:
                    set_request_token_sum(normalized, field, values)
        self.usage = {**normalized, **self._usage_cost()}
        return {"type": "usage", **self.usage}

    def _usage_cost(self, *, sdk_estimate: Any = None) -> JsonObject:
        if not self.subscription:
            # An API key or cloud credential pays for every request of this process.
            cost = _estimated_cost("api", sdk_estimate)
        elif True in self._overage_observed:
            cost = _estimated_cost(
                "extra_usage", sdk_estimate if self._overage_observed == {True} else None
            )
        elif self._overage_observed == {False} and len(self._usage_by_message) == 1:
            cost = {"amount_usd": 0.0, "source": "provider", "billing_source": "subscription"}
        else:
            cost = {
                "amount_usd": None,
                "source": "unknown",
                "reason": "missing_billing",
                "billing_source": "subscription_unknown",
            }
        return {"cost": cost}

    def result_usage(self, message: JsonObject) -> JsonObject | None:
        """Settle step Usage before the Result succeeds or raises."""
        self.result_cost = self._result_cost(message)
        single_call = (
            message.get("parent_tool_use_id") is None
            and type(message.get("num_turns")) is int
            and message["num_turns"] == 1
            and len(self._usage_by_message) <= 1
        )
        # A Result counter can complete measured Usage, but cannot prove an API
        # message was observed before the Result or how many attempts it took.
        estimate = (
            self._single_request_estimate()
            if single_call and self.message_id and len(self._usage_by_message) == 1
            else None
        )
        if single_call:
            self.update_usage(message.get("usage"))
        cost = self._usage_cost(sdk_estimate=estimate)
        if cost:
            self.usage.update(cost)
        return {"type": "usage", **self.usage} if self.usage else None

    def _result_failed(self, message: JsonObject) -> bool:
        # terminal_reason describes the native loop, stop_reason the Model.
        # The SDK can flag a refusal without repeating its reason in the Result.
        terminal = message.get("terminal_reason")
        if (
            message.get("subtype") != "success"
            or _http_error_status(message.get("api_error_status")) is not None
            or terminal in _ABORTED_TURNS
            or terminal == "prompt_too_long"
        ):
            return True
        return bool(message.get("is_error")) and (
            terminal not in (None, "completed")
            or self.error_code is not None
            or (message.get("stop_reason") or self.stop_reason) != "refusal"
        )

    def _result_cost(self, message: JsonObject) -> ResultCost | None:
        if self._result_failed(message) or message.get("parent_tool_use_id"):
            return None
        session_id = message.get("session_id")
        total = nonnegative_amount(message.get("total_cost_usd"))
        if not isinstance(session_id, str) or not session_id or not total:
            return None
        previous = self._prior_result_cost
        if (
            previous
            and not self._cost_reset
            and session_id == previous.session_id
            and total < previous.total_usd
        ):
            # A decreasing total for the same conversation cannot form either
            # side of a comparison without an observed reset boundary.
            return None
        return ResultCost(session_id, total)

    def _single_request_estimate(self) -> float | None:
        result = self.result_cost
        if result is None or self._cost_reset or self._native_retried or self.calls:
            return None
        if self._fresh_native_turn:
            return result.total_usd
        previous = self._prior_result_cost
        if previous is not None and previous.session_id == result.session_id:
            return result.total_usd - previous.total_usd
        return None

    def _emit_cost_change(self, parts: list[JsonObject]) -> None:
        cost = self._usage_cost()
        if cost and cost["cost"] != self.usage.get("cost"):
            self.usage.update(cost)
            parts.append({"type": "usage", **cost})

    def _consume_rate_limit(self, info: object, parts: list[JsonObject]) -> None:
        if not isinstance(info, dict):
            return
        status = info.get("status")
        self.rate_limit = info if status == "rejected" else {}
        if not self.subscription:
            return
        raw = info.get("raw")
        active = (raw if isinstance(raw, dict) else info).get("isUsingOverage")
        if active is True or (active is False and status in ("allowed", "allowed_warning")):
            self._overage_observed.add(active)
            if self._usage_by_message:
                # The event can follow streamed Usage for the same response.
                self._emit_cost_change(parts)
        if status != "allowed_warning":
            return
        window = info.get("rate_limit_type") or info.get("rateLimitType")
        warning: JsonObject = {"type": "usage_limit_warning", "provider": "claude-agent"}
        if isinstance(window, str) and window in _WINDOWS:
            warning["window"] = window
        resets_at = info.get("resets_at")
        if resets_at is None:
            resets_at = info.get("resetsAt")
        if (
            isinstance(resets_at, int | float)
            and not isinstance(resets_at, bool)
            and (reset := _epoch_to_iso(resets_at))
        ):
            warning["resets_at"] = reset
        parts.append(warning)

    def consume(self, message: JsonObject) -> list[JsonObject]:
        parts: list[JsonObject] = []
        message_kind = kind(message)
        if message.get("parent_tool_use_id") is not None:
            raise ProviderError(
                "Claude Code emitted an unexpected nested Agent response", retryable=False
            )
        if message_kind == "system" and message.get("subtype") == "api_retry":
            self._native_retried = True
            return [_retry_delta(message)]
        if message_kind == "system" and message.get("subtype") == "thinking_tokens":
            # A progress estimate can be all the SDK exposes during hidden
            # thinking. Only measured Usage belongs in the counters.
            data = message.get("data", message)
            increment = data.get("estimated_tokens_delta") if isinstance(data, Mapping) else None
            if (
                isinstance(increment, int | float)
                and not isinstance(increment, bool)
                and 0 < increment < 2**53
            ):
                return [{"type": "model_progress"}]
            return []
        if message_kind == "conversation_reset":
            self._cost_reset = True
            self._overage_observed.clear()
            if self._usage_by_message:
                self._emit_cost_change(parts)
        if message_kind == "rate_limit_event":
            self._consume_rate_limit(message.get("rate_limit_info"), parts)
        if message_kind == "stream_event":
            event = message.get("event", {})
            event_type = event.get("type")
            if event_type == "ping":
                return [{"type": "heartbeat"}]
            if event_type == "message_start":
                self._begin_message(event.get("message", {}).get("id", ""), parts, start=True)
                self.streamed.add(self.message_id)
                usage = self.update_usage(event.get("message", {}).get("usage"))
                if usage:
                    parts.append(usage)
                else:
                    self._emit_cost_change(parts)
            if event_type == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta" and delta.get("text"):
                    text = str(delta["text"])
                    self._add_text(text)
                    parts.append({"type": "content_delta", "text": text})
                elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                    text = str(delta["thinking"])
                    self.reasoning += text
                    parts.append({"type": "reasoning_delta", "text": text})
                    if (block := self._open_reasoning.get(event.get("index"))) is not None:
                        block["thinking"] = str(block.get("thinking", "")) + text
                elif delta.get("type") == "signature_delta":
                    if (block := self._open_reasoning.get(event.get("index"))) is not None:
                        block["signature"] = str(delta.get("signature") or "")
                elif delta.get("type") == "input_json_delta":
                    # A large Call can take longer than either stall window.
                    # Only the completed SDK ToolUseBlock supplies the Call.
                    fragment = delta.get("partial_json")
                    if isinstance(fragment, str) and fragment:
                        parts.append({"type": "model_progress"})
            if event_type == "content_block_stop":
                if (tool := self._open_tool) is not None and event.get("index") == tool.index:
                    tool.stopped = True
                    if tool.call is not None:
                        parts.append(self._complete_call(tool.call))
                    else:
                        parts.append({"type": "model_progress"})
                block = self._open_reasoning.pop(event.get("index"), None)
                if block is not None:
                    self._keep_reasoning(block, parts)
            if event_type == "message_delta":
                if (reason := event.get("delta", {}).get("stop_reason")) is not None:
                    self.stop_reason = reason
                usage = self.update_usage(event.get("usage"))
                if usage:
                    parts.append(usage)
            if event_type == "message_stop":
                outcome = messages_terminal_outcome(
                    self.stop_reason, has_tool_calls=bool(self.calls)
                )
                if self._open_tool is not None:
                    self._open_tool = None
                    if self.stop_reason is None and not self.calls:
                        # A dropped connection can yield a synthetic stop and
                        # a new native attempt, even without an api_retry event.
                        self._cut_tool = True
                        return parts
                    if outcome != TERMINAL_OUTCOME_OUTPUT_TRUNCATED:
                        raise ProviderError("Claude Code cut off a Tool input.", retryable=False)
                    parts.append({"type": "finish", "reason": outcome})
                elif self.calls:
                    parts.append({"type": "finish", "reason": outcome})
            if event_type == "content_block_start":
                block = event.get("content_block", {})
                if self._open_tool is not None:
                    raise ProviderError("Claude Code cut off a Tool input.", retryable=False)
                if block.get("type") == "tool_use":
                    self._open_tool = _ToolInput(
                        event.get("index", 0),
                        block.get("id", ""),
                        block.get("name", ""),
                    )
                    parts.append({"type": "model_progress"})
                if block.get("type") == "text":
                    text = str(block.get("text") or "")
                    self._add_text(text, start=True)
                    if text:
                        parts.append({"type": "content_delta", "text": text})
                elif block.get("type") == "thinking" and block.get("thinking"):
                    text = str(block["thinking"])
                    self.reasoning += text
                    parts.append({"type": "reasoning_delta", "text": text})
                if block.get("type") in {"thinking", "redacted_thinking"}:
                    # The SDK drops redacted blocks from AssistantMessages; keep them here.
                    self._open_reasoning[event.get("index")] = copy.deepcopy(dict(block))
        if message_kind == "assistant":
            if message.get("error"):
                self.error_code = message["error"]
                return parts
            raw = message.get("message", message)
            message_id = raw.get("id") or raw.get("message_id") or ""
            if message_id:
                self._begin_message(message_id, parts)
            if raw.get("stop_reason") is not None:
                self.stop_reason = raw["stop_reason"]
            usage = self.update_usage(raw.get("usage"))
            if usage:
                parts.append(usage)
            else:
                self._emit_cost_change(parts)
            for block in raw.get("content", []):
                block = record(block)
                block_type = block.get("type")
                block_type = {
                    "TextBlock": "text",
                    "ThinkingBlock": "thinking",
                    "ToolUseBlock": "tool_use",
                }.get(str(block_type), block_type)
                if block_type == "text" and message_id not in self.streamed:
                    text = str(block.get("text", ""))
                    self._add_text(text, start=True)
                    parts.append({"type": "content_delta", "text": text, "streamed": False})
                elif block_type == "thinking" and message_id not in self.streamed:
                    text = str(block.get("thinking", ""))
                    self.reasoning += text
                    parts.append({"type": "reasoning_delta", "text": text, "streamed": False})
                    self._keep_reasoning({**block, "type": "thinking"}, parts)
                elif block_type == "tool_use":
                    self._tool_block(block, parts)
        if message_kind == "result":
            if self._result_failed(message):
                self.raise_error(message)
            if self.calls or self._open_tool is not None or self._cut_tool:
                # Older native versions can omit message_stop on a cut stream.
                raise ProviderError(
                    "Claude Code ended before completing its Tool-call message.", retryable=False
                )
            stop_reason = message.get("stop_reason") or self.stop_reason
            reason = (
                messages_terminal_outcome(stop_reason, has_tool_calls=False)
                if stop_reason is not None
                else "stop"
            )
            parts.append({"type": "finish", "reason": reason})
        if parts and parts[-1]["type"] == "finish" and (layout := self._layout()):
            parts.insert(-1, {"type": "reasoning_meta", "reasoning_meta": layout})
        return parts

    def raise_error(self, message: JsonObject) -> None:
        status = _http_error_status(message.get("api_error_status"))
        error = self._terminal_error(message, status)
        error.status_code = status
        raise error

    def _terminal_error(self, message: JsonObject, status: int | None) -> ProviderError:
        if message.get("terminal_reason") in _ABORTED_TURNS:
            return ProviderError("Claude Code interrupted the turn.", retryable=False)
        if message.get("terminal_reason") == "prompt_too_long":
            return ProviderContextOverflowError(
                "Claude Code rejected input beyond its Context window."
            )
        if status in {None, 400, 422} and self.error_code in {None, "invalid_request"}:
            details = [message.get("result"), *(message.get("errors") or [])]
            for detail in details:
                if isinstance(detail, str) and context_overflow_error(
                    detail, classifier=self.error_code
                ):
                    # Do not forward native errors, which can echo request content.
                    return ProviderContextOverflowError(
                        "Claude Code rejected input beyond its Context window."
                    )
        if self.error_code == "model_not_found":
            return ClaudeAgentAccessError("model_unavailable")
        if self.error_code == "account_on_hold":
            return ClaudeAgentAccessError("account_on_hold")
        if self.error_code == "oauth_org_not_allowed":
            return ClaudeAgentAccessError("permission_denied")
        if self.error_code == "billing_error" or status == 402:
            return ClaudeAgentAccessError("billing_error")
        # Claude Code reports a revoked login as HTTP 403 with authentication_failed.
        if status == 401 or self.error_code in ("authentication_failed", "authentication_error"):
            return ClaudeAgentLoginRequiredError()
        if status == 403 or self.error_code in ("permission_error", "permission_denied"):
            return ClaudeAgentAccessError("permission_denied")
        if status == 404:
            return ClaudeAgentAccessError("model_unavailable")
        if self.error_code == "rate_limit" or status == 429:
            reset = self.rate_limit.get("resets_at", self.rate_limit.get("resetsAt"))
            timestamp = None
            if isinstance(reset, (int, float)) and not isinstance(reset, bool):
                with contextlib.suppress(OverflowError, OSError, ValueError):
                    timestamp = datetime.fromtimestamp(reset, UTC)
            reset_text = (
                "no reset time was reported"
                if timestamp is None
                else "it resets at "
                + timestamp.astimezone(self.display_timezone).strftime("%Y-%m-%d %H:%M %Z")
            )
            return ProviderUsageLimitError(
                f"Claude Code's usage limit is reached; {reset_text}.", resets_at=timestamp
            )
        if status == 413 and not (
            self.streamed or self.text or self.reasoning or self.calls or self._reasoning_blocks
        ):
            # Only a rejection before the first Model response can safely
            # re-enter Chat's image budget. Claude Code owns the HTTP bytes.
            return ProviderRequestTooLargeError()
        if status is not None and status >= 500:
            return ProviderError(
                f"Anthropic returned HTTP {status}. Try again in a few minutes.",
                retryable=False,
            )
        if self.error_code in ("server_error", "overloaded"):
            return ProviderError(
                "Claude Code encountered a service error. Try again in a few minutes.",
                retryable=False,
            )
        return ProviderError("Claude Code could not complete the request.", retryable=False)

    def assistant(self) -> JsonObject:
        return continuation_message(
            {
                "role": "assistant",
                "content": self.text,
                "tool_calls": self.calls,
                "reasoning_meta": {
                    REASONING_META_CONTENT_BLOCKS: self._reasoning_blocks,
                    **self._layout(),
                },
            }
        )
