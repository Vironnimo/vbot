"""Prepare Claude Code prompts, Tool Results and native history from canonical messages."""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

from core.attachments.images import PixelExactImageData
from core.providers._messages_constants import REASONING_META_CONTENT_BLOCKS
from core.providers._native_agent_wire import calls, visible_message
from core.providers._wire_compatibility import (
    compact_wire_image,
    image_conversion_text,
    inline_image_sizes,
)
from core.providers.adapter import (
    canonical_tool_result_is_error,
    tool_result_content_blocks,
    tool_result_text,
)
from core.providers.errors import ProviderError

if TYPE_CHECKING:
    from core.providers.http import ImageUploadCheck

JsonObject = dict[str, Any]

#: Tool Call ids the Messages API accepts.
_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BLOCK_ORDER = "claude_block_order"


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
            # Use the same copy for a live MCP handoff and canonical reconstruction.
            # The exact-pixel marker also selects the PostToolUse path below.
            compact = compact_wire_image(mime, data, compact_reads=True)
            if compact is not None:
                mime = compact.media_type
                data = (
                    PixelExactImageData(compact.data)
                    if isinstance(data, PixelExactImageData)
                    else compact.data
                )
            blocks.append(
                {
                    "type": "document" if mime == "application/pdf" else "image",
                    "source": {"type": "base64", "media_type": mime, "data": data},
                }
            )
            if compact is not None and compact.note:
                blocks.append({"type": "text", "text": image_conversion_text(compact.note)})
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
                    # Appending a character per collision can exceed the wire limit.
                    suffix = len(used_ids)
                    while (native_id := f"toolu_vbot_{suffix}") in used_ids:
                        suffix += 1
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

    def check_image_upload(self, upload: ImageUploadCheck) -> None:
        # A new Claude Code process can upload its entire history, even on
        # native resume. Only the prepared Base64 is measurable before the SDK.
        messages = [*self.transcript, {"role": "user", "content": self.prompt}]
        sizes = inline_image_sizes({"messages": messages}, upload.protocol)
        size = sum(sizes)
        if size > upload.limit:
            upload.on_excess(size, sizes)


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
