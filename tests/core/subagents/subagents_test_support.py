"""A dispatch harness for the Sub-Agent Tools over real Sessions and a real Run manager.

The Sub-Agent Tools are ``subagent``, ``message_parent`` and ``background_tasks``,
which lists, checks and stops Sub-Agents. Every call goes through the registered
Tool the way the Tool executor runs an Agent's call: argument normalization,
contract validation, then the coordinator. Sessions, the Run manager, the
Sub-Agent links and forwarding are real; the Agent resolver, the completion
coordinator and the Chat loop that executes a Sub-Agent's turn are doubles.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest_asyncio

from core.agents import AgentNotFoundError
from core.chat import ChatMessage, ChatSessionManager
from core.chat.messages import SubAgentMessage
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary, PermissionCeiling
from core.projects import (
    AgentOverrides,
    AgentResolver,
    ModelConfigurationError,
    ResolutionAgentNotFoundError,
)
from core.runs import ChatRunManager, Run, RunAdmission, RunKind
from core.secrets import KeyFileProtection, SecretStore
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import SessionAddress
from core.storage import TemporaryFileManager
from core.subagents import SubAgentCoordinator
from core.subagents.links import find_link
from core.tools.availability import MESSAGE_PARENT_TOOL_NAME
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME, register_background_tasks_tool
from core.tools.command_manager import CommandManager
from core.tools.subagent import SUBAGENT_TOOL_NAME, register_subagent_tools
from core.tools.tools import ToolContext, ToolRegistry, tool_failure_for_exception
from tests.session_store_support import prepare_session_store

JsonObject = dict[str, Any]


def address(agent_id: str, session_id: str, project_id: str | None = None) -> SessionAddress:
    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


@dataclass
class Notice:
    """One section submitted to a Parent Session through the completion coordinator."""

    notice_id: str
    target: SessionAddress
    origin_run_id: str
    body: str
    wake: bool
    execution_owner: Any | None
    subagent_message: SubAgentMessage | None = None


class RecordingTriggerService:
    """Completion delivery that records each section and persists it at once."""

    def __init__(self) -> None:
        self.notices: list[Notice] = []
        self._submitted = asyncio.Event()

    def submit_completion(
        self,
        target: SessionAddress,
        *,
        notice_id: str,
        origin_run_id: str,
        body: str,
        execution_owner: Any | None = None,
        wake: bool = True,
        subagent_message: SubAgentMessage | None = None,
        continuation_source: Any | None = None,
        expected_session_generation_id: str | None = None,
    ) -> asyncio.Future[None]:
        self.notices.append(
            Notice(
                notice_id,
                target,
                origin_run_id,
                body,
                wake,
                execution_owner,
                subagent_message,
            )
        )
        self._submitted.set()
        delivery: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        delivery.set_result(None)
        return delivery

    def to(self, target: SessionAddress) -> list[Notice]:
        return [notice for notice in self.notices if notice.target == target]

    def pending_completion_wakes(self, _address: SessionAddress) -> int:
        return 0

    async def suppress_completion_wakes(self, addresses, **_options) -> int:
        # This double commits submissions immediately, so no pending wake remains.
        return 0

    async def wait_for_notice(self, notice_id: str) -> Notice:
        """Wait for the named delivery, including one already submitted."""
        while True:
            for notice in self.notices:
                if notice.notice_id == notice_id:
                    return notice
            self._submitted.clear()
            await self._submitted.wait()


class FakeAgents:
    """The roster ``agent_ids``, plus built-in Agents that resolve but are never listed."""

    def __init__(self, agent_ids: set[str]) -> None:
        self._agent_ids = agent_ids

    def get(self, agent_id: str) -> SimpleNamespace:
        if agent_id in {"librarian", "live-backend"}:
            return SimpleNamespace(id=agent_id, builtin=agent_id.replace("-", "_"))
        if agent_id not in self._agent_ids:
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        return SimpleNamespace(
            id=agent_id,
            model="fixture/model",
            thinking_effort=None,
            permission_rules=None,
            permission_ceiling=None,
        )

    def list_with_order(self) -> SimpleNamespace:
        return SimpleNamespace(
            agents=tuple(
                SimpleNamespace(id=agent_id, name=agent_id, description="")
                for agent_id in sorted(self._agent_ids)
            ),
            require_complete=lambda: None,
        )

    def find(self, agent_id: str) -> SimpleNamespace | None:
        return self.get(agent_id) if agent_id in self._agent_ids else None

    def resolved_placement(self, agent, roster=None):
        return {"kind": "chat"}

    def placement_requires_guard(self, caller_id, target_id):
        return False

    def placement_target_allowed(self, caller_id, target_id, *, listed, wildcard, roster=None):
        return listed or wildcard or caller_id == target_id

    def automatic_targets(self, caller_id, roster=None):
        return []


class FakeAgentResolver:
    """Resolves every known Agent; Session overrides and working Projects are the real resolver's.

    ``projects`` holds the ids of the Projects that exist.
    """

    def __init__(self, agents: FakeAgents, sessions: ChatSessionManager) -> None:
        self._agents = agents
        self.unusable_models: set[str] = set()
        # Agent id -> the resolution error its resolution raises.
        self.failures: dict[str, Exception] = {}
        self.projects: set[str] = set()
        self.ssh_directories: dict[str, SshDirectory] = {}
        self._overrides = AgentResolver(
            cast(Any, agents),
            cast(Any, SimpleNamespace(exists=self.projects.__contains__, get=self.project)),
            cast(Any, self),
            dict,
            sessions=sessions,
        )

    def require_configured(self, model: str) -> None:
        if model in self.unusable_models:
            raise ModelConfigurationError(f"model is not usable in this instance: {model}")

    def require_chat_configured(self, model: str) -> None:
        self.require_configured(model)

    async def resolve_delegated_agent_async(
        self, project_id, agent_id, *, caller_model, allow_ssh=True
    ):
        return await self.resolve_agent_async(project_id, agent_id)

    async def resolve_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
        session_overrides: AgentOverrides | None = None,
        include_temporary: bool = False,
        allow_ssh: bool | SshDirectory = True,
    ) -> SimpleNamespace:
        if agent_id in self.failures:
            raise self.failures[agent_id]
        try:
            agent = self._agents.get(agent_id)
        except AgentNotFoundError as error:
            raise ResolutionAgentNotFoundError(str(error)) from error
        if session_id is None:
            return SimpleNamespace(
                **{**vars(agent), **(new_session_overrides or AgentOverrides()).agent_changes()}
            )
        overrides = session_overrides or await self.session_overrides_async(
            address(agent_id, session_id, project_id)
        )
        if overrides.model:
            self.require_configured(overrides.model)
        return SimpleNamespace(**{**vars(agent), **overrides.agent_changes()})

    async def require_model_configured_async(self, model: str) -> None:
        self.require_configured(model)

    async def session_overrides_async(
        self, target: SessionAddress, *, metadata: dict[str, Any] | None = None
    ) -> AgentOverrides:
        return await self._overrides.session_overrides_async(target, metadata=metadata)

    def update_session_overrides(
        self, target: SessionAddress, changes: dict[str, Any]
    ) -> AgentOverrides:
        return self._overrides.update_session_overrides(target, changes)

    async def session_working_project_async(self, target: SessionAddress) -> str | None:
        return await self._overrides.session_working_project_async(target)

    def project(self, project_id: str) -> SimpleNamespace:
        return SimpleNamespace(ssh_directory=self.ssh_directories.get(project_id))

    def session_ssh_directory(self, target: SessionAddress) -> SshDirectory | None:
        return self._overrides.session_ssh_directory(target)

    def join_session_ceiling(
        self, target: SessionAddress, ceiling: PermissionCeiling | None
    ) -> None:
        self._overrides.join_session_ceiling(target, ceiling)


@dataclass
class Turn:
    """One turn the Chat loop double was asked to run in a Sub-Agent Session."""

    content: str
    parent_agent_input: bool
    run: Run | None = None
    input_persisted: asyncio.Event = field(default_factory=asyncio.Event)


class ScriptedLoop:
    """Chat loop double: a turn answers ``answer to <content>`` unless held or scripted."""

    def __init__(self, sessions: ChatSessionManager) -> None:
        self.sessions = sessions
        self.turns: list[Turn] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.answers: dict[str, str] = {}

    def hold(self, content: str) -> asyncio.Event:
        """Keep every turn for *content* running until the returned event is set."""
        return self.gates.setdefault(content, asyncio.Event())

    def run_executor(
        self,
        content: str,
        *,
        reply_surface: Any = None,
        temporary_parent_binding: Any = None,
        parent_agent_input: bool = False,
        context_note: str | None = None,
    ) -> Callable[[Run], Any]:
        del reply_surface, temporary_parent_binding
        turn = Turn(content, parent_agent_input)
        self.turns.append(turn)

        async def execute(run: Run) -> ChatMessage:
            turn.run = run
            session = await self.sessions.get_async(
                address(run.agent_id, run.session_id, run.project_id)
            )
            target = (
                "parent" if parent_agent_input else "user" if run.run_kind == RunKind.USER else None
            )
            await session.append_many_async(
                [ChatMessage.note(context_note)] if context_note else [],
                subagent_reply_target=target,
            )
            turn.input_persisted.set()
            gate = self.gates.get(content)
            if gate is not None:
                await gate.wait()
            return ChatMessage.assistant(
                model="fixture", content=self.answers.get(content, f"answer to {content}")
            )

        return execute


class FakeStorage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.temporary_files = TemporaryFileManager(data_dir)
        self.settings: JsonObject = {}

    def load_subagent_settings(self) -> JsonObject:
        return dict(self.settings)


class SubAgentHarness:
    """The registered Sub-Agent Tools over real Sessions and a real Run manager."""

    def __init__(self, data_dir: Path) -> None:
        prepare_session_store(data_dir)
        self.sessions = ChatSessionManager(data_dir, maintain_search=False)
        self.manager = ChatRunManager(persistence=self.sessions)
        self.loop = ScriptedLoop(self.sessions)
        self.storage = FakeStorage(data_dir)
        agents = FakeAgents({"parent", "worker"})
        self.resolver = FakeAgentResolver(agents, self.sessions)
        self.runtime = SimpleNamespace(
            agents=agents,
            agent_resolver=self.resolver,
            projects=SimpleNamespace(list=lambda **_options: [], get=self.resolver.project),
            chat_sessions=self.sessions,
            chat_run_manager=self.manager,
            storage=self.storage,
            chat_loop=self.loop,
            terminal_manager=None,
            # Tests that need background commands set one with ``use_commands``.
            command_manager=None,
        )
        self.triggers = RecordingTriggerService()
        self.secrets = AgentSecrets(
            SecretStore(
                data_dir,
                protections=(
                    KeyFileProtection(directories=(data_dir.parent / f"{data_dir.name}-keys",)),
                ),
            ),
            clock=lambda: datetime.now(UTC),
        )
        self.secrets.reload()
        self.coordinator = SubAgentCoordinator(
            cast(Any, self.runtime), self.triggers, secrets=self.secrets
        )
        self.coordinator.install(self.manager)
        self._work_changed = asyncio.Event()
        self.manager.add_run_finished_callback(lambda _run: self._work_changed.set())
        self.coordinator.add_forwarding_changed_callback(lambda _address: self._work_changed.set())
        self.registry = self._registry(CommandManager())
        self.parent = self.sessions.create("parent").address
        self.events: list[tuple[str, JsonObject]] = []

    def _registry(self, commands: CommandManager) -> ToolRegistry:
        registry = ToolRegistry()
        register_subagent_tools(registry, self.coordinator)
        register_background_tasks_tool(registry, commands, subagents=self.coordinator)
        return registry

    def use_commands(self, commands: CommandManager) -> None:
        """Run background commands on *commands*, the runtime's and ``background_tasks``'s."""
        self.runtime.command_manager = commands
        self.registry = self._registry(commands)

    def context(
        self,
        session: SessionAddress | None = None,
        *,
        tool_name: str = SUBAGENT_TOOL_NAME,
        run_id: str = "parent-run",
        allowed_agents: list[str] | None = None,
        execution_owner: Any | None = None,
        working_project_id: str | None = None,
        ssh_directory: SshDirectory | None = None,
        cancellation_hook: Callable[[], bool] | None = None,
        delegation_bindings: dict[str, str | int] | None = None,
        agent_model: str | None = None,
        agent_thinking_effort: str | None = None,
        permissions: PermissionBoundary = PermissionBoundary.UNRESTRICTED,
        execution: JsonObject | None = None,
    ) -> ToolContext:
        session = session or self.parent
        # Chat grants message_parent to Sub-Agent Sessions; the Tool itself checks the link.
        grants = (MESSAGE_PARENT_TOOL_NAME,) if tool_name == MESSAGE_PARENT_TOOL_NAME else ()
        return ToolContext(
            agent_id=session.agent_id,
            session_id=session.session_id,
            project_id=session.project_id,
            run_id=run_id,
            tool_call_id="tool-call-one",
            tool_name=tool_name,
            tool_call_index=0,
            workspace=Path("workspace"),
            vbot_root=Path("app"),
            data_root=Path("data"),
            execution_owner=execution_owner,
            working_project_id=working_project_id,
            ssh_directory=ssh_directory,
            agent_model=agent_model,
            agent_thinking_effort=agent_thinking_effort,
            permissions=permissions,
            execution=working_directory_execution(execution, ssh_directory),
            session_tool_grants=grants,
            emit_hook=self._record_event,
            cancellation_hook=cancellation_hook,
            delegation_bindings=delegation_bindings or {},
            tool_settings=(
                None if allowed_agents is None else {"subagent": {"allowed_agents": allowed_agents}}
            ),
        )

    async def call(
        self,
        arguments: JsonObject,
        session: SessionAddress | None = None,
        *,
        tool_name: str = SUBAGENT_TOOL_NAME,
        allowed_tools: list[str] | None = None,
        **context_options: Any,
    ) -> JsonObject:
        """Dispatch one Agent call and return what the Agent receives.

        The Run allows *allowed_tools*, by default every Tool.
        """
        context = self.context(session, tool_name=tool_name, **context_options)
        try:
            return cast(JsonObject, await self.registry.dispatch(context, arguments, allowed_tools))
        except Exception as error:  # The Tool executor's failure envelope.
            return tool_failure_for_exception(context.tool_name, error)

    async def message_parent(self, content: str, session: SessionAddress) -> JsonObject:
        return await self.call({"content": content}, session, tool_name=MESSAGE_PARENT_TOOL_NAME)

    async def background_tasks(
        self, arguments: JsonObject, session: SessionAddress | None = None
    ) -> JsonObject:
        return await self.call(arguments, session, tool_name=BACKGROUND_TASKS_TOOL_NAME)

    async def spawn(
        self, task: str = "review", session: SessionAddress | None = None, **arguments: Any
    ) -> JsonObject:
        """Start a Sub-Agent successfully and return the result data."""
        result = await self.call(
            {"description": f"Do {task}", "content": task, **arguments}, session
        )
        assert result["ok"], result
        return cast(JsonObject, result["data"])

    def subagent_session(self, subagent_id: str) -> SessionAddress:
        link = find_link(self.sessions, subagent_id)
        assert link is not None, subagent_id
        return link.session

    async def finished(self, content: str) -> None:
        """Release the held turns for *content* and let their answers be forwarded."""
        self.loop.hold(content).set()
        await self.settle()

    async def answer_for(self, turn: Turn) -> Notice:
        """Wait for this turn's delivery while other work remains blocked."""
        async with asyncio.timeout(2):
            await turn.input_persisted.wait()
            assert turn.run is not None
            return await self.triggers.wait_for_notice(f"subagent:{turn.run.id}")

    async def start_turn(
        self, session: SessionAddress, content: str, *, kind: RunKind = RunKind.SYSTEM
    ) -> Run:
        """Start a turn in *session* the way a delivery or the user would."""
        return await self.manager.start(
            session,
            self.loop.run_executor(content),
            admission=RunAdmission(run_kind=kind),
        )

    async def settle(self) -> None:
        """Wait until no Run is active and every forwarding task has finished."""
        forwarding = self.coordinator._forwarding  # noqa: SLF001
        async with asyncio.timeout(2):
            while self.manager.active_runs() or forwarding.followed_runs():
                self._work_changed.clear()
                await self._work_changed.wait()
        await self.coordinator.drain_activity()

    async def close(self) -> None:
        for gate in self.loop.gates.values():
            gate.set()
        await self.manager.aclose()
        await self.settle()
        self.sessions.close()

    async def _record_event(self, event_type: str, payload: JsonObject) -> None:
        self.events.append((event_type, payload))


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Any]:
    subject = SubAgentHarness(tmp_path)
    try:
        yield subject
    finally:
        await subject.close()
