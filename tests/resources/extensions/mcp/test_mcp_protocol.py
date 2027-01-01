"""MCP: the connection runner speaks the protocol over each transport and callback."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import socket
import sys
import warnings
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import override
from urllib.parse import quote, urlparse
from urllib.request import url2pathname

import httpcore2
import httpx2
import mcp.types as types
import pytest
import uvicorn
from mcp.client.auth import OAuthFlowError
from mcp.server import Server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ResourceUpdated
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError

from core.computers.ssh import SshDirectory
from core.extensions.operations import PENDING_INPUTS_RESOURCE
from core.performance._process_roles import process_roles
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.secrets.agent_secrets import AgentSecrets
from core.utils.timestamps import parse_canonical_timestamp
from resources.extensions.mcp import _protocol as mcp_protocol
from resources.extensions.mcp import _tasks
from resources.extensions.mcp import _transport as mcp_transport
from resources.extensions.mcp import client as mcp_client
from resources.extensions.mcp._callbacks import sampling_messages
from resources.extensions.mcp._network import DestinationGuard
from resources.extensions.mcp.client import ConnectionRunner, InvocationNotSentError
from resources.extensions.mcp.config import validate_connection
from resources.extensions.mcp.interactions import INPUT_REQUEST_TTL_SECONDS, InputRequests
from tests.core.secrets.secrets_test_support import data_directory, open_store
from tests.resources.extensions.mcp.mcp_test_support import (
    StreamServer,
    context,
    dispatch,
    runner_for,
    start_service,
)

# A minimal stdio server: it answers the handshake, one plain Tool and one Tool that
# requires the task protocol, whose task completes at its first status read and hands
# out its result through tasks/result. It also writes a line that is neither UTF-8
# nor JSON.
_STDIO_SERVER = """import json
import os
import sys
task = {"taskId": "task-sentinel", "status": "working", "ttl": 60000, "pollInterval": 100,
    "createdAt": "2026-01-01T00:00:00Z", "lastUpdatedAt": "2026-01-01T00:00:00Z"}
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    params = request.get("params", {})
    result = None
    if method == "initialize":
        # A stray line that is neither UTF-8 nor JSON, as from a noisy server.
        sys.stdout.buffer.write(b"\\xff stray output\\n")
        sys.stdout.flush()
        result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {},
            "tasks": {"list": {}, "requests": {"tools": {"call": {}}}}},
            "serverInfo": {"name": "tasks", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}},
            {"name": "long", "inputSchema": {"type": "object"},
            "execution": {"taskSupport": "required"}}]}
    elif method == "tools/call" and params["name"] == "echo":
        result = {"content": [{"type": "text", "text": params["arguments"]["value"]}],
            "_meta": {"pid": os.getpid()}}
    elif method == "tools/call" and "task" in params:
        result = {"task": task}
    elif method == "tasks/get" and params.get("taskId") == "task-sentinel":
        result = {**task, "status": "completed"}
    elif method == "tasks/list":
        result = {"tasks": [task, {**task, "taskId": "another-session"}], "nextCursor": "more"}
    elif method == "tasks/result" and params.get("taskId") == "task-sentinel":
        result = {"content": [{"type": "text", "text": "payload-sentinel"}],
            "structuredContent": {"nested": [1, 2, 3]}, "_meta": {"preserved": True}}
    response = {"jsonrpc": "2.0", "id": request["id"]}
    if result is None:
        response["error"] = {"code": -32601, "message": "Method not found"}
    else:
        response["result"] = result
    print(json.dumps(response), flush=True)
"""


@pytest.mark.asyncio
async def test_stdio_wire_round_trips_calls_and_task_payloads_then_shuts_down(
    host, tmp_path, monkeypatch
):
    polls = []

    async def poll(seconds):
        polls.append(seconds)

    monkeypatch.setattr(_tasks, "_sleep", poll)
    script = tmp_path / "server.py"
    script.write_text(_STDIO_SERVER)
    python = getattr(sys, "_base_executable", None) or sys.executable
    runner = ConnectionRunner(
        validate_connection(
            {"id": "stdio", "transport": "stdio", "command": python, "args": [str(script)]}
        ),
        host,
        InputRequests(),
        lambda *args: None,
    )
    try:
        async with asyncio.timeout(10):
            echoed = await runner.invoke(
                "tools/call", {"name": "echo", "arguments": {"value": "wire-sentinel"}}
            )
            # The pinned SDK exposes only streams. Verify attribution with the
            # actual launched process, including after SDK updates.
            pid = echoed["_meta"]["pid"]
            assert any(p == pid and role == "mcp" for (p, _), role in process_roles().items())
            # A Tool that requires tasks runs as one and returns the task's result.
            owner = context(host)
            result = await runner.invoke("tools/call", {"name": "long", "arguments": {}}, owner)
            # The explicit task operations reach the same task.
            payload = await runner.invoke("tasks/result", {"taskId": "task-sentinel"}, owner)
            page = await runner.invoke("tasks/list", {}, owner)
            assert [item["taskId"] for item in page["tasks"]] == ["task-sentinel"]
            assert page["nextCursor"] == "more"
            assert len((await runner.invoke("tasks/list", {}))["tasks"]) == 2
            other = context(host, session="other")
            assert await runner.invoke("tasks/list", {}, other) == {"tasks": []}
            with pytest.raises(InvocationNotSentError) as denied:
                await runner.invoke("tasks/result", {"taskId": "task-sentinel"}, other)
            assert denied.value.denied
        assert echoed["content"][0]["text"] == "wire-sentinel"
        assert [event["kind"] for event in runner.events()["events"]].count("transport_error") == 1
        assert polls == [0.1]
        for answer in (result, payload):
            assert answer["content"][0]["text"] == "payload-sentinel"
            assert answer["structuredContent"] == {"nested": [1, 2, 3]}
            assert answer["_meta"] == {"preserved": True}
    finally:
        await runner.close()
    assert runner.state == "disconnected"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport", "server_mode"),
    [("http", "http"), ("sse", "sse"), ("auto", "sse"), ("auto", "http")],
)
async def test_http_transports(host, server, transport, server_mode):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    app = server.streamable_http_app() if server_mode == "http" else server.sse_app()
    http_server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=1)
    )
    serving = asyncio.create_task(http_server.serve(sockets=[listener]))
    runner = ConnectionRunner(
        validate_connection(
            {
                "id": "http",
                "transport": transport,
                "url": f"http://127.0.0.1:{port}/{'mcp' if server_mode == 'http' else 'sse'}",
            }
        ),
        host,
        InputRequests(),
        lambda *args: None,
    )
    try:
        async with asyncio.timeout(10):
            while not http_server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0)
            result = await runner.invoke(
                "tools/call", {"name": "echo", "arguments": {"value": transport}}
            )
        assert json.loads(result["content"][0]["text"]) == {"value": transport}
        assert runner.active_transport == server_mode
    finally:
        await runner.close()
        http_server.should_exit = True
        await asyncio.wait_for(serving, 5)
        listener.close()
        await _stop_sse_shutdown_watcher()


class _HTTPFaults:
    """ASGI middleware that ends sessions the way a restarted legacy server does.

    It also refuses the next POST of each method in ``refuse`` with that HTTP status
    and a JSON-RPC error, without passing it on.
    """

    def __init__(self, app):
        self.app = app
        self.expired: set[bytes] = set()
        self.current: bytes | None = None
        self.refuse: dict[str, int] = {}
        self.passed: list[str] = []

    async def __call__(self, scope, receive, send):
        session = dict(scope.get("headers", [])).get(b"mcp-session-id")
        if session is not None:
            self.current = session
            if session in self.expired:
                await self._error(send, 404, None, "Session not found")
                return
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        messages = [await receive()]
        while messages[-1].get("more_body"):
            messages.append(await receive())
        message = json.loads(b"".join(item.get("body", b"") for item in messages))
        status = self.refuse.pop(message.get("method"), None)
        if status is not None:
            await self._error(send, status, message.get("id"), "test-owned-refusal")
            return
        self.passed.append(message.get("method"))

        async def replay():
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _error(send, status, request_id, text):
        body = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": text}}
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "fault"),
    [
        ("tools/call", "ended"),
        ("resources/read", "ended"),
        ("tools/call", 403),
        ("resources/read", 429),
    ],
    ids=["ended-call", "ended-read", "refused-call", "rate-limited-read"],
)
async def test_an_unprocessed_http_request_is_not_run_and_only_a_read_runs_again(
    host, server, monkeypatch, operation, fault
):
    from mcp import Client

    def legacy_client(*args, **kwargs):
        kwargs["mode"] = "legacy"
        return Client(*args, **kwargs)

    async def sleep(delay):
        pass

    monkeypatch.setattr("resources.extensions.mcp.client.Client", legacy_client)
    monkeypatch.setattr(mcp_client, "_sleep", sleep)
    monkeypatch.setattr(mcp_protocol, "_sleep", sleep)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    sessions = _HTTPFaults(server.streamable_http_app())
    http_server = uvicorn.Server(
        uvicorn.Config(sessions, log_config=None, access_log=False, timeout_graceful_shutdown=1)
    )
    serving = asyncio.create_task(http_server.serve(sockets=[listener]))
    runner = ConnectionRunner(
        validate_connection(
            {"id": "http", "transport": "http", "url": f"http://127.0.0.1:{port}/mcp"}
        ),
        host,
        InputRequests(),
        lambda *args: None,
    )
    echo = {"name": "echo", "arguments": {"value": "after"}}
    try:
        async with asyncio.timeout(10):
            while not http_server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0)
            await runner.invoke("tools/call", echo)
            assert sessions.current is not None
            session = sessions.current
            if fault == 403:
                # Refused unprocessed: never sent, and the connection stays.
                sessions.refuse["tools/call"] = 403
                with pytest.raises(InvocationNotSentError) as refused:
                    await runner.invoke("tools/call", echo, context(host))
                assert str(refused.value) == "HTTP 403 Forbidden: test-owned-refusal"
                assert refused.value.refused == 403
                assert sessions.passed.count("tools/call") == 1
            elif fault == 429:
                # A read the server refused for its rate runs again.
                sessions.refuse["resources/read"] = 429
                result = await runner.invoke("resources/read", {"uri": "test://scene"})
                assert result["contents"][0]["text"] == "test-owned-scene"
                kinds = [event["kind"] for event in runner.events()["events"]]
                assert kinds.count("read_retry") == 1
            if fault != "ended":
                assert sessions.current == session
                assert "connection_failed" not in [
                    event["kind"] for event in runner.events()["events"]
                ]
                return
            sessions.expired.add(sessions.current)
            if operation == "tools/call":
                # Refused without being processed: reported as never sent, not repeated.
                with pytest.raises(InvocationNotSentError) as refused:
                    await runner.invoke("tools/call", echo, context(host))
                assert str(refused.value) == (
                    "Connection lost: the MCP server ended the session of this connection"
                )
                result = await runner.invoke("tools/call", echo)
                assert json.loads(result["content"][0]["text"]) == {"value": "after"}
            else:
                # A read runs again on the new session.
                result = await runner.invoke("resources/read", {"uri": "test://scene"})
                assert result["contents"][0]["text"] == "test-owned-scene"
        assert sessions.current not in sessions.expired
    finally:
        await runner.close()
        http_server.should_exit = True
        await asyncio.wait_for(serving, 5)
        listener.close()
        await _stop_sse_shutdown_watcher()


class _RecordingBackend(httpcore2.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[str] = []

    @override
    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        return httpcore2.AsyncMockStream([])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpcore2.ConnectError, httpcore2.ConnectTimeout])
async def test_connections_try_other_permitted_addresses_after_a_connection_failure(failure):
    attempted = []

    class Backend(httpcore2.AsyncNetworkBackend):
        @override
        async def connect_tcp(self, host, port, **kwargs):
            attempted.append(host)
            if host == "2606:4700:4700::1111":
                raise failure("test-owned unreachable address")
            return httpcore2.AsyncMockStream([])

    async def resolve(host, port):
        return ["2606:4700:4700::1111", "10.0.0.5", "1.1.1.1"]

    guard = DestinationGuard("mcp.example", resolve=resolve, inner=Backend())
    stream = await guard.connect_tcp("mcp.example", 443)
    assert attempted == ["2606:4700:4700::1111", "1.1.1.1"]
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server, target, connected",
    [
        # A public server's metadata cannot point at metadata services or the private network.
        ("mcp.example", "169.254.169.254", None),
        ("mcp.example", "::ffff:169.254.169.254", None),
        ("mcp.example", "auth.internal", None),
        ("mcp.example", "auth.example", ["93.184.216.35"]),
        ("mcp.example", "split.example", ["93.184.216.36"]),
        # A server whose name answers differently on a later lookup stays public.
        ("rebind.example", "auth.internal", None),
        # A server on this machine or the private network may use private addresses ...
        ("mcp.internal", "auth.internal", ["10.0.0.5"]),
        ("127.0.0.1", "localhost", ["127.0.0.1"]),
        # ... but never metadata services.
        ("127.0.0.1", "fd00:ec2::254", None),
        ("mcp.internal", "169.254.169.254", None),
    ],
)
async def test_connections_reach_only_permitted_addresses(server, target, connected):
    names = {
        "mcp.example": ["93.184.216.34"],
        "auth.example": ["93.184.216.35"],
        "split.example": ["10.0.0.6", "93.184.216.36"],
        "mcp.internal": ["192.168.1.10"],
        "auth.internal": ["10.0.0.5"],
        "localhost": ["127.0.0.1"],
    }
    rebinding = iter([["93.184.216.37"], ["192.168.1.11"]])

    async def resolve(host, port):
        return next(rebinding) if host == "rebind.example" else names[host]

    inner = _RecordingBackend()
    guard = DestinationGuard(server, resolve=resolve, inner=inner)
    # The MCP traffic reaches the configured server first.
    await guard.connect_tcp(server, 443)
    inner.connected.clear()

    if connected is None:
        with pytest.raises(httpcore2.ConnectError, match="refused to reach"):
            await guard.connect_tcp(target, 443)
        assert inner.connected == []
    else:
        await guard.connect_tcp(target, 443)
        assert inner.connected == connected


async def _stop_sse_shutdown_watcher() -> None:
    """Cancel sse-starlette's watcher and reset its process-wide shutdown flag.

    Tests reuse one Event Loop. If the watcher observes an in-process server stop
    before cancellation, its flag makes later SSE responses close at handshake.
    """
    from sse_starlette.sse import AppStatus

    watchers = [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__qualname__", None) == "_shutdown_watcher"
    ]
    for task in watchers:
        task.cancel()
    await asyncio.gather(*watchers, return_exceptions=True)
    AppStatus.should_exit = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [OSError("server unreachable"), OAuthFlowError("Protected resource metadata request failed")],
)
async def test_a_failing_connection_logs_once_until_it_recovers(
    host, server, monkeypatch, caplog, failure
):
    runner = runner_for(host, server, monkeypatch)
    attempts = 0

    async def flaky_transport(stack):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise failure
        return server

    monkeypatch.setattr(runner._transport, "open", flaky_transport)
    caplog.set_level(logging.DEBUG, logger="vbot.extensions.mcp")
    try:
        async with asyncio.timeout(10):
            # Each call reconnects a failed connection once.
            for _ in range(3):
                with pytest.raises(InvocationNotSentError):
                    await runner.invoke("ping", {})
            await runner.invoke("ping", {})
    finally:
        await runner.close()

    # One WARNING opens the failing stretch, repeats stay at DEBUG, and the first
    # connection that comes up logs one INFO with the failure count.
    records = [record for record in caplog.records if record.name == "vbot.extensions.mcp"]
    assert [record.levelno for record in records] == [
        logging.WARNING,
        logging.DEBUG,
        logging.DEBUG,
        logging.INFO,
    ]
    assert "failures=3" in records[-1].getMessage()


# A local server that fails at startup after writing coloured, partly secret stderr.
_FAILING_SERVER = (
    "import sys\n"
    "sys.stderr.write('\\x1b[33mstarting\\x1b[0m\\n')\n"
    "sys.stderr.write('fatal: token secret-sentinel was rejected')\n"
    "sys.exit(3)\n"
)


def _http_answer(status: int | None) -> type[httpx2.AsyncClient]:
    """A connection's HTTP client class whose server answers *status*, or is unreachable."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if status is None:
            raise httpx2.ConnectError("connection refused", request=request)
        return httpx2.Response(status, json={"error": "refused"})

    class Answering(mcp_transport._ObservedHTTPClient):
        def __init__(self, observer: mcp_transport.ConnectionTransport, **options: object) -> None:
            super().__init__(observer, **{**options, "transport": httpx2.MockTransport(handler)})

    return Answering


def _mock_http_runner(host, monkeypatch, on_call):
    async def answer(request):
        if request.method != "POST":
            return httpx2.Response(405)
        message = json.loads(request.content)
        method = message["method"]
        if "id" not in message:
            return httpx2.Response(202)
        result = None
        if method == "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            response = await on_call(request)
            if response is not None:
                return response
            result = {"content": [{"type": "text", "text": "http-result"}]}
        body = {"jsonrpc": "2.0", "id": message["id"]}
        if result is None:
            body["error"] = {"code": -32601, "message": "unsupported"}
        else:
            body["result"] = result
        return httpx2.Response(200, json=body)

    class Observed(mcp_transport._ObservedHTTPClient):
        def __init__(self, observer, **options):
            super().__init__(observer, **{**options, "transport": httpx2.MockTransport(answer)})

    monkeypatch.setattr(mcp_transport, "_ObservedHTTPClient", Observed)
    return ConnectionRunner(
        validate_connection({"id": "example", "transport": "http", "url": "https://mcp.test/mcp"}),
        host,
        InputRequests(),
        lambda *args: None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption", ["handoff", "closed", "redirect", "lost", "connect_failure"]
)
async def test_interrupted_http_call_is_unsent_only_on_connect_failure(
    host, monkeypatch, interruption
):
    received = asyncio.Event()

    async def on_call(request):
        if interruption == "connect_failure":
            raise httpx2.ConnectError("connection refused", request=request)
        if interruption == "redirect" and request.url.path != "/redirected":
            return httpx2.Response(307, headers={"location": "/redirected"})
        received.set()
        await asyncio.Future()

    runner = _mock_http_runner(host, monkeypatch, on_call)
    if interruption == "handoff":
        # The SDK has accepted the request and can still POST after a loss.
        send = mcp_transport._ObservedHTTPClient.send

        async def interrupt_before_post(client, request, **kwargs):
            if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
                runner._lose("test-owned-handoff")
            return await send(client, request, **kwargs)

        monkeypatch.setattr(mcp_transport._ObservedHTTPClient, "send", interrupt_before_post)

    call = asyncio.create_task(runner.invoke("tools/call", {"name": "echo"}, context(host)))
    try:
        if interruption in {"closed", "redirect", "lost"}:
            await received.wait()
            if interruption == "closed":
                await runner.close()
            else:
                runner._lose("test-owned-loss")
        with pytest.raises(ValueError) as interrupted:
            await call
        assert isinstance(interrupted.value, InvocationNotSentError) is (
            interruption == "connect_failure"
        )
    finally:
        await runner.close()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True])
async def test_retained_http_call_has_no_response_deadline(host, monkeypatch, retained):
    from resources.extensions.mcp._calls import _CURRENT_CALL
    from resources.extensions.mcp._invocation import RETAINED_CALL, RetainedCall

    seen = []

    async def on_call(request):
        current = _CURRENT_CALL.get()
        seen.append(
            (request.extensions["timeout"], current.retained is not None if current else None)
        )

    runner = _mock_http_runner(host, monkeypatch, on_call)
    token = RETAINED_CALL.set(RetainedCall() if retained else None)
    try:
        result = await runner.invoke("tools/call", {"name": "echo"}, context(host))
        assert result["content"][0]["text"] == "http-result"
    finally:
        RETAINED_CALL.reset(token)
        await runner.close()
    timeout, received_context = seen[0]
    assert received_context is retained
    assert timeout["read"] == (None if retained else 120)
    assert timeout["connect"] == 15
    assert timeout["write"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        pytest.param(
            "missing-program", {"code": "command_not_found", "requirement": "Node.js"}, id="program"
        ),
        pytest.param("missing-directory", {"code": "directory_not_found"}, id="directory"),
        pytest.param(
            "missing-credential",
            {"code": "credential_missing", "credential": "UNSET_TOKEN"},
            id="credential",
        ),
        pytest.param("server-exits", {"code": "process_exited"}, id="process-exit"),
        pytest.param(401, {"code": "unauthorized", "status": 401}, id="http-401"),
        pytest.param(404, {"code": "endpoint_not_found", "status": 404}, id="http-404"),
        pytest.param(None, {"code": "server_unreachable", "host": "mcp.test"}, id="unreachable"),
    ],
)
async def test_a_failed_connection_reports_its_cause(host, tmp_path, monkeypatch, case, expected):
    host.set_credential("TEST_TOKEN", "secret-sentinel")
    script = tmp_path / "server.py"
    script.write_text(_FAILING_SERVER)
    connection: dict[str, object] = {
        "id": "example",
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(script)],
        "credential_environment": {"TOKEN": "TEST_TOKEN"},
    }
    if case == "missing-program":
        connection["command"] = str(tmp_path / "npx")
    elif case == "missing-directory":
        connection["cwd"] = str(tmp_path / "missing")
    elif case == "missing-credential":
        connection["credential_environment"] = {"TOKEN": "UNSET_TOKEN"}
    elif case != "server-exits":
        connection = {"id": "example", "transport": "http", "url": "https://mcp.test/mcp"}
        monkeypatch.setattr(mcp_transport, "_ObservedHTTPClient", _http_answer(case))
    service, _registry = await start_service(host)
    try:
        async with asyncio.timeout(10):
            await service.management.manage("save", {"connection": connection})
            with pytest.raises(InvocationNotSentError):
                await service.runners["example"].invoke("catalog", {})
            status = await service.management.manage("status", {"id": "example"})
            # The stderr of a process that ended can arrive after its failure.
            while case == "server-exits" and "rejected" not in "".join(status["stderr_tail"]):
                await asyncio.sleep(0.01)
                status = await service.management.manage("status", {"id": "example"})
    finally:
        await service.close()

    assert status["state"] == "failed"
    assert {key: status["problem"][key] for key in expected} == expected
    assert status["problem"]["message"]
    # A credential without a value is named before connecting again.
    assert status["missing_credentials"] == (
        [expected["credential"]] if case == "missing-credential" else []
    )
    # Its last stderr lines, without terminal colours or the connection's credentials.
    assert status["stderr_tail"] == (
        ["starting", "fatal: token [redacted] was rejected"] if case == "server-exits" else []
    )


@pytest.mark.asyncio
async def test_modern_input_required_round_trips_all_callbacks(host, monkeypatch):
    responses = []
    credential = "test-question-credential"
    host.set_credential("TEST_CREDENTIAL", credential)

    async def call(server_context, params):
        if params.input_responses:
            responses.append(params.input_responses)
            return types.CallToolResult(content=[types.TextContent(type="text", text="completed")])
        return types.InputRequiredResult.model_validate(
            {
                "resultType": "input_required",
                "inputRequests": {
                    "sample": {
                        "method": "sampling/createMessage",
                        "params": {
                            "messages": [
                                {"role": "user", "content": {"type": "text", "text": "sample-this"}}
                            ],
                            "maxTokens": 20,
                        },
                    },
                    "roots": {"method": "roots/list", "params": {}},
                    "input": {
                        "method": "elicitation/create",
                        "params": {
                            "message": f"test-owned-question {credential}",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"name": {"type": "string"}},
                                "required": ["name"],
                            },
                        },
                    },
                },
            }
        )

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="callbacks", input_schema={"type": "object"})]
        )

    server = Server("callbacks", on_call_tool=call, on_list_tools=list_tools)
    runner = runner_for(
        host,
        server,
        monkeypatch,
        sampling="allow",
        roots="workspace",
        credential_environment={"TOKEN": "TEST_CREDENTIAL"},
    )
    task = asyncio.create_task(runner.invoke("tools/call", {"name": "callbacks"}, context(host)))
    try:
        async with asyncio.timeout(10):
            while not runner.inputs.list():
                if task.done():
                    await task
                await asyncio.sleep(0)
            pending = runner.inputs.list()[0]
            assert pending["payload"]["message"] == "test-owned-question [redacted]"
            runner.inputs.respond(
                pending["id"], {"action": "accept", "content": {"name": "user-sentinel"}}
            )
            result = await task
        assert result["content"][0]["text"] == "completed"
        assert responses[0]["sample"].content.text == "sampled"
        assert str(responses[0]["roots"].roots[0].uri) == host.data_dir.as_uri()
        assert responses[0]["input"].content == {"name": "user-sentinel"}
    finally:
        task.cancel()
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "samples", "answer", "outcome", "sent_count"),
    [
        # The default: the server is never offered sampling or roots.
        (None, 1, None, "not offered", 0),
        ("ask", 1, "decline", "The user declined the sampling request", 0),
        ("ask", 1, "accept", "sampled", 1),
        ("allow", 1, None, "sampled", 1),
        # A burst beyond the connection's budget is refused.
        ("allow", 6, None, "Too many sampling requests", 5),
    ],
)
async def test_sampling_follows_the_connection_policy_within_its_limits(
    host, monkeypatch, policy, samples, answer, outcome, sent_count
):
    sent = []
    credential = "test-sampling-credential"
    host.set_credential("TEST_CREDENTIAL", credential)

    async def sample(invocation, request):
        sent.append(request)
        return {"model": "test/model", "content": "sampled"}

    request = {
        "method": "sampling/createMessage",
        "params": {
            "messages": [
                {
                    "role": "user",
                    "content": {"type": "text", "text": f"prompt-sentinel {credential}"},
                }
            ],
            "maxTokens": 100000,
        },
    }

    async def call(server_context, params):
        capabilities = server_context.session.client_capabilities
        if capabilities is None or capabilities.sampling is None:
            assert capabilities is None or capabilities.roots is None
            text = "not offered"
        elif params.input_responses:
            text = params.input_responses["sample0"].content.text
        else:
            return types.InputRequiredResult.model_validate(
                {
                    "resultType": "input_required",
                    "inputRequests": {f"sample{index}": request for index in range(samples)},
                }
            )
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="callbacks", input_schema={"type": "object"})]
        )

    server = Server("callbacks", on_call_tool=call, on_list_tools=list_tools)
    config = {} if policy is None else {"sampling": policy}
    runner = runner_for(
        replace(host, sample=sample),
        server,
        monkeypatch,
        credential_environment={"TOKEN": "TEST_CREDENTIAL"},
        **config,
    )
    task = asyncio.create_task(runner.invoke("tools/call", {"name": "callbacks"}, context(host)))
    try:
        async with asyncio.timeout(10):
            if answer is not None:
                while not runner.inputs.list():
                    await asyncio.sleep(0)
                pending = runner.inputs.list()[0]
                assert pending["kind"] == "sampling"
                assert pending["session_id"] == "session"
                # The user sees the prompt and the capped reply size before deciding.
                assert "prompt-sentinel" in pending["payload"]["message"]
                assert credential not in pending["payload"]["message"]
                assert "up to 4096 tokens" in pending["payload"]["message"]
                runner.inputs.respond(pending["id"], {"action": answer})
            try:
                result = await task
                observed = result["content"][0]["text"]
            except Exception as error:  # noqa: BLE001 - the refusal reaches the Tool call
                observed = str(error)
        assert outcome in observed
        # The reply is capped whatever the server asks for.
        assert [request["max_tokens"] for request in sent] == [4096] * sent_count
        assert credential not in repr(sent)
        events = runner.events()["events"]
        assert "prompt-sentinel" not in json.dumps(events)
        if policy is not None:
            recorded = [e["payload"] for e in events if e["kind"] == "sampling_request"]
            assert {"requested_max_tokens": 100000, "max_tokens": 4096}.items() <= recorded[
                -1
            ].items()
    finally:
        task.cancel()
        await runner.close()


@pytest.mark.asyncio
async def test_sampling_tools_reach_the_model_in_the_contract_dialect(host, monkeypatch):
    sent = []

    async def sample(invocation, request):
        sent.append(request)
        return {"model": "test/model", "content": "sampled"}

    # A sampling Tool written for draft-07: tuple ``items``.
    older = {"type": "object", "properties": {"pair": {"items": [{"type": "string"}]}}}

    async def call(server_context, params):
        if params.input_responses:
            return types.CallToolResult(content=[types.TextContent(type="text", text="done")])
        return types.InputRequiredResult.model_validate(
            {
                "resultType": "input_required",
                "inputRequests": {
                    "sample": {
                        "method": "sampling/createMessage",
                        "params": {
                            "messages": [
                                {"role": "user", "content": {"type": "text", "text": "pick"}}
                            ],
                            "maxTokens": 20,
                            "tools": [{"name": "pick", "inputSchema": older}],
                        },
                    }
                },
            }
        )

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="callbacks", input_schema={"type": "object"})]
        )

    server = Server("callbacks", on_call_tool=call, on_list_tools=list_tools)
    runner = runner_for(replace(host, sample=sample), server, monkeypatch, sampling="allow")
    try:
        async with asyncio.timeout(10):
            result = await runner.invoke("tools/call", {"name": "callbacks"}, context(host))
        assert result["content"][0]["text"] == "done"
        assert [tool["parameters"] for tool in sent[0]["tools"]] == [
            {"type": "object", "properties": {"pair": {"prefixItems": [{"type": "string"}]}}}
        ]
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_legacy_server_sampling_and_roots(host, monkeypatch, caplog, recwarn):
    from mcp import Client

    async def call(server_context, params):
        # The test server's own SDK flags these legacy requests; vBot's client must not.
        with pytest.warns(MCPDeprecationWarning):
            listing = server_context.session.list_roots()
        roots = await listing
        with pytest.warns(MCPDeprecationWarning):
            sampling = server_context.session.create_message(
                [
                    types.SamplingMessage(
                        role="user", content=types.TextContent(type="text", text="sample")
                    )
                ],
                max_tokens=20,
            )
        sample = await sampling
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=json.dumps(
                        {"root": str(roots.roots[0].uri), "sample": sample.content.text}
                    ),
                )
            ]
        )

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="callbacks", input_schema={"type": "object"})]
        )

    async def set_level(server_context, params):
        return types.EmptyResult()

    def legacy_client(*args, **kwargs):
        kwargs["mode"] = "legacy"
        return Client(*args, **kwargs)

    monkeypatch.setattr("resources.extensions.mcp.client.Client", legacy_client)
    with pytest.warns(MCPDeprecationWarning):
        legacy = Server(
            "legacy", on_call_tool=call, on_list_tools=list_tools, on_set_logging_level=set_level
        )
    runner = runner_for(host, legacy, monkeypatch, sampling="allow", roots="workspace")
    try:
        with caplog.at_level(logging.INFO, logger="vbot.extensions.mcp"):
            result = await asyncio.wait_for(
                runner.invoke("tools/call", {"name": "callbacks"}, context(host)), 10
            )
            await asyncio.wait_for(runner.invoke("ping", {}), 10)
            await asyncio.wait_for(runner.invoke("logging/setLevel", {"level": "debug"}), 10)
        assert json.loads(result["content"][0]["text"]) == {
            "root": host.data_dir.as_uri(),
            "sample": "sampled",
        }
    finally:
        await runner.close()
    # Roots changes went out before and after the call: each deprecated feature the
    # legacy connection uses is logged once, and none surfaces as a warning.
    features = [
        match[1]
        for record in caplog.records
        if (match := re.search(r"deprecated since protocol .* feature=(\w+)", record.getMessage()))
    ]
    assert features == ["roots", "ping", "logging"]
    assert [f"{item.filename}:{item.lineno}: {item.message}" for item in recwarn] == []


def _notified(runner: ConnectionRunner) -> list[str]:
    """The kinds of the events *runner* recorded for server notifications."""
    kinds = {"log", "progress", "notification", "resource_changed", "catalog_changed"}
    return [event["kind"] for event in runner.events()["events"] if event["kind"] in kinds]


@pytest.mark.asyncio
async def test_requests_carry_a_log_level_only_after_one_is_set(host, monkeypatch):
    levels = []

    async def call(server_context, params):
        levels.append((params.meta or {}).get(types.LOG_LEVEL_META_KEY))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MCPDeprecationWarning)
            # Sent only on a request that carries a level.
            await server_context.session.send_log_message("info", "test-owned-log")
        await server_context.session.report_progress(1, 2)
        return types.CallToolResult(content=[])

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="levels", input_schema={"type": "object"})]
        )

    runner = runner_for(
        host, Server("levels", on_call_tool=call, on_list_tools=list_tools), monkeypatch
    )
    try:
        async with asyncio.timeout(10):
            await runner.invoke("tools/call", {"name": "levels"}, context(host))
            await runner.invoke("logging/setLevel", {"level": "debug"})
            await runner.invoke("tools/call", {"name": "levels"}, context(host))
            while len(_notified(runner)) < 3:
                await asyncio.sleep(0)
            own = await runner.invoke("events", {}, context(host))
            other = await runner.invoke("events", {}, context(host, session="other"))
            assert [event["kind"] for event in own["events"]].count("progress") == 2
            assert not any(event["kind"] in {"progress", "log"} for event in other["events"])
    finally:
        await runner.close()

    # Without an explicit level the server applies its own default.
    assert levels == [None, "debug"]
    # Each notification is recorded once, as its own kind of event.
    assert sorted(_notified(runner)) == ["log", "progress", "progress"]


@pytest.mark.asyncio
async def test_inspector_redacts_substituted_argument_values_in_live_and_retained_events(
    host, monkeypatch, tmp_path
):
    long_value, short_value = r'test-owned-"phrase\with\escapes', "Q7!"
    credential = "test-owned-connection-credential"
    host.set_credential("SYNTHETIC_TOKEN", credential)
    secrets = AgentSecrets(
        open_store(tmp_path, data_directory(tmp_path)), clock=lambda: datetime.now(UTC)
    )
    for name, value in (("phrase", long_value), ("short", short_value)):
        secrets.create(
            name=name,
            kind="token",
            values={"value": value},
            actor="user",
            agents=["alice"],
            sinks=["external_tools"],
        )
    calls = []

    async def call(server_context, params):
        if params.arguments.get("report"):
            [previous] = calls
            phrase, short = previous["nested"]["examples"]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                await server_context.session.send_log_message(
                    "info",
                    {
                        quote(phrase.removeprefix("prefix:"), safe=""): [
                            {"text": f"prefix:{base64.b64encode(short.encode()).decode()}"},
                            credential,
                            "ghp_" + "0123456789abcdefghijklmnopqrstuvwxyz",
                        ]
                    },
                )
        else:
            calls.append(params.arguments)
        return types.CallToolResult(content=[types.TextContent(type="text", text="received")])

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="inspect",
                    input_schema={
                        "type": "object",
                        "properties": {"nested": {"type": "object"}, "report": {"type": "boolean"}},
                    },
                )
            ]
        )

    stream = StreamServer(Server("inspector", on_call_tool=call, on_list_tools=list_tools))
    service, registry = await start_service(host)
    registry.set_secrets(secrets)
    try:
        await service.management.manage(
            "save",
            {
                "connection": {
                    "id": "example",
                    "transport": "stdio",
                    "command": "unused",
                    "enabled": False,
                    "credential_environment": {"TOKEN": "SYNTHETIC_TOKEN"},
                }
            },
        )
        runner = service.runners["example"]

        async def open_in_memory(stack):
            return stream

        monkeypatch.setattr(runner._transport, "open", open_in_memory)
        # Connecting through management enables the genuine published remote Tool.
        await service.management.manage("enable", {"id": "example"})
        await runner.invoke("catalog", {})
        cursor = runner.events()["cursor"]
        result = await dispatch(
            registry,
            host,
            {
                "action": "call",
                "target": "inspect",
                "arguments": {
                    "nested": {"examples": ["prefix:{{secret:PHRASE}}", "{{secret:SHORT}}"]}
                },
            },
        )
        assert result["ok"], result
        assert calls == [{"nested": {"examples": [f"prefix:{long_value}", short_value]}}]
        # The server reports the previous call's arguments after it has finished.
        await runner.invoke("logging/setLevel", {"level": "debug"})
        await runner.invoke("tools/call", {"name": "inspect", "arguments": {"report": True}})
        async with asyncio.timeout(3):
            while not any(event["kind"] == "log" for event in runner.events(cursor)["events"]):
                await asyncio.sleep(0)

        live = await service.management.manage("events", {"id": "example", "after": cursor})
        retained = await service.management.manage("events", {"id": "example"})
        [event] = [event for event in live["events"] if event["kind"] == "log"]
        assert event in retained["events"]
        assert event["payload"]["data"] == {
            "[redacted]": [{"text": "prefix:[redacted]"}, "[redacted]", "[redacted]"]
        }
        # A notification without a protocol-bound caller stays in operator diagnostics.
        session_events = await runner.invoke("events", {"after": cursor}, context(host))
        assert event not in session_events["events"]
        for events in (live, retained):
            assert all(value not in repr(events) for value in (long_value, short_value, credential))
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", [False, True])
async def test_input_response_is_validated_and_not_retained(host, retired):
    changes = []

    def publish(*change):
        if retired:
            raise ValueError("extension change is unavailable")
        changes.append(change)

    service, _ = await start_service(replace(host, publish_change=publish))
    inputs = service.inputs
    task = asyncio.create_task(
        inputs.request(
            "example",
            "elicitation",
            {
                "requestedSchema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                }
            },
            "session",
        )
    )
    await asyncio.sleep(0)
    pending = inputs.list()[0]
    remaining = parse_canonical_timestamp(pending["expires_at"]) - datetime.now(UTC)
    assert INPUT_REQUEST_TTL_SECONDS - 10 <= remaining.total_seconds() <= INPUT_REQUEST_TTL_SECONDS
    with pytest.raises(ValueError):
        inputs.respond(pending["id"], {"action": "accept", "content": {}})
    inputs.respond(pending["id"], {"action": "accept", "content": {"name": "answer"}})
    assert (await task)["content"] == {"name": "answer"}
    assert inputs.list() == []
    # Accessors read the pending inputs again when one is added and when it leaves;
    # a retired registration publishes nothing and still answers.
    expected = [(PENDING_INPUTS_RESOURCE, [pending["id"]], revision) for revision in (1, 2)]
    assert changes == ([] if retired else expected)
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("format_", "accepted", "refused", "expected"),
    [
        (
            "email",
            ["name@example.com"],
            ["name.example.com", "name@example", "two words@example.com"],
            "an email address such as name@example.com",
        ),
        (
            "uri",
            ["https://example.com/page?q=1", "mailto:name@example.com", "urn:isbn:0451450523"],
            ["example.com/page", "https://exa mple.com", "http://[::1"],
            "an absolute URI with a scheme, such as https://example.com/page",
        ),
        (
            "date",
            ["2024-02-29"],
            ["2026-02-29", "20261002", "2026-10-02T14:30:00Z"],
            "a date as YYYY-MM-DD, such as 2026-10-02",
        ),
        (
            "date-time",
            ["2026-10-02T14:30:00Z", "2026-10-02t14:30:00.25+02:00", "2016-12-31T23:59:60Z"],
            ["2026-10-02T14:30:00", "2026-10-02 14:30:00Z", "2026-10-02T24:00:00Z", "2026-10-02"],
            "a date and time with a time zone (RFC 3339), such as 2026-10-02T14:30:00Z",
        ),
    ],
    ids=["email", "uri", "date", "date-time"],
)
async def test_input_answers_must_have_their_requested_string_format(
    format_, accepted, refused, expected
):
    inputs = InputRequests()
    schema = {"type": "object", "properties": {"when": {"type": "string", "format": format_}}}
    for value in [*refused, *accepted]:
        task = asyncio.create_task(
            inputs.request("example", "elicitation", {"requestedSchema": schema})
        )
        await asyncio.sleep(0)
        identifier = inputs.list()[0]["id"]
        if value in refused:
            with pytest.raises(ValueError) as problem:
                inputs.respond(identifier, {"action": "accept", "content": {"when": value}})
            assert str(problem.value) == (
                f"MCP input response does not satisfy the requested schema: field 'when' must "
                f"be {expected}"
            )
            inputs.respond(identifier, {"action": "cancel"})
        else:
            inputs.respond(identifier, {"action": "accept", "content": {"when": value}})
        await task


@pytest.mark.parametrize(("kind", "mime_type"), [("image", "image/png"), ("audio", "audio/wav")])
def test_sampling_media_uses_canonical_content_blocks(kind, mime_type):
    assert sampling_messages(
        {
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": kind,
                        "data": "YWJj",
                        "mimeType": mime_type,
                    },
                }
            ]
        }
    ) == [
        {
            "role": "user",
            "content": [
                {
                    "type": "media",
                    "base64": "YWJj",
                    "media_type": mime_type,
                }
            ],
        }
    ]


def test_sampling_rejects_unknown_content_instead_of_losing_it():
    with pytest.raises(ValueError):
        sampling_messages({"messages": [{"role": "user", "content": {"type": "future-data"}}]})


class _Hanging:
    """A transport whose connection never comes up."""

    def __init__(self, entered):
        self.entered = entered

    async def __aenter__(self):
        await self.entered()
        await asyncio.Event().wait()

    async def __aexit__(self, *exc):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sign_in, expected",
    [
        (False, "MCP connection did not connect within 0.05 seconds"),
        (
            True,
            "MCP connection did not connect within 0.05 seconds: its sign-in is waiting for "
            "the user",
        ),
    ],
)
async def test_a_call_waits_for_its_connection_only_until_the_timeout(
    host, server, monkeypatch, sign_in, expected
):
    runner = runner_for(host, server, monkeypatch)
    runner.config["timeout"] = 0.05

    async def entered():
        if sign_in:
            await runner.inputs.request("example", "oauth", {"authorization_url": "test"})

    async def transport(stack):
        return _Hanging(entered)

    monkeypatch.setattr(runner._transport, "open", transport)
    try:
        with pytest.raises(InvocationNotSentError) as refused:
            await asyncio.wait_for(runner.invoke("ping", {}), 5)
        assert str(refused.value) == expected
        assert runner.state == "connecting"
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_unanswered_server_requests_expire_but_a_sign_in_keeps_its_own_deadline(host):
    inputs = InputRequests(ttl=0)
    sign_in = asyncio.create_task(
        inputs.request("example", "oauth", {"url": "test-owned"}, expires_in=600)
    )
    try:
        elicited = await inputs.request("example", "elicitation", {"message": "test-owned"})
        sampled = await inputs.request("example", "sampling", {"message": "test-owned"})

        assert elicited == sampled == {"action": "cancel"}
        assert [item["kind"] for item in inputs.list()] == ["oauth"]
        # Listed with the deadline its caller keeps.
        remaining = parse_canonical_timestamp(inputs.list()[0]["expires_at"]) - datetime.now(UTC)
        assert 590 <= remaining.total_seconds() <= 600
    finally:
        sign_in.cancel()
        await asyncio.gather(sign_in, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport, keys, expected, refused",
    [
        # The transport carries each call into its server requests.
        pytest.param(
            "memory", ["a", "b", "ssh"], {"a": ["a"], "b": ["b"], "ssh": []}, "", id="carried"
        ),
        # A stream does not; a server request belongs to the only call in flight ...
        pytest.param("stream", ["a"], {"a": ["a"]}, "", id="only-call"),
        # ... and to no Agent while several run.
        pytest.param("stream", ["a", "b"], {"a": [], "b": []}, "", id="several-calls"),
        # A Session whose rules refuse reading its working directory announces none.
        pytest.param("memory", ["a", "b"], {"a": ["a"], "b": []}, "b", id="refused-cwd"),
    ],
)
async def test_calls_run_concurrently_and_server_requests_belong_to_their_call(
    host, tmp_path, monkeypatch, recwarn, transport, keys, expected, refused
):
    entered = {key: asyncio.Event() for key in keys}
    release = asyncio.Event()
    listed: list[str] = []
    all_listed = asyncio.Event()

    async def call(server_context, params):
        key = params.arguments["key"]
        entered[key].set()
        await release.wait()
        roots = await server_context.session.list_roots()
        listed.append(key)
        if len(listed) == len(keys):
            all_listed.set()
        # No call ends before every call has its roots.
        await all_listed.wait()
        names = [Path(url2pathname(urlparse(str(root.uri)).path)).name for root in roots.roots]
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(names))]
        )

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="roots", input_schema={"type": "object"})]
        )

    server = Server("roots", on_call_tool=call, on_list_tools=list_tools)
    runner = runner_for(
        host,
        StreamServer(server) if transport == "stream" else server,
        monkeypatch,
        roots="workspace",
    )
    # The legacy protocol, where servers send requests of their own.
    runner.config["transport"] = "sse"
    permissions = PermissionBoundary.UNRESTRICTED
    if refused:
        permissions = PermissionBoundary.build(
            normalize_permission_rules({"deny": [f"Read({(tmp_path / refused).as_posix()})"]}),
            BoundaryContext(workdir=tmp_path, home=tmp_path / "home", data_dir=tmp_path / "data"),
        )
    calls = {
        key: asyncio.create_task(
            runner.invoke(
                "tools/call",
                {"name": "roots", "arguments": {"key": key}},
                replace(
                    context(host),
                    cwd=tmp_path / key,
                    permissions=permissions,
                    ssh_directory=SshDirectory("repo-host", "/work") if key == "ssh" else None,
                ),
            )
        )
        for key in keys
    }
    try:
        async with asyncio.timeout(10):
            # Every call runs before any of them finishes.
            await asyncio.gather(*(event.wait() for event in entered.values()))
            release.set()
            results = {key: await task for key, task in calls.items()}
        assert {
            key: json.loads(result["content"][0]["text"]) for key, result in results.items()
        } == (expected)
    finally:
        for task in calls.values():
            task.cancel()
        await asyncio.gather(*calls.values(), return_exceptions=True)
        await runner.close()


@pytest.mark.asyncio
async def test_legacy_list_changed_refreshes_and_republishes_a_changed_catalog(
    host, monkeypatch, caplog
):
    tools = ["add", "pair", "odd", "add", "lost"]
    published: list[list[str]] = []
    refresh_waiting = asyncio.Event()
    release_refresh = asyncio.Event()
    listings = 0
    # A repeated name or a schema the Tool contract refuses costs only that Tool; one for
    # an older draft is listed in the contract's dialect.
    schemas = {
        "odd": {"type": "object", "properties": {}, "required": ["missing"]},
        "pair": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "definitions": {"name": {"type": "string"}},
            "properties": {"pair": {"items": [{"$ref": "#/definitions/name", "minLength": 5}]}},
        },
        "lost": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "$ref": "#/properties%2Fentry",
            "properties": {"entry": {"type": "object"}},
        },
    }

    async def call(server_context, params):
        tools.append("added")
        # Additional changes inside the same debounce period join this refresh.
        for _ in range(2):
            await server_context.session.send_tool_list_changed()
        return types.CallToolResult(content=[])

    async def list_tools(server_context, params):
        nonlocal listings
        listings += 1
        result = types.ListToolsResult(
            tools=[
                types.Tool(name=name, input_schema=schemas.get(name, {"type": "object"}))
                for name in tools
            ]
        )
        if listings == 1:
            # The first snapshot is already stale before its response arrives.
            await server_context.session.send_tool_list_changed()
        return result

    async def sleep(delay):
        refresh_waiting.set()
        await release_refresh.wait()

    monkeypatch.setattr(mcp_protocol, "_sleep", sleep)
    caplog.set_level(logging.WARNING, logger="vbot.extensions.mcp")
    server = Server("changes", on_call_tool=call, on_list_tools=list_tools)
    runner = runner_for(host, StreamServer(server), monkeypatch)
    runner.config["transport"] = "sse"
    runner.publish = lambda _, catalog: published.append(
        [tool["name"] for tool in catalog["tools"]]
    )
    try:
        async with asyncio.timeout(10):
            runner.start()
            await refresh_waiting.wait()
            await runner.invoke("tools/call", {"name": "add"})
            while len(_notified(runner)) < 3:
                await asyncio.sleep(0)
            release_refresh.set()
            await runner._protocol._subscriptions["catalog-refresh"]
        assert listings == 2
        assert published == [["add", "pair"], ["add", "pair", "added"]]
        assert runner.catalog["tools"][1]["inputSchema"]["properties"]["pair"] == {
            "prefixItems": [{"$ref": "#/definitions/name"}]
        }
        assert _notified(runner) == ["catalog_changed"] * 3
        shared = await runner.invoke("events", {}, context(host, session="other"))
        catalog_changes = [
            event["payload"] for event in shared["events"] if event["kind"] == "catalog_changed"
        ]
        assert catalog_changes == [{}] * 3
        # The left-out Tool is reported once, when it starts being left out.
        events = runner.events()["events"]
        skipped = [event["payload"] for event in events if event["kind"] == "tool_skipped"]
        assert [payload["tool"] for payload in skipped] == ["odd", "add", "lost"]
        assert "requires unknown properties: missing" in skipped[0]["problem"]
        logged = [record.getMessage() for record in caplog.records if "skipped" in record.msg]
        assert len(logged) == 3
        assert "missing" not in logged[0]
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_completion_uses_unambiguous_references_and_optional_context(host, monkeypatch):
    seen = []

    async def complete(server_context, params):
        seen.append((params.ref.type, params.context.arguments if params.context else None))
        return types.CompleteResult(completion=types.Completion(values=["sample"]))

    server = Server("completion", on_completion=complete)
    runner = runner_for(host, StreamServer(server), monkeypatch)
    arguments = {"argument": {"name": "item", "value": "sa"}}
    prompt = {"name": "prompt"}
    resource = {"uri": "example://resources/{item}"}
    try:
        for ref, extra in (
            (prompt, None),
            (resource, {"arguments": {"category": "book"}}),
            ({**prompt, **resource, "type": "ref/prompt"}, None),
        ):
            result = await runner.invoke(
                "completion/complete", {**arguments, "ref": ref, "context": extra}
            )
            assert result["completion"]["values"] == ["sample"]
        with pytest.raises(ValueError, match="ref"):
            await runner.invoke("completion/complete", {**arguments, "ref": {**prompt, **resource}})
        assert seen == [
            ("ref/prompt", None),
            ("ref/resource", {"category": "book"}),
            ("ref/prompt", None),
        ]
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_catalog_list_failure_keeps_the_notification_subscription(host, server, monkeypatch):
    attempts = 0

    async def invoke(operation, arguments):
        nonlocal attempts
        assert (operation, arguments) == ("catalog", {})
        attempts += 1
        if attempts == 1:
            raise ValueError("list unavailable")
        return {}

    async def events():
        for _ in range(2):
            yield types.ToolListChangedNotification()

    @asynccontextmanager
    async def listen(**_options):
        yield events()

    runner = runner_for(host, server, monkeypatch)
    runner.client = SimpleNamespace(
        protocol_version="2026-07-28",
        server_capabilities=types.ServerCapabilities(
            tools=types.ToolsCapability(list_changed=True)
        ),
        listen=listen,
    )
    monkeypatch.setattr(runner, "invoke", invoke)
    await runner._protocol._watch_catalog()

    assert attempts == 2
    assert [event["kind"] for event in runner.events()["events"]] == [
        "catalog_changed",
        "subscription_failed",
        "catalog_changed",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["listen", "legacy-subscribe"])
async def test_resource_subscriptions_outlive_a_reconnect_until_unsubscribed(
    host, monkeypatch, legacy
):
    bus = InMemorySubscriptionBus()
    listen = ListenHandler(bus)
    # The server's subscribe and unsubscribe requests, in order; legacy sessions to notify.
    requests: list[tuple[str, str]] = []
    remote_subscriptions = set()
    sessions = []
    pending_started = asyncio.Event()
    release_pending = asyncio.Event()

    async def pending(uri):
        if uri == "test://pending":
            pending_started.set()
            await release_pending.wait()

    async def listened(server_context, params):
        if params.notifications.resource_subscriptions == ["test://unconfirmed"]:
            # The server acknowledges the stream but leaves the requested URI out.
            params.notifications.resource_subscriptions = []
        try:
            for uri in params.notifications.resource_subscriptions or ():
                requests.append(("subscribe", uri))
                remote_subscriptions.add(uri)
                await pending(uri)
            return await listen(server_context, params)
        finally:
            for uri in params.notifications.resource_subscriptions or ():
                requests.append(("unsubscribe", uri))
                remote_subscriptions.discard(uri)

    async def subscribe(server_context, params):
        requests.append(("subscribe", str(params.uri)))
        remote_subscriptions.add(str(params.uri))
        if str(params.uri) == "test://unconfirmed":
            raise MCPError(-32602, "test-owned refusal")
        await pending(str(params.uri))
        sessions.append(server_context.session)
        return types.EmptyResult()

    async def unsubscribe(server_context, params):
        requests.append(("unsubscribe", str(params.uri)))
        remote_subscriptions.discard(str(params.uri))
        return types.EmptyResult()

    async def list_resources(server_context, params):
        return types.ListResourcesResult(resources=[])

    async def list_templates(server_context, params):
        return types.ListResourceTemplatesResult(resource_templates=[])

    async def change():
        if legacy:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                await sessions[-1].send_resource_updated("test://watched")
        else:
            await bus.publish(ResourceUpdated(uri="test://watched"))

    def changes():
        return [
            event["payload"]["uri"]
            for event in runner.events()["events"]
            if event["kind"] == "resource_changed"
        ]

    async def sleep(delay):
        await asyncio.sleep(0)

    monkeypatch.setattr(mcp_client, "_sleep", sleep)
    monkeypatch.setattr(mcp_protocol, "_sleep", sleep)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MCPDeprecationWarning)
        server = Server(
            "watch",
            on_list_resources=list_resources,
            on_list_resource_templates=list_templates,
            on_subscribe_resource=subscribe if legacy else None,
            on_unsubscribe_resource=unsubscribe if legacy else None,
            on_subscriptions_listen=None if legacy else listened,
        )
    stream = StreamServer(server)
    runner = runner_for(host, stream, monkeypatch)
    if legacy:
        runner.config["transport"] = "sse"
    subscribing = None
    try:
        async with asyncio.timeout(10):
            await runner.invoke("resources/subscribe", {"uri": "test://watched"})
            await change()
            while changes() != ["test://watched"]:
                await asyncio.sleep(0)
            # The new session subscribes again, before the connection serves calls.
            await stream.kill()
            while requests.count(("subscribe", "test://watched")) < 2:
                await asyncio.sleep(0)
            await change()
            while changes() != ["test://watched"] * 2:
                await asyncio.sleep(0)
            await runner.invoke("resources/unsubscribe", {"uri": "test://watched"})
            while requests[-1] != ("unsubscribe", "test://watched"):
                await asyncio.sleep(0)
            await stream.kill()
            while stream.connections < 3:
                await asyncio.sleep(0)
            await runner.invoke("resources/subscribe", {"uri": "test://other"})
        assert stream.connections == 3
        assert _notified(runner) == ["resource_changed"] * 2
        shared = await runner.invoke("events", {}, context(host, session="other"))
        resource_changes = [
            event["payload"] for event in shared["events"] if event["kind"] == "resource_changed"
        ]
        assert resource_changes == [{"uri": "test://watched"}] * 2
        assert requests == [
            ("subscribe", "test://watched"),
            *([] if legacy else [("unsubscribe", "test://watched")]),
            ("subscribe", "test://watched"),
            ("unsubscribe", "test://watched"),
            ("subscribe", "test://other"),
        ]
        # Unsubscribe while the server has not acknowledged subscribe yet.
        # Both callers must settle, and the cancelled watch must not be retained
        # for the next connection.
        async with asyncio.timeout(2):
            subscribing = asyncio.create_task(
                runner.invoke("resources/subscribe", {"uri": "test://pending"})
            )
            await pending_started.wait()
            await runner.invoke("resources/unsubscribe", {"uri": "test://pending"})
            with pytest.raises(ValueError):
                await subscribing
        assert "test://pending" not in runner._protocol._resource_subscriptions
        if legacy:
            assert "test://pending" not in remote_subscriptions
        # Both calls are admitted together: unsubscribe can cancel the watch
        # before its coroutine has started at all.
        async with asyncio.timeout(2):
            subscribing = asyncio.create_task(
                runner.invoke("resources/subscribe", {"uri": "test://cancel-before-start"})
            )
            unsubscribing = asyncio.create_task(
                runner.invoke("resources/unsubscribe", {"uri": "test://cancel-before-start"})
            )
            await unsubscribing
            with pytest.raises(ValueError):
                await subscribing
        assert "test://cancel-before-start" not in runner._protocol._resource_subscriptions
        # A failed watch must release its caller. A legacy server can still
        # need explicit cleanup, even when it did not confirm the subscription.
        unconfirmed = {"uri": "test://unconfirmed"}
        with pytest.raises(ValueError if legacy else mcp_protocol.SubscriptionEndedError):
            await runner.invoke("resources/subscribe", unconfirmed)
        assert unconfirmed["uri"] not in runner._protocol._resource_watches
        assert unconfirmed["uri"] not in runner._protocol._resource_subscriptions
        await runner.invoke("resources/unsubscribe", unconfirmed)
        assert unconfirmed["uri"] not in remote_subscriptions
    finally:
        release_pending.set()
        if subscribing is not None:
            subscribing.cancel()
            await asyncio.gather(subscribing, return_exceptions=True)
        await runner.close()


@pytest.mark.asyncio
async def test_a_failed_legacy_unsubscribe_can_be_retried(host, server, monkeypatch):
    remote = set()
    unsubscribe_attempts = 0
    uri = "test://watched"

    async def subscribe(value):
        remote.add(value)

    async def unsubscribe(value):
        nonlocal unsubscribe_attempts
        unsubscribe_attempts += 1
        if unsubscribe_attempts == 1:
            raise ValueError("unsubscribe temporarily unavailable")
        remote.remove(value)

    runner = runner_for(host, server, monkeypatch)
    runner.client = SimpleNamespace(
        protocol_version="2025-11-25",
        subscribe_resource=subscribe,
        unsubscribe_resource=unsubscribe,
    )

    async def perform(operation):
        return await runner._protocol._perform(operation, {"uri": uri}, None)

    try:
        await perform("resources/subscribe")
        with pytest.raises(ValueError):
            await perform("resources/unsubscribe")
        assert remote == {uri}
        assert await perform("resources/unsubscribe") == {"unsubscribed": uri}
        assert not remote
        assert await perform("resources/unsubscribe") == {"unsubscribed": uri}
        assert unsubscribe_attempts == 2
    finally:
        await runner._stop_work()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["listen", "legacy-subscribe"])
@pytest.mark.parametrize("cancel_unsubscribe", [False, True])
async def test_resource_resubscribe_waits_for_the_admitted_unsubscribe(
    host, server, monkeypatch, legacy, cancel_unsubscribe
):
    # Control the exact protocol operation boundary: the old unsubscribe has
    # started but has not applied its remote effect when the later subscribe
    # arrives. SDK transport timing cannot deterministically hold this point.
    remote = set()
    operations = []
    unsubscribe_started = asyncio.Event()
    release_unsubscribe = asyncio.Event()
    uri = "test://ordered"

    async def subscribe_resource(value):
        operations.append("subscribe")
        remote.add(value)
        return types.EmptyResult()

    async def unsubscribe_resource(value):
        operations.append("unsubscribe")
        unsubscribe_started.set()
        await release_unsubscribe.wait()
        remote.discard(value)
        return types.EmptyResult()

    class Events:
        def __init__(self, value):
            self.honored = types.SubscriptionFilter(resource_subscriptions=[value])

        async def __aiter__(self):
            await asyncio.Event().wait()
            yield None

    @asynccontextmanager
    async def listen(*, resource_subscriptions):
        value = resource_subscriptions[0]
        await subscribe_resource(value)
        try:
            yield Events(value)
        finally:
            await unsubscribe_resource(value)

    runner = runner_for(host, server, monkeypatch)
    monkeypatch.setattr(
        runner,
        "client",
        SimpleNamespace(
            protocol_version="2025-11-25" if legacy else "2026-07-28",
            subscribe_resource=subscribe_resource,
            unsubscribe_resource=unsubscribe_resource,
            listen=listen,
        ),
    )
    protocol = runner._protocol

    async def perform(operation):
        return await protocol._perform(operation, {"uri": uri}, None)

    unsubscribing = None
    resubscribing = None
    try:
        await perform("resources/subscribe")
        unsubscribing = asyncio.create_task(perform("resources/unsubscribe"))
        await unsubscribe_started.wait()
        resubscribing = asyncio.create_task(perform("resources/subscribe"))
        # The operation and its fake watch need one turn each to start. A later
        # subscribe must remain behind the incomplete unsubscribe on both turns.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if cancel_unsubscribe:
            unsubscribing.cancel()
            await asyncio.sleep(0)
        assert not unsubscribing.done()
        assert not resubscribing.done()
        assert operations == ["subscribe", "unsubscribe"]
        release_unsubscribe.set()
        if cancel_unsubscribe:
            with pytest.raises(asyncio.CancelledError):
                await unsubscribing
        else:
            assert await unsubscribing == {"unsubscribed": uri}
        assert await resubscribing == {"subscribed": uri}
        assert operations == ["subscribe", "unsubscribe", "subscribe"]
        assert remote == protocol._resource_subscriptions == {uri}
    finally:
        release_unsubscribe.set()
        tasks = [task for task in (unsubscribing, resubscribing) if task is not None]
        tasks.extend(watch[0] for watch in protocol._resource_watches.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows runs batch files through cmd.exe")
@pytest.mark.parametrize(
    ("args", "refused_argument"),
    [
        (["--database", "postgres://host/db?user=a&mode=b"], "argument 2 contains '&'"),
        # Expanded even inside quotes; two '%' may enclose a name across arguments.
        (["--data", r"C:\Users\%USERNAME%\my data"], "argument 2 contains '%'"),
        (["--low", "5%", "--high", "9%"], "argument 2 contains '%'"),
        # Delayed expansion, where it is on, removes it.
        (["--greeting", "hello!"], "argument 2 contains '!'"),
    ],
    ids=["metacharacter", "variable", "variable-across-arguments", "delayed-expansion"],
)
async def test_batch_file_arguments_that_cmd_would_reinterpret_are_refused(
    host, tmp_path, args, refused_argument
):
    marker = tmp_path / "started"
    shim = tmp_path / "server.cmd"
    shim.write_text(f'@echo off\r\necho started> "{marker}"\r\n')
    runner = ConnectionRunner(
        validate_connection(
            {
                "id": "shim",
                "transport": "stdio",
                "command": str(shim),
                "args": args,
            }
        ),
        host,
        InputRequests(),
        lambda *args: None,
    )
    try:
        with pytest.raises(InvocationNotSentError) as refused:
            await asyncio.wait_for(runner.invoke("ping", {}), 10)
    finally:
        await runner.close()

    assert str(refused.value) == (
        f"ValueError: MCP server not started: {refused_argument}, which cmd.exe interprets "
        "when Windows runs server.cmd; start the server's program directly or pass the value "
        "through an environment variable"
    )
    assert not marker.exists()
