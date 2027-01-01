"""Tests for the /ws connection_ready handshake: replay cursor and reconnect snapshot."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.websockets import WebSocketDisconnect  # type: ignore[import-not-found]

from core.activity import IDLE, FinishedWork, SessionActivityState, WaitingFor
from core.runs import RunKind, RunStatus
from core.sessions import SessionAddress
from core.utils.timestamps import is_canonical_timestamp
from server import events as server_events
from server._streams import _shared_socket_frames, _stream_websocket_events
from server.app import create_app
from server.clients import ClientRegistry
from server.events import APP_ERROR_EVENT, ServerEventBus
from server.file_delivery import FileDelivery
from tests.server.rpc_test_support import StubAdapter, StubRuntime


def _set_bus_epoch(bus: ServerEventBus, epoch: str) -> None:
    """Give the bus a known epoch; the public ``epoch`` property is read-only."""
    bus._epoch = epoch  # type: ignore[attr-defined]


def _stub_app(tmp_path: Path) -> Any:
    runtime = StubRuntime(tmp_path, StubAdapter())
    app = create_app(runtime=cast(Any, runtime))
    app.state.runtime = runtime
    app.state.activity = SimpleNamespace(activities=[])
    app.state.update_availability = SimpleNamespace(status_without_io=lambda: None)
    return app


@pytest.mark.parametrize("creation_time_available", [True, False])
def test_websocket_handshake_sends_connection_ready_frame_with_no_pre_connect_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    creation_time_available: bool,
) -> None:
    """A fresh /ws connect receives a connection_ready hello first; pre-connect
    bus events are *not* re-delivered afterwards. Live events published after
    the connect still flow to the client."""
    app = _stub_app(tmp_path)
    if not creation_time_available:

        def unavailable() -> None:
            raise PermissionError("creation time unavailable")

        monkeypatch.setattr(
            "server._streams.psutil", SimpleNamespace(Process=unavailable, Error=OSError)
        )

    with TestClient(app) as client:
        bus = app.state.event_bus
        _set_bus_epoch(bus, "epoch-abc")

        for index in range(3):
            bus.publish("run_started", {"id": f"pre-{index}"})

        with client.websocket_connect("/ws") as websocket:
            hello = websocket.receive_json()
            bus.publish("run_started", {"id": "post-0"})
            bus.publish("run_output", {"id": "post-0"})
            first_live = websocket.receive_json()
            second_live = websocket.receive_json()

    # Sequence 4 is this window's own presence connect signal, published on
    # register before the hello read; the 3 pre-connect run events are not replayed.
    server = hello.pop("server")
    assert hello == {
        "type": "connection_ready",
        "epoch": "epoch-abc",
        "last_sequence": 4,
        "replay_status": "fresh",
        "active_runs": [],
        "permissions_approvals": {"revision": 0, "requests": [], "unanswered": []},
        "provider_usage": [],
        "app": {
            "activities": [],
            "application_update": {
                "installed": False,
                "available": None,
                "checked_at": None,
                "channel": None,
            },
            "webui_build_id": None,
        },
        "queues": [],
        "session_activity": [],
    }
    # The hello names the running server, so a late client knows since when it runs.
    assert set(server) == {"version", "started_at"}
    if creation_time_available:
        assert is_canonical_timestamp(server["started_at"])
    else:
        assert server["started_at"] == ""
    # No "sequence" field on the hello: it must not feed the client's
    # lastSequence bookkeeping.
    assert "sequence" not in hello
    assert (first_live["type"], first_live["payload"], first_live["sequence"]) == (
        "run_started",
        {"id": "post-0"},
        5,
    )
    assert (second_live["type"], second_live["sequence"]) == ("run_output", 6)


def test_websocket_handshake_replays_when_epoch_and_after_sequence_match(
    tmp_path: Path,
) -> None:
    """Resume path: same-epoch + after_sequence>0 replays retained events newer
    than the client's marker, then continues with live events."""
    app = _stub_app(tmp_path)

    with TestClient(app) as client:
        bus = app.state.event_bus
        _set_bus_epoch(bus, "epoch-abc")

        for index in range(5):
            bus.publish("run_started", {"id": f"event-{index + 1}"})

        # Surrounding whitespace around the query values is ignored.
        with client.websocket_connect("/ws?after_sequence=3&epoch=%20epoch-abc%20") as websocket:
            hello = websocket.receive_json()
            replayed = [websocket.receive_json() for _ in range(2)]

    assert hello["epoch"] == "epoch-abc"
    # 6 = 5 retained run events + this window's own presence connect signal.
    assert hello["last_sequence"] == 6
    assert hello["replay_status"] == "resumed"
    assert [(event["sequence"], event["payload"]["id"]) for event in replayed] == [
        (4, "event-4"),
        (5, "event-5"),
    ]


def test_websocket_handshake_live_only_for_stale_or_missing_epoch(
    tmp_path: Path,
) -> None:
    """B1 regression (server half): a stale or missing epoch must not strand
    the client. The hello frame is still sent, and only events published
    *after* the connect are delivered (no historical replay)."""
    app = _stub_app(tmp_path)
    connections: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    with TestClient(app) as client:
        bus = app.state.event_bus
        _set_bus_epoch(bus, "epoch-abc")
        for index in range(5):
            bus.publish("run_started", {"id": f"event-{index + 1}"})

        for name, query in (
            ("stale", "after_sequence=3000&epoch=stale-epoch"),
            ("missing", "after_sequence=3000"),
        ):
            with client.websocket_connect(f"/ws?{query}") as websocket:
                hello = websocket.receive_json()
                bus.publish("run_started", {"id": f"live-{name}"})
                connections[name] = (hello, websocket.receive_json())

    stale_hello, stale_live = connections["stale"]
    missing_hello, missing_live = connections["missing"]
    assert (stale_hello["epoch"], stale_hello["replay_status"]) == ("epoch-abc", "epoch_changed")
    assert (missing_hello["epoch"], missing_hello["replay_status"]) == ("epoch-abc", "fresh")
    for hello, live, name in (
        (stale_hello, stale_live, "stale"),
        (missing_hello, missing_live, "missing"),
    ):
        assert live["sequence"] == hello["last_sequence"] + 1
        assert live["payload"] == {"id": f"live-{name}"}


def test_websocket_handshake_reports_replay_gap_without_partial_replay(tmp_path: Path) -> None:
    """A cursor that fell out of retention, or that is ahead of the bus, is a
    gap: no partial replay, live events only. A cursor right before the oldest
    retained event still resumes."""
    app = _stub_app(tmp_path)
    connections: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}

    with TestClient(app) as client:
        bus = ServerEventBus(event_retention_limit=2)
        _set_bus_epoch(bus, "epoch-abc")
        app.state.event_bus = bus
        for index in range(4):
            bus.publish("run_started", {"id": f"event-{index + 1}"})

        # Each connect first publishes its own presence signal, so the bus
        # retains [last_sequence - 1, last_sequence] at the hello.
        for cursor in (3, 2, 99):
            with client.websocket_connect(f"/ws?after_sequence={cursor}&epoch=epoch-abc") as ws:
                hello = ws.receive_json()
                bus.publish("run_started", {"id": f"live-{cursor}"})
                connections[cursor] = (hello, ws.receive_json())
            if cursor == 3:
                assert hello["last_sequence"] == 5

    resumed_hello, first_resumed = connections[3]
    assert resumed_hello["replay_status"] == "resumed"
    assert first_resumed["sequence"] == 4
    for cursor in (2, 99):
        hello, first_event = connections[cursor]
        assert hello["replay_status"] == "gap"
        assert first_event["sequence"] == hello["last_sequence"] + 1
        assert first_event["payload"] == {"id": f"live-{cursor}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("overflow", ["count", "bytes"])
async def test_websocket_reconnects_if_retention_overflows_during_hello(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool, overflow: str
) -> None:
    import server.app as server_app

    bus = ServerEventBus(event_retention_limit=2, byte_limit=4096)
    _set_bus_epoch(bus, "epoch-abc")
    bus.publish("run_started", {"id": "before-connect"})
    app = _stub_app(tmp_path)
    app.state.event_bus = bus
    app.state.client_registry = ClientRegistry()
    app.state.server_identity = {"version": "1", "started_at": "2026-01-01T00:00:00.000000Z"}
    app.state.chat_runs = SimpleNamespace(
        approvals_snapshot=lambda: {"revision": 0, "requests": []}
    )
    monkeypatch.setattr(server_app, "_active_runs_snapshot", lambda _state: [])
    monkeypatch.setattr(server_app, "_queues_snapshot", lambda _state: [])
    frames: list[dict[str, Any]] = []
    closes: list[int] = []

    async def accept() -> None:
        pass

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    async def send_text(text: str) -> None:
        frame = json.loads(text)
        frames.append(frame)
        if frame["type"] == "connection_ready":
            if overflow == "bytes":
                bus.publish("run_output", {"content": "x" * 8192})
                assert bus.oldest_sequence is None
            else:
                for index in range(3):
                    bus.publish("run_started", {"id": str(index)})

    async def close(*, code: int, reason: str) -> None:
        closes.append(code)

    socket = SimpleNamespace(
        app=app,
        query_params={"epoch": bus.epoch, "after_sequence": "1"} if resume else {},
        headers={},
        scope={},
        accept=accept,
        receive=receive,
        send_text=send_text,
        close=close,
    )
    endpoint = next(
        cast(Any, route).endpoint for route in app.routes if getattr(route, "path", None) == "/ws"
    )
    async with asyncio.timeout(2):
        await endpoint(socket)

    assert [frame["type"] for frame in frames] == ["connection_ready"]
    hello = frames[0]
    assert hello["replay_status"] == ("resumed" if resume else "fresh")
    assert closes == [1013]
    assert bus.subscriber_count == 0
    # The client's unchanged cursor will be declared a gap at the next hello.
    cursor = 1 if resume else hello["last_sequence"]
    assert (
        server_app._connection_replay_status(
            bus,
            client_epoch=bus.epoch,
            client_after_sequence=cursor,
            last_sequence=bus.last_sequence,
        )
        == "gap"
    )


def _stub_run(run_id: str, **fields: Any) -> Any:
    values: dict[str, Any] = {
        "id": run_id,
        "agent_id": "coder",
        "project_id": None,
        "session_id": f"session-{run_id}",
        "run_kind": RunKind.USER,
        "status": RunStatus.RUNNING,
        "created_at": "2026-08-05T18:00:00+00:00",
        "iteration_count": 0,
        "last_sequence": 0,
        "controls": lambda: {"compaction": "unavailable", "background_tool_call_ids": []},
    }
    values.update(fields)
    return SimpleNamespace(**values)


class _QueuedItem:
    def __init__(self, item_id: str, *, internal: bool = False) -> None:
        self.item_id = item_id
        self.internal = internal

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.item_id, "internal": self.internal}


def test_websocket_hello_snapshots_running_runs_queues_and_session_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hello lets a reconnecting window re-attach running Runs over SSE,
    rebuild its Queues and show which Sessions work or wait without extra
    reads; activity changes follow as live events."""
    runs = [
        _stub_run(
            "run-running",
            project_id="acme",
            iteration_count=4,
            last_sequence=7,
        ),
        _stub_run("run-terminal", status=RunStatus.COMPLETED),
        # A review fork carries its source Session from the Run itself, so the
        # WebUI projects the review without a Session read.
        _stub_run(
            "run-refl",
            run_kind=RunKind.MEMORY_REFLECTION,
            source_session_id="session-source",
        ),
        _stub_run("run-system", run_kind=RunKind.SYSTEM, contributes_to_agent_activity=False),
    ]
    writer_session = SessionAddress(
        project_id="project-b", agent_id="writer", session_id="session-b"
    )
    coder_session = SessionAddress(project_id=None, agent_id="coder", session_id="session-a")
    queued = [
        (writer_session, _QueuedItem("second")),
        (coder_session, _QueuedItem("first")),
        (coder_session, _QueuedItem("hidden", internal=True)),
        (writer_session, _QueuedItem("third")),
    ]
    runtime = StubRuntime(tmp_path, StubAdapter())
    activity = runtime.session_activity
    app = create_app(runtime=cast(Any, runtime))
    started = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)
    activity.states[writer_session] = SessionActivityState(
        "waiting", started, WaitingFor(subagents=1)
    )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.chat_runs, "active_runs", lambda: list(runs))
        monkeypatch.setattr(app.state.chat_runs, "all_queued", lambda: list(queued))
        with client.websocket_connect("/ws") as websocket:
            hello = websocket.receive_json()
            assert client.portal is not None
            finished = FinishedWork(started, datetime(2026, 10, 21, 9, 5, tzinfo=UTC), 300_000)
            client.portal.call(activity.publish, writer_session, IDLE, finished)
            change = websocket.receive_json()

    def snapshot(run_id: str, **fields: Any) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "agent_id": "coder",
            "project_id": None,
            "session_id": f"session-{run_id}",
            "run_kind": "user",
            "status": "running",
            "started_at": "2026-08-05T18:00:00+00:00",
            "iteration_count": 0,
            "controls": {"compaction": "unavailable", "background_tool_call_ids": []},
            "controls_sequence": 0,
            "sse_url": f"/api/runs/{run_id}/events",
            **fields,
        }

    assert hello["active_runs"] == [
        snapshot("run-running", project_id="acme", iteration_count=4, controls_sequence=7),
        snapshot("run-refl", run_kind="memory_reflection", source_session_id="session-source"),
        snapshot("run-system", run_kind="system", contributes_to_agent_activity=False),
    ]
    assert hello["queues"] == [
        {
            "project_id": None,
            "agent_id": "coder",
            "session_id": "session-a",
            "items": [{"id": "first", "internal": False}],
        },
        {
            "project_id": "project-b",
            "agent_id": "writer",
            "session_id": "session-b",
            "items": [
                {"id": "second", "internal": False},
                {"id": "third", "internal": False},
            ],
        },
    ]
    writer = {"project_id": "project-b", "agent_id": "writer", "session_id": "session-b"}
    assert hello["session_activity"] == [
        {
            **writer,
            "state": "waiting",
            "work_started_at": "2026-10-21T09:00:00.000000Z",
            "waiting_for": {"subagents": 1, "commands": 0, "results": 0},
        }
    ]
    assert (change["type"], change["payload"]) == (
        "session_activity_changed",
        {
            **writer,
            "state": "idle",
            "work_started_at": None,
            "waiting_for": {"subagents": 0, "commands": 0, "results": 0},
            "finished_work": {
                "started_at": "2026-10-21T09:00:00.000000Z",
                "finished_at": "2026-10-21T09:05:00.000000Z",
                "duration_ms": 300_000,
            },
        },
    )


@pytest.mark.asyncio
async def test_shared_socket_reuses_replay_encoding_but_scopes_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = ServerEventBus()
    delivery = FileDelivery(secret=b"shared-socket-test")
    widget = delivery.widget_url("payload")
    rendered = server_events.encode_socket_json
    encoded_sequences: list[int] = []

    def encode(frame: dict[str, Any]) -> str:
        if "sequence" in frame:
            encoded_sequences.append(frame["sequence"])
        return rendered(frame)

    monkeypatch.setattr(server_events, "encode_socket_json", encode)
    bus.publish(APP_ERROR_EVENT, {"message": "Grüße" + chr(0xD800), "widget": widget})

    async def deliver(actor: str) -> dict[str, Any]:
        sent = asyncio.Event()
        observed: list[dict[str, Any]] = []

        async def send_text(text: str) -> None:
            frame = json.loads(text)
            if frame["type"] == APP_ERROR_EVENT:
                observed.append(frame)
                sent.set()

        async def receive() -> dict[str, Any]:
            await sent.wait()
            return {"type": "websocket.disconnect"}

        socket = SimpleNamespace(send_text=send_text, receive=receive)
        frames = _shared_socket_frames(bus, {"type": "connection_ready"}, after_sequence=0)
        async with asyncio.timeout(2):
            await _stream_websocket_events(
                cast(Any, socket),
                frames,
                file_delivery=delivery,
                file_actor=actor,
                shared=True,
            )
        (frame,) = observed
        assert bus.subscriber_count == 0
        return frame

    for actor in ("device-one", "device-two"):
        frame = await deliver(actor)
        assert frame["payload"]["message"] == "Grüße�"
        claims = delivery.access_claims(frame["payload"]["widget"])
        assert claims is not None and claims["actor"] == actor

    assert encoded_sequences == [1]
    assert bus.events[0]["payload"]["widget"] == widget


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_mode", ["disconnect", "send_error", "send_cancel"])
async def test_shared_socket_closes_subscription_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_mode: str
) -> None:
    import server.app as server_app

    bus = ServerEventBus()
    app = _stub_app(tmp_path)
    app.state.event_bus = bus
    app.state.client_registry = ClientRegistry()
    app.state.server_identity = {"version": "1.0", "started_at": "2026-01-01T00:00:00.000000Z"}
    app.state.chat_runs = SimpleNamespace(
        approvals_snapshot=lambda: {"revision": 0, "requests": []}
    )
    monkeypatch.setattr(server_app, "_active_runs_snapshot", lambda _state: [])
    monkeypatch.setattr(server_app, "_queues_snapshot", lambda _state: [])
    held_streams: list[Any] = []
    original_subscribe = bus.subscribe_frames

    def subscribe(**kwargs: Any) -> Any:
        stream = original_subscribe(**kwargs)
        held_streams.append(stream)  # Prevent GC from concealing a missing aclose.
        return stream

    monkeypatch.setattr(bus, "subscribe_frames", subscribe)

    async def accept() -> None:
        pass

    async def receive() -> dict[str, Any]:
        while bus.subscriber_count == 0:
            await asyncio.sleep(0)
        if exit_mode == "disconnect":
            return {"type": "websocket.disconnect"}
        bus.publish(APP_ERROR_EVENT, {"message": "test-owned event"})
        await asyncio.Event().wait()
        return {}

    async def send_text(text: str) -> None:
        if json.loads(text)["type"] == "connection_ready":
            return
        assert bus.subscriber_count == 1
        if exit_mode == "send_cancel":
            raise asyncio.CancelledError
        raise WebSocketDisconnect()

    socket = SimpleNamespace(
        app=app,
        query_params={},
        headers={},
        scope={},
        accept=accept,
        receive=receive,
        send_text=send_text,
    )
    endpoint = next(
        cast(Any, route).endpoint for route in app.routes if getattr(route, "path", None) == "/ws"
    )
    try:
        async with asyncio.timeout(2):
            if exit_mode == "send_cancel":
                with pytest.raises(asyncio.CancelledError):
                    await endpoint(socket)
            else:
                await endpoint(socket)
        assert held_streams
        assert bus.subscriber_count == 0
        assert app.state.client_registry.list() == []
    finally:
        for stream in held_streams:
            await stream.aclose()
