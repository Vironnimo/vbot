"""Computer identity, Session selection and uncertain network effects."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, override
from unittest.mock import patch

import pytest

from core.agents import AgentNotFoundError, AgentStore
from core.computers import ComputerError, ComputerInfo, ComputerRegistry, normalize_execution
from core.computers import computers as computers_module
from core.computers._store import COMPUTERS_PATH, MAX_COMPUTERS, validate_computers_file
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.tools.tools import ToolContext
from core.utils import native_capabilities
from tests.core.agents.agents_test_support import store as store
from tests.core.agents.agents_test_support import template_dir as template_dir


def hello(computer: str = "pc_laptop", **values: Any) -> dict[str, Any]:
    return {
        "type": "hello",
        "protocol": 1,
        "computer_id": computer,
        "key": "computer-test-secret-which-is-never-returned",
        "instance_id": "inst_one",
        "name": "Laptop",
        "platform": "win32",
        "capabilities": ["terminal", "computer_use"],
        **values,
    }


def context(path: Path, **policy: Any) -> ToolContext:
    return ToolContext(
        agent_id="agent",
        session_id="session",
        workspace=path,
        vbot_root=path,
        data_root=path,
        run_id="run_test",
        tool_call_id="call_test",
        tool_name="terminal",
        tool_call_index=0,
        permissions=PermissionBoundary.UNRESTRICTED,
        execution=normalize_execution(policy or None),
    )


_FILES = "extension:android:files"
_USE = "extension:android:use"
_DEVICE = "dev_1234567890abcdef"


@pytest.mark.asyncio
async def test_phone_access_follows_the_agent_across_sessions_and_requires_live_sharing(
    store: AgentStore,
) -> None:
    agent = store.create("agent")
    store.create("other")
    registry = ComputerRegistry(store.data_dir, agents=store)
    phone = hello("pc_phone", platform="android", name="Pixel", capabilities=[])
    conn = await registry.connect(phone, actor=_DEVICE)
    phone_id = conn.info.id
    caller = context(store.data_dir, computer_id=phone_id, allowed_computer_ids=[phone_id])
    assert not registry.has_phone_grant(agent.id, None)
    with pytest.raises(ComputerError) as refused:
        await registry.call_phone(caller, None, _FILES, "read", {})
    assert refused.value.code == "phone_not_allowed"
    await registry.set_phone_agent(phone_id, agent.id, agent.created_at, True)
    assert not registry.phone_ready(_FILES)
    with pytest.raises(ComputerError) as unavailable:
        await registry.call_phone(caller, None, _FILES, "read", {})
    assert unavailable.value.code == "computer_capability_unavailable"
    with pytest.raises(ValueError):
        registry.receive(conn, {"type": "capabilities", "capabilities": ["terminal"]})
    with pytest.raises(ValueError):
        registry.receive(
            conn, {"type": "capabilities", "capabilities": ["extension:android:shell"]}
        )
    registry.receive(conn, {"type": "capabilities", "capabilities": [_FILES]})
    assert registry.phone_ready(_FILES)
    assert registry.has_phone_grant(agent.id, None, _FILES)
    assert not registry.has_phone_grant("other", None, _FILES)
    for denied in (replace(caller, project_id="project"), replace(caller, agent_id="other")):
        with pytest.raises(ComputerError) as refused:
            await registry.call_phone(denied, phone_id, _FILES, "read", {})
        assert refused.value.code == "phone_not_allowed"
    with pytest.raises(ComputerError) as refused:
        registry.resolve(caller, None, _FILES)
    assert refused.value.code == "computer_not_allowed"
    with pytest.raises(ComputerError) as refused:
        await registry.call(phone_id, _FILES, "read", {})
    assert refused.value.code == "computer_not_allowed"
    assert conn.outgoing.empty()
    another_session = replace(context(store.data_dir), session_id="second")
    call = asyncio.create_task(registry.call_phone(another_session, "PIXEL", _FILES, "read", {}))
    outgoing = await asyncio.wait_for(conn.outgoing.get(), 2)
    assert outgoing is not None
    registry.receive(
        conn, {"type": "result", "id": outgoing[0], "ok": True, "result": {"text": "Hi"}}
    )
    # Changing unrelated offers while the file reply awaits validation leaves it usable.
    for caps in ([_FILES, _USE], [_FILES]):
        registry.receive(conn, {"type": "capabilities", "capabilities": caps})
    assert await call == {"text": "Hi"}
    pending = asyncio.create_task(registry.call_phone(caller, None, _FILES, "read", {}))
    assert await asyncio.wait_for(conn.outgoing.get(), 2)
    await registry.set_phone_agent(phone_id, agent.id, agent.created_at, False)
    with pytest.raises(ComputerError) as revoked:
        await pending
    assert revoked.value.code == "phone_access_revoked"
    assert not registry.phone_ready(_FILES) and conn.info.online
    registry.close()
    assert not ComputerRegistry(store.data_dir, agents=store).has_phone_grant(agent.id, None)


@pytest.mark.asyncio
async def test_phone_selection_never_falls_back_to_another_phone(store: AgentStore) -> None:
    agent = store.create("agent")
    registry = ComputerRegistry(agents=store)
    phone = hello("pc_phone", platform="android", name="Pixel", capabilities=[_FILES])
    first = await registry.connect(phone, actor=_DEVICE)
    other = await registry.connect(
        {**phone, "name": "Tablet", "computer_id": "pc_tablet", "key": "z" * 43},
        actor="dev_0123456789abcdef",
    )
    caller = context(store.data_dir)
    await registry.set_phone_agent(first.info.id, agent.id, agent.created_at, True)
    with pytest.raises(ComputerError) as refused:
        await registry.call_phone(caller, other.info.id, _FILES, "read", {})
    assert refused.value.code == "phone_not_allowed"
    assert first.info.id in refused.value.message and other.info.id not in refused.value.message
    await registry.set_phone_agent(other.info.id, agent.id, agent.created_at, True)
    registry.disconnect(other)
    with pytest.raises(ComputerError) as ambiguous:
        await registry.call_phone(caller, None, _FILES, "read", {})
    assert ambiguous.value.code == "phone_required"
    with pytest.raises(ComputerError) as offline:
        await registry.call_phone(caller, "Tablet", _FILES, "read", {})
    assert offline.value.code == "computer_offline"
    assert first.outgoing.empty()
    for transition in ("withdraw", "reshare", "reconnect"):
        registry.receive(first, {"type": "capabilities", "capabilities": [_FILES, _USE]})
        pending = asyncio.create_task(
            registry.call_phone(caller, first.info.id, _USE, "inspect", {})
        )
        request = await asyncio.wait_for(first.outgoing.get(), 2)
        assert request is not None
        # Complete the reply before withdrawing but do not let the caller resume yet.
        if transition != "withdraw":
            registry.receive(
                first, {"type": "result", "id": request[0], "ok": True, "result": {"text": "Hi"}}
            )
        if transition == "reconnect":
            registry.disconnect(first)
            first = await registry.connect({**phone, "capabilities": [_FILES, _USE]}, actor=_DEVICE)
        else:
            registry.receive(first, {"type": "capabilities", "capabilities": [_FILES]})
            if transition == "reshare":
                registry.receive(first, {"type": "capabilities", "capabilities": [_FILES, _USE]})
        with pytest.raises(ComputerError) as revoked:
            await pending
        assert revoked.value.code == "phone_access_revoked"
        assert registry.phone_ready(_FILES)
        assert registry.phone_ready(_USE) == (transition != "withdraw")
    registry.close()


@pytest.mark.asyncio
async def test_phone_grant_survives_restart_but_never_transfers_to_reused_id_or_new_pairing(
    store: AgentStore,
) -> None:
    agent = store.create("agent")
    registry = ComputerRegistry(store.data_dir, agents=store)
    shared = [_FILES, "extension:android:calendar", "extension:android:contacts"]
    live = [
        "extension:android:status",
        "extension:android:location",
        "extension:android:clock",
        "extension:android:map",
        _USE,
    ]
    phone = hello("pc_phone", platform="android", name="Pixel", capabilities=shared + live)
    conn = await registry.connect(phone, actor=_DEVICE)
    phone_id = conn.info.id
    await registry.set_phone_agent(phone_id, agent.id, agent.created_at, True)
    assert all(registry.has_phone_grant(agent.id, None, cap) for cap in live)
    registry.close()
    document = json.loads((store.data_dir / COMPUTERS_PATH).read_text())
    assert document["computers"][0]["platform"] == "linux"
    assert document["computers"][0]["capabilities"] == shared
    restarted = ComputerRegistry(store.data_dir, agents=store)
    assert restarted.get(phone_id).platform == "android"
    assert restarted.has_phone_grant(agent.id, None)
    assert not restarted.has_phone_grant(agent.id, None, _FILES)
    assert (await restarted.connect(phone, actor=_DEVICE)).info.id == phone_id
    assert restarted.has_phone_grant(agent.id, None, _FILES)
    assert restarted.has_phone_grant(agent.id, None, _USE)
    with pytest.raises(ComputerError) as conflict:
        await restarted.connect(hello(phone_id), actor="host")
    assert conflict.value.code == "computer_identity_conflict"
    renamed = store.rename(agent.id, "renamed")
    store.finish_rename(renamed.rename)
    replacement = store.create(agent.id)
    assert not restarted.has_phone_grant("renamed", None)
    assert not restarted.has_phone_grant(replacement.id, None)
    with pytest.raises(AgentNotFoundError):
        await restarted.set_phone_agent(phone_id, agent.id, agent.created_at, True)
    await restarted.set_phone_agent(phone_id, replacement.id, replacement.created_at, True)
    assert restarted.has_phone_grant(replacement.id, None)
    assert (await restarted.connect(phone, actor="dev_0123456789abcdef")).info.id == phone_id
    assert not restarted.has_phone_grant(replacement.id, None)
    restarted.close()


def test_policy_preserves_a_narrowed_selection_and_never_defaults_invalid_input() -> None:
    first = normalize_execution(None)
    first["allowed_computer_ids"].clear()
    assert normalize_execution(None)["allowed_computer_ids"] == ["server"]
    assert normalize_execution(
        {"computer_id": "pc_old", "allowed_computer_ids": [], "future": 1}
    ) == {
        "computer_id": "pc_old",
        "allowed_computer_ids": [],
    }
    for invalid in (
        "server",
        {},
        {"computer_id": ""},
        {"computer_id": "server", "allowed_computer_ids": "server"},
    ):
        with pytest.raises(ValueError):
            normalize_execution(invalid)
    remote = SshDirectory("build", "/repo")
    selected = working_directory_execution(None, remote)
    assert selected == {
        "computer_id": remote.computer_id,
        "allowed_computer_ids": [remote.computer_id],
    }
    assert working_directory_execution(selected, remote) == selected
    selected["allowed_computer_ids"].clear()
    with pytest.raises(ValueError, match="Computer grant"):
        working_directory_execution(selected, remote)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capabilities",
    [
        ["extension:owner:device", "extension:owner:device"],
        ["extension:bad%2Fowner:device"],
        ["extension:owner:device"],
    ],
)
async def test_native_registration_rejects_malformed_or_oversized_capability_catalogs(
    capabilities: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native_capabilities, "MAX_CAPABILITY_IDS_BYTES", 10)
    registry = ComputerRegistry()
    try:
        with pytest.raises(ComputerError) as refused:
            await registry.connect(hello(capabilities=capabilities), actor="host")
        assert refused.value.code == "computer_protocol"
        assert len(registry.list()) == 1
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_selection_requires_exact_identity_grant_capability_and_connection(
    tmp_path: Path,
) -> None:
    registry = ComputerRegistry()
    connection = await registry.connect(hello(), actor="host")
    computer_id = connection.info.id
    selected = context(tmp_path, computer_id=computer_id, allowed_computer_ids=[computer_id])
    assert registry.resolve(selected, None, "terminal").id == computer_id
    assert registry.resolve(selected, "Laptop", "computer_use").id == computer_id
    for value, code in (("server", "computer_not_allowed"), ("Laptp", "computer_not_found")):
        with pytest.raises(ComputerError) as refused:
            registry.resolve(selected, value, "terminal")
        assert refused.value.code == code
        assert computer_id in refused.value.message
    with pytest.raises(ComputerError) as refused:
        registry.resolve(selected, None, "files")
    assert refused.value.code == "computer_capability_unavailable"
    registry.disconnect(connection)
    with pytest.raises(ComputerError) as refused:
        registry.resolve(selected, None, "terminal")
    assert refused.value.code == "computer_offline"
    await registry.forget(computer_id)
    replacement = await registry.connect(
        hello(computer_id, name=computer_id, key="b" * 40), actor="host"
    )
    assert replacement.info.id != computer_id
    with pytest.raises(ComputerError) as refused:
        registry.resolve(selected, computer_id, "terminal")
    assert refused.value.code == "computer_not_allowed"
    selected = context(
        tmp_path, computer_id=computer_id, allowed_computer_ids=[computer_id, replacement.info.id]
    )
    with pytest.raises(ComputerError) as refused:
        registry.resolve(selected, None, "terminal")
    assert refused.value.code == "computer_not_found"
    assert registry.resolve(selected, computer_id, "terminal").id == replacement.info.id
    registry.close()


@pytest.mark.asyncio
async def test_worker_can_resolve_a_name_during_registration_removal(tmp_path: Path) -> None:
    entered = threading.Event()
    resume = threading.Event()

    class PausedName(str):
        @override
        def casefold(self) -> str:
            entered.set()
            assert resume.wait(2)
            return super().casefold()

    registry = ComputerRegistry()
    laptop = await registry.connect(hello(name=PausedName("Laptop")), actor="host")
    other = await registry.connect(hello("pc_other", name="Workstation"), actor="host")
    registry.disconnect(other)
    selected = context(tmp_path, computer_id=laptop.info.id, allowed_computer_ids=[laptop.info.id])
    selecting = asyncio.create_task(
        asyncio.to_thread(registry.resolve, selected, "Laptop", "terminal")
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await registry.forget(other.info.id)
    finally:
        resume.set()
        info = await selecting
        registry.close()
    assert info.id == laptop.info.id


@pytest.mark.asyncio
async def test_registration_ownership_survives_restart_and_preserves_future_fields(
    tmp_path: Path,
) -> None:
    registry = ComputerRegistry(tmp_path)
    capabilities = ["terminal", *[f"extension:office:device_{number}" for number in range(64)]]
    first = await registry.connect(hello(capabilities=capabilities), actor="dev_owner")
    registry.close()
    path = tmp_path / COMPUTERS_PATH
    # A protocol-1 Desktop that never received its first welcome retries its original id.
    retry = ComputerRegistry(tmp_path)
    recovered = await retry.connect(hello(capabilities=capabilities), actor="dev_owner")
    assert recovered.info.id == first.info.id != hello()["computer_id"]
    assert len(retry.list()) == 2
    retry.close()
    saved = json.loads(path.read_text())
    assert hello()["key"] not in path.read_text()
    # The Generation 1 registration written before server-assigned ids keeps its identity.
    saved["computers"][0]["id"] = saved["computers"][0].pop("registration_id")
    saved["future_root"] = 1
    saved["computers"][0]["future_entry"] = 2
    path.write_text(json.dumps(saved))
    restarted = ComputerRegistry(tmp_path)
    assert restarted.get("pc_laptop").describe()["capabilities"] == capabilities
    assert not restarted.get("pc_laptop").online
    for candidate, actor, code in (
        (
            hello(key="different-secret-with-at-least-32-characters"),
            "dev_owner",
            "computer_identity_conflict",
        ),
        # The key proves the installation, but a connection without a sign-in
        # cannot take over one registered with a sign-in.
        (hello(), "open", "computer_sign_in_required"),
    ):
        with pytest.raises(ComputerError) as refused:
            await restarted.connect(candidate, actor=actor)
        assert refused.value.code == code
    # A changed sign-in with the installation's key takes the registration over.
    current = await restarted.connect(hello(), actor="host")
    assert json.loads(path.read_text())["computers"][0]["actor"] == "host"
    with (
        patch("core.computers._store.write_json_document", side_effect=PermissionError),
        pytest.raises(ComputerError) as failed,
    ):
        await restarted.connect(hello(name="Renamed"), actor="dev_owner")
    assert failed.value.code == "computer_registration_failed"
    assert not current.closed and restarted.get(current.info.id) == current.info
    await restarted.connect(hello(name="Renamed"), actor="dev_owner")
    rewritten = json.loads(path.read_text())
    assert rewritten["future_root"] == 1
    assert rewritten["computers"][0]["future_entry"] == 2
    assert validate_computers_file(path).ok
    assert "key_hash" not in json.dumps([item.describe() for item in restarted.list()])
    restarted.close()
    original = '{"format_version": 1, "computers": [{"id": "pc_broken"}]}'
    path.write_text(original)
    unavailable = ComputerRegistry(tmp_path)
    with pytest.raises(ComputerError) as refused:
        await unavailable.connect(hello(), actor="dev_owner")
    assert refused.value.code == "computer_store_unavailable"
    assert path.read_text() == original
    unavailable.close()


@pytest.mark.asyncio
async def test_registration_needs_a_free_name_and_room_and_offline_computers_can_be_removed(
    tmp_path: Path,
) -> None:
    registry = ComputerRegistry(tmp_path)
    laptop = await registry.connect(hello(), actor="host")
    for name, code in (
        ("SERVER", "computer_name_reserved"),
        ("  laptop ", "computer_name_taken"),
    ):
        with pytest.raises(ComputerError) as refused:
            await registry.connect(hello("pc_other", name=name), actor="host")
        assert refused.value.code == code
    for index in range(MAX_COMPUTERS - 1):
        await registry.connect(hello(f"pc_{index}", name=f"PC {index}"), actor="host")
    with pytest.raises(ComputerError) as refused:
        await registry.connect(hello("pc_extra", name="Extra"), actor="host")
    assert refused.value.code == "computer_limit_reached"
    # A registered computer still reconnects at the limit.
    laptop = await registry.connect(hello(), actor="host")

    for computer_id, code in (
        ("server", "computer_not_removable"),
        (laptop.info.id, "computer_online"),
        ("pc_missing", "computer_not_found"),
    ):
        with pytest.raises(ComputerError) as refused:
            await registry.forget(computer_id)
        assert refused.value.code == code
    registry.disconnect(laptop)
    await registry.forget(laptop.info.id)
    assert laptop.info.id not in json.dumps(json.loads((tmp_path / COMPUTERS_PATH).read_text()))
    with pytest.raises(ComputerError) as refused:
        registry.get(laptop.info.id)
    assert refused.value.code == "computer_not_found"
    # Its name and its place are free again.
    await registry.connect(hello("pc_extra", name="Laptop"), actor="host")
    registry.close()


@pytest.mark.asyncio
async def test_a_cancelled_listener_cannot_interrupt_registration_or_shutdown() -> None:
    registry = ComputerRegistry()
    events: list[tuple[str, str]] = []

    def cancelled(_id: str, _event: str, _data: dict[str, Any]) -> None:
        raise asyncio.CancelledError

    registry.subscribe(cancelled)
    registry.subscribe(lambda computer_id, event, _data: events.append((computer_id, event)))
    first = await registry.connect(hello(), actor="host")
    second = await registry.connect(hello("pc_other", name="Other"), actor="host")
    await registry.aclose()
    assert first.closed and second.closed
    for connection in (first, second):
        assert [event for cid, event in events if cid == connection.info.id] == [
            "connected",
            "disconnected",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new", "existing", "shutdown"])
async def test_interrupted_registration_keeps_the_saved_identity_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    registry = ComputerRegistry(tmp_path)
    old = await registry.connect(hello(), actor="host") if case == "existing" else None
    events: list[tuple[ComputerInfo, str, str]] = []
    registry.subscribe(
        lambda computer_id, event, data: events.append(
            (registry.get(computer_id), event, data["instance_id"])
        )
    )
    assert registry._store is not None
    original_claim = registry._store.claim
    started = asyncio.get_running_loop().create_future()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed_claim(*args: Any) -> str:
        loop.call_soon_threadsafe(started.set_result, None)
        assert release.wait(5)
        return original_claim(*args)

    monkeypatch.setattr(registry._store, "claim", delayed_claim)
    task = asyncio.create_task(
        registry.connect(hello(name="Renamed", instance_id="inst_new"), actor="host")
    )
    shutdown: asyncio.Task[None] | None = None
    queued = None
    try:
        await asyncio.wait_for(started, 2)
        if case == "shutdown":
            queued = asyncio.create_task(registry.connect(hello(name="Too late"), actor="host"))
            shutdown = asyncio.create_task(registry.aclose())
            await asyncio.sleep(0)
            assert not shutdown.done()
        else:
            task.cancel("connection closed")
    finally:
        release.set()
    if case == "shutdown":
        assert shutdown is not None and queued is not None
        await shutdown
        with pytest.raises(ComputerError) as late:
            await queued
        assert late.value.code == "computers_closed"
        with pytest.raises(ComputerError) as closed:
            await task
        assert closed.value.code == "computers_closed"
    else:
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await task
        assert cancelled.value.args == ("connection closed",)
    _, info = registry.list()
    assert info.name == "Renamed"
    assert not info.online
    assert old is None or old.closed
    if case != "shutdown":
        assert events == [(info, "disconnected", "inst_one" if old else "inst_new")]
    saved = json.loads((tmp_path / COMPUTERS_PATH).read_text())
    assert saved["computers"][0]["name"] == info.name
    if case != "shutdown":
        monkeypatch.setattr(registry._store, "claim", original_claim)
        connection = await registry.connect(hello(name="Renamed"), actor="host")
        assert connection.info.id == info.id
        assert registry.get(info.id).online
        registry.disconnect(connection)
    registry.close()


@pytest.mark.asyncio
async def test_cancelled_removal_publishes_the_saved_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ComputerRegistry(tmp_path)
    connection = await registry.connect(hello(), actor="host")
    registry.disconnect(connection)
    events: list[tuple[str, str]] = []
    registry.subscribe(lambda computer_id, event, _data: events.append((computer_id, event)))
    assert registry._store is not None
    original_forget = registry._store.forget
    started = asyncio.get_running_loop().create_future()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed_forget(computer_id: str) -> None:
        loop.call_soon_threadsafe(started.set_result, None)
        assert release.wait(5)
        original_forget(computer_id)

    monkeypatch.setattr(registry._store, "forget", delayed_forget)
    task = asyncio.create_task(registry.forget(connection.info.id))
    try:
        await asyncio.wait_for(started, 2)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ComputerError) as missing:
        registry.get(connection.info.id)
    assert missing.value.code == "computer_not_found"
    assert (connection.info.id, "removed") in events
    assert json.loads((tmp_path / COMPUTERS_PATH).read_text())["computers"] == []
    monkeypatch.setattr(registry._store, "forget", original_forget)
    await registry.connect(hello(), actor="host")
    registry.close()


@pytest.mark.asyncio
async def test_calls_are_correlated_to_their_connection_and_never_replayed() -> None:
    registry = ComputerRegistry()
    connection = await registry.connect(hello(), actor="host")
    other = await registry.connect(hello("pc_other", name="Other"), actor="host")
    params = {"text": "test\ud800"}
    call = asyncio.create_task(registry.call(connection.info.id, "terminal", "write", params))
    sent = await connection.outgoing.get()
    assert sent is not None
    request_id, frame = sent
    request = json.loads(frame.encode("utf-8"))
    assert request["id"] == request_id
    assert request["params"] == params
    registry.receive(
        connection,
        {"type": "capabilities", "capabilities": ["terminal", "extension:office:printer"]},
    )
    assert registry.get(connection.info.id).capabilities == ("terminal", "extension:office:printer")
    assert not connection.closed and registry.get(connection.info.id).instance_id == "inst_one"
    assert request_id in connection.pending
    registry.receive(
        other, {"type": "result", "id": request_id, "ok": True, "result": {"forged": True}}
    )
    assert not call.done()
    registry.receive(
        connection, {"type": "result", "id": request_id, "ok": True, "result": {"written": True}}
    )
    assert await call == {"written": True}
    pending = asyncio.create_task(
        registry.call(connection.info.id, "terminal", "write", {"text": "second"})
    )
    assert await connection.outgoing.get() is not None
    registry.disconnect(connection)
    with pytest.raises(ComputerError) as refused:
        await pending
    assert refused.value.code == "computer_connection_lost"
    reconnected = await registry.connect(hello(), actor="host")
    assert reconnected.outgoing.empty()
    assert registry.get(connection.info.id).instance_id == "inst_one"
    restarted = await registry.connect(hello(instance_id="inst_two"), actor="host")
    with pytest.raises(ComputerError) as refused:
        await registry.call(connection.info.id, "terminal", "write", {}, instance_id="inst_one")
    assert refused.value.code == "computer_instance_changed"
    assert restarted.outgoing.empty()
    registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["commas, and colons:", "\x7f", "日本語😀"])
async def test_call_size_limit_uses_the_ascii_escaped_request(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    registry = ComputerRegistry()
    try:
        connection = await registry.connect(hello(), actor="host")
        request_id = "req_test_call"
        params = {"text": text}
        request = {
            "type": "call",
            "id": request_id,
            "capability": "terminal",
            "operation": "write",
            "params": params,
        }
        monkeypatch.setattr(computers_module, "new_id", lambda _prefix: request_id)
        limit = len(json.dumps(request, ensure_ascii=True))
        monkeypatch.setattr(computers_module, "MAX_FRAME_BYTES", limit - 1)
        with pytest.raises(ComputerError) as refused:
            await registry.call(connection.info.id, "terminal", "write", params)
        assert refused.value.code == "computer_request_too_large"
        assert connection.outgoing.empty() and not connection.pending

        monkeypatch.setattr(computers_module, "MAX_FRAME_BYTES", limit)
        call = asyncio.create_task(registry.call(connection.info.id, "terminal", "write", params))
        assert await asyncio.wait_for(connection.outgoing.get(), 1) == (
            request_id,
            json.dumps(request, ensure_ascii=False, separators=(",", ":")),
        )
        registry.receive(connection, {"type": "result", "id": request_id, "ok": True, "result": {}})
        assert await call == {}
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_cancellation_and_timeout_drop_pending_calls_without_replaying() -> None:
    registry = ComputerRegistry()
    connection = await registry.connect(hello(), actor="host")
    call = asyncio.create_task(registry.call(connection.info.id, "terminal", "read", {}))
    request = await connection.outgoing.get()
    assert request is not None
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not connection.pending

    # A blocked writer cannot drain stale frames to make room for the next call.
    connection.outgoing = asyncio.Queue(maxsize=3)
    calls = [
        asyncio.create_task(registry.call(connection.info.id, "terminal", "write", {"index": i}))
        for i in range(3)
    ]
    try:
        await asyncio.sleep(0)
        assert connection.outgoing.full()
        calls[1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await calls[1]
        with pytest.raises(ComputerError) as refused:
            await registry.call(connection.info.id, "terminal", "status", {}, timeout=0)
        assert refused.value.code == "computer_timeout"
        for index in (0, 2):
            request = connection.outgoing.get_nowait()
            assert request is not None
            assert json.loads(request[1])["params"] == {"index": index}
            registry.receive(
                connection, {"type": "result", "id": request[0], "ok": True, "result": {}}
            )
            assert await calls[index] == {}
        assert connection.outgoing.empty() and not connection.pending
    finally:
        registry.close()
        await asyncio.gather(*calls, return_exceptions=True)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("stopped", "computer_offline"),
        ("closed_during_submit", "computer_offline"),
        ("stalled", "computer_timeout"),
    ],
)
def test_worker_calls_report_connection_failures_when_the_loop_cannot_respond(
    failure: str, code: str
) -> None:
    registry = ComputerRegistry()
    with (
        patch.object(registry, "_loop") as loop,
        patch.object(asyncio, "run_coroutine_threadsafe") as submit,
    ):
        loop.is_running.return_value = failure != "stopped"
        loop.is_closed.return_value = failure == "closed_during_submit"
        if failure == "closed_during_submit":
            submit.side_effect = RuntimeError("Event loop is closed")
        submit.return_value.result.side_effect = TimeoutError
        try:
            with pytest.raises(ComputerError) as refused:
                registry.call_sync("pc_laptop", "terminal", "read", {})
            assert refused.value.code == code
            if failure == "stopped":
                submit.assert_not_called()
            elif failure == "closed_during_submit":
                assert inspect.getcoroutinestate(submit.call_args.args[0]) == inspect.CORO_CLOSED
            else:
                submit.return_value.cancel.assert_called_once_with()
        finally:
            if submit.called:
                submit.call_args.args[0].close()
            registry.close()
