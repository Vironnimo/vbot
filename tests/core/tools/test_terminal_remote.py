"""A Desktop PTY shares the normal Terminal contract without local PID/path access."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest
import pytest_asyncio

from core.computers import ComputerRegistry
from core.permissions import PermissionBoundary
from core.tools import _terminal_scopes as terminal_scopes
from core.tools.terminal_manager import TerminalManager, TerminalManagerError, TerminalRenderHost
from desktop import terminal_execution
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.terminal_helpers import call, make_context
from tests.core.tools.terminal_helpers import manager as manager
from tests.core.tools.terminal_manager_helpers import AdapterFactory, FakeTree, eventually


class Link:
    """The public computer broker wire over in-memory frames, with a native fake PTY."""

    def __init__(self) -> None:
        self.registry = ComputerRegistry()
        self.native = terminal_execution.TerminalCapability()
        self.hello = {
            "type": "hello",
            "protocol": 1,
            "computer_id": "pc_laptop",
            "name": "Laptop",
            "platform": "win32",
            "capabilities": ["terminal"],
            "instance_id": "desktop_a",
            "key": "a" * 64,
        }
        self.connection: Any = None
        self.pumps: list[asyncio.Task[None]] = []
        self.operations: set[asyncio.Task[None]] = set()
        self.drop_start_reply = False
        self.drop_reply: str | None = None
        self.fail_next: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    async def connect(self) -> None:
        self.connection = await self.registry.connect(self.hello, actor="device")
        self.pumps.append(asyncio.create_task(self._pump(self.connection)))

    async def _pump(self, connection: Any) -> None:
        while (outgoing := await connection.outgoing.get()) is not None:
            _request_id, frame = outgoing
            task = asyncio.create_task(self._answer(connection, json.loads(frame)))
            self.operations.add(task)
            task.add_done_callback(self.operations.discard)

    async def _answer(self, connection: Any, request: dict[str, Any]) -> None:
        self.requests.append(request)
        if code := self.fail_next.pop(request["operation"], None):
            self.registry.receive(
                connection,
                {
                    "type": "result",
                    "id": request["id"],
                    "ok": False,
                    "error": {"code": code, "message": "Controlled transport interruption"},
                },
            )
            return
        try:
            result = await self.native.execute(request["operation"], request["params"])
            response = {"ok": True, "result": result}
        except Exception as error:
            response = {
                "ok": False,
                "error": {
                    "code": getattr(error, "code", "computer_execution_error"),
                    "message": str(error),
                },
            }
        if request["operation"] == "start" and self.drop_start_reply:
            self.drop_start_reply = False
            self.registry.disconnect(connection)
            return
        if request["operation"] == self.drop_reply:
            self.drop_reply = None
            self.registry.disconnect(connection)
            return
        self.registry.receive(connection, {"type": "result", "id": request["id"], **response})

    async def close(self) -> None:
        self.registry.close()
        await self.native.close()
        await asyncio.gather(*self.pumps)
        if self.operations:
            await asyncio.gather(*tuple(self.operations))


@pytest_asyncio.fixture
async def remote(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[TerminalManager, Link, AdapterFactory]]:
    factory = AdapterFactory("ready> ")
    monkeypatch.setattr(terminal_execution, "spawn_terminal_adapter", factory)
    monkeypatch.setattr(terminal_execution, "default_terminal_argv", lambda _env: ["host-shell"])
    monkeypatch.setattr(terminal_execution, "terminal_environment", lambda: {"PATH": ""})
    monkeypatch.setattr(terminal_execution, "observe_process_tree", lambda _pid: FakeTree())
    monkeypatch.setattr(
        terminal_execution, "terminate_process_tree", lambda adapter, **_kw: adapter.terminate()
    )
    link = Link()
    await link.connect()
    manager = TerminalManager(
        computers=link.registry,
        render_host=TerminalRenderHost.in_process(),
        activity_quiet_seconds=0.01,
        idle_seconds=0.02,
        start_wait_seconds=0.05,
    )
    try:
        yield manager, link, factory
    finally:
        await manager.aclose()
        await link.close()


def _context(path: Path, link: Link) -> Any:
    return replace(
        make_context(path),
        execution={
            "computer_id": link.connection.info.id,
            "allowed_computer_ids": [link.connection.info.id],
        },
    )


@pytest.mark.parametrize("launch", ["default", "relative-program"])
@pytest.mark.asyncio
async def test_remote_terminal_keeps_its_computer_and_enforces_session_grants(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: str,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    for invalid in (
        {"command": "editor", "key": "unknown"},
        {"command": "editor", "key": 5},
        {"command": "editor", "columns": 20},
        {"command": "editor", "rows": 100},
        {"args": ["--flag"]},
    ):
        refused = await call(manager, context, {"action": "start", **invalid})
        assert refused["error"]["code"] == "invalid_arguments", refused
        assert manager.list_terminals() == [] and factory.calls == []
        assert not any(request["operation"] == "start" for request in link.requests)
    command = "editor"
    directory = Path.home()
    arguments: dict[str, Any] = {
        "action": "start",
        "command": command,
        "name": "editor",
        "group": "work",
    }
    if launch == "relative-program":
        command = Path(sys.executable).name + " tool"
        (tmp_path / command).touch()
        directory = tmp_path
        arguments.update(command=command, workdir=str(directory))
        monkeypatch.setattr(
            terminal_execution,
            "terminal_environment",
            lambda: {"PATH": str(Path(sys.executable).parent)},
        )
    started = await call(manager, context, arguments)
    assert started["ok"], started
    assert {"group", "name"} <= set(started["data"]["note"].split())
    terminal_id = started["data"]["terminal_id"]
    assert factory.calls[0][0] == [command]
    assert factory.calls[0][1] == directory
    assert started["data"]["computer_id"] == link.connection.info.id
    duplicate = await call(manager, context, {"action": "start", "terminal_id": f" {terminal_id} "})
    assert duplicate["error"]["code"] == "invalid_arguments"
    assert terminal_id in duplicate["error"]["message"]
    assert len(factory.calls) == 1
    listed = await call(manager, context, {"action": "list"})
    assert listed["data"]["terminals"][0]["computer_id"] == link.connection.info.id
    assert listed["data"]["computers"][0]["computer_id"] == link.connection.info.id
    assert manager.list_for_operator()[0]["computer_name"] == "Laptop"
    context = replace(
        context,
        execution={
            "computer_id": "server",
            "allowed_computer_ids": ["server", link.connection.info.id],
        },
    )
    listed = await call(manager, context, {"action": "list"})
    assert {item["computer_id"] for item in listed["data"]["computers"]} == {
        "server",
        link.connection.info.id,
    }
    sent = await call(
        manager, context, {"action": "input", "terminal_id": terminal_id, "data": "hello"}
    )
    assert sent["ok"], sent
    assert "hello" in "".join(factory.adapters[0].writes)
    context = replace(
        context, execution={"computer_id": "server", "allowed_computer_ids": ["server"]}
    )
    for action in ("status", "input", "wait", "kill", "attach", "detach", "resize"):
        refused = await call(manager, context, {"action": action, "terminal_id": terminal_id})
        assert refused["error"]["code"] == "computer_not_allowed", refused
    assert (await call(manager, context, {"action": "list"}))["data"] == {"terminals": []}
    assert factory.adapters[0].alive


@pytest.mark.asyncio
async def test_unavailable_selected_desktop_never_starts_on_server(
    manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    terminals, factory = manager
    context = replace(
        make_context(tmp_path),
        execution={"computer_id": "pc_laptop", "allowed_computer_ids": ["pc_laptop", "server"]},
    )
    result = await call(terminals, context, {"action": "start", "command": "demo"})
    assert result["error"]["code"] == "computer_not_found"
    assert factory.calls == []


@pytest.mark.asyncio
async def test_remote_terminal_replays_disconnected_output_and_never_restarts_unknown_launch(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    link.drop_start_reply = True
    started = await call(manager, context, {"action": "start", "command": "editor"})
    assert started["ok"], started
    terminal_id = started["data"]["terminal_id"]
    assert started["data"]["launch_pending"]
    assert not manager.list_for_operator()[0]["computer_online"]
    factory.adapters[0].emit("\r\n\x1b[32moffline output\x1b[m")
    refused = await call(
        manager, context, {"action": "input", "terminal_id": terminal_id, "data": "unsafe"}
    )
    assert refused["error"]["code"] == "computer_offline"
    assert factory.adapters[0].writes == []
    async with aclosing(manager.watch_for_operator(terminal_id)) as stream:
        assert (await anext(stream))["type"] == "terminal_ready"
        await link.connect()
        replay = ""
        async for event in stream:
            if event["type"] == "terminal_output":
                replay += event["data"]
                if "offline output" in replay:
                    break
        else:
            pytest.fail("Terminal ended before replaying disconnected output")
    assert "offline output" in (await manager.read_for_operator(terminal_id))["screen"]
    assert "\x1b[32moffline output\x1b[m" in (await manager.read(terminal_id))["screen"]
    assert len(factory.adapters) == 1
    assert not manager.list_for_operator()[0]["launch_pending"]
    stopped = await call(manager, context, {"action": "kill", "terminal_id": terminal_id})
    assert stopped["ok"], stopped
    assert not factory.adapters[0].alive


@pytest.mark.asyncio
@pytest.mark.parametrize("status_first", [False, True])
async def test_missing_unconfirmed_launch_reports_failure_in_either_reply_order(
    remote: tuple[TerminalManager, Link, AdapterFactory], status_first: bool
) -> None:
    from core.tools._terminal_remote import RemoteTerminalAdapter

    _, link, _ = remote
    adapter = RemoteTerminalAdapter(
        link.registry,
        link.connection.info.id,
        link.connection.info.instance_id,
        {"process_id": "missing", "pid": 0, "launch_pending": True},
    )
    try:
        if status_first:
            assert not await asyncio.to_thread(adapter.is_alive)
        with pytest.raises(RuntimeError, match="unconfirmed launch"):
            await asyncio.to_thread(adapter.read, 4096)
        assert adapter.ended and not adapter.launch_pending
    finally:
        await asyncio.to_thread(adapter.close)


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, None])
async def test_remote_terminal_drains_output_after_process_exit(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int | None,
) -> None:
    manager, link, factory = remote
    execute = link.native.execute

    def unreadable_exit() -> int:
        raise OSError("exit status unavailable")

    async def run(operation: str, params: dict[str, Any]) -> dict[str, Any]:
        if operation != "read":
            return await execute(operation, params)
        if params["offset"] == 0:
            if exit_code is None:
                monkeypatch.setattr(factory.adapters[0], "exit_code", unreadable_exit)
            factory.adapters[0].finish(0)
            # The two bytes of é arrived in separate responses after the exit.
            return {"output": "ww==", "offset": 0, "next_offset": 1, "eof": False}
        assert params["offset"] == 1
        return {"output": "qQ==", "offset": 1, "next_offset": 2, "eof": True}

    monkeypatch.setattr(link.native, "execute", run)
    started = await call(
        manager, _context(tmp_path, link), {"action": "start", "command": "editor"}
    )
    assert started["ok"], started
    await eventually(lambda: manager.list_terminals()[0].finished)
    assert manager.list_terminals()[0].exit_code == exit_code
    expected = "The program exited." if exit_code is None else "The program exited with code 0."
    assert manager.list_for_operator()[0]["attention"]["summary"] == expected
    assert not link.native._processes
    result = await manager.read_for_operator(started["data"]["terminal_id"])
    assert "é" in result["screen"]


@pytest.mark.asyncio
async def test_remote_terminal_refuses_server_permission_rules_before_start_or_attach(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    boundary = restricted(tmp_path)

    async def refresh(_force: bool) -> tuple[PermissionBoundary, dict[str, Any]]:
        return boundary, context.execution

    stale = replace(context, approval_refresh_hook=refresh)
    arguments = {"action": "start", "command": "editor"}
    for denied in (replace(context, permissions=boundary), stale):
        result = await call(manager, denied, arguments)
        assert result["error"]["code"] == "permission_denied", result
    assert factory.adapters == []

    started = await call(manager, context, arguments)
    terminal_id = started["data"]["terminal_id"]
    # Revoked Computer access also hides the terminal in capacity errors.
    monkeypatch.setattr(terminal_scopes, "TERMINAL_MAX_LIVE_PER_SESSION", 1)
    capacity = await call(manager, make_context(tmp_path), {"action": "start"})
    assert capacity["error"]["code"] == "terminal_capacity"
    assert terminal_id not in capacity["error"]["message"]

    detached = await call(manager, context, {"action": "detach", "terminal_id": terminal_id})
    assert detached["ok"]
    attached = await call(manager, stale, {"action": "attach", "terminal_id": terminal_id})
    assert attached["error"]["code"] == "permission_denied"
    assert manager.list_terminals()[0].attachment is None


@pytest.mark.asyncio
async def test_pending_native_spawn_is_owned_during_reconnect_and_close(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, link, factory = remote
    entered, finish_spawn = threading.Event(), threading.Event()
    native_start = link.native._start

    def delayed_start(params: dict[str, Any]) -> Any:
        entered.set()
        assert finish_spawn.wait(2)
        return native_start(params)

    monkeypatch.setattr(link.native, "_start", delayed_start)
    launching = asyncio.create_task(
        call(manager, _context(tmp_path, link), {"action": "start", "command": "editor"})
    )
    assert await asyncio.to_thread(entered.wait, 2)
    link.registry.disconnect(link.connection)
    started = await launching
    terminal_id = started["data"]["terminal_id"]
    process_id = next(r["params"]["process_id"] for r in link.requests if r["operation"] == "start")
    await link.connect()
    reading = asyncio.create_task(
        link.native.execute("read", {"process_id": process_id, "offset": 0})
    )
    checking = asyncio.create_task(link.native.execute("status", {"process_id": process_id}))
    await asyncio.sleep(0)
    assert not reading.done() and not checking.done()
    assert not manager.list_for_operator()[0]["finished_at"]
    finish_spawn.set()
    read, status = await asyncio.gather(reading, checking)
    assert not read["eof"] and status["alive"]
    assert len(factory.adapters) == 1
    await link.native.close()
    assert not factory.adapters[0].alive
    await eventually(lambda: manager.list_for_operator()[0]["finished_at"] is not None)
    assert manager.list_for_operator()[0]["terminal_id"] == terminal_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transient", "remove"),
    [("computer_timeout", False), ("computer_closing", False), ("computer_timeout", True)],
)
async def test_remote_io_recovers_safe_reads_and_does_not_replay_unconfirmed_input(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    transient: str,
    remove: bool,
) -> None:
    manager, link, factory = remote
    listeners = len(link.registry._listeners)
    context = _context(tmp_path, link)
    started = await call(manager, context, {"action": "start", "command": "editor"})
    terminal_id = started["data"]["terminal_id"]
    link.fail_next["read"] = transient
    link.fail_next["status"] = transient
    factory.adapters[0].emit("\r\n\x1b[32mcontinued output\x1b[m")

    async def replayed() -> bool:
        return "continued output" in (await manager.read_for_operator(terminal_id))["screen"]

    await eventually(replayed)
    link.drop_reply = "write"
    result = await call(
        manager, context, {"action": "input", "terminal_id": terminal_id, "data": "once"}
    )
    assert result["error"]["code"] == "computer_connection_lost", result
    assert factory.adapters[0].writes == ["once"]
    await link.connect()
    assert factory.adapters[0].writes == ["once"]
    link.fail_next["release"] = "computer_connection_lost"
    # The reconnect can leave a read in flight. The final state event follows
    # both the drain through EOF and the attempted release on this link.
    async with aclosing(manager.watch_for_operator(terminal_id)) as stream:
        assert (await anext(stream))["type"] == "terminal_ready"
        factory.adapters[0].finish(0)
        async for event in stream:
            if event["type"] == "terminal_state" and event["terminal"]["state"] == "exited":
                break
        else:
            pytest.fail("Terminal ended without reporting the process exit")
    assert manager.list_for_operator()[0]["finished_at"] is not None
    assert "release" not in link.fail_next
    assert link.native._processes  # the failed release did not abort the server's exit state
    assert "\x1b[32mcontinued output\x1b[m" in (await manager.read(terminal_id))["screen"]
    if remove:
        link.registry.disconnect(link.connection)
        await link.registry.forget(link.connection.info.id)
    else:
        await link.connect()
        await eventually(lambda: not link.native._processes)
    await eventually(lambda: len(link.registry._listeners) == listeners)


@pytest.mark.asyncio
async def test_terminal_release_retries_if_its_link_is_replaced_while_waiting(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, link, factory = remote
    started = await call(
        manager, _context(tmp_path, link), {"action": "start", "command": "editor"}
    )
    assert started["ok"], started
    entered, finish = asyncio.Event(), asyncio.Event()
    execute = link.native.execute

    async def hold_first_retry(operation: str, params: dict[str, Any]) -> dict[str, Any]:
        if operation == "release" and not entered.is_set():
            entered.set()
            await finish.wait()
            # The original link went away without processing the release.
            return {"released": False}
        return await execute(operation, params)

    monkeypatch.setattr(link.native, "execute", hold_first_retry)
    link.fail_next["release"] = "computer_connection_lost"
    factory.adapters[0].finish(0)
    await eventually(lambda: "release" not in link.fail_next)
    try:
        await link.connect()
        async with asyncio.timeout(2):
            await entered.wait()
        # Replacing this link fails the old request and publishes the next
        # connected event in one loop turn, before that request can unwind.
        await link.connect()
        await eventually(lambda: not link.native._processes)
    finally:
        finish.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_delivered", [False, True])
async def test_only_confirmed_desktop_stop_suppresses_exit_attention(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_delivered: bool,
) -> None:
    manager, link, factory = remote
    started = await call(
        manager, _context(tmp_path, link), {"action": "start", "command": "editor"}
    )
    terminal_id = started["data"]["terminal_id"]
    if stop_delivered:
        # Let the reader observe the exit before the kill reply arrives.
        execute = link.native.execute
        ended = asyncio.Event()
        release = asyncio.Event()

        async def hold_kill(operation: str, params: dict[str, Any]) -> dict[str, Any]:
            result = await execute(operation, params)
            if operation == "kill":
                await release.wait()
            if operation == "status" and not result["alive"]:
                ended.set()
            return result

        monkeypatch.setattr(link.native, "execute", hold_kill)
        stop = asyncio.create_task(manager.kill_for_operator(terminal_id))
        try:
            await asyncio.wait_for(ended.wait(), 2)
            assert not manager.list_terminals()[0].finished
        finally:
            release.set()
            await stop
    else:
        link.registry.disconnect(link.connection)
        with pytest.raises(TerminalManagerError):
            await manager.kill_for_operator(terminal_id)
        assert factory.adapters[0].alive
        await link.connect()
        factory.adapters[0].finish(0)
    await eventually(lambda: manager.list_terminals()[0].finished)
    info = manager.list_terminals()[0]
    assert info.stopped is stop_delivered
    if stop_delivered:
        assert info.attention is None or info.attention.kind != "exited"
    else:
        assert info.attention is not None and info.attention.kind == "exited"


@pytest.mark.asyncio
async def test_replacement_desktop_cannot_receive_an_old_terminal_input(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    started = await call(manager, context, {"action": "start", "command": "editor"})
    terminal_id = started["data"]["terminal_id"]
    factory.adapters[0].emit("\x1b[32mold desktop\x1b[m")

    last_screen = "\x1b[32mold desktop\x1b[m"

    async def styled() -> bool:
        return last_screen in (await manager.read(terminal_id))["screen"]

    await eventually(styled)
    link.registry.disconnect(link.connection)
    disconnected = await manager.read(terminal_id)
    assert not disconnected["computer_online"] and last_screen in disconnected["screen"]
    await link.native.close()
    with pytest.raises(TerminalManagerError, match="offline"):
        await manager.kill_for_operator(terminal_id)
    link.native = terminal_execution.TerminalCapability()
    link.hello["instance_id"] = "desktop_b"
    await link.connect()
    result = await call(
        manager, context, {"action": "input", "terminal_id": terminal_id, "data": "never"}
    )
    assert not result["ok"]
    assert factory.adapters[0].writes == []
    # The replacement instance confirms the end, also after the unconfirmed stop.
    await eventually(lambda: manager.list_for_operator()[0]["state"] in {"error", "exited"})
    final = await manager.read(terminal_id)
    assert last_screen in final["screen"] and "missing" in final["note"]
    assert link.native.active_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unshared_by", ["server_registration", "desktop_answer"])
async def test_terminal_ends_when_its_desktop_stops_sharing_terminals(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unshared_by: str,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    started = await call(manager, context, {"action": "start", "command": "editor"})
    assert started["ok"], started
    # The fake PTY keeps running: only the answer may end the Terminal Session.
    if unshared_by == "server_registration":
        link.registry.disconnect(link.connection)
        link.hello["capabilities"] = ["computer_use"]
        await link.connect()
    else:

        async def not_shared(_operation: str, _params: dict[str, Any]) -> dict[str, Any]:
            raise terminal_execution.TerminalExecutionError(
                "computer_capability_not_shared", "This capability is not shared"
            )

        monkeypatch.setattr(link.native, "execute", not_shared)
    await eventually(lambda: manager.list_for_operator()[0]["finished_at"] is not None)
    assert factory.adapters[0].alive


class _Delivered:
    """Completion delivery that the Agent receives at once."""

    def __init__(self) -> None:
        self.bodies: list[str] = []

    def submit_completion(self, _address: Any, *, body: str, **_kwargs: Any) -> Any:
        self.bodies.append(body)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    def cancel_completion(self, _address: Any, *, notice_id: str) -> bool:
        return False


@pytest.mark.asyncio
async def test_a_session_that_loses_the_computer_is_told_once_and_sees_no_more_output(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
) -> None:
    _, link, factory = remote
    sink = _Delivered()
    granted = {
        "computer_id": link.connection.info.id,
        "allowed_computer_ids": [link.connection.info.id],
    }
    execution = dict(granted)
    manager = TerminalManager(
        sink,
        computers=link.registry,
        render_host=TerminalRenderHost.in_process(),
        activity_quiet_seconds=0.01,
        idle_seconds=0.02,
        start_wait_seconds=0.05,
        session_execution=lambda _address: execution,
    )
    try:
        started = await call(
            manager, _context(tmp_path, link), {"action": "start", "command": "editor"}
        )
        assert started["ok"], started
        adapter = factory.adapters[0]

        async def next_attention(text: str) -> None:
            revision = manager.list_for_operator()[0]["attention"]
            adapter.emit(text)
            await eventually(lambda: manager.list_for_operator()[0]["attention"] != revision)

        def notices() -> list[str]:
            return [body for body in sink.bodies if "no longer enabled for this Session" in body]

        await next_attention("first screen\r\n")
        await eventually(lambda: len(sink.bodies) >= 1)
        assert not notices()
        execution.update(computer_id=link.connection.info.id, allowed_computer_ids=["server"])
        await next_attention("secret one\r\n")
        await eventually(lambda: len(notices()) == 1)
        await next_attention("secret two\r\n")
        await asyncio.sleep(0.05)
        assert len(notices()) == 1
        assert notices()[0].endswith("view and stop the terminal in Terminals.")
        assert not any("secret" in body for body in sink.bodies)
        assert adapter.alive
        execution.update(granted)
        await next_attention("shared again\r\n")
        await eventually(lambda: any("shared again" in body for body in sink.bodies))
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_stalled_desktop_input_allows_other_terminal_and_confirmed_stop(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, link, factory = remote
    context = _context(tmp_path, link)
    one = (await call(manager, context, {"action": "start", "command": "first"}))["data"][
        "terminal_id"
    ]
    two = (await call(manager, context, {"action": "start", "command": "second"}))["data"][
        "terminal_id"
    ]
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked_write(_text: str) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        raise EOFError

    monkeypatch.setattr(factory.adapters[0], "write", blocked_write)
    sending = asyncio.create_task(manager.send_operator_input(one, "stuck"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(manager.send_operator_input(two, "independent"), 2)
        assert factory.adapters[1].writes == ["independent"]
        assert not sending.done()
        await asyncio.wait_for(manager.kill_for_operator(one), 2)
        assert not factory.adapters[0].alive and factory.adapters[1].alive
        assert not release.is_set()
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_desktop_stop_retains_descendants_for_explicit_retry(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _manager, link, factory = remote
    orphan = object()
    attempts = 0

    def kill_tree(adapter: Any, *, targets: list[object]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            targets.append(orphan)
            adapter.finish(-1)
            raise PermissionError("descendant still running")
        assert targets == [orphan]

    monkeypatch.setattr(terminal_execution, "terminate_process_tree", kill_tree)
    params = {"process_id": "tree"}
    await link.native.execute("start", {**params, "command": "editor"})
    with pytest.raises(PermissionError):
        await link.native.execute("kill", params)
    assert not factory.adapters[0].alive
    assert (await link.native.execute("status", params))["alive"]
    with pytest.raises(terminal_execution.TerminalExecutionError):
        await link.native.execute("release", params)
    assert attempts == 1 and link.native.active_count == 1
    assert not (await link.native.execute("kill", params))["alive"]
    assert (await link.native.execute("release", params))["released"]
    assert attempts == 2 and link.native.active_count == 0


@pytest.mark.asyncio
async def test_native_output_spool_failure_keeps_the_process_manageable(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _manager, link, factory = remote

    class FullSpool(io.BytesIO):
        @override
        def write(self, data: Any) -> int:
            raise OSError(28, "controlled spool full")

    spool = FullSpool()
    monkeypatch.setattr(
        terminal_execution, "tempfile", SimpleNamespace(TemporaryFile=lambda *_: spool)
    )
    await link.native.execute("start", {"process_id": "spool_failure", "command": "editor"})
    params = {"process_id": "spool_failure"}
    output = await link.native.execute("read", {**params, "offset": 0})
    assert output["eof"] is True and output["error"] is not None
    assert (await link.native.execute("status", params))["alive"] is True
    assert (await link.native.execute("kill", params))["alive"] is False
    assert (await link.native.execute("release", params))["released"] is True
    assert not factory.adapters[0].alive and factory.adapters[0].closed
    assert spool.closed and link.native.active_count == 0


@pytest.mark.asyncio
async def test_a_refused_native_spawn_is_a_definite_start_failure(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, link, _factory = remote

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("Access is denied")

    monkeypatch.setattr(terminal_execution, "spawn_terminal_adapter", refused)
    result = await call(manager, _context(tmp_path, link), {"action": "start", "command": "editor"})
    assert result["error"]["code"] == "terminal_start_failed", result
    assert "Access is denied" not in result["error"]["message"]
    assert manager.list_for_operator() == []


@pytest.mark.asyncio
async def test_native_launch_waits_only_for_the_same_process_id(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _manager, link, factory = remote
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    native_start = link.native._start

    def delayed_start(params: dict[str, Any]) -> Any:
        if params["process_id"] == "slow":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
        return native_start(params)

    monkeypatch.setattr(link.native, "_start", delayed_start)
    slow_params = {"process_id": "slow", "command": "editor"}
    slow = asyncio.create_task(link.native.execute("start", slow_params))
    duplicate: asyncio.Task[dict[str, Any]] | None = None
    try:
        await entered.wait()
        duplicate = asyncio.create_task(link.native.execute("start", slow_params))
        fast = await asyncio.wait_for(
            link.native.execute("start", {"process_id": "fast", "command": "editor"}), 1
        )
        assert fast["process_id"] == "fast"
        assert not slow.done() and not duplicate.done()
        assert len(factory.adapters) == 1
        # A close warning includes both running and pending terminals, once each.
        assert link.native.active_count == 2
    finally:
        release.set()
        pending = [slow] if duplicate is None else [slow, duplicate]
        results = await asyncio.gather(*pending)
    assert results[0] == results[1]
    assert len(factory.adapters) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_close", [False, True])
async def test_native_close_drains_a_cancelled_pending_launch(
    remote: tuple[TerminalManager, Link, AdapterFactory],
    monkeypatch: pytest.MonkeyPatch,
    cancel_close: bool,
) -> None:
    _manager, link, factory = remote
    entered, finish_spawn = threading.Event(), threading.Event()
    native_start = link.native._start

    def delayed_start(params: dict[str, Any]) -> Any:
        entered.set()
        assert finish_spawn.wait(2)
        return native_start(params)

    monkeypatch.setattr(link.native, "_start", delayed_start)
    launching = asyncio.create_task(
        link.native.execute("start", {"process_id": "pending", "command": "editor"})
    )
    assert await asyncio.to_thread(entered.wait, 2)
    launching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await launching
    closing = asyncio.create_task(link.native.close())
    try:
        await asyncio.sleep(0)
        if cancel_close:
            for _ in range(2):
                closing.cancel()
                await asyncio.sleep(0)
        assert not closing.done()
    finally:
        finish_spawn.set()
    if cancel_close:
        with pytest.raises(asyncio.CancelledError):
            await closing
    else:
        await closing
    assert len(factory.adapters) == 1
    assert not factory.adapters[0].alive
    assert factory.adapters[0].closed
    assert link.native.active_count == 0
