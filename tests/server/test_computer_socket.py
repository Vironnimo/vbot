"""Native computer link admission, request ordering and reconnect semantics."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.websockets import WebSocketDisconnect

from core.computers import ComputerError, ComputerRegistry
from core.utils import native_capabilities
from core.utils.native_capabilities import encode_native_frame
from server import _computer_socket
from server._app_lifecycle import _register_computer_change_bridge
from server._computer_socket import serve_computer_socket
from server.access import Principal
from server.access._principal import HOST, PRINCIPAL_SCOPE_KEY


class _EventBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def publish(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, payload))


class _Socket:
    computer_id: str

    def __init__(self, *, principal: Principal | None = HOST, origin: str | None = None) -> None:
        self.scope: dict[str, Any] = {PRINCIPAL_SCOPE_KEY: principal}
        self.headers = {} if origin is None else {"origin": origin}
        self.event_bus = _EventBus()
        self.app = SimpleNamespace(state=SimpleNamespace(event_bus=self.event_bus))
        self.accepted = False
        self.close_codes: list[int] = []
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.outgoing: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.send_started: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.call_send_gate = asyncio.Event()
        self.call_send_gate.set()

    def send_to_server(self, value: Any) -> None:
        payload = {"bytes": value} if isinstance(value, bytes) else {"text": json.dumps(value)}
        self.incoming.put_nowait({"type": "websocket.receive", **payload})

    async def receive(self) -> dict[str, Any]:
        return await self.incoming.get()

    async def send_json(self, value: dict[str, Any]) -> None:
        await self.send_text(json.dumps(value, separators=(",", ":"), ensure_ascii=False))

    async def send_text(self, text: str) -> None:
        transmitted = json.loads(text)
        if transmitted.get("type") == "call":
            self.send_started.put_nowait(transmitted)
            await self.call_send_gate.wait()
        self.sent.append(transmitted)
        self.outgoing.put_nowait(transmitted)

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, *, code: int, reason: str = "") -> None:
        self.close_codes.append(code)


def _hello(computer_id: str = "pc_laptop", **changes: Any) -> dict[str, Any]:
    return {
        "type": "hello",
        "protocol": 1,
        "computer_id": computer_id,
        "key": "test-registration-key-with-at-least-32-characters",
        "instance_id": "inst_running_app",
        "name": "Laptop",
        "platform": "win32",
        "capabilities": ["terminal", "computer_use"],
        **changes,
    }


async def _output(socket: _Socket, serving: asyncio.Task[None]) -> dict[str, Any]:
    """Fail promptly if the server ended instead of producing the next message."""
    receive = asyncio.create_task(socket.outgoing.get())
    try:
        done, _ = await asyncio.wait((receive, serving), return_when=asyncio.FIRST_COMPLETED)
        if receive in done:
            return receive.result()
        await serving
        pytest.fail("Computer connection ended before the expected message")
    finally:
        receive.cancel()
        with suppress(asyncio.CancelledError):
            await receive


@asynccontextmanager
async def _connected(
    registry: ComputerRegistry, computer_id: str = "pc_laptop", *, binary_results: bool = False
) -> AsyncIterator[tuple[_Socket, asyncio.Task[None]]]:
    socket = _Socket()
    socket.app.state.runtime = SimpleNamespace(computers=registry)
    unsubscribe = _register_computer_change_bridge(socket.app.state)
    hello = _hello(computer_id, name=f"Laptop {computer_id}")
    if binary_results:
        hello["binary_results"] = True
    socket.send_to_server(hello)
    serving = asyncio.create_task(serve_computer_socket(socket, registry))
    try:
        welcome = await _output(socket, serving)
        socket.computer_id = welcome["registered_id"]
        assert socket.computer_id != computer_id
        assert welcome == {
            "registered_id": socket.computer_id,
            "type": "welcome",
            "protocol": 1,
            "computer_id": computer_id,
            "instance_id": "inst_running_app",
            "server_instance": registry.server_instance,
            "capability_updates": 1,
            **({"binary_results": True} if binary_results else {}),
        }
        yield socket, serving
    finally:
        if not serving.done():
            serving.cancel()
        with suppress(asyncio.CancelledError, WebSocketDisconnect):
            await serving
        unsubscribe()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "origin"),
    [(None, None), (HOST, "https://vbot.example"), (HOST, "null")],
)
async def test_only_a_native_admitted_client_can_register_a_computer(
    principal: Principal | None, origin: str | None
) -> None:
    registry = ComputerRegistry()
    socket = _Socket(principal=principal, origin=origin)
    socket.send_to_server(_hello())
    try:
        await serve_computer_socket(socket, registry)
        assert not socket.accepted
        assert socket.close_codes == [4403]
        assert [computer.id for computer in registry.list()] == ["server"]
    finally:
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registration", [[], _hello(protocol=2), _hello(capabilities="terminal"), b"{}"]
)
async def test_invalid_registration_is_refused_before_the_computer_becomes_available(
    registration: Any,
) -> None:
    registry = ComputerRegistry()
    socket = _Socket()
    socket.send_to_server(registration)
    try:
        await serve_computer_socket(socket, registry)
        assert socket.accepted
        assert socket.close_codes == [1008]
        if isinstance(registration, bytes):
            assert not socket.sent
        else:
            assert socket.sent[0]["type"] == "error"
            assert socket.sent[0]["error"]["code"] == "computer_protocol"
        assert [computer.id for computer in registry.list()] == ["server"]
    finally:
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("binary_results", [False, True])
async def test_link_correlates_replies_to_the_computer_that_received_the_request(
    binary_results: bool,
) -> None:
    registry = ComputerRegistry()
    processed = asyncio.Event()
    unsubscribe = registry.subscribe(
        lambda computer, event, data: (
            processed.set() if event == "stopped" and computer == other.computer_id else None
        )
    )
    try:
        async with (
            _connected(registry, binary_results=binary_results) as (socket, serving),
            _connected(registry, "pc_other") as (other, _),
        ):
            call = asyncio.create_task(
                registry.call(socket.computer_id, "terminal", "write", {"text": "task"})
            )
            request = await _output(socket, serving)
            assert request["type"] == "call"
            assert request["capability"] == "terminal"
            assert request["operation"] == "write"
            assert request["params"] == {"text": "task"}
            other.send_to_server(
                {"type": "result", "id": request["id"], "ok": True, "result": {"wrong": True}}
            )
            other.send_to_server(
                {"type": "event", "capability": "computer_use", "event": "stopped", "data": {}}
            )
            await processed.wait()
            assert not call.done()
            socket.event_bus.events.clear()
            socket.send_to_server(
                {"type": "capabilities", "capabilities": ["terminal", "extension:office:printer"]}
            )
            result = {"written": True, **({"document": b"\x00\xff"} if binary_results else {})}
            reply = {"type": "result", "id": request["id"], "ok": True, "result": result}
            if binary_results:
                reply_frame = encode_native_frame(reply, binary_results=True)
                assert isinstance(reply_frame, bytes)
                socket.send_to_server(reply_frame)
            else:
                socket.send_to_server(reply)
            assert await call == result
            assert registry.get(socket.computer_id).capabilities == (
                "terminal",
                "extension:office:printer",
            )
            assert registry.get(socket.computer_id).instance_id == "inst_running_app"
            assert not socket.close_codes
            assert ("resource_changed", {"kind": "computers"}) in socket.event_bus.events
    finally:
        unsubscribe()
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unnegotiated", "truncated", "header_limit", "frame_limit"])
async def test_binary_result_refuses_invalid_frames(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    registry = ComputerRegistry()
    try:
        async with _connected(registry, binary_results=failure != "unnegotiated") as (
            socket,
            serving,
        ):
            frame = encode_native_frame(
                {"type": "result", "id": "req_example", "ok": True, "result": {"image": b"data"}},
                binary_results=True,
            )
            assert isinstance(frame, bytes)
            if failure == "truncated":
                frame = frame[:12]
            if failure == "header_limit":
                monkeypatch.setattr(native_capabilities, "_MAX_BINARY_HEADER_BYTES", 4)
            if failure == "frame_limit":
                monkeypatch.setattr(native_capabilities, "MAX_FRAME_BYTES", len(frame) - 1)
            socket.send_to_server(frame)
            await serving
            assert socket.close_codes == [1008]
            assert not registry.get(socket.computer_id).online
    finally:
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_write", [False, True])
async def test_disconnect_marks_computer_offline_and_does_not_replay_uncertain_input(
    monkeypatch: pytest.MonkeyPatch, stalled_write: bool
) -> None:
    registry = ComputerRegistry()
    try:
        async with _connected(registry) as (socket, serving):
            if stalled_write:
                monkeypatch.setattr(_computer_socket, "_WRITE_TIMEOUT", 0)
                socket.call_send_gate.clear()
            call = asyncio.create_task(
                registry.call(socket.computer_id, "terminal", "write", {"text": "one input"})
            )
            if stalled_write:
                request = await socket.send_started.get()
                await asyncio.wait_for(serving, timeout=2)
                assert socket.close_codes == [1011]
            else:
                request = await _output(socket, serving)
                socket.incoming.put_nowait({"type": "websocket.disconnect", "code": 1006})
                with pytest.raises(WebSocketDisconnect):
                    await serving
            with pytest.raises(ComputerError) as failure:
                await call
            assert failure.value.code == "computer_connection_lost"
            assert not registry.get(socket.computer_id).online
            assert socket.event_bus.events == [
                ("resource_changed", {"kind": "computers"}),
                ("resource_changed", {"kind": "computers"}),
            ]
        async with _connected(registry) as (reconnected, serving):
            assert reconnected.computer_id == socket.computer_id
            status = asyncio.create_task(
                registry.call(
                    socket.computer_id, "terminal", "status", {"process_id": "proc_existing"}
                )
            )
            next_request = await _output(reconnected, serving)
            assert next_request["operation"] == "status"
            assert next_request["id"] != request["id"]
            reconnected.send_to_server(
                {"type": "result", "id": next_request["id"], "ok": True, "result": {"alive": True}}
            )
            assert await status == {"alive": True}
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_replaced_link_closes_even_if_its_send_is_blocked() -> None:
    registry = ComputerRegistry()
    try:
        async with _connected(registry) as (old, serving):
            old.call_send_gate.clear()
            call = asyncio.create_task(registry.call(old.computer_id, "terminal", "status", {}))
            await old.send_started.get()
            async with _connected(registry):
                with pytest.raises(ComputerError) as failure:
                    await call
                assert failure.value.code == "computer_connection_lost"
                await asyncio.wait_for(serving, timeout=2)
                assert old.close_codes == [1000]
                assert [message["type"] for message in old.sent] == ["welcome"]
                assert registry.get(old.computer_id).online
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_cancelled_queued_request_is_not_sent_after_an_earlier_write_unblocks() -> None:
    registry = ComputerRegistry()
    try:
        async with _connected(registry) as (socket, serving):
            socket.call_send_gate.clear()
            first = asyncio.create_task(
                registry.call(socket.computer_id, "terminal", "write", {"text": "first"})
            )
            await socket.send_started.get()
            admitted = asyncio.Event()

            async def second_call() -> dict[str, Any]:
                admitted.set()
                return await registry.call(
                    socket.computer_id, "terminal", "write", {"text": "cancelled"}
                )

            second = asyncio.create_task(second_call())
            await admitted.wait()
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            socket.call_send_gate.set()
            first_request = await _output(socket, serving)
            socket.send_to_server(
                {
                    "type": "result",
                    "id": first_request["id"],
                    "ok": True,
                    "result": {"written": True},
                }
            )
            assert await first == {"written": True}
            assert [item["params"] for item in socket.sent if item["type"] == "call"] == [
                {"text": "first"}
            ]
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_wrong_registration_key_cannot_replace_an_existing_computer_link() -> None:
    registry = ComputerRegistry()
    try:
        async with _connected(registry) as (socket, _):
            attacker = _Socket()
            attacker.send_to_server(
                _hello(
                    socket.computer_id, key="another-registration-key-with-at-least-32-characters"
                )
            )
            await serve_computer_socket(attacker, registry)
            assert attacker.close_codes == [4403]
            assert attacker.sent[0]["error"]["code"] == "computer_identity_conflict"
            assert registry.get(socket.computer_id).online
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_cancelled_socket_registration_publishes_the_offline_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ComputerRegistry(tmp_path)
    socket = _Socket()
    socket.app.state.runtime = SimpleNamespace(computers=registry)
    unsubscribe = _register_computer_change_bridge(socket.app.state)
    assert registry._store is not None
    claim = registry._store.claim
    loop = asyncio.get_running_loop()
    started = loop.create_future()
    release = threading.Event()

    def delayed_claim(*args: Any) -> str:
        loop.call_soon_threadsafe(started.set_result, None)
        assert release.wait(5)
        return claim(*args)

    monkeypatch.setattr(registry._store, "claim", delayed_claim)
    socket.send_to_server(_hello())
    serving = asyncio.create_task(serve_computer_socket(socket, registry))
    try:
        await asyncio.wait_for(started, 2)
        serving.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await serving
    _, laptop = registry.list()
    assert not laptop.online
    assert socket.event_bus.events == [("resource_changed", {"kind": "computers"})]
    unsubscribe()
    registry.close()


@pytest.mark.asyncio
async def test_a_reconnect_of_the_same_installation_closes_the_replaced_link() -> None:
    registry = ComputerRegistry()
    try:
        async with (
            _connected(registry) as (old, old_serving),
            _connected(registry) as (new, _),
        ):
            await old_serving
            assert old.close_codes == [1000]
            assert new.close_codes == []
            assert registry.get(new.computer_id).online
    finally:
        registry.close()
