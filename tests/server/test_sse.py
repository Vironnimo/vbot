"""Tests for server-sent run event streaming."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from threading import get_ident
from typing import Any, cast, override

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.requests import ClientDisconnect

from core.chat import ChatMessage
from core.chat.output_files import AssistantFileReference
from core.performance import PerformanceService
from core.performance.performance import reset_for_tests
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ASSISTANT_OUTPUT_EVENT,
    REASONING_DELTA_EVENT,
    Run,
)
from core.sessions import SessionAddress
from core.tools import FileReadState, register_read_tool
from server import _streams
from server._streams import _RunStreamingResponse, _sse_run_events
from server.app import create_app
from server.file_delivery import FileDelivery
from tests.server.rpc_test_support import StubAdapter, StubRuntime

EXPECTED_SSE_EVENT_NAMES = [
    "run_started",
    "user_message_persisted",
    "provider_request_status",
    "reasoning_delta",
    "tool_call_delta",
    "reasoning",
    "assistant_output",
    "provider_request_status",
    "model_step_usage",
    "tool_call_started",
    "tool_call_result",
    "provider_request_status",
    "assistant_output_delta",
    "assistant_output",
    "provider_request_status",
    "model_step_usage",
    "run_completed",
]


@pytest.mark.parametrize("compact_deltas", [False, True])
def test_chat_stream_returns_sse_url_and_endpoint_replays_visible_timeline(
    tmp_path: Path, compact_deltas: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, workspace = _read_tool_runtime(tmp_path)

    # Exercise SSE with a real path display even when a loaded worker would
    # miss Chat's optional display deadline. ToolRegistry tests cover that fallback.
    async def display_for_chat(name: str, arguments: Any, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(runtime.tools.display_for_call, name, arguments, **kwargs)

    monkeypatch.setattr(runtime.tools, "display_for_chat", display_for_chat)
    app = create_app(runtime=cast(Any, runtime))
    cast(_GatedStubAdapter, runtime.adapter).gate = lambda: _until_sse_follows(app)

    with TestClient(app) as client:
        response = client.get(
            _stream_chat(client)["sse_url"],
            params={"compact_deltas": True} if compact_deltas else None,
        )

    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(response.text)
    assert [event["id"] for event in events] == [
        str(index) for index in range(1, len(EXPECTED_SSE_EVENT_NAMES) + 1)
    ]
    assert [event["event"] for event in events] == EXPECTED_SSE_EVENT_NAMES
    reasoning_delta_data = cast(
        dict[str, Any],
        next(event for event in events if event["event"] == "reasoning_delta")["data"],
    )
    tool_delta_data = cast(
        dict[str, Any],
        next(event for event in events if event["event"] == "tool_call_delta")["data"],
    )
    reasoning_data = cast(
        dict[str, Any], next(event for event in events if event["event"] == "reasoning")["data"]
    )
    tool_started_data = cast(
        dict[str, Any],
        next(event for event in events if event["event"] == "tool_call_started")["data"],
    )
    tool_result_data = cast(
        dict[str, Any],
        next(event for event in events if event["event"] == "tool_call_result")["data"],
    )
    assistant_delta_data = cast(
        dict[str, Any],
        next(event for event in events if event["event"] == "assistant_output_delta")["data"],
    )
    assistant_data = cast(
        dict[str, Any],
        next(event for event in reversed(events) if event["event"] == "assistant_output")["data"],
    )
    fingerprint = runtime.tools.schema_fingerprint("read")
    assert reasoning_delta_data["payload"]["reasoning_delta"] == "Thinking clearly"
    assert tool_delta_data["payload"]["name_delta"] == "read"
    assert tool_delta_data["payload"]["arguments_delta"] == '{"path":"note.txt"}'
    assert reasoning_data["payload"]["message"]["reasoning"] == "Thinking clearly"
    started_payload = dict(tool_started_data["payload"])
    display = started_payload.pop("display")
    assert (
        tool_result_data["payload"]["assistant_message_id"]
        == reasoning_data["payload"]["message"]["id"]
    )
    assert started_payload == {
        "assistant_message_id": reasoning_data["payload"]["message"]["id"],
        "tool_call": {
            "id": "call-one",
            "index": 0,
            "name": "read",
            "arguments": {"path": "note.txt"},
        },
        "schema_fingerprint": fingerprint,
    }
    assert display["version"] == 1
    assert display["summary"] == "note.txt"
    assert display["hidden_argument_keys"] == []
    assert display["facts"] == []
    assert display["primary"] == [
        {
            "kind": "path",
            "value": "note.txt",
            "full_value": str(workspace.joinpath("note.txt")).replace("\\", "/"),
            "truncate": "start",
            "tooltip": "always",
            "max_characters": 64,
            "quote": False,
            "copyable": True,
        }
    ]
    assert tool_result_data["payload"]["tool_call"] == {
        "id": "call-one",
        "index": 0,
        "name": "read",
    }
    assert tool_result_data["payload"]["result"]["ok"] is True
    assert tool_result_data["payload"]["result"]["error"] is None
    assert tool_result_data["payload"]["result"]["data"]["content"] == "1| SSE visible content"
    assert tool_result_data["payload"]["result"]["artifacts"] == []
    assert tool_result_data["payload"]["schema_fingerprint"] == fingerprint
    assert tool_result_data["payload"]["error_code"] is None
    assert "tool_call_failed" not in [event["event"] for event in events]
    assert "batch" not in response.text
    assert assistant_delta_data["payload"]["content_delta"] == "Done"
    if compact_deltas:
        assert (
            set(assistant_delta_data)
            == set(reasoning_delta_data)
            == {"sequence", "type", "payload"}
        )
    else:
        assert assistant_delta_data["run_id"] == assistant_data["run_id"]
        assert "timestamp" in reasoning_delta_data
    assert tool_delta_data["run_id"] == assistant_data["run_id"]
    assert tool_result_data["run_id"] == assistant_data["run_id"]
    assert assistant_data["payload"]["message"]["content"] == "Done"
    assert "reasoning_meta" not in response.text
    assert "reasoning_scope" not in response.text


def test_streaming_chat_projects_completed_path_line_in_stable_event(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    image = workspace / "streamed.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nstreamed")
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "content_delta", "text": f"Here: file:{image}"},
            {"type": "finish", "reason": "stop"},
        ]
    )
    runtime = StubRuntime(tmp_path, adapter)
    runtime.agents.update(
        "coder",
        model="openai/gpt-5.2::api-key",
        workspace=str(workspace),
    )
    app = create_app(runtime=cast(Any, runtime))

    with TestClient(app) as client:
        stream = _stream_chat(client, session_id="session-file", content="Show it")
        response = client.get(stream["sse_url"])

    assistant_event = next(
        event for event in _parse_sse(response.text) if event["event"] == ASSISTANT_OUTPUT_EVENT
    )
    assistant_content = assistant_event["data"]["payload"]["message"]["content"]
    assert assistant_content.startswith("Here: ![streamed.png](/api/files/")
    assert str(image) not in assistant_content
    canonical = runtime.chat_sessions.get(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-file")
    ).load()[-2]
    assert canonical.output_files == [
        AssistantFileReference(
            line_index=0,
            path=str(image.resolve()),
            start_index=6,
            end_index=11 + len(str(image)),
        )
    ]


def test_sse_endpoint_replays_a_finished_run_ending_after_the_requested_sequence(
    tmp_path: Path,
) -> None:
    runtime = StubRuntime(tmp_path, StubAdapter())
    app = create_app(runtime=cast(Any, runtime))

    async def execute(run: Run) -> str:
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "Hel"})
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "lo"})
        for index in range(4):
            run.emit("visible", {"index": index})
        return "done"

    async def finished_run() -> Run:
        address = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
        run = await app.state.chat_runs.start(address, execute)
        await run.wait()
        return cast(Run, run)

    with TestClient(app) as client:
        assert client.portal is not None
        client.post(
            "/api/rpc",
            json={
                "method": "session.create",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        )
        sse_url = f"/api/runs/{client.portal.call(finished_run).id}/events"
        # (query, Last-Event-ID header) -> replayed sequences. The finished Run
        # retains its ending from sequence 4: run_started and the deltas left.
        controls = [
            ("", None, [4, 5, 6, 7, 8]),
            ("?after_sequence=5", None, [6, 7, 8]),
            ("", "6", [7, 8]),
            # An explicit after_sequence wins over the reconnect header.
            ("?after_sequence=5", "7", [6, 7, 8]),
            # Malformed or negative cursors clamp to the whole retained ending.
            ("?after_sequence=bad", None, [4, 5, 6, 7, 8]),
            ("", "5_0", [4, 5, 6, 7, 8]),
            ("", "-8", [4, 5, 6, 7, 8]),
            # Nothing is left after the terminal event; the stream just closes.
            ("?after_sequence=8", None, []),
        ]
        replays = [
            _parse_sse(
                client.get(
                    f"{sse_url}{query}",
                    headers=None if last_event_id is None else {"Last-Event-ID": last_event_id},
                ).text
            )
            for query, last_event_id, _expected in controls
        ]
        missing_run = client.get("/api/runs/missing/events")

    assert [[event["data"]["sequence"] for event in replay] for replay in replays] == [
        expected for _query, _header, expected in controls
    ]
    assert all(
        (event["id"], event["event"]) == (str(event["data"]["sequence"]), event["data"]["type"])
        for replay in replays
        for event in replay
    )
    assert [event["event"] for event in replays[0]] == ["visible"] * 4 + ["run_completed"]
    assert missing_run.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending",
    [
        "close",
        "cancel",
        "projection_cancel",
        "projection_shutdown",
        "verification_shutdown",
        "shutdown",
        "replay_shutdown",
        "already_stopping",
        "socket_error",
        "socket_cancel",
    ],
)
async def test_sse_stream_close_removes_run_subscriber(
    ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(run_id="run-one", agent_id="coder", session_id="session-one")
    shutdown = asyncio.Event()
    if ending == "replay_shutdown":
        for _ in range(256):
            run.emit("visible", {"content": "hello"})
        stream = _sse_run_events(run, shutdown_event=shutdown)
        first = await anext(stream)
        asyncio.get_running_loop().call_soon(shutdown.set)
        frames = [first, *[frame async for frame in stream]]
        assert len(frames) < 256
        assert [int(_parse_sse(frame)[0]["id"]) for frame in frames] == list(
            range(1, len(frames) + 1)
        )
        assert run.subscriber_count == 0
        return
    if ending in {"socket_error", "socket_cancel"}:
        initial_tasks = asyncio.all_tasks()
        stream = _sse_run_events(run, shutdown_event=shutdown, heartbeat_interval_seconds=0)
        response = _RunStreamingResponse(stream, media_type="text/event-stream")

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                if ending == "socket_error":
                    raise OSError("socket closed")
                raise asyncio.CancelledError

        async def receive() -> dict[str, Any]:
            await asyncio.Future()
            raise AssertionError("unreachable")

        error = ClientDisconnect if ending == "socket_error" else asyncio.CancelledError
        with pytest.raises(error):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert run.subscriber_count == 0
        assert run.status.value == "running"
        assert not [task for task in asyncio.all_tasks() - initial_tasks if not task.done()]
        return
    stream = _sse_run_events(
        run, shutdown_event=shutdown, include_file_urls=ending == "verification_shutdown"
    )
    if ending == "already_stopping":
        shutdown.set()
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert run.subscriber_count == 0
        return
    next_event = asyncio.create_task(_read_next_sse_event(stream))

    # Allow the Run subscriber to enter before asserting its lifecycle.
    for _ in range(10):
        if run.subscriber_count == 1:
            break
        await asyncio.sleep(0)
    assert run.subscriber_count == 1

    if ending == "close":
        run.emit("visible", {"content": "hello"})
        rendered_event = await next_event
        assert "event: visible" in rendered_event
        assert run.subscriber_count == 1
        await stream.aclose()
    elif ending in {"projection_cancel", "projection_shutdown", "verification_shutdown"}:
        projecting = asyncio.Event()
        release_projection = asyncio.Event()

        async def paused_projection(value: Any, *args: Any, **kwargs: Any) -> Any:
            projecting.set()
            await release_projection.wait()
            return [] if ending == "verification_shutdown" else value

        if ending == "verification_shutdown":
            workers = _streams.RUN_PROJECTION_WORKERS.for_owner(run.id)
            monkeypatch.setattr(_streams.RUN_PROJECTION_WORKERS, "for_owner", lambda owner: workers)
            monkeypatch.setattr(workers, "run", paused_projection)
        else:
            monkeypatch.setattr(
                _streams, "remove_opaque_provider_metadata_async", paused_projection
            )
        run.emit("visible", {"url": "/api/files/token.signature"})
        await projecting.wait()
        if ending == "projection_cancel":
            next_event.cancel()
            with pytest.raises(asyncio.CancelledError):
                await next_event
        else:
            shutdown.set()
            release_projection.set()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(next_event, timeout=1)
    elif ending == "cancel":
        next_event.cancel()
        with pytest.raises(asyncio.CancelledError):
            await next_event
    else:
        shutdown.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(next_event, timeout=1)

    assert run.subscriber_count == 0
    assert run.status.value == "running"


@pytest.mark.asyncio
async def test_sse_stream_emits_heartbeat_while_run_is_quiet(tmp_path: Path) -> None:
    reset_for_tests()
    run = Run(run_id="run-heartbeat", agent_id="coder", session_id="session-one")
    stream = _sse_run_events(run, heartbeat_interval_seconds=0.001)

    heartbeat = await asyncio.wait_for(anext(stream), timeout=1)
    run.emit("visible", {"content": "hello"})
    while "event: visible" not in await asyncio.wait_for(anext(stream), timeout=1):
        pass

    assert heartbeat == "event: heartbeat\ndata: {}\n\n"
    assert run.subscriber_count == 1
    # Only Run events count as sent SSE events; heartbeats are transport-only.
    service = PerformanceService(tmp_path / "performance")
    assert (await service.snapshot())["counters"]["events.sse"] == 1
    await service.aclose()
    reset_for_tests()

    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_file_urls", [False, True])
async def test_sse_projects_assistant_file_references_to_signed_urls(
    tmp_path: Path, include_file_urls: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "sse.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    marker = f"file:{image}"
    message = ChatMessage.assistant(
        model="provider/model",
        content=f"{marker}\n[unverified](/api/files/forged.signature)",
        output_files=[
            AssistantFileReference(
                line_index=0, path=str(image.resolve()), start_index=0, end_index=len(marker)
            )
        ],
    )
    delivery = FileDelivery(secret=b"sse-secret")
    widget_url = delivery.widget_url("payload")
    run = Run(run_id="run-file", agent_id="coder", session_id="session-one")
    summary = {"reasoning_delta": "Plan", "summary_index": 0, "summary_text": "Plan"}
    run.emit(REASONING_DELTA_EVENT, summary)
    run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": widget_url})
    run.emit(
        ASSISTANT_OUTPUT_DELTA_EVENT,
        {"content_delta": "continued", "private_data": {"reasoning_meta": {"opaque": "secret"}}},
    )
    run.emit(
        ASSISTANT_OUTPUT_EVENT,
        {
            "message": message.to_dict(),
            "display": {"media_files": [{"path": str(image), "kind": "image"}]},
        },
    )
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1000)
    run_grant = delivery.bind_payload(
        delivery.open_extension_run(
            extension="fixture", page="page", epoch="epoch", group_id="group", run_id=run.id
        ),
        "device-one",
    )
    admitted = delivery.access_claims(run_grant["url"])
    assert admitted is not None
    event_loop_thread = get_ident()
    project_message = delivery.project_message
    projection_threads: list[int] = []

    def checked_projection(value: dict[str, Any]) -> dict[str, Any]:
        if value.get("output_files") or value.get("media_files") or "content_delta" in value:
            projection_threads.append(get_ident())
        return project_message(value)

    monkeypatch.setattr(delivery, "project_message", checked_projection)
    stream = _sse_run_events(
        run,
        file_delivery=delivery,
        include_file_urls=include_file_urls,
        file_actor=admitted["actor"],
        file_expires_at=admitted["expires_at"],
        compact_deltas=True,
    )

    summary_data = _parse_sse(await anext(stream))[0]["data"]
    assert summary_data["run_id"] == run.id and summary_data["payload"] == summary
    delta = await anext(stream)
    assert not projection_threads
    content_delta = _parse_sse(delta)[0]["data"]["payload"]["content_delta"]
    widget_claims = delivery.access_claims(content_delta)
    assert widget_claims is not None and widget_claims["actor"] == "device-one"
    extended_delta = await anext(stream)
    assert _parse_sse(extended_delta)[0]["data"]["payload"] == {
        "content_delta": "continued",
        "private_data": {},
    }
    # The Run URL's 120 seconds limit admission, not an already-open stream:
    # a long Run must still produce usable media for its live Device.
    monkeypatch.setattr("server.file_delivery.time.time", lambda: 1121)
    assert delivery.access_claims(run_grant["url"]) is None
    event = await anext(stream)
    await stream.aclose()

    assert _parse_sse(delta)[0]["event"] == ASSISTANT_OUTPUT_DELTA_EVENT
    assert len(projection_threads) == 2
    assert all(thread != event_loop_thread for thread in projection_threads)

    assert "output_files" not in event
    data = _parse_sse(event)[0]["data"]
    answer = data["payload"]["message"]
    (link,) = answer["file_links"]
    assert f"![sse.png]({link['url']})" in answer["content"]
    assert link["url"].startswith("/api/files/")
    # Only the current file's copy-path action receives the native path.
    assert link.pop("path") == str(image.resolve())
    assert json.dumps(str(image.resolve()))[1:-1] not in json.dumps(data)
    media_url = data["payload"]["display"]["media"][0]["url"]
    media_claims = delivery.access_claims(media_url)
    assert media_claims is not None and media_claims["actor"] == "device-one"
    if include_file_urls:
        assert len(data["file_urls"]) == 1
        url = data["file_urls"][0]
        assert url in data["payload"]["message"]["content"]
        assert delivery.resolve_token(url.removeprefix("/api/files/")) is not None
        claims = delivery.access_claims(url)
        assert claims is not None and claims["actor"] == "device-one"
    else:
        assert "file_urls" not in data

    assert run.subscriber_count == 0


async def _read_next_sse_event(stream: AsyncIterator[str]) -> str:
    return await anext(stream)


async def _until_sse_follows(app: Any) -> None:
    """Wait until an SSE client follows the running Run live.

    The server's WebSocket bridge follows every Run, so a second subscriber is
    the SSE client. A finished Run only replays its ending, so tests asserting a
    complete streamed timeline hold the first Model answer until then.
    """
    while not any(run.subscriber_count > 1 for run in app.state.chat_runs.active_runs()):
        await asyncio.sleep(0.001)


class _GatedStubAdapter(StubAdapter):
    """StubAdapter whose first stream waits for an optional ``gate``."""

    gate: Callable[[], Awaitable[None]] | None = None

    @override
    async def stream(self, messages: list[Any], *, model_id: str, **kwargs: Any) -> Any:
        gate, self.gate = self.gate, None
        if gate is not None:
            await gate()
        async for delta in super().stream(messages, model_id=model_id, **kwargs):
            yield delta


def _read_tool_runtime(tmp_path: Path) -> tuple[StubRuntime, Path]:
    """A runtime whose two-turn stream reads ``note.txt`` and then answers."""
    runtime = StubRuntime(tmp_path, _GatedStubAdapter(stream_deltas=_test_stream_turns()))
    register_read_tool(
        runtime.tools,
        attachment_store=None,
        speech_service=None,
        file_state=FileReadState(),
        speech_max_size_bytes=20_971_520,
    )
    workspace = tmp_path / "workspace"
    runtime.agents.update("coder", model="openai/gpt-5.2::api-key", workspace=str(workspace))
    workspace.mkdir(parents=True, exist_ok=True)
    workspace.joinpath("note.txt").write_text("SSE visible content", encoding="utf-8")
    return runtime, workspace


def _stream_chat(
    client: TestClient, *, session_id: str = "session-one", content: str = "Hi"
) -> dict[str, Any]:
    created = client.post(
        "/api/rpc",
        json={
            "method": "session.create",
            "params": {"agent_id": "coder", "session_id": session_id},
        },
    )
    assert created.json()["ok"] is True
    response = client.post(
        "/api/rpc",
        json={
            "method": "chat.stream",
            "params": {"agent_id": "coder", "session_id": session_id, "content": content},
        },
    )
    return cast(dict[str, Any], response.json()["result"])


def _parse_sse(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in body.strip().split("\n\n"):
        if not block:
            continue
        lines = block.splitlines()
        fields = dict(line.split(": ", 1) for line in lines)
        event_id = fields["id"]
        event_name = fields["event"]
        data = json.loads(fields["data"])
        events.append({"id": event_id, "event": event_name, "data": data})
    return events


def _test_stream_turns() -> list[Any]:
    return [
        [
            {"type": "reasoning_delta", "text": "Thinking clearly"},
            {"type": "reasoning_meta", "reasoning_meta": {"secret": "opaque"}},
            {"type": "tool_call_delta", "id": "call-one", "name_delta": "read"},
            {
                "type": "tool_call_delta",
                "id": "call-one",
                "arguments_delta": '{"path":"note.txt"}',
            },
            {"type": "finish", "reason": "tool_calls"},
        ],
        [
            {"type": "content_delta", "text": "Done"},
            {"type": "finish", "reason": "stop"},
        ],
    ]
