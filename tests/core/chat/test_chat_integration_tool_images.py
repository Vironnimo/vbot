"""Preservation policy on Tool media, including replay and unavailable storage."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace

import pytest
from PIL import Image

from core.attachments.images import ImageConverter, PixelExactImageData
from core.chat._request_history import _restore_in_run_tool_result_content
from core.chat._request_images import RequestImageBudget
from core.chat._run_state import RequestBuildInputs
from core.chat.block_resolver import ContentBlockResolver
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.providers.adapter import IMAGE_WIRE_MEDIA_TYPES, TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.tools import ToolContext, tool_success
from tests.core.chat.chat_integration_test_support import FakeAdapter, JsonObject, StartRuntime
from tests.core.chat.chat_integration_test_support import resources_dir as resources_dir
from tests.core.chat.chat_integration_test_support import start_runtime as start_runtime
from tests.core.chat.chat_loop_support import session_address


def _large_png() -> bytes:
    # One very long side crosses the Chat limit without a large test raster.
    out = io.BytesIO()
    Image.new("RGB", (2560, 40), "blue").save(out, format="PNG")
    return out.getvalue()


def _assert_exact_pixels(encoded: str) -> None:
    assert isinstance(encoded, PixelExactImageData)
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert image.size == (2560, 40)
        assert image.convert("RGB").getextrema() == ((0, 0), (0, 0), (255, 255))


@pytest.mark.asyncio
async def test_exact_tool_pixels_survive_storage_and_replay_alongside_ordinary_images(
    start_runtime: StartRuntime,
) -> None:
    raw = _large_png()
    encoded = base64.b64encode(raw).decode("ascii")

    def capture(context: ToolContext, _args: JsonObject) -> JsonObject:
        image = {"filename": "view.png", "media_type": "image/png", "base64": encoded}
        context.result_media.extend(
            [
                {
                    **image,
                    "preserve_pixels": True,
                    "screenshot_target": "a" * 64,
                    "screenshot_id": "shot_1",
                },
                image,
            ]
        )
        return tool_success({"content": 'captured screenshot_id="shot_1"'})

    adapter = FakeAdapter(
        [
            {"content": None, "tool_calls": [{"id": "a", "name": "capture", "arguments": {}}]},
            {"content": "done"},
            {"content": "done"},
        ]
    )
    with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access={"mode": "all"}
        )
        runtime.tools.register("capture", "Test image source.", {"type": "object"}, capture)
        upload = runtime.attachment_store.store("view.png", raw)
        content: list[ContentBlock] = [
            MediaBlock("media", upload.id, upload.filename, upload.media_type)
        ]
        await runtime.chat_loop.send("coder", content, session_id="images")
        await runtime.chat_loop.send("coder", "again", session_id="images")

        messages = runtime.chat_sessions.get(session_address("coder", "images")).load()
        result = next(m for m in messages if m.role == "tool")
        assert result.tool_media and result.tool_media[0]["preserve_pixels"] is True
        assert "preserve_pixels" not in result.tool_media[1]
        for request in adapter.requests[1:]:
            parts = [
                block
                for message in request.messages
                for blocks in (
                    message.get("content"),
                    message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD),
                )
                if isinstance(blocks, list)
                for block in blocks
                if block["type"] == "media"
            ]
            ordinary, exact, copy = parts
            assert all("preserve_pixels" not in block for block in parts)
            _assert_exact_pixels(exact["base64"])
            assert exact["base64"].screenshot_target == "a" * 64
            assert exact["base64"].screenshot_id == "shot_1"
            assert "screenshot_target" not in exact
            assert ordinary == copy
            with Image.open(io.BytesIO(base64.b64decode(ordinary["base64"]))) as resized:
                assert resized.size == (2048, 32)


@pytest.mark.asyncio
async def test_partially_stored_tool_images_keep_their_order_across_live_rebuilds(
    start_runtime: StartRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(small, format="PNG")

    def capture(context: ToolContext, _args: JsonObject) -> JsonObject:
        for name, pixels in (("saved.png", small.getvalue()), ("large.png", _large_png())):
            context.result_media.append(
                {
                    "filename": name,
                    "path": f"/tmp/{name}",
                    "media_type": "image/png",
                    "base64": base64.b64encode(pixels).decode("ascii"),
                }
            )
        return tool_success({"images": 2})

    def blocks(messages: list[JsonObject]) -> list[JsonObject]:
        return [
            block
            for message in messages
            for block in message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD, ())
        ]

    adapter = FakeAdapter(
        [
            {"content": None, "tool_calls": [{"id": "a", "name": "capture", "arguments": {}}]},
            {"content": "done"},
        ]
    )
    with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access={"mode": "all"}
        )
        runtime.tools.register("capture", "Test image source.", {"type": "object"}, capture)
        monkeypatch.setattr(runtime.attachment_store, "_max_size_bytes", len(small.getvalue()))
        await runtime.chat_loop.send("coder", "capture", session_id="images")
        session = runtime.chat_sessions.get(session_address("coder", "images"))
        builder = runtime.chat_loop._requests
        inputs = RequestBuildInputs(
            input_modalities=frozenset({"text", "image"}),
            wire_media_types=IMAGE_WIRE_MEDIA_TYPES,
        )
        live = adapter.requests[-1].messages
        original = blocks(live)
        assert "saved.png" in original[1]["text"] and "large.png" in original[3]["text"]
        rebuilt = await builder.rebuild_live_request_state(
            agent, session, inputs=inputs, live_messages=live
        )
        assert blocks(rebuilt.messages) == original
        remote = await builder.rebuild_live_request_state(
            agent,
            session,
            inputs=replace(
                inputs,
                input_modalities=frozenset({"text"}),
                ssh_directory=SshDirectory("host", "/work"),
            ),
            live_messages=rebuilt.messages,
            route_changed=True,
        )
        notes = blocks(remote.messages)
        assert len(notes) == 2 and all("Path:" not in block["text"] for block in notes)
        converted = await builder.rebuild_live_request_state(
            agent,
            session,
            inputs=replace(
                inputs,
                permissions=PermissionBoundary.UNRESTRICTED,
                wire_media_types=frozenset({"image/webp"}),
            ),
            live_messages=remote.messages,
            route_changed=True,
        )
        delivery = await session.attachment_delivery_id(full_access=True)
        assert delivery in blocks(converted.messages)[1]["text"]
        assert [b["media_type"] for b in blocks(converted.messages) if b["type"] == "media"] == [
            "image/webp",
            "image/webp",
        ]
        assert "base64" not in json.dumps([message.to_dict() for message in session.load()])
        replay = await builder.build_request_state(agent, session, inputs=inputs)
        assert blocks(replay.messages) == original[:2]


@pytest.mark.asyncio
async def test_live_only_exact_image_survives_fallback_without_lossy_conversion() -> None:
    raw = _large_png()
    media = {
        "path": "/missing/view.png",
        "filename": "view.png",
        "media_type": "image/png",
        "base64": base64.b64encode(raw).decode("ascii"),
        "preserve_pixels": True,
        "screenshot_target": "b" * 64,
        "screenshot_id": "shot_1",
    }
    parts = await ContentBlockResolver.resolve_tool_image(
        media, frozenset({"image"}), frozenset({"image/png"}), ImageConverter()
    )
    _assert_exact_pixels(parts[0]["base64"])
    repeated = await ContentBlockResolver.resolve_tool_image(
        {**media, "screenshot_id": "shot_2"},
        frozenset({"image"}),
        frozenset({"image/png"}),
        ImageConverter(),
    )
    tools = [
        {"id": f"msg_{i}", "role": "tool", "tool_call_id": str(i), "content": f"shot_{i}"}
        for i in (1, 2)
    ]
    live = RequestImageBudget().project(
        [
            {**tool, TOOL_RESULT_CONTENT_BLOCKS_FIELD: blocks}
            for tool, blocks in zip(tools, [parts, repeated], strict=True)
        ]
    )
    assert live[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["type"] == "text"
    text_only = await _restore_in_run_tool_result_content(
        [dict(tool) for tool in tools],
        live,
        input_modalities=frozenset({"text"}),
        wire_media_types=frozenset(),
    )
    assert all(
        block["type"] == "text"
        for message in text_only
        for block in message[TOOL_RESULT_CONTENT_BLOCKS_FIELD]
    )
    for mime in ("image/webp", "image/jpeg"):
        live = await _restore_in_run_tool_result_content(
            [dict(tool) for tool in tools],
            live,
            input_modalities=frozenset({"image"}),
            wire_media_types=frozenset({mime}),
        )
        blocks = live[0][TOOL_RESULT_CONTENT_BLOCKS_FIELD]
        if mime == "image/webp":
            _assert_exact_pixels(blocks[0]["base64"])
            assert live[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["type"] == "text"
        else:
            assert all(
                block["type"] == "text"
                for message in live
                for block in message[TOOL_RESULT_CONTENT_BLOCKS_FIELD]
            )
