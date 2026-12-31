"""``chat.history``, ``chat.reflections`` and ``subagent.*`` read contracts."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY

import pytest

from core.automation import LearningChanges
from core.automation.cron import CronJobNotFoundError
from core.automation.inputs import ProgramTasks
from core.chat import ChatMessage, ChatSessionManager, ToolCall
from core.chat.messages import GoalEvent, ModelFallback, SubAgentMessage, WidgetState
from core.chat.output_files import AssistantFileReference
from core.database import write_bootstrap_marker
from core.extensions import ExtensionRegistrationIdentity
from core.extensions.services import ExtensionServiceCatalog
from core.memory import MemoryService, MemoryWriter
from core.projects import AgentResolutionError
from core.runs import ChatRunManager, Run, RunAdmission, RunKind
from core.sessions import SUBAGENT_REPLY_TARGET_META_KEY, ChatSession, SessionAddress
from core.settings.normalizers import normalize_compaction_settings
from core.skills import SkillAuthoringService
from core.subagents import SubAgentCoordinator
from core.subagents.links import link_session
from core.tools.process_tree import RunningProcess
from core.tools.tools import tool_success
from server.extension_services import bind_application_services
from server.file_delivery import FileDelivery
from server.rpc import _chat_reads as chat_reads
from server.rpc.methods import METHODS
from server.timeline import timeline_snapshot
from tests.core.sessions.history_fixtures import append_tool_fixture, complete_run, seed_history
from tests.server.rpc.chat_methods_test_support import call

TIMING = {
    "started_at": "2026-07-24T10:00:00+00:00",
    "completed_at": "2026-07-24T10:00:01+00:00",
    "duration_ms": 1000,
}


class _HistoryAgents:
    """Agent store and resolver behind History reads: Identity Agents only."""

    def __init__(self) -> None:
        self.current_session_id = "session-one"
        self.compaction_policy: dict[str, Any] | None = None
        self.model = ""
        # Session Agent overrides: Session id -> Model.
        self.session_models: dict[str, str] = {}

    def get(self, _agent_id: str) -> SimpleNamespace:
        return SimpleNamespace(current_session_id=self.current_session_id)

    async def resolve_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        require_model: bool = True,
        include_temporary: bool = False,
    ) -> SimpleNamespace:
        if project_id is not None:
            raise AgentResolutionError(f"agent '{agent_id}@{project_id}' not found")
        model = self.session_models.get(session_id or "", self.model)
        return SimpleNamespace(name="Coder", compaction_policy=self.compaction_policy, model=model)


class _Automations:
    """The Schedules or Task inputs that exist, by id: their names."""

    def __init__(self, names: dict[str, str]) -> None:
        self.names = names
        self.tasks = ProgramTasks(cast(Any, self))

    def get_job(self, job_id: str) -> SimpleNamespace:
        if job_id not in self.names:
            raise CronJobNotFoundError(job_id)
        return SimpleNamespace(id=job_id, name=self.names[job_id], credential_owner="task")


class _Commands:
    """The background commands the CommandManager still knows."""

    def __init__(self) -> None:
        self.reports: dict[str, SimpleNamespace] = {}

    def add(
        self,
        command_id: str,
        status: str,
        *still_running: RunningProcess,
        session_id: str = "session-one",
    ) -> None:
        owner = SessionAddress(project_id=None, agent_id="coder", session_id=session_id)
        self.reports[command_id] = SimpleNamespace(
            command_id=command_id,
            owner=owner,
            status=status,
            still_running=still_running,
            finished=status != "running" and not still_running,
            label=f"label of {command_id}",
        )

    def commands(self, owners: Collection[SessionAddress]) -> list[SimpleNamespace]:
        return [report for report in self.reports.values() if report.owner in owners]

    def unfinished_background_owners(self) -> set[SessionAddress]:
        return {report.owner for report in self.reports.values() if not report.finished}


@dataclass
class _History:
    state: SimpleNamespace
    sessions: ChatSessionManager
    agents: _HistoryAgents

    def session(self, session_id: str = "session-one", **kwargs: Any) -> ChatSession:
        return self.sessions.create("coder", session_id=session_id, **kwargs)

    async def read(self, *, method: str = "chat.history", **params: Any) -> dict[str, Any]:
        response = await call(self.state, method, **{"agent_id": "coder", **params})
        assert response["ok"] is True, response
        result: dict[str, Any] = response["result"]
        return result


@pytest.fixture
def history(tmp_path: Path) -> Iterator[_History]:
    write_bootstrap_marker(tmp_path)
    sessions = ChatSessionManager(tmp_path)
    agents = _HistoryAgents()
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    memory = MemoryService(history_root=tmp_path / "agents")
    state = SimpleNamespace(
        runtime=SimpleNamespace(
            agents=agents,
            agent_resolver=agents,
            storage=SimpleNamespace(
                load_compaction_settings=lambda: normalize_compaction_settings(None)
            ),
            chat_sessions=sessions,
            usage_recorder=None,
            command_manager=_Commands(),
            cron_service=_Automations({"schedule-a": "Daily report", "feed": "Feed"}),
            memory=memory,
            learning_changes=LearningChanges(
                memory=memory,
                skills=SkillAuthoringService(),
                skill_home=lambda agent_id: tmp_path / "agents" / agent_id / "skills",
                run_active=lambda run_id: False,
            ),
        ),
        chat_runs=ChatRunManager(persistence=sessions),
        file_delivery=FileDelivery(),
    )
    try:
        yield _History(state, sessions, agents)
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_chat_read_rechecks_owned_input_for_the_exact_operator_and_generation(
    history: _History,
):
    from unittest.mock import AsyncMock

    from server.access import bound_principal
    from server.access._principal import HOST

    binding = history.sessions.create_bound_temporary_session(
        SessionAddress(None, "coder", "managed"),
        owner_name="fixture",
        group_id="one",
        participant_id="leader",
        config={},
    )
    allowed = AsyncMock(return_value=True)
    history.state.chat_loop = SimpleNamespace(owned_chat_writable=allowed)
    with bound_principal(HOST):
        first = await history.read(method="chat.timeline", session_id="managed")
        assert first["owned_input"] == {"generation_id": binding.generation_id, "writable": True}
        allowed.return_value = False
        refresh = await history.read(session_id="managed", after=first["next_after"])
        assert not refresh["owned_input"]["writable"]
    with bound_principal(HOST, agent_cli=True):
        assert not (await history.read(session_id="managed"))["owned_input"]["writable"]
    assert allowed.await_count == 2


@pytest.mark.asyncio
async def test_chat_search_returns_bounded_snippets_from_the_displayed_fork(
    history: _History,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = history.session()
    question = ChatMessage.user("context " * 50 + "🌱 Needle and a PIN")
    parent.append_many(
        [
            question,
            ChatMessage.compaction_checkpoint(
                summary="needle pin", projection=[], compacted_token_count=20
            ),
        ]
    )
    fork = await history.sessions.fork(parent.address)
    parent.append(ChatMessage.user("needle pin outside fork"))
    answer = ChatMessage.assistant(model="test", content="pin then needle")
    fork.append_many(
        [
            answer,
            ChatMessage.error("tool", "pin needle"),
            ChatMessage.assistant(model="test", content="  [SILENT]  ", reasoning="needle pin"),
        ]
    )

    async def search(query: str, **scope: Any) -> dict[str, Any]:
        return await history.read(
            method="chat.search", session_id=fork.address.session_id, query=query, **scope
        )

    found = await search("pIn NEEDLE")
    assert found["complete"]
    assert [(hit["message_id"], hit["role"]) for hit in found["hits"]] == [
        (answer.id, "assistant"),
        (question.id, "user"),
    ]
    snippet = found["hits"][1]
    assert len(snippet["snippet"]) < 180
    assert [snippet["snippet"][a:b] for a, b in snippet["ranges"]] == ["Needle", "PIN"]
    for query in ("needle", "in"):
        # Both indexed terms and terms that require scanning use the timeline scope.
        (own_hit,) = (await search(query, include_inherited=False))["hits"]
        assert own_hit["message_id"] == answer.id
    history.sessions.delete(parent.address)
    # The inherited part can now live in the fork itself. Its visible scope is unchanged.
    assert [hit["message_id"] for hit in (await search("needle"))["hits"]] == [
        answer.id,
        question.id,
    ]
    (own_hit,) = (await search("needle", include_inherited=False))["hits"]
    assert own_hit["message_id"] == answer.id
    assert not (await search("silent"))["hits"]
    long_term = "a" * 180
    imported = ChatMessage.assistant(model="test", content="historical tool needle pin")
    fork.append_many(
        [
            ChatMessage.user(long_term),
            ChatMessage.user("Fuß an der Straße"),
            ChatMessage.user("ᲗᲑᲘᲚᲘᲡᲘ"),
            replace(
                imported,
                external_history={
                    "source": "codex",
                    "session_id": "old",
                    "ordinal": 1,
                    "role": "tool",
                    "kind": "tool_result",
                    "raw": {},
                },
            ),
        ]
    )
    assert len((await search("needle pin"))["hits"]) == 2
    assert len((await search("თბილისი"))["hits"]) == 1
    (unicode_hit,) = (await search("strasse ss"))["hits"]
    assert [unicode_hit["snippet"][a:b] for a, b in unicode_hit["ranges"]] == ["ß", "Straße"]
    (long_hit,) = (await search(long_term))["hits"]
    assert [long_hit["snippet"][a:b] for a, b in long_hit["ranges"]] == [long_term[:168]]
    invalid = await call(
        history.state,
        "chat.search",
        agent_id="coder",
        session_id=fork.address.session_id,
        query="x" * 257,
    )
    assert not invalid["ok"]
    # Stored timestamps can tie, so a continuation must also retain the entry key.
    fork.append_many(
        [
            replace(ChatMessage.user(f"boundary {i}"), timestamp=question.timestamp)
            for i in range(200)
        ]
    )
    assert (await search("boundary"))["complete"]
    last = ChatMessage.user("boundary newest")
    fork.append(last)
    capped = await search("boundary")
    assert not capped["complete"] and len(capped["hits"]) == 200
    assert capped["hits"][0]["message_id"] == last.id
    page = await search("boundary", limit=200)
    search_cursor = page["next_cursor"]
    # A backdated append would sort into an older page, beyond this scan's original view.
    fork.append(replace(ChatMessage.user("boundary backdated"), timestamp=question.timestamp))
    tail = await search("boundary", limit=200, cursor=page["next_cursor"])
    assert tail["next_cursor"] is None and tail["complete"]
    assert len({hit["sequence"] for hit in [*page["hits"], *tail["hits"]]}) == 201
    # Substring scans can exhaust a page of candidates before a single hit.
    from core.sessions import _store_values

    monkeypatch.setattr(_store_values, "_SEARCH_CANDIDATE_LIMIT", 64)
    page = await search("🌱", limit=3)
    assert not page["hits"] and not page["complete"]
    while not page["complete"]:
        previous = page["next_cursor"]
        page = await search("🌱", limit=3, cursor=previous)
        assert previous != page["next_cursor"]
    assert [hit["message_id"] for hit in page["hits"]] == [question.id]

    async def resume(cursor: dict[str, Any]) -> dict[str, Any]:
        return await call(
            history.state,
            "chat.search",
            agent_id="coder",
            session_id=fork.address.session_id,
            query="boundary",
            cursor=cursor,
        )

    for invalid_cursor in ({**search_cursor, "time": "yesterday"}, {**search_cursor, "key": True}):
        assert (await resume(invalid_cursor))["error"]["code"] == "invalid_request"
    with monkeypatch.context() as patch:
        patch.setattr(ChatSessionManager, "history_id", property(lambda self: "restored"))
        assert (await resume(search_cursor))["error"]["code"] == "invalid_request"
    fork.apply_edit(last.id, [ChatMessage.user("boundary edited")])
    assert (await resume(search_cursor))["error"]["code"] == "invalid_request"
    history.sessions.delete(fork.address)
    replacement = history.session(fork.address.session_id)
    replacement.append_many(
        [ChatMessage.user("boundary old 1"), ChatMessage.user("boundary old 2")]
    )
    old_generation = (await search("boundary", limit=1))["next_cursor"]
    history.sessions.delete(replacement.address)
    replacement = history.session(fork.address.session_id)
    replacement.append_many(
        [ChatMessage.user("boundary new 1"), ChatMessage.user("boundary new 2")]
    )
    assert (await resume(old_generation))["error"]["code"] == "invalid_request"


def _user(index: int) -> ChatMessage:
    return replace(ChatMessage.user(f"Message {index}"), id=f"message-{index:03d}")


def _summary(run_id: str, message_id: str) -> ChatMessage:
    return replace(
        ChatMessage.run_summary(
            run_id=run_id, status="completed", timing=TIMING, iteration_count=1
        ),
        id=message_id,
    )


def _handed_off_command(session: ChatSession, call_id: str, command_id: str) -> None:
    append_tool_fixture(
        session,
        ChatMessage.tool(
            tool_call_id=call_id,
            name="bash",
            content=json.dumps(tool_success({"status": "running", "command_id": command_id})),
        ),
    )


def _delivery_note(command_id: str, exit_code: int) -> str:
    return (
        "Background results\n\n"
        f"The background command {command_id} (make) exited with code {exit_code} after 4 s.\n"
        "Output: (none)"
    )


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_defaults_to_the_current_session_and_strips_opaque_metadata(
    history: _History,
) -> None:
    history.agents.current_session_id = "current-one"
    history.session("current-one").append(
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content="Hello",
            reasoning="visible",
            reasoning_meta={"secret": "opaque"},
        )
    )

    result = await history.read()

    assert result["session_id"] == "current-one"
    assert result["messages"][0]["reasoning"] == "visible"
    assert "reasoning_meta" not in result["messages"][0]

    # Without a current Session the Agent is in a new conversation: an empty page.
    history.agents.current_session_id = ""
    empty = await history.read()
    assert empty["session_id"] is None
    assert (empty["messages"], empty["runs"], empty["has_more"]) == ([], [], False)


@pytest.mark.asyncio
async def test_history_hides_notes(history: _History) -> None:
    session = history.session().start_run("run-one")
    session.append(ChatMessage.user(content="Visible request"))
    session.add_note("Internal reminder")
    session.add_note("Sub-agent batch completed.\n\nResults:\n- worker/sub-session: Done")
    session.add_note(
        "Model switch note for the Model",
        model_fallback=ModelFallback(
            from_model="openai/gpt-5.2",
            to_model="anthropic/claude",
            retry_at="2026-10-19T12:15:00.000000Z",
        ),
    )
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Visible response"))
    session.add_note("Goal note for the Model", goal_event=GoalEvent("paused", reason="stop"))
    session.add_note(
        "Sub-Agent message for the Model",
        subagent_messages=[
            SubAgentMessage("sub_a", "Worker", "Found it", "d1", "coder", "child", "proj")
        ],
    )
    session.add_note_message(
        ChatMessage.note(
            "Widget values for the Model",
            widget_states=[WidgetState("res_a", "Spacing", {"line_height": 1.6})],
        )
    )

    result = await history.read(session_id="session-one")

    assert [message["role"] for message in result["messages"]] == [
        "user",
        "model_fallback",
        "assistant",
        "goal_event",
        "subagent_message",
        "widget_state",
    ]
    # Widget values the user sent appear only as their display row.
    assert result["messages"][5]["widgets"] == [
        {"widget_id": "res_a", "title": "Spacing", "state": {"line_height": 1.6}}
    ]
    assert "Widget values for the Model" not in str(result["messages"])
    # A delivered Sub-Agent message appears only as its display row.
    assert result["messages"][4]["messages"] == [
        {
            "subagent_id": "sub_a",
            "title": "Worker",
            "content": "Found it",
            "delivery_id": "d1",
            "agent_id": "coder",
            "session_id": "child",
            "project_id": "proj",
        }
    ]
    assert "Sub-Agent message for the Model" not in str(result["messages"])
    # A goal note appears only as its display row.
    goal = result["messages"][3]
    assert {key: goal[key] for key in ("event", "reason")} == {"event": "paused", "reason": "stop"}
    assert "Goal note" not in str(result["messages"])
    # A Model fallback note appears only as its display notice, inside its Run.
    fallback = result["messages"][1]
    assert {
        key: fallback[key] for key in ("from_model", "to_model", "retry_at", "history_run_id")
    } == {
        "from_model": "openai/gpt-5.2",
        "to_model": "anthropic/claude",
        "retry_at": "2026-10-19T12:15:00.000000Z",
        "history_run_id": "run-one",
    }
    assert "content" not in fallback
    assert "Internal reminder" not in str(result["messages"])
    assert "Sub-agent batch" not in str(result["messages"])


@pytest.mark.asyncio
async def test_windowed_timeline_carries_latest_measurements_across_pages(
    history: _History,
) -> None:
    session = history.session()
    speed = {"output_tokens_per_second": 50, "first_token_ms": 900, "basis": "effective"}
    measured = ChatMessage.assistant(
        content="long answer", model="provider/first", usage={"speed": speed}
    )
    latency = {"first_token_ms": 20, "duration_ms": 25}
    short = ChatMessage.assistant(content="yes", model="provider/second", usage={"speed": latency})
    session.append_many([measured, short, ChatMessage.user("latest")])
    result = await history.read(method="chat.timeline", limit=1, child_limit=1)
    assert [message["role"] for message in result["messages"]] == ["user"]
    assert result["output_speed"] is None
    assert result["output_latency"] == {**latency, "model": short.model, "message_id": short.id}
    unchanged = await history.read(
        method="chat.timeline", after=result["next_after"], child_limit=1
    )
    assert "output_speed" not in unchanged and "output_latency" not in unchanged
    older = await history.read(method="chat.timeline", before=result["next_before"], child_limit=1)
    assert "output_speed" not in older and "output_latency" not in older
    assert "Model switch note" not in str(result["messages"])


@pytest.mark.asyncio
async def test_history_reports_usage_per_message_and_for_the_whole_session(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = {"openai/gpt-5.2": 400_000}
    monkeypatch.setattr(
        chat_reads, "_agent_context_window", lambda _state, agent: windows.get(agent.model)
    )
    # The Agent as the Session runs it: its Session Model override applies.
    history.agents.model = "anthropic/claude"
    history.agents.session_models["session-one"] = "openai/gpt-5.2"
    session = history.session()
    session.append(ChatMessage.user(content="hello"))
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content="One",
            usage={
                "input_tokens": 1000,
                "output_tokens": 50,
                "cache_read_tokens": 800,
                "reasoning_tokens": 20,
            },
        )
    )
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Unmeasured"))
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content="Two",
            usage={
                "input_tokens": 2000,
                "output_tokens": 100,
                "cache_read_tokens": 1500,
                "cache_write_tokens": 300,
                "reasoning_tokens": 40,
                "context_usage": {
                    "tokens": 2100,
                    "estimated": True,
                    "provider_input_tokens": 2000,
                    "provider_output_tokens": 100,
                },
            },
        )
    )

    full = await history.read()
    # A page is a slice; the whole-Session totals still cover the whole transcript.
    page = await history.read(limit=1)

    messages = full["messages"]
    assert "usage" not in messages[0]
    assert messages[1]["usage"] == {
        "input_tokens": 1000,
        "output_tokens": 50,
        "cache_read_tokens": 800,
        "reasoning_tokens": 20,
    }
    assert "usage" not in messages[2]
    assert [message["content"] for message in page["messages"]] == ["Two"]
    for result in (full, page):
        assert result["session_usage"] == {
            "input_tokens": 3000,
            "output_tokens": 150,
            "cache_read_tokens": 2300,
            "cache_write_tokens": 300,
            "reasoning_tokens": 60,
        }
        # A Context that records no window fills the one of the Session's Model.
        assert result["context_usage"] == {
            "tokens": 2100,
            "estimated": True,
            "provider_input_tokens": 2000,
            "provider_output_tokens": 100,
            "context_window": 400_000,
        }

    # The window recorded with the Context, of the Model that answered, wins.
    session.append(
        ChatMessage.assistant(
            model="anthropic/claude",
            content="Three",
            usage={
                "input_tokens": 2200,
                "output_tokens": 10,
                "context_usage": {"tokens": 2210, "estimated": False, "context_window": 128_000},
            },
        )
    )
    assert (await history.read())["context_usage"] == {
        "tokens": 2210,
        "estimated": False,
        "context_window": 128_000,
    }

    # A newer Compaction anchors the Context, which still fills that window.
    session.append(
        ChatMessage.compaction_checkpoint(
            summary="summary",
            projection=[ChatMessage.user("tail")],
            compacted_token_count=1_000,
            context_tokens_before=2_210,
            context_tokens_after=400,
        )
    )
    assert (await history.read())["context_usage"] == {
        "tokens": 400,
        "estimated": True,
        "context_window": 128_000,
    }


@pytest.mark.asyncio
async def test_history_includes_compaction_checkpoints_tool_timing_and_run_summaries(
    history: _History,
) -> None:
    timing = {
        "started_at": "2026-05-03T14:30:01+00:00",
        "completed_at": "2026-05-03T14:30:02+00:00",
        "duration_ms": 1000,
    }
    session = history.session().start_run("run-one")
    user_message = ChatMessage.user(content="Run this")
    session.append(user_message)
    session.append(
        ChatMessage.compaction_checkpoint(
            summary="Compacted context summary",
            projection=[user_message],
            compacted_token_count=321,
        )
    )
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content=None,
            tool_calls=[ToolCall(id="call-one", name="read", arguments={"path": "a.txt"})],
        )
    )
    session.append(
        ChatMessage.tool(
            tool_call_id="call-one",
            name="read",
            content='{"ok":true,"error":null,"data":{},"artifacts":[]}',
            timing=timing,
        )
    )
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Done"))
    complete_run(
        session,
        ChatMessage.run_summary(
            run_id="run-one", status="completed", timing=timing, iteration_count=1
        ),
    )

    messages = (await history.read())["messages"]

    assert [message["role"] for message in messages] == [
        "user",
        "compaction_checkpoint",
        "assistant",
        "tool",
        "assistant",
        "run_summary",
    ]
    checkpoint = messages[1]
    assert checkpoint["content"] == "Compacted context summary"
    assert checkpoint["projection"][1]["id"] == user_message.id
    assert checkpoint["usage"] == {"compacted_token_count": 321}
    # Stored timing comes back in the canonical UTC timestamp form.
    canonical_timing = {
        "started_at": "2026-05-03T14:30:01.000000Z",
        "completed_at": "2026-05-03T14:30:02.000000Z",
        "duration_ms": 1000,
    }
    assert messages[3]["timing"] == canonical_timing
    assert messages[5]["run_id"] == "run-one"
    assert messages[5]["status"] == "completed"
    assert messages[5]["timing"] == canonical_timing


@pytest.mark.asyncio
async def test_history_projects_the_active_edit_lineage_but_keeps_raw_usage(
    history: _History,
) -> None:
    session = history.session()
    first_user = replace(ChatMessage.user("original"), id="user-original")
    first_answer = ChatMessage.assistant(
        model="openai/gpt-5.2",
        content="old answer",
        usage={"input_tokens": 10, "output_tokens": 2},
    )
    edited_user = replace(ChatMessage.user("edited"), id="user-edited")
    edited_answer = ChatMessage.assistant(
        model="openai/gpt-5.2",
        content="new answer",
        usage={"input_tokens": 20, "output_tokens": 3},
    )
    session.append_many([first_user, first_answer])
    session.apply_edit(first_user.id, [edited_user, edited_answer])

    result = await history.read()

    assert [message["content"] for message in result["messages"]] == ["edited", "new answer"]
    assert result["messages"][0]["editable"] is True
    assert result["session_usage"]["input_tokens"] == 30
    assert result["session_usage"]["output_tokens"] == 5


@pytest.mark.asyncio
async def test_history_reports_the_current_statuses_of_the_sessions_background_commands(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = history.session()
    _handed_off_command(session, "bash-one", "cmd_one")
    _handed_off_command(session, "bash-two", "cmd_two")
    _handed_off_command(session, "bash-three", "cmd_gone")
    # A fork shares its source's History, not its commands.
    _handed_off_command(session, "bash-four", "cmd_source")
    session.add_note(_delivery_note("cmd_two", 3))
    session.add_note("Skill context: unrelated")
    commands = history.state.runtime.command_manager
    # cmd_one exited, its result not yet delivered, and a server it started
    # still runs; cmd_new was handed off in a Tool batch that still runs, so no
    # record names it yet; vBot restarted since cmd_gone ran.
    commands.add("cmd_one", "completed", RunningProcess(7, "node"))
    commands.add("cmd_new", "running")
    commands.add("cmd_source", "running", session_id="session-source")
    # One descendant replies to the user and has its own Sub-Agent.
    for subagent_id, child, parent in (
        ("sub_child", "session-child", "session-one"),
        ("sub_idle", "session-idle", "session-one"),
        ("sub_grandchild", "session-grandchild", "session-child"),
        ("sub_taken", "session-taken", "session-child"),
        ("sub_below_taken", "session-below-taken", "session-taken"),
    ):
        history.session(child)
        link_session(
            history.sessions,
            SessionAddress(project_id=None, agent_id="coder", session_id=child),
            subagent_id=subagent_id,
            parent=SessionAddress(project_id=None, agent_id="coder", session_id=parent),
            run_id="run-parent",
            tool_call_id=None,
            tool_call_index=None,
        )
    history.sessions.mutate_metadata(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-taken"),
        lambda metadata: metadata.__setitem__(SUBAGENT_REPLY_TARGET_META_KEY, "user"),
    )
    commands.add("cmd_child", "running", session_id="session-child")
    commands.add(
        "cmd_grandchild", "failed", RunningProcess(9, "vite"), session_id="session-grandchild"
    )
    commands.add("cmd_grandchild_done", "completed", session_id="session-grandchild")
    commands.add("cmd_below_taken", "running", session_id="session-below-taken")

    # Resolving active command branches must not list the entire subtree,
    # including when the only other unfinished command is unrelated.
    looked_up: list[str] = []
    links = history.sessions.subagent_links_metadata

    def record_links(addresses: list[SessionAddress], **kwargs: Any) -> Any:
        looked_up.extend(address.session_id for address in addresses)
        return links(addresses, **kwargs)

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("History must not walk idle branches")

    monkeypatch.setattr(history.sessions, "subagent_links_metadata", record_links)
    monkeypatch.setattr(history.sessions, "subagent_child_links", unexpected)

    # A replacement read carries the complete map: deliveries applied, the
    # Session's own background commands at their current status, and none for
    # a recorded running command that is not one of them.
    first = await history.read(limit=1)
    assert first["background_command_statuses"] == {
        "cmd_one": "completed",
        "cmd_two": "failed",
        "cmd_new": "running",
    }
    assert first["background_commands_still_running"] == ["cmd_one"]
    assert first["background_command_processes"] == {
        "cmd_one": {"processes": ["node (pid 7)"], "observed_at": ANY}
    }
    assert all(message["role"] != "note" for message in first["messages"])
    assert sorted(looked_up) == [
        "session-below-taken",
        "session-child",
        "session-grandchild",
        "session-source",
        "session-taken",
    ]
    # A user reply target leaves the entire subtree under the same direct
    # child, including the commands run by its own Sub-Agent.
    assert sorted(first["subagent_background_commands"], key=lambda entry: entry["command_id"]) == [
        {
            "subagent_id": "sub_child",
            "session_id": "session-below-taken",
            "command_id": "cmd_below_taken",
            "label": "label of cmd_below_taken",
        },
        {
            "subagent_id": "sub_child",
            "session_id": "session-child",
            "command_id": "cmd_child",
            "label": "label of cmd_child",
        },
        {
            "subagent_id": "sub_child",
            "session_id": "session-grandchild",
            "command_id": "cmd_grandchild",
            "label": "label of cmd_grandchild",
        },
    ]

    # An incremental read carries the appended records' statuses and those of
    # the Session's live commands; the still-running list is always complete.
    commands.add("cmd_one", "completed")
    commands.add("cmd_new", "completed")
    session.add_note(_delivery_note("cmd_new", 0))
    delta = await history.read(after=first["next_after"])
    assert delta["incremental"] is True
    assert delta["background_command_statuses"] == {"cmd_one": "completed", "cmd_new": "completed"}
    assert delta["background_commands_still_running"] == []

    # A read that finds nothing appended still reports the live commands, so
    # the caller learns that a command it holds as running ended in a restart.
    # With no background command running outside the Session, it skips the
    # Sub-Agent link reads.
    commands.reports.clear()
    commands.add("cmd_next", "running")
    looked_up.clear()
    unchanged = await history.read(after=delta["next_after"])
    assert unchanged["messages"] == []
    assert unchanged["background_command_statuses"] == {"cmd_next": "running"}
    assert unchanged["background_commands_still_running"] == []
    assert unchanged["subagent_background_commands"] == []
    assert looked_up == []

    # An older page carries neither.
    older = await history.read(before=first["next_before"])
    assert "background_command_statuses" not in older
    assert "background_commands_still_running" not in older
    assert "subagent_background_commands" not in older


@pytest.mark.asyncio
async def test_fork_inherits_the_tool_rows_but_not_their_background_work(history: _History) -> None:
    source = history.session()
    original = source.start_run("source-run")
    _handed_off_command(original, "source-call", "cmd_source")
    complete_run(original, _summary("source-run", "source-end"))
    source.add_note(_delivery_note("cmd_source", 3))

    fork = await history.sessions.fork(source.address)
    own = fork.start_run("own-run")
    _handed_off_command(own, "own-call", "cmd_own")
    complete_run(own, _summary("own-run", "own-end"))
    fork.add_note(_delivery_note("cmd_own", 0))

    page = await history.read(method="chat.timeline", session_id=fork.id, limit=1, child_limit=1)
    assert page["background_command_statuses"] == {"cmd_own": "completed"}
    (local,) = [row for row in page["items"] if row["type"] == "assistant_run"]
    assert local["runId"] == "own-run" and not local.get("inherited")

    # Detaching the shared prefix does not turn its work into the fork's own.
    history.sessions.delete(source.address)
    older = await history.read(
        method="chat.timeline", session_id=fork.id, before=page["next_before"]
    )
    (inherited,) = [row for row in older["items"] if row["type"] == "assistant_run"]
    assert inherited["inherited"] is True
    assert inherited["items"][0]["toolCallId"] == "source-call"

    review = await history.sessions.fork(fork.address, run_kind=RunKind.REFLECTION)
    full = await history.read(method="chat.timeline", session_id=review.id, child_limit=1)
    assert full["background_command_statuses"] == {}
    assert [row["inherited"] for row in full["items"] if row["type"] == "assistant_run"] == [
        True,
        True,
    ]


# ---------------------------------------------------------------------------
# Paging and cursors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_pages_newest_first_without_loading_the_whole_session(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = history.session()
    for index in range(1, 7):
        session.append(_user(index))

    def fail_full_load(self: ChatSession) -> list[ChatMessage]:
        raise AssertionError("chat.history must use its bounded Session read model")

    monkeypatch.setattr(ChatSession, "load", fail_full_load)
    monkeypatch.setattr(ChatSession, "load_active", fail_full_load)

    newest = await history.read(limit=2)
    older = await history.read(limit=2, before=newest["next_before"])
    # A public message id remains accepted as the older-page input.
    by_message_id = await history.read(limit=2, before="message-005")

    assert [message["id"] for message in newest["messages"]] == ["message-005", "message-006"]
    assert newest["has_more"] is True
    assert newest["next_before"].startswith("vh1.")
    assert [message["id"] for message in older["messages"]] == ["message-003", "message-004"]
    assert [message["id"] for message in by_message_id["messages"]] == [
        "message-003",
        "message-004",
    ]
    assert by_message_id["has_more"] is True

    # Scrolling only consumes the page. Other callers keep whole-Session facts by default.
    summaries = {"session_usage", "run_usage", "context_usage"}
    assert summaries <= older.keys()
    from core.sessions import _store_history

    monkeypatch.setattr(
        _store_history, "session_usage", lambda *_: pytest.fail("read Session facts")
    )
    page_only = await history.read(
        limit=2, before=newest["next_before"], include_summary_state=False
    )
    assert not (summaries & page_only.keys())
    assert page_only == {key: value for key, value in older.items() if key not in summaries}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.history", "chat.timeline"])
async def test_side_chat_pages_its_own_messages_and_defaults_to_the_full_conversation(
    history: _History, method: str
) -> None:
    parent = history.session()
    parent.append(_user(1))
    active = parent.start_run("source-run")
    pending = ChatMessage.assistant(
        model="test", content="", tool_calls=[ToolCall(id="call", name="read", arguments={})]
    )
    active.append(pending)
    side = await history.sessions.fork(parent.address, side_chat_note="Side chat")
    side.append_many([_user(2), _user(3)])
    full = await history.read(method=method, session_id=side.id)
    assert [row["id"] for row in full["messages"]] == [
        "message-001",
        pending.id,
        "message-002",
        "message-003",
    ]
    if method == "chat.timeline":
        first, inherited, second, third = full["items"]
        assert first["inherited"] is True and inherited["inherited"] is True
        assert not second.get("inherited") and not third.get("inherited")
        assert inherited["status"] == inherited["items"][0]["status"] == "interrupted"

    params = {"session_id": side.id, "include_inherited": False, "limit": 1}
    latest = await history.read(method=method, **params)
    assert [row["id"] for row in latest["messages"]] == ["message-003"]
    older = await history.read(method=method, before=latest["next_before"], **params)
    assert [row["id"] for row in older["messages"]] == ["message-002"]
    assert not older["has_more"]
    side.append(_user(4))
    appended = await history.read(method=method, after=latest["next_after"], **params)
    assert appended["incremental"] and [row["id"] for row in appended["messages"]] == [
        "message-004"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.history", "chat.timeline"])
async def test_history_cursor_is_positional_when_message_ids_repeat(
    history: _History, method: str
) -> None:
    session = history.session()
    session.append_many(
        [
            replace(ChatMessage.user("zero"), id="zero"),
            replace(ChatMessage.user("older duplicate"), id="duplicate"),
            replace(ChatMessage.user("two"), id="two"),
            replace(ChatMessage.user("newer duplicate"), id="duplicate"),
            replace(ChatMessage.user("four"), id="four"),
        ]
    )

    first = await history.read(limit=2, method=method)
    second = await history.read(limit=2, before=first["next_before"], method=method)

    assert [message["content"] for message in second["messages"]] == ["older duplicate", "two"]
    assert first["messages"][0]["editable"] is True
    assert "editable" not in second["messages"][0]
    if method == "chat.timeline":
        ids = [item["id"] for page in (first, second) for item in page["items"]]
        assert len(ids) == len(set(ids))

    run = session.start_run("later")
    run.append_many(
        [
            ChatMessage.assistant(content="update", model="test"),
            replace(ChatMessage.user("last duplicate"), id="duplicate"),
        ]
    )
    # Timeline expands a one-record delta to the whole touched Run. The
    # repeated id outside the soft limit still invalidates the old page.
    limit = 1 if method == "chat.timeline" else 50
    continued = await history.read(after=first["next_after"], method=method, limit=limit)
    full = await history.read(method=method, limit=limit)
    assert continued["history_reset"] and not continued["incremental"]
    assert continued["messages"] == full["messages"]
    assert [
        row["content"]
        for row in full["messages"]
        if row["id"] == "duplicate" and row.get("editable")
    ] == ["last duplicate"]
    if method == "chat.timeline":
        assert continued["items"] == full["items"]


@pytest.mark.asyncio
async def test_timeline_zero_requests_compact_full_run_on_both_public_entrances(
    history: _History, tmp_path: Path
) -> None:
    usage = {"input_tokens": 64, "output_tokens": 12}
    original = tmp_path / "answer.txt"
    original.write_text("original answer", encoding="utf-8")
    marker = "file:answer.txt"
    answer = ChatMessage.assistant(
        model="test/model",
        content=f"An answer\n{marker}",
        usage=usage,
        output_files=[AssistantFileReference(1, str(original), 0, len(marker))],
    )
    seed_history(
        history.session(),
        [
            ChatMessage.user("Read it"),
            ChatMessage.assistant(
                model="test/model",
                content=None,
                tool_calls=[ToolCall(id="call-one", name="read", arguments={"path": "a.txt"})],
            ),
            ChatMessage.tool(tool_call_id="call-one", name="read", content="A file"),
            answer,
            _summary("run-one", "summary"),
        ],
    )
    address = {"agent_id": "coder", "session_id": "session-one"}
    legacy = await history.read(method="chat.timeline", **address)
    assert await history.read(method="chat.timeline", **address, child_limit=None) == legacy
    compact = await history.read(method="chat.timeline", **address, child_limit=0)

    catalog = ExtensionServiceCatalog()
    history.state.runtime.extension_services = catalog
    unbind = bind_application_services(history.state, METHODS)
    services = catalog.for_owner(ExtensionRegistrationIdentity("fixture", "one"), lambda: None)
    try:
        assert await services.query("chat.timeline", address) == legacy
        assert await services.query("chat.timeline", {**address, "child_limit": 0}) == compact
    finally:
        unbind()

    assert [record["role"] for record in legacy["messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "run_summary",
    ]
    assert legacy["messages"][2]["content"] == "A file"
    assert compact["messages"] == legacy["messages"][:1]
    assert "windowed" not in legacy and "windowed" not in compact
    assert legacy["timeline_version"] == compact["timeline_version"] == 1
    assert legacy["last_usage"] == compact["last_usage"] == usage
    legacy_run = next(item for item in legacy["items"] if item["type"] == "assistant_run")
    compact_run = next(item for item in compact["items"] if item["type"] == "assistant_run")
    assert [step["id"] for step in legacy_run["items"]] == [
        step["id"] for step in compact_run["items"]
    ]
    assert [step["type"] for step in compact_run["items"]] == ["tool_call", "assistant_output"]
    legacy_answer, compact_answer = legacy_run["items"][-1], compact_run["items"][-1]
    signed_answer = legacy["messages"][3]["content"]
    assert signed_answer.startswith("An answer\n[answer.txt](/api/files/")
    public_fields = {
        key: legacy["messages"][3][key] for key in ("content", "file_links", "copy_content")
    }
    for key, value in public_fields.items():
        assert legacy_answer[key] == compact_answer[key] == value
    assert legacy_answer["messages"] == [{**compact_answer["messages"][0], **public_fields}]
    assert "output_files" not in legacy["messages"][3]
    assert public_fields.keys().isdisjoint(compact_answer["messages"][0])

    # Even when the last original disappeared, the native path must survive
    # compact projection without the Markdown escaping used for rendering.
    original.unlink()
    compact = await history.read(method="chat.timeline", **address, child_limit=0)
    missing = next(item for item in compact["items"] if item["type"] == "assistant_run")["items"][
        -1
    ]
    assert "file_links" not in missing and "/api/files/" not in missing["content"]
    assert missing["copy_content"].startswith(f"An answer\n{original}")


@pytest.mark.asyncio
async def test_timeline_bounds_run_delivery_and_pages_the_same_durable_children(
    history: _History,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each step has Reasoning, an answer and a Tool call; the window of four
    # starts at the third step's Tool call, which is answered after the boundary.
    steps = []
    for index in range(4):
        # Reusing an earlier Provider id must not read the earlier Result.
        call_id = f"call-{index % 2}"
        steps += [
            ChatMessage.assistant(
                model="test/model",
                content=f"Step {index}",
                reasoning=f"Thinking {index}",
                reasoning_meta={"secret": "opaque"},
                reasoning_scope="private",
                tool_calls=[ToolCall(id=call_id, name="read", arguments={"path": f"{index}.txt"})],
            ),
            ChatMessage.tool(
                tool_call_id=call_id,
                name="read",
                content=json.dumps(
                    tool_success(
                        {"n": index, "widget_reference": {"id": "data", "title": "Result JSON"}}
                    )
                ),
                tool_display={"widget_reference": {"id": f"widget-{index}", "title": "Preview"}},
            ),
        ]
    # Search and Edit need the exact occurrences even outside the first window.
    steps[2] = replace(steps[2], id=steps[0].id)
    steps.insert(2, ChatMessage.user("Steer"))
    steps.insert(
        5,
        ChatMessage.note(
            "Internal delivery",
            subagent_messages=[
                SubAgentMessage("sub_a", "Worker", "Found it", "d1", "coder", "child", "proj")
            ],
        ),
    )
    steps.insert(6, ChatMessage.assistant(model="test/model", content=" [SILENT] "))
    # Put the page boundary between two visible outputs of one Model step.
    steps.insert(
        7,
        ChatMessage.assistant(
            model="test/model",
            content="Answer",
            phase="final_answer",
            reasoning_meta={
                "response_output": [
                    {"type": "reasoning", "encrypted_content": "private"},
                    {
                        "type": "message",
                        "phase": "commentary",
                        "content": [
                            {"type": "output_text", "text": "<think>private</think>Checking."},
                            {"type": "reasoning_text", "text": "private"},
                        ],
                    },
                    {"type": "message", "phase": "final_answer", "content": "Answer"},
                ]
            },
        ),
    )
    seed_history(
        history.session(),
        [ChatMessage.user("Question"), *steps, _summary("run-one", "summary")],
    )
    full = await history.read(method="chat.timeline", child_limit=0)
    delivery = history.state.file_delivery
    project_message = delivery.project_message
    projected_widgets = []

    def track_projection(record: dict[str, Any]) -> dict[str, Any]:
        if (widget := record.get("widget_reference")) and widget["id"].startswith("widget-"):
            projected_widgets.append(widget["id"])
        return cast(dict[str, Any], project_message(record))

    monkeypatch.setattr(delivery, "project_message", track_projection)
    # No part of a windowed read should decode off-window Tool bodies and
    # then discard them. Keep the check at the message decoder boundary.
    from core.sessions import _store_decode

    decode = _store_decode.EntryBatch._decode_tool_result
    decoded: list[str] = []

    def track_result(batch: _store_decode.EntryBatch, key: int, data: dict[str, Any]) -> None:
        decode(batch, key, data)
        decoded.append(data["tool_call_id"])

    monkeypatch.setattr(_store_decode.EntryBatch, "_decode_tool_result", track_result)
    bounded = await history.read(method="chat.timeline", child_limit=4)
    assert decoded == ["call-0", "call-1"]
    assert projected_widgets == ["widget-2", "widget-3"]
    full_run = next(item for item in full["items"] if item["type"] == "assistant_run")
    run = next(item for item in bounded["items"] if item["type"] == "assistant_run")
    gap, *window = run["items"]
    assert run["toolCallCount"] == 4
    children = full_run["items"]
    start = 12
    assert [child["type"] for child in children[start:]] == [
        "tool_call",
        "reasoning",
        "assistant_output",
        "tool_call",
    ]
    # The window is the complete Run cut: the same steps and Run, positioned.
    assert {key: value for key, value in run.items() if key != "items"} == {
        **{key: value for key, value in full_run.items() if key != "items"},
        "window_start": start,
    }
    assert window == [
        {**child, "position": index} for index, child in enumerate(children[start:], start)
    ]
    assert window[0]["result"]["data"]["widget_reference"] == {"id": "data", "title": "Result JSON"}
    assert window[0]["status"] == "success"
    assert (gap["type"], gap["before"], gap["remaining"]) == (
        "history_gap",
        children[start]["id"],
        start,
    )
    assert [message["role"] for message in bounded["messages"]] == ["user", "user"]
    # Paging back from the gap delivers every earlier step once, in place.
    pages: list[dict[str, Any]] = []
    before = gap["before"]
    while before:
        projected_widgets.clear()
        decoded.clear()
        page = await history.read(
            method="chat.timeline_children",
            session_id="session-one",
            run_id="run-one",
            before=before,
            history_generation=bounded["history_generation"],
            limit=3,
        )
        steps_page = [child for child in page["items"] if child["type"] != "history_gap"]
        assert decoded == [
            child["toolCallId"] for child in steps_page if child["type"] == "tool_call"
        ]
        assert projected_widgets == [
            widget["id"]
            for child in steps_page
            if (widget := (child.get("display") or {}).get("widget"))
        ]
        pages = steps_page + pages
        before = page["items"][0]["before"] if page["has_more"] else None
    assert pages == [{**child, "position": index} for index, child in enumerate(children[:start])]
    assert pages[3]["message"]["editable"] is True
    assert pages[7]["messages"][0]["content"] == "Found it"
    assert [(row["content"], row["finalAnswer"]) for row in pages[8:10]] == [
        ("Checking.", False),
        ("Answer", True),
    ]
    assert "private" not in json.dumps(pages)
    assert [
        child["messages"][0]["history_sequence"]
        for child in pages
        if child["type"] == "assistant_output" and child.get("messages")
    ] == [1, 4, 8, 9]
    # A fresh stream of a settled Run must retain the same Tool result data.
    settled = Run(run_id="run-one", agent_id="coder", session_id="session-one")
    settled.mark_completed(None)
    decoded.clear()
    snapshot = await timeline_snapshot(history.state, settled, child_limit=4)
    assert decoded == ["call-0", "call-1"]
    reconnected = next(item for item in snapshot["items"] if item["type"] == "assistant_run")
    assert reconnected["items"][1]["result"] == window[0]["result"]
    for private in ("reasoning_meta", "reasoning_scope"):
        assert private not in json.dumps([pages, reconnected])
    rejected = await call(
        history.state,
        "chat.timeline_children",
        agent_id="coder",
        session_id="session-one",
        run_id="run-one",
        before=gap["before"],
        history_generation="stale",
    )
    assert rejected["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_timeline_keeps_arguments_when_an_unowned_proxy_moves_a_child_into_view(
    history: _History,
) -> None:
    session = history.session()
    seed_history(
        session,
        [
            ChatMessage.user("Read it"),
            replace(
                ChatMessage.assistant(
                    model="test/model",
                    content=None,
                    tool_calls=[ToolCall(id="actual", name="read", arguments={"path": "a.txt"})],
                ),
                programmatic=True,
                parent_tool_call_id="proxy",
            ),
            ChatMessage.assistant(model="test/model", content="Answer"),
            _summary("run-one", "summary"),
        ],
    )
    session.append(
        ChatMessage.assistant(
            model="test/model", content=None, tool_calls=[ToolCall(id="proxy", name="call_tool")]
        )
    )
    timeline = await history.read(method="chat.timeline", child_limit=1)
    run = next(item for item in timeline["items"] if item["type"] == "assistant_run")
    assert run["items"][-1]["arguments"] == {"path": "a.txt"}


@pytest.mark.asyncio
async def test_timeline_previews_a_tool_call_and_reads_it_whole_on_request(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = "line\n" * 2_000
    argv = ["program", "two words", *(letter * 950 for letter in "abcdefghijklmnopqr")]
    shell_args = {"action": {"type": "exec", "command": argv}}
    seed_history(
        history.session(),
        [
            ChatMessage.user("Read it"),
            ChatMessage.assistant(
                model="test/model",
                content=None,
                tool_calls=[
                    ToolCall(id="call-one", name="read", arguments={"path": "a.txt"}),
                    ToolCall(id="call-two", name="bash", arguments=shell_args),
                ],
            ),
            ChatMessage.tool(
                tool_call_id="call-one",
                name="read",
                content=json.dumps(tool_success({"path": "a.txt", "content": content})),
            ),
            ChatMessage.tool(
                tool_call_id="call-two", name="bash", content=json.dumps(tool_success({}))
            ),
            replace(
                ChatMessage.assistant(
                    model="test/model",
                    content=None,
                    tool_calls=[ToolCall(id="child", name="read", arguments={"path": "b.txt"})],
                ),
                programmatic=True,
                parent_tool_call_id="program",
            ),
            replace(
                ChatMessage.tool(tool_call_id="child", name="read", content="programmatic result"),
                programmatic=True,
                parent_tool_call_id="program",
            ),
            ChatMessage.assistant(
                model="test/model",
                content=None,
                tool_calls=[
                    ToolCall(id="program", name="execute_code", arguments={}),
                    ToolCall(id="call-one", name="read", arguments={"path": "retry.txt"}),
                ],
            ),
            ChatMessage.tool(tool_call_id="call-one", name="read", content="later result"),
            _summary("run-one", "summary"),
        ],
    )
    timeline = await history.read(method="chat.timeline", child_limit=10)
    run = next(item for item in timeline["items"] if item["type"] == "assistant_run")
    tool, shell, program, child, repeated = [
        step for step in run["items"] if step["type"] == "tool_call"
    ]
    # The row carries a preview: small fields whole, long ones shortened.
    assert tool["rawTruncated"] is True
    assert tool["arguments"] == {"path": "a.txt"}
    assert tool["result"]["data"]["path"] == "a.txt"
    assert len(tool["result"]["data"]["content"]) < len(content)
    assert content not in json.dumps(timeline)

    async def unavailable(*_args: Any) -> list[ChatMessage]:
        pytest.fail("A raw Tool lookup cannot hydrate the entire Run")

    monkeypatch.setattr(ChatSession, "load_run_messages_async", unavailable)
    monkeypatch.setattr(ChatSession, "load_run_page_async", unavailable)

    async def read_call(step: dict[str, Any]) -> dict[str, Any]:
        return await history.read(
            method="chat.tool_call",
            session_id="session-one",
            run_id="run-one",
            tool_id=step["id"],
            history_generation=timeline["history_generation"],
        )

    raw = await read_call(tool)
    assert raw["arguments"] == {"path": "a.txt"}
    assert json.loads(raw["result"])["data"]["content"] == content
    shell_raw = await read_call(shell)
    assert shell_raw["arguments"] == shell_args
    assert shell["rawTruncated"] is False
    assert shell_raw["shell_command"] == " ".join(["program", "'two words'", *argv[2:]])
    assert repeated["toolCallId"] == tool["toolCallId"] and repeated["id"] != tool["id"]
    assert child["parentToolCallId"] == program["toolCallId"]
    bounded = await history.read(method="chat.timeline", child_limit=2)
    tail = next(item for item in bounded["items"] if item["type"] == "assistant_run")
    assert tail["items"][1:] == [child, repeated]
    for step, arguments, result in (
        (repeated, {"path": "retry.txt"}, "later result"),
        (child, {"path": "b.txt"}, "programmatic result"),
        (program, {}, None),
    ):
        detail = await read_call(step)
        assert (detail["arguments"], detail["result"]) == (arguments, result)
    for tool_id, generation in (
        ("unknown", timeline["history_generation"]),
        (tool["id"], "stale"),
    ):
        rejected = await call(
            history.state,
            "chat.tool_call",
            agent_id="coder",
            session_id="session-one",
            run_id="run-one",
            tool_id=tool_id,
            history_generation=generation,
        )
        assert rejected["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_history_expands_the_page_to_complete_the_oldest_run_segment(
    history: _History,
) -> None:
    messages = [
        replace(ChatMessage.user("first"), id="first-user"),
        replace(
            ChatMessage.assistant(model="openai/gpt-5.2", content="first result"),
            id="first-assistant",
        ),
        _summary("run-one", "first-summary"),
        replace(ChatMessage.user("second"), id="second-user"),
        replace(
            ChatMessage.assistant(model="openai/gpt-5.2", content="second result"),
            id="second-assistant",
        ),
        _summary("run-two", "second-summary"),
    ]
    seed_history(history.session(), messages)

    result = await history.read(limit=2)

    # Completing a Run writes its summary with a store-assigned id.
    assert [message["id"] for message in result["messages"]] == [
        "second-user",
        "second-assistant",
        messages[5].id,
    ]
    assert result["has_more"] is True


@pytest.mark.asyncio
async def test_history_expanded_page_cursor_skips_the_excluded_run_boundary(
    history: _History,
) -> None:
    messages = [
        replace(ChatMessage.user("first"), id="first-user"),
        _summary("run-one", "first-summary"),
        replace(ChatMessage.note("internal boundary"), id="boundary-note"),
        replace(ChatMessage.user("second"), id="second-user"),
        _summary("run-two", "second-summary"),
    ]
    seed_history(history.session(), messages)

    newest = await history.read(limit=1)
    older = await history.read(limit=1, before=newest["next_before"])

    # Completing a Run writes its summary with a store-assigned id.
    assert [message["id"] for message in newest["messages"]] == ["second-user", messages[4].id]
    assert [message["id"] for message in older["messages"]] == ["first-user", messages[1].id]
    assert older["has_more"] is False


@pytest.mark.asyncio
async def test_history_keeps_the_active_tail_segment_together(history: _History) -> None:
    seed_history(
        history.session(),
        [
            replace(ChatMessage.user("completed"), id="completed-user"),
            replace(
                ChatMessage.assistant(model="openai/gpt-5.2", content="done"),
                id="completed-assistant",
            ),
            _summary("run-one", "completed-summary"),
            replace(ChatMessage.user("active"), id="active-user"),
            replace(
                ChatMessage.assistant(model="openai/gpt-5.2", content="partial"),
                id="active-assistant",
            ),
        ],
    )

    result = await history.read(limit=1)

    assert [message["id"] for message in result["messages"]] == ["active-user", "active-assistant"]
    assert result["has_more"] is True


@pytest.mark.asyncio
async def test_history_increments_after_a_cursor_and_resets_after_an_edit(
    history: _History,
) -> None:
    session = history.session().start_run("run-one")
    user = ChatMessage.user("question")
    session.append(user)

    first = await history.read(limit=1)
    assert first["messages"][0]["history_run_id"] == "run-one"
    assert first["messages"][0]["history_sequence"] == 0

    session.append(
        ChatMessage.assistant(model="test", content="answer", reasoning_meta={"secret": "private"})
    )
    delta = await history.read(after=first["next_after"], limit=1)
    assert delta["incremental"] is True
    assert delta["history_reset"] is False
    assert [message["history_sequence"] for message in delta["messages"]] == [1]
    assert delta["messages"][0]["history_run_id"] == "run-one"
    assert "reasoning_meta" not in delta["messages"][0]
    assert delta["history_generation"] == first["history_generation"]

    replacement = ChatMessage.user("edited")
    session.apply_edit(user.id, [replacement])
    reset = await history.read(after=delta["next_after"], limit=10)
    assert reset["incremental"] is False
    assert reset["history_reset"] is True
    assert [message["id"] for message in reset["messages"]] == [replacement.id]
    assert reset["messages"][0]["history_sequence"] == 3


@pytest.mark.asyncio
async def test_unchanged_after_read_returns_the_cursor_and_live_commands_in_one_worker_hop(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = history.session()
    session.append(ChatMessage.user("Hello"))

    first = await history.read()
    assert {"session_usage", "background_command_statuses", "compaction_policy"} <= set(first)
    assert first["reflection_runs"] == []
    assert first["agent_name"] == "Coder"
    # Read but absent: an explicit null clears the caller's value.
    assert first["context_usage"] is None

    # Performance contract (server map): one Session-pool read and no projection
    # of an unchanged page, observable only at the worker pools.
    session_hops: list[str] = []
    projection_hops: list[str] = []
    session_pool = history.sessions.run_async
    projection_workers = chat_reads._CHAT_RPC_WORKERS.for_owner(session.address)
    projection_pool = projection_workers.run

    async def session_hop(function: Any, *args: Any, **kwargs: Any) -> Any:
        session_hops.append(function.__name__)
        return await session_pool(function, *args, **kwargs)

    async def projection_hop(function: Any, *args: Any, **kwargs: Any) -> Any:
        projection_hops.append(function.__name__)
        return await projection_pool(function, *args, **kwargs)

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an unchanged read must not recompute Session facts")

    monkeypatch.setattr(history.sessions, "run_async", session_hop)
    monkeypatch.setattr(
        chat_reads._CHAT_RPC_WORKERS, "for_owner", lambda address: projection_workers
    )
    monkeypatch.setattr(projection_workers, "run", projection_hop)
    monkeypatch.setattr(chat_reads, "_session_compaction_policy", unexpected)
    monkeypatch.setattr(chat_reads, "_read_reflection_runs", unexpected)

    unchanged = await history.read(session_id=session.id, after=first["next_after"])

    assert session_hops == ["_read_chat_history"]
    assert projection_hops == []
    assert unchanged == {
        "agent_id": "coder",
        "session_id": session.id,
        "messages": [],
        "history_generation": first["history_generation"],
        "runs": [],
        "next_after": first["next_after"],
        "incremental": True,
        "history_reset": False,
        "has_newer": False,
        "has_more": False,
        "background_command_statuses": {},
        "background_commands_still_running": [],
        "background_command_processes": {},
        "subagent_background_commands": [],
    }

    monkeypatch.undo()
    session.append(ChatMessage.assistant(model="test", content="Reply"))
    appended = await history.read(session_id=session.id, after=first["next_after"])
    assert [message["content"] for message in appended["messages"]] == ["Reply"]
    assert appended["incremental"] is True
    assert {"session_usage", "context_usage", "compaction_policy"} <= set(appended)
    assert appended["background_command_statuses"] == {}
    assert appended["background_commands_still_running"] == []
    # Reflection Runs arrive with a full read; live events keep them current.
    assert "reflection_runs" not in appended


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"before": "message-missing"},
        {"limit": chat_reads.MAX_CHAT_HISTORY_LIMIT + 1},
        {"include_inherited": "false"},
        {"include_inherited": None},
        {"include_summary_state": False},
        {"before": "message-001", "include_summary_state": "false"},
    ],
)
async def test_history_rejects_invalid_page_parameters(
    history: _History, params: dict[str, Any]
) -> None:
    history.session().append(_user(1))

    response = await call(history.state, "chat.history", agent_id="coder", **params)

    assert response["ok"] is False
    assert response["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# Live state: active Run, reflection Runs, Compaction Policy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("child_limit", [-1, 201, False, 0.0])
async def test_timeline_rejects_invalid_child_limits(history: _History, child_limit: Any) -> None:
    response = await call(history.state, "chat.timeline", agent_id="coder", child_limit=child_limit)
    assert response["ok"] is False
    assert response["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "child_limit"),
    [("chat.history", None), ("chat.timeline", None), ("chat.timeline", 1)],
)
async def test_history_includes_the_active_run_descriptor(
    history: _History,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    child_limit: int | None,
) -> None:
    session = history.session()
    started = asyncio.Event()
    release = asyncio.Event()
    image = tmp_path / "active.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    older = tmp_path / "earlier.txt"
    older.write_text("original bytes", encoding="utf-8")
    marker = "file:earlier.txt"
    answer = ChatMessage.assistant(
        model="test/model",
        content=marker,
        output_files=[AssistantFileReference(0, str(older), 0, len(marker))],
    )

    async def execute(run: Any) -> str:
        run.terminal_payload_extras["context_usage"] = {"tokens": 110, "estimated": True}
        run.emit("assistant_output", {"message": answer.to_dict()})
        run.emit(
            "tool_call_result",
            {"display": {"media_files": [{"path": str(image), "kind": "image"}]}},
        )
        started.set()
        await release.wait()
        run.terminal_payload_extras["context_usage"] = {"tokens": 230, "estimated": False}
        return "done"

    active_run = await history.state.chat_runs.start(session.address, execute)
    await started.wait()
    loop = asyncio.get_running_loop()
    event_loop_thread = get_ident()
    project_message = history.state.file_delivery.project_message
    projected = False
    projected_answers = []

    async def finish_run() -> None:
        release.set()
        await active_run.wait()

    def checked_projection(value: dict[str, Any]) -> dict[str, Any]:
        nonlocal projected
        if value.get("output_files"):
            projected_answers.append(value["id"])
        if value.get("media_files"):
            assert get_ident() != event_loop_thread
            # The Run ends while the worker projects its earlier snapshot;
            # neither its lifecycle nor newly emitted events may enter it.
            asyncio.run_coroutine_threadsafe(finish_run(), loop).result(timeout=1)
            projected = True
        return cast(dict[str, Any], project_message(value))

    monkeypatch.setattr(history.state.file_delivery, "project_message", checked_projection)
    try:
        params = {"child_limit": child_limit} if child_limit else {}
        result = await history.read(method=method, **params)
    finally:
        release.set()
        await active_run.wait()
    assert projected
    assert projected_answers == ([] if child_limit else [answer.id])
    assert result["context_usage"] == {"tokens": 110, "estimated": True}

    descriptor = result["active_run"]
    assert descriptor["run_id"] == active_run.id
    assert descriptor["agent_id"] == "coder"
    assert descriptor["session_id"] == "session-one"
    assert descriptor["status"] == "running"
    assert descriptor["sse_url"] == f"/api/runs/{active_run.id}/events"
    if method == "chat.history":
        assert [event["type"] for event in descriptor["events"]] == [
            "run_started",
            "assistant_output",
            "tool_call_result",
        ]
        assert descriptor["events"][-1]["payload"]["display"]["media"][0]["url"].startswith(
            "/api/files/"
        )
    else:
        assert "events" not in descriptor
        suffix = "?child_limit=1" if child_limit else ""
        assert descriptor["timeline_url"] == f"/api/runs/{active_run.id}/timeline{suffix}"
        [row] = result["items"]
        assert row["status"] == "running"
        assert row["items"][-1]["display"]["media"][0]["url"].startswith("/api/files/")
        if child_limit:
            gap = row["items"][0]
            assert (gap["type"], gap["before"], gap["remaining"]) == (
                "history_gap",
                row["items"][-1]["id"],
                1,
            )
        else:
            assert row["items"][0]["content"].startswith("[earlier.txt](/api/files/")
        assert result["replace_run_ids"] == [active_run.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_live_window_preserves_stored_occurrences_without_rereading_work(
    history: _History, monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    session = history.session()
    session.append(ChatMessage.user("Previous page"))
    release = asyncio.Event()

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    run = await history.state.chat_runs.start(session.address, execute)
    try:
        await run.wait_admitted()
        # Automatic work can begin before the first User message arrives.
        opening = (
            ChatMessage.compaction_checkpoint(
                summary="Context", projection=[], compacted_token_count=1
            )
            if automatic
            else ChatMessage.user("Input")
        )
        earlier = ChatMessage.assistant(model="test", content="Earlier work")
        latest = ChatMessage.assistant(
            model="test", content="Later work", usage={"output_tokens": 8}
        )
        steer = ChatMessage.user("Steer")
        error = ChatMessage.error("provider", "Unavailable")
        session.for_run(run.id).append_many([opening, earlier, latest, steer, steer, error])
        run.emit(
            "compaction_completed" if automatic else "user_message_persisted",
            {"message": opening.to_dict()},
        )
        for answer in (earlier, latest):
            run.emit("assistant_output", {"message": answer.to_dict()})
        for queue_id in ("one", "two"):
            run.emit(
                "user_message_persisted", {"message": steer.to_dict(), "queue_item_id": queue_id}
            )
        run.emit("error_message_persisted", {"message": error.to_dict()})
        full = await history.read(method="chat.timeline", child_limit=0, limit=1)

        from_dict = ChatMessage.from_dict

        def check_decode(data: dict[str, Any], **kwargs: Any) -> ChatMessage:
            assert data["id"] != earlier.id
            return from_dict(data, **kwargs)

        monkeypatch.setattr(ChatMessage, "from_dict", staticmethod(check_decode))
        window = await history.read(method="chat.timeline", child_limit=2, limit=1)
        for key in ("messages", "runs", "next_before", "next_after", "last_usage"):
            assert window[key] == full[key]
        assert window["last_usage"] == {"output_tokens": 8}
        assert window["items"][-1]["message"]["history_sequence"] == 6
        row = next(item for item in window["items"] if item["type"] == "assistant_run")
        gap, first, second = row["items"]
        assert gap["before"] == first["id"]
        assert [first["message"], second["message"]] == window["messages"][-2:]
        assert first["message"]["history_sequence"] == 4 and "editable" not in first["message"]
        assert second["message"]["history_sequence"] == 5 and second["message"]["editable"]
    finally:
        release.set()
        await run.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.history", "chat.timeline"])
async def test_history_never_pairs_an_earlier_page_with_a_later_idle_state(
    history: _History, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    session = history.session()
    release = asyncio.Event()

    async def execute(_run: Any) -> str:
        await release.wait()
        session.append(ChatMessage.assistant(model="openai/test", content="Completed answer"))
        return "done"

    run = await history.state.chat_runs.start(session.address, execute)
    original = history.sessions.run_async
    injected = False

    async def complete_during_the_durable_read(function: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal injected
        result = await original(function, *args, **kwargs)
        if function.__name__ == "_read_chat_history" and not injected:
            injected = True
            release.set()
            await run.wait()
        return result

    monkeypatch.setattr(history.sessions, "run_async", complete_during_the_durable_read)
    try:
        result = await history.read(method=method)
        assert injected
        if result.get("active_run", {}).get("run_id") != run.id:
            outputs = result["messages"]
            if method == "chat.timeline":
                outputs = [
                    child
                    for item in result["items"]
                    for child in (
                        item["items"]
                        if item["type"] == "assistant_run"
                        else [item.get("message", {})]
                    )
                ]
            assert any(output.get("content") == "Completed answer" for output in outputs)
    finally:
        release.set()
        await run.wait()


@pytest.mark.asyncio
async def test_reflection_runs_restore_running_and_durable_reviews(
    history: _History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = history.session("source")
    fork = await history.sessions.fork(source.address, run_kind=RunKind.SKILL_REFLECTION)
    release = asyncio.Event()

    async def execute(review: Any) -> str:
        await release.wait()
        # What the review saved; its row reports it once it finished.
        history.state.runtime.memory.add_entry(
            tmp_path / "agents" / "coder" / "workspace",
            "user",
            f"Saved by review {review.id}.",
            writer=MemoryWriter(agent_id="coder", actor="tool", run_id=review.id),
        )
        return "done"

    run = await history.state.chat_runs.start(
        fork.address,
        execute,
        admission=RunAdmission(
            run_kind=RunKind.SKILL_REFLECTION,
            contributes_to_agent_activity=False,
            source_session_id=source.id,
        ),
    )
    nested = await history.sessions.fork(fork.address, run_kind=RunKind.MEMORY_REFLECTION)
    nested_run = await history.state.chat_runs.start(
        nested.address,
        execute,
        admission=RunAdmission(
            run_kind=RunKind.MEMORY_REFLECTION,
            contributes_to_agent_activity=False,
            source_session_id=fork.id,
        ),
    )
    moved = SessionAddress("project", "other", source.id)
    await history.sessions.move(source.address, moved)
    replacement = history.session("source")  # Same public id, owns no old review.
    try:
        live = await call(
            history.state, "chat.reflections", agent_id="other@project", session_id="source"
        )
        assert live["result"]["history_generation"] == source.generation_id
        assert live["result"]["reflection_runs"] == [
            {
                "run_id": run.id,
                "session_id": fork.id,
                "agent_id": "coder",
                "project_id": None,
                "run_kind": "skill_reflection",
                "status": "running",
                "started_at": run.created_at,
            }
        ]
        direct = await call(history.state, "chat.reflections", agent_id="coder", session_id=fork.id)
        assert [row["run_id"] for row in direct["result"]["reflection_runs"]] == [nested_run.id]
    finally:
        release.set()
        await asyncio.gather(run.wait(), nested_run.wait())

    for method in ("chat.history", "chat.timeline", "chat.reflections"):
        durable = await call(history.state, method, agent_id="other@project", session_id="source")
        [row] = durable["result"]["reflection_runs"]
        assert (row["run_id"], row["status"]) == (run.id, "completed")
        assert (row["agent_id"], row["project_id"]) == ("coder", None)
        assert row["outcome"] == {"memory": 1, "skills": 0, "undone": False}
    nested_result = await call(
        history.state, "chat.reflections", agent_id="coder", session_id=fork.id
    )
    [nested_row] = nested_result["result"]["reflection_runs"]
    assert nested_row["run_id"] == nested_run.id
    assert nested_row["outcome"] == {"memory": 1, "skills": 0, "undone": False}
    history.session("unrelated")
    unrelated = await call(
        history.state, "chat.reflections", agent_id="coder", session_id="unrelated"
    )
    assert unrelated["result"]["reflection_runs"] == []

    reused = await call(history.state, "chat.reflections", agent_id="coder", session_id="source")
    assert reused["result"]["history_generation"] == replacement.generation_id
    assert replacement.generation_id != source.generation_id
    assert reused["result"]["reflection_runs"] == []

    # An interactive timeline must not wait for review outcomes across all
    # Memory and Skill homes. Skip the read itself, not just its payload.
    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the accessor requested a timeline without Reflections")

    monkeypatch.setattr(chat_reads, "_read_reflection_runs", unexpected)
    fast = await history.read(
        method="chat.timeline",
        agent_id="other@project",
        session_id="source",
        include_reflections=False,
    )
    assert "reflection_runs" not in fast


@pytest.mark.asyncio
async def test_other_history_remains_available_during_team_agent_resolution(
    history: _History, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = history.sessions.create("member", project_id="repo", session_id="team")
    team.append(ChatMessage.user("Team"))
    history.session().append(ChatMessage.user("Independent"))
    resolving, resume = asyncio.Event(), asyncio.Event()
    original = history.agents.resolve_agent_async

    async def resolve(project_id: str | None, agent_id: str, **options: Any) -> Any:
        if project_id == "repo":
            resolving.set()
            await resume.wait()
        return await original(project_id, agent_id, **options)

    monkeypatch.setattr(history.agents, "resolve_agent_async", resolve)
    other = asyncio.create_task(history.read(agent_id="member@repo", session_id="team"))
    try:
        async with asyncio.timeout(2):
            await resolving.wait()
            result = await history.read()
            assert [message["content"] for message in result["messages"]] == ["Independent"]
    finally:
        resume.set()
        await other


@pytest.mark.asyncio
async def test_history_reports_the_session_effective_compaction_policy(history: _History) -> None:
    session = history.session()
    session.append(ChatMessage.user("Hello"))

    inherited = await history.read()
    assert inherited["compaction_policy"]["enabled"] is True
    assert inherited["compaction_policy"]["trigger"] == {"type": "context_ratio", "threshold": 0.8}

    history.agents.compaction_policy = {
        "enabled": False,
        "trigger": {"type": "context_ratio", "threshold": 0.6},
        "strategy": {"type": "continuation"},
    }
    assert (await history.read())["compaction_policy"]["enabled"] is False

    session_policy = {
        "enabled": True,
        "trigger": {"type": "input_tokens", "tokens": 50_000},
        "strategy": {"type": "continuation"},
    }
    history.sessions.mutate_metadata(
        session.address,
        lambda metadata: metadata.__setitem__("compaction_policy", session_policy),
    )
    current = await history.read()
    assert current["compaction_policy"]["enabled"] is True
    assert current["compaction_policy"]["trigger"] == {"type": "input_tokens", "tokens": 50_000}

    # A metadata-only change leaves the incremental transcript cursor at the end.
    cursor = inherited["next_after"]
    unchanged = await history.read(method="chat.timeline", after=cursor)
    assert "compaction_policy" not in unchanged
    refreshed = await history.read(
        method="chat.timeline", after=cursor, refresh_compaction_policy=True
    )
    assert refreshed["incremental"] and refreshed["next_after"] == cursor
    assert refreshed["compaction_policy"] == current["compaction_policy"]
    assert not refreshed["items"] and "context_usage" not in refreshed

    older = await history.read(before=current["messages"][0]["id"])
    assert "compaction_policy" not in older


@pytest.mark.asyncio
async def test_history_omits_the_policy_when_the_agent_no_longer_resolves(
    history: _History,
) -> None:
    session = history.sessions.create("former", project_id="vbot", session_id="orphaned")
    session.append(ChatMessage.user("Hello"))

    result = await history.read(agent_id="former@vbot", session_id="orphaned")

    assert result["messages"]
    assert "compaction_policy" not in result
    assert result["agent_name"] is None

    # The owning Extension keeps the participant's display name even when the
    # ordinary roster resolver does not know it. Its delegated Sessions share it.
    binding = SessionAddress("vbot", "tmp_participant", "bound")
    history.sessions.create_bound_temporary_session(
        binding,
        owner_name="factory",
        group_id="work",
        participant_id="review",
        config={"name": "Release reviewer"},
    )
    child = history.sessions.create(binding.agent_id, project_id="vbot", session_id="child")
    for session_id in (binding.session_id, child.id):
        timeline = await history.read(
            method="chat.timeline", agent_id="tmp_participant@vbot", session_id=session_id
        )
        assert timeline["agent_name"] == "Release reviewer"


@pytest.mark.asyncio
async def test_subagent_inspect_dispatches_the_exact_qualified_work_address() -> None:
    calls: list[tuple[str, str, str, str | None]] = []

    class Subagents:
        async def inspect(
            self, agent_id: str, session_id: str, work_id: str, *, project_id: str | None = None
        ) -> dict[str, Any]:
            calls.append((agent_id, session_id, work_id, project_id))
            return {"id": work_id, "status": "completed", "result": "done"}

    state = SimpleNamespace(runtime=SimpleNamespace(subagents=Subagents()))

    response = await call(
        state,
        "subagent.inspect",
        id="sub-work-one",
        agent_id="worker@project-one",
        session_id="child-session",
    )

    assert response["result"]["result"] == "done"
    assert calls == [("worker", "child-session", "sub-work-one", "project-one")]


@pytest.mark.asyncio
async def test_subagent_tree_lists_every_depth_with_its_session(history: _History) -> None:
    sessions = history.sessions
    runtime = history.state.runtime
    runtime.chat_run_manager = history.state.chat_runs
    runtime.subagents = SubAgentCoordinator(runtime, None)
    root = sessions.create("worker", "root-session", project_id="project-one")

    def linked(parent: ChatSession, name: str, title: str) -> ChatSession:
        session = sessions.create(
            "helper", f"{name}-session", project_id="project-one", metadata={"title": title}
        )
        link_session(
            sessions,
            session.address,
            subagent_id=f"sub-{name}",
            parent=parent.address,
            run_id="parent-run",
            tool_call_id=None,
            tool_call_index=None,
        )
        seed_history(session, [_summary(f"old-{name}", "earlier")])
        return session

    child = linked(root, "child", "Research")
    grandchild = linked(child, "grandchild", "Check")
    # Inspection selects the latest settled Run even outside the conversational
    # kinds used when reporting the last turn to the Parent Agent.
    await sessions.start_run(
        Run(
            run_id="last",
            agent_id="helper",
            project_id="project-one",
            session_id=grandchild.id,
            run_kind=RunKind.CRON,
        )
    )
    summary = complete_run(grandchild, replace(_summary("last", "latest"), status="failed"))
    assert summary.timing
    release = asyncio.Event()

    async def execute(run: Run) -> str:
        await release.wait()
        return "done"

    active = await history.state.chat_runs.start(child.address, execute)
    try:
        await active.wait_admitted()
        active.emit("tool_call_started", {"tool_call": {"name": "read"}})
        result = await history.read(
            method="subagent.tree", agent_id="worker@project-one", session_id=root.id
        )
    finally:
        release.set()
        await active.wait()

    assert result == {
        "subagents": [
            {
                "id": "sub-child",
                "title": "Research",
                "agent_id": "helper@project-one",
                "session_id": "child-session",
                "parent_id": None,
                "status": "working",
                "generation_id": child.generation_id,
                "run_id": active.id,
                "item_id": None,
                "started_at": active.created_at,
                "duration_ms": None,
                "tool_name": "read",
                "last_run_id": None,
                "last_run_status": None,
            },
            {
                "id": "sub-grandchild",
                "title": "Check",
                "agent_id": "helper@project-one",
                "session_id": "grandchild-session",
                "parent_id": "sub-child",
                "status": "idle",
                "generation_id": grandchild.generation_id,
                "run_id": None,
                "item_id": None,
                "started_at": summary.timing["started_at"],
                "duration_ms": TIMING["duration_ms"],
                "tool_name": None,
                "last_run_id": "last",
                "last_run_status": "failed",
            },
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.history", "chat.timeline"])
async def test_an_automation_prompt_names_the_automation_that_started_its_run(
    history: _History, method: str
):
    # Older SSH inputs include the binding fingerprint in Session provenance.
    source_id = "feed_" + "9" * 64
    session = history.session(metadata={"input_source_id": source_id})
    sources = {
        "scheduled": Run(run_id="scheduled", agent_id="coder", session_id=session.id),
        "deleted": Run(run_id="deleted", agent_id="coder", session_id=session.id),
        "input": Run(run_id="input", agent_id="coder", session_id=session.id),
        "typed": Run(run_id="typed", agent_id="coder", session_id=session.id),
    }
    sources["scheduled"].schedule_id = "schedule-a"
    sources["deleted"].schedule_id = "schedule-gone"
    sources["input"].accessor_input_id = f"{source_id}:request"
    await history.sessions.accept_accessor_input_async(
        session.address, f"{source_id}:request", request_hash="hash", payload={}, queue_id="queue"
    )
    for run_id, run in sources.items():
        await history.sessions.start_run(run)
        writer = session.for_run(run_id)
        writer.append(replace(ChatMessage.user(f"{run_id} prompt"), id=f"{run_id}-prompt"))
        # A follow-up in the same Run is the user's own message, not the prompt.
        writer.append(replace(ChatMessage.user(f"{run_id} follow-up"), id=f"{run_id}-follow"))
        complete_run(writer, _summary(run_id, f"{run_id}-end"))
    result = await history.read(method=method, session_id=session.id)
    labels = {
        message["id"]: message.get("automation")
        for message in result["messages"]
        if message["role"] == "user"
    }
    assert labels == {
        "scheduled-prompt": {"kind": "schedule", "id": "schedule-a", "name": "Daily report"},
        "scheduled-follow": None,
        # A deleted Automation still marks its prompt, without a name.
        "deleted-prompt": {"kind": "schedule", "id": "schedule-gone"},
        "deleted-follow": None,
        "input-prompt": {"kind": "task_input", "id": "feed", "name": "Feed"},
        "input-follow": None,
        "typed-prompt": None,
        "typed-follow": None,
    }
