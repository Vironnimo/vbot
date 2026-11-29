"""The HTTP contract for caller-supplied tasks, independent of Device credentials."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.types import Message, Scope

from core.access.config import access_config
from server._direct_inputs import register_input_routes
from server.access import AccessService


@pytest_asyncio.fixture
async def input_http():
    app = FastAPI()
    receipt = {
        "request_id": "request",
        "session_id": "session",
        "run_id": None,
        "status": "queued",
        "status_url": "/api/inputs/input/requests/request",
    }
    completed = {**receipt, "status": "completed", "content": "answer"}
    service = SimpleNamespace(
        authenticate=AsyncMock(
            side_effect=lambda identity, token, **_kwargs: (
                identity if token == "Bearer test-secret" else None
            )
        ),
        submit=AsyncMock(return_value=receipt),
        result=AsyncMock(return_value=completed),
        wait=AsyncMock(return_value=completed),
    )
    app.state.runtime = SimpleNamespace(direct_inputs=service)
    app.state.agent_delete_lock = asyncio.Lock()
    register_input_routes(app, AccessService(access_config("local"), local_token=None))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        yield client, service, app


@pytest.mark.asyncio
async def test_submit_poll_and_optional_wait_share_one_request(input_http):
    client, service, _app = input_http
    headers = {"Authorization": "Bearer test-secret", "Idempotency-Key": "task-1"}
    body = {"prompt": "Do this", "run_overrides": {"model": "fake/model"}}
    first = await client.post("/api/inputs/input", json=body, headers=headers)
    assert first.status_code == 202
    assert first.headers["location"] == first.json()["status_url"]
    assert first.headers["cache-control"] == "no-store"
    request_id = service.submit.call_args.kwargs["request_id"]
    waited = await client.post("/api/inputs/input", json={**body, "wait": True}, headers=headers)
    assert waited.status_code == 200 and waited.json()["content"] == "answer"
    assert service.submit.call_args.kwargs["request_id"] == request_id
    service.wait.assert_awaited_once_with("input", request_id, 30, credential_key="input")
    polled = await client.get(first.headers["location"], headers=headers)
    assert polled.status_code == 200 and polled.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_authentication_and_bounded_json_precede_submission(input_http):
    client, service, _app = input_http
    for headers in (
        {},
        {"Authorization": "Bearer wrong"},
        [("Authorization", "Bearer test-secret"), ("Authorization", "Bearer test-secret")],
    ):
        refused = await client.post("/api/inputs/input", json={"prompt": "task"}, headers=headers)
        assert refused.status_code == 404
    headers = {"Authorization": "Bearer test-secret"}
    for body in (
        {"prompt": "task", "wait": "yes"},
        {"prompt": "task", "wait_timeout_seconds": 61},
        [],
    ):
        invalid = await client.post("/api/inputs/input", json=body, headers=headers)
        assert invalid.status_code == 400
    oversized = await client.post(
        "/api/inputs/input",
        content=b" " * 1_048_577,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert oversized.status_code == 413
    service.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_disconnect_ends_only_the_task_inputs_http_wait(input_http):
    client, service, app = input_http
    waiting = asyncio.Event()
    queued = asyncio.get_running_loop().create_future()

    async def wait_for_accepted_run(*_args, **_kwargs):
        waiting.set()
        await asyncio.wait((queued,))

    service.wait.side_effect = wait_for_accepted_run
    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/api/inputs/input",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer test-secret")],
        "scheme": "http",
        "client": ("127.0.0.1", 40000),
        "server": ("127.0.0.1", 6656),
    }
    received: asyncio.Queue[Message] = asyncio.Queue()
    received.put_nowait(
        {"type": "http.request", "body": b'{"prompt":"work","wait":true}', "more_body": False}
    )
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    request = asyncio.create_task(app(scope, received.get, send))
    try:
        async with asyncio.timeout(2):
            await waiting.wait()
            received.put_nowait({"type": "http.disconnect"})
            await request
        assert not queued.done()
        service.submit.assert_awaited_once()
        assert sent[0]["status"] == 499
        queued.set_result(None)
        status = await client.get(
            "/api/inputs/input/requests/request", headers={"Authorization": "Bearer test-secret"}
        )
        assert status.status_code == 200 and status.json()["status"] == "completed"
    finally:
        if not queued.done():
            queued.cancel()
        await asyncio.gather(request, return_exceptions=True)
