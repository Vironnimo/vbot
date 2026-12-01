"""The built-in status Tool through production dispatch.

The report text itself is built by ``core.chat.status_report`` and covered with the /status
command in ``tests/core/chat/test_commands_status.py``; these tests guard the Tool's target
selection, its refusals, and that it feeds the report from the services it was registered with.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from core.activity import SessionActivityState
from core.agents.agents import Agent
from core.chat import (
    CommandDispatcher,
    CommandExecutionContext,
    ReplySurface,
)
from core.chat.messages import ChatMessage
from core.chat.status_report import STATUS_PLACEHOLDER, ReasoningIntent, status_session_facts
from core.models.models import Capabilities, Model, ModelRegistry, ReasoningCapabilities
from core.permissions import PermissionBoundary
from core.projects import (
    AgentResolutionError,
    AgentResolver,
    ModelConfigurationError,
    ProjectStore,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    RuntimeAgent,
)
from core.runs import ChatRunManager, Run
from core.sessions import (
    SESSION_WORKING_PROJECT_META_KEY,
    ChatSessionManager,
    SessionAddress,
    SessionNotFoundError,
    SessionStatusSnapshot,
)
from core.settings.settings import SettingsValidationError
from core.tools import ToolAccess, ToolContext, ToolRegistry
from core.tools.status import STATUS_TOOL_NAME, register_status_tool
from tests.core.tools.tools_test_support import dispatch_as_executor


def _make_agent(**overrides: Any) -> Agent:
    agent = Agent(
        id="coder",
        name="Coder",
        model="openai/gpt-5.2",
        fallback_models=["openai/gpt-5.1"],
        workspace="workspace",
        temperature=0.3,
        thinking_effort="none",
        tool_access=ToolAccess(mode="all"),
        allowed_skills=["*"],
        tools={},
        created_at="2026-05-18T10:00:00+00:00",
        updated_at="2026-05-18T10:00:00+00:00",
    )
    return replace(agent, **overrides)


def _make_model(**overrides: Any) -> Model:
    model = Model(
        model_id="gpt-5.2",
        name="GPT-5.2",
        capabilities=Capabilities(
            vision=True,
            tools=True,
            json_mode=True,
            reasoning=ReasoningCapabilities(supported=True),
        ),
        context_window=200_000,
        max_output_tokens=8_192,
    )
    return replace(model, **overrides)


def _context(tmp_path: Path, *, project_id: str | None = None) -> ToolContext:
    return ToolContext(
        agent_id="coder",
        session_id="session-one",
        run_id="run-one",
        tool_call_id="call-one",
        tool_name=STATUS_TOOL_NAME,
        tool_call_index=0,
        workspace=tmp_path,
        vbot_root=tmp_path,
        data_root=tmp_path,
        project_id=project_id,
        permissions=PermissionBoundary.UNRESTRICTED,
    )


class _StubResolver:
    """Returns one Agent for every target and records the targets it was asked for."""

    def __init__(self, agent: Agent, *, missing: tuple[str, ...] = ()) -> None:
        self._agent = agent
        self._missing = missing
        self.calls: list[tuple[str | None, str, str | None]] = []
        self.included_temporary: list[bool] = []

    def resolve_agent(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        include_temporary: bool = False,
        require_model: bool = True,
    ) -> Agent:
        self.calls.append((project_id, agent_id, session_id))
        self.included_temporary.append(include_temporary)
        if agent_id in self._missing:
            raise ResolutionAgentNotFoundError(f"Agent not found: {agent_id}")
        return self._agent

    async def resolve_agent_async(
        self, project_id: str | None, agent_id: str, *, session_id: str | None = None
    ) -> Agent:
        return self.resolve_agent(project_id, agent_id, session_id=session_id)


class _RaisingResolver:
    def __init__(self, error: ValueError) -> None:
        self._error = error

    def resolve_agent(
        self,
        _project_id: str | None,
        _agent_id: str,
        *,
        session_id: str | None = None,
        include_temporary: bool = False,
    ) -> Agent:
        raise self._error


class _StubSession:
    def __init__(self, messages: list[ChatMessage]) -> None:
        self._messages = messages

    def load(self) -> list[ChatMessage]:
        return list(self._messages)

    def status_snapshot(self) -> SessionStatusSnapshot:
        facts = status_session_facts(self._messages)
        return SessionStatusSnapshot(
            first_message_at=facts.first_message_at,
            user_message_count=facts.user_message_count,
            latest_assistant_usage=facts.latest_assistant_usage,
            session_usage=facts.session_usage,
            context_messages=tuple(self._messages),
        )


class _StubSessions:
    def __init__(self, messages: list[ChatMessage], working_project_id: str | None = None) -> None:
        self._session = _StubSession(messages)
        self._working_project_id = working_project_id
        self.calls: list[tuple[str, str, str | None]] = []
        self.addresses: set[SessionAddress] = set()

    def list_agent_ids(self, project_id: str | None) -> list[str]:
        return [address.agent_id for address in self.addresses if address.project_id == project_id]

    def exists(self, address: SessionAddress) -> bool:
        return address in self.addresses

    def get(self, address: SessionAddress) -> _StubSession:
        self.calls.append((address.agent_id, address.session_id, address.project_id))
        return self._session

    def metadata_value(self, address: SessionAddress, key: str) -> Any:
        assert key == SESSION_WORKING_PROJECT_META_KEY
        return address.project_id or self._working_project_id


class _NotFoundSessions:
    def list_agent_ids(self, project_id: str | None) -> list[str]:
        return []

    def exists(self, address: SessionAddress) -> bool:
        return False

    def get(self, address: SessionAddress) -> _StubSession:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")


class _StubModels:
    def __init__(self, model: Model) -> None:
        self._model = model

    def get(self, _provider_id: str, _model_id: str) -> Model:
        return self._model


class _StubProject:
    def __init__(self, project_id: str, display_name: str) -> None:
        self.project_id = project_id
        self.display_name = display_name


class _StubProjects:
    def __init__(self, project: _StubProject) -> None:
        self._project = project

    def get(self, project_id: str) -> _StubProject:
        if project_id != self._project.project_id:
            raise KeyError(project_id)
        return self._project


def _registry(
    *,
    resolver: Any = None,
    sessions: Any = None,
    models: Any = None,
    chat_runs: ChatRunManager | None = None,
    started_at: datetime | None = None,
    **options: Any,
) -> ToolRegistry:
    registry = ToolRegistry()
    register_status_tool(
        registry,
        cast(AgentResolver, resolver or _StubResolver(_make_agent())),
        cast(ChatSessionManager, sessions if sessions is not None else _StubSessions([])),
        cast(ModelRegistry, models or _StubModels(_make_model())),
        chat_runs or ChatRunManager(),
        started_at,
        **options,
    )
    return registry


def _dispatch(
    registry: ToolRegistry,
    tmp_path: Path,
    arguments: dict[str, object] | None = None,
    *,
    project_id: str | None = None,
    allowed_tools: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    context = _context(tmp_path, project_id=project_id)
    return asyncio.run(dispatch_as_executor(registry, context, arguments or {}, allowed_tools))


def test_schema_offers_only_the_optional_target() -> None:
    tool = _registry().get(STATUS_TOOL_NAME)

    assert set(tool.parameters["properties"]) == {"agent_id", "session_id"}
    assert tool.parameters["required"] == []
    assert tool.open_input_schema is True


def test_status_tool_reports_the_current_session_like_the_status_command(tmp_path: Path) -> None:
    session_started = datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
    started_at = datetime(2026, 5, 18, 9, 0, tzinfo=UTC)
    messages = [
        ChatMessage.user("Status check", timestamp=session_started),
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content="All systems go.",
            usage={
                "input_tokens": 1234,
                "output_tokens": 42,
                "cache_read_tokens": 800,
                "cache_write_tokens": 100,
                "context_usage": {
                    "tokens": 1276,
                    "estimated": False,
                    "context_window": 128_000,
                },
            },
            timestamp=session_started,
        ),
    ]
    resolver = cast(AgentResolver, _StubResolver(_make_agent()))
    sessions = cast(ChatSessionManager, _StubSessions(messages))
    models = cast(ModelRegistry, _StubModels(_make_model(name="GPT-5.2 Registry")))
    activity = {SessionAddress(None, "coder", "session-one"): SessionActivityState("waiting")}
    dispatcher = CommandDispatcher(
        ChatRunManager(),
        agent_resolver=resolver,
        sessions=sessions,
        models=models,
        started_at=started_at,
        activity_state=activity.__getitem__,
    )
    prepared = dispatcher.prepare("/status")
    assert prepared is not None
    command_result = asyncio.run(
        dispatcher.execute(
            prepared,
            CommandExecutionContext(
                agent_id="coder",
                session_id="session-one",
                project_id=None,
                reply_surface=ReplySurface.webui(),
            ),
        )
    )
    assert command_result.feedback is not None
    registry = _registry(
        resolver=resolver,
        sessions=sessions,
        models=models,
        started_at=started_at,
        activity_state=activity.__getitem__,
    )

    result = _dispatch(registry, tmp_path)

    assert result["ok"] is True
    data = result["data"]
    assert (set(data), data["agent_id"], data["session_id"]) == (
        {"text", "agent_id", "session_id"},
        "coder",
        "session-one",
    )

    def _without_live_time_lines(status_text: str) -> list[str]:
        return [
            line
            for line in status_text.splitlines()
            if not line.startswith(("Session started:", "App uptime:", "Current time:"))
        ]

    # Only the user's /status reports the wire profile; Agents cannot act on it.
    wire_lines = ("Wire profile:", "Learned wire facts:")
    assert _without_live_time_lines(data["text"]) == [
        line
        for line in _without_live_time_lines(command_result.feedback.text)
        if not line.startswith(wire_lines)
    ]
    assert f"Wire profile: {STATUS_PLACEHOLDER}" in command_result.feedback.text.splitlines()
    assert not any(line.startswith(wire_lines) for line in data["text"].splitlines())
    assert "Agent: Coder (openai/gpt-5.2)" in data["text"]
    assert "Activity: waiting" in data["text"]
    assert "Active Run: none" in data["text"]
    assert "Session cache: read 800 / 1234 (64.8% hit), write 100" in data["text"]
    assert "Context usage: 1276 / 128000" in data["text"]


@pytest.mark.parametrize(
    "project_id",
    [
        pytest.param("vbot", id="project-run"),
        pytest.param(None, id="identity-session-working-in-the-project"),
    ],
)
def test_status_tool_reports_through_the_services_it_was_registered_with(
    tmp_path: Path, project_id: str | None
) -> None:
    # The resolver and the Session lookup receive the address and the Session (whose
    # Agent overrides the report must reflect), and the Model registry, the Project
    # store, the reasoning describer and the Context window resolver each feed their
    # report line. The Project reported is the one the Session works in, for an
    # Identity Session too.
    resolver = _StubResolver(_make_agent(thinking_effort="xhigh", temperature=None))
    # No step recorded the window its Context fills yet.
    sessions = _StubSessions(
        [
            ChatMessage.assistant(
                model="openai/gpt-5.2",
                content="Done.",
                usage={"input_tokens": 1234, "context_usage": {"tokens": 1276}},
            )
        ],
        working_project_id="vbot",
    )
    described: list[tuple[str, str | None]] = []
    capacity_agents: list[str] = []

    def describe_render(agent: RuntimeAgent) -> ReasoningIntent:
        described.append((agent.model, agent.thinking_effort))
        return ReasoningIntent("effort", effort_level="max")

    async def context_capacity(agent: RuntimeAgent) -> int:
        capacity_agents.append(agent.model)
        return 272_000

    registry = _registry(
        resolver=resolver,
        sessions=sessions,
        models=_StubModels(_make_model(name="GPT-5.2 Registry", recommended_temperature=1.0)),
        projects=cast(ProjectStore, _StubProjects(_StubProject("vbot", "vBot"))),
        context_window_resolver=context_capacity,
        reasoning_render_describer=describe_render,
    )

    result = _dispatch(registry, tmp_path, project_id=project_id)

    text = result["data"]["text"]
    assert resolver.calls == [(project_id, "coder", "session-one")]
    assert resolver.included_temporary == [True]
    assert sessions.calls == [("coder", "session-one", project_id)]
    assert described == [("openai/gpt-5.2", "xhigh")]
    assert capacity_agents == ["openai/gpt-5.2"]
    for line in (
        "Project: vBot (vbot)",
        "Context usage: 1276 / 272000",
        "Model display name: GPT-5.2 Registry",
        "Selected thinking effort: xhigh",
        "Actual model thinking effort: max",
        "Temperature: provider default (Model recommends 1)",
        "Top P: provider default",
    ):
        assert line in text


def _unknown_configured_zone() -> str:
    raise SettingsValidationError("settings.timezone is not a known IANA timezone")


@pytest.mark.parametrize(
    ("timezone_name_loader", "zone_names"),
    [
        pytest.param(lambda: "Europe/Berlin", {"CET", "CEST"}, id="configured-zone"),
        pytest.param(_unknown_configured_zone, {"UTC"}, id="unknown-zone-reports-in-utc"),
    ],
)
def test_status_times_name_the_configured_zone_or_utc(
    tmp_path: Path, timezone_name_loader: Any, zone_names: set[str]
) -> None:
    # status only reads: an unusable configured zone must not cost the report.
    registry = _registry(timezone_name_loader=timezone_name_loader)

    result = _dispatch(registry, tmp_path)

    [current] = [
        line for line in result["data"]["text"].splitlines() if line.startswith("Current time:")
    ]
    assert current.rsplit(" ", 1)[1] in zone_names


@pytest.mark.parametrize(
    ("resolver_error", "expected_code"),
    [
        (ResolutionAgentNotFoundError("Agent not found: coder"), "agent_not_found"),
        (ResolutionProjectNotFoundError("Project not found: vbot"), "project_not_found"),
        (AgentResolutionError("agent 'coder' has no usable model"), "agent_unavailable"),
        (ModelConfigurationError("Session Model is unavailable"), "agent_unavailable"),
    ],
)
def test_status_tool_reports_why_the_target_agent_cannot_be_resolved(
    tmp_path: Path, resolver_error: ValueError, expected_code: str
) -> None:
    # Only a missing Agent or Project is "not found"; an Agent that exists but
    # cannot run reports the resolver's reason instead.
    registry = _registry(resolver=_RaisingResolver(resolver_error))

    result = _dispatch(registry, tmp_path, project_id="vbot")

    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == expected_code
    if expected_code == "agent_unavailable":
        assert error["retryable"] is False
        assert str(resolver_error) in error["message"]
        assert "coder@vbot" in error["message"]


@pytest.mark.parametrize(
    ("arguments", "agent_id", "session_id", "hint"),
    [
        (
            {"session_id": "missing"},
            "coder",
            "missing",
            "agent_id",
        ),
        (
            {"agent_id": "worker", "session_id": "missing"},
            "worker",
            "missing",
            "session_id",
        ),
        # Nothing was named, so there is no other call to suggest.
        ({"session_id": "current"}, "coder", "session-one", ""),
        # This literal Agent exists, even though it owns no Sessions yet.
        (
            {"agent_id": "current", "session_id": "ses_report"},
            "current",
            "ses_report",
            "session_id",
        ),
    ],
)
def test_status_tool_names_the_next_call_when_session_is_missing(
    tmp_path: Path, arguments: dict[str, object], agent_id: str, session_id: str, hint: str
) -> None:
    registry = _registry(sessions=_NotFoundSessions())

    result = _dispatch(registry, tmp_path, arguments)

    assert result["error"]["code"] == "session_not_found"
    message = result["error"]["message"]
    assert agent_id in message and session_id in message
    assert hint in message
    assert "Omit" not in message


def test_status_tool_names_the_next_call_when_agent_is_missing(tmp_path: Path) -> None:
    registry = _registry(resolver=_RaisingResolver(ResolutionAgentNotFoundError("Agent not found")))

    result = _dispatch(registry, tmp_path, {"agent_id": "gone", "session_id": "s"})

    assert result["error"]["code"] == "agent_not_found"
    assert "gone" in result["error"]["message"] and "agent_id" in result["error"]["message"]


def test_status_tool_rejects_agent_id_without_session_id(tmp_path: Path) -> None:
    sessions = _StubSessions([])
    registry = _registry(sessions=sessions)

    result = _dispatch(registry, tmp_path, {"agent_id": "other"})
    own = _dispatch(registry, tmp_path, {"agent_id": "coder"})

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_arguments"
    assert "other" in result["error"]["message"] and "session_id" in result["error"]["message"]
    # Naming yourself without a Session checks the current Session.
    assert own["ok"] is True
    assert sessions.calls == [("coder", "session-one", None)]


@pytest.mark.parametrize(
    ("arguments", "target"),
    [
        # Placeholders and words for "my current Session" mean omission.
        ({"session_id": "", "agent_id": " "}, ("coder", "session-one")),
        ({"session_id": "current", "agent_id": "null"}, ("coder", "session-one")),
        ({"session_id": "current", "agent_id": "current"}, ("coder", "session-one")),
        ({"session_id": "this", "id": "."}, ("coder", "session-one")),
        ({"session": "ses_abcdefghijkl"}, ("coder", "ses_abcdefghijkl")),
        ({"agent": "worker", "sessionId": "ses_abcdefghijkl"}, ("worker", "ses_abcdefghijkl")),
        # A Session id sent as "id" is read as session_id.
        ({"id": "ses_abcdefghijkl"}, ("coder", "ses_abcdefghijkl")),
        ({"id": "ses_abcdefghijkl", "session_id": "none"}, ("coder", "ses_abcdefghijkl")),
        (
            {"id": "ses_abcdefghijkl", "session_id": "ses_abcdefghijkl"},
            ("coder", "ses_abcdefghijkl"),
        ),
        ({"id": "ses_abcdefghijkl", "agent_id": "worker"}, ("worker", "ses_abcdefghijkl")),
        # An Agent's name that starts like a task id is no task id.
        (
            {"agent_id": "sub_reviewer", "session_id": "ses_abcdefghijkl"},
            ("sub_reviewer", "ses_abcdefghijkl"),
        ),
    ],
)
def test_status_tool_reads_clear_targets_written_other_ways(
    tmp_path: Path, arguments: dict[str, object], target: tuple[str, str]
) -> None:
    sessions = _StubSessions([])
    registry = _registry(
        sessions=sessions, resolver=_StubResolver(_make_agent(), missing=("current", "null"))
    )

    result = _dispatch(registry, tmp_path, arguments)

    assert result["ok"] is True, result
    assert (result["data"]["agent_id"], result["data"]["session_id"]) == target
    assert sessions.calls == [(*target, None)]


@pytest.mark.parametrize(
    ("agent_id", "session_id"),
    [("current", "current"), ("none", "mine"), ("cmd_abcdefghijkl", "sub_named")],
)
def test_status_prefers_existing_ids_to_placeholder_or_task_spellings(
    tmp_path: Path, agent_id: str, session_id: str
) -> None:
    sessions = _StubSessions([])
    sessions.addresses.add(SessionAddress(None, agent_id, session_id))
    registry = _registry(sessions=sessions)
    arguments: dict[str, object] = {"agent_id": agent_id, "session_id": session_id}
    result = _dispatch(registry, tmp_path, arguments)
    assert (result["data"]["agent_id"], result["data"]["session_id"]) == (agent_id, session_id)
    conflict = _dispatch(registry, tmp_path, {**arguments, "id": "ses_other"})
    assert conflict["error"]["code"] == "invalid_arguments"
    assert (
        session_id in conflict["error"]["message"] and "ses_other" in conflict["error"]["message"]
    )
    assert sessions.calls == [(agent_id, session_id, None)]


def test_status_reads_project_agent_addresses_within_the_callers_scope(tmp_path: Path) -> None:
    resolver = _StubResolver(_make_agent())
    sessions = _StubSessions([])
    registry = _registry(resolver=resolver, sessions=sessions)
    target: dict[str, object] = {"agent_id": "worker@team", "session_id": "ses_child"}

    same = _dispatch(registry, tmp_path, target, project_id="team")
    assert same["ok"] and same["data"]["agent_id"] == "worker"
    for scope in ("elsewhere", None):
        rejected = _dispatch(registry, tmp_path, target, project_id=scope)
        assert rejected["error"]["code"] == "invalid_arguments"
        assert "worker@team" in rejected["error"]["message"]
    assert resolver.calls == [("team", "worker", "ses_child")]
    assert resolver.included_temporary == [False]
    assert sessions.calls == [("worker", "ses_child", "team")]


@pytest.mark.parametrize(
    ("arguments", "tasks_callable", "message"),
    [
        (
            {"id": "sub_abcdefghijkl"},
            True,
            "status was not run: sub_abcdefghijkl is a Sub-Agent id. To see that Sub-Agent, "
            'call background_tasks {"action": "status", "id": "sub_abcdefghijkl"}. status '
            "reports a chat Session and takes session_id, with agent_id for another Agent's "
            "Session.",
        ),
        (
            {"work_id": "sub_abcdefghijkl", "agent_id": "worker", "id": "ses_abcdefghijkl"},
            True,
            "status was not run: sub_abcdefghijkl is a Sub-Agent id. To see that Sub-Agent, "
            'call background_tasks {"action": "status", "id": "sub_abcdefghijkl"}. status '
            "reports a chat Session and takes session_id, with agent_id for another Agent's "
            "Session.",
        ),
        (
            {"session_id": "cmd_abcdefghijkl"},
            True,
            "status was not run: cmd_abcdefghijkl is a background command id. To see that "
            'command, call background_tasks {"action": "status", "id": "cmd_abcdefghijkl"}. '
            "status reports a chat Session and takes session_id, with agent_id for another "
            "Agent's Session.",
        ),
        (
            {"agent_id": "cmd_abcdefghijkl"},
            True,
            "status was not run: cmd_abcdefghijkl is a background command id. To see that "
            'command, call background_tasks {"action": "status", "id": "cmd_abcdefghijkl"}. '
            "status reports a chat Session and takes session_id, with agent_id for another "
            "Agent's Session.",
        ),
        # background_tasks is named only when the Agent can call it.
        (
            {"id": "sub_abcdefghijkl"},
            False,
            "status was not run: sub_abcdefghijkl is a Sub-Agent id. status reports a chat "
            "Session and takes session_id, with agent_id for another Agent's Session.",
        ),
        (
            {"id": "cmd_abcdefghijkl"},
            False,
            "status was not run: cmd_abcdefghijkl is a background command id. status reports a "
            "chat Session and takes session_id, with agent_id for another Agent's Session.",
        ),
        (
            {"id": "worker"},
            True,
            'status was not run: it has no "id" parameter, so "worker" is ambiguous. Pass a '
            'Session as "session_id", with "agent_id" for another Agent\'s Session, or omit '
            "both to check your current Session.",
        ),
        (
            {"id": "ses_abcdefghijkl", "session_id": "ses_zzzzzzzzzzzz"},
            True,
            'session_id is "ses_zzzzzzzzzzzz" and id is "ses_abcdefghijkl"',
        ),
        (
            {"session_id": "ses_abcdefghijkl", "session": "ses_zzzzzzzzzzzz"},
            True,
            'Conflicting values for session_id: session_id is "ses_abcdefghijkl" and session '
            'is "ses_zzzzzzzzzzzz". Send only the intended one.',
        ),
        ({"session_id": "other/session"}, True, "other/session"),
        ({"action": "delete"}, True, "delete"),
    ],
    ids=[
        "subagent-id",
        "work_id-first",
        "command-id-as-session_id",
        "command-id-as-agent_id",
        "subagent-id-without-background_tasks",
        "command-id-without-background_tasks",
        "unknown-id",
        "id-and-session_id-conflict",
        "session-aliases-conflict",
        "malformed-session",
        "unsupported-action",
    ],
)
def test_status_tool_refuses_unclear_ids_before_lookup(
    tmp_path: Path, arguments: dict[str, object], tasks_callable: bool, message: str
) -> None:
    sessions = _StubSessions([])
    registry = _registry(
        sessions=sessions, resolver=_StubResolver(_make_agent(), missing=("cmd_abcdefghijkl",))
    )
    tools = (STATUS_TOOL_NAME, "background_tasks") if tasks_callable else (STATUS_TOOL_NAME,)

    result = _dispatch(registry, tmp_path, arguments, allowed_tools=tools)

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_arguments"
    assert message in result["error"]["message"]
    assert sessions.calls == []


@pytest.mark.parametrize(
    "arguments",
    (
        {"request": {"operation": "current"}},
        {"current": {}},
        {"action": "current"},
    ),
)
def test_status_tool_accepts_recognizable_operation_shapes(
    tmp_path: Path,
    arguments: dict[str, object],
) -> None:
    result = _dispatch(_registry(), tmp_path, arguments)

    assert result["ok"] is True
    assert result["data"]["session_id"] == "session-one"


@pytest.mark.asyncio
async def test_status_tool_reports_the_target_sessions_activity_and_active_run(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    chat_runs = ChatRunManager()

    async def execute(_run: Run) -> str:
        started.set()
        await release.wait()
        return "done"

    target = SessionAddress(project_id="vbot", agent_id="reviewer", session_id="session-two")
    run = await chat_runs.start(target, execute)
    await started.wait()
    activity = {target: SessionActivityState("working")}
    registry = _registry(chat_runs=chat_runs, activity_state=activity.__getitem__)
    context = _context(tmp_path, project_id="vbot")
    arguments = {"agent_id": "reviewer", "session_id": "session-two"}

    result = await dispatch_as_executor(registry, context, arguments)
    expected_updated_at = run.updated_at
    release.set()
    await run.wait()

    assert result["ok"] is True
    data = cast(dict[str, Any], result["data"])
    text = cast(str, data["text"])
    assert "Activity: working" in text
    assert f"Active Run: {run.id}" in text
    assert f"Run created at: {run.created_at}" in text
    assert f"Run updated at: {expected_updated_at}" in text
    assert data["agent_id"] == "reviewer"
    assert data["session_id"] == "session-two"

    activity[target] = SessionActivityState("waiting")
    waiting = await dispatch_as_executor(registry, context, arguments)
    assert waiting["ok"] is True
    assert "Activity: waiting" in waiting["data"]["text"]
    assert "Active Run: none" in waiting["data"]["text"]
