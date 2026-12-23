"""Canonical history projections for Provider requests."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace

from core.attachments.images import (
    ImageConversionError,
    ImageConverter,
    ImageResolution,
    ImageTarget,
    OriginalImageData,
    PixelExactImageData,
    encode_image_data,
)
from core.chat._message_history import (
    _last_user_message,
    _session_has_any_content_blocks,
    effective_compaction_messages,
)
from core.chat._request_images import original_image_block
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.chat.messages import (
    TOOL_RESULT_COMPACTED_FIELD,
    ChatMessage,
    JsonObject,
)
from core.chat.tool_dispatch import _read_media_outputs
from core.chat.usage import ContextTarget, RequestContextEstimate, RequestContextUsage
from core.chat.wire_shaping import (
    RequestImageBudget,
    _embed_notes_into_request,
    history_request_positions,
    limit_request_images,
    matching_live_messages,
)
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.reasoning import ReasoningReplayPolicy
from core.tools import READ_MEDIA_ARTIFACT_KIND
from core.tools.on_demand import CALL_TOOL_NAME

# Stored screenshots from before the per-image policy have only their source Tool.
_SCREENSHOT_TOOLS = ("computer", "computer_batch", "computer_apps")


@dataclass(frozen=True)
class _PreparedRequestMessages:
    """CPU-built provider request projection plus its effective canonical source."""

    messages: list[JsonObject]
    effective_messages: list[ChatMessage]
    has_quick_chat: bool


def _prepare_request_context(
    messages: list[JsonObject],
    *,
    budget: RequestImageBudget,
    image_limit: int | None,
    accounting: RequestContextUsage,
    target: ContextTarget,
    tools: list[JsonObject],
    scope: str,
) -> tuple[list[JsonObject], RequestContextEstimate]:
    """Limit images and count the exact request in one worker boundary."""
    messages = limit_request_images(messages, budget=budget, image_limit=image_limit, remember=True)
    return messages, accounting.prepare(
        messages, target=target, tools=tools, scope=scope, pinned_tools=True
    )


def _prepare_tool_context(
    messages: list[JsonObject],
    continuation: list[JsonObject],
    *,
    budget: RequestImageBudget,
    image_limit: int | None,
    accounting: RequestContextUsage,
    target: ContextTarget,
    tools: list[JsonObject],
    scope: str,
) -> tuple[list[JsonObject], RequestContextEstimate]:
    """Retire live images before counting the completed Tool continuation."""
    same_view = len(messages) == len(continuation) and all(
        live is sent for live, sent in zip(messages, continuation, strict=True)
    )
    messages = limit_request_images(messages, budget=budget, image_limit=image_limit, remember=True)
    continuation = (
        messages
        if same_view
        else limit_request_images(
            continuation, budget=budget, image_limit=image_limit, remember=True
        )
    )
    return messages, accounting.prepare(
        continuation, target=target, tools=tools, scope=scope, pinned_tools=True
    )


def _prepare_request_messages(
    *,
    system_prompt: str,
    agent_model: str,
    session_messages: list[ChatMessage],
    replay_policy: ReasoningReplayPolicy,
    reasoning_scope_model: str,
    readable_replay: bool = False,
    server_files: bool = True,
) -> _PreparedRequestMessages:
    """Project canonical history without consuming Event-Loop time on large Sessions."""
    system_messages = (
        [ChatMessage.system(system_prompt, agent_model).to_dict()] if system_prompt.strip() else []
    )
    effective_messages = effective_compaction_messages(session_messages)
    history = _embed_notes_into_request(
        effective_messages,
        replay_policy=replay_policy,
        agent_model=reasoning_scope_model,
        readable_replay=readable_replay,
        server_files=server_files,
    )
    return _PreparedRequestMessages(
        messages=[
            *system_messages,
            *history,
        ],
        effective_messages=effective_messages,
        has_quick_chat=any(
            isinstance(block, MediaBlock) and block.quick_chat is not None
            for message in effective_messages
            if message.role == "user" and isinstance(message.content, list)
            for block in message.content
        ),
    )


class _RunOnlyMediaNote(dict[str, object]):
    """Keep unstored media's source and position in a Tool Result.

    The path note survives media omission and text-only fallback. Only its normal
    fields reach the wire. The source stays in memory for re-rendering this Run.
    """

    def __init__(self, note: JsonObject, index: int, media: JsonObject) -> None:
        super().__init__(note)
        self.index = index
        self.media = media


def _request_content_resolution_inputs(
    effective_messages: list[ChatMessage],
    request_messages: list[JsonObject],
    live_messages: list[JsonObject] | None = None,
) -> tuple[ChatMessage | None, dict[int, list[JsonObject]]]:
    """Find attachment boundaries and Tool media without loop-bound scans."""
    current_user_message: ChatMessage | None = None
    if _session_has_any_content_blocks(effective_messages):
        current_user_message = _last_user_message(effective_messages)
    stored = _tool_media_outputs(effective_messages)
    outputs: dict[int, list[JsonObject]] = {}
    if stored:
        positions = history_request_positions(effective_messages, request_messages)
        outputs = {positions[index]: media for index, media in stored.items() if index in positions}
    if live_messages and any(TOOL_RESULT_CONTENT_BLOCKS_FIELD in m for m in live_messages):
        from core.compaction import is_compacted_tool_result_content

        # A text-only hop can leave just the notes. Re-render from the originals
        # before image limits, even when the entire batch failed to persist.
        for position, live in matching_live_messages(request_messages, live_messages, "tool"):
            blocks = live.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
            if not blocks:
                continue
            notes = [block for block in blocks if isinstance(block, _RunOnlyMediaNote)]
            if not notes or is_compacted_tool_result_content(
                request_messages[position].get("content")
            ):
                continue
            media = outputs.setdefault(position, [])
            for note in notes:
                media.insert(note.index, note.media)
    return current_user_message, outputs


def _assign_session_image_references(
    content: str | list[ContentBlock],
    session_messages: Sequence[ChatMessage],
) -> str | list[ContentBlock]:
    """Give incoming images their next durable, Session-local reference number."""

    if isinstance(content, str):
        return content

    existing_images = 0
    highest_reference = 0
    for message in session_messages:
        if not isinstance(message.content, list):
            continue
        for block in message.content:
            if not isinstance(block, MediaBlock) or not block.media_type.startswith("image/"):
                continue
            existing_images += 1
            highest_reference = max(highest_reference, block.image_reference or 0)

    next_reference = max(existing_images, highest_reference) + 1
    assigned: list[ContentBlock] = []
    for block in content:
        if isinstance(block, MediaBlock) and block.media_type.startswith("image/"):
            assigned.append(replace(block, image_reference=next_reference))
            next_reference += 1
        else:
            assigned.append(block)
    return assigned


def _tool_media_outputs(
    messages: list[ChatMessage],
) -> dict[int, list[JsonObject]]:
    """Collect the stored media of every Tool Result the request still carries.

    *messages* is the effective history since the latest Compaction checkpoint, so
    Tool media stay in context across Runs until Compaction replaces them.
    """
    by_position: dict[int, list[JsonObject]] = {}
    assistant: ChatMessage | None = None
    for index, message in enumerate(messages):
        if message.role == "assistant":
            assistant = message
            continue
        if message.role != "tool" or not isinstance(message.tool_call_id, str):
            continue
        content = message.content
        if not isinstance(content, str):
            continue
        # Even text-only envelopes have an empty artifacts array. A matching
        # kind could use Unicode escapes, so parse those uncommon inputs too.
        if (
            not message.tool_media
            and READ_MEDIA_ARTIFACT_KIND not in content
            and "\\u" not in content
        ):
            continue
        try:
            result = json.loads(content)
        except ValueError:
            result = None
        outputs: list[JsonObject] = []
        if isinstance(result, dict):
            if result.get(TOOL_RESULT_COMPACTED_FIELD) is True:
                continue
            outputs.extend(
                _read_media_outputs(
                    result,
                    tool_call_id=message.tool_call_id,
                    tool_message_id=message.id,
                )
            )
        for media in message.tool_media or ():
            output = {**media, "tool_call_id": message.tool_call_id, "tool_message_id": message.id}
            if "preserve_pixels" not in media and _is_screenshot_result(message, assistant):
                output["preserve_pixels"] = True
            outputs.append(output)
        if outputs:
            by_position[index] = outputs
    return by_position


def _is_screenshot_result(message: ChatMessage, assistant: ChatMessage | None) -> bool:
    if message.name != CALL_TOOL_NAME or assistant is None:
        return message.name in _SCREENSHOT_TOOLS
    return any(
        call.id == message.tool_call_id
        and call.name == CALL_TOOL_NAME
        and call.arguments.get("name") in _SCREENSHOT_TOOLS
        for call in assistant.tool_calls or ()
    )


async def _restore_in_run_tool_result_content(
    rebuilt_messages: list[JsonObject],
    live_messages: list[JsonObject],
    *,
    input_modalities: frozenset[str] | None = None,
    wire_media_types: frozenset[str] | None = None,
    image_budget: RequestImageBudget | None = None,
    image_limit: int | None = None,
    remember_image_retirement: bool = False,
    image_converter: ImageConverter | None = None,
    max_image_bytes: int | None = None,
    image_resolution: ImageResolution | None = None,
) -> list[JsonObject]:
    """Restore live Tool media after Compaction or a capability-aware fallback."""

    pending = await _CHAT_TRANSFORM_WORKERS.run(
        _restore_live_tool_content,
        rebuilt_messages,
        live_messages,
        input_modalities,
        wire_media_types,
        max_image_bytes,
        image_resolution,
    )
    for content, index in pending:
        assert wire_media_types is not None
        block = content[index]
        if image_converter is None:
            image_converter = ImageConverter()
        data = block["base64"]
        exact = data if isinstance(data, PixelExactImageData) else None
        try:
            raw = await _CHAT_TRANSFORM_WORKERS.run(base64.b64decode, block["base64"])
            prepared = await image_converter.convert(
                raw,
                block["media_type"],
                ImageTarget.for_chat(
                    wire_media_types,
                    max_output_bytes=max_image_bytes,
                    preserve_pixels=exact is not None,
                    resolution=image_resolution,
                ),
            )
        except ImageConversionError as exc:
            content[index : index + 1] = [{"type": "text", "text": f"[Image not shown: {exc}]"}]
            continue
        encoded = await _CHAT_TRANSFORM_WORKERS.run(
            encode_image_data,
            prepared.data,
            exact is not None,
            max_image_bytes,
            data.original_digest if isinstance(data, OriginalImageData) else None,
            exact.screenshot_target if exact else None,
            exact.screenshot_id if exact else None,
        )
        replacement = [{"type": "media", "media_type": prepared.media_type, "base64": encoded}]
        if prepared.note:
            replacement.append(
                {"type": "text", "text": f"[For the current Model, {prepared.note}.]"}
            )
        content[index : index + 1] = replacement
    return await _CHAT_TRANSFORM_WORKERS.run(
        limit_request_images,
        rebuilt_messages,
        budget=image_budget,
        image_limit=image_limit,
        remember=remember_image_retirement,
    )


def _restore_live_tool_content(
    rebuilt_messages: list[JsonObject],
    live_messages: list[JsonObject],
    input_modalities: frozenset[str] | None,
    wire_media_types: frozenset[str] | None,
    max_image_bytes: int | None,
    image_resolution: ImageResolution | None,
) -> list[tuple[list[JsonObject], int]]:
    """Keep history scans off the Event Loop; return only images needing work.

    Live content is matched by Tool message identity, never by Tool-call id
    alone: Providers may reuse one call id (such as ``tool_call_0``) per turn.
    """
    from core.compaction import is_compacted_tool_result_content

    pending: list[tuple[list[JsonObject], int]] = []
    target = ImageTarget.for_chat(wire_media_types or frozenset(), resolution=image_resolution)
    for position, live in matching_live_messages(rebuilt_messages, live_messages, "tool"):
        message = rebuilt_messages[position]
        rich = live.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
        if (
            not isinstance(rich, list)
            or is_compacted_tool_result_content(message.get("content"))
            or (
                TOOL_RESULT_CONTENT_BLOCKS_FIELD in message
                and (
                    input_modalities is not None
                    or any(isinstance(block, _RunOnlyMediaNote) for block in rich)
                )
            )
        ):
            continue
        content = []
        for block in map(original_image_block, rich):
            if block.get("type") == "media":
                mime = block.get("media_type", "")
                family = mime.partition("/")[0]
                if input_modalities is not None and family not in input_modalities:
                    continue
                if (
                    family != "image"
                    and wire_media_types is not None
                    and mime not in wire_media_types
                ):
                    continue
            content.append(block)
        message[TOOL_RESULT_CONTENT_BLOCKS_FIELD] = content
        if wire_media_types is None:
            continue
        # Work backwards so replacing one image with image + note preserves indices.
        for index in range(len(content) - 1, -1, -1):
            block = content[index]
            if block.get("type") != "media" or not block.get("media_type", "").startswith("image/"):
                continue
            if (
                block.get("media_type") not in wire_media_types
                or (
                    not isinstance(block["base64"], PixelExactImageData)
                    and not target.fits_inline_dimensions(block["base64"])
                )
                or (
                    isinstance(block["base64"], PixelExactImageData)
                    and block["base64"].max_output_bytes != max_image_bytes
                )
                or (
                    max_image_bytes is not None
                    and len(block["base64"]) > 4 * (max_image_bytes // 3)
                )
            ):
                pending.append((content, index))
    return pending
