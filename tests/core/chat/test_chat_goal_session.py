"""Chat in a Session with a goal: the ``update_goal`` grant and the retained goal note."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.automation.goals import GoalService
from core.chat import ChatMessage, ReplySurface
from core.chat._message_history import effective_compaction_messages
from core.chat.commands import CommandExecutionContext
from core.chat.messages import GoalEvent
from core.runs import GOAL_EVENT_RECORDED_EVENT
from core.sessions import SESSION_GOAL_META_KEY
from core.tools import ToolRegistry, tool_success
from core.tools.availability import TOOL_ACTIVATION_SESSION_GRANT, UPDATE_GOAL_TOOL_NAME
from core.tools.call_tool import register_call_tool
from core.tools.load_tools import register_load_tools_tool
from core.tools.update_goal import register_update_goal_tool
from tests.core.chat.chat_loop_compaction_test_support import auto_compact, compaction_runtime
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubRuntime,
    build_chat_loop,
    session_address,
)

pytestmark = pytest.mark.asyncio

_GOAL_NOTE = 'The user set a goal for this session with /goal:\n"Ship it"\nWhen your turn ends ...'


def _tools() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(
        UPDATE_GOAL_TOOL_NAME,
        "Mark the session goal complete, blocked or paused.",
        {"type": "object", "properties": {"status": {"type": "string"}}},
        lambda _context, _arguments: tool_success({"content": "ok"}),
        open_input_schema=True,
        catalog_visible=False,
        session_scoped=True,
        activation=TOOL_ACTIVATION_SESSION_GRANT,
    )
    return tools


def _set_goal(runtime: Any, session_id: str, status: str | None) -> None:
    if status is None:
        return
    runtime.chat_sessions.mutate_metadata(
        session_address("coder", session_id),
        lambda metadata: metadata.update(
            {SESSION_GOAL_META_KEY: {"objective": "Ship it", "status": status}}
        ),
    )


@pytest.mark.parametrize(
    ("status", "offered"),
    [("active", True), ("blocked", True), ("paused", True), ("complete", False), (None, False)],
)
async def test_update_goal_is_offered_while_the_session_goal_is_open(
    tmp_path: Path, status: str | None, offered: bool
) -> None:
    adapter = StubAdapter([{"content": "Answer", "tool_calls": None}])
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=[])
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=_tools())
    runtime.chat_sessions.create("coder", session_id="goal")
    _set_goal(runtime, "goal", status)
    loop = build_chat_loop(runtime)

    await (await loop.start_run("coder", "Hi", session_id="goal")).wait()

    [request] = adapter.requests
    offered_tools = {tool["name"] for tool in request["kwargs"].get("tools") or []}
    assert (UPDATE_GOAL_TOOL_NAME in offered_tools) is offered


@pytest.mark.parametrize("proxy", [False, True], ids=["direct", "proxy"])
async def test_goal_command_grants_update_goal_in_its_first_run(
    tmp_path: Path, proxy: bool
) -> None:
    responses = [
        {
            "tool_calls": [
                {
                    "id": "complete",
                    "name": "call_tool" if proxy else "update_goal",
                    "arguments": {"name": "update_goal", "arguments": {"status": "complete"}}
                    if proxy
                    else {"status": "complete"},
                }
            ]
        },
        {"content": "Finished", "tool_calls": None},
    ]
    adapter = StubAdapter(responses, on_demand_tools=not proxy)
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=[]),
        adapter=adapter,
        tools=ToolRegistry(),
    )
    session = runtime.chat_sessions.create("coder", session_id="goal")
    loop = build_chat_loop(runtime)
    goals = GoalService(
        sessions=runtime.chat_sessions, run_manager=runtime.chat_run_manager, chat_loop=loop
    )
    register_update_goal_tool(runtime.tools, goals)
    register_load_tools_tool(runtime.tools)
    register_call_tool(runtime.tools)
    try:
        outcome = await goals.execute_command(
            CommandExecutionContext(
                agent_id="coder",
                session_id="goal",
                project_id=None,
                reply_surface=ReplySurface.webui(),
                command_text="/goal Ship <it>",
            ),
            "Ship <it>",
        )
        run = outcome.runs[0].run
        await run.wait()
        goal = await goals.goal(session.address)
        assert goal is not None and goal["status"] == "complete"
        first = {t["name"] for t in adapter.requests[0]["kwargs"]["tools"]}
        assert "update_goal" in first
        if proxy:
            assert "call_tool" in first and "load_tools" in first
            assert all(
                request["kwargs"]["tools"] == adapter.requests[0]["kwargs"]["tools"]
                for request in adapter.requests
            )
        notes = [m for m in session.load() if m.goal_event and m.goal_event.event == "set"]
        assert len(notes) == 1 and '"Ship \\u003cit\\u003e"' in str(notes[0].content)
        events = await runtime.timelines.events(run)
        recorded = [event for event in events if event.type == GOAL_EVENT_RECORDED_EVENT]
        assert [event.payload["id"] for event in recorded] == [notes[0].id]
    finally:
        await goals.aclose()


async def test_goal_command_grants_update_goal_in_an_existing_proxy_epoch(
    tmp_path: Path,
) -> None:
    adapter = StubAdapter(
        [
            {"content": "Ready"},
            {
                "tool_calls": [
                    {
                        "id": "complete",
                        "name": "call_tool",
                        "arguments": {"name": "update_goal", "arguments": {"status": "complete"}},
                    }
                ]
            },
            {"content": "Finished"},
        ],
        on_demand_tools=False,
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=[]),
        adapter=adapter,
        tools=ToolRegistry(),
    )
    session = runtime.chat_sessions.create("coder", session_id="goal")
    loop = build_chat_loop(runtime)
    goals = GoalService(
        sessions=runtime.chat_sessions, run_manager=runtime.chat_run_manager, chat_loop=loop
    )
    register_load_tools_tool(runtime.tools)
    register_call_tool(runtime.tools)
    register_update_goal_tool(runtime.tools, goals)
    try:
        await (await loop.start_run("coder", "Hello", session_id="goal")).wait()
        outcome = await goals.execute_command(
            CommandExecutionContext(
                agent_id="coder",
                session_id="goal",
                project_id=None,
                reply_surface=ReplySurface.webui(),
                command_text="/goal Finish it",
            ),
            "Finish it",
        )
        await outcome.runs[0].run.wait()
        goal = await goals.goal(session.address)
        assert goal is not None and goal["status"] == "complete"
        fixed = adapter.requests[0]["kwargs"]["tools"]
        assert {definition["name"] for definition in fixed} == {"load_tools", "call_tool"}
        assert all(request["kwargs"]["tools"] == fixed for request in adapter.requests)
        assert "update_goal" in str(adapter.requests[1]["messages"])
    finally:
        await goals.aclose()


@pytest.mark.parametrize(("status", "retained"), [("active", True), ("complete", False)])
@pytest.mark.parametrize("typed_note", [False, True], ids=["existing-prefix", "goal-event"])
async def test_compaction_keeps_the_note_of_an_open_goal(
    tmp_path: Path, status: str, retained: bool, typed_note: bool
) -> None:
    runtime = compaction_runtime(tmp_path, tools=_tools())
    session = runtime.chat_sessions.create("coder", session_id="goal")
    _set_goal(runtime, "goal", status)
    note = ChatMessage.note(
        'Session goal: "Ship it"' if typed_note else _GOAL_NOTE,
        goal_event=GoalEvent("set", objective="Ship it", max_turns=30) if typed_note else None,
    )
    session.append_many(
        [
            note,
            ChatMessage.user("Work"),
            ChatMessage.assistant(model="openai/gpt-5.2", content="Done"),
        ]
    )
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Summary", projection=[], compacted_token_count=10
    )
    loop = build_chat_loop(
        runtime, compaction_service=StubCompactionService(should_auto=True, checkpoint=checkpoint)
    )

    await auto_compact(loop, runtime.agents.get("coder"), session, usage={"input_tokens": 90})

    effective = effective_compaction_messages(session.load_active())
    assert any(message.id == note.id for message in effective) is retained
