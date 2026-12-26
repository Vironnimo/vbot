"""MCP: connection management keeps Tools and runners consistent while connections change."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sqlite3
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

import resources.extensions.mcp
from core.database import write_bootstrap_marker
from core.extensions import ExtensionRegistrationIdentity
from core.extensions.databases import ExtensionDatabases
from core.extensions.extensions import ExtensionAPI, ExtensionDeclarations
from core.storage import SettingsConflictError
from core.tools.availability import ToolAccess
from core.tools.tools import ToolRegistry, tool_success
from resources.extensions.mcp._connectors import load_connectors
from resources.extensions.mcp._management import register_management
from resources.extensions.mcp._recovery import configuration_hash
from resources.extensions.mcp._recovery_storage import TASK_SCHEMA
from resources.extensions.mcp.client import ConnectionRunner
from resources.extensions.mcp.config import validate_connection
from resources.extensions.mcp.extension import remote_tool_name
from tests.resources.extensions.mcp.mcp_test_support import (
    context,
    dispatch,
    model_text,
    start_service,
)

_NO_TOOLS = "No tools reported yet; search lists them."
_CONNECTION = {"id": "example", "transport": "stdio", "command": "unused"}
_CATALOG = {
    "server_info": {"name": "blender-mcp", "title": "Blender"},
    "instructions": "\n  Work with Blender scenes.  \r\nDetails for individual tools.",
    "tools": [
        {"name": "get_scene_info", "inputSchema": {"type": "object"}},
        {"name": "execute_blender_code", "inputSchema": {"type": "object"}},
    ],
}


def _tool_names(registry) -> list[str]:
    return [tool.name for tool in registry.list_tools()]


async def _ready_tool_names(registry) -> list[str]:
    return [tool.name for tool in await registry.list_ready_tools()]


def _description(registry) -> str:
    return str(registry.get("mcp_example").description)


def _tools(registry) -> str:
    """What the connection Tool's ``target`` lists after its fixed text."""
    target = registry.get("mcp_example").parameters["properties"]["target"]["description"]
    return str(target).split("Required for call. ", 1)[1]


_DISABLED = (
    "Error (tool_not_ready): The MCP connection example is disabled, so nothing was run. "
    "Tell the user to enable it in Settings -> Integrations -> Extensions -> MCP connections "
    "if it is needed.\nretryable: false"
)
_REMOVED = (
    "Error (tool_not_ready): The MCP connection example was removed, so nothing was run. "
    "Tell the user if it is needed.\nretryable: false"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["disable", "remove"])
async def test_stopping_a_connection_that_ignores_cancellation_still_retires_its_tools(
    host, monkeypatch, caplog, operation
):
    service, registry = await start_service(host)
    service.connections["example"] = validate_connection(
        {"id": "example", "transport": "stdio", "command": "python"}
    )
    runner = service._runner(service.connections["example"])
    runner.state = "connected"
    runner.catalog = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    service._publish(runner, runner.catalog)
    names = ["mcp_example", remote_tool_name("example", "echo")]
    assert set(names) <= set(await _ready_tool_names(registry))
    # A transient disconnect leaves known Tools callable. They reconnect on demand.
    runner.state = "failed"
    assert names[1] in await _ready_tool_names(registry)
    runner.state = "connected"
    release = asyncio.Event()

    async def stuck() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    runner._task = asyncio.create_task(stuck())
    await asyncio.sleep(0)  # enter the loop so cancellation is actually ignored
    monkeypatch.setattr("resources.extensions.mcp.client.CONNECTION_CLOSE_TIMEOUT_SECONDS", 0.05)
    close = runner.close

    async def inspect_before_close():
        if operation == "remove":
            # Removal has committed, but the Tools stay registered until close ends.
            assert "example" not in service.connections
            assert not set(names) & set(await _ready_tool_names(registry))
            for name in names:
                result = await registry.dispatch(
                    replace(context(host), tool_name=name), {}, allowed_tools=names
                )
                assert model_text(result) == _REMOVED
        await close()

    monkeypatch.setattr(runner, "close", inspect_before_close)

    try:
        with caplog.at_level(logging.WARNING, logger="vbot.extensions.mcp"):
            stopping = asyncio.create_task(service.management.manage(operation, {"id": "example"}))
            done, _ = await asyncio.wait({stopping}, timeout=5)
            assert done, "stopping must not wait forever on a connection ignoring cancellation"
            await stopping

        # The Agent no longer sees the connection's Tools; naming one says why.
        assert not set(names) & set(await _ready_tool_names(registry))
        if operation == "disable":
            for name in names:
                result = await registry.dispatch(
                    replace(context(host), tool_name=name), {}, allowed_tools=names
                )
                assert model_text(result) == _DISABLED
        else:
            assert not set(names) & set(_tool_names(registry))
        assert runner.state == "disconnected"
        assert "did not stop within" in caplog.text
    finally:
        release.set()
        await runner._task
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["remove", "shutdown"])
async def test_cleanup_failure_still_retires_the_connection(host, monkeypatch, operation):
    service, registry = await start_service(host)
    config = service.connections["example"] = validate_connection(_CONNECTION)
    runner = service._runner(config)
    runner.state = "connected"
    assert service.background is not None

    async def unavailable(*args):
        raise OSError("background storage unavailable")

    if operation == "remove":
        monkeypatch.setattr(service.background, "stop_connection", unavailable)
        with pytest.raises(OSError, match="background storage unavailable"):
            await service.management.manage("remove", {"id": "example"})
        assert not service._runner_locks
        assert "mcp_example" not in _tool_names(registry)
        await service.close()
    else:
        monkeypatch.setattr(service.background, "close", unavailable)
        with pytest.raises(OSError, match="background storage unavailable"):
            await service.close()
        assert service.recovery is not None and service.recovery._closed
    assert not service.runners
    assert runner.state == "disconnected"


@pytest.mark.asyncio
async def test_recreating_after_a_failed_recovery_purge_cannot_restore_old_work(host, monkeypatch):
    service, registry = await start_service(host)
    service.connections["example"] = validate_connection(_CONNECTION)
    runner = service._runner(service.connections["example"])
    runner.state = "connected"
    runner.catalog = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    service._publish(runner, runner.catalog)
    names = {"mcp_example", remote_tool_name("example", "echo")}
    assert names <= set(_tool_names(registry))

    assert service.recovery is not None
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    database.executescript(TASK_SCHEMA)
    database.execute(
        "INSERT INTO protected_tasks(receipt_id,connection_id,configuration_hash,arguments_json)"
        " VALUES (?,?,?,?)",
        ("old-receipt", runner.id, configuration_hash(runner.config), "{}"),
    )
    database.commit()
    writable = False
    recovered = []

    async def write(callback):
        if not writable:
            raise OSError("recovery storage unavailable")
        with database:
            return callback(database)

    async def read(callback):
        return callback(database)

    async def recover(_runner, row):
        recovered.append(row["receipt_id"])

    monkeypatch.setattr(
        service.recovery, "database", SimpleNamespace(write_async=write, read_async=read)
    )
    monkeypatch.setattr(service.recovery, "_recover", recover)
    monkeypatch.setattr(ConnectionRunner, "start", lambda self: None)
    try:
        with pytest.raises(OSError, match="recovery storage unavailable"):
            await service.management.manage("remove", {"id": "example"})
        assert runner.state == "disconnected"
        assert not names.intersection(_tool_names(registry))

        assert service.store is not None
        with pytest.raises(OSError, match="recovery storage unavailable"):
            await service.management.manage("save", {"connection": _CONNECTION})
        assert "example" not in service.connections
        assert "example" not in service.store.load()
        assert database.execute("SELECT COUNT(*) FROM protected_tasks").fetchone()[0] == 1

        writable = True
        await service.management.manage("save", {"connection": _CONNECTION})
        await asyncio.gather(*tuple(service.recovery._workers.values()))
        assert not recovered
        assert service.runners["example"] is not runner
        assert names.intersection(_tool_names(registry)) == {"mcp_example"}
        assert database.execute("SELECT COUNT(*) FROM protected_tasks").fetchone()[0] == 0
    finally:
        await service.close()
        database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["create", "edit", "remove"])
async def test_save_compares_its_base_atomically_before_any_change(host, monkeypatch, change):
    service, registry = await start_service(host)
    register_management(service.api, service.management.manage)
    invoke = service.api.operations.invoke
    original = {**_CONNECTION, "enabled": False}
    base = None
    if change != "create":
        await invoke("save", {"connection": original})
        # Defaults omitted from a caller's baseline normalize like the saved record.
        base = original
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    save = service.store.save
    writes = 0

    def held_save(records):
        nonlocal writes
        writes += 1
        save(records)
        if writes == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)

    monkeypatch.setattr(service.store, "save", held_save)
    winner = {**original, "description": "first"}
    losing = {**original, "description": "second"}
    first = asyncio.create_task(
        invoke("remove", {"id": "example"})
        if change == "remove"
        else invoke("save", {"connection": winner, "base": base})
    )
    second = None
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            second = asyncio.create_task(invoke("save", {"connection": losing, "base": base}))
            await asyncio.sleep(0)
            assert not second.done()
            release.set()
            await first
            with pytest.raises(SettingsConflictError):
                await second
        assert writes == 1
        if change == "remove":
            assert "example" not in service.connections
            assert "mcp_example" not in _tool_names(registry)
        else:
            assert service.connections["example"] == validate_connection(winner)
            assert service.runners["example"].config == validate_connection(winner)
        assert service.store.load() == service.connections
        # Existing callers that omit base retain explicit create-or-replace behavior.
        result = await invoke("save", {"connection": losing})
        assert result["configuration"] == validate_connection(losing)
        assert writes == 2
    finally:
        release.set()
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
async def test_save_refuses_plaintext_credentials_without_changing_the_connection(host):
    service, _registry = await start_service(host)
    register_management(service.api, service.management.manage)
    invoke = service.api.operations.invoke
    original = {**_CONNECTION, "enabled": False, "environment": {"LOG_LEVEL": "info"}}
    try:
        await invoke("save", {"connection": original, "base": None})
        persisted = service.store.path.read_bytes()
        runner = service.runners["example"]
        for name, value in (
            ("ACCESS_TOKEN", "test-owned-value"),
            ("OPTION", "sk-TestOnly1234567890123456"),
        ):
            with pytest.raises(ValueError, match="credential_environment") as refused:
                await invoke("save", {"connection": {**original, "environment": {name: value}}})
            assert value not in str(refused.value)
        assert service.store.path.read_bytes() == persisted
        assert service.runners["example"] is runner
        assert (await invoke("status", {"id": "example"}))["configuration"] == (
            validate_connection(original)
        )
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["connect", "tool"])
async def test_save_serializes_runner_access_until_replacement_is_ready(host, monkeypatch, access):
    service, registry = await start_service(host)
    started_commands = []

    def start(runner):
        started_commands.append((runner.id, runner.config["command"]))
        runner.state = "connected"

    async def browse(runner, context, arguments):
        return tool_success({"command": runner.config["command"]})

    monkeypatch.setattr(ConnectionRunner, "start", start)
    monkeypatch.setattr(service, "_browse", browse)
    connection = {"id": "example", "transport": "stdio", "command": "old-command"}
    await service.management.manage("save", {"connection": connection})
    await service.management.manage(
        "save", {"connection": {**connection, "id": "other", "command": "other-command"}}
    )
    closing = asyncio.Event()
    release = asyncio.Event()

    async def close():
        closing.set()
        await release.wait()

    monkeypatch.setattr(service.runners["example"], "close", close)
    replacement = {**connection, "command": "new-command"}
    saving = asyncio.create_task(service.management.manage("save", {"connection": replacement}))
    accessing = None
    try:
        await asyncio.wait_for(closing.wait(), 1)
        entered = asyncio.Event()
        connection_lock = service._connection_lock

        def observed_lock(identifier):
            if identifier == "example":
                entered.set()
            return connection_lock(identifier)

        monkeypatch.setattr(service, "_connection_lock", observed_lock)

        async def concurrent_access():
            if access == "connect":
                return await service.management.manage("connect", {"id": "example"})
            return await dispatch(registry, host, {"action": "search"})

        accessing = asyncio.create_task(concurrent_access())
        await asyncio.wait_for(entered.wait(), 1)
        assert not accessing.done()
        other = await asyncio.wait_for(service.management.manage("connect", {"id": "other"}), 1)
        assert other["configuration"]["command"] == "other-command"
        # Saving another connection does not wait for this one to close.
        changed = {**connection, "id": "other", "command": "changed-command"}
        other = await asyncio.wait_for(
            service.management.manage("save", {"connection": changed}), 1
        )
        assert other["configuration"]["command"] == "changed-command"
        release.set()
        _, result = await asyncio.wait_for(asyncio.gather(saving, accessing), 1)
        assert service.store.load()["other"]["command"] == "changed-command"
        assert service.store.load()["example"]["command"] == "new-command"
        assert service.connections["example"]["command"] == "new-command"
        assert service.runners["example"].config["command"] == "new-command"
        example_commands = [
            command for identifier, command in started_commands if identifier == "example"
        ]
        assert example_commands[0] == "old-command"
        assert set(example_commands[1:]) == {"new-command"}
        assert "mcp_example" in _tool_names(registry)
        if access == "tool":
            assert result["data"] == {"command": "new-command"}
    finally:
        release.set()
        tasks = [saving, *([accessing] if accessing is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "disable", "remove"])
@pytest.mark.parametrize("shutdown", [False, True])
async def test_admitted_connection_changes_settle_before_cancellation_and_shutdown(
    host, monkeypatch, operation, shutdown
):
    service, registry = await start_service(host)
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    await service.management.manage("save", {"connection": _CONNECTION})
    original_runner = service.runners["example"]
    original_runner.state = "connected"
    original_runner.catalog = _CATALOG
    service._publish(original_runner, _CATALOG)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    save = service.store.save

    def held_save(records):
        save(records)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)

    monkeypatch.setattr(service.store, "save", held_save)
    arguments = (
        {"connection": {**_CONNECTION, "command": "replacement"}}
        if operation == "save"
        else {"id": "example"}
    )
    changing = asyncio.create_task(service.management.manage(operation, arguments))
    closing = None
    waiting = None
    try:
        await entered.wait()
        # A request still waiting for this connection can be cancelled without
        # changing its configuration later.
        waiting = asyncio.create_task(
            service.management.manage(
                "save", {"connection": {**_CONNECTION, "command": "cancelled"}}
            )
        )
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        changing.cancel()
        await asyncio.sleep(0)
        changing.cancel()
        assert not changing.done()
        if shutdown:
            closing = asyncio.create_task(service.close())
            await asyncio.sleep(0)
            assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await changing
        if closing is not None:
            await closing
        saved = service.store.load()
        assert saved == service.connections
        assert original_runner.state == "disconnected"
        if operation == "remove":
            assert "example" not in saved
        elif operation == "save":
            assert saved["example"]["command"] == "replacement"
        else:
            assert saved["example"]["enabled"] is False
        if shutdown:
            assert service.runners == {}
        elif operation == "remove":
            assert "mcp_example" not in _tool_names(registry)
        else:
            assert service.runners["example"] is not original_runner
            if operation == "disable":
                assert not await _ready_tool_names(registry)
    finally:
        release.set()
        await asyncio.gather(changing, *([waiting] if waiting else []), return_exceptions=True)
        if closing is not None:
            await closing
        await service.close()


@pytest.mark.asyncio
async def test_description_only_save_republishes_without_reconnecting(host, monkeypatch):
    started = []
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: started.append(runner))
    service, registry = await start_service(host)
    try:
        await service.management.manage("save", {"connection": _CONNECTION})
        runner = service.runners["example"]
        runner.catalog = dict(_CATALOG)
        service._publish(runner, runner.catalog)
        described = {**_CONNECTION, "description": "  Studio Blender.  "}

        await service.management.manage("save", {"connection": described})

        assert service.runners["example"] is runner
        assert started == [runner]
        assert service.store.load()["example"]["description"] == "Studio Blender."
        assert _description(registry).startswith("MCP connection example: Studio Blender. ")
        assert registry.get("mcp_example").summary == "Studio Blender."
        assert _tools(registry) == "Tools: get_scene_info, execute_blender_code"
        assert registry.get(remote_tool_name("example", "get_scene_info")) is not None

        # Changing a timeout replaces the runner but keeps the same server's catalog.
        await service.management.manage("save", {"connection": {**_CONNECTION, "timeout": 15}})

        assert service.runners["example"] is not runner
        assert _description(registry).startswith("MCP connection example: Blender. ")
        assert registry.get("mcp_example").summary == (
            'External server description: "Work with Blender scenes."'
        )
        assert _tools(registry) == "Tools: get_scene_info, execute_blender_code"
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["command", "args", "cwd", "url"])
async def test_changing_server_discards_the_previous_catalog(host, monkeypatch, field):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    config = _CONNECTION
    if field == "url":
        config = {"id": "example", "transport": "http", "url": "https://one.test/mcp"}
    replacements = {
        "command": "different",
        "args": ["other.py"],
        "cwd": str(host.data_dir),
        "url": "https://two.test/mcp",
    }
    service, registry = await start_service(host)
    try:
        await service.management.manage("save", {"connection": config})
        service._publish(service.runners["example"], _CATALOG)
        await service.management.manage(
            "save", {"connection": {**config, field: replacements[field]}}
        )

        assert _description(registry).startswith("MCP connection example. ")
        assert registry.get("mcp_example").summary == "mcp_example"
        assert _tools(registry) == _NO_TOOLS
        assert _tool_names(registry) == ["mcp_example"]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_catalog_summary_survives_restarts_and_leaves_with_the_connection(host, monkeypatch):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    write_bootstrap_marker(host.data_dir)
    databases = ExtensionDatabases(host.data_dir)
    owners = []

    async def restart():
        owner = ExtensionRegistrationIdentity("mcp", f"registration-{len(owners)}")
        owners.append(owner)
        return await start_service(replace(host, open_database=databases.opener(owner)))

    async def stop(service):
        await service.close()
        await databases.release(owners[-1])

    remote = {"id": "example", "transport": "auto", "url": "https://example.test/mcp"}
    try:
        service, registry = await restart()
        await service.management.manage("save", {"connection": remote})
        assert _tools(registry) == _NO_TOOLS
        written = asyncio.Event()
        write = service.catalogs._write

        async def write_before_cleanup(connection):
            await write(connection)
            written.set()

        monkeypatch.setattr(service.catalogs, "_write", write_before_cleanup)
        service.runners["example"].active_transport = "sse"
        service._publish(service.runners["example"], _CATALOG)
        known = _tools(registry)
        assert known == "Tools: get_scene_info, execute_blender_code"
        # Resume before the completed write's discard callback. Closing must
        # remove settled Tasks itself instead of starving that callback.
        await written.wait()
        await service.catalogs.close()
        await stop(service)

        service, registry = await restart()
        assert _tools(registry) == known
        assert registry.get("mcp_example").summary == (
            'External server description: "Work with Blender scenes."'
        )
        # The known actions stay callable before the server has answered.
        runner = service.runners["example"]
        action = remote_tool_name("example", "get_scene_info")
        assert action in _tool_names(registry)
        assert runner.catalog["tools"] == _CATALOG["tools"]
        assert runner.active_transport == "sse"
        rows = await service.catalogs._database.read_async(
            lambda connection: connection.execute(
                "SELECT sealed_catalog FROM connection_catalogs"
            ).fetchall()
        )
        assert rows[0][0] and "Details for individual tools" not in rows[0][0]
        await service.management.manage(
            "save", {"connection": {**remote, "url": "https://other.test/mcp"}}
        )
        assert service.runners["example"].active_transport == "http"
        assert _tools(registry) == _NO_TOOLS
        assert _tool_names(registry) == ["mcp_example"]
        assert registry.get("mcp_example").summary == "mcp_example"
        service._publish(service.runners["example"], _CATALOG)
        await service.management.manage("remove", {"id": "example"})
        await stop(service)

        service, registry = await restart()
        await service.management.manage(
            "save", {"connection": {**remote, "url": "https://other.test/mcp"}}
        )
        assert _tools(registry) == _NO_TOOLS
        assert registry.get("mcp_example").summary == "mcp_example"
        await stop(service)
    finally:
        databases.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "referencing",
    [
        {**_CONNECTION, "credential_environment": {"TOKEN": "EXAMPLE_TOKEN"}},
        {
            "id": "example",
            "transport": "http",
            "url": "https://mcp.example.com/mcp",
            "oauth": True,
            "oauth_client_id": "vbot",
            "oauth_client_secret": "EXAMPLE_TOKEN",
        },
    ],
    ids=["environment", "oauth-client-secret"],
)
async def test_setting_a_credential_logs_its_variable_name_but_never_its_value(
    host, monkeypatch, caplog, referencing
):
    started = []
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: started.append(runner))
    service, _registry = await start_service(host)
    try:
        await service.management.manage("save", {"connection": referencing})
        status = await service.management.manage("status", {"id": "example"})
        assert status["missing_credentials"] == ["EXAMPLE_TOKEN"]
        started.clear()

        with caplog.at_level(logging.INFO):
            result = await service.management.manage(
                "credential",
                {"id": "example", "key": "EXAMPLE_TOKEN", "value": "secret-sentinel"},
            )

        assert result["set"] is True
        assert (await service.management.manage("status", {"id": "example"}))[
            "missing_credentials"
        ] == []
        assert started == [service.runners["example"]]
        started.clear()
        await service.management.manage(
            "credential", {"id": "example", "key": "EXAMPLE_TOKEN", "value": ""}
        )
        await service.management.manage("disable", {"id": "example"})
        await service.management.manage(
            "credential", {"id": "example", "key": "EXAMPLE_TOKEN", "value": "secret-sentinel"}
        )
        assert not started
        assert "EXAMPLE_TOKEN" in caplog.text
        assert "secret-sentinel" not in caplog.text
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_reconnect_restarts_an_enabled_connection_and_refuses_a_disabled_one(
    host, monkeypatch, caplog
):
    started: list[ConnectionRunner] = []
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: started.append(runner))
    service, registry = await start_service(host)
    try:
        await service.management.manage("save", {"connection": _CONNECTION})
        first = service.runners["example"]
        first.catalog = dict(_CATALOG)
        service._publish(first, first.catalog)
        remote = remote_tool_name("example", "get_scene_info")

        with caplog.at_level(logging.INFO):
            await service.management.manage("reconnect", {"id": "example"})

        # A new client, and for a local server a new process, replaces the old one.
        assert started == [first, service.runners["example"]]
        assert service.runners["example"] is not first
        assert "MCP connection restarted (connection=example)" in caplog.text
        # The old catalog stays callable. Dispatch waits for the new handshake.
        assert registry.get(remote) is not None
        assert remote in await _ready_tool_names(registry)

        # Log a live disconnect once, even though closing resets the old state.
        service.runners["example"].state = "connected"
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="test.mcp"):
            for _ in range(2):
                await service.management.manage("disconnect", {"id": "example"})
        assert len([record for record in caplog.records if record.name == "test.mcp"]) == 1
        assert service.runners["example"].state == "disconnected"
        assert remote in await _ready_tool_names(registry)

        await service.management.manage("save", {"connection": {**_CONNECTION, "enabled": False}})
        with pytest.raises(ValueError, match="disabled"):
            await service.management.manage("reconnect", {"id": "example"})
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_management_jobs_retain_the_newest_completion_even_after_a_burst(
    context_service, monkeypatch
):
    service, *_ = context_service
    jobs = service.jobs
    monkeypatch.setattr("resources.extensions.mcp._management.MAX_FINISHED_JOBS", 1)
    release = asyncio.Event()

    async def finish(*, slow=False):
        if slow:
            await release.wait()
        return {}

    first = jobs.start(finish(slow=True))["job_id"]
    second = jobs.start(finish())["job_id"]
    third = jobs.start(finish())["job_id"]
    # An admitted waiter still receives its result when several jobs finish together.
    assert (await jobs.wait(second))["state"] == "completed"
    assert (await jobs.wait(third))["state"] == "completed"
    with pytest.raises(ValueError):
        jobs.status(second)
    assert jobs.status(first)["state"] == "running"

    release.set()
    await jobs.wait(first)
    with pytest.raises(ValueError):
        jobs.status(third)
    assert jobs.status(first)["state"] == "completed"


@pytest.mark.asyncio
async def test_connection_and_job_changes_reach_accessors_in_revision_order(host, monkeypatch):
    changes: list[tuple[str, list[str], int]] = []
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    service, _registry = await start_service(
        replace(host, publish_change=lambda *change: changes.append(change))
    )
    try:
        await service.management.manage("save", {"connection": _CONNECTION})
        runner = service.runners["example"]

        async def invoke(operation, arguments, invocation_context=None):
            return {"tools": []} if operation == "catalog" else {}

        monkeypatch.setattr(runner, "invoke", invoke)
        runner.state = "connected"
        runner.state = "connected"
        job = await service.management.manage("test", {"id": "example"})
        assert (await service.jobs.wait(job["job_id"]))["state"] == "completed"
    finally:
        await service.close()
    closed = len(changes)
    runner.state = "failed"

    # A saved connection, a new state (not a repeated one) and a finished job each
    # tell accessors what to read again; a closed service publishes nothing.
    assert [(resource, ids) for resource, ids, _revision in changes] == [
        ("connections", ["example"]),
        ("connections", ["example"]),
        ("jobs", [job["job_id"]]),
    ]
    assert [revision for *_change, revision in changes] == [1, 2, 3]
    assert len(changes) == closed


def _entry(identifier: str, **fields) -> dict:
    return {
        "id": identifier,
        "name": identifier.title(),
        "description": f"test-owned {identifier} service",
        "category": "development",
        "url": f"https://{identifier}.example.com/mcp",
        "auth": "oauth",
        **fields,
    }


def test_the_shipped_catalog_loads_completely_and_a_broken_entry_is_left_out(tmp_path):
    shipped = load_connectors()
    assert shipped.issues == ()
    assert shipped.entries

    path = tmp_path / "catalog.json"
    broken = [
        _entry("plain", url="http://plain.example.com/mcp"),
        _entry("twice"),
        _entry("twice"),
        _entry("lines", description="first\nsecond"),
        {**_entry("extra"), "unknown": True},
        # A redirect host belongs to an OAuth sign-in.
        _entry("local", auth="none", redirect_host="localhost"),
    ]
    path.write_text(json.dumps({"entries": [_entry("docs", auth="none"), *broken]}))
    catalog = load_connectors(path)

    assert [entry["id"] for entry in catalog.entries] == ["docs"]
    assert [(issue["entry"], issue["code"]) for issue in catalog.issues] == [
        ("plain", "invalid_entry"),
        ("twice", "duplicate_id"),
        ("twice", "duplicate_id"),
        ("lines", "invalid_entry"),
        ("extra", "invalid_entry"),
        ("local", "invalid_entry"),
    ]
    path.write_text("[]")
    assert load_connectors(path).issues[0]["code"] == "invalid_catalog"


@pytest.mark.asyncio
async def test_server_search_separates_local_and_public_matches_without_installing(
    context_service, monkeypatch
):
    from resources.extensions.mcp._connectors import ConnectorCatalog

    service, registry, runner, calls = context_service
    register_management(service.api, service.management.manage)
    manage = service.api.operations.invoke
    monkeypatch.setattr(
        "resources.extensions.mcp._management.load_connectors",
        lambda: ConnectorCatalog((_entry("example"), _entry("other"))),
    )
    requests = []
    cursor = "io.example/one:1+2"

    def respond(request: httpx2.Request):
        requests.append(request)
        server = {
            "name": "io.example/one",
            "version": "1",
            "description": "Editor integration",
            "repository": {"url": "https://example.org/project"},
            "packages": [
                {
                    "registryType": "npm",
                    "identifier": "editor",
                    "transport": {"type": "stdio"},
                    "runtimeArguments": [{"value": "untrusted"}],
                }
            ],
            "remotes": [{"type": "streamable-http", "url": "https://example.org/mcp"}],
        }
        return httpx2.Response(
            200,
            json={
                "servers": [{"server": server}, {"server": None}],
                "metadata": {"nextCursor": cursor},
            },
        )

    monkeypatch.setattr(
        "resources.extensions.mcp._network.guarded_transport",
        lambda url: httpx2.MockTransport(respond),
    )
    before = registry.revision
    result = await manage("search", {"query": " Example "})
    assert result["connections"] == [{"id": "example", "enabled": True}]
    assert [entry["id"] for entry in result["catalog"]] == ["example"]
    page = result["registry"]
    assert page["next_cursor"] == cursor and page["omitted"] == 1
    [item] = page["servers"]
    assert item["name"] == "io.example/one"
    assert item["repository"]["url"] == "https://example.org/project"
    assert item["packages"] == [
        {"registryType": "npm", "identifier": "editor", "transport": "stdio"}
    ]
    assert item["remotes"][0]["type"] == "streamable-http"
    assert len(requests) == 1
    assert requests[0].url.host == "registry.modelcontextprotocol.io"
    assert dict(requests[0].url.params) == {"search": "Example", "version": "latest", "limit": "10"}
    following = await manage("search", {"query": "Example", "cursor": cursor})
    assert requests[1].url.params["cursor"] == cursor
    assert "error" in following["registry"]  # A repeated cursor cannot make the Agent loop.
    assert registry.revision == before and service.runners == {"example": runner} and not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "timeout", "invalid", "oversized"])
async def test_public_search_failure_keeps_saved_matches_without_claiming_a_miss(
    context_service, monkeypatch, failure
):
    service, _, _, _ = context_service

    def fail(request):
        if failure == "http":
            return httpx2.Response(429)
        if failure == "timeout":
            raise httpx2.ReadTimeout("timed out")
        if failure == "oversized":
            monkeypatch.setattr("resources.extensions.mcp._server_search._MAX_RESPONSE_BYTES", 5)
            return httpx2.Response(200, json={"metadata": {}, "servers": []})
        return httpx2.Response(200, content=b"not JSON")

    monkeypatch.setattr(
        "resources.extensions.mcp._network.guarded_transport",
        lambda url: httpx2.MockTransport(fail),
    )
    result = await service.management.manage("search", {"query": "example"})
    assert result["connections"][0]["id"] == "example"
    assert result["registry"]["error"] and "servers" not in result["registry"]


@pytest.mark.asyncio
async def test_adding_from_the_catalog_creates_a_connection_and_never_replaces_one(
    host, monkeypatch, tmp_path
):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    # A rejected record keeps its id: adding never overwrites it either.
    (host.state_dir / "connections.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "connections": [{"id": "docs_2", "transport": "http", "url": "ftp://x"}],
            }
        )
    )
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(
            {
                "entries": [
                    _entry("docs", auth="none"),
                    _entry(
                        "tracker",
                        read_only_url="https://tracker.example.com/mcp/readonly",
                        redirect_host="localhost",
                    ),
                ]
            }
        )
    )
    from unittest.mock import Mock

    load = Mock(side_effect=lambda: load_connectors(path))
    monkeypatch.setattr("resources.extensions.mcp._management.load_connectors", load)
    service, _registry = await start_service(host)
    load.assert_not_called()
    mine = {"id": "docs", "transport": "http", "url": "https://docs.example.com/mcp/"}
    try:
        await service.management.manage("save", {"connection": mine})

        added = await service.management.manage("add_from_catalog", {"entry": "docs"})
        read_only = await service.management.manage(
            "add_from_catalog", {"entry": "tracker", "read_only": True}
        )

        # The first free id; the saved connection under the entry's id is untouched.
        assert added["configuration"] == {
            "id": "docs_3",
            "transport": "http",
            "url": "https://docs.example.com/mcp",
            "description": "test-owned docs service",
            "enabled": True,
            "timeout": 120,
            "sampling": "off",
            "roots": "off",
        }
        assert added["pending_requests"] == []
        assert service.connections["docs"] == validate_connection(mine)
        assert read_only["configuration"]["url"] == "https://tracker.example.com/mcp/readonly"
        assert read_only["configuration"]["oauth"] is True
        load.assert_called_once_with()
        assert read_only["configuration"]["oauth_redirect_host"] == "localhost"
        assert read_only["oauth"]["signed_in"] is False
        listing = {
            entry["id"]: entry["connections"]
            for entry in (await service.management.manage("catalog", {}))["entries"]
        }
        # A trailing slash still names the same server.
        assert listing == {"docs": ["docs", "docs_3"], "tracker": ["tracker"]}

        with pytest.raises(ValueError, match="No MCP catalog entry is named missing"):
            await service.management.manage("add_from_catalog", {"entry": "missing"})
        with pytest.raises(ValueError, match="has no read-only variant"):
            await service.management.manage(
                "add_from_catalog", {"entry": "docs", "read_only": True}
            )
        assert sorted(service.connections) == ["docs", "docs_3", "tracker"]
    finally:
        await service.close()


# The Extension's modules that import the MCP SDK or its HTTP stack.
_PROTOCOL_MODULES = ("client", "_tasks", "_oauth", "_events", "_callbacks", "_network")


@pytest.mark.asyncio
async def test_the_protocol_client_loads_only_once_a_connection_exists(host):
    # A fresh copy of the Extension's package, so modules other tests loaded do not count.
    package = "mcp_lazy_load_probe"
    root = Path(resources.extensions.mcp.__file__).parent
    spec = importlib.util.spec_from_file_location(
        package, root / "__init__.py", submodule_search_locations=[str(root)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package] = module

    def loaded() -> list[str]:
        return [name for name in _PROTOCOL_MODULES if f"{package}.{name}" in sys.modules]

    try:
        spec.loader.exec_module(module)
        assert loaded() == []
        api = ExtensionAPI(
            "mcp", ExtensionDeclarations(), config={}, logger=logging.getLogger("test.mcp")
        )
        api.operations.bind(ToolRegistry())
        service = module.extension.MCPService(api)
        await service.start(host)
        try:
            assert loaded() == []
            await service.management.manage(
                "save", {"connection": {**_CONNECTION, "enabled": False}}
            )
            assert "client" in loaded()
            assert service.runners["example"].state == "disconnected"
        finally:
            await service.close()
    finally:
        for name in [name for name in sys.modules if name.split(".")[0] == package]:
            del sys.modules[name]


@pytest.mark.asyncio
async def test_inspect_pages_the_selected_category_and_limits_cli_previews(context_service):
    service, _, runner, calls = context_service
    register_management(service.api, service.management.manage)
    manage = service.api.operations.invoke
    runner.catalog.update(
        resources=[{"name": f"Item {i:02}", "uri": f"test://assets/{i}"} for i in range(11)]
        + [{"name": "Other", "uri": "test://other"}],
        resource_templates=[{"name": "Template", "uriTemplate": "test://items/{name}"}],
        prompts=[{"name": "workflow"}],
    )
    preview = await manage("inspect", {"id": "example"})
    assert preview["total"] == len(preview["tools"]) == 1
    assert len(preview["resources"]) == 10
    assert preview["prompts"] == [{"name": "workflow"}]

    request = {"id": "example", "kind": "resource", "query": "test://assets"}
    first = await manage("inspect", request)
    assert first["total"] == 11 and first["next_offset"] == 10
    assert first["resources"] == runner.catalog["resources"][:10]
    assert first["tools"] == first["prompts"] == first["resource_templates"] == []
    last = await manage("inspect", {**request, "offset": first["next_offset"]})
    assert last["resources"] == [runner.catalog["resources"][10]]
    assert last["previous_offset"] == 0 and last["next_offset"] is None
    assert not calls


@pytest.mark.asyncio
async def test_inspect_shows_the_selected_agents_policy_and_only_explicit_reads_contact_the_server(
    context_service, host
):
    service, _, runner, calls = context_service
    register_management(service.api, service.management.manage)
    manage = service.api.operations.invoke
    runner.catalog.update(
        resources=[{"name": "Scene", "uri": "test://scene", "mimeType": "text/plain"}],
        resource_templates=[{"name": "Object", "uriTemplate": "test://items/{name}"}],
        prompts=[{"name": "workflow", "arguments": [{"name": "subject", "required": True}]}],
    )
    service._publish(runner, runner.catalog)
    request = {"id": "example", "agent": "alice@studio"}
    agent = host.resolve_agent("studio", "alice")
    agent.tool_access = ToolAccess(denied=(remote_tool_name("example", "inspect"),))
    catalog = await manage("inspect", request)
    assert catalog["agent_access"] == {"agent": "alice@studio", "allowed": True}
    assert catalog["tools"][0]["allowed"] is False
    assert catalog["tools"][0]["inputSchema"]["required"] == ["value"]
    for key in ("resources", "resource_templates", "prompts"):
        assert catalog[key] == [{**runner.catalog[key][0], "allowed": True}]
    assert not calls

    check = await manage("test", {"id": "example"})
    result = await service.jobs.wait(check["job_id"])
    assert result["result"]["application_tools_tested"] is False
    assert calls == [("catalog", {}), ("ping", {})]

    async def run(operation, arguments):
        task = await manage("invoke", {**request, "operation": operation, "arguments": arguments})
        return await service.jobs.wait(task["job_id"])

    for operation, arguments in (
        ("resources/read", {"uri": "test://items/cube"}),
        ("prompts/get", {"name": "workflow", "arguments": {"subject": "test"}}),
    ):
        job = await run(operation, arguments)
        assert job["state"] == "completed", job
        assert calls[-1] == (operation, arguments)
    assert all(operation != "tools/call" for operation, _ in calls)

    agent.tool_access = ToolAccess(
        denied=(
            remote_tool_name("example", "resources/read", kind="resource"),
            remote_tool_name("example", "workflow", kind="prompt"),
        )
    )
    catalog = await manage("inspect", request)
    assert catalog["agent_access"]["allowed"] is True
    assert not catalog["resources"][0]["allowed"]
    assert not catalog["resource_templates"][0]["allowed"]
    assert not catalog["prompts"][0]["allowed"]
    calls.clear()
    assert (await run("resources/read", {"uri": "test://scene"}))["state"] == "failed"
    for name, code in (("workflow", "mcp_access_denied"), ("missing", "mcp_unknown_target")):
        job = await run("prompts/get", {"name": name, "arguments": {"subject": "test"}})
        assert job["state"] == "failed"
        assert job["result"]["error"]["code"] == code
    assert all(operation == "catalog" for operation, _ in calls)

    calls.clear()
    agent.tool_access = ToolAccess(mode="selected", allowed=("read",))
    blocked = await manage("inspect", request)
    assert blocked["agent_access"]["allowed"] is False
    assert (await run("resources/read", {"uri": "test://scene"}))["state"] == "failed"
    assert not calls
