"""A Live call has one ordinary Chat destination, pinned until explicitly switched."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.agents import AgentStore
from core.computers.ssh import SshDirectory
from core.sessions import SessionAddress
from server.access import bound_principal
from server.access._principal import HOST
from server.live._work_target import (
    ConversationUnavailable,
    check_global_agent,
    discard_unused_work_target,
    resolve_work_target,
    validate_work_target,
)
from tests.core.agents.agents_test_support import persisted, rewrite
from tests.server.rpc_test_support import StubAdapter, StubAgent, StubProject, make_state

pytestmark = pytest.mark.asyncio


async def test_fixed_reopens_its_own_chat_without_following_forks_or_changing_current(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    current = sessions.create("coder")
    state.runtime.agents.update("coder", current_session_id=current.id)
    fixed = await resolve_work_target(state, agent_id="coder")
    assert fixed.created and fixed.session_id != current.id
    await sessions.fork(fixed.address)
    resumed = await resolve_work_target(state, agent_id="coder")
    assert not resumed.created and resumed.generation_id == fixed.generation_id
    await discard_unused_work_target(state, resumed)
    await validate_work_target(state.runtime, fixed)
    assert state.runtime.agents.get("coder").current_session_id == current.id
    state.runtime.agents.create("reviewer")
    await sessions.move(fixed.address, SessionAddress(None, "reviewer", fixed.session_id))
    reviewer = await resolve_work_target(state, agent_id="reviewer")
    assert reviewer.created and reviewer.generation_id != fixed.generation_id
    replacement = await resolve_work_target(state, agent_id="coder")
    assert replacement.created and replacement.generation_id != fixed.generation_id


async def test_active_follows_current_at_start_only_and_new_always_creates(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    active = await resolve_work_target(state, agent_id="coder", mode="active")
    assert (
        active.created and state.runtime.agents.get("coder").current_session_id == active.session_id
    )
    fresh = await resolve_work_target(state, agent_id="coder", mode="new")
    assert fresh.created and fresh.generation_id != active.generation_id
    assert state.runtime.agents.get("coder").current_session_id == active.session_id
    state.runtime.agents.update("coder", current_session_id=fresh.session_id)
    await validate_work_target(state.runtime, active)
    current = await resolve_work_target(state, agent_id="coder", mode="active")
    assert not current.created and current.generation_id == fresh.generation_id


async def test_chat_pin_resolves_the_exact_project_and_refuses_address_reuse(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    runtime.projects.add(StubProject("demo", "Demo", str(tmp_path)))
    runtime.agent_resolver.register_project_agent("demo", StubAgent("coder", name="Team Coder"))
    sessions = runtime.chat_sessions
    sessions.create("coder", "shared")
    chat = sessions.create("coder", "shared", "demo", metadata={"title": "Project work"})
    target = await resolve_work_target(
        state, agent_id="coder@demo", session_id=chat.id, generation_id=chat.generation_id
    )
    assert target.address == chat.address
    assert target.agent_name == "Team Coder" and target.title == "Project work"
    assert (await validate_work_target(runtime, target))[1].name == "Team Coder"
    sessions.delete(chat.address)
    sessions.create("coder", "shared", "demo")
    with pytest.raises(ConversationUnavailable):
        await validate_work_target(runtime, target)
    with pytest.raises(ConversationUnavailable):
        await resolve_work_target(
            state, agent_id="coder@demo", session_id=chat.id, generation_id=chat.generation_id
        )


async def test_only_an_available_personal_chat_can_receive_voice_work(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    runtime.agents.create("builtin", builtin="live_voice")
    runtime.agents.create("helper", placement={"kind": "helper"})
    runtime.agents.create("owned", extension_owner="test")
    assert await check_global_agent(state, "coder")
    assert not runtime.chat_sessions.list("coder")
    for agent_id in ("builtin", "helper", "owned", "coder@demo", "missing"):
        assert not await check_global_agent(state, agent_id)
        with pytest.raises(ConversationUnavailable):
            await resolve_work_target(state, agent_id=agent_id)
    for metadata in ({"ephemeral": True}, {"platform": "chat", "platform_conv_id": "123"}):
        chat = runtime.chat_sessions.create("coder", metadata=metadata)
        with pytest.raises(ConversationUnavailable):
            await resolve_work_target(state, agent_id="coder", session_id=chat.id)
    runtime.agent_resolver.models.unusable.add(runtime.agents.get("coder").model)
    assert not await check_global_agent(state, "coder")
    with pytest.raises(ConversationUnavailable):
        await resolve_work_target(state, agent_id="coder")


async def test_failed_start_discards_only_its_own_unused_generation(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    original = await resolve_work_target(state, agent_id="coder")
    state.runtime.agents.update("coder", created_at="2026-05-05T00:00:00Z")
    with pytest.raises(ConversationUnavailable):
        await validate_work_target(state.runtime, original)
    newer = await resolve_work_target(state, agent_id="coder")
    assert newer.created and newer.generation_id != original.generation_id
    await discard_unused_work_target(state, newer)
    assert not sessions.exists(newer.address)
    sessions.create("coder", newer.session_id)
    await discard_unused_work_target(state, newer)
    assert sessions.exists(newer.address)


async def test_live_cannot_borrow_the_operator_ssh_authority_even_when_switching(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    ssh = SshDirectory("devbox", "/srv/shop")
    runtime.projects.add(StubProject("demo", "Demo", str(tmp_path)))
    runtime.agents.update("coder", root_project_id="demo")
    fixed = await resolve_work_target(state, agent_id="coder")
    direct = runtime.chat_sessions.create("coder", ssh_directory=ssh)
    runtime.agents.update("coder", current_session_id=direct.id)
    local = runtime.chat_sessions.create("coder", working_project_id=None)
    with bound_principal(HOST):
        assert not await check_global_agent(state, "coder", mode="active")
        with pytest.raises(ConversationUnavailable):
            await resolve_work_target(state, agent_id="coder", session_id=direct.id)
        runtime.projects.add(StubProject("demo", "Demo", str(tmp_path), ssh_directory=ssh))
        with pytest.raises(ConversationUnavailable):
            await validate_work_target(runtime, fixed)
        for mode in ("active", "fixed", "new"):
            assert not await check_global_agent(state, "coder", mode=mode)
            with pytest.raises(ConversationUnavailable):
                await resolve_work_target(state, agent_id="coder", mode=mode)
        # A change of the Agent's default cannot rebind a local conversation.
        runtime.agents.update("coder", current_session_id=local.id)
        assert await check_global_agent(state, "coder", mode="active")
        selected = await resolve_work_target(state, agent_id="coder", mode="active")
        assert selected.generation_id == local.generation_id
    assert len(runtime.chat_sessions.list("coder")) == 3


async def test_cancellation_when_creation_is_published_leaves_no_empty_chat(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())

    def cancel_on_creation(*_args: object, **_kwargs: object) -> None:
        if not request.cancelling():
            request.cancel()

    state.event_bus.publish = cancel_on_creation
    request = asyncio.create_task(resolve_work_target(state, agent_id="coder", mode="new"))
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not state.runtime.chat_sessions.list("coder")


async def test_delayed_global_start_rechecks_the_configured_agent_and_session_policy(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.create("other")
    state.runtime.storage.update_settings_sections(
        {"live_assistant": {"agent_id": "coder", "session_mode": "new"}}
    )
    for agent_id, mode in (("other", "new"), ("coder", "fixed")):
        with pytest.raises(ConversationUnavailable):
            await resolve_work_target(state, agent_id=agent_id, mode=mode, global_start=True)
        assert not state.runtime.chat_sessions.list(agent_id)
    matching = await resolve_work_target(state, agent_id="coder", mode="new", global_start=True)
    assert matching.created


@pytest.mark.parametrize("explicit", [True, False])
async def test_only_admission_establishes_a_legacy_agent_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    runtime = state.runtime
    agents = AgentStore(tmp_path, sessions=runtime.chat_sessions)
    runtime.agents = agents
    monkeypatch.setattr(runtime.agent_resolver, "_agents", agents)
    agents.create("coder", model="openai/gpt-5.2")
    rewrite(agents, "coder", "created_at")
    session_id = runtime.chat_sessions.create("coder").id if explicit else None
    assert await check_global_agent(state, "coder")
    if explicit:
        await resolve_work_target(state, agent_id="coder", session_id=session_id, check_only=True)
    assert "created_at" not in persisted(agents, "coder")
    target = await resolve_work_target(state, agent_id="coder", session_id=session_id)
    assert target.agent_created_at == persisted(agents, "coder")["created_at"]
    assert (await validate_work_target(runtime, target))[1].created_at == target.agent_created_at
    rewrite(agents, "coder", "created_at")
    with pytest.raises(ConversationUnavailable):
        await validate_work_target(runtime, target)
    assert "created_at" not in persisted(agents, "coder")
