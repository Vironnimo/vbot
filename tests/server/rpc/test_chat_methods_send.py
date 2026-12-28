"""``chat.send``, ``chat.stream`` and ``chat.edit``: accessor submission contracts.

Both chat methods share one submission path (address, content, ``@``-mentions,
current-Session pointer, Queue fallback); ``chat.send`` then waits for the Run
while ``chat.stream`` returns its SSE location. Fast tests drive the RPC with a
recording chat loop; the real-stack tests prove the pipeline end to end.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]

from core.chat import ReplySurface
from core.chat.content_blocks import FileBlock, FileMentionBlock, MediaBlock, TextBlock
from core.sessions import SessionAddress
from core.tools import FileReadState, register_read_tool, tool_success
from server.access import bound_principal
from server.access._principal import HOST
from server.app import create_app
from tests.server.rpc.chat_methods_test_support import (
    CurrentSessionAgents,
    _RecordingLoop,
    bridged_run_ids,
    call,
    chat_state,
    finished_run,
    resource_changes,
)
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    StubAgent,
    StubProject,
    StubRuntime,
    make_state,
)

WEBUI = ReplySurface.webui()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_session", [False, True])
async def test_submission_identity_replays_before_file_expansion_or_session_creation(
    monkeypatch: pytest.MonkeyPatch, new_session: bool
) -> None:
    from unittest.mock import AsyncMock

    expand = AsyncMock(side_effect=lambda _state, _address, content, *_args, **_kwargs: content)
    monkeypatch.setattr("server.rpc.chat_methods._expand_content_file_mentions", expand)
    loop = _RecordingLoop()
    state = chat_state(loop)
    params = {
        "agent_id": "builder",
        "content": "Inspect @notes.md",
        "input_id": "input-once",
        "file_mentions": ["notes.md"],
        "expected_file_root": "/original",
        **({"new_session": {"session_id": "s1"}} if new_session else {"session_id": "s1"}),
    }
    first = await call(state, "chat.stream", **params)
    second = await call(state, "chat.send", **dict(reversed(list(params.items()))))

    assert first["ok"] is second["ok"] is True
    assert first["result"]["input_id"] == second["result"]["input_id"] == "input-once"
    assert first["result"]["run_id"] == second["result"]["run_id"]
    assert len(loop.start_calls) == len(loop.submission_calls) == expand.await_count == 1

    conflict = await call(state, "chat.stream", **{**params, "content": "Different input"})
    assert conflict["error"]["code"] == "input_conflict"
    assert len(loop.start_calls) == expand.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_duplicate_submission_reports_live_queue_or_retained_receipt(busy: bool) -> None:
    loop = _RecordingLoop(busy=busy)
    state = chat_state(loop)
    params = {
        "agent_id": "builder",
        "session_id": "s1",
        "content": "Once",
        "input_id": "input-once",
    }
    first = await call(state, "chat.stream", **params)
    if busy:
        replay = await call(state, "chat.stream", **params)
        assert replay["result"]["item"]["id"] == first["result"]["item"]["id"]
        assert len(loop.queue_calls) == 1
    receipt = loop.submissions["input-once"]
    receipt.run = receipt.queued_item = None
    receipt.record.state = "removed" if busy else "run"
    receipt.record.live = False

    replay = await call(state, "chat.stream", **params)
    assert replay["result"] == {
        "accepted": True,
        "input_id": "input-once",
        "agent_id": "builder",
        "session_id": "s1",
        "session_available": False,
        "input_state": receipt.record.state,
        **({"run_id": receipt.record.run_id} if receipt.record.run_id else {}),
    }
    assert len(loop.submission_calls) == 1


# ---------------------------------------------------------------------------
# Submission path (recording chat loop)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_moved_queued_receipt_uses_canonical_address_but_no_queue_projection() -> None:
    loop = _RecordingLoop(busy=True)
    state = chat_state(loop)
    params = {
        "agent_id": "builder",
        "session_id": "s1",
        "content": "Once",
        "input_id": "input-once",
    }
    first = await call(state, "chat.stream", **params)
    assert first["result"]["queued"] is True
    record = loop.submissions["input-once"].record
    record.address = SessionAddress("project", "target", "s2")
    record.generation_id = "first-generation"
    replay = await call(state, "chat.send", **params)
    assert replay["result"] == {
        "accepted": True,
        "input_id": "input-once",
        "agent_id": "target@project",
        "session_id": "s2",
        "session_available": True,
        "session_moved": True,
        "generation_id": "first-generation",
        "input_state": "queued",
    }
    assert len(loop.submission_calls) == len(loop.queue_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "agent_address", "agent_id", "project_id", "surface"),
    [
        ("chat.send", "builder", "builder", None, None),
        ("chat.send", "builder@vbot", "builder", "vbot", WEBUI),
        ("chat.stream", "tester", "tester", None, None),
        ("chat.stream", "tester@vbot", "tester", "vbot", ReplySurface.tui()),
        ("chat.stream", "tester", "tester", None, ReplySurface.cli()),
        ("chat.send", "builder", "builder", None, ReplySurface.tui()),
    ],
)
async def test_submission_starts_the_run_for_the_addressed_agent(
    method: str,
    agent_address: str,
    agent_id: str,
    project_id: str | None,
    surface: ReplySurface | None,
) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)

    params = {} if surface is None else {"reply_surface": surface.kind}
    response = await call(
        state, method, agent_id=agent_address, session_id="s1", content="hi", **params
    )

    assert loop.start_calls == [
        {
            "agent_id": agent_id,
            "content": "hi",
            "session_id": "s1",
            "reply_surface": surface or WEBUI,
            "project_id": project_id,
            "file_reads": [],
        }
    ]
    result = response["result"]
    if method == "chat.send":
        assert result["status"] == "completed"
        assert result["message"]["content"] == "Done"
        assert "sse_url" not in result
    else:
        assert result["sse_url"] == f"/api/runs/{result['run_id']}/events"
        assert "message" not in result
    assert await bridged_run_ids(state) == {result["run_id"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.send", "chat.stream"])
async def test_submission_parses_content_blocks_and_forwards_the_input_origin(
    method: str,
) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)

    await call(
        state,
        method,
        agent_id="coder",
        session_id="s1",
        content=[
            {"type": "text", "text": "Please inspect these."},
            {
                "type": "media",
                "attachment_id": "att-123",
                "filename": "screen.png",
                "media_type": "image/png",
            },
            {
                "type": "file",
                "attachment_id": "att-456",
                "filename": "report.pdf",
                "media_type": "application/pdf",
            },
        ],
        input_origin="speech_transcription",
    )

    assert loop.start_calls == [
        {
            "agent_id": "coder",
            "session_id": "s1",
            "content": [
                TextBlock(type="text", text="Please inspect these."),
                MediaBlock(
                    type="media",
                    attachment_id="att-123",
                    filename="screen.png",
                    media_type="image/png",
                ),
                FileBlock(
                    type="file",
                    attachment_id="att-456",
                    filename="report.pdf",
                    media_type="application/pdf",
                ),
            ],
            "input_origin": "speech_transcription",
            "reply_surface": WEBUI,
            "project_id": None,
            "file_reads": [],
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named_field"),
    [
        ("chat.send", {"session_id": "s1", "dry_run": True}, "dry_run"),
        ("chat.send", {"session_id": "s1", "file_reads": []}, "file_reads"),
        ("chat.stream", {"session_id": "s1", "reply_surface": "channel"}, "reply_surface"),
        ("chat.stream", {"session_id": "s1", "reply_surface": None}, "reply_surface"),
        ("chat.stream", {"new_session": {}, "dry_run": True}, "dry_run"),
        (
            "chat.send",
            {"session_id": "s1", "expected_generation_id": None},
            "expected_generation_id",
        ),
        (
            "chat.stream",
            {"new_session": {}, "expected_generation_id": "gen1"},
            "expected_generation_id",
        ),
        ("chat.send", {"session_id": "s1", "content": 123}, None),
        *[
            ("chat.stream", {"session_id": "s1", "ui_context": value}, "params.ui_context")
            for value in (
                {},
                {"view": "settings", "value": "do not capture arbitrary fields"},
                {"view": "settings", "options": ["x"] * 33},
                {"view": "settings", "options": ["x" * 256] * 32},
                {"view": "settings", "field": ["x"]},
                {"view": "settings", "docs": "references/../SKILL.md"},
                {"view": "settings", "docs": "references/missing.md"},
                {"view": "settings", "docs": ["references/configuration.md"]},
            )
        ],
        *[
            ("chat.stream", {"session_id": "s1", "input_id": value}, "input_id")
            for value in (None, True, "", " ", "has space", "a" * 129)
        ],
        (
            "chat.stream",
            {"session_id": "s1", "content": "Hi", "input_origin": "paste"},
            "input_origin",
        ),
        (
            "chat.stream",
            {"new_session": {}, "content_mode": "message", "content": "/secret EXAMPLE test-value"},
            "Secret",
        ),
        ("chat.stream", {"new_session": {}, "content_mode": None}, "content_mode"),
        ("chat.send", {"session_id": "s1", "content_mode": "automatic"}, "content_mode"),
        (
            "chat.stream",
            {"session_id": "s1", "steer": True, "input_origin": "live_voice"},
            "steer",
        ),
        (
            "chat.stream",
            {"session_id": "s1", "steer": True, "expected_generation_id": "g1"},
            "steer",
        ),
        (
            "chat.stream",
            {
                "session_id": "s1",
                "steer": "false",
                "input_origin": "live_voice",
                "expected_generation_id": "g1",
            },
            "steer",
        ),
        (
            "chat.stream",
            {
                "new_session": {},
                "content": "/new",
                "input_origin": "live_voice",
                "content_mode": "command",
            },
            "Live voice",
        ),
        ("chat.send", {"agent_id": "builder@bad project", "session_id": "s1"}, None),
        # Exactly one target: an existing Session or a new one.
        ("chat.send", {}, "exactly one of session_id"),
        ("chat.stream", {"session_id": "s1", "new_session": {}}, "exactly one of session_id"),
        ("chat.send", {"new_session": "yes"}, "params.new_session must be an object"),
        ("chat.send", {"new_session": {"title": "Plan"}}, "params.new_session"),
        *[
            ("chat.stream", {"new_session": {"session_id": value}}, "params.new_session.session_id")
            for value in (None, 1, "", "../session", "_session", "a" * 129)
        ],
        (
            "chat.stream",
            {"new_session": {"agent_overrides": {"speed": 1}}},
            "params.new_session.agent_overrides has unsupported fields: speed",
        ),
        (
            "chat.send",
            {"new_session": {"agent_overrides": {"model": None}}},
            "params.new_session.agent_overrides values must not be null",
        ),
        ("chat.stream", {"new_session": {"ephemeral": "yes"}}, "params.new_session.ephemeral"),
        ("chat.stream", {"new_session": {"fast_mode": "yes"}}, "params.new_session.fast_mode"),
        # A command creates its Session through its own path, which would keep it.
        (
            "chat.stream",
            {"new_session": {"ephemeral": True}, "content": "/status"},
            "Ephemeral Session",
        ),
        # Widget values: a short list of {widget_id, state} for an existing Session.
        *[
            ("chat.send", {"session_id": "s1", "widget_states": value}, "params.widget_states")
            for value in (
                [],
                {"widget_id": "res_a", "state": {}},
                [{"widget_id": "res_a"}],
                [{"widget_id": "../a", "state": {}}],
                [{"widget_id": "res_a", "state": [1]}],
                [{"widget_id": "res_a", "state": {"text": "x" * 9000}}],
                [{"widget_id": "res_a", "state": {}}, {"widget_id": "res_a", "state": {}}],
                [{"widget_id": f"res_{index}", "state": {}} for index in range(9)],
            )
        ],
    ],
)
async def test_submission_rejects_malformed_params_before_starting_anything(
    method: str, params: JsonObject, named_field: str | None
) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)

    response = await call(state, method, **({"agent_id": "coder", "content": "hi"} | params))

    assert response["ok"] is False
    assert response["error"]["code"] == "invalid_request"
    if named_field is not None:
        assert named_field in response["error"]["message"]
    assert loop.start_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("new_session", [False, True])
async def test_send_snapshots_mentioned_files_into_the_content(
    tmp_path: Path, new_session: bool
) -> None:
    # An @-mentioned file is snapshotted before the loop sees the content: the
    # string message becomes blocks (original text first, then the snapshot),
    # and its captured stamp is passed to canonical input admission.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "notes.md").write_text("snapshot body", encoding="utf-8")
    file_state = FileReadState()
    loop = _RecordingLoop()
    state = chat_state(
        loop,
        projects=SimpleNamespace(get=lambda project_id: SimpleNamespace(cwd="")),
        agent_resolver=SimpleNamespace(
            resolve_agent=lambda project_id, agent_id, **_: SimpleNamespace(
                workspace=str(workspace)
            ),
            resolve_working_project=lambda project_id, agent, **_: None,
        ),
        storage=SimpleNamespace(data_dir=str(tmp_path)),
        file_read_state=file_state,
    )
    params = {
        "agent_id": "builder",
        "content": "look at @notes.md",
        "file_mentions": ["notes.md"],
        **({"new_session": {"session_id": "s1"}} if new_session else {"session_id": "s1"}),
    }
    original = str(workspace.resolve())
    changed = await call(state, "chat.send", expected_file_root=str(tmp_path), **params)
    assert changed["error"]["data"]["reason"] == "file_root_changed"
    missing = await call(
        state,
        "chat.stream",
        expected_file_root=original,
        **{**params, "file_mentions": ["notes.md", "removed.md"]},
    )
    assert missing["error"]["data"] == {"reason": "file_unavailable", "path": "removed.md"}
    assert not loop.start_calls
    await call(state, "chat.send", expected_file_root=original, **params)

    content = loop.start_calls[0]["content"]
    assert content[0] == TextBlock(type="text", text="look at @notes.md")
    assert isinstance(content[1], FileMentionBlock)
    assert content[1].status == "inlined"
    assert content[1].text == "snapshot body"
    target = (workspace / "notes.md").resolve()
    assert loop.start_calls[0]["file_reads"] == [(target, file_state.stamp(target))]
    # A public address alone never acquires read authority before admission.
    assert file_state.check_stale("s1", target) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "agent_id", "current_session_id", "busy", "side_chat", "marked"),
    [
        pytest.param("chat.send", "builder", "", False, False, True, id="send"),
        pytest.param("chat.stream", "builder", "", True, False, True, id="queued-stream"),
        pytest.param("chat.edit", "builder", "", False, False, True, id="edit"),
        pytest.param("chat.send", "builder", "s1", False, False, False, id="already-current"),
        pytest.param("chat.send", "builder@vbot", "", False, False, False, id="project-agent"),
        pytest.param("chat.stream", "builder", "parent", True, True, False, id="queued-side-chat"),
        pytest.param("chat.edit", "builder", "parent", False, True, False, id="edited-side-chat"),
    ],
)
async def test_user_message_makes_the_identity_session_current(
    method: str, agent_id: str, current_session_id: str, busy: bool, side_chat: bool, marked: bool
) -> None:
    # A restart re-opens the Session the user last wrote to, even when the
    # message was queued. Re-marking an already current Session would tear down
    # the chat view in every window, and project agents have no pointer.
    agents = CurrentSessionAgents(current_session_id)
    state = chat_state(_RecordingLoop(busy=busy), agents=agents)
    if side_chat:
        state.runtime.chat_sessions.metadata["side_chat"] = True
    params: JsonObject = {"agent_id": agent_id, "session_id": "s1", "content": "hi"}
    if method == "chat.edit":
        params["message_id"] = "message-1"

    response = await call(state, method, **params)

    assert response["ok"] is True
    assert agents.updates == ([("builder", "s1")] if marked else [])
    assert resource_changes(state, "agents") == ([{"kind": "agents"}] if marked else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "origin", "surface"),
    [("chat.send", None, "webui"), ("chat.stream", "speech_transcription", "tui")],
)
async def test_busy_session_queues_the_message_and_signals_the_queue(
    method: str, origin: str | None, surface: str
) -> None:
    loop = _RecordingLoop(busy=True)
    state = chat_state(loop)
    params: JsonObject = {
        "agent_id": "builder@vbot",
        "session_id": "s1",
        "content": "Queued",
        "reply_surface": surface,
    }
    if origin is not None:
        params["input_origin"] = origin

    response = await call(state, method, **params)

    item = loop.queued_items[0]
    assert response == {
        "ok": True,
        "result": {
            "queued": True,
            "session_id": "s1",
            "item": item.to_dict(),
            "input_id": loop.submission_calls[0]["input_id"],
        },
    }
    expected_origin = {} if origin is None else {"input_origin": origin}
    assert loop.queue_calls == [
        {
            "agent_id": "builder",
            "content": "Queued",
            "file_reads": [],
            "session_id": "s1",
            **expected_origin,
            "reply_surface": ReplySurface.tui() if surface == "tui" else WEBUI,
            "project_id": "vbot",
        }
    ]
    assert resource_changes(state, "queue") == [
        {
            "kind": "queue",
            "scope": {"agent_id": "builder", "project_id": "vbot", "session_id": "s1"},
        }
    ]
    # The Run the item starts later reaches the event bus like a direct start.
    dequeued = finished_run("run-dequeued", project_id="vbot")
    item.future.set_result(dequeued)
    assert await bridged_run_ids(state) == {"run-dequeued"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.send", "chat.stream"])
async def test_enqueue_that_wins_the_idle_race_returns_the_started_run(method: str) -> None:
    state = chat_state(_RecordingLoop(busy=True, queued_run=finished_run("run-race")))

    response = await call(state, method, agent_id="builder", session_id="s1", content="hi")

    result = response["result"]
    assert result["run_id"] == "run-race"
    assert "queued" not in result
    if method == "chat.send":
        assert result["message"]["content"] == "Done"
    else:
        assert result["sse_url"] == "/api/runs/run-race/events"
    assert resource_changes(state, "queue") == []
    assert await bridged_run_ids(state) == {"run-race"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat.send", "chat.stream"])
async def test_cancelled_enqueue_is_a_run_cancelled_error(method: str) -> None:
    state = chat_state(_RecordingLoop(busy=True, cancel_queued=True))

    response = await call(state, method, agent_id="agent-1", session_id="s1", content="hi")

    assert response["ok"] is False
    assert response["error"]["code"] == "run_cancelled"
    assert "queued-1" in response["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["webui", "tui"])
async def test_edit_starts_an_idle_run(surface: str) -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)

    response = await call(
        state,
        "chat.edit",
        agent_id="agent-1@vbot",
        session_id="session-1",
        message_id="message-1",
        content="edited request",
        reply_surface=surface,
    )

    assert response["result"]["run_id"] == "run-edit"
    assert response["result"]["sse_url"] == "/api/runs/run-edit/events"
    assert loop.edit_calls == [
        {
            "agent_id": "agent-1",
            "content": "edited request",
            "session_id": "session-1",
            "message_id": "message-1",
            "reply_surface": ReplySurface.tui() if surface == "tui" else WEBUI,
            "project_id": "vbot",
        }
    ]
    assert await bridged_run_ids(state) == {"run-edit"}


@pytest.mark.asyncio
async def test_edit_of_a_busy_session_is_rejected_without_queueing() -> None:
    loop = _RecordingLoop(busy=True)
    state = chat_state(loop)

    response = await call(
        state,
        "chat.edit",
        agent_id="agent-1",
        session_id="session-1",
        message_id="message-1",
        content="edited request",
    )

    assert response["ok"] is False
    assert response["error"]["code"] == "active_run"
    assert loop.queue_calls == []


# ---------------------------------------------------------------------------
# Real stack: chat loops, Run manager, Sessions database
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["retained-run", "after-restart"])
async def test_exact_receipt_follows_the_same_generation_after_a_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter()
    state = make_state(tmp_path, adapter)
    sessions = state.runtime.chat_sessions
    original = sessions.create("coder", session_id="session-one")
    destination = SessionAddress("vbot", "writer", original.id)
    request = {
        "agent_id": "coder",
        "session_id": original.id,
        "expected_generation_id": original.generation_id,
        "input_id": "send-once",
        "content": "Keep this with the original Session.",
    }
    first = await call(state, "chat.stream", **request)
    assert first["ok"], first
    run_id = first["result"]["run_id"]
    await state.chat_runs.get(run_id).wait()
    moved = await sessions.move(original.address, destination)
    replacement = sessions.create("coder", session_id=original.id)

    if restart:
        sessions.close()
        state = make_state(tmp_path, StubAdapter())
        sessions = state.runtime.chat_sessions
    try:
        for method in ("chat.stream", "chat.send"):
            receipt = await call(state, method, **request)
            assert receipt["ok"], receipt
            assert receipt["result"] == {
                "accepted": True,
                "input_id": request["input_id"],
                "agent_id": "writer@vbot",
                "session_id": original.id,
                "session_available": True,
                "session_moved": True,
                "generation_id": original.generation_id,
                "input_state": "started",
                "run_id": run_id,
            }
        changed_request = await call(
            state, "chat.stream", **{**request, "content": "Changed content"}
        )
        assert changed_request["error"]["code"] == "input_conflict"
        new_input = await call(state, "chat.stream", **{**request, "input_id": "not-accepted"})
        assert not new_input["ok"]
        assert new_input["error"]["code"] == "domain_error"
        assert not sessions.get(replacement.address).load()
        assert [
            message.content
            for message in sessions.get(destination).load()
            if message.role == "user"
        ] == [request["content"]]
        assert len(adapter.requests) == 1
        assert moved.generation_id == original.generation_id
        await sessions.archive(destination)
        unavailable = await call(state, "chat.stream", **request)
        assert not unavailable["ok"]
        assert unavailable["error"]["code"] == "domain_error"
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_send_waits_for_the_run_and_returns_its_settled_ending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter(
        [
            {
                "content": None,
                "reasoning_meta": {"secret": "opaque"},
                "tool_calls": [
                    {"id": "call_read", "name": "read", "arguments": {"path": "note.txt"}}
                ],
            },
            {
                "content": "Read the file",
                "reasoning": "Readable thinking",
                "reasoning_meta": {"secret": "opaque"},
                "tool_calls": None,
            },
        ]
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, adapter)
    register_read_tool(
        state.runtime.tools,
        attachment_store=None,
        speech_service=None,
        file_state=FileReadState(),
        speech_max_size_bytes=20_971_520,
    )
    state.runtime.agents.update("coder", workspace=str(tmp_path / "workspace"))
    workspace = Path(state.runtime.agents.get("coder").workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    workspace.joinpath("note.txt").write_text("rpc content", encoding="utf-8")
    state.runtime.chat_sessions.create("coder", session_id="session-one")

    response = await call(
        state, "chat.send", agent_id="coder", session_id="session-one", content="Read note"
    )

    result = response["result"]
    assert result["status"] == "completed"
    assert result["message"]["content"] == "Read the file"
    assert result["message"]["reasoning"] == "Readable thinking"
    assert "reasoning_meta" not in str(result)
    # A finished Run keeps only its settled ending; the Tool step is in History
    # (the live timeline with its Tool events: tests/server/test_sse.py).
    assert [
        event["type"] for event in result["events"] if event["type"] != "provider_request_status"
    ] == ["reasoning", "assistant_output", "model_step_usage", "run_completed"]
    history = state.runtime.chat_sessions.get(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
    ).load()
    [tool_message] = [message for message in history if message.role == "tool"]
    assert json.loads(str(tool_message.content))["data"] == {"content": "1| rpc content"}


@pytest.mark.asyncio
async def test_stream_returns_the_running_run_without_waiting_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "content_delta", "text": "Streamed response"},
            {"type": "finish", "reason": "stop"},
        ],
        block=True,
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, adapter)
    state.runtime.chat_sessions.create("coder", session_id="session-one")

    response = await call(
        state, "chat.stream", agent_id="coder", session_id="session-one", content="Hi"
    )
    await adapter.request_started.wait()

    result = response["result"]
    assert result["status"] == "running"
    assert result["sse_url"] == f"/api/runs/{result['run_id']}/events"
    assert len(adapter.stream_requests) == 1
    adapter.release.set()
    final_message = await state.chat_runs.get(result["run_id"]).wait()
    assert final_message.content == "Streamed response"


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_cli", [False, True])
@pytest.mark.parametrize(
    "choice", [{"permission_profile": "full_access"}, {"refuse_approvals": False}]
)
async def test_a_non_operator_cannot_choose_a_new_sessions_profile(
    tmp_path: Path, agent_cli: bool, choice: dict[str, Any]
) -> None:
    state = make_state(tmp_path, StubAdapter())
    with bound_principal(HOST if agent_cli else None, agent_cli=agent_cli):
        error = await call(
            state,
            "chat.stream",
            agent_id="coder",
            content="Hi",
            new_session=choice,
        )
    assert error["error"]["code"] == "access_denied"
    assert not state.runtime.chat_sessions.list_addresses(None, agent_id="coder")


@pytest.mark.asyncio
async def test_send_to_a_missing_session_is_a_domain_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())

    response = await call(state, "chat.send", agent_id="coder", session_id="missing", content="Hi")

    assert response["ok"] is False
    assert response["error"]["code"] == "domain_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "requested_id", "ephemeral"),
    [
        ("chat.send", None, False),
        ("chat.send", "client-first-send", False),
        ("chat.stream", None, False),
        ("chat.stream", "client-first-send", False),
        ("chat.stream", None, True),
    ],
)
async def test_new_session_is_created_with_its_first_message_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    requested_id: str | None,
    ephemeral: bool,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "content_delta", "text": "OK"},
            {"type": "finish", "reason": "stop"},
        ]
    )
    state = make_state(tmp_path, adapter)
    state.runtime.projects.add(StubProject("vbot", "vBot", str(tmp_path)))

    with bound_principal(HOST):
        response = await call(
            state,
            method,
            agent_id="coder",
            new_session={
                **({"session_id": requested_id} if requested_id else {}),
                "agent_overrides": {"model": "openai/gpt-4.1-mini"},
                "working_project_id": "vbot",
                "fast_mode": True,
                "permission_profile": "restricted",
                "refuse_approvals": True,
                **({"ephemeral": True} if ephemeral else {}),
            },
            content="Hi",
            reply_surface="tui",
        )

    result = response["result"]
    assert result["ephemeral"] is ephemeral
    session_id = result["session_id"]
    if requested_id:
        assert session_id == requested_id
    await state.chat_runs.get(result["run_id"]).wait()
    address = SessionAddress(project_id=None, agent_id="coder", session_id=session_id)
    sessions = state.runtime.chat_sessions
    assert [address.session_id for address in sessions.list_addresses(None, agent_id="coder")] == [
        session_id
    ]
    assert [
        message.content for message in sessions.get(address).load() if message.role == "user"
    ] == ["Hi"]
    # The first Run already uses the overrides, which stay on the Session.
    [request] = adapter.requests or adapter.stream_requests
    overrides = state.runtime.agent_resolver.session_overrides(address)
    assert (overrides.permission_profile, overrides.refuse_approvals) == ("restricted", True)
    assert state.runtime.agent_resolver.resolve_agent(
        None, "coder", session_id=session_id
    ).permission_rules.restricts
    assert request["model_id"] == "gpt-4.1-mini"
    assert any("terminal TUI" in str(message.get("content")) for message in request["messages"])
    assert state.runtime.agent_resolver.session_overrides(address).model == "openai/gpt-4.1-mini"
    # The Session works in the chosen Project for its whole life.
    assert sessions.metadata_value(address, "working_project_id") == "vbot"
    assert sessions.metadata_value(address, "fast_mode") is True
    # The Identity Agent's new Session becomes current, unless it is ephemeral:
    # the user keeps the conversation they had. Other windows list it (later
    # changes come from the Run itself).
    current = state.runtime.agents.get("coder").current_session_id
    assert (current == session_id) is not ephemeral
    assert sessions.metadata_value(address, "ephemeral") is (True if ephemeral else None)
    kinds = [change["kind"] for change in resource_changes(state)]
    assert kinds[0] == "sessions"
    assert (kinds[1] == "agents") is not ephemeral
    if requested_id:
        # A retry after a lost response must never submit the first message twice.
        retry = await call(
            state,
            method,
            agent_id="coder",
            new_session={"session_id": requested_id},
            content="Hi again",
        )
        assert retry["ok"] is False
        assert "already exists" in retry["error"]["message"]
        assert [
            message.content for message in sessions.get(address).load() if message.role == "user"
        ] == ["Hi"]
        assert len(adapter.requests or adapter.stream_requests) == 1


def _unusable_override(state: SimpleNamespace) -> JsonObject:
    state.runtime.agent_resolver.models.unusable.add("openai/gpt-4.1-mini")
    return {
        "agent_id": "coder",
        "new_session": {"agent_overrides": {"model": "openai/gpt-4.1-mini"}},
    }


def _unknown_agent(_state: SimpleNamespace) -> JsonObject:
    return {"agent_id": "ghost", "new_session": {}}


def _agent_without_model(state: SimpleNamespace) -> JsonObject:
    state.runtime.agents.update("coder", model="")
    return {"agent_id": "coder", "new_session": {}}


def _unknown_working_project(_state: SimpleNamespace) -> JsonObject:
    return {"agent_id": "coder", "new_session": {"working_project_id": "ghost"}}


def _team_working_project(_state: SimpleNamespace) -> JsonObject:
    return {"agent_id": "builder@vbot", "new_session": {"working_project_id": "other"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "code"),
    [
        pytest.param(_unusable_override, "invalid_request", id="unusable-override-model"),
        pytest.param(_unknown_agent, "agent_not_found", id="unknown-agent"),
        pytest.param(_agent_without_model, "domain_error", id="no-provider"),
        pytest.param(_unknown_working_project, "project_not_found", id="unknown-project"),
        pytest.param(_team_working_project, "invalid_request", id="team-agent-project"),
    ],
)
async def test_a_refused_message_for_a_new_session_leaves_no_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[[SimpleNamespace], JsonObject],
    code: str,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter()
    state = make_state(tmp_path, adapter)
    params = arrange(state)
    params["new_session"]["session_id"] = "client-first-send"

    response = await call(state, "chat.send", content="Hi", **params)

    assert response["ok"] is False
    assert response["error"]["code"] == code
    assert state.runtime.chat_sessions.list_addresses(None) == []
    assert state.runtime.agents.get("coder").current_session_id == ""
    assert resource_changes(state) == []
    assert adapter.requests == []


@pytest.mark.asyncio
async def test_specialist_input_carries_its_view_in_an_attributed_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(
        tmp_path, adapter, initial_agent=StubAgent(id="app-assistant", builtin="app_assistant")
    )
    sessions = state.runtime.chat_sessions
    address = sessions.create("app-assistant").address
    ui_context = {
        "view": "settings",
        "field": "server.timezone",
        "options": ["</system-reminder>"],
        "docs": "references/configuration.md",
    }
    params = {
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "content": "What does this do?",
        "ui_context": ui_context,
    }
    first = await call(state, "chat.stream", **params, input_id="specialist-message")
    run = state.chat_runs.get(first["result"]["run_id"])
    await adapter.request_started.wait()
    next_context = {"view": "chat", "field": "chat.queue", "docs": "references/chat.md"}
    try:
        queued = await call(
            state,
            "chat.stream",
            **{**params, "content": "And this one?", "ui_context": next_context},
        )
        assert queued["result"]["queued"]
        selected = await call(
            state,
            "chat.queue_steer",
            agent_id=address.agent_id,
            session_id=address.session_id,
            item_id=queued["result"]["item"]["id"],
        )
        assert selected["result"]["item"]["steering"]
    finally:
        adapter.release.set()
        await run.wait()
    retry = await call(state, "chat.stream", **params, input_id="specialist-message")
    assert first["result"]["run_id"] == retry["result"]["run_id"]
    messages = sessions.get(address).load_active()
    notes = [
        str(message.content)
        for message in messages
        if message.role == "note" and "server.timezone" in str(message.content)
    ]
    assert len(notes) == 1 and "</system-reminder>" not in notes[0]
    assert json.loads(notes[0].split("\n", 1)[1]) == ui_context
    assert [message.content for message in messages if message.role == "user"] == [
        params["content"],
        "And this one?",
    ]
    assert any(
        notes[0] in str(message["content"])
        for message in (adapter.requests or adapter.stream_requests)[0]["messages"]
    )
    assert any(
        "references/chat.md" in str(message["content"])
        for message in adapter.requests[-1]["messages"]
    )
    assert all(
        "references/chat.md" not in str(message["content"])
        for message in adapter.requests[0]["messages"]
    )
    state.runtime.agents.create("ordinary")
    ordinary = sessions.create("ordinary").address
    refused = await call(
        state,
        "chat.stream",
        **{**params, "agent_id": ordinary.agent_id, "session_id": ordinary.session_id},
    )
    assert refused["error"]["code"] == "domain_error"
    assert not sessions.get(ordinary).load_active()


@pytest.mark.asyncio
async def test_busy_session_queues_while_other_sessions_keep_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter()
    state = make_state(tmp_path, adapter)
    state.runtime.chat_sessions.create("coder", session_id="session-one")
    state.runtime.chat_sessions.create("coder", session_id="session-two")
    release = asyncio.Event()

    async def occupy(_run: Any) -> str:
        await release.wait()
        return "done"

    occupant = await state.chat_runs.start(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-one"), occupy
    )
    try:
        queued = await call(
            state, "chat.stream", agent_id="coder", session_id="session-one", content="Again"
        )
        parallel = await call(
            state, "chat.send", agent_id="coder", session_id="session-two", content="Parallel"
        )

        assert queued["result"]["queued"] is True
        item = queued["result"]["item"]
        assert item["content"] == "Again"
        assert item["id"]
        assert parallel["result"]["message"]["content"] == "OK"
        assert len(adapter.requests) == 1
        assert adapter.stream_requests == []
        assert resource_changes(state, "queue") == [
            {
                "kind": "queue",
                "scope": {"agent_id": "coder", "project_id": None, "session_id": "session-one"},
            }
        ]
        assert state.chat_runs.remove_queued("coder", "session-one", item["id"], project_id=None)
    finally:
        release.set()
        await occupant.wait()


def test_http_send_persists_the_run_and_serves_its_timeline_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(
        [
            {
                "content": None,
                "reasoning": "Need the lookup tool.",
                "reasoning_meta": {"encrypted_content": "opaque"},
                "tool_calls": [
                    {"id": "call_lookup", "name": "lookup", "arguments": {"query": "vBot"}}
                ],
            },
            {"content": "Lookup complete.", "tool_calls": None},
        ]
    )
    runtime = StubRuntime(tmp_path, adapter)
    runtime.tools.register(
        "lookup",
        "Look up a value.",
        {"type": "object"},
        lambda _context, arguments: tool_success({"result": f"found {arguments['query']}"}),
    )
    app = create_app(runtime=cast(Any, runtime))

    with TestClient(app) as client:
        create_response = client.post(
            "/api/rpc",
            json={
                "method": "session.create",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        )
        send_response = client.post(
            "/api/rpc",
            json={
                "method": "chat.send",
                "params": {"agent_id": "coder", "session_id": "session-one", "content": "Go"},
            },
        )
        send_result = send_response.json()["result"]
        sse_response = client.get(f"/api/runs/{send_result['run_id']}/events")
        history_result = client.post(
            "/api/rpc",
            json={
                "method": "chat.history",
                "params": {"agent_id": "coder", "session_id": "session-one"},
            },
        ).json()["result"]

    assert create_response.json() == {
        "ok": True,
        "result": {
            "agent_id": "coder",
            "session_id": "session-one",
            "working_project_id": None,
            "agent_overrides": {
                "model": "openai/gpt-5.2",
                "thinking_effort": "medium",
            },
        },
    }
    assert send_result["message"]["content"] == "Lookup complete."
    # The finished Run's response and SSE replay hold only its settled ending.
    timeline = ["assistant_output", "model_step_usage", "run_completed"]
    assert [
        event["type"]
        for event in send_result["events"]
        if event["type"] != "provider_request_status"
    ] == timeline
    assert [
        event["event"]
        for event in _parse_sse(sse_response.text)
        if event["event"] != "provider_request_status"
    ] == timeline
    assert "reasoning_meta" not in json.dumps(send_result)
    assert "reasoning_meta" not in sse_response.text

    messages = runtime.chat_sessions.get(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
    ).load()
    assert [message.role for message in messages] == [
        "note",
        "user",
        "assistant",
        "tool",
        "assistant",
        "run_summary",
    ]
    assert str(messages[0].content).startswith('[reply-surface] {"kind":"webui"}')
    assert messages[-1].status == "completed"
    assert messages[-1].timing is not None
    # The provider's opaque metadata is persisted for the next request only.
    assert messages[2].reasoning_meta == {"encrypted_content": "opaque"}
    assert messages[4].usage is not None
    assert history_result["context_usage"] == messages[4].usage["context_usage"]
    assert history_result["context_usage"]["estimated"] is True
    assert history_result["context_usage"]["tokens"] > 0
    # The Run records the window of the Model that answered with the Context.
    assert history_result["context_usage"]["context_window"] > 0
    tool_message_content = messages[3].content
    assert isinstance(tool_message_content, str)
    assert json.loads(tool_message_content) == {
        "ok": True,
        "error": None,
        "data": {"result": "found vBot"},
        "artifacts": [],
    }


def _parse_sse(body: str) -> list[JsonObject]:
    events: list[JsonObject] = []
    for block in body.strip().split("\n\n"):
        if not block:
            continue
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        events.append({"event": fields["event"], "data": json.loads(fields["data"])})
    return events
