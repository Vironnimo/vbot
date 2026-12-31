"""Sub-Agent behavior at the ``subagent`` and ``message_parent`` Tools.

A Sub-Agent is a Session linked to its Parent Session. ``run`` starts one in the
background; vBot forwards the final answer of every turn the Parent or a
delivery started there; ``send`` reaches it at its next step or starts a turn;
``background_tasks`` lists, checks and stops the caller's whole tree; the user's
first message in the Session ends forwarding.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from functools import partial
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast, override
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

import core.subagents.forwarding as forwarding_module
from core.agents.agents import AgentStore
from core.chat import ChatMessage
from core.chat.commands import CommandDispatcher
from core.chat.messages import ToolCall
from core.database import DatabaseUnavailableError
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.projects import (
    AgentResolutionError,
    ProjectNotFoundError,
    ResolutionProjectNotFoundError,
    WorkingProjectMissingError,
)
from core.projects.resolver import AgentResolver, ModelConfigurationChecker
from core.projects.store import ProjectStore
from core.providers.errors import ProviderRateLimitError, ProviderUsageLimitError
from core.runs import (
    SILENT_ANSWER,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunCancelledError,
    RunInterruptedError,
    RunKind,
    RunStatus,
)
from core.sessions import (
    SESSION_WORKING_PROJECT_META_KEY,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    ChatSession,
    ChatSessionError,
    SessionAddress,
    SubagentLinkSnapshot,
    _store_links,
)
from core.sessions.errors import SessionNotFoundError
from core.subagents._constants import (
    FACTS_ACTIVE_TURN,
    FACTS_NO_SIBLINGS_PENDING_TEXT,
    FACTS_PENDING_RESULT,
    FACTS_QUEUED_INPUT,
    MESSAGE_PARENT_NOT_SUBAGENT_MESSAGE,
)
from core.subagents.links import SubAgentLink, descendants, link_session
from core.tools.shell_cli import ShellCliAccess
from core.tools.shell_environment import CliLaunchers
from core.tools.terminal_manager import (
    TerminalClosedError,
    TerminalManager,
    TerminalManagerError,
    TerminalOwner,
)
from tests.core.permissions.command_check_support import (
    FakeAnalyzer,
    fake_checker,
    plan,
    restricted,
)
from tests.core.subagents.subagents_test_support import (
    SubAgentHarness,
    address,
)
from tests.core.subagents.subagents_test_support import (
    harness as harness,
)
from tests.core.tools.command_manager_helpers import Harness as CommandHarness
from tests.core.tools.command_manager_helpers import command_harness
from tests.core.tools.terminal_manager_helpers import AdapterFactory, FakeTerminalAdapter
from tests.core.tools.terminal_manager_helpers import terminal_manager as terminal_manager

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def commands(harness: SubAgentHarness, tmp_path: Path) -> AsyncIterator[CommandHarness]:
    """Background commands of the harness's Sessions, on fake processes."""
    async with command_harness(tmp_path, max_live=4) as subject:
        harness.use_commands(subject.manager)
        yield subject


async def _background_command(
    commands: CommandHarness, owner: SessionAddress, description: str
) -> str:
    command_id, _process = await commands.launch(owner=owner, description=description)
    commands.manager.to_background(command_id, deliver=True)
    return command_id


@pytest.mark.parametrize("parent_ephemeral", [False, True], ids=["normal", "ephemeral"])
async def test_run_starts_a_linked_subagent_in_the_background(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, parent_ephemeral: bool
) -> None:
    if parent_ephemeral:
        harness.sessions.set_metadata(harness.parent, {"ephemeral": True})
    snapshots: list[dict[str, Any]] = []
    create = harness.sessions.create

    def observed_create(*args: Any, **kwargs: Any) -> Any:
        session = create(*args, **kwargs)
        snapshots.append(harness.sessions.get_metadata(session.address))
        return session

    monkeypatch.setattr(harness.sessions, "create", observed_create)
    harness.loop.hold("review")

    data = await harness.spawn("review", agent_id="worker")

    assert data["status"] == "running"
    assert data["id"].startswith("sub_")
    assert data["agent_id"] == "worker"
    child = harness.subagent_session(data["id"])
    assert child.session_id == data["session_id"]
    assert await harness.coordinator.ancestor_sessions(child) == [harness.parent]
    link = harness.sessions.metadata_value(child, SUBAGENT_PARENT_META_KEY)
    assert (link["id"], link["agent_id"], link["session_id"]) == (
        data["id"],
        "parent",
        harness.parent.session_id,
    )
    assert harness.sessions.get_metadata(child)["auto_title"] == "Do review"
    [created] = snapshots
    assert created["auto_title"] == "Do review"
    assert created["auto_title_initialized"] is True
    assert created[SUBAGENT_PARENT_META_KEY] == link
    # A Sub-Agent of an Ephemeral Session goes with it.
    assert created.get("ephemeral", False) is parent_ephemeral
    [turn] = harness.loop.turns
    assert (turn.content, turn.parent_agent_input) == ("review", True)
    await turn.input_persisted.wait()
    assert turn.run is not None
    assert turn.run.run_kind is RunKind.SUBAGENT
    assert turn.run.work_id == data["id"]
    assert "activity_note" in data
    assert harness.triggers.notices == []


async def test_run_passes_only_named_secrets_the_parent_can_use(
    harness: SubAgentHarness,
) -> None:
    harness.secrets.create(
        name="API",
        kind="token",
        values={"value": "sk-parent-session-key"},
        actor="user",
        lifetime="session",
        session_id=harness.parent.session_id,
        agents=[harness.parent.agent_id],
    )

    refused = await harness.call(
        {"description": "Do review", "content": "review", "secrets": ["API", "GITLAB"]}
    )
    data = await harness.spawn("review", agent_id="worker", secrets=["api"])

    assert not refused["ok"] and "GITLAB" in refused["error"]["message"]
    child = harness.subagent_session(data["id"])
    await harness.settle()
    assert [
        item.name
        for item in harness.secrets.usable(SessionAddress(None, "worker", child.session_id))
    ] == ["API"]
    notes = [
        message.content for message in harness.sessions.get(child).load() if message.role == "note"
    ]
    assert any("{{secret:API}}" in str(note) for note in notes)
    assert all("sk-parent-session-key" not in str(note) for note in notes)


async def test_run_without_description_keeps_the_task_for_correction(
    harness: SubAgentHarness,
) -> None:
    task = (
        "Review the API changes in src/service.py and report correctness problems "
        "with exact locations."
    )
    arguments = {"content": task, "model": "fixture/reviewer"}
    result = await harness.call(arguments)

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_arguments"
    message = result["error"]["message"]
    assert "description" in message
    assert "<" not in message
    assert '"content":' not in message
    assert arguments == {"content": task, "model": "fixture/reviewer"}
    assert harness.loop.turns == []
    assert harness.sessions.subagent_children(harness.parent) == []

    accepted = await harness.call({**arguments, "description": "Review API changes"})
    assert accepted["ok"], accepted
    assert [turn.content for turn in harness.loop.turns] == [task]


@pytest.mark.parametrize(
    ("caller_project", "allowed", "target", "code"),
    [
        # allowed_agents names other scopes by their qualified address.
        (None, ["worker@vbot"], "worker", "agent_not_allowed"),
        # An empty list leaves only a copy of the caller.
        (None, [], "worker", "agent_not_allowed"),
        # A Project Agent stays inside its own Project whatever the policy says.
        ("acme", None, "worker@vbot", "agent_not_allowed"),
        (None, None, "workre", "agent_not_found"),
        # A built-in Agent resolves as an Agent but is no delegation target.
        (None, None, "librarian", "agent_not_found"),
        (None, None, "live-backend", "agent_not_found"),
    ],
    ids=["other-scope", "self-only", "other-project", "unknown", "librarian", "live-agent"],
)
async def test_targets_outside_the_callers_choices_are_refused_with_them(
    harness: SubAgentHarness,
    caller_project: str | None,
    allowed: list[str] | None,
    target: str,
    code: str,
) -> None:
    caller = address("parent", "caller", caller_project)

    result = await harness.call(
        {"description": "Do review", "content": "review", "agent_id": target},
        caller,
        allowed_agents=allowed,
    )

    assert result["error"]["code"] == code
    assert "agent_id" in result["error"]["message"]
    assert harness.loop.turns == []
    assert harness.sessions.list("worker") == []


@pytest.mark.parametrize("project", [None, "acme"])
async def test_generic_worker_alias_requires_a_known_absent_target(
    harness: SubAgentHarness, deny_access, monkeypatch: pytest.MonkeyPatch, project: str | None
) -> None:
    root = harness.storage.data_dir
    agents = AgentStore(root, sessions=harness.sessions)
    projects = ProjectStore(root, sessions=harness.sessions)
    caller = harness.parent
    source = root / "repo" / ".opencode" / "agents"
    other = root / "repo" / ".claude" / "agents"
    if project:
        source.mkdir(parents=True)
        other.mkdir(parents=True)
    for agent_id in ("parent", "generalist", "other"):
        if project:
            directory = other if agent_id == "other" else source
            (directory / f"{agent_id}.md").write_text(
                "---\ndescription: Review.\nmodel: fixture/model\n---\nReview.\n", encoding="utf-8"
            )
        else:
            agents.create(agent_id, model="fixture/model")
    harness.runtime.agents = agents
    harness.resolver._agents = cast(Any, agents)
    if project:
        projects.create(project, "Acme", root / "repo")
        caller = address("parent", "caller", project)
        harness.sessions.create("parent", "caller", project_id=project)
        harness.runtime.projects = projects
        harness.runtime.agent_resolver = AgentResolver(
            agents, projects, Mock(spec=ModelConfigurationChecker), dict, sessions=harness.sessions
        )
    task = {"description": "Review", "content": "review", "agent_id": "generalist"}
    deny_access(source if project else root / "agents" / "generalist" / "agent.json")
    refused = await harness.call(task, caller)
    assert refused["error"]["code"] == "agent_unavailable"
    assert refused["error"]["retryable"] is True
    assert harness.sessions.subagent_children(caller) == []
    assert not harness.loop.turns
    monkeypatch.undo()

    suffix = f"@{project}" if project else ""
    deny_access(other if project else root / "agents" / "other" / "agent.json")
    selected = await harness.call(task, caller)
    assert selected["ok"], selected
    assert selected["data"]["agent_id"] == f"generalist{suffix}"
    await harness.settle()
    monkeypatch.undo()
    generic = await harness.call({**task, "agent_id": "generic"}, caller)
    assert generic["ok"], generic
    assert generic["data"]["agent_id"] == f"parent{suffix}"
    await harness.settle()
    projects.close()
    agents.close()


async def test_a_bound_target_replaced_during_validation_cannot_start(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_identity = "original"
    harness.runtime.automation_references = SimpleNamespace(lock=asyncio.Lock())
    harness.runtime.agents.delegation_target_allowed = lambda _target, binding: (
        binding == live_identity
    )
    resolve = harness.resolver.resolve_agent_async

    async def resolve_then_replace(*args: Any, **kwargs: Any) -> SimpleNamespace:
        nonlocal live_identity
        result = await resolve(*args, **kwargs)
        async with harness.runtime.automation_references.lock:
            live_identity = "replacement"
        return result

    monkeypatch.setattr(harness.resolver, "resolve_agent_async", resolve_then_replace)

    result = await harness.call(
        {"description": "Do review", "content": "review", "agent_id": "worker"},
        allowed_agents=["worker"],
        delegation_bindings={"worker": "original"},
    )

    assert result["error"]["code"] == "agent_not_allowed"
    assert harness.loop.turns == []
    assert harness.sessions.list("worker") == []


async def test_a_bound_target_is_protected_until_its_run_is_admitted(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutation_waiting = asyncio.Event()

    class LifecycleLock(asyncio.Lock):
        @override
        async def acquire(self) -> Literal[True]:
            if self.locked():
                mutation_waiting.set()
            return await super().acquire()

    lifecycle_lock = LifecycleLock()
    harness.runtime.automation_references = SimpleNamespace(lock=lifecycle_lock)
    first = harness.loop.hold("first")
    child = harness.subagent_session((await harness.spawn("first"))["id"])
    harness.runtime.agents.delegation_target_allowed = lambda _target, binding: (
        binding == "original"
    )
    before_admission, continue_admission = asyncio.Event(), asyncio.Event()
    start = harness.manager.start

    async def delayed_start(*args: Any, **kwargs: Any) -> Run:
        before_admission.set()
        await continue_admission.wait()
        return await start(*args, **kwargs)

    monkeypatch.setattr(harness.manager, "start", delayed_start)
    harness.loop.hold("review")
    # Archive takes the reference lock before the child's write lock.
    # A start waiting for references must leave answer submission free.
    async with lifecycle_lock:
        call = asyncio.create_task(
            harness.call(
                {"description": "Do review", "content": "review", "agent_id": "worker"},
                allowed_agents=["worker"],
                delegation_bindings={"worker": "original"},
            )
        )
        await mutation_waiting.wait()
        mutation_waiting.clear()
        first.set()
        await harness.answer_for(harness.loop.turns[0])
        async with harness.manager.session_admission_guard(child):
            await harness.sessions.archive(child)
    await before_admission.wait()

    async def replace_target() -> None:
        async with (
            lifecycle_lock,
            harness.manager.agent_admission_guard("worker", project_id=None),
        ):
            pytest.fail("The bound Agent was replaceable between validation and Run admission")

    replacement = asyncio.create_task(replace_target())
    try:
        await mutation_waiting.wait()
        assert not replacement.done()
    finally:
        continue_admission.set()
    assert (await call)["ok"]
    with pytest.raises(RunAdmissionBlockedError):
        await replacement


async def test_subagent_in_another_scope_is_addressed_by_its_qualified_agent_id(
    harness: SubAgentHarness,
) -> None:
    result = await harness.call(
        {"description": "Do review", "content": "review", "agent_id": "worker@vbot"},
        allowed_agents=["worker@vbot"],
    )

    assert result["ok"], result
    data = result["data"]
    assert (data["agent_id"], data["project_id"]) == ("worker@vbot", "vbot")
    child = harness.subagent_session(data["id"])
    assert (child.agent_id, child.project_id) == ("worker", "vbot")
    await harness.settle()
    [answer] = harness.triggers.to(harness.parent)
    assert data["id"] in answer.body
    assert data["session_id"] not in answer.body
    sent = await harness.call({"action": "send", "id": data["id"], "content": "more"})
    assert sent["ok"], sent
    assert sent["data"]["agent_id"] == "worker@vbot"


@pytest.mark.parametrize(
    ("target", "working_project_id"),
    [
        pytest.param("worker", "alpha", id="identity-target"),
        pytest.param("parent", "alpha", id="self-copy"),
        pytest.param("worker@team", "team", id="team-target-in-its-project"),
    ],
)
async def test_a_subagent_works_in_its_parents_project_unless_it_is_a_team_agent(
    harness: SubAgentHarness, target: str, working_project_id: str
) -> None:
    harness.resolver.projects.add("alpha")

    result = await harness.call(
        {"description": "Do review", "content": "review", "agent_id": target},
        allowed_agents=["*"],
        working_project_id="alpha",
    )
    await harness.settle()

    assert result["ok"], result
    child = harness.subagent_session(result["data"]["id"])
    stored = harness.sessions.metadata_value(child, SESSION_WORKING_PROJECT_META_KEY)
    assert stored == working_project_id
    [turn] = harness.loop.turns
    assert turn.run is not None
    assert turn.run.working_project_id == working_project_id


@pytest.mark.parametrize(
    "ssh_error",
    [
        None,
        WorkingProjectMissingError("alpha"),
        ProjectNotFoundError("Project not found: alpha"),
    ],
    ids=["working-project-read", "ssh-read-archived", "ssh-read-missing"],
)
async def test_a_subagent_whose_project_is_gone_cannot_continue(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
    ssh_error: Exception | None,
) -> None:
    harness.resolver.projects.add("alpha")
    data = await harness.call(
        {"description": "Do review", "content": "review"}, working_project_id="alpha"
    )
    await harness.settle()
    if ssh_error is None:
        harness.resolver.projects.discard("alpha")
    else:

        def missing_during_ssh_read(_address: SessionAddress) -> None:
            raise ssh_error

        monkeypatch.setattr(harness.resolver, "session_ssh_directory", missing_during_ssh_read)

    result = await harness.call({"action": "send", "id": data["data"]["id"], "content": "more"})

    assert result["error"]["code"] == "project_not_found"
    assert result["error"]["message"] == (
        f"subagent was not run: Sub-Agent {data['data']['id']} works in Project alpha, "
        "which no longer exists, so it cannot continue. "
        "Delegate the work to a new Sub-Agent instead."
    )
    assert [turn.content for turn in harness.loop.turns] == ["review"]


async def test_a_subagent_cannot_select_another_ssh_target(
    harness: SubAgentHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.computers.policy import delegated_ssh_authority
    from core.computers.ssh import SshDirectory

    directory = SshDirectory("devbox", "/srv/app")
    harness.resolver.projects.add("team")
    harness.resolver.ssh_directories["team"] = directory
    task = {"description": "Review", "content": "review", "agent_id": "worker@team"}
    rules = normalize_permission_rules({"write": "scratch"})
    restricted = PermissionBoundary.build(
        rules, BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data")
    )
    identity = {**task, "agent_id": "worker"}
    denied = await harness.call(identity, ssh_directory=directory, permissions=restricted)
    assert denied["error"]["code"] == "permission_denied"
    original_get = harness.runtime.agents.get

    def restricted_child(agent_id):
        agent = original_get(agent_id)
        if agent_id == "worker":
            agent.permission_rules = rules
        return agent

    with monkeypatch.context() as configured:
        configured.setattr(harness.runtime.agents, "get", restricted_child)
        denied = await harness.call(identity, ssh_directory=directory)
        assert denied["error"]["code"] == "agent_unavailable"
    assert not harness.loop.turns
    for other in (None, SshDirectory("another", "/srv/app"), SshDirectory("devbox", "/elsewhere")):
        result = await harness.call(task, ssh_directory=other)
        assert result["error"]["code"] == "computer_not_allowed"
    result = await harness.call(task, ssh_directory=directory)
    assert result["ok"], result
    await harness.settle()
    address = SessionAddress("team", "worker", result["data"]["session_id"])
    assert delegated_ssh_authority(await harness.sessions.get_metadata_async(address)) == directory
    harness.resolver.ssh_directories["team"] = SshDirectory(directory.host, "/elsewhere")
    result = await harness.call(
        {"action": "send", "id": result["data"]["id"], "content": "more"}, ssh_directory=directory
    )
    assert result["error"]["code"] == "computer_not_allowed"
    assert [turn.content for turn in harness.loop.turns] == ["review"]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (AgentResolutionError("agent 'worker' has no usable model"), "agent_unavailable"),
        (ResolutionProjectNotFoundError("Project not found: acme"), "project_not_found"),
    ],
)
async def test_target_that_cannot_run_fails_before_session_work(
    harness: SubAgentHarness, error: Exception, code: str
) -> None:
    harness.resolver.failures["worker"] = error

    result = await harness.call(
        {"description": "Do review", "content": "review", "agent_id": "worker"}
    )

    assert result["error"]["code"] == code
    if code == "agent_unavailable":
        assert result["error"]["retryable"] is False
        assert (
            "Agent worker cannot run: agent 'worker' has no usable model"
            in (result["error"]["message"])
        )
    assert harness.loop.turns == []
    assert harness.sessions.list("worker") == []


@pytest.mark.parametrize("fallback_allowed", [True, False])
async def test_continuation_checks_the_saved_sessions_fallback_before_enqueuing(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, fallback_allowed: bool
) -> None:
    pinned = "opencode-go/kimi::api-key:restricted"
    fallback = "opencode-go/glm::api-key:other"
    data = await harness.spawn("review", model=pinned)
    await harness.settle()
    harness.resolver.unusable_models.add(pinned)
    if not fallback_allowed:
        harness.resolver.unusable_models.add(fallback)

    async def effective_session(*args, session_overrides, **kwargs):
        assert session_overrides.model == pinned
        return SimpleNamespace(fallback_models=[fallback])

    monkeypatch.setattr(harness.resolver, "resolve_agent_async", effective_session)
    result = await harness.call({"action": "send", "id": data["id"], "content": "more"})
    assert result["ok"] is fallback_allowed


async def test_model_lookup_only_suggests_a_safe_local_cli_call(
    harness: SubAgentHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.computers.ssh import SshDirectory

    child = await harness.spawn("initial")
    await harness.settle()
    providers = Mock()
    providers.get.side_effect = KeyError
    resolver = ModelConfigurationChecker(Mock(), providers, Mock())
    monkeypatch.setattr(harness.resolver, "require_configured", resolver.require_configured)
    command = "vbot model list --task chat --query test-model-1.0"
    parsed = plan(command)
    checker = fake_checker(
        FakeAnalyzer(
            replace(
                parsed,
                commands=(replace(parsed.commands[0], instance_cli=True),),
                literal_cli_syntax=True,
            )
        )
    )
    cli = ShellCliAccess(
        resolve_agent=AsyncMock(),
        resolve_skills=Mock(),
        data_dir=tmp_path,
        server_bind=lambda: ("localhost", 1234),
    )
    allowed = AsyncMock(return_value=True)
    monkeypatch.setattr(cli, "allows", allowed)
    monkeypatch.setattr(
        harness.coordinator,
        "_can_suggest_cli",
        partial(
            cli.can_suggest,
            checker=checker,
            launchers=CliLaunchers(instance=tmp_path, reviewed=tmp_path),
        ),
    )
    model = "provider/family/test-model-1.0::route:account"
    start = {"content": "review", "description": "Check", "model": model}
    send = {"content": "review", "id": child["id"], "model": model}
    for arguments in (start, send):
        result = await harness.call(arguments)
        assert result["error"]["code"] == "invalid_arguments"
        assert f"`{command}`" in result["error"]["message"]
    blocked = await harness.call(start, allowed_tools=["subagent"])
    assert "vbot model list" not in blocked["error"]["message"]
    assert not await cli.can_suggest(
        harness.context(), command, checker=checker, launchers=CliLaunchers(reviewed=tmp_path)
    )
    remote = await harness.call(start, ssh_directory=SshDirectory("host", "/srv/app"))
    assert "vbot model list" not in remote["error"]["message"]
    for unsafe in ("--help", "bad;id", "a$(echo x)", "two names"):
        result = await harness.call({**start, "model": "provider/" + unsafe})
        assert "vbot model list" not in result["error"]["message"]
    allowed.assert_not_awaited()

    # Restricted callers also need the CLI Skill and permission for this command.
    boundary = restricted(Path("workspace").resolve())
    result = await harness.call(start, permissions=boundary)
    assert command in result["error"]["message"]
    denied = restricted(Path("workspace").resolve(), deny=["Shell(vbot *)"])
    result = await harness.call(start, permissions=denied)
    assert command not in result["error"]["message"]
    allowed.return_value = False
    result = await harness.call(start, permissions=boundary)
    assert command not in result["error"]["message"]
    assert len(harness.loop.turns) == 1
    await checker.aclose()


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
@pytest.mark.parametrize("replace_effort", [False, True], ids=["keep-effort", "replace-effort"])
async def test_model_and_thinking_effort_belong_to_the_subagent_session(
    harness: SubAgentHarness,
    busy: bool,
    replace_effort: bool,
) -> None:
    harness.resolver.unusable_models.add("acme/broken")
    refused = await harness.call(
        {"description": "Do review", "content": "review", "model": "acme/broken"}
    )
    assert refused["error"]["code"] == "invalid_arguments"
    assert harness.loop.turns == []

    if busy:
        harness.loop.hold("review")
    data = await harness.spawn("review", model="acme/good", thinking_effort="low")
    child = harness.subagent_session(data["id"])
    stored = await harness.resolver.session_overrides_async(child)
    assert (stored.model, stored.thinking_effort) == ("acme/good", "low")
    if not busy:
        await harness.settle()
    reservations = (
        []
        if busy
        else [
            harness.manager.reserve_waiting_work(scope="fixture:inbound", scope_limit=32)
            for _ in range(32)
        ]
    )

    # A stored Model that can no longer run stops the next message, naming the fix.
    harness.resolver.unusable_models.add("acme/good")
    blocked = await harness.call({"action": "send", "id": data["id"], "content": "more"})
    assert blocked["error"]["code"] == "invalid_arguments"
    assert '"model"' in blocked["error"]["message"]

    sent = await harness.call(
        {
            "action": "send",
            "id": data["id"],
            "content": "more",
            "model": "acme/other",
            **({"thinking_effort": "high"} if replace_effort else {}),
        }
    )
    assert sent["ok"], sent
    stored = await harness.resolver.session_overrides_async(child)
    assert (stored.model, stored.thinking_effort) == (
        "acme/other",
        "high" if replace_effort else "low",
    )
    assert harness.manager.waiting_work_count() == (1 if busy else 32)
    for reservation in reservations:
        assert harness.manager.release_waiting_work(reservation)


async def test_a_restricted_parent_bounds_every_run_of_its_subagent_session(
    harness: SubAgentHarness, tmp_path: Path
) -> None:
    parent = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch", "deny": ["Shell(rm *)"]}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )

    started = await harness.call(
        {"description": "Do review", "content": "review"}, permissions=parent
    )
    assert started["ok"], started
    restricted = started["data"]
    unrestricted = await harness.spawn("audit")
    await harness.settle()
    child = harness.subagent_session(restricted["id"])

    expected = parent.ceiling(source="parent")
    stored = await harness.resolver.session_overrides_async(child)
    assert (stored.permission_profile, stored.ceiling()) == ("full_access", expected)
    open_child = harness.subagent_session(unrestricted["id"])
    assert (await harness.resolver.session_overrides_async(open_child)).ceiling() is None

    # A later message, also one that changes the Session's Model, keeps the ceiling
    # and narrows it by the Parent's boundary at that time.
    tightened = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch", "deny": ["Read({workdir}/private)"]}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    sent = await harness.call(
        {"action": "send", "id": restricted["id"], "content": "more", "model": "acme/other"},
        permissions=tightened,
    )
    assert sent["ok"], sent
    stored = await harness.resolver.session_overrides_async(child)
    assert expected is not None
    joined = expected.joined(tightened.ceiling(source="parent"))
    assert (stored.model, stored.permission_profile, stored.ceiling()) == (
        "acme/other",
        "full_access",
        joined,
    )
    assert len(joined.layers) == 2


@pytest.mark.parametrize(
    ("profile", "target", "expected_profile"),
    [
        ("full_access", "parent", "full_access"),
        ("full_access", "worker", "restricted"),
        ("Reviewer", "parent", "Reviewer"),
        (None, "parent", None),
    ],
    ids=["same-agent", "other-agent", "named-profile", "inline-rules"],
)
async def test_only_self_delegation_inherits_the_sessions_access_choice(
    harness: SubAgentHarness,
    tmp_path: Path,
    profile: str | None,
    target: str,
    expected_profile: str | None,
) -> None:
    agents = AgentStore(tmp_path, sessions=harness.sessions)
    for agent_id in ("parent", "worker"):
        agents.create(agent_id, model="fixture/model", permission_profile="restricted")
    resolver = AgentResolver(
        agents,
        ProjectStore(tmp_path, sessions=harness.sessions),
        Mock(spec=ModelConfigurationChecker),
        dict,
        sessions=harness.sessions,
        permission_profiles=lambda: {"Reviewer": {"write": "scratch"}},
    )
    harness.runtime.agents = agents
    harness.runtime.agent_resolver = resolver
    resolver.set_session_permission_rules(
        harness.parent, {"write": "scratch"} if profile is None else None, profile=profile
    )
    resolver.change_session_permission_grants(
        harness.parent, add=["Read(notes)"], read_folder=tmp_path.as_posix()
    )
    parent = await resolver.resolve_agent_async(
        None, "parent", session_id=harness.parent.session_id
    )
    boundary = PermissionBoundary.build(
        parent.permission_rules,
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    result = await harness.call(
        {"agent_id": target, "description": "Review", "content": "review"},
        agent_model=parent.model,
        permissions=boundary,
    )
    assert result["ok"], result
    child = harness.subagent_session(result["data"]["id"])
    stored = await resolver.session_overrides_async(child)
    assert stored.permission_profile == expected_profile
    assert stored.ceiling() == boundary.ceiling(source="parent")
    assert not stored.permission_grants and not stored.read_folders

    resolved = await resolver.resolve_agent_async(None, target, session_id=child.session_id)
    rules = resolved.permission_rules
    if expected_profile == "full_access":
        assert rules is None or not rules.restricts
    else:
        assert rules is not None and rules.restricts
        if target == "parent":
            assert rules.write == "scratch" and not rules.allow


async def test_a_subagent_inherits_computers_and_later_sends_can_only_narrow_them(
    harness: SubAgentHarness,
) -> None:
    execution = {"computer_id": "laptop", "allowed_computer_ids": ["laptop", "server"]}
    started = await harness.call(
        {"description": "Review", "content": "review"}, execution=execution
    )
    assert started["ok"], started
    child = harness.subagent_session(started["data"]["id"])
    await harness.settle()
    assert harness.sessions.metadata_value(child, "execution") == execution

    for allowed in (["server", "other"], ["laptop", "other"]):
        sent = await harness.call(
            {"action": "send", "id": started["data"]["id"], "content": "Continue"},
            execution={"computer_id": allowed[0], "allowed_computer_ids": allowed},
        )
        assert sent["ok"], sent
        await harness.settle()
        policy = harness.sessions.metadata_value(child, "execution")
        # Revoking the selected computer does not silently retarget its work;
        # a later grant also cannot restore authority the child already lost.
        assert policy == {
            "computer_id": "laptop",
            "allowed_computer_ids": ["server"] if allowed[0] == "server" else [],
        }


@pytest.mark.parametrize(
    ("arguments", "effort", "expected_model", "expected_effort"),
    [
        ({}, "high", "acme/running", "high"),
        ({"model": "acme/explicit", "thinking_effort": "low"}, "high", "acme/explicit", "low"),
        # Another Agent starts on its own settings, here without an effort.
        ({"agent_id": "worker"}, "high", "fixture/model", None),
    ],
    ids=["self", "explicit", "other-agent"],
)
async def test_new_subagent_captures_the_running_parent_or_its_other_agent(
    harness: SubAgentHarness,
    arguments: dict[str, Any],
    effort: str,
    expected_model: str,
    expected_effort: str | None,
) -> None:
    # The user's next-Run choice may already differ from the running Parent.
    harness.resolver.update_session_overrides(
        harness.parent, {"model": "acme/next-run", "thinking_effort": "low"}
    )
    result = await harness.call(
        {"description": "Review API changes", "content": "review", **arguments},
        agent_model="acme/running",
        agent_thinking_effort=effort,
    )
    assert result["ok"], result
    child = harness.subagent_session(result["data"]["id"])
    stored = await harness.resolver.session_overrides_async(child)
    assert (stored.model, stored.thinking_effort) == (expected_model, expected_effort)
    harness.resolver.update_session_overrides(harness.parent, {"model": "acme/later"})
    await harness.settle()
    sent = await harness.call({"action": "send", "id": result["data"]["id"], "content": "more"})
    assert sent["ok"], sent
    assert await harness.resolver.session_overrides_async(child) == stored


@pytest.mark.parametrize("ending", ["manual", "answer", "silent"])
async def test_only_a_turn_with_an_answer_wakes_the_parent_after_compaction(
    harness: SubAgentHarness, ending: str
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    child = harness.subagent_session(data["id"])

    async def compact(run: Run) -> ChatMessage:
        session = (await harness.sessions.get_async(child)).for_run(run.id)
        checkpoint = ChatMessage.compaction_checkpoint(
            summary="Review complete.",
            projection=[ChatMessage.user("review")],
            compacted_token_count=1,
        )
        await session.append_many_async([checkpoint])
        if ending == "manual":
            return checkpoint
        return ChatMessage.assistant(
            model="fixture",
            content=SILENT_ANSWER if ending == "silent" else "Returned answer.",
            message_id=checkpoint.id,
        )

    run = await harness.manager.start(child, compact)
    await run.wait()
    await harness.settle()
    forwarded = [n for n in harness.triggers.to(harness.parent) if n.origin_run_id == run.id]
    if ending != "answer":
        assert not forwarded
    else:
        [notice] = forwarded
        assert "Returned answer." in notice.body


@pytest.mark.parametrize("failed_read", [None, "first-link", "last-link", "answer"])
@pytest.mark.parametrize("continuation_kind", [RunKind.SYSTEM, RunKind.SESSION_MESSAGE])
async def test_every_answer_reaches_the_parent_with_what_is_still_running(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
    failed_read: str | None,
    continuation_kind: RunKind,
) -> None:
    read_link = forwarding_module.read_link
    link_reads = 0
    answer_reads = 0
    load_run_messages = ChatSession.load_run_messages_async

    def unavailable_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal link_reads
        link_reads += 1
        if (link_reads, failed_read) in {(1, "first-link"), (2, "last-link")}:

            def unavailable(_address: SessionAddress) -> Any:
                raise DatabaseUnavailableError("temporary metadata failure")

            return read_link(
                cast(Any, SimpleNamespace(subagent_link_metadata=unavailable)), args[1], **kwargs
            )
        return read_link(*args, **kwargs)

    async def load_with_failure(session: ChatSession, run_id: str) -> list[ChatMessage]:
        nonlocal answer_reads
        answer_reads += 1
        if failed_read == "answer" and answer_reads <= 5:
            raise DatabaseUnavailableError("temporary answer history failure")
        return await load_run_messages(session, run_id)

    async def retry(_attempt: int) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(forwarding_module, "read_link", unavailable_once)
    monkeypatch.setattr(forwarding_module, "sleep_for_retry", retry)
    monkeypatch.setattr(ChatSession, "load_run_messages_async", load_with_failure)
    harness.loop.answers["review"] = "Found two bugs."
    data = await harness.spawn("review")
    await harness.settle()

    [notice] = harness.triggers.to(harness.parent)
    child = harness.subagent_session(data["id"])
    run = harness.loop.turns[0].run
    assert run is not None
    assert notice.wake is True
    assert notice.origin_run_id == run.id
    assert f"### Sub-Agent {data['id']} — Do review" in notice.body
    assert child.session_id not in notice.body
    assert run.id in notice.body
    assert "Its turn completed." in notice.body
    # No other work is known. The forwarded answer itself is not pending work.
    assert notice.body.endswith("Found two bugs.")

    # Background completions and peer input keep the Session's answer recipient.
    await harness.start_turn(child, "background result arrived", kind=continuation_kind)
    await harness.settle()
    # The silent answer reports nothing and does not wake the Parent.
    harness.loop.answers["nothing new"] = " [SILENT]"
    await harness.start_turn(child, "nothing new", kind=continuation_kind)
    await harness.settle()
    await harness.start_turn(child, "user question", kind=RunKind.USER)
    await harness.settle()

    bodies = [notice.body for notice in harness.triggers.to(harness.parent)]
    assert len(bodies) == 2
    assert "answer to background result arrived" in bodies[1]

    await harness.start_turn(child, "user background result", kind=continuation_kind)
    await harness.settle()
    assert len(harness.triggers.to(harness.parent)) == 2
    assert (await harness.call({"action": "send", "id": data["id"], "content": "resume"}))["ok"]
    await harness.settle()
    await harness.start_turn(child, "parent background result", kind=continuation_kind)
    await harness.settle()
    bodies = [notice.body for notice in harness.triggers.to(harness.parent)]
    assert len(bodies) == 4
    assert "answer to resume" in bodies[2]
    assert "answer to parent background result" in bodies[3]


@pytest.mark.parametrize("stage", ["before-history", "after-history", "after-siblings"])
async def test_child_replacement_does_not_inherit_the_old_answer_or_stop(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    read_for_forwarding = forwarding_module._read_for_forwarding

    async def hold_answer(address, source, read):
        if source != "answer history":
            return await read_for_forwarding(address, source, read)
        before_history_read = stage == "before-history"
        result = None if before_history_read else await read_for_forwarding(address, source, read)
        entered.set()
        await release.wait()
        return await read_for_forwarding(address, source, read) if before_history_read else result

    if stage == "after-siblings":
        forwarding = harness.coordinator._forwarding  # noqa: SLF001
        siblings = forwarding._answering_siblings  # noqa: SLF001

        async def hold_siblings(link: SubAgentLink) -> list[SubAgentLink]:
            result = await siblings(link)
            entered.set()
            await release.wait()
            return result

        monkeypatch.setattr(forwarding, "_answering_siblings", hold_siblings)
    else:
        monkeypatch.setattr(forwarding_module, "_read_for_forwarding", hold_answer)
    data = await harness.spawn("older work")
    child = harness.subagent_session(data["id"])
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        original_run = harness.loop.turns[0].run
        assert original_run is not None
        await original_run.wait_settled()
        # Also hold an automatic continuation admitted without a generation
        # precondition. Its terminal commit identifies the Session it used.
        entered.clear()
        automatic = await harness.start_turn(child, "old background result")
        await asyncio.wait_for(entered.wait(), timeout=2)
        await automatic.wait_settled()
        [old_state] = await harness.coordinator.subagents(harness.parent)
        old_tree = descendants(harness.sessions, harness.parent, strict=True)
        assert old_state.activity_file is not None
        original_session = harness.sessions.get(child)
        old_generation = original_session.generation_id
        other_parent = harness.sessions.create("parent").address
        async with harness.manager.session_admission_guard(child):
            await harness.sessions.archive(child)
            replacement_session = harness.sessions.create(
                child.agent_id, session_id=child.session_id
            )
            link_session(
                harness.sessions,
                child,
                # Even reusing the public id cannot transfer work across generations.
                subagent_id=data["id"],
                parent=other_parent,
                run_id="replacement-start",
                tool_call_id=None,
                tool_call_index=None,
            )
        assert not harness.coordinator.forwarding_pending(
            child, generation_id=replacement_session.generation_id
        )
        snapshot = await harness.coordinator.work_snapshot(other_parent)
        assert not snapshot["background_work_running"]
        assert await harness.coordinator.stop_tree(other_parent) == 0
        assert harness.coordinator.forwarding_pending(child, generation_id=old_generation)
    finally:
        release.set()
    await harness.settle()

    assert harness.triggers.notices == []
    with pytest.raises(SessionNotFoundError):
        await original_session.load_run_messages_async(original_run.id)
    [unstarted] = await harness.coordinator.subagents(other_parent)
    assert unstarted.activity_file is None
    await harness.sessions.get(child).append_many_async([], subagent_reply_target="user")
    await harness.coordinator._forwarding._notify_user_reply(  # noqa: SLF001
        child, "old-user-input", old_generation
    )
    assert harness.triggers.notices == []
    stale_context = replace(
        harness.context(child, tool_name="message_parent"), session_generation_id=old_generation
    )
    refused = await harness.registry.dispatch(stale_context, {"content": "Old activity"}, None)
    assert not refused["ok"] and refused["error"]["code"] == "session_changed"
    assert harness.triggers.notices == []
    assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "user"
    result = await harness.message_parent("Replacement activity", child)
    assert result["ok"]
    [replacement] = await harness.coordinator.subagents(other_parent)
    assert replacement.activity_file is not None
    assert replacement.activity_file != old_state.activity_file
    gate = harness.loop.hold("replacement task")
    admission = RunAdmission(
        run_kind=RunKind.USER, expected_session_generation_id=replacement_session.generation_id
    )
    current = await harness.manager.start(
        child, harness.loop.run_executor("replacement task"), admission=admission
    )
    try:
        await current.wait_admitted()
        assert await harness.coordinator.stop_subagent(harness.context(), old_state) == "idle"
        # Stop all read the old tree on the Sessions worker just before the
        # replacement. Neither its new Run nor its Queue belongs to this tree.
        queued = await harness.manager.enqueue(
            child, harness.loop.run_executor("next task"), admission=admission
        )
        read = harness.sessions.run_async

        async def stale_tree(operation, *args, **kwargs):
            if operation is descendants:
                return old_tree
            return await read(operation, *args, **kwargs)

        monkeypatch.setattr(harness.sessions, "run_async", stale_tree)
        [listed] = await harness.coordinator.subagents(harness.parent)
        assert listed.status == "idle" and listed.run_id is None
        snapshot = await harness.coordinator.work_snapshot(harness.parent, include_entries=True)
        assert not snapshot["background_work_running"] and snapshot["running"] == []
        assert await harness.coordinator.stop_tree(harness.parent) == 0
        assert not queued.future.done()
        assert not current.cancel_requested
    finally:
        gate.set()
        await current.wait_settled()


@pytest.mark.parametrize(
    ("progression", "outcome"),
    [
        ("answer", "Its turn completed."),
        ("restart-answer", "Its turn completed."),
        ("restart-silent", None),
        ("partial-answer", "Its turn was cancelled."),
        ("compaction", "Its turn completed."),
        ("steering", "Its turn was cancelled."),
        ("steering-tool", "Its turn was cancelled."),
        ("steering-reasoning", "Its turn was cancelled."),
        ("steering-answer", "Its turn completed."),
    ],
)
async def test_a_stopped_turn_forwards_its_latest_progression_outcome(
    harness: SubAgentHarness, progression: str, outcome: str | None
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    child = harness.subagent_session(data["id"])
    answered = asyncio.Event()

    async def execute(run: Run) -> ChatMessage:
        session = (await harness.sessions.get_async(child)).for_run(run.id)
        answer = ChatMessage.assistant(
            model="fixture",
            content=SILENT_ANSWER if progression == "restart-silent" else "All fixed.",
            interrupted=progression == "partial-answer",
        )
        messages = [answer]
        if progression == "compaction":
            messages.extend(
                [
                    ChatMessage.compaction_checkpoint(
                        summary="The task was completed.",
                        projection=[answer],
                        compacted_token_count=1,
                    ),
                    ChatMessage.note("Context compacted."),
                ]
            )
        if progression.startswith("steering"):
            messages.append(ChatMessage.user("Also finish the follow-up task."))
        if progression == "steering-tool":
            messages.append(
                ChatMessage.assistant(
                    model="fixture",
                    content=None,
                    tool_calls=[ToolCall(id="follow-up-call", name="probe", arguments={})],
                )
            )
        if progression == "steering-reasoning":
            messages.append(
                ChatMessage.assistant(
                    model="fixture",
                    content=None,
                    reasoning="Checking the follow-up.",
                    interrupted=True,
                )
            )
        if progression == "steering-answer":
            messages.append(ChatMessage.assistant(model="fixture", content="Follow-up fixed."))
        await session.append_many_async(messages)
        answered.set()
        if progression.startswith("restart-"):
            raise RunInterruptedError("process_restart")
        # Compaction after the answer, for example, until Stop arrives.
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    run = await harness.manager.start(
        child, execute, admission=RunAdmission(run_kind=RunKind.SYSTEM)
    )
    await answered.wait()
    if not progression.startswith("restart-"):
        run.request_cancel()
    await harness.settle()

    forwarded = [n for n in harness.triggers.to(harness.parent) if n.origin_run_id == run.id]
    if outcome is None:
        assert not forwarded
        return
    [notice] = forwarded
    body = notice.body
    assert outcome in body
    assert body.count("All fixed.") == 1
    if progression == "steering-answer":
        assert body.count("Follow-up fixed.") == 1
        assert body.index("All fixed.") < body.index("Follow-up fixed.")
    assert ("Partial answer" in body) == (progression == "partial-answer")


@pytest.mark.parametrize(
    "ending", ["failed", "unprintable", "usage-limit", "rate-limit", "interrupted"]
)
async def test_failure_preserves_complete_answers_before_the_latest_partial(
    harness: SubAgentHarness, ending: str
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    child = harness.subagent_session(data["id"])
    main = ChatMessage.assistant(model="fixture", content="Main report", phase="final_answer")
    partial = ChatMessage.assistant(
        model="fixture", content="Unfinished follow-up", interrupted=True
    )
    if ending == "interrupted":
        # Different saved Messages can have the same public id.
        partial = replace(partial, id=main.id)

    class UnprintableError(Exception):
        @override
        def __str__(self) -> str:
            raise ValueError("cannot format exception")

    async def execute(run: Run) -> ChatMessage:
        session = (await harness.sessions.get_async(child)).for_run(run.id)
        # A returned partial can share the id of an earlier saved fragment.
        saved = replace(partial, content="Working") if ending == "rate-limit" else partial
        await session.append_many_async(
            [
                main,
                ChatMessage.user("Follow up"),
                ChatMessage.assistant(model="fixture", content="Working", phase="commentary"),
                saved,
            ]
        )
        if ending == "interrupted":
            raise RunInterruptedError("network", result=partial)
        if ending == "rate-limit":
            # A Provider without a known reset: retries ran out, across a fallback chain.
            interruption = RunInterruptedError("provider", result=partial)
            interruption.__cause__ = RunInterruptedError("provider")
            interruption.__cause__.__cause__ = ProviderRateLimitError("Rate limited: 5-hour quota")
            raise interruption
        if ending == "usage-limit":
            raise ProviderUsageLimitError("Limit reached; it resets at 18:00 UTC.")
        if ending == "unprintable":
            raise UnprintableError()
        raise RuntimeError("Provider unavailable")

    await harness.manager.start(child, execute, admission=RunAdmission(run_kind=RunKind.SYSTEM))
    await harness.settle()
    body = harness.triggers.to(harness.parent)[-1].body
    # The reason survives next to a partial answer, and only a limit names its reset
    # as the point before which another message is useless.
    reason = {
        "failed": "Provider unavailable",
        "unprintable": None,
        "usage-limit": "it resets at 18:00 UTC",
        "rate-limit": "was interrupted: Rate limited: 5-hour quota",
        "interrupted": "was interrupted.",
    }[ending]
    if reason is not None:
        assert reason in body.split("Main report")[0]
    assert ("until the usage limit resets" in body) is (ending == "usage-limit")
    assert body.count(main.id) == body.count(partial.id) == (2 if main.id == partial.id else 1)
    assert body.index("Main report") < body.index("Unfinished follow-up")
    assert "Working" not in body
    assert f"Partial answer {partial.id}" in body
    assert "subagent action send" in body


@pytest.mark.parametrize("resume", [False, True])
async def test_rejected_continuation_does_not_notify_parent(
    harness: SubAgentHarness, resume: bool
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    child = harness.subagent_session(data["id"])
    notices = harness.triggers.to(harness.parent)
    rejected = await harness.manager.start(
        child,
        harness.loop.run_executor("obsolete"),
        admission=RunAdmission(
            run_kind=RunKind.SUBAGENT,
            retry_of=None if resume else "expired",
            auto_resume_of="expired" if resume else None,
        ),
    )
    with pytest.raises(ChatSessionError):
        await rejected.wait_admitted()
    await harness.settle()
    assert harness.triggers.to(harness.parent) == notices


@pytest.mark.parametrize(
    "follow_up", ["none", "handoff", "pending", "running", "running-and-queued"]
)
async def test_answer_names_the_work_the_subagent_still_runs(
    harness: SubAgentHarness,
    commands: CommandHarness,
    monkeypatch: pytest.MonkeyPatch,
    follow_up: str,
) -> None:
    outer = await harness.spawn("outer")
    await harness.settle()
    outer_session = harness.subagent_session(outer["id"])
    harness.loop.hold("inner")
    inner = await harness.spawn("inner", session=outer_session)
    tests = await _background_command(commands, outer_session, "Run the tests")
    ended = await _background_command(commands, outer_session, "Build")
    commands.launcher.processes[-1].exit(0)
    await commands.finish(ended)

    # Delay forwarding until the result is pending or has already started
    # another turn. The Parent must not mistake the first answer for completion.
    async with harness.coordinator._admission_lock:  # noqa: SLF001
        status = await harness.start_turn(outer_session, "status please")
        await status.wait()
        if follow_up == "handoff":
            # The finished command still owes a result. The live command
            # already appears by name and must not count twice.
            monkeypatch.setattr(
                commands.manager,
                "pending_wake_ids",
                lambda a: [ended, tests] if a == outer_session else [],
            )
        elif follow_up == "pending":
            monkeypatch.setattr(
                harness.triggers, "pending_completion_wakes", lambda a: int(a == outer_session)
            )
        elif follow_up in {"running", "running-and-queued"}:
            harness.loop.hold("build result")
            active = await harness.start_turn(outer_session, "build result")
            await active.wait_admitted()
            if follow_up == "running-and-queued":
                await harness.manager.enqueue(outer_session, harness.loop.run_executor("more"))

    notice = await harness.triggers.wait_for_notice(f"subagent:{status.id}")
    assert tests in notice.body and "Run the tests" in notice.body
    assert inner["id"] in notice.body and "Do inner" in notice.body
    assert ended not in notice.body
    assert (FACTS_PENDING_RESULT in notice.body) is (follow_up in {"handoff", "pending"})
    assert (FACTS_ACTIVE_TURN in notice.body) is (follow_up in {"running", "running-and-queued"})
    assert (FACTS_QUEUED_INPUT in notice.body) is (follow_up == "running-and-queued")


@pytest.mark.parametrize("scenario", ["sequential", "redirected", "concurrent"])
async def test_answer_names_the_parents_other_subagents_whose_answers_are_still_to_come(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    gate = harness.loop.hold("slow")
    slow = await harness.spawn("slow")
    if scenario == "redirected":
        turn = harness.loop.turns[0]
        await turn.input_persisted.wait()
        assert turn.run is not None
        child = harness.sessions.get(harness.subagent_session(slow["id"])).for_run(turn.run.id)
        await child.append_many_async([ChatMessage.assistant(model="fixture", content="Report")])
        await child.append_many_async(
            [ChatMessage.user("Continue here")], subagent_reply_target="user"
        )
    if scenario == "concurrent":
        # Both answers have read their siblings before either can submit.
        ready = asyncio.Barrier(2)
        forwarding = harness.coordinator._forwarding  # noqa: SLF001
        siblings = forwarding._answering_siblings  # noqa: SLF001

        async def concurrent_siblings(link: SubAgentLink) -> list[SubAgentLink]:
            result = await siblings(link)
            await ready.wait()
            return result

        monkeypatch.setattr(forwarding, "_answering_siblings", concurrent_siblings)
    fast = await harness.spawn("fast")
    if scenario != "concurrent":
        first = await harness.answer_for(harness.loop.turns[-1])
        assert harness.triggers.to(harness.parent) == [first]
        assert slow["id"] in first.body and "Do slow" in first.body

    gate.set()
    await harness.settle()
    first, last = harness.triggers.to(harness.parent)
    assert slow["id"] in first.body and fast["id"] in first.body
    assert last.body.endswith(FACTS_NO_SIBLINGS_PENDING_TEXT)


@pytest.mark.parametrize("content", ["also tests", "?"])
async def test_send_to_a_working_subagent_reaches_its_running_turn(
    harness: SubAgentHarness, content: str
) -> None:
    harness.loop.hold("review")
    data = await harness.spawn("review")

    result = await harness.call({"id": data["id"], "content": content})

    assert result["ok"], result
    assert result["data"]["status"] == "steered"
    child = harness.subagent_session(data["id"])
    [queued] = harness.manager.list_queued(
        child.agent_id, child.session_id, project_id=child.project_id
    )
    assert queued.steering is True
    assert queued.display_content == content


async def test_send_to_an_idle_subagent_starts_its_next_turn(harness: SubAgentHarness) -> None:
    data = await harness.spawn("review")
    await harness.settle()

    result = await harness.call({"action": "send", "id": data["id"], "content": "now fix them"})
    await harness.settle()

    assert result["data"]["status"] == "started"
    assert [turn.content for turn in harness.loop.turns] == ["review", "now fix them"]
    assert harness.loop.turns[1].parent_agent_input is True
    bodies = [notice.body for notice in harness.triggers.to(harness.parent)]
    assert "answer to now fix them" in bodies[-1]


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "continue", "id": "{id}", "content": "more"},
        {"id": "{id}", "content": "more"},
        {"content": "more", "session_id": "{session_id}"},
        {"action": "message", "session_id": "{session_id}", "content": "more"},
        {"action": "run", "id": "{id}", "session_id": "{session_id}", "content": "more"},
        {"action": "send", "id": "{id}", "session_id": "{session_id}", "content": "more"},
    ],
    ids=[
        "continue-word",
        "implied-by-id",
        "run-with-session",
        "session-only",
        "run-pair",
        "send-pair",
    ],
)
async def test_other_spellings_of_send_reach_the_same_subagent(
    harness: SubAgentHarness, arguments: dict[str, str]
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    call = {
        key: value.format(id=data["id"], session_id=data["session_id"])
        for key, value in arguments.items()
    }
    incomplete = {
        "action": "run",
        **{key: value for key, value in call.items() if key != "content"},
    }
    assert await harness.call(incomplete) == await harness.call(
        {"action": "send", "id": data["id"]}
    )
    if "id" in incomplete and "session_id" not in incomplete:
        unknown = {**incomplete, "id": "sub_unknown123"}
        assert await harness.call(unknown) == await harness.call(
            {"action": "send", "id": unknown["id"]}
        )

    result = await harness.call(call)
    await harness.settle()

    assert result["ok"], result
    assert result["data"]["id"] == data["id"]
    assert harness.loop.turns[-1].content == "more"


async def test_send_reaches_only_direct_subagents(harness: SubAgentHarness) -> None:
    outer = await harness.spawn("outer")
    other = await harness.spawn("other")
    await harness.settle()
    inner = await harness.spawn("inner", session=harness.subagent_session(outer["id"]))
    await harness.settle()
    assert await harness.coordinator.ancestor_sessions(harness.subagent_session(inner["id"])) == [
        harness.subagent_session(outer["id"]),
        harness.parent,
    ]
    stranger = await harness.spawn("stranger", session=harness.sessions.create("parent").address)
    await harness.settle()

    nested = await harness.call({"action": "send", "id": inner["id"], "content": "hi"})
    without_tasks = await harness.call(
        {"action": "send", "id": inner["id"], "content": "hi"}, allowed_tools=["subagent"]
    )
    foreign = await harness.call({"action": "send", "id": stranger["id"], "content": "hi"})
    missing = await harness.call({"action": "send", "content": "Focus on the API."})

    assert nested["error"]["code"] == "subagent_not_direct"
    assert outer["id"] in nested["error"]["message"]
    # The refusal names the stop only while the Agent can call background_tasks.
    assert "background_tasks" in nested["error"]["message"]
    assert without_tasks["error"]["code"] == "subagent_not_direct"
    assert "background_tasks" not in without_tasks["error"]["message"]
    assert foreign["error"]["code"] == "subagent_not_found"
    assert outer["id"] in foreign["error"]["message"]
    assert foreign["error"]["message"].count(stranger["id"]) == 1
    assert missing["error"]["code"] == "invalid_arguments"
    message = missing["error"]["message"]
    # List the available recipients without choosing one in a suggested call.
    assert all(message.count(child["id"]) == 1 for child in (outer, other))
    assert '"id":' not in message
    assert "<message>" not in message
    assert [turn.content for turn in harness.loop.turns] == ["outer", "other", "inner", "stranger"]


async def test_background_tasks_lists_and_checks_the_whole_tree(
    harness: SubAgentHarness, commands: CommandHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = await harness.spawn("outer")
    await harness.settle()
    outer_session = harness.subagent_session(outer["id"])
    harness.loop.hold("inner")
    inner = await harness.spawn("inner", session=outer_session)
    tests = await _background_command(commands, outer_session, "Run the tests")

    with monkeypatch.context() as patch:
        snapshot = _store_links._subagent_link_snapshot

        def unreadable_parent(row: sqlite3.Row) -> SubagentLinkSnapshot:
            if row["session_id"] == outer_session.session_id:
                raise DatabaseUnavailableError("unavailable metadata")
            return snapshot(row)

        patch.setattr(_store_links, "_subagent_link_snapshot", unreadable_parent)
        for request in (
            {"action": "list"},
            {"action": "status", "id": inner["id"]},
            {"action": "stop", "id": tests},
        ):
            result = await harness.background_tasks(request)
            assert result["error"]["code"] == "task_unavailable"

    [inner_run] = harness.manager.active_runs()
    inner_run.waiting_for_resume_upload = True
    listed = await harness.background_tasks({"action": "list"})
    checked = await harness.background_tasks({"action": "status", "id": outer["id"]})
    inner_status = {"action": "status", "id": inner["id"]}
    deeper = await harness.background_tasks(inner_status)

    rows = listed["data"]["tasks"]
    assert [(row["id"], row["type"], row["status"]) for row in rows] == [
        (outer["id"], "subagent", "idle"),
        (inner["id"], "subagent", "working"),
        (tests, "command", "running"),
    ]
    assert "parent_id" not in rows[0]
    assert "last_turn" not in rows[0]
    assert (rows[1]["parent_id"], rows[1]["title"]) == (outer["id"], "Do inner")
    assert rows[1]["waiting_for"] == deeper["data"]["waiting_for"] == "initial upload after restart"
    inner_run.waiting_for_resume_upload = False
    uploading = await harness.background_tasks(inner_status)
    assert uploading["data"]["status"] == "working"
    assert "waiting_for" not in uploading["data"]
    assert rows[2]["subagent"] == outer["id"]
    # Only a deeper Sub-Agent works, and its answer goes to its own Parent: no
    # message is to come to the caller.
    assert "notes" not in listed["data"]
    assert checked["data"]["running"] == [
        f"background command {tests} (Run the tests)",
        f"Sub-Agent {inner['id']} (Do inner)",
    ]
    assert checked["data"]["next"].startswith("The Sub-Agent is idle. To give it more work")
    assert deeper["data"]["next"].startswith(
        f"The Sub-Agent is working for your Sub-Agent {outer['id']}"
    )

    own = await _background_command(commands, harness.parent, "Serve files")
    with monkeypatch.context() as patch:
        patch.setattr(_store_links, "_subagent_link_snapshot", unreadable_parent)
        checked = await harness.background_tasks({"action": "status", "id": own})
        assert checked["data"]["command_id"] == own

    # A Sub-Agent whose Run stopped on shutdown shows that outcome from durable history.
    harness.loop.hold("cut-off")
    cut_off = await harness.spawn("cut-off")
    cut_off_run = next(run for run in harness.manager.active_runs() if run.work_id == cut_off["id"])
    await harness.manager.cancel(cut_off_run.id, reason="shutdown")
    after_shutdown = await harness.background_tasks({"action": "list"})
    cut_off_row = next(row for row in after_shutdown["data"]["tasks"] if row["id"] == cut_off["id"])
    assert cut_off_row["status"] == "idle"
    assert cut_off_row["last_turn"] == "stopped (vBot shut down)"
    assert any("subagent action send" in note for note in after_shutdown["data"]["notes"])


async def test_inspect_reports_the_work_a_subagent_still_runs(
    harness: SubAgentHarness, commands: CommandHarness
) -> None:
    outer = await harness.spawn("outer")
    await harness.settle()
    outer_session = harness.subagent_session(outer["id"])
    harness.loop.hold("inner")
    inner = await harness.spawn("inner", session=outer_session)
    tests = await _background_command(commands, outer_session, "Run the tests")

    projection = await harness.coordinator.inspect(
        outer_session.agent_id, outer_session.session_id, outer["id"]
    )

    assert (
        await harness.coordinator.inspect(
            outer_session.agent_id, outer_session.session_id, inner["id"]
        )
        is None
    )
    assert projection is not None
    assert projection["status"] == "completed"
    assert projection["running"] == [
        {"kind": "command", "id": tests, "label": "Run the tests"},
        {"kind": "subagent", "id": inner["id"], "label": "Do inner"},
    ]


@pytest.mark.parametrize("stop_source", ["tool", "user", "extension"])
@pytest.mark.parametrize("historical_children", [0, 1_000], ids=["small-tree", "large-tree"])
async def test_cancel_stops_the_whole_tree_before_waiting_for_cleanup(
    harness: SubAgentHarness,
    stop_source: str,
    historical_children: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness.storage.settings = {"max_subagent_depth": 3}
    harness.loop.hold("outer")
    outer = await harness.spawn("outer")
    outer_session = harness.subagent_session(outer["id"])
    harness.loop.hold("inner")
    inner = await harness.spawn("inner", session=outer_session)
    inner_session = harness.subagent_session(inner["id"])
    outer_run, inner_run = harness.manager.active_runs()
    # Keep the active Runs real, but project old children from memory instead
    # of creating a thousand persisted Sessions just to exercise traversal.
    old_sessions = [address("parent", f"old-child-{index}") for index in range(historical_children)]
    child_links = harness.sessions.subagent_child_links

    def children_with_history(
        parents: Sequence[SessionAddress], *, strict: bool
    ) -> dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]]:
        children = child_links(parents, strict=strict)
        if outer_session in parents:
            old_links = {
                target: SubagentLinkSnapshot(
                    metadata={
                        SUBAGENT_PARENT_META_KEY: {
                            "id": f"sub_{target.session_id}",
                            "agent_id": outer_session.agent_id,
                            "session_id": outer_session.session_id,
                            "project_id": outer_session.project_id,
                        },
                    },
                    parent_generation_id=None,
                )
                for target in old_sessions
            }
            children[outer_session] = {**old_links, **children.get(outer_session, {})}
        return children

    monkeypatch.setattr(harness.sessions, "subagent_child_links", children_with_history)
    cleanup_entered, release_cleanup = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        cleanup_entered.set()
        await release_cleanup.wait()

    outer_run.add_cancel_callback(cleanup)
    stop_options = (
        {"reason": "extension_cancelled", "initiator": "extension_stop_all"}
        if stop_source == "extension"
        else {}
    )
    stopping = asyncio.create_task(
        harness.coordinator.stop_tree(outer_session, **stop_options)
        if stop_source != "tool"
        else harness.background_tasks({"action": "stop", "id": outer["id"]})
    )
    try:
        await cleanup_entered.wait()
        assert inner_run.cancel_requested
        # An overlapping call cannot create or resume work while the root's
        # cancellation cleanup is still pending.
        spawned = await harness.call(
            {"description": "Do late work", "content": "late work"},
            inner_session,
            cancellation_hook=lambda: inner_run.cancel_requested,
        )
        sent = await harness.call(
            {
                "action": "send",
                "id": inner["id"],
                "content": "late follow-up",
                "model": "replacement/model",
            },
            outer_session,
            cancellation_hook=lambda: outer_run.cancel_requested,
        )
        assert spawned["error"]["code"] == sent["error"]["code"] == "run_cancelled"
        assert (
            await harness.resolver.session_overrides_async(inner_session)
        ).model == "fixture/model"
        assert [turn.content for turn in harness.loop.turns] == ["outer", "inner"]
    finally:
        release_cleanup.set()
        result = await stopping
    await harness.settle()

    assert [outer_run.status, inner_run.status] == [RunStatus.CANCELLED, RunStatus.CANCELLED]
    assert harness.triggers.to(outer_session) == []
    if stop_source != "tool":
        assert result == 2
        [notice] = harness.triggers.to(harness.parent)
        if stop_source == "user":
            assert "Its turn was cancelled by the user." in notice.body
            assert "Its Session keeps its history." in notice.body
            assert "subagent action send" not in notice.body
            assert outer_run.cancel_initiator == inner_run.cancel_initiator == "user_stop_all"
        else:
            assert "Its turn was cancelled." in notice.body
            assert "subagent action send" in notice.body
            assert "by the user" not in notice.body
            assert outer_run.cancel_reason == inner_run.cancel_reason == "extension_cancelled"
            assert outer_run.cancel_initiator == inner_run.cancel_initiator == "extension_stop_all"
    else:
        assert isinstance(result, dict)
        assert result["data"]["status"] == "stopped"
        # The Parent learned the outcome from its own Tool result.
        assert harness.triggers.to(harness.parent) == []

    again = await harness.background_tasks({"action": "stop", "id": inner["id"]})
    assert again["data"]["status"] == "idle"


@pytest.mark.parametrize("stop", ["cancel-tool", "stop-all", "discard-failure"])
async def test_a_tree_stop_silences_a_terminal_run_still_forwarding(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    child = await harness.spawn("child")
    await harness.settle()
    harness.triggers.notices.clear()
    address = harness.subagent_session(child["id"])
    session = await harness.sessions.get_async(address)

    async def answer(run: Run) -> ChatMessage:
        message = ChatMessage.assistant(model="fixture", content="Done.")
        await session.for_run(run.id).append_many_async([message])
        return message

    entered, release = asyncio.Event(), asyncio.Event()
    forwarding = harness.coordinator._forwarding  # noqa: SLF001
    siblings = forwarding._answering_siblings  # noqa: SLF001

    async def held_siblings(link: SubAgentLink) -> list[SubAgentLink]:
        entered.set()
        await release.wait()
        return await siblings(link)

    monkeypatch.setattr(forwarding, "_answering_siblings", held_siblings)
    try:
        # An automatic continuation may have no generation precondition.
        for _ in range(2 if stop == "discard-failure" else 1):
            entered.clear()
            await harness.manager.start(
                address, answer, admission=RunAdmission(run_kind=RunKind.SYSTEM)
            )
            await asyncio.wait_for(entered.wait(), timeout=1)
        pending = harness.sessions.pending_subagent_answers()
        assert len(pending) == (2 if stop == "discard-failure" else 1)
        assert not harness.manager.active_runs()
        assert forwarding.pending(address)
        assert await harness.coordinator.work_snapshot(harness.parent) == {
            "run_active": False,
            "background_work_running": True,
        }
        if stop == "discard-failure":
            discard = harness.sessions.discard_subagent_answer

            def fail_first(generation_id: str, run_id: str) -> None:
                if run_id == pending[0].run_id:
                    raise OSError("first discard failed")
                discard(generation_id, run_id)

            monkeypatch.setattr(harness.sessions, "discard_subagent_answer", fail_first)
            with pytest.raises(OSError, match="first discard failed"):
                await harness.coordinator.stop_tree(harness.parent)
        elif stop == "stop-all":
            assert await harness.coordinator.stop_tree(harness.parent) == 1
        else:
            result = await harness.background_tasks({"action": "stop", "id": child["id"]})
            assert result["data"]["status"] == "stopped"
        assert harness.sessions.pending_subagent_answers() == (
            pending[:1] if stop == "discard-failure" else []
        )
        assert not forwarding.pending(address)
        assert not (await harness.coordinator.work_snapshot(harness.parent))[
            "background_work_running"
        ]
    finally:
        release.set()
    await harness.settle()
    assert harness.triggers.to(harness.parent) == []


async def test_stop_does_not_retain_a_forwarding_signal_for_an_unfollowed_run(
    harness: SubAgentHarness,
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    child = harness.subagent_session(data["id"])
    entered = asyncio.Event()

    async def cron(_run: Run) -> None:
        entered.set()
        await asyncio.Future()

    run = await harness.manager.start(child, cron, admission=RunAdmission(run_kind=RunKind.CRON))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert await harness.coordinator.stop_tree(harness.parent) == 1
    assert run.status == RunStatus.CANCELLED
    assert run.id not in harness.coordinator._forwarding._silenced  # noqa: SLF001


@pytest.mark.parametrize(
    "stop", ["cancel-tool", "stop-all", "report-failure", "cancel-after-failure"]
)
async def test_a_tree_stop_stops_its_background_commands_without_delivery(
    harness: SubAgentHarness, commands: CommandHarness, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    child = await harness.spawn("child")
    await harness.settle()
    child_session = harness.subagent_session(child["id"])
    own = await _background_command(commands, harness.parent, "Serve")
    childs = await _background_command(commands, child_session, "Run the tests")
    ended = await _background_command(commands, child_session, "Build")
    commands.launcher.processes[-1].exit(0)
    await commands.finish(ended)

    if stop != "cancel-tool":
        # Stop all: the Session's own commands and those of every Sub-Agent below it.
        assert await harness.coordinator.work_snapshot(harness.parent) == {
            "run_active": False,
            "background_work_running": True,
        }
        if stop in {"report-failure", "cancel-after-failure"}:
            with monkeypatch.context() as patch:
                patch.setattr(commands.manager, "commands", Mock(side_effect=OSError()))
                if stop == "cancel-after-failure":
                    close_scope = commands.manager.close_scope

                    async def close_and_cancel(address: SessionAddress) -> None:
                        await close_scope(address)
                        if address == harness.parent:
                            raise asyncio.CancelledError

                    patch.setattr(commands.manager, "close_scope", close_and_cancel)
                    with pytest.raises(asyncio.CancelledError) as cancelled:
                        await harness.coordinator.stop_tree(harness.parent)
                    assert isinstance(cancelled.value.__cause__, OSError)
                else:
                    with pytest.raises(OSError):
                        await harness.coordinator.stop_tree(harness.parent)
        else:
            assert await harness.coordinator.stop_tree(harness.parent) == 2
        assert await harness.coordinator.work_snapshot(harness.parent) == {
            "run_active": False,
            "background_work_running": False,
        }
        stopped = [own, childs]
    else:
        result = await harness.background_tasks({"action": "stop", "id": child["id"]})
        assert result["data"]["status"] == "stopped"
        stopped = [childs]

    for command_id in stopped:
        report = await commands.finish(command_id)
        assert (report.status, report.stop_reason) == ("stopped", "scope")
    if stop == "cancel-tool":
        assert commands.manager.status(own) == "running"
    # A stopped tree delivers nothing, also not a result that was still due.
    assert [submission["notice_id"] for submission in commands.sink.submissions] == [
        f"command:{ended}"
    ]
    assert commands.sink.cancellations == [f"command:{ended}"]


@pytest.mark.parametrize("with_goal", [False, True])
async def test_stop_all_defers_the_retained_queue_through_cleanup(
    harness: SubAgentHarness,
    commands: CommandHarness,
    monkeypatch: pytest.MonkeyPatch,
    with_goal: bool,
) -> None:
    terminal_cleanup = asyncio.Event()
    release_terminals = asyncio.Event()
    goal_cleanup = asyncio.Event()
    release_goal = asyncio.Event()

    async def close_scopes(_owners: object) -> int:
        terminal_cleanup.set()
        await release_terminals.wait()
        return 0

    harness.runtime.terminal_manager = SimpleNamespace(close_scopes=close_scopes)

    async def active(_run: Run) -> None:
        await asyncio.Event().wait()

    async def next_run(_run: Run) -> str:
        return await _background_command(commands, harness.parent, "Queued work")

    async def pause_goal(address: SessionAddress) -> bool:
        assert address == harness.parent
        goal_cleanup.set()
        await release_goal.wait()
        return True

    async def stop_all() -> int:
        if not with_goal:
            return await harness.coordinator.stop_tree(harness.parent)
        dispatcher = CommandDispatcher(
            harness.manager,
            stop_all=harness.coordinator.stop_tree,
            goals=cast(Any, SimpleNamespace(pause_for_stop=pause_goal)),
        )
        stopped, goal_paused = await dispatcher.stop_all(harness.parent)
        assert goal_paused
        return stopped

    running = await harness.manager.start(harness.parent, active)
    queued = await harness.manager.enqueue(harness.parent, next_run, steerable=True, steering=True)
    run_async = harness.sessions.run_async
    steering_append = AsyncMock()

    async def read_tree(function: Any, *args: Any, **kwargs: Any) -> Any:
        # A Model request boundary can fall inside Stop all's descendant lookup.
        if function is descendants:
            await harness.manager.deliver_steering(running, steering_append)
        return await run_async(function, *args, **kwargs)

    monkeypatch.setattr(harness.sessions, "run_async", read_tree)
    stopping = asyncio.create_task(stop_all())
    try:
        await terminal_cleanup.wait()
        steering_append.assert_not_awaited()
        with pytest.raises(RunCancelledError):
            await running.wait()
        assert not queued.future.done()
        release_terminals.set()
        if with_goal:
            await goal_cleanup.wait()
            assert not queued.future.done()
    finally:
        release_terminals.set()
        release_goal.set()
        await stopping
        harness.runtime.terminal_manager = None

    assert await stopping == 1
    successor = await queued.future
    assert commands.manager.status(await successor.wait()) == "running"


@pytest.mark.parametrize(
    "work_kind", ["run", "queued", "terminal", "pending-terminal", "wake-root", "wake-descendant"]
)
async def test_work_snapshot_finds_live_descendants_without_loading_history(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, work_kind: str
) -> None:
    child = await harness.spawn("child")
    child_session = harness.subagent_session(child["id"])
    deep = await harness.spawn("deep", child_session)
    deep_session = harness.subagent_session(deep["id"])
    await harness.settle()
    assert (await harness.coordinator.work_snapshot(harness.parent))[
        "background_work_running"
    ] is False
    if work_kind == "run":
        harness.loop.hold("continued")
        await harness.start_turn(deep_session, "continued")
    elif work_kind == "queued":
        real_queued = harness.manager.list_queued
        monkeypatch.setattr(
            harness.manager,
            "list_queued",
            lambda agent_id, session_id, *, project_id: (
                [SimpleNamespace(admission=RunAdmission())]
                if SessionAddress(project_id, agent_id, session_id) == deep_session
                else real_queued(agent_id, session_id, project_id=project_id)
            ),
        )
    elif work_kind.startswith("wake-"):
        waking = harness.parent if work_kind == "wake-root" else deep_session
        monkeypatch.setattr(
            harness.triggers, "pending_completion_wakes", lambda address: int(address == waking)
        )
    else:
        owner = TerminalOwner(
            deep_session.project_id, deep_session.agent_id, deep_session.session_id
        )
        harness.runtime.terminal_manager = SimpleNamespace(
            busy_addresses=lambda: {deep_session} if work_kind == "pending-terminal" else set(),
            list_terminals=lambda: (
                [SimpleNamespace(finished_at=None, lifecycle_owner=None, attachment=owner)]
                if work_kind == "terminal"
                else []
            ),
        )
    try:
        assert await harness.coordinator.work_snapshot(harness.parent) == {
            "run_active": False,
            "background_work_running": True,
        }
        # An unrelated Project with the same agent/session strings is separate.
        other = SessionAddress("other-project", harness.parent.agent_id, harness.parent.session_id)
        assert (await harness.coordinator.work_snapshot(other))["background_work_running"] is False
    finally:
        harness.runtime.terminal_manager = None
        monkeypatch.undo()


@pytest.mark.parametrize(
    ("pending", "interruption"),
    [(False, None), (True, None), (True, "cancel"), (True, "stop-failure")],
)
async def test_stop_all_drains_terminals_of_the_complete_tree(
    harness: SubAgentHarness,
    commands: CommandHarness,
    terminal_manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending: bool,
    interruption: str | None,
) -> None:
    child = await harness.spawn("child")
    child_session = harness.subagent_session(child["id"])
    deep = await harness.spawn("deep", child_session)
    deep_session = harness.subagent_session(deep["id"])
    await harness.settle()
    manager, factory = terminal_manager
    harness.runtime.terminal_manager = manager
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    adapters: list[FakeTerminalAdapter] = []
    start_process = manager._factory._start_process  # noqa: SLF001
    close_scopes = manager.close_scopes

    async def blocked_start(argv, *args):
        if argv == ["pending"]:
            adapter = FakeTerminalAdapter()
            adapters.append(adapter)
            if len(adapters) == 2:
                entered.set()
            await release.wait()
            return adapter
        return await start_process(argv, *args)

    async def observed_close(owners: list[TerminalOwner]) -> int:
        closing.set()
        return await close_scopes(owners)

    monkeypatch.setattr(manager._factory, "_start_process", blocked_start)
    monkeypatch.setattr(manager, "close_scopes", observed_close)
    command_ids = [
        await _background_command(commands, target, "Serve")
        for target in (harness.parent, deep_session)
    ]
    denied = interruption == "stop-failure"

    def kill_tree(adapter: FakeTerminalAdapter, *, targets: list[object]) -> None:
        if denied and adapter is adapters[0]:
            raise PermissionError("child remains alive")
        adapter.terminate()

    monkeypatch.setattr("core.tools.terminal_backend.kill_process_tree", kill_tree)
    unrelated = TerminalOwner("other-project", harness.parent.agent_id, harness.parent.session_id)
    other = await manager.spawn(
        unrelated, ["unrelated"], cwd=tmp_path, env=None, origin_run_id="other-run"
    )
    launches = [
        asyncio.create_task(
            manager.spawn(
                TerminalOwner(target.project_id, target.agent_id, target.session_id),
                ["pending" if pending else "published"],
                cwd=tmp_path,
                env=None,
                origin_run_id="ended-run",
            )
        )
        for target in (harness.parent, deep_session)
    ]
    stop = None
    try:
        if pending:
            await entered.wait()
        else:
            published = await asyncio.gather(*launches)
            # A descendant-owned Terminal attached to the root is one resource.
            child_owner = TerminalOwner(
                deep_session.project_id, deep_session.agent_id, deep_session.session_id
            )
            parent_owner = TerminalOwner(
                harness.parent.project_id, harness.parent.agent_id, harness.parent.session_id
            )
            manager.detach(published[1].terminal_id, child_owner)
            manager.attach(published[1].terminal_id, parent_owner, origin_run_id="parent-run")
        assert (await harness.coordinator.work_snapshot(harness.parent))["background_work_running"]
        stop = asyncio.create_task(harness.coordinator.stop_tree(harness.parent))
        await closing.wait()
        if interruption == "cancel":
            stop.cancel()
            await asyncio.sleep(0)
            assert not stop.done()
        release.set()
        if interruption == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await stop
        elif interruption == "stop-failure":
            with pytest.raises(TerminalManagerError, match="so they can still be running"):
                await stop
        else:
            assert await stop == 4
        outcomes = await asyncio.gather(*launches, return_exceptions=True)
        for command_id in command_ids:
            assert commands.manager.status(command_id) == "stopped"
        if pending:
            if interruption == "stop-failure":
                assert isinstance(outcomes[0], TerminalManagerError)
                assert adapters[0].alive
                assert not adapters[1].alive
                assert (await harness.coordinator.work_snapshot(harness.parent))[
                    "background_work_running"
                ]
                denied = False
                assert await harness.coordinator.stop_tree(harness.parent) == 1
            else:
                assert all(isinstance(outcome, TerminalClosedError) for outcome in outcomes)
            assert all(not adapter.alive for adapter in adapters)
        assert (await harness.coordinator.work_snapshot(harness.parent)) == {
            "run_active": False,
            "background_work_running": False,
        }
        assert factory.adapters[0].alive
        assert [
            info.terminal_id for info in manager.list_terminals() if info.finished_at is None
        ] == [other.terminal_id]
    finally:
        denied = False
        release.set()
        await asyncio.gather(
            *launches, *([stop] if stop is not None else []), return_exceptions=True
        )
        harness.runtime.terminal_manager = None


async def test_work_snapshot_refuses_unreadable_tree_instead_of_reporting_idle(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = await harness.spawn("child")
    await harness.settle()
    child_session = harness.subagent_session(child["id"])
    original = _store_links._subagent_link_snapshot

    def read_metadata(row: sqlite3.Row) -> SubagentLinkSnapshot:
        if row["session_id"] == child_session.session_id:
            raise DatabaseUnavailableError("injected busy read")
        return original(row)

    monkeypatch.setattr(_store_links, "_subagent_link_snapshot", read_metadata)
    assert await harness.coordinator.subagents(harness.parent) == []
    with pytest.raises(DatabaseUnavailableError):
        await harness.coordinator.work_snapshot(harness.parent)


@pytest.mark.parametrize("withdrawal_fails", [False, True])
async def test_stop_all_keeps_cancellation_and_forwarding_consistent_with_queue_withdrawal(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, withdrawal_fails: bool
) -> None:
    gate = harness.loop.hold("child")
    child = await harness.spawn("child")
    child_session = harness.subagent_session(child["id"])
    [run] = harness.manager.active_runs()

    async def should_not_start(_run: Run) -> None:
        pytest.fail("withdrawn input started")

    queued = await harness.manager.enqueue(
        child_session, should_not_start, admission=RunAdmission(accessor_input_id="input")
    )
    withdrawing, release = asyncio.Event(), asyncio.Event()

    async def remove_input(address: SessionAddress, input_id: str) -> bool:
        assert (address, input_id) == (child_session, "input")
        withdrawing.set()
        await release.wait()
        if withdrawal_fails:
            raise OSError("Queue receipt unavailable")
        return True

    monkeypatch.setattr(harness.manager, "_input_withdrawer", remove_input)
    stop = asyncio.create_task(harness.coordinator.stop_tree(harness.parent))
    try:
        await withdrawing.wait()
        if not withdrawal_fails:
            stop.cancel()
    finally:
        release.set()
        with pytest.raises(OSError if withdrawal_fails else asyncio.CancelledError):
            await stop

    if withdrawal_fails:
        assert run.status is RunStatus.RUNNING and not queued.future.done()
        assert harness.manager.remove_queued(
            child_session.agent_id,
            child_session.session_id,
            queued.item_id,
            project_id=child_session.project_id,
        )
        gate.set()
        notice = await asyncio.wait_for(harness.triggers.wait_for_notice(f"subagent:{run.id}"), 3)
        assert notice.target == harness.parent
    else:
        assert queued.future.cancelled()
        assert run.status is RunStatus.CANCELLED


async def test_stop_all_includes_a_child_whose_admission_is_in_flight(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission_entered, release_admission = asyncio.Event(), asyncio.Event()
    stop_waiting = asyncio.Event()
    activities = harness.coordinator._activities  # noqa: SLF001
    ensure_activity = activities.ensure
    admission_lock = harness.coordinator._admission_lock  # noqa: SLF001
    acquire = admission_lock.acquire

    async def held_activity(address, generation_id, **kwargs):
        admission_entered.set()
        await release_admission.wait()
        return await ensure_activity(address, generation_id, **kwargs)

    async def observed_acquire():
        if admission_lock.locked():
            stop_waiting.set()
        return await acquire()

    monkeypatch.setattr(activities, "ensure", held_activity)
    monkeypatch.setattr(admission_lock, "acquire", observed_acquire)
    harness.loop.hold("child")
    admission = asyncio.create_task(harness.spawn("child"))
    await admission_entered.wait()
    stopping = asyncio.create_task(harness.coordinator.stop_tree(harness.parent))
    blocked = asyncio.create_task(stop_waiting.wait())
    try:
        # Either stop waits for the current admission, or the broken implementation
        # returns before the new child's Run exists. Neither path needs a timer.
        await asyncio.wait([stopping, blocked], return_when=asyncio.FIRST_COMPLETED)
    finally:
        release_admission.set()
        blocked.cancel()
        await asyncio.gather(blocked, return_exceptions=True)
        await admission
        stopped = await stopping

    assert stopped == 1
    assert harness.manager.active_runs() == []
    [(_event_type, started)] = harness.events
    assert harness.manager.get(started["data"]["run_id"]).status is RunStatus.CANCELLED
    assert harness.triggers.to(harness.parent) == []


@pytest.mark.parametrize("action", ["run", "send"])
async def test_a_call_cancelled_once_its_work_began_still_returns_its_result(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    harness.loop.hold("review")
    working = await harness.spawn("review")
    record_event = harness._record_event  # noqa: SLF001
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_event(event_type, payload):
        await record_event(event_type, payload)
        entered.set()
        await release.wait()

    # Only the Tool call emits this event; the original Run's forwarding task
    # also opens activity files and could signal an activity-file gate too early.
    monkeypatch.setattr(harness, "_record_event", held_event)
    arguments: dict[str, Any] = (
        {"description": "Do fix", "content": "fix"}
        if action == "run"
        else {"action": "send", "id": working["id"], "content": "fix"}
    )
    call = asyncio.create_task(harness.call(arguments))
    await entered.wait()
    if action == "send":
        assert (await asyncio.wait_for(harness.coordinator.work_snapshot(harness.parent), 2))[
            "background_work_running"
        ]
    # The calling Run's cancel lands after the work was admitted, before the
    # Tool returns its result, regardless of when background forwarding runs.
    call.cancel()
    release.set()
    result = await call

    # The Parent gets the result, so it never starts the same work again.
    assert result["ok"], result
    assert [turn.content for turn in harness.loop.turns] == ["review", "fix"]
    harness.subagent_session(result["data"]["id"])


async def test_a_subagent_whose_run_cannot_start_leaves_no_session(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.secrets.create(
        name="API",
        kind="token",
        values={"value": "test"},
        actor="user",
        lifetime="session",
        session_id=harness.parent.session_id,
        agents=[harness.parent.agent_id],
    )

    attempted = []

    async def refuse(address: SessionAddress, *_arguments: Any, **_options: Any) -> Run:
        attempted.append(address)
        raise RunAdmissionBlockedError("run manager is shutting down")

    monkeypatch.setattr(harness.manager, "start", refuse)

    result = await harness.call(
        {"description": "Do review", "content": "review", "secrets": ["API"]}
    )

    assert result["ok"] is False
    [child] = attempted
    assert not harness.secrets.usable(child, passed_only=True)
    assert harness.sessions.subagent_children(harness.parent) == []
    assert harness.sessions.list_addresses(agent_id="parent") == [harness.parent]


@pytest.mark.parametrize(
    ("settings", "nested", "code"),
    [
        ({"max_subagent_depth": 1}, True, "subagent_depth_exceeded"),
        ({"max_subagent_depth": 65}, True, "subagent_depth_exceeded"),
        ({"max_active_subagents": 1}, False, "subagent_limit_exceeded"),
        # The working Sub-Agent counts for its Parent's limit, not for its own.
        ({"max_active_subagents": 1}, True, None),
        ({"max_active_subagents_total": 1}, True, "subagent_app_limit_exceeded"),
    ],
    ids=[
        "depth",
        "deep-tree",
        "active-per-session",
        "per-session-ignores-the-parents",
        "active-app-wide",
    ],
)
async def test_limits_refuse_another_subagent(
    harness: SubAgentHarness,
    settings: dict[str, int],
    nested: bool,
    code: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness.storage.settings = settings
    harness.loop.hold("first")
    first = await harness.spawn("first")
    caller = harness.subagent_session(first["id"]) if nested else harness.parent
    if settings.get("max_subagent_depth") == 65:
        # Add ancestors in memory beyond the general lookup's 64-link cap.
        chain = [caller, *(address("parent", f"ancestor-{i}") for i in range(64)), harness.parent]
        parents = dict(pairwise(chain))
        monkeypatch.setattr(
            harness.sessions,
            "subagent_parents",
            lambda targets: {child: parents[child] for child in targets if child in parents},
        )
        assert not harness.coordinator.subagent_tool_usable(caller)

    with monkeypatch.context() as patch:
        # A display metadata failure must neither free a slot nor block work
        # that still fits. The projected Parent addresses remain readable.
        snapshot = _store_links._subagent_link_snapshot

        def unavailable_child(row: sqlite3.Row) -> SubagentLinkSnapshot:
            if row["session_id"] == first["session_id"]:
                raise DatabaseUnavailableError("unavailable metadata")
            return snapshot(row)

        patch.setattr(_store_links, "_subagent_link_snapshot", unavailable_child)
        result = await harness.call({"description": "Do second", "content": "second"}, caller)

    if code is None:
        assert result["ok"] is True
        assert [turn.content for turn in harness.loop.turns] == ["first", "second"]
        return
    assert result["error"]["code"] == code
    assert "{" not in result["error"]["message"]
    assert [turn.content for turn in harness.loop.turns] == ["first"]
    if code == "subagent_limit_exceeded":
        # The refusal names the stop only while the Agent can call background_tasks.
        without_tasks = await harness.call(
            {"description": "Do second", "content": "second"}, caller, allowed_tools=["subagent"]
        )
        assert "background_tasks" in result["error"]["message"]
        assert without_tasks["error"]["code"] == code
        assert "background_tasks" not in without_tasks["error"]["message"]


async def test_send_counts_against_the_limit_only_when_it_starts_an_idle_subagent(
    harness: SubAgentHarness,
) -> None:
    harness.storage.settings = {"max_active_subagents": 1}
    idle = await harness.spawn("idle")
    await harness.settle()
    gate = harness.loop.hold("busy")
    busy = await harness.spawn("busy")

    refused = await harness.call(
        {"action": "send", "id": idle["id"], "content": "more", "model": "acme/other"}
    )
    steered = await harness.call({"action": "send", "id": busy["id"], "content": "also"})

    assert refused["error"]["code"] == "subagent_limit_exceeded"
    stored = await harness.resolver.session_overrides_async(harness.subagent_session(idle["id"]))
    assert stored.model != "acme/other"
    assert steered["data"]["status"] == "steered"
    gate.set()
    await harness.settle()
    started = await harness.call({"action": "send", "id": idle["id"], "content": "more"})
    assert started["data"]["status"] == "started"


async def test_parallel_starts_respect_the_active_limit_with_a_stale_count(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.storage.settings = {"max_active_subagents": 1}
    harness.loop.hold("first")
    harness.loop.hold("second")
    first_started = asyncio.Event()
    tree_reads = 0
    check_limit = harness.coordinator._limit_refusal  # noqa: SLF001

    async def stale_second_tree_read(*arguments: Any, **options: Any) -> Any:
        # The second start counts, then resumes only after the first start finished.
        nonlocal tree_reads
        result = await check_limit(*arguments, **options)
        tree_reads += 1
        if tree_reads == 2:
            await first_started.wait()
        return result

    monkeypatch.setattr(harness.coordinator, "_limit_refusal", stale_second_tree_read)
    first = asyncio.create_task(harness.call({"description": "Do first", "content": "first"}))
    second = asyncio.create_task(harness.call({"description": "Do second", "content": "second"}))
    await asyncio.wait({first, second}, return_when=asyncio.FIRST_COMPLETED)
    first_started.set()
    results = [await first, await second]

    assert sorted(bool(result["ok"]) for result in results) == [False, True]
    [refused] = [result for result in results if not result["ok"]]
    assert refused["error"]["code"] == "subagent_limit_exceeded"
    assert len(harness.loop.turns) == 1


@pytest.mark.parametrize("stop_all", [False, True])
async def test_user_input_keeps_the_complete_subagent_tree_controllable(
    harness: SubAgentHarness, commands: CommandHarness, stop_all: bool
) -> None:
    data = await harness.spawn("review")
    child = harness.subagent_session(data["id"])
    deep = await harness.spawn("deep", child)
    await harness.settle()
    serve = await _background_command(commands, child, "Serve")
    tests = await _background_command(commands, harness.subagent_session(deep["id"]), "Test")
    harness.loop.hold("user work")
    user_run = await harness.start_turn(child, "user work", kind=RunKind.USER)
    await harness.loop.turns[-1].input_persisted.wait()
    assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "user"

    listed = (await harness.background_tasks({"action": "list"}))["data"]["tasks"]
    assert {row["id"] for row in listed} == {data["id"], deep["id"], serve, tests}
    assert next(row for row in listed if row["id"] == data["id"])["reply_to"] == "user"
    for task_id in (data["id"], deep["id"], serve, tests):
        assert (await harness.background_tasks({"action": "status", "id": task_id}))["ok"]
    sent = await harness.call({"action": "send", "id": data["id"], "content": "continue"})
    assert sent["ok"], sent
    if stop_all:
        await harness.coordinator.stop_tree(harness.parent)
    else:
        stopped = await harness.background_tasks({"action": "stop", "id": data["id"]})
        assert stopped["ok"] and stopped["data"]["status"] == "stopped"
    assert user_run.cancel_requested
    assert not harness.manager.list_queued(
        child.agent_id, child.session_id, project_id=child.project_id
    )
    for command_id in (serve, tests):
        assert (await commands.finish(command_id)).stop_reason == "scope"


async def test_message_parent_reaches_the_parent_while_the_subagent_works(
    harness: SubAgentHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness.loop.hold("review")
    data = await harness.spawn("review")
    child = harness.subagent_session(data["id"])
    await harness.loop.turns[0].input_persisted.wait()

    await harness.sessions.get(child).append_many_async([], subagent_reply_target="user")
    message = "  Which branch?\n    main?  "
    result = await harness.message_parent(message, child)
    assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "parent"

    assert result["ok"], result
    [notice] = harness.triggers.to(harness.parent)
    assert notice.wake is True
    assert f"### Message from Sub-Agent {data['id']} — Do review" in notice.body
    assert message in notice.body
    assert notice.subagent_message is not None and notice.subagent_message.content == message
    assert result["data"]["status"] == "queued"
    assert result["data"]["delivery_id"] == notice.notice_id
    assert notice.notice_id in notice.body
    await harness.coordinator.drain_activity()
    listed = await harness.background_tasks({"action": "list"})
    log = Path(listed["data"]["tasks"][0]["activity_file"]).read_text(encoding="utf-8")
    assert log.count(notice.notice_id) == 2  # Pending, then confirmed persistence.
    assert "Pending:" in log
    assert "Delivered: stored in the Parent Session." in log

    assert not (await harness.message_parent("   ", child))["ok"]
    assert (await harness.message_parent("?", child))["ok"]

    await harness.sessions.get(child).append_many_async([], subagent_reply_target="user")

    async def unavailable(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("test-owned reply-target write failed")

    with monkeypatch.context() as patch:
        patch.setattr(ChatSession, "append_many_async", unavailable)
        accepted = await harness.message_parent("Queued despite the write failure", child)
    queued = harness.triggers.to(harness.parent)
    assert accepted["ok"] and accepted["data"]["status"] == "queued"
    assert len(queued) == 3 and accepted["data"]["delivery_id"] == queued[-1].notice_id
    assert "resend" in accepted["data"]["note"] and "could not confirm" in accepted["data"]["note"]
    assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "user"

    outside = await harness.message_parent("hello", address("parent", harness.parent.session_id))
    assert outside["error"]["message"] == MESSAGE_PARENT_NOT_SUBAGENT_MESSAGE

    # A closed delivery coordinator refuses before keeping the message.
    def reject(*_args: Any, **_kwargs: Any) -> asyncio.Future[None]:
        refused: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        refused.cancel()
        return refused

    monkeypatch.setattr(harness.triggers, "submit_completion", reject)
    await harness.sessions.get(child).append_many_async([], subagent_reply_target="user")
    refused = await harness.message_parent("More context", child)
    assert not refused["ok"]
    assert refused["error"]["code"] == "delivery_unavailable"
    assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "user"
    assert len(harness.triggers.to(harness.parent)) == 3


@pytest.mark.parametrize("resume_parent", [False, True])
async def test_user_reply_notice_stops_if_parent_replies_resumed(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, resume_parent: bool
) -> None:
    harness.loop.hold("review")
    data = await harness.spawn("review")
    child = harness.subagent_session(data["id"])
    session = harness.sessions.get(child)
    await harness.loop.turns[0].input_persisted.wait()
    entered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    run_async = harness.sessions.run_async

    failed_parent = failed_target = False

    async def fail_each_read_once(check, *args, **kwargs):
        nonlocal failed_parent, failed_target
        if check == harness.sessions.exists and not failed_parent:
            failed_parent = True
            raise PermissionError("Parent unavailable")
        if check is forwarding_module.read_link and failed_parent and not failed_target:
            failed_target = True
            raise PermissionError("Reply target unavailable")
        return await run_async(check, *args, **kwargs)

    async def pause_retry(_attempt: int) -> None:
        if failed_target:
            entered.set_result(None)
            await release.wait()

    async with harness.sessions.write_lock(child):
        await session.append_many_async([], subagent_reply_target="user")
    monkeypatch.setattr(harness.sessions, "run_async", fail_each_read_once)
    monkeypatch.setattr(forwarding_module, "sleep_for_retry", pause_retry)
    notice = asyncio.create_task(
        harness.coordinator._forwarding._notify_user_reply(  # noqa: SLF001
            child, "user-input", session.generation_id
        )
    )
    try:
        await asyncio.wait((entered, notice), return_when=asyncio.FIRST_COMPLETED)
        assert entered.done(), "notice stopped before retrying the reply target"
        assert not harness.sessions.write_lock(child).locked()
        if resume_parent:
            result = await harness.message_parent("Resolved the issue", child)
            assert result["ok"]
    finally:
        release.set()
        await notice

    notices = [notice.notice_id for notice in harness.triggers.notices]
    if resume_parent:
        assert harness.sessions.metadata_value(child, SUBAGENT_REPLY_TARGET_META_KEY) == "parent"
        assert notices == [result["data"]["delivery_id"]]
    else:
        assert notices == ["subagent-user-reply:user-input"]


@pytest.mark.parametrize("move", ["none", "child", "parent", "both", "child-agent", "parent-agent"])
async def test_activity_file_follows_every_turn_of_a_subagent(
    harness: SubAgentHarness,
    move: str,
) -> None:
    data = await harness.spawn("review")
    await harness.settle()
    listed = await harness.background_tasks({"action": "list"})
    path = listed["data"]["tasks"][0]["activity_file"]
    assert path in data["activity_note"]
    child = harness.subagent_session(data["id"])
    parent = harness.parent
    if move in ("child", "child-agent", "both"):
        await harness.sessions.move(
            child,
            SessionAddress(
                None, "worker" if move == "child-agent" else child.agent_id, "moved-child"
            ),
        )
    if move in ("parent", "parent-agent", "both"):
        parent = SessionAddress(
            None, "worker" if move == "parent-agent" else parent.agent_id, "moved-parent"
        )
        await harness.sessions.move(harness.parent, parent)
    moved = await harness.background_tasks({"action": "list"}, parent)
    assert moved["data"]["tasks"][0].get("activity_file") == path

    sent = await harness.call({"action": "send", "id": data["id"], "content": "again"}, parent)
    assert sent["ok"], sent
    await harness.settle()
    text = Path(path).read_text(encoding="utf-8")
    assert len(harness.loop.turns) == 2
    for turn in harness.loop.turns:
        assert turn.run is not None and turn.run.id in text
    files = [file for file in harness.storage.temporary_files.root.rglob("*") if file.is_file()]
    assert len(files) == 1
    files[0].unlink()
    after_cleanup = await harness.background_tasks({"action": "list"}, parent)
    assert not after_cleanup["data"]["tasks"][0].get("activity_file")
