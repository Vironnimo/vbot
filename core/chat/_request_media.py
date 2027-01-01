"""Attachment and Tool-media preparation for canonical and live Chat requests."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine, Iterable
from dataclasses import replace
from itertools import groupby
from typing import TYPE_CHECKING, Any

from core.attachments.images import ImageConverter, ImageResolution
from core.chat._request_history import (
    _request_content_resolution_inputs,
    _restore_in_run_tool_result_content,
    _RunOnlyMediaNote,
)
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.block_resolver import ContentBlockResolver
from core.chat.content_blocks import ContentBlock
from core.chat.messages import ChatMessage, JsonObject
from core.chat.wire_shaping import (
    PINNED_IMAGE_DELIVERY_SLOT,
    PINNED_IMAGE_RETIREMENT_SLOT,
    RequestImageBudget,
    limit_request_images,
)
from core.performance import record_span, session_track
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.errors import ProviderRequestTooLargeError

if TYPE_CHECKING:
    from core.chat._quick_chat import FrameBinder
    from core.chat._run_state import RequestBuildInputs
    from core.sessions import ChatSession, ChatSessionManager, PromptStateSnapshot


def shrink_media_request(
    messages: list[JsonObject],
    error: ProviderRequestTooLargeError,
    image_budget: RequestImageBudget,
    image_limit: int | None,
) -> list[JsonObject]:
    """Retry a rejected body without discarding images for an oversized video."""
    # If even a single video exceeds the ceiling, dropping images cannot help.
    # Otherwise keep the image budget's retirement order, then omit videos
    # from the end. A targeted image error never affects a video.
    candidate = None
    if error.image_digest is None:
        for index, message in enumerate(messages):
            role = message.get("role")
            if role not in {"tool", "user"}:
                continue
            field = TOOL_RESULT_CONTENT_BLOCKS_FIELD if role == "tool" else "content"
            parts = message.get(field)
            if not isinstance(parts, list):
                continue
            for position, part in enumerate(parts):
                if (
                    isinstance(part, dict)
                    and part.get("type") == "media"
                    and str(part.get("media_type", "")).startswith("video/")
                    and isinstance(part.get("base64"), str)
                ):
                    candidate = index, field, position
                    if error.max_bytes and len(part["base64"]) >= error.max_bytes:
                        return _omit_video(messages, *candidate)
    smaller = image_budget.shrink(
        messages,
        max_bytes=error.max_bytes,
        size_bytes=error.size_bytes,
        image_digest=error.image_digest,
        image_limit=image_limit,
    )
    if candidate is not None and smaller == messages:
        return _omit_video(messages, *candidate)
    return smaller


def _omit_video(
    messages: list[JsonObject], index: int, field: str, position: int
) -> list[JsonObject]:
    result = list(messages)
    blocks = list(messages[index][field])
    blocks[position] = {
        "type": "text",
        "text": (
            "[This video did not fit alongside the conversation. Use a shorter or compressed copy.]"
        ),
    }
    result[index] = {**messages[index], field: blocks}
    return result


class RequestMedia:
    """Resolve and retain request media without changing canonical message identities."""

    def __init__(
        self, attachment_resolver: ContentBlockResolver | None, sessions: ChatSessionManager
    ) -> None:
        self._attachment_resolver = attachment_resolver
        self._sessions = sessions
        self._tool_image_converter = ImageConverter()

    async def resolve_history(
        self,
        request_messages: list[JsonObject],
        effective_messages: list[ChatMessage],
        session: ChatSession,
        inputs: RequestBuildInputs,
        input_modalities: frozenset[str],
        prompt_state: PromptStateSnapshot | None,
        *,
        can_read_files: bool,
        quick_chat: FrameBinder | None = None,
        live_messages: list[JsonObject] | None = None,
    ) -> list[JsonObject]:
        """Resolve the active user/Tool media and apply the Session's image-retirement pin."""
        if self._attachment_resolver is None:
            # A headless embedding without attachments still cannot put a
            # native receipt on a Provider wire.
            from core.chat._quick_chat import capture_note

            for message in request_messages:
                if message.get("role") == "user" and isinstance(
                    content := message.get("content"), list
                ):
                    for index, block in enumerate(content):
                        if isinstance(block, dict) and (source := block.get("quick_chat")):
                            content[index] = {"type": "text", "text": capture_note(source)}
            if not live_messages:
                return request_messages
        started = time.perf_counter()
        current_user_message, read_media_outputs = await _CHAT_TRANSFORM_WORKERS.run(
            _request_content_resolution_inputs,
            effective_messages,
            request_messages,
            live_messages,
        )
        if self._attachment_resolver is None and not read_media_outputs:
            return request_messages
        delivery_id = None
        if self._attachment_resolver is not None and (
            current_user_message is not None or read_media_outputs
        ):
            delivery_id = await session.attachment_delivery_id(
                full_access=inputs.permissions is not None and not inputs.permissions.restricted
            )
        # Use the most recently appended user turn as the current-turn marker.
        # If that turn is plain text, all user content blocks resolve as historical.
        if current_user_message is not None and self._attachment_resolver is not None:
            request_messages = await self._attachment_resolver.resolve_messages(
                request_messages,
                quick_chat=quick_chat,
                generation_id=delivery_id,
                input_modalities=input_modalities,
                wire_media_types=inputs.wire_media_types,
                max_image_bytes=inputs.max_image_bytes,
                image_resolution=inputs.image_resolution,
                server_files=inputs.ssh_directory is None,
            )

        await _run_together(
            self.attach_tool_result_content(
                [request_messages[position]],
                media,
                input_modalities,
                inputs.wire_media_types,
                delivery_id=delivery_id,
                max_image_bytes=inputs.max_image_bytes,
                image_resolution=inputs.image_resolution,
                server_files=inputs.ssh_directory is None,
            )
            for position, media in read_media_outputs.items()
        )
        image_budget = inputs.image_budget or RequestImageBudget()
        image_budget.can_read_files = can_read_files
        restore_budget = not image_budget.restored_for(inputs.reasoning_scope_model)
        if restore_budget and prompt_state is None:
            prompt_state = await self._sessions.run_async(
                self._sessions.prompt_state_snapshot, session.address
            )

        def limit_history() -> list[JsonObject]:
            if restore_budget:
                assert prompt_state is not None
                image_budget.restore(
                    prompt_state.pins.get(PINNED_IMAGE_RETIREMENT_SLOT),
                    prompt_state.pins.get(PINNED_IMAGE_DELIVERY_SLOT),
                    model_reference=inputs.reasoning_scope_model,
                    temporary_route=inputs.temporary_route,
                    history=effective_messages,
                )
            return limit_request_images(
                request_messages,
                budget=image_budget,
                image_limit=inputs.max_request_images,
                remember=inputs.image_budget is not None,
            )

        resolved = await _CHAT_TRANSFORM_WORKERS.run(limit_history)
        if current_user_message is not None or read_media_outputs:
            address = session.address
            record_span(
                "chat.media_prepare",
                started,
                track=session_track(address.agent_id, address.session_id, address.project_id),
                name="prepare history media",
            )
        return resolved

    async def restore_tool_results(
        self,
        messages: list[JsonObject],
        live_messages: list[JsonObject],
        inputs: RequestBuildInputs,
    ) -> list[JsonObject]:
        """Restore current-Run Tool media that cannot be recovered from persisted history."""
        return await _restore_in_run_tool_result_content(
            messages,
            live_messages,
            input_modalities=inputs.input_modalities,
            wire_media_types=inputs.wire_media_types,
            image_budget=inputs.image_budget,
            image_limit=inputs.max_request_images,
            remember_image_retirement=inputs.image_budget is not None,
            image_converter=self._tool_image_converter,
            max_image_bytes=inputs.max_image_bytes,
            image_resolution=inputs.image_resolution,
        )

    async def transcribe_user_audio(
        self, content: str | list[ContentBlock]
    ) -> str | list[ContentBlock]:
        """Give incoming audio its speech-to-text before the user message persists."""
        if self._attachment_resolver is None:
            return content
        return await self._attachment_resolver.transcribe_audio(content)

    async def store_tool_media(
        self, tool_messages: list[ChatMessage], media_outputs: list[JsonObject]
    ) -> tuple[list[ChatMessage], list[JsonObject]]:
        """Store a Tool batch's loaded media and reference them from their Results.

        Stored media reach every later request of the Session from their Tool
        message, so a new Run sends the same bytes again and keeps the prompt cache.
        """
        if self._attachment_resolver is None or not any("base64" in m for m in media_outputs):
            return tool_messages, media_outputs
        loaded = ["base64" in media for media in media_outputs]
        media_outputs = await self._attachment_resolver.store_tool_media(media_outputs)
        stored: dict[str, list[JsonObject]] = {}
        for was_loaded, media in zip(loaded, media_outputs, strict=True):
            message_id = media.get("tool_message_id")
            if was_loaded and "base64" not in media and isinstance(message_id, str):
                stored.setdefault(message_id, []).append(_stored_media_reference(media))
        return [
            replace(message, tool_media=[*(message.tool_media or []), *stored[message.id]])
            if message.id in stored
            else message
            for message in tool_messages
        ], media_outputs

    async def attach_tool_result_content(
        self,
        tool_messages: list[JsonObject],
        media_outputs: list[JsonObject],
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        *,
        delivery_id: str | None,
        max_image_bytes: int | None = None,
        image_resolution: ImageResolution | None = None,
        server_files: bool = True,
    ) -> None:
        """Attach resolved media blocks to their correlated Tool Results.

        The persisted Tool message keeps only its compact result envelope. Base64
        blocks live exclusively in the in-flight request, so reading media does
        not fabricate or persist a user turn. Correlation uses the Tool message
        identity because Providers may reuse Tool-call ids across turns.
        """

        if not media_outputs:
            return

        by_tool_message_id: dict[str, list[JsonObject]] = {}
        for media_output in media_outputs:
            tool_message_id = media_output.get("tool_message_id")
            if isinstance(tool_message_id, str):
                by_tool_message_id.setdefault(tool_message_id, []).append(media_output)

        async def attach(tool_message: JsonObject) -> None:
            tool_message_id = tool_message.get("id")
            matching = (
                by_tool_message_id.get(tool_message_id, [])
                if isinstance(tool_message_id, str)
                else []
            )
            if not matching:
                return
            content: list[JsonObject] = []
            # Keep the Tool's order. In the usual all-stored case this is
            # one resolver call with one message for the whole Result.
            for local, group in groupby(enumerate(matching), key=lambda item: "base64" in item[1]):
                if local:
                    for index, media in group:
                        blocks = await ContentBlockResolver.resolve_tool_media(
                            media,
                            input_modalities,
                            wire_media_types,
                            self._tool_image_converter,
                            max_image_bytes=max_image_bytes,
                            image_resolution=image_resolution,
                            server_files=server_files,
                        )
                        blocks[-1] = _RunOnlyMediaNote(blocks[-1], index, media)
                        content.extend(blocks)
                    continue
                if self._attachment_resolver is None:
                    continue
                content_blocks = [
                    {"type": "media", **_stored_media_reference(media)}
                    for _, media in group
                    if "attachment_id" in media
                ]
                if not content_blocks:
                    continue
                resolved = await self._attachment_resolver.resolve_messages(
                    [
                        {
                            "id": f"tool-result:{tool_message_id}",
                            "role": "user",
                            "content": content_blocks,
                        }
                    ],
                    generation_id=delivery_id,
                    input_modalities=input_modalities,
                    wire_media_types=wire_media_types,
                    max_image_bytes=max_image_bytes,
                    image_resolution=image_resolution,
                    server_files=server_files,
                )
                content.extend(resolved[0]["content"])
            if content:
                tool_message[TOOL_RESULT_CONTENT_BLOCKS_FIELD] = content

        await _run_together(attach(tool_message) for tool_message in tool_messages)


async def _run_together(jobs: Iterable[Coroutine[Any, Any, None]]) -> None:
    """Prepare the images of independent Tool Results at once and raise the first failure."""
    try:
        async with asyncio.TaskGroup() as group:
            for job in jobs:
                group.create_task(job)
    except BaseExceptionGroup as failures:
        raise failures.exceptions[0] from None


def _stored_media_reference(media: JsonObject) -> JsonObject:
    """Keep rendering policy with the stored reference, never with the wire payload."""
    reference = {key: media[key] for key in ("attachment_id", "filename", "media_type")}
    if media.get("preserve_pixels") is True:
        reference["preserve_pixels"] = True
        if media.get("screenshot_target") and media.get("screenshot_id"):
            reference["screenshot_target"] = media["screenshot_target"]
            reference["screenshot_id"] = media["screenshot_id"]
    return reference
