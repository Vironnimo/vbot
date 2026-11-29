"""Independent Provider traffic while native terminals are blocked on input."""

from __future__ import annotations

import asyncio
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.tools.terminal_manager import TerminalManager
from tests.core.chat.chat_loop_support import StubAgent, StubRuntime, build_chat_loop
from tests.core.providers.adapter_test_support import bearer_config
from tests.core.tools.terminal_manager_helpers import AdapterFactory, owner
from tests.core.tools.terminal_manager_helpers import terminal_manager as terminal_manager


@pytest.mark.asyncio
async def test_chat_reaches_its_provider_while_sixteen_terminal_writes_are_blocked(
    terminal_manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    manager, factory = terminal_manager
    entered: asyncio.Queue[None] = asyncio.Queue()
    release = threading.Event()
    requests = 0

    def blocked_write(_text: str) -> None:
        loop.call_soon_threadsafe(entered.put_nowait, None)
        assert release.wait(15), "terminal input was never released"

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal requests
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).lower().splitlines()
            length = next(
                line.split(b":")[1] for line in headers if line.startswith(b"content-length:")
            )
            await reader.readexactly(int(length))
            requests += 1
            body = (
                b'data: {"choices":[{"index":0,"delta":{"content":"pong"},'
                b'"finish_reason":null}]}\n\n'
                b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    terminals = await asyncio.gather(
        *(
            manager.spawn(
                owner(f"session-{i // 4}"),
                ["fake-tui"],
                cwd=tmp_path,
                env=None,
                origin_run_id="run",
            )
            for i in range(16)
        )
    )
    for adapter in factory.adapters:
        monkeypatch.setattr(adapter, "write", blocked_write)
    dns_called = threading.Event()
    getaddrinfo = socket.getaddrinfo

    def observe_dns(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host in ("localhost", b"localhost"):
            dns_called.set()
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", observe_dns)
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with (
        server,
        httpx.AsyncClient(base_url=f"http://localhost:{port}/v1", trust_env=False) as client,
    ):
        provider = OpenAICompatibleAdapter(
            bearer_config("fixture", adapter="openai_compatible", base_url=str(client.base_url)),
            "test-key",
            client=client,
        )
        runtime = StubRuntime(
            data_dir=tmp_path,
            agent=StubAgent(id="other", model="fixture/local", allowed_tools=[]),
            adapter=cast(Any, provider),
        )
        chat = build_chat_loop(runtime)
        # pytest shares this loop across tests; restore its original executor.
        with ThreadPoolExecutor(max_workers=16) as workers, monkeypatch.context() as network:
            network.setattr(loop, "_default_executor", workers)
            writes = [
                asyncio.create_task(manager.send_operator_input(t.terminal_id, "held"))
                for t in terminals
            ]
            try:
                async with asyncio.timeout(5):
                    for _ in terminals:
                        await entered.get()
                    reply = await chat.send("other", "ping", session_id="independent")
                assert reply.content == "pong"
                assert requests == 1 and dns_called.is_set()
                assert all(not write.done() for write in writes)
            finally:
                release.set()
                await asyncio.gather(*writes)
                runtime.chat_sessions.close()
