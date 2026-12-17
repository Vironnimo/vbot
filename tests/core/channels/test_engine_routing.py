"""Channel engine: Session derivation, routing metadata and routing on database pools."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from core.automation import TriggerService
from core.channels._conversation_routing import ChannelSessionRouting
from core.channels.adapter import RouteFacts
from core.database import DatabaseUnavailableError
from core.sessions import ChatSessionManager, SessionAddress
from tests.core.chat.chat_loop_support import (
    BlockingStubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
)

from .engine_test_support import (
    QUEUE_DRAIN_TIMEOUT_SECONDS,
    SESSION_ID,
    FakeTransport,
    HeldRuns,
    MemoryChannelAccessRegistry,
    channel_state,
    command_outcome,
    connect,
    drain,
    make_channel_engine,
    make_command_dispatcher,
    make_completed_run,
    make_config,
    make_conversation,
    make_engine,
    make_new_only_dispatcher,
)

_ADDRESS = SessionAddress(project_id=None, agent_id="assistant", session_id=SESSION_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dm_scope", "kind", "chat_id", "expected"),
    [
        ("per_conversation", "direct", 12345, "ch-tg-assistant-12345"),
        ("main", "direct", 12345, "ch-tg-assistant-main"),
        ("per_peer", "direct", 12345, "ch-tg-assistant-u987"),
        ("per_account_channel_peer", "direct", 12345, "ch-tg-assistant-12345-u987"),
        ("main", "group", -10001, "ch-tg-assistant--10001"),
        # Ids with other characters (email addresses) are encoded byte by byte.
        (
            "per_conversation",
            "direct",
            "bo_b.smith@exämple.com",
            "ch-tg-assistant-bo_5fb_2esmith_40ex_c3_a4mple_2ecom",
        ),
        # An anchor longer than a Session id allows names a digest instead.
        (
            "per_conversation",
            "direct",
            "x" * 120 + "@example.com",
            "ch-tg-assistant-h9d5616a35eab34e8851c5410608ab614a0df915c85b45253139912fbf84c7dfe",
        ),
    ],
)
async def test_the_dm_scope_derives_the_routed_session(
    tmp_path: Path, dm_scope: str, kind: str, chat_id: int | str, expected: str
) -> None:
    engine, _sessions, _trigger, _transport = make_engine(tmp_path, dm_scope=dm_scope)
    try:
        route = await engine.ensure_channel_session(
            make_conversation(chat_id=chat_id, user_id=987, kind=kind)
        )
    finally:
        await engine.stop()

    assert route == RouteFacts(agent_id="assistant", session_id=expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalidated", ["grant", "generation", "group-role", "agent-identity", "grant-at-ingress"]
)
async def test_queued_telegram_reply_rechecks_the_exact_origin(
    tmp_path: Path, invalidated: str
) -> None:
    held = HeldRuns()
    access = MemoryChannelAccessRegistry(["50"])
    identity = "original"
    engine, sessions, trigger, _transport = make_engine(
        tmp_path,
        trigger_run=held.trigger,
        access_registry=access,
        telegram_agent_identity=lambda _agent_id: identity,
    )
    agent_id = "research"
    user_session = sessions.create(agent_id, session_id="webui")
    conversation = make_conversation(kind="group" if invalidated == "group-role" else "direct")
    engine.config.telegram_grants[agent_id] = [conversation.chat_id]
    route = RouteFacts(agent_id, user_session.id, user_session.generation_id, identity)
    ordinary_route = await engine.ensure_channel_session(conversation)
    reply = replace(conversation, reply_origin=route, is_reply_to_bot=True)

    try:
        assert await engine.handle_inbound_text(replace(conversation, mentioned_bot=True), "first")
        await held.wait_started(ordinary_route.session_id)
        if invalidated == "grant-at-ingress":
            engine.config.telegram_grants.clear()
        assert await engine.handle_inbound_text(reply, "reply")
        if invalidated == "grant":
            engine.config.telegram_grants.clear()
        elif invalidated == "generation":
            sessions.delete(SessionAddress(None, agent_id, user_session.id))
            sessions.create(agent_id, session_id=user_session.id)
        elif invalidated == "agent-identity":
            identity = "replacement"
        elif invalidated == "group-role":
            access.admin_user_ids.clear()
        held.release()
        await drain(engine, conversation.chat_id)
        # An origin unavailable at ingress routes the reply like any message, to the
        # main Agent's active Session; one lost while queued ends the reply.
        expected = 2 if invalidated == "grant-at-ingress" else 1
        assert [call.args[0] for call in trigger.await_args_list] == ["assistant"] * expected
    finally:
        held.release()
        await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", ["in_place", "by_replacement_engine"])
async def test_telegram_reply_revalidates_after_waiting_in_the_busy_session_queue(
    tmp_path: Path, revoked: str
) -> None:
    agent_id = "research"
    provider = BlockingStubAdapter()
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id=agent_id, model="openai/gpt-5.2", allowed_tools=[]),
        adapter=provider,
    )
    sessions = runtime.chat_sessions
    session = sessions.create(agent_id, session_id="webui")
    runs = runtime.chat_runs
    trigger = TriggerService(build_chat_loop(runtime), runs, cast(Any, runtime))
    config = make_config()
    config.telegram_grants[agent_id] = ["12345"]
    # The Channel's engine of the moment, as ChannelService resolves it.
    current: list[Any] = []
    engine = make_channel_engine(
        tmp_path, config, trigger, sessions, current_engine=lambda: current[0]
    )
    current.append(engine)
    connect(engine, FakeTransport())
    queued = asyncio.Event()
    unsubscribe = runs.add_queue_changed_callback(lambda _address: queued.set())
    active = await trigger.trigger_run(agent_id, "first", session.id)

    try:
        await asyncio.wait_for(provider.request_started.wait(), QUEUE_DRAIN_TIMEOUT_SECONDS)
        reply = replace(
            make_conversation(is_reply_to_bot=True),
            reply_origin=RouteFacts(agent_id, session.id, session.generation_id),
        )
        assert await engine.handle_inbound_text(reply, "only while authorized")
        await asyncio.wait_for(queued.wait(), QUEUE_DRAIN_TIMEOUT_SECONDS)
        assert len(runs.list_queued(agent_id, session.id, project_id=None)) == 1
        if revoked == "in_place":
            config.telegram_grants.clear()
        else:
            # A configuration change replaced the engine that queued the Run.
            current[0] = make_channel_engine(
                tmp_path, replace(config, telegram_grants={}), trigger, sessions
            )
        provider.release.set()
        await active.wait()
        await drain(engine, reply.chat_id)
        assert len(provider.requests) == 1
        assert not runs.list_queued(agent_id, session.id, project_id=None)
    finally:
        unsubscribe()
        provider.release.set()
        await engine.stop()
        await runs.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["inbound", "outbound"])
async def test_async_routing_runs_each_database_on_its_own_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    engine, _sessions, _trigger, _transport = make_engine(tmp_path)
    routing = engine._routing
    started = threading.Event()
    release = threading.Event()
    threads: dict[str, str] = {}
    route_facts = routing._route_facts
    update_session_metadata = routing._update_session_metadata

    def blocking_route_facts(conversation: Any) -> tuple[RouteFacts, bool]:
        threads["pointer"] = threading.current_thread().name
        started.set()
        assert release.wait(timeout=2)
        return route_facts(conversation)

    def recorded_update(*args: Any, **kwargs: Any) -> None:
        threads["session"] = threading.current_thread().name
        update_session_metadata(*args, **kwargs)

    monkeypatch.setattr(routing, "_route_facts", blocking_route_facts)
    monkeypatch.setattr(routing, "_update_session_metadata", recorded_update)

    async def route_conversation() -> RouteFacts:
        if direction == "inbound":
            route, _reply_plan = await routing._prepare_inbound_route_async(make_conversation())
            return route
        # A proactive channel_send target.
        return await engine.ensure_channel_session(make_conversation())

    route_task = asyncio.create_task(route_conversation())
    assert await asyncio.to_thread(started.wait, 2)
    await asyncio.sleep(0)

    assert route_task.done() is False
    release.set()
    route = await route_task
    assert route.session_id == SESSION_ID
    # Pointer work on the Channel state's pool, Session work on the Session pool.
    assert threads["pointer"].startswith("vbot-db-channels")
    assert threads["session"].startswith("vbot-db-sessions")
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["channels", "sessions"])
async def test_outbound_routing_on_a_closed_database_fails_cleanly(
    tmp_path: Path, closed: str
) -> None:
    engine, chat_sessions, _trigger, _transport = make_engine(tmp_path)
    try:
        if closed == "channels":
            channel_state(tmp_path).close()
        else:
            chat_sessions.close()

        with pytest.raises(DatabaseUnavailableError):
            await engine.ensure_channel_session(make_conversation())

        if closed == "channels":
            # The pointer read fails before any Session is created.
            assert chat_sessions.exists(_ADDRESS) is False
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_routing_writes_channel_metadata_without_notes_or_routine_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    trigger_mock = AsyncMock(
        side_effect=[
            make_completed_run(output_text="first"),
            make_completed_run(output_text="second"),
        ]
    )
    engine, chat_sessions, _trigger, _transport = make_engine(tmp_path, trigger_run=trigger_mock)

    with caplog.at_level(logging.INFO, logger="vbot.channels.engine"):
        await engine.handle_inbound_text(make_conversation(), "hello")
        await drain(engine, 12345)
        # The outbound entry and a second message reuse the same Session.
        route = await engine.ensure_channel_session(make_conversation())
        await engine.handle_inbound_text(make_conversation(), "hello")
        await drain(engine, 12345)
    await engine.stop()

    assert route == RouteFacts(agent_id="assistant", session_id=SESSION_ID)
    assert [
        message for message in chat_sessions.get(_ADDRESS).load() if message.role == "note"
    ] == []
    metadata = chat_sessions.get_metadata(_ADDRESS)
    assert metadata["source_channel_id"] == "tg-assistant"
    assert metadata["platform"] == "telegram"
    assert metadata["platform_conv_id"] == "12345"
    assert metadata["last_reply_target"] == {
        "channel_id": "tg-assistant",
        "platform_target": "12345",
    }
    assert not [record for record in caplog.records if record.name == "vbot.channels.engine"]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_input", ["another-dm", "group-topic-command"])
async def test_admitted_run_keeps_its_destination_when_later_input_updates_the_session(
    tmp_path: Path, later_input: str
) -> None:
    group = later_input == "group-topic-command"
    session_id = SESSION_ID if group else "ch-tg-assistant-main"
    runs = HeldRuns()
    dispatcher = make_command_dispatcher(result=command_outcome("status", "status reply"))
    engine, sessions, _trigger, _transport = make_engine(
        tmp_path,
        dm_scope="main",
        response_mode="all",
        admin_user_ids=["50"],
        trigger_run=runs.trigger,
        command_dispatcher=dispatcher,
    )
    first = make_conversation(kind="group" if group else "direct", thread_id="7" if group else None)
    later = replace(first, chat_id="12345" if group else "67890", thread_id="8" if group else None)
    try:
        await engine.handle_inbound_text(first, "first request")
        await runs.wait_started(session_id)
        first_surface = runs.trigger.await_args_list[0].kwargs["reply_surface"]

        await engine.handle_inbound_text(later, "/status" if group else "later request")
        if group:
            # An immediate Command can route another topic while this group's Run is held.
            assert dispatcher.execute.await_args is not None
            later_context = dispatcher.execute.await_args.args[1]
            assert later_context.session_id == session_id
            later_surface = later_context.reply_surface
        else:
            # Separate chat workers share one Session under dm_scope=main.
            await drain(engine, later.chat_id)
            assert runs.trigger.await_args_list[1].args[2] == session_id
            later_surface = runs.trigger.await_args_list[1].kwargs["reply_surface"]

        address = SessionAddress(project_id=None, agent_id="assistant", session_id=session_id)
        latest = sessions.get_metadata(address)["last_reply_target"]
        assert latest["platform_target"] == later.chat_id
        assert latest.get("thread_id") == later.thread_id
        assert (later_surface.platform_target, later_surface.thread_id) == (
            later.chat_id,
            later.thread_id,
        )
        assert (first_surface.platform_target, first_surface.thread_id) == (
            first.chat_id,
            first.thread_id,
        )
    finally:
        runs.release()
        await engine.stop()


@pytest.mark.asyncio
async def test_ensure_channel_session_follows_pointer_after_new(tmp_path: Path) -> None:
    command_dispatcher = make_new_only_dispatcher()
    engine, chat_sessions, _trigger, _transport = make_engine(
        tmp_path, command_dispatcher=command_dispatcher
    )

    await engine.handle_inbound_text(make_conversation(), "/new")
    await drain(engine, 12345)

    new_session_id = channel_state(tmp_path).active_session_id("tg-assistant", SESSION_ID)
    assert new_session_id is not None
    # Proactive channel_send resolves to the active (pointer) session, not the anchor.
    route = await engine.ensure_channel_session(make_conversation())
    assert route == RouteFacts(agent_id="assistant", session_id=new_session_id)
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration", ["none", "group-first", "direct-first"])
async def test_channels_whose_anchor_ids_collide_keep_separate_sessions(
    tmp_path: Path, migration: str
) -> None:
    # ch-tg + "-" + -100123 and ch-tg- + "-" + 100123 derive the same anchor id.
    pointers = channel_state(tmp_path, "tg", "tg-")
    sessions = ChatSessionManager(tmp_path)
    group = ChannelSessionRouting(replace(make_config(), id="tg"), sessions, pointers)
    direct = ChannelSessionRouting(replace(make_config(), id="tg-"), sessions, pointers)

    def conversation(channel_id: str, chat_id: int, kind: str) -> Any:
        return replace(make_conversation(chat_id=chat_id, kind=kind), channel_id=channel_id)

    group_id = -100123
    if migration == "direct-first":
        await direct.ensure_channel_session(conversation("tg-", 100123, "direct"))
        # A migration without an earlier group conversation cannot take the DM.
        assert not await group.migrate_group_conversation("-100123", "-100456")
        group_id = -100456
    group_route = await group.ensure_channel_session(conversation("tg", group_id, "group"))
    if migration == "group-first":
        # The old group Session remains reserved after its chat id changed.
        assert await group.migrate_group_conversation("-100123", "-100456")
        group_id = -100456
    direct_route = await direct.ensure_channel_session(conversation("tg-", 100123, "direct"))

    first = direct_route if migration == "direct-first" else group_route
    assert first.session_id == "ch-tg--100123"
    assert direct_route.session_id != group_route.session_id
    for routing, chat_id, kind, route in (
        (group, group_id, "group", group_route),
        (direct, 100123, "direct", direct_route),
    ):
        again, _plan = await routing._prepare_inbound_route_async(
            conversation(routing._config.id, chat_id, kind)
        )
        assert again == route
        metadata = sessions.get_metadata(
            SessionAddress(project_id=None, agent_id="assistant", session_id=route.session_id)
        )
        assert metadata["source_channel_id"] == routing._config.id
        assert metadata["last_reply_target"]["platform_target"] == str(chat_id)
    sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["main", "per_conversation"])
async def test_long_channel_ids_can_route_and_keep_existing_continuations(
    tmp_path: Path, scope: str
) -> None:
    channel = "a" * 125
    pointers = channel_state(tmp_path, channel)
    sessions = ChatSessionManager(tmp_path)
    try:
        router = ChannelSessionRouting(
            replace(make_config(dm_scope=scope), id=channel), sessions, pointers
        )
        chat = replace(make_conversation(), channel_id=channel)
        route = await router.ensure_channel_session(chat)
        assert route == await router.ensure_channel_session(chat)
        # Older engines could already bind an origin Session to the long lookup key.
        old_part = (
            "main" if scope == "main" else "h" + hashlib.sha256(chat.chat_id.encode()).hexdigest()
        )
        pointers.point_conversation(
            channel, f"ch-{channel}-{old_part}", "direct", "existing-origin"
        )
        continued = await router.ensure_channel_session(chat)
        assert continued.session_id == "existing-origin" and continued != route
    finally:
        sessions.close()
