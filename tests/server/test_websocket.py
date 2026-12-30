"""Tests for the /ws event socket, window presence and the terminal socket."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator, MutableMapping
from contextlib import aclosing
from pathlib import Path
from typing import Any, cast, override

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.websockets import WebSocketDisconnect  # type: ignore[import-not-found]

from core.access.config import access_config
from core.computers import ComputerError
from core.tools.terminal_manager import TerminalClosedError, TerminalNotFoundError
from server._streams import _stream_websocket_events
from server._terminal_socket import TERMINAL_SOCKET_QUEUE_LIMIT, serve_terminal_socket
from server.app import create_app
from server.events import APP_ERROR_EVENT, RUN_STARTED_SERVER_EVENT
from tests.server.rpc_test_support import StubAdapter, StubRuntime


@pytest.mark.parametrize("host", ["192.168.10.25", "vbot.home.arpa", "localhost", "testserver"])
def test_websocket_transports_reject_cross_origin_browsers_and_allow_the_server_origin(
    tmp_path: Path,
    host: str,
) -> None:
    app = create_app(
        runtime=cast(Any, StubRuntime(tmp_path, StubAdapter())),
        server_bind={"listen_host": "0.0.0.0", "listen_port": 8420, "port_source": "cli"},
        access=access_config("lan", allow_hosts=["vbot.home.arpa"]),
    )
    rejected_codes: dict[str, int] = {}

    with TestClient(app) as client:
        for path in ("/ws", "/ws/logs?file=2026-08-10", "/ws/terminals/term-1"):
            with (
                pytest.raises(WebSocketDisconnect) as exc_info,
                client.websocket_connect(path, headers={"origin": "https://attacker.example"}),
            ):
                pass
            rejected_codes[path] = exc_info.value.code
        with client.websocket_connect(
            "/ws",
            headers={"host": f"{host}:8420", "origin": f"http://{host}:8420"},
        ) as websocket:
            hello = websocket.receive_json()

    assert set(rejected_codes.values()) == {1008}
    assert len(rejected_codes) == 3
    assert hello["type"] == "connection_ready"


def test_websocket_forwards_run_lifecycle_without_deltas_or_provider_metadata(
    tmp_path: Path,
) -> None:
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "reasoning_delta", "text": "Readable thinking"},
            {"type": "reasoning_meta", "reasoning_meta": {"secret": "opaque"}},
            {"type": "content_delta", "text": "Hello"},
            {"type": "finish", "reason": "stop"},
        ],
        block=True,
    )
    runtime = StubRuntime(tmp_path, adapter)
    runtime.agents.update("coder", model="openai/gpt-5.2::api-key")
    app = create_app(runtime=cast(Any, runtime))

    async def release_with_controls(run_id: str) -> None:
        await adapter.request_started.wait()
        app.state.chat_runs.get(run_id).set_compaction_state("idle")
        adapter.release.set()

    with TestClient(app) as client:
        client.post(
            "/api/rpc",
            json={
                "method": "session.create",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        )
        with client.websocket_connect("/ws") as websocket:
            assert websocket.receive_json()["type"] == "connection_ready"
            response = client.post(
                "/api/rpc",
                json={
                    "method": "chat.stream",
                    "params": {"agent_id": "coder", "session_id": "session-one", "content": "Hi"},
                },
            )
            run_id = response.json()["result"]["run_id"]
            assert client.portal is not None
            client.portal.call(release_with_controls, run_id)
            events = []
            while True:
                event = websocket.receive_json()
                assert event["type"] != "heartbeat", "Run settlement was not delivered"
                events.append(event)
                if (
                    event["type"] == "resource_changed"
                    and event["payload"]["kind"] == "sessions"
                    and event["payload"].get("scope", {}).get("run_id") == run_id
                ):
                    break

    run_events = [
        event["payload"]
        for event in events
        if event["type"].startswith("run_") and event["payload"]["run_id"] == run_id
    ]
    assert [
        event["output"]["state"]
        for event in run_events
        if event["run_event_type"] == "provider_request_status"
    ] == ["waiting", "finished"]
    assert [
        event["output"] for event in run_events if event["run_event_type"] == "run_controls_changed"
    ] == [
        {"compaction": "idle", "background_tool_call_ids": []},
        {"compaction": "unavailable", "background_tool_call_ids": []},
    ]
    assert [
        event["run_event_type"]
        for event in run_events
        if event["run_event_type"] not in {"provider_request_status", "run_controls_changed"}
    ] == ["run_started", "model_step_usage", "run_completed"]
    assert all(
        (event["agent_id"], event["project_id"], event["session_id"])
        == ("coder", None, "session-one")
        for event in run_events
    )
    sequences = [event["run_event_sequence"] for event in run_events]
    assert sequences == sorted(set(sequences))
    terminal = run_events[-1]
    assert terminal["status"] == "completed" and terminal["iteration_count"] == 1
    assert terminal["timing"]["duration_ms"] >= 0
    usage = next(
        event["output"] for event in run_events if event["run_event_type"] == "model_step_usage"
    )
    assert usage["usage"]["output_tokens"] > 0
    assert usage["iteration_count"] == terminal["iteration_count"]
    assert events[-1]["payload"] == {
        "kind": "sessions",
        "scope": {
            "agent_id": "coder",
            "project_id": None,
            "session_id": "session-one",
            "run_id": run_id,
        },
    }
    hidden = (
        "reasoning_delta",
        "assistant_output_delta",
        "tool_call_delta",
        "reasoning_meta",
        "opaque",
        "Readable thinking",
        "Hello",
    )
    assert [fragment for fragment in hidden if fragment in str(run_events)] == []


def test_websocket_forwards_bus_events_and_unsubscribes_on_disconnect(tmp_path: Path) -> None:
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path, StubAdapter())))

    async def utf8_server(scope: Any, receive: Any, send: Any) -> None:
        # Like the real server, encode each text frame as UTF-8.
        async def send_encoded(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "websocket.send" and message.get("text") is not None:
                message["text"].encode()
            await send(message)

        await app(scope, receive, send_encoded)

    with TestClient(utf8_server) as client:
        with client.websocket_connect("/ws") as websocket:
            assert websocket.receive_json()["type"] == "connection_ready"
            # Half an emoji is a lone surrogate that UTF-8 cannot encode.
            app.state.event_bus.publish(APP_ERROR_EVENT, {"message": "Task failed \ud83d"})
            event = websocket.receive_json()

        app.state.event_bus.publish(RUN_STARTED_SERVER_EVENT, {"run_id": "run-one"})
        wait_for_event_bus_subscribers(app, expected_count=0)

    assert event["type"] == APP_ERROR_EVENT
    assert event["payload"] == {"message": "Task failed �"}


def test_window_presence_roster_follows_connects_and_disconnects(tmp_path: Path) -> None:
    """Each window registers in the presence roster with its client-minted
    connection id and derived browser/OS; joining and leaving push a clients
    resource_changed signal to the other open windows, never to the window
    itself."""
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path, StubAdapter())))
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    def roster(client: TestClient) -> list[dict[str, Any]]:
        response = client.post("/api/rpc", json={"method": "client.list"})
        return cast(list[dict[str, Any]], response.json()["result"]["clients"])

    with TestClient(app) as client:
        before_any_window = roster(client)
        with client.websocket_connect(
            "/ws?connection_id=tab-a&accessor=browser", headers={"user-agent": user_agent}
        ) as window_a:
            # The hello follows registration, so the roster already lists the window.
            assert window_a.receive_json()["type"] == "connection_ready"
            [tab_a] = roster(client)

            with client.websocket_connect("/ws?connection_id=tab-b&accessor=desktop") as window_b:
                assert window_b.receive_json()["type"] == "connection_ready"
                join_signal = window_a.receive_json()
                both = {entry["connection_id"] for entry in roster(client)}

            leave_signal = window_a.receive_json()
            remaining = [entry["connection_id"] for entry in roster(client)]

    assert before_any_window == []
    expected_tab_a = {
        "connection_id": "tab-a",
        "accessor": "browser",
        "browser": "Chrome",
        "os": "Windows",
        "status": "connected",
    }
    assert {key: tab_a[key] for key in expected_tab_a} == expected_tab_a
    assert both == {"tab-a", "tab-b"}
    for signal in (join_signal, leave_signal):
        assert (signal["type"], signal["payload"]) == ("resource_changed", {"kind": "clients"})
    assert remaining == ["tab-a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_send", [False, True])
async def test_websocket_disconnect_during_hello_unregisters_client(
    tmp_path: Path, blocked_send: bool
) -> None:
    app = create_app(runtime=cast(Any, StubRuntime(tmp_path, StubAdapter())))
    endpoint = next(
        cast(Any, route).endpoint for route in app.routes if getattr(route, "path", None) == "/ws"
    )

    class DisconnectingWebSocket:
        def __init__(self) -> None:
            self.app = app
            self.query_params: dict[str, str] = {
                "connection_id": "disconnecting-tab",
                "accessor": "browser",
            }
            self.headers: dict[str, str] = {}
            self.scope: dict[str, Any] = {}
            self.sending_hello = asyncio.Event()

        async def accept(self) -> None:
            return None

        async def send_text(self, _text: str) -> None:
            self.sending_hello.set()
            if blocked_send:
                await asyncio.Future[None]()
            raise WebSocketDisconnect(code=1001)

        async def receive(self) -> dict[str, Any]:
            await self.sending_hello.wait()
            if not blocked_send:
                await asyncio.Future[None]()
            return {"type": "websocket.disconnect"}

    with TestClient(app):
        async with asyncio.timeout(2):
            await endpoint(DisconnectingWebSocket())
        assert app.state.client_registry.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["disconnect", "cancel", "send_failure", "stream_end"])
async def test_websocket_receives_during_blocked_send_and_settles_both_directions(
    ending: str,
) -> None:
    """Slow speaker delivery must not delay microphone, control, or disconnect frames."""
    incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    received: asyncio.Queue[bytes | str] = asyncio.Queue()
    sending = asyncio.Event()
    release_send = asyncio.Event()
    send_settled = asyncio.Event()
    stream_closed = asyncio.Event()
    waiting_receives = 0
    sent: list[Any] = []
    stream_tasks: set[asyncio.Task[Any] | None] = set()

    class Socket:
        async def receive(self) -> dict[str, Any]:
            nonlocal waiting_receives
            stream_tasks.add(asyncio.current_task())
            waiting_receives += 1
            try:
                return await incoming.get()
            finally:
                waiting_receives -= 1

        async def send_bytes(self, data: bytes) -> None:
            stream_tasks.add(asyncio.current_task())
            sending.set()
            try:
                await release_send.wait()
                if ending == "send_failure":
                    raise WebSocketDisconnect(code=1001)
                sent.append(data)
            finally:
                send_settled.set()

        async def send_text(self, data: str) -> None:
            sent.append(json.loads(data))

    async def output() -> AsyncGenerator[bytes | dict[str, Any]]:
        stream_tasks.add(asyncio.current_task())
        try:
            yield b"assistant"
            yield {"type": "caption"}
        finally:
            stream_closed.set()

    async with aclosing(output()) as stream, asyncio.timeout(1):
        task = asyncio.create_task(
            _stream_websocket_events(
                cast(Any, Socket()),
                stream,
                on_binary=received.put_nowait,
                on_text=received.put_nowait,
            )
        )
        try:
            await sending.wait()
            incoming.put_nowait({"type": "websocket.receive", "bytes": b"microphone"})
            incoming.put_nowait({"type": "websocket.receive", "text": "playback report"})
            assert await received.get() == b"microphone"
            assert await received.get() == "playback report"
            assert not send_settled.is_set()

            if ending == "disconnect":
                incoming.put_nowait({"type": "websocket.disconnect"})
                assert await task is False
            elif ending == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release_send.set()
                if ending == "send_failure":
                    with pytest.raises(WebSocketDisconnect):
                        await task
                else:
                    assert await task is True
                    assert sent == [b"assistant", {"type": "caption"}]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert send_settled.is_set()
    assert stream_closed.is_set()
    assert waiting_receives == 0
    assert all(task is not None and task.done() for task in stream_tasks)


class StubTerminalWebsocketManager:
    def __init__(self) -> None:
        self.unsubscribed = False

    def add_changed_callback(self, _callback: Any) -> Any:
        def unsubscribe() -> None:
            self.unsubscribed = True

        return unsubscribe

    def watch_for_operator(self, terminal_id: str) -> AsyncIterator[dict[str, Any]]:
        return self._frames(terminal_id)

    async def _frames(self, terminal_id: str) -> AsyncIterator[dict[str, Any]]:
        if terminal_id.startswith("missing"):
            raise TerminalNotFoundError(f"Terminal Session not found: {terminal_id}")
        yield {
            "type": "terminal_ready",
            "sequence": 2,
            "terminal": {"terminal_id": terminal_id, "state": "working"},
            "ansi": "\x1b[2Jready",
        }
        yield {"type": "terminal_output", "sequence": 3, "data": "next"}
        yield {
            "type": "terminal_state",
            "sequence": 4,
            "terminal": {"terminal_id": terminal_id, "state": "exited"},
        }


def test_terminal_websocket_sends_snapshot_then_live_output_and_terminal_state(
    tmp_path: Path,
) -> None:
    runtime = StubRuntime(tmp_path, StubAdapter())
    terminal_manager = StubTerminalWebsocketManager()
    runtime.terminal_manager = cast(Any, terminal_manager)
    app = create_app(runtime=cast(Any, runtime))

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/terminals/term-1") as websocket,
    ):
        events = [websocket.receive_json() for _ in range(3)]

    assert events == [
        {
            "type": "terminal_ready",
            "input_ack": True,
            "sequence": 2,
            "terminal": {"terminal_id": "term-1", "state": "working"},
            "ansi": "\x1b[2Jready",
        },
        {"type": "terminal_output", "sequence": 3, "data": "next"},
        {
            "type": "terminal_state",
            "sequence": 4,
            "terminal": {"terminal_id": "term-1", "state": "exited"},
        },
    ]
    assert terminal_manager.unsubscribed


class StubTerminalRequestManager(StubTerminalWebsocketManager):
    """A Terminal that stays live until the socket's requests were applied."""

    def __init__(self) -> None:
        super().__init__()
        self.applied: list[tuple[str, Any]] = []
        self.done = asyncio.Event()

    async def send_operator_input(self, terminal_id: str, data: str) -> dict[str, Any]:
        if data == "closed":
            raise TerminalClosedError("Terminal Session is no longer running")
        self.applied.append(("input", data))
        return {"terminal_id": terminal_id}

    async def resize_for_operator(
        self, terminal_id: str, *, columns: int, rows: int
    ) -> dict[str, Any]:
        if columns < 40:
            self.done.set()
            raise ValueError("columns must be between 40 and 240")
        self.applied.append(("resize", (columns, rows)))
        return {"terminal_id": terminal_id, "columns": columns, "rows": rows}

    @override
    async def _frames(self, terminal_id: str) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "terminal_ready", "sequence": 1, "terminal": {}, "ansi": ""}
        await self.done.wait()
        yield {"type": "terminal_state", "sequence": 2, "terminal": {"state": "exited"}}


def test_terminal_websocket_applies_operator_requests_in_order_and_answers_them(
    tmp_path: Path,
) -> None:
    runtime = StubRuntime(tmp_path, StubAdapter())
    terminal_manager = StubTerminalRequestManager()
    runtime.terminal_manager = cast(Any, terminal_manager)
    app = create_app(runtime=cast(Any, runtime))

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/terminals/term-1") as websocket,
    ):
        assert websocket.receive_json()["type"] == "terminal_ready"
        for fields in ({}, {"request": True}):
            websocket.send_json({"type": "resize", "columns": 85, "rows": 23, **fields})
            assert websocket.receive_json()["type"] == "protocol_error"
        websocket.send_json({"type": "input", "data": "ls"})
        websocket.send_json({"type": "resize", "request": 1, "columns": 100, "rows": 30})
        websocket.send_json({"type": "input", "request": 3, "data": "closed"})
        websocket.send_json({"type": "input", "request": 4, "data": "\r"})
        # A numbered write can pace the next chunk without waiting for any PTY output.
        replies = [websocket.receive_json() for _ in range(3)]
        websocket.send_json({"type": "resize", "request": 2, "columns": 1, "rows": 30})
        replies.extend(websocket.receive_json() for _ in range(2))

    assert terminal_manager.applied == [("input", "ls"), ("resize", (100, 30)), ("input", "\r")]
    assert replies == [
        {
            "type": "resize_done",
            "request": 1,
            "terminal": {"terminal_id": "term-1", "columns": 100, "rows": 30},
        },
        {"type": "input_failed", "request": 3, "message": "Terminal Session is no longer running"},
        {"type": "input_done", "request": 4},
        {
            "type": "resize_failed",
            "request": 2,
            "message": "columns must be between 40 and 240",
        },
        {"type": "terminal_state", "sequence": 2, "terminal": {"state": "exited"}},
    ]


def test_terminal_websocket_closes_cleanly_when_subscription_setup_fails(
    tmp_path: Path,
) -> None:
    runtime = StubRuntime(tmp_path, StubAdapter())
    runtime.terminal_manager = cast(Any, StubTerminalWebsocketManager())
    app = create_app(runtime=cast(Any, runtime))

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/terminals/missing" + "x" * 128) as websocket,
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        websocket.receive_json()

    assert exc_info.value.code == 1008
    assert len(exc_info.value.reason.encode("utf-8")) <= 123


@pytest.mark.asyncio
async def test_terminal_disconnect_during_failed_snapshot_releases_both_readers() -> None:
    class Socket:
        async def receive(self) -> dict[str, str]:
            return {"type": "websocket.disconnect"}

    before = asyncio.all_tasks()
    async with asyncio.timeout(1):
        await serve_terminal_socket(
            cast(Any, Socket()), cast(Any, StubTerminalWebsocketManager()), "missing"
        )
    assert not (asyncio.all_tasks() - before)


@pytest.mark.asyncio
@pytest.mark.parametrize("resize_error", ["offline", "os_error", "unexpected"])
async def test_terminal_socket_recovers_or_releases_a_failed_request_worker(
    resize_error: str,
) -> None:
    ready = asyncio.Event()
    resized = asyncio.Event()
    frames: list[dict[str, Any]] = []
    requests = iter(
        [
            {"type": "input", "data": "x"},
            {"type": "resize", "request": 1, "columns": 50, "rows": 30},
            {"type": "resize", "request": 2, "columns": 100, "rows": 30},
        ]
    )

    class Manager:
        async def watch_for_operator(self, _terminal_id: str) -> AsyncGenerator[dict[str, Any]]:
            yield {"type": "terminal_ready"}
            await asyncio.Event().wait()

        async def send_operator_input(self, _terminal_id: str, _data: str) -> None:
            raise ComputerError("computer_offline", "Desktop offline")

        async def resize_for_operator(
            self, _terminal_id: str, *, columns: int, rows: int
        ) -> dict[str, Any]:
            if columns == 50:
                if resize_error == "os_error":
                    raise OSError("Native resize failed")
                if resize_error == "unexpected":
                    raise RuntimeError("Worker failed")
                raise ComputerError("computer_offline", "Desktop offline")
            return {"columns": columns, "rows": rows}

    class Socket:
        async def receive(self) -> dict[str, Any]:
            await ready.wait()
            request = next(requests, None)
            if request is not None:
                return {"type": "websocket.receive", "text": json.dumps(request)}
            await resized.wait()
            return {"type": "websocket.disconnect"}

        async def send_text(self, text: str) -> None:
            frame = json.loads(text)
            frames.append(frame)
            if frame["type"] == "terminal_ready":
                ready.set()
            elif frame["type"] == "resize_done":
                resized.set()

    async with asyncio.timeout(1):
        if resize_error == "unexpected":
            with pytest.raises(RuntimeError, match="Worker failed"):
                await serve_terminal_socket(cast(Any, Socket()), cast(Any, Manager()), "term-1")
            assert not resized.is_set()
            return
        await serve_terminal_socket(cast(Any, Socket()), cast(Any, Manager()), "term-1")

    resize_message = (
        "Desktop offline"
        if resize_error == "offline"
        else "The Terminal could not confirm the requested size"
    )
    assert frames == [
        {"type": "terminal_ready", "input_ack": True},
        {"type": "input_failed", "message": "Desktop offline"},
        {"type": "resize_failed", "request": 1, "message": resize_message},
        {"type": "resize_done", "request": 2, "terminal": {"columns": 100, "rows": 30}},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["input", "replies", "protocol_replies"])
async def test_terminal_socket_bounds_backlogs_and_settles_overloaded_connection(
    blocked: str,
) -> None:
    sending = asyncio.Event()
    applying = asyncio.Event()
    stream_closed = asyncio.Event()
    input_settled = asyncio.Event()
    applied = 0
    received = 0
    close_codes: list[int] = []

    class Manager:
        async def watch_for_operator(self, _terminal_id: str) -> AsyncGenerator[dict[str, Any]]:
            try:
                yield {"type": "terminal_ready"}
                await asyncio.Event().wait()
            finally:
                stream_closed.set()

        async def send_operator_input(self, _terminal_id: str, _data: str) -> None:
            nonlocal applied
            applied += 1
            applying.set()
            try:
                if blocked == "input":
                    await asyncio.Event().wait()
                raise TerminalClosedError("Terminal Session is no longer running")
            finally:
                input_settled.set()

    class Socket:
        async def receive(self) -> dict[str, Any]:
            nonlocal received
            await sending.wait()
            if blocked == "input" and received == 1:
                await applying.wait()
            if received > 3 * TERMINAL_SOCKET_QUEUE_LIMIT:
                # Without bounded queues the producer drains the entire flood
                # and remains here while the operation/send cannot progress.
                await asyncio.Event().wait()
            received += 1
            await asyncio.sleep(0)
            return {
                "type": "websocket.receive",
                "text": "[]" if blocked == "protocol_replies" else '{"type":"input","data":"x"}',
            }

        async def send_text(self, _text: str) -> None:
            sending.set()
            await asyncio.Event().wait()

        async def close(self, *, code: int, reason: str) -> None:
            close_codes.append(code)

    before = asyncio.all_tasks()
    async with asyncio.timeout(1):
        await serve_terminal_socket(cast(Any, Socket()), cast(Any, Manager()), "term-1")

    assert close_codes == [1013]
    assert received <= 2 * TERMINAL_SOCKET_QUEUE_LIMIT + 4
    assert applied <= TERMINAL_SOCKET_QUEUE_LIMIT + 2
    assert stream_closed.is_set()
    assert input_settled.is_set() is (blocked != "protocol_replies")
    assert not (asyncio.all_tasks() - before)


def wait_for_event_bus_subscribers(
    app: Any, *, expected_count: int, timeout_seconds: float = 2.0
) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if app.state.event_bus.subscriber_count == expected_count:
            return
        time.sleep(0.01)

    raise AssertionError(
        "timed out waiting for event-bus subscriber count "
        f"{expected_count}; got {app.state.event_bus.subscriber_count}"
    )
