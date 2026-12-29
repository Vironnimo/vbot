"""Native app connection: bounded requests, exact identity and no mutation replay."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

from core.computers import PHONE_CAPABILITIES, ComputerError, ComputerRegistry
from core.computers.computers import ComputerConnection
from core.utils.native_capabilities import MAX_FRAME_BYTES, decode_binary_result
from core.utils.workers import cancel_and_wait, settle_before_cancelling
from server._http_dependencies import WebSocketDisconnect
from server.access import scope_principal

_WRITE_TIMEOUT = 15.0


async def _write(websocket: Any, message: dict[str, Any]) -> None:
    async with asyncio.timeout(_WRITE_TIMEOUT):
        await websocket.send_json(message)


async def _close(websocket: Any, code: int, reason: str = "") -> None:
    with suppress(TimeoutError):
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await websocket.close(code=code, reason=reason)


async def serve_computer_socket(websocket: Any, computers: ComputerRegistry) -> None:
    """Only native clients register; the existing access guard owns server admission."""
    principal = scope_principal(websocket.scope)
    if principal is None or websocket.headers.get("origin"):
        await _close(websocket, 4403, "Native app connection required")
        return
    await websocket.accept()
    try:
        try:
            async with asyncio.timeout(10):
                hello = await _receive(websocket)
        except TimeoutError as error:
            raise ValueError("Computer registration timed out") from error
        if not isinstance(hello, dict):
            raise ComputerError("computer_protocol", "Computer registration must be an object.")
        is_phone = principal.device is not None and principal.device.kind == "android"
        if (hello.get("platform") == "android") != is_phone:
            raise ComputerError(
                "computer_identity_conflict", "This Device cannot register that platform."
            )
        connection = await computers.connect(hello, actor=principal.actor)
        link = asyncio.create_task(
            _exchange(
                websocket,
                computers,
                connection,
                hello["computer_id"],
                binary_results=hello.get("binary_results") is True,
            )
        )
        ended = asyncio.create_task(connection.ended.wait())
        try:
            done, _ = await asyncio.wait((link, ended), return_when=asyncio.FIRST_COMPLETED)
            if link in done:
                await link
            close_requested = connection.closed
        finally:
            # Publish loss before waiting for the old link's I/O to unwind.
            computers.disconnect(connection)
            # A replaced link can be blocked even in its welcome or a send.
            link.cancel()
            ended.cancel()
            await settle_before_cancelling(asyncio.gather(link, ended, return_exceptions=True))
        if close_requested:
            await _close(websocket, 1000, "Computer connection closed")
    except ComputerError as error:
        with suppress(TimeoutError):
            await _write(
                websocket,
                {"type": "error", "error": {"code": error.code, "message": error.message}},
            )
        await _close(websocket, 4403 if error.code == "computer_identity_conflict" else 1008)
    except TimeoutError:
        await _close(websocket, 1011, "Computer connection write timed out")
    except ValueError:
        await _close(websocket, 1008, "Invalid computer connection message")


async def _exchange(
    websocket: Any,
    computers: ComputerRegistry,
    connection: ComputerConnection,
    registration_id: str,
    *,
    binary_results: bool,
) -> None:
    welcome = {
        "type": "welcome",
        "protocol": 1,
        "computer_id": registration_id,
        "registered_id": connection.info.id,
        "instance_id": connection.info.instance_id,
        "server_instance": computers.server_instance,
        "capability_updates": 1,
    }
    if binary_results:
        welcome["binary_results"] = True
    if connection.info.platform == "android":
        welcome["phone_capabilities"] = sorted(PHONE_CAPABILITIES)
    await _write(websocket, welcome)
    sender = asyncio.create_task(
        _send(websocket, connection), name=f"computer-link:{connection.info.id}"
    )
    receiver = asyncio.create_task(
        _receive_messages(websocket, computers, connection, binary_results=binary_results)
    )
    try:
        done, _ = await asyncio.wait((receiver, sender), return_when=asyncio.FIRST_COMPLETED)
        await (sender if sender in done else receiver)
    finally:
        await cancel_and_wait(sender, receiver)


async def _receive_messages(
    websocket: Any,
    computers: ComputerRegistry,
    connection: ComputerConnection,
    *,
    binary_results: bool,
) -> None:
    while not connection.closed:
        computers.receive(connection, await _receive(websocket, binary_results=binary_results))


async def _receive(websocket: Any, *, binary_results: bool = False) -> Any:
    frame = await websocket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame.get("code", 1000), frame.get("reason", ""))
    if binary_results and isinstance(payload := frame.get("bytes"), bytes):
        return decode_binary_result(payload)
    raw = frame.get("text")
    if not isinstance(raw, str):
        raise ValueError("Expected a text frame")
    # Valid WebSocket text uses at most four UTF-8 bytes per code point.
    length = len(raw)
    if length > MAX_FRAME_BYTES or (
        length > MAX_FRAME_BYTES // 4
        and not raw.isascii()
        and len(raw.encode("utf-8")) > MAX_FRAME_BYTES
    ):
        raise ValueError("Computer frame too large")
    return json.loads(raw)


async def _send(websocket: Any, connection: ComputerConnection) -> None:
    while not connection.closed:
        outgoing = await connection.outgoing.get()
        if outgoing is None:
            return
        request_id, frame = outgoing
        future = connection.pending.get(request_id)
        if future is None or future.done():
            continue
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await websocket.send_text(frame)
