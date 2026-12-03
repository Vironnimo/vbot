"""Canonical history, media and SDK event translation for Claude Agent."""

from __future__ import annotations

import contextlib
import copy
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from typing import Any

from core.providers._messages_constants import REASONING_META_CONTENT_BLOCKS
from core.providers._messages_stream import messages_terminal_outcome
from core.providers._native_agent_wire import calls
from core.providers.adapter import (
    canonical_tool_result_is_error,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.anthropic_compatible import extract_anthropic_usage
from core.providers.errors import (
    ProviderAuthError,
    ProviderContextOverflowError,
    ProviderError,
    ProviderUsageLimitError,
    context_overflow_error,
)
from core.usage import request_token_count, set_request_token_sum

JsonObject = dict[str, Any]

#: Tool Call ids the Messages API accepts.
_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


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
    mcp_content = []
    replacement = False
    for block in native:
        if block["type"] == "text":
            mcp_content.append(block)
        elif block["type"] == "image" and block["source"]["type"] == "base64":
            source = block["source"]
            mcp_content.append(
                {"type": "image", "mimeType": source["media_type"], "data": source["data"]}
            )
        else:
            replacement = True
    return {
        "content": mcp_content,
        "isError": canonical_tool_result_is_error(message),
    }, native if replacement else None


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


def native_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    tool_name: Callable[[str], str],
    reasoning: bool = True,
) -> list[JsonObject]:
    """Translate canonical history into the Messages API turns Claude Code resumes from.

    Consecutive turns of one role merge, Tool Results lead their user turn,
    signed Reasoning returns before the visible text unless thinking is off for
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
                signed = reasoning_blocks(message.get("reasoning_meta")) if reasoning else []
                append("assistant", signed + visible)
        elif role == "tool":
            waiting = open_calls.get(str(message.get("tool_call_id")))
            if not waiting:
                continue
            result: JsonObject = {
                "type": "tool_result",
                "tool_use_id": waiting.pop(0),
                "is_error": canonical_tool_result_is_error(message),
            }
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

    ``prompt`` is the next user input. Without one the history ends in Tool
    Results, and Claude Code continues the interrupted Run on its own.
    """

    transcript: list[JsonObject]
    prompt: list[JsonObject] | None


def restore(
    messages: Sequence[Mapping[str, Any]],
    *,
    tool_name: Callable[[str], str],
    reasoning: bool = True,
) -> Restore:
    native = native_messages(messages, tool_name=tool_name, reasoning=reasoning)
    if not native or native[-1]["role"] != "user":
        raise ProviderError("Claude Agent received no new conversation input.", retryable=False)
    if any(block["type"] == "tool_result" for block in native[-1]["content"]):
        return Restore(native, None)
    return Restore(native[:-1], native[-1]["content"])


def transcript(
    messages: Sequence[Mapping[str, Any]], *, session_id: str, cwd: str, model: str
) -> str:
    """Claude Code session JSONL for native turns, in the format its resume loads.

    The entry layout is Claude Code's own and not a public SDK contract; the
    minimal fields here are what its loader needs to rebuild the turns.
    """
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    lines = []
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
        lines.append(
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
            )
        )
        parent = entry_id
    return "".join(f"{line}\n" for line in lines)


def _remember_count(counters: JsonObject, key: str, value: int) -> None:
    # A bad snapshot cannot displace a valid reading or prevent a later correction.
    previous = request_token_count(counters.get(key))
    if previous is None:
        counters[key] = value
    elif request_token_count(value) is not None:
        counters[key] = max(previous, value)


class StreamState:
    """One vBot Model step, even while the native Claude turn spans Tools."""

    def __init__(self, names: Mapping[str, str], *, subscription: bool) -> None:
        self.names = names
        self.subscription = subscription
        self.text = ""
        self.reasoning = ""
        self.calls: list[JsonObject] = []
        self.streamed: set[str] = set()
        self.message_id = ""
        self.message_stopped = False
        self.stop_reason: str | None = None
        self.usage: JsonObject = {}
        self._usage_by_message: dict[str, JsonObject] = {}
        self.error_code: str | None = None
        self.rate_limit: JsonObject = {}
        self._reasoning_blocks: list[JsonObject] = []
        self._open_reasoning: dict[Any, JsonObject] = {}

    def _begin_message(self, message_id: str, parts: list[JsonObject]) -> None:
        self.message_id = message_id
        if message_id not in self._usage_by_message:
            if self._usage_by_message:
                # The native harness dispatched another API request internally.
                # Its output may arrive without counters or an observable start.
                self.usage["last_request_usage"] = {}
                parts.append({"type": "usage", "last_request_usage": {}})
                # Signed Reasoning belongs to the API message that produced it.
                self._open_reasoning.clear()
                if self._reasoning_blocks:
                    self._reasoning_blocks = []
                    parts.append(self._reasoning_meta())
            self._usage_by_message[message_id] = {}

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
            if not (
                self.subscription
                and any(key in counters for key in ("input_tokens", "output_tokens"))
            ):
                return None
            normalized = {}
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
        self.usage = normalized
        if self.subscription:
            normalized["reported_cost_usd"] = 0.0
        return {"type": "usage", **normalized}

    def result_usage(self, message: JsonObject) -> JsonObject | None:
        """A single-call Result can complete counters even when its outcome is an error."""
        if (
            message.get("parent_tool_use_id") is None
            and message.get("num_turns") == 1
            and len(self._usage_by_message) <= 1
        ):
            return self.update_usage(message.get("usage"))
        # Multi-call Result totals include prior Tool steps.
        return None

    def consume(self, message: JsonObject) -> list[JsonObject]:
        parts: list[JsonObject] = []
        message_kind = kind(message)
        if message.get("parent_tool_use_id") is not None:
            raise ProviderError(
                "Claude Code emitted an unexpected nested Agent response", retryable=False
            )
        if message_kind == "rate_limit_event":
            info = message.get("rate_limit_info", {})
            self.rate_limit = info if info.get("status") == "rejected" else {}
        if message_kind == "stream_event":
            event = message.get("event", {})
            event_type = event.get("type")
            if event_type == "message_start":
                self.message_stopped = False
                self.stop_reason = None
                self._begin_message(event.get("message", {}).get("id", ""), parts)
                self.streamed.add(self.message_id)
                usage = self.update_usage(event.get("message", {}).get("usage"))
                if usage:
                    parts.append(usage)
            if event_type == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    text = str(delta.get("text", ""))
                    self.text += text
                    parts.append({"type": "content_delta", "text": text})
                elif delta.get("type") == "thinking_delta":
                    text = str(delta.get("thinking", ""))
                    self.reasoning += text
                    parts.append({"type": "reasoning_delta", "text": text})
                    if (block := self._open_reasoning.get(event.get("index"))) is not None:
                        block["thinking"] = str(block.get("thinking", "")) + text
                elif delta.get("type") == "signature_delta":
                    if (block := self._open_reasoning.get(event.get("index"))) is not None:
                        block["signature"] = str(delta.get("signature") or "")
            if event_type == "content_block_stop":
                block = self._open_reasoning.pop(event.get("index"), None)
                if block is not None:
                    self._keep_reasoning(block, parts)
            if event_type == "message_delta":
                self.stop_reason = event.get("delta", {}).get("stop_reason")
                usage = self.update_usage(event.get("usage"))
                if usage:
                    parts.append(usage)
            if event_type == "message_stop":
                self.message_stopped = True
                if self.calls:
                    parts.append(
                        {
                            "type": "finish",
                            "reason": messages_terminal_outcome(
                                self.stop_reason, has_tool_calls=True
                            ),
                        }
                    )
            if event_type == "content_block_start":
                block = event.get("content_block", {})
                if block.get("type") == "text" and block.get("text"):
                    text = str(block["text"])
                    self.text += text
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
            if raw.get("stop_reason") is not None:
                self.stop_reason = raw["stop_reason"]
            message_id = raw.get("id") or raw.get("message_id") or ""
            if message_id:
                self._begin_message(message_id, parts)
            usage = self.update_usage(raw.get("usage"))
            if usage:
                parts.append(usage)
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
                    self.text += text
                    parts.append({"type": "content_delta", "text": text})
                elif block_type == "thinking" and message_id not in self.streamed:
                    text = str(block.get("thinking", ""))
                    self.reasoning += text
                    parts.append({"type": "reasoning_delta", "text": text})
                    self._keep_reasoning({**block, "type": "thinking"}, parts)
                elif block_type == "tool_use":
                    name = self.names.get(str(block.get("name", "")))
                    if name is None:
                        # Native Tools are disabled and the MCP/hook boundary denies
                        # unoffered calls. Let Claude consume that error and recover.
                        continue
                    call = {
                        "id": block.get("id"),
                        "name": name,
                        "arguments": block.get("input", {}),
                    }
                    self.calls.append(call)
                    parts.append(
                        {
                            "type": "tool_call_delta",
                            "id": call["id"],
                            "name_delta": name,
                            "arguments_delta": json.dumps(call["arguments"], sort_keys=True),
                        }
                    )
        if message_kind == "result":
            if (
                message.get("is_error")
                or message.get("terminal_reason") == "prompt_too_long"
                or message.get("subtype") != "success"
                or (message.get("api_error_status") or 0) >= 400
            ):
                self.raise_error(message)
            if self.calls:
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
        return parts

    def raise_error(self, message: JsonObject) -> None:
        status = message.get("api_error_status")
        if message.get("terminal_reason") == "prompt_too_long":
            raise ProviderContextOverflowError(
                "Claude Code rejected input beyond its Context window."
            )
        if status in {None, 400, 422} and self.error_code in {None, "invalid_request"}:
            details = [message.get("result"), *(message.get("errors") or [])]
            for detail in details:
                if isinstance(detail, str) and context_overflow_error(
                    detail, classifier=self.error_code
                ):
                    # Do not forward native errors, which can echo request content.
                    raise ProviderContextOverflowError(
                        "Claude Code rejected input beyond its Context window."
                    )
        if self.error_code in {"authentication_failed", "authentication_error"} or status in {
            401,
            403,
        }:
            raise ProviderAuthError(
                "Claude Code is not signed in. Run `claude auth login` on the vBot server."
            )
        if self.error_code == "rate_limit" or status == 429:
            reset = self.rate_limit.get("resets_at", self.rate_limit.get("resetsAt"))
            timestamp = None
            if isinstance(reset, (int, float)) and not isinstance(reset, bool):
                with contextlib.suppress(OverflowError, OSError, ValueError):
                    timestamp = datetime.fromtimestamp(reset, UTC)
            raise ProviderUsageLimitError(
                "Claude Code's usage limit is reached.", resets_at=timestamp
            )
        if self.error_code == "billing_error":
            raise ProviderError(
                "Claude Code could not authorize usage. "
                "Check your Claude plan and extra-usage settings.",
                retryable=False,
            )
        if isinstance(status, int) and status >= 500:
            raise ProviderError(
                f"Anthropic returned HTTP {status} after Claude Code exhausted its retries.",
                retryable=False,
            )
        raise ProviderError(
            "Claude Code could not complete the request after its own recovery.", retryable=False
        )

    def assistant(self) -> JsonObject:
        return {"role": "assistant", "content": self.text, "tool_calls": copy.deepcopy(self.calls)}
