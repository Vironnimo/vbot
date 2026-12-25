"""Slash commands sent for a new Session: which answer without one, which create it, which wait.

A message for a new Session names no Session yet. ``execute_for_new_session``
runs a command as its spec's ``new_session_mode`` declares, and only a command
that creates the Session and uses it leaves a Session behind.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from core.chat import (
    CommandDispatcher,
    CommandFeedback,
    CommandOutcome,
    ExtensionCommandContext,
    NewSessionCommandContext,
    ReplySurface,
)
from core.chat.errors import ChatSessionError
from core.chat.messages import ChatMessage
from core.projects import AgentOverrides, ModelConfigurationError
from core.runs import ChatRunManager, RunAdmissionBlockedError
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    ChatSessionManager,
    SessionAddress,
    WorkingProjectChoice,
)
from tests.core.chat.commands_test_support import _make_agent, _prepared

UNUSABLE_MODEL = "openai/unusable"


class _Resolver:
    """Resolves ``coder`` with the overrides a new Session starts with; one Model is unusable."""

    def __init__(self) -> None:
        self.agent = _make_agent()

    async def resolve_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
    ) -> Any:
        overrides = new_session_overrides or AgentOverrides()
        if overrides.model == UNUSABLE_MODEL:
            raise ModelConfigurationError(
                f"model is not usable in this instance: {overrides.model}"
            )
        return replace(self.agent, **overrides.agent_changes())

    async def resolve_working_project_async(
        self,
        project_id: str | None,
        agent: Any,
        *,
        requested: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    ) -> str | None:
        # ``coder`` has no default Project; every requested Project exists.
        if project_id is not None:
            return project_id
        return None if requested is AGENT_DEFAULT_PROJECT else cast("str | None", requested)

    def effective_config(
        self, project_id: str | None, agent_id: str, *, session_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        return {"model": {"value": self.agent.model, "source": "agent"}}


@pytest.fixture
def sessions(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    del current_format_data_directory
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    yield manager
    manager.close()


@pytest.fixture
def chat_runs(sessions: ChatSessionManager) -> ChatRunManager:
    return ChatRunManager(persistence=sessions)


@pytest.fixture
def dispatcher(sessions: ChatSessionManager, chat_runs: ChatRunManager) -> CommandDispatcher:
    return CommandDispatcher(
        chat_runs,
        agent_resolver=cast(Any, _Resolver()),
        sessions=sessions,
    )


def _context(
    working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT, **overrides: Any
) -> NewSessionCommandContext:
    return NewSessionCommandContext(
        agent_id="coder",
        project_id=None,
        reply_surface=ReplySurface.webui(),
        agent_overrides=AgentOverrides(**overrides),
        working_project_id=working_project_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "overrides", "reply"),
    [
        pytest.param("/help", {}, "/status", id="help"),
        pytest.param("/status", {}, "openai/gpt-5.2", id="status"),
        # The Model the new Session would start with, an override included.
        pytest.param("/model", {"model": "openai/gpt-mini"}, "openai/gpt-mini", id="model"),
        pytest.param("/new", {}, "already a new session", id="new"),
    ],
)
async def test_session_less_commands_answer_without_creating_a_session(
    dispatcher: CommandDispatcher,
    sessions: ChatSessionManager,
    message: str,
    overrides: dict[str, Any],
    reply: str,
) -> None:
    result = await dispatcher.execute_for_new_session(
        _prepared(dispatcher, message), replace(_context(**overrides), session_id="caller-session")
    )

    assert result.session_id is None
    assert result.outcome.feedback is not None
    assert reply in result.outcome.feedback.text
    assert sessions.list("coder") == []


@pytest.mark.asyncio
async def test_commands_that_need_a_session_leave_it_uncreated(
    dispatcher: CommandDispatcher, sessions: ChatSessionManager
) -> None:
    # All share the same refusal before any command handler can run.
    for message in (
        "/agent planner",
        "/btw",
        "/compact",
        "/handoff",
        "/reflect",
        "/rename Release",
        "/stop",
    ):
        prepared = _prepared(dispatcher, message)
        result = await dispatcher.execute_for_new_session(prepared, _context())

        assert result.session_id is None, message
        assert result.outcome.command == prepared.name
        feedback = result.outcome.feedback
        assert feedback is not None and feedback.kind == "notice", message
        assert f"/{prepared.name}" in feedback.text
        assert sessions.list("coder") == [], message


@pytest.mark.asyncio
@pytest.mark.parametrize("uses_session", [True, False], ids=["used", "unused"])
@pytest.mark.parametrize("requested_id", [None, "caller-session"])
async def test_a_creating_command_keeps_its_session_only_when_it_used_it(
    dispatcher: CommandDispatcher,
    sessions: ChatSessionManager,
    chat_runs: ChatRunManager,
    uses_session: bool,
    requested_id: str | None,
) -> None:
    observed: list[str] = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
        observed.append(context.session_id)
        entered.set()
        await release.wait()
        if uses_session:
            address = SessionAddress(context.project_id, context.agent_id, context.session_id)
            sessions.get(address).append(ChatMessage.user("Workflow brief"))
        return CommandOutcome(
            command="workflow", feedback=CommandFeedback(kind="notice", text="Started.")
        )

    dispatcher.register_extension_command(
        "fixture", name="workflow", description="Start the workflow.", handler=handler
    )

    pending = asyncio.create_task(
        dispatcher.execute_for_new_session(
            _prepared(dispatcher, "/workflow"),
            replace(
                _context(working_project_id="vbot", model="openai/gpt-mini"),
                session_id=requested_id,
            ),
        )
    )
    await entered.wait()
    async with chat_runs.session_admission_guard(SessionAddress(None, "coder", "unrelated")):
        pass
    # A command may await before it starts its first Run. Its new Session and
    # resolved owners stay reserved throughout that preparation too.
    try:
        with pytest.raises(RunAdmissionBlockedError):
            async with chat_runs.agent_admission_guard("coder", project_id=None):
                pytest.fail("the new command still uses this Agent")
        with pytest.raises(RunAdmissionBlockedError):
            async with chat_runs.project_admission_guard("vbot"):
                pytest.fail("the new command still uses this Working Project")
        with pytest.raises(RunAdmissionBlockedError):
            async with chat_runs.session_admission_guard(
                SessionAddress(None, "coder", observed[0])
            ):
                pytest.fail("the new command still uses this Session")
    finally:
        release.set()
    result = await pending
    async with chat_runs.agent_admission_guard("coder", project_id=None):
        pass

    # The handler ran in a Session created with the new Session's overrides and
    # working Project.
    [session_id] = observed
    if requested_id is not None:
        assert session_id == requested_id
    if uses_session:
        assert result.session_id == session_id
        address = SessionAddress(None, "coder", session_id)
        metadata = sessions.get_metadata(address)
        assert metadata["agent_overrides"] == {
            "model": "openai/gpt-mini",
            "permission_profile": "full_access",
        }
        assert metadata["working_project_id"] == "vbot"
        assert result.outcome.resource_changes[0].kind == "sessions"
        assert result.outcome.resource_changes[0].scope == {
            "agent_id": "coder",
            "session_id": session_id,
        }
        if requested_id is not None:
            with pytest.raises(ChatSessionError):
                await dispatcher.execute_for_new_session(
                    _prepared(dispatcher, "/workflow"),
                    replace(_context(), session_id=requested_id),
                )
            assert observed == [requested_id]
    else:
        # A Session the command left without History is removed and not named.
        assert result.session_id is None
        assert sessions.list("coder") == []
        assert result.outcome.resource_changes == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellation", ["none", "callback", "caller", "creation"])
async def test_creating_command_cleanup_keeps_a_replacement_session(
    dispatcher: CommandDispatcher,
    sessions: ChatSessionManager,
    chat_runs: ChatRunManager,
    monkeypatch: pytest.MonkeyPatch,
    cancellation: str,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    if cancellation == "creation":
        create = sessions.create_async

        async def held_creation(*args, **kwargs):
            session = await create(*args, **kwargs)
            entered.set()
            await release.wait()
            return session

        monkeypatch.setattr(sessions, "create_async", held_creation)

    async def handler(context: ExtensionCommandContext, argument: str | None) -> CommandOutcome:
        if cancellation == "callback":
            raise asyncio.CancelledError
        if cancellation == "caller":
            entered.set()
            await asyncio.Future()
        return CommandOutcome(command="workflow")

    dispatcher.register_extension_command(
        "fixture", name="workflow", description="Start the workflow.", handler=handler
    )
    original_guard = chat_runs.session_admission_guard
    replacement_generation = None

    @asynccontextmanager
    async def replace_before_cleanup(
        address: SessionAddress, *, created_session: bool
    ) -> AsyncIterator[None]:
        nonlocal replacement_generation
        # Another lifecycle operation wins after the command releases preparation.
        async with original_guard(address):
            await sessions.archive(address)
            replacement_generation = sessions.create(
                address.agent_id, session_id=address.session_id
            ).generation_id
        async with original_guard(address, created_session=created_session):
            yield

    monkeypatch.setattr(chat_runs, "session_admission_guard", replace_before_cleanup)
    request = asyncio.create_task(
        dispatcher.execute_for_new_session(
            _prepared(dispatcher, "/workflow"), replace(_context(), session_id="caller-session")
        )
    )
    if cancellation in {"caller", "creation"}:
        await asyncio.wait_for(entered.wait(), timeout=2)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    else:
        result = await request
        assert result.session_id is None
        if cancellation == "callback":
            assert result.outcome.feedback is not None
            assert (
                result.outcome.feedback.text
                == "The /workflow command failed. Check the server logs."
            )
    assert sessions.get(SessionAddress(None, "coder", "caller-session")).generation_id == (
        replacement_generation
    )


@pytest.mark.asyncio
async def test_a_creating_command_with_an_unusable_model_creates_nothing(
    dispatcher: CommandDispatcher, sessions: ChatSessionManager
) -> None:
    with pytest.raises(ModelConfigurationError):
        await dispatcher.execute_for_new_session(
            _prepared(dispatcher, "/learn"), _context(model=UNUSABLE_MODEL)
        )

    assert sessions.list("coder") == []
