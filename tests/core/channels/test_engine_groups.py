"""Channel engine: group addressing, observed messages, participants and permissions."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.channels import _conversation_access
from core.channels._member_tools import member_tool_catalog
from core.chat import MessageSender
from core.runs import RunKind
from core.sessions import SessionAddress
from core.tools import ToolRegistry
from core.tools.availability import ToolAccess

from .engine_test_support import (
    CHANNEL_GROUP_REPLY_SURFACE,
    CHANNEL_REPLY_SURFACE,
    SESSION_ID,
    MemoryChannelAccessRegistry,
    assert_member_trigger,
    channel_state,
    command_outcome,
    drain,
    make_command_dispatcher,
    make_completed_run,
    make_conversation,
    make_engine,
)

_ADDRESS = SessionAddress(project_id=None, agent_id="assistant", session_id=SESSION_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["text", "caption", "companion", "context", "command"])
async def test_group_key_is_refused_before_admission(tmp_path: Path, source: str) -> None:
    key = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
    engine, _sessions, trigger, transport = make_engine(tmp_path, response_mode="all")
    group = make_conversation(kind="group", mentioned_bot=True, message_id="10")
    context = (
        [(make_conversation(kind="group", message_id="9"), key)] if source == "context" else ()
    )
    if source in {"caption", "companion"}:
        accepted = await engine.handle_inbound_media(
            group,
            (
                SimpleNamespace(caption=None),
                SimpleNamespace(caption=key if source == "caption" else None),
            ),
            message_ids=("10", "11"),
            companion_text=key if source == "companion" else None,
            companion_message_id="8",
        )
    else:
        message = {"text": key, "command": f"/secret TOKEN {key}", "context": "hello"}[source]
        accepted = await engine.handle_inbound_text(group, message, observed_context=context)
    assert not accepted
    trigger.assert_not_awaited()
    assert transport.sent and key not in str(transport.sent)
    expected_id = {"context": "9", "caption": "11", "companion": "8"}.get(source, "10")
    assert transport.deleted == [("12345", expected_id)]
    assert transport.sent_reply_targets == [None if expected_id == "10" else "10"]
    assert not engine._chat_queues
    await engine.stop()


def _observed_notes(chat_sessions: Any) -> list[str]:
    return [
        message.content
        for message in chat_sessions.get(_ADDRESS).load()
        if message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith("[channel-message] ")
    ]


@pytest.mark.asyncio
async def test_member_runs_carry_the_sender_and_keep_member_tool_access(tmp_path: Path) -> None:
    trigger_mock = AsyncMock(return_value=make_completed_run(output_text="ok"))
    access = MemoryChannelAccessRegistry()
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        trigger_run=trigger_mock,
        response_mode="all",
        access_registry=access,
    )

    await engine.handle_inbound_text(
        make_conversation(kind="group", user_display_name="Alice"), "hello"
    )
    await drain(engine, 12345)

    resolver = assert_member_trigger(
        trigger_mock,
        "assistant",
        "hello",
        SESSION_ID,
        sender=MessageSender(id="50", display_name="Alice", role="member"),
    )
    assert resolver("web_search") is None
    assert resolver("web_fetch") is None
    assert resolver("bash") is not None
    # A grant after ingress does not upgrade the admitted Run.
    access.admin_user_ids.add("50")
    assert resolver("bash") is not None
    await engine.stop()


@pytest.mark.asyncio
async def test_revoke_before_next_tool_call_limits_active_admin_run(
    tmp_path: Path,
) -> None:
    trigger_mock = AsyncMock(return_value=make_completed_run(output_text="ok"))
    access = MemoryChannelAccessRegistry(["50"])
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        trigger_run=trigger_mock,
        response_mode="all",
        access_registry=access,
    )

    await engine.handle_inbound_text(
        make_conversation(kind="group", user_display_name="Alice"),
        "hello",
    )
    await drain(engine, 12345)

    awaited = trigger_mock.await_args
    assert awaited is not None
    assert awaited.args == ("assistant", "hello", SESSION_ID)
    kwargs = dict(awaited.kwargs)
    assert kwargs.pop("sender") == MessageSender(id="50", display_name="Alice", role="admin")
    assert kwargs.pop("reply_surface") == CHANNEL_GROUP_REPLY_SURFACE
    assert "tool_restriction" not in kwargs
    assert kwargs.pop("run_kind") is RunKind.CHANNEL
    assert kwargs.pop("expected_session_generation_id")
    resolver = kwargs.pop("tool_denial_resolver")
    assert kwargs == {}
    assert resolver("bash") is None

    access.admin_user_ids.remove("50")

    assert resolver("bash") is not None
    assert resolver("web_search") is None
    await engine.stop()


@pytest.mark.asyncio
async def test_group_sender_role_follows_the_user_id_and_names_fall_back_to_it(
    tmp_path: Path,
) -> None:
    trigger_mock = AsyncMock(return_value=make_completed_run(output_text="ok"))
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        trigger_run=trigger_mock,
        response_mode="all",
        access_registry=MemoryChannelAccessRegistry(["50"]),
    )

    for user_id, display_name in ((50, "Same Name"), (51, "Same Name"), (52, None)):
        await engine.handle_inbound_text(
            make_conversation(kind="group", user_id=user_id, user_display_name=display_name),
            "message",
        )
        await drain(engine, 12345)

    assert [call.kwargs["sender"] for call in trigger_mock.await_args_list] == [
        MessageSender(id="50", display_name="Same Name", role="admin"),
        MessageSender(id="51", display_name="Same Name", role="member"),
        MessageSender(id="52", display_name="52", role="member"),
    ]
    await engine.stop()


@pytest.mark.asyncio
async def test_direct_message_triggers_without_sender_even_in_mention_mode(
    tmp_path: Path,
) -> None:
    trigger_mock = AsyncMock(return_value=make_completed_run(output_text="ok"))
    engine, chat_sessions, _trigger, _transport = make_engine(
        tmp_path, trigger_run=trigger_mock, observe_unaddressed=True
    )

    await engine.handle_inbound_text(
        make_conversation(kind="direct", user_display_name="Alice"), "hello"
    )
    await drain(engine, 12345)

    trigger_mock.assert_awaited_once_with(
        "assistant",
        "hello",
        SESSION_ID,
        sender=None,
        reply_surface=CHANNEL_REPLY_SURFACE,
        run_kind=RunKind.CHANNEL,
        expected_session_generation_id=chat_sessions.get(_ADDRESS).generation_id,
    )
    assert _observed_notes(chat_sessions) == []
    await engine.stop()


@pytest.mark.asyncio
async def test_group_participants_live_in_channel_state_not_session_metadata(
    tmp_path: Path,
) -> None:
    state = channel_state(tmp_path)
    engine, chat_sessions, _trigger, _transport = make_engine(
        tmp_path, observe_unaddressed=True, access_registry=state
    )

    for user_id, display_name in ((50, "Alice"), (51, "Bob"), (50, "Alice Renamed")):
        await engine.handle_inbound_text(
            make_conversation(kind="group", user_id=user_id, user_display_name=display_name),
            "hello everyone",
        )
    await drain(engine, 12345)
    await engine.stop()

    access = await state.access_state("tg-assistant")
    [group] = access["groups"]
    assert group["access_scope_id"] == "12345"
    assert [
        (participant["user_id"], participant["display_name"], participant["role"])
        for participant in group["participants"]
    ] == [("50", "Alice Renamed", "member"), ("51", "Bob", "member")]
    metadata = chat_sessions.get_metadata(_ADDRESS)
    assert not {"participants", "conversation_kind", "active_session_id"} & metadata.keys()


@pytest.mark.asyncio
async def test_an_observed_message_on_a_known_conversation_writes_only_its_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, chat_sessions, _trigger, _transport = make_engine(tmp_path, observe_unaddressed=True)
    database = chat_sessions._store.database
    original = database.write
    writes: list[object] = []

    def counted(fn, **kwargs):  # type: ignore[no-untyped-def]
        writes.append(fn)
        return original(fn, **kwargs)

    monkeypatch.setattr(database, "write", counted)

    # The first message creates the Session with its channel context in one write.
    await engine.handle_inbound_text(
        make_conversation(kind="group", user_display_name="Alice"), "hello everyone"
    )
    await drain(engine, 12345)
    assert len(writes) == 2
    for user_id, display_name in ((50, "Alice"), (51, "Bob")):
        writes.clear()
        await engine.handle_inbound_text(
            make_conversation(kind="group", user_id=user_id, user_display_name=display_name),
            "hello again",
        )
        await drain(engine, 12345)
        # Participants are Channel state, so even a new sender writes only the note.
        assert len(writes) == 1
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("match_timed_out", [False, True])
async def test_group_unaddressed_text_is_dropped_in_mention_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, match_timed_out: bool
) -> None:
    command_dispatcher = make_command_dispatcher()
    engine, chat_sessions, trigger_mock, transport = make_engine(
        tmp_path, command_dispatcher=command_dispatcher, mention_patterns=["hello"]
    )
    text = "everyone"
    if match_timed_out:
        monkeypatch.setattr(_conversation_access, "_MENTION_MATCH_SECONDS", 0.0)
        text = "hello everyone"

    await engine.handle_inbound_text(make_conversation(kind="group"), text)
    await drain(engine, 12345)

    trigger_mock.assert_not_awaited()
    command_dispatcher.execute.assert_not_awaited()
    assert transport.sent == []
    # Dropped messages must not create a Session either.
    assert not chat_sessions.exists(_ADDRESS)
    await engine.stop()


@pytest.mark.asyncio
async def test_group_unaddressed_text_is_observed_as_a_sanitized_note(tmp_path: Path) -> None:
    command_dispatcher = make_command_dispatcher()
    engine, chat_sessions, trigger_mock, transport = make_engine(
        tmp_path,
        command_dispatcher=command_dispatcher,
        observe_unaddressed=True,
    )

    await engine.handle_inbound_text(
        make_conversation(kind="group", user_id="|50]\r", user_display_name="[Alice]\n|"),
        "hello\nworld",
    )
    await drain(engine, 12345)

    assert _observed_notes(chat_sessions) == ["[channel-message] [Alice|50|member]: hello\nworld"]
    trigger_mock.assert_not_awaited()
    command_dispatcher.execute.assert_not_awaited()
    assert transport.sent == []
    metadata = chat_sessions.get_metadata(_ADDRESS)
    assert metadata["last_reply_target"] == {
        "channel_id": "tg-assistant",
        "platform_target": "12345",
    }
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mentioned_bot", "is_reply_to_bot", "text"),
    [
        (True, False, "hello bot"),
        (False, True, "hello bot"),
        (False, False, "Hey VBOT, status?"),
    ],
    ids=["mention", "reply-to-bot", "wake-word-any-case"],
)
async def test_addressed_group_text_triggers_a_run_in_mention_mode(
    tmp_path: Path, mentioned_bot: bool, is_reply_to_bot: bool, text: str
) -> None:
    trigger_mock = AsyncMock(return_value=make_completed_run(output_text="ok"))
    engine, chat_sessions, _trigger, transport = make_engine(
        tmp_path,
        trigger_run=trigger_mock,
        mention_patterns=[r"\bvbot\b"],
        observe_unaddressed=True,
        admin_user_ids=["99"],
    )

    await engine.handle_inbound_text(
        make_conversation(
            kind="group", mentioned_bot=mentioned_bot, is_reply_to_bot=is_reply_to_bot
        ),
        text,
    )
    await drain(engine, 12345)

    # A member's addressed message starts a normal Run, not an observation.
    trigger_mock.assert_awaited_once()
    assert transport.sent_texts == ["ok"]
    assert _observed_notes(chat_sessions) == []
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "admin_user_ids", "response_mode", "dispatched"),
    [
        ("group", ["50"], "mention", True),
        ("group", ["99"], "mention", False),
        ("group", ["99"], "all", False),
        ("direct", ["99"], "mention", True),
    ],
    ids=["group-admin", "group-member", "group-member-all-mode", "direct-message"],
)
async def test_group_commands_require_an_admin_sender(
    tmp_path: Path,
    kind: str,
    admin_user_ids: list[str],
    response_mode: str,
    dispatched: bool,
) -> None:
    command_dispatcher = make_command_dispatcher(result=command_outcome("stop", "Run cancelled."))
    engine, chat_sessions, trigger_mock, transport = make_engine(
        tmp_path,
        command_dispatcher=command_dispatcher,
        admin_user_ids=admin_user_ids,
        response_mode=response_mode,
        observe_unaddressed=True,
    )

    await engine.handle_inbound_text(make_conversation(kind=kind, user_id=50), "/stop")
    await drain(engine, 12345)

    trigger_mock.assert_not_awaited()
    if dispatched:
        command_dispatcher.execute.assert_awaited_once()
        assert transport.sent_texts == ["Run cancelled."]
    else:
        # A denied Command is neither dispatched nor observed, and creates no Session.
        command_dispatcher.execute.assert_not_awaited()
        assert transport.sent == []
        assert not chat_sessions.exists(_ADDRESS)
    await engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "selected", "all"])
async def test_member_tool_policy_freezes_at_ingress_and_rechecks_live(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = MemoryChannelAccessRegistry()
    access.member_tools["12345"] = ToolAccess(
        mode=mode, allowed=("mcp_blender",) if mode == "selected" else ()
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def complete(*args: Any, **kwargs: Any) -> Any:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return make_completed_run(output_text="ok")

    trigger = AsyncMock(side_effect=complete)
    tools = ToolRegistry()
    tools.register(
        "mcp_blender", "Blender", {"type": "object"}, Mock(), catalog_refresh=AsyncMock()
    )

    def register_action(name: str) -> None:
        tools.register(
            name,
            "Blender action",
            {"type": "object"},
            Mock(),
            activation="follows",
            activation_source="mcp_blender",
            deferred=True,
            catalog_visible=False,
        )

    register_action("read_scene")
    scans = Mock(wraps=tools.list_tools)
    monkeypatch.setattr(tools, "list_tools", scans)
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        response_mode="all",
        access_registry=access,
        trigger_run=trigger,
        tool_catalog=member_tool_catalog(tools),
    )
    try:
        await engine.handle_inbound_text(make_conversation(kind="group"), "first")
        await entered.wait()
        await engine.handle_inbound_text(make_conversation(kind="group"), "queued")
        # Expanding policy after ingress cannot upgrade waiting work.
        access.member_tools["12345"] = ToolAccess(mode="all")
        release.set()
        await drain(engine, 12345)
        assert trigger.await_count == 2
        for admitted in trigger.await_args_list:
            kwargs = admitted.kwargs
            deny = kwargs["tool_denial_resolver"]
            assert (deny("mcp_blender") is None) == (mode != "none")
            assert (deny("read_scene") is None) == (mode != "none")
            assert (deny("write") is None) == (mode == "all")
            if mode == "none":
                assert kwargs["tool_restriction"] == ()
            elif mode == "selected":
                assert set(kwargs["tool_restriction"]) == {"mcp_blender", "read_scene"}
                assert deny("write") == (
                    "Tool access denied for this group request. "
                    "Allowed by group access: mcp_blender."
                )
            else:
                assert "tool_restriction" not in kwargs
        if mode == "selected":
            # Multiple action and source checks share a snapshot. A refresh
            # can revoke an action, but cannot widen the admitted Run.
            scans.assert_called_once()
            access.member_tools["12345"] = ToolAccess(mode="selected", allowed=("mcp_blender",))
            deny = trigger.await_args_list[-1].kwargs["tool_denial_resolver"]
            assert deny("read_scene") is None
            tools.unregister("read_scene")
            register_action("new_action")
            assert deny("read_scene") is not None
            assert deny("new_action") is not None
            assert deny("mcp_blender") is None
            await engine.handle_inbound_text(make_conversation(kind="group"), "after refresh")
            await drain(engine, 12345)
            refreshed = trigger.await_args_list[-1].kwargs
            assert "new_action" in refreshed["tool_restriction"]
            assert refreshed["tool_denial_resolver"]("new_action") is None
            assert scans.call_count == 2
        access.member_tools["12345"] = ToolAccess(mode="none")
        for admitted in trigger.await_args_list:
            deny = admitted.kwargs["tool_denial_resolver"]
            assert deny("mcp_blender") is not None
        # A grant after admission also cannot turn member work into admin work.
        access.admin_user_ids.add("50")
        deny = trigger.await_args_list[-1].kwargs["tool_denial_resolver"]
        assert (deny("write") is None) == (mode == "all")
    finally:
        release.set()
        await engine.stop()


@pytest.mark.asyncio
async def test_admitted_group_work_follows_revocations_after_scope_migration(
    tmp_path: Path,
) -> None:
    state = channel_state(tmp_path)
    await state.set_member_tools("tg-assistant", {"mode": "all"})
    await state.set_member_tools("tg-assistant", {"mode": "all"}, "12345")
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    engine, _sessions, _trigger, _transport = make_engine(
        tmp_path,
        response_mode="all",
        access_registry=state,
        trigger_run=trigger,
    )
    try:
        await engine.handle_inbound_text(make_conversation(kind="group"), "hello")
        await drain(engine, 12345)
        assert trigger.await_args is not None
        deny = trigger.await_args.kwargs["tool_denial_resolver"]
        assert deny("bash") is None
        state.migrate_group_access("tg-assistant", "12345", "67890")
        await state.set_member_tools("tg-assistant", {"mode": "none"}, "67890")
        assert deny("bash") is not None
        assert deny("web_fetch") is not None
        # Another migration keeps the oldest admitted scope attached too.
        state.migrate_group_access("tg-assistant", "67890", "99999")
        assert deny("bash") is not None
        await state.set_member_tools(
            "tg-assistant", {"mode": "selected", "allowed": ["read"]}, "99999"
        )
        assert deny("read") is None
        assert deny("bash") is not None
    finally:
        await engine.stop()
