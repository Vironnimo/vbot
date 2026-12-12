"""Operator-only Computer setup and removal through the RPC surface."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from core.agents import AgentStore
from core.computers import ComputerRegistry
from core.computers.ssh import SshDirectory
from server._app_lifecycle import _register_computer_change_bridge
from server.access import bound_principal
from server.access._principal import HOST, OPEN
from server.events import ServerEventBus
from server.extension_services import extension_service_context
from tests.core.agents.agents_test_support import store as store
from tests.core.agents.agents_test_support import template_dir as template_dir
from tests.core.computers.test_computers import hello
from tests.server.rpc_test_support import StubAdapter, make_state, rpc_error, rpc_result


@pytest.mark.asyncio
async def test_phone_agents_are_an_authenticated_operator_decision(
    tmp_path: Path, store: AgentStore
) -> None:
    agent = store.create("assistant", "Assistant")
    state = make_state(tmp_path, StubAdapter())
    state.event_bus = ServerEventBus()
    registry = ComputerRegistry(agents=store)
    state.runtime.computers = registry
    hello_phone = hello(platform="android", capabilities=[], name="Phone")
    conn = await registry.connect(hello_phone, actor="dev_0123456789abcdef")
    computer_id = conn.info.id
    unsubscribe = _register_computer_change_bridge(state)
    method = "computers.set_phone_agent"
    params = {
        "id": computer_id,
        "agent_id": agent.id,
        "created_at": agent.created_at,
        "allowed": True,
    }
    assert (await rpc_error(state, method, **params))["code"] == "access_denied"
    with bound_principal(OPEN):
        assert (await rpc_error(state, method, **params))["code"] == "access_denied"
    with bound_principal(HOST, agent_cli=True):
        assert (await rpc_error(state, method, **params))["code"] == "access_denied"
    with bound_principal(HOST):
        with extension_service_context():
            assert (await rpc_error(state, method, **params))["code"] == "access_denied"
        assert (await rpc_error(state, method, **{**params, "allowed": "yes"}))[
            "code"
        ] == "invalid_request"
        choices = await rpc_result(state, "computers.phone_agents", id=computer_id)
        row = {"id": agent.id, "name": agent.name, "created_at": agent.created_at}
        assert choices == {"agents": [{**row, "allowed": False}]}
        assert await rpc_result(state, method, **params) == {"agents": [{**row, "allowed": True}]}
        denied = await rpc_error(
            state,
            "session.set_execution",
            agent_id=agent.id,
            session_id="main",
            execution={"computer_id": computer_id, "allowed_computer_ids": [computer_id]},
        )
        assert denied["code"] == "invalid_request"
    assert [event["payload"] for event in state.event_bus.events] == [{"kind": "computers"}]
    unsubscribe()
    registry.close()


@pytest.mark.asyncio
async def test_only_the_operator_can_probe_a_draft_ssh_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    target = {"host": "buildbox", "path": "/workspace"}
    checked = SshDirectory("buildbox", "/srv/workspace", os_name="Linux")
    calls = []

    def probe(directory: SshDirectory) -> SshDirectory:
        calls.append(directory)
        return checked

    monkeypatch.setattr("server.rpc._session_execution.check_ssh_workdir", probe)
    method = "computers.check_ssh_directory"
    with bound_principal(HOST, agent_cli=True):
        assert (await rpc_error(state, method, ssh_directory=target))["code"] == "access_denied"
    with extension_service_context():
        assert (await rpc_error(state, method, ssh_directory=target))["code"] == "access_denied"
    with bound_principal(HOST):
        assert (await rpc_error(state, method))["code"] == "invalid_request"
        untrusted = {**target, "platform": "linux"}
        assert (await rpc_error(state, method, ssh_directory=untrusted))[
            "code"
        ] == "invalid_request"
        assert not calls
        assert await rpc_result(state, method, ssh_directory=target) == {
            "ssh_directory": checked.to_dict()
        }
    assert calls == [SshDirectory.from_dict(target)]


@pytest.mark.asyncio
async def test_only_an_operator_removes_an_offline_computer(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.event_bus = ServerEventBus()
    registry = ComputerRegistry()
    state.runtime.computers = registry
    connection = await registry.connect(hello(), actor="host")
    unsubscribe = _register_computer_change_bridge(state)

    refused = await rpc_error(state, "computers.remove", id=connection.info.id)
    assert refused["code"] == "access_denied"
    with bound_principal(HOST):
        online = await rpc_error(state, "computers.remove", id=connection.info.id)
        assert online["code"] == "computer_online"
        registry.disconnect(connection)
        assert await rpc_result(state, "computers.remove", id=connection.info.id) == {
            "removed": connection.info.id
        }
    listed = await rpc_result(state, "computers.list")
    assert [item["id"] for item in listed["computers"]] == ["server"]
    assert [event["payload"] for event in state.event_bus.events] == [
        {"kind": "computers"},
        {"kind": "computers"},
    ]
    unsubscribe()
    registry.close()


@pytest.mark.asyncio
async def test_cancelled_remove_publishes_the_completed_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.event_bus = ServerEventBus()
    registry = ComputerRegistry(tmp_path)
    state.runtime.computers = registry
    connection = await registry.connect(hello(), actor="host")
    registry.disconnect(connection)
    unsubscribe = _register_computer_change_bridge(state)
    assert registry._store is not None
    forget = registry._store.forget
    loop = asyncio.get_running_loop()
    started = loop.create_future()
    release = threading.Event()

    def delayed_forget(computer_id: str) -> None:
        loop.call_soon_threadsafe(started.set_result, None)
        assert release.wait(5)
        forget(computer_id)

    monkeypatch.setattr(registry._store, "forget", delayed_forget)

    async def remove() -> None:
        with bound_principal(HOST):
            await rpc_result(state, "computers.remove", id=connection.info.id)

    task = asyncio.create_task(remove())
    try:
        await asyncio.wait_for(started, 2)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    listed = await rpc_result(state, "computers.list")
    assert [item["id"] for item in listed["computers"]] == ["server"]
    assert [event["payload"] for event in state.event_bus.events] == [{"kind": "computers"}]
    unsubscribe()
    registry.close()
