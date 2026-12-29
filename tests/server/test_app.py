"""Server app lifespan: runtime wiring, bind state and shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]

from core.channels import ChannelConfig, ChannelStorage
from core.channels.state import ChannelStateStore
from core.chat import ChatLoop
from core.database import DatabaseError, write_bootstrap_marker
from core.extensions import ExtensionRegistrationIdentity
from core.extensions.extensions import ExtensionUnavailableError
from core.runs import ChatRunManager, Run
from core.runtime import Runtime
from core.sessions import ChatSessionManager, SessionAddress
from core.statistics import StatisticsIndex
from core.utils.config import DEFAULT_PORT, Config
from core.utils.errors import ConfigError
from core.utils.server_control import (
    CONTROL_INITIATOR_HEADER,
    CONTROL_SHUTDOWN_PATH,
    CONTROL_TOKEN_HEADER,
)
from server.app import create_app
from server.clients import ClientRegistry
from server.events import ServerEventBus
from tests.server.app_test_support import ServerStubRuntime

JsonObject = dict[str, Any]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "cleanup_fails"),
    [
        ("runtime", False),
        ("log_viewer", False),
        ("state", False),
        ("access", False),
        ("ready", False),
        ("ready", True),
    ],
)
async def test_startup_failure_closes_initialized_services_without_hiding_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, cleanup_fails: bool
) -> None:
    error = RuntimeError("startup failed")
    runtime = _AsyncCloseRuntime(tmp_path)
    log_viewer = SimpleNamespace(
        aclose=AsyncMock(side_effect=RuntimeError("cleanup failed") if cleanup_fails else None)
    )
    build_viewer = AsyncMock(
        return_value=log_viewer, side_effect=error if stage == "log_viewer" else None
    )
    access_start = AsyncMock(side_effect=error if stage == "access" else None)
    access_close = AsyncMock()
    monkeypatch.setattr("server._log_sources.build_log_viewer", build_viewer)
    start_managed_services = AsyncMock()
    monkeypatch.setattr("server.app.start_services", start_managed_services)
    start_update_watch = Mock()
    monkeypatch.setattr(
        "server.update_availability.UpdateAvailabilityWatch.start", start_update_watch
    )
    monkeypatch.setattr("server.app.AccessService.start", access_start)
    monkeypatch.setattr("server.app.AccessService.close", access_close)
    if stage == "runtime":
        monkeypatch.setattr(runtime, "start_async", AsyncMock(side_effect=error))
    unsubscribe = Mock()
    if stage == "state":
        # Failure between two callbacks of one bridge still releases the first
        # callback and every earlier bridge.
        monkeypatch.setattr(
            runtime.cron_service, "add_changed_callback", Mock(return_value=unsubscribe)
        )
        monkeypatch.setattr(
            runtime.cron_service, "add_failure_alert_callback", Mock(side_effect=error)
        )
    on_stopped = Mock()
    app = create_app(
        runtime=runtime,
        safe_startup_mode="test",
        on_ready=Mock(side_effect=error if stage == "ready" else None),
        on_stopped=on_stopped,
    )

    with pytest.raises(RuntimeError) as raised:
        async with app.router.lifespan_context(app):
            pytest.fail("startup should fail before serving requests")

    assert raised.value is error
    start_managed_services.assert_not_awaited()
    start_update_watch.assert_not_called()
    assert runtime.aclose_called is (stage != "runtime")
    assert log_viewer.aclose.await_count == int(stage not in {"runtime", "log_viewer"})
    assert access_close.await_count == int(stage in {"access", "ready"})
    if stage == "state":
        unsubscribe.assert_called_once_with()
        assert app.state.run_event_bridge_unsubscribe is None
        assert app.state.usage_unsubscribe is None
        assert runtime._extension_notification_publisher is None
    if stage == "runtime":
        on_stopped.assert_not_called()
    else:
        on_stopped.assert_called_once_with(not cleanup_fails)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", ["caller", "cleanup", "child"])
async def test_lifespan_cancellation_finishes_app_cleanup_before_reporting_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: str
) -> None:
    runtime = _AsyncCloseRuntime(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def close_live_calls(*_args: Any) -> None:
        entered.set()
        await release.wait()
        if cancelled == "child":
            raise asyncio.CancelledError
        if cancelled == "cleanup":
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)

    log_viewer = SimpleNamespace(aclose=AsyncMock())
    access_close = AsyncMock()
    monkeypatch.setattr("server._log_sources.build_log_viewer", AsyncMock(return_value=log_viewer))
    monkeypatch.setattr("server.app.AccessService.start", AsyncMock())
    monkeypatch.setattr("server.app.AccessService.close", access_close)
    monkeypatch.setattr("server.app._shutdown_live_calls", close_live_calls)
    on_stopped = Mock()
    app = create_app(runtime=runtime, safe_startup_mode="test", on_stopped=on_stopped)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
    try:
        await entered.wait()
        if cancelled == "caller":
            closing.cancel()
            await asyncio.sleep(0)
            closing.cancel()
        on_stopped.assert_not_called()
    finally:
        release.set()
        if cancelled == "child":
            await closing
        else:
            with pytest.raises(asyncio.CancelledError):
                await closing
        # Also keep a failing regression from leaving its activity task alive.
        await app.state.activity.aclose()
        await app.state.live_calls.aclose()

    log_viewer.aclose.assert_awaited_once()
    access_close.assert_awaited_once()
    assert app.state.run_event_bridge_unsubscribe is None
    assert runtime.aclose_called is True
    on_stopped.assert_called_once_with(cancelled == "caller")


@pytest.mark.asyncio
async def test_cancelled_lifespan_waits_for_channel_reconciliation_then_closes_its_database(
    initialized_runtime_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = initialized_runtime_config.data_dir
    ChannelStorage(data_dir).save(
        ChannelConfig(
            id="remote", agent_id="main", platform="telegram", token_env_var="BOT", enabled=False
        )
    )
    sessions = ChatSessionManager(data_dir, maintain_search=False)
    try:
        sessions.create("main", session_id="ses_pending")
        sessions.open_terminal_put(
            SessionAddress(None, "main", "ses_pending"),
            terminal_id="term_pending",
            call_name="shell",
            program="pwsh",
            computer_id="server",
            started_at="2026-12-01T00:00:00.000000Z",
        )
    finally:
        sessions.close()
    runtime = Runtime(initialized_runtime_config)
    app = create_app(runtime=runtime)
    loop = asyncio.get_running_loop()
    entered: asyncio.Future[ChannelStateStore] = loop.create_future()
    release = threading.Event()
    original = ChannelStateStore.needs_conversation_adoption

    def hold_reconciliation(state: ChannelStateStore, channel_id: str) -> bool:
        loop.call_soon_threadsafe(entered.set_result, state)
        assert release.wait(timeout=5)
        return original(state, channel_id)

    monkeypatch.setattr(ChannelStateStore, "needs_conversation_adoption", hold_reconciliation)
    lifespan = app.router.lifespan_context(app)
    starting = asyncio.create_task(lifespan.__aenter__())
    # Only the worker's hold is time bounded. Bootstrap happens before it.
    done, _ = await asyncio.wait((entered, starting), return_when=asyncio.FIRST_COMPLETED)
    if starting in done:
        await starting
        await lifespan.__aexit__(None, None, None)
        pytest.fail("Startup skipped Channel reconciliation")
    try:
        state = entered.result()
        with pytest.raises(RuntimeError):
            runtime.stop()
        with pytest.raises(RuntimeError):
            await runtime.aclose()
        starting.cancel()
        await asyncio.sleep(0)
        assert not starting.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await starting
    assert state.database.is_closed()
    # The aborted server never activated Auto-Resume. A later start must
    # still be able to report the closed Terminal to its Session.
    sessions = ChatSessionManager(data_dir, maintain_search=False)
    try:
        recovery = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert [term.terminal_id for term in recovery.closed_terminals] == ["term_pending"]
    finally:
        sessions.close()


@pytest.mark.usefixtures("bundled_runtime_models")
def test_unavailable_channel_database_leaves_other_server_accessors_operational(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    ChannelStateStore.open(data_dir).close()
    database = data_dir / "channels.db"
    database.unlink()
    channel = ChannelConfig(
        id="remote", agent_id="main", platform="telegram", token_env_var="PRIVATE_REMOTE_NAME"
    )
    ChannelStorage(data_dir).save(channel)
    config = Config(data_dir=data_dir)
    with pytest.raises(DatabaseError):
        Runtime(config, safe_startup_mode="verification").start()

    runtime = Runtime(config)
    with TestClient(create_app(runtime=runtime)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert _rpc_result(client, "agent.list")["agents"]
        assert "activities" in _rpc_result(client, "activity.list")
        assert "general" in _rpc_result(client, "settings.get")
        session = client.post(
            "/api/rpc", json={"method": "session.create", "params": {"agent_id": "main"}}
        )
        assert session.json()["ok"], session.json()
        assert (
            _rpc_result(client, "data_store.status")["databases"]["channels"]["state"]
            == "unavailable"
        )
        assert channel.token_env_var in runtime.environment_credential_names()
        assert "channel_send" not in {tool.name for tool in runtime.tools.list_tools()}
        for method, params in (
            ("channel.list", {}),
            ("channel.access.get", {"id": channel.id}),
            (
                "channel.create",
                {
                    "id": "another",
                    "platform": "telegram",
                    "agent_id": "main",
                    "token": "test-token",
                },
            ),
            ("channel.update", {"id": channel.id, "enabled": False}),
            ("channel.set_token", {"id": channel.id, "token": "test-token"}),
            ("data_store.snapshot_create", {}),
        ):
            response = client.post("/api/rpc", json={"method": method, "params": params}).json()
            assert response["error"]["code"] == "domain_error", (method, response)
    assert not database.exists()
    assert ChannelStorage(data_dir).get(channel.id) == channel


def test_real_runtime_serves_a_fresh_data_directory_and_stops_with_the_app(
    tmp_path: Path,
) -> None:
    # The only fresh real-Runtime startup here (about a second): RPC suites use
    # stub Agents, so this covers the app <-> Runtime seam end to end.
    data_dir = tmp_path / "data"
    runtime = Runtime(Config(data_dir=data_dir))
    app = create_app(runtime=runtime)

    with TestClient(app) as client:

        def rpc(method: str, **params: Any) -> JsonObject:
            response = client.post("/api/rpc", json={"method": method, "params": params})
            return cast(JsonObject, response.json())

        assert client.get("/health").json() == {"status": "ok"}
        assert app.state.runtime is runtime
        assert runtime.chat_runs is runtime.chat_run_manager is app.state.chat_runs
        assert isinstance(app.state.chat_runs, ChatRunManager)
        assert isinstance(app.state.chat_loop, ChatLoop)
        assert isinstance(app.state.event_bus, ServerEventBus)
        assert isinstance(app.state.client_registry, ClientRegistry)
        # RPC reference checks share one lock with the Tools and commands that
        # select Sessions for automations.
        assert app.state.agent_delete_lock is runtime.automation_references.lock
        assert runtime.trigger_service is not None
        assert app.state.server_bind == {
            "listen_host": "127.0.0.1",
            "listen_port": DEFAULT_PORT,
            "port_source": "default",
        }

        publisher = runtime._extension_change_publisher  # noqa: SLF001 - wiring contract
        assert publisher is not None
        publisher("swarm", "board", ("swarm-one",), 7)
        # This thread is off the server Event Loop, so the bus hands the event
        # to that loop; a portal round trip runs after the handed-off publish.
        assert client.portal is not None
        client.portal.call(asyncio.sleep, 0)
        assert app.state.event_bus.events[-1]["type"] == "resource_changed"
        assert app.state.event_bus.events[-1]["payload"] == {
            "kind": "extensions",
            "scope": {"owner": "swarm", "resource": "board", "ids": ["swarm-one"], "revision": 7},
        }

        (bootstrap_agent,) = rpc("agent.list")["result"]["agents"]
        history = rpc("chat.history", agent_id="main")["result"]
        last_delete = rpc("agent.delete", id="main")
        created = rpc("agent.create", id="coder")
        created_with_workspace = rpc("agent.create", id="other", workspace=str(tmp_path))
        workspace = tmp_path / "workspace"
        moved = rpc("agent.update", id="main", workspace=str(workspace))
        updated = rpc("agent.update", id="coder", name="Updated Coder")
        session = rpc("session.create", agent_id="coder", session_id="kept", make_current=True)
        private_skill = data_dir / "agents" / "coder" / "skills" / "private" / "SKILL.md"
        private_skill.parent.mkdir(parents=True)
        private_skill.write_text("# Private\n", encoding="utf-8")
        renamed = rpc("agent.rename", id="coder", new_id="researcher")
        agents = {agent["id"]: agent for agent in rpc("agent.list")["result"]["agents"]}
        renamed_history = rpc("chat.history", agent_id="researcher", session_id="kept")
        old_agent = rpc("agent.get", id="coder")
        deleted = rpc("agent.delete", id="researcher")

    assert (bootstrap_agent["id"], bootstrap_agent["name"]) == ("main", "Main")
    # A fresh Agent has no Session yet: its History is the empty new conversation.
    assert bootstrap_agent["current_session_id"] is None
    assert (history["session_id"], history["messages"]) == (None, [])
    assert last_delete["error"]["code"] == "last_agent"
    assert created["result"]["name"] == "coder"
    assert created["result"]["current_session_id"] is None
    # A workspace is chosen by updating an existing Agent, never at creation.
    assert created_with_workspace["error"]["code"] == "invalid_request"
    assert moved["result"]["workspace"] == str(workspace.resolve())
    assert updated["result"]["name"] == "Updated Coder"
    assert (workspace / "SOUL.md").exists()
    assert session["result"] == {
        "agent_id": "coder",
        "session_id": "kept",
        "working_project_id": None,
        "agent_overrides": {"thinking_effort": "medium"},
    }
    assert renamed["result"]["id"] == "researcher"
    assert agents["researcher"]["current_session_id"] == "kept"
    assert renamed_history["result"]["session_id"] == "kept"
    assert old_agent["error"]["code"] == "agent_not_found"
    assert not (data_dir / "agents" / "coder").exists()
    assert deleted["result"]["agent_id"] == "researcher"
    assert runtime.chat_runs is None
    assert runtime.logger is not None
    with pytest.raises(RuntimeError, match="not started"):
        _ = runtime.storage


@pytest.mark.parametrize("close", ["stop", "aclose", "aclose_fails"])
def test_stub_runtime_lifespan_wires_state_and_closes_services(tmp_path: Path, close: str) -> None:
    preload = Mock()
    speech = SimpleNamespace(preload_configured=preload)
    async_close = close != "stop"
    runtime = (
        _AsyncCloseRuntime(tmp_path, speech=speech, fails=close == "aclose_fails")
        if async_close
        else ServerStubRuntime(tmp_path, speech=speech)
    )
    background = Mock()
    runtime.start_background = background  # type: ignore[method-assign]
    bootstrapped_when_ready: list[tuple[bool, bool]] = []
    on_ready = Mock(
        side_effect=lambda _runtime: bootstrapped_when_ready.append(
            (runtime.bootstrap_activated, background.called)
        )
    )
    closed_when_stopped: list[tuple[bool, bool]] = []
    on_stopped = Mock(
        side_effect=lambda cleanly: closed_when_stopped.append(
            (runtime.stopped or getattr(runtime, "aclose_called", False), cleanly)
        )
    )
    app = create_app(runtime=runtime, on_ready=on_ready, on_stopped=on_stopped)
    engine = _AsyncCloseDeviceFlowEngine()

    with TestClient(app):
        # The ready hook receives the Runtime once, after startup finished.
        on_ready.assert_called_once_with(runtime)
        assert bootstrapped_when_ready == [(True, False)]
        background.assert_called_once_with()
        on_stopped.assert_not_called()
        # A local speech model configured to load at server start begins loading.
        preload.assert_called_once_with()
        assert app.state.chat_runs is runtime.chat_run_manager
        assert app.state.chat_loop is runtime.chat_loop
        assert app.state.command_dispatcher is runtime.command_dispatcher
        assert runtime.bootstrap_activated is True
        app.state.device_flow_engine = engine

    assert engine.aclose_called is True
    assert runtime._extension_notification_publisher is None
    assert runtime._extension_change_publisher is None
    assert runtime._new_tools_publisher is None
    # The stopped hook runs once, after the Runtime closed, and learns whether it
    # closed cleanly. The Runtime logged a failed step, so leaving the lifespan
    # raises nothing that uvicorn would log again.
    assert closed_when_stopped == [(True, close != "aclose_fails")]
    # A runtime with async close is closed that way instead of stopped.
    assert runtime.stopped is not async_close
    assert getattr(runtime, "aclose_called", False) is async_close


def test_server_bind_prefers_explicit_state_then_environment_then_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "settings.json").write_text(
        # The valid port survives next to an invalid Settings key.
        json.dumps({"format_version": 1, "server_port": 8500, "compaction": {"enabled": "yes"}}),
        encoding="utf-8",
    )

    def served_bind(**options: Any) -> JsonObject:
        app = create_app(
            runtime=ServerStubRuntime(data_dir), config=Config(data_dir=data_dir), **options
        )
        with TestClient(app):
            return dict(app.state.server_bind)

    monkeypatch.delenv("VBOT_SERVER_PORT", raising=False)
    from_settings = served_bind()
    monkeypatch.setenv("VBOT_SERVER_PORT", "8600")
    from_environment = served_bind()
    explicit = served_bind(
        server_bind={"listen_host": "0.0.0.0", "listen_port": 9100, "port_source": "cli"}
    )

    assert from_settings == {
        "listen_host": "127.0.0.1",
        "listen_port": 8500,
        "port_source": "settings.server_port",
    }
    assert from_environment == {
        "listen_host": "127.0.0.1",
        "listen_port": 8600,
        "port_source": "VBOT_SERVER_PORT",
    }
    assert explicit == {"listen_host": "0.0.0.0", "listen_port": 9100, "port_source": "cli"}
    (data_dir / "settings.json").write_text("{", encoding="utf-8")
    assert served_bind() == from_environment
    monkeypatch.delenv("VBOT_SERVER_PORT")
    with pytest.raises(ConfigError):
        served_bind()
    assert served_bind(server_bind=explicit) == explicit


@pytest.mark.parametrize(
    ("initiator", "reported"),
    [("tray_quit", "tray_quit"), (None, "unknown"), ("anything else", "unknown")],
)
def test_control_shutdown_requires_secret_and_requests_uvicorn_exit(
    tmp_path: Path, initiator: str | None, reported: str
) -> None:
    requested: list[str] = []
    app = create_app(
        runtime=ServerStubRuntime(tmp_path),
        shutdown_token="local-secret",
        request_shutdown=requested.append,
    )
    headers = {CONTROL_TOKEN_HEADER: "local-secret"}
    if initiator is not None:
        headers[CONTROL_INITIATOR_HEADER] = initiator

    with TestClient(app) as client, client.websocket_connect("/ws") as websocket:
        websocket.receive_json()
        rejected = client.post(CONTROL_SHUTDOWN_PATH)
        accepted = client.post(CONTROL_SHUTDOWN_PATH, headers=headers)
        announced = websocket.receive_json()

    assert rejected.status_code == 404
    assert accepted.status_code == 202
    assert accepted.json() == {"status": "stopping"}
    # The shutdown carries who asked for it, limited to the known initiators,
    # and open app clients learn it before their sockets close.
    assert requested == [reported]
    assert (announced["type"], announced["payload"]) == (
        "server_stopping",
        {"initiator": reported},
    )


def test_statistics_warmup_reconciles_the_index_at_startup(tmp_path: Path) -> None:
    write_bootstrap_marker(tmp_path)
    runtime: Any = ServerStubRuntime(
        tmp_path,
        chat_sessions=ChatSessionManager(tmp_path),
        statistics_index=StatisticsIndex(tmp_path),
        usage_recorder=None,
        agents=SimpleNamespace(list_with_builtins=lambda: []),
        models=SimpleNamespace(pricing_for=lambda _: None),
        projects=SimpleNamespace(list=lambda: [], session_owning_agents=lambda _project_id: []),
    )
    app = create_app(runtime=runtime)

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(asyncio.wait_for, app.state.statistics_warmup_task, 10)

    assert (tmp_path / "statistics" / "session-statistics.sqlite").is_file()


def test_shutdown_ends_the_local_catalog_refresh_without_raising(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tasks: list[asyncio.Task[Any]] = []
    with caplog.at_level(logging.WARNING, logger="vbot.server.app"):
        for fails in (False, True):
            # Each TestClient runs its own Event Loop, so each refresh gets its own Event.
            started = asyncio.Event()

            async def refresh(started: asyncio.Event = started, fails: bool = fails) -> None:
                started.set()
                if fails:
                    raise RuntimeError("refresh boom")
                await asyncio.Event().wait()

            app = create_app(
                runtime=ServerStubRuntime(tmp_path, maybe_refresh_local_catalogs=refresh)
            )
            with TestClient(app) as client:
                assert client.portal is not None
                client.portal.call(started.wait)
                tasks.append(app.state.local_catalog_refresh_task)

    pending, failed = tasks
    assert pending.cancelled()
    assert isinstance(failed.exception(), RuntimeError)
    warnings = [
        record
        for record in caplog.records
        if record.getMessage() == "Local model catalog refresh failed during shutdown"
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None


def test_startup_checks_the_runtime_model_db_before_the_local_catalog_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("local sweep")

    runtime = ServerStubRuntime(tmp_path, maybe_refresh_local_catalogs=refresh)
    monkeypatch.setattr(
        runtime, "start_installation_catalog_restore", lambda: calls.append("restore check")
    )
    monkeypatch.setattr(
        runtime, "start_external_catalog_refresh", lambda: calls.append("native check")
    )
    app = create_app(runtime=runtime)
    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(asyncio.wait_for, app.state.local_catalog_refresh_task, 5)

    # The check sees the runtime Model DB before the sweep can publish a new one.
    assert calls == ["restore check", "native check", "local sweep"]


@pytest.mark.parametrize("timeline", [False, True])
def test_extension_run_events_streams_only_the_current_owned_page_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeline: bool
) -> None:
    run = Run(run_id="run-a", agent_id="participant", session_id="session-a")
    run.emit("model.response", {"text": "visible"})
    identity = ExtensionRegistrationIdentity("alpha", "epoch-a")

    class Groups:
        calls = 0
        retire_during_lookup = False

        async def owned_run(self, group_id: str, run_id: str) -> Any:
            if (group_id, run_id) != ("group-a", "run-a"):
                raise ValueError("foreign run")
            self.calls += 1
            if self.retire_during_lookup:
                registry.current = False
            elif self.calls == 1:
                run.mark_completed(None)
            return SimpleNamespace(run=run)

    class Registry:
        current = True
        host_bound = True

        def is_registration_current(self, candidate: Any) -> bool:
            return self.current and candidate == identity

        def current_page(self, candidate: Any, page_id: str) -> tuple[Any, Path] | None:
            if not self.is_registration_current(candidate) or page_id != "main":
                return None
            return SimpleNamespace(page_id="main"), tmp_path / "index.html"

        def host_for(self, candidate: Any) -> Any:
            if not self.is_registration_current(candidate):
                raise ValueError("stale owner")
            if not self.host_bound:
                raise ExtensionUnavailableError("Extension host is not bound")
            return SimpleNamespace(temporary_agents=groups)

    groups = Groups()
    registry = Registry()
    app = create_app(runtime=ServerStubRuntime(tmp_path / "data", extensions=registry))
    closed = []
    if timeline:

        async def projected_events(state: Any, selected: Any, **kwargs: Any) -> AsyncIterator[str]:
            assert state is app.state
            assert selected is run
            assert kwargs["include_file_urls"] is True
            try:
                yield 'event: timeline_snapshot\ndata: {"items":[],"file_urls":[]}\n\n'
                # A reload while the projector awaits its next snapshot must close
                # the capability stream before that retired projection is exposed.
                registry.current = False
                yield 'event: timeline_update\ndata: {"retired":true}\n\n'
            finally:
                closed.append(True)

        monkeypatch.setattr("server.timeline.sse_timeline", projected_events)
    else:
        from server._streams import _sse_run_events

        async def raw_events(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
            try:
                async for event in _sse_run_events(*args, **kwargs):
                    yield event
                registry.current = False
                yield 'event: model.response\ndata: {"retired":true}\n\n'
            finally:
                closed.append(True)

        monkeypatch.setattr("server._run_routes._sse_run_events", raw_events)

    with TestClient(app) as client:
        url = app.state.file_delivery.open_extension_run(
            extension="alpha",
            page="main",
            epoch="epoch-a",
            group_id="group-a",
            run_id="run-a",
            after_sequence=0,
            timeline=timeline,
        )["url"]
        response = client.get(url)
        registry.current = False
        stale_response = client.get(url)
        registry.current = True
        registry.host_bound = False
        reloading_response = client.get(url)
        registry.host_bound = True
        groups.retire_during_lookup = True
        retired_response = client.get(url)

    assert response.status_code == 200
    assert groups.calls == 2
    assert response.headers["content-type"].startswith("text/event-stream")
    if timeline:
        assert "event: timeline_snapshot" in response.text
        assert "timeline_update" not in response.text
    else:
        assert "event: model.response" in response.text
        assert '"text":"visible"' in response.text
    assert '"file_urls":[]' in response.text
    assert "retired" not in response.text
    assert closed == [True]
    assert stale_response.status_code == 404
    assert reloading_response.status_code == 404
    assert retired_response.status_code == 404


def _rpc_result(client: TestClient, method: str) -> JsonObject:
    response = client.post("/api/rpc", json={"method": method, "params": {}}).json()
    assert response["ok"] is True, response
    return cast(JsonObject, response["result"])


class _AsyncCloseRuntime(ServerStubRuntime):
    def __init__(self, data_dir: Path, *, fails: bool = False, **services: Any) -> None:
        super().__init__(data_dir, **services)
        self.aclose_called = False
        self._fails = fails

    async def aclose(self) -> None:
        self.aclose_called = True
        if self._fails:
            raise RuntimeError("shutdown step failed")


class _AsyncCloseDeviceFlowEngine:
    def __init__(self) -> None:
        self.aclose_called = False

    async def aclose(self) -> None:
        self.aclose_called = True
