"""Run controls over RPC: cancel, stop all, tool cancel, controls, Process cancel, Run result."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.chat import ChatMessage, ToolCall
from core.chat.commands import CommandDispatcher
from core.database import write_bootstrap_marker
from core.extensions import ExtensionRegistrationIdentity
from core.extensions.services import ExtensionServiceCatalog, ExtensionServiceError
from core.runs import (
    ChatRunManager,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutionOwner,
    RunInterruptedError,
    RunKind,
    RunNotFoundError,
)
from core.sessions import ChatSession, ChatSessionManager, SessionAddress
from core.subagents.links import link_session
from core.tools import ToolContext, tool_success
from core.tools.process_tree import RunningProcess
from server.access import Principal, bound_principal
from server.events import ServerEventBus
from server.extension_services import bind_application_services
from server.file_delivery import FileDelivery
from server.rpc.errors import (
    RPC_ERROR_COMMAND_NOT_FOUND,
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_RUN_NOT_FOUND,
)
from server.rpc.methods import METHODS
from tests.core.runs.runs_test_support import RunTimelines
from tests.core.sessions.history_fixtures import complete_run
from tests.core.subagents.subagents_test_support import SubAgentHarness
from tests.core.tools.command_manager_helpers import (
    OWNER,
    Harness,
    command_harness,
    format_report,
    turns,
)
from tests.server.rpc.chat_methods_test_support import call, resource_changes
from tests.server.rpc_test_support import JsonObject, StubAdapter, make_state

ADDRESS = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")


async def _hold_until_cancelled(_run: Run) -> str:
    await asyncio.Event().wait()
    return "done"


async def _held_run(address: SessionAddress = ADDRESS) -> tuple[SimpleNamespace, Run]:
    manager = ChatRunManager()
    run = await manager.start(address, _hold_until_cancelled)
    await asyncio.sleep(0)
    return SimpleNamespace(chat_runs=manager, file_delivery=FileDelivery()), run


async def _service_call(state: Any, method: str, **params: Any) -> JsonObject:
    if not hasattr(state, "runtime"):
        state.runtime = SimpleNamespace()
    state.runtime.extension_services = ExtensionServiceCatalog()
    close = bind_application_services(state, METHODS)
    services = state.runtime.extension_services.for_owner(
        ExtensionRegistrationIdentity("fixture", "one"), lambda: None
    )
    try:
        return {"ok": True, "result": await services.execute(method, params)}
    except ExtensionServiceError as error:
        return {"ok": False, "error": {"code": error.code}}
    finally:
        close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True], ids=["failed", "interrupted-subagent"])
async def test_retry_continues_the_latest_unanswered_input_once_in_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delegated: bool
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    sessions = state.runtime.chat_sessions
    session = sessions.create("coder", session_id="session-one")
    parent_source = None
    if delegated:
        parent = sessions.create("coder", session_id="parent")
        link_session(
            sessions,
            ADDRESS,
            subagent_id="sub-1",
            parent=parent.address,
            run_id="parent-run",
            tool_call_id="delegate",
            tool_call_index=0,
        )
        parent_source = Run(
            run_id="parent-run",
            agent_id="coder",
            session_id=parent.id,
            expected_session_generation_id=parent.generation_id,
        ).capture_continuation_source()

    async def fail(run: Run) -> None:
        await session.for_run(run.id).append_many_async(
            [ChatMessage.user("Original task")],
            subagent_reply_target="parent" if delegated else None,
        )
        if delegated:
            raise RunInterruptedError("network")
        raise RuntimeError("unavailable")

    original = await state.chat_runs.start(
        ADDRESS,
        fail,
        admission=RunAdmission(
            run_kind=RunKind.SUBAGENT if delegated else RunKind.USER, parent_source=parent_source
        ),
    )
    await original.wait_settled()
    target = {"agent_id": "coder", "session_id": session.id}
    params = {**target, "expected_generation_id": session.generation_id, "run_id": original.id}

    async def click() -> JsonObject:
        with bound_principal(Principal("host")):
            return await call(state, "chat.retry", **params)

    with bound_principal(Principal("host"), agent_cli=True):
        assert not (await call(state, "chat.retry", **params))["ok"]
    with bound_principal(Principal("host")):
        page = (await call(state, "chat.timeline", **target))["result"]
        assert page["retry_run_id"] == original.id
        delta = await call(state, "chat.timeline", **target, after=page["next_after"])
        assert delta["result"]["retry_run_id"] == original.id
        stale = {**params, "expected_generation_id": "replaced"}
        assert not (await call(state, "chat.retry", **stale))["ok"]
        try:
            attempts = await asyncio.gather(click(), click())
            accepted = [item["result"] for item in attempts if item["ok"]]
            assert len(accepted) == 1, attempts
            retry = state.chat_runs.get(accepted[0]["run_id"])
            assert retry.run_kind == (RunKind.SUBAGENT if delegated else RunKind.SYSTEM)
            assert (retry.parent_source is not None) == delegated
        finally:
            adapter.release.set()
        await retry.wait()
        assert not (await call(state, "chat.retry", **params))["ok"]
        assert (await call(state, "chat.timeline", **target))["result"]["retry_run_id"] is None
    messages = session.load()
    assert [m.content for m in messages if m.role == "user"] == ["Original task"]
    assert len(adapter.requests) == 1
    assert "Original task" in str(adapter.requests[0]["messages"])
    assert "Try again" in str(adapter.requests[0]["messages"])
    (answer,) = [m for m in messages if m.role == "assistant"]
    assert answer.content == "OK"
    assert answer.subagent_reply_target == ("parent" if delegated else None)


@pytest.mark.asyncio
async def test_cancel_stops_the_run_during_a_tool_and_ignores_its_late_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(
        stream_deltas=[
            [
                {"type": "reasoning_delta", "text": "Need slow work."},
                {"type": "tool_call_delta", "id": "call_slow", "name_delta": "slow_tool"},
                {
                    "type": "tool_call_delta",
                    "id": "call_slow",
                    "arguments_delta": '{"value":"late"}',
                },
                {"type": "finish", "reason": "tool_calls"},
            ],
            [
                {"type": "content_delta", "text": "Should not be requested"},
                {"type": "finish", "reason": "stop"},
            ],
        ]
    )
    state = make_state(tmp_path, adapter)
    timelines = RunTimelines(state.chat_runs)
    runtime = state.runtime
    slow_tool_started = asyncio.Event()
    release_tool = asyncio.Event()
    tool_results: list[JsonObject] = []

    async def slow_tool(context: ToolContext, arguments: JsonObject) -> JsonObject:
        slow_tool_started.set()
        while not context.is_cancelled():
            await asyncio.sleep(0)
        await release_tool.wait()
        result = tool_success({"value": arguments["value"]})
        tool_results.append(result)
        return result

    runtime.tools.register("slow_tool", "Slow tool.", {"type": "object"}, slow_tool)
    runtime.chat_sessions.create("coder", session_id="session-one")
    stream_response = await call(
        state, "chat.stream", agent_id="coder", session_id="session-one", content="Start"
    )
    await slow_tool_started.wait()

    cancel_response = await call(state, "chat.cancel", run_id=stream_response["result"]["run_id"])
    release_tool.set()
    await asyncio.sleep(0)

    run = state.chat_runs.get(stream_response["result"]["run_id"])
    events = await timelines.events(run)
    messages = runtime.chat_sessions.get(ADDRESS).load()
    assert cancel_response["result"]["status"] == "cancelled"
    assert [event.type for event in events if event.type != "provider_request_status"] == [
        "run_started",
        "user_message_persisted",
        "reasoning_delta",
        "tool_call_delta",
        "reasoning",
        "assistant_output",
        "model_step_usage",
        "tool_call_started",
        "run_cancelled",
    ]
    tool_delta = next(event for event in events if event.type == "tool_call_delta")
    assert tool_delta.payload == {
        "tool_call_id": "call_slow",
        "name_delta": "slow_tool",
        "arguments_delta": '{"value":"late"}',
        "preview_arguments": {"value": "late"},
    }
    assert [message.role for message in messages] == ["note", "user", "assistant", "run_summary"]
    assert str(messages[0].content).startswith('[reply-surface] {"kind":"webui"}')
    assert messages[-1].status == "cancelled"
    with bound_principal(Principal("host")):
        page = await call(state, "chat.timeline", agent_id="coder", session_id="session-one")
        assert page["result"]["retry_run_id"] is None
    assert messages[-1].timing is not None
    assert tool_results == []
    assert len(adapter.stream_requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", [False, True], ids=["accessor", "extension"])
@pytest.mark.parametrize(("params", "reason"), [({"reason": "user"}, "user"), ({}, None)])
async def test_cancel_records_the_optional_reason_on_the_run(
    params: JsonObject, reason: str | None, extension: bool
) -> None:
    state, run = await _held_run()

    response = await (_service_call if extension else call)(
        state, "chat.cancel", run_id=run.id, **params
    )

    if extension and reason == "user":
        assert response["error"]["code"] == RPC_ERROR_INVALID_REQUEST
        assert not run.cancel_requested
        await state.chat_runs.cancel(run.id)
        return

    assert response["result"]["status"] == "cancelled"
    assert run.cancel_reason == reason
    assert run.cancel_initiator == ("extension" if extension else "rpc")


@pytest.mark.asyncio
@pytest.mark.parametrize("project_id", [None, "project"])
async def test_cancel_tool_call_cancels_only_that_tool_call(project_id: str | None) -> None:
    state, run = await _held_run(SessionAddress(project_id, "coder", "session-one"))
    aborted: list[str] = []
    run.register_tool_cancel("tool-1", lambda: aborted.append("tool-1"))
    try:
        owner = "coder@project" if project_id else "coder"
        for wrong in ("other", "coder@elsewhere", "coder" if project_id else "coder@project"):
            refused = await call(
                state, "chat.cancel_tool_call", agent_id=wrong, run_id=run.id, tool_call_id="tool-1"
            )
            assert refused["error"]["code"] == RPC_ERROR_RUN_NOT_FOUND
            assert not run.tool_call_cancelled("tool-1")
            assert aborted == []
        response = await call(
            state, "chat.cancel_tool_call", agent_id=owner, run_id=run.id, tool_call_id="tool-1"
        )

        assert response == {"ok": True, "result": {"ok": True}}
        assert aborted == ["tool-1"]
        assert run.tool_call_cancelled("tool-1") is True
        assert run.cancel_requested is False
    finally:
        run.request_cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_id", "tool_call_id", "missing"),
    [("missing-run", "tool-1", "missing-run"), (None, "tool-missing", "tool-missing")],
)
async def test_cancel_tool_call_reports_an_unknown_run_or_tool_call(
    run_id: str | None, tool_call_id: str, missing: str
) -> None:
    state, run = await _held_run()
    try:
        response = await call(
            state, "chat.cancel_tool_call", run_id=run_id or run.id, tool_call_id=tool_call_id
        )

        assert response["ok"] is False
        assert response["error"]["code"] == RPC_ERROR_RUN_NOT_FOUND
        assert missing in response["error"]["message"]
        assert run.cancel_requested is False
    finally:
        run.request_cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "waiting_goal", "generation"),
    [(False, False, None), (True, False, None), (False, True, "current"), (False, True, "old")],
    ids=["accessor", "extension", "waiting-goal", "replaced-session"],
)
async def test_stop_all_stops_the_session_tree_and_reports_how_much_it_stopped(
    extension: bool,
    waiting_goal: bool,
    generation: str | None,
) -> None:
    stopped: list[SessionAddress] = []
    stop_options: list[dict[str, str]] = []

    async def stop_tree(address: SessionAddress, **options: str) -> int:
        if generation:
            with pytest.raises(RunAdmissionBlockedError):
                async with manager.session_admission_guard(address):
                    pytest.fail("Session could be replaced during Stop all")
        stopped.append(address)
        stop_options.append(options)
        return 0 if waiting_goal else 3

    async def stop_from_command(address: SessionAddress) -> int:
        return await stop_tree(address)

    pause_goal = AsyncMock(return_value=waiting_goal)
    goals: Any = SimpleNamespace(pause_for_stop=pause_goal)
    manager = ChatRunManager()
    get_session = AsyncMock(return_value=SimpleNamespace(generation_id="current"))
    state = SimpleNamespace(
        chat_runs=manager,
        runtime=SimpleNamespace(
            subagents=SimpleNamespace(stop_tree=stop_tree),
            chat_sessions=SimpleNamespace(get_async=get_session),
        ),
        command_dispatcher=CommandDispatcher(manager, stop_all=stop_from_command, goals=goals),
    )

    response = await (_service_call if extension else call)(
        state,
        "chat.stop_all",
        agent_id="builder@vbot",
        session_id="s1",
        **({"expected_generation_id": generation} if generation else {}),
    )

    address = SessionAddress(project_id="vbot", agent_id="builder", session_id="s1")
    if generation:
        get_session.assert_awaited_once_with(address)
    if generation == "old":
        assert response["error"]["code"] == RPC_ERROR_DOMAIN
        assert not stopped
        pause_goal.assert_not_awaited()
        return
    assert response == {"ok": True, "result": {"ok": True, "stopped": 1 if waiting_goal else 3}}
    assert stopped == [address]
    assert stop_options == [
        {"reason": "extension_cancelled", "initiator": "extension_stop_all"} if extension else {}
    ]
    if extension:
        pause_goal.assert_not_awaited()
    else:
        pause_goal.assert_awaited_once_with(address)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "failure"),
    [("turn", None), ("tree", None), ("tree", RunNotFoundError), ("tree", asyncio.CancelledError)],
)
async def test_subagent_stop_withdraws_only_the_listed_send_and_protects_its_successor(
    tmp_path: Path, scope: str, failure: type[BaseException] | None
) -> None:
    harness = SubAgentHarness(tmp_path)
    manager = harness.manager
    goals: Any = SimpleNamespace(pause_for_stop=AsyncMock(return_value=False))
    state = SimpleNamespace(
        runtime=SimpleNamespace(subagents=harness.coordinator),
        command_dispatcher=CommandDispatcher(
            manager, stop_all=harness.coordinator.stop_tree, goals=goals
        ),
        event_bus=ServerEventBus(),
    )
    try:
        child = await harness.spawn()
        await harness.settle()
        address = harness.subagent_session(child["id"])
        generation = harness.sessions.get(address).generation_id
        target = {"agent_id": address.agent_id, "session_id": address.session_id, "id": child["id"]}
        params = {**target, "expected_generation_id": generation, "scope": scope}
        async with manager.pause_queue(address):
            human = await manager.enqueue(address, _hold_until_cancelled)
            for content in ("selected", "successor"):
                sent = await harness.call({"action": "send", "id": child["id"], "content": content})
                assert sent["ok"]
            _, selected, successor = manager.list_queued(
                address.agent_id, address.session_id, project_id=address.project_id
            )
            inspection = (await call(state, "subagent.inspect", **target))["result"]
            assert inspection["generation_id"] == generation
            assert inspection["status"] == "queued"
            assert inspection["item_id"] == selected.item_id
            request = {**params, "item_id": selected.item_id}
            with bound_principal(Principal("host"), agent_cli=True):
                refused = await call(state, "subagent.stop", **request)
                assert refused["error"]["code"] == "access_denied"
            with bound_principal(Principal("host")):
                for stale in ({"expected_generation_id": "other"}, {"id": "other"}):
                    refused = await call(state, "subagent.stop", **{**request, **stale})
                    assert refused["error"]["code"] == RPC_ERROR_RUN_NOT_FOUND
                assert not selected.future.done()
                assert not resource_changes(state, "queue")
                goals.pause_for_stop.side_effect = failure
                if failure is asyncio.CancelledError:
                    with pytest.raises(asyncio.CancelledError):
                        await call(state, "subagent.stop", **request)
                elif failure:
                    failed = await call(state, "subagent.stop", **request)
                    assert failed["error"]["code"] == RPC_ERROR_RUN_NOT_FOUND
                else:
                    assert (await call(state, "subagent.stop", **request))["result"]["stopped"] == 1
                goals.pause_for_stop.side_effect = None
                assert selected.future.cancelled()
                assert (await call(state, "subagent.stop", **request))["result"]["stopped"] == 0
                assert resource_changes(state, "queue") == [
                    {
                        "kind": "queue",
                        "scope": {
                            "project_id": address.project_id,
                            "agent_id": address.agent_id,
                            "session_id": address.session_id,
                        },
                    }
                ]
                assert not human.future.done() and not successor.future.done()
                inspection = (await call(state, "subagent.inspect", **target))["result"]
                assert inspection["item_id"] == successor.item_id
                assert goals.pause_for_stop.await_count == int(scope == "tree")

        run = await human.future
        await run.wait_admitted()
        with bound_principal(Principal("host")):
            assert (await call(state, "subagent.stop", **request))["result"]["stopped"] == 0
            assert not run.cancel_requested
            assert (await call(state, "subagent.stop", **params, run_id=run.id))["result"][
                "stopped"
            ] == 1
            assert run.cancel_reason == "user"
            assert (await successor.future).id != run.id
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_extension_cannot_cancel_an_owned_user_run_through_stop_all() -> None:
    state, run = await _held_run()
    run.execution_owner = RunExecutionOwner("fixture", "group", "one", "generation", "epoch")
    run.accessor_input_id = "user-input"
    stop_tree = AsyncMock(return_value=1)
    state.runtime = SimpleNamespace(subagents=SimpleNamespace(stop_tree=stop_tree))
    try:
        for method, params in (
            ("chat.cancel", {"run_id": run.id}),
            ("chat.stop_all", {"agent_id": run.agent_id, "session_id": run.session_id}),
        ):
            response = await _service_call(state, method, **params)
            assert response == {"ok": False, "error": {"code": "access_denied"}}
        assert not run.cancel_requested
        stop_tree.assert_not_awaited()
    finally:
        await state.chat_runs.aclose()


@pytest.mark.asyncio
async def test_work_projects_the_complete_exact_session_scope_without_history() -> None:
    inspected: list[SessionAddress] = []

    async def work_snapshot(
        address: SessionAddress, *, include_entries: bool = False
    ) -> JsonObject:
        inspected.append(address)
        assert include_entries is True
        return {"run_active": False, "background_work_running": True, "running": []}

    state = SimpleNamespace(
        runtime=SimpleNamespace(subagents=SimpleNamespace(work_snapshot=work_snapshot))
    )
    response = await call(state, "chat.work", agent_id="builder@vbot", session_id="s1")
    assert response == {
        "ok": True,
        "result": {"run_active": False, "background_work_running": True, "running": []},
    }
    assert inspected == [SessionAddress("vbot", "builder", "s1")]
    refused = await call(state, "chat.work", agent_id="builder@vbot", session_id="s1", after="old")
    assert refused["error"]["code"] == RPC_ERROR_INVALID_REQUEST


@pytest.mark.asyncio
async def test_work_lists_descendant_and_command_addresses_without_timeline_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = SubAgentHarness(tmp_path)
    harness.parent = harness.sessions.create("parent", project_id="vbot", session_id="root").address
    child = harness.sessions.create("worker", project_id="vbot", session_id="child").address
    deep = harness.sessions.create("worker", project_id="vbot", session_id="deep").address
    for address, parent, subagent_id in (
        (child, harness.parent, "sub-child"),
        (deep, child, "sub-deep"),
    ):
        link_session(
            harness.sessions,
            address,
            subagent_id=subagent_id,
            parent=parent,
            run_id="original",
            tool_call_id=None,
            tool_call_index=None,
        )

    def no_history(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Activity must not load conversation pages")

    monkeypatch.setattr(ChatSession, "read_chat_history_snapshot", no_history)
    (tmp_path / "commands").mkdir()
    try:
        async with command_harness(tmp_path / "commands") as commands:
            harness.use_commands(commands.manager)
            active = await harness.manager.start(deep, _hold_until_cancelled)
            await active.wait_admitted()
            command_id, _ = await commands.launch(owner=deep, description="Build")
            commands.manager.to_background(command_id, deliver=True)
            unrelated_id, _ = await commands.launch(
                owner=SessionAddress("other", "worker", "child")
            )
            commands.manager.to_background(unrelated_id, deliver=True)
            state = SimpleNamespace(runtime=SimpleNamespace(subagents=harness.coordinator))
            response = await call(state, "chat.work", agent_id="parent@vbot", session_id="root")
            assert response["ok"] is True
            result = response["result"]
            assert result["run_active"] is False
            assert result["background_work_running"] is True
            entries = {entry["id"]: entry for entry in result["running"]}
            assert set(entries) == {"sub-deep", command_id}
            assert entries["sub-deep"] == {
                "kind": "subagent",
                "id": "sub-deep",
                "label": "",
                "status": "running",
                "agent_id": "worker",
                "session_id": "deep",
                "project_id": "vbot",
                "subagent_id": "sub-deep",
                "parent_id": "sub-child",
                "run_id": active.id,
                "generation_id": harness.sessions.get(deep).generation_id,
                "item_id": None,
                "reply_target": "parent",
                "tool_name": None,
            }
            assert entries[command_id] == {
                "kind": "command",
                "id": command_id,
                "label": "Build",
                "status": "running",
                "still_running": False,
                "agent_id": "worker",
                "session_id": "deep",
                "project_id": "vbot",
                "subagent_id": "sub-deep",
                "direct_subagent_id": "sub-child",
            }
    finally:
        await harness.close()


def _commands_state(commands: Harness) -> SimpleNamespace:
    return SimpleNamespace(runtime=SimpleNamespace(command_manager=commands.manager))


async def _background_command(commands: Harness) -> tuple[str, Any]:
    command_id, process = await commands.launch()
    commands.manager.to_background(command_id, deliver=True)
    return command_id, process


@pytest.mark.asyncio
async def test_stop_command_stops_a_background_command_for_the_user(tmp_path: Path) -> None:
    async with command_harness(tmp_path) as commands:
        state = _commands_state(commands)
        running, _process = await _background_command(commands)
        ended, process = await _background_command(commands)
        process.exit(0)
        await commands.finish(ended)
        # Its shell exited while a server it started still runs; its result
        # was delivered then.
        lingering, shell = await _background_command(commands)
        shell.exit(0, leftovers=[RunningProcess(20_001, "node")])
        await commands.advance(3.25)
        delivered = list(commands.sink.bodies)
        output = await call(
            state, "chat.command_output", session_id=OWNER.session_id, command_id=lingering
        )
        assert output["result"]["processes"] == ["node (pid 20001)"]

        async def stop(command_id: str) -> JsonObject:
            return await call(
                state, "chat.stop_command", session_id=OWNER.session_id, command_id=command_id
            )

        stopped = await stop(running)
        report = await commands.finish(running)
        late = await stop(ended)
        server_stopped = await stop(lingering)
        lingering_report = commands.manager.report(lingering)

    assert stopped == {"ok": True, "result": {"stopped": True, "status": "stopped"}}
    assert (report.status, report.stop_reason) == ("stopped", "user")
    # The Agent learns that the user stopped it.
    assert commands.sink.bodies == [*delivered, format_report(report)]
    # A command that had ended keeps its own end.
    assert late == {"ok": True, "result": {"stopped": False, "status": "completed"}}
    assert commands.manager.report(ended).status == "completed"
    # The processes it left running are stopped; it keeps its end, and nothing
    # more is delivered.
    assert server_stopped == {"ok": True, "result": {"stopped": True, "status": "completed"}}
    assert (lingering_report.finished, lingering_report.still_running) == (True, ())


@pytest.mark.asyncio
async def test_command_output_reads_the_status_and_the_newest_200_lines(tmp_path: Path) -> None:
    async with command_harness(tmp_path) as commands:
        state = _commands_state(commands)
        command_id, process = await _background_command(commands)
        process.write("".join(f"line {index}\n" for index in range(1, 206)))
        await turns()

        response = await call(
            state, "chat.command_output", session_id=OWNER.session_id, command_id=command_id
        )

    assert response["ok"] is True, response
    assert (response["result"]["status"], response["result"]["still_running"]) == (
        "running",
        False,
    )
    lines = response["result"]["output"].splitlines()
    assert (len(lines), lines[0], lines[-1]) == (200, "line 6", "line 205")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.stop_command", "chat.command_output"])
@pytest.mark.parametrize("case", ["unknown", "other-session", "foreground"])
async def test_command_rpcs_see_only_the_sessions_background_commands(
    tmp_path: Path, method: str, case: str
) -> None:
    async with command_harness(tmp_path) as commands:
        state = _commands_state(commands)
        command_id, _process = await commands.launch()
        if case != "foreground":
            commands.manager.to_background(command_id, deliver=True)
        session_id = "session-other" if case == "other-session" else OWNER.session_id
        requested = "cmd_unknown" if case == "unknown" else command_id

        response = await call(state, method, session_id=session_id, command_id=requested)
        status = commands.manager.report(command_id).status

    assert response["ok"] is False
    assert response["error"]["code"] == RPC_ERROR_COMMAND_NOT_FOUND
    assert status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "unsupported"),
    [
        ("chat.cancel", {"run_id": "any", "tool_call_id": "tool-1"}, "tool_call_id"),
        (
            "chat.cancel_tool_call",
            {"agent_id": "coder", "run_id": "any", "tool_call_id": "tool-1", "extra": True},
            "extra",
        ),
        ("chat.stop_all", {"agent_id": "coder", "session_id": "s1", "run_id": "any"}, "run_id"),
        (
            "chat.stop_command",
            {"agent_id": "coder", "session_id": "s1", "command_id": "cmd_one"},
            "agent_id",
        ),
        (
            "chat.command_output",
            {"session_id": "s1", "command_id": "cmd_one", "lines": 10},
            "lines",
        ),
    ],
)
async def test_run_controls_reject_unsupported_params(
    method: str, params: JsonObject, unsupported: str
) -> None:
    response = await call(SimpleNamespace(), method, **params)

    assert response["ok"] is False
    assert response["error"]["code"] == RPC_ERROR_INVALID_REQUEST
    assert unsupported in response["error"]["message"]


@pytest.mark.asyncio
async def test_control_run_validates_the_full_address_and_returns_authoritative_state() -> None:
    run = Run(run_id="run-control", agent_id="builder", project_id="vbot", session_id="s1")
    run.set_compaction_state("idle")
    state = SimpleNamespace(chat_runs=SimpleNamespace(get=lambda _id: run))
    params = {"agent_id": "builder@vbot", "session_id": "s1", "run_id": run.id, "action": "compact"}
    for changed in (
        {"agent_id": "builder"},
        {"session_id": "other"},
        {"action": "unknown"},
        {"tool_call_id": "unexpected"},
    ):
        assert (await call(state, "chat.control_run", **{**params, **changed}))["ok"] is False
    assert run.compaction_state == "idle"

    response = await call(state, "chat.control_run", **params)
    assert response["result"]["controls"]["compaction"] == "pending"

    run.begin_tool_call("call-one")
    handed_off: list[str] = []

    def background(reason: str) -> bool:
        handed_off.append(reason)
        return True

    run.register_tool_background("call-one", background)
    background_params = {**params, "action": "background_tool", "tool_call_id": "call-one"}
    response = await call(state, "chat.control_run", **background_params)
    assert response["result"]["controls"]["background_tool_call_ids"] == []
    assert handed_off == ["user"]
    # A retired action and a cancelled Run offer no controls any more.
    assert (await call(state, "chat.control_run", **background_params))["ok"] is False
    run.request_cancel()
    assert (await call(state, "chat.control_run", **params))["ok"] is False


@pytest.mark.asyncio
async def test_run_result_reads_the_exact_run_after_the_session_continued(tmp_path: Path) -> None:
    write_bootstrap_marker(tmp_path)
    manager = ChatSessionManager(tmp_path)
    try:
        timing = {
            "started_at": "2026-09-11T10:00:00Z",
            "completed_at": "2026-09-11T10:00:01Z",
            "duration_ms": 1000,
        }
        session = manager.create("joel", project_id="project")
        for run_id, answer in (("first", "Which option?"), ("second", "Already continued")):
            session = session.start_run(run_id)
            session.append(ChatMessage.assistant(model="test/model", content=answer))
            complete_run(
                session,
                ChatMessage.run_summary(
                    run_id=run_id, status="completed", timing=timing, iteration_count=1
                ),
            )
        interrupted = session.start_run("interrupted")
        interrupted.append(ChatMessage.assistant(model="test/primary", content="Checking"))
        interrupted.append(
            ChatMessage.assistant(
                model="test/fallback",
                content=None,
                tool_calls=[ToolCall(id="read-one", name="read", arguments={})],
            )
        )
        manager.recover_interrupted_runs()
        state, live = await _held_run(session.address)
        state.runtime = SimpleNamespace(chat_sessions=manager)
        target = {"agent_id": "joel@project", "session_id": session.id, "run_id": "first"}

        response = await call(state, "chat.run_result", **target)
        missing = await call(state, "chat.run_result", **{**target, "run_id": "missing"})
        wrong_scope = await call(state, "chat.run_result", **{**target, "agent_id": "joel"})

        assert response["result"] == {
            "run_id": "first",
            "found": True,
            "content": "Which option?",
            "truncated": False,
        }
        assert missing["result"]["found"] is False
        assert wrong_scope["ok"] is False
        try:
            active = await call(
                state, "chat.run_result", **{**target, "run_id": live.id}, include_live=True
            )
            assert active["result"]["status"] == "running"
            assert active["result"]["sse_url"] == f"/api/runs/{live.id}/events"
            persisted = await call(state, "chat.run_result", **target, include_live=True)
            assert persisted["result"]["status"] == "completed"
            assert persisted["result"]["content"] == "Which option?"
            assert persisted["result"]["timing"]["duration_ms"] == timing["duration_ms"]
            saved = await call(
                state, "chat.run_result", **{**target, "run_id": "interrupted"}, include_live=True
            )
            assert saved["result"]["content"] == "Checking"
            assert saved["result"]["model"] == "test/fallback"
        finally:
            await state.chat_runs.cancel(live.id)
        cancelled = await call(
            state, "chat.run_result", **{**target, "run_id": live.id}, include_live=True
        )
        assert cancelled["result"]["events"][-1]["type"] == "run_cancelled"

        async def finish(_run: Run) -> ChatMessage:
            return ChatMessage.assistant(model="test/model", content="x" * 7000)

        finished = await state.chat_runs.start(session.address, finish)
        await finished.wait()
        retained = await call(
            state, "chat.run_result", **{**target, "run_id": finished.id}, include_live=True
        )
        assert retained["result"]["status"] == "completed"
        assert retained["result"]["message"]["content"] == "x" * 7000
        wrong = await call(
            state,
            "chat.run_result",
            **{**target, "run_id": finished.id, "agent_id": "joel"},
            include_live=True,
        )
        assert wrong["ok"] is False
    finally:
        manager.close()
