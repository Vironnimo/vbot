"""Desktop Computer handshake, bounded request dispatch and link-bound replies."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any, Protocol, override

from core.utils.native_capabilities import MAX_FRAME_BYTES, encode_native_frame
from desktop._execution_grants import SharingError
from desktop._execution_scope import ExecutionScope
from desktop._http import shared_ssl_context

MAX_PENDING_CALLS = 64
_WRITE_TIMEOUT = 15.0
ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")


class Socket(Protocol):
    async def send(self, message: str | bytes) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


@asynccontextmanager
async def connect_socket(url: str, header: str | None) -> AsyncIterator[Socket]:
    """Open one native socket with the same origin/TLS policy as Desktop HTTP."""
    from websockets.asyncio.client import connect

    class DirectConnection(connect):
        @override
        def process_redirect(self, exc: Exception) -> Exception:
            # The greeting carries a separate Computer credential for this origin.
            return exc

    target = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    options: dict[str, Any] = {
        "additional_headers": {"Authorization": header} if header else {},
        "max_size": MAX_FRAME_BYTES,
        "proxy": None,
        "open_timeout": 10,
        "close_timeout": 2,
        "ping_interval": 15,
        "ping_timeout": 15,
    }
    if target.startswith("wss://"):
        options["ssl"] = shared_ssl_context()
    async with DirectConnection(f"{target.rstrip('/')}/ws/computers", **options) as socket:
        yield socket


async def handshake(socket: Socket, scope: ExecutionScope, name: str) -> dict[str, Any]:
    async with asyncio.timeout(_WRITE_TIMEOUT):
        await socket.send(
            json.dumps(
                {
                    "type": "hello",
                    "protocol": 1,
                    "computer_id": scope.identity.computer_id,
                    "key": scope.identity.key,
                    "instance_id": scope.instance_id,
                    "name": name,
                    "platform": sys.platform,
                    "capabilities": sorted(scope.handlers),
                    "binary_results": True,
                }
            )
        )
    welcome = _message(await asyncio.wait_for(socket.recv(), timeout=10))
    if welcome.get("type") == "error":
        raise _refusal(welcome)
    if (
        welcome.get("type") != "welcome"
        or welcome.get("protocol") != 1
        or welcome.get("computer_id") != scope.identity.computer_id
        or welcome.get("instance_id") != scope.instance_id
        or not isinstance(welcome.get("server_instance"), str)
    ):
        raise SharingError("computer_protocol_error", "The server returned an invalid welcome")
    return welcome


class NativeLink:
    """A welcomed socket. Late results cannot be written to a replacement connection."""

    def __init__(self, socket: Socket, scope: ExecutionScope, *, binary_results: bool) -> None:
        self._socket = socket
        self.scope = scope
        self._connection = scope.connection
        self._binary_results = binary_results

    async def serve(
        self, dispatch: Callable[[NativeLink, dict[str, Any]], Coroutine[Any, Any, None]]
    ) -> None:
        scope = self.scope
        while True:
            message = _message(await self._socket.recv())
            if message.get("type") == "error":
                raise _refusal(message)
            if message.get("type") != "call":
                raise SharingError("computer_protocol_error", "The server sent an invalid request")
            call_id = message.get("id")
            if not isinstance(call_id, str) or not 1 <= len(call_id) <= 128:
                raise SharingError("computer_protocol_error", "The request has no valid identity")
            if call_id in scope.seen:
                await self.failure(
                    call_id,
                    "computer_duplicate_call",
                    "This request was already received; no action was repeated",
                )
                continue
            if len(scope.calls) >= MAX_PENDING_CALLS:
                await self.failure(
                    call_id,
                    "computer_busy",
                    "The computer has too many pending operations; nothing was started",
                )
                continue
            scope.seen.add(call_id)
            task = asyncio.create_task(dispatch(self, message))
            scope.calls.add(task)
            task.add_done_callback(scope.calls.discard)
            capability = message.get("capability")
            if isinstance(capability, str):
                scope.capability_calls[task] = capability
                task.add_done_callback(
                    lambda completed: scope.capability_calls.pop(completed, None)
                )

    async def send(self, message: dict[str, Any], *, binary_results: bool = False) -> None:
        if self._connection != self.scope.connection:
            return
        encoded = encode_native_frame(message, binary_results=binary_results)
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._socket.send(encoded)
        except Exception:
            # A stalled writer may still receive. End its link so the receive
            # loop reconnects, without redirecting this reply to a new socket.
            with contextlib.suppress(Exception):
                await self._socket.close()

    async def result(self, call_id: str, value: dict[str, Any]) -> None:
        await self.send(
            {"type": "result", "id": call_id, "ok": True, "result": value},
            binary_results=self._binary_results,
        )

    async def failure(self, call_id: str, code: str, message: str) -> None:
        await self.send(
            {
                "type": "result",
                "id": call_id,
                "ok": False,
                "error": {"code": code, "message": message[:4000]},
            },
        )


def _message(raw: str | bytes) -> dict[str, Any]:
    message = json.loads(raw)
    if not isinstance(message, dict):
        raise SharingError("computer_protocol_error", "The server sent an invalid message")
    return message


def _refusal(message: dict[str, Any]) -> SharingError:
    """The server's own reason, such as an identity conflict, instead of a protocol error."""
    error = message.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    wording = error.get("message") if isinstance(error, dict) else None
    if not isinstance(code, str) or not ERROR_CODE.fullmatch(code):
        code = "computer_protocol_error"
    return SharingError(
        code,
        wording if isinstance(wording, str) else "The server refused this computer",
    )
