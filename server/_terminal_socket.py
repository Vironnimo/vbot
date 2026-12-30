"""The operator's WebSocket to one Terminal Session.

The socket carries the Terminal's event stream (``terminal_ready`` snapshot,
then sequenced ``terminal_output``/``terminal_snapshot``/``terminal_state``)
to the viewer, and the viewer's requests to the Terminal:

- ``{"type": "input", "data": str, "request"?: int}`` writes operator input.
  When numbered, it answers input_done or input_failed with the same request
  after the write. Unnumbered input still gets only failure replies.
- ``{"type": "resize", "request": int, "columns": int, "rows": int}`` resizes
  the PTY and answers ``resize_done`` (with the operator ``terminal`` summary)
  or ``resize_failed`` (with ``message``), naming the same ``request``.

Requests apply one at a time in arrival order, so keystrokes and sizes reach
the Terminal in the order the operator made them. Replies carry no sequence.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import Any

from core.computers import ComputerError
from core.tools.terminal_manager import (
    TERMINAL_INPUT_MAX_CHARS,
    TerminalManager,
    TerminalManagerError,
)
from core.utils.workers import cancel_and_wait
from server._http_dependencies import WebSocket
from server._streams import _stream_websocket_events

JsonObject = dict[str, Any]

TERMINAL_SOCKET_QUEUE_LIMIT = 32


async def serve_terminal_socket(
    websocket: WebSocket, manager: TerminalManager, terminal_id: str
) -> None:
    """Stream one Terminal to an accepted socket and apply its requests.

    Raises ``TerminalNotFoundError`` before anything is streamed for an
    unknown Terminal.
    """
    requests: asyncio.Queue[JsonObject] = asyncio.Queue(maxsize=TERMINAL_SOCKET_QUEUE_LIMIT)
    replies: asyncio.Queue[JsonObject] = asyncio.Queue(maxsize=TERMINAL_SOCKET_QUEUE_LIMIT)
    worker = asyncio.create_task(
        _apply_requests(manager, terminal_id, requests, replies),
        name=f"terminal:{terminal_id}:socket-requests",
    )

    def receive(text: str) -> None:
        try:
            message = json.loads(text)
        except ValueError, RecursionError:
            message = None
        if isinstance(message, dict):
            requests.put_nowait(message)
        else:
            replies.put_nowait({"type": "protocol_error", "message": "Expected a JSON object"})

    try:
        events = manager.watch_for_operator(terminal_id)
        async with aclosing(_merge(events, replies)) as stream:
            streaming = asyncio.create_task(
                _stream_websocket_events(websocket, stream, on_text=receive),
                name=f"terminal:{terminal_id}:socket-stream",
            )
            try:
                await asyncio.wait({worker, streaming}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await cancel_and_wait(streaming)
    except asyncio.QueueFull:
        # Keep receiving independent of PTY writes and socket sends, so overload
        # can close this connection instead of retaining unlimited operator input.
        worker.cancel()
        await websocket.close(code=1013, reason="Terminal socket backlog exceeded")
    finally:
        await cancel_and_wait(worker)


async def _apply_requests(
    manager: TerminalManager,
    terminal_id: str,
    requests: asyncio.Queue[JsonObject],
    replies: asyncio.Queue[JsonObject],
) -> None:
    while True:
        message = await requests.get()
        reply = await _apply(manager, terminal_id, message)
        if reply is not None:
            await replies.put(reply)


async def _apply(
    manager: TerminalManager, terminal_id: str, message: JsonObject
) -> JsonObject | None:
    kind = message.get("type")
    if kind == "input":
        data = message.get("data")
        request = message.get("request")
        if "request" in message and (isinstance(request, bool) or not isinstance(request, int)):
            return {"type": "protocol_error", "message": "Input request must be an integer"}
        try:
            if not isinstance(data, str) or not data:
                raise ValueError("Terminal input must be a non-empty string")
            if len(data) > TERMINAL_INPUT_MAX_CHARS:
                raise ValueError(
                    f"Terminal input must not exceed {TERMINAL_INPUT_MAX_CHARS} characters"
                )
            await manager.send_operator_input(terminal_id, data)
        except (ComputerError, TerminalManagerError, ValueError) as error:
            failure: JsonObject = {"type": "input_failed", "message": str(error)}
            if request is not None:
                failure["request"] = request
            return failure
        if request is not None:
            return {"type": "input_done", "request": request}
        return None
    if kind == "resize":
        request = message.get("request")
        if isinstance(request, bool) or not isinstance(request, int):
            return {"type": "protocol_error", "message": "Resize request must be an integer"}
        columns = message.get("columns")
        rows = message.get("rows")
        try:
            if not isinstance(columns, int) or not isinstance(rows, int):
                raise ValueError("columns and rows must be integers")
            if isinstance(columns, bool) or isinstance(rows, bool):
                raise ValueError("columns and rows must be integers")
            summary = await manager.resize_for_operator(terminal_id, columns=columns, rows=rows)
        except (ComputerError, TerminalManagerError, ValueError) as error:
            return {"type": "resize_failed", "request": request, "message": str(error)}
        except OSError, EOFError:
            return {
                "type": "resize_failed",
                "request": request,
                "message": "The Terminal could not confirm the requested size",
            }
        return {"type": "resize_done", "request": request, "terminal": summary}
    return {"type": "protocol_error", "message": f"Unknown request type: {kind!r}"}


async def _merge(
    events: AsyncGenerator[JsonObject], replies: asyncio.Queue[JsonObject]
) -> AsyncGenerator[JsonObject]:
    """Yield Terminal events and request replies as they come; ends with the events."""
    pending_event: asyncio.Task[JsonObject] | None = None
    pending_reply: asyncio.Task[JsonObject] | None = None
    # The pending reads are cancelled before the event generator is closed:
    # closing it while a read still runs it would fail.
    async with aclosing(events):
        try:
            while True:
                if pending_event is None:
                    pending_event = asyncio.create_task(anext(events))
                if pending_reply is None:
                    pending_reply = asyncio.create_task(replies.get())
                done, _ = await asyncio.wait(
                    {pending_event, pending_reply}, return_when=asyncio.FIRST_COMPLETED
                )
                if pending_reply in done:
                    reply = pending_reply.result()
                    pending_reply = None
                    yield reply
                if pending_event in done:
                    finished_event, pending_event = pending_event, None
                    try:
                        event = finished_event.result()
                    except StopAsyncIteration:
                        return
                    if event.get("type") == "terminal_ready":
                        # The socket owns request acknowledgements. An older
                        # viewer still sends unnumbered, fire-and-forget input.
                        event = {**event, "input_ack": True}
                    yield event
        finally:
            # A failed snapshot must not strand the reply reader on disconnect.
            with suppress(StopAsyncIteration):
                await cancel_and_wait(
                    *(task for task in (pending_event, pending_reply) if task is not None)
                )
