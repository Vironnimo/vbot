"""Temporary Agents: immutable configuration, bindings, protected Chat and execution groups."""

import asyncio
import sqlite3
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from core.agents import AgentPlacement, AgentStore, TemporaryAgentConfig, TemporaryAgentRegistry
from core.agents.temporary_execution import TemporaryExecutionGroups, TemporaryRunInput
from core.chat import ChatError, ChatMessage, ChatSessionError
from core.chat._run_permissions import session_permissions
from core.permissions import (
    BoundaryContext,
    PermissionBoundary,
    PermissionCeiling,
    normalize_permission_rules,
    resolve_permission_profile,
)
from core.runs import (
    ChatRunManager,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutionOwner,
    RunNotFoundError,
)
from core.sessions import ChatSessionManager, SessionAddress, TemporarySessionBinding
from core.storage import TemporaryFileManager
from core.tools.availability import ToolAccess
from tests.core.chat.chat_loop_compaction_test_support import seed_tail
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubModels,
    StubProject,
    StubProjects,
    StubRuntime,
    StubSkill,
    StubSkills,
    StubStorage,
    build_chat_loop,
)


@pytest.fixture
def sessions(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    yield manager
    manager.close()


def _config(cwd: Path, /, **overrides: Any) -> TemporaryAgentConfig:
    fields: dict[str, Any] = {
        "model": "provider/model",
        "cwd": cwd,
        "tool_access": ToolAccess(mode="selected", allowed=()),
        "allowed_skills": [],
        "tools": {},
        "name": "Participant",
        **overrides,
    }
    return TemporaryAgentConfig(**fields)


def group_config(tmp_path: Path) -> TemporaryAgentConfig:
    return _config(tmp_path, model="fixture/model", name="Peer")


def install_temporary_fixture_extension(runtime, tmp_path, owner_name):
    from core.extensions import ExtensionAPI, ExtensionRecord, ExtensionRegistry
    from core.extensions.extensions import ExtensionDeclarations
    from core.tools import tool_success

    declarations = ExtensionDeclarations()
    api = ExtensionAPI(owner_name, declarations, config={}, logger=None)
    api.register_session_tool(
        "fixture_private",
        "fixture",
        {"type": "object", "properties": {}, "required": []},
        lambda *_: tool_success({"fixture": True}),
    )
    api.register_session_prompt_block(
        "fixture-orientation", render=lambda _binding: "swarm-orientation"
    )
    runtime.extensions = ExtensionRegistry()
    runtime.extensions._records.append(
        ExtensionRecord(
            owner_name,
            tmp_path,
            tmp_path / "extension.py",
            "loaded",
            declarations=declarations,
        )
    )
    runtime.extensions.apply_tools(runtime.tools)


def _participant_runtime(tmp_path: Path, content: str, **runtime_options: Any) -> StubRuntime:
    """A Chat runtime whose temporary Agents resolve through a ``swarm`` Extension."""
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="ordinary", model="openai/gpt-5.2"),
        adapter=StubAdapter([{"content": content}]),
        **runtime_options,
    )
    install_temporary_fixture_extension(runtime, tmp_path, "swarm")
    runtime.agent_resolver.temporary_agents = TemporaryAgentRegistry(runtime.chat_sessions)
    return runtime


def _bind_participant(
    runtime: StubRuntime, tmp_path: Path, *, project_id: str | None = None, **config: Any
) -> Any:
    registry = runtime.agent_resolver.temporary_agents
    assert registry is not None
    return registry.create(
        owner_name="swarm",
        group_id="group",
        participant_id="participant",
        project_id=project_id,
        config=_config(tmp_path, model="openai/gpt-5.2", **config),
    )


@pytest.mark.usefixtures("current_format_data_directory")
def test_temporary_agent_create_is_idempotent_without_identity_files(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    registry = TemporaryAgentRegistry(sessions)
    config = _config(
        tmp_path,
        allowed_skills=["*"],
        fallback_models=["provider/fallback"],
        instructions="shared",
        prompt_blocks=["core:agent_body", "core:skills"],
    )

    first = registry.create(
        owner_name="extension", group_id="group", participant_id="participant", config=config
    )
    second = registry.create(
        owner_name="extension", group_id="group", participant_id="participant", config=config
    )

    assert second == first
    assert "model_override" not in first.config
    assert "thinking_effort_override" not in first.config
    with pytest.raises(ValueError):
        _config(tmp_path, model="")
    with pytest.raises(ValueError):
        _config(tmp_path, model_override="provider/other")
    agent = registry.resolve(first.address, generation_id=first.generation_id)
    assert agent is not None
    assert agent.workspace == ""
    assert agent.fallback_models == ["provider/fallback"]
    assert agent.prompt_blocks == ["core:agent_body", "core:skills"]
    assert not (tmp_path / "agents").exists()
    sessions.close()

    reopened_sessions = ChatSessionManager(tmp_path, maintain_search=False)
    reopened = TemporaryAgentRegistry(reopened_sessions)
    restored = reopened.create(
        owner_name="extension", group_id="group", participant_id="participant", config=config
    )
    assert restored == first
    restored_agent = reopened.resolve(restored.address, generation_id=restored.generation_id)
    assert restored_agent is not None
    assert restored_agent.prompt_blocks == agent.prompt_blocks
    with pytest.raises(ChatSessionError):
        reopened.create(
            owner_name="extension",
            group_id="group",
            participant_id="participant",
            config=_config(tmp_path, model="provider/other", allowed_skills=["*"]),
        )
    reopened_sessions.close()


@pytest.mark.usefixtures("current_format_data_directory")
def test_temporary_agent_creation_is_race_safe_and_canonicalizes_config(tmp_path: Path) -> None:
    first_sessions = ChatSessionManager(tmp_path, maintain_search=False)
    second_sessions = ChatSessionManager(tmp_path, maintain_search=False)
    config = _config(
        tmp_path, allowed_skills=["shared"], tools={"nested": {"first": 1, "second": 2}}
    )
    captures = threading.Barrier(2)

    def capture(_tools: dict[str, Any]) -> dict[str, str | int]:
        index = captures.wait(timeout=5)
        return {"target": f"2026-01-01T00:00:00.00000{index}Z"}

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            bindings = list(
                pool.map(
                    lambda sessions: TemporaryAgentRegistry(
                        sessions, capture_delegation_bindings=capture
                    ).create(
                        owner_name="extension",
                        group_id="group",
                        participant_id="participant",
                        config=config,
                    ),
                    (first_sessions, second_sessions),
                )
            )
        assert bindings[0] == bindings[1]
        assert bindings[0].config["delegation_bindings"]["target"] in {
            "2026-01-01T00:00:00.000000Z",
            "2026-01-01T00:00:00.000001Z",
        }
        assert (
            first_sessions.temporary_binding_by_participant(
                owner_name="extension", group_id="group", participant_id="participant"
            )
            == bindings[0]
        )
    finally:
        second_sessions.close()
        first_sessions.close()


@pytest.mark.parametrize("future", [False, True])
def test_temporary_explicit_identity_grants_keep_their_first_incarnation(
    tmp_path: Path, sessions: ChatSessionManager, future: bool
) -> None:
    identities = AgentStore(tmp_path, sessions=sessions)
    if not future:
        identities.create("target", placement=AgentPlacement("helper"))
    registry = TemporaryAgentRegistry(
        sessions, capture_delegation_bindings=identities.capture_delegation_bindings
    )
    targets = ["target"] if future else ["*", "target"]
    config = _config(tmp_path, tools={"subagent": {"allowed_agents": targets}})

    def create(participant: str = "peer") -> Any:
        return registry.create(
            owner_name="extension", group_id="group", participant_id=participant, config=config
        )

    first = create()
    if future:
        identities.create("target")
    proof = first.config["delegation_bindings"]["target"]
    assert identities.delegation_target_allowed("target", proof)
    with identities.archive_files("target", tmp_path / "archive" / "old-target"):
        pass
    identities.create("target")
    assert not identities.delegation_target_allowed("target", proof)
    assert create() == first
    resolved = TemporaryAgentRegistry(sessions).resolve(
        first.address, generation_id=first.generation_id
    )
    assert resolved is not None and resolved.delegation_bindings == {"target": proof}
    assert identities.delegation_target_allowed(
        "target", create("new-peer").config["delegation_bindings"]["target"]
    )

    legacy = TemporaryAgentRegistry(sessions).create(
        owner_name="extension", group_id="group", participant_id="legacy", config=config
    )
    assert create("legacy") == legacy
    assert "delegation_bindings" not in legacy.config


@pytest.mark.parametrize(
    ("tools", "project_id"),
    [
        ({}, None),
        ({"subagent": {"allowed_agents": []}}, None),
        ({"subagent": {"allowed_agents": ["*"]}}, None),
        ({"subagent": {"allowed_agents": ["target@project"]}}, None),
        ({"subagent": {"allowed_agents": ["target"]}}, "project"),
    ],
)
def test_temporary_nonidentity_grants_add_no_incarnation_restriction(
    tmp_path: Path, sessions: ChatSessionManager, tools: dict[str, Any], project_id: str | None
) -> None:
    identities = AgentStore(tmp_path, sessions=sessions)
    registry = TemporaryAgentRegistry(
        sessions, capture_delegation_bindings=identities.capture_delegation_bindings
    )
    binding = registry.create(
        owner_name="extension",
        group_id="group",
        participant_id="peer",
        config=_config(tmp_path, tools=tools),
        project_id=project_id,
    )
    assert binding.config["tools"] == tools
    assert "delegation_bindings" not in binding.config
    assert not (tmp_path / "agents" / "retirements.json").exists()


@pytest.mark.parametrize("project_memory_enabled", [False, True])
def test_temporary_agent_config_is_an_immutable_snapshot(
    tmp_path: Path, sessions: ChatSessionManager, project_memory_enabled: bool
) -> None:
    tools = {"nested": {"allowed": ["first"]}}
    config = _config(
        tmp_path,
        allowed_skills=["shared"],
        tools=tools,
        project_memory_enabled=project_memory_enabled,
    )
    tools["nested"]["allowed"].append("later")
    assert config.tools == {"nested": {"allowed": ["first"]}}
    assert tools == {"nested": {"allowed": ["first", "later"]}}

    registry = TemporaryAgentRegistry(sessions)
    binding = registry.create(
        owner_name="extension",
        group_id="group",
        participant_id="participant",
        config=config,
        project_id="snapshot-project",
    )
    config.tools["nested"]["allowed"].append("later")
    assert binding.config == {**binding.config, "tools": {"nested": {"allowed": ["first"]}}}
    agent = registry.resolve(binding.address, generation_id=binding.generation_id)
    assert agent is not None and agent.project_memory_enabled is project_memory_enabled
    assert ("project_memory_enabled" not in binding.config) is project_memory_enabled


def test_temporary_agent_compaction_policy_round_trips_and_absence_inherits(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    registry = TemporaryAgentRegistry(sessions)
    policy = {
        "enabled": False,
        "trigger": {"type": "context_ratio", "threshold": 1},
        "strategy": {"type": "summary_tail", "tail_tokens": 9_000},
    }
    normalized = {
        "enabled": False,
        "trigger": {"type": "context_ratio", "threshold": 1.0},
        "strategy": {"type": "summary_tail", "tail_tokens": 9_000, "summary_model": None},
    }

    def create(participant_id: str, policy: dict[str, Any] | None) -> Any:
        return registry.create(
            owner_name="extension",
            group_id="group",
            participant_id=participant_id,
            config=_config(tmp_path, compaction_policy=policy),
        )

    assert _config(tmp_path, compaction_policy=policy).compaction_policy == normalized
    overriding = create("custom", policy)
    assert overriding.config["compaction_policy"] == normalized
    agent = registry.resolve(overriding.address, generation_id=overriding.generation_id)
    assert agent is not None and agent.compaction_policy == normalized

    # Inheriting participants store no key, exactly like bindings written before the
    # optional key existed, so those resolve as inheriting and still reconcile.
    inheriting = create("inherit", None)
    assert "compaction_policy" not in inheriting.config
    agent = registry.resolve(inheriting.address, generation_id=inheriting.generation_id)
    assert agent is not None and agent.compaction_policy is None
    assert create("inherit", None) == inheriting
    with pytest.raises(ChatSessionError):
        create("inherit", policy)


def test_temporary_agent_without_its_own_effort_uses_the_live_shared_default(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    shared = {"thinking_effort": "medium"}
    registry = TemporaryAgentRegistry(
        sessions, default_thinking_effort=lambda: shared["thinking_effort"]
    )

    def resolve(participant_id: str, effort: str | None) -> Any:
        binding = registry.create(
            owner_name="extension",
            group_id="group",
            participant_id=participant_id,
            config=_config(tmp_path, thinking_effort=effort),
        )
        return registry.resolve(binding.address, generation_id=binding.generation_id)

    own = resolve("own", "low")
    inheriting = resolve("inherit", None)
    # A binding written before the Provider default was retired stores "".
    legacy = resolve("legacy", "")
    assert own is not None and own.thinking_effort == "low"
    assert inheriting is not None and inheriting.thinking_effort == "medium"
    assert legacy is not None and legacy.thinking_effort == "medium"
    shared["thinking_effort"] = "high"
    assert resolve("inherit", None).thinking_effort == "high"


def test_temporary_agent_permission_rules_and_ceiling_round_trip(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    registry = TemporaryAgentRegistry(sessions)
    ceiling = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    ).to_ceiling_dict(source="extension")
    rules = {"read": "work_area", "deny": ["read({workdir}/secrets/**)"]}

    restricted = registry.create(
        owner_name="extension",
        group_id="group",
        participant_id="restricted",
        config=_config(tmp_path, permission_rules=rules, permission_ceiling=ceiling),
    )
    agent = registry.resolve(restricted.address, generation_id=restricted.generation_id)

    assert restricted.config["permission_rules"] == {
        "read": "work_area",
        "deny": ["Read({workdir}/secrets/**)"],
    }
    assert agent is not None
    assert agent.permission_rules == normalize_permission_rules(rules)
    assert agent.permission_ceiling == PermissionCeiling.from_ceiling_dict(ceiling)

    # Full access stores neither key.
    open_binding = registry.create(
        owner_name="extension", group_id="group", participant_id="open", config=_config(tmp_path)
    )
    assert {"permission_rules", "permission_ceiling"}.isdisjoint(open_binding.config)
    agent = registry.resolve(open_binding.address, generation_id=open_binding.generation_id)
    assert agent is not None
    assert (agent.permission_rules, agent.permission_ceiling) == (None, None)


def test_named_participant_permissions_apply_live_and_delegate_the_group_limit(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    profiles = {"Review": {"deny": ["Edit({project}/protected)"]}}
    default = normalize_permission_rules({"write": "scratch"})
    registry = TemporaryAgentRegistry(
        sessions,
        profile_rules=lambda name: resolve_permission_profile(name, profiles),
        default_rules=lambda: default,
    )
    project = tmp_path / "repo"

    def boundary(binding: TemporarySessionBinding) -> PermissionBoundary:
        agent = registry.resolve(binding.address, generation_id=binding.generation_id)
        assert agent is not None
        return session_permissions(
            agent, data_dir=tmp_path / "data", project_root=project, ceiling=None
        ).boundary(tmp_path / "data", owner=None)

    for name in (None, "full_access"):
        binding = registry.create(
            owner_name="extension",
            group_id="group",
            participant_id=name or "inherited",
            config=_config(
                tmp_path,
                permission_profile=name,
                inherit_permission_defaults=name is None,
                permission_ceiling_profile="Review",
            ),
        )

        effective = boundary(binding)
        assert bool(effective.check_path(project / "ordinary", "write")) == (name is None)
        assert effective.check_path(project / "protected", "write") is not None
        inherited = effective.ceiling(source="parent")
        assert inherited is not None
        assert any(layer.source == "extension" for layer in inherited.layers)
    profiles["Review"] = {"deny": ["Read({project}/other)"]}
    assert boundary(binding).check_path(project / "other", "read") is not None
    assert boundary(binding).check_path(project / "protected", "write") is None
    del profiles["Review"]
    with pytest.raises(ValueError):
        boundary(binding)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"compaction_policy": "summary_tail"}, "compaction_policy"),
        ({"cwd": Path("relative")}, "cwd must be absolute"),
        ({"permission_rules": {"write": "nowhere"}}, "permission_rules.write"),
        ({"permission_ceiling": {"layers": "all"}}, "layers"),
        ({"project_memory_enabled": "yes"}, "project_memory_enabled"),
    ],
    ids=[
        "invalid-compaction-policy",
        "relative-cwd",
        "invalid-permission-rules",
        "invalid-permission-ceiling",
        "invalid-project-memory",
    ],
)
def test_temporary_agent_config_rejects_an_invalid_snapshot(
    tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _config(tmp_path, **overrides)


@pytest.mark.asyncio
@pytest.mark.parametrize("project_id", [None, "selected"])
async def test_temporary_session_runs_only_through_protected_chat_path(
    tmp_path: Path, project_id: str | None
) -> None:
    runtime = _participant_runtime(
        tmp_path,
        "participant result",
        projects=StubProjects({"selected": StubProject("selected", str(tmp_path), [])}),
    )
    binding = _bind_participant(
        runtime, tmp_path, project_id=project_id, instructions="Work only on the shared goal."
    )
    loop = build_chat_loop(runtime)
    try:
        with pytest.raises(ChatError, match="managed by an Extension"):
            await loop.start_run(
                binding.address.agent_id,
                "bypass",
                session_id=binding.address.session_id,
                project_id=project_id,
            )
        run = await loop.start_temporary_run(binding, "shared goal")
        result = await run.wait()
        assert result.content == "participant result"
        messages = runtime.chat_sessions.get(binding.address).load()
        assert [message.content for message in messages if message.role == "user"] == [
            "shared goal"
        ]
        assert run.working_project_id == project_id
        assert runtime.skills_for_calls[-1] == (project_id, None)
        assert [
            context.project_id
            for context in runtime.system_prompts.render_working_project_context_calls
        ] == ([project_id] if project_id is not None else [])
        assert runtime.system_prompts.render_soul_calls == 0
        assert runtime.system_prompts.render_memory_files_calls == (1 if project_id else 0)
    finally:
        runtime.chat_sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "threshold"),
    [
        (None, 0.8),
        (
            {
                "enabled": True,
                "trigger": {"type": "context_ratio", "threshold": 0.5},
                "strategy": {"type": "summary_tail", "tail_tokens": 15_000},
            },
            0.5,
        ),
    ],
)
async def test_temporary_compaction_policy_is_the_participant_agent_policy(
    tmp_path: Path, policy: dict[str, Any] | None, threshold: float
) -> None:
    """Automatic Compaction uses the admitted Policy; without one it inherits global."""
    runtime = _participant_runtime(
        tmp_path,
        "participant result",
        storage=StubStorage({"auto": True, "threshold": 0.8, "tail_tokens": 15_000}),
        models=StubModels({("openai", "gpt-5.2"): 1_000_000}),
    )
    binding = _bind_participant(runtime, tmp_path, compaction_policy=policy)
    service = StubCompactionService(should_auto=False)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    try:
        await (await loop.start_temporary_run(binding, "shared goal")).wait()
        assert service.should_auto_calls
        assert {call[2] for call in service.should_auto_calls} == {threshold}
    finally:
        runtime.chat_sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated_child", [False, True], ids=["participant", "delegated-child"])
async def test_manual_compaction_of_a_temporary_session_keeps_its_admitted_configuration(
    tmp_path: Path, delegated_child: bool
) -> None:
    """``/compact`` on a temporary Agent's Session compacts the request its Runs send.

    Only the owner-managed Session itself has the Extension's Session Tools and
    prompt blocks; a child Session the Agent delegated to itself has no binding.
    """
    runtime = _participant_runtime(tmp_path, "participant result")
    binding = _bind_participant(runtime, tmp_path)
    loop = build_chat_loop(runtime)
    try:
        if delegated_child:
            session = runtime.chat_sessions.create(binding.address.agent_id, session_id="child")
        else:
            await (await loop.start_temporary_run(binding, "shared goal")).wait()
            session = runtime.chat_sessions.get(binding.address)
        checkpoint = seed_tail(session)
        service = StubCompactionService(should_auto=False, checkpoint=checkpoint)
        loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

        run = await loop.start_compaction_run(
            session.address.agent_id,
            session.address.session_id,
            project_id=session.address.project_id,
        )
        await run.wait()

        assert run.status == "completed"
        assert not run.contributes_to_agent_activity
        # The temporary Agent has no Identity or Team record to resolve.
        assert runtime.agent_resolver.calls == []
        [call] = service.compact_calls
        tools = {tool["name"] for tool in call["active_tools"]}
        assert ("fixture_private" in tools) is not delegated_child
        assert ("swarm-orientation" in str(call["request_messages"][0])) is not delegated_child
        messages = runtime.chat_sessions.get(session.address).load()
        assert "compaction_checkpoint" in [message.role for message in messages]
    finally:
        runtime.chat_sessions.close()


@pytest.mark.asyncio
async def test_temporary_self_delegation_uses_parent_configuration_without_private_grants(
    tmp_path: Path,
) -> None:
    """A self-delegated child is a normal child Session under its parent's temporary config."""
    from core.subagents import SUBAGENT_SESSION_STARTED_EVENT, SubAgentCoordinator
    from core.tools import tool_success
    from core.tools.tools import ToolContext

    runtime = _participant_runtime(tmp_path, "child result")
    runtime.tools.register(
        "ordinary_tool",
        "Ordinary tool.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda *_args: tool_success({"ordinary": True}),
    )
    binding = _bind_participant(
        runtime,
        tmp_path,
        tool_access=ToolAccess(mode="selected", allowed=("ordinary_tool",)),
        allowed_skills=["private-skill"],
        instructions="temporary instructions",
    )
    runtime.skills = StubSkills([StubSkill("private-skill", "private", tmp_path / "skill.md")])
    runtime_any = cast(Any, runtime)
    runtime_any.storage.temporary_files = TemporaryFileManager(tmp_path)
    runtime_any.storage.load_subagent_settings = lambda: {}
    loop = build_chat_loop(runtime)
    runtime_any.chat_loop = loop
    owner = RunExecutionOwner("swarm", "group", "participant", binding.generation_id, "epoch")

    class TriggerService:
        def submit_completion(self, *_args, **_kwargs):
            delivered = asyncio.get_running_loop().create_future()
            delivered.set_result(None)
            return delivered

    events: list[tuple[str, dict[str, Any]]] = []

    def record_event(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    coordinator = SubAgentCoordinator(runtime_any, TriggerService())
    try:
        result = await coordinator.spawn(
            ToolContext(
                agent_id=binding.address.agent_id,
                session_id=binding.address.session_id,
                run_id="parent-run",
                tool_call_id="call",
                tool_name="subagent",
                tool_call_index=0,
                workspace=tmp_path,
                vbot_root=tmp_path,
                data_root=tmp_path,
                execution_owner=owner,
                emit_hook=record_event,
                permissions=PermissionBoundary.UNRESTRICTED,
            ),
            {
                "action": "run",
                "description": "Delegate to yourself",
                "content": "delegate to yourself",
                "model": "openai/gpt-override",
                "thinking_effort": "low",
            },
        )

        assert result["ok"] is True
        child_id = result["data"]["session_id"]
        assert child_id != binding.address.session_id
        child_address = SessionAddress(None, binding.address.agent_id, child_id)
        assert runtime.chat_sessions.exists(child_address)
        # The child runs in the background; wait for the Run the started event names.
        [started] = [
            payload["data"]
            for event_type, payload in events
            if event_type == SUBAGENT_SESSION_STARTED_EVENT
        ]
        child_run = runtime.chat_runs.get(started["run_id"])
        await child_run.wait()
        run_result = runtime.chat_sessions.get(child_address).load_run_result(
            work_id=result["data"]["id"]
        )
        assert run_result is not None
        assert run_result.summary.run_id == child_run.id
        assert child_run.execution_owner == owner
        assert child_run.agent_id == binding.address.agent_id
        assert child_run.session_id == child_id
        assert runtime.chat_sessions.temporary_binding(child_address) is None

        # The requested Model and effort are the child Session's own overrides.
        request = runtime.adapter.requests[0]
        assert (request["model_id"], request["kwargs"]["thinking_effort"]) == (
            "gpt-override",
            "low",
        )
        assert runtime.agent_resolver.session_overrides(child_address).as_dict() == {
            "model": "openai/gpt-override",
            "thinking_effort": "low",
        }
        assert runtime.agent_resolver.session_overrides(binding.address).is_empty
        assert {tool["name"] for tool in request["kwargs"]["tools"]} == {"ordinary_tool"}
        assert "fixture_private" not in str(request["kwargs"]["tools"])
        assert "swarm-orientation" not in str(request["messages"])
        assert runtime.skills_for_calls == [(None, None)]
        assert runtime.system_prompts.render_soul_calls == 0
        assert runtime.system_prompts.render_memory_files_calls == 0
    finally:
        await coordinator.drain_activity()
        runtime.chat_sessions.close()


@pytest.mark.asyncio
async def test_temporary_group_rejects_stale_registration_and_epoch(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    registry = TemporaryAgentRegistry(sessions)
    binding = registry.create(
        owner_name="extension",
        group_id="group",
        participant_id="participant",
        config=_config(tmp_path),
    )

    class Identity:
        name = "extension"
        epoch = "registration"

    current = {"value": True}
    groups = TemporaryExecutionGroups(
        registry,
        object(),
        lambda _identity: current["value"],
        Identity(),
        run_manager=ChatRunManager(),
    )
    handle = await groups.open_group("group")
    owner = RunExecutionOwner(
        "extension", "group", "participant", binding.generation_id, handle.epoch
    )
    groups.validate(binding.address, RunAdmission(owner=owner))
    await groups.close_group("group")
    await groups.open_group("group")
    with pytest.raises(RunAdmissionBlockedError):
        groups.validate(binding.address, RunAdmission(owner=owner))
    current["value"] = False
    with pytest.raises(RunAdmissionBlockedError):
        groups.validate(binding.address, RunAdmission(owner=owner))


@pytest.mark.asyncio
async def test_temporary_group_receipt_lookup_requires_its_exact_owner_and_generation(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    registry = TemporaryAgentRegistry(sessions)
    binding = registry.create(
        owner_name="fixture",
        group_id="group",
        participant_id="peer",
        config=group_config(tmp_path),
    )
    sessions.append_messages_with_receipts(
        binding.address,
        generation_id=binding.generation_id,
        owner_name="fixture",
        messages=[ChatMessage.note("receipt carrier")],
        receipts=[(0, "receipt", "hash", "delivery", "note")],
        deduplicate_carrier=True,
    )
    identity = SimpleNamespace(name="fixture", epoch="registration")
    groups = TemporaryExecutionGroups(
        registry,
        object(),
        lambda candidate: candidate is identity,
        identity,
        run_manager=ChatRunManager(),
    )
    foreign_identity = SimpleNamespace(name="foreign", epoch="registration")
    foreign_groups = TemporaryExecutionGroups(
        registry,
        object(),
        lambda candidate: candidate is foreign_identity,
        foreign_identity,
        run_manager=ChatRunManager(),
    )
    try:
        receipt = await groups.delivery_receipt(binding.address, binding.generation_id, "receipt")
        assert receipt is not None
        assert receipt.carrier_location == {"kind": "note", "sequence": 0}
        with pytest.raises(RunNotFoundError, match="no longer available"):
            await groups.delivery_receipt(binding.address, "foreign-generation", "receipt")
        with pytest.raises(RunNotFoundError, match="no longer available"):
            await foreign_groups.delivery_receipt(binding.address, binding.generation_id, "receipt")
    finally:
        await groups.quiesce()
        await foreign_groups.quiesce()


class GroupTestChat:
    """Chat stand-in whose Session-backed Run manager admits and completes each Run.

    Admission records the execution owner and input; ``release`` gates output.
    """

    def __init__(self, sessions, manager):
        self.sessions = sessions
        self.manager = manager
        self.release = asyncio.Event()
        self.release.set()

    async def mask_user_input(self, address, content):
        return content

    async def start_temporary_run(
        self, binding, _content, *, owner, input_id, owner_carrier, resume_carrier
    ):
        assert owner_carrier is not None

        async def execute(run):
            await self.release.wait()
            session = self.sessions.get(binding.address).for_run(run.id)
            await session.append_async(
                ChatMessage.assistant(model="fixture/model", content="result")
            )

        return await self.manager.start(
            binding.address,
            execute,
            admission=RunAdmission(
                owner=owner,
                input_id=input_id,
                owner_carrier=owner_carrier,
                resume_carrier=resume_carrier,
                expected_session_generation_id=binding.generation_id,
            ),
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_group_initial_is_durable_idempotent_across_close_and_reopen(tmp_path):
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    current = SimpleNamespace(name="fixture", epoch="registration")
    manager = ChatRunManager(persistence=sessions)
    chat = GroupTestChat(sessions, manager)
    groups = TemporaryExecutionGroups(
        TemporaryAgentRegistry(sessions),
        chat,
        lambda identity: identity is current,
        current,
        run_manager=manager,
    )
    binding = await groups.create("group", "peer", group_config(tmp_path))
    handle = await groups.open_group("group")
    initial = TemporaryRunInput("initial", "goal", "request")
    chat.release.clear()
    first = await groups.start(handle, "peer", initial)
    # The owner learns the Run id only after its admission durably recorded the
    # owner, so the id already resolves to this group's record before any output.
    admitted = (await groups.owned_run("group", first.run_id)).record
    assert admitted.owner == manager.get(first.run_id).execution_owner
    assert admitted.input_id == f"initial:{binding.generation_id}"
    assert admitted.terminal_status is None
    for call_id in ["old-video", "video-call"]:
        await (
            sessions.get(binding.address)
            .for_run(first.run_id)
            .start_tool_invocation_async(
                call_id=call_id, name="generate_video", started_at="2026-01-01T00:00:00Z"
            )
        )
    sessions.video_jobs.record(
        "vid_stale",
        binding.generation_id,
        first.run_id,
        "old-video",
        "paid-job",
        "google/video::api-key:default",
        "origin",
        str(tmp_path),
        str(tmp_path),
    )
    sessions.video_jobs.record(
        "vid_grouped",
        binding.generation_id,
        first.run_id,
        "video-call",
        "provider-job",
        "google/video::api-key:default",
        "origin",
        str(tmp_path),
        str(tmp_path),
    )
    chat.release.set()
    await manager.get(first.run_id).wait()
    duplicate = await groups.start(handle, "peer", initial)
    assert duplicate.existing and duplicate.run_id == first.run_id
    session = sessions.get(binding.address)
    [seed] = [message for message in session.load() if message.role == "user"]
    assert seed.input_origin == "extension"
    session.append(ChatMessage.user("goal"))
    await groups.close_group("group")
    await manager.aclose()
    sessions.close()

    # Reopen the same history as written before Extension input origins existed.
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as db:
        db.execute("DELETE FROM user_entry_origins WHERE input_origin = 'extension'")
        db.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0014_extension_input_origin'"
        )
        db.commit()
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    manager = ChatRunManager(persistence=sessions)
    groups = TemporaryExecutionGroups(
        TemporaryAgentRegistry(sessions),
        GroupTestChat(sessions, manager),
        lambda identity: identity is current,
        current,
        run_manager=manager,
    )
    try:
        handle = await groups.open_group("group")
        from core.model_tasks.video_recovery import VideoRecovery

        (old,) = sessions.video_jobs.pending("vid_stale")
        recovery_runtime = SimpleNamespace(
            chat_sessions=sessions,
            _validate_owned_completion=lambda address, owner: groups.validate(
                address, RunAdmission(owner=owner)
            ),
        )
        denied = AsyncMock()
        recovery = VideoRecovery(recovery_runtime, denied)
        await recovery._try_collect(old)
        denied.assert_not_awaited()
        assert not sessions.video_jobs.pending("vid_stale")
        reopened = await groups.start(handle, "peer", initial)
        assert reopened.existing and reopened.run_id == first.run_id
        assert not manager.active_runs()
        resumed = await groups.start(
            handle, "peer", TemporaryRunInput("continuation", "resume", "resume-request")
        )
        await manager.get(resumed.run_id).wait()
        messages = sessions.get(binding.address).load()
        assert [(m.content, m.input_origin) for m in messages if m.role == "user"] == [
            ("goal", "extension"),
            ("goal", None),
        ]
        assert [message.content for message in messages if message.role == "note"] == ["resume"]
        assert len(await groups.list("group")) == 1
        owner = manager.get(resumed.run_id).execution_owner
        acknowledgements = []
        completion_run = await groups.continue_completion(
            binding.address,
            owner,
            "background result",
            ("notice-one", "video:vid_grouped"),
            lambda: acknowledgements.append(True),
        )
        await completion_run.wait()
        assert completion_run.execution_owner == owner
        assert acknowledgements == [True]
        assert sessions.video_jobs.pending("vid_grouped")[0].state == "finished"
        assert [
            message.content
            for message in sessions.get(binding.address).load()
            if message.role == "note"
        ] == ["resume", "background result"]
        assert (await groups.owned_run("group", first.run_id)).record.terminal_status == "completed"
        inspections = await groups.owned_runs("group", [first.run_id, resumed.run_id, "missing"])
        assert set(inspections) == {first.run_id, resumed.run_id}
        assert inspections[first.run_id].run is None
        assert inspections[resumed.run_id].record.owner == owner
        with pytest.raises(RunNotFoundError):
            await groups.owned_run("group", "missing")
        with pytest.raises(RunAdmissionBlockedError):
            await groups.start(
                handle, "peer", TemporaryRunInput("initial", "changed goal", "request")
            )
    finally:
        await groups.quiesce()
        await manager.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_group_close_during_receipt_lookup_rejects_before_history_write(
    tmp_path, sessions, monkeypatch
):
    manager = ChatRunManager()
    identity = SimpleNamespace(name="fixture", epoch="registration")
    groups = TemporaryExecutionGroups(
        TemporaryAgentRegistry(sessions),
        GroupTestChat(sessions, manager),
        lambda _identity: True,
        identity,
        run_manager=manager,
    )
    binding = await groups.create("group", "peer", group_config(tmp_path))
    handle = await groups.open_group("group")
    entered, release = asyncio.Event(), asyncio.Event()
    original = sessions.lookup_delivery_receipt

    async def blocked_lookup(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(sessions, "lookup_delivery_receipt", blocked_lookup)
    start = asyncio.create_task(
        groups.start(handle, "peer", TemporaryRunInput("initial", "goal", "request"))
    )
    await entered.wait()
    stop = asyncio.create_task(groups.close_group("group"))
    await asyncio.sleep(0)
    assert not stop.done()
    release.set()
    with pytest.raises(RunAdmissionBlockedError):
        await start
    await stop
    assert sessions.get(binding.address).load() == []
    await manager.aclose()


class _SettlementProbe:
    """Execution resource recording owned Run states when the group closes."""

    def __init__(self) -> None:
        self.runs: list[Any] = []
        self.statuses_at_close: list[str] = []

    async def close_execution_group(self, extension: str, group_id: str, epoch: str) -> None:
        del extension, group_id, epoch
        self.statuses_at_close = [run.status.value for run in self.runs]

    def has_execution_work(self, owner: RunExecutionOwner) -> bool:
        del owner
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_close", [False, True])
async def test_group_close_cancels_exact_descendant_and_queued_work(
    tmp_path, sessions, retry_close, monkeypatch
):
    identity = SimpleNamespace(name="fixture", epoch="registration")
    groups = None
    manager = ChatRunManager(
        admission_validator=lambda address, admission: groups.validate(address, admission)
    )
    probe = _SettlementProbe()
    failed = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    healthy = _SettlementProbe()
    original_close = probe.close_execution_group

    async def fail_once(extension: str, group_id: str, epoch: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            failed.set()
            raise OSError("fixture resource close failed")
        await original_close(extension, group_id, epoch)

    async def wait_for_release(*_scope) -> None:
        draining.set()
        await release.wait()

    if retry_close:
        monkeypatch.setattr(probe, "close_execution_group", fail_once)
        monkeypatch.setattr(healthy, "close_execution_group", wait_for_release)
    groups = TemporaryExecutionGroups(
        TemporaryAgentRegistry(sessions),
        object(),
        lambda _identity: True,
        identity,
        run_manager=manager,
        resources=(probe, healthy),
    )
    binding = await groups.create("group", "peer", group_config(tmp_path))
    handle = await groups.open_group("group")
    owner = RunExecutionOwner("fixture", "group", "peer", binding.generation_id, handle.epoch)
    target = SessionAddress(None, "ordinary", "reused")
    started = asyncio.Event()

    async def pending(_run):
        started.set()
        await asyncio.Event().wait()

    active = await manager.start(target, pending, admission=RunAdmission(owner=owner))
    await started.wait()
    probe.runs.append(active)
    queued = await manager.enqueue(target, pending, admission=RunAdmission(owner=owner))
    unrelated = await manager.start(SessionAddress(None, "ordinary", "other"), pending)
    assert groups.has_descendants("group", "peer", "parent", handle.epoch)
    if retry_close:
        closing = asyncio.create_task(groups.close_group("group", reason="swarm_stop"))
        try:
            async with asyncio.timeout(1):
                await asyncio.gather(failed.wait(), draining.wait())
                assert not closing.done()
                release.set()
                with pytest.raises(OSError):
                    await closing
        finally:
            release.set()
            await asyncio.gather(closing, return_exceptions=True)
    report = await groups.close_group("group")
    assert active.id in report["run_ids"]
    if retry_close:
        assert calls == 2
        assert await groups.close_group("group") == report
        assert calls == 2
    # Resources close only after the group's Runs settled; TerminalManager relies
    # on this to release its admission marker at the end of its group close.
    assert probe.statuses_at_close == ["cancelled"]
    assert queued.future.cancelled()
    assert active.status.value == "cancelled"
    assert unrelated.status.value == "running"
    with pytest.raises(RunAdmissionBlockedError):
        await manager.start(target, pending, admission=RunAdmission(owner=owner))
    with pytest.raises(RunAdmissionBlockedError):
        await manager.enqueue(target, pending, admission=RunAdmission(owner=owner))
    await manager.aclose()


@pytest.mark.asyncio
async def test_quiesce_waits_for_creation_and_permanently_retires_owner(
    tmp_path, sessions, monkeypatch
):
    manager = ChatRunManager()
    registry = TemporaryAgentRegistry(sessions)
    identity = SimpleNamespace(name="fixture", epoch="registration")
    groups = TemporaryExecutionGroups(
        registry,
        object(),
        lambda _identity: True,
        identity,
        run_manager=manager,
    )
    entered, release = threading.Event(), threading.Event()
    original = registry.create

    def blocked_create(**kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(**kwargs)

    monkeypatch.setattr(registry, "create", blocked_create)
    creation = asyncio.create_task(groups.create("group", "peer", group_config(tmp_path)))
    assert await asyncio.to_thread(entered.wait, 5)
    closing = asyncio.create_task(groups.quiesce())
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    with pytest.raises(RunAdmissionBlockedError):
        await creation
    await closing
    with pytest.raises(RunAdmissionBlockedError):
        await groups.open_group("group")
    with pytest.raises(RunAdmissionBlockedError):
        await groups.create("other", "peer", group_config(tmp_path))
    await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "participants",
    # Forty real Runs are a load case; their durable writes need a longer timeout.
    [3, pytest.param(40, marks=[pytest.mark.stress, pytest.mark.timeout(120)])],
)
async def test_temporary_participants_use_actual_chat_and_independent_history(
    tmp_path, participants
):
    adapter = StubAdapter([{"content": "fixture result"} for _ in range(participants)])
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="ordinary", model="openai/gpt-5.2"),
        adapter=adapter,
    )
    install_temporary_fixture_extension(runtime, tmp_path, "fixture")
    ordinary = runtime.chat_sessions.create("ordinary", session_id="source")
    ordinary.add_note("private-origin-sentinel")
    registry = TemporaryAgentRegistry(runtime.chat_sessions)
    runtime.agent_resolver.temporary_agents = registry
    identity = SimpleNamespace(name="fixture", epoch="registration")
    groups = TemporaryExecutionGroups(
        registry,
        build_chat_loop(runtime),
        lambda _identity: True,
        identity,
        run_manager=runtime.chat_run_manager,
    )
    config = _config(
        tmp_path, model="openai/gpt-5.2", name="Peer", instructions="shared-instructions-sentinel"
    )
    bindings = await asyncio.gather(
        *(groups.create("large-group", f"peer-{index}", config) for index in range(participants))
    )
    handle = await groups.open_group("large-group")
    try:
        starts = await asyncio.gather(
            *(
                groups.start(
                    handle,
                    binding.participant_id,
                    TemporaryRunInput("initial", "explicit-goal-sentinel", "start"),
                )
                for binding in bindings
            )
        )
        await asyncio.gather(
            *(runtime.chat_run_manager.get(start.run_id).wait() for start in starts)
        )
        assert len({binding.address for binding in bindings}) == participants
        assert len(adapter.requests) == participants
        for binding, start in zip(bindings, starts, strict=True):
            history = runtime.chat_sessions.get(binding.address).load()
            assert [message.content for message in history if message.role == "user"] == [
                "explicit-goal-sentinel"
            ]
            assert (
                await groups.owned_run("large-group", start.run_id)
            ).record.address == binding.address
        for request in adapter.requests:
            assert "private-origin-sentinel" not in str(request["messages"])
            assert {tool["name"] for tool in request["kwargs"]["tools"]} == {"fixture_private"}
        assert runtime.chat_run_manager.all_queued() == []
        assert len(ordinary.load()) == 1
    finally:
        await groups.quiesce()
        await runtime.chat_run_manager.aclose()
        runtime.chat_sessions.close()


def test_owned_identity_delegation_requires_both_grants_at_the_targets_current_placement(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    from core.subagents.catalog import build_subagent_prompt_targets

    identities = AgentStore(tmp_path, sessions=sessions)
    leader = identities.create("leader")
    identities.create("reviewer")
    runtime = cast(Any, SimpleNamespace(agents=identities, projects=SimpleNamespace(list=list)))
    registry = TemporaryAgentRegistry(
        sessions,
        resolve_identity=identities.get,
        prepare_config=lambda config, _: config,
        capture_delegation_bindings=identities.capture_delegation_bindings,
    )
    config = _config(
        tmp_path,
        identity_agent="leader",
        identity_incarnation=leader.created_at,
        tools={"subagent": {"allowed_agents": ["reviewer"]}},
    )
    participant = registry.create(
        owner_name="extension",
        group_id="work",
        participant_id="lead",
        config=config,
        project_id="project",
    )

    def targets() -> list[str]:
        agent = registry.resolve(participant.address, generation_id=participant.generation_id)
        return [item.agent_id for item in build_subagent_prompt_targets(runtime, agent, None)]

    assert targets() == ["reviewer"]
    identities.update("reviewer", placement=AgentPlacement("helper"))
    assert targets() == []
    identities.update("leader", subagent_allow=["*", "reviewer"])
    assert targets() == ["reviewer"]
    with identities.archive_files("reviewer", tmp_path / "retired-reviewer"):
        pass
    identities.create("reviewer", placement=AgentPlacement("helper"))
    identities.update("leader", subagent_allow=["*"])
    identities.update("leader", subagent_allow=["*", "reviewer"])
    assert targets() == []  # The Session owner's earlier grant was for the original Helper.


def test_owned_identity_keeps_identity_context_and_scopes_each_session(
    tmp_path: Path, sessions: ChatSessionManager
) -> None:
    from core.agents.temporary import OwnedIdentityAgent

    identities = AgentStore(tmp_path, sessions=sessions)
    identity = identities.create(
        "leader",
        model="provider/model",
        tool_access=ToolAccess(mode="all"),
        tools={"subagent": {"allowed_agents": ["peer"]}, "bash": {"allowed_env": ["VISIBLE"]}},
    )
    identities.update("leader", current_session_id="")
    registry = TemporaryAgentRegistry(
        sessions, resolve_identity=identities.get, prepare_config=lambda config, _: config
    )
    config = _config(
        tmp_path,
        identity_agent="leader",
        identity_incarnation=identity.created_at,
        tool_access=ToolAccess(mode="selected", allowed=("read_file",)),
        instructions="session-owned instructions",
        allowed_skills=["*"],
        tools={
            "subagent": {"allowed_agents": ["*"]},
            "bash": {"allowed_env": ["VISIBLE", "SECRET"]},
        },
    )
    first = registry.create(
        owner_name="extension",
        group_id="task",
        participant_id="leader",
        config=config,
        project_id="project",
    )
    second = registry.create(
        owner_name="extension",
        group_id="topic",
        participant_id="leader",
        config=config,
        project_id="project",
    )
    assert first.address.project_id is None and first.address.agent_id == identity.id
    assert first.address != second.address
    assert sessions.working_project(first.address).project_id == "project"
    resolved = registry.resolve(first.address, generation_id=first.generation_id)
    assert isinstance(resolved, OwnedIdentityAgent)
    assert resolved.workspace == identity.workspace
    assert resolved.memory_prompt_mode == identity.memory_prompt_mode
    assert resolved.instructions == config.instructions
    assert resolved.tools["subagent"]["allowed_agents"] == ["peer"]
    assert resolved.tools["bash"]["allowed_env"] == ["VISIBLE"]
    assert resolved.tool_access.allowed == ("read_file",)
    assert identities.get("leader").tool_access.mode == "all"
    assert identities.get("leader").current_session_id == ""
    assert sessions.temporary_agent_binding(None, "leader") is None
    identities.update("leader", tool_access=ToolAccess(mode="none"))
    narrowed = registry.resolve(first.address, generation_id=first.generation_id)
    assert narrowed is not None and narrowed.tool_access.mode == "none"
    assert narrowed.workspace == identity.workspace
    assert (
        registry.create(
            owner_name="extension",
            group_id="task",
            participant_id="leader",
            config=config,
            project_id="project",
        )
        == first
    )
    with identities.archive_files("leader", tmp_path / "archive" / "leader"):
        pass
    identities.create("leader", model="provider/model")
    with pytest.raises(ValueError):
        registry.resolve(first.address, generation_id=first.generation_id)
