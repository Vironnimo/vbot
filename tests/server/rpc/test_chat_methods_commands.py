"""Slash commands over ``chat.send`` / ``chat.stream``.

The RPC layer only routes a prepared command to Chat's command dispatcher and
projects the neutral outcome (reply, output hint, data, navigation, resource
changes, or a primary Run). Command workflows are Chat contracts tested under
``tests/core/chat/``; the real-stack ``/new`` and ``/compact`` tests below check
the RPC responses around the stores and the Compaction Run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import pytest

from core.chat import (
    ChatMessage,
    CommandDispatcher,
    CommandExecutionContext,
    CommandFeedback,
    CommandNavigation,
    CommandOutcome,
    CommandResourceChange,
    ExtensionCommandContext,
    PreparedCommand,
    ReplySurface,
)
from core.chat.errors import ChatError
from core.runs import ChatRunManager
from core.sessions import SessionAddress
from tests.server.rpc.chat_methods_test_support import (
    _RecordingLoop,
    call,
    chat_state,
    resource_changes,
)
from tests.server.rpc_test_support import (
    JsonObject,
    RecordingCompactionService,
    StubAdapter,
    make_state,
)

WEBUI = ReplySurface.webui()


def test_transport_layers_do_not_own_command_workflows() -> None:
    root = Path(__file__).parents[3]
    chat_source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            root / "server" / "rpc" / "chat_methods.py",
            root / "server" / "rpc" / "_chat_input.py",
        )
    )
    channel_source = (root / "core" / "channels" / "engine.py").read_text(encoding="utf-8")
    combined = f"{chat_source}\n{channel_source}"

    for forbidden in (
        "Command" + "Action",
        "Command" + "Handled",
        "Dispatch" + "Result",
        "_handle_command_" + "action",
        "unsupported command " + "action",
    ):
        assert forbidden not in combined
    for server_owned_workflow in (
        "HANDOFF_FRAGMENT_NAME",
        "AGENT_TAKEOVER_NOTE",
        "_build_handoff_prompt",
        "learn_brief",
        "_session_move_block_reason",
    ):
        assert server_owned_workflow not in chat_source
    for command in ("compact", "handoff", "learn", "reflect", "new", "rename", "model"):
        assert f'case "{command}"' not in combined


# ---------------------------------------------------------------------------
# Routing and outcome projection
# ---------------------------------------------------------------------------


class _NoticeDispatcher(CommandDispatcher):
    def __init__(self) -> None:
        super().__init__(ChatRunManager())
        self.calls: list[tuple[str, str, str, ReplySurface]] = []

    @override
    async def execute(
        self, prepared: PreparedCommand, context: CommandExecutionContext
    ) -> CommandOutcome:
        self.calls.append(
            (context.agent_id, context.session_id, f"/{prepared.name}", context.reply_surface)
        )
        return CommandOutcome(
            command=prepared.name, feedback=CommandFeedback(kind="notice", text="Run cancelled.")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.send", "chat.stream"])
async def test_slash_command_is_executed_instead_of_starting_a_run(method: str) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)
    state.command_dispatcher = _NoticeDispatcher()

    response = await call(
        state,
        method,
        agent_id="agent-1",
        session_id="session-1",
        content="/stop",
        reply_surface="tui",
    )

    assert response == {
        "ok": True,
        "result": {
            "command_handled": True,
            "reply": "Run cancelled.",
            "output": "toast",
            "session_id": "session-1",
        },
    }
    assert state.command_dispatcher.calls == [("agent-1", "session-1", "/stop", ReplySurface.tui())]
    assert loop.start_calls == []

    # The command must never reach the dispatcher of a managed Session.
    state.runtime.chat_sessions.temporary_binding = lambda _address: SimpleNamespace(config={})
    refused = await call(state, method, agent_id="agent-1", session_id="session-1", content="/stop")
    assert refused["error"]["code"] == "access_denied"
    assert len(state.command_dispatcher.calls) == 1


def _session_offer_outcome(
    context: ExtensionCommandContext, argument: str | None
) -> CommandOutcome:
    return CommandOutcome(
        command="workflow",
        feedback=CommandFeedback(kind="notice", text="Session is ready."),
        navigation=CommandNavigation(
            kind="offer_session", agent_id="reviewer", session_id="session-two", project_id="vbot"
        ),
    )


def _page_outcome(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
    return CommandOutcome(
        command="workflow",
        feedback=CommandFeedback(kind="notice", text="Workflow is ready."),
        navigation=CommandNavigation(
            kind="open_extension_page", extension="fixture", page="overview", route="items/one"
        ),
    )


async def _detail_outcome(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
    # A change reported while running and again in the outcome is published once.
    # (Async so the report reaches the bus on the Event Loop, not from a worker.)
    change = CommandResourceChange(kind="commands")
    context.report_change(change)
    return CommandOutcome(
        command="workflow",
        feedback=CommandFeedback(kind="detail", text=f"Workflow {argument} ready."),
        resource_changes=(change,),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "result", "changes"),
    [
        pytest.param(
            _detail_outcome,
            {
                "command_handled": True,
                "reply": "Workflow review ready.",
                "output": "transient",
                "session_id": "session-1",
            },
            [{"kind": "commands"}],
            id="detail",
        ),
        pytest.param(
            _page_outcome,
            {
                "command_handled": True,
                "reply": "Workflow is ready.",
                "output": "action",
                "session_id": "session-1",
                "data": {
                    "command": "workflow",
                    "navigation": {
                        "kind": "open_extension_page",
                        "extension": "fixture",
                        "page": "overview",
                        "route": "items/one",
                    },
                },
            },
            [],
            id="extension-page",
        ),
        pytest.param(
            _session_offer_outcome,
            {
                "command_handled": True,
                "reply": "Session is ready.",
                "output": "action",
                "session_id": "session-1",
                "data": {
                    "command": "workflow",
                    "session_id": "session-two",
                    "agent_id": "reviewer@vbot",
                },
            },
            [],
            id="session-offer",
        ),
    ],
)
async def test_command_outcome_is_projected_generically(
    handler: Any, result: JsonObject, changes: list[JsonObject]
) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)
    state.command_dispatcher.register_extension_command(
        "fixture",
        name="workflow",
        description="Start the workflow.",
        handler=handler,
        page_ids=frozenset({"overview"}),
    )

    response = await call(
        state, "chat.stream", agent_id="agent-1", session_id="session-1", content="/workflow review"
    )

    assert response == {"ok": True, "result": result}
    assert resource_changes(state, "commands") == changes
    assert loop.start_calls == []


# ---------------------------------------------------------------------------
# Built-in commands on the real stack
# ---------------------------------------------------------------------------


async def _occupy(state: SimpleNamespace, session_id: str = "session-one") -> Any:
    started = asyncio.Event()
    release = asyncio.Event()

    async def execute(_run: Any) -> str:
        started.set()
        await release.wait()
        return "done"

    run = await state.chat_runs.start(
        SessionAddress(project_id=None, agent_id="coder", session_id=session_id), execute
    )
    await started.wait()
    return run, release


@pytest.mark.asyncio
@pytest.mark.parametrize("project_id", [None, "vbot"])
async def test_side_chat_action_names_its_own_address_and_keeps_the_source_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_id: str | None
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    source = state.runtime.chat_sessions.create("coder", session_id="main", project_id=project_id)
    agent = "coder@vbot" if project_id else "coder"
    if project_id is None:
        state.runtime.agents.update("coder", current_session_id=source.id)
    draft = await call(state, "chat.stream", agent_id=agent, session_id=source.id, content="/btw")
    assert draft["result"]["data"]["navigation"] == {
        "kind": "open_side_chat_draft",
        "source_generation_id": source.generation_id,
        "agent_id": "coder",
        "project_id": project_id,
        "session_id": source.id,
    }
    assert state.runtime.chat_sessions.list_addresses(project_id) == [source.address]
    assert not resource_changes(state)
    if project_id:
        await state.runtime.chat_sessions.fork(source.address, side_chat_note="Side context")
    response = await call(
        state,
        "chat.stream",
        agent_id=agent,
        session_id=source.id,
        content="/btw" if project_id else "/btw Side question?",
    )
    try:
        result = response["result"]
        navigation = result["data"]["navigation"]
        assert result["command_handled"] and result["output"] == "action"
        assert result["session_id"] == source.id
        side = SessionAddress(project_id, "coder", navigation["session_id"])
        assert navigation == {
            "kind": "open_side_chat",
            "agent_id": "coder",
            "project_id": project_id,
            "session_id": side.session_id,
            "generation_id": state.runtime.chat_sessions.get(side).generation_id,
        }
        assert side.session_id != source.id
        assert state.runtime.chat_sessions.metadata_value(side, "side_chat") is True
        changes = resource_changes(state, "sessions")
        reopened = await call(
            state, "chat.stream", agent_id=agent, session_id=source.id, content="/btw"
        )
        assert reopened["result"]["data"]["navigation"] == navigation
        assert resource_changes(state, "sessions") == changes
        if project_id is None:
            await adapter.request_started.wait()
            assert state.runtime.agents.get("coder").current_session_id == source.id
    finally:
        adapter.release.set()
        await asyncio.gather(*(run.wait() for run in state.chat_runs.active_runs()))


@pytest.mark.asyncio
async def test_side_question_reuses_its_fork_and_accepted_run_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())
    source = state.runtime.chat_sessions.create("coder", session_id="main")
    params = {
        "agent_id": "coder",
        "session_id": source.id,
        "content": "/btw First?",
        "input_id": "once",
    }
    # Stop between reserving the fork and accepting the first User input.
    with monkeypatch.context() as patch:
        patch.setattr(
            state.chat_loop, "submit_accessor_input", AsyncMock(side_effect=ChatError("offline"))
        )
        first = await call(state, "chat.stream", **params)
    navigation = first["result"]["data"]["navigation"]
    assert first["result"]["data"]["question_draft"] == "First?"
    state.runtime.chat_sessions.close()

    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    sessions = state.runtime.chat_sessions
    child = SessionAddress(None, "coder", navigation["session_id"])
    try:
        replies = await asyncio.gather(*(call(state, "chat.stream", **params) for _ in range(2)))
        assert all(reply["result"]["data"]["navigation"] == navigation for reply in replies)
        await asyncio.wait_for(adapter.request_started.wait(), 5)
        assert {s.id for s in sessions.list("coder")} == {source.id, child.session_id}
    finally:
        adapter.release.set()
        await asyncio.gather(*(run.wait() for run in state.chat_runs.active_runs()))
    assert len(adapter.requests) == 1
    (run,) = sessions.get(child).run_records()
    assert run.run_kind == "user"
    receipt = await sessions.lookup_accessor_input_async("once")
    assert receipt is not None and receipt.run_id == run.run_id
    sessions.close()

    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    replay = await call(state, "chat.send", **params)
    assert replay["result"]["data"]["navigation"] == navigation
    assert [record.run_id for record in sessions.get(child).run_records()] == [run.run_id]
    for change in ({"content": "/btw Changed?"}, {"session_id": child.session_id}):
        conflict = await call(state, "chat.stream", **{**params, **change})
        assert conflict["error"]["code"] == "input_conflict"
    moved = SessionAddress(None, "coder", "moved")
    await sessions.move(child, moved)
    sessions.create("coder", session_id=child.session_id)
    for remove in (False, True):
        if remove:
            sessions.delete(moved)
        stale = await call(state, "chat.stream", **params)
        assert "original side conversation" in stale["error"]["message"]
    assert {s.id for s in sessions.list("coder")} == {source.id, child.session_id}
    assert not sessions.get(child).run_records()


@pytest.mark.asyncio
async def test_retry_keeps_plain_input_after_its_text_becomes_an_extension_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    session = sessions.create("coder", session_id="main")
    params = {
        "agent_id": "coder",
        "session_id": session.id,
        "content": "/workflow report",
        "input_id": "original-input",
    }
    calls: list[str | None] = []

    def workflow(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
        calls.append(argument)
        return CommandOutcome(command="workflow")

    try:
        first = await call(state, "chat.send", **params)
        assert first["ok"]
        state.command_dispatcher.register_extension_command(
            "fixture", name="workflow", description="Start the workflow.", handler=workflow
        )

        replay = await call(state, "chat.stream", **params)
        assert replay["ok"] and "command_handled" not in replay["result"]
        assert replay["result"]["run_id"] == first["result"]["run_id"]
        assert calls == []
        fresh = await call(state, "chat.stream", **{**params, "input_id": "new-input"})
        assert fresh["ok"] and fresh["result"]["command_handled"]
        assert calls == ["report"]
    finally:
        await state.chat_runs.aclose()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [{}, {"content_mode": "command"}], ids=["human", "explicit"])
async def test_new_command_creates_no_session_and_clears_the_current_one(
    tmp_path: Path, mode: JsonObject
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.chat_sessions.create("coder", session_id="session-one")
    state.runtime.agents.update("coder", current_session_id="session-one")

    response = await call(
        state, "chat.send", agent_id="coder", session_id="session-one", content="/new", **mode
    )

    # The accessor opens a new conversation; its first message creates the Session.
    result = response["result"]
    assert result["command_handled"] is True
    assert result["data"] == {
        "command": "new",
        "navigation": {"kind": "new_session", "agent_id": "coder"},
    }
    assert state.runtime.agents.get("coder").current_session_id == ""
    assert [session.id for session in state.runtime.chat_sessions.list("coder")] == ["session-one"]
    assert resource_changes(state, "agents") == [{"kind": "agents"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [{"input_origin": "live_voice"}, {"content_mode": "message"}])
async def test_slash_prefixed_messages_are_delivered_literally_to_new_and_existing_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: JsonObject
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    try:

        async def send(target: JsonObject, text: str) -> JsonObject:
            response = await call(
                state, "chat.send", agent_id="coder", content=text, **target, **source
            )
            result = response["result"]
            assert response["ok"] and isinstance(result, dict) and "command_handled" not in result
            return result

        first = await send({"new_session": {}}, "/new")
        session_id = first["session_id"]
        second = await send({"session_id": session_id}, "  /rename Private  ")
        assert second["session_id"] == session_id
        session = sessions.get(SessionAddress(None, "coder", session_id))
        assert [m.content for m in session.load() if m.role == "user"] == [
            "/new",
            "  /rename Private  ",
        ]
        assert len(session.run_records()) == 2
        assert state.runtime.agents.get("coder").current_session_id == session_id
    finally:
        await state.chat_runs.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_an_unknown_explicit_command_never_falls_back_to_a_message() -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)
    response = await call(
        state,
        "chat.stream",
        agent_id="coder",
        new_session={},
        content="/absent",
        content_mode="command",
    )
    assert response["error"]["code"] == "command_not_found"
    assert not loop.start_calls and not loop.submission_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "creates"),
    [
        pytest.param("/help", False, id="session-less"),
        pytest.param("/rename Release", False, id="needs-a-session"),
        pytest.param("/workflow", True, id="creates-the-session"),
    ],
)
async def test_command_for_a_new_session_names_a_session_only_when_it_created_one(
    tmp_path: Path, content: str, creates: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions

    def workflow(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
        assert context.reply_surface == ReplySurface.tui()
        address = SessionAddress(context.project_id, context.agent_id, context.session_id)
        sessions.get(address).append(ChatMessage.user("Workflow brief"))
        return CommandOutcome(
            command="workflow", feedback=CommandFeedback(kind="notice", text="Started.")
        )

    state.command_dispatcher.register_extension_command(
        "fixture", name="workflow", description="Start the workflow.", handler=workflow
    )

    response = await call(
        state,
        "chat.stream",
        agent_id="coder",
        new_session={"session_id": "client-first-send"},
        content=content,
        reply_surface="tui",
    )

    result = response["result"]
    assert result["command_handled"] is True
    listed = [session.id for session in sessions.list("coder")]
    if creates:
        assert listed == [result["session_id"]]
        assert result["session_id"] == "client-first-send"
        # The Identity Agent's new Session becomes its current one, as after a message.
        assert state.runtime.agents.get("coder").current_session_id == result["session_id"]
        assert [change["kind"] for change in resource_changes(state)] == ["sessions", "agents"]
    else:
        assert "session_id" not in result
        assert listed == []
        assert state.runtime.agents.get("coder").current_session_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("session_busy", [True, False], ids=["run-active", "no-service"])
async def test_compact_command_is_refused_with_a_toast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_busy: bool
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter()
    compaction_service = RecordingCompactionService() if session_busy else None
    state = make_state(tmp_path, adapter, compaction_service=compaction_service)
    state.runtime.chat_sessions.create("coder", session_id="session-one")
    occupant = await _occupy(state) if session_busy else None
    try:
        response = await call(
            state, "chat.send", agent_id="coder", session_id="session-one", content=" /COMPACT "
        )
    finally:
        if occupant is not None:
            run, release = occupant
            release.set()
            await run.wait()

    result = response["result"]
    assert result["command_handled"] is True
    assert result["output"] == "toast"
    assert result["reply"]
    assert compaction_service is None or compaction_service.calls == 0
    assert adapter.requests == []
    assert adapter.stream_requests == []


@pytest.mark.asyncio
async def test_compact_command_returns_its_compaction_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter(), compaction_service=RecordingCompactionService())
    session = state.runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Keep this context"))

    response = await call(
        state,
        "chat.stream",
        agent_id="coder",
        session_id="session-one",
        content="/compact keep the API design",
    )

    result = response["result"]
    assert "command_handled" not in result
    assert result["sse_url"] == f"/api/runs/{result['run_id']}/events"
    run = state.chat_runs.get(result["run_id"])
    checkpoint = await run.wait()
    assert checkpoint.role == "compaction_checkpoint"
    assert [event.type for event in run.events] == [
        "run_started",
        "compaction_started",
        "compaction_completed",
        "run_completed",
    ]
    completed = run.events[-2]
    assert completed.payload["message"]["content"] == "Compacted context"
    assert checkpoint.usage is not None
    assert completed.payload["context_tokens_before"] == checkpoint.usage["context_tokens_before"]
    assert completed.payload["context_tokens_after"] == checkpoint.usage["context_tokens_after"]
    assert completed.payload["context_tokens_after"] > 0
    assert completed.payload["checkpoint_id"] == checkpoint.id


@pytest.mark.asyncio
async def test_failed_compaction_run_fails_the_stream_run_and_the_send_request(
    tmp_path: Path,
) -> None:
    adapter = StubAdapter()
    compaction_service = RecordingCompactionService()
    state = make_state(tmp_path, adapter, compaction_service=compaction_service)
    state.runtime.chat_sessions.create("coder", session_id="session-one")
    state.runtime.agents.update("coder", model="")
    params = {"agent_id": "coder", "session_id": "session-one", "content": " /COMPACT "}

    streamed = await call(state, "chat.stream", **params)
    result = streamed["result"]
    assert result["status"] == "running"
    run = state.chat_runs.get(result["run_id"])
    with pytest.raises(ChatError):
        await run.wait()
    assert [event.type for event in run.events] == [
        "run_started",
        "compaction_started",
        "compaction_aborted",
        "run_failed",
    ]

    sent = await call(state, "chat.send", **params)
    assert sent["ok"] is False
    assert sent["error"]["code"] == "domain_error"
    assert compaction_service.calls == 0
    assert adapter.requests == []
    assert adapter.stream_requests == []
