"""Images through the chat loop on a real Runtime: validation, budgets, overflow and replay.

User attachments and Tool Result images reach the Provider as Run-local base64 that never
enters the Session history; the image budget and Provider body limits decide what a request
carries, and the originals stay reopenable.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import random
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import httpx
import pytest
import respx
from PIL import Image

from core.attachments.images import ImageResolution, image_payload_digest
from core.chat import wire_shaping
from core.chat._request_history import (
    _restore_in_run_tool_result_content,
)
from core.chat._run_state import (
    RequestBuildInputs,
)
from core.chat.content_blocks import ContentBlock, MediaBlock
from core.projects import AgentOverrides
from core.providers.adapter import (
    IMAGE_WIRE_MEDIA_TYPES,
    TOOL_RESULT_CONTENT_BLOCKS_FIELD,
    estimate_wire_request_input_tokens,
)
from core.providers.errors import ProviderImageLimitError, ProviderRequestTooLargeError
from core.providers.http import prepare_request
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.runs import RunCancelledError
from core.tools import read_media_artifact, tool_success
from tests.core.chat.chat_integration_test_support import FakeAdapter, JsonObject, StartRuntime
from tests.core.chat.chat_integration_test_support import resources_dir as resources_dir
from tests.core.chat.chat_integration_test_support import start_runtime as start_runtime
from tests.core.chat.chat_loop_support import session_address
from tests.core.runs.runs_test_support import RunTimelines

# These tests drive Tools of their own, beyond the shared default's working set.
ALL_TOOLS = {"mode": "all"}

_png_stream = io.BytesIO()
Image.new("RGB", (12, 8), "blue").save(_png_stream, format="PNG")
_PNG_BYTES = _png_stream.getvalue()


@pytest.mark.asyncio
async def test_image_recording_correlates_preparation_transport_latency_and_cache(
    start_runtime: StartRuntime, respx_mock: respx.MockRouter
) -> None:
    def reply(delta: JsonObject, reason: str, cached: int) -> httpx.Response:
        body = {
            "choices": [{"delta": delta, "finish_reason": reason}],
            "usage": {
                "prompt_tokens": 3000,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        }
        return httpx.Response(
            200,
            text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    read = {"name": "read", "arguments": '{"path":"diagram.png"}'}
    calls = [{"index": 0, "id": "call_1", "type": "function", "function": read}]
    replies = iter(
        [
            reply({"tool_calls": calls}, "tool_calls", 0),
            reply({"content": "done"}, "stop", 2048),
        ]
    )

    async def exchange(request: httpx.Request) -> httpx.Response:
        trace = request.extensions["trace"]
        for protocol, method in (("http11", b"CONNECT"), ("http2", b"POST")):
            await trace(
                f"{protocol}.send_request_body.started", {"request": SimpleNamespace(method=method)}
            )
            await trace(f"{protocol}.send_request_body.complete", {})
            await trace(f"{protocol}.receive_response_headers.complete", {})
        return next(replies)

    route = respx_mock.post(url__regex=r".*/chat/completions").mock(side_effect=exchange)
    async with start_runtime() as runtime:
        agent = runtime.agents.create("coder", "Coder", model="fake-provider/fake-model-vision")
        Path(agent.workspace, "diagram.png").write_bytes(_PNG_BYTES)
        record = runtime.attachment_store.store("private-image.png", _PNG_BYTES)
        runtime.performance.start_recording()
        await runtime.chat_loop.send(
            "coder",
            [MediaBlock("media", record.id, record.filename, record.media_type)],
            session_id="image-recording",
        )
        result = await runtime.performance.stop_recording()

    encoded = base64.b64encode(_PNG_BYTES).decode()
    trace = Path(result["trace_path"]).read_text("utf-8")
    assert encoded not in trace and "private-image.png" not in trace and "test-key" not in trace
    events = json.loads(trace)["traceEvents"]
    [prepare] = [e for e in events if e["name"] == "prepare history media"]
    [tool] = [e for e in events if e["name"] == "prepare Tool media"]
    dispatches = [e for e in events if e["name"] == "provider.image_request"]
    responses = [e for e in events if e["name"] == "provider response"]
    first_outputs = [e for e in events if e["name"] == "first output"]
    assert len(route.calls) == 2
    for phase in ("http_prepare_upload", "http_upload", "http_wait_headers"):
        spans = [e for e in events if e["name"] == f"provider.{phase}"]
        assert [e["args"]["iteration"] for e in spans] == [1, 2]
        assert all(e["pid"] == prepare["pid"] and e["dur"] >= 0 for e in spans)
    for call, dispatch, response, first in zip(
        route.calls, dispatches, responses, first_outputs, strict=True
    ):
        assert prepare["pid"] == tool["pid"] == dispatch["pid"] == response["pid"] == first["pid"]
        args = response["args"]
        assert args["image_count"] == args["iteration"]
        assert args["image_base64_bytes"] == args["image_count"] * len(encoded)
        assert args["first_token_ms"] >= 0
        assert args["input_tokens"] == 3000
        assert args["cache_read_tokens"] == (0 if args["iteration"] == 1 else 2048)
        assert "cache_write_tokens" not in args
        assert dispatch["args"]["payload_bytes"] == len(call.request.content)
        for key in ("run_id", "iteration"):
            assert dispatch["args"][key] == args[key] == first["args"][key]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "damaged", "compressible"),
    [
        ("user", False, False),
        ("user", True, False),
        ("tool", True, False),
        ("user", False, True),
        ("tool", False, True),
    ],
    ids=["user-resized", "user-damaged", "tool-damaged", "user-lossless", "tool-lossless"],
)
async def test_image_validation_and_known_limits_reach_chat_requests(
    start_runtime: StartRuntime, source: str, damaged: bool, compressible: bool
) -> None:
    class LimitedAdapter(FakeAdapter):
        @override
        def image_resolution(self, model_id):
            return ImageResolution(128, 16, 18) if source == "tool" else None

        @override
        def image_size_limit(self, model_id):
            return 512

        @override
        def wire_media_support(self, model_id):
            return frozenset({"image/png"})

        @override
        def estimate_request_input_tokens(self, messages, *, model_id, tools=None):
            return 2_000  # A usable calibration sample when the damaged image becomes text.

    responses: list[JsonObject] = [
        {"content": "done", "tool_calls": None, "usage": {"input_tokens": 3_000}}
    ]
    if source == "tool":
        responses.insert(
            0,
            {
                "content": None,
                "tool_calls": [
                    {"id": "read-image", "name": "read", "arguments": {"path": "image.png"}},
                ],
            },
        )
    adapter = LimitedAdapter(responses)
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        stream = io.BytesIO()
        pixels = (
            Image.new("RGB", (128, 64), "blue")
            if compressible
            else Image.frombytes("RGB", (128, 64), random.Random(9).randbytes(128 * 64 * 3))
        )
        pixels.save(stream, format="PNG", compress_level=0 if compressible else 6)
        original = stream.getvalue()
        if damaged:
            original = original[: len(original) // 2]
        path = Path(agent.workspace) / "image.png"
        path.write_bytes(original)
        content: str | list[ContentBlock] = "Inspect image.png"
        if source == "user":
            record = runtime.attachment_store.store("image.png", original)
            content = [
                MediaBlock(
                    type="media",
                    attachment_id=record.id,
                    filename=record.filename,
                    media_type=record.media_type,
                )
            ]
        answer = await runtime.chat_loop.send("coder", content, session_id="bounded-images")
        assert answer.usage is not None
        assert answer.usage["context_usage"]["provider_input_tokens"] == 3_000
        factor = runtime.usage_recorder.input_estimate_factor("fake-provider/fake-model-vision")
        assert factor > 1.0 if damaged else factor == 1.0
        messages = adapter.requests[-1].messages
        parts = (
            _tool_result_content_parts(messages)
            if source == "tool"
            else [
                part
                for message in messages
                if message.get("role") == "user" and isinstance(message.get("content"), list)
                for part in message["content"]
            ]
        )
        media = [part for part in parts if part.get("type") == "media"]
        notes = " ".join(part.get("text", "") for part in parts)
        if damaged:
            assert media == []
            assert "damaged or unreadable" in notes
        else:
            assert len(media) == 1
            delivered = base64.b64decode(media[0]["base64"])
            assert len(delivered) <= 512
            with Image.open(io.BytesIO(delivered)) as image:
                image.load()
                if compressible and source == "tool":
                    assert image.size == (96, 48)
                    assert image.tobytes() == pixels.resize(image.size).tobytes()
                elif compressible:
                    assert image.size == pixels.size
                    assert image.tobytes() == pixels.tobytes()
                else:
                    assert image.width < 128
            if not compressible:
                assert "resized from 128x64" in notes
                assert "original file is unchanged" in notes
        assert path.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,groups",
    [("user", [5]), ("tool", [1, 1, 1]), ("tool", [2, 2, 1])],
    ids=["user-over-budget", "tool-within-budget", "tool-over-budget"],
)
async def test_known_image_limit_keeps_the_first_images_and_all_tool_results(
    resources_dir: Path, start_runtime: StartRuntime, source: str, groups: list[int]
) -> None:
    count = sum(groups)
    _isolate_from_compaction(resources_dir, second_model=source == "user")

    class LimitedAdapter(FakeAdapter):
        @override
        def request_image_limit(self, model_id: str) -> int | None:
            return 1 if model_id == "other-vision" else 3

    responses: list[JsonObject] = [{"content": "done", "tool_calls": None}]
    if source == "tool":
        responses.insert(
            0,
            {
                "content": None,
                "tool_calls": [
                    {"id": f"capture-{i}", "name": "capture_images", "arguments": {"count": size}}
                    for i, size in enumerate(groups)
                ],
            },
        )
    adapter = LimitedAdapter(responses)
    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        stream = io.BytesIO()
        Image.new("RGB", (2304, 18), "red").save(stream, format="PNG")
        record = runtime.attachment_store.store("fixture.png", stream.getvalue())

        captures: list[int] = []

        def capture(_context: Any, arguments: JsonObject) -> JsonObject:
            captures.append(arguments["count"])
            return tool_success(
                {"count": arguments["count"]},
                artifacts=[
                    read_media_artifact(
                        attachment_id=record.id,
                        filename=record.filename,
                        media_type=record.media_type,
                    )
                    for _ in range(arguments["count"])
                ],
            )

        runtime.tools.register(
            "capture_images",
            "Test image source.",
            {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"],
                "additionalProperties": False,
            },
            capture,
        )
        content: str | list[ContentBlock] = "inspect the fixture images"
        if source == "user":
            content = [
                MediaBlock("media", record.id, record.filename, record.media_type)
                for _ in range(count)
            ]
        await runtime.chat_loop.send("coder", content, session_id="image-budget")
        assert len(adapter.requests) == (1 if source == "user" else 2)
        parts = _image_parts(adapter.requests[-1].messages)
        assert sum(part.get("type") == "media" for part in parts) == 3
        assert len(_delivery_paths(parts)) == count
        if count > 3:
            assert "resized from 2304x18" in parts[-1]["text"]
            assert "is shown" not in parts[-1]["text"]
        if source == "tool":
            assert sorted(captures) == sorted(groups)
            assert [
                sum(part["type"] == "media" for part in message[TOOL_RESULT_CONTENT_BLOCKS_FIELD])
                for message in adapter.requests[-1].messages
                if message["role"] == "tool"
            ] == ([2, 1, 0] if count > 3 else groups)
        persisted = runtime.chat_sessions.get(session_address("coder", "image-budget")).load()
        assert persisted[-1].status == "completed"
        assert "base64" not in json.dumps([message.to_dict() for message in persisted])
        assert Path(record.file_path).read_bytes() == stream.getvalue()
        if source == "tool":
            results = [message for message in persisted if message.role == "tool"]
            assert [message.tool_call_id for message in results] == [
                f"capture-{i}" for i in range(len(groups))
            ]
            artifact_count = 0
            for message in results:
                assert isinstance(message.content, str)
                artifact_count += len(json.loads(message.content)["artifacts"])
            assert artifact_count == count
        else:
            # The temporary Model takes the first deferred upload. That choice
            # must survive acknowledgement without retiring the first three
            # images for the Session's normal Model.
            adapter.response = {"content": "done"}
            for _ in range(2):
                run = await runtime.chat_loop.start_run(
                    "coder",
                    "Scheduled",
                    session_id="image-budget",
                    run_overrides=AgentOverrides(model="fake-provider/other-vision"),
                )
                await run.wait()
            smaller = _image_parts(adapter.requests[-2].messages)
            assert [i for i, block in enumerate(smaller[::2]) if block["type"] == "media"] == [3]
            assert _image_parts(adapter.requests[-1].messages) == smaller
            await runtime.chat_loop.send("coder", "Continue", session_id="image-budget")
            assert _image_parts(adapter.requests[-1].messages) == parts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "limit_kind", "count"),
    [("user", "body", 1), ("tool", "body", 2), ("user", "count", 2), ("tool", "413", 2)],
)
async def test_provider_media_overflow_defers_fresh_images_until_reopened(
    resources_dir: Path, start_runtime: StartRuntime, source: str, limit_kind: str, count: int
) -> None:
    _isolate_from_compaction(resources_dir)
    rejected: list[list[JsonObject]] = []
    limited = True

    class LimitedAdapter(FakeAdapter):
        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            parts = _image_parts(messages)
            if limited and sum(part["type"] == "media" for part in parts) >= count:
                rejected.append(parts)
                if source == "tool":
                    # A replay of the read calls could no longer find the originals.
                    for i in range(count):
                        Path(agent.workspace, f"{i}.png").unlink()
                if limit_kind == "count":
                    raise ProviderImageLimitError(1, "a request may include at most 1 images")
                if limit_kind == "413":
                    error = ProviderRequestTooLargeError(detail="HTTP request too large")
                    error.status_code = 413
                    raise error
                raise ProviderRequestTooLargeError(1001, 1000)
            return await super().send(messages, model_id=model_id, **kwargs)

    finished = {"content": "done", "tool_calls": None}
    responses: list[JsonObject] = [finished]
    if source == "tool":
        responses.insert(
            0,
            {
                "tool_calls": [
                    {"id": f"read-{i}", "name": "read", "arguments": {"path": f"{i}.png"}}
                    for i in range(count)
                ]
            },
        )
    adapter = LimitedAdapter(responses)
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        frames = []
        uploads: list[ContentBlock] = []
        for i in range(count):
            stream = io.BytesIO()
            pixels = Image.frombytes("RGB", (30, 20), random.Random(i).randbytes(30 * 20 * 3))
            pixels.save(stream, format="PNG")
            frames.append(stream.getvalue())
            if source == "user":
                record = runtime.attachment_store.store(f"{i}.png", frames[-1])
                uploads.append(MediaBlock("media", record.id, record.filename, record.media_type))
            else:
                Path(agent.workspace, f"{i}.png").write_bytes(frames[-1])

        def images(parts: list[JsonObject]) -> list[bytes]:
            return [base64.b64decode(part["base64"]) for part in parts if part["type"] == "media"]

        await runtime.chat_loop.send("coder", uploads or "inspect", session_id="too-large")
        assert len(rejected) == 1
        assert images(rejected[0]) == frames
        accepted = _image_parts(adapter.requests[-1].messages)
        assert images(accepted) == frames[:-1]
        assert any(part.get("text") and part not in rejected[0] for part in accepted)
        paths = _delivery_paths(accepted)
        assert [path.read_bytes() for path in paths] == frames
        saved = runtime.chat_sessions.get(session_address("coder", "too-large")).load()
        assert saved[-1].status == "completed"
        assert saved[-1].iteration_count == (2 if source == "tool" else 1)
        assert [msg.tool_call_id for msg in saved if msg.role == "tool"] == (
            [f"read-{i}" for i in range(count)] if source == "tool" else []
        )
        assert "base64" not in json.dumps([message.to_dict() for message in saved])

        # With the limit gone, the accepted prefix remains identical. Only a new
        # read of the saved copy delivers the missing pixels, under its own id.
        limited = False
        adapter.response = [
            {
                "tool_calls": [
                    {"id": "reopen", "name": "read", "arguments": {"path": paths[-1].as_posix()}}
                ]
            },
            finished,
        ]
        await runtime.chat_loop.send("coder", "Open the last image.", session_id="too-large")
        assert _image_parts(adapter.requests[-2].messages) == accepted
        reopened = _image_parts(adapter.requests[-1].messages)
        assert reopened[: len(accepted)] == accepted
        assert images(reopened) == frames


@pytest.mark.asyncio
async def test_conditional_image_limit_expires_after_the_affected_request(
    start_runtime: StartRuntime,
) -> None:
    attempts: list[list[str]] = []

    class LimitedAdapter(FakeAdapter):
        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            visible = {
                message["tool_call_id"]: image_payload_digest(part["media_type"], part["base64"])
                for message in messages
                if message["role"] == "tool"
                for part in message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD, ())
                if part["type"] == "media"
            }
            attempts.append(list(visible))
            if "large" in visible and len(visible) > 2:
                raise ProviderImageLimitError(
                    2,
                    "Large image in batch",
                    request_only=True,
                    trigger_digests=(visible["large"],),
                )
            return await super().send(messages, model_id=model_id, **kwargs)

    def read(*names: str) -> JsonObject:
        return {
            "tool_calls": [
                {"id": name, "name": "read", "arguments": {"path": name + ".png"}} for name in names
            ]
        }

    adapter = LimitedAdapter(
        [read("early"), read("large"), read("a", "b", "c"), read("d"), {"content": "done"}]
    )
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        Image.new("RGB", (3001, 1), "red").save(Path(agent.workspace, "large.png"))
        for name in ("early", "a", "b", "c", "d"):
            Path(agent.workspace, name + ".png").write_bytes(_PNG_BYTES)
        await runtime.chat_loop.send("coder", "Inspect", session_id="conditional")
        # Retire only the delivered trigger, preserving the prefix and every new image.
        assert attempts == [
            [],
            ["early"],
            ["early", "large"],
            ["early", "large", "a", "b", "c"],
            ["early", "a", "b", "c"],
            ["early", "a", "b", "c", "d"],
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_outcome", ["success", "failed", "cancelled"])
async def test_prior_images_are_retired_only_after_an_accepted_response(
    resources_dir: Path, start_runtime: StartRuntime, first_outcome: str
) -> None:
    _isolate_from_compaction(resources_dir, second_model=True)
    attempted = asyncio.Event()
    image_limit: int | None = 1

    rejected_counts: list[int] = []
    first_run = True

    class LimitedAdapter(FakeAdapter):
        @override
        def request_image_limit(self, model_id: str) -> int | None:
            return image_limit

        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            if first_run:
                attempted.set()
                if first_outcome == "failed":
                    rejected_counts.append(
                        sum(p["type"] == "media" for p in _image_parts(messages))
                    )
                    raise ProviderRequestTooLargeError(1001, 1000)
                if first_outcome == "cancelled":
                    await asyncio.Future()
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = LimitedAdapter({"content": "done", "tool_calls": None})
    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        record = runtime.attachment_store.store("fixture.png", _PNG_BYTES)
        image: list[ContentBlock] = [
            MediaBlock("media", record.id, record.filename, record.media_type)
        ]
        if first_outcome == "cancelled":
            runtime.chat_sessions.create("coder", session_id="image-delivery")
            run = await runtime.chat_loop.start_run("coder", image, session_id="image-delivery")
            await attempted.wait()
            run.request_cancel(reason="user")
            with pytest.raises(RunCancelledError):
                await run.wait()
        elif first_outcome == "failed":
            with pytest.raises(ProviderRequestTooLargeError) as failure:
                await runtime.chat_loop.send("coder", image, session_id="image-delivery")
            # Once the text alone is too large, surface that rejection and stop.
            assert rejected_counts == [1, 0]
            assert (failure.value.size_bytes, failure.value.max_bytes) == (1001, 1000)
        else:
            await runtime.chat_loop.send("coder", image, session_id="image-delivery")

        first_run = False
        await runtime.chat_loop.send("coder", image, session_id="image-delivery")
        messages = adapter.requests[-1].messages

        def visible_uploads(request: list[JsonObject]) -> list[bool]:
            return [
                any(part.get("type") == "media" for part in message["content"])
                for message in request
                if message.get("role") == "user" and isinstance(message.get("content"), list)
            ]

        # Only accepted inputs give way to new ones. Otherwise both are fresh
        # and the first image must be shown before the second, even after failure.
        assert visible_uploads(messages) == [first_outcome != "success", first_outcome == "success"]

        image_limit = None
        await runtime.chat_loop.send("coder", "Continue.", session_id="image-delivery")
        assert _image_parts(adapter.requests[-1].messages) == _image_parts(messages)

        # A different Model can receive deferred images. An acknowledged image
        # already retired to make room stays retired on that route as well.
        runtime.agent_resolver.update_session_overrides(
            session_address("coder", "image-delivery"),
            {"model": "fake-provider/other-vision"},
        )
        await runtime.chat_loop.send("coder", "Compare.", session_id="image-delivery")
        switched = adapter.requests[-1]
        assert switched.model_id == "other-vision"
        assert visible_uploads(switched.messages) == [first_outcome != "success", True]


def _isolate_from_compaction(resources_dir: Path, *, second_model: bool = False) -> None:
    """Give the vision Model a Context large enough that no image Run compacts."""
    model_file = resources_dir / "models" / "fake-provider.json"
    catalog = json.loads(model_file.read_text(encoding="utf-8"))
    catalog["models"]["fake-model-vision"]["context_window"] = 1_000_000
    if second_model:
        catalog["models"]["other-vision"] = catalog["models"]["fake-model-vision"]
    model_file.write_text(json.dumps(catalog), encoding="utf-8")


def _tool_result_content_parts(messages: list[JsonObject]) -> list[JsonObject]:
    """Return every Run-local rich content part across Tool Results."""
    return [
        part
        for message in messages
        if message.get("role") == "tool"
        and isinstance(message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD), list)
        for part in message[TOOL_RESULT_CONTENT_BLOCKS_FIELD]
        if isinstance(part, dict)
    ]


def _image_parts(messages: list[JsonObject]) -> list[JsonObject]:
    """Image and accompanying text blocks across uploads and Tool Results."""
    parts: list[JsonObject] = []
    for message in messages:
        if message["role"] == "user" and isinstance(message.get("content"), list):
            parts.extend(message["content"])
        elif message["role"] == "tool":
            parts.extend(message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD, []))
    return parts


def _delivery_paths(parts: list[JsonObject]) -> list[Path]:
    return [
        Path(part["text"].rsplit("Path: ", 1)[1].removesuffix("]"))
        for part in parts
        if "Path: " in part.get("text", "")
    ]


@pytest.mark.asyncio
async def test_read_image_stays_on_its_tool_result_until_compaction_for_vision_model(
    tmp_path: Path, start_runtime: StartRuntime
) -> None:
    class DeletingAdapter(FakeAdapter):
        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            if len(self.requests) == 1:
                assert Path(agent.workspace).joinpath("diagram.png").read_bytes() == original_bytes
                Path(agent.workspace).joinpath("diagram.png").unlink()
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = DeletingAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {"id": "call_read", "name": "read", "arguments": {"path": "diagram.png"}}
                ],
            },
            {
                "content": None,
                "tool_calls": [
                    {"id": "read_text", "name": "read", "arguments": {"path": "notes.txt"}}
                ],
            },
            {"content": "I can see the diagram.", "tool_calls": None},
        ]
    )
    async with start_runtime(adapter) as runtime:
        timelines = RunTimelines(runtime.chat_run_manager)
        agent = runtime.agents.create(
            "coder", "Coder Agent", model="fake-provider/fake-model-vision"
        )
        buffer = io.BytesIO()
        Image.new("RGB", (16, 12), "blue").save(buffer, format="PNG")
        original_bytes = buffer.getvalue()
        Path(agent.workspace).joinpath("diagram.png").write_bytes(original_bytes)

        Path(agent.workspace).joinpath("notes.txt").write_text("test", encoding="utf-8")
        assistant = await runtime.chat_loop.send(
            "coder", "Look at diagram.png", session_id="session-one"
        )

        assert assistant.content == "I can see the diagram."

        # The follow-up provider request carries the image on its correlated
        # Tool Result, without fabricating another user turn.
        tool_result_parts = _tool_result_content_parts(adapter.requests[1].messages)
        media_parts = [part for part in tool_result_parts if part.get("type") == "media"]
        assert len(media_parts) == 1
        assert media_parts[0]["media_type"] == "image/png"
        later_parts = _tool_result_content_parts(adapter.requests[2].messages)
        assert [part for part in later_parts if part.get("type") == "media"] == media_parts
        assert runtime.chat_runs is not None
        assert "base64" not in json.dumps(
            [
                event.payload
                for run in runtime.chat_runs._runs.values()
                for event in await timelines.events(run)
            ]
        )
        with (
            Image.open(io.BytesIO(base64.b64decode(media_parts[0]["base64"]))) as delivered,
            Image.open(io.BytesIO(original_bytes)) as original,
        ):
            assert delivered.size == (16, 12)
            assert delivered.tobytes() == original.tobytes()

        # The canonical Session persists the original user turn and the compact Tool
        # envelope with a reference to a stored copy of the pixels; base64 never
        # reaches history.
        messages = runtime.chat_sessions.get(session_address("coder", "session-one")).load()
        assert [message.role for message in messages if message.role != "note"] == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
            "run_summary",
        ]
        assert all(
            not isinstance(message.content, list) for message in messages if message.role == "user"
        )
        persisted = json.dumps([message.to_dict() for message in messages])
        assert "base64" not in persisted
        (stored,) = next(message for message in messages if message.role == "tool").tool_media or []
        record = runtime.attachment_store.get(stored["attachment_id"])
        assert Path(record.file_path).read_bytes() == original_bytes

        # The next Run sends the same bytes on the same Tool Result, although the
        # workspace file is gone, so the cached request prefix stays valid.
        assert isinstance(adapter.response, list)
        adapter.response.append({"content": "Still visible.", "tool_calls": None})
        await runtime.chat_loop.send(
            "coder",
            "Continue without reopening it.",
            session_id="session-one",
        )
        next_run_parts = _tool_result_content_parts(adapter.requests[3].messages)
        assert [part for part in next_run_parts if part.get("type") == "media"] == media_parts


@pytest.mark.asyncio
@pytest.mark.parametrize("source_format", ["PNG", "TIFF"])
async def test_rereading_overwritten_image_delivers_each_calls_own_pixels(
    tmp_path: Path, start_runtime: StartRuntime, source_format: str
) -> None:
    colors = [(255, 0, 0), (255, 0, 0), (0, 0, 255), (0, 255, 0)]
    frames = []
    for color in colors:
        buffer = io.BytesIO()
        Image.new("RGB", (16, 12), color).save(buffer, format=source_format)
        frames.append(buffer.getvalue())

    class OverwritingAdapter(FakeAdapter):
        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            step = len(self.requests)
            if step > len(frames):
                assert not any(
                    block["type"] == "media" for block in _tool_result_content_parts(messages)
                )
                return await super().send(messages, model_id=model_id, **kwargs)
            results = [
                message
                for message in messages
                if message.get("role") == "tool" and TOOL_RESULT_CONTENT_BLOCKS_FIELD in message
            ]
            # Id-less streams name every call tool_call_0, so each result is
            # matched to its own pixels by its Tool message, not its call id.
            assert [message["tool_call_id"] for message in results] == ["tool_call_0"] * step
            for index, result in enumerate(results):
                media = [
                    part
                    for part in result[TOOL_RESULT_CONTENT_BLOCKS_FIELD]
                    if part.get("type") == "media"
                ]
                if index == 1:
                    # The repeated read keeps its own stored copy and path.
                    assert not media
                    assert len(result[TOOL_RESULT_CONTENT_BLOCKS_FIELD]) == 2
                    continue
                assert len(media) == 1
                assert media[0]["media_type"] == "image/png"
                raw = base64.b64decode(media[0]["base64"])
                with (
                    Image.open(io.BytesIO(raw)) as delivered,
                    Image.open(io.BytesIO(frames[index])) as original,
                ):
                    assert delivered.format == "PNG"
                    assert delivered.size == (16, 12)
                    assert delivered.getpixel((0, 0)) == colors[index]
                    assert delivered.tobytes() == original.tobytes()
            if step < len(frames):
                # Every Tool call reads the exact same path, as in a render loop.
                image_path.write_bytes(frames[step])
            else:
                image_path.unlink()
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = OverwritingAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {"id": "tool_call_0", "name": "read", "arguments": {"path": "front.png"}}
                ],
            }
            for _ in frames
        ]
        + [{"content": "done", "tool_calls": None}]
    )
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        image_path = Path(agent.workspace) / "front.png"
        await runtime.chat_loop.send("coder", "Inspect each render", session_id="reread")
        assert len(adapter.requests) == len(frames) + 1
        session = runtime.chat_sessions.get(session_address("coder", "reread"))
        persisted = session.load()
        assert "base64" not in json.dumps([message.to_dict() for message in persisted])
        # Every call keeps its own stored copy, not the file the next call overwrote.
        stored = [
            item["attachment_id"]
            for message in persisted
            if message.role == "tool"
            for item in message.tool_media or []
        ]
        assert len(set(stored)) == len(frames)
        # Imported history can reuse both message and call ids. A rebuild must
        # still deliver the original frame with each occurrence.
        rebuilt = await runtime.chat_loop._requests.build_request_state(
            agent,
            session,
            inputs=RequestBuildInputs(
                input_modalities=frozenset({"text", "image"}),
                wire_media_types=IMAGE_WIRE_MEDIA_TYPES,
                session_messages_override=[
                    replace(message, id="reused") if message.role == "tool" else message
                    for message in persisted
                ],
            ),
        )
        assert _tool_result_content_parts(rebuilt.messages) == _tool_result_content_parts(
            adapter.requests[-1].messages
        )

        # A context hook must be able to remove the repeated read as well as
        # its source. No copy can reappear when the request gets projected again.
        def redact(_context: Any, *, messages: list[JsonObject]) -> list[JsonObject]:
            for message in messages:
                blocks = message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
                if blocks:
                    blocks[:] = [block for block in blocks if block["type"] != "media"]
            return messages

        assert runtime.extensions is not None
        runtime.extensions.install_handler("redact", "context", redact)
        adapter.response = {"content": "done"}
        await runtime.chat_loop.send("coder", "Continue.", session_id="reread")


# About 2 s per case: sixteen durable Model steps on a real Runtime, each re-encoding up
# to fourteen images, are what exercise the eviction and reopening sequence end to end.
# Each case also covers the run without pressure until its first eviction.
@pytest.mark.asyncio
@pytest.mark.parametrize("budget_kind", ["count", "body", "learned-count"])
async def test_long_mixed_image_run_keeps_images_and_can_reopen_originals(
    resources_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_runtime: StartRuntime,
    budget_kind: str,
    respx_mock: respx.MockRouter,
) -> None:
    count_limit = budget_kind != "body"
    learned_count = budget_kind == "learned-count"
    provider_pressure = budget_kind == "body"
    # Isolate byte pressure from token Compaction with a realistic large Context.
    _isolate_from_compaction(resources_dir)
    rejected_sizes: list[int | None] = []
    frames = [_PNG_BYTES + bytes([index]) * 140_000 for index in range(14)]
    responses: list[JsonObject] = [
        {
            "content": f"inspection-{index}",
            "tool_calls": [
                {
                    "id": f"call-{index}",
                    "name": "read" if index % 2 == 0 else "mcp_capture",
                    "arguments": {"path": f"frame-{index}.png"}
                    if index % 2 == 0
                    else {"index": index},
                }
            ],
        }
        for index in range(14)
    ]
    responses.extend(
        [
            {
                "content": "compare original",
                "tool_calls": [
                    {
                        "id": "reopen",
                        "name": "read",
                        "arguments": {"path": "frame-0.png"},
                    }
                ],
            },
            {"content": "done", "tool_calls": None},
        ]
    )
    rebuilt_requests: list[list[JsonObject]] = []
    live_budgets: list[wire_shaping.RequestImageBudget] = []

    class RebuildingAdapter(FakeAdapter):
        @override
        def estimate_request_input_tokens(self, messages, *, model_id, tools=None):
            # Estimate the same visible Tool names as the recorded send (for
            # example, powershell on Windows), including when called before send.
            messages, tools = wire_shaping.model_facing_request(list(messages), list(tools or []))
            return super().estimate_request_input_tokens(messages, model_id=model_id, tools=tools)

        @override
        def request_image_limit(self, model_id: str) -> int | None:
            # The next single-frame step should fit after each retirement.
            if learned_count:
                return wire.request_image_limit(model_id)
            return 4 if count_limit else None

        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            if learned_count:
                await wire.send(messages, model_id=model_id, **kwargs)
            if provider_pressure:
                plan = wire._request_plan(
                    messages, model_id, lambda: wire._build_payload(messages, model_id, **kwargs)
                )
                try:
                    await prepare_request(plan)
                except ProviderRequestTooLargeError as error:
                    rejected_sizes.append(error.size_bytes)
                    raise
            if len(self.requests) == 10:
                session = runtime.chat_sessions.get(session_address("coder", "session-one"))
                rebuilt_requests.append(
                    await _restore_in_run_tool_result_content(
                        (
                            await loop._requests.build_request_state(
                                agent,
                                session,
                                inputs=RequestBuildInputs(
                                    input_modalities=frozenset({"text", "image"}),
                                    wire_media_types=IMAGE_WIRE_MEDIA_TYPES,
                                    image_budget=live_budgets[0],
                                ),
                            )
                        ).messages,
                        messages,
                        image_budget=live_budgets[0],
                    )
                )
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = RebuildingAdapter(responses)
    async with start_runtime(adapter) as runtime:
        loop = runtime.chat_loop
        wire = OpenAICompatibleAdapter(
            runtime.providers.get("fake-provider"),
            "test-key",
            model_lookup=lambda model_id: runtime.models.get("fake-provider", model_id),
        )
        if learned_count:

            def reject_image_count(request: httpx.Request) -> httpx.Response:
                payload = json.loads(request.content)
                count = sum(
                    part.get("type") == "image_url"
                    for message in payload["messages"]
                    if isinstance(message.get("content"), list)
                    for part in message["content"]
                )
                if count > 4:
                    rejected_sizes.append(count)
                    return httpx.Response(
                        400,
                        json={
                            "error": {
                                "type": "invalid_request_error",
                                "message": "Upstream request failed: [invalid_request_error] "
                                "a request may include at most 4 images",
                            }
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )

            respx_mock.post(url__regex=r".*/chat/completions").mock(side_effect=reject_image_count)
        # Five encoded frames fit beside the request's ~40 KB of text and Tools; six do not.
        monkeypatch.setattr(wire, "request_body_limit", lambda model_id: 1024 * 1024)
        monkeypatch.setattr(runtime.storage, "load_reflection_settings", lambda: {"enabled": False})
        try:
            # Exercise the exact shared artifact contract used by MCP binary results,
            # alternating with the real read Tool; no external Blender process needed.
            original_build = loop._requests.build_request_state

            async def capture_budget(
                agent: Any, session: Any, *, inputs: RequestBuildInputs
            ) -> Any:
                if inputs.image_budget is not None and not live_budgets:
                    live_budgets.append(inputs.image_budget)
                return await original_build(agent, session, inputs=inputs)

            monkeypatch.setattr(loop._requests, "build_request_state", capture_budget)

            def capture(_context: Any, arguments: JsonObject) -> JsonObject:
                index = arguments["index"]
                record = runtime.attachment_store.store(f"frame-{index}.png", frames[index])
                return tool_success(
                    {"frame": index},
                    artifacts=[
                        read_media_artifact(
                            attachment_id=record.id,
                            filename=record.filename,
                            media_type=record.media_type,
                        )
                    ],
                )

            runtime.tools.register(
                "mcp_capture",
                "Capture a test frame.",
                {
                    "type": "object",
                    "properties": {"index": {"type": "integer"}},
                    "required": ["index"],
                    "additionalProperties": False,
                },
                capture,
            )
            agent = runtime.agents.create(
                "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
            )
            for index, frame in enumerate(frames):
                Path(agent.workspace).joinpath(f"frame-{index}.png").write_bytes(frame)
            assistant = await loop.send(
                "coder", "Inspect successive frames", session_id="session-one"
            )
            assert assistant.content == "done"
            assert len(adapter.requests) == 16
            for iteration, request in enumerate(adapter.requests):
                images = [
                    part
                    for part in _tool_result_content_parts(request.messages)
                    if part["type"] == "media"
                ]
                expected_indices = list(range(iteration)) if iteration <= 14 else [*range(14), 0]
                first_pressure = 6 if provider_pressure else 5
                pressure_steps = range(first_pressure, len(adapter.requests), 2)
                retired = 2 * sum(step <= iteration for step in pressure_steps)
                expected_indices = expected_indices[retired:]
                assert [base64.b64decode(part["base64"]) for part in images] == [
                    frames[index] for index in expected_indices
                ]
                if count_limit:
                    assert len(images) <= 4
                if iteration and iteration not in pressure_steps:
                    previous_images = [
                        part
                        for part in _tool_result_content_parts(
                            adapter.requests[iteration - 1].messages
                        )
                        if part["type"] == "media"
                    ]
                    assert images[: len(previous_images)] == previous_images
                for index in range(iteration):
                    if index < 14:
                        assert any(
                            message.get("content") == f"inspection-{index}"
                            for message in request.messages
                        )
            rebuilt_images = [
                part
                for part in _tool_result_content_parts(rebuilt_requests[0])
                if part["type"] == "media"
            ]
            assert [base64.b64decode(part["base64"]) for part in rebuilt_images] == frames[6:10]
            session = runtime.chat_sessions.get(session_address("coder", "session-one"))
            persisted = session.load()
            saved_steps = [message for message in persisted if message.role == "assistant"]
            for step, sent in zip(saved_steps, adapter.requests, strict=True):
                # Count/body retirements must replace the prepared accounting too:
                # estimated input describes exactly the request the Provider accepted.
                assert step.usage is not None
                assert step.usage["input_tokens_estimated"] is True
                assert step.usage["input_tokens"] == estimate_wire_request_input_tokens(
                    adapter, sent.messages, model_id=sent.model_id, tools=sent.kwargs["tools"]
                )
            assert persisted[-1].iteration_count == 16
            assert not any(message.role == "error" for message in persisted)
            assert len(rejected_sizes) == (5 if provider_pressure else 1 if learned_count else 0)
            assert runtime.chat_runs is not None
            assert "base64" not in json.dumps([message.to_dict() for message in persisted])
            assert len([message for message in persisted if message.role == "tool"]) == 15
            # The next Run sends the images the last request ended with: retirements
            # persist with the Session, so the cached request prefix stays valid.
            assert isinstance(adapter.response, list)
            adapter.response.append({"content": "again", "tool_calls": None})
            await loop.send("coder", "Anything else?", session_id="session-one")
            assert _tool_result_content_parts(
                adapter.requests[-1].messages
            ) == _tool_result_content_parts(adapter.requests[15].messages)
            for message in persisted:
                if message.role == "tool":
                    assert isinstance(message.content, str)
                    artifacts = json.loads(message.content)["artifacts"]
                    if message.name == "read":
                        assert artifacts == []
                        assert message.tool_display is not None
                        assert message.tool_display["media_files"]
                    else:
                        record = runtime.attachment_store.get(artifacts[0]["attachment_id"])
                        assert Path(record.file_path).read_bytes() in frames
        finally:
            await wire.aclose()


@pytest.mark.asyncio
async def test_read_image_degrades_to_note_for_non_vision_model(
    start_runtime: StartRuntime,
) -> None:
    adapter = FakeAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {"id": "call_read", "name": "read", "arguments": {"path": "diagram.png"}}
                ],
            },
            {"content": "I cannot view the image directly.", "tool_calls": None},
        ]
    )
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder",
            "Coder Agent",
            model="fake-provider/fake-model-v1",
            permission_profile="restricted",
            tool_access={"mode": "selected", "allowed": ["read"]},
        )
        Path(agent.workspace).joinpath("diagram.png").write_bytes(_PNG_BYTES)

        # The run must complete without raising even though the model lacks vision.
        assistant = await runtime.chat_loop.send(
            "coder", "Look at diagram.png", session_id="session-one"
        )

        assert assistant.content == "I cannot view the image directly."

        # No base64 image part reaches the non-vision provider; the correlated
        # Tool Result receives a path-bearing capability note instead.
        tool_result_parts = _tool_result_content_parts(adapter.requests[1].messages)
        assert all(part.get("type") != "media" for part in tool_result_parts)
        note = next(
            part
            for part in tool_result_parts
            if part.get("type") == "text" and "no vision capability" in str(part.get("text"))
        )
        assert "diagram.png" in note["text"]

        # No synthetic user message is persisted for the fallback either.
        messages = runtime.chat_sessions.get(session_address("coder", "session-one")).load()
        assert [message.role for message in messages if message.role != "note"] == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "run_summary",
        ]
        assert all(
            not isinstance(message.content, list) for message in messages if message.role == "user"
        )

        published = Path(note["text"].rsplit("Path: ", 1)[1].removesuffix("]"))
        assert published.read_bytes() == _PNG_BYTES
        # Another Session's attachment lies in vBot's data folder: reading it
        # needs the user's approval, which they reject here.
        runs = runtime.chat_runs
        assert runs is not None
        seen: set[str] = set()
        asked: list[str] = []

        def reject(snapshot: dict[str, Any]) -> None:
            for request in snapshot["requests"]:
                if request["id"] not in seen:
                    seen.add(request["id"])
                    asked.append(request["id"])
                    runs.resolve_approval(request["id"], "reject")

        runs.add_approvals_changed_callback(reject)
        for session_id, fresh, allowed in [
            ("session-one", False, True),
            ("another-session", False, False),
            ("session-one", True, False),
        ]:
            if fresh:
                runtime.chat_sessions.delete(session_address("coder", session_id))
            adapter.response = [
                {
                    "content": None,
                    "tool_calls": [
                        {"id": "reopen", "name": "read", "arguments": {"path": str(published)}}
                    ],
                },
                {"content": "done", "tool_calls": None},
            ]
            await runtime.chat_loop.send("coder", "Read the saved image.", session_id=session_id)
            result = next(
                message
                for message in reversed(
                    runtime.chat_sessions.get(session_address("coder", session_id)).load()
                )
                if message.role == "tool"
            )
            assert isinstance(result.content, str)
            envelope = json.loads(result.content)
            assert envelope["ok"] is allowed
            if not allowed:
                assert envelope["error"]["code"] == "permission_denied"
            assert len(asked) == (0 if allowed else 1)
            asked.clear()


@pytest.mark.asyncio
async def test_fork_replays_attachment_paths_within_its_current_permission_boundary(
    start_runtime: StartRuntime,
) -> None:
    finished = {"content": "done", "tool_calls": None}

    def read(path: str) -> JsonObject:
        return {"tool_calls": [{"id": "read-image", "name": "read", "arguments": {"path": path}}]}

    def delivery_paths(messages: list[JsonObject]) -> list[Path]:
        return _delivery_paths(_image_parts(messages))

    adapter = FakeAdapter([read("diagram.png"), finished])
    async with start_runtime(adapter) as runtime:
        agent = runtime.agents.create(
            "coder",
            "Coder",
            model="fake-provider/fake-model-v1",
            permission_profile="full_access",
            tool_access=ALL_TOOLS,
        )
        Path(agent.workspace, "diagram.png").write_bytes(_PNG_BYTES)
        record = runtime.attachment_store.store("upload.png", _PNG_BYTES)
        await runtime.chat_loop.send(
            "coder",
            [MediaBlock("media", record.id, record.filename, record.media_type)],
            session_id="source",
        )
        source_paths = delivery_paths(adapter.requests[-1].messages)
        assert len(source_paths) == 2
        assert all(p.read_bytes() == _PNG_BYTES for p in source_paths)

        # A recorded Tool argument and its result keep the literal path the Model saw.
        adapter.response = [read(str(source_paths[0])), finished]
        await runtime.chat_loop.send("coder", "Reopen the saved upload.", session_id="source")
        source_prefix = adapter.requests[-1].messages
        source_paths = delivery_paths(source_prefix)
        fork = await runtime.chat_sessions.fork(session_address("coder", "source"))
        adapter.response = finished
        await runtime.chat_loop.send("coder", "Continue.", session_id=fork.id)
        fork_messages = adapter.requests[-1].messages
        assert delivery_paths(fork_messages) == source_paths
        assert [m for m in fork_messages if m["role"] in {"tool", "assistant"}][:-1] == [
            m for m in source_prefix if m["role"] in {"tool", "assistant"}
        ]

        # Narrow the running Agent between two Model requests. The next request
        # re-publishes structured media under the fork's grant. Literal prior
        # arguments remain auditable; a new read of the old shared path is denied.
        def restrict(_context: Any, _arguments: JsonObject) -> JsonObject:
            runtime.agent_resolver.set_session_permission_rules(fork.address, profile="restricted")
            return tool_success({})

        runtime.tools.register("narrow", "Narrow test permissions.", {"type": "object"}, restrict)
        runs = runtime.chat_runs
        assert runs is not None
        approvals = set()

        def reject(snapshot: JsonObject) -> None:
            for request in snapshot["requests"]:
                if request["id"] not in approvals:
                    approvals.add(request["id"])
                    runs.resolve_approval(request["id"], "reject")

        runs.add_approvals_changed_callback(reject)
        adapter.response = [
            {"tool_calls": [{"id": "narrow", "name": "narrow", "arguments": {}}]},
            read(str(source_paths[0])),
            finished,
        ]
        await runtime.chat_loop.send("coder", "Change permissions.", session_id=fork.id)
        restricted_paths = delivery_paths(adapter.requests[-1].messages)
        assert [p.name for p in restricted_paths] == [p.name for p in source_paths]
        assert all(p.parent.name == fork.generation_id for p in restricted_paths)
        assert all(p.read_bytes() == _PNG_BYTES for p in restricted_paths)
        assert len(approvals) == 1
        last_tool = next(m for m in reversed(fork.load()) if m.role == "tool")
        assert isinstance(last_tool.content, str)
        assert json.loads(last_tool.content)["error"]["code"] == "permission_denied"
        adapter.response = [read(str(restricted_paths[0])), finished]
        await runtime.chat_loop.send("coder", "Read the local copy.", session_id=fork.id)
        last_tool = next(m for m in reversed(fork.load()) if m.role == "tool")
        assert isinstance(last_tool.content, str)
        assert json.loads(last_tool.content)["ok"]
        assert len(approvals) == 1


@pytest.mark.asyncio
async def test_full_network_upload_trims_old_tool_batches_once_before_dispatch(
    resources_dir: Path,
    start_runtime: StartRuntime,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.chat import _agentic_progression
    from core.chat.recovery import RecoveryBudget, RoutePatience

    # The first preflight must leave this one actual attempt available.
    monkeypatch.setattr(RecoveryBudget, "patience", lambda self, target: RoutePatience(attempts=1))

    # Exercise the full path with three small read batches instead of 32 MiB of data.
    monkeypatch.setattr(_agentic_progression, "_IMAGE_UPLOAD_LIMIT", 1024)
    monkeypatch.setattr(_agentic_progression, "_IMAGE_UPLOAD_TARGET", 384)
    _isolate_from_compaction(resources_dir)
    uploads: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        index = len(uploads)
        uploads.append(request.content.count(b"data:image/"))
        delta: JsonObject = {"content": "done"}
        if index < 3:
            function = {"name": "read", "arguments": json.dumps({"path": f"{index}.png"})}
            delta = {
                "tool_calls": [
                    {"type": "function", "id": f"call_{index}", "index": 0, "function": function}
                ]
            }
        reason = "tool_calls" if index < 3 else "stop"
        body = {"choices": [{"delta": delta, "finish_reason": reason}]}
        return httpx.Response(
            200,
            text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    respx_mock.post(url__regex=r".*/chat/completions").mock(side_effect=reply)
    async with start_runtime() as runtime:
        agent = runtime.agents.create("coder", "Coder", model="fake-provider/fake-model-vision")
        for index in range(3):
            Path(agent.workspace, f"{index}.png").write_bytes(_PNG_BYTES)
        await runtime.chat_loop.send("coder", "inspect", session_id="trim")
        await runtime.chat_loop.send("coder", "again", session_id="trim")
        assert uploads == [0, 1, 2, 2, 2]
        statuses = [
            record.status
            for page in runtime.usage_recorder.read_since()
            for record in page.records
            if record.kind == "chat" and record.session_id == "trim"
        ]
        assert statuses == ["completed"] * len(uploads)


@pytest.mark.asyncio
async def test_learned_gateway_body_threshold_spares_uploads_and_preserves_fresh_images(
    resources_dir: Path, start_runtime: StartRuntime
):
    from core.providers.adapter import recoverable_body_limit

    _isolate_from_compaction(resources_dir)
    uploads = []

    class Gateway(FakeAdapter):
        @override
        async def send(self, messages: list[dict], *, model_id: str, **kwargs: Any) -> dict:
            images = sum(
                isinstance(msg.get("content"), list)
                and sum(part.get("type") == "media" for part in msg["content"])
                or 0
                for msg in messages
            )
            large = any(
                msg.get("role") == "user" and msg.get("content") == "follow-up" for msg in messages
            ) and bool(images)
            if large and recoverable_body_limit(model_id) == 999:
                raise ProviderRequestTooLargeError(1000, 999)
            uploads.append(images)
            if large:
                error = ProviderRequestTooLargeError(detail="HTTP request too large")
                error.size_bytes = 1000
                error.status_code = 413
                raise error
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = Gateway({"content": "done", "tool_calls": None})
    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder", model="fake-provider/fake-model-vision", tool_access=ALL_TOOLS
        )
        record = runtime.attachment_store.store("fixture.png", _PNG_BYTES)
        image: list[ContentBlock] = [
            MediaBlock("media", record.id, record.filename, record.media_type)
        ]
        for session in ("first", "second"):
            await runtime.chat_loop.send("coder", image, session_id=session)
            await runtime.chat_loop.send("coder", "follow-up", session_id=session)
        assert uploads == [1, 1, 0, 1, 0]
